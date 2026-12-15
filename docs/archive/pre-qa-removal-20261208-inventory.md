# Issue #14 下线前归档清单

## 基线快照

- Tag：`archive/pre-qa-removal-20261208`（annotated，已推送 `origin`）
- 基线 SHA：`01e6f6816480d25b3b6063c517c65c3a6e0f0505`
- 创建时间：2026-12-08 22:35:00 +08:00
- 用途：在移除旧问数、OCR、FineReport 模块前保存完整源码快照。Tag 的 peeled commit 和 `origin/main` 基线 SHA 一致。
- 恢复源码：`git checkout -b restore/pre-qa-removal archive/pre-qa-removal-20261208`，或 `git archive --format=tar.gz -o taosha-pre-qa-removal.tar.gz archive/pre-qa-removal-20261208`。
- 恢复构建：后端按 `pyproject.toml`、`uv.lock`、`requirements-lock.txt` 执行 `uv sync`；前端在 `frontend/` 执行 `npm ci`（依赖 `package.json` 与 `package-lock.json`）。归档包含 `backend/config/config.yaml.example`，部署私有配置 `backend/config/config.yaml` 不纳入 Git，应从安全备份恢复。

## 本次计划移除范围

- 旧问数与 Agent / DeepAgents、语义元数据、知识库和向量检索相关页面及代码。
- Owner 已确认首页和顶部 Logo 固定跳转 `/fraudhunter/alert-control-records`（模型预警记录）。
- Owner 已确认 OCR 一并移除：`/common-services/ocr`、`/ocr/open_recognize` 和 `docs/README_zh.md`；本 PR 只从菜单与 `pages.yaml` 摘除，后续 PR 删除代码、配置和文档。
- Owner 已确认 FineReport 台账一并移除：`/metadata/fine-reports` 和 `fine_report_sync`；本 PR 先摘除菜单与 `pages.yaml`，后续 PR 删除代码、配置和文档。
- 数据库旧物理表仅列入 DBA 手工评估清单；应用启动及代码运行不得自动删除数据或表。

## 旧物理表（16 张）

| # | 表名 |
|---:|---|
| 1 | `agent_chat_sessions` |
| 2 | `checkpoints` |
| 3 | `checkpoint_blobs` |
| 4 | `checkpoint_writes` |
| 5 | `checkpoint_migrations` |
| 6 | `deepagents_analysis_sessions` |
| 7 | `deepagents_analysis_scores` |
| 8 | `metadata_knowledge_documents` |
| 9 | `metadata_knowledge_fragments` |
| 10 | `system_training_records` |
| 11 | `system_prompt_templates` |
| 12 | `metadata_tables` |
| 13 | `metadata_columns` |
| 14 | `metadata_glossary_terms` |
| 15 | `metadata_relation_field_config` |
| 16 | `metadata_fine_reports` |

`system_pages` 与 `system_permissions` 是平台仍在使用的表，不属于这 16 张旧业务表，也不得 DROP。删除 `pages.yaml` 配置不会清掉生产库中的旧页面及权限行；PR 1 在读取层按当前页面路径白名单隐藏它们，手工清理 SQL 只供 DBA 审核执行。

## 清理前基线数据

以下是阶段 0 审计报告对基线 `01e6f68` 的记录，不代表本 PR 后的规模：

- Python 主依赖 50 项，可选依赖 0 项，开发依赖 1 项；`requirements-lock.txt` 有 203 个锁定包条目（696 行）。
- 前端 `dependencies` 40 项、`devDependencies` 10 项，合计 50 项。
- 后端测试：582 passed、31 skipped、0 failed，45 warnings；审计用时 24.75 秒。跳过项为明确标记的端到端或真实数据库集成占位测试。
- 前端 TypeScript 检查：`tsc --noEmit --incremental false` 通过，0 错误。
- 前端生产构建基线（本 PR 实测，旧页面尚未删除）：`npm run build`（Next.js 14.2.33）通过，静态页面 41/41 生成成功，First Load JS shared by all 为 `87.6 kB`，`.next` 产物总目录体积 `380M`。
