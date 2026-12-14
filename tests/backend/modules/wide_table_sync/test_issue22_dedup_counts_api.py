"""Issue #22 端到端（真实 ORM + SQLite + FastAPI TestClient）

覆盖 owner 确认的口径：
- 晋升/版本详情只统计首选 read_backend 的 ready 不同日期；
- 仅备用库就绪不计入；双写 15 天不按行数翻倍；首选切换后按新读后端统计；零天边界；
- 指标日期列表与快照列表按 (宽表, 版本, 日期) 去重后再分页/计 total，
  接口返回 available_backends，display_label 不追加存储信息；
- both 直读 PG 物理分区：PG 跳过生成时复用旧分区，ready 时用本版本当日分区；
- PG 跳过（无 ready 快照）不产生幽灵计数。

在独立子进程运行，避免污染 pytest 进程的 sys.modules / settings。
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_backend_root = Path(__file__).parents[4] / "backend"
_config = Path(__file__).parents[1] / "pg_golden" / "config.golden.yaml"

_PRELUDE = f"""
import os, sys, json
os.environ['TAOSHA_CONFIG_FILE'] = {str(_config)!r}
sys.path.insert(0, {str(_backend_root)!r})
os.chdir({str(_backend_root)!r})
import services

from datetime import date, datetime, timedelta
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from models.fraudhunter.wide_table import (
    FraudHunterWideTableVersion,
    FraudHunterWideTableSnapshot,
    FraudHunterIndicatorRunProgress,
)
from models.db_base import get_db
from services.fraudhunter.wide_table_service.version_manager import (
    WideTableVersionManager, count_ready_dates,
)
from services.fraudhunter.wide_table_service.sync_service import WideTableSyncService
from utils.config import settings

settings.fraudhunter_wide_table_offline_store = 'both'
settings.fraudhunter_wide_table_read_backend = 'postgresql'

WT = 'dep_acct_wide_table'
DATE0 = date(2026, 1, 1)


def fresh_db():
    engine = create_engine(
        'sqlite://', connect_args={{'check_same_thread': False}}, poolclass=StaticPool,
    )
    for table in (FraudHunterWideTableVersion, FraudHunterWideTableSnapshot,
                  FraudHunterIndicatorRunProgress):
        table.__table__.create(engine)
    return sessionmaker(bind=engine)()


def add_version(db, vh, status, wt=WT, metadata=None):
    db.add(FraudHunterWideTableVersion(
        wide_table_name=wt, version_hash=vh, indicator_metadata=metadata or {{}},
        status=status, created_at=datetime.now(), updated_at=datetime.now(),
    ))
    db.flush()


def add_snap(db, vh, d, backend='postgresql', status='ready', wt=WT, gen=None, rows=1):
    db.add(FraudHunterWideTableSnapshot(
        wide_table_name=wt, version_hash=vh, etl_date=d,
        parquet_file_path=f"{{wt}}_{{vh[:8] if vh else 'na'}}",
        storage_backend=backend, status=status,
        generation_time=gen or datetime.now(), row_count=rows, column_count=1,
    ))
    db.flush()


def seed_dates(db, vh, count, backends=('postgresql',), start=DATE0):
    for i in range(count):
        for backend in backends:
            add_snap(db, vh, start + timedelta(days=i), backend)


results = {{}}

# ---------------------------------------------------------------------------
# 1) 计数与晋升：首选 PG 100 天 / target 双写 15 天 / 仅 duckdb 30 天
# ---------------------------------------------------------------------------
db = fresh_db()
add_version(db, '11111111', 'current')
add_version(db, '22222222', 'target')
add_version(db, '33333333', 'target')
seed_dates(db, '11111111', 100, ('postgresql', 'duckdb'))
seed_dates(db, '22222222', 15, ('postgresql', 'duckdb'))
seed_dates(db, '33333333', 30, ('duckdb',))

manager = WideTableVersionManager(db)
results['pg_counts'] = [
    count_ready_dates(db, '11111111'),
    count_ready_dates(db, '22222222'),
    count_ready_dates(db, '33333333'),
]
results['pg_promote_is_none'] = manager.check_and_promote_target(WT) is None
results['pg_target_status'] = db.query(FraudHunterWideTableVersion).filter_by(
    version_hash='22222222').first().status

