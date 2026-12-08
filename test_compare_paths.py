"""compare_paths math tests — synthetic arrivals, offline."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "gateway_trial"))
import compare_paths as cp


def row(mid, path, arrived, discord=None, event="create", chan="111",
        outcome="fired"):
    return {"mid": mid, "path": path, "arrived_at": arrived,
            "discord_ts": discord, "event": event, "channel_id": chan,
            "outcome": outcome, "room": "R"}


class CompareTests(unittest.TestCase):
    def test_latency_deltas_and_one_sided(self):
        rows = [
            row("1", "gateway", 100.10, 100.00),
            row("1", "extension", 100.40, 100.00),
            row("2", "gateway", 200.05, 200.00),
            row("2", "extension", 200.25, 200.00),
            row("3", "gateway", 300.10, 300.00),          # gw only
            row("4", "extension", 400.50, 400.00),        # ext only
            row("1", "gateway", 100.60, 100.00, event="update"),
            row("5", "gateway", 500.00, None, event="delete"),
        ]
        rep = cp.compute_report(rows, [])
        self.assertEqual(rep["messages"]["both"], 2)
        self.assertEqual(rep["messages"]["gateway_only"], 1)
        self.assertEqual(rep["messages"]["extension_only"], 1)
        d = rep["latency_ms"]["gateway_minus_extension"]
        self.assertEqual(d["n"], 2)
        self.assertAlmostEqual(d["median"], -300.0, places=0)
        # nearest-rank median of [100ms, 50ms] is the 1st rank: 50ms
        self.assertAlmostEqual(
            rep["latency_ms"]["gateway_vs_discord"]["median"], 50.0,
            places=0)
        self.assertEqual(rep["edits"]["gateway_updates"], 1)
        self.assertEqual(rep["edits"]["gateway_deletes"], 1)
        self.assertEqual(rep["channels"]["111"]["both"], 2)

    def test_percentile_nearest_rank(self):
        self.assertEqual(cp.percentile([1, 2, 3, 4], 50), 2)
        self.assertEqual(cp.percentile([1, 2, 3, 4], 100), 4)
        self.assertIsNone(cp.percentile([], 95))

    def test_failover_window_detected(self):
        rows = [row("1", "gateway", 100.0), row("1", "extension", 100.2),
                row("2", "extension", 200.0), row("3", "extension", 300.0),
                row("4", "gateway", 400.0), row("4", "extension", 400.2)]
        windows = cp.failover_windows(rows, gap_s=120)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["extension_arrivals"], 3)
        self.assertAlmostEqual(windows[0]["seconds"], 300.0)

    def test_downtime_pairing(self):
        events = [{"event": "disconnect", "wall": 100.0},
                  {"event": "ready", "wall": 160.0},
                  {"event": "disconnect", "wall": 200.0},
                  {"event": "resumed", "wall": 230.0}]
        d = cp.downtime_from_events(events)
        self.assertEqual(d["disconnects"], 2)
        self.assertEqual(d["total_s"], 90.0)
        self.assertEqual(d["longest_s"], 60.0)

    def test_render_has_sections(self):
        rep = cp.compute_report([row("1", "gateway", 100.1, 100.0),
                                 row("1", "extension", 100.4, 100.0)], [])
        md = cp.render_markdown(rep)
        for needle in ("Messages", "Latency", "Failover", "Per channel"):
            self.assertIn(needle, md)


if __name__ == "__main__":
    unittest.main()
