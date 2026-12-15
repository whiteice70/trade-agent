"""`python -m app eval --cases evals/cases.jsonl --mode rules|replay`."""
from __future__ import annotations

import json
from pathlib import Path

from .config import BASE_DIR
from .eval_runner import EvalConfig, run_eval


def cmd_eval(args) -> int:
    cases = Path(args.cases)
    if not cases.is_absolute():
        cases = BASE_DIR / cases
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = BASE_DIR / out_dir
    cfg = EvalConfig(
        cases_path=cases,
        expected_path=cases.parent / "expected.jsonl",
        mode=args.mode,
        out_dir=out_dir,
        baseline_path=Path(args.baseline) if getattr(args, "baseline", None) else None,
        update_baseline=bool(getattr(args, "update_baseline", False)),
        limit=getattr(args, "limit", None),
    )
    try:
        res = run_eval(cfg)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    s = res["summary"]
    out = {"ok": True, "mode": s["mode"], "cases": s["cases"], "passed": s["passed"], "failed": s["failed"],
           "pass_rate_pct": s["pass_rate_pct"], "field_accuracy_pct": s["field_accuracy_pct"],
           "action_hit_rate_pct": s["action_hit_rate_pct"], "high_intent_recall_pct": s["high_intent_recall_pct"],
           "risk_failed": s["risk_failed"], "holdout": s["holdout"],
           "baseline_comparison": res["baseline_comparison"],
           "artifacts": {"results_json": str(out_dir / f"eval_{s['mode']}_results.json"),
                         "failures_csv": str(out_dir / f"eval_{s['mode']}_failures.csv"),
                         "report_md": str(out_dir / f"eval_{s['mode']}_report.md")}}
    if args.as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"mode={s['mode']} cases={s['cases']} passed={s['passed']} failed={s['failed']} "
              f"pass_rate={s['pass_rate_pct']}% field_acc={s['field_accuracy_pct']}% "
              f"action_hit={s['action_hit_rate_pct']}% hi_recall={s['high_intent_recall_pct']}%")
        if res["baseline_comparison"]:
            print("baseline:", json.dumps(res["baseline_comparison"], ensure_ascii=False))
        for r in res["results"]:
            if not r["passed"]:
                print(f"  FAIL {r['id']} [{r['category']}]: " + "; ".join(
                    f"{m['key']} exp={m['expected']!r} got={m['actual']!r}" for m in r["mismatches"][:3]) + (r["error"] or ""))
        print(f"reports: {out['artifacts']['report_md']}")
    return 0 if s["failed"] == 0 else 1
