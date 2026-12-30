"""平らな絵の中の点と、置いた先の画素の間の写し

配置（位置・拡大・回転）は 1 次の写し、カメラで撮ると遠近の付いた射影になる どちらも 3×3 の
行列 1 つで持ち、行きと戻りを同じ物から出す 別々に作ると、描いた角を掴んで元の座標へ戻した時に
違う所へ着き、少し動かしただけで大きさが飛ぶ（#679 の審査）
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

__all__ = ["PlaneMap", "Row"]

type Row = tuple[float, float, float]
type _Point = tuple[float, float]

#: 行列式がこれより小さければ、潰れていて戻せない（拡大率 0 の配置・真横から見た板）
_FLAT = 1e-12


def _dot(row: Row, x: float, y: float, w: float = 1.0) -> float:
    return row[0] * x + row[1] * y + row[2] * w


def _rows(matrix: np.ndarray) -> tuple[Row, ...]:
    return tuple((float(a), float(b), float(c)) for a, b, c in matrix)


@dataclass(frozen=True, slots=True)
class PlaneMap:
    """点 ``(x, y)`` を ``(行1・行2) / 行3`` へ写す"""

    matrix: tuple[Row, ...]
    #: 写せる点の条件 ``a x + b y + c >= 0`` カメラの後ろ（と近すぎる所）の点を、点ごとに断る
    #: 割った後の座標からは前か後ろか分からず、四隅だけで決めると見えている中の物まで消える
    guards: tuple[Row, ...] = ()

    @classmethod
    def identity(cls) -> PlaneMap:
        return cls(((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))

    @classmethod
    def through(cls, origin: _Point, right: _Point, up: _Point) -> PlaneMap:
        """``(0, 0)``・``(1, 0)``・``(0, 1)`` の行き先から決まる 1 次の写し"""
        return cls(
            (
                (right[0] - origin[0], up[0] - origin[0], origin[0]),
                (right[1] - origin[1], up[1] - origin[1], origin[1]),
                (0.0, 0.0, 1.0),
            )
        )

    @classmethod
    def seen(cls, matrix: Sequence[Sequence[float]], near: float) -> PlaneMap:
        """``matrix`` の 3 行目がカメラからの奥行きの射影 ``near`` より手前は写さない"""
        rows = _rows(np.asarray(matrix, dtype=np.float64))
        depth = rows[2]
        return cls(rows, ((depth[0], depth[1], depth[2] - near),))

    def then(self, after: PlaneMap) -> PlaneMap:
        """この写しの後に ``after`` を掛けた写し

        ``after`` の条件は、割る前の座標のままここの点の条件へ直せる ここの条件を満たす点は
        割る数が正なので、符号は変わらない
        """
        first = np.asarray(self.matrix)
        matrix = np.asarray(after.matrix) @ first
        guards = _rows(np.asarray(after.guards) @ first) if after.guards else ()
        return PlaneMap(_rows(matrix), self.guards + guards)

    def apply(self, point: _Point) -> _Point | None:
        """写した点 カメラの後ろなら ``None``"""
        x, y = point
        if any(_dot(guard, x, y) < 0.0 for guard in self.guards):
            return None
        depth = _dot(self.matrix[2], x, y)
        if depth <= 0.0:
            return None
        return _dot(self.matrix[0], x, y) / depth, _dot(self.matrix[1], x, y) / depth

    def back(self, point: _Point) -> _Point | None:
        """:meth:`apply` で ``point`` へ来る点 潰れている・地平線の向こうなら ``None``"""
        matrix = np.asarray(self.matrix)
        # 奥行きの桁（カメラなら 1000 ほど）で行列式の大きさが変わらないようにそろえる
        size = float(np.abs(matrix[2]).max())
        if size <= 0.0 or abs(float(np.linalg.det(matrix / size))) < _FLAT:
            return None
        found = np.linalg.solve(matrix / size, np.array([point[0], point[1], 1.0]))
        # 割る数の符号が負なら、その画素に写るのはカメラの後ろの点
        if found[2] <= 0.0:
            return None
        x, y = float(found[0] / found[2]), float(found[1] / found[2])
        if any(_dot(guard, x, y) < 0.0 for guard in self.guards):
            return None
        return x, y
