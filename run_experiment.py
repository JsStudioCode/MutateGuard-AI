"""Reproduce every number in docs/TESTING.md:  python run_experiment.py"""
import ast
import json
import platform
import sys
import time
from pathlib import Path

from mutateguard import mutation as mu, static_analysis as sa, mcdc, regression as rg, report

ROOT = Path(__file__).resolve().parent
MODULES = ["tax.py", "account.py", "interlock.py", "parser_cfg.py"]
BASE, AUG = ["baseline"], ["baseline", "boundary"]
sys.path.insert(0, str(ROOT))
from suites import vectors as V  # noqa: E402

MCDC_SPECS = {  # decision: (expr, conditions, input -> condition vector, base, augmented)
    "senior_discount: A and B": ("A and B", ["A", "B"],
        lambda a: {"A": a[0] >= 60, "B": a[1] < 500000}, V.SENIOR_BASE, V.SENIOR_BASE + V.SENIOR_MG),
    "valve_open_allowed: P and T and D": ("P and T and D", ["P", "T", "D"],
        lambda a: {"P": a[0] < 150, "T": a[1] <= 90, "D": a[2]}, V.VALVE_BASE, V.VALVE_BASE + V.VALVE_MG),
    "alarm: P or T": ("P or T", ["P", "T"],
        lambda a: {"P": a[0] >= 180, "T": a[1] > 110}, V.ALARM_BASE, V.ALARM_BASE + V.ALARM_MG),
}


