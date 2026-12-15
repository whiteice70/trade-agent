"""`python -m app demo --scenario main|unknown_delivery|no_receipt --isolated`."""
from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

from .config import Settings
from .context import AppContext
from .scenarios import (
    make_isolated_env,
    run_main_scenario,
    run_no_receipt_scenario,
    run_unknown_delivery_scenario,
)

SCENARIOS = {
    "main": run_main_scenario,
    "unknown_delivery": run_unknown_delivery_scenario,
    "no_receipt": run_no_receipt_scenario,
}


def cmd_demo(args) -> int:
    base = Settings.from_env()
    if getattr(args, "db", None):
        base.database_url = args.db
    scenario = args.scenario
    if scenario not in SCENARIOS:
        print(json.dumps({"ok": False, "error": f"unknown scenario: {scenario}", "available": list(SCENARIOS)}))
        return 2
    tmp_dir: Path | None = None
    if args.isolated:
        ctx, settings, tmp_dir = make_isolated_env(base)
    else:
        from . import dbutil
        from .seed import seed_demo

        ctx = AppContext(base)
        dbutil.upgrade_db(base, "head")
        seed_demo(ctx, "trade_demo")
        settings = base
    try:
        result = SCENARIOS[scenario](ctx)
        out = {"ok": True, "isolated": bool(args.isolated), "database": settings.database_url, "result": result}
        if tmp_dir is not None and args.isolated:
            out["note"] = "isolated run used a temporary database; it never touched the main inbox"
            out["workspace_tmp"] = str(tmp_dir)
        if args.as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"=== demo scenario '{scenario}' ({'isolated' if args.isolated else 'current DB'}) ===")
            if scenario == "main":
                for st in result["steps"]:
                    print(f"[step {st['step']}] {st['action']}")
                    for k, v in st.items():
                        if k in ("step", "action"):
                            continue
                        if isinstance(v, (dict, list)):
                            print(f"    {k}: {json.dumps(v, ensure_ascii=False)[:600]}")
                        else:
                            print(f"    {k}: {v}")
                print("summary:", json.dumps(result["summary"], ensure_ascii=False))
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except AssertionError as exc:
        print(json.dumps({"ok": False, "error": "SCENARIO_ASSERTION_FAILED", "message": str(exc)}, ensure_ascii=False))
        return 1
    finally:
        ctx.close()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
