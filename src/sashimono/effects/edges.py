"""絵のまっすぐな縁が、エフェクトの並びの途中でどこにあるか（#493）

変形は透明な地に置いた絵を地ごと拡大する 縁が画面の端に重なったとき、縁の外の透明を拾わない
ためには縁の場所が要る 画素の不透明度だけからは読めない 半端な画素へ置いた絵（奇数の大きさ・
画質を落としたプレビュー）は塗られた画素が本当の縁から半画素ずれ、前の拡大でなまった縁は
どこが縁かの手掛かりが残らない そこで置いた所から、縁を動かすエフェクトの分だけ数で追う

``u_object`` を使い回さない あちらは互換の都合で変形では動かさない（中心基準の動きや切り抜きが
元の範囲を基準にする）ので、書き換えると読み込んだテンプレートの見た目が変わる
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sashimono.effects.definition import EffectDefinition

__all__ = [
    "EdgeStep",
    "MoveEdges",
    "PictureEdges",
    "cropped_edges",
    "flipped_edges",
    "moves_picture",
    "placed_edges",
    "staying_edges",
    "transformed_edges",
]

_Box = tuple[float, float, float, float]

#: 画素の真ん中に乗ったかを見るときの遊び 計算の誤差で 1 画素隣を縁と取り違えないため
_SLACK = 0.001


@dataclass(frozen=True, slots=True)
class PictureEdges:
    """絵の縁（合成の画素 左・下・右・上 Y は上が正）"""

    box: _Box
    #: 縁から何画素離れれば、透明とも中身とも混ざっていないか（並びは ``box`` と同じ）
    #: 辺ごとに持つ 拡大の後で片側だけ切ると、切った辺だけが硬い縁に戻る
    soft: _Box
    #: 確かにここが縁か 中身を動かしうるエフェクト（粒・ぼかし）の後は偽 偽なら、内側の
    #: 濃さが平らな所だけを縁と読む（ぼけた裾を縁と読むと、粒の端が濃くなる）
    known: bool = True


@dataclass(frozen=True, slots=True)
class EdgeStep:
    """エフェクト 1 つぶんの、縁を動かす手掛かり 値はシェーダへ渡す物と同じ読み方"""

    number: Callable[[str], float]
    checked: Callable[[str], bool]
    #: 変形の支点（合成の画素） 支点を持たないエフェクトでは使わない
    pivot: Callable[[], tuple[float, float]]
    #: 絵の置かれた範囲（``u_object``） 変形では動かない
    placed: _Box

    @property
    def center(self) -> tuple[float, float]:
        left, bottom, right, top = self.placed
        return ((left + right) * 0.5, (bottom + top) * 0.5)


#: エフェクトの後の縁を返す関数 追えなくなったら ``None``
type MoveEdges = Callable[[PictureEdges, EdgeStep], PictureEdges | None]


def placed_edges(box: _Box, rect: _Box, source: tuple[int, int]) -> PictureEdges:
    """``source`` の大きさの絵を ``rect`` へ置いた直後の縁 ``box`` は中身のある範囲"""

    def softness(axis: int) -> float:
        low, high = rect[axis], rect[axis + 2]
        zoom = abs(high - low) / max(source[axis], 1)
        # 置いた枠そのものの縁は四角で切れるのでなまらない なまると見ると、端から少し
        # はみ出した絵（拡大率 301 など）の外周の中身まで読む位置が動く
        on_rim = abs(box[axis] - low) < _SLACK and abs(box[axis + 2] - high) < _SLACK
        if on_rim or abs(zoom - 1.0) < _SLACK:
            return 0.5
        # 枠の中の縁（透明な余白のある絵） 伸ばして置けば補間の幅の半分、縮めて置けば
        # 平均した範囲の分だけなまる
        return zoom / 2.0 if zoom > 1.0 else (1.0 + zoom) / 2.0

    across, upright = softness(0), softness(1)
    return PictureEdges(box, (across, upright, across, upright))


def cropped_edges(edges: PictureEdges, step: EdgeStep) -> PictureEdges:
    """切り抜きで内へ入った縁 ぼかして切った縁は本物の濃淡なので追わない"""
    if step.number("feather") > 0.0:
        return replace(edges, known=False)
    box, soft = list(edges.box), list(edges.soft)
    for side, name in enumerate(("left", "bottom", "right", "top")):
        amount = step.number(name)
        # 内の向きを正に測る（右と上は裏返す）
        inward = 1.0 if side < 2 else -1.0
        # シェーダは u_object の端から切り、量が 0 の辺は切らない 前の変形で動いた縁から数えると、
        # 何も切らない切り抜きを挟んだだけで、その後の拡大で縁を見失う
        line = step.placed[side] + inward * amount
        further = (line - edges.box[side]) * inward
        if amount <= 0.0 or further <= 0.0:
            continue
        box[side] = line
        # 切り口より内に残ったなまりの分だけ 前の幅のままだと、外周が切り口の列ではなく
        # その 1 画素内の列の色になる
        soft[side] = max(edges.soft[side] - further, 0.5)
    return replace(
        edges, box=(box[0], box[1], box[2], box[3]), soft=(soft[0], soft[1], soft[2], soft[3])
    )


def staying_edges(edges: PictureEdges, _step: EdgeStep) -> PictureEdges:
    """切り抜きは削るだけで、画面の端を別の場所へ運ばない"""
    return edges


def flipped_edges(edges: PictureEdges, step: EdgeStep) -> PictureEdges:
    """反転で入れ替わった縁 片側だけ切った絵は、裏返すと縁の場所が変わる"""
    left, bottom, right, top = edges.box
    at_left, at_bottom, at_right, at_top = edges.soft
    x, y = step.center
    if step.checked("horizontal"):
        left, right = 2.0 * x - right, 2.0 * x - left
        at_left, at_right = at_right, at_left
    if step.checked("vertical"):
        bottom, top = 2.0 * y - top, 2.0 * y - bottom
        at_bottom, at_top = at_top, at_bottom
    return replace(
        edges, box=(left, bottom, right, top), soft=(at_left, at_bottom, at_right, at_top)
    )


def transformed_edges(edges: PictureEdges, step: EdgeStep) -> PictureEdges | None:
    """変形の後の縁 シェーダ（``builtin.py`` の ``_TRANSFORM``）の逆算の裏返し

    縦でも横でもなくなった縁（傾き・90 度の倍数でない回転）は追わない 奥行き（Z）へ
    置いた絵も追わない 画面の中央へ向かって縮むので、縁の画素の端数がそろわない
    """
    if step.number("rotation_x") != 0.0 or step.number("rotation_y") != 0.0:
        return None
    # 中心を寄せるときは中心 Z の点が奥行き 0 へ来るので、板は中心 Z だけ手前にある
    # （シェーダの depth） 位置の Z だけを見ると、Z 0・中心 Z 512 で 2 倍になった絵を追ってしまう
    depth = step.number("pos_z")
    if step.checked("move_to_pivot"):
        depth -= step.number("anchor_z")
    if depth != 0.0:
        return None
    angle = math.radians(-step.number("rotation"))
    c, s = math.cos(angle), math.sin(angle)
    if min(abs(c), abs(s)) > 1e-5:
        return None
    sideways = abs(c) <= 1e-5
    zoom = _zooms(step)
    a, b, cc, d, tx, ty = transform_affine(step)

    def moved(x: float, y: float) -> tuple[float, float]:
        return (a * x + b * y + tx, cc * x + d * y + ty)

    first, second = moved(*edges.box[:2]), moved(*edges.box[2:])
    box = (
        min(first[0], second[0]),
        min(first[1], second[1]),
        max(first[0], second[0]),
        max(first[1], second[1]),
    )

    # 縮めるときに読む点の散らばり（:data:`~sashimono.effects.sampling.AREA_SAMPLING` と同じ数）
    count = min(max(math.ceil(1.0 / min(zoom) - _SLACK), 1), 8)
    soft = [0.5] * 4
    for side in range(4):
        axis, high = side % 2, side >= 2
        # 読んだ所が混ざらないのは、縁から離れた最初の画素の真ん中より奥 そこまでが次の縁の幅
        edge = -edges.box[side] if high else edges.box[side]
        reach = _clear_of(edge, edges.soft[side])
        spread = (1.0 - 1.0 / count) / (2.0 * zoom[axis])
        # 回すと辺が入れ替わる 入力の軸の正の向きが、出力のどの軸のどちら向きへ行くか
        across = 1 - axis if sideways else axis
        forward = ((c, s), (-s, c))[axis][across] > 0.0
        lands = across + 2 if high == forward else across
        soft[lands] = max((reach + spread) * zoom[axis], 0.5)
    return replace(edges, box=box, soft=(soft[0], soft[1], soft[2], soft[3]))


#: 平面の動き ``(a, b, c, d, x, y)`` 点 ``(px, py)`` を
#: ``(a px + b py + x, c px + d py + y)`` へ運ぶ
Affine = tuple[float, float, float, float, float, float]

#: 何も動かさない :data:`Affine`
IDENTITY: Affine = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _zooms(step: EdgeStep) -> tuple[float, float]:
    whole = max(step.number("scale") / 100.0, 0.0001)
    return (
        max(step.number("scale_x") / 100.0, 0.0001) * whole,
        max(step.number("scale_y") / 100.0, 0.0001) * whole,
    )


def transform_affine(step: EdgeStep) -> Affine:
    """変形（``_TRANSFORM``）が入力の点を出力のどこへ運ぶか 合成の画素 Y は上が正

    X 軸回転と Y 軸回転（板の傾き）は平面の動きでは表せないので入れない 縁を追う所はその
    ときは追うのをやめ、モーションブラーは傾きの動きをぶらさない（平面の動きの分だけ）
    """
    angle = math.radians(-step.number("rotation"))
    c, s = math.cos(angle), math.sin(angle)
    zoom = _zooms(step)
    anchor = step.pivot()
    shift = [step.number("pos_x"), step.number("pos_y")]
    if step.checked("move_to_pivot"):
        shift = [shift[axis] - (anchor[axis] - step.center[axis]) for axis in (0, 1)]
    a, b = c * zoom[0], -s * zoom[1]
    cc, d = s * zoom[0], c * zoom[1]
    return (
        a,
        b,
        cc,
        d,
        anchor[0] + shift[0] - a * anchor[0] - b * anchor[1],
        anchor[1] + shift[1] - cc * anchor[0] - d * anchor[1],
    )


def flip_affine(step: EdgeStep) -> Affine:
    """反転（``_FLIP``）が入力の点を出力のどこへ運ぶか 絵の中心を軸に裏返す"""
    x, y = step.center
    sx = -1.0 if step.checked("horizontal") else 1.0
    sy = -1.0 if step.checked("vertical") else 1.0
    return (sx, 0.0, 0.0, sy, x - sx * x, y - sy * y)


def then(first: Affine, second: Affine) -> Affine:
    """``first`` で運んでから ``second`` で運ぶ動き"""
    a1, b1, c1, d1, x1, y1 = first
    a2, b2, c2, d2, x2, y2 = second
    return (
        a2 * a1 + b2 * c1,
        a2 * b1 + b2 * d1,
        c2 * a1 + d2 * c1,
        c2 * b1 + d2 * d1,
        a2 * x1 + b2 * y1 + x2,
        c2 * x1 + d2 * y1 + y2,
    )


def inverse(move: Affine) -> Affine | None:
    """逆の動き 潰れて戻せない（拡大率がほぼ 0）なら ``None``"""
    a, b, c, d, x, y = move
    det = a * d - b * c
    if abs(det) < 1e-12 or not math.isfinite(det):
        return None
    ia, ib, ic, id_ = d / det, -b / det, -c / det, a / det
    return (ia, ib, ic, id_, -(ia * x + ib * y), -(ic * x + id_ * y))


def _clear_of(edge: float, soft: float) -> float:
    """縁から、混ざっていない最初の画素の真ん中までの長さ（大きい方が内）"""
    return math.ceil(edge + soft - 0.5 - _SLACK) + 0.5 - edge


def moves_picture(definition: EffectDefinition) -> bool:
    """絵の置き場所を動かすエフェクトか（配置・反転・範囲を広げる物・回す物）

    モーションブラーはこれらの前の時刻の値から動きを求める グループ制御もこれらだけは
    キーフレームのまま渡す（:mod:`sashimono.engine.render.groups`）
    """
    return (
        definition.moves_edges in (transformed_edges, flipped_edges)
        or definition.expands_object is not None
        or definition.turns_object
    )
