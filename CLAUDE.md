# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概览

**淘沙数据分析与猎诈风控平台（FraudHunter）** 是聚焦数据分析与企业级实时风控反诈的平台，核心涵盖指标管理、离线/实时宽表加工、指标数据查询、风控规则引擎、历史回测、实时告警管控以及企业级 RBAC 权限管理。

> **历史归档说明**：原旧问数（Agent / DeepAgents / NL2SQL / 语义元数据 / Qdrant / Langfuse / Playwright / FineReport / GLM-OCR）模块已归档于 Git Tag `archive/pre-qa-removal-20261208`，并独立演进至 `KyyNor/taosha_insight`。详见 `docs/archive/pre-qa-removal-20261208-inventory.md`。

**技术栈：**
- **后端**: FastAPI + SQLAlchemy 2.0 + DuckDB + PySpark / Hive JDBC + APScheduler
- **前端**: Next.js 14 (App Router) + React 18 + Tailwind CSS + Radix UI + Recharts
- **数据库**: MySQL (元数据与权限) + PostgreSQL / DuckDB Parquet (分析宽表与实时数据)
- **消息队列**: Kafka (实时数据消费)
- **任务调度**: DolphinScheduler (离线指标任务) + APScheduler (平台定时任务)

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
# 后端测试
uv run pytest tests/backend -q

# 离线宽表同步模块测试
uv run pytest tests/backend/modules/wide_table_sync -q

# 前端构建
(cd frontend && npm run build)

# 前端代码检查
(cd frontend && npm run lint)

# 前端 TypeScript 检查（不生成增量缓存）
(cd frontend && npx tsc --noEmit --incremental false)

# 生成测试Token
python backend/scripts/generate_token.py --user-id "test001" --user-name "测试用户" --branch-no "DEPT001" --branch-name "技术部" --role-id-list "淘沙管理员" --expire-hours 24
```

## 核心架构

### 后端架构

**启动流程** (`backend/main.py`):
```
WorkerManager 初始化
→ 数据库表创建和页面同步 (每个worker，仅同步 pages.yaml 白名单页面)
→ 宽表快照 Schema 与存储后端配置校验 (每个worker)
→ 实时数据消费者启动 (仅一个worker，可选，受 .startup_lock 保护)
→ 统一调度服务启动 (按 worker 任务组分配)
```

**关键设计：**
- **多worker同步**: 使用 `WorkerManager` 与 `.startup_lock` 文件锁确保单例服务只初始化一次、定时任务分组调度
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
│       ├── indicator_query_routes.py            # 指标查询
│       ├── model_routes.py                      # 风控模型（规则引擎）
│       ├── wide_table_routes.py                 # 宽表版本
│       ├── alert_control_record_routes.py       # 告警记录
│       ├── system_config_routes.py              # 系统配置与维表管理
│       ├── dry_run_task_routes.py               # 任务干运行
│       ├── backend_compare_routes.py            # PG vs DuckDB 对比
│       └── internal_wide_table_store_routes.py  # DS delegate 模式内部存储接口
├── services/               # 业务逻辑层
│   ├── fraudhunter/        # 猎诈业务服务
│   │   ├── indicator_service/       # 指标管理
│   │   │   ├── indicator_manager.py         # 指标CRUD
│   │   │   ├── indicator_task_manager.py    # 指标任务管理
│   │   │   ├── sql_validator.py             # SQL验证器
│   │   │   └── indicator_query_service.py   # 指标查询服务
│   │   ├── model_service/           # 风控模型和规则引擎
│   │   │   ├── rule_engine.py               # 规则引擎 v2.1.0
│   │   │   ├── model_executor.py            # 模型执行器
│   │   │   ├── realtime_consumer.py         # Kafka实时数据消费
│   │   │   ├── duckdb_analyze_pool.py       # DuckDB分析池
│   │   │   └── risk_control_model_manager.py
│   │   ├── wide_table_service/      # 宽表同步与双存储
│   │   │   ├── sync_service.py              # 宽表同步服务
│   │   │   ├── version_manager.py           # 版本管理器
│   │   │   └── store/                       # PG / DuckDB / Delegate 存储层
│   │   ├── dry_run_task_service/    # 任务验证服务
│   │   ├── province_card_bin_service.py
│   │   ├── victim_entry_service.py
│   │   ├── sequence_service.py
│   │   └── system_config_service.py # 系统配置管理
│   ├── dolphinscheduler/   # DolphinScheduler 工作流服务
│   ├── scheduler/          # 统一调度服务
│   │   ├── scheduler_service.py     # APScheduler封装
│   │   └── jobs/                    # 定时任务实现
│   └── token_service.py    # JWT Token服务
├── domain/                 # 纯领域逻辑（不依赖数据库和外部服务）
│   └── wide_table/
│       └── version_delta.py     # 离线宽表指标版本差异计算
├── models/                 # SQLAlchemy ORM模型
│   ├── db_base.py               # 数据库连接和会话管理
│   ├── permission_models.py     # 权限角色模型
│   └── fraudhunter/             # 猎诈数据模型
│       ├── indicator.py              # 指标定义和任务
│       ├── wide_table.py             # 宽表版本和快照
│       ├── risk_control_model.py     # 风控模型和规则
│       ├── dry_run_task.py           # 任务验证模型
│       └── model_execution_tracking.py
├── repositories/           # 数据访问层
├── middleware/             # 中间件
│   └── auth_middleware.py       # 认证中间件
├── schemas/                # Pydantic验证模型
├── utils/                  # 工具类
│   ├── config.py                # YAML配置管理（向后兼容忽略已废弃配置节）
│   ├── logger.py                # Loguru日志
│   ├── spark_utils.py           # Spark/Hive JDBC 工具（读取 query_engine.spark.*）
│   ├── analyze_db_utils.py      # PostgreSQL/AnalyzeDB宽表DDL、分区和增量合并
│   ├── excel_exporter.py        # Excel 导出工具
│   └── worker_manager.py        # 多worker协调
└── config/                 # 配置文件
    ├── config.yaml.example      # 配置模板
    └── pages.yaml               # 页面白名单配置
```

