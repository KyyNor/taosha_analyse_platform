"""Issue #22 端到端（真实 ORM + SQLite + FastAPI TestClient）

覆盖 owner 确认的口径与复核阻断：
- 晋升/版本详情只统计首选 read_backend 的 ready 不同日期；
- 仅备用库就绪不计入；双写 15 天不按行数翻倍；首选切换后按新读后端统计；
- **目标零天绝不晋升、不清旧表**；current 存在但首选库 0 天时，
  target=1..29 按 owner 规则允许晋升并清理旧版本数据；计数按宽表 + 版本隔离；
- 指标日期列表与快照列表按 (宽表, 版本, 日期) 去重后再分页/计 total，
  available_backends 只列 ready 副本，display_label 不追加存储信息；
- both 直读 PG 物理分区：ready 用本版本分区，跳过生成时允许同宽表旧版本分区，
  跨表旧分区拒绝；
- PG 跳过（无 ready 快照）不产生幽灵计数。

在独立子进程运行，避免污染 pytest 进程的 sys.modules / settings。
"""

import json
import subprocess
import sys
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
ETL = date(2026, 10, 9)
results = {{}}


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


def seed_dates(db, vh, count, backends=('postgresql',), start=DATE0, wt=WT):
    for i in range(count):
        for backend in backends:
            add_snap(db, vh, start + timedelta(days=i), backend, wt=wt)


def version_status(db, vh):
    return db.query(FraudHunterWideTableVersion).filter_by(version_hash=vh).first().status


def run_promote(db, recorder=None):
    if recorder is not None:
        import utils.analyze_db_utils as adu
        original = adu.AnalyzeDBPartitionManager

        class _Manager:
            @staticmethod
            def drop_table(name, *a, **k):
                recorder.append(('drop_table', name))

            def __getattr__(self, item):
                return getattr(original, item)

        adu.AnalyzeDBPartitionManager = _Manager
    try:
        return WideTableVersionManager(db).check_and_promote_target(WT)
    finally:
        if recorder is not None:
            import utils.analyze_db_utils as adu
            adu.AnalyzeDBPartitionManager = original


# ---------------------------------------------------------------------------
# 1) 晋升计数：每个场景独立 DB，避免多 target 时 .first() 假覆盖
# ---------------------------------------------------------------------------
db = fresh_db()
add_version(db, '11111111', 'current')
add_version(db, '22222222', 'target')
seed_dates(db, '11111111', 100, ('postgresql', 'duckdb'))
seed_dates(db, '22222222', 15, ('postgresql', 'duckdb'))
results['both15'] = {{
    'counts': [
        count_ready_dates(db, '11111111', wide_table_name=WT),
        count_ready_dates(db, '22222222', wide_table_name=WT),
    ],
    'promoted': run_promote(db) is not None,
    'target_status': version_status(db, '22222222'),
}}

db = fresh_db()
add_version(db, '11111111', 'current')
add_version(db, '22222222', 'target')
seed_dates(db, '11111111', 100, ('postgresql', 'duckdb'))
seed_dates(db, '22222222', 30, ('duckdb',))
results['standby_only'] = {{
    'counts': [
        count_ready_dates(db, '11111111', wide_table_name=WT),
        count_ready_dates(db, '22222222', wide_table_name=WT),
    ],
    'promoted': run_promote(db) is not None,
    'target_status': version_status(db, '22222222'),
}}

db = fresh_db()
add_version(db, '11111111', 'current')
add_version(db, '22222222', 'target')
seed_dates(db, '11111111', 100, ('postgresql', 'duckdb'))
seed_dates(db, '22222222', 10, ('postgresql',))
seed_dates(db, '22222222', 20, ('duckdb',))
settings.fraudhunter_wide_table_read_backend = 'postgresql'
results['read_switch'] = {{
    'pg_counts': [
        count_ready_dates(db, '11111111', wide_table_name=WT),
        count_ready_dates(db, '22222222', wide_table_name=WT),
    ],
    'pg_promoted': run_promote(db) is not None,
}}
settings.fraudhunter_wide_table_read_backend = 'duckdb'
results['read_switch']['duck_counts'] = [
    count_ready_dates(db, '11111111', wide_table_name=WT),
    count_ready_dates(db, '22222222', wide_table_name=WT),
]
results['read_switch']['duck_promoted'] = run_promote(db) is not None
results['read_switch']['target_status'] = version_status(db, '22222222')
settings.fraudhunter_wide_table_read_backend = 'postgresql'

