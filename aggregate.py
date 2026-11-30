#!/usr/bin/env python3
"""Aggregate Cloud Bench repetition results with VM-balanced statistics."""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from datetime import datetime
from typing import Any

THROUGHPUT_METRICS = {"mips", "tps", "mib_per_second", "events_per_second"}


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _percentile95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    # Nearest-rank percentile, stable and dependency-free.
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def _read_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def _load_runs(root: Path) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    runs: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for meta_path in sorted(root.rglob("meta.json")):
        summary_path = meta_path.with_name("summary.json")
        if not summary_path.is_file():
            raise ValueError(f"missing summary.json beside {meta_path}")
        meta = _read_json(meta_path)
        records = _read_json(summary_path)
        if not isinstance(meta, dict) or not isinstance(records, list):
            raise ValueError(f"invalid run schema in {meta_path.parent}")
        run_id = meta.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError(f"missing run_id in {meta_path}")
        if run_id in runs:
            old_meta, old_records = runs[run_id]
            if old_meta != meta or old_records != records:
                raise ValueError(f"inconsistent duplicate run_id {run_id}")
            continue
        runs[run_id] = (meta, records)
    if not runs:
        raise ValueError(f"no meta.json files found under {root}")
    return list(runs.values())


def _price_table(path: Path | None) -> dict[tuple[str, str], float]:
    if path is None:
        return {}
    value = _read_json(path)
    # Accept {"provider/plan": amount} or [{"provider":..,"plan":..,"net_eur":..}] (monthly EUR, before VAT).
    prices: dict[tuple[str, str], float] = {}
    if isinstance(value, dict):
        entries = []
        for key, amount in value.items():
            provider, sep, plan = key.partition("/")
            if not sep:
                raise ValueError(f"price key must be provider/plan: {key}")
            entries.append((provider, plan, amount))
    elif isinstance(value, list):
        entries = [(x.get("provider"), x.get("plan"), x.get("net_eur")) for x in value]
    else:
        raise ValueError("prices must be a JSON object or list")
    for provider, plan, amount in entries:
        try:
            price = float(amount)
        except (TypeError, ValueError):
            raise ValueError(f"invalid price for {provider}/{plan}")
        if not provider or not plan or not math.isfinite(price) or price <= 0:
            raise ValueError(f"net EUR price must be > 0 for {provider}/{plan}")
        prices[(str(provider), str(plan))] = price
    return prices


def _metric_value(record: dict[str, Any], test: str, metric: str) -> float | None:
    raw = record.get("metrics", {}).get(metric)
    if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(raw):
        return None
    value = float(raw)
    if test == "kernel_compile" and metric == "wall_seconds":
        return value if value > 0 else None
    return value


def _score_value(record: dict[str, Any], test: str, metric: str) -> float | None:
    source_metric = "wall_seconds" if test == "kernel_compile" and metric == "builds_per_hour" else metric
    value = _metric_value(record, test, source_metric)
    if test == "kernel_compile" and metric == "builds_per_hour" and value is not None:
        return 3600.0 / value
    return value


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"timestamp must include timezone: {value}")
    return parsed


def _timestamp(record: dict[str, Any], key: str) -> str | None:
    value = record.get(key)
    return value if isinstance(value, str) and value else None


