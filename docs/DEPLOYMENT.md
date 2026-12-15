# v2 本地部署与复现（Windows 为主，其它平台等价）

## 后端（PostgreSQL + Redis）
1. 安装依赖：`python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.lock`。
2. 基础容器（回环绑定）：
   - `docker run -d --name ta2-postgres -e POSTGRES_PASSWORD=postgres -p 127.0.0.1:55432:5432 pgvector/pgvector:pg16`
   - `docker run -d --name ta2-redis -p 127.0.0.1:56379:6379 redis:7-alpine`
3. 运行角色与迁移：
   - `set DATABASE_ADMIN_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55432/trade_agent`
   - `set DATABASE_URL=postgresql+psycopg://trade_app:trade_app_dev_password@127.0.0.1:55432/trade_agent`
   - `python -m app migrate --json`
   - `docker exec -i ta2-postgres psql -U postgres -d trade_agent -f - < ops/postgres/roles.sql`
4. 测试：`python -m pytest tests/v2 -q`（本地级 P 系列）；v1 回归：`python -m pytest tests/test_m1_inquiry.py ... tests/test_m5_ops.py -q`；或 `python scripts/v2_ops.py test-integration`。

## 前端（Next.js 工作台）
- 需要 API 在 `http://127.0.0.1:8080`（`python -m app serve`，demo 环境内嵌 worker）。
- `cd apps/web && npm ci && set API_ORIGIN=http://127.0.0.1:8080`。
- 构建：`node node_modules/next/dist/bin/next build`；若 Windows 沙箱对 `.next/trace` 报 EPERM，可加预加载 `node -r ../../scripts/next-no-trace.cjs node_modules/next/dist/bin/next build`（仅丢弃遥测 trace，不改业务代码；CI Linux 不需要）。
- 启动：`node node_modules/next/dist/bin/next start -p 3000`；访问 `/login`（演示身份，仅 demo）或 `/auth/login`（OIDC）。工作区已包含一次构建产物（`apps/web/.next` 不入 Git）。
- 浏览器走查（自动启动隔离 API+Next+Edge headless，输出 8 张截图）：`python scripts/v2_browser_smoke.py`。

## 集成 Compose（隔离，回环端口；未在本机实跑）
`docker compose -f ops/compose/docker-compose.integration.yml config` 已通过。`up -d --build` 将启动 postgres(pgvector)/redis/migrate/api/worker(Celery)/dispatcher/web/oidc-stub/graph-stub/erp-stub（观测用 `--profile observability`）。环境为 staging 安全起步：OIDC、无演示路由、演示时钟禁用、外发关闭、无真实凭据；OIDC 替身仅本地测试身份，非真实 IdP。

## Helm
```
docker run --rm -v "E:\Study\12_15\trade-agent\ops\helm:/apps" alpine/helm:3.17.2 lint /apps/trade-agent -f /apps/trade-agent/values-staging.yaml
docker run --rm -v "E:\Study\12_15\trade-agent\ops\helm:/apps" alpine/helm:3.17.2 template trade /apps/trade-agent -f /apps/trade-agent/values-production.yaml > /dev/null
```
Chart 含 values.schema.json、迁移 pre-install/pre-upgrade Job、滚动升级（maxUnavailable=0）、探针、只读根文件系统、NetworkPolicy、PDB、External Secret 引用；values-*.yaml 的镜像 digest 为占位符，待 CI 构建后填写。

## 代码生成
- OpenAPI：`python scripts/export_openapi.py` → `docs/openapi.json`；`python scripts/generate_web_types.py` → `apps/web/lib/api-types.ts`。
- 运维等价入口：`scripts/v2_ops.py <target>`（doctor / baseline / integration-up / migrate-test / test-domain / test-integration / test-browser / eval-offline / chaos-local / verify-migration / restore-drill / load-test / helm-check / secret-scan / release-report）；产物写 `artifacts/<run_id>/evidence.json`。
- CI：`.github/workflows/ci.yml`（secret-scan、域测试+评测、PG/Redis 集成测试、前端类型/构建、Docker 构建）。