### FraudHunter 核心业务逻辑

**四层架构：**
```
指标层 (Indicator) → 宽表层 (Wide Table) → 模型层 (Model) → 告警层 (Alert)
```

1. **指标层** (`indicator_service/`)
   - 指标定义：支持多种数据类型 (`integer`/`float`/`string`/`date`/`enum`/`boolean`)
   - 指标任务：SQL 生成、版本管理、上线发布、数据预览
   - 指标查询：基于宽表快照的多维指标数据查询

2. **宽表层** (`wide_table_service/`)
   - **双版本与双存储机制**：离线宽表（Spark/Hive → PostgreSQL / DuckDB Parquet）+ 实时宽表（Kafka 增量）
   - 版本管理：版本号、版本哈希、快照追踪
   - 离线宽表支持指标列级增量：复用未变化指标，仅重算新增或版本变化的指标
   - 无可复用历史分区时自动回退到全量同步，并输出候选淘汰诊断日志
   - 智能降级：实时宽表异常时自动降级到离线宽表

3. **模型层** (`model_service/`)
   - **规则引擎 v2.1.0** (`rule_engine.py`): 可视化规则配置转 SQL
     - 支持多层嵌套规则组 (AND/OR 逻辑)
     - 支持值表达式：常量值、指标引用、时间函数、数学函数
     - DuckDB `list_filter` 批量匹配
     - Spark SQL / PostgreSQL 离线计算
   - **回测系统**: 历史数据验证、结果导出
   - **实时任务**: Kafka 消费、DuckDB 加工、模型匹配、告警与受害人预警生成

4. **告警层** (`alert_control_record_routes.py`)
   - 命中记录生成、告警管控追踪、Excel 导出
   - 告警记录列表展示机构号，支持按机构号精确筛选；相同筛选条件同步作用于 Excel 导出

