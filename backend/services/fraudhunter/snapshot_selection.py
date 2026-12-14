"""宽表快照列表去重与首选后端选择（Issue #22）

同一 ``(wide_table_name, version_hash, etl_date)`` 在 ``offline_store=both`` 或
存储互转（``keep_source=true``）后允许同时存在 PG 与 DuckDB 两条 ready 快照。
对外列表/日期下拉必须按业务键去重后再分页与计数，否则：

- ``total`` 与实际天数不符（双写翻倍）；
- 同一天出现两个标签相同的选项，选中哪条依赖数据库返回顺序；
- 版本晋升按行数统计会被双写放大（该口径在 version_manager 单独按日期计数）。

本模块只做纯选择，不访问数据库：调用方按稳定顺序（日期/生成时间/id 倒序）取出
快照后传入，返回 ``[(选中的快照, 可用存储后端列表)]``。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Iterable, List, Optional, Sequence, Tuple


def snapshot_backend(snapshot) -> str:
    """快照存储后端（缺省 postgresql，兼容未迁移存量行）。"""
    return getattr(snapshot, 'storage_backend', None) or 'postgresql'


def snapshot_key(snapshot) -> Tuple:
    """业务去重键：同一宽表 + 版本 + 日期视为同一条逻辑快照。

    实时快照 ``version_hash`` 为 None，按 (宽表, None, 日期) 去重（实时链路只有 PG 一条）。
    """
    return (
        getattr(snapshot, 'wide_table_name', None),
        getattr(snapshot, 'version_hash', None),
        getattr(snapshot, 'etl_date', None),
    )


def _sort_key(snapshot) -> Tuple:
    """稳定排序键：日期 > 生成时间 > 主键，全部倒序取最新。"""
    etl = getattr(snapshot, 'etl_date', None)
    generated = getattr(snapshot, 'generation_time', None)
    return (
        etl if isinstance(etl, date) else date.min,
        generated if isinstance(generated, datetime) else datetime.min,
        getattr(snapshot, 'id', 0) or 0,
    )


def dedupe_snapshots(
    snapshots: Iterable,
    preferred_backend: Optional[str] = None,
) -> List[Tuple[object, List[str]]]:
    """按业务键去重，优先返回 ``preferred_backend``，缺失时稳定回退最新一条。

    Args:
        snapshots: 快照对象（需含 wide_table_name/version_hash/etl_date/storage_backend）
        preferred_backend: 当前读后端（``read_backend`` 推导结果）

    Returns:
        ``[(snapshot, available_backends)]``，顺序与输入的去重后顺序一致；
        ``available_backends`` 为该业务键下 **ready** 的后端（排序后）。
    """
    ordered = sorted(
        (s for s in snapshots if s is not None),
        key=_sort_key,
        reverse=True,
    )

    groups: dict = {}
    group_order: List[Tuple] = []
    for snapshot in ordered:
        key = snapshot_key(snapshot)
        if key not in groups:
            groups[key] = []
            group_order.append(key)
        groups[key].append(snapshot)

    result: List[Tuple[object, List[str]]] = []
    for key in group_order:
        candidates = groups[key]
        preferred_pool = [
            s for s in candidates
            if preferred_backend and snapshot_backend(s) == preferred_backend
        ]
        selected = _pick(candidates, preferred_pool)
        # 可用存储只列 ready 的副本；失败/生成中的副本不对外宣称可用
        available = sorted({
            snapshot_backend(s) for s in candidates
            if getattr(s, 'status', None) == 'ready'
        })
        result.append((selected, available))
    return result


def _pick(candidates: Sequence, preferred_pool: Sequence) -> object:
    """同一业务键内选一条：首选 ready > 任一 ready > 首选 > 最新。

    列表接口可能按 status 过滤，也可能不过滤；不过滤时同键下若同时存在
    ready 与 failed/generating，对外应优先展示 ready，避免把可用日期隐藏掉。
    """
    def _ready(items):
        return [s for s in items if getattr(s, 'status', None) == 'ready']

    pool = (
        _ready(preferred_pool)
        or _ready(candidates)
        or list(preferred_pool)
        or list(candidates)
    )
    return pool[0]
