"""教室里的积水沙盘服务（保险练习用）。

模块划分：
- geometry:   整数高程网格上的淹水模拟（外边界进水、四邻扩散、堤门挡边）
- platform:   模拟出款台（独立 SQLite、操作号幂等、可重启、可故障注入）
- service:    沙盘主服务（地图版本、保单、理赔、租约去重、分片付款、对账）
- api:        基于标准库 http.server 的 JSON HTTP 适配层
"""

from .errors import (
    FloodSandboxError,
    NotFoundError,
    ValidationError,
    StateError,
    PlatformError,
)
from .geometry import edge_key, compute_flooded, normalize_cell, normalize_edge
from .drill import (
    DrillProblem,
    DrillPlanResult,
    DrillTeam,
    DrillBeat,
    solve_drill,
    coerce_edge_key,
    MAX_GRID_SIZE,
    MAX_BEATS,
    MAX_OPERABLE_GATES,
    MAX_TEAMS,
)
from .platform import PayoutPlatform
from .service import FloodService

__all__ = [
    "FloodSandboxError",
    "NotFoundError",
    "ValidationError",
    "StateError",
    "PlatformError",
    "edge_key",
    "compute_flooded",
    "normalize_cell",
    "normalize_edge",
    "DrillProblem",
    "DrillPlanResult",
    "DrillTeam",
    "DrillBeat",
    "solve_drill",
    "coerce_edge_key",
    "MAX_GRID_SIZE",
    "MAX_BEATS",
    "MAX_OPERABLE_GATES",
    "MAX_TEAMS",
    "PayoutPlatform",
    "FloodService",
]
