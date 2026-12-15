"""
宽表同步服务

支持两种执行模式：
1. PySpark模式：直接提交Spark任务执行查询，通过JDBC写入PostgreSQL（推荐）
2. JDBC模式：通过HiveServer2 JDBC连接执行查询，fetch结果后批量写入PG

为避免长时间运行导致MySQL连接丢失，所有数据库操作都使用独立的session。
"""

from pathlib import Path
from typing import List, Dict, Optional, Tuple
from datetime import date, datetime, timedelta
import time
from contextlib import contextmanager

from sqlalchemy import text

from models.fraudhunter.wide_table import (
    FraudHunterWideTableVersion,
    FraudHunterWideTableSnapshot,
)
from models.db_base import get_db_session
from .version_manager import WideTableVersionManager
from .store import resolve_stores
from utils.logger import logger
from utils.config import settings
from domain.wide_table.version_delta import VersionDelta, WideTableComparator
from services.fraudhunter.wide_table_service.numeric_type_utils import WideTableNumericTypeHelper

# 宽表名称到对象类型的反向映射
WIDE_TABLE_TO_OBJECT_TYPE = {
    'dep_acct_wide_table': 'dep_acct_no',
    'cust_wide_table': 'cust_no',
    'loan_acct_wide_table': 'loan_acct_no',
}


@contextmanager
def _stage_timer(stage_name: str, wide_table_name: str, etl_date):
    """同步阶段计时上下文，记录每个阶段的耗时到日志（不落库）。

    日志格式: [阶段耗时] {stage_name} | wide_table=... etl_date=... | 耗时=Xs
    运维可在 backend/logs/ 按 "[阶段耗时]" 关键字检索各阶段耗时。
    """
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed = time.perf_counter() - start
        logger.info(
            f"[阶段耗时] {stage_name} | wide_table={wide_table_name} "
            f"etl_date={etl_date} | 耗时={elapsed:.3f}s"
        )


