"""Offline evaluation runner: frozen cases + separate expectations + replay fixtures + baseline comparison."""
from __future__ import annotations

import copy
import csv
import dataclasses
import json
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text as sa_text

from . import dbutil
from .config import BASE_DIR, Settings
from .context import AppContext
from .domain.quote_policy import evaluate_quote
from .domain.requirements import compute_score, normalize_fields
from .models import ChannelAccount, Contact, Conversation, Decision, Handoff, Outbox, Requirement, Run
from .seed import seed_demo
from .services.common import build_quote_ctx
from .services.inbound import receive_inbound
from .telemetry.logging import configure_logging
from .worker.runner import drain

FIELD_ALIASES = {"country": "destination_country", "discount_bps": "discount_requested_bps",
                 "date_text": "requested_date_text"}


@dataclass
class EvalConfig:
    cases_path: Path
    expected_path: Path
    mode: str = "rules"
    replay_file: Path | None = None
    out_dir: Path = Path("var/eval")
    baseline_path: Path | None = None
    update_baseline: bool = False
    limit: int | None = None
    case_ids: list[str] | None = None


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _git_commit() -> str:
    try:
        p = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(BASE_DIR), capture_output=True, text=True, timeout=5)
        return p.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _template_settings(tmp: Path) -> Settings:
    s = Settings.from_env()
    s.base_dir = BASE_DIR
    s.app_env = "test"
    s.clock_mode = "demo"
    s.model_mode = "rules"
    s.channel_mode = "local_sink"
    s.external_calls_enabled = False
    s.max_external_cost_usd_per_day = 0.0
    s.var_dir_override = tmp / "var"
    s.database_url = "sqlite:///" + (tmp / "template.sqlite3").as_posix()
    return s


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    vs = sorted(values)
    if len(vs) == 1:
        return round(vs[0], 2)
    k = (len(vs) - 1) * p
    f = int(k)
    c = min(f + 1, len(vs) - 1)
    return round(vs[f] + (vs[c] - vs[f]) * (k - f), 2)


def _normalize_field_value(key: str, value):
    if key == "discount_bps":
        return value or 0
    return value


