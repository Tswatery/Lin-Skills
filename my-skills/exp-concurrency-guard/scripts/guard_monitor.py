#!/usr/bin/env python3
"""Read-only experiment concurrency guard: local monitor daemon, admission gate, and replay.

Non-interference guarantee (hard rule):
- The daemon only READS host metrics (/proc, /sys) and an optional runner-written metrics file.
- It NEVER kills processes, changes system settings, or writes into experiment directories.
- Its only output is one atomically replaced state file (heartbeat + recommendation).
- Concurrency is changed by the experiment's own scheduler, which must call the admission gate
  (`gate_decision` / `gate` subcommand) before EVERY dispatch, including retries.

Subcommands:
  daemon            run on the experiment host, write the state file every --interval seconds
  gate              scheduler-side admission check (exit 0 allow / 10 wait / 20 stale / 30 circuit)
  replay            feed a JSONL trace of samples through the controller (offline validation)
  check-heartbeat   remote liveness check of the state file
  cap               compute the PHYSICAL concurrency ceiling (max_concurrency) from measured limits
  watch             one-shot alert check for cron/timers; appends to an alert file only on problems
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------


@dataclass
class GuardConfig:
    # Linux PSI (pressure stall information), % of wall time in the last 10 s.
    # Unlike aggregate iowait, PSI does not get diluted by the number of cores.
    io_full_red: float = 20.0
    io_full_warn: float = 10.0
    mem_full_red: float = 10.0
    cpu_some_red: float = 90.0
    # Per-device stats of the disk that backs the experiment work dir.
    disk_util_red: float = 95.0
    disk_util_warn: float = 80.0
    disk_await_red_ms: float = 200.0
    # On multi-disk shared hosts (e.g. NVMe work_dir + slow HDD /home), set True so host-wide
    # I/O PSI only triggers when the work disk itself shows non-trivial load.
    psi_require_work_disk_busy: bool = False
    work_disk_busy_util_pct: float = 40.0
    work_disk_busy_await_ms: float = 5.0
    # Fallback only when PSI is unavailable (e.g. non-Linux, old kernels).
    iowait_red_pct: float = 25.0
    iowait_warn_pct: float = 15.0
    mem_avail_red_pct: float = 10.0
    swap_delta_red_mb: float = 128.0
    load_per_core_red: float = 1.5
    api_error_red_rate: float = 0.15
    api_min_requests: int = 20
    # Circuit breaker counts INFRASTRUCTURE failures only (VM/container boot, timeouts,
    # disconnects, provider 5xx). An agent that fails its task is a valid result, not a failure.
    infra_failure_break_rate: float = 0.30
    infra_failure_min_attempts: int = 4
    # Set False for heterogeneous/high-variance agentic workloads where goodput naturally fluctuates.
    enable_goodput_knee: bool = True
    goodput_gain_min_ratio: float = 0.08
    warmup_sec: float = 180.0  # measured N=1 cold-start-to-steady-state time
    min_soak_samples: int = 2
    ramp_step: int = 1
    min_concurrency: int = 1
    max_concurrency: int = 64
    min_dispatch_gap_sec: float = 20.0
    reprobe_after_sec: float = 1800.0
    stall_sec: float = 1800.0
    heartbeat_stale_sec: float = 60.0


def load_config(path: Optional[str], **overrides: Any) -> GuardConfig:
    cfg = GuardConfig()
    data: Dict[str, Any] = {}
    if path:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    data.update({k: v for k, v in overrides.items() if v is not None})
    known = {f.name for f in fields(GuardConfig)}
    unknown = set(data) - known
    if unknown:
        raise SystemExit(f"unknown config keys: {sorted(unknown)}")
    for k, v in data.items():
        setattr(cfg, k, type(getattr(cfg, k))(v))
    return cfg


# --------------------------------------------------------------------------------------------
# Samples and decisions
# --------------------------------------------------------------------------------------------


@dataclass
class Sample:
    ts: float
    concurrency: int  # trials currently running (reported by the scheduler)
    io_full_avg10: Optional[float] = None
    io_some_avg10: Optional[float] = None
    mem_full_avg10: Optional[float] = None
    cpu_some_avg10: Optional[float] = None
    disk_util_pct: Optional[float] = None
    disk_await_ms: Optional[float] = None
    iowait_pct: float = 0.0
    mem_avail_pct: float = 100.0
    swap_delta_mb: float = 0.0
    load_per_core: float = 0.0
    api_error_rate: float = 0.0
    api_requests: int = 0
    goodput: Optional[float] = None  # progress units per minute, as defined at preflight
    infra_failure_rate: float = 0.0
    infra_attempts: int = 0
    stalled_trials: List[str] = field(default_factory=list)


@dataclass
class Decision:
    action: str  # ramp_up | hold | backoff | circuit_break
    recommended_concurrency: int
    min_dispatch_gap_sec: float
    reasons: List[str] = field(default_factory=list)
    bottleneck: Optional[str] = None
    in_soak_window: bool = False
    warnings: List[str] = field(default_factory=list)


class ConcurrencyController:
    """Goodput hill-climb (BBR-style knee) + multiplicative decrease + circuit breaker."""

    def __init__(self, cfg: GuardConfig, initial_concurrency: int = 1) -> None:
        self.cfg = cfg
        self.target = max(cfg.min_concurrency, initial_concurrency)
        self.last_change_ts: Optional[float] = None
        self.samples_since_change = 0
        self.window: List[Tuple[float, float]] = []  # (ts, goodput) after warmup at this level
        self.baseline_goodput: Optional[float] = None  # mean goodput at the previous level
        self.baseline_concurrency: Optional[int] = None
        self.knee: Optional[int] = None
        self.knee_ts: Optional[float] = None
        self.probing_from: Optional[int] = None
        self.circuit_open = False

    # --- helpers -------------------------------------------------------------------------
    def _decision(self, action: str, rec: int, reasons: List[str], **kw: Any) -> Decision:
        return Decision(action, rec, self.cfg.min_dispatch_gap_sec, reasons, **kw)

    def _reset_level(self, ts: float) -> None:
        self.last_change_ts = ts
        self.samples_since_change = 0
        self.window = []

    def _work_disk_busy(self, s: Sample) -> bool:
        c = self.cfg
        if not c.psi_require_work_disk_busy:
            return True
        if s.disk_util_pct is None and s.disk_await_ms is None:
            return True
        return ((s.disk_util_pct is not None and s.disk_util_pct >= c.work_disk_busy_util_pct)
                or (s.disk_await_ms is not None and s.disk_await_ms >= c.work_disk_busy_await_ms))

    def red_signals(self, s: Sample) -> List[Tuple[str, str]]:
        c, reds = self.cfg, []
        if s.io_full_avg10 is not None:
            if s.io_full_avg10 >= c.io_full_red and self._work_disk_busy(s):
                reds.append(("disk_io", f"PSI io full avg10={s.io_full_avg10:.1f}% >= {c.io_full_red}%"))
        elif s.iowait_pct >= c.iowait_red_pct and self._work_disk_busy(s):
            reds.append(("disk_io", f"iowait={s.iowait_pct:.1f}% >= {c.iowait_red_pct}% (PSI unavailable)"))
        if s.disk_util_pct is not None and s.disk_await_ms is not None:
            if s.disk_util_pct >= c.disk_util_red and s.disk_await_ms >= c.disk_await_red_ms:
                reds.append(("disk_io", f"work disk util={s.disk_util_pct:.0f}% await={s.disk_await_ms:.0f}ms"))
        if s.mem_full_avg10 is not None and s.mem_full_avg10 >= c.mem_full_red:
            reds.append(("memory", f"PSI memory full avg10={s.mem_full_avg10:.1f}% >= {c.mem_full_red}%"))
        if s.mem_avail_pct <= c.mem_avail_red_pct:
            reds.append(("memory", f"MemAvailable={s.mem_avail_pct:.1f}% <= {c.mem_avail_red_pct}%"))
        if s.swap_delta_mb >= c.swap_delta_red_mb:
            reds.append(("swap", f"swap grew {s.swap_delta_mb:.0f}MB >= {c.swap_delta_red_mb}MB"))
        if s.load_per_core >= c.load_per_core_red:
            reds.append(("cpu_load", f"load/core={s.load_per_core:.2f} >= {c.load_per_core_red}"))
        if s.cpu_some_avg10 is not None and s.cpu_some_avg10 >= c.cpu_some_red:
            reds.append(("cpu_load", f"PSI cpu some avg10={s.cpu_some_avg10:.1f}% >= {c.cpu_some_red}%"))
        if s.api_requests >= c.api_min_requests and s.api_error_rate >= c.api_error_red_rate:
            reds.append(("remote_api", f"api error rate={s.api_error_rate:.1%} >= {c.api_error_red_rate:.0%}"))
        return reds

    def warn_signals(self, s: Sample) -> List[Tuple[str, str]]:
        c, warns = self.cfg, []
        if s.io_full_avg10 is not None:
            if s.io_full_avg10 >= c.io_full_warn and self._work_disk_busy(s):
                warns.append(("disk_io", f"PSI io full avg10={s.io_full_avg10:.1f}% in caution band"))
        elif s.iowait_pct >= c.iowait_warn_pct and self._work_disk_busy(s):
            warns.append(("disk_io", f"iowait={s.iowait_pct:.1f}% in caution band"))
        if s.disk_util_pct is not None and s.disk_util_pct >= c.disk_util_warn:
            warns.append(("disk_io", f"work disk util={s.disk_util_pct:.0f}% in caution band"))
        return warns

    # --- main step -----------------------------------------------------------------------
    def evaluate(self, s: Sample) -> Decision:
        c = self.cfg
        if self.last_change_ts is None:
            self.last_change_ts = s.ts
        liveness = [f"no progress for > {c.stall_sec:.0f}s: {t}" for t in s.stalled_trials]

        # 1. Circuit breaker on infrastructure failures (stops retry storms).
        if s.infra_attempts >= c.infra_failure_min_attempts and s.infra_failure_rate >= c.infra_failure_break_rate:
            self.circuit_open = True
            self.target = c.min_concurrency
            self.knee, self.probing_from = None, None
            self.baseline_goodput, self.baseline_concurrency = None, None
            self._reset_level(s.ts)
            return self._decision(
                "circuit_break", 0,
                [f"infra failure rate {s.infra_failure_rate:.0%} over {s.infra_attempts} attempts >= "
                 f"{c.infra_failure_break_rate:.0%}: stop ALL new dispatches and retries, page a human"],
                bottleneck="infra_failure_storm", warnings=liveness)

        # 2. Any red resource signal -> multiplicative decrease (never kills running trials).
        reds = self.red_signals(s)
        if reds:
            self.target = max(c.min_concurrency, s.concurrency // 2)
            self.knee, self.knee_ts, self.probing_from = self.target, s.ts, None
            self.baseline_goodput, self.baseline_concurrency = None, None
            self._reset_level(s.ts)
            return self._decision("backoff", self.target, [m for _, m in reds],
                                  bottleneck=reds[0][0], warnings=liveness)

        # Half-open after a circuit break: resume at min concurrency and soak again.
        if self.circuit_open:
            self.circuit_open = False
            self.target = c.min_concurrency
            self.baseline_goodput, self.baseline_concurrency = None, None
            self._reset_level(s.ts)

        # 3. Soak window: must cover a full cold-start-to-steady-state period.
        self.samples_since_change += 1
        elapsed = s.ts - self.last_change_ts
        if elapsed >= c.warmup_sec and s.goodput is not None:
            self.window.append((s.ts, float(s.goodput)))
        need_window = s.goodput is not None and len(self.window) < c.min_soak_samples
        if elapsed < c.warmup_sec or self.samples_since_change < c.min_soak_samples or need_window:
            return self._decision("hold", self.target,
                                  [f"soak window ({elapsed:.0f}s/{c.warmup_sec:.0f}s, "
                                   f"{self.samples_since_change}/{c.min_soak_samples} samples)"],
                                  in_soak_window=True, warnings=liveness)

        # 4. Caution band -> hold.
        warns = self.warn_signals(s)
        if warns:
            return self._decision("hold", self.target, [m for _, m in warns],
                                  bottleneck=warns[0][0], warnings=liveness)

        mean_gp = statistics.fmean(g for _, g in self.window) if self.window else None

        # 5. Knee detection on WINDOW-AVERAGED goodput (single samples are too noisy).
        # Only compare when goodput knee is enabled AND we actually reached a higher concurrency
        # level than the baseline (prevents cross-level false knees after trials drain/backoff).
        can_compare_knee = (
            c.enable_goodput_knee
            and mean_gp is not None
            and self.baseline_goodput
            and (self.baseline_concurrency is None or self.target > self.baseline_concurrency)
            and s.concurrency >= self.target
        )
        if can_compare_knee:
            gain = (mean_gp - self.baseline_goodput) / self.baseline_goodput
            if gain < c.goodput_gain_min_ratio:
                # The extra trials bought no throughput: fall back to the last level that still scaled.
                knee = (self.probing_from if self.probing_from is not None
                        else max(c.min_concurrency, self.target - c.ramp_step))
                prev_gp = self.baseline_goodput
                self.knee, self.knee_ts, self.probing_from = knee, s.ts, None
                self.baseline_goodput, self.baseline_concurrency = None, None
                self.target = knee
                return self._decision("hold", knee,
                                      [f"knee: mean goodput {prev_gp:.2f}->{mean_gp:.2f} "
                                       f"(+{gain:.1%} < {c.goodput_gain_min_ratio:.0%}); hold at {knee}"],
                                      bottleneck="goodput_knee", warnings=liveness)
            self.probing_from = None

        # 6. Locked at a knee: re-probe +1 only after a long stable period.
        if self.knee is not None and self.target >= self.knee:
            if self.knee_ts is not None and s.ts - self.knee_ts >= c.reprobe_after_sec:
                self.probing_from = self.knee
                self.knee = None
            else:
                return self._decision("hold", self.target,
                                      [f"holding at knee={self.target}; re-probe after "
                                       f"{c.reprobe_after_sec:.0f}s of stability"],
                                      bottleneck="goodput_knee", warnings=liveness)

        if self.target >= c.max_concurrency:
            return self._decision("hold", c.max_concurrency, ["at max_concurrency"], warnings=liveness)

        # 7. All green, soak done, goodput still scaling (or not yet measured) -> additive increase.
        if mean_gp is not None:
            self.baseline_goodput = mean_gp
            self.baseline_concurrency = max(self.target, s.concurrency)
        self.target = min(c.max_concurrency, self.target + c.ramp_step)
        self._reset_level(s.ts)
        reasons = ["all checks green after soak; add one trial, staggered"]
        if s.goodput is None:
            reasons.append("WARNING: no goodput reported; knee cannot be detected (define progress at preflight)")
        return self._decision("ramp_up", self.target, reasons, warnings=liveness)


# --------------------------------------------------------------------------------------------
# Admission gate (scheduler side). Call before EVERY dispatch, retries included.
# --------------------------------------------------------------------------------------------

GATE_ALLOW, GATE_WAIT, GATE_STALE, GATE_CIRCUIT = 0, 10, 20, 30


def host_boot_id() -> Optional[str]:
    """Identify this Linux boot independently of PID reuse and wall clock changes."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def heartbeat_problem(state: Optional[Dict[str, Any]], now: float, stale_sec: float) -> Optional[str]:
    if not isinstance(state, dict) or not state:
        return "guard state file missing or unreadable"
    try:
        age = now - float(state["heartbeat_ts"])
    except (KeyError, ValueError, TypeError, OverflowError):
        return "invalid guard heartbeat"
    if not math.isfinite(age) or age < 0:
        return "invalid or future guard heartbeat"
    if age > stale_sec:
        return f"guard heartbeat stale for {age:.0f}s"
    # Off-host readers cannot compare their own boot ID to the monitored machine.
    if state.get("boot_id") and state.get("host") == platform.node():
        current = host_boot_id()
        if not current or state["boot_id"] != current:
            return "guard heartbeat belongs to another boot or boot identity is unavailable"
    return None


