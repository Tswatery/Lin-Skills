import platform
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import guard_monitor as guard


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(host=platform.node(), heartbeat_ts=100, boot_id="old",
                          decision=dict(action="hold", recommended_concurrency=2))
        self.attempt = dict(active=False, verified_result=False, partial_result=False,
                            attempt_boot_id="old", current_boot_id="new", replay_safe=True)

    @patch.object(guard, "host_boot_id", return_value="new")
    def test_old_green_heartbeat_after_quick_reboot(self, _):
        self.assertEqual(guard.gate_decision(self.state, 0, None, 101)[0], guard.GATE_STALE)
        self.assertEqual(guard.alerts_from_state(self.state, 101)[0][0], "CRITICAL")
        self.state["boot_id"] = "new"
        self.assertEqual(guard.gate_decision(self.state, 0, None, 101)[0], guard.GATE_ALLOW)

    def test_invalid_heartbeats(self):
        for stamp in (None, "NaN", 102, "bad"):
            self.state["heartbeat_ts"] = stamp
            self.assertEqual(guard.gate_decision(self.state, 0, None, 101)[0], guard.GATE_STALE)

    def test_off_host_check(self):
        self.state["host"] = "other-" + platform.node()
        self.assertEqual(guard.alerts_from_state(self.state, 101), [])

    def test_requeue_only_safe_interrupted_work(self):
        self.assertEqual(guard.recovery_action(**self.attempt), "requeue")
        for change in (dict(active=None), dict(partial_result=True), dict(replay_safe=False),
                       dict(current_boot_id=None), dict(attempt_boot_id=None)):
            self.assertEqual(guard.recovery_action(**dict(self.attempt, **change)), "review")

    def test_reconcile_again_after_dispatch(self):
        self.attempt.update(attempt_boot_id="new")
        self.assertEqual(guard.recovery_action(**self.attempt), "check_exit")
        self.attempt.update(active=True)
        self.assertEqual(guard.recovery_action(**self.attempt), "keep_running")
        self.attempt.update(active=False, verified_result=True)
        self.assertEqual(guard.recovery_action(**self.attempt), "keep_result")
