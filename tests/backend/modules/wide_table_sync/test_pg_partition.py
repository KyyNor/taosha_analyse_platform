"""PG 物理分区定位/校验（both 直读 / 互转 / 按日对账共用）。"""

import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

_backend_root = Path(__file__).parents[4] / "backend"
sys.path.insert(0, str(_backend_root))

_MODULE_PATH = (
    _backend_root / "services" / "fraudhunter" / "wide_table_service" / "store" / "pg_partition.py"
)
ETL = date(2026, 10, 9)
LONG_HASH = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"


def _load(monkeypatch):
    spec = importlib.util.spec_from_file_location("pg_partition_for_test", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "pg_partition_for_test", module)
    spec.loader.exec_module(module)
    return module


class TestNaming:
    def test_canonical_partition_uses_first_eight_hash_chars(self, monkeypatch):
        m = _load(monkeypatch)
        assert m.version_table_name("dep_acct_wide_table", LONG_HASH) == (
            "dep_acct_wide_table_1a2b3c4d")
        assert m.partition_name("dep_acct_wide_table", LONG_HASH, ETL) == (
            "dep_acct_wide_table_1a2b3c4d_20261009")
        assert m.partition_name_for_version_table(
            "dep_acct_wide_table_1a2b3c4d", ETL) == "dep_acct_wide_table_1a2b3c4d_20261009"

    def test_bad_hash_rejected(self, monkeypatch):
        m = _load(monkeypatch)
        for bad in (None, "", "not-hex-value", "abc", "Z" * 8):
            with pytest.raises(m.PgPartitionError):
                m.validate_version_hash(bad)


class TestSafety:
    def test_protected_tables_rejected(self, monkeypatch):
        m = _load(monkeypatch)
        for name in (
            "_staging_dep_acct_wide_table_1a2b3c4d_20261009",
            "_delta_dep_acct_wide_table_5e6f7a8b_20261009",
            "_incr_dep_acct_wide_table_5e6f7a8b_20261009",
            "dep_acct_wide_table_realtime_202610091430",
        ):
            with pytest.raises(m.PgPartitionError):
                m.ensure_partition_for_date(name, ETL)
            assert m.is_partition_for_date(name, ETL) is False

    def test_bad_identifiers_rejected(self, monkeypatch):
        m = _load(monkeypatch)
        for name in ("x; drop table t", "UPPER", "a.b", "", "x" * 129):
            with pytest.raises(m.PgPartitionError):
                m.validate_identifier(name)

    def test_wrong_date_partition_rejected(self, monkeypatch):
        m = _load(monkeypatch)
        with pytest.raises(m.PgPartitionError):
            m.ensure_partition_for_date("dep_acct_wide_table_1a2b3c4d_20261008", ETL)

    def test_non_version_partition_rejected(self, monkeypatch):
        """只有日期后缀、没有版本母表来源的名字不是规范物理分区。"""
        m = _load(monkeypatch)
        assert m.is_partition_for_date("random_table_20261009", ETL) is False
        with pytest.raises(m.PgPartitionError):
            m.ensure_partition_for_date("random_table_20261009", ETL)

    def test_same_wide_table_allows_old_version(self, monkeypatch):
        m = _load(monkeypatch)
        old = "dep_acct_wide_table_5e6f7a8b_20261009"
        assert m.ensure_partition_for_wide_table(
            old, "dep_acct_wide_table", ETL) == old
        with pytest.raises(m.PgPartitionError):
            m.ensure_partition_for_wide_table(old, "cust_wide_table", ETL)

    def test_version_dir_owner_must_match_wide_table(self, monkeypatch):
        m = _load(monkeypatch)
        assert m.ensure_version_dir_for_wide_table(
            "dep_acct_wide_table_5e6f7a8b", "dep_acct_wide_table") == (
                "dep_acct_wide_table_5e6f7a8b")
        with pytest.raises(m.PgPartitionError):
            m.ensure_version_dir_for_wide_table(
                "cust_wide_table_5e6f7a8b", "dep_acct_wide_table")

    def test_bad_date_rejected(self, monkeypatch):
        m = _load(monkeypatch)
        for bad in ("2026-13-01", "20261009", "", None):
            with pytest.raises(m.PgPartitionError):
                m.parse_etl_date(bad)