# 0/0：current 与 target 在首选 PG 下都没有 ready 日期（仅有备用 duckdb 行）
db = fresh_db()
add_version(db, '11111111', 'current')
add_version(db, '22222222', 'target')
seed_dates(db, '11111111', 30, ('duckdb',))
seed_dates(db, '22222222', 15, ('duckdb',))
drop_calls = []
results['zero_zero'] = {{
    'counts': [
        count_ready_dates(db, '11111111', wide_table_name=WT),
        count_ready_dates(db, '22222222', wide_table_name=WT),
    ],
    'promoted': run_promote(db, drop_calls) is not None,
    'target_status': version_status(db, '22222222'),
    'current_status': version_status(db, '11111111'),
    'drop_calls': drop_calls,
}}

# 跨表同 hash：只统计本宽表日期
db = fresh_db()
add_version(db, 'abcdef12', 'current', wt=WT)
seed_dates(db, 'abcdef12', 3, ('postgresql',), wt=WT)
seed_dates(db, 'abcdef12', 5, ('postgresql',), start=DATE0 + timedelta(days=10),
           wt='cust_wide_table')
results['cross_table'] = {{
    'dep_count': count_ready_dates(db, 'abcdef12', wide_table_name=WT),
    'unfiltered_count': count_ready_dates(db, 'abcdef12'),
}}

# PG 跳过生成：只有 duckdb ready，不产生首选 PG 幽灵计数
db = fresh_db()
add_version(db, '99999999', 'target')
seed_dates(db, '99999999', 5, ('duckdb',))
results['skip_duck_only_count'] = count_ready_dates(
    db, '99999999', wide_table_name=WT)

# owner 规则：current 存在但首选库 0 天、target=1..29 时比例阈值退化为 0，
# 按现有规则允许晋升并清理旧版本数据；target 0 天仍禁止（见 zero_zero）。
degraded = []
for target_days in (1, 29):
    db = fresh_db()
    add_version(db, '11111111', 'current')
    add_version(db, '22222222', 'target')
    seed_dates(db, '11111111', 5, ('duckdb',))       # 首选 PG 0 天
    seed_dates(db, '22222222', target_days, ('postgresql',))
    drop_calls = []
    promoted = run_promote(db, drop_calls) is not None
    deleted_old = db.query(FraudHunterWideTableSnapshot).filter_by(
        version_hash='11111111', status='deleted').count()
    degraded.append({{
        'target_days': target_days,
        'counts': [
            count_ready_dates(db, '11111111', wide_table_name=WT),
            count_ready_dates(db, '22222222', wide_table_name=WT),
        ],
        'promoted': promoted,
        'drop_calls': drop_calls,
        'target_status': version_status(db, '22222222'),
        'old_current_status': version_status(db, '11111111'),
        'deleted_old_snapshots': deleted_old,
    }})
results['degraded_threshold'] = degraded

# 原规则回归：无 current 初建（target 1 天即晋升）
db = fresh_db()
add_version(db, '22222222', 'target')
seed_dates(db, '22222222', 1, ('postgresql',))
drop_calls = []
results['initial_no_current'] = {{
    'promoted': run_promote(db, drop_calls) is not None,
    'drop_calls': drop_calls,
}}

# 原规则回归：current>0 且 target 达 50% 阈值仍晋升
db = fresh_db()
add_version(db, '11111111', 'current')
add_version(db, '22222222', 'target')
seed_dates(db, '11111111', 10, ('postgresql',))
seed_dates(db, '22222222', 5, ('postgresql',))
drop_calls = []
results['normal_promotion'] = {{
    'counts': [
        count_ready_dates(db, '11111111', wide_table_name=WT),
        count_ready_dates(db, '22222222', wide_table_name=WT),
    ],
    'promoted': run_promote(db, drop_calls) is not None,
    'drop_calls': drop_calls,
}}