class WideTableSyncService:
    """宽表同步服务

    此服务不持有长期的db session引用，而是在每次数据库操作时获取新的session，
    以避免长时间Spark任务导致MySQL连接丢失。
    """

    def __init__(self) -> None:
        """初始化同步服务"""
        self.source_table = settings.fraudhunter_wide_table_source_table
        # offline_store 配置决定执行的后端列表（both → PG先、Parquet后 串行双写）
        self._stores = resolve_stores()

    def sync_wide_table(
        self,
        target_version_id: int,
        wide_table_name: str,
        version_hash: str,
        indicator_metadata: dict,
        etl_date: date,
        copy_candidates: Optional[list] = None,
    ) -> Optional[Dict]:
        """同步单个版本的单个日期宽表（按 offline_store 对各存储后端执行）

        Args:
            target_version_id: 目标版本ID
            wide_table_name: 宽表名称
            version_hash: 版本哈希
            indicator_metadata: 指标元数据
            etl_date: ETL日期

        Returns:
            成功: {"status": "ready", "id": snapshot_id, ...}
            跳过: {"status": "skipped", "skip_reason": reason, ...}
            失败: None
        """
        _total_start = time.perf_counter()

        try:
            # 0. 防御性守卫：version_hash 为 None 时直接跳过（避免后续三处 slice/write 先行炸掉）
            if not version_hash:
                logger.warning(
                    f"sync_wide_table 跳过（version_hash 为空，请排查 _get_sync_version_info "
                    f"是否成功获取了有效版本） wide_table={wide_table_name}"
                )
                logger.info(
                    f"[阶段耗时] sync_wide_table 跳过(skip_reason=version_hash_missing) | "
                    f"wide_table={wide_table_name} etl_date={etl_date}"
                )
                return {
                    "status": "skipped",
                    "skip_reason": "version_hash_missing",
                    "wide_table_name": wide_table_name,
                    "etl_date": str(etl_date)
                }

            # 1. 检查版本是否就绪（各后端共享）
            with _stage_timer("01_版本就绪检查", wide_table_name, etl_date):
                version_ready = self._check_version_ready(target_version_id, etl_date, version_hash)
            if not version_ready:
                logger.info(
                    f"[阶段耗时] sync_wide_table 跳过(skip_reason=version_not_ready) | "
                    f"wide_table={wide_table_name} etl_date={etl_date}"
                )
                return {
                    "status": "skipped",
                    "skip_reason": "version_not_ready",
                    "wide_table_name": wide_table_name,
                    "etl_date": str(etl_date)
                }

            # 2. 已存在快照检查（按 storage_backend 隔离）。先于复制源探测执行，
            #    与 main 一致：已有 ready 快照的日期不产生任何 PG 探测查询
            existing_results = {}
            for store in self._stores:
                with _stage_timer(f"02_已存在快照检查[{store.name}]", wide_table_name, etl_date):
                    existing_result = self._get_existing_snapshot(
                        wide_table_name, etl_date, version_hash, store.name
                    )
                if existing_result:
                    logger.info(
                        f"[阶段耗时] sync_wide_table 跳过(skip_reason=snapshot_exists, "
                        f"backend={store.name}) | wide_table={wide_table_name} etl_date={etl_date}"
                    )
                    existing_results[store.name] = existing_result
            if len(existing_results) == len(self._stores):
                return self._merge_store_results(
                    [existing_results[s.name] for s in self._stores]
                )

            # 3. 计算指标差异，确定同步路径（各后端共享）
            # 先尝试寻找可复用的旧版本表（有该表的候选人，其 metadata 才是可比的前任版本）
            effective_curr_md: dict = {}
            effective_candidates = copy_candidates or []

            with _stage_timer("03_差异计算与复制源查找", wide_table_name, etl_date):
                old_pg_table, old_meta, old_pg_version_hash = self._find_copy_source(
                    wide_table_name, etl_date, effective_candidates
                )
                if old_meta:
                    effective_curr_md = old_meta

                delta = self._build_sync_delta(effective_curr_md, indicator_metadata)
            pg_table_name = f"{wide_table_name}_{version_hash[:8]}"

            # 4. 逐后端执行（已有 ready 快照的后端直接复用检查结果；
            #    both 模式下某后端失败不影响另一后端）
            # both 模式（PG 先、DuckDB 后）：PG 已有本版本该日期的数据时，DuckDB 直接从
            # PG 拉取，不再跑第二次 Spark（二期阶段 11）
            dual_write = len(self._stores) > 1
            pg_source = None
            results = []
            for store in self._stores:
                if store.name in existing_results:
                    result = existing_results[store.name]
                else:
                    result = self._sync_date_for_store(
                        store=store,
                        wide_table_name=wide_table_name,
                        version_hash=version_hash,
                        indicator_metadata=indicator_metadata,
                        etl_date=etl_date,
                        pg_table_name=pg_table_name,
                        old_pg_table=old_pg_table,
                        delta=delta,
                        effective_candidates=effective_candidates,
                        pg_source=pg_source if store.name == 'duckdb' else None,
                    )
                results.append(result)
                if dual_write and store.name == 'postgresql':
                    pg_source = self._pg_source_for_duckdb(
                        result, wide_table_name, pg_table_name, old_pg_table,
                        old_pg_version_hash, etl_date,
                    )

            _total_elapsed = time.perf_counter() - _total_start
            logger.info(
                f"[阶段耗时] sync_wide_table 完成 | wide_table={wide_table_name} "
                f"etl_date={etl_date} table={pg_table_name} "
                f"backends={[s.name for s in self._stores]} | 总耗时={_total_elapsed:.3f}s"
            )

            return self._merge_store_results(results)

        except Exception as e:
            _total_elapsed = time.perf_counter() - _total_start
            logger.error(f"宽表同步失败: {wide_table_name}, etl_date={etl_date}, error={e}", exc_info=True)
            logger.error(
                f"[阶段耗时] sync_wide_table 失败 | wide_table={wide_table_name} "
                f"etl_date={etl_date} | 总耗时={_total_elapsed:.3f}s"
            )
            return None

    def _find_duckdb_copy_source(
        self,
        store,
        wide_table_name: str,
        etl_date: date,
        copy_candidates: list,
    ) -> Tuple[Optional[str], Optional[dict]]:
        """从历史版本候选中找旧 duckdb 快照的 Parquet 版本目录（增量基准/零拷贝复用）

        与 _find_copy_source（PG分区探测）平行：按候选顺序查该日期的 ready duckdb
        快照，经 store.probe_parquet 校验日期目录存在且有数据（行数>0）。
        probe 在 local/remote 模式探测本机目录，delegate 模式（DS）经淘沙接口探测。

        Returns:
            (旧版本Parquet目录绝对路径, 旧版本指标元数据) 或 (None, None)
        """
        from sqlalchemy import and_

        if not copy_candidates:
            return None, None

        with get_db_session() as db:
            for cand in copy_candidates:
                version_hash = cand.get('version_hash')
                if not version_hash:
                    continue

                snapshot = db.query(FraudHunterWideTableSnapshot).filter(and_(
                    FraudHunterWideTableSnapshot.wide_table_name == wide_table_name,
                    FraudHunterWideTableSnapshot.version_hash == version_hash,
                    FraudHunterWideTableSnapshot.etl_date == etl_date,
                    FraudHunterWideTableSnapshot.storage_backend == 'duckdb',
                    FraudHunterWideTableSnapshot.status == 'ready',
                )).first()

                if not snapshot or not snapshot.parquet_file_path:
                    continue

                version_dir = snapshot.parquet_file_path
                try:
                    from .store.pg_partition import ensure_version_dir_for_wide_table
                    ensure_version_dir_for_wide_table(Path(version_dir).name, wide_table_name)
                    probe = store.probe_parquet(version_dir, etl_date)
                except Exception as e:
                    logger.warning(f"[duckdb增量诊断] 探测失败: {version_hash[:8]}, {e}")
                    continue
                if probe.get('error'):
                    logger.warning(f"[duckdb增量诊断] 计数失败: {version_hash[:8]}, {probe['error']}")
                    continue
                if not probe.get('exists'):
                    logger.info(
                        f"[duckdb增量诊断] 候选无数据文件: version={version_hash[:8]}, "
                        f"dir={version_dir}, etl_date={etl_date}"
                    )
                    continue

                rows = int(probe.get('rows') or 0)
                if rows <= 0:
                    continue

                metadata = cand.get('indicator_metadata') or {}
                logger.info(
                    f"[duckdb增量诊断] 选中可复用旧Parquet目录: version={version_hash[:8]}, "
                    f"dir={version_dir}, rows={rows}"
                )
                return str(version_dir), metadata

        return None, None

    @staticmethod
    def _pg_source_for_duckdb(pg_result: Optional[Dict], wide_table_name: str,
                              pg_table_name: str, old_pg_table: Optional[str],
                              old_pg_version_hash: Optional[str],
                              etl_date: date) -> Optional[Dict]:
        """both 模式下 DuckDB 可直接拉取的 PG 数据源（无则返回 None，DuckDB 走自身路径）

        - PG 本版本快照 ready（本次新同步或已存在）→ 本版本当日**物理分区**
          （直读，不再对母表做 etl_date 过滤）；
        - PG 因"版本无变化且有可复用旧分区"跳过 → 该旧物理分区
          （必须来自合法候选版本 + 元数据，且与候选版本/日期精确匹配）。
        只接受可信宽表/版本/日期派生的规范物理分区；跨表/非候选/非法日期直接放弃复用。
        """
        from .store.pg_partition import (
            PgPartitionError,
            ensure_partition_for_wide_table,
            partition_name,
            partition_name_for_version_table,
            validate_version_hash,
        )

        if not pg_result:
            return None
        try:
            if pg_result.get('status') == 'ready':
                partition = partition_name_for_version_table(pg_table_name, etl_date)
                return {
                    'table': partition, 'rows': pg_result.get('row_count'),
                    'kind': 'current_version', 'is_partition': True,
                }
            if (pg_result.get('skip_reason') == 'version_unchanged_with_reusable_base'
                    and old_pg_table and old_pg_version_hash):
                # 合法旧版本复用：必须精确等于合法候选版本派生的当日分区，不能只看同宽前缀
                candidate_vh = validate_version_hash(old_pg_version_hash)
                expected = partition_name(wide_table_name, candidate_vh, etl_date)
                if old_pg_table != expected:
                    raise PgPartitionError(
                        f"旧分区与候选版本不匹配: {old_pg_table!r}，期望 {expected}"
                    )
                partition = ensure_partition_for_wide_table(
                    old_pg_table, wide_table_name, etl_date,
                )
                return {
                    'table': partition, 'rows': None,
                    'kind': 'reusable_base', 'is_partition': True,
                }
        except PgPartitionError as e:
            logger.warning(f"[双写复用] 放弃从PG直读物理分区: {e}")
        return None

    def _sync_date_for_store(
        self,
        store,
        wide_table_name: str,
        version_hash: str,
        indicator_metadata: dict,
        etl_date: date,
        pg_table_name: str,
        old_pg_table: Optional[str],
        delta: VersionDelta,
        effective_candidates: list,
        pg_source: Optional[Dict] = None,
    ) -> Optional[Dict]:
        """对单个存储后端执行单日期同步（失败返回 None，不中断其他后端）"""
        snapshot_id = None
        try:
            # 已存在快照检查已由 sync_wide_table 统一完成（先于复制源探测）
            # 各后端独立解析增量基准与差异（duckdb 基准为旧 Parquet 目录）
            if store.name == 'duckdb':
                base_ref, base_meta = self._find_duckdb_copy_source(
                    store, wide_table_name, etl_date, effective_candidates
                )
                store_delta = self._build_sync_delta(base_meta or {}, indicator_metadata)
            else:
                base_ref, store_delta = old_pg_table, delta

            # 版本无变化 + 可复用旧表 → PG零同步跳过；duckdb新快照零拷贝指向旧目录
            if base_ref and store_delta.is_unchanged and store.supports_delta_insert_select:
                if store.name == 'duckdb':
                    return self._zero_copy_snapshot(
                        store, wide_table_name, etl_date, version_hash,
                        pg_table_name, base_ref, effective_candidates
                    )
                logger.info(
                    f"[跳过] 版本无变化且存在可复用旧表: backend={store.name}, "
                    f"table={pg_table_name}, reusable_base={base_ref}"
                )
                logger.info(
                    f"[阶段耗时] sync_wide_table 跳过(skip_reason=version_unchanged_with_reusable_base, "
                    f"backend={store.name}) | wide_table={wide_table_name} etl_date={etl_date}"
                )
                return {
                    "status": "skipped",
                    "skip_reason": "version_unchanged_with_reusable_base",
                    "wide_table_name": wide_table_name,
                    "etl_date": str(etl_date),
                    "reusable_base_table": base_ref,
                    "storage_backend": store.name,
                    "is_new_sync": False,
                }

            # 创建或更新Snapshot记录为generating状态（仅真正执行同步时记录状态）
            with _stage_timer(f"04_创建generating快照[{store.name}]", wide_table_name, etl_date):
                snapshot_id = self._create_generating_snapshot(
                    wide_table_name, etl_date, version_hash, store.name
                )

            # 数据同步（PG 复用 / 增量 / 全量）
            with _stage_timer(f"05_数据同步[{store.name}]", wide_table_name, etl_date):
                if pg_source:
                    logger.info(
                        f"[双写复用] DuckDB 直接拉取 PG 数据，跳过 Spark: "
                        f"wide_table={wide_table_name}, etl_date={etl_date}, "
                        f"source={pg_source['table']}({pg_source['kind']}), "
                        f"expected_rows={pg_source['rows']}"
                    )
                    row_count, column_count = store.write_from_pg_table(
                        pg_source['table'], pg_table_name, etl_date,
                        expected_rows=pg_source['rows'],
                        direct_partition=bool(pg_source.get('is_partition')),
                    )
                elif base_ref and store_delta.has_any_change and store.supports_delta_insert_select:
                    logger.info(
                        f"[增量] 走delta insert-select路径: backend={store.name}, "
                        f"table={pg_table_name}, "
                        f"changed={len(store_delta.changed_cols)}, new={len(store_delta.new_cols)}, "
                        f"removed={len(store_delta.removed_cols)}, static={len(store_delta.static_cols)}"
                    )
                    row_count, column_count = self._execute_delta_insert_select_sync(
                        store,
                        wide_table_name=wide_table_name,
                        target_metadata=indicator_metadata,
                        etl_date=etl_date,
                        pg_table_name=pg_table_name,
                        base_ref=base_ref,
                        static_cols=store_delta.static_cols,
                        inc_cols=store_delta.deferred_cols,
                    )
                else:
                    fallback_reason = (
                        "no_copy_candidates" if not effective_candidates
                        else "no_usable_old_partition" if not base_ref
                        else "store_delta_unsupported"
                    )
                    logger.warning(
                        f"[全量回退] 走全量同步路径: backend={store.name}, "
                        f"wide_table={wide_table_name}, "
                        f"etl_date={etl_date}, target_version={version_hash[:8]}, "
                        f"reason={fallback_reason}, "
                        f"copy_candidates={len(effective_candidates)}, "
                        f"target_indicators={len(indicator_metadata)}；"
                        f"详细候选淘汰原因见此前的[全量回退诊断]日志"
                    )
                    row_count, column_count = self._execute_data_sync(
                        store, wide_table_name, indicator_metadata, etl_date, pg_table_name
                    )

            # 更新Snapshot为ready状态（快照引用由后端决定：PG表名 / Parquet目录）
            with _stage_timer(f"06_更新ready状态[{store.name}]", wide_table_name, etl_date):
                self._update_snapshot_ready(
                    snapshot_id,
                    store.snapshot_ref(pg_table_name, etl_date),
                    row_count,
                    column_count
                )

            logger.info(
                f"宽表同步成功: backend={store.name}, {pg_table_name}, "
                f"{row_count}行, {column_count}列"
            )
            return {
                "id": snapshot_id,
                "status": "ready",
                "row_count": row_count,
                "column_count": column_count,
                "file_size": 0,
                "storage_backend": store.name,
                "is_new_sync": True
            }

        except Exception as e:
            logger.error(
                f"宽表同步失败: backend={store.name}, wide_table={wide_table_name}, "
                f"etl_date={etl_date}, error={e}",
                exc_info=True
            )
            self._update_snapshot_failed(snapshot_id, str(e))
            return None

    def _zero_copy_snapshot(
        self,
        store,
        wide_table_name: str,
        etl_date: date,
        version_hash: str,
        pg_table_name: str,
        base_ref: str,
        effective_candidates: list,
    ) -> Dict:
        """duckdb 版本无变化零拷贝：新快照直接指向旧 Parquet 目录（Parquet不可变，绝对安全）"""
        from sqlalchemy import and_

        snapshot_id = self._create_generating_snapshot(
            wide_table_name, etl_date, version_hash, store.name
        )
        try:
            row_count, column_count = None, None
            with get_db_session() as db:
                old_snapshot = None
                for cand in effective_candidates:
                    old_hash = cand.get('version_hash')
                    if not old_hash:
                        continue
                    old_snapshot = db.query(FraudHunterWideTableSnapshot).filter(and_(
                        FraudHunterWideTableSnapshot.wide_table_name == wide_table_name,
                        FraudHunterWideTableSnapshot.version_hash == old_hash,
                        FraudHunterWideTableSnapshot.etl_date == etl_date,
                        FraudHunterWideTableSnapshot.storage_backend == 'duckdb',
                        FraudHunterWideTableSnapshot.status == 'ready',
                    )).first()
                    if old_snapshot:
                        break
                if old_snapshot:
                    row_count = old_snapshot.row_count
                    column_count = old_snapshot.column_count

            self._update_snapshot_ready(
                snapshot_id, base_ref,
                row_count or 0, column_count or 0
            )
            # 引用计数由 parquet 清理任务按快照引用判断，零拷贝目录不会被误删
            logger.info(
                f"[零拷贝] 版本无变化，新快照指向旧Parquet目录: backend=duckdb, "
                f"table={pg_table_name}, dir={base_ref}, rows={row_count}"
            )
            return {
                "id": snapshot_id,
                "status": "ready",
                "row_count": row_count or 0,
                "column_count": column_count or 0,
                "file_size": 0,
                "storage_backend": store.name,
                "is_new_sync": True
            }
        except Exception as e:
            self._update_snapshot_failed(snapshot_id, str(e))
            raise

    @staticmethod
    def _merge_store_results(results: list) -> Optional[Dict]:
        """合并各后端同步结果：任一 ready 即成功；全部跳过取首个跳过；全部失败返回 None"""
        ready_results = [r for r in results if r and r.get("status") == "ready"]
        if ready_results:
            merged = dict(ready_results[0])
            merged["is_new_sync"] = any(r.get("is_new_sync") for r in ready_results)
            return merged

        skipped_results = [r for r in results if r]
        if skipped_results:
            return skipped_results[0]
        return None

    def _check_version_ready(
        self,
        target_version_id: int,
        etl_date: date,
        version_hash: str
    ) -> bool:
        """检查版本是否就绪"""
        with get_db_session() as db:
            version_manager = WideTableVersionManager(db)
            target_version = db.query(FraudHunterWideTableVersion).get(target_version_id)

            if not target_version:
                logger.error(f"未找到版本 ID={target_version_id}")
                return False

            is_ready, missing_tasks = version_manager.check_target_version_ready(
                target_version, etl_date
            )

            if not is_ready:
                logger.debug(
                    f"版本 {version_hash[:16]}... 在 {etl_date} 未就绪，"
                    f"缺失 {len(missing_tasks)} 个任务"
                )
                return False

            return True

    def _get_existing_snapshot(
        self,
        wide_table_name: str,
        etl_date: date,
        version_hash: str,
        storage_backend: str = 'postgresql'
    ) -> Optional[Dict]:
        """检查是否已存在ready状态的快照（按存储后端隔离）"""
        from sqlalchemy import and_

        with get_db_session() as db:
            existing_snapshot = db.query(FraudHunterWideTableSnapshot).filter(
                and_(
                    FraudHunterWideTableSnapshot.wide_table_name == wide_table_name,
                    FraudHunterWideTableSnapshot.etl_date == etl_date,
                    FraudHunterWideTableSnapshot.version_hash == version_hash,
                    FraudHunterWideTableSnapshot.storage_backend == storage_backend,
                    FraudHunterWideTableSnapshot.status == 'ready'
                )
            ).first()

            if existing_snapshot:
                logger.debug(
                    f"该日期 {etl_date} 的宽表已存在且状态为ready"
                    f"（backend={storage_backend}），跳过同步"
                )
                return {
                    "id": existing_snapshot.id,
                    "status": "ready",
                    "row_count": existing_snapshot.row_count,
                    "storage_backend": storage_backend,
                    "is_new_sync": False
                }

            return None

    def _create_generating_snapshot(
        self,
        wide_table_name: str,
        etl_date: date,
        version_hash: str,
        storage_backend: str = 'postgresql'
    ) -> int:
        """创建或更新Snapshot记录为generating状态，返回snapshot_id"""
        from sqlalchemy import and_

        with get_db_session() as db:
            existing_snapshot = db.query(FraudHunterWideTableSnapshot).filter(
                and_(
                    FraudHunterWideTableSnapshot.wide_table_name == wide_table_name,
                    FraudHunterWideTableSnapshot.etl_date == etl_date,
                    FraudHunterWideTableSnapshot.version_hash == version_hash,
                    FraudHunterWideTableSnapshot.storage_backend == storage_backend
                )
            ).first()

            if existing_snapshot:
                existing_snapshot.status = 'generating'
                existing_snapshot.error_message = None
                db.commit()
                return existing_snapshot.id
            else:
                new_snapshot = FraudHunterWideTableSnapshot(
                    wide_table_name=wide_table_name,
                    etl_date=etl_date,
                    version_hash=version_hash,
                    parquet_file_path="",
                    storage_backend=storage_backend,
                    status='generating'
                )
                db.add(new_snapshot)
                db.commit()
                db.refresh(new_snapshot)
                return new_snapshot.id

    def _execute_data_sync(
        self,
        store,
        wide_table_name: str,
        indicator_metadata: dict,
        etl_date: date,
        pg_table_name: str,
        create_table: bool = True,
    ) -> Tuple[int, int]:
        """执行数据同步（全量路径）

        Args:
            store: 存储后端实例
            create_table: 是否在此方法内部创建存储目标。
                          增量路径将此置为 False（表已由调用方创建）。
        Returns:
            (row_count, column_count)
        """

        # 1. 保证存储目标存在
        if create_table:
            store.ensure_table(pg_table_name, indicator_metadata, etl_date)

        # 2. 构建 Spark SQL PIVOT 查询（全量）
        sql = self._build_pivot_sql(wide_table_name, indicator_metadata, etl_date)

        # 3. 执行 Spark 查询并写入存储
        refresh_sql = f"refresh table {self.source_table}"
        return store.write_pivot(sql, pg_table_name, etl_date, refresh_sql=refresh_sql)

    def _execute_delta_insert_select_sync(
        self,
        store,
        wide_table_name: str,
        target_metadata: dict,
        etl_date: date,
        pg_table_name: str,
        base_ref: str,
        static_cols: list,
        inc_cols: list,
    ) -> Tuple[int, int]:
        """增量路径：PIVOT 变化列写 delta 辅助表 + 存储侧合并

        base_ref 语义随存储后端：PG 为旧分区表名；duckdb 为旧版本 Parquet 目录。
        """
        etl_date_str = etl_date.strftime('%Y-%m-%d')
        etl_date_suffix = etl_date.strftime('%Y%m%d')
        delta_table = None

        # PG 需预先建目标宽表+分区（INSERT目标）；duckdb 由 merge 直接落新版本目录
        if store.name == 'postgresql':
            store.ensure_table(pg_table_name, target_metadata, etl_date)

        try:
            if inc_cols:
                delta_table = f"_delta_{pg_table_name}_{etl_date_suffix}"
                inc_metadata = self._metadata_for_codes(target_metadata, inc_cols)
                store.create_heap_table(delta_table, inc_metadata)

                pivot_sql = self._build_pivot_sql_inc(
                    wide_table_name, target_metadata, etl_date, inc_cols
                )
                refresh_sql = f"refresh table {self.source_table}"
                store.write_pivot_to_pg(pivot_sql, delta_table, etl_date, refresh_sql=refresh_sql)

            try:
                row_count = store.merge_delta_insert_select(
                    dest_table=pg_table_name,
                    base_table=base_ref,
                    delta_table=delta_table,
                    target_metadata=target_metadata,
                    static_cols=static_cols,
                    inc_cols=inc_cols,
                    etl_date=etl_date_str,
                )
            except Exception as e:
                # 增量前置不变量破坏（delta 出现旧版本不存在的 target_id）：
                # 静默合并会丢行，自动回退全量路径重算（Issue #7）
                from .store.duckdb_parquet_store import TargetUniverseChangedError
                if not isinstance(e, TargetUniverseChangedError):
                    raise
                logger.warning(
                    f"[{wide_table_name}] {e}；自动回退全量路径重算"
                )
                return self._execute_data_sync(
                    store, wide_table_name, target_metadata, etl_date,
                    pg_table_name, create_table=False,
                )
            column_count = len(list(target_metadata.keys())) + 2
            return row_count, column_count
        finally:
            if delta_table:
                store.drop_table(delta_table)

    def _update_snapshot_ready(
        self,
        snapshot_id: int,
        pg_table_name: str,
        row_count: int,
        column_count: int
    ) -> None:
        """更新Snapshot为ready状态"""
        with get_db_session() as db:
            snapshot = db.query(FraudHunterWideTableSnapshot).get(snapshot_id)
            if snapshot:
                snapshot.status = 'ready'
                snapshot.parquet_file_path = pg_table_name
                snapshot.row_count = row_count
                snapshot.column_count = column_count
                snapshot.file_size_bytes = 0
                snapshot.generation_time = datetime.now()
                snapshot.error_message = None
                db.commit()

    def _update_snapshot_failed(self, snapshot_id: Optional[int], error_message: str) -> None:
        """更新Snapshot为failed状态"""
        if not snapshot_id:
            return

        try:
            with get_db_session() as db:
                snapshot = db.query(FraudHunterWideTableSnapshot).get(snapshot_id)
                if snapshot:
                    snapshot.status = 'failed'
                    snapshot.error_message = error_message[:1000]
                    db.commit()
        except Exception as db_error:
            logger.error(f"更新Snapshot失败状态时出错: {db_error}")

    def sync_multi_dates(
        self,
        wide_table_name: str,
        lookback_days: int
    ) -> Dict:
        """批量同步多个日期的宽表

        Args:
            wide_table_name: 宽表名称
            lookback_days: 回溯天数

        Returns:
            同步结果统计: {
                "wide_table_name": str,
                "total_dates": int,
                "synced": int,
                "skipped": int,
                "failed": int,
                "details": [...]
            }
        """
        from sqlalchemy import and_

        logger.info(f"开始同步宽表: {wide_table_name}, 回溯 {lookback_days} 天")

        # 1. 获取版本信息
        version_info = self._get_sync_version_info(wide_table_name)
        if not version_info:
            return self._empty_sync_result(wide_table_name, lookback_days)

        # 2. 计算ETL日期范围
        etl_dates = self._calculate_etl_dates(lookback_days)

        # 3. 遍历每个日期进行同步
        stats = self._sync_dates(
            etl_dates, wide_table_name, version_info
        )

        # 4. 构建结果并检查版本切换
        result = {
            "wide_table_name": wide_table_name,
            "total_dates": len(etl_dates),
            "synced": stats['synced'],
            "skipped": stats['skipped'],
            "skipped_ready": stats['skipped_ready'],
            "skipped_not_ready": stats['skipped_not_ready'],
            "failed": stats['failed'],
            "details": stats['details'],
            "version_promoted": False,
            "new_current_version": None
        }

        self._log_sync_summary(wide_table_name, result)

        # 5. 检查并执行版本切换
        if stats['synced'] > 0:
            self._try_promote_version(wide_table_name, result)

        return result

    def _diff_indicators(
        self,
        current_metadata: dict,
        target_metadata: dict
    ) -> Tuple[list, list, list]:
        """
        将指标按版本变化情况分为三类。

        实现已迁移至 WideTableComparator.diff()，本方法是适配层，
        供存量调用方（20+ 处引用）无感过渡，保持签名和返回值完全不变。

        Returns:
            (changed, new, static) — 各自都是 indicator_code 列表
              changed: 两版 version 号不同的指标 → 走 PIVOT + UPDATE
              new:     target 有但 current 无（新增指标）→ 同上
              static:  两版 version 号一致的指标   → COPY 复用
        """
        delta = WideTableComparator.diff(current_metadata, target_metadata)
        logger.debug(
            f"指标差异分析: changed={len(delta.changed_cols)}, new={len(delta.new_cols)}, static={len(delta.static_cols)}"
        )
        return delta.changed_cols, delta.new_cols, delta.static_cols

    def _build_sync_delta(self, current_metadata: dict, target_metadata: dict) -> VersionDelta:
        return WideTableComparator.diff(current_metadata, target_metadata)

    def _find_copy_source(
        self,
        wide_table_name: str,
        etl_date: date,
        copy_candidates: list,
    ) -> Tuple[Optional[str], Optional[dict], Optional[str]]:
        """从历史版本中找到第一个有数据的旧表用于 COPY

        按 copy_candidates 顺序
        拼接带分区的表名（如 dep_acct_wide_table_92879646_20251228），
        并验证该分区不仅存在而且行数 > 0 才返回。

        Returns:
            (old_pg_partitioned_table_name, old_indicator_metadata, candidate_version_hash)
            或 (None, None, None)。第三项是分区来源的合法候选版本，供 both 复用
            精确绑定，禁止仅凭同名前缀接受来源。
        """

        from utils.analyze_db_utils import AnalyzeDBPartitionManager

        etl_date_str = etl_date.strftime('%Y%m%d')

        if not copy_candidates:
            logger.warning(
                f"[全量回退诊断] 未配置可复用的历史版本候选: "
                f"wide_table={wide_table_name}, etl_date={etl_date}, "
                f"reason=no_copy_candidates；通常表示首次同步，或该宽表尚无current/history版本"
            )
            return None, None, None

        logger.info(
            f"[增量诊断] 开始查找可复用旧分区: wide_table={wide_table_name}, "
            f"etl_date={etl_date}, candidates={len(copy_candidates)}"
        )

        rejected = {
            "missing_version_hash": [],
            "table_missing_or_check_failed": [],
            "row_count_failed": [],
            "empty_partition": [],
        }

        for index, cand in enumerate(copy_candidates, start=1):
            version_hash = cand.get('version_hash')
            status = cand.get('status', 'unknown')
            if not version_hash:
                candidate_name = f"candidate#{index}(status={status})"
                rejected["missing_version_hash"].append(candidate_name)
                logger.info(
                    f"[增量诊断] 淘汰候选: {candidate_name}, "
                    f"reason=missing_version_hash"
                )
                continue

            pg_partition = f"{wide_table_name}_{version_hash[:8]}_{etl_date_str}"
            if not AnalyzeDBPartitionManager.table_exists(pg_partition):
                rejected["table_missing_or_check_failed"].append(pg_partition)
                logger.info(
                    f"[增量诊断] 淘汰候选: status={status}, "
                    f"version={version_hash[:8]}, table={pg_partition}, "
                    f"reason=table_missing_or_check_failed"
                )
                continue
            row_count = AnalyzeDBPartitionManager.count_partition_rows(pg_partition)
            if row_count < 0:
                rejected["row_count_failed"].append(pg_partition)
                logger.info(
                    f"[增量诊断] 淘汰候选: status={status}, "
                    f"version={version_hash[:8]}, table={pg_partition}, "
                    f"reason=row_count_failed"
                )
                continue
            if row_count == 0:
                rejected["empty_partition"].append(pg_partition)
                logger.info(
                    f"[增量诊断] 淘汰候选: status={status}, "
                    f"version={version_hash[:8]}, table={pg_partition}, "
                    f"reason=empty_partition"
                )
                continue

            metadata = cand.get('indicator_metadata') or {}
            logger.info(
                f"[增量诊断] 选中可复用旧分区: status={status}, "
                f"version={version_hash[:8]}, table={pg_partition}, "
                f"row_count={row_count}, indicators={len(metadata)}"
            )
            return pg_partition, metadata, version_hash

        rejected_summary = "; ".join(
            f"{reason}={len(tables)}"
            + (f"[{', '.join(tables[:3])}]" if tables else "")
            for reason, tables in rejected.items()
            if tables
        )
        logger.warning(
            f"[全量回退诊断] 所有历史版本候选均不可复用: "
            f"wide_table={wide_table_name}, etl_date={etl_date}, "
            f"reason=no_usable_old_partition, checked={len(copy_candidates)}；"
            f"{rejected_summary or '未记录到明确淘汰原因，请检查候选数据结构'}"
        )
        return None, None, None

    @staticmethod
    def _metadata_for_codes(indicator_metadata: dict, indicator_codes: list) -> dict:
        indicator_code_set = set(indicator_codes)
        return {
            key: meta
            for key, meta in indicator_metadata.items()
            if meta.get("indicator_code") in indicator_code_set
        }

    def _build_typed_pivot_outer_select(
        self,
        pivot_sql: str,
        indicator_metadata: dict,
        etl_date: date,
    ) -> str:
        select_columns = [
            "target_id",
            *WideTableNumericTypeHelper.spark_select_expressions(indicator_metadata),
            f"'{etl_date.strftime('%Y-%m-%d')}' as etl_date",
        ]
        select_clause = ",\n    ".join(select_columns)
        return f"""
SELECT
    {select_clause}
FROM (
{pivot_sql}
) AS pivot_result
""".strip()

    def _build_pivot_sql_inc(
        self,
        wide_table_name: str,
        indicator_metadata: dict,
        etl_date: date,
        inc_codes: list
    ) -> str:
        """构建仅针对变动指标的 Spark SQL PIVOT 查询

        与 _build_pivot_sql 逻辑完全一致，唯独 PIVOT IN 子句只用 inc_codes。
        """
        if not inc_codes:
            raise ValueError("变动指标编码列表为空，不需要构建增量 PIVOT SQL")

        object_type = WIDE_TABLE_TO_OBJECT_TYPE.get(wide_table_name, '')
        in_clause = ", ".join([f"'{code}' AS {code}" for code in inc_codes])
        etl_date_str = etl_date.strftime('%Y-%m-%d')

        inner_sql = f"""
SELECT *
FROM (
    SELECT
        target_id,
        indicator_id,
        indicator_value
    FROM {self.source_table}
    WHERE etl_date = '{etl_date_str}'
      AND object_type = '{object_type}'
      AND indicator_id IN ({', '.join(repr(c) for c in inc_codes)})
      AND target_id IS NOT NULL
) AS source_data
PIVOT (
    MAX(indicator_value)
    FOR indicator_id IN ({in_clause})
)
""".strip()
        inc_metadata = self._metadata_for_codes(indicator_metadata, inc_codes)
        sql = self._build_typed_pivot_outer_select(
            pivot_sql=inner_sql,
            indicator_metadata=inc_metadata,
            etl_date=etl_date,
        )
        logger.debug(f"生成增量PIVOT SQL ({len(inc_codes)}个指标):\n{sql}")
        return sql

    def _get_sync_version_info(self, wide_table_name: str) -> Optional[Dict]:
        """获取用于同步的版本信息

        target 版本为主（正在发布的新版本），若不存在则降级用 current 版本。
        copy_candidates 同时收集 current 和 history 版本，用于 _find_copy_source 查找
        可复用的历史分区来 COPY static 列。
        """
        from sqlalchemy import and_

        with get_db_session() as db:
            target_version = db.query(FraudHunterWideTableVersion).filter(
                and_(
                    FraudHunterWideTableVersion.wide_table_name == wide_table_name,
                    FraudHunterWideTableVersion.status == 'target'
                )
            ).first()

            current_version = db.query(FraudHunterWideTableVersion).filter(
                and_(
                    FraudHunterWideTableVersion.wide_table_name == wide_table_name,
                    FraudHunterWideTableVersion.status == 'current'
                )
            ).first()

            # 收集可用于 COPY 的历史版本（current + history，均需要 version_hash）
            copy_candidates = []
            copy_vers = db.query(FraudHunterWideTableVersion).filter(
                           and_(
                               FraudHunterWideTableVersion.wide_table_name == wide_table_name,
                               FraudHunterWideTableVersion.status.in_(['history', 'current']),
                           )
                       ).order_by(
                           FraudHunterWideTableVersion.created_at.desc()
                       ).limit(10).all()

            for ver in copy_vers:
                copy_candidates.append({
                    'version_hash': ver.version_hash,
                    'indicator_metadata': ver.indicator_metadata,
                    'status': ver.status,
                })

            if not target_version and not current_version:
                logger.warning(f"{wide_table_name} 没有target和current版本，跳过同步")
                return None

            # 优先使用 target 版本，否则降级用 current 版本
            version = target_version or current_version

            selected_source = 'target' if target_version else 'current'
            selected_hash = version.version_hash[:8] if version.version_hash else 'missing'
            candidate_summary = [
                f"{candidate.get('status', 'unknown')}:"
                f"{(candidate.get('version_hash') or 'missing')[:8]}:"
                f"indicators={len(candidate.get('indicator_metadata') or {})}"
                for candidate in copy_candidates
            ]
            logger.info(
                f"[增量诊断] 版本候选收集完成: wide_table={wide_table_name}, "
                f"selected_source={selected_source}, selected_version={selected_hash}, "
                f"copy_candidates={len(copy_candidates)}, "
                f"candidate_details={candidate_summary or ['none']}"
            )

            return {
                'target_version_id': version.id,
                'version_hash': version.version_hash,
                'indicator_metadata': version.indicator_metadata,
                'copy_candidates': copy_candidates,
            }

    def _empty_sync_result(self, wide_table_name: str, lookback_days: int) -> Dict:
        """返回空的同步结果"""
        return {
            "wide_table_name": wide_table_name,
            "total_dates": lookback_days,
            "synced": 0,
            "skipped": 0,
            "failed": 0,
            "details": []
        }

    def _calculate_etl_dates(self, lookback_days: int) -> List[date]:
        """计算ETL日期范围"""
        today = date.today()
        return [today - timedelta(days=i) for i in range(lookback_days)]

    def _sync_dates(
        self,
        etl_dates: List[date],
        wide_table_name: str,
        version_info: Dict
    ) -> Dict:
        """同步多个日期，返回统计信息"""
        synced = skipped = skipped_ready = skipped_not_ready = failed = 0
        details = []

        for etl_date in etl_dates:
            result = self._sync_single_date(
                etl_date, wide_table_name, version_info
            )

            status = result.get('status')
            if status == 'ready' and result.get('is_new_sync', False):
                synced += 1
                logger.info(f"宽表同步成功: {wide_table_name} {etl_date}, {result.get('row_count')}行")
                details.append({
                    "etl_date": str(etl_date),
                    "status": "synced",
                    "row_count": result.get('row_count')
                })
            elif status == 'ready':
                skipped_ready += 1
                skipped += 1
                details.append({
                    "etl_date": str(etl_date),
                    "status": "already_ready",
                    "row_count": result.get('row_count')
                })
            elif status == 'skipped':
                skipped += 1
                if result.get('skip_reason') == 'version_not_ready':
                    skipped_not_ready += 1
                else:
                    skipped_ready += 1
                details.append({
                    "etl_date": str(etl_date),
                    "status": "skipped",
                    "reason": result.get('skip_reason')
                })
            else:
                failed += 1
                details.append({
                    "etl_date": str(etl_date),
                    "status": "failed",
                    "error": result.get('error', 'No result returned')
                })

        return {
            'synced': synced,
            'skipped': skipped,
            'skipped_ready': skipped_ready,
            'skipped_not_ready': skipped_not_ready,
            'failed': failed,
            'details': details
        }

    def _sync_single_date(
        self,
        etl_date: date,
        wide_table_name: str,
        version_info: Dict
    ) -> Dict:
        """同步单个日期

        Returns:
            同步结果字典，失败时返回 {"status": "failed", ...}
        """
        try:
            return self.sync_wide_table(
                target_version_id=version_info['target_version_id'],
                wide_table_name=wide_table_name,
                version_hash=version_info['version_hash'],
                indicator_metadata=version_info['indicator_metadata'],
                etl_date=etl_date,
                copy_candidates=version_info.get('copy_candidates'),
            )
        except Exception as e:
            logger.error(f"同步日期 {etl_date} 失败: {e}", exc_info=True)
            return {"status": "failed", "error": str(e)}

    def _log_sync_summary(self, wide_table_name: str, result: Dict) -> None:
        """记录同步汇总日志"""
        summary_parts = [
            f"总计{result['total_dates']}天",
            f"成功{result['synced']}"
        ]

        if result['skipped'] > 0:
            skip_parts = []
            if result['skipped_ready'] > 0:
                skip_parts.append(f"已存在{result['skipped_ready']}")
            if result['skipped_not_ready'] > 0:
                skip_parts.append(f"指标不足{result['skipped_not_ready']}")
            summary_parts.append(f"跳过({','.join(skip_parts)}){result['skipped']}")

        if result['failed'] > 0:
            summary_parts.append(f"失败{result['failed']}")

        logger.info(f"{wide_table_name} 同步完成: " + ", ".join(summary_parts))

    def _try_promote_version(self, wide_table_name: str, result: Dict) -> None:
        """尝试提升版本"""
        try:
            with get_db_session() as db:
                version_manager = WideTableVersionManager(db)
                promoted_version = version_manager.check_and_promote_target(wide_table_name)

                if promoted_version:
                    result['version_promoted'] = True
                    result['new_current_version'] = promoted_version.version_hash[:8]
                    logger.info(
                        f"{wide_table_name} 版本已自动切换: "
                        f"{promoted_version.version_hash[:8]} 成为新的current版本"
                    )
        except Exception as e:
            logger.error(f"检查版本切换时出错: {e}", exc_info=True)
            result['version_promote_error'] = str(e)

    def _build_pivot_sql(
        self,
        wide_table_name: str,
        indicator_metadata: dict,
        etl_date: date
    ) -> str:
        """构建Spark SQL PIVOT查询

        Args:
            wide_table_name: 宽表名称
            indicator_metadata: 指标元数据
            etl_date: ETL日期

        Returns:
            Spark SQL语句
        """
        # 1. 提取指标编码列表
        indicator_codes = [
            meta['indicator_code']
            for meta in indicator_metadata.values()
        ]

        if not indicator_codes:
            raise ValueError("指标编码列表为空")

        # 2. 推断object_type
        object_type = WIDE_TABLE_TO_OBJECT_TYPE.get(wide_table_name)
        if not object_type:
            raise ValueError(f"未知的宽表名称: {wide_table_name}")

        # 3. 构建PIVOT IN子句和SELECT列
        in_clause = ", ".join([f"'{code}' AS {code}" for code in indicator_codes])
        etl_date_str = etl_date.strftime('%Y-%m-%d')

        inner_sql = f"""
SELECT *
FROM (
    SELECT
        target_id,
        indicator_id,
        indicator_value
    FROM {self.source_table}
    WHERE etl_date = '{etl_date_str}'
      AND object_type = '{object_type}'
      AND target_id is not null
) AS source_data
PIVOT (
    MAX(indicator_value)
    FOR indicator_id IN ({in_clause})
)
""".strip()
        sql = self._build_typed_pivot_outer_select(
            pivot_sql=inner_sql,
            indicator_metadata=indicator_metadata,
            etl_date=etl_date,
        )

        logger.debug(f"生成PIVOT SQL ({len(indicator_codes)}个指标):\n{sql}")
        return sql
