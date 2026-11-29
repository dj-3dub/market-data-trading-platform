import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "cpu_contention.py"
spec = importlib.util.spec_from_file_location("cpu_contention", SCRIPT)
experiment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(experiment)


class QueryTests(unittest.TestCase):

    def test_wait_band_is_1_to_10_ms_for_producer(self):
        expr = experiment.phase_queries(180)["producer_wait_band_per_second"]
        self.assertIn('process_name="md-producer"', expr)
        high, low = expr.split(" - ")
        self.assertIn('le="1e+07"', high)
        self.assertIn('le="1e+06"', low)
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


class ObservationTests(unittest.TestCase):
    ENOUGH = [9000, 9000, 9000]

    def test_too_few_samples_is_not_evidence(self):
        # First 1 tick/s run: ~180 samples per phase, so a p99 rests on ~2.
        self.assertEqual(experiment.signal_observation([2.84, 4.38, 0.63], [180, 180, 180]),
                         "insufficient_samples")

    def test_contention_overshoot_rises(self):
        # 48 ticks/s contention run: 0.93 -> 4.67 -> 0.80 ms.
        self.assertEqual(experiment.signal_observation([0.93, 4.67, 0.80], self.ENOUGH),
                         "rose_and_recovered")

    def test_small_relative_rise_above_noise_counts(self):
        # Kernel 1-10 ms band: +25% against <1% baseline-to-recovery noise.
        self.assertEqual(experiment.signal_observation([52.49, 65.53, 52.81], self.ENOUGH),
                         "rose_and_recovered")

    def test_fall_is_reported(self):
        self.assertEqual(experiment.signal_observation([53.42, 44.62, 53.14], self.ENOUGH),
                         "fell_and_recovered")

    def test_change_within_noise_is_no_clear_effect(self):
        # 0.3 CPU limit: overshoot 0.97 -> 0.97 -> 1.22 ms.
        self.assertEqual(experiment.signal_observation([0.97, 0.97, 1.22], self.ENOUGH),
                         "no_clear_effect")

    def test_signal_appearing_from_zero(self):
        # Throttling: >50 ms intervals 0 -> 1.19 -> 0 per second.
        self.assertEqual(experiment.signal_observation([0.0, 1.19, 0.0], self.ENOUGH),
                         "rose_and_recovered")

    def test_missing_values(self):
        self.assertEqual(experiment.signal_observation([1.0, None, 1.0], self.ENOUGH),
                         "insufficient_samples")
        self.assertEqual(experiment.signal_observation([1.0, 4.0, 1.0], [9000, None, 9000]),
                         "insufficient_samples")


class ThrottlingTests(unittest.TestCase):

    def test_delta_per_phase(self):
        before = {"nr_periods": 100, "nr_throttled": 10, "throttled_usec": 50_000, "usage_usec": 1_000_000}
        after = {"nr_periods": 1900, "nr_throttled": 910, "throttled_usec": 9_050_000, "usage_usec": 19_000_000}
        delta = experiment.throttling_delta(before, after, 180)
        self.assertEqual(delta["throttled_periods"], 900)
        self.assertEqual(delta["throttled_ratio"], 0.5)
        self.assertEqual(delta["throttled_ms_per_second"], 50.0)
        self.assertEqual(delta["cpu_ms_per_second"], 100.0)

    def test_unavailable_cgroup(self):
        self.assertIsNone(experiment.throttling_delta(None, {}, 180))


if __name__ == "__main__":
    unittest.main()
