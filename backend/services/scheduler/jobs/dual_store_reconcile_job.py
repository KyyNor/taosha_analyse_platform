"""
双写对账定时任务（双存储方案阶段7）

offline_store=both 灰度期间，对同一 (宽表, 版本, 日期) 的 PG 与 duckdb 快照
做每日对账：行数 + 内容校验和（sum(hash(结构化列值))，顺序无关，见 store/checksum.py），
结果落日志（运维按 [双写对账] 关键字检索）。

切换纯 duckdb 前的验收：连续 ≥1 个完整同步周期（含版本变化）对账 0 失败。
"""

from datetime import date, datetime, timedelta

import pandas as pd

from models.db_base import get_db_session
from models.fraudhunter.wide_table import FraudHunterWideTableSnapshot
from utils.config import settings
from utils.logger import logger

# 对账回溯天数（覆盖一个完整同步周期）
RECONCILE_LOOKBACK_DAYS = 7


def _find_dual_pairs(db) -> list:
    """找出近期双后端均有 ready 快照的 (宽表, 版本, 日期) 组"""
    since = date.today() - timedelta(days=RECONCILE_LOOKBACK_DAYS)
    snapshots = db.query(FraudHunterWideTableSnapshot).filter(
        FraudHunterWideTableSnapshot.etl_date >= since,
        FraudHunterWideTableSnapshot.status == 'ready',
        FraudHunterWideTableSnapshot.version_hash.isnot(None),
    ).all()

    by_key: dict = {}
    for s in snapshots:
        by_key.setdefault(
            (s.wide_table_name, s.version_hash, s.etl_date), {}
        )[s.storage_backend] = s

    return [
        (key, backends['postgresql'], backends['duckdb'])
        for key, backends in by_key.items()
        if 'postgresql' in backends and 'duckdb' in backends
    ]


def _reconcile_pair(pg_snapshot, duck_snapshot) -> dict:
    """单组对账：PG 分区 vs Parquet 目录（行数 + 内容校验和）

    统一经 get_query_session 工厂取会话执行（Issue #2）：
    local 模式为进程内 DuckQuerySession，remote 模式为经 HTTP 网关的
    RemoteDuckSession——后端零 duckdb 依赖也能完成对账。
    """
    from services.fraudhunter.wide_table_service.store.query_router import get_query_session
    from services.fraudhunter.wide_table_service.store.checksum import build_checksum_sql
    from services.fraudhunter.wide_table_service.store.pg_partition import (
        resolve_physical_partition,
        pg_source_relation,
        ensure_version_dir_within_storage,
    )

    etl_date = pg_snapshot.etl_date
    date_str = etl_date.strftime('%Y-%m-%d')
    if not duck_snapshot.parquet_file_path:
        raise ValueError(f"duckdb 快照缺少 parquet_file_path: {duck_snapshot}")
    # duckdb 快照目录必须属于同一宽表且在 storage_path 边界内，避免对账误读
    storage_root = settings.fraudhunter_wide_table_duckdb_storage_path
    duck_version_dir = ensure_version_dir_within_storage(
        duck_snapshot.parquet_file_path, storage_root, pg_snapshot.wide_table_name,
    )
    parquet_glob = (
        f"{duck_version_dir}/etl_date={date_str}/*.parquet"
    )
    parquet_relation = f"read_parquet('{parquet_glob}', hive_partitioning=false)"

    # 与互转/同步同源：按快照实际版本定位当日规范物理分区，直读分区（不再对母表过滤）。
    # staging/delta/实时表由 resolve_physical_partition 拒绝，避免误对账。
    pg_partition = resolve_physical_partition(pg_snapshot, etl_date)
    pg_relation = pg_source_relation(
        pg_partition, etl_date, alias='pg_rt', direct_partition=True,
    )

    with get_query_session(attach_pg=True) as session:
        describe_df = session.execute_df(
            f"DESCRIBE SELECT * FROM {parquet_relation}"
        )
        columns = describe_df.iloc[:, 0].astype(str).tolist()
        # 共用 checksum 构造器：结构化 hash（NULL 参与、字段边界区分，PR#12 评论#3）
        parquet_df = session.execute_df(build_checksum_sql(parquet_relation, columns))
        pg_df = session.execute_df(build_checksum_sql(pg_relation, columns))
        parquet_count, parquet_hash = _checksum_row(parquet_df)
        pg_count, pg_hash = _checksum_row(pg_df)

    passed = (parquet_count == pg_count) and (parquet_hash == pg_hash)
    return {
        "passed": passed,
        "pg_rows": pg_count,
        "duck_rows": parquet_count,
        "pg_hash": pg_hash,
        "duck_hash": parquet_hash,
    }


def _checksum_row(df) -> tuple:
    """从 count+checksum 单行结果 DataFrame 提取数值（空表 sum 为 NULL → None）"""
    if df is None or df.empty:
        return (0, None)
    count = int(df.iloc[0, 0])
    checksum = df.iloc[0, 1]
    if checksum is not None and not pd.isna(checksum):
        checksum = int(checksum)
    else:
        checksum = None
    return (count, checksum)


async def dual_store_reconcile_job():
    """双写对账任务（both 模式灰度验收）"""
    try:
        # 仅 both 灰度双写期运行（Issue #10）：非双写模式 no-op，任务本体兜底，
        # 调度侧（main.py）也按 offline_store 条件注册
        offline_store = getattr(
            settings, 'fraudhunter_wide_table_offline_store', 'postgresql',
        )
        if offline_store != 'both':
            logger.debug(
                f"offline_store={offline_store}，双写对账任务 no-op（非both灰度双写模式）"
            )
            return

        with get_db_session() as db:
            pairs = _find_dual_pairs(db)

        if not pairs:
            logger.debug("[双写对账] 近期无双后端快照对（非both模式或灰度未覆盖），跳过")
            return

        passed = failed = 0
        for (wide_table_name, version_hash, etl_date), pg_snap, duck_snap in pairs:
            key = f"{wide_table_name} v={version_hash[:8]} d={etl_date}"
            try:
                result = _reconcile_pair(pg_snap, duck_snap)
                if result["passed"]:
                    passed += 1
                    logger.info(
                        f"[双写对账] PASS {key}: rows={result['duck_rows']} "
                        f"checksum={result['duck_hash']}"
                    )
                else:
                    failed += 1
                    logger.error(
                        f"[双写对账] FAIL {key}: "
                        f"pg_rows={result['pg_rows']} duck_rows={result['duck_rows']} "
                        f"pg_hash={result['pg_hash']} duck_hash={result['duck_hash']}"
                    )
            except Exception as e:
                failed += 1
                logger.error(f"[双写对账] ERROR {key}: {e}", exc_info=True)

        verdict = "对账通过" if failed == 0 else f"存在{failed}组不一致，禁止切换duckdb"
        logger.info(
            f"[双写对账] 汇总: 共{len(pairs)}组, 通过{passed}, 失败{failed} → {verdict}"
        )

    except Exception as e:
        logger.error(f"[双写对账] 任务失败: {e}", exc_info=True)


def main():
    import asyncio

    logger.info(f"[{datetime.now()}] 双写对账任务开始")
    asyncio.run(dual_store_reconcile_job())
    logger.info(f"[{datetime.now()}] 双写对账任务结束")


if __name__ == '__main__':
    main()
