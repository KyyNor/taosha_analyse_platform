"""
DuckDB Parquet 离线宽表存储实现（双存储方案阶段3）

同步链路（docs/fraudhunter_offline_dual_store_plan.md §2.1）：

    Spark/Hive 明细长表
      → PIVOT → executor JDBC 写 PG staging 表（UNLOGGED，仅传输管道）
      → DuckDB ATTACH PG + COPY 拉成 Parquet（列式直转，单条SQL）
      → 三方对账（Spark行数 vs staging行数 vs parquet行数+checksum）
      → 原子 rename 落盘
      → DROP staging

与 PG 正式离线表的严格边界（§2.2）：
- UNLOGGED 只用于本类的 _staging_ 前缀中转表；
- 正式离线表、实时表、PG 模式 _delta_/_incr_ 辅助表一律 LOGGED，不经本类。

目录规范（§2.3）：
    {storage_path}/{wide_table_name}_{version_hash[:8]}/etl_date=YYYY-MM-DD/part-*.parquet
"""

import os
import shutil
from datetime import date
from pathlib import Path
from typing import List, Tuple

from utils.analyze_db_utils import AnalyzeDBPartitionManager
from utils.config import settings
from utils.logger import logger
from .base import WideTableStore
from .pg_partition import pg_source_relation, pg_source_select
from .pg_store import PgWideTableStore

# Parquet 内单文件命名（多文件原生扫描，不做单文件合并）
PARQUET_FILE_PATTERN = "part-*.parquet"


class ReconcileError(RuntimeError):
    """对账失败（行数/列集/内容校验和不一致）

    remote 写路径区分失败语义（Issue #6）：本类异常保留 tmp/staging 现场
    便于人工复核（路径已落日志），由 Parquet 清理任务的 TTL 兜底删除；
    SQL/COPY 执行失败等其他异常才立即清理不完整的 tmp。
    """


class TargetUniverseChangedError(RuntimeError):
    """增量列改写的前置不变量被破坏：delta 中出现旧版本 Parquet 不存在的 target_id

    DuckDB 增量以旧版本 Parquet 为 LEFT JOIN 左表，隐含前提是同一 etl_date
    下不同指标版本之间 target_id universe 不变（Issue #7）。旧快照生成后源数据
    补入新对象时该前提失效，继续合并会静默丢行——抛本异常，由调用方回退全量路径。
    """