# 切首选读后端为 duckdb：standby 30 天变为可用，但 15 < current*0.5 且 <30，仍不晋升
settings.fraudhunter_wide_table_read_backend = 'duckdb'
results['duck_counts'] = [
    count_ready_dates(db, '11111111'),
    count_ready_dates(db, '22222222'),
    count_ready_dates(db, '33333333'),
]
results['duck_promote_is_none'] = manager.check_and_promote_target(WT) is None

# 零天边界
add_version(db, '44444444', 'target')
results['zero_count'] = count_ready_dates(db, '44444444')
results['zero_promote_is_none'] = manager.check_and_promote_target(WT) is None

# ---------------------------------------------------------------------------
# 2) both 直读物理分区：ready / PG 跳过复用旧分区 / 失败
# ---------------------------------------------------------------------------
ETL = date(2026, 10, 9)
ready = WideTableSyncService._pg_source_for_duckdb(
    {{'status': 'ready', 'row_count': 10}}, 'dep_acct_wide_table_5e6f7a8b', None, ETL)
skip = WideTableSyncService._pg_source_for_duckdb(
    {{'status': 'skipped', 'skip_reason': 'version_unchanged_with_reusable_base'}},
    'dep_acct_wide_table_5e6f7a8b', 'dep_acct_wide_table_1a2b3c4d_20261009', ETL)
failed = WideTableSyncService._pg_source_for_duckdb(
    {{'status': 'failed'}}, 'dep_acct_wide_table_5e6f7a8b', None, ETL)
bad_reuse = WideTableSyncService._pg_source_for_duckdb(
    {{'status': 'skipped', 'skip_reason': 'version_unchanged_with_reusable_base'}},
    'dep_acct_wide_table_5e6f7a8b', '_staging_bad_20261009', ETL)
results['pg_source'] = {{
    'ready': ready,
    'skip': skip,
    'failed': failed,
    'bad_reuse': bad_reuse,
}}

# ---------------------------------------------------------------------------
# 3) 指标日期列表 + 快照列表 + 版本详情（真实路由 + TestClient）
# ---------------------------------------------------------------------------
settings.fraudhunter_wide_table_read_backend = 'postgresql'

from fastapi import FastAPI
from fastapi.testclient import TestClient
from api.fraudhunter.indicator_query_routes import router as iq_router
from api.fraudhunter.wide_table_routes import router as wt_router

db = fresh_db()
add_version(db, '11111111', 'current')
add_version(db, '22222222', 'target')
for i in range(4):
    d = date(2026, 10, 1) + timedelta(days=i)
    add_snap(db, '11111111', d, 'postgresql')
    add_snap(db, '11111111', d, 'duckdb', gen=datetime(2026, 10, 10, 6, 30))
add_snap(db, '22222222', date(2026, 10, 2), 'postgresql')
add_snap(db, '22222222', date(2026, 10, 2), 'duckdb')
# 首选 PG 缺失：只能回退 duckdb
add_snap(db, '11111111', date(2026, 10, 10), 'duckdb')
# 实时快照只有 PG
add_snap(db, None, date(2026, 10, 3), 'postgresql', wt='dep_acct_wide_table_realtime')
db.commit()

app = FastAPI()
app.include_router(iq_router)
app.include_router(wt_router)

def _override():
    yield db

app.dependency_overrides[get_db] = _override
client = TestClient(app)

iq = client.get('/indicator-query/wide-tables', params={{
    'wide_table_type': 'dep_acct_offline', 'page': 1, 'page_size': 2,
}})
results['iq_status'] = iq.status_code
results['iq_body'] = iq.json()

iq2 = client.get('/indicator-query/wide-tables', params={{
    'wide_table_type': 'dep_acct_offline', 'page': 2, 'page_size': 2,
}})
results['iq_page2'] = iq2.json()

snaps = client.get('/wide-table/snapshots', params={{
    'wide_table_name': WT, 'status': 'ready', 'skip': 0, 'limit': 3,
}})
results['snap_status'] = snaps.status_code
results['snap_body'] = snaps.json()

detail = client.get('/wide-table/versions/11111111')
results['detail_status'] = detail.status_code
results['detail_body'] = detail.json()

