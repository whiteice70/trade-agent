"""M0 baseline audit: inventory the v1 system into docs/BASELINE.md + machine-readable JSON.

Read-only with respect to business data; only writes the report + artifacts/<run_id>/baseline.json.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    from app.api.app import create_app
    from app.config import Settings
    from app.models import Base

    run_id = time.strftime("baseline-%Y%m%d-%H%M%S")
    out_dir = ROOT / "artifacts" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # --- routes (v1) ---
    s = Settings.from_env()
    s.app_env = "test"
    s.clock_mode = "system"
    s.database_url = "sqlite:///:memory:"
    app = create_app(s)
    routes = []
    for r in app.routes:
        methods = sorted(getattr(r, "methods", set()) - {"HEAD", "OPTIONS"})
        if methods and getattr(r, "path", "").startswith("/api/"):
            routes.append({"path": r.path, "methods": methods})
    routes.sort(key=lambda x: x["path"])

    # --- tables ---
    tables = []
    for name, table in sorted(Base.metadata.tables.items()):
        cols = [{"name": c.name, "type": str(c.type), "nullable": bool(c.nullable), "pk": bool(c.primary_key)}
                for c in table.columns]
        tables.append({
            "name": name,
            "columns": cols,
            "has_tenant_id": "tenant_id" in table.columns,
            "indexes": sorted({tuple(sorted(ix.columns.keys())) for ix in table.indexes}),
            "unique": [sorted(c.name for c in uc.columns) for uc in table.constraints
                       if uc.__class__.__name__ == "UniqueConstraint"],
            "foreign_keys": [f"{fk.parent.name}->{fk.column.table.name}" for fk in table.foreign_keys],
        })

    # --- test baseline (read last saved report to avoid re-running inside the collector) ---
    report = ROOT / "var" / "reports" / "test_report_v1_baseline.txt"
    test_summary = report.read_text(encoding="utf-8").strip().splitlines()[-1] if report.exists() else "not run"

    # --- demo DB inventory (if exists) ---
    demo_db = ROOT / "var" / "demo.sqlite3"
    demo = None
    if demo_db.exists():
        import sqlite3

        conn = sqlite3.connect(f"file:{demo_db.as_posix()}?mode=ro", uri=True)
        counts = {}
        for t in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]:
            counts[t] = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        conn.close()
        demo = {"path": str(demo_db.relative_to(ROOT)), "bytes": demo_db.stat().st_size,
                "sha256": sha256_file(demo_db), "row_counts": counts}

    # --- git ---
    try:
        git_rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        git_branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, text=True).strip()
        git_dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip())
    except Exception:
        git_rev, git_branch, git_dirty = "unknown", "unknown", True

    baseline = {
        "run_id": run_id, "git_rev": git_rev, "git_branch": git_branch, "git_dirty": git_dirty,
        "routes": routes, "tables": tables, "test_summary": test_summary, "demo_db": demo,
        "python": sys.version.split()[0],
    }
    (out_dir / "baseline.json").write_text(json.dumps(baseline, ensure_ascii=False, indent=2), encoding="utf-8")

    # --- render docs/BASELINE.md ---
    lines = []
    lines.append("# TradeDesk Agent — v1 基线审计（M0）")
    lines.append("")
    lines.append(f"- 生成时间：{run_id}；基线代码：`{git_rev}`（分支 `{git_branch}`，工作区{'有' if git_dirty else '无'}未提交改动）")
    lines.append(f"- v1 测试基线：`{test_summary}`（原始输出 `var/reports/test_report_v1_baseline.txt`）")
    lines.append(f"- 运行时：Python {sys.version.split()[0]}；v1 数据库 SQLite（WAL）；演示库 `var/demo.sqlite3`")
    if demo:
        lines.append(f"- 演示库快照：{demo['bytes']} bytes，sha256 `{demo['sha256'][:16]}…`，共 {sum(demo['row_counts'].values())} 行；**属于虚构演示数据，按任务书 3.1 不迁入生产**")
        empty = [t for t, n in demo["row_counts"].items() if n == 0]
        lines.append(f"  - 非空表：{', '.join(f'{t}={n}' for t, n in sorted(demo['row_counts'].items()) if n)}")
        lines.append(f"  - 空表：{', '.join(empty) if empty else '无'}")
    lines.append("")
    lines.append("## 1. 现有路由（v1 `/api/v1`）")
    lines.append("")
    lines.append(f"共 {len(routes)} 条（含演示路由与健康检查）：")
    lines.append("")
    for r in routes:
        lines.append(f"- `{'/'.join(r['methods'])} {r['path']}`")
    lines.append("")
    lines.append("## 2. 现有数据模型")
    lines.append("")
    lines.append(f"共 {len(tables)} 张表；其中带 `tenant_id` 的表 {sum(1 for t in tables if t['has_tenant_id'])} 张。")
    lines.append("")
    lines.append("| 表 | 列数 | tenant_id | 唯一约束 | 主要外键 |")
    lines.append("|---|---|---|---|---|")
    for t in tables:
        uq = "; ".join("(" + ",".join(u) + ")" for u in t["unique"]) or "-"
        fk = "; ".join(t["foreign_keys"][:3]) or "-"
        lines.append(f"| {t['name']} | {len(t['columns'])} | {'是' if t['has_tenant_id'] else '否'} | {uq} | {fk} |")
    lines.append("")
    lines.append("无 `tenant_id` 的表（身份/目录/基础设施）：" +
                 ", ".join(f"`{t['name']}`" for t in tables if not t["has_tenant_id"]))
    lines.append("")
    lines.append("## 3. 枚举与状态（v1 现状）")
    lines.append("")
    enum_rows = [
        ("conversation.stage", "NEW | DISCOVERY | QUALIFIED | QUOTED | NEGOTIATING | WON | LOST | CLOSED"),
        ("conversation.control_mode", "AUTO | HUMAN | REVIEW_REQUIRED"),
        ("conversation.next_action", "classify_inquiry / review_clarification / prepare_quote / review_confirmations / review_missing_fields / review_multi_sku / manual_split_inquiry / review_after_sales / review_knowledge_answer / verify_knowledge / review_lock_conflict / review_late_message / schedule_callback / other / none 等（见 pipeline.py）"),
        ("quote.status", "PREVIEW | APPROVED | ISSUED | SENT | REJECTED | SUPERSEDED | EXPIRED | VOID"),
        ("confirmation.status", "PENDING | APPROVED | REJECTED | EXPIRED | STALE；type=discount | stock | delivery"),
        ("draft.status", "PENDING_APPROVAL | APPROVED | QUEUED | SENT | UNKNOWN | BLOCKED | CANCELLED"),
        ("job.kind", "PROCESS_INBOUND / FOLLOWUP_SCAN / FOLLOWUP_DRAFT / DELIVER_OUTBOX / RECONCILE_OUTBOX"),
        ("job.state", "PENDING | RUNNING | DONE | FAILED | CANCELLED（v1 无 READY 状态；v2 新增 READY/DISPATCHED/QUARANTINED 等）"),
        ("outbox.status", "QUEUED | SENT | UNKNOWN | FAILED | BLOCKED | CANCELLED（v1 无 ACCEPTED/SUBMITTING/DELIVERED/BOUNCED）"),
        ("playbook.status", "DRAFT | PUBLISHED | RETIRED"),
        ("knowledge_doc.status", "DRAFT | PUBLISHED | RETIRED；disclosure_level=public | internal"),
        ("membership.role", "salesperson | manager | knowledge_editor | tenant_admin"),
    ]
    for k, v in enum_rows:
        lines.append(f"- `{k}`：{v}")
    lines.append("")
    lines.append("## 4. 待处理任务与“已发送”语义")
    lines.append("")
    lines.append("- v1 `jobs` 表为数据库持久任务表（`state + due_at` 索引，`dedupe_key` 唯一），由 `app/worker/runner.py` 进程内轮询或独立 `python -m app worker` 执行；**没有 Redis/Celery，没有租约代次（generation）与调度器**。")
    lines.append("- v1 `outbox.status=SENT` 由本地模拟接收端 `sink_receipts` 的 `delivered` 回执直接写入，语义等同于“已送达”。生产要求拆分为 `QUEUED → SUBMITTING → ACCEPTED → SENT → DELIVERED`，且只有经核实的 `SENT` 才起算 +24h/+72h 内部跟进待办。v2 保留 v1 本地模拟路径供回归测试，新增 Graph 协议适配器与 `delivery_attempts`。")
    lines.append("- v1 `drafts.dispatch` 以 `idempotency_key` 幂等创建 outbox；`sink_receipts` 以 `delivery_key` 主键去重。v2 沿用唯一键并新增 `operation_key` 业务级唯一索引（tenant, channel_account, operation_key）。")
    lines.append("")
    lines.append("## 5. 权限与租户隔离缺口")
    lines.append("")
    lines.append("- 认证：仅演示会话（`POST /api/v1/demo/session` 颁发 `auth_sessions` 随机令牌，可 Bearer 或 Cookie `td_session`；Cookie 写操作校验 `X-CSRF-Token`）。**无 OIDC、无真实企业身份、无会话轮换/撤销列表**。")
    lines.append("- 租户隔离：应用层 `tenant_id` 过滤 + 逐资源归属校验（`get_conv` / `get_visible_conv_ids` 等）；**数据库层无 RLS、运行角色与迁移角色未分离**。少数目录表（tenants/users/memberships/auth_sessions/channel_accounts/kv/demo_clock/worker_heartbeats）不含租户隔离。")
    lines.append("- 管理员（tenant_admin）默认无客户正文权限（`can_access_conversation` 仅 manager / 归属 salesperson），符合 v2 “管理员没有默认客户正文权限”。")
    lines.append("- 折扣申请/批准分离：`confirmations.decide_confirmation` 拒绝自提自批、>5%、过期/旧范围；v2 需在撤权后让旧审批失效（P04）。")
    lines.append("- 外部凭证：`MODEL_API_KEY` 仅存环境变量；没有邮件/ERP 真实凭证，v1 `channel_mode=local_sink` 为纯本地模拟。生产需接密钥管理引用（`*_FILE`）。")
    lines.append("")
    lines.append("## 6. 本机环境与基线复现发现")
    lines.append("")
    lines.append("- 首次复跑原有 48 条 pytest：**43 passed / 5 failed**；5 条全部位于 `tests/test_m4_live_stub.py`（live 协议桩）。根因：本机运行环境设置了 `HTTP(S)_PROXY`，httpx 默认 `trust_env=True` 把发往 `127.0.0.1` 协议桩的请求送进了系统代理，连接失败后降级为 rules。修复：模型客户端显式 `trust_env=False`（模型端点由配置显式给出，不应被宿主代理改写）；修复后 **48 passed**。该缺陷属于环境差异，已记录并与 v2 改动区分。")
    lines.append("- 可用基础设施：Docker Desktop 29.7.2（可拉取 `pgvector/pgvector:pg16`）、Redis 7、Node v22.22.2 / npm 10.9.7；本机无 PostgreSQL/Redis 原生安装，v2 集成数据库与队列使用 Docker 回环端口（PostgreSQL 55432、Redis 56379），仅绑定 `127.0.0.1`。")
    lines.append("- 演示环境宿主代理同样会影响任何本地协议桩 → v2 所有本地桩客户端统一 `trust_env=False`。")
    lines.append("")
    lines.append("## 7. v2 兼容计划（增量、不丢历史）")
    lines.append("")
    lines.append("1. **保留**：`app/domain/*`（需求合并、报价纯函数）、证据 span 校验、v1 API 路由与 48 条回归测试（SQLite）继续绿色；v2 新表/新接口使用 `/api/v2`，v1 路由在非 demo 环境按配置禁用演示入口（`DEMO_ROUTES_ENABLED=false` 硬阻断注册）。")
    lines.append("2. **数据库**：Alembic `0002_v2` 增量迁移（新表 + `outbox`/`jobs` 扩展列 + PG 索引/RLS/角色），SQLite 仅建新表以便本地回归；PostgreSQL 运行角色 `trade_app`（NOSUPERUSER NOBYPASSRLS）与迁移角色 `postgres` 分离；每次事务 `set_config('app.tenant_id', …, true)`。")
    lines.append("3. **身份**：新增 OIDC 授权码 + PKCE、JWKS 校验、服务端轮换会话 Cookie、CSRF、登出/撤权撤销；演示会话仅在 `APP_ENV in {demo,test}` 且 `DEMO_ROUTES_ENABLED=true` 时可用；`production` 启动强校验（P05）。")
    lines.append("4. **渠道**：新增 Microsoft Graph 邮箱参考适配器（sync_page / prepare_draft / submit / reconcile / classify_event）+ 本地协议桩 `ops/stubs/graph_stub.py`；`DELIVERY` 状态机与 `delivery_attempts`；v1 本地模拟渠道保留用于 T 系列。")
    lines.append("5. **异步**：数据库任务表仍为权威；新增 `job_dispatches` 租约/代次、Celery+Redis 通知队列（inbound/agent/knowledge/dispatch/reconcile 分队列）、Redis 丢失可扫描恢复；v1 进程内 runner 保留用于本地快速测试。")
    lines.append("6. **智能体**：LangGraph 状态图包裹现有领域函数，检查点落库；模型路由/预算/工具白名单复用现有 `BudgetGuard`、`ToolRunner`、replay 机制；新增只读 MCP 服务端 + 客户端、pgvector+全文混合检索、ERP 只读适配器与协议桩。")
    lines.append("7. **前端**：新增 `apps/web`（Next.js/React/TypeScript），v1 原生工作台保留在 `app/web` 作为回退；SSE `/api/v2/events` 支持 `Last-Event-ID` 与游标过期重同步。")
    lines.append("8. **部署/观测**：Compose 集成栈、Helm chart、GitHub Actions、Prometheus/Grafana、OpenTelemetry、恢复演练与压测脚本；`make` 入口及 Python 等效入口，产物写 `artifacts/<run_id>/`。")
    lines.append("")
    lines.append("## 8. 原始基线保留方式")
    lines.append("")
    lines.append("- 基线报告：本文件；机器可读：`artifacts/<run_id>/baseline.json`；测试输出：`var/reports/test_report_v1_baseline.txt`。")
    lines.append("- 演示库 `var/demo.sqlite3` 只读快照哈希见上；v2 的迁移演练（P01/P02）只读取该虚构库到隔离 PostgreSQL，**演示租户/身份/发件记录不进入任何生产库**。")
    lines.append("")
    (ROOT / "docs" / "BASELINE.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"ok": True, "run_id": run_id, "artifact": str(out_dir / "baseline.json"),
                      "routes": len(routes), "tables": len(tables), "test_summary": test_summary}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
