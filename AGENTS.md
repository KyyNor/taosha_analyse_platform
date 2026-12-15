# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## 项目概览

**淘沙数据分析与猎诈风控平台（FraudHunter）** 是聚焦数据分析与企业级实时风控反诈的平台，核心涵盖指标管理、离线/实时宽表加工、指标数据查询、风控规则引擎、历史回测与实时告警管控，以及 RBAC 层级权限管理。

> **历史归档说明**：原旧问数（Agent / DeepAgents / NL2SQL / 语义元数据 / Qdrant / Langfuse / Playwright / FineReport / GLM-OCR）模块已归档于 Git Tag `archive/pre-qa-removal-20261208`，并独立演进至 `KyyNor/taosha_insight`。详见 `docs/archive/pre-qa-removal-20261208-inventory.md`。

**技术栈：**
- **后端**: FastAPI + SQLAlchemy 2.0 + DuckDB + PySpark / Hive JDBC + APScheduler
- **前端**: Next.js 14 (App Router) + React 18 + Tailwind CSS + Radix UI + Recharts
- **数据库**: MySQL (元数据与权限) + PostgreSQL / DuckDB Parquet (分析宽表与实时数据)
- **消息队列**: Kafka (实时数据消费)
- **工作流调度**: DolphinScheduler (离线指标任务) + APScheduler (平台定时任务)

## 开发命令

### 环境准备

```bash
# 后端依赖管理（使用 uv）
uv sync

# 前端依赖管理
cd frontend && npm install
```

### 启动服务

```bash
# 启动后端 (端口 50011)
./sbackend.sh
# 或手动启动: cd backend && uv run uvicorn main:app --workers=2 --port=50011

# 启动前端 (端口 50020)
./sfrontend.sh
# 或手动启动: cd frontend && npm run dev
```

### 其他常用命令

```bash
# 后端全量单测
uv run pytest tests/backend -q

# 前端 TypeScript 检查
(cd frontend && npx tsc --noEmit --incremental false)

# 前端构建
(cd frontend && npm run build)

# 前端代码检查
(cd frontend && npm run lint)

# 生成测试Token
python backend/scripts/generate_token.py --user-id "test001" --user-name "测试用户" --branch-no "DEPT001" --branch-name "技术部" --role-id-list "淘沙管理员" --expire-hours 24
```

## 核心架构

### 后端架构

**启动流程** (`backend/main.py`):
```
WorkerManager 初始化
→ 数据库表创建与页面同步 (每个worker，仅同步 pages.yaml 白名单页面)
→ 宽表快照 Schema 与存储后端配置校验 (每个worker)
→ 实时数据消费者启动 (仅一个worker，可选，受 .startup_lock 保护)
→ 统一调度服务启动 (按 worker 任务组分配)
```

**关键设计：**
- **多worker协调**: 使用 `WorkerManager` 与 `.startup_lock` 文件锁确保单例服务只初始化一次、定时任务按组均衡分布
- **统一调度服务**: 基于 APScheduler 的定时任务管理
  - 实时指标生成与模型预警 (`generate_realtime_wide_table_job`)
  - PostgreSQL 历史数据清理 (`postgres_data_cleanup`)
  - MySQL 历史数据清理 (`mysql_data_cleanup`)
  - Parquet 无引用版本目录清理 (`parquet_cleanup`)
  - 双写存储对账 (`dual_store_reconcile`)
  - 离线宽表同步 (`offline_wide_table_job`) 与受害人预警发送 (`victim_alert_send_job`) 支持 DolphinScheduler 入口调度
- **数据库会话管理**: 使用依赖注入 `db: Session = Depends(get_db)` 或上下文管理器 `with get_db_session() as db`