class TestSourceSql:
    def test_direct_partition_has_no_date_filter(self, monkeypatch):
        m = _load(monkeypatch)
        sql = m.pg_source_select(
            "dep_acct_wide_table_1a2b3c4d_20261009", ETL,
            alias="pg_rt", direct_partition=True,
        )
        assert sql == (
            "SELECT * EXCLUDE (created_at) "
            "FROM pg_rt.public.dep_acct_wide_table_1a2b3c4d_20261009"
        )
        assert "WHERE" not in sql

    def test_parent_source_keeps_date_filter(self, monkeypatch):
        m = _load(monkeypatch)
        sql = m.pg_source_select("dep_acct_wide_table_1a2b3c4d", ETL)
        assert "FROM pg_src.public.dep_acct_wide_table_1a2b3c4d" in sql
        assert "WHERE etl_date = DATE '2026-10-09'" in sql

    def test_direct_partition_rejects_wrong_date(self, monkeypatch):
        m = _load(monkeypatch)
        with pytest.raises(m.PgPartitionError):
            m.pg_source_select(
                "dep_acct_wide_table_1a2b3c4d_20261008", ETL, direct_partition=True,
            )


class TestResolvePhysicalPartition:
    def test_snapshot_partition_path_wins(self, monkeypatch):
        """PG 跳过生成、快照指向旧物理分区时，复用快照里的实际来源分区。"""
        m = _load(monkeypatch)
        snapshot = SimpleNamespace(
            wide_table_name="dep_acct_wide_table",
            version_hash=LONG_HASH,
            parquet_file_path="dep_acct_wide_table_1a2b3c4d_20261009",
        )
        assert m.resolve_physical_partition(snapshot, ETL) == (
            "dep_acct_wide_table_1a2b3c4d_20261009")

    def test_snapshot_parent_path_derives_from_actual_version(self, monkeypatch):
        m = _load(monkeypatch)
        snapshot = SimpleNamespace(
            wide_table_name="dep_acct_wide_table",
            version_hash=LONG_HASH,
            parquet_file_path="dep_acct_wide_table_1a2b3c4d",
        )
        assert m.resolve_physical_partition(snapshot, ETL) == (
            "dep_acct_wide_table_1a2b3c4d_20261009")

    def test_all_digit_version_parent_is_not_mistaken_for_partition(self, monkeypatch):
        """版本哈希为纯数字 12345678 时，父表不能被当成日期分区拒绝。"""
        m = _load(monkeypatch)
        snapshot = SimpleNamespace(
            wide_table_name="dep_acct_wide_table",
            version_hash="12345678",
            parquet_file_path="dep_acct_wide_table_12345678",
        )
        assert m.resolve_physical_partition(snapshot, ETL) == (
            "dep_acct_wide_table_12345678_20261009")

    def test_cross_table_partition_path_rejected(self, monkeypatch):
        m = _load(monkeypatch)
        snapshot = SimpleNamespace(
            wide_table_name="dep_acct_wide_table",
            version_hash="1a2b3c4d",
            parquet_file_path="cust_wide_table_1a2b3c4d_20261009",
        )
        with pytest.raises(m.PgPartitionError, match="不属于"):
            m.resolve_physical_partition(snapshot, ETL)

    def test_cross_version_partition_path_rejected(self, monkeypatch):
        m = _load(monkeypatch)
        snapshot = SimpleNamespace(
            wide_table_name="dep_acct_wide_table",
            version_hash="1a2b3c4d",
            parquet_file_path="dep_acct_wide_table_5e6f7a8b_20261009",
        )
        with pytest.raises(m.PgPartitionError, match="不属于"):
            m.resolve_physical_partition(snapshot, ETL)

    def test_empty_path_derives_expected_partition(self, monkeypatch):
        m = _load(monkeypatch)
        snapshot = SimpleNamespace(
            wide_table_name="dep_acct_wide_table",
            version_hash="1a2b3c4d",
            parquet_file_path="",
        )
        assert m.resolve_physical_partition(snapshot, ETL) == (
            "dep_acct_wide_table_1a2b3c4d_20261009")

    def test_snapshot_without_partition_info_raises(self, monkeypatch):
        m = _load(monkeypatch)
        with pytest.raises(m.PgPartitionError):
            m.resolve_physical_partition(
                SimpleNamespace(wide_table_name="t", version_hash=None, parquet_file_path=""),
                ETL,
            )