# zero-copy 来源：合法候选同宽目录可用；跨表目录拒绝且不探测
from contextlib import contextmanager
import services.fraudhunter.wide_table_service.sync_service as sync_service_module

@contextmanager
def _yield_current_db():
    yield db

sync_service_module.get_db_session = _yield_current_db


class _FakeProbeStore:
    def __init__(self):
        self.calls = []

    def probe_parquet(self, version_dir, etl_date):
        self.calls.append(str(version_dir))
        return {{'exists': True, 'rows': 3, 'error': None,
                 'version_dir': str(version_dir)}}

sync_service = WideTableSyncService.__new__(WideTableSyncService)
db = fresh_db()
add_version(db, 'aaaa1111', 'current')
add_snap(db, 'aaaa1111', ETL, 'duckdb')
legal_store = _FakeProbeStore()
legal = sync_service._find_duckdb_copy_source(
    legal_store, WT, ETL,
    [{{'version_hash': 'aaaa1111', 'indicator_metadata': {{'1': {{}}}}}}],
)
db.query(FraudHunterWideTableSnapshot).filter_by(version_hash='aaaa1111').first() \
    .parquet_file_path = 'cust_wide_table_aaaa1111'
db.commit()
cross_store = _FakeProbeStore()
cross = sync_service._find_duckdb_copy_source(
    cross_store, WT, ETL,
    [{{'version_hash': 'aaaa1111', 'indicator_metadata': {{'1': {{}}}}}}],
)
results['zero_copy'] = {{
    'legal_table': legal[0],
    'legal_metadata': legal[1],
    'legal_probes': legal_store.calls,
    'cross': cross,
    'cross_probes': cross_store.calls,
}}

# ---------------------------------------------------------------------------
# 2) both 直读物理分区：ready / 同宽表旧版本复用 / 跨表拒绝
# ---------------------------------------------------------------------------
results['pg_source'] = {{
    'ready': WideTableSyncService._pg_source_for_duckdb(
        {{'status': 'ready', 'row_count': 10}}, 'dep_acct_wide_table',
        'dep_acct_wide_table_5e6f7a8b', None, None, ETL),
    'skip_same_wide': WideTableSyncService._pg_source_for_duckdb(
        {{'status': 'skipped', 'skip_reason': 'version_unchanged_with_reusable_base'}},
        'dep_acct_wide_table', 'dep_acct_wide_table_5e6f7a8b',
        'dep_acct_wide_table_1a2b3c4d_20261009', '1a2b3c4d', ETL),
    'skip_non_candidate': WideTableSyncService._pg_source_for_duckdb(
        {{'status': 'skipped', 'skip_reason': 'version_unchanged_with_reusable_base'}},
        'dep_acct_wide_table', 'dep_acct_wide_table_5e6f7a8b',
        'dep_acct_wide_table_5e6f7a8b_20261009', '1a2b3c4d', ETL),
    'skip_cross_table': WideTableSyncService._pg_source_for_duckdb(
        {{'status': 'skipped', 'skip_reason': 'version_unchanged_with_reusable_base'}},
        'dep_acct_wide_table', 'dep_acct_wide_table_5e6f7a8b',
        'cust_wide_table_1a2b3c4d_20261009', '1a2b3c4d', ETL),
    'skip_staging': WideTableSyncService._pg_source_for_duckdb(
        {{'status': 'skipped', 'skip_reason': 'version_unchanged_with_reusable_base'}},
        'dep_acct_wide_table', 'dep_acct_wide_table_5e6f7a8b',
        '_staging_bad_20261009', '1a2b3c4d', ETL),
    'failed': WideTableSyncService._pg_source_for_duckdb(
        {{'status': 'failed'}}, 'dep_acct_wide_table',
        'dep_acct_wide_table_5e6f7a8b', None, None, ETL),
}}

