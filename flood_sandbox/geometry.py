"""淹水几何：整数高程网格 + 堤门挡边 + 外边界进水。

淹水规则（题设）：
1. 地图外边界是开放海水；边界格只要 ``elevation < water_level`` 就会被淹。
2. 水沿四邻（上下左右）扩散到同样低于水位的格。
3. 两个相邻格之间若登记了堤门且堤门处于关闭状态，则这条边被封住，水不能穿过。
4. 内部格即使低于水位，若不通过上述方式与外边界连通，也不会被淹（盆地积水不算，
   因为题设里的水只由外边界淹入）。
"""

from __future__ import annotations

from collections import deque
from typing import Iterable, Mapping, Sequence

from .errors import ValidationError


def normalize_cell(cell: Sequence[int]) -> tuple[int, int]:
    """把 [x, y] / (x, y) 统一成 (x, y) 整数二元组并做基本校验。"""
    if not isinstance(cell, (list, tuple)) or len(cell) != 2:
        raise ValidationError(f"格坐标必须是 [x, y] 形式: {cell!r}")
    x, y = cell
    if not isinstance(x, int) or isinstance(x, bool) or not isinstance(y, int) or isinstance(y, bool):
        raise ValidationError(f"格坐标必须是整数: {cell!r}")
    return (x, y)


def edge_key(a: Sequence[int], b: Sequence[int]) -> str:
    """一条相邻格之间的边的规范键：两个坐标按字典序排序后拼接。"""
    ca, cb = normalize_cell(a), normalize_cell(b)
    if ca == cb:
        raise ValidationError("堤门的两个端点不能是同一个格")
    left, right = sorted((ca, cb))
    return f"{left[0]},{left[1]}|{right[0]},{right[1]}"


def normalize_edge(edge: Sequence[Sequence[int]]) -> tuple[tuple[int, int], tuple[int, int]]:
    """校验一条边的两个端点确实四邻相邻，返回规范（小端, 大端）。"""
    if not isinstance(edge, (list, tuple)) or len(edge) != 2:
        raise ValidationError(f"边必须是 [[x1,y1],[x2,y2]] 形式: {edge!r}")
    a, b = normalize_cell(edge[0]), normalize_cell(edge[1])
    if abs(a[0] - b[0]) + abs(a[1] - b[1]) != 1:
        raise ValidationError(f"堤门只能封住四邻相邻格之间的边: {edge!r}")
    left, right = sorted((a, b))
    return left, right


def compute_flooded(
    width: int,
    height: int,
    elevations: Mapping[tuple[int, int], int],
    water_level: int,
    closed_edges: Iterable[str],
) -> set[tuple[int, int]]:
    """计算给定水位下被外边界海水淹没的格集合。

    参数
    ----
    width, height:
        网格尺寸，坐标范围为 ``0 <= x < width``、``0 <= y < height``。
    elevations:
        ``(x, y) -> 整数高程`` 的映射，缺省高程按 0 处理。
    water_level:
        整数水位；格被淹的严格条件是 ``高程 < 水位``。
    closed_edges:
        被关闭堤门封住的边键集合（见 :func:`edge_key`）。

    返回
    ----
    被淹格的 ``(x, y)`` 集合。
    """
    if not isinstance(water_level, int) or isinstance(water_level, bool):
        raise ValidationError("水位必须是整数")
    blocked: set[str] = set(closed_edges)
    flooded: set[tuple[int, int]] = set()
    queue: deque[tuple[int, int]] = deque()

    def try_seed(cell: tuple[int, int]) -> None:
        if cell in flooded:
            return
        if elevations.get(cell, 0) < water_level:
            flooded.add(cell)
            queue.append(cell)

    # 1. 外边界上低于水位的格首先进水。
    for x in range(width):
        try_seed((x, 0))
        try_seed((x, height - 1))
    for y in range(height):
        try_seed((0, y))
        try_seed((width - 1, y))

    # 2. 四邻 BFS 扩散，关闭的堤门边不可穿过。
    while queue:
        x, y = queue.popleft()
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            if not (0 <= nx < width and 0 <= ny < height):
                continue
            nxt = (nx, ny)
            if nxt in flooded:
                continue
            if elevations.get(nxt, 0) >= water_level:
                continue
            if edge_key((x, y), nxt) in blocked:
                continue
            flooded.add(nxt)
            queue.append(nxt)

    return flooded
