# 淘沙数据分析与猎诈风控平台 (taosha_analyse_platform)

**淘沙数据分析与猎诈风控平台（FraudHunter）** 是面向企业级实时风控与数据分析的平台，聚焦于指标管理、离线/实时宽表加工、可视化风控规则引擎、历史回测、实时告警管控以及企业级 RBAC 权限管理。

> **历史归档说明**：原旧问数（NL2SQL / Agent / DeepAgents / 语义元数据 / Qdrant 向量检索 / FineReport 抓取 / GLM-OCR）模块已于 Issue #14 下线并完整归档至 Git Tag `archive/pre-qa-removal-20261208`，后续独立演进至 [`KyyNor/taosha_insight`](https://github.com/KyyNor/taosha_insight)。完整归档清单与恢复方式见 [docs/archive/pre-qa-removal-20261208-inventory.md](docs/archive/pre-qa-removal-20261208-inventory.md)。

## 核心模块

- **指标层（Indicators & Tasks）**：指标定义、SQL 校验、指标任务版本管理、DolphinScheduler 工作流同步与数据预览
- **宽表层（Wide Tables）**：离线宽表（Spark/Hive → PostgreSQL/DuckDB Parquet 双存储，支持指标列级增量同步）与实时宽表（Kafka 增量消费 + DuckDB 加工）
- **指标查询（Indicator Query）**：基于宽表快照的多维指标数据查询与导出
- **模型层（Risk Control Models & Dry Run）**：可视化规则引擎 v2.1.0（嵌套 AND/OR、常量/指标/时间/数学表达式）、模型试运行与历史回测、历史模型趋势分析
- **告警层（Alert Control Records）**：实时命中记录、告警管控与受害人预警通知、按机构与多条件筛选及 Excel 导出
- **平台权限与运维（Admin）**：JWT 认证、部门/角色实体管理、层级化页面权限分配与登录记录审计

## 技术栈

- **后端**：Python 3.11+、FastAPI、SQLAlchemy 2.0、DuckDB、PySpark / Hive JDBC、APScheduler、Kafka、DolphinScheduler
- **前端**：Next.js 14 (App Router)、React 18、Tailwind CSS、Radix UI (shadcn/ui)、Recharts
- **存储**：MySQL（业务元数据与权限）、PostgreSQL / DuckDB Parquet（分析宽表与实时数据）

## 快速开始

### 1. 准备配置

```bash
cp backend/config/config.yaml.example backend/config/config.yaml
cp backend/.env.example backend/.env
# 按实际环境修改 backend/config/config.yaml 中的 MySQL / PostgreSQL / Kafka / DolphinScheduler 配置
```

如需本地启动基础数据库（MySQL + PostgreSQL）：

```bash
docker compose -f scripts/docker-compose.yml up -d
```

### 2. 安装依赖并启动服务

```bash
# 后端依赖（使用 uv）
uv sync
cd backend && uv run uvicorn main:app --workers=2 --port=50011 --host=0.0.0.0

# 前端依赖与启动
cd frontend && npm install
npm run dev
```

### 3. 常用校验命令

```bash
# 后端全量单测
uv run pytest tests/backend -q

# 前端类型检查与生产构建
cd frontend && npx tsc --noEmit --incremental false && npm run build

# 生成本地测试 Token（默认跳转 /taosha/fraudhunter/alert-control-records）
python backend/scripts/generate_token.py --user-id "test001" --user-name "测试用户" --branch-no "DEPT001" --branch-name "技术部" --role-id-list "淘沙管理员" --expire-hours 24
```