# ---------------------------------------------------------------------------
# 3) 指标日期列表 + 快照列表 + 版本详情（真实路由 + TestClient）
# ---------------------------------------------------------------------------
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
add_snap(db, '11111111', date(2026, 10, 10), 'duckdb')  # 首选 PG 缺失 → 回退
add_snap(db, None, date(2026, 10, 3), 'postgresql', wt='dep_acct_wide_table_realtime')
# 混合状态：同日 PG ready + duckdb failed；available_backends 只能列 PG
add_snap(db, '11111111', date(2026, 10, 11), 'postgresql')
add_snap(db, '11111111', date(2026, 10, 11), 'duckdb', status='failed')
# 跨表同 hash：不得进入当前宽表详情计数
for i in range(3):
    add_snap(db, '11111111', date(2026, 10, 20) + timedelta(days=i),
             'postgresql', wt='cust_wide_table')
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
    'wide_table_name': WT, 'skip': 0, 'limit': 3,
}})
results['snap_status'] = snaps.status_code
results['snap_body'] = snaps.json()

snaps_skip_total = client.get('/wide-table/snapshots', params={{
    'wide_table_name': WT, 'skip': 7, 'limit': 3,
}})
results['snap_skip_total'] = snaps_skip_total.json()

snaps_skip_beyond = client.get('/wide-table/snapshots', params={{
    'wide_table_name': WT, 'skip': 20, 'limit': 3,
}})
results['snap_skip_beyond'] = snaps_skip_beyond.json()

snaps_negative = client.get('/wide-table/snapshots', params={{
    'wide_table_name': WT, 'skip': -1, 'limit': 3,
}})
results['snap_negative_status'] = snaps_negative.status_code

detail = client.get('/wide-table/versions/11111111')
results['detail_status'] = detail.status_code
results['detail_body'] = detail.json()

rt = client.get('/indicator-query/wide-tables', params={{
    'wide_table_type': 'dep_acct_realtime',
}})
results['rt_body'] = rt.json()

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
        (ln for ln in reversed(proc.stdout.splitlines()) if ln.startswith(marker)), None)
    assert line, proc.stdout[-3000:]
    return json.loads(line[len(marker):])


@pytest.fixture(scope="module")
def result():
    return _run()


def test_both_15_days_does_not_double_promotion(result):
    assert result["both15"]["counts"] == [100, 15]
    assert result["both15"]["promoted"] is False
    assert result["both15"]["target_status"] == "target"


def test_standby_only_does_not_count(result):
    assert result["standby_only"]["counts"] == [100, 0]
    assert result["standby_only"]["promoted"] is False
    assert result["standby_only"]["target_status"] == "target"


def test_read_backend_switch_recomputes_counts(result):
    assert result["read_switch"]["pg_counts"] == [100, 10]
    assert result["read_switch"]["duck_counts"] == [100, 20]
    assert result["read_switch"]["pg_promoted"] is False
    assert result["read_switch"]["duck_promoted"] is False
    assert result["read_switch"]["target_status"] == "target"


def test_zero_zero_never_promotes_or_cleans_old_table(result):
    zero = result["zero_zero"]
    assert zero["counts"] == [0, 0]
    assert zero["promoted"] is False
    assert zero["target_status"] == "target"
    assert zero["current_status"] == "current"
    assert zero["drop_calls"] == []


def test_counts_are_isolated_by_wide_table(result):
    assert result["cross_table"] == {"dep_count": 3, "unfiltered_count": 8}


def test_degraded_threshold_promotes_and_cleans_by_rule(result):
    """owner 规则：current_count=0、target=1..29 允许晋升并清理旧版本数据。"""
    for case in result["degraded_threshold"]:
        assert case["target_days"] in (1, 29)
        assert case["counts"] == [0, case["target_days"]]
        assert case["promoted"] is True
        assert case["target_status"] == "current"
        assert case["old_current_status"] == "history"
        assert case["drop_calls"] == [["drop_table", "dep_acct_wide_table_11111111"]]
        assert case["deleted_old_snapshots"] == 5


