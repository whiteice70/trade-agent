"""Generate TypeScript API surface from docs/openapi.json (OpenAPI -> apps/web/lib/api-types.ts)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = json.loads((ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
lines = ["// AUTO-GENERATED from docs/openapi.json by scripts/generate_web_types.py — do not edit by hand.",
         "/* eslint-disable */", ""]
for path, item in sorted(spec.get("paths", {}).items()):
    if not path.startswith("/api/v2") and path not in ("/auth/login", "/auth/logout", "/metrics"):
        continue
    for method, op in item.items():
        if method.lower() not in ("get", "post", "patch", "put", "delete"):
            continue
        name = (method.upper() + " " + path)
        lines.append(f"export interface ApiEndpoint_{hashlib.md5(name.encode()).hexdigest()[:8]} {{ method: {json.dumps(method.upper())}; path: {json.dumps(path)}; summary: {json.dumps(op.get('summary', ''))}; }}")
lines.append("")
lines.append("export const API_V2_ENDPOINTS = [")
for path, item in sorted(spec.get("paths", {}).items()):
    if not path.startswith("/api/v2") and path not in ("/auth/login", "/auth/logout", "/metrics"):
        continue
    for method, op in item.items():
        if method.lower() not in ("get", "post", "patch", "put", "delete"):
            continue
        lines.append(f"  {{ method: {json.dumps(method.upper())}, path: {json.dumps(path)}, summary: {json.dumps(op.get('summary', ''))} }},")
lines.append("] as const;")
lines.append("")
lines.append("export type ApiV2Endpoint = (typeof API_V2_ENDPOINTS)[number];")
lines.append("export type Json = string | number | boolean | null | { [k: string]: Json } | Json[];")
lines.append("export interface MeResponse { user: { id: string; alias: string; name: string; email: string }; role: string; permissions: string[]; tenant: { id: string; slug: string; name: string }; csrf_token: string; auth_method: string; features: Record<string, boolean | string>; clock: string; }")
lines.append("export interface ConversationDetail { id: string; stage: string; control_mode: string; priority_score: number; next_action: string; requirements_revision: number; [k: string]: unknown; }")
(ROOT / "apps" / "web" / "lib" / "api-types.ts").write_text("\n".join(lines) + "\n", encoding="utf-8")
print(json.dumps({"ok": True, "endpoints": sum(len([m for m in item if m in ('get','post','patch','put','delete')]) for p, item in spec.get('paths', {}).items() if p.startswith('/api/v2')), "out": "apps/web/lib/api-types.ts"}))