def _sustained_result(meta: dict[str, Any], records: list[dict[str, Any]], quick: bool) -> dict[str, Any]:
    loop = [r for r in records if r.get("test") == "seven_zip_multi"]
    sustained = meta.get("sustained") or {}
    duration = sustained.get("duration_seconds")
    tail_seconds = sustained.get("tail_seconds", 30 if quick else 300)
    if not isinstance(duration, (int, float)) or duration <= 0:
        return {"status": "incomplete", "reason": "missing sustained duration", "first_3_median": None,
                "sustained_tail_median": None, "drop_percent": None}
    # Use monotonic timestamps when present. Older collected summaries only have UTC.
    use_monotonic = isinstance(sustained.get("loop_start_monotonic"), (int, float))
    start = sustained.get("loop_start_monotonic") if use_monotonic else sustained.get("loop_start_utc")
    if start is None:
        candidates = [_timestamp(r, "start_utc") for r in loop]
        candidates = [x for x in candidates if x]
        if candidates:
            start = min(candidates, key=lambda x: _parse_time(x).timestamp())
            use_monotonic = False
    if start is None:
        return {"status": "incomplete", "reason": "missing loop start", "first_3_median": None,
                "sustained_tail_median": None, "drop_percent": None}
    if use_monotonic:
        cutoff = float(start) + float(duration) - float(tail_seconds)
        monotonic_ends = [r.get("end_monotonic") for r in loop if isinstance(r.get("end_monotonic"), (int, float))]
        loop_end = max(monotonic_ends) if monotonic_ends else None
        ended = lambda r: loop_end is not None and isinstance(r.get("end_monotonic"), (int, float)) and cutoff <= float(r["end_monotonic"]) <= loop_end
    else:
        cutoff = _parse_time(start).timestamp() + float(duration) - float(tail_seconds)
        utc_ends = [_parse_time(x).timestamp() for r in loop if (x := _timestamp(r, "end_utc"))]
        loop_end = max(utc_ends) if utc_ends else None
        ended = lambda r: loop_end is not None and bool(_timestamp(r, "end_utc")) and cutoff <= _parse_time(_timestamp(r, "end_utc")).timestamp() <= loop_end
    first = [r for r in loop if r.get("status") == "ok" and r.get("repetition") in (1, 2, 3)
             and _metric_value(r, "seven_zip_multi", "mips") is not None]
    first_score = _median([float(_metric_value(r, "seven_zip_multi", "mips")) for r in first]) if {r.get("repetition") for r in first} == {1, 2, 3} else None
    if any(r.get("status") != "ok" for r in loop):
        reason = "iteration errored or timed out"
    elif first_score is None:
        reason = "first three iterations incomplete"
    else:
        tail = [r for r in loop if r.get("status") == "ok" and isinstance(r.get("repetition"), int)
                and r["repetition"] > 3 and ended(r) and _metric_value(r, "seven_zip_multi", "mips") is not None]
        if not tail:
            reason = "sustained tail is empty"
        else:
            tail_score = _median([float(_metric_value(r, "seven_zip_multi", "mips")) for r in tail])
            return {"status": "complete", "reason": None, "first_3_median": first_score,
                    "sustained_tail_median": tail_score,
                    "drop_percent": ((first_score - tail_score) / first_score * 100) if first_score else None}
    return {"status": "incomplete", "reason": reason, "first_3_median": first_score,
            "sustained_tail_median": None, "drop_percent": None}



def _sustained_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    incomplete = sum(row.get("status") != "complete" for row in rows)
    result = {"sustained_vm_results": rows, "sustained_incomplete_vms": incomplete}
    for source, prefix in (("first_3_median", "sustained_first_3"),
                           ("sustained_tail_median", "sustained_tail"),
                           ("drop_percent", "sustained_drop_percent")):
        values = [row[source] for row in rows if row.get(source) is not None]
        # A plan never publishes sustained statistics over an unreported subset.
        usable = values if not incomplete else []
        result[prefix + "_median"] = _median(usable)
        result[prefix + "_min"] = min(usable) if usable else None
        result[prefix + "_max"] = max(usable) if usable else None
    return result