**目录结构：**
```
backend/
├── api/                    # API路由层
│   ├── entity_routes.py           # 实体管理（部门/角色）
│   ├── permission_routes.py       # 权限管理
│   ├── login_record_routes.py     # 登录记录
│   └── fraudhunter/               # 猎诈系统API
│       ├── indicator_routes.py                  # 指标定义
│       ├── indicator_task_routes.py             # 指标任务
│       ├── indicator_query_routes.py            # 指标数据查询
│       ├── model_routes.py                      # 风控模型（规则引擎）
│       ├── wide_table_routes.py                 # 宽表版本与快照
│       ├── alert_control_record_routes.py       # 告警管控记录
│       ├── system_config_routes.py              # 系统配置与维表管理
│       ├── dry_run_task_routes.py               # 任务试运行与回测
│       ├── backend_compare_routes.py            # PG vs DuckDB 对比
│       └── internal_wide_table_store_routes.py  # DS delegate 模式内部存储接口
├── services/               # 业务逻辑层
│   ├── fraudhunter/        # 猎诈业务服务
│   │   ├── indicator_service/       # 指标管理与查询
│   │   ├── model_service/           # 风控模型、规则引擎、回测、实时消费
│   │   ├── wide_table_service/      # 离线/实时宽表同步、版本与双存储管理
│   │   ├── dry_run_task_service/    # 任务验证服务
│   │   ├── province_card_bin_service.py
│   │   ├── victim_entry_service.py
│   │   ├── sequence_service.py
│   │   └── system_config_service.py
│   ├── dolphinscheduler/   # DolphinScheduler 工作流集成
│   ├── scheduler/          # 统一调度服务 (APScheduler)
│   ├── token_service.py    # JWT Token 服务
│   ├── page_discovery_service.py
│   ├── permission_service.py
│   ├── hierarchical_permission_service.py
│   └── permission_assignment_service.py
├── domain/                 # 纯领域逻辑
│   └── wide_table/
│       └── version_delta.py
├── models/                 # SQLAlchemy ORM模型
│   ├── db_base.py
│   ├── permission_models.py
│   └── fraudhunter/
├── repositories/           # 数据访问层
│   ├── base_repository.py
│   └── permission_repository.py
├── middleware/             # 认证中间件
│   └── auth_middleware.py
├── schemas/                # Pydantic 验证模型
├── utils/                  # 工具类
│   ├── config.py                # YAML 配置管理（向后兼容忽略已废弃配置节）
│   ├── logger.py                # Loguru 日志
│   ├── spark_utils.py           # Spark/Hive JDBC 工具（读取 query_engine.spark.*）
│   ├── analyze_db_utils.py      # PostgreSQL/AnalyzeDB 宽表工具
│   ├── excel_exporter.py        # Excel 导出工具
│   └── worker_manager.py        # 多 worker 协调
└── config/                 # 配置文件
    ├── config.yaml.example      # 配置模板
    └── pages.yaml               # 页面权限白名单配置
```

### FraudHunter 核心业务逻辑

**四层架构：**
```
指标层 (Indicator) → 宽表层 (Wide Table) → 模型层 (Model) → 告警层 (Alert)
```

1. **指标层** (`indicator_service/`)
   - 指标定义：支持多种数据类型 (`integer`/`float`/`string`/`date`/`enum`/`boolean`)
   - 指标任务：SQL 校验、版本管理、DolphinScheduler 发布、数据预览
   - 指标查询：`indicator_query_service.py` 提供宽表快照指标数据查询

2. **宽表层** (`wide_table_service/`)
   - **双版本与双存储机制**：离线宽表（Spark/Hive → PostgreSQL / DuckDB Parquet）+ 实时宽表（Kafka 增量）
   - 版本管理：版本号、版本哈希、快照追踪、指标列级增量同步
   - 智能降级：实时宽表异常时自动降级到离线宽表

3. **模型层** (`model_service/`)
   - **规则引擎 v2.1.0** (`rule_engine.py`): 可视化规则配置转 SQL
     - 支持多层嵌套规则组 (AND/OR 逻辑)
     - 支持值表达式：常量值、指标引用、时间函数、数学函数
     - 支持 DuckDB 与 PostgreSQL/Spark SQL 评估
   - **回测系统**: 历史数据验证、结果导出
   - **实时任务**: Kafka 消费、DuckDB/PG 加工、模型匹配、告警与受害人预警生成

4. **告警层** (`alert_control_record_routes.py`)
   - 命中记录生成、告警管控追踪、按机构与多条件筛选及 Excel 导出

### 前端架构