rt = client.get('/indicator-query/wide-tables', params={{
    'wide_table_type': 'dep_acct_realtime',
}})
results['rt_body'] = rt.json()

# PG 跳过生成：同一日期只有 duckdb ready，首选 PG 计数不应包含它
results['skip_only_duck_count'] = count_ready_dates(db, '99999999')
add_snap(db, '99999999', ETL, 'duckdb')
db.commit()
results['skip_duck_only_count'] = count_ready_dates(db, '99999999')

print('RESULT_JSON=' + json.dumps(results, default=str, ensure_ascii=False))
"""


def _run():
    proc = subprocess.run(
        [sys.executable, "-c", _PRELUDE],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        pytest.fail(proc.stdout[-3000:] + proc.stderr[-5000:])
    marker = "RESULT_JSON="
    line = next(
        (ln for ln in reversed(proc.stdout.splitlines()) if ln.startswith(marker)),
        None,
    )
    assert line, proc.stdout[-3000:]
    return json.loads(line[len(marker):])


@pytest.fixture(scope="module")
def result():
    return _run()


def test_promotion_counts_only_preferred_backend(result):
    # current 100 天、target 15 天（双写）、standby 30 天（仅 duckdb）
    assert result["pg_counts"] == [100, 15, 0]
    assert result["pg_promote_is_none"] is True
    assert result["pg_target_status"] == "target"

    # 首选切到 duckdb：standby 30 天可见，但阈值仍未满足
    assert result["duck_counts"] == [100, 15, 30]
    assert result["duck_promote_is_none"] is True

    assert result["zero_count"] == 0
    assert result["zero_promote_is_none"] is True


def test_both_reads_pg_physical_partition(result):
    source = result["pg_source"]
    assert source["ready"] == {
        "table": "dep_acct_wide_table_5e6f7a8b_20261009",
        "rows": 10,
        "kind": "current_version",
        "is_partition": True,
    }
    assert source["skip"] == {
        "table": "dep_acct_wide_table_1a2b3c4d_20261009",
        "rows": None,
        "kind": "reusable_base",
        "is_partition": True,
    }
    assert source["failed"] is None
    assert source["bad_reuse"] is None  # staging 名称不允许作为直读源


def test_indicator_query_dedupes_before_pagination(result):
    assert result["iq_status"] == 200
    body = result["iq_body"]
    # 6 个业务键：V1 4 天 + V1 仅 duckdb 1 天 + V2 1 天
    assert body["total"] == 6
    assert len(body["items"]) == 2
    assert body["total_pages"] == 3
    dates = [item["etl_date"] for item in body["items"]]
    assert dates == ["2026-10-10", "2026-10-04"]
    fallback, both = body["items"]
    assert fallback["storage_backend"] == "duckdb"
    assert fallback["available_backends"] == ["duckdb"]
    assert both["storage_backend"] == "postgresql"
    assert both["available_backends"] == ["duckdb", "postgresql"]
    # 标签不含存储信息
    assert both["display_label"] == "2026-10-04(111111[current])"

    page2 = result["iq_page2"]
    assert page2["total"] == 6
    assert len(page2["items"]) == 2
    assert set(dates).isdisjoint(item["etl_date"] for item in page2["items"])


def test_snapshot_list_dedupes_and_returns_available_backends(result):
    assert result["snap_status"] == 200
    body = result["snap_body"]
    assert len(body) == 3
    keys = [(x["wide_table_name"], x["version_hash"], x["etl_date"]) for x in body]
    assert len(keys) == len(set(keys))
    assert body[1]["available_backends"] == ["duckdb", "postgresql"]
    assert body[0]["available_backends"] == ["duckdb"]


def test_version_detail_counts_preferred_ready_dates(result):
    assert result["detail_status"] == 200
    assert result["detail_body"]["snapshot_count"] == 4


def test_realtime_snapshot_list_dedupes(result):
    body = result["rt_body"]
    assert body["total"] == 1
    assert body["items"][0]["version_hash"] is None
    assert body["items"][0]["available_backends"] == ["postgresql"]


def test_pg_skipped_generation_has_no_phantom_count(result):
    assert result["skip_only_duck_count"] == 0
    assert result["skip_duck_only_count"] == 0
