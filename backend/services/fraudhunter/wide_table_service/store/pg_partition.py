"""PG 物理分区定位与安全校验（both 直读 / 互转 / 按日对账共用）

物理分区命名规范（与同步侧一致）::

    {wide_table_name}_{version_hash[:8]}_{YYYYMMDD}

边界约定：

- version_hash 在生产为 sha256 前 8 位；历史/外部传入可能更长，统一取前 8 位，
  保证与 ``sync_service`` 建表、``query_router.pg_partition_name`` 的物理表名一致。
- ``_staging_`` / ``_delta_`` / ``_incr_`` 是传输管道与增量辅助表，实时表
  （``*_realtime``）永久只在 PG 实时链路，二者都不是正式离线分区，禁止直读。
- 非分区源（PG 正式宽表母表）仍允许按 ``etl_date`` 过滤读取；只有显式声明
  ``direct_partition=True`` 时才要求传入当日规范物理分区名。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Optional

# PG 标识符（本系统生成的小写表名/列名）；长度沿用内部接口的 128 上限
_IDENTIFIER_RE = re.compile(r'^[a-z][a-z0-9_]{0,127}$')
_VERSION_HASH_RE = re.compile(r'^[0-9a-f]{8,64}$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_PARTITION_SUFFIX_RE = re.compile(r'^(?P<base>[a-z][a-z0-9_]*?)_(?P<date>\d{8})$')
# 版本母表 / Parquet 版本目录：{wide_table}_{version_hash[:8]}
_VERSION_TABLE_RE = re.compile(r'^(?P<wide>[a-z][a-z0-9_]*)_(?P<vh>[0-9a-f]{8,64})$')

# staging / 增量辅助表 / 实时表：绝不能当成正式离线分区
_PROTECTED_MARKERS = ('_staging_', '_delta_', '_incr_', '_realtime')


class PgPartitionError(ValueError):
    """分区定位/校验失败（调用方应转为跳过或失败，不得继续执行 COPY）"""


def _is_protected(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in _PROTECTED_MARKERS)


def validate_identifier(value: Optional[str], field: str = 'identifier') -> str:
    """校验表名/版本表名是安全的 PG 标识符，且不属于 staging/delta/实时表。"""
    if isinstance(value, str) and _is_protected(value):
        raise PgPartitionError(
            f"{field} 属于 staging/delta/实时表，不允许作为正式离线分区: {value!r}"
        )
    if not isinstance(value, str) or not _IDENTIFIER_RE.match(value):
        raise PgPartitionError(
            f"{field} 非法（需匹配 ^[a-z][a-z0-9_]*$，长度≤128）: {value!r}"
        )
    return value


def validate_version_hash(value: Optional[str]) -> str:
    """校验版本哈希（sha256 十六进制，生产为前 8 位）。"""
    if not isinstance(value, str) or not _VERSION_HASH_RE.match(value):
        raise PgPartitionError(f"version_hash 非法（需 8-64 位小写十六进制）: {value!r}")
    return value


def parse_etl_date(value) -> date:
    """严格解析日期（date/datetime/YYYY-MM-DD）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and _DATE_RE.match(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise PgPartitionError(f"etl_date 非法（需 YYYY-MM-DD）: {value!r}")


def partition_suffix(etl_date) -> str:
    return parse_etl_date(etl_date).strftime('%Y%m%d')


def version_table_name(wide_table_name: str, version_hash: str) -> str:
    """PG 正式宽表母表名: {wide_table_name}_{version_hash[:8]}"""
    validate_identifier(wide_table_name, 'wide_table_name')
    validate_version_hash(version_hash)
    return f"{wide_table_name}_{version_hash[:8]}"


def partition_name(wide_table_name: str, version_hash: str, etl_date) -> str:
    """规范物理分区名: {wide_table_name}_{version_hash[:8]}_{YYYYMMDD}"""
    return f"{version_table_name(wide_table_name, version_hash)}_{partition_suffix(etl_date)}"


def partition_name_for_version_table(version_table: str, etl_date) -> str:
    """由已校验的版本母表名派生当日物理分区名（both 直读路径使用）"""
    split_version_table_name(version_table)
    return f"{version_table}_{partition_suffix(etl_date)}"


def split_version_table_name(value: Optional[str]) -> tuple:
    """拆分 ``{wide_table}_{version_hash[:8]}``，返回 (wide_table, version_hash)。

    版本哈希允许纯数字（例如 ``12345678``）；先按最后一个下划线切出版本段，
    再校验前缀是合法宽表名，避免把父表误判成日期分区。
    """
    validate_identifier(value, 'version_table_name')
    match = _VERSION_TABLE_RE.match(value or '')
    if not match:
        raise PgPartitionError(f"不是规范的版本母表/版本目录名: {value!r}")
    return match.group('wide'), match.group('vh')


def partition_owner(value: Optional[str], etl_date) -> tuple:
    """拆分当日物理分区，返回 (wide_table, version_hash)。"""
    validate_identifier(value, 'partition_name')
    match = _PARTITION_SUFFIX_RE.match(value or '')
    if not match or match.group('date') != partition_suffix(etl_date):
        raise PgPartitionError(
            f"不是 {parse_etl_date(etl_date)} 的规范物理分区名: {value!r}"
        )
    return split_version_table_name(match.group('base'))


def is_partition_for_date(value: Optional[str], etl_date) -> bool:
    """判断 value 是否是 etl_date 当日、由版本母表派生的规范物理分区（不抛异常）。"""
    if not isinstance(value, str):
        return False
    try:
        partition_owner(value, etl_date)
    except PgPartitionError:
        return False
    return True


def ensure_partition_for_date(value: Optional[str], etl_date) -> str:
    """校验 value 是 etl_date 当日、由规范版本母表派生的物理分区。"""
    partition_owner(value, etl_date)
    return value


def ensure_partition_for_wide_table(
    value: Optional[str],
    wide_table_name: str,
    etl_date,
) -> str:
    """校验 value 是同一宽表下某版本的当日物理分区（允许合法旧版本复用）。"""
    owner_wide, _owner_vh = partition_owner(value, etl_date)
    expected_wide = validate_identifier(wide_table_name, 'wide_table_name')
    if owner_wide != expected_wide:
        raise PgPartitionError(
            f"物理分区跨表: {value!r} 属于 {owner_wide}，期望 {expected_wide}"
        )
    return value


def ensure_version_dir_for_wide_table(value: Optional[str], wide_table_name: str) -> str:
    """校验 Parquet 版本目录名属于同一宽表（允许旧版本目录的零拷贝复用）。"""
    owner_wide, _owner_vh = split_version_table_name(value)
    expected_wide = validate_identifier(wide_table_name, 'wide_table_name')
    if owner_wide != expected_wide:
        raise PgPartitionError(
            f"Parquet 版本目录跨表: {value!r} 属于 {owner_wide}，期望 {expected_wide}"
        )
    return value


def ensure_version_dir_within_storage(
    value,
    storage_root,
    wide_table_name: str,
) -> str:
    """校验 Parquet 版本目录同时在 storage_path 边界内且属于同一宽表。"""
    from pathlib import Path

    root = Path(storage_root).resolve()
    path = Path(value).resolve()
    if path.parent != root:
        raise PgPartitionError(
            f"Parquet 版本目录越界: {value!r}（storage_path={root}）"
        )
    ensure_version_dir_for_wide_table(path.name, wide_table_name)
    return str(path)


def pg_source_select(
    table_name: str,
    etl_date,
    alias: str = 'pg_src',
    direct_partition: bool = False,
    exclude_created_at: bool = True,
) -> str:
    """构造只读源 SELECT。

    - ``direct_partition=True``：``table_name`` 必须是当日规范物理分区，直接全表读，
      不再带 ``etl_date`` 过滤（物理分区本身只含当日数据）；
    - ``direct_partition=False``：兼容母表/非分区源，按 ``etl_date`` 过滤。
    """
    validate_identifier(table_name, 'source_table')
    columns = 'SELECT * EXCLUDE (created_at)' if exclude_created_at else 'SELECT *'
    if direct_partition:
        ensure_partition_for_date(table_name, etl_date)
        return f"{columns} FROM {alias}.public.{table_name}"
    date_str = parse_etl_date(etl_date).strftime('%Y-%m-%d')
    return (
        f"{columns} FROM {alias}.public.{table_name} "
        f"WHERE etl_date = DATE '{date_str}'"
    )


def pg_source_relation(
    table_name: str,
    etl_date,
    alias: str = 'pg_src',
    direct_partition: bool = False,
    exclude_created_at: bool = True,
) -> str:
    """SELECT 的括号形式（用于 count/checksum/DESCRIBE 的 relation 位置）。"""
    return f"({pg_source_select(table_name, etl_date, alias, direct_partition, exclude_created_at)})"


def resolve_physical_partition(snapshot, etl_date) -> str:
    """从快照的**可信宽表/版本/日期**推导并校验当日物理分区。

    ``parquet_file_path`` 只允许是该快照实际版本的母表或其当日物理分区：
    - 母表 ``{wide}_{vh8}`` → 派生 ``{wide}_{vh8}_{YYYYMMDD}``（父表/子表显式区分，
      版本哈希为纯数字时也不会误判）；
    - 当日物理分区 → 必须与快照实际版本完全一致；
    - 空/其它值 → 拒绝，避免跨表或跨版本误读其他数据。

    合法的旧版本复用不经过本函数：both 跳过生成时由
    ``ensure_partition_for_wide_table`` 校验同宽表旧分区。
    """
    etl = parse_etl_date(etl_date)
    wide_table_name = validate_identifier(
        getattr(snapshot, 'wide_table_name', None), 'wide_table_name',
    )
    version_hash = validate_version_hash(getattr(snapshot, 'version_hash', None))
    expected_parent = version_table_name(wide_table_name, version_hash)
    expected_partition = f"{expected_parent}_{partition_suffix(etl)}"

    path = getattr(snapshot, 'parquet_file_path', None)
    if not path:
        return expected_partition
    if path == expected_partition:
        return path
    if path == expected_parent:
        return expected_partition
    raise PgPartitionError(
        f"快照存储位置不属于 {wide_table_name}/{version_hash[:8]}: "
        f"{path!r}（期望父表 {expected_parent} 或分区 {expected_partition}）"
    )
