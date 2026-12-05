import argparse
import importlib.util
import pathlib
import subprocess
import unittest
from unittest.mock import patch


ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "incident-validation.py"
SENDER = ROOT / "labs" / "market-data-network" / "feed_sender.py"

spec = importlib.util.spec_from_file_location(
    "incident_validation_isolation", SCRIPT
)
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)

SESSION = "11111111-2222-3333-4444-555555555555"
SENDER_STDOUT = f"SESSION_ID={SESSION} rate=10 duration=30\nINJECTED_DROP seq=5\n"


def initial(unresolved=0.0, state="inactive"):
    return {
        "metrics": {
            "feed_unresolved_gaps": unresolved,
            "feed_gap_recoveries_total": 3.0,
        },
        "alerts": {"MarketDataUnresolvedGap": {"state": state}},
    }


class FakeLab:
    """Receiver and Prometheus state that a replay packet resolves."""

    def __init__(self, sender_stdout=SENDER_STDOUT, gap_detected=True,
                 sender_timeout=False, other_gaps=0.0):
        self.sender_stdout = sender_stdout
        self.gap_detected = gap_detected
        self.sender_timeout = sender_timeout
        self.other_gaps = other_gaps
        self.replayed = False
        self.commands = []

    def run(self, cmd, **kwargs):
        self.commands.append(cmd)
        if "--replay" in cmd:
            self.replayed = True
            return subprocess.CompletedProcess(
                cmd, 0, f"REPLAY_SENT session_id={SESSION}\n", ""
            )
        if self.sender_timeout:
            raise subprocess.TimeoutExpired(
                cmd, 50, output=self.sender_stdout.encode()
            )
        return subprocess.CompletedProcess(cmd, 0, self.sender_stdout, "")

    def session_gaps(self, base, session_id, symbol="FAKE"):
        if not self.gap_detected:
            return None
        return 0.0 if self.replayed else 1.0

    def alert_state(self, base):
        own = 0 if self.replayed or not self.gap_detected else 1
        return "firing" if own + self.other_gaps else "inactive"

    def prom_query(self, base, query):
        return 4.0 if self.replayed else 3.0

    def run_validation(self, baseline):
        report = {"steps": []}

        def record(name, ok, details=None):
            report["steps"].append({"name": name, "passed": bool(ok)})
            if not ok:
                raise RuntimeError(f"Validation failed: {name}")

        args = argparse.Namespace(
            prometheus="http://prom", sender=str(SENDER), timeout=1
        )
        other = [{"session_id": "old", "symbol": "FAKE", "unresolved_gaps": 1.0}]

        with patch.object(validator.subprocess, "run", self.run), \
                patch.object(validator, "session_gap_query", self.session_gaps), \
                patch.object(validator, "gap_alert_state", self.alert_state), \
                patch.object(validator, "prom_query", self.prom_query), \
                patch.object(validator, "snapshot", return_value={}), \
                patch.object(validator, "sessions_with_gaps", return_value=other), \
                patch.object(validator, "wait_until", lambda pred, timeout: pred()):
            error = None
            try:
                validator.run_gap_replay(args, baseline, report, record)
            except RuntimeError as exc:
                error = exc
        report["names"] = [step["name"] for step in report["steps"]]
        return report, error


class GapReplayIsolationTests(unittest.TestCase):

    def test_clean_baseline_verifies_alert_fires_and_resolves(self):
        lab = FakeLab()
        report, error = lab.run_validation(initial())

        self.assertIsNone(error)
        self.assertEqual(report["alert_verification"]["status"], "verified")
        self.assertIn("critical_gap_alert_firing", report["names"])
        self.assertIn("gap_alert_resolved", report["names"])
        self.assertEqual(len(report["names"]), 9)
        self.assertNotIn("cleanup", report)

    def test_dirty_baseline_skips_alert_checks_and_names_sessions(self):
        lab = FakeLab(other_gaps=1)
        report, error = lab.run_validation(initial(1.0, "firing"))

        self.assertIsNone(error)
        verification = report["alert_verification"]
        self.assertEqual(verification["status"], "skipped")
        self.assertNotIn("critical_gap_alert_firing", report["names"])
        self.assertNotIn("gap_alert_resolved", report["names"])
        self.assertIn("session_gap_recovered", report["names"])
        self.assertEqual(
            report["global_gap_baseline"]["sessions_with_gaps"][0]["session_id"],
            "old",
        )

    def test_pending_alert_is_not_a_clean_baseline(self):
        lab = FakeLab()
        report, _ = lab.run_validation(initial(0.0, "pending"))
        self.assertEqual(report["alert_verification"]["status"], "skipped")

    def test_failure_after_drop_replays_the_gap(self):
        lab = FakeLab(gap_detected=False)
        report, error = lab.run_validation(initial())

        self.assertIn("session_gap_detected", str(error))
        self.assertTrue(report["cleanup"]["sent"])
        self.assertIn(SESSION, report["cleanup"]["command"])
        self.assertTrue(lab.replayed)

    def test_sender_timeout_after_drop_still_cleans_up(self):
        lab = FakeLab(sender_timeout=True)
        report, error = lab.run_validation(initial())

        self.assertIn("sender_completed", str(error))
        self.assertTrue(report["cleanup"]["sent"])

    def test_no_cleanup_when_nothing_was_dropped(self):
        lab = FakeLab(sender_stdout=f"SESSION_ID={SESSION}\n")
        report, error = lab.run_validation(initial())

        self.assertIn("drop_injected", str(error))
        self.assertNotIn("cleanup", report)
        self.assertFalse(lab.replayed)


if __name__ == "__main__":
    unittest.main()
