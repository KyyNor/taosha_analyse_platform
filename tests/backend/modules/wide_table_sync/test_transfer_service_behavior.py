"""互转服务：复用实际来源版本、规范物理分区、缺失分区与不可信输入校验。

在独立子进程运行（真实 import 链 + 测试配置），DB/存储/分区探测全部替身，
只验证 transfer_service 的控制流与传给存储层的参数。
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
import os, sys, json, tempfile
os.environ['TAOSHA_CONFIG_FILE'] = {str(_config)!r}
sys.path.insert(0, {str(_backend_root)!r})
os.chdir({str(_backend_root)!r})
import services

from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import utils.analyze_db_utils as analyze_db_utils
from services.fraudhunter.wide_table_service import transfer_service as ts

ETL = date(2026, 10, 9)
results = {{}}
STORAGE_ROOT = Path(tempfile.mkdtemp(prefix='issue22_transfer_'))

class _DummyDB:
    pass

@contextmanager
def _fake_session():
    yield _DummyDB()

ts.get_db_session = _fake_session
manager = MagicMock()
analyze_db_utils.AnalyzeDBPartitionManager = manager

def _service(snapshot_factory, manager_exists=True, source_version_status='current'):
    storage_dir = STORAGE_ROOT
    svc = ts.WideTableTransferService()
    svc._duck_store = MagicMock()
    svc._duck_store._duck_compute_mode.return_value = 'local'
    svc._duck_store.storage_path = storage_dir
    svc._duck_store.version_dir.side_effect = lambda table: storage_dir / table
    svc._duck_store.date_dir.side_effect = (
        lambda table, d: storage_dir / table / f'etl_date={{d}}')
    svc._get_version = lambda db, wt, vh: (
        SimpleNamespace(status=source_version_status)
        if source_version_status else None
    )
    svc._find_snapshot = snapshot_factory
    svc._upsert_generating_snapshot = lambda db, wt, vh, d, backend: 1
    svc._mark_snapshot_ready = lambda db, sid, **kwargs: None
    svc._mark_snapshot_failed = lambda db, sid, error: None
    manager.table_exists.return_value = manager_exists
    manager.count_partition_rows.return_value = 0
    return svc

# 1) pg2duckdb：调用方版本 bb...，源快照实际版本 aa... → 必须用实际版本定位规范分区
calls = []
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt, parquet_file_path=f'{{wt}}_aaaa1111'))
svc._duck_store.pull_pg_partition_to_parquet.side_effect = (
    lambda table, d, dest, **kwargs: (calls.append(('pull', table, d, str(dest), kwargs))
                                      or (7, 4, 123)))
results['pg2duck'] = svc.transfer('dep_acct_wide_table', 'bbbb2222', ['2026-10-09'],
                                  'pg2duckdb', overwrite=True)
results['pg2duck_calls'] = calls

# 1b) 源快照路径跨版本：必须拒绝，不得误读其他版本分区
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt,
    parquet_file_path=f'{{wt}}_bbbb2222_20261009'))
calls = []
svc._duck_store.pull_pg_partition_to_parquet.side_effect = (
    lambda *a, **k: calls.append('pull'))
results['pg2duck_cross_version'] = svc.transfer(
    'dep_acct_wide_table', 'bbbb2222', ['2026-10-09'], 'pg2duckdb', overwrite=True)
results['pg2duck_cross_version_calls'] = calls

# 2) 缺失物理分区：跳过且不执行 COPY
calls = []
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt, parquet_file_path=f'{{wt}}_aaaa1111'),
    manager_exists=False)
svc._duck_store.pull_pg_partition_to_parquet.side_effect = (
    lambda *a, **k: calls.append('pull'))
results['missing'] = svc.transfer('dep_acct_wide_table', 'bbbb2222', ['2026-10-09'],
                                  'pg2duckdb', overwrite=True)
results['missing_calls'] = calls

# 3) 不可信标识符/日期在校验阶段拒绝
bad = []
for wt, vh, dates in (
    ('../dep_acct_wide_table', 'aaaa1111', ['2026-10-09']),
    ('dep_acct_wide_table', 'not-hex', ['2026-10-09']),
    ('dep_acct_wide_table', 'aaaa1111', ['2026-13-01']),
):
    try:
        out = _service(lambda *a: None).transfer(wt, vh, dates, 'pg2duckdb')
        bad.append(out[0].get('status') if out else 'NO_RESULT')
    except ValueError as e:
        bad.append(type(e).__name__)
results['bad_inputs'] = bad

# 4) duckdb2pg：以源快照实际 Parquet 目录与版本为准，目标分区按规范派生
tmp = STORAGE_ROOT
version_dir = tmp / 'dep_acct_wide_table_aaaa1111'
(version_dir / 'etl_date=2026-10-09').mkdir(parents=True)
calls = []
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt,
    parquet_file_path=str(version_dir)))
svc._get_version_metadata = lambda db, vh: {{}}
svc._duck_store.push_parquet_to_pg.side_effect = (
    lambda vdir, d, table, metadata: (calls.append((str(vdir), table)) or 9))
results['duck2pg'] = svc.transfer('dep_acct_wide_table', 'bbbb2222', ['2026-10-09'],
                                  'duckdb2pg', overwrite=True)
results['duck2pg_calls'] = calls

# 4b) duckdb2pg 源目录跨表：跳过，不得把其他宽表数据写进目标版本
cross_dir = tmp / 'cust_wide_table_aaaa1111'
(cross_dir / 'etl_date=2026-10-09').mkdir(parents=True)
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt,
    parquet_file_path=str(cross_dir)))
svc._get_version_metadata = lambda db, vh: {{}}
calls = []
svc._duck_store.push_parquet_to_pg.side_effect = (
    lambda *a, **k: calls.append('push'))
results['duck2pg_cross_table'] = svc.transfer(
    'dep_acct_wide_table', 'bbbb2222', ['2026-10-09'], 'duckdb2pg', overwrite=True)
results['duck2pg_cross_table_calls'] = calls

# 4c) duckdb2pg 源目录越界（同宽但不在 storage_path 下）：跳过，不读取外部目录
outside_dir = Path('/tmp/issue22_outside_storage/dep_acct_wide_table_aaaa1111')
(outside_dir / 'etl_date=2026-10-09').mkdir(parents=True, exist_ok=True)
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt,
    parquet_file_path=str(outside_dir)))
svc._get_version_metadata = lambda db, vh: {{}}
calls = []
svc._duck_store.push_parquet_to_pg.side_effect = (
    lambda *a, **k: calls.append('push'))
results['duck2pg_outside'] = svc.transfer(
    'dep_acct_wide_table', 'bbbb2222', ['2026-10-09'], 'duckdb2pg', overwrite=True)
results['duck2pg_outside_calls'] = calls

# 4d) duckdb2pg 同宽旧版本目录：合法候选/元数据存在时允许（零拷贝复用）
old_dir = STORAGE_ROOT / 'dep_acct_wide_table_bbbb2222'
(old_dir / 'etl_date=2026-10-09').mkdir(parents=True, exist_ok=True)
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt,
    parquet_file_path=str(old_dir)))
svc._get_version_metadata = lambda db, vh: {{}}
calls = []
svc._duck_store.push_parquet_to_pg.side_effect = (
    lambda vdir, d, table, metadata: (calls.append((str(vdir), table)) or 9))
results['duck2pg_old_same_wide'] = svc.transfer(
    'dep_acct_wide_table', 'bbbb2222', ['2026-10-09'], 'duckdb2pg', overwrite=True)
results['duck2pg_old_same_wide_calls'] = calls

# 4e) 同宽旧版本目录但版本元数据不存在/非候选：拒绝
svc = _service(lambda db, wt, vh, d, backend: SimpleNamespace(
    version_hash='aaaa1111', wide_table_name=wt,
    parquet_file_path=str(old_dir)), source_version_status=None)
svc._get_version_metadata = lambda db, vh: {{}}
calls = []
svc._duck_store.push_parquet_to_pg.side_effect = (
    lambda *a, **k: calls.append('push'))
results['duck2pg_old_no_meta'] = svc.transfer(
    'dep_acct_wide_table', 'bbbb2222', ['2026-10-09'], 'duckdb2pg', overwrite=True)
results['duck2pg_old_no_meta_calls'] = calls

print('RESULT_JSON=' + json.dumps(results, default=str, ensure_ascii=False))
"""