def aggregate(root: Path, prices: dict[tuple[str, str], float] | None = None) -> dict[str, Any]:
    prices = prices or {}
    runs = _load_runs(root)
    buckets: dict[tuple[str, str, str, str, bool], dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    plan_vms: dict[tuple[str, str, bool], list[dict[str, Any]]] = defaultdict(list)
    failed: list[dict[str, Any]] = []
    failed_runs: list[dict[str, Any]] = []
    sustained_by_run: dict[str, dict[str, Any]] = {}
    accepted_run_ids: set[str] = set()
    for meta, records in runs:
        provider, plan = str(meta.get("provider", "")), str(meta.get("plan", ""))
        quick = bool(meta.get("quick", False))
        measured = [r for r in records if r.get("test") != "setup"]
        success = any(r.get("status") == "ok" for r in measured)
        if meta.get("exit_code", 0) != 0 or not success:
            reason = (f"run exited with code {meta.get('exit_code')}" if meta.get("exit_code", 0) != 0
                      else "no measured test succeeded")
            failed_runs.append({"run_id": meta["run_id"], "provider": provider, "plan": plan,
                                "quick": quick, "reason": reason, "exit_code": meta.get("exit_code", 0)})
            continue
        sustained_by_run[meta["run_id"]] = _sustained_result(meta, records, quick)
        accepted_run_ids.add(meta["run_id"])
        vm = {"run_id": meta["run_id"], "provider": provider, "plan": plan,
              "quick": quick, "nproc": meta.get("nproc"), "mem_total_kib": meta.get("mem_total_kib"),
              "cpu_model": meta.get("cpu_model"), "start_utc": meta.get("start_utc"), "end_utc": meta.get("end_utc")}
        plan_vms[(provider, plan, quick)].append(vm)
        for rec in records:
            test = str(rec.get("test", "")); status = rec.get("status")
            if status != "ok":
                failed.append({"run_id": meta["run_id"], "provider": provider, "plan": plan,
                               "quick": quick, "test": test, "repetition": rec.get("repetition"),
                               "status": status, "error": rec.get("error")})
                continue
            for metric in rec.get("metrics", {}):
                if metric not in {"mips", "wall_seconds", "tps", "latency_ms", "mib_per_second", "events_per_second"} and not metric.endswith("_mib_per_second"):
                    continue
                buckets[(provider, plan, test, metric, quick)][meta["run_id"]].append(rec)
                if test == "kernel_compile" and metric == "wall_seconds":
                    buckets[(provider, plan, test, "builds_per_hour", quick)][meta["run_id"]].append(rec)

    groups = []
    for (provider, plan, test, metric, quick), vm_records in sorted(buckets.items()):
        per_vm = []
        for run_id, recs in vm_records.items():
            meta = next(m for m, _ in runs if m["run_id"] == run_id)
            ordered = sorted(recs, key=lambda r: (r.get("repetition", -1), r.get("end_utc", "")))
            selected = ordered
            sustained = None
            if test == "seven_zip_multi" and metric == "mips":
                first = [r for r in ordered if isinstance(r.get("repetition"), int) and r["repetition"] in (1, 2, 3)]
                # The startup score is defined only when all first three iterations succeeded.
                if {r.get("repetition") for r in first} != {1, 2, 3}:
                    selected = []
                else:
                    selected = first
                sustained = sustained_by_run.get(run_id)
            vals = [v for r in selected if (v := _score_value(r, test, metric)) is not None]
            if not vals and not (test == "seven_zip_multi" and metric == "mips"):
                continue
            score = _median(vals)
            entry: dict[str, Any] = {"run_id": run_id, "score": score, "n_repetitions": len(vals),
                "start_utc": meta.get("start_utc"), "end_utc": meta.get("end_utc"), "cpu_model": meta.get("cpu_model")}
            price = prices.get((provider, plan))
            if price is not None and (metric in THROUGHPUT_METRICS or metric.endswith("_mib_per_second") or metric == "builds_per_hour"):
                entry["throughput_per_eur"] = score / price if score is not None else None
            if test == "kernel_compile" and metric == "builds_per_hour":
                entry["eur_per_1000_builds"] = prices[(provider, plan)] / (730 * score) * 1000 if (provider, plan) in prices and score else None
                entry["throughput_per_eur"] = score / prices[(provider, plan)] if (provider, plan) in prices else None
            if test == "seven_zip_multi" and metric == "mips":
                sustained = sustained or {"status": "incomplete", "reason": "sustained result unavailable",
                                          "first_3_median": None, "sustained_tail_median": None, "drop_percent": None}
                entry.update(sustained)
            per_vm.append(entry)
        scores = [v["score"] for v in per_vm if v.get("score") is not None]
        item: dict[str, Any] = {"provider": provider, "plan": plan, "test": test,
            "metric": metric,
            "source_metric": "wall_seconds" if test == "kernel_compile" and metric == "builds_per_hour" else metric, "quick": quick, "n_vms": len(scores), "vm_scores": per_vm,
            "median": _median(scores), "min": min(scores) if scores else None, "max": max(scores) if scores else None}
        item["failed_repetitions"] = sum(1 for f in failed if (f["provider"], f["plan"], f["quick"], f["test"]) == (provider, plan, quick, test))
        price = prices.get((provider, plan))
        if price is not None and item["median"] is not None and (metric in THROUGHPUT_METRICS or metric.endswith("_mib_per_second") or (test == "kernel_compile" and metric == "builds_per_hour")):
            item["net_eur_per_month"] = price
            per_vm_efficiency = [v["throughput_per_eur"] for v in per_vm if v.get("throughput_per_eur") is not None]
            item["throughput_per_eur"] = _median(per_vm_efficiency)
            item["throughput_per_eur_min"] = min(per_vm_efficiency) if per_vm_efficiency else None
            item["throughput_per_eur_max"] = max(per_vm_efficiency) if per_vm_efficiency else None
        if test == "kernel_compile" and metric == "builds_per_hour":
            item["eur_per_1000_builds_median"] = price / (730 * item["median"]) * 1000 if price is not None and item["median"] else None
            item["eur_per_1000_builds_min"] = price / (730 * item["max"]) * 1000 if price is not None and item["max"] else None
            item["eur_per_1000_builds_max"] = price / (730 * item["min"]) * 1000 if price is not None and item["min"] else None
        groups.append(item)

    plan_stats = []
    for (provider, plan, quick), vms in sorted(plan_vms.items()):
        nprocs = [x["nproc"] for x in vms if isinstance(x.get("nproc"), int)]
        mems = [x["mem_total_kib"] for x in vms if isinstance(x.get("mem_total_kib"), int)]
        cpus = sorted({x["cpu_model"] for x in vms if x.get("cpu_model")})
        contention = [m for m, _ in runs if m.get("run_id") in accepted_run_ids and m.get("provider") == provider and m.get("plan") == plan and bool(m.get("quick", False)) == quick]
        steals = [m.get("contention", {}).get("mean_steal") for m in contention if isinstance(m.get("contention", {}).get("mean_steal"), (int, float))]
        p95s = [m.get("contention", {}).get("p95_steal") for m in contention if isinstance(m.get("contention", {}).get("p95_steal"), (int, float))]
        idles = [m.get("contention", {}).get("mean_idle") for m in contention if isinstance(m.get("contention", {}).get("mean_idle"), (int, float))]
        starts = sorted(x["start_utc"] for x in vms if x.get("start_utc")); ends = sorted(x["end_utc"] for x in vms if x.get("end_utc"))
        plan_sustained = []
        for vm in vms:
            result = sustained_by_run.get(vm["run_id"], {"status": "incomplete", "reason": "sustained result unavailable",
                           "first_3_median": None, "sustained_tail_median": None, "drop_percent": None})
            plan_sustained.append({"run_id": vm["run_id"], "start_utc": vm["start_utc"],
                                   "end_utc": vm["end_utc"], "cpu_model": vm["cpu_model"], **result})
        summary = _sustained_summary(plan_sustained)
        plan_summary = {key + "_across_vms" if key.endswith(("_median", "_min", "_max")) else key: value
                        for key, value in summary.items()}
        plan_stats.append({"provider": provider, "plan": plan, "quick": quick, "n_vms": len(vms),
            "nproc_per_vm": nprocs, "mem_total_kib_per_vm": mems, "unequal_nproc": len(set(nprocs)) > 1,
            "vm_contention": [{"run_id": m["run_id"], **(m.get("contention") or {})} for m in contention],
            "unequal_mem_total_kib": len(set(mems)) > 1, "cpu_models": cpus, "mixed_cpu_models": len(cpus) > 1,
            "mean_steal_median_across_vms": _median([float(x) for x in steals]),
            "p95_steal_median_across_vms": _median([float(x) for x in p95s]),
            "mean_idle_median_across_vms": _median([float(x) for x in idles]),
            **plan_summary,
            "earliest_start_utc": starts[0] if starts else None, "latest_end_utc": ends[-1] if ends else None})
    # Group and plan sustained summaries use exactly the same VM population.
    for item in groups:
        if item["test"] == "seven_zip_multi" and item["metric"] == "mips":
            stats = next(p for p in plan_stats if (p["provider"], p["plan"], p["quick"]) ==
                         (item["provider"], item["plan"], item["quick"]))
            item.update(_sustained_summary(stats["sustained_vm_results"]))
    existing = {(g["provider"], g["plan"], g["test"], g["quick"]) for g in groups}
    for key in sorted({(f["provider"], f["plan"], f["test"], f["quick"]) for f in failed} - existing):
        provider, plan, test, quick = key
        groups.append({"provider": provider, "plan": plan, "test": test, "metric": None,
            "source_metric": None, "quick": quick, "n_vms": 0, "vm_scores": [], "median": None,
            "min": None, "max": None, "failed_repetitions": sum(1 for f in failed if (f["provider"], f["plan"], f["test"], f["quick"]) == key)})
    return {"schema_version": 1, "groups": groups, "plan_stats": plan_stats,
            "failed_repetitions": failed, "failed_runs": failed_runs}


def write_outputs(result: dict[str, Any], outdir: Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "results.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    stats = {(x["provider"], x["plan"], x["quick"]): x for x in result["plan_stats"]}
    fields = ["provider", "plan", "test", "metric", "source_metric", "quick", "n_vms", "median", "min", "max", "failed_repetitions", "net_eur_per_month", "throughput_per_eur", "throughput_per_eur_min", "throughput_per_eur_max", "eur_per_1000_builds_median", "eur_per_1000_builds_min", "eur_per_1000_builds_max", "sustained_tail_median", "sustained_tail_min", "sustained_tail_max", "sustained_drop_percent_median", "sustained_drop_percent_min", "sustained_drop_percent_max", "vm_scores_json", "plan_stats_json"]
    with (outdir / "results.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for group in result["groups"]:
            row = dict(group)
            row["vm_scores_json"] = json.dumps(group.get("vm_scores", []), sort_keys=True)
            row["plan_stats_json"] = json.dumps(stats.get((group["provider"], group["plan"], group["quick"]), {}), sort_keys=True)
            writer.writerow(row)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--outdir", required=True, type=Path)
    parser.add_argument("--prices", type=Path)
    args = parser.parse_args(argv)
    try:
        result = aggregate(args.root, _price_table(args.prices))
        write_outputs(result, args.outdir)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"aggregate: {exc}", file=sys.stderr)
        return 2
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