**实时处理链路：**
```
Kafka Canal数据 → RealtimeDataConsumer (DuckDB/PG加工)
→ 定时任务 (generate_realtime_wide_table_job)
→ 实时指标计算 + LEFT JOIN离线宽表 → 规则引擎匹配 → 告警生成
```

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
│   │   │   ├── indicator-query/        # 指标查询
│   │   │   ├── risk-control-models/    # 风控模型
│   │   │   ├── wide-table-versions/    # 宽表版本
│   │   │   ├── alert-control-records/  # 告警记录
│   │   │   ├── historical-model-analysis/ # 历史模型分析
│   │   │   ├── dry-run/                # 模型测试
│   │   │   ├── general-config/         # 通用配置
│   │   │   └── system-config/          # 系统配置（含省市卡BIN与受害人录入维表）
│   │   └── admin/                  # 管理员页面
│   │       ├── departments/            # 部门管理
│   │       ├── roles/                  # 角色管理
│   │       ├── permissions/            # 权限管理
│   │       └── login-records/          # 登录记录
│   └── not-found.tsx           # 404页面
├── components/             # React组件
│   ├── ui/                      # Radix UI基础组件 (shadcn/ui)
│   ├── charts/                  # 图表组件（LineChart，基于 Recharts）
│   ├── fraudhunter/             # 猎诈业务组件
│   │   └── model/
│   │       ├── RuleBuilder.tsx         # 可视化规则构建器
│   │       ├── ConditionRuleEditor.tsx # 条件规则编辑器
│   │       ├── IndicatorCombobox.tsx   # 指标选择器
│   │       └── RuleImportExport.tsx    # 规则导入导出
│   └── layout/                  # 布局组件
│       └── Header.tsx              # 主导航头
└── lib/                    # 工具和服务
    ├── api.ts                   # Axios配置 (拦截器、错误处理)
    ├── services/                # API服务层
    │   ├── fraudhunterService.ts   # FraudHunter API
    │   └── fraudhunter/            # FraudHunter子模块
    ├── state/                   # React Context状态管理
    │   ├── app.tsx                 # 全局状态
    │   └── theme.tsx               # 主题状态
    └── utils/                   # 工具函数
        ├── formatUtils.ts          # 格式化工具
        └── downloadUtils.ts        # 下载工具
