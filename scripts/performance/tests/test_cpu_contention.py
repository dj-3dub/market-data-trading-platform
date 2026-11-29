import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "cpu_contention.py"
spec = importlib.util.spec_from_file_location("cpu_contention", SCRIPT)
experiment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(experiment)


class QueryTests(unittest.TestCase):

    def test_short_off_cpu_uses_largest_finite_bucket_for_producer(self):
        expr = experiment.phase_queries(180)["producer_short_off_cpu_per_second"]
        self.assertIn('process_name="md-producer"', expr)
        self.assertIn('le="5e+07"', expr)
        self.assertIn("[180s]", expr)

    def test_latency_quantiles_use_phase_window(self):
        queries = experiment.phase_queries(120)
        for key in experiment.MILLISECOND_KEYS:
            self.assertIn("histogram_quantile", queries[key])
            self.assertIn("[120s]", queries[key])


class MeasureTests(unittest.TestCase):

    def test_converts_latency_to_ms_and_keeps_missing_as_none(self):
        def fake_query(base, expression, at=None):
            if "overshoot" in expression:
                return 0.002
            if "strategy_tick_latency" in expression:
                return None
            return 5.0

        original = experiment.query
        experiment.query = fake_query
        try:
            values = experiment.measure("http://prom", 60, 0)
        finally:
            experiment.query = original

        self.assertAlmostEqual(values["overshoot_p99_ms"], 2.0)
        self.assertIsNone(values["end_to_end_p99_ms"])
        self.assertEqual(values["ticks_per_second"], 5.0)


class RatioTests(unittest.TestCase):

    def test_ratio(self):
        self.assertEqual(experiment.ratio(3.0, 1.5), 2.0)

    def test_ratio_without_baseline_is_none(self):
        self.assertIsNone(experiment.ratio(3.0, 0))
        self.assertIsNone(experiment.ratio(None, 1.0))


if __name__ == "__main__":
    unittest.main()
