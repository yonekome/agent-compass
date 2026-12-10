import unittest

from agent_compass.measurement import (
    Evidence,
    Reading,
    UNAVAILABLE,
    Usage,
    antigravity_quotas,
    antigravity_tokens,
    codex_quotas,
    codex_tokens,
    measured,
    usage_delta,
)


def codex_event(**totals):
    return {
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"total_token_usage": totals}},
    }


class TokenTests(unittest.TestCase):
    def test_codex_cached_and_reasoning_are_not_added_twice(self):
        usage = codex_tokens(codex_event(
            input_tokens=100, cached_input_tokens=75,
            output_tokens=20, reasoning_output_tokens=8,
        ))
        self.assertEqual(usage.uncached_input, measured(25))
        self.assertEqual(usage.cached_input, measured(75))
        self.assertEqual(usage.reasoning_output, measured(8))
        self.assertEqual(usage.uncached_input_plus_output, measured(45))

    def test_codex_ignores_other_events_and_preserves_missing_counters(self):
        self.assertIsNone(codex_tokens({"type": "session_meta"}))
        self.assertIsNone(codex_tokens({"type": "event_msg", "payload": {"type": "token_count"}}))
        usage = codex_tokens(codex_event(input_tokens=100, output_tokens=0))
        self.assertEqual(usage.uncached_input, UNAVAILABLE)
        self.assertEqual(usage.output, measured(0))
        self.assertEqual(usage.uncached_input_plus_output, UNAVAILABLE)
        self.assertEqual(
            codex_tokens(codex_event(input_tokens=4, cached_input_tokens=5)).uncached_input,
            UNAVAILABLE,
        )

    def test_antigravity_deltas_for_resident_turn(self):
        before = antigravity_tokens({
            "usage": {"input_tokens": 9700, "output_tokens": 135, "cache_read_tokens": 0},
            "num_turns": 1,
            "duration_seconds": 1.93,
        })
        after = antigravity_tokens({
            "usage": {"input_tokens": 11700, "output_tokens": 313, "cache_read_tokens": 7754},
            "num_turns": 2,
            "duration_seconds": 4.65,
        })
        turn = usage_delta(before, after)
        self.assertEqual(turn.uncached_input_plus_output, measured(2178))
        self.assertEqual(turn.cached_input, measured(7754))
        self.assertEqual(turn.turns, measured(1))
        self.assertAlmostEqual(turn.duration_seconds.value, 2.72)

    def test_counter_regression_invalidates_snapshot_pair(self):
        before = antigravity_tokens({"usage": {"input_tokens": 50, "output_tokens": 2}})
        after = antigravity_tokens({"usage": {"input_tokens": 10, "output_tokens": 5}})
        self.assertEqual(usage_delta(before, after), Usage(UNAVAILABLE, UNAVAILABLE, UNAVAILABLE))

    def test_estimate_propagates_and_missing_baseline_stays_missing(self):
        before = Usage(measured(1), UNAVAILABLE, measured(1))
        after = Usage(Reading(4, Evidence.ESTIMATED), measured(7), measured(2))
        delta = usage_delta(before, after)
        self.assertEqual(delta.cached_input, UNAVAILABLE)
        self.assertEqual(delta.uncached_input_plus_output, Reading(4, Evidence.ESTIMATED))

    def test_invalid_antigravity_values_are_unavailable(self):
        usage = antigravity_tokens({
            "usage": {"input_tokens": True, "output_tokens": -1, "cache_read_tokens": 1.5},
            "num_turns": "2",
            "duration_seconds": float("nan"),
        })
        self.assertEqual(usage, Usage(UNAVAILABLE, UNAVAILABLE, UNAVAILABLE))


class QuotaTests(unittest.TestCase):
    def test_codex_windows_keep_precision_and_reset_times(self):
        quotas = codex_quotas({"result": {"rateLimits": {
            "primary": {"windowDurationMins": 300, "usedPercent": 12.345, "resetsAt": 1700000000},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 100},
        }}})
        self.assertAlmostEqual(quotas[300].remaining_fraction.value, 0.87655)
        self.assertEqual(quotas[300].resets_at, 1700000000)
        self.assertEqual(quotas[10080].remaining_fraction, measured(0))

    def test_antigravity_extracts_only_allowlisted_fields(self):
        quotas = antigravity_quotas({"command": {"data": {"groups": [
            {"id": "synthetic-account-id", "buckets": [
                {"remaining_fraction": 0.987654321, "reset_id": "synthetic-secret"},
                {"remaining_fraction": False},
                {"remaining_fraction": 0},
            ]},
        ]}}})
        self.assertEqual([quota.remaining_fraction for quota in quotas], [
            measured(0.987654321), UNAVAILABLE, measured(0),
        ])
        self.assertNotIn("synthetic", repr(quotas))

    def test_unexpected_envelopes(self):
        self.assertEqual(codex_quotas({"result": {"rateLimits": None}}), {})
        self.assertEqual(antigravity_quotas({"command": {"data": []}}), ())