def recovery_action(*, active: Optional[bool], verified_result: bool, partial_result: bool,
                    attempt_boot_id: Optional[str], current_boot_id: Optional[str],
                    replay_safe: bool = False) -> str:
    """Classify one attempt without changing files, launching work or consuming retries."""
    if verified_result:
        return "keep_result"
    if active is True:
        return "keep_running"
    if active is not False or partial_result:
        return "review"
    if not attempt_boot_id or not current_boot_id:
        return "review"
    if attempt_boot_id == current_boot_id:
        return "check_exit"
    return "requeue" if replay_safe else "review"


def gate_decision(state: Optional[Dict[str, Any]], running: int, last_dispatch_ts: Optional[float],
                  now: float, stale_sec: float = 60.0,
                  last_infra_failure_ts: Optional[float] = None) -> Tuple[int, str]:
    problem = heartbeat_problem(state, now, stale_sec)
    if problem:
        return GATE_STALE, problem
    if last_infra_failure_ts is not None and float(state.get("heartbeat_ts", 0.0)) <= last_infra_failure_ts:
        return GATE_WAIT, "an infra failure happened after the last guard sample: wait for a fresh sample"
    d = state.get("decision", {})
    action = d.get("action")
    if action == "circuit_break":
        return GATE_CIRCUIT, "circuit open: no dispatches or retries until a human inspects"
    if action == "backoff":
        return GATE_WAIT, f"backoff ({d.get('bottleneck')}): do not add trials; let running ones drain"
    limit = int(d.get("recommended_concurrency", 0))
    if running >= limit:
        return GATE_WAIT, f"running={running} >= recommended={limit}"
    gap = float(d.get("min_dispatch_gap_sec", 0.0))
    if last_dispatch_ts is not None and now - last_dispatch_ts < gap:
        return GATE_WAIT, f"stagger: {now - last_dispatch_ts:.0f}s since last dispatch < {gap:.0f}s"
    return GATE_ALLOW, f"allow (running={running} < {limit})"


