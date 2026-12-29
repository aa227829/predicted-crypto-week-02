"""Unit tests for bot.py (stdlib unittest, no network, no API key).

Run: python3 -m unittest discover -s tests -v
Covers the moving-average signal (warm-up, flat, trends, band edges),
quantity rounding, tag shape, state persistence, and the fill-polling
logic against a scripted fake client.
"""

from pathlib import Path
import json
import tempfile
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402


def _closes(flat=8, tail=4, tail_value=100.0):
    return [100.0] * flat + [tail_value] * tail


class TestSignal(unittest.TestCase):
    def test_needs_twelve_closes(self):
        self.assertIsNone(bot.ma_signal([100.0] * 11))
        self.assertIsNone(bot.ma_signal([]))

    def test_flat_series_is_zero(self):
        self.assertEqual(bot.ma_signal(_closes()), 0)

    def test_rising_tail_is_long(self):
        self.assertEqual(bot.ma_signal(_closes(tail_value=101.0)), 1)

    def test_falling_tail_is_short_signal(self):
        self.assertEqual(bot.ma_signal(_closes(tail_value=99.0)), -1)

    def test_move_inside_band_is_zero(self):
        # 0.2% fast/slow gap, under the 0.4% band.
        self.assertEqual(bot.ma_signal(_closes(tail_value=100.3)), 0)

    def test_move_over_band_fires(self):
        # fast 100.7, slow (8*100 + 4*100.7)/12 = 100.2333: gap 0.466%.
        self.assertEqual(bot.ma_signal(_closes(tail_value=100.7)), 1)


class TestRounding(unittest.TestCase):
    def test_rounds_down(self):
        self.assertEqual(bot.round_down(1.239), "1.23")
        self.assertEqual(bot.round_down(1.2), "1.20")
        self.assertEqual(bot.round_down(0.009), "0.00")

    def test_exact_values_unchanged(self):
        self.assertEqual(bot.round_down(2.5), "2.50")


class TestTags(unittest.TestCase):
    def test_shape_and_sequence(self):
        st = bot.State()
        first = bot.make_tag(st, "abcdef12")
        second = bot.make_tag(st, "abcdef12")
        self.assertEqual(first, "mf1.abcdef12.1")
        self.assertEqual(second, "mf1.abcdef12.2")
        self.assertRegex(first, r"^mf1\.[0-9a-f]{8}\.\d+$")


class TestState(unittest.TestCase):
    def _sample(self):
        return bot.State(
            history={"ETH-PERP.HYPERLIQUID": [3.0, 4.0]},
            history_ts={"ETH-PERP.HYPERLIQUID": 456.0},
            tag_seq=7, fills=3, fees_total=1.25, start_equity=100000.0)

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "state.json")
            store = bot.StateStore(path)
            store.data = self._sample()
            store.save()
            loaded = bot.StateStore(path).data
        self.assertEqual(loaded.tag_seq, 7)
        self.assertEqual(loaded.fills, 3)
        self.assertAlmostEqual(loaded.fees_total, 1.25)
        self.assertEqual(loaded.history["ETH-PERP.HYPERLIQUID"], [3.0, 4.0])
        self.assertEqual(loaded.history_ts["ETH-PERP.HYPERLIQUID"], 456.0)

    def test_missing_file_starts_empty(self):
        with tempfile.TemporaryDirectory() as td:
            back = bot.StateStore(Path(td, "nope.json")).data
        self.assertFalse(back.tag_seq)
        self.assertFalse(back.fills)


class ScriptedClient:
    """A fake client that fills on the second poll."""

    def __init__(self):
        self.calls = 0

    def find_order(self, tag):
        self.calls += 1
        pending = {"client_order_id": tag, "status": "accepted",
                   "filled_qty": "0", "fees": "0"}
        done = {"client_order_id": tag, "status": "filled",
                "filled_qty": "0.5", "fees": "0.75",
                "avg_fill_price": "90000"}
        return done if self.calls >= 2 else pending


class TestPolling(unittest.TestCase):
    def test_poll_waits_for_the_fill(self):
        client = ScriptedClient()
        order = bot.wait_for_fill(client, "mf1.abcdef12.1", tries=5, delay=0)
        self.assertTrue(order is not None)
        self.assertEqual(order.get("filled_qty"), "0.5")
        self.assertEqual(2, client.calls)

    def test_poll_gives_up_on_cancel(self):
        class DeadClient:
            def find_order(self, tag):
                return {"client_order_id": tag, "status": "cancelled",
                        "filled_qty": "0", "fees": "0"}
        self.assertIsNone(bot.wait_for_fill(DeadClient(), "mf1.abcdef12.9",
                                            tries=3, delay=0))

    def test_fill_accounting(self):
        st = bot.State()
        bot.note_fill(st, {"filled_qty": "0.5", "fees": "0.75"})
        self.assertEqual(st.fills, 1)
        self.assertAlmostEqual(st.fees_total, 0.75)
        bot.note_fill(st, {"filled_qty": "0", "fees": "9"})
        self.assertEqual(st.fills, 1)


class TestSettings(unittest.TestCase):
    def test_defaults_without_a_file(self):
        cfg = bot.Settings.load(Path("/nonexistent/config.json"))
        self.assertEqual(cfg.symbols[0], "BTC-PERP.HYPERLIQUID")
        self.assertAlmostEqual(cfg.max_pos_frac, 0.10)

    def test_file_values_win(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "config.json")
            path.write_text(json.dumps(
                {"symbols": ["ETH-PERP.HYPERLIQUID"], "max_pos_frac": 0.05}))
            cfg = bot.Settings.load(path)
        self.assertAlmostEqual(cfg.max_pos_frac, 0.05)
        self.assertEqual(cfg.symbols, ["ETH-PERP.HYPERLIQUID"])

    def test_bad_commit8_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "commit8.txt").write_text("zzzzzzzz")
            cfg = bot.Settings()
            self.assertEqual("00000000", bot.read_commit8(repo, cfg))


if __name__ == "__main__":
    unittest.main()
