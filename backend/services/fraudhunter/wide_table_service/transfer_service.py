"""
离线宽表互转服务（PG离线表 ↔ DuckDB Parquet 按日期互转）

双存储方案阶段5（docs/fraudhunter_offline_dual_store_plan.md）：
- pg2duckdb: PG 正式表指定日期 → Parquet（复用 DuckdbParquetStore 拉取原语，
  与同步路径同源：COPY列式直转 → 对账 → 原子落盘）；
- duckdb2pg: Parquet 指定日期 → PG 正式表（应急回退通道）；
- 元数据规则：对账通过后才改写/新增快照记录（storage_backend + parquet_file_path）；
- 幂等：目标已存在则跳过（--overwrite 除外）；
- --keep-source 默认保留源侧数据，清理交给现有分区清理延迟处理。
"""

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from models.db_base import get_db_session
from models.fraudhunter.wide_table import (
    FraudHunterWideTableVersion,
    FraudHunterWideTableSnapshot,
)
from utils.logger import logger
from .store.duckdb_parquet_store import DuckdbParquetStore
from .store.pg_partition import (
    PgPartitionError,
    ensure_version_dir_for_wide_table,
    ensure_version_dir_within_storage,
    parse_etl_date,
    resolve_physical_partition,
    split_version_table_name,
    validate_identifier,
    validate_version_hash,
    version_table_name,
)
from .store.pg_store import PgWideTableStore


