"""選んだクリップが画面のどこに描かれるか（プレビューで掴む外枠）

プレビューで絵を直接動かすために、クリップの四隅が合成の画素のどこへ来るかを求める
GL を使わない純粋な計算にしてある 別のスレッドの先読みが出した絵にも、描かずに
枠を重ねられるように

式は描く側と同じにする 置き方はレンダラの ``_media_placement`` と ``_draw_oversized``、
配置はシェーダの ``_TRANSFORM``、反転は ``_FLIP`` ずれると、枠と絵が食い違って
掴んだ所と動く物が合わなくなる 一致は tests/engine/test_outline.py が画素で見る
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from sashimono.core.commands.fixed import FLIP_EFFECT_KIND, TRANSFORM_EFFECT_KIND
from sashimono.core.model import Clip, Effect, Project
from sashimono.effects import registry
from sashimono.effects.definition import object_pivot, turned_object
from sashimono.effects.spec import CheckSpec, SelectSpec, TrackSpec
from sashimono.engine.camera3d import CameraView, placed_points, plane_pivot
from sashimono.engine.gpu import fit_placement
from sashimono.engine.gpu.projection import CAMERA_DISTANCE
from sashimono.engine.render.plane_map import PlaneMap
from sashimono.engine.render.scripts import split_effects

__all__ = [
    "Outline",
    "Point",
    "camera_map",
    "canvas_scale",
    "clip_outline",
    "has_outline",
    "is_generated",
    "media_pixel_size",
    "placed_rect",
    "seen_by_camera",
    "transform_values",
]

#: 画素の座標（左上が原点、Y は下が正 画面へ描くときの向き）
Point = tuple[float, float]

#: 範囲（左・上・右・下 画素、Y は下が正）
Box = tuple[float, float, float, float]

#: 絵の入れ物と絵の大きさ 生成オブジェクトだけがレンダラから受け取る
Extent = tuple[Box, tuple[int, int]]


#: 絵の見える範囲や位置を変えうる分類（切り抜き・形・動き・登場と退場） 色やぼかしは変えない
_SHAPING_CATEGORIES = frozenset({"変形", "形", "動き", "登場・退場"})


@dataclass(frozen=True, slots=True)
class Outline:
    """クリップの外枠（合成の画素 Y は下が正）"""

    #: 四隅 置く前の絵の 左上・右上・右下・左下 が行き着いた所 回せば並びごと回る
    corners: tuple[Point, Point, Point, Point]
    #: 固定の配置の拡大と回転の中心が、画面のどこに来ているか 写せない時は ``None``（カメラの
    #: 後ろへ回った支点 :func:`seen_by_camera`） その時は支点の要る表示と操作（中心の印・拡大と
    #: 回転の掴み）だけを止め、外枠と選ぶ判定は残す
    pivot: Point | None
    #: 近い値でしかない 固定の配置より後ろに絵を変えるエフェクトがある、奥行きの回転がある、
    #: スクリプトを積んでいる、のどれか 枠を点線にして、ぴったりではないと分かるようにする
    approximate: bool
    #: エフェクトを辿った後の絵の入れ物（``u_object`` 左・上・右・下 角と同じ座標） 領域拡張で
    #: 広がる カメラ制御の板へ後から掛ける反転は、描く側と同じくこの中心で裏返す
    #: （:func:`seen_by_camera`） 省けば角の範囲
    box: tuple[float, float, float, float] | None = None
    #: エフェクトを掛ける前の絵の入れ物（左・上・右・下 角と同じ座標） 置いた後に動かす変形が
    #: 原点を選ぶ支点は、描く側と同じくこの中央 先の変形で動いた角の範囲の中央を使うと、
    #: 動かした分だけ枠と絵がずれる（:func:`seen_by_camera` #653 の CodeRabbit） 省けば角の範囲
    start: tuple[float, float, float, float] | None = None


def canvas_scale(resolution: tuple[int, int], canvas: tuple[int, int]) -> tuple[float, float]:
    """合成の画素 1 つが、画面（プロジェクトの解像度）の画素いくつ分かの逆数（横, 縦）

    画質を落としたプレビューは合成が小さい 画素で決める値（位置・大きさ・ぼかしの強さ）は
    これを掛けて合成の画素へ直す 割り切れない解像度（1366 の 1/4 は 341）もあるので、
    分母ではなく実際の大きさの比で数える 描く側（レンダラ）・外枠・ドラッグの換算が同じ物を
    使う 別々に数えると、枠と絵が端数の分だけずれる
    """
    return canvas[0] / max(resolution[0], 1), canvas[1] / max(resolution[1], 1)


def is_generated(clip: Clip) -> bool:
    """絵をこちらで作るクリップか

    音声波形は素材（音声ファイル）を持つが、絵は素材から取り出すのではなく描く
    素材を持つからと映像を取り出しに行くと、音声だけの素材なので何も出ない
    """
    if clip.media_id is None:
        return True
    source = clip.source
    return (
        source is not None and source.kind == "shape" and source.params.get("shape") == "waveform"
    )


def has_outline(clip: Clip) -> bool:
    """外枠を出せるクリップか

    シーン・画面の写し取り・フィルタ・場面切り替えは、自分の絵を 1 枚の矩形として置かない
    （下の絵や入れ子の合成をそのまま使う） 枠を出すと、掴んでも枠のとおりには動かない
    直前オブジェクトの絵は下のクリップ次第で、自分の中身から大きさを出せない
    """
    if clip.scene_id is not None or clip.is_filter or clip.controls_others:
        # グループ制御とカメラ制御も自分の絵を持たない（受け持つクリップを動かす・撮るだけ）
        return False
    source = clip.source
    return source is None or source.kind not in ("framebuffer", "transition", "previous_object")


def media_pixel_size(project: Project, clip: Clip) -> tuple[int, int] | None:
    """素材の映像の、回転を当てた後の画素の大きさ 分からなければ ``None``"""
    if clip.media_id is None or is_generated(clip):
        return None
    media = project.find_media(clip.media_id)
    if media is None or not media.video_streams:
        return None
    # デコーダと同じ選び方（番号が合う物、無ければ最初の映像）
    stream = next(
        (s for s in media.video_streams if s.index == clip.stream_index),
        media.video_streams[0],
    )
    # 縦に撮った素材はデコーダが回して渡す 回す前の幅と高さで置くと縦横が入れ替わる
    if stream.rotation in (90, 270):
        return stream.height, stream.width
    return stream.width, stream.height


def transform_values(
    effect: Effect, local_frame: int, scale: float = 1.0
) -> dict[str, float | str | bool]:
    """配置のエフェクトの、その時刻の値 欠けた項目は定義の既定で埋める

    ``scale`` は画素の値（X・Y・中心）を合成の画素へ縮める割合（:func:`canvas_scale`）
    描く側（EffectProcessor）と同じく縮める 省くと設定の値そのもの（ドラッグの始めの値）
    """
    definition = registry.get(effect.kind)
    values: dict[str, float | str | bool] = {}
    if definition is None:
        return values
    for spec in definition.parameters:
        raw = effect.params.get(spec.name)
        if isinstance(spec, TrackSpec):
            # 壊れた数は描く側と同じく既定へ戻す（scaled_at）
            values[spec.name] = spec.scaled_at(
                spec.coerce(spec.default_value() if raw is None else raw), local_frame, scale
            )
        elif isinstance(spec, SelectSpec | CheckSpec):
            values[spec.name] = spec.coerce(spec.default_value() if raw is None else raw)
    return values


def clip_outline(
    project: Project,
    clip: Clip,
    frame: int,
    *,
    canvas: tuple[int, int] | None = None,
    extent: Extent | None = None,
) -> Outline | None:
    """``frame``（タイムラインのフレーム）に描いた ``clip`` の外枠 出せなければ ``None``

    ``canvas`` は合成の大きさ（画質を落としたプレビューなら小さい） 省くとプロジェクトの
    解像度 ``extent`` は生成オブジェクトの入れ物と絵の大きさで、レンダラの
    :meth:`FrameRenderer.object_extent` が返す物を渡す 素材のクリップは要らない
    """
    if not has_outline(clip):
        return None
    width, height = canvas if canvas is not None else project.settings.resolution
    local = frame - clip.timeline_start
    placed = placed_rect(project, clip, (width, height), extent)
    if placed is None:
        return None
    rect, space, offset = placed
    # 描く側（EffectProcessor.pixel_scale）と同じく横の比 1 つで縮める
    scale = canvas_scale(project.settings.resolution, (width, height))[0]
    return _follow_effects(clip, local, rect, space, offset, scale)


def placed_rect(
    project: Project, clip: Clip, canvas: tuple[int, int], extent: Extent | None
) -> tuple[Box, tuple[float, float], Point] | None:
    """エフェクトを掛ける前に絵を置いた矩形・エフェクトを掛ける入れ物の大きさ・入れ物のずれ

    どれも合成の画素 フィルタのクリップは下の絵全体（画面いっぱい）に掛けるので、
    画面そのものを置いた矩形とする（原点は画面の中央 部分フィルタの範囲の原点と同じ）
    出せなければ ``None``（生成オブジェクトで ``extent`` が無い・素材の大きさが分からない）
    """
    width, height = canvas
    if clip.is_filter:
        return (0.0, 0.0, float(width), float(height)), (float(width), float(height)), (0.0, 0.0)
    if is_generated(clip):
        if extent is None:
            return None
        box, (image_width, image_height) = extent
        if image_width > width or image_height > height:
            # 画面より大きく作った絵は、絵の大きさのバッファで配置を掛けてから中心に置く
            # （レンダラの _draw_oversized） 支点の「画面の中央」は絵の中央と重なる
            space = (float(image_width), float(image_height))
            offset = ((width - image_width) / 2.0, (height - image_height) / 2.0)
            rect = box
        else:
            placed = fit_placement(image_width, image_height, width, height)
            space = (float(width), float(height))
            offset = (0.0, 0.0)
            scale_x = placed.width / max(image_width, 1)
            scale_y = placed.height / max(image_height, 1)
            rect = (
                placed.left + box[0] * scale_x,
                placed.top + box[1] * scale_y,
                placed.left + box[2] * scale_x,
                placed.top + box[3] * scale_y,
            )
    else:
        size = media_pixel_size(project, clip)
        if size is None:
            return None
        if clip.native_size:
            project_width, project_height = project.settings.resolution
            placed_width = size[0] * width / max(project_width, 1)
            placed_height = size[1] * height / max(project_height, 1)
            left, top = (width - placed_width) / 2.0, (height - placed_height) / 2.0
        else:
            placed = fit_placement(size[0], size[1], width, height)
            left, top, placed_width, placed_height = (
                placed.left,
                placed.top,
                placed.width,
                placed.height,
            )
        space = (float(width), float(height))
        offset = (0.0, 0.0)
        rect = (left, top, left + placed_width, top + placed_height)
    return rect, space, offset


def _follow_effects(
    clip: Clip, local: int, rect: Box, space: tuple[float, float], offset: Point, scale: float
) -> Outline:
    """置いた矩形に、クリップのエフェクトの並びのうち形を動かす物を順に当てる

    ``scale`` は画素の値を合成の画素へ縮める割合 画質を落としたプレビューでは、描く側が
    X・Y や広げる量を縮めて当てる 枠だけ縮めずに当てると、掴む枠が絵から 2 倍・4 倍離れる
    """
    space_width, space_height = space
    # ここから先はシェーダと同じ向き（Y は上が正）で数える
    left, top, right, bottom = rect
    points: list[Point] = [
        (left, space_height - top),
        (right, space_height - top),
        (right, space_height - bottom),
        (left, space_height - bottom),
    ]
    # 絵が置かれた範囲（u_object 左・下・右・上） 配置では変わらず、広げるエフェクトだけが広げる
    obj = (left, space_height - bottom, right, space_height - top)
    start = obj
    # 固定の配置がまだ無ければ、足したときの既定（画面の中央）が中心になる
    pivot: Point = (space_width / 2.0, space_height / 2.0)
    approximate = False
    after_fixed = False

    gpu_effects, scripts = split_effects(clip.effects)
    if any(effect.enabled for effect in scripts):
        # スクリプトは別の道で描き、絵をどう動かすかは中身次第
        approximate = True
    for effect in gpu_effects:
        if not effect.enabled:
            continue
        definition = registry.get(effect.kind)
        if definition is None or definition.audio_process is not None:
            continue
        if effect.kind == TRANSFORM_EFFECT_KIND:
            # 既定のままの配置も通す 描く側は飛ばすが、絵は動かないので点も動かない
            # 飛ばすと、中心だけをずらした配置で拡大の中心を見失う
            values = transform_values(effect, local, scale)
            points, center, tilted = _transform(points, values, space, obj, scale)
            approximate = approximate or tilted or after_fixed
            if effect.fixed:
                pivot = center
                after_fixed = True
            continue
        if definition.is_idle(effect):
            continue
        if effect.kind == FLIP_EFFECT_KIND:
            points = _flip(points, effect, obj)
            continue
        if after_fixed:
            # 置いた後の絵に掛かる物は、形を変えるかどうかを中身から決められない
            approximate = True
        elif (
            definition.category in _SHAPING_CATEGORIES
            or definition.expands_object is not None
            or definition.turns_object
        ):
            # 置く前でも、切り抜き・領域拡張・動きの効果は絵の見える範囲や位置を変える
            # 枠は置いた矩形のままなので、ぴったりだと言わない
            approximate = True
        if definition.turns_object:
            obj = turned_object(obj, _turn_pivot(effect, obj, space, local, scale))
        if definition.expands_object is not None:
            obj = _grow(obj, definition.expands_object, effect, local, scale)

    def screen(point: Point) -> Point:
        return (point[0] + offset[0], space_height - point[1] + offset[1])

    def screen_rect(rect: Box) -> tuple[float, float, float, float]:
        low, high = screen((rect[0], rect[3])), screen((rect[2], rect[1]))
        return (low[0], low[1], high[0], high[1])

    return Outline(
        corners=(screen(points[0]), screen(points[1]), screen(points[2]), screen(points[3])),
        pivot=screen(pivot),
        approximate=approximate,
        box=screen_rect(obj),
        start=screen_rect(start),
    )


def _transform(
    points: Sequence[Point],
    values: dict[str, float | str | bool],
    space: tuple[float, float],
    obj: Box,
    scale: float = 1.0,
) -> tuple[list[Point], Point, bool]:
    """シェーダの _TRANSFORM を前向きに当てる 当てた点・拡大と回転の中心・奥行きの回転の有無

    シェーダは出力の画素から入力を逆算する（支点を引く → 回す → 縮める → 支点を足す）
    ここではその逆を順に辿る 回転は正で時計回り（画面の向き）
    """

    def number(name: str, default: float) -> float:
        value = values.get(name, default)
        return float(value) if isinstance(value, int | float) else default

    left, bottom, right, top = obj
    center = ((left + right) / 2.0, (bottom + top) / 2.0)
    # 原点は範囲の中央（EffectProcessor が origin を渡さないとき）
    origin = center
    base_x, base_y = space[0] / 2.0, space[1] / 2.0
    pivot_h = str(values.get("pivot_h", "screen"))
    pivot_v = str(values.get("pivot_v", "screen"))
    base_x = {
        "left": left,
        "right": right,
        "center": center[0],
        "origin": origin[0],
    }.get(pivot_h, base_x)
    base_y = {
        "top": top,
        "bottom": bottom,
        "middle": center[1],
        "origin": origin[1],
    }.get(pivot_v, base_y)
    anchor = (base_x + number("anchor_x", 0.0), base_y + number("anchor_y", 0.0))
    shift = (number("pos_x", 0.0), number("pos_y", 0.0))
    if values.get("move_to_pivot") is True:
        # シェーダは出力に (anchor - center) を足してから逆算する 前向きでは引く
        shift = (shift[0] - (anchor[0] - center[0]), shift[1] - (anchor[1] - center[1]))
    whole = max(number("scale", 100.0) / 100.0, 0.0001)
    scale_x = max(number("scale_x", 100.0) / 100.0, 0.0001) * whole
    scale_y = max(number("scale_y", 100.0) / 100.0, 0.0001) * whole
    angle = math.radians(number("rotation", 0.0))
    cosine, sine = math.cos(angle), math.sin(angle)

    moved: list[Point] = []
    for x, y in points:
        dx = (x - anchor[0]) * scale_x
        dy = (y - anchor[1]) * scale_y
        # 上が正の座標で時計回り
        rx = cosine * dx + sine * dy
        ry = -sine * dx + cosine * dy
        moved.append((rx + anchor[0] + shift[0], ry + anchor[1] + shift[1]))
    pivot = (anchor[0] + shift[0], anchor[1] + shift[1])
    tilted = number("rotation_x", 0.0) != 0.0 or number("rotation_y", 0.0) != 0.0
    depth = number("pos_z", 0.0)
    if values.get("move_to_pivot") is True:
        # 中心を寄せるときは中心 Z の点が奥行き 0 へ来るので、板は中心 Z だけ手前にある
        # （シェーダの depth） 寄せないときは中心 Z だけでは大きさが変わらない
        depth -= number("anchor_z", 0.0)
    if depth != 0.0 and not tilted:
        # 奥行きは置いた支点を中心に縮める（シェーダと同じ） 傾けた板は四隅の
        # 遠近がそろわないので、傾きと同じく近い形のまま返す（tilted で知らせる）
        distance = CAMERA_DISTANCE * scale
        factor = distance / max(distance + depth, 1.0)
        mid = pivot

        def shrink(point: Point) -> Point:
            return (
                mid[0] + (point[0] - mid[0]) * factor,
                mid[1] + (point[1] - mid[1]) * factor,
            )

        moved = [shrink(point) for point in moved]
        pivot = shrink(pivot)
    return moved, pivot, tilted


def _flip(points: Sequence[Point], effect: Effect, obj: Box) -> list[Point]:
    """シェーダの _FLIP と同じく、絵の置かれた範囲の中心を軸に裏返す"""
    definition = registry.get(effect.kind)
    flags = {"horizontal": False, "vertical": False}
    if definition is not None:
        for spec in definition.parameters:
            if isinstance(spec, CheckSpec) and spec.name in flags:
                raw = effect.params.get(spec.name)
                flags[spec.name] = spec.coerce(spec.default_value() if raw is None else raw)
    center_x, center_y = (obj[0] + obj[2]) / 2.0, (obj[1] + obj[3]) / 2.0
    return [
        (
            2.0 * center_x - x if flags["horizontal"] else x,
            2.0 * center_y - y if flags["vertical"] else y,
        )
        for x, y in points
    ]


def _turn_pivot(
    effect: Effect, obj: Box, space: tuple[float, float], local: int, scale: float
) -> tuple[float, float]:
    """回すエフェクトの支点（EffectProcessor._grow_object と同じ 原点は範囲の中央）"""
    definition = registry.get(effect.kind)

    def choice(name: str) -> str:
        spec = definition.spec(name) if definition is not None else None
        value = spec.coerce(effect.params.get(name)) if isinstance(spec, SelectSpec) else ""
        return value if isinstance(value, str) else ""

    def number(name: str) -> float:
        spec = definition.spec(name) if definition is not None else None
        if not isinstance(spec, TrackSpec):
            return 0.0
        raw = effect.params.get(name)
        value = spec.coerce(spec.default_value() if raw is None else raw)
        return float(spec.scaled_at(value, local, scale))

    centre = ((obj[0] + obj[2]) / 2.0, (obj[1] + obj[3]) / 2.0)
    return object_pivot(
        choice("pivot_h"),
        choice("pivot_v"),
        (number("anchor_x"), number("anchor_y")),
        obj,
        space,
        centre,
    )


def _grow(
    obj: Box, names: tuple[str, str, str, str], effect: Effect, local: int, scale: float
) -> Box:
    """入れ物を広げるエフェクトの後の範囲（EffectProcessor._grow_object と同じ）"""
    definition = registry.get(effect.kind)
    amounts: list[float] = []
    for name in names:
        spec = definition.spec(name) if definition is not None else None
        raw = effect.params.get(name)
        if isinstance(spec, TrackSpec):
            # 壊れた数は描く側（EffectProcessor）と同じく既定へ戻す（scaled_at） そのまま
            # 足すと枠が描けない座標になる
            raw_value = spec.default_value() if raw is None else raw
            amounts.append(spec.scaled_at(spec.coerce(raw_value), local, scale))
        else:
            amounts.append(0.0)
    grow_top, grow_bottom, grow_left, grow_right = amounts
    return (obj[0] - grow_left, obj[1] - grow_bottom, obj[2] + grow_right, obj[3] + grow_top)


@dataclass(frozen=True, slots=True)
class _Filming:
    """板の置き方に要る入れ物（画面の中央が原点の画面の画素） 描く側（板の置き場）と同じ分け方"""

    corners: tuple[Point, ...]
    #: 原点を選ぶ支点の入れ物 エフェクトを掛ける前
    turning: Box
    #: 反転の軸の入れ物 エフェクトを掛けた後（領域拡張で広がる） 角の範囲で裏返すと、広げた絵を
    #: 反転したときに外枠が描いた絵から広げた分だけずれる
    mirror: Box


def _centred(point: Point, view: CameraView, canvas: tuple[int, int]) -> Point:
    return (
        point[0] * max(view.width, 1.0) / canvas[0] - view.width / 2.0,
        point[1] * max(view.height, 1.0) / canvas[1] - view.height / 2.0,
    )


def _filming(flat: Outline, view: CameraView, canvas: tuple[int, int]) -> _Filming:
    def rect(box: Box) -> Box:
        x0, y0 = _centred((box[0], box[1]), view, canvas)
        x1, y1 = _centred((box[2], box[3]), view, canvas)
        return (x0, y0, x1, y1)

    corners = tuple(_centred(point, view, canvas) for point in flat.corners)
    xs = [x for x, _ in corners]
    ys = [y for _, y in corners]
    whole = (min(xs), min(ys), max(xs), max(ys))
    return _Filming(
        corners=corners,
        turning=rect(flat.start) if flat.start is not None else whole,
        mirror=rect(flat.box) if flat.box is not None else whole,
    )


def camera_map(
    flat: Outline,
    placing: Sequence[Effect],
    local_frame: int,
    view: CameraView,
    canvas: tuple[int, int],
    facing: str = "standard",
) -> PlaneMap:
    """固定の変形を外して描いた絵の画素から、カメラ制御で撮った先の画素への写し

    引数は :func:`seen_by_camera` と同じ 四隅の行き先から作ると、隅が 1 つでもカメラの後ろへ
    回った時に、見えている中の物まで写せなくなる 置き方（描く側と同じ
    :func:`~sashimono.engine.camera3d.placed_points`）とカメラから直に作る
    """
    film = _filming(flat, view, canvas)
    # 向かせる時の中心は初めの 4 つから決まるので、四隅の後ろへ板の原点と右・下の 1 画素を足す
    placed = placed_points(
        [(x, y, 0.0) for x, y in (*film.corners, (0.0, 0.0), (1.0, 0.0), (0.0, 1.0))],
        placing,
        local_frame,
        film.turning,
        film.mirror,
        facing=facing,
        view=view,
    )
    origin, right, down = placed[4:7]
    # 板の上の点（画面の中央が原点の画面の画素）→ 空間 → カメラの右・下・前 → 合成の画素
    plane = np.eye(4)[:, [0, 1, 3]]
    plane[:3, 0], plane[:3, 1], plane[:3, 2] = right - origin, down - origin, origin
    ahead = (view.view_matrix() @ plane)[:3]
    scale_x, scale_y = canvas[0] / max(view.width, 1.0), canvas[1] / max(view.height, 1.0)
    lens = np.array(
        [
            [view.focal * scale_x, 0.0, view.width / 2.0 * scale_x],
            [0.0, view.focal * scale_y, view.height / 2.0 * scale_y],
            [0.0, 0.0, 1.0],
        ]
    )
    centre = np.array(
        [
            [1.0 / scale_x, 0.0, -view.width / 2.0],
            [0.0, 1.0 / scale_y, -view.height / 2.0],
            [0.0, 0.0, 1.0],
        ]
    )
    return PlaneMap.seen(lens @ ahead @ centre, view.near)


def seen_by_camera(
    flat: Outline,
    placing: Sequence[Effect],
    local_frame: int,
    view: CameraView,
    canvas: tuple[int, int],
    facing: str = "standard",
) -> Outline | None:
    """カメラ制御で撮ったクリップの外枠（#592）

    ``flat`` は固定の変形を外して描いた外枠（合成の画素） 描く側（板の置き場）と同じ置き方で
    3D に置き、カメラから写した所を返す（:func:`camera_map`） ``facing`` はカメラ制御オプションの
    向き カメラの後ろへ回った隅があれば出さない（画面の外の無限遠へ伸びる） 掴んで動かすのは
    クリップ自身の配置で、枠と指の動きは合わないので点線（``approximate``）にする
    """
    seen = camera_map(flat, placing, local_frame, view, canvas, facing)
    first, second, third, fourth = (seen.apply(corner) for corner in flat.corners)
    if first is None or second is None or third is None or fourth is None:
        return None
    film = _filming(flat, view, canvas)
    # 支点は固定の変形の物（拡大と回転が掛かる中心） 固定の変形が無ければ置く前の絵の支点
    # flat.pivot は固定の変形を外して求めた点で、固定の変形の支点ではない
    anchor = plane_pivot(placing, local_frame, film.turning, film.mirror)
    if anchor is None:
        if flat.pivot is not None:
            anchor = (*_centred(flat.pivot, view, canvas), 0.0)
        else:
            box = film.turning
            anchor = ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0, 0.0)
    # 支点は板の外（奥行き）にも置けるので、板の写しでは写せない
    placed = placed_points(
        [*((x, y, 0.0) for x, y in film.corners), anchor],
        placing,
        local_frame,
        film.turning,
        film.mirror,
        facing=facing,
        view=view,
    )[4]
    # 支点だけを写せない（支点の奥行きだけがカメラの後ろ 固定の変形の anchor_z を大きく引いた
    # 板など）時は、外枠と選ぶ判定は残し、支点だけを無しにする まとめて出さないと、板は見えて
    # いるのに選べない（#653 の CodeRabbit）
    at = view.project((float(placed[0]), float(placed[1]), float(placed[2])))
    pivot = (
        None
        if at is None
        else (at[0] * canvas[0] / max(view.width, 1.0), at[1] * canvas[1] / max(view.height, 1.0))
    )
    return Outline(corners=(first, second, third, fourth), pivot=pivot, approximate=True)
