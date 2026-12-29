import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
from guard_monitor import (  # noqa: E402
    GATE_ALLOW, GATE_CIRCUIT, GATE_STALE, GATE_WAIT, ConcurrencyController, GuardConfig, Sample,
    alerts_from_state, disk_rates, gate_decision, load_config, metrics_to_fields, parse_psi, physical_cap,
    read_diskstats, retry_delay_sec)


def state_of(d, now):
    from dataclasses import asdict
    return {"heartbeat_ts": now, "decision": asdict(d)}


class ProbeTests(unittest.TestCase):
    def test_parse_psi(self):
        txt = "some avg10=12.50 avg60=3.00 avg300=1.00 total=1\nfull avg10=8.25 avg60=2.00 avg300=0.50 total=1\n"
        self.assertEqual(parse_psi(txt), {"some": 12.5, "full": 8.25})

    def test_diskstats_util_and_await(self):
        a = "   8       0 sda 100 0 0 1000 50 0 0 500 0 2000 0\n"
        b = "   8       0 sda 200 0 0 21000 150 0 0 20500 3 16900 0\n"
        util, await_ms = disk_rates(read_diskstats("sda", a), read_diskstats("sda", b), 15000.0)
        self.assertAlmostEqual(util, 99.33, places=1)       # 14900 ms busy in 15 s
        self.assertAlmostEqual(await_ms, 200.0, places=1)   # 40000 ms / 200 ios


class ControllerTests(unittest.TestCase):
    def test_many_core_iowait_blindspot_is_caught_by_psi(self):
        """226 has 104 cores: aggregate iowait can read ~6% while the HDD is saturated."""
        ctrl = ConcurrencyController(GuardConfig(), initial_concurrency=16)
        d = ctrl.evaluate(Sample(ts=0, concurrency=16, iowait_pct=6.0, io_full_avg10=35.0, load_per_core=0.4))
        self.assertEqual((d.action, d.bottleneck, d.recommended_concurrency), ("backoff", "disk_io", 8))

    def test_work_disk_util_and_await_red(self):
        ctrl = ConcurrencyController(GuardConfig(), initial_concurrency=10)
        d = ctrl.evaluate(Sample(ts=0, concurrency=10, disk_util_pct=99.0, disk_await_ms=450.0))
        self.assertEqual(d.action, "backoff")

    def test_soak_window_blocks_ramp_during_warmup(self):
        ctrl = ConcurrencyController(GuardConfig(warmup_sec=300), initial_concurrency=4)
        for t in (0, 60, 120, 240):
            self.assertEqual(ctrl.evaluate(Sample(ts=t, concurrency=4)).action, "hold")
        self.assertEqual(ctrl.evaluate(Sample(ts=301, concurrency=4)).action, "ramp_up")

    def test_knee_uses_window_average_not_single_noisy_sample(self):
        cfg = GuardConfig(warmup_sec=60, min_soak_samples=3, goodput_gain_min_ratio=0.08)
        ctrl = ConcurrencyController(cfg, initial_concurrency=2)
        for t, g in ((0, 2.0), (70, 2.0), (80, 2.0), (90, 2.0)):
            d = ctrl.evaluate(Sample(ts=t, concurrency=2, goodput=g))
        self.assertEqual((d.action, d.recommended_concurrency), ("ramp_up", 3))
        # At 3 the first post-warmup sample is lucky (+30%), but the window mean is only +3%.
        for t, g in ((100, 2.0), (160, 2.6), (170, 1.7)):
            d = ctrl.evaluate(Sample(ts=t, concurrency=3, goodput=g))
            self.assertEqual(d.action, "hold")
            self.assertTrue(d.in_soak_window)        # a single sample is never enough to judge
        d = ctrl.evaluate(Sample(ts=180, concurrency=3, goodput=1.9))
        self.assertEqual((d.action, d.bottleneck), ("hold", "goodput_knee"))
        self.assertEqual(d.recommended_concurrency, 2)  # knee is the level that still scaled

    def test_reprobe_after_long_stable_period(self):
        cfg = GuardConfig(warmup_sec=10, min_soak_samples=1, reprobe_after_sec=600)
        ctrl = ConcurrencyController(cfg, initial_concurrency=4)
        ctrl.evaluate(Sample(ts=0, concurrency=8, io_full_avg10=50))  # backoff to 4, locked
        self.assertEqual(ctrl.evaluate(Sample(ts=100, concurrency=4)).action, "hold")
        self.assertEqual(ctrl.evaluate(Sample(ts=700, concurrency=4)).action, "ramp_up")

    def test_circuit_counts_infra_failures_only_and_half_opens(self):
        cfg = load_config(None)
        # A run where agents fail their TASKS is healthy: the runner reports no infra failures.
        f = metrics_to_fields({"infra_attempts_window": 10, "infra_failures_window": 0, "running": 6}, 0, cfg)
        ctrl = ConcurrencyController(cfg, initial_concurrency=6)
        self.assertNotEqual(ctrl.evaluate(Sample(ts=0, **f)).action, "circuit_break")
        # Too few attempts -> no breaker even at 100%.
        f = metrics_to_fields({"infra_attempts_window": 2, "infra_failures_window": 2, "running": 6}, 0, cfg)
        self.assertNotEqual(ctrl.evaluate(Sample(ts=15, **f)).action, "circuit_break")
        f = metrics_to_fields({"infra_attempts_window": 10, "infra_failures_window": 4, "running": 6}, 0, cfg)
        d = ctrl.evaluate(Sample(ts=30, **f))
        self.assertEqual((d.action, d.recommended_concurrency), ("circuit_break", 0))
        d = ctrl.evaluate(Sample(ts=45, concurrency=2))  # failures aged out of the window
        self.assertEqual((d.action, d.recommended_concurrency, d.in_soak_window), ("hold", 1, True))

    def test_stalled_trials_are_reported_but_do_not_change_action(self):
        cfg = load_config(None, stall_sec=1800)
        f = metrics_to_fields({"running": 2, "trials": [{"id": "H3/r1", "last_progress_ts": 0},
                                                          {"id": "H1/r2", "last_progress_ts": 3500}]}, 4000, cfg)
        d = ConcurrencyController(cfg, initial_concurrency=2).evaluate(Sample(ts=4000, **f))
        self.assertEqual(d.action, "hold")
        self.assertEqual(len(d.warnings), 1)
        self.assertIn("H3/r1", d.warnings[0])


