"""教室里的积水沙盘服务（保险练习 + 课堂堤门交接）。

模块划分：
- geometry:   整数高程网格上的淹水模拟（外边界进水、四邻扩散、堤门挡边）
- platform:   模拟出款台（独立 SQLite、操作号幂等、可重启、可故障注入）
- service:    沙盘主服务（地图版本、保单、理赔、租约去重、分片付款、对账、
              演练、蓄排实验、课堂堤门交接编排 HandoffMixin）
- storage:    蓄排实验纯领域逻辑（连通水体平衡/混匀、精确分数、阀开关与泵送规则）
- drill:      疏散演练逐拍最优求解器
- handoff:    课堂堤门交接的沙盘侧持久化与双端对账编排（FloodService mixin）
- console:    独立的模拟堤门控制台（实际门态/接管任次/指令管线/故障注入 + HTTP 服务，
              可 ``python3 -m flood_sandbox.console`` 独立重启）
- console_client: 沙盘服务访问控制台的唯一 HTTP 客户端
- api:        基于标准库 http.server 的 JSON HTTP 适配层（沙盘服务）
"""

from .errors import (
    FloodSandboxError,
    NotFoundError,
    ValidationError,
    StateError,
    PlatformError,
    ConsoleUnavailableError,
    ConsoleReceiptLost,
)
from .geometry import edge_key, compute_flooded, normalize_cell, normalize_edge
from .storage import (
    StorageSpec,
    CupSpec,
    apply_step,
    build_initial_state,
    frac_str,
    parse_frac,
    state_view,
)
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
from .console_client import ConsoleClient
from .service import FloodService

__all__ = [
    "FloodSandboxError",
    "NotFoundError",
    "ValidationError",
    "StateError",
    "PlatformError",
    "ConsoleUnavailableError",
    "ConsoleReceiptLost",
    "edge_key",
    "compute_flooded",
    "normalize_cell",
    "normalize_edge",
    "StorageSpec",
    "CupSpec",
    "apply_step",
    "build_initial_state",
    "frac_str",
    "parse_frac",
    "state_view",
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
    "ConsoleClient",
    "GateConsole",
    "build_console_server",
    "FloodService",
]

# 模拟控制台是独立进程服务，其模块较重且 ``python3 -m flood_sandbox.console``
# 要求包初始化不要提前载入它（否则 runpy 会报 RuntimeWarning）。
# 因此对控制台类做 PEP 562 懒导出：``from flood_sandbox import GateConsole``
# 仍然可用，但只有真正访问时才导入 flood_sandbox.console。
_LAZY_CONSOLE_NAMES = {"GateConsole", "build_console_server"}


def __getattr__(name: str):
    if name in _LAZY_CONSOLE_NAMES:
        from . import console as _console

        return getattr(_console, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