class WideTableTransferService:
    """离线宽表存储互转服务"""

    def __init__(self) -> None:
        self._duck_store = DuckdbParquetStore()
        self._pg_store = PgWideTableStore()

    def transfer(
        self,
        wide_table_name: str,
        version_hash: str,
        etl_dates: List[date],
        direction: str,
        keep_source: bool = True,
        overwrite: bool = False,
    ) -> List[Dict]:
        """按日期批量互转（CLI入口）

        Returns:
            每个日期的结果列表：
            {"etl_date", "status": transferred/skipped/failed, "detail", ...}
        """
        if direction not in ('pg2duckdb', 'duckdb2pg'):
            raise ValueError(f"不支持的互转方向: {direction}")

        # 标识符/版本/日期在进入任何 SQL 之前统一校验（不安全输入直接拒绝）
        validate_identifier(wide_table_name, 'wide_table_name')
        validate_version_hash(version_hash)

        results = []
        for etl_date in etl_dates:
            try:
                etl_date = parse_etl_date(etl_date)
                if direction == 'pg2duckdb':
                    results.append(
                        self._transfer_pg_to_duckdb(
                            wide_table_name, version_hash, etl_date,
                            overwrite=overwrite,
                        )
                    )
                else:
                    results.append(
                        self._transfer_duckdb_to_pg(
                            wide_table_name, version_hash, etl_date,
                            keep_source=keep_source,
                            overwrite=overwrite,
                        )
                    )
            except Exception as e:
                logger.error(
                    f"[互转失败] {direction} {wide_table_name} {version_hash[:8]} "
                    f"{etl_date}: {e}",
                    exc_info=True,
                )
                results.append({
                    "etl_date": str(etl_date),
                    "status": "failed",
                    "detail": str(e)[:500],
                })
        return results

    # ------------------------------------------------------------------
    # pg → duckdb
    # ------------------------------------------------------------------

    def _transfer_pg_to_duckdb(
        self,
        wide_table_name: str,
        version_hash: str,
        etl_date: date,
        overwrite: bool,
    ) -> Dict:
        with get_db_session() as db:
            source_snapshot = self._find_snapshot(
                db, wide_table_name, version_hash, etl_date, 'postgresql'
            )
            if not source_snapshot:
                return {
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "detail": f"未找到postgresql侧ready快照 ({wide_table_name} {version_hash[:8]} {etl_date})",
                }

            # 以源快照的实际版本为准，定位当日规范物理分区；缺失/非法时跳过，不执行 COPY
            try:
                actual_version_hash = validate_version_hash(source_snapshot.version_hash)
                pg_table = version_table_name(wide_table_name, actual_version_hash)
                pg_partition = resolve_physical_partition(source_snapshot, etl_date)
            except PgPartitionError as e:
                return {
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "detail": f"物理分区定位失败: {e}",
                }

            from utils.analyze_db_utils import AnalyzeDBPartitionManager

            if not AnalyzeDBPartitionManager.table_exists(pg_partition):
                logger.warning(
                    f"[互转跳过] PG物理分区不存在: {pg_partition} "
                    f"(wide_table={wide_table_name}, version={actual_version_hash}, date={etl_date})"
                )
                return {
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "detail": f"源PG物理分区不存在: {pg_partition}",
                }

            duck_version_dir = self._duck_store.version_dir(pg_table)
            date_dir = self._duck_store.date_dir(pg_table, etl_date)

            # 幂等：目标日期目录已存在则跳过
            if date_dir.exists() and not overwrite:
                return {
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "detail": f"目标目录已存在: {date_dir}（--overwrite 可重转）",
                }

            target_snapshot = self._upsert_generating_snapshot(
                db, wide_table_name, actual_version_hash, etl_date, 'duckdb'
            )

        try:
            row_count, column_count, size_bytes = (
                self._duck_store.pull_pg_partition_to_parquet(
                    pg_partition, etl_date, date_dir, direct_partition=True,
                )
            )
            with get_db_session() as db:
                self._mark_snapshot_ready(
                    db, target_snapshot,
                    parquet_file_path=str(duck_version_dir.resolve()),
                    row_count=row_count,
                    column_count=column_count,
                    file_size_bytes=size_bytes,
                )
            # keep_source 默认True：PG表/源快照保留，由现有分区清理延迟处理
            return {
                "etl_date": str(etl_date),
                "status": "transferred",
                "row_count": row_count,
                "column_count": column_count,
                "file_size_bytes": size_bytes,
                "pg_partition": pg_partition,
                "parquet_dir": str(date_dir),
            }
        except Exception as e:
            with get_db_session() as db:
                self._mark_snapshot_failed(db, target_snapshot, str(e))
            raise

    # ------------------------------------------------------------------
    # duckdb → pg（应急回退通道）
    # ------------------------------------------------------------------

    def _transfer_duckdb_to_pg(
        self,
        wide_table_name: str,
        version_hash: str,
        etl_date: date,
        keep_source: bool,
        overwrite: bool,
    ) -> Dict:
        with get_db_session() as db:
            source_snapshot = self._find_snapshot(
                db, wide_table_name, version_hash, etl_date, 'duckdb'
            )
            if not source_snapshot:
                return {
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "detail": f"未找到duckdb侧ready快照 ({wide_table_name} {version_hash[:8]} {etl_date})",
                }

            # 以源快照的实际版本与 Parquet 目录为准（不按调用方参数重新拼路径）
            try:
                actual_version_hash = validate_version_hash(source_snapshot.version_hash)
                pg_table = version_table_name(wide_table_name, actual_version_hash)
                version_dir = Path(source_snapshot.parquet_file_path)
                if self._duck_store._duck_compute_mode() == 'delegate':
                    # delegate 的目录在淘沙服务端，边界由内部接口校验
                    ensure_version_dir_for_wide_table(
                        version_dir.name, wide_table_name,
                    )
                else:
                    version_dir = Path(ensure_version_dir_within_storage(
                        version_dir, self._duck_store.storage_path, wide_table_name,
                    ))
                source_wide, source_vh = split_version_table_name(version_dir.name)
                # 旧版本目录必须有版本元数据且属于 current/history 合法候选；
                # 本版本目录本身由快照 FK 保证存在。
                if source_vh != actual_version_hash[:8]:
                    source_version = self._get_version(
                        db, source_wide, source_vh,
                    )
                    if not source_version or source_version.status not in (
                        'current', 'history',
                    ):
                        return {
                            "etl_date": str(etl_date),
                            "status": "skipped",
                            "detail": (
                                f"源Parquet目录版本无合法元数据: "
                                f"{source_wide}/{source_vh}"
                            ),
                        }
            except (PgPartitionError, TypeError) as e:
                return {
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "detail": f"源Parquet目录/版本定位失败: {e}",
                }

            date_dir = version_dir / f"etl_date={etl_date.strftime('%Y-%m-%d')}"
            if not date_dir.exists():
                return {
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "detail": f"Parquet日期目录不存在: {date_dir}",
                }

            # 幂等：目标PG物理分区已有数据则跳过（分区名按规范派生）
            from utils.analyze_db_utils import AnalyzeDBPartitionManager
            from .store.pg_partition import partition_name_for_version_table

            partition_name = partition_name_for_version_table(pg_table, etl_date)
            if not overwrite and AnalyzeDBPartitionManager.table_exists(partition_name):
                existing_rows = AnalyzeDBPartitionManager.count_partition_rows(partition_name)
                if existing_rows and existing_rows > 0:
                    return {
                        "etl_date": str(etl_date),
                        "status": "skipped",
                        "detail": f"目标PG分区已有 {existing_rows} 行（--overwrite 可重转）",
                    }

            indicator_metadata = self._get_version_metadata(db, actual_version_hash)
            target_snapshot = self._upsert_generating_snapshot(
                db, wide_table_name, actual_version_hash, etl_date, 'postgresql'
            )

        try:
            row_count = self._duck_store.push_parquet_to_pg(
                version_dir, etl_date, pg_table, indicator_metadata
            )
            with get_db_session() as db:
                self._mark_snapshot_ready(
                    db, target_snapshot,
                    parquet_file_path=pg_table,
                    row_count=row_count,
                    column_count=None,
                    file_size_bytes=None,
                )
            # keep_source 默认True：Parquet目录与duckdb快照保留
            return {
                "etl_date": str(etl_date),
                "status": "transferred",
                "row_count": row_count,
                "pg_table": pg_table,
                "pg_partition": partition_name,
            }
        except Exception as e:
            with get_db_session() as db:
                self._mark_snapshot_failed(db, target_snapshot, str(e))
            raise

    # ------------------------------------------------------------------
    # 快照元数据
    # ------------------------------------------------------------------

    @staticmethod
    def _find_snapshot(
        db,
        wide_table_name: str,
        version_hash: str,
        etl_date: date,
        storage_backend: str,
    ) -> Optional[FraudHunterWideTableSnapshot]:
        from sqlalchemy import and_

        return db.query(FraudHunterWideTableSnapshot).filter(and_(
            FraudHunterWideTableSnapshot.wide_table_name == wide_table_name,
            FraudHunterWideTableSnapshot.version_hash == version_hash,
            FraudHunterWideTableSnapshot.etl_date == etl_date,
            FraudHunterWideTableSnapshot.storage_backend == storage_backend,
            FraudHunterWideTableSnapshot.status == 'ready',
        )).first()

    @staticmethod
    def _upsert_generating_snapshot(
        db,
        wide_table_name: str,
        version_hash: str,
        etl_date: date,
        storage_backend: str,
    ) -> int:
        from sqlalchemy import and_

        snapshot = db.query(FraudHunterWideTableSnapshot).filter(and_(
            FraudHunterWideTableSnapshot.wide_table_name == wide_table_name,
            FraudHunterWideTableSnapshot.version_hash == version_hash,
            FraudHunterWideTableSnapshot.etl_date == etl_date,
            FraudHunterWideTableSnapshot.storage_backend == storage_backend,
        )).first()

        if snapshot:
            snapshot.status = 'generating'
            snapshot.error_message = None
            db.commit()
            return snapshot.id

        new_snapshot = FraudHunterWideTableSnapshot(
            wide_table_name=wide_table_name,
            etl_date=etl_date,
            version_hash=version_hash,
            parquet_file_path="",
            storage_backend=storage_backend,
            status='generating',
        )
        db.add(new_snapshot)
        db.commit()
        db.refresh(new_snapshot)
        return new_snapshot.id

    @staticmethod
    def _mark_snapshot_ready(
        db,
        snapshot_id: int,
        parquet_file_path: str,
        row_count: int,
        column_count: Optional[int],
        file_size_bytes: Optional[int],
    ) -> None:
        snapshot = db.query(FraudHunterWideTableSnapshot).get(snapshot_id)
        if not snapshot:
            return
        snapshot.status = 'ready'
        snapshot.parquet_file_path = parquet_file_path
        snapshot.row_count = row_count
        if column_count is not None:
            snapshot.column_count = column_count
        if file_size_bytes is not None:
            snapshot.file_size_bytes = file_size_bytes
        snapshot.generation_time = datetime.now()
        snapshot.error_message = None
        db.commit()

    @staticmethod
    def _mark_snapshot_failed(db, snapshot_id: int, error: str) -> None:
        snapshot = db.query(FraudHunterWideTableSnapshot).get(snapshot_id)
        if not snapshot:
            return
        snapshot.status = 'failed'
        snapshot.error_message = error[:1000]
        db.commit()

    @staticmethod
    def _get_version(db, wide_table_name: str, version_hash: str):
        from sqlalchemy import and_

        return db.query(FraudHunterWideTableVersion).filter(and_(
            FraudHunterWideTableVersion.wide_table_name == wide_table_name,
            FraudHunterWideTableVersion.version_hash == version_hash,
        )).first()

    @staticmethod
    def _get_version_metadata(db, version_hash: str) -> dict:
        version = db.query(FraudHunterWideTableVersion).filter(
            FraudHunterWideTableVersion.version_hash == version_hash
        ).first()
        if not version:
            raise ValueError(f"版本记录不存在: {version_hash[:8]}")
        return version.indicator_metadata or {}


def resolve_etl_dates(dates: Optional[List[str]], backfill: Optional[int]) -> List[date]:
    """解析 CLI 日期参数：--dates 列表 或 --backfill N（最近N天，含今日）"""
    if dates:
        return [datetime.strptime(d, '%Y-%m-%d').date() for d in dates]
    if backfill and backfill > 0:
        today = date.today()
        return [today - timedelta(days=i) for i in range(backfill)]
    raise ValueError("必须指定 --dates 或 --backfill 之一")