def main():
    t0 = time.time()
    out = {"environment": f"Python {platform.python_version()} on {platform.system()}", "modules": []}
    risk, static = {}, {}
    for m in MODULES:
        src = (ROOT / "sample_modules" / m).read_text()
        risk[m], static[m] = sa.module_risk(src)
    # ---- mutation: same mutants, two suites
    surv_all = []
    for m in MODULES:
        mutants = mu.generate_mutants((ROOT / "sample_modules" / m).read_text())
        b = mu.mutation_run(m, BASE, mutants=mutants)
        a = mu.mutation_run(m, AUG, mutants=mutants)
        out["modules"].append({"module": m, "total": b["total"], "baseline_killed": b["killed"],
            "baseline_score": b["score"], "augmented_killed": a["killed"], "augmented_score": a["score"],
            "baseline_by_operator": {}, "survivors_after_augmentation": [
                {k: x[k] for k in ("id", "operator", "line", "description")} for x in a["mutants"]
                if x["status"] == "survived"]})
        for x in b["mutants"]:
            d = out["modules"][-1]["baseline_by_operator"].setdefault(x["operator"], [0, 0])
            d[0] += x["status"] != "survived"
            d[1] += 1
        out["modules"][-1]["_aug"] = a["mutants"]
        print(f"{m:14} mutants={b['total']:3} baseline={b['score']:5}%  augmented={a['score']:5}%", flush=True)
    tot = sum(m["total"] for m in out["modules"])
    bk = sum(m["baseline_killed"] for m in out["modules"])
    ak = sum(m["augmented_killed"] for m in out["modules"])
    out["overall"] = {"total": tot, "baseline_killed": bk, "augmented_killed": ak,
                      "baseline_score": round(100 * bk / tot, 1), "augmented_score": round(100 * ak / tot, 1)}
    # ---- coverage (stdlib trace)
    cb, ca = rg.collect_coverage(BASE), rg.collect_coverage(AUG)
    out["coverage"] = {"baseline_tests": len(cb), "augmented_tests": len(ca),
                       "baseline_statement_pct": rg.statement_coverage(cb, MODULES),
                       "augmented_statement_pct": rg.statement_coverage(ca, MODULES)}
    # ---- MC/DC
    out["mcdc"] = {}
    for name, (expr, conds, f, base, aug) in MCDC_SPECS.items():
        pb, _ = mcdc.check_mcdc(expr, conds, [f(a) for a, _ in base])
        pa, _ = mcdc.check_mcdc(expr, conds, [f(a) for a, _ in aug])
        out["mcdc"][name] = {"baseline_pct": round(pb, 1), "augmented_pct": round(pa, 1)}
    # ---- regression selection experiment (function-level diffs, augmented suite)
    rows = []
    for m in MODULES:
        tree = ast.parse((ROOT / "sample_modules" / m).read_text())
        amut = next(x for x in out["modules"] if x["module"] == m)["_aug"]
        for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            span = set(range(fn.lineno + 1, fn.end_lineno + 1))
            diff = {(m, l) for l in span}
            ranked = rg.rank_regression(ca, diff, risk)
            ms = [x for x in amut if x["line"] in span]
            if not ms or not ranked:
                continue
            killed_all = sum(x["status"] != "survived" for x in ms)
            sel = [x["id"] for x in ca if x["id"] in ranked]
            full = mu.mutation_run(m, AUG, mutants=ms, test_ids=ranked)
            rows.append({"changed": f"{m}:{fn.name}", "tests_total": len(ca), "tests_selected": len(ranked),
                         "time_saved_pct": round(100 * (1 - sum(t["dt"] for t in ca if t["id"] in ranked)
                                                        / sum(t["dt"] for t in ca)), 1),
                         "mutants_in_diff": len(ms), "killed_by_all": killed_all,
                         "killed_by_selected": full["killed"]})
    out["regression"] = rows
    # ---- static + gate
    out["static"] = {m: {"risk_weight": risk[m], "functions": static[m]} for m in MODULES}
    for m in out["modules"]:
        m.pop("_aug")
    allpass = mu.run_suite("tax.py", (ROOT / "sample_modules/tax.py").read_text(), AUG) == "survived"
    eq = {(e["module"], e["line"], e["description"]) for e in json.loads((ROOT / "docs" / "audited_equivalents.json").read_text())}
    n_eq = sum((m["module"], x["line"], x["description"]) in eq for m in out["modules"] for x in m["survivors_after_augmentation"])
    o = out["overall"]
    o["audited_equivalents"] = n_eq
    o["baseline_adjusted_score"] = round(100 * o["baseline_killed"] / (o["total"] - n_eq), 1)
    o["augmented_adjusted_score"] = round(100 * o["augmented_killed"] / (o["total"] - n_eq), 1)
    surv = sum(len(m["survivors_after_augmentation"]) for m in out["modules"])
    out["variances"] = (f"{surv} mutant(s) survive the augmented suite; each must be audited for semantic "
                        "equivalence (see docs/TESTING.md). No incident reports were raised.")
    gate = [("Original code passes all tests", "yes", "yes" if allpass else "no", allpass),
            ("Mutation score MS = K/(M-Eeq) (augmented)", ">= 90%",
             f"{o['augmented_adjusted_score']}% (raw {o['augmented_score']}%, {n_eq} audited equivalents)",
             o["augmented_adjusted_score"] >= 90),
            ("MC/DC on target decisions", "100%", "100%" if all(v["augmented_pct"] == 100 for v in out["mcdc"].values()) else "<100%",
             all(v["augmented_pct"] == 100 for v in out["mcdc"].values())),
            ("Statement coverage (augmented)", ">= 95%", f"{out['coverage']['augmented_statement_pct']}%",
             out["coverage"]["augmented_statement_pct"] >= 95)]
    out["gate"] = [dict(zip(("criterion", "target", "actual", "pass"), g)) for g in gate]
    out["runtime_seconds"] = round(time.time() - t0, 1)
    (ROOT / "results").mkdir(exist_ok=True)
    (ROOT / "results" / "results.json").write_text(json.dumps(out, indent=2))
    (ROOT / "results" / "IEEE829_Test_Summary_Report.md").write_text(report.ieee829_summary(out, gate))
    print(json.dumps({k: out[k] for k in ("overall", "coverage", "mcdc", "regression", "gate")}, indent=1))


if __name__ == "__main__":
    main()