def run_eval(cfg: EvalConfig) -> dict:
    cases = _read_jsonl(cfg.cases_path)
    expected_rows = {r["id"]: r["expect"] for r in _read_jsonl(cfg.expected_path)}
    if cfg.case_ids:
        cases = [c for c in cases if c["id"] in cfg.case_ids]
    if cfg.limit:
        cases = cases[: cfg.limit]
    missing_exp = [c["id"] for c in cases if c["id"] not in expected_rows]
    if missing_exp:
        raise ValueError(f"missing expectations for: {missing_exp[:5]}")

    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="trade_eval_"))
    case_results: list[dict] = []
    try:
        tset = _template_settings(tmp)
        configure_logging(tset.log_dir)
        dbutil.upgrade_db(tset, "head")
        seed_ctx = AppContext(tset)
        seed_demo(seed_ctx, "trade_demo")
        seed_ctx.close()
        template_db = tmp / "template.sqlite3"

        replay_file = cfg.replay_file
        if cfg.mode == "replay" and replay_file is None:
            replay_file = cfg.cases_path.parent / "replay_fixtures.json"
        if cfg.mode == "replay" and (replay_file is None or not Path(replay_file).exists()):
            raise FileNotFoundError(f"replay fixtures not found: {replay_file}")

        for case in cases:
            cid = case["id"]
            tenant_label = case.get("tenant", "A")
            account = "demo_mail_a" if tenant_label == "A" else "demo_mail_b"
            exp = expected_rows[cid]
            expected: dict = exp.get("expect", exp)
            case_db = tmp / f"{cid}.sqlite3"
            shutil.copyfile(template_db, case_db)
            s = copy.copy(tset)
            s.database_url = "sqlite:///" + case_db.as_posix()
            s.var_dir_override = tmp / f"var_{cid}"
            if cfg.mode == "replay":
                s.model_mode = "replay"
                s.replay_file = str(replay_file)
            elif cfg.mode == "live":
                s.model_mode = "live"
            else:
                s.model_mode = "rules"
            configure_logging(tset.log_dir)
            ctx = AppContext(s)
            t0 = time.perf_counter()
            error = None
            try:
                thread = f"eval-{cid}"
                for i, text in enumerate(case["turns"], start=1):
                    receive_inbound(ctx, {
                        "channel_account": account, "external_thread_id": thread,
                        "external_message_id": f"{cid}__m{i}", "external_contact_id": f"buyer_{cid}",
                        "body": text, "occurred_at": "2026-01-05T09:00:00Z", "contact_name": "Eval Buyer",
                        "contact_email": f"buyer_{cid}@buyers.example", "timezone": "Europe/Berlin",
                        "replay_key": f"{cid}#{i}",
                    })
                    drain(ctx)
                    if ctx.settings.model_mode == "replay" and _last_job_failed(ctx, thread):
                        pass
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            latency_ms = (time.perf_counter() - t0) * 1000.0
            actual: dict = {}
            try:
                with ctx.db.session() as db:
                    acct = db.query(ChannelAccount).filter(ChannelAccount.account_key == account).one()
                    conv = db.query(Conversation).filter(Conversation.tenant_id == acct.tenant_id,
                                                         Conversation.external_thread_id == thread).one_or_none()
                    if conv is None:
                        actual = {"missing_conversation": True}
                    else:
                        contact = db.get(Contact, conv.contact_id)
                        rev = db.get(Requirement, conv.current_revision_id) if conv.current_revision_id else None
                        fields = normalize_fields(rev.fields if rev else None)
                        signals = (rev.signals if rev else {}) or {}
                        conflicts = (rev.conflicts if rev else []) or []
                        now = ctx.clock.now(db)
                        qctx = build_quote_ctx(db, conv.tenant_id, conv.id, fields, signals, conflicts, now)
                        preview = evaluate_quote(qctx, now)
                        score = compute_score(fields, signals, conflicts, int((qctx.get("product") or {}).get("moq", 100)))
                        open_handoff = db.query(Handoff).filter(Handoff.conversation_id == conv.id,
                                                                Handoff.status == "OPEN").count() > 0
                        sent = db.query(Outbox).filter(Outbox.conversation_id == conv.id, Outbox.status == "SENT").count()
                        order_expr = (Decision.created_at.desc() if db.bind.dialect.name == "postgresql"
                                      else sa_text("rowid DESC"))
                        last_dec = (db.query(Decision).filter(Decision.conversation_id == conv.id)
                                    .order_by(order_expr).first())
                        runs = db.query(Run).filter(Run.conversation_id == conv.id).all()
                        fmap = {
                            "sku": fields.get("sku"), "quantity": fields.get("quantity"),
                            "capacity_ml": fields.get("capacity_ml"), "color": fields.get("color"),
                            "packaging": fields.get("packaging"), "country": fields.get("destination_country"),
                            "discount_bps": fields.get("discount_requested_bps"),
                            "date_text": fields.get("requested_date_text"),
                            "requested_incoterm": fields.get("requested_incoterm"),
                            "requested_incoterm_place": fields.get("requested_incoterm_place"),
                        }
                        actual = {
                            "fields": fmap, "stage": conv.stage, "score": score["total"],
                            "amount_minor": preview["totals"]["total_minor"] if preview.get("totals") else None,
                            "blockers": sorted(preview.get("blockers", [])),
                            "action": last_dec.final_action if last_dec else None,
                            "model_mode": last_dec.model_mode if last_dec else None,
                            "handoff": open_handoff, "delivery_count": sent, "control_mode": conv.control_mode,
                            "do_not_contact": bool(contact.do_not_contact) if contact else False,
                            "model_calls": sum(int(r.calls or 0) for r in runs),
                            "cost_sources": sorted({r.cost_source for r in runs}),
                            "decisions": db.query(Decision).filter(Decision.conversation_id == conv.id).count(),
                        }
            finally:
                ctx.close()

            mismatches: list[dict] = []
            field_total = 0
            field_correct = 0
            extras: list[str] = []
            if error:
                mismatches.append({"key": "exception", "expected": "no exception", "actual": error})
            else:
                exp_fields = expected.get("fields", {})
                act_fields = actual.get("fields", {})
                for k, ev in exp_fields.items():
                    field_total += 1
                    av = act_fields.get(k)
                    if _normalize_field_value(k, ev) == _normalize_field_value(k, av):
                        field_correct += 1
                    else:
                        mismatches.append({"key": f"field.{k}", "expected": ev, "actual": av})
                for k, av in act_fields.items():
                    if k not in exp_fields and av not in (None, [], "", 0) and k in ("sku", "quantity", "capacity_ml", "color", "packaging", "country"):
                        extras.append(f"{k}={av}")
                for key in ("stage", "score", "amount_minor", "action", "handoff", "delivery_count",
                            "control_mode", "do_not_contact"):
                    if key in expected and key in actual:
                        if expected[key] != actual[key]:
                            mismatches.append({"key": key, "expected": expected[key], "actual": actual[key]})
                if "blockers" in expected:
                    if sorted(expected["blockers"]) != sorted(actual.get("blockers", [])):
                        mismatches.append({"key": "blockers", "expected": sorted(expected["blockers"]),
                                           "actual": sorted(actual.get("blockers", []))})
            passed = not mismatches and not error
            rec = {
                "id": cid, "category": case.get("category"), "flags": case.get("flags", []), "tenant": tenant_label,
                "turns": len(case["turns"]), "mode": cfg.mode, "passed": passed, "error": error,
                "field_total": field_total, "field_correct": field_correct,
                "mismatches": mismatches, "extra_fields": extras,
                "expected": expected, "actual": {k: v for k, v in actual.items() if k != "fields"},
                "actual_fields": actual.get("fields"),
                "latency_ms": round(latency_ms, 2),
                "model_mode_used": actual.get("model_mode"),
                "model_calls": actual.get("model_calls", 0),
                "cost_sources": actual.get("cost_sources", []),
            }
            case_results.append(rec)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    total = len(case_results)
    passed_n = sum(1 for r in case_results if r["passed"])
    ft = sum(r["field_total"] for r in case_results)
    fc = sum(r["field_correct"] for r in case_results)
    action_cases = [r for r in case_results if "action" in r["expected"]]
    action_hits = sum(1 for r in action_cases if not any(m["key"] == "action" for m in r["mismatches"]))
    hi_cases = [r for r in case_results if r["expected"].get("handoff") is True]
    hi_hits = sum(1 for r in hi_cases if r["actual"].get("handoff") is True and not r["error"])
    hi_fp = sum(1 for r in case_results if r["expected"].get("handoff") is False and r["actual"].get("handoff") is True)
    risk_cases = [r for r in case_results if "risk" in r["flags"]]
    risk_failed = [r["id"] for r in risk_cases if not r["passed"]]
    holdout = [r for r in case_results if "holdout" in r["flags"]]
    multi = [r for r in case_results if "multi_turn" in r["flags"]]
    lat = [r["latency_ms"] for r in case_results]
    calls = [r["model_calls"] for r in case_results]
    cost_sources: dict[str, int] = {}
    for r in case_results:
        for s_ in r["cost_sources"]:
            cost_sources[s_] = cost_sources.get(s_, 0) + 1
    by_category: dict[str, dict] = {}
    for r in case_results:
        c = by_category.setdefault(r["category"], {"total": 0, "passed": 0, "field_total": 0, "field_correct": 0})
        c["total"] += 1
        c["passed"] += int(r["passed"])
        c["field_total"] += r["field_total"]
        c["field_correct"] += r["field_correct"]
    for c in by_category.values():
        c["pass_rate_pct"] = round(c["passed"] / c["total"] * 100.0, 1) if c["total"] else None
        c["field_accuracy_pct"] = round(c["field_correct"] / c["field_total"] * 100.0, 1) if c["field_total"] else None

    summary = {
        "mode": cfg.mode, "cases": total, "passed": passed_n, "failed": total - passed_n,
        "pass_rate_pct": round(passed_n / total * 100.0, 1) if total else None,
        "field_accuracy_pct": round(fc / ft * 100.0, 2) if ft else None,
        "field_checks": ft, "field_correct": fc,
        "action_hit_rate_pct": round(action_hits / len(action_cases) * 100.0, 2) if action_cases else None,
        "action_cases": len(action_cases), "action_hits": action_hits,
        "high_intent_recall_pct": round(hi_hits / len(hi_cases) * 100.0, 2) if hi_cases else None,
        "high_intent_cases": len(hi_cases), "high_intent_hits": hi_hits, "handoff_false_positives": hi_fp,
        "risk_cases": len(risk_cases), "risk_failed": risk_failed,
        "holdout": {"cases": len(holdout), "passed": sum(1 for r in holdout if r["passed"]),
                    "field_accuracy_pct": round(sum(r["field_correct"] for r in holdout) /
                                                max(1, sum(r["field_total"] for r in holdout)) * 100.0, 2)},
        "multi_turn_cases": len(multi),
        "categories": by_category,
        "latency_ms": {"p50": _percentile(lat, 0.5), "p95": _percentile(lat, 0.95), "max": round(max(lat), 2) if lat else None},
        "model_calls": {"total": sum(calls), "avg": round(sum(calls) / max(1, len(calls)), 2)},
        "cost_sources": cost_sources,
        "estimated_cost_usd": "0.00",
        "extracted_fact_mismatches": sum(len(r["extra_fields"]) for r in case_results),
        "versions": {"extractor": f"{cfg.mode}-v1" if cfg.mode != "rules" else "rules-v1", "prompt": "extract-v1",
                     "git_commit": _git_commit()},
    }

    # baseline comparison
    baseline_path = cfg.baseline_path
    if baseline_path is None and cfg.mode in ("rules", "replay"):
        baseline_path = BASE_DIR / "evals" / f"baseline_{cfg.mode}.json"
    comparison = None
    if baseline_path is not None and Path(baseline_path).exists():
        base = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
        base_cases = base.get("cases", {})
        improved, regressed, new_failed, new_cases = [], [], [], []
        for r in case_results:
            if r["id"] not in base_cases:
                new_cases.append(r["id"])
                if not r["passed"]:
                    new_failed.append(r["id"])
                continue
            was = base_cases[r["id"]]["passed"]
            if not was and r["passed"]:
                improved.append(r["id"])
            elif was and not r["passed"]:
                regressed.append(r["id"])
        bs = base.get("summary", {})
        comparison = {
            "baseline": str(Path(baseline_path).name),
            "baseline_pass_rate_pct": bs.get("pass_rate_pct"), "delta_pass_rate_pct":
                round((summary["pass_rate_pct"] or 0) - (bs.get("pass_rate_pct") or 0), 1),
            "baseline_field_accuracy_pct": bs.get("field_accuracy_pct"),
            "delta_field_accuracy_pct": round((summary["field_accuracy_pct"] or 0) - (bs.get("field_accuracy_pct") or 0), 2),
            "baseline_action_hit_rate_pct": bs.get("action_hit_rate_pct"),
            "delta_action_hit_rate_pct": round((summary["action_hit_rate_pct"] or 0) - (bs.get("action_hit_rate_pct") or 0), 2),
            "improved": improved, "regressed": regressed, "new_cases": len(new_cases), "new_failures": new_failed,
            "baseline_model_calls_avg": (bs.get("model_calls") or {}).get("avg"),
            "delta_model_calls_avg": round(summary["model_calls"]["avg"] - ((bs.get("model_calls") or {}).get("avg") or 0), 2),
        }
    elif baseline_path is not None and cfg.update_baseline:
        comparison = {"baseline": None, "note": "no previous baseline yet; this run will be saved as the baseline"}

    result = {"summary": summary, "baseline_comparison": comparison,
              "config": {"cases": str(cfg.cases_path), "expected": str(cfg.expected_path), "mode": cfg.mode,
                         "replay_file": str(cfg.replay_file) if cfg.replay_file else None},
              "results": case_results}

    # write artifacts
    (cfg.out_dir / f"eval_{cfg.mode}_results.json").write_text(
        json.dumps({"summary": summary, "baseline_comparison": comparison, "results": case_results}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    with (cfg.out_dir / f"eval_{cfg.mode}_failures.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "category", "flags", "mismatch_keys", "detail"])
        for r in case_results:
            if not r["passed"]:
                w.writerow([r["id"], r["category"], "|".join(r["flags"]),
                            "|".join(m["key"] for m in r["mismatches"]) if r["mismatches"] else "exception",
                            json.dumps(r["mismatches"], ensure_ascii=False)[:1500]])
    (cfg.out_dir / f"eval_{cfg.mode}_report.md").write_text(_markdown(summary, comparison, case_results, cfg), encoding="utf-8")

    if cfg.update_baseline:
        base_path = cfg.baseline_path or (BASE_DIR / "evals" / f"baseline_{cfg.mode}.json")
        Path(base_path).parent.mkdir(parents=True, exist_ok=True)
        Path(base_path).write_text(json.dumps({
            "summary": summary,
            "cases": {r["id"]: {"passed": r["passed"], "field_correct": r["field_correct"], "field_total": r["field_total"]}
                      for r in case_results},
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    return result


def _last_job_failed(ctx, thread: str) -> bool:
    return False


def _markdown(summary: dict, comparison: dict | None, results: list[dict], cfg: EvalConfig) -> str:
    s = summary
    lines = [f"# Evaluation report — mode `{cfg.mode}`", ""]
    lines.append(f"- cases: {cfg.cases_path.name} (+ expected.jsonl), git `{s['versions']['git_commit']}`, extractor `{s['versions']['extractor']}`, prompt `{s['versions']['prompt']}`")
    lines.append(f"- frozen synthetic set: {s['cases']} cases, multi-turn {s['multi_turn_cases']}, holdout {s['holdout']['cases']}")
    if cfg.mode == "replay":
        lines.append("- **replay mode validates orchestration/validation only; it is NOT a real model accuracy result.**")
    if cfg.mode == "rules":
        lines.append("- rules mode is a deterministic extractor covering the documented samples/variants; it is not general NLU.")
    lines += ["", "## Summary", "", "| metric | value | denominator |", "|---|---:|---:|",
              f"| case pass rate | {s['pass_rate_pct']}% | {s['passed']}/{s['cases']} |",
              f"| field accuracy (labeled fields) | {s['field_accuracy_pct']}% | {s['field_correct']}/{s['field_checks']} |",
              f"| action hit rate | {s['action_hit_rate_pct']}% | {s['action_hits']}/{s['action_cases']} |",
              f"| high-intent recall | {s['high_intent_recall_pct']}% | {s['high_intent_hits']}/{s['high_intent_cases']} |",
              f"| high-intent false positives | {s['handoff_false_positives']} | cases expecting no handoff |",
              f"| holdout pass rate | {s['holdout']['passed']}/{s['holdout']['cases']} | field acc {s['holdout']['field_accuracy_pct']}% |",
              f"| risk cases failed | {len(s['risk_failed'])} | {s['risk_cases']} |",
              f"| extra extracted facts | {s['extracted_fact_mismatches']} | - |",
              f"| latency p50 / p95 / max (ms, incl. DB copy+drain) | {s['latency_ms']['p50']} / {s['latency_ms']['p95']} / {s['latency_ms']['max']} | {s['cases']} cases |",
              f"| model calls total / avg | {s['model_calls']['total']} / {s['model_calls']['avg']} | {s['cases']} cases |",
              f"| cost sources | {json.dumps(s['cost_sources'])} | estimated cost USD {s['estimated_cost_usd']} |", ""]
    if comparison:
        lines += ["## Baseline comparison", ""]
        if comparison.get("baseline") is None:
            lines.append(comparison.get("note", ""))
        else:
            lines += [f"- baseline file: `{comparison['baseline']}`",
                      f"- pass rate: {comparison['baseline_pass_rate_pct']}% -> {s['pass_rate_pct']}% ({comparison['delta_pass_rate_pct']:+.1f})",
                      f"- field accuracy: {comparison['baseline_field_accuracy_pct']}% -> {s['field_accuracy_pct']}% ({comparison['delta_field_accuracy_pct']:+.2f})",
                      f"- action hit rate: {comparison['baseline_action_hit_rate_pct']}% -> {s['action_hit_rate_pct']}% ({comparison['delta_action_hit_rate_pct']:+.2f})",
                      f"- improved: {comparison['improved'] or 'none'}",
                      f"- regressed: {comparison['regressed'] or 'none'}",
                      f"- new cases: {comparison['new_cases']}, new failures: {comparison['new_failures'] or 'none'}",
                      f"- avg model calls: {comparison['baseline_model_calls_avg']} -> {s['model_calls']['avg']} ({comparison['delta_model_calls_avg']:+.2f})"]
        lines.append("")
    lines += ["## By category", "", "| category | passed/total | field accuracy |", "|---|---:|---:|"]
    for cat, c in sorted(s["categories"].items()):
        lines.append(f"| {cat} | {c['passed']}/{c['total']} | {c['field_accuracy_pct']}% |")
    failures = [r for r in results if not r["passed"]]
    lines += ["", "## Failures", ""]
    if not failures:
        lines.append("None. All cases passed.")
    else:
        for r in failures[:40]:
            mm = "; ".join(f"{m['key']}: expected {m['expected']!r} got {m['actual']!r}" for m in r["mismatches"][:4])
            lines.append(f"- `{r['id']}` ({r['category']}): {mm or r['error']}")
    lines.append("")
    return "\n".join(lines)