class GateTests(unittest.TestCase):
    def test_gate_contract(self):
        ctrl = ConcurrencyController(GuardConfig(min_dispatch_gap_sec=20), initial_concurrency=4)
        st = state_of(ctrl.evaluate(Sample(ts=0, concurrency=1)), now=100)
        self.assertEqual(gate_decision(None, 0, None, 100)[0], GATE_STALE)
        self.assertEqual(gate_decision(st, 0, None, 200, stale_sec=60)[0], GATE_STALE)
        self.assertEqual(gate_decision(st, 1, 90, 100)[0], GATE_WAIT)      # 10 s < 20 s gap
        self.assertEqual(gate_decision(st, 1, 70, 100)[0], GATE_ALLOW)
        self.assertEqual(gate_decision(st, 4, 0, 100)[0], GATE_WAIT)       # at recommended limit
        self.assertEqual(gate_decision(st, 1, 0, 100, last_infra_failure_ts=100)[0], GATE_WAIT)
        st["decision"]["action"] = "backoff"
        self.assertEqual(gate_decision(st, 0, 0, 100)[0], GATE_WAIT)
        st["decision"]["action"] = "circuit_break"
        self.assertEqual(gate_decision(st, 0, 0, 100)[0], GATE_CIRCUIT)

    def test_retry_backoff(self):
        self.assertEqual([retry_delay_sec(k) for k in (1, 2, 3, 10)], [60, 120, 240, 1800])

    def test_config_file_override(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.json"
            p.write_text(json.dumps({"io_full_red": 30, "warmup_sec": 400}))
            cfg = load_config(str(p))
            self.assertEqual((cfg.io_full_red, cfg.warmup_sec), (30.0, 400.0))
            p.write_text(json.dumps({"no_such_key": 1}))
            with self.assertRaises(SystemExit):
                load_config(str(p))


class UnattendedTests(unittest.TestCase):
    def test_physical_cap_from_measured_limits(self):
        # 226 at 23:57 on 2026-12-10: 6 running, ~65 GiB available, 104 cores, trial peak ~2.6 GiB, 2 vCPU.
        cap, b = physical_cap(running=6, mem_available_gib=65, reserve_gib=8, per_trial_mem_gib=2.6,
                              cores=104, per_trial_vcpus=2, pending=17)
        self.assertEqual(b["memory"], 6 + 21)
        self.assertEqual(b["cpu"], 52)
        self.assertEqual(cap, 23)             # bounded by work left, far above the hand-picked 6
        cap, b = physical_cap(6, 65, 8, 2.6, 104, 2, api_rpm_quota=300, per_trial_rpm=20)
        self.assertEqual((cap, b["api_quota"]), (15, 15))

    def test_alerts_for_unattended_runs(self):
        self.assertEqual(alerts_from_state(None, 0)[0][0], "CRITICAL")
        self.assertIn("stale", alerts_from_state({"heartbeat_ts": 0}, 120, 60)[0][1])
        ok = {"heartbeat_ts": 100, "decision": {"action": "hold", "warnings": []}}
        self.assertEqual(alerts_from_state(ok, 110), [])
        ok["decision"].update(action="circuit_break", reasons=["infra failures 40%"])
        self.assertEqual(alerts_from_state(ok, 110)[0][0], "CRITICAL")
        ok["decision"].update(action="hold", warnings=["no progress for > 1800s: H3/r1"])
        self.assertEqual(alerts_from_state(ok, 110), [("WARN", "no progress for > 1800s: H3/r1")])


class RealIncidentReplay(unittest.TestCase):
    """Replay of the real guolab-226 incident on 2026-12-10 (tests/data/guolab226-20261210-incident.jsonl).

    Dispatch requests and trial ends are taken from the runtime timestamps; host rows are the sparse
    observations recorded at the time. This is a counterfactual check of the BRAKES: it asks whether the
    guard would have spread the launch bursts and stopped the retry storm given the failures that did
    occur. It cannot say whether fewer parallel launches would have avoided the overload altogether.
    """

    @classmethod
    def setUpClass(cls):
        rows = [json.loads(x) for x in (HERE / "data" / "guolab226-20261210-incident.jsonl").read_text().splitlines()]
        cls.events = [r for r in rows if r["type"] != "meta"]
        cls.t0 = min(e["ts"] for e in cls.events)
        cls.result = cls.simulate(cls.events)

    @staticmethod
    def simulate(events, step=5.0, window=1800.0):
        cfg = GuardConfig(warmup_sec=180, min_dispatch_gap_sec=20)
        ctrl = ConcurrencyController(cfg, initial_concurrency=6)
        ends = {e["trial"]: e for e in events if e["type"] == "end"}
        hosts = [e for e in events if e["type"] == "host"]
        queue = [e for e in events if e["type"] == "dispatch_request"]
        t, t_end = min(e["ts"] for e in events), max(e["ts"] for e in events) + 600
        running, finished, admitted, last_dispatch, last_fail = {}, [], [], None, None
        state, actions, next_eval = None, [], t
        while t <= t_end:
            for trial, start in list(running.items()):
                e = ends.get(trial)
                if e and e["ts"] <= t:
                    finished.append((e["ts"], e["infra_failure"]))
                    if e["infra_failure"]:
                        last_fail = e["ts"]
                    del running[trial]
            if t >= next_eval:
                recent = [f for (ts_, f) in finished if t - ts_ <= window]
                host = next((h for h in reversed(hosts) if h["ts"] <= t and t - h["ts"] <= 60), {})
                s = Sample(ts=t, concurrency=len(running), infra_attempts=len(recent),
                           infra_failure_rate=(sum(recent) / len(recent)) if recent else 0.0,
                           load_per_core=host.get("load_per_core", 0.1), iowait_pct=host.get("iowait_pct", 0.0))
                d = ctrl.evaluate(s)
                actions.append((t, d.action))
                state, next_eval = state_of(d, t), t + 15
            while queue and queue[0]["ts"] <= t:
                code, _ = gate_decision(state, len(running), last_dispatch, t, last_infra_failure_ts=last_fail)
                if code != GATE_ALLOW:
                    break
                req = queue.pop(0)
                running[req["trial"]] = t
                admitted.append((t, req["trial"]))
                last_dispatch = t
            t += step
        return {"admitted": admitted, "actions": actions, "pending": queue}

    def at(self, hms):
        import datetime as D
        return D.datetime.fromisoformat(f"2026-12-10T{hms}+08:00").timestamp()

    def test_launch_bursts_are_staggered(self):
        """Real: 16 trials launched at 18:49:19 and 15 retries at 19:38:04 in the same second."""
        times = [t for t, _ in self.result["admitted"]]
        self.assertTrue(all(b - a >= 20 for a, b in zip(times, times[1:])))
        first_min = [t for t in times if self.at("18:49:19") <= t < self.at("18:50:19")]
        self.assertLessEqual(len(first_min), 3)

    def test_retry_storm_is_blocked_after_the_1927_failure_burst(self):
        """Real: at 19:27:22 a dozen trials died with guest TimeoutError; retries followed at 19:36-19:38."""
        acts = [a for t, a in self.result["actions"] if self.at("19:27:30") <= t <= self.at("19:45:00")]
        self.assertIn("circuit_break", acts)
        storm = [tr for t, tr in self.result["admitted"] if self.at("19:27:22") <= t <= self.at("19:45:00")]
        self.assertEqual(storm, [])

    def test_recorded_overload_observation_triggers_backoff(self):
        """Real observation ~19:30: load1 ~310 on 104 cores."""
        host = next(e for e in self.events if e["type"] == "host" and e["load_per_core"] > 2)
        d = ConcurrencyController(GuardConfig(), 16).evaluate(
            Sample(ts=0, concurrency=16, load_per_core=host["load_per_core"]))
        self.assertEqual((d.action, d.recommended_concurrency), ("backoff", 8))


class TemplateFlexibilityRegressionTests(unittest.TestCase):
    """Regression tests from real guolab-226 multi-disk and heterogeneous agent runs (2026-12-11/12)."""

    def test_backoff_clears_baseline_goodput_preventing_cross_level_false_knee(self):
        cfg = GuardConfig(warmup_sec=60, min_soak_samples=2, max_concurrency=8)
        ctrl = ConcurrencyController(cfg, initial_concurrency=4)
        # Establish baseline at concurrency=4 (goodput=3.80), then ramp to 5
        ctrl.evaluate(Sample(ts=0, concurrency=4, goodput=3.80))
        ctrl.evaluate(Sample(ts=65, concurrency=4, goodput=3.80))
        d = ctrl.evaluate(Sample(ts=75, concurrency=4, goodput=3.80))
        self.assertEqual((d.action, d.recommended_concurrency), ("ramp_up", 5))
        # A red signal backs off 4 -> 2; baseline_goodput must be cleared so 2-trial goodput
        # (3.23) is never compared against the stale 4-trial baseline (3.80) to lock at 1.
        d = ctrl.evaluate(Sample(ts=90, concurrency=4, load_per_core=2.0, goodput=3.23))
        self.assertEqual((d.action, d.recommended_concurrency), ("backoff", 2))
        self.assertIsNone(ctrl.baseline_goodput)
        # After soak at concurrency=2 (still green), must NOT falsely drop to 1
        ctrl.evaluate(Sample(ts=160, concurrency=2, goodput=3.23))
        d = ctrl.evaluate(Sample(ts=170, concurrency=2, goodput=3.23))
        self.assertNotEqual(d.recommended_concurrency, 1)

    def test_disable_goodput_knee_for_heterogeneous_agent_workloads(self):
        cfg = GuardConfig(warmup_sec=60, min_soak_samples=2, max_concurrency=8, enable_goodput_knee=False)
        ctrl = ConcurrencyController(cfg, initial_concurrency=2)
        ctrl.evaluate(Sample(ts=0, concurrency=2, goodput=5.0))
        ctrl.evaluate(Sample(ts=65, concurrency=2, goodput=5.0))
        d = ctrl.evaluate(Sample(ts=75, concurrency=2, goodput=5.0))
        self.assertEqual((d.action, d.recommended_concurrency), ("ramp_up", 3))
        # Goodput drops due to heterogeneous task mix, but hardware & API are green -> keep ramping
        ctrl.evaluate(Sample(ts=145, concurrency=3, goodput=2.1))
        d = ctrl.evaluate(Sample(ts=155, concurrency=3, goodput=2.2))
        self.assertEqual((d.action, d.recommended_concurrency), ("ramp_up", 4))

    def test_multi_disk_psi_isolation_ignores_other_disk_noise(self):
        cfg = GuardConfig(io_full_red=12.0, io_full_warn=7.0, psi_require_work_disk_busy=True)
        ctrl = ConcurrencyController(cfg, initial_concurrency=4)
        # Another disk (e.g. /home HDD scan) drives host PSI to 15.3%, while NVMe work disk is idle
        d = ctrl.evaluate(Sample(ts=0, concurrency=4, io_full_avg10=15.3, disk_util_pct=10.0, disk_await_ms=1.4))
        self.assertNotEqual(d.action, "backoff")
        # When the work disk itself is busy, PSI red signal still triggers backoff
        d2 = ctrl.evaluate(Sample(ts=10, concurrency=4, io_full_avg10=15.3, disk_util_pct=88.0, disk_await_ms=25.0))
        self.assertEqual(d2.action, "backoff")


if __name__ == "__main__":
    unittest.main()