class DuckdbParquetStore(WideTableStore):
    """DuckDB Parquet 离线宽表存储（staging 中转全量 + 本地增量列改写）"""

    name = 'duckdb'
    supports_delta_insert_select = True

    def __init__(self) -> None:
        self._storage_path = Path(settings.fraudhunter_wide_table_duckdb_storage_path)
        self._compression = settings.fraudhunter_wide_table_duckdb_compression
        # 复用已验证的 PySpark/JDBC → PG 执行器（写 staging）
        self._pg_writer = PgWideTableStore()
        # delegate 模式：淘沙接口返回的实际版本目录 {(table_name, etl_date): version_dir}
        # 快照引用以服务端路径为准，不用 DS 侧 storage_path 拼接（防两侧配置不一致）
        self._delegate_version_dirs: dict = {}

    # ------------------------------------------------------------------
    # 计算模式 (docs/duckdb_remote_compute_plan.md):
    # local=进程内 import duckdb（现状）；remote=经 HTTP 网关在 duckdb 容器执行
    # （后端机器 glibc < 2.27 装不了 duckdb 时用 remote）；
    # delegate=DS 侧专用，Parquet 相关操作经淘沙后端内部接口完成（二期阶段 10），
    # 本进程只跑 Spark → PG 与 MySQL 元数据，不访问本地文件系统、不加载 duckdb
    # ------------------------------------------------------------------
    @staticmethod
    def _duck_compute_mode() -> str:
        return getattr(settings, 'fraudhunter_duck_compute_mode', 'local')

    @classmethod
    def _pg_alias(cls) -> str:
        """写路径 SQL 中 PG 的 ATTACH 别名：remote 模式为容器常驻的 pg_rt（只读）"""
        return 'pg_rt' if cls._duck_compute_mode() == 'remote' else 'pg_src'

    @staticmethod
    def _remote():
        from services.fraudhunter.wide_table_service.store import remote_session
        return remote_session

    @staticmethod
    def _delegate():
        from services.fraudhunter.wide_table_service.store import delegate_client
        return delegate_client

    def _is_delegate(self) -> bool:
        return self._duck_compute_mode() == 'delegate'

    # ------------------------------------------------------------------
    # 路径与表名规范
    # ------------------------------------------------------------------

    def version_dir(self, table_name: str) -> Path:
        """版本目录: {storage_path}/{wide_table_name}_{version_hash[:8]}"""
        return self._storage_path / table_name

    @property
    def storage_path(self) -> Path:
        """Parquet 根目录（调用方做路径边界校验用）"""
        return self._storage_path

    def date_dir(self, table_name: str, etl_date: date) -> Path:
        """日期目录: {version_dir}/etl_date=YYYY-MM-DD"""
        return self.version_dir(table_name) / f"etl_date={etl_date.strftime('%Y-%m-%d')}"

    @staticmethod
    def staging_table_name(table_name: str, etl_date: date) -> str:
        """staging 中转表名: _staging_{wide_table}_{vh8}_{yyyymmdd}"""
        return f"_staging_{table_name}_{etl_date.strftime('%Y%m%d')}"

    # ------------------------------------------------------------------
    # WideTableStore 接口
    # ------------------------------------------------------------------

    def ensure_table(
        self,
        table_name: str,
        indicator_metadata: dict,
        etl_date: date,
    ) -> None:
        """准备落盘目录与 UNLOGGED staging 中转表（幂等：重建 staging）

        delegate 模式不建本地目录（落盘目录在淘沙机器，由服务端创建）。
        """
        if not self._is_delegate():
            self._storage_path.mkdir(parents=True, exist_ok=True)

        staging = self.staging_table_name(table_name, etl_date)
        AnalyzeDBPartitionManager.drop_table(staging)
        AnalyzeDBPartitionManager.create_heap_table(staging, indicator_metadata, unlogged=True)
        logger.info(f"已创建UNLOGGED staging中转表: {staging}")

    def create_heap_table(self, table_name: str, indicator_metadata: dict, **kwargs) -> None:
        """staging 辅助表一律 UNLOGGED（仅传输管道用途）"""
        AnalyzeDBPartitionManager.create_heap_table(table_name, indicator_metadata, unlogged=True)

    def drop_table(self, table_name: str) -> None:
        AnalyzeDBPartitionManager.drop_table(table_name)

    def write_pivot(
        self,
        sql: str,
        table_name: str,
        etl_date: date,
        refresh_sql: str | None = None,
    ) -> Tuple[int, int]:
        """全量写入：staging 中转 → DuckDB 拉 Parquet → 对账 → 原子落盘

        Returns:
            (row_count, column_count)
        """
        staging = self.staging_table_name(table_name, etl_date)
        final_dir = self.date_dir(table_name, etl_date)

        # 1. executor 并行 JDBC 写 staging（数据不过应用服务器）
        spark_rows, column_count = self._pg_writer.write_pivot(
            sql, staging, etl_date, refresh_sql=refresh_sql
        )
        logger.info(
            f"[duckdb] staging写入完成: {staging}, {spark_rows}行, 开始DuckDB列式拉取"
        )

        # 2-4. COPY staging → Parquet + 三方对账 + 原子落盘
        if self._is_delegate():
            # delegate: 委托淘沙后端完成（服务端按其 local/remote 模式执行同一实现）
            res = self._delegate().pull(
                source_pg_table=staging, source_kind='staging',
                version_dir_name=table_name, etl_date=etl_date, expected_rows=spark_rows,
            )
            self._delegate_version_dirs[(table_name, etl_date)] = res['version_dir']
            final_dir = res['final_dir']
        else:
            self.land_staging_to_parquet(staging, final_dir, spark_rows)
        AnalyzeDBPartitionManager.drop_table(staging)
        logger.info(f"[duckdb] Parquet落盘完成: {final_dir}")

        return (spark_rows, column_count)

    def write_from_pg_table(
        self,
        pg_table: str,
        table_name: str,
        etl_date: date,
        expected_rows: int | None = None,
        direct_partition: bool = False,
    ) -> Tuple[int, int]:
        """both 模式复用 PG 数据：PG 表 → 本版本 Parquet 目录（不跑 Spark）

        默认对母表按 etl_date 过滤；``direct_partition=True`` 时直读当日物理分区。
        对账即 PG 与 Parquet 的行数 + 内容校验和比对（相当于每次同步内置一次双写对账）；
        expected_rows 给定时额外断言 PG 行数 == 期望行数（PG 快照记录的行数）。
        """
        if direct_partition:
            # both 直读：源分区必须与目标版本同宽表（允许旧版本复用），拒绝跨表误读
            from .pg_partition import (
                ensure_partition_for_wide_table,
                split_version_table_name,
            )

            target_wide, _target_vh = split_version_table_name(table_name)
            ensure_partition_for_wide_table(pg_table, target_wide, etl_date)
        if self._is_delegate():
            res = self._delegate().pull(
                source_pg_table=pg_table, source_kind='partition',
                version_dir_name=table_name, etl_date=etl_date, expected_rows=expected_rows,
            )
            self._delegate_version_dirs[(table_name, etl_date)] = res['version_dir']
            return int(res['rows']), int(res['column_count'] or 0)

        rows, column_count, _size = self.pull_pg_partition_to_parquet(
            pg_table, etl_date, self.date_dir(table_name, etl_date),
            expected_rows=expected_rows, direct_partition=direct_partition,
        )
        return int(rows), int(column_count)

    def land_staging_to_parquet(self, staging: str, final_dir: Path,
                                spark_rows: int | None) -> int:
        """staging 表 → Parquet：COPY + 三方对账 + 原子落盘（local/remote），返回文件总字节数

        淘沙内部接口 /parquet/pull（source_kind=staging）同样调用本方法。
        """
        # remote: 计算与落盘在 duckdb 容器内（网关分段写协议）；local: 进程内（现状）
        if self._duck_compute_mode() == 'remote':
            land = self._write_pivot_remote(staging, final_dir, spark_rows)
            return int((land or {}).get('size_bytes', 0))

        tmp_dir = self._prepare_tmp_dir(final_dir)
        conn = self._attach_pg()
        try:
            copy_sql = self._build_copy_sql(staging, tmp_dir)
            logger.debug(f"[duckdb] COPY SQL: {copy_sql}")
            conn.execute(copy_sql)

            # 3. 三方对账：Spark行数 vs staging行数 vs parquet行数 + 内容checksum
            # 失败抛异常，保留 tmp 目录与 staging 便于排障（staging 由 TTL 兜底清理）
            self._reconcile(conn, staging, tmp_dir, spark_rows)
        finally:
            try:
                conn.execute("DETACH pg_src")
            except Exception:
                pass
            conn.close()

        # 4. 原子落盘（remote 模式由网关完成）
        self._atomic_landing(tmp_dir, final_dir)
        return sum(f.stat().st_size for f in final_dir.glob(PARQUET_FILE_PATTERN))

    def write_pivot_to_pg(
        self,
        sql: str,
        table_name: str,
        etl_date: date,
        refresh_sql: str | None = None,
    ) -> Tuple[int, int]:
        """增量路径：PIVOT 结果直接写 PG delta 辅助表（不经 Parquet 中转）"""
        return self._pg_writer.write_pivot(sql, table_name, etl_date, refresh_sql=refresh_sql)

    def merge_delta_insert_select(
        self,
        dest_table: str,
        base_table: str,
        delta_table: str | None,
        target_metadata: dict,
        static_cols: list,
        inc_cols: list,
        etl_date: str,
    ) -> int:
        """增量列改写：旧版本 Parquet 的 static 列 + staging delta 新列 → 新版本目录

        与 PG 的 insert_select_from_base_delta 语义对齐（LEFT JOIN 保留全部对象行，
        无 delta 匹配的新列取 NULL）；removed 列不 SELECT 即消失。

        前置不变量（Issue #7）：同一 etl_date 下旧版本 Parquet 与本次 delta 的
        target_id universe 必须一致（旧 ⊇ 新）。旧快照生成后源数据补入新对象时，
        LEFT JOIN 会静默丢弃新对象——执行前先反连接计数校验，不满足抛
        TargetUniverseChangedError，由调用方回退全量路径。

        Args:
            dest_table: 新版本目录名（{wide_table}_{vh8}）
            base_table: 旧版本 Parquet 目录绝对路径
            delta_table: PG staging delta 表名（None 表示仅删除列变化，纯列裁剪）
            etl_date: 'YYYY-MM-DD'

        Returns:
            新版本行数（= 旧版本行数，对账保证）
        """
        etl = date.fromisoformat(etl_date)
        if self._is_delegate():
            # delegate: 旧版本目录以名称传递，服务端按其 storage_path 定位（不传路径）
            try:
                res = self._delegate().merge(
                    base_version_dir_name=Path(base_table).name,
                    dest_version_dir_name=dest_table, etl_date=etl,
                    delta_table=delta_table, static_cols=static_cols, inc_cols=inc_cols,
                )
            except self._delegate().DelegateError as e:
                if e.error_code == 'TARGET_UNIVERSE_CHANGED':
                    raise TargetUniverseChangedError(e.message) from e
                if e.error_code == 'RECONCILE_FAILED':
                    raise ReconcileError(e.message) from e
                raise
            self._delegate_version_dirs[(dest_table, etl)] = res['version_dir']
            logger.info(
                f"[duckdb-delegate] 增量落盘完成: {res['final_dir']}, {res['rows']}行, "
                f"static={len(static_cols)}, inc={len(inc_cols)}"
            )
            return int(res['rows'])

        new_dir = self.date_dir(dest_table, etl)
        old_glob = (
            (Path(base_table) / f"etl_date={etl_date}" / PARQUET_FILE_PATTERN).as_posix()
        )
        if not Path(base_table).is_dir():
            raise RuntimeError(f"[duckdb] 增量基准目录不存在: {base_table}")

        old_relation = f"read_parquet('{old_glob}', hive_partitioning=false)"
        tmp_dir = self._prepare_tmp_dir(new_dir)
        copy_sql = self._build_merge_copy_sql(
            old_relation, delta_table, inc_cols, static_cols, tmp_dir,
            alias=self._pg_alias(),
        )

        if self._duck_compute_mode() == 'remote':
            new_rows = self._merge_delta_remote(
                copy_sql, old_relation, delta_table, tmp_dir, new_dir,
            )
        else:
            conn = self._attach_pg()
            try:
                self._check_target_universe_local(
                    conn, old_relation, delta_table, tmp_dir,
                )
                logger.debug(f"[duckdb] 增量COPY SQL: {copy_sql}")
                conn.execute(copy_sql)

                # 对账：行数守恒（LEFT JOIN 不丢行；重复target_id会被对账暴露）
                new_relation = self._parquet_relation(tmp_dir)
                old_rows = conn.execute(f"SELECT count(*) FROM {old_relation}").fetchone()[0]
                new_rows = conn.execute(f"SELECT count(*) FROM {new_relation}").fetchone()[0]
                if new_rows != old_rows:
                    raise ReconcileError(
                        f"[duckdb] 增量对账失败: 新版本行数({new_rows}) != 旧版本行数({old_rows})"
                    )
            finally:
                try:
                    conn.execute("DETACH pg_src")
                except Exception:
                    pass
                conn.close()

            self._atomic_landing(tmp_dir, new_dir)
        logger.info(
            f"[duckdb] 增量落盘完成: {new_dir}, {new_rows}行, "
            f"static={len(static_cols)}, inc={len(inc_cols)}"
        )
        return int(new_rows)

    def snapshot_ref(self, table_name: str, etl_date: date) -> str:
        """快照引用为版本 Parquet 目录绝对路径（delegate 模式取服务端返回的路径）"""
        delegated = self._delegate_version_dirs.get((table_name, etl_date))
        if delegated:
            return delegated
        return str(self.version_dir(table_name).resolve())

    def probe_parquet(self, version_dir: str, etl_date: date) -> dict:
        """探测版本目录下某日期的 Parquet 数据：{exists, rows, error, version_dir}

        - exists=False：日期目录无 parquet 文件；
        - error 非空：文件存在但计数失败（调用方按不可复用处理并告警）；
        - delegate 模式经淘沙接口探测（服务端按其 storage_path 定位同名目录，
          返回路径与快照记录不一致时视为不可复用）。
        淘沙内部接口 /parquet/probe 同样调用本方法（local/remote）。
        """
        if self._is_delegate():
            res = self._delegate().probe(Path(version_dir).name, etl_date)
            if res.get('version_dir') != str(version_dir):
                return {
                    'exists': False, 'rows': 0, 'version_dir': res.get('version_dir'),
                    'error': f"服务端版本目录({res.get('version_dir')})与快照记录({version_dir})不一致",
                }
            return res

        date_dir = Path(version_dir) / f"etl_date={etl_date.strftime('%Y-%m-%d')}"
        result = {'exists': False, 'rows': 0, 'error': None, 'version_dir': str(version_dir)}
        # 版本目录必须直接位于 storage_path 下（跨环境挂载仍保持同一 config 路径）
        storage_root = self._storage_path.resolve()
        resolved_version_dir = Path(version_dir).resolve()
        if resolved_version_dir.parent != storage_root:
            result['error'] = (
                f"版本目录越界: {version_dir}（storage_path={storage_root}）"
            )
            return result
        if not any(date_dir.glob("*.parquet")):
            return result
        result['exists'] = True
        # 行数校验（parquet元数据计数，代价低）
        # 经会话工厂执行：local=进程内 duckdb（现状），remote=duckdb 容器网关
        try:
            from services.fraudhunter.wide_table_service.store import query_router

            with query_router.get_query_session(attach_pg=False) as duck_session:
                count_df = duck_session.execute_df(
                    f"SELECT count(*) AS cnt FROM read_parquet('{(date_dir / '*.parquet').as_posix()}', "
                    f"hive_partitioning=false)"
                )
                result['rows'] = int(count_df.iloc[0]['cnt'])
        except Exception as e:
            result['error'] = str(e)
        return result

    # ------------------------------------------------------------------
    # DuckDB 连接与 SQL 构建（独立方法便于单测）
    # ------------------------------------------------------------------

    def _attach_pg(self):
        """建立 DuckDB 连接并 ATTACH PG（READ_ONLY）"""
        import duckdb

        pg = settings.fraudhunter_analyze_db['postgresql']
        conn_string = (
            f"dbname={pg['database']} host={pg['host']} port={pg['port']} "
            f"user={pg['user']} password={pg['password']}"
        )
        escaped = conn_string.replace("\\", "\\\\").replace("'", "\\'")

        conn = duckdb.connect()
        try:
            conn.execute("LOAD postgres;")
            conn.execute(f"ATTACH '{escaped}' AS pg_src (TYPE POSTGRES, READ_ONLY);")
        except Exception:
            conn.close()
            raise
        return conn

    def _build_copy_sql(self, staging_table: str, tmp_dir: Path, alias: str = 'pg_src') -> str:
        """COPY staging → Parquet（排除 created_at 审计列）"""
        target = (tmp_dir / "part-00000.parquet").as_posix()
        return (
            f"COPY (SELECT * EXCLUDE (created_at) FROM {alias}.public.{staging_table}) "
            f"TO '{target}' (FORMAT PARQUET, COMPRESSION {self._compression})"
        )

    def _build_merge_copy_sql(
        self, old_relation: str, delta_table: str | None, inc_cols: list,
        static_cols: list, tmp_dir: Path, alias: str = 'pg_src',
    ) -> str:
        """增量列改写 COPY：旧 Parquet static 列 + delta 新列 → 新版本目录（local/remote 共用）"""
        select_cols = (
            ["s.target_id"]
            + [f"s.{c}" for c in static_cols]
            + [f"d.{c}" for c in inc_cols]
            + ["s.etl_date"]
        )
        join_clause = (
            f"LEFT JOIN {alias}.public.{delta_table} d "
            f"ON s.target_id = d.target_id AND s.etl_date = d.etl_date"
            if delta_table else ""
        )
        return (
            f"COPY (SELECT {', '.join(select_cols)} "
            f"FROM {old_relation} s {join_clause}) "
            f"TO '{(tmp_dir / 'part-00000.parquet').as_posix()}' "
            f"(FORMAT PARQUET, COMPRESSION {self._compression})"
        )

    @staticmethod
    def _build_universe_check_sql(old_relation: str, delta_table: str | None,
                                  alias: str = 'pg_src') -> str | None:
        """增量前置不变量校验 SQL（Issue #7）：delta 中旧版本不存在的 target_id 计数

        LEFT JOIN 以旧 Parquet 为左表，新出现的 target_id 会被静默丢弃；
        计数 > 0 即不变量破坏。纯列裁剪（delta_table=None）无新增对象风险，返回 None。
        """
        if not delta_table:
            return None
        return (
            f"SELECT count(*) FROM {alias}.public.{delta_table} d "
            f"WHERE NOT EXISTS ("
            f"SELECT 1 FROM {old_relation} s "
            f"WHERE s.target_id = d.target_id AND s.etl_date = d.etl_date)"
        )

    @classmethod
    def _assert_universe(cls, new_targets: int, old_relation: str) -> None:
        if new_targets:
            raise TargetUniverseChangedError(
                f"[duckdb] 增量前置校验失败: delta 含 {new_targets} 个旧版本 Parquet "
                f"不存在的 target_id（{old_relation}），继续合并会静默丢行，"
                f"请回退全量路径"
            )

    def _check_target_universe_local(self, conn, old_relation: str,
                                     delta_table: str | None, tmp_dir: Path) -> None:
        """local 模式增量前置校验（在 COPY 前的同一连接上执行）"""
        check_sql = self._build_universe_check_sql(old_relation, delta_table)
        if not check_sql:
            return
        logger.debug(f"[duckdb] 增量target_id universe校验 SQL: {check_sql}")
        self._assert_universe(
            int(conn.execute(check_sql).fetchone()[0]), old_relation,
        )

    def _check_target_universe_remote(self, old_relation: str, delta_table: str | None) -> None:
        """remote 模式增量前置校验（只读查询，经网关在容器内执行）"""
        check_sql = self._build_universe_check_sql(
            old_relation, delta_table, alias=self._pg_alias(),
        )
        if not check_sql:
            return
        rs = self._remote()
        # prepare=False/land=False: 网关仅租连接执行只读 SQL，不触碰任何目录
        res = rs.remote_write_sqls(
            [check_sql], '/tmp/.taosha-universe-check',
            prepare=False, land=False,
        )
        self._assert_universe(int(res['results'][0]['rows'][0][0]), old_relation)

    @staticmethod
    def _build_checksum_sql(relation: str, columns: List[str]) -> str:
        """构建行数 + 顺序无关内容校验和 SQL（共用构造器，见 store/checksum.py）

        结构化变参 hash（PR#12 评论#3）：NULL 参与哈希、字段边界天然区分，
        消除 concat_ws 拼接的假阳性（NULL 被跳过 / 值含分隔符跨界碰撞）。
        """
        from services.fraudhunter.wide_table_service.store.checksum import (
            build_checksum_sql,
        )
        return build_checksum_sql(relation, columns)

    def _reconcile(self, conn, staging_table: str, tmp_dir: Path, spark_rows: int) -> None:
        """三方对账：不一致即抛异常（不落盘、不DROP staging）"""
        self._reconcile_relations(
            conn,
            staging_relation=f"pg_src.public.{staging_table}",
            parquet_relation=self._parquet_relation(tmp_dir),
            spark_rows=spark_rows,
        )

    def _reconcile_relations(self, conn, staging_relation: str, parquet_relation: str,
                             spark_rows: int | None):
        """对账并返回 (源行数, parquet行数, parquet列名)。

        行数直接复用 checksum SQL 的 ``count(*)``，不再额外执行一次 count 扫描
        （Issue #22 关联整理：直读物理分区时保留行数 + 内容校验，去掉重复扫描）。
        """
        parquet_cols = [
            row[0] for row in conn.execute(
                f"DESCRIBE SELECT * FROM {parquet_relation}"
            ).fetchall()
        ]
        staging_cols = [
            row[0] for row in conn.execute(
                f"DESCRIBE SELECT * FROM {staging_relation}"
            ).fetchall()
        ]
        parquet_n, parquet_hash = conn.execute(
            self._build_checksum_sql(parquet_relation, parquet_cols)
        ).fetchone()
        staging_n, staging_hash = conn.execute(
            self._build_checksum_sql(staging_relation, parquet_cols)
        ).fetchone()
        self._assert_reconcile(
            parquet_cols, staging_cols, parquet_n, parquet_hash,
            staging_n, staging_hash, spark_rows,
        )
        return int(staging_n), int(parquet_n), parquet_cols

    @staticmethod
    def _assert_reconcile(parquet_cols, staging_cols, parquet_n, parquet_hash,
                          staging_n, staging_hash, spark_rows) -> None:
        """对账断言（local/remote 共用）：列集合 + 行数 + 内容checksum"""
        # 列集合一致（staging 允许多出 created_at 审计列）
        extra = [c for c in parquet_cols if c not in staging_cols]
        if extra:
            raise ReconcileError(
                f"[duckdb] 对账失败: parquet多出staging不存在的列: {extra}"
            )

        # spark_rows 仅同步链路有（互转场景为 None，跳过该侧核对）
        if spark_rows is not None and spark_rows != staging_n:
            raise ReconcileError(
                f"[duckdb] 对账失败: Spark行数({spark_rows}) != staging行数({staging_n})"
            )
        if staging_n != parquet_n:
            raise ReconcileError(
                f"[duckdb] 对账失败: staging行数({staging_n}) != parquet行数({parquet_n})"
            )
        if staging_hash != parquet_hash:
            raise ReconcileError(
                f"[duckdb] 对账失败: 内容校验和不一致 "
                f"(staging={staging_hash}, parquet={parquet_hash})"
            )
        logger.info(
            f"[duckdb] 三方对账通过: 行数={parquet_n}, checksum={parquet_hash}"
        )

    # ------------------------------------------------------------------
    # remote 模式写路径：SQL 构建复用上面的 builder（pg 别名 pg_rt），
    # 执行经网关分段写协议，对账断言与 local 完全共用
    # ------------------------------------------------------------------
    def _remote_reconcile(self, staging_relation: str, parquet_relation: str,
                          tmp_dir: Path, spark_rows: int | None):
        """DESCRIBE → checksum → 断言（对账 SQL 分两段经网关执行）

        返回 (源行数, parquet行数, parquet列名)；行数复用 checksum 的 count(*)。
        """
        rs = self._remote()
        res = rs.remote_write_sqls(
            [
                f"DESCRIBE SELECT * FROM {parquet_relation}",
                f"DESCRIBE SELECT * FROM {staging_relation}",
            ],
            tmp_dir.as_posix(), prepare=False, land=False,
        )
        parquet_cols = [r[0] for r in res['results'][0]['rows']]
        staging_cols = [r[0] for r in res['results'][1]['rows']]
        res2 = rs.remote_write_sqls(
            [
                self._build_checksum_sql(parquet_relation, parquet_cols),
                self._build_checksum_sql(staging_relation, parquet_cols),
            ],
            tmp_dir.as_posix(), prepare=False, land=False,
        )
        parquet_n, parquet_hash = res2['results'][0]['rows'][0]
        staging_n, staging_hash = res2['results'][1]['rows'][0]
        self._assert_reconcile(
            parquet_cols, staging_cols, parquet_n, parquet_hash,
            staging_n, staging_hash, spark_rows,
        )
        return int(staging_n), int(parquet_n), parquet_cols

    def _remote_failure_dispatch(self, tmp_dir: Path, exc: Exception) -> None:
        """remote 写路径失败语义（Issue #6）：

        - 对账失败（ReconcileError / TargetUniverseChangedError）：保留 tmp 现场
          供人工复核，路径已落日志，由 Parquet 清理任务 TTL 兜底删除；
        - SQL/COPY 执行失败等其他异常：立即清理不完整的 tmp。
        """
        if isinstance(exc, (ReconcileError, TargetUniverseChangedError)):
            logger.error(
                f"[duckdb-remote] 对账失败，保留 tmp 现场待排障（TTL兜底清理）: "
                f"tmp={tmp_dir}"
            )
            return
        self._remote().remote_write_cleanup(tmp_dir.as_posix())

    def _write_pivot_remote(self, staging: str, final_dir: Path, spark_rows: int) -> None:
        """全量落盘 remote：COPY + 三方对账 + 原子落盘（网关分段写协议）"""
        rs = self._remote()
        alias = self._pg_alias()
        tmp_dir = final_dir.with_name(final_dir.name + '.tmp')  # 与 _prepare_tmp_dir 同名约定
        try:
            copy_sql = self._build_copy_sql(staging, tmp_dir, alias=alias)
            logger.debug(f"[duckdb-remote] COPY SQL: {copy_sql}")
            rs.remote_write_sqls([copy_sql], tmp_dir.as_posix(), land=False)
            self._remote_reconcile(
                f"{alias}.public.{staging}", self._parquet_relation(tmp_dir),
                tmp_dir, spark_rows,
            )
            return rs.remote_write_land(tmp_dir.as_posix(), final_dir.as_posix())
        except Exception as e:
            self._remote_failure_dispatch(tmp_dir, e)
            raise

    def _merge_delta_remote(self, copy_sql: str, old_relation: str, delta_table: str | None,
                            tmp_dir: Path, new_dir: Path) -> int:
        """增量列改写 remote：COPY + 行数守恒对账 + 原子落盘，返回新版本行数"""
        rs = self._remote()
        try:
            self._check_target_universe_remote(old_relation, delta_table)
            res = rs.remote_write_sqls(
                [copy_sql,
                 f"SELECT count(*) FROM {old_relation}",
                 f"SELECT count(*) FROM {self._parquet_relation(tmp_dir)}"],
                tmp_dir.as_posix(), land=False,
            )
            old_rows = int(res['results'][1]['rows'][0][0])
            new_rows = int(res['results'][2]['rows'][0][0])
            if new_rows != old_rows:
                raise ReconcileError(
                    f"[duckdb] 增量对账失败: 新版本行数({new_rows}) != 旧版本行数({old_rows})"
                )
            rs.remote_write_land(tmp_dir.as_posix(), new_dir.as_posix())
        except Exception as e:
            self._remote_failure_dispatch(tmp_dir, e)
            raise
        return int(new_rows)

    @staticmethod
    def _parquet_relation(tmp_dir: Path) -> str:
        glob = (tmp_dir / PARQUET_FILE_PATTERN).as_posix()
        return f"read_parquet('{glob}', hive_partitioning=false)"

    @staticmethod
    def _prepare_tmp_dir(final_dir: Path) -> Path:
        """准备 COPY 落盘的临时目录（DuckDB COPY 不会自动建父目录）

        统一入口：自动创建多层父目录；幂等——清掉上次失败残留的 tmp 目录后重建，
        避免旧 part 文件混入本次对账。所有 COPY TO 场景（全量/增量/互转）经此准备。
        """
        tmp_dir = final_dir.with_name(final_dir.name + ".tmp")
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        tmp_dir.mkdir(parents=True)
        return tmp_dir

    @staticmethod
    def _atomic_landing(tmp_dir: Path, final_dir: Path) -> None:
        """临时目录原子落盘：tmp → final（若 final 已存在先挪走再删）"""
        if not tmp_dir.exists():
            raise RuntimeError(f"[duckdb] 临时目录不存在，无法落盘: {tmp_dir}")

        final_dir.parent.mkdir(parents=True, exist_ok=True)
        trash = final_dir.with_name(final_dir.name + ".trash")
        if trash.exists():
            shutil.rmtree(trash)

        if final_dir.exists():
            os.rename(final_dir, trash)
        try:
            os.rename(tmp_dir, final_dir)
        except Exception:
            # 回滚保护：恢复旧目录
            if trash.exists() and not final_dir.exists():
                os.rename(trash, final_dir)
            raise
        if trash.exists():
            shutil.rmtree(trash)

    # ------------------------------------------------------------------
    # 互转原语（阶段5：PG离线表 ↔ Parquet 按日期互转，与同步路径同源）
    # ------------------------------------------------------------------

    def pull_pg_partition_to_parquet(
        self,
        pg_table: str,
        etl_date: date,
        dest_dir: Path,
        expected_rows: int | None = None,
        direct_partition: bool = False,
    ) -> Tuple[int, int, int]:
        """PG 正式宽表指定日期分区 → Parquet 目录（pg2duckdb 核心）

        与 staging 全量路径同源：COPY 列式直转 → 对账 → 原子落盘。

        Args:
            expected_rows: 期望行数（如 both 模式下 PG 刚写入的行数）；
                给定时对账额外断言 PG 分区行数 == 期望行数
            direct_partition: True 时 pg_table 必须是当日规范物理分区，直接全表 COPY
                （both 直读路径），不再带 etl_date 过滤

        Returns:
            (row_count, column_count, file_size_bytes)
        """
        alias = self._pg_alias()
        source_relation = pg_source_relation(
            pg_table, etl_date, alias=alias, direct_partition=direct_partition,
        )

        if self._duck_compute_mode() == 'remote':
            return self._pull_pg_partition_remote(
                pg_table, etl_date, dest_dir, alias, source_relation,
                expected_rows, direct_partition=direct_partition,
            )

        tmp_dir = self._prepare_tmp_dir(dest_dir)

        conn = self._attach_pg()
        try:
            conn.execute(self._build_partition_copy_sql(
                pg_table, etl_date, tmp_dir, alias=alias,
                direct_partition=direct_partition,
            ))

            # 对账：PG分区行数+内容 vs parquet行数+内容（同一DuckDB会话内完成）
            # 行数与列名直接复用 checksum/DESCRIBE 结果，避免重复扫描
            source_rows, _parquet_rows, parquet_cols = self._reconcile_relations(
                conn, source_relation, self._parquet_relation(tmp_dir),
                None if expected_rows is None else int(expected_rows),
            )
        finally:
            try:
                conn.execute(f"DETACH {alias}")
            except Exception:
                pass
            conn.close()

        self._atomic_landing(tmp_dir, dest_dir)
        size_bytes = sum(f.stat().st_size for f in dest_dir.glob(PARQUET_FILE_PATTERN))
        return (int(source_rows), len(parquet_cols), size_bytes)

    def _pull_pg_partition_remote(self, pg_table: str, etl_date: date, dest_dir: Path,
                                  alias: str, source_relation: str,
                                  expected_rows: int | None = None,
                                  direct_partition: bool = False) -> Tuple[int, int, int]:
        """pg2duckdb 互转 remote：COPY + 双侧对账 + 原子落盘（容器内完成）

        Returns:
            (row_count, column_count, file_size_bytes)
        """
        rs = self._remote()
        tmp_dir = dest_dir.with_name(dest_dir.name + '.tmp')
        try:
            copy_sql = self._build_partition_copy_sql(
                pg_table, etl_date, tmp_dir, alias=alias,
                direct_partition=direct_partition,
            )
            # 仅 COPY：源行数复用随后 checksum 的 count(*)，去掉额外 count 扫描
            rs.remote_write_sqls([copy_sql], tmp_dir.as_posix(), land=False)
            source_rows, _parquet_rows, parquet_cols = self._remote_reconcile(
                source_relation, self._parquet_relation(tmp_dir), tmp_dir,
                None if expected_rows is None else int(expected_rows),
            )
            land = rs.remote_write_land(tmp_dir.as_posix(), dest_dir.as_posix())
        except Exception as e:
            self._remote_failure_dispatch(tmp_dir, e)
            raise
        return (int(source_rows), len(parquet_cols), int(land.get('size_bytes', 0)))

    def push_parquet_to_pg(
        self,
        version_dir: Path,
        etl_date: date,
        pg_table: str,
        indicator_metadata: dict,
    ) -> int:
        """Parquet 指定日期目录 → PG 正式宽表分区（duckdb2pg 应急回退通道）

        先经 PgStore.ensure_table 建表+分区，再经 DuckDB 读写 ATTACH 流式写入，
        写后对账（行数+checksum）。created_at 审计列不搬运（PG 默认值生成）。

        Returns:
            写入行数

        注意: 本通道需要读写 ATTACH PG, 暂不支持 remote 计算模式
        （网关侧 PG 为只读 pg_rt）; 应急使用时请在支持 duckdb 的机器以 local 模式执行。
        """
        if self._duck_compute_mode() == 'remote':
            raise RuntimeError(
                "[duckdb] push_parquet_to_pg 应急通道暂不支持 remote 计算模式"
                "（需要读写 ATTACH PG），请在支持 duckdb 的机器以 local 模式执行"
            )
        self._pg_writer.ensure_table(pg_table, indicator_metadata, etl_date)

        date_str = etl_date.strftime('%Y-%m-%d')
        parquet_relation = (
            f"read_parquet('{(version_dir / f'etl_date={date_str}' / PARQUET_FILE_PATTERN).as_posix()}', "
            f"hive_partitioning=false)"
        )

        import duckdb

        pg = settings.fraudhunter_analyze_db['postgresql']
        conn_string = (
            f"dbname={pg['database']} host={pg['host']} port={pg['port']} "
            f"user={pg['user']} password={pg['password']}"
        )
        escaped = conn_string.replace("\\", "\\\\").replace("'", "\\'")

        conn = duckdb.connect()
        try:
            conn.execute("LOAD postgres;")
            conn.execute(f"ATTACH '{escaped}' AS pg_rw (TYPE POSTGRES);")
            conn.execute(
                f"INSERT INTO pg_rw.public.{pg_table} "
                f"SELECT * FROM {parquet_relation}"
            )

            # 对账：写入后 PG 分区 vs parquet；行数直接复用 checksum 的 count(*)
            pg_relation = (
                f"(SELECT * EXCLUDE (created_at) FROM pg_rw.public.{pg_table} "
                f"WHERE etl_date = DATE '{date_str}')"
            )
            row_count, _parquet_rows, _cols = self._reconcile_relations(
                conn, pg_relation, parquet_relation, None,
            )
        finally:
            try:
                conn.execute("DETACH pg_rw")
            except Exception:
                pass
            conn.close()

        return int(row_count)

    def _build_partition_copy_sql(self, pg_table: str, etl_date: date, tmp_dir: Path,
                                  alias: str = 'pg_src',
                                  direct_partition: bool = False) -> str:
        """PG 正式表 COPY → Parquet

        - 默认按 etl_date 过滤（母表/非分区源，分区裁剪下推到PG）；
        - direct_partition=True 时直接读当日物理分区，不再带日期过滤。
        """
        target = (tmp_dir / "part-00000.parquet").as_posix()
        select_sql = pg_source_select(
            pg_table, etl_date, alias=alias, direct_partition=direct_partition,
        )
        return (
            f"COPY ({select_sql}) "
            f"TO '{target}' (FORMAT PARQUET, COMPRESSION {self._compression})"
        )