def test_existing_promotion_rules_still_apply(result):
    # 无 current 初建：target 1 天即可晋升
    assert result["initial_no_current"]["promoted"] is True
    assert result["initial_no_current"]["drop_calls"] == []
    # current>0：target 达到 50% 阈值仍晋升，并清理旧 current 表
    normal = result["normal_promotion"]
    assert normal["counts"] == [10, 5]
    assert normal["promoted"] is True
    assert normal["drop_calls"] == [["drop_table", "dep_acct_wide_table_11111111"]]


def test_zero_copy_source_requires_same_wide_candidate(result):
    zc = result["zero_copy"]
    assert zc["legal_table"] == "dep_acct_wide_table_aaaa1111"
    assert zc["legal_metadata"] == {"1": {}}
    assert zc["legal_probes"] == ["dep_acct_wide_table_aaaa1111"]
    assert zc["cross"] == [None, None]
    assert zc["cross_probes"] == []


def test_both_reads_pg_physical_partition_and_rejects_cross_table(result):
    source = result["pg_source"]
    assert source["ready"] == {
        "table": "dep_acct_wide_table_5e6f7a8b_20261009",
        "rows": 10,
        "kind": "current_version",
        "is_partition": True,
    }
    assert source["skip_same_wide"]["table"] == (
        "dep_acct_wide_table_1a2b3c4d_20261009")
    assert source["skip_same_wide"]["is_partition"] is True
    # 同宽但非候选版本：即使分区名合法/同日，也拒绝复用
    assert source["skip_non_candidate"] is None
    assert source["skip_cross_table"] is None
    assert source["skip_staging"] is None
    assert source["failed"] is None


def test_indicator_query_dedupes_before_pagination(result):
    assert result["iq_status"] == 200
    body = result["iq_body"]
    # 7 个业务键：V1 4 天 + 10-10(仅 duckdb) + 10-11(PG) + V2 1 天
    assert body["total"] == 7
    assert len(body["items"]) == 2
    assert body["total_pages"] == 4
    dates = [item["etl_date"] for item in body["items"]]
    assert dates == ["2026-10-11", "2026-10-10"]
    pg_ready, fallback = body["items"]
    assert pg_ready["storage_backend"] == "postgresql"
    assert pg_ready["available_backends"] == ["postgresql"]
    assert fallback["storage_backend"] == "duckdb"
    assert fallback["available_backends"] == ["duckdb"]
    assert pg_ready["display_label"] == "2026-10-11(111111[current])"

    page2 = result["iq_page2"]
    assert page2["total"] == 7
    assert len(page2["items"]) == 2
    assert set(dates).isdisjoint(item["etl_date"] for item in page2["items"])


def test_snapshot_list_dedupes_ready_only_and_skip_boundaries(result):
    assert result["snap_status"] == 200
    body = result["snap_body"]
    assert len(body) == 3
    keys = [(x["wide_table_name"], x["version_hash"], x["etl_date"]) for x in body]
    assert len(keys) == len(set(keys))
    mixed = body[0]
    assert mixed["etl_date"] == "2026-10-11"
    assert mixed["storage_backend"] == "postgresql"
    assert mixed["available_backends"] == ["postgresql"]
    assert body[2]["available_backends"] == ["duckdb", "postgresql"]
    assert result["snap_skip_total"] == []
    assert result["snap_skip_beyond"] == []
    assert result["snap_negative_status"] == 422


def test_version_detail_counts_ready_dates_by_wide_table(result):
    assert result["detail_status"] == 200
    # dep PG ready：10-01..04 + 10-11 = 5；cust 同 hash 的 3 天不计入
    assert result["detail_body"]["snapshot_count"] == 5


def test_realtime_snapshot_list_dedupes(result):
    body = result["rt_body"]
    assert body["total"] == 1
    assert body["items"][0]["version_hash"] is None
    assert body["items"][0]["available_backends"] == ["postgresql"]


def test_pg_skipped_generation_has_no_phantom_count(result):
    assert result["skip_duck_only_count"] == 0
