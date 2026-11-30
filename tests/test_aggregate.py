import csv
import json
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aggregate import _price_table, aggregate, write_outputs


class AggregatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_data(self, run_id, provider="p", plan="small", quick=False, cpu="CPU A", nproc=2, reps=None, start="2026-01-01T00:00:00Z"):
        folder = self.root / run_id
        folder.mkdir()
        meta = {"run_id": run_id, "provider": provider, "plan": plan, "region": "r",
                "start_utc": start, "end_utc": "2026-01-01T00:30:00Z", "quick": quick,
                "nproc": nproc, "mem_total_kib": 1024, "cpu_model": cpu,
                "contention": {"mean_steal": 1.0, "p95_steal": 3.0, "mean_idle": 90.0},
                "sustained": {"duration_seconds": 120 if quick else 1200, "tail_seconds": 30 if quick else 300}}
        records = reps or []
        (folder / "meta.json").write_text(json.dumps(meta))
        (folder / "summary.json").write_text(json.dumps(records))

    @staticmethod
    def rec(test, rep, metric, value, status="ok", end=None, error=None):
        return {"test": test, "repetition": rep, "status": status,
                "start_utc": "2026-01-01T00:00:00Z", "end_utc": end or "2026-01-01T00:01:00Z",
                "duration_seconds": 1, "metrics": {metric: value} if status == "ok" else {}, "error": error}

    def test_vm_hierarchical_median_and_plan_hardware(self):
        # First VM has three reps (median 100); second has one (1000).
        # A pooled repetition median would be 100 and hide VM balance; VM median is 550.
        self.run_data("a", reps=[self.rec("pgbench", i, "tps", v) for i, v in enumerate([1, 100, 1000], 1)])
        self.run_data("b", cpu="CPU B", nproc=4, reps=[self.rec("pgbench", 1, "tps", 1000)])
        result = aggregate(self.root)
        group = next(g for g in result["groups"] if g["test"] == "pgbench")
        self.assertEqual(group["n_vms"], 2)
        self.assertEqual(group["median"], 550)
        stats = result["plan_stats"][0]
        self.assertTrue(stats["unequal_nproc"])
        self.assertTrue(stats["mixed_cpu_models"])
        self.assertEqual(len(stats["vm_contention"]), 2)

    def test_kernel_walltime_inverted_per_repetition_before_vm_aggregation(self):
        # Per-run throughput values: 3600 and 1800 builds/hour => median 2700.
        self.run_data("a", reps=[self.rec("kernel_compile", 1, "wall_seconds", 1),
                                  self.rec("kernel_compile", 2, "wall_seconds", 2)])
        result = aggregate(self.root, {("p", "small"): 9.0})
        group = next(g for g in result["groups"] if g["test"] == "kernel_compile" and g["metric"] == "builds_per_hour")
        self.assertEqual(group["median"], 2700)
        self.assertEqual(group["throughput_per_eur"], 300)
        # Cost is derived from the VM's median builds/hour score.
        expected = 9 / (730 * 2700) * 1000
        self.assertAlmostEqual(group["eur_per_1000_builds_median"], expected)
        self.assertEqual(len(group["vm_scores"]), 1)
        self.assertEqual(group["vm_scores"][0]["throughput_per_eur"], 300)
        self.assertEqual(group["vm_scores"][0]["n_repetitions"], 2)
        raw = next(g for g in result["groups"] if g["test"] == "kernel_compile" and g["metric"] == "wall_seconds")
        self.assertEqual(raw["median"], 1.5)
        self.assertEqual(raw["n_vms"], 1)
        self.assertEqual(raw["vm_scores"][0]["n_repetitions"], 2)
        self.assertEqual(result["failed_runs"], [])

    def test_kernel_cost_uses_group_median_and_inverse_extrema_for_even_vm_count(self):
        self.run_data("a", reps=[self.rec("kernel_compile", 1, "wall_seconds", 1),
                                  self.rec("kernel_compile", 2, "wall_seconds", 2)])
        self.run_data("b", reps=[self.rec("kernel_compile", 1, "wall_seconds", 2),
                                  self.rec("kernel_compile", 2, "wall_seconds", 4)])
        price = 9.0
        group = next(g for g in aggregate(self.root, {("p", "small"): price})["groups"]
                     if g["test"] == "kernel_compile" and g["metric"] == "builds_per_hour")
        expected = price / (730 * 2025) * 1000
        self.assertEqual(group["n_vms"], 2)
        self.assertAlmostEqual(group["median"], 2025)
        self.assertAlmostEqual(group["eur_per_1000_builds_median"], expected)
        self.assertAlmostEqual(group["eur_per_1000_builds_min"], price / (730 * 2700) * 1000)
        self.assertAlmostEqual(group["eur_per_1000_builds_max"], price / (730 * 1350) * 1000)
        self.assertNotAlmostEqual(expected, (price / (730 * 2700) * 1000 + price / (730 * 1350) * 1000) / 2)
        self.assertEqual([v["throughput_per_eur"] for v in group["vm_scores"]], [300, 150])

    def test_failed_repetitions_are_reported_without_zero_score(self):
        self.run_data("a", reps=[self.rec("pgbench", 1, "tps", 0, status="error", error="failed")])
        result = aggregate(self.root)
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["failed_runs"][0]["reason"], "no measured test succeeded")

    def test_quick_and_full_runs_are_separate_groups(self):
        self.run_data("a", quick=True, reps=[self.rec("pgbench", 1, "tps", 5)])
        self.run_data("b", quick=False, reps=[self.rec("pgbench", 1, "tps", 50)])
        groups = [g for g in aggregate(self.root)["groups"] if g["test"] == "pgbench"]
        self.assertEqual({g["quick"] for g in groups}, {True, False})
        self.assertEqual(sorted(g["median"] for g in groups), [5, 50])

    def test_aws_dotted_plans_and_credit_modes_remain_distinct(self):
        plans = ('c7i.xlarge', 't4g.xlarge', 't4g.xlarge-standard')
        for index, plan in enumerate(plans):
            self.run_data(str(index), provider='aws', plan=plan,
                          reps=[self.rec('pgbench', 1, 'tps', index + 1)])
        result = aggregate(self.root)
        self.assertEqual({g['plan'] for g in result['groups']}, set(plans))
        self.assertEqual({s['plan'] for s in result['plan_stats']}, set(plans))

    def test_multi_first_three_and_tail_sustained(self):
        records = [self.rec("seven_zip_multi", i, "mips", v,
                            end=f"2026-01-01T00:{i:02d}:00Z") for i, v in enumerate([100, 120, 110, 80, 70], 1)]
        self.run_data("a", quick=True, reps=records)
        meta = json.loads((self.root / "a" / "meta.json").read_text())
        meta["sustained"]["duration_seconds"] = 300
        (self.root / "a" / "meta.json").write_text(json.dumps(meta))
        group = next(g for g in aggregate(self.root)["groups"] if g["test"] == "seven_zip_multi")
        self.assertEqual(group["vm_scores"][0]["score"], 110)
        self.assertEqual(group["vm_scores"][0]["sustained_tail_median"], 70)
        self.assertAlmostEqual(group["vm_scores"][0]["drop_percent"], (110 - 70) / 110 * 100)
        self.assertAlmostEqual(group["sustained_drop_percent_median"], (110 - 70) / 110 * 100)
        plan = aggregate(self.root)["plan_stats"][0]
        self.assertEqual(plan["sustained_first_3_min_across_vms"], 110)
        self.assertEqual(plan["sustained_first_3_max_across_vms"], 110)

    def test_sustained_tail_ends_at_failed_last_iteration(self):
        records = [self.rec("seven_zip_multi", i, "mips", 100,
                            end=f"2026-01-01T00:0{i}:00Z") for i in (1, 2, 3)]
        records.append(self.rec("seven_zip_multi", 4, "mips", 0, status="error",
                                end="2026-01-01T00:06:00Z", error="timeout"))
        self.run_data("a", quick=True, reps=records)
        group = next(g for g in aggregate(self.root)["groups"] if g["test"] == "seven_zip_multi")
        self.assertEqual(group["median"], 100)
        self.assertIsNone(group["vm_scores"][0]["sustained_tail_median"])
        self.assertEqual(group["failed_repetitions"], 1)
        self.assertEqual(group["vm_scores"][0]["status"], "incomplete")

    def test_three_iterations_have_no_disjoint_sustained_tail(self):
        self.run_data("a", quick=True, reps=[self.rec("seven_zip_multi", i, "mips", 100,
                    end=f"2026-01-01T00:0{i}:00Z") for i in (1, 2, 3)])
        group = next(g for g in aggregate(self.root)["groups"] if g["test"] == "seven_zip_multi")
        self.assertEqual(group["sustained_incomplete_vms"], 1)
        self.assertIsNone(group["sustained_drop_percent_median"])
        self.assertEqual(group["vm_scores"][0]["reason"], "sustained tail is empty")

    def test_sustained_cutoff_uses_nominal_loop_end_and_excludes_overlap(self):
        records = [self.rec("seven_zip_multi", i, "mips", score,
                    end=f"2026-01-01T00:0{minute}:00Z")
                   for i, score, minute in [(1, 100, 1), (2, 100, 2), (3, 100, 3),
                                            (4, 80, 4), (5, 60, 5), (6, 10, 9)]]
        self.run_data("a", quick=True, reps=records)
        meta = json.loads((self.root / "a" / "meta.json").read_text())
        meta["sustained"].update({"duration_seconds": 300, "tail_seconds": 120,
                                  "loop_start_utc": "2026-01-01T00:00:00Z"})
        (self.root / "a" / "meta.json").write_text(json.dumps(meta))
        group = next(g for g in aggregate(self.root)["groups"] if g["test"] == "seven_zip_multi")
        # Iteration 3 overlaps the first three. Overrun iterations remain in the actual loop tail.
        self.assertEqual(group["vm_scores"][0]["sustained_tail_median"], 60)

    def test_sustained_incomplete_other_vm_blocks_group_drop_with_prices(self):
        good = [self.rec("seven_zip_multi", i, "mips", score,
                         end=f"2026-01-01T00:0{minute}:00Z")
                for i, score, minute in [(1, 100, 1), (2, 100, 2), (3, 100, 3),
                                         (4, 80, 4), (5, 60, 5), (6, 40, 6)]]
        self.run_data("good", reps=good)
        meta = json.loads((self.root / "good" / "meta.json").read_text())
        meta["sustained"].update({"duration_seconds": 300, "tail_seconds": 120,
                                  "loop_start_utc": "2026-01-01T00:00:00Z"})
        (self.root / "good" / "meta.json").write_text(json.dumps(meta))
        self.run_data("bad", reps=[self.rec("pgbench", 1, "tps", 10),
                    self.rec("seven_zip_multi", 1, "mips", 100),
                    self.rec("seven_zip_multi", 2, "mips", 0, status="error", error="timeout")])
        self.run_data("missing", reps=[self.rec("pgbench", 1, "tps", 20)])
        result = aggregate(self.root, {("p", "small"): 10})
        group = next(g for g in result["groups"] if g["test"] == "seven_zip_multi")
        self.assertEqual(group["n_vms"], 1)
        self.assertEqual(group["sustained_incomplete_vms"], 2)
        self.assertIsNone(group["sustained_drop_percent_median"])
        plan = result["plan_stats"][0]
        self.assertEqual(plan["sustained_incomplete_vms"], 2)
        self.assertIsNone(plan["sustained_first_3_median_across_vms"])
        self.assertEqual(len(plan["sustained_vm_results"]), 3)

    def test_incomplete_first_three_is_visible_and_invalidates_plan_aggregate(self):
        self.run_data("a", quick=True, reps=[self.rec("seven_zip_multi", 1, "mips", 100),
                    self.rec("seven_zip_multi", 2, "mips", 0, status="error", error="timeout"),
                    self.rec("seven_zip_multi", 4, "mips", 50)])
        result = aggregate(self.root)
        group = next(g for g in result["groups"] if g["test"] == "seven_zip_multi")
        self.assertEqual(group["sustained_incomplete_vms"], 1)
        self.assertIsNone(group["sustained_tail_median"])
        plan = result["plan_stats"][0]
        self.assertEqual(plan["sustained_incomplete_vms"], 1)
        self.assertEqual(len(plan["sustained_vm_results"]), 1)
        self.assertIsNone(plan["sustained_drop_percent_median_across_vms"])

    def test_sustained_uses_monotonic_anchors_despite_clock_jump(self):
        records = [self.rec("seven_zip_multi", i, "mips", score,
                           end="2025-12-31T00:00:00Z")
                   for i, score in enumerate([100, 110, 90, 80, 60], 1)]
        for row, ended in zip(records, [20, 40, 60, 100, 135]):
            row["end_monotonic"] = ended
        self.run_data("a", quick=True, reps=records)
        p = self.root / "a" / "meta.json"
        meta = json.loads(p.read_text())
        meta["sustained"].update(loop_start_monotonic=10)
        p.write_text(json.dumps(meta))
        result = aggregate(self.root)
        group = next(g for g in result["groups"] if g["test"] == "seven_zip_multi")
        self.assertEqual(group["sustained_tail_median"], 70)
        self.assertEqual(group["sustained_drop_percent_median"], 30)
        self.assertEqual(result["plan_stats"][0]["sustained_tail_median_across_vms"], 70)

    def test_nonzero_exit_run_is_excluded_and_listed(self):
        self.run_data("a", reps=[self.rec("pgbench", 1, "tps", 10)])
        self.run_data("b", reps=[self.rec("pgbench", 1, "tps", 20)])
        meta = json.loads((self.root / "a" / "meta.json").read_text())
        meta["exit_code"] = 1
        meta["contention"] = {"mean_steal": 99, "p95_steal": 99, "mean_idle": 1}
        (self.root / "a" / "meta.json").write_text(json.dumps(meta))
        result = aggregate(self.root)
        group = next(g for g in result["groups"] if g["test"] == "pgbench")
        self.assertEqual(group["n_vms"], 1)
        self.assertEqual(result["failed_runs"][0]["reason"], "run exited with code 1")
        self.assertEqual([x["run_id"] for x in result["plan_stats"][0]["vm_contention"]], ["b"])

    def test_committed_json_fixture_covers_mbw_suffix_and_csv_details(self):
        fixture = Path(__file__).parent / "fixtures" / "hierarchical"
        result = aggregate(fixture, {("fixture-cloud", "small"): 10})
        group = next(g for g in result["groups"] if g["metric"] == "memcpy_mib_per_second")
        self.assertEqual(group["median"], 150)
        self.assertEqual(group["n_vms"], 2)
        self.assertIn("cpu_model", group["vm_scores"][0])
        with tempfile.TemporaryDirectory() as out:
            write_outputs(result, Path(out))
            with (Path(out) / "results.csv").open(encoding="utf-8", newline="") as f:
                rows = list(csv.DictReader(f))
            row = next(r for r in rows if r["metric"] == "memcpy_mib_per_second")
            vm_scores = json.loads(row["vm_scores_json"])
            stats = json.loads(row["plan_stats_json"])
            self.assertEqual(len(vm_scores), 2)
            self.assertTrue(stats["unequal_nproc"])
            self.assertEqual(stats["earliest_start_utc"], "2026-01-01T00:00:00Z")
            self.assertEqual(len(stats["vm_contention"]), 2)


    def test_price_list_uses_net_eur_and_rejects_gross_only_entries(self):
        path = self.root / "prices.json"
        path.write_text(json.dumps([{"provider": "p", "plan": "small", "net_eur": 9.0, "gross_eur": 10.71}]))
        self.assertEqual(_price_table(path), {("p", "small"): 9.0})
        path.write_text(json.dumps([{"provider": "p", "plan": "small", "gross_eur": 10.71}]))
        with self.assertRaisesRegex(ValueError, "invalid price"):
            _price_table(path)


if __name__ == "__main__":
    unittest.main()
