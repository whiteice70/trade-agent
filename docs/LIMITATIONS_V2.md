# v2 限制与未验证项（不夸大通过范围）

## 已实测（本地 L 级）
- T01–T36 v1 回归（含生产守卫调整）与 P01–P19、P20/P23/P24 本地部分全部通过（结果见 `docs/reports/test_v1_full.txt`、`test_v2.txt`）；真实 PostgreSQL 16+pgvector、Redis 7、协议桩 OIDC/Graph/ERP、MCP stdio 子进程、Edge headless 真实 Next.js。
- Helm lint/template（staging/production，12 资源）；Compose 仅 `config`；secret 扫描无发现；逻辑备份恢复演练；30s@5/s + 20 突发 压测 smoke。

## 未执行 / 未验证
- **真实服务**：企业 IdP、Microsoft 365（读/草稿/发送/回执/退信）、真实 ERP、真实模型、Langfuse 均未连接；live 仅本地 OpenAI 兼容桩。P06–P09、P18、P24 的 R 级仅协议桩通过，不能替代真实试点。
- **模型路由/影子评估/Langfuse**：未实现独立 provider router 与影子双候选评估；Langfuse 仅配置项（OTel span/日志/指标脱敏已验证）。
- **PG 生产运维**：WAL 连续归档/PITR、备份加密、跨主机恢复、连接池/锁等待压测未执行；演练仅逻辑 dump，RPO 仅代表该次备份。
- **Docker/K8s**：`docker build` 未执行（网络/耗时），镜像摘要未记录；Compose 全栈未实跑；K8s 未部署（Helm 仅静态渲染/lint）。
- **S 级**：P21 滚动升级/回滚、P22 预发布恢复、P23 告警送达测试接收端、15min@5/s（10 租户/50 会话）容量未执行。本地 30s smoke：入站 P95 225ms 达标；来信→可见下一步 P95 29.2s 未达 15s（SQLite 串行内嵌 worker）。
- **UI 与 PG+Graph**：浏览器走查运行于 SQLite 演示渠道；PG+Graph 的浏览器端到端未跑（各环节由 P 测试覆盖）。
- **依赖安全**：Next.js 15.5.4 被 npm 标记 CVE-2025-66478，未升级到修补版；未接镜像扫描/依赖审计。CI 工作流未在 GitHub Actions 实跑。
- 生产默认禁止：全自动外联、无人审发送、跨租户管理员读正文、真实客户地址冒烟。
