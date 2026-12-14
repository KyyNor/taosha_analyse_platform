"""Issue #22：快照列表按 (宽表, 版本, 日期) 去重与首选后端回退。"""

import importlib.util
import sys
import types
from datetime import date, datetime
from pathlib import Path

_backend_root = Path(__file__).parents[4] / "backend"
sys.path.insert(0, str(_backend_root))

_MODULE_PATH = _backend_root / "services" / "fraudhunter" / "snapshot_selection.py"


def _load(monkeypatch):
    spec = importlib.util.spec_from_file_location("snapshot_selection_for_test", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "snapshot_selection_for_test", module)
    spec.loader.exec_module(module)
    return module


def _snap(etl=date(2026, 10, 9), backend='postgresql', version='1a2b3c4d',
          wide_table='dep_acct_wide_table', gen=None, status='ready', sid=1):
    return types.SimpleNamespace(
        id=sid,
        wide_table_name=wide_table,
        version_hash=version,
        etl_date=etl,
        storage_backend=backend,
        generation_time=gen or datetime(2026, 10, 9, 6, 0, 0),
        status=status,
    )


class TestDedupeSnapshots:
    def test_dual_backend_selects_preferred_and_reports_available(self, monkeypatch):
        m = _load(monkeypatch)
        pg = _snap(backend='postgresql', gen=datetime(2026, 10, 9, 6, 0, 0), sid=1)
        duck = _snap(backend='duckdb', gen=datetime(2026, 10, 9, 7, 0, 0), sid=2)

        for preferred, expected in (('postgresql', pg), ('duckdb', duck)):
            result = m.dedupe_snapshots([duck, pg], preferred)
            assert len(result) == 1
            selected, backends = result[0]
            assert selected is expected
            assert backends == ['duckdb', 'postgresql']

    def test_missing_preferred_falls_back_to_stable_latest(self, monkeypatch):
        m = _load(monkeypatch)
        older = _snap(backend='duckdb', gen=datetime(2026, 10, 9, 6, 0, 0), sid=1)
        newer = _snap(backend='duckdb', gen=datetime(2026, 10, 9, 7, 0, 0), sid=2)

        result = m.dedupe_snapshots([older, newer], 'postgresql')
        assert result[0][0] is newer
        assert result[0][1] == ['duckdb']

    def test_preferred_failed_but_other_ready_still_picks_ready(self, monkeypatch):
        m = _load(monkeypatch)
        failed_pg = _snap(backend='postgresql', status='failed', gen=datetime(2026, 10, 9, 7, 0, 0))
        ready_duck = _snap(backend='duckdb', status='ready', gen=datetime(2026, 10, 9, 6, 0, 0))

        selected, backends = m.dedupe_snapshots([failed_pg, ready_duck], 'postgresql')[0]
        assert selected is ready_duck
        assert backends == ['duckdb']

    def test_available_backends_lists_only_ready_copies(self, monkeypatch):
        m = _load(monkeypatch)
        ready_pg = _snap(backend='postgresql', status='ready')
        failed_duck = _snap(backend='duckdb', status='failed')

        selected, backends = m.dedupe_snapshots([ready_pg, failed_duck], 'postgresql')[0]
        assert selected is ready_pg
        assert backends == ['postgresql']

    def test_cross_version_same_date_stays_separate(self, monkeypatch):
        m = _load(monkeypatch)
        v1 = _snap(version='1a2b3c4d')
        v2 = _snap(version='5e6f7a8b')
        result = m.dedupe_snapshots([v1, v2], 'postgresql')
        assert len(result) == 2
        assert {r[0].version_hash for r in result} == {'1a2b3c4d', '5e6f7a8b'}

    def test_realtime_null_version_dedupes_by_date(self, monkeypatch):
        m = _load(monkeypatch)
        realtime = _snap(version=None, wide_table='dep_acct_wide_table_realtime')
        result = m.dedupe_snapshots([realtime], 'postgresql')
        assert len(result) == 1
        assert result[0][0] is realtime
        assert result[0][1] == ['postgresql']

    def test_none_and_empty_inputs(self, monkeypatch):
        m = _load(monkeypatch)
        assert m.dedupe_snapshots([None], 'postgresql') == []
        assert m.dedupe_snapshots([], 'postgresql') == []
