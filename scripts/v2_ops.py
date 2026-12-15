"""Equivalent of the task-book Make targets without make. Writes artifacts/<run_id>/evidence.json (redacted)."""
from __future__ import annotations
import argparse, json, os, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
TARGETS = {
    "doctor": [[PY, "-m", "app", "doctor", "--json"]],
    "baseline": [[PY, "scripts/v2_baseline.py"]],
    "integration-up": [["docker", "compose", "-f", "ops/compose/docker-compose.integration.yml", "up", "-d", "postgres", "redis", "oidc-stub", "graph-stub", "erp-stub"]],
    "migrate-test": [[PY, "-c", "from app.config import Settings; from app import dbutil; s=Settings.from_env(); print(dbutil.current_revision(s))"]],
    "test-domain": [[PY, "-m", "pytest", "tests/test_m1_inquiry.py", "tests/test_m2_quote.py", "tests/test_m3_followup.py", "tests/test_m3_concurrency.py", "tests/test_m4_agent.py", "tests/test_m4_live_stub.py", "tests/test_m5_ops.py", "-q"]],
    "test-integration": [[PY, "-m", "pytest", "tests/v2", "-q"]],
    "test-browser": [[PY, "scripts/v2_browser_smoke.py"]],
    "eval-offline": [[PY, "-m", "app", "eval", "--cases", "evals/cases.jsonl", "--mode", "rules"], [PY, "-m", "app", "eval", "--cases", "evals/cases.jsonl", "--mode", "replay"]],
    "chaos-local": [[PY, "-m", "pytest", "tests/v2/test_p06_p13.py", "-q", "-k", "P10 or P11 or P12 or P13"]],
    "verify-migration": [[PY, "-m", "pytest", "tests/v2/test_p01_p05.py", "-q", "-k", "P01 or P02"]],
    "restore-drill": [[PY, "scripts/v2_restore_drill.py"]],
    "load-test": [[PY, "scripts/v2_load_test.py", "--duration", "30", "--rate", "5", "--burst", "20"]],
    "helm-check": [["docker", "run", "--rm", "-v", "E://Study//12_15//trade-agent//ops//helm:/apps", "alpine/helm:3.17.2", "lint", "/apps/trade-agent", "-f", "/apps/trade-agent/values-staging.yaml"]],
    "secret-scan": [[PY, "scripts/secret_scan.py"]],
    "release-report": [[PY, "scripts/v2_release_report.py"]],
}

def main() -> int:
    ap = argparse.ArgumentParser(); ap.add_argument("target", choices=sorted(TARGETS)); ap.add_argument("--no-artifact", action="store_true")
    a = ap.parse_args(); run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + a.target
    out = ROOT / "artifacts" / run_id; out.mkdir(parents=True, exist_ok=True)
    evidence = {"run_id": run_id, "target": a.target, "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "commands": []}
    rc = 0
    for cmd in TARGETS[a.target]:
        t0 = time.time()
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        line = {"command": " ".join(cmd[:3]) + (" …" if len(cmd) > 3 else ""), "exit_code": r.returncode,
                "duration_s": round(time.time() - t0, 2), "stdout_tail": r.stdout[-1500:], "stderr_tail": r.stderr[-600:]}
        evidence["commands"].append(line); print(r.stdout[-2500:]); print(r.stderr[-800:], file=sys.stderr)
        if r.returncode != 0: rc = r.returncode; break
    evidence["exit_code"] = rc
    if not a.no_artifact:
        (out / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"artifact: artifacts/{run_id}/evidence.json")
    return rc

if __name__ == "__main__":
    raise SystemExit(main())