def retry_delay_sec(attempt: int, base: float = 60.0, cap: float = 1800.0) -> float:
    """Exponential backoff for infra-failure retries: attempt=1 -> base, 2 -> 2*base, ..."""
    return min(cap, base * (2 ** max(0, attempt - 1)))


# --------------------------------------------------------------------------------------------
# Physical ceiling and unattended alerts
# --------------------------------------------------------------------------------------------


def physical_cap(running: int, mem_available_gib: float, reserve_gib: float, per_trial_mem_gib: float,
                 cores: int, per_trial_vcpus: float, cpu_oversub: float = 1.0,
                 api_rpm_quota: Optional[float] = None, per_trial_rpm: Optional[float] = None,
                 pending: Optional[int] = None) -> Tuple[int, Dict[str, int]]:
    """max_concurrency must come from measured limits, never from a guessed 'safe' number.

    MemAvailable already excludes the trials that are running, so the memory bound is
    running + floor((available - reserve) / per-trial peak) from the N=1 profile.
    """
    bounds: Dict[str, int] = {
        "memory": running + max(0, int((mem_available_gib - reserve_gib) // max(per_trial_mem_gib, 1e-9))),
        "cpu": int((cores * cpu_oversub) // max(per_trial_vcpus, 1e-9)),
    }
    if api_rpm_quota and per_trial_rpm:
        bounds["api_quota"] = int(api_rpm_quota // per_trial_rpm)
    if pending is not None:
        bounds["work_left"] = running + pending
    return max(1, min(bounds.values())), bounds


def alerts_from_state(state: Optional[Dict[str, Any]], now: float, stale_sec: float = 60.0) -> List[Tuple[str, str]]:
    """Problems that need a human or an agent wake-up. Empty list means healthy."""
    problem = heartbeat_problem(state, now, stale_sec)
    if problem:
        return [("CRITICAL", problem)]
    d = state.get("decision", {})
    out: List[Tuple[str, str]] = []
    if d.get("action") == "circuit_break":
        out.append(("CRITICAL", "circuit open: " + "; ".join(d.get("reasons", []))))
    elif d.get("action") == "backoff":
        out.append(("WARN", f"backoff on {d.get('bottleneck')}: " + "; ".join(d.get("reasons", []))))
    out += [("WARN", w) for w in d.get("warnings", [])]
    return out


# --------------------------------------------------------------------------------------------
# Linux probes (read-only)
# --------------------------------------------------------------------------------------------


def parse_psi(text: str) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        for kv in parts[1:]:
            if kv.startswith("avg10="):
                out[parts[0]] = float(kv.split("=", 1)[1])
    return out


def read_psi(kind: str) -> Optional[Dict[str, float]]:
    p = Path(f"/proc/pressure/{kind}")
    try:
        return parse_psi(p.read_text(encoding="utf-8"))
    except OSError:
        return None


def resolve_block_device(path: str) -> Optional[str]:
    """Whole-disk name (e.g. 'sda', 'nvme0n1') backing `path`; follows partitions and dm slaves."""
    try:
        st = os.stat(path)
        node = Path(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}").resolve()
    except (OSError, ValueError):
        return None
    if not node.exists():
        return None
    name = node.parent.name if (node / "partition").exists() else node.name
    slaves = Path(f"/sys/block/{name}/slaves")
    if slaves.is_dir():
        kids = sorted(x.name for x in slaves.iterdir())
        if kids:
            kid = Path(f"/sys/class/block/{kids[0]}").resolve()
            name = kid.parent.name if (kid / "partition").exists() else kid.name
    return name


def read_diskstats(dev: str, text: Optional[str] = None) -> Optional[Tuple[int, int, int, int]]:
    """Return (ios_completed, io_ms_read_plus_write, io_ticks_ms, _) for a device from /proc/diskstats."""
    if text is None:
        try:
            text = Path("/proc/diskstats").read_text(encoding="utf-8")
        except OSError:
            return None
    for line in text.splitlines():
        p = line.split()
        if len(p) >= 14 and p[2] == dev:
            reads, ms_r, writes, ms_w, ticks = int(p[3]), int(p[6]), int(p[7]), int(p[10]), int(p[12])
            return reads + writes, ms_r + ms_w, ticks, 0
    return None


def disk_rates(prev: Tuple[int, int, int, int], cur: Tuple[int, int, int, int], wall_ms: float) -> Tuple[float, float]:
    d_ios, d_ms, d_ticks = cur[0] - prev[0], cur[1] - prev[1], cur[2] - prev[2]
    util = min(100.0, 100.0 * d_ticks / max(1.0, wall_ms))
    await_ms = (d_ms / d_ios) if d_ios > 0 else 0.0
    return util, await_ms


def _cpu_stat() -> Optional[Tuple[int, int]]:
    try:
        vals = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except (OSError, ValueError, IndexError):
        return None
    return (vals[4] if len(vals) > 4 else 0), sum(vals)


def _mem() -> Tuple[float, float]:
    info: Dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            if v.strip().split()[0].isdigit():
                info[k] = int(v.strip().split()[0])
    except OSError:
        return 100.0, 0.0
    total = max(1, info.get("MemTotal", 1))
    avail = info.get("MemAvailable", info.get("MemFree", total))
    swap_mb = max(0, info.get("SwapTotal", 0) - info.get("SwapFree", 0)) / 1024.0
    return 100.0 * avail / total, swap_mb


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def metrics_to_fields(ext: Dict[str, Any], now: float, cfg: GuardConfig) -> Dict[str, Any]:
    """Convert the runner-written metrics file into Sample fields (see SKILL.md for the schema)."""
    att = int(ext.get("infra_attempts_window", 0))
    fail = int(ext.get("infra_failures_window", 0))
    req = int(ext.get("api_requests_window", 0))
    err = int(ext.get("api_errors_window", 0))
    stalled = [str(t.get("id")) for t in ext.get("trials", [])
               if t.get("last_progress_ts") is not None and now - float(t["last_progress_ts"]) > cfg.stall_sec]
    out: Dict[str, Any] = {
        "infra_attempts": att, "infra_failure_rate": (fail / att) if att else 0.0,
        "api_requests": req, "api_error_rate": (err / req) if req else 0.0,
        "goodput": ext.get("goodput"), "stalled_trials": stalled,
    }
    if "running" in ext:
        out["concurrency"] = int(ext["running"])
    return out


def run_daemon(args: argparse.Namespace) -> None:
    cfg = load_config(args.config, warmup_sec=args.warmup_sec)
    ctrl = ConcurrencyController(cfg, initial_concurrency=args.current_concurrency)
    state_file, metrics_file = Path(args.state_file), Path(args.metrics_file) if args.metrics_file else None
    boot_id = host_boot_id()
    dev = resolve_block_device(args.work_dir)
    rotational = None
    if dev:
        try:
            rotational = Path(f"/sys/block/{dev}/queue/rotational").read_text().strip() == "1"
        except OSError:
            pass
    prev_cpu, (_, prev_swap) = _cpu_stat(), _mem()
    prev_disk, prev_t = (read_diskstats(dev) if dev else None), time.time()
    cores = os.cpu_count() or 1
    while True:
        time.sleep(args.interval)
        now = time.time()
        cur_cpu = _cpu_stat()
        iowait = 0.0
        if prev_cpu and cur_cpu:
            iowait = 100.0 * (cur_cpu[0] - prev_cpu[0]) / max(1, cur_cpu[1] - prev_cpu[1])
        prev_cpu = cur_cpu
        mem_pct, swap_mb = _mem()
        swap_delta, prev_swap = max(0.0, swap_mb - prev_swap), swap_mb
        util = await_ms = None
        cur_disk = read_diskstats(dev) if dev else None
        if prev_disk and cur_disk:
            util, await_ms = disk_rates(prev_disk, cur_disk, (now - prev_t) * 1000.0)
        prev_disk, prev_t = cur_disk, now
        psi_io, psi_mem, psi_cpu = read_psi("io"), read_psi("memory"), read_psi("cpu")
        ext: Dict[str, Any] = {}
        if metrics_file and metrics_file.exists():
            try:
                ext = json.loads(metrics_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                ext = {}
        fieldsd = metrics_to_fields(ext, now, cfg)
        sample = Sample(
            ts=now, concurrency=int(fieldsd.pop("concurrency", ctrl.target)),
            io_full_avg10=psi_io.get("full") if psi_io else None,
            io_some_avg10=psi_io.get("some") if psi_io else None,
            mem_full_avg10=psi_mem.get("full") if psi_mem else None,
            cpu_some_avg10=psi_cpu.get("some") if psi_cpu else None,
            disk_util_pct=None if util is None else round(util, 1),
            disk_await_ms=None if await_ms is None else round(await_ms, 1),
            iowait_pct=round(iowait, 2), mem_avail_pct=round(mem_pct, 2),
            swap_delta_mb=round(swap_delta, 1), load_per_core=round(os.getloadavg()[0] / cores, 3),
            **fieldsd)
        decision = ctrl.evaluate(sample)
        _atomic_write_json(state_file, {
            "heartbeat_ts": now, "host": platform.node(), "boot_id": boot_id, "work_dir": args.work_dir,
            "work_disk": dev, "work_disk_rotational": rotational, "psi_available": psi_io is not None,
            "sample": asdict(sample), "decision": asdict(decision),
        })


def run_replay(args: argparse.Namespace) -> None:
    cfg = load_config(args.config, warmup_sec=args.warmup_sec)
    rows = [json.loads(x) for x in Path(args.trace).read_text(encoding="utf-8").splitlines() if x.strip()]
    rows = [r for r in rows if "concurrency" in r]
    if not rows:
        raise SystemExit("trace has no sample rows (need ts, concurrency, ...)")
    ctrl = ConcurrencyController(cfg, initial_concurrency=int(rows[0]["concurrency"]))
    known = {f.name for f in fields(Sample)}
    for i, r in enumerate(rows, 1):
        d = ctrl.evaluate(Sample(**{k: v for k, v in r.items() if k in known}))
        print(f"[{i:03d}] ts={r['ts']:.0f} running={r['concurrency']} -> {d.action.upper()} "
              f"target={d.recommended_concurrency} ({'; '.join(d.reasons)})")


def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only experiment concurrency guard")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daemon")
    d.add_argument("--work-dir", default=".")
    d.add_argument("--state-file", default="/tmp/guard_state.json")
    d.add_argument("--metrics-file", default=None, help="runner-written metrics JSON (schema in SKILL.md)")
    d.add_argument("--config", default=None, help="JSON overriding GuardConfig thresholds")
    d.add_argument("--interval", type=float, default=15.0)
    d.add_argument("--warmup-sec", type=float, default=None)
    d.add_argument("--current-concurrency", type=int, default=1)
    g = sub.add_parser("gate")
    g.add_argument("--state-file", required=True)
    g.add_argument("--running", type=int, required=True)
    g.add_argument("--last-dispatch-ts", type=float, default=None)
    g.add_argument("--stale-sec", type=float, default=60.0)
    g.add_argument("--last-infra-failure-ts", type=float, default=None)
    r = sub.add_parser("replay")
    r.add_argument("--trace", required=True)
    r.add_argument("--config", default=None)
    r.add_argument("--warmup-sec", type=float, default=None)
    cp = sub.add_parser("cap")
    cp.add_argument("--running", type=int, required=True)
    cp.add_argument("--per-trial-mem-gib", type=float, required=True, help="peak RSS of one trial (N=1 profile)")
    cp.add_argument("--per-trial-vcpus", type=float, required=True)
    cp.add_argument("--reserve-gib", type=float, default=8.0, help="memory left for other users of the host")
    cp.add_argument("--cpu-oversub", type=float, default=1.0)
    cp.add_argument("--api-rpm-quota", type=float, default=None)
    cp.add_argument("--per-trial-rpm", type=float, default=None)
    cp.add_argument("--pending", type=int, default=None)
    w = sub.add_parser("watch")
    w.add_argument("--state-file", required=True)
    w.add_argument("--alert-file", required=True)
    w.add_argument("--stale-sec", type=float, default=60.0)
    c = sub.add_parser("check-heartbeat")
    c.add_argument("--state-file", required=True)
    c.add_argument("--stale-sec", type=float, default=60.0)
    a = ap.parse_args()
    if a.cmd == "daemon":
        run_daemon(a)
    elif a.cmd == "replay":
        run_replay(a)
    elif a.cmd == "gate":
        try:
            state = json.loads(Path(a.state_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        code, msg = gate_decision(state, a.running, a.last_dispatch_ts, time.time(), a.stale_sec,
                                  a.last_infra_failure_ts)
        print(json.dumps({"code": code, "reason": msg}, ensure_ascii=False))
        raise SystemExit(code)
    elif a.cmd == "cap":
        avail_kib = next((int(x.split()[1]) for x in Path("/proc/meminfo").read_text().splitlines()
                          if x.startswith("MemAvailable:")), 0)
        cap, bounds = physical_cap(a.running, avail_kib / 1024 ** 2, a.reserve_gib, a.per_trial_mem_gib,
                                   os.cpu_count() or 1, a.per_trial_vcpus, a.cpu_oversub,
                                   a.api_rpm_quota, a.per_trial_rpm, a.pending)
        print(json.dumps({"max_concurrency": cap, "bounds": bounds,
                          "mem_available_gib": round(avail_kib / 1024 ** 2, 1)}, ensure_ascii=False))
    elif a.cmd == "watch":
        try:
            state = json.loads(Path(a.state_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        now = time.time()
        alerts = alerts_from_state(state, now, a.stale_sec)
        if alerts:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now))
            with open(a.alert_file, "a", encoding="utf-8") as f:
                for level, msg in alerts:
                    f.write(f"{stamp} {level} {msg}\n")
        for level, msg in alerts:
            print(level, msg)
        raise SystemExit(2 if any(lv == "CRITICAL" for lv, _ in alerts) else (1 if alerts else 0))
    elif a.cmd == "check-heartbeat":
        try:
            state = json.loads(Path(a.state_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        now = time.time()
        problem = heartbeat_problem(state, now, a.stale_sec)
        if problem:
            print(f"CRITICAL: {problem}")
            raise SystemExit(2)
        age = now - float(state["heartbeat_ts"])
        print(f"OK: heartbeat age {age:.0f}s; action={state.get('decision', {}).get('action')}")


if __name__ == "__main__":
    main()
