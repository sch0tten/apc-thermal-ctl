"""Unit tests for thermal_ctl.strategies.Hysteresis.

Covers the four guardrails the strategy is responsible for:
  1. Plain hysteresis (on_at / off_at deadband).
  2. Min-dwell relay protection.
  3. Soak engage / release.
  4. Soak min-samples gate (don't engage soak on cold-start with thin data).

The strategy is pure: state is supplied by the caller (the controller),
so the tests don't need any I/O fixtures.
"""
import unittest

from thermal_ctl.strategies import Hysteresis


def samples(now, *temps_at_offsets):
    """Build a list of (timestamp, temp) tuples ending at ``now``.

    Each pair is (offset_seconds_in_past, temp). Useful for shaping a soak
    window: ``samples(1000, (0, 70), (60, 70), (120, 70))`` is three
    readings of 70°C taken now, 60s ago, and 120s ago.
    """
    return [(now - off, t) for off, t in temps_at_offsets]


class HysteresisDeadbandTest(unittest.TestCase):
    """Plain on_at / off_at — soak guard disabled."""

    def setUp(self):
        self.strat = Hysteresis(on_at=70, off_at=65, min_dwell_sec=0)

    def test_below_off_when_off_is_noop(self):
        d = self.strat.decide(temp=60, samples=[], current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")

    def test_above_on_when_off_engages(self):
        d = self.strat.decide(temp=72, samples=[], current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "on")

    def test_in_deadband_when_off_is_noop(self):
        d = self.strat.decide(temp=68, samples=[], current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")

    def test_in_deadband_when_on_is_noop(self):
        d = self.strat.decide(temp=68, samples=[], current_state="on",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")

    def test_below_off_when_on_disengages(self):
        d = self.strat.decide(temp=64, samples=[], current_state="on",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "off")

    def test_at_on_at_boundary_engages(self):
        # >= is the documented contract (README + code use temp >= on_at).
        d = self.strat.decide(temp=70, samples=[], current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "on")

    def test_at_off_at_boundary_disengages(self):
        d = self.strat.decide(temp=65, samples=[], current_state="on",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "off")

    def test_already_on_above_on_at_is_noop(self):
        d = self.strat.decide(temp=85, samples=[], current_state="on",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")


class MinDwellTest(unittest.TestCase):

    def setUp(self):
        self.strat = Hysteresis(on_at=70, off_at=65, min_dwell_sec=300)

    def test_min_dwell_blocks_immediate_disengage(self):
        # Just turned on 30s ago; even though temp dropped, hold.
        d = self.strat.decide(temp=60, samples=[], current_state="on",
                              last_change_ts=970, now=1000)
        self.assertEqual(d.action, "noop")
        self.assertIn("min-dwell", d.reason)

    def test_min_dwell_allows_after_window(self):
        # Last change > 300s ago: free to disengage.
        d = self.strat.decide(temp=60, samples=[], current_state="on",
                              last_change_ts=600, now=1000)
        self.assertEqual(d.action, "off")

    def test_min_dwell_with_zero_last_change_is_unblocked(self):
        # last_change_ts == 0 means "never changed" — don't gate first action.
        d = self.strat.decide(temp=72, samples=[], current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "on")

    def test_min_dwell_trumps_soak_engage(self):
        # Even if soak says we should engage, min-dwell wins (it's checked
        # first). This is intentional: relay protection is the harder
        # constraint.
        s = Hysteresis(on_at=70, off_at=65, min_dwell_sec=300,
                       soak_window_sec=600, soak_temp=67,
                       soak_release_temp=60, soak_min_samples=3)
        # 5 samples around 68°C, well over soak_temp.
        ss = samples(1000, (0, 68), (60, 68), (120, 68), (180, 68), (240, 68))
        d = s.decide(temp=68, samples=ss, current_state="off",
                     last_change_ts=970, now=1000)
        self.assertEqual(d.action, "noop")
        self.assertIn("min-dwell", d.reason)


class SoakGuardTest(unittest.TestCase):

    def setUp(self):
        self.strat = Hysteresis(
            on_at=70, off_at=65, min_dwell_sec=0,
            soak_window_sec=600, soak_temp=67, soak_release_temp=60,
            soak_min_samples=3,
        )

    def test_soak_engages_when_window_mean_exceeds_threshold(self):
        # Five samples averaging 68°C — instantaneous in deadband, but soak.
        ss = samples(1000, (0, 68), (60, 68), (120, 68), (180, 68), (240, 68))
        d = self.strat.decide(temp=68, samples=ss, current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "on")
        self.assertIn("soak", d.reason)

    def test_soak_does_not_engage_if_already_on(self):
        ss = samples(1000, (0, 68), (60, 68), (120, 68))
        d = self.strat.decide(temp=68, samples=ss, current_state="on",
                              last_change_ts=0, now=1000)
        # In deadband + already on → noop, not a redundant 'on'.
        self.assertEqual(d.action, "noop")

    def test_soak_release_requires_both_conditions(self):
        # Window mean below release temp BUT instantaneous still above off_at:
        # do not release (belt-and-braces).
        ss = samples(1000, (0, 58), (60, 58), (120, 58))
        d = self.strat.decide(temp=66, samples=ss, current_state="on",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")

    def test_soak_release_fires_when_both_conditions_met(self):
        ss = samples(1000, (0, 58), (60, 58), (120, 58))
        d = self.strat.decide(temp=64, samples=ss, current_state="on",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "off")
        self.assertIn("soak release", d.reason)

    def test_soak_skipped_with_too_few_samples(self):
        # Only 2 samples; soak_min_samples=3. Falls through to plain hysteresis,
        # which is in the deadband → noop.
        ss = samples(1000, (0, 68), (60, 68))
        d = self.strat.decide(temp=68, samples=ss, current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")

    def test_soak_window_excludes_old_samples(self):
        # 3 fresh samples at 60°C (cool) plus 5 ancient samples at 75°C from
        # 2 hours ago. Window is 600s, so only the cool ones count.
        ss = samples(1000,
                     (0, 60), (60, 60), (120, 60),
                     (7200, 75), (7260, 75), (7320, 75), (7380, 75), (7440, 75))
        d = self.strat.decide(temp=60, samples=ss, current_state="off",
                              last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")

    def test_soak_disabled_when_window_zero(self):
        s = Hysteresis(on_at=70, off_at=65, min_dwell_sec=0,
                       soak_window_sec=0, soak_temp=67)
        # Many soak-worthy samples but soak guard is off — plain hysteresis.
        ss = samples(1000, (0, 68), (60, 68), (120, 68), (180, 68))
        d = s.decide(temp=68, samples=ss, current_state="off",
                     last_change_ts=0, now=1000)
        self.assertEqual(d.action, "noop")


if __name__ == "__main__":
    unittest.main()