**目录结构：**
```
frontend/
├── app/                    # Next.js App Router
│   ├── layout.tsx               # 根布局
│   ├── page.tsx                 # 默认入口（重定向至 /fraudhunter/alert-control-records）
│   ├── (main)/                  # 路由组 - 主应用内容
│   │   ├── layout.tsx               # 主布局 (Header)
│   │   ├── info/                   # 登录/权限提示页
│   │   ├── fraudhunter/            # 猎诈系统页面
│   │   │   ├── indicators/             # 指标管理
│   │   │   ├── indicator-tasks/        # 指标任务
│   │   │   ├── indicator-query/        # 指标数据查询
│   │   │   ├── risk-control-models/    # 风控模型
│   │   │   ├── wide-table-versions/    # 宽表版本
│   │   │   ├── alert-control-records/  # 告警记录
│   │   │   ├── historical-model-analysis/ # 历史模型分析
│   │   │   ├── dry-run/                # 模型试运行
│   │   │   ├── general-config/         # 通用配置
│   │   │   └── system-config/          # 系统配置（含省市卡BIN与受害人录入维表）
│   │   └── admin/                  # 管理员页面
│   │       ├── departments/            # 部门管理
│   │       ├── roles/                  # 角色管理
│   │       ├── permissions/            # 权限管理
│   │       └── login-records/          # 登录记录
│   └── not-found.tsx           # 404页面
├── components/             # React组件
│   ├── ui/                      # Radix UI 基础组件 (shadcn/ui)
│   ├── charts/                  # 图表组件（LineChart，基于 Recharts）
│   ├── fraudhunter/             # 猎诈业务组件（RuleBuilder 等）
│   └── layout/                  # 布局组件 (Header)
└── lib/                    # 工具和服务
    ├── api.ts                   # Axios 配置 (拦截器、错误处理)
    ├── services/                # API 服务层（fraudhunterService & fraudhunter/*）
    ├── state/                   # React Context 状态管理 (app, theme)
    └── utils/                   # 格式化与下载工具
```

**API集成：**
- 基础路径: `/api/taosha/v1` (通过 Next.js 重写代理到后端 50011)
- 前端 basePath: `/taosha`
- Token 优先级: URL 参数 → Cookie → Header

## 配置管理

**后端配置** (`backend/config/config.yaml`，模板见 `backend/config/config.yaml.example`):
- 应用设置: `app.*`, `secret_key`, `logging.*`
- 元数据与权限库: `taosha_db.mysql.*`
- Spark JDBC（供 FraudHunter 离线同步与试运行）: `query_engine.spark.*`, `query_engine.jdbc_driver_jar`
- PySpark: `pyspark.*`
- DolphinScheduler: `dolphinscheduler.*`
- FraudHunter: `fraudhunter.{analyze_db,wide_table,duck_compute,internal_api,pg_partition_export,realtime_data,alert_control,victim_alert}`
- 调度: `scheduler.*`
- **向后兼容**: `backend/utils/config.py` 对生产环境既有 `config.yaml` 中残留的旧问数配置节及旧环境变量自动忽略，不阻塞启动。

**前端环境变量** (`.env.local`):
```
NEXT_PUBLIC_API_BASE=/api/taosha/v1
```

## 重要实现细节

### 数据库会话管理模式

```python
# FastAPI依赖注入模式（推荐用于API路由）
async def endpoint_handler(
    db: Session = Depends(get_db)  # 自动提交/回滚
):
    pass

# 上下文管理器模式（用于后台任务）
with get_db_session() as db:
    pass  # 自动提交/回滚
```

### PySpark环境配置

使用 PySpark 前提条件：
1. 新建 `bdspk` 用户，`bigdata` 组
2. 拷贝 spark 目录到执行脚本的机器
3. 添加环境变量到 `~/.bashrc`:
```bash
export SPARK_HOME=/data/spark-3.1.3-bin-hadoop3.2
export HADOOP_CONF_DIR=$SPARK_HOME/conf
export HIVE_CONF_DIR=$SPARK_HOME/conf
export PYTHONPATH=$SPARK_HOME/python:$SPARK_HOME/python/lib/py4j-*.zip:$PYTHONPATH
```
4. 拷贝 jdk8 到 `~/jdk8` 目录
5. 注意：主机名不能有下划线
