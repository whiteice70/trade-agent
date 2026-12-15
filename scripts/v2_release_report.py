"""Collects release evidence: checks required artifacts exist and prints gate status summary (no new claims)."""
from __future__ import annotations
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
required = ["docs/BASELINE.md", "docs/STATUS.md", "docs/reports/test_v2.txt", "docs/reports/test_v1_full.txt",
            "docs/reports/eval_rules_report.md", "docs/reports/eval_replay_report.md", "docs/reports/perf_report.json",
            "docs/reports/restore_drill.json", "docs/reports/load_test.json", "docs/reports/ui_v2_smoke.json",
            "ops/helm/trade-agent/Chart.yaml", "release-report.md", "docs/TENANT_ONBOARDING.md"]
missing = [p for p in required if not (ROOT / p).exists()]
print(json.dumps({"ok": not missing, "missing": missing, "g0_local_gate": "see release-report.md",
                  "note": "This helper only verifies evidence files exist; gate decisions are recorded manually in release-report.md."}, ensure_ascii=False))
raise SystemExit(0 if not missing else 1)
