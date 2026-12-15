"""Secret-leak scan over tracked text files (heuristics). Exit 1 when a likely real secret is found."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = {
    "private_key": re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "openai_key": re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    "bearer_real": re.compile(r"Authorization:/s*Bearer/s+eyJ[A-Za-z0-9_-]{20,}"),
}
ALLOW_HINTS = ("example", "stub", "local", "dev_password", "test", "placeholder", "replace", "not-for-production", "REPLACE", "demo")
SKIP_DIRS = {".git", ".venv", "node_modules", ".next", "var", "artifacts", "docs/results", "__pycache__"}


def scan():
    findings = []
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
    for rel in files:
        if any(part in rel for part in SKIP_DIRS) or rel.endswith((".png", ".jpg", ".lock", ".sqlite3")):
            continue
        p = ROOT / rel
        if not p.exists() or p.stat().st_size > 1_500_000:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:  # noqa: BLE001
            continue
        for name, rx in PATTERNS.items():
            for m in rx.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                ctx = text[max(0, m.start() - 40): m.end() + 20].lower()
                # env placeholders and obvious test doubles are allowed; real-looking keys are not
                if any(h in ctx for h in ALLOW_HINTS) or rel.endswith((".example", ".md", ".json")) and name != "private_key":
                    continue
                findings.append({"file": rel, "line": line, "type": name})
    return findings


if __name__ == "__main__":
    f = scan()
    print(json.dumps({"ok": not f, "findings": f[:30]}, ensure_ascii=False))
    sys.exit(0 if not f else 1)
