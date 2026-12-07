"""Synthetic sample-series tests for guardian triggers (a)-(d)."""

from __future__ import annotations

import unittest

import guardian
from guardian import GIB, MIB, GuardianConfig, Sample, TriggerEvaluator


def make_sample(
    t: float,
    mem_avail_gib: float = 40.0,
    swap_used_mib: float = 0.0,
    pswpout: int = 0,
) -> Sample:
    return Sample(
        mono_ts=t,
        wall_ts=1_700_000_000.0 + t,
        mem_available_bytes=int(mem_avail_gib * GIB),
        swap_used_bytes=int(swap_used_mib * MIB),
        pswpout_pages=pswpout,
    )


class TestTriggerEvaluator(unittest.TestCase):
    def test_normal_operation_never_triggers(self) -> None:
        ev = TriggerEvaluator(GuardianConfig())
        for i in range(60):  # 3 seconds at 50ms
            t = i * 0.05
            # Gentle fluctuation within safe bounds
            mem = 45.0 - 0.05 * (i % 5)
            swap = 10.0 + 0.02 * i  # +1.2 MiB total < +2 MiB
            pswp = i * 5  # 100 pages/s < 512 pages/s
            dec = ev.evaluate(make_sample(t, mem_avail_gib=mem, swap_used_mib=swap, pswpout=pswp))
            self.assertFalse(dec.triggered, f"Unexpected trigger at step {i}: {dec.reasons}")
            self.assertFalse(dec.latched)

    def test_slow_swap_creep_triggers_at_2mib(self) -> None:
        """Gradual swap creep of 0.1 MiB per 50ms sample triggers at +2.0 MiB."""
        ev = TriggerEvaluator(GuardianConfig())
        triggered_step = None
        for i in range(30):
            t = i * 0.05
            swap = 5.0 + 0.1 * i
            dec = ev.evaluate(make_sample(t, mem_avail_gib=56.0, swap_used_mib=swap))
            if dec.newly_triggered:
                triggered_step = i
                self.assertTrue(any("swap_delta_exceeded" in r for r in dec.reasons))
                break
        self.assertEqual(triggered_step, 20)  # 20 * 0.1 MiB = 2.0 MiB

    def test_sudden_swap_burst_triggers_immediately_single_sample(self) -> None:
        """Single-sample burst >= +2 MiB triggers immediately with no multi-sample delay."""
        ev = TriggerEvaluator(GuardianConfig())
        dec0 = ev.evaluate(make_sample(0.0, mem_avail_gib=56.0, swap_used_mib=0.0))
        self.assertFalse(dec0.triggered)

        dec1 = ev.evaluate(make_sample(0.05, mem_avail_gib=56.0, swap_used_mib=2.5))
        self.assertTrue(dec1.triggered)
        self.assertTrue(dec1.newly_triggered)
        self.assertTrue(dec1.latched)
        self.assertTrue(any("swap_delta_exceeded" in r for r in dec1.reasons))

    def test_sticky_swap_non_zero_baseline_and_latch_behavior(self) -> None:
        """With 500 MiB baseline sticky swap, +1.5 MiB is safe, +2.0 MiB triggers and latches."""
        ev = TriggerEvaluator(GuardianConfig())
        self.assertFalse(ev.evaluate(make_sample(0.0, swap_used_mib=500.0)).triggered)
        self.assertFalse(ev.evaluate(make_sample(0.05, swap_used_mib=501.5)).triggered)

        dec_fire = ev.evaluate(make_sample(0.10, swap_used_mib=502.0))
        self.assertTrue(dec_fire.triggered)
        self.assertTrue(dec_fire.newly_triggered)
        self.assertTrue(dec_fire.latched)

        # Subsequent sample remains latched, newly_triggered is False (no re-trigger loop)
        dec_after = ev.evaluate(make_sample(0.15, swap_used_mib=502.0))
        self.assertTrue(dec_after.latched)
        self.assertFalse(dec_after.newly_triggered)

        # Even if swap hypothetically dropped, latch remains True
        dec_recovered = ev.evaluate(make_sample(0.20, swap_used_mib=500.0))
        self.assertTrue(dec_recovered.latched)
        self.assertFalse(dec_recovered.newly_triggered)

    def test_pswpout_burst_triggers_at_512_pages_in_1s(self) -> None:
        """Trigger (b): >= 512 pswpout pages within last 1 second."""
        ev = TriggerEvaluator(GuardianConfig())
        self.assertFalse(ev.evaluate(make_sample(0.0, pswpout=1000)).triggered)
        self.assertFalse(ev.evaluate(make_sample(0.5, pswpout=1511)).triggered)  # +511 < 512

        dec = ev.evaluate(make_sample(0.95, pswpout=1512))  # +512 within 0.95s
        self.assertTrue(dec.newly_triggered)
        self.assertTrue(any("pswpout_rate_exceeded" in r for r in dec.reasons))

    def test_pswpout_window_ages_out_after_1s(self) -> None:
        """Pages swapped out > 1s ago age out and do not cause false trigger."""
        ev = TriggerEvaluator(GuardianConfig())
        self.assertFalse(ev.evaluate(make_sample(0.0, pswpout=0)).triggered)
        self.assertFalse(ev.evaluate(make_sample(0.1, pswpout=400)).triggered)
        self.assertFalse(ev.evaluate(make_sample(0.6, pswpout=400)).triggered)
        # At t=1.2, t=0.0 and t=0.1 are > 1.0s old; window starts at t=0.6 (400).
        # Adding 300 more -> delta in last 1s is 300 (< 512).
        dec = ev.evaluate(make_sample(1.2, pswpout=700))
        self.assertFalse(dec.triggered)
        self.assertEqual(dec.metrics["pswpout_1s_pages"], 300)

    def test_mem_available_floor_trigger_c(self) -> None:
        """Trigger (c): MemAvailable < 20 GiB triggers; == 20 GiB does not."""
        ev = TriggerEvaluator(GuardianConfig())
        self.assertFalse(ev.evaluate(make_sample(0.0, mem_avail_gib=20.0)).triggered)
        dec = ev.evaluate(make_sample(0.05, mem_avail_gib=19.99))
        self.assertTrue(dec.newly_triggered)
        self.assertTrue(any("mem_available_below_floor" in r for r in dec.reasons))

    def test_6gib_per_sec_ramp_triggers_predictive_before_20gib_floor(self) -> None:
        """Engine startup ~6 GiB/s ramp from 32 GiB triggers (d) well above 20 GiB."""
        ev = TriggerEvaluator(GuardianConfig())
        # 2 seconds of flat baseline at 32 GiB
        for i in range(40):
            dec = ev.evaluate(make_sample(i * 0.05, mem_avail_gib=32.0))
            self.assertFalse(dec.triggered)

        # Ramp down at 6.0 GiB/s starting at t = 2.0s
        trigger_mem_gib = None
        trigger_reasons: list[str] = []
        for j in range(1, 50):
            t = 2.0 + j * 0.05
            mem = 32.0 - 6.0 * (j * 0.05)
            dec = ev.evaluate(make_sample(t, mem_avail_gib=mem))
            if dec.newly_triggered:
                trigger_mem_gib = mem
                trigger_reasons = dec.reasons
                break

        self.assertIsNotNone(trigger_mem_gib, "Expected predictive trigger to fire on 6 GiB/s ramp")
        assert trigger_mem_gib is not None
        # Must fire well BEFORE hitting the 20 GiB hard floor!
        self.assertGreater(trigger_mem_gib, 20.0)
        self.assertTrue(
            any("mem_available_predicted_breach" in r for r in trigger_reasons),
            f"Expected predictive trigger reason, got {trigger_reasons}",
        )

    def test_predictive_trigger_non_trigger_for_gentle_drop_and_jitter(self) -> None:
        """Gentle drop (0.5 GiB/s from 30 GiB) and single-sample jitter do not trigger (d)."""
        ev = TriggerEvaluator(GuardianConfig())
        # 2s of gentle 0.5 GiB/s drop: ends at 29 GiB, predicted in 2s = 28 GiB >= 17 GiB
        for i in range(41):
            t = i * 0.05
            mem = 30.0 - 0.5 * t
            if i == 25:
                mem -= 0.5  # single-sample 512 MiB jitter dip
            dec = ev.evaluate(make_sample(t, mem_avail_gib=mem))
            self.assertFalse(dec.triggered, f"False trigger at i={i}: {dec.reasons}")

    def test_predictive_trigger_does_not_fire_when_rising(self) -> None:
        ev = TriggerEvaluator(GuardianConfig())
        for i in range(40):
            t = i * 0.05
            mem = 21.0 + 1.0 * t
            dec = ev.evaluate(make_sample(t, mem_avail_gib=mem))
            self.assertFalse(dec.triggered)


if __name__ == "__main__":
    unittest.main()
