"""Export the OpenAPI 3 snapshot to docs/openapi.json."""
from __future__ import annotations

import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from app.api.app import create_app  # noqa: E402
from app.config import Settings  # noqa: E402


def main() -> int:
    s = Settings.from_env()
    app = create_app(s)
    spec = app.openapi()
    out = BASE_DIR / "docs" / "openapi.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    paths = sorted(spec.get("paths", {}).keys())
    print(json.dumps({"openapi": spec.get("openapi"), "title": spec.get("info", {}).get("title"),
                      "paths": len(paths), "operations": sum(len(v) for v in spec.get("paths", {}).values()),
                      "out": str(out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