```

**API集成：**
- 基础路径: `/api/taosha/v1` (通过 Next.js 重写代理到后端 50011)
- 前端 basePath: `/taosha`
- Token 优先级: URL 参数 → Cookie → Header

## 配置管理

**后端配置** (`backend/config/config.yaml`，模板见 `backend/config/config.yaml.example`):
- 应用设置: `app.workers`, `app.debug`, `secret_key`, `logging.*`
- 元数据与权限库: `taosha_db.mysql.*`
- Spark JDBC（供 FraudHunter 离线同步与试运行使用）: `query_engine.spark.*`, `query_engine.jdbc_driver_jar`
- PySpark: `pyspark.*` (大数据处理)
- DolphinScheduler: `dolphinscheduler.*`
- FraudHunter: `fraudhunter.{analyze_db,wide_table,duck_compute,internal_api,pg_partition_export,realtime_data,alert_control,victim_alert}`
- 调度: `scheduler.*`
- **向后兼容**: `backend/utils/config.py` 对生产环境既有 `config.yaml` 中残留的旧问数配置节及旧环境变量自动忽略，不阻塞启动。

**前端环境变量** (`.env.local`):
```
NEXT_PUBLIC_API_BASE=/api/taosha/v1
```

**前端配置** (`next.config.mjs`):
- basePath: `/taosha`
- API重写: `/api/*` → `http://localhost:50011/api/*`

## 重要实现细节

### 多Worker环境启动锁

位于 `backend/main.py:_acquire_startup_lock()`，使用文件锁 (`.startup_lock`) 确保在多worker环境下只有一个进程执行实时数据消费者等单例服务初始化；定时任务通过 `WorkerManager` 按任务组均衡分配。锁文件包含 PID 和时间戳，10分钟过期机制。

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

### 离线宽表同步与增量策略

核心实现位于 `backend/services/fraudhunter/wide_table_service/sync_service.py`，版本差异计算位于 `backend/domain/wide_table/version_delta.py`。

同步流程：

1. 优先选择 `target` 版本，否则使用 `current` 版本。
2. 按配置的 `fraudhunter_wide_table_sync_lookback_days` 计算需要处理的 ETL 日期。
3. 同一宽表、日期和版本哈希已有 `ready` 快照时直接跳过。
4. 从最近 10 个 `current/history` 版本中查找可复用物理分区，表名格式为 `{wide_table_name}_{version_hash前8位}_{YYYYMMDD}`；分区必须存在且行数大于 0。
5. 使用 `WideTableComparator.diff()` 将指标分为：
   - `static_cols`：指标版本未变化，直接从旧分区复制。
   - `changed_cols`：指标版本发生变化，重新执行 Spark PIVOT。
   - `new_cols`：新增指标，重新执行 Spark PIVOT。
   - `removed_cols`：目标版本已删除，不写入新表。
6. 有可复用分区且指标发生变化时，使用 PostgreSQL `INSERT ... SELECT` 合并静态列和增量辅助表；无可复用分区时执行全量同步。
7. 指标完全未变化且存在可复用分区时跳过新快照生成。

这里的“增量”是**指标列级/版本级增量**，不是按源数据新增、修改行进行 CDC 增量更新。源数据变化但版本哈希不变时，已有 `ready` 快照不会自动刷新。

全量回退排查可检索以下日志前缀：

- `[增量诊断] 版本候选收集完成`：查看选中版本和全部复制候选。
- `[增量诊断] 淘汰候选`：查看候选分区及淘汰原因。
- `[增量诊断] 选中可复用旧分区`：查看最终复用的分区、行数和指标数。
- `[全量回退诊断]`：汇总无候选、分区不存在、空分区或行数查询失败等原因。
- `[全量回退]`：记录最终进入全量同步时的宽表、日期、目标版本和原因。

### 告警管控记录查询

页面位于 `frontend/app/(main)/fraudhunter/alert-control-records/page.tsx`，后端接口位于 `backend/api/fraudhunter/alert_control_record_routes.py`。

- 日期范围允许从开始或结束任一端切换；若范围倒序，页面会自动同步另一端。
- “今天”和“最近一周”只是快捷赋值，不会锁定后续日期选择。
- `branch_no` 已存储并建立索引，列表展示机构号并支持精确筛选。
- 列表与 Excel 导出共用 `AlertControlFilters` 和 `_apply_filters()`，新增筛选条件时必须同时检查列表、导出请求 Schema 和前端类型。

### 规则引擎SQL生成

规则引擎位于 `backend/services/fraudhunter/model_service/rule_engine.py`，支持：
- **值表达式类型**: 常量值、指标引用、时间函数、数学函数
- **运算符**: 等于、不等于、大于、小于、包含、正则匹配等
- **逻辑运算**: AND/OR 嵌套规则组
- **SQL生成**: DuckDB `list_filter` 批量匹配、Spark SQL / PostgreSQL 离线计算

## 调试技巧

### 后端调试

- **日志**: 使用 Loguru 结构化日志，日志文件位于 `backend/logs/`
- **API文档**: FastAPI 自动生成 Swagger UI `http://localhost:50011/docs`
- **离线宽表回退**: 在日志中检索 `[全量回退诊断]`，再用同一 `wide_table` 和 `etl_date` 追踪此前的 `[增量诊断]`

### 循环引用注意事项

- `backend/services/__init__.py`、`model_service/__init__.py` 和 `wide_table_service/__init__.py` 会集中导出子模块，新增顶层导入前必须检查反向依赖。
- `sync_service.py` 不要在模块顶层导入 `utils.analyze_db_utils`；后者会反向导入宽表数值类型工具和 `SystemConfigManager`，可能经包初始化重新进入 `sync_service.py`。当前使用方法内延迟导入规避初始化循环。
- 排查时应区分“顶层初始化循环”和“方法运行时延迟导入”；前者可能触发 `partially initialized module`，后者通常用于主动拆环。

### 前端调试

- **网络面板**: 查看 API 请求与鉴权状态
- **React DevTools**: 调试组件状态和 Context
- **类型与构建检查**: 使用 `npx tsc --noEmit --incremental false` 与 `npm run build` 检查问题

## 关键技术点

| 技术 | 用途 |
|------|------|
| FastAPI | 后端 REST API 框架 |
| SQLAlchemy 2.0 | ORM 数据库操作 |
| DuckDB | 本地/远程 OLAP 与 Parquet 查询引擎 |
| PySpark / Hive JDBC | 大数据离线指标计算与宽表同步 |
| APScheduler | 定时任务调度 |
| DolphinScheduler | 离线指标任务工作流调度 |
| Kafka | 实时数据消费 |
| Next.js 14 | 前端框架 (App Router) |
| Recharts | 历史模型分析图表渲染 |
| Tailwind CSS | 样式系统 |
| Radix UI | 无头 UI 组件库 |
| shadcn/ui | UI 组件基础 |

## 常见任务

### 修改FraudHunter规则

1. 前端使用 `RuleBuilder.tsx` 可视化配置规则
2. 后端 `rule_engine.py` 将规则配置编译为 SQL
3. 回测验证: 调用模型回测 API 测试历史数据
4. 上线发布: 模型状态 → online

### 数据库迁移

- 当前不使用 Alembic
- 直接修改 `models/` 中的模型类（严禁在启动逻辑中自动执行 `DROP TABLE`）
- SQLAlchemy 2.0 支持自动模式更新（开发环境）

### 添加新的定时任务

在 `backend/main.py:_start_scheduler_service()` 中注册并分配任务组：
```python
scheduler_service.add_interval_job(
    func=your_job_function,
    seconds=interval,
    job_id='unique_job_id',
    job_name='任务名称'
)
```

## PySpark环境配置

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