def _run():
    proc = subprocess.run(
        [sys.executable, "-c", _PRELUDE], capture_output=True, text=True, timeout=180,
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


def test_pg2duckdb_uses_actual_source_version_and_direct_partition(result):
    body = result["pg2duck"][0]
    assert body["status"] == "transferred"
    assert body["row_count"] == 7
    assert body["pg_partition"] == "dep_acct_wide_table_aaaa1111_20261009"
    (pull,) = result["pg2duck_calls"]
    assert pull[0:3] == [
        "pull", "dep_acct_wide_table_aaaa1111_20261009", "2026-10-09"]
    assert pull[3].endswith(
        "/dep_acct_wide_table_aaaa1111/etl_date=2026-10-09")
    assert pull[4] == {"direct_partition": True}


def test_pg2duckdb_rejects_cross_version_source_path(result):
    body = result["pg2duck_cross_version"][0]
    assert body["status"] == "skipped"
    assert "不属于" in body["detail"]
    assert result["pg2duck_cross_version_calls"] == []


def test_missing_partition_skips_without_copy(result):
    body = result["missing"][0]
    assert body["status"] == "skipped"
    assert "源PG物理分区不存在" in body["detail"]
    assert result["missing_calls"] == []


def test_untrusted_inputs_rejected(result):
    assert result["bad_inputs"] == [
        "PgPartitionError", "PgPartitionError", "failed"]


def test_duckdb2pg_uses_snapshot_path_and_canonical_version(result):
    body = result["duck2pg"][0]
    assert body["status"] == "transferred"
    assert body["pg_table"] == "dep_acct_wide_table_aaaa1111"
    assert body["pg_partition"] == "dep_acct_wide_table_aaaa1111_20261009"
    version_dir, table = result["duck2pg_calls"][0]
    assert version_dir.endswith("dep_acct_wide_table_aaaa1111")
    assert table == "dep_acct_wide_table_aaaa1111"


def test_duckdb2pg_rejects_cross_table_source_dir(result):
    body = result["duck2pg_cross_table"][0]
    assert body["status"] == "skipped"
    assert "跨表" in body["detail"]
    assert result["duck2pg_cross_table_calls"] == []


def test_duckdb2pg_rejects_source_dir_outside_storage_path(result):
    body = result["duck2pg_outside"][0]
    assert body["status"] == "skipped"
    assert "越界" in body["detail"]
    assert result["duck2pg_outside_calls"] == []


def test_duckdb2pg_allows_old_same_wide_with_metadata(result):
    body = result["duck2pg_old_same_wide"][0]
    assert body["status"] == "transferred"
    version_dir, table = result["duck2pg_old_same_wide_calls"][0]
    assert version_dir.endswith("dep_acct_wide_table_bbbb2222")
    assert table == "dep_acct_wide_table_aaaa1111"


def test_duckdb2pg_rejects_old_dir_without_candidate_metadata(result):
    body = result["duck2pg_old_no_meta"][0]
    assert body["status"] == "skipped"
    assert "无合法元数据" in body["detail"]
    assert result["duck2pg_old_no_meta_calls"] == []
