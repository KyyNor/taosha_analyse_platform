"""
SQLAlchemy数据模型层
"""

from .db_base import Base, engine, SessionLocal
from .permission_models import (
    SystemEntity, SystemPage, SystemPermission, SystemLoginRecord, EntityType
)
from .fraudhunter import (
    FraudHunterIndicatorTask,
    FraudHunterIndicatorTaskHistory,
    FraudHunterIndicatorDefinition,
    FraudHunterIndicatorHistory,
    FraudHunterModelDefinition,
    FraudHunterModelHistory,
    FraudHunterDryRunExecution,
)

__all__ = [
    # 基础配置
    "Base",
    "engine",
    "SessionLocal",

    # 权限管理模型
    "SystemEntity",
    "SystemPage",
    "SystemPermission",
    "SystemLoginRecord",
    "EntityType",

    # FraudHunter模块
    "FraudHunterIndicatorTask",
    "FraudHunterIndicatorTaskHistory",
    "FraudHunterIndicatorDefinition",
    "FraudHunterIndicatorHistory",
    "FraudHunterModelDefinition",
    "FraudHunterModelHistory",
    "FraudHunterDryRunExecution",
]
