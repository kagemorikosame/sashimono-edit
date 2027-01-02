"""プロジェクトの 1 フレームを合成する

プレビューも書き出しもここを通る 同じ経路を使うことで「プレビューでは出るのに
書き出すと出ない」が構造的に起きない
"""

from __future__ import annotations

import itertools
import logging
import math
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
from OpenGL import GL
from OpenGL.error import GLError
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from sashimono.compat.aviutl.catalog import ScriptCatalog
from sashimono.compat.aviutl.embedded import has_embedded
from sashimono.compat.aviutl.objapi import DrawCall
from sashimono.compat.aviutl.report import (
    drawing_elsewhen,
    field_lua_origin,
    global_report,
    start_field_lua_origin,
)
from sashimono.compat.aviutl.snapshot import ScriptSnapshot
from sashimono.core.commands.fixed import PICTURE_FIXED
from sashimono.core.model import (
    AnimatedValue,
    Blending,
    Clip,
    ClipId,
    Effect,
    GeneratedSource,
    MediaId,
    MediaItem,
    ParamValue,
    Project,
    Timeline,
    Track,
    TrackId,
    applied_groups,
    camera_reaches,
    composites,
    group_as_one,
    group_reaches,
)
from sashimono.core.projection import MAX_SCENE_DEPTH
from sashimono.core.relink import moved_media
from sashimono.core.timebase import FrameRate, seconds_to_frame
from sashimono.effects.definition import registry
from sashimono.effects.easing import ease
from sashimono.effects.retouch import OFFSCREEN_KIND
from sashimono.effects.scenery import (
    at_full_opacity,
    is_drawing,
    is_light,
    is_scenery,
    with_scenery,
)
from sashimono.effects.sources import CAMERA, PREVIOUS_OBJECT, PROPS_KIND
from sashimono.effects.space import CAMERA_OPTION, MATERIAL
from sashimono.engine.audio_shapes import spectrum_window
from sashimono.engine.cache.proxy import ProxyStore
from sashimono.engine.camera3d import (
    CameraView,
    camera_view,
    flat_effects,
    plane_option,
    plane_pose,
)
from sashimono.engine.decode import AudioDecoder, ProbeError, VideoDecoder
from sashimono.engine.decode.image import read_image_data
from sashimono.engine.gpu import (
    IDENTITY,
    OFF_SCREEN,
    BlendMode,
    Compositor,
    Corners,
    EffectProcessor,
    Framebuffer,
    GLScope,
    OffscreenGLContext,
    Placement,
    ShaderError,
    Texture,
    Transform,
    fit_placement,
)
from sashimono.engine.gpu.projection import homography, project
from sashimono.engine.lighting import gloss_of, scene_bloom, scene_lighting
from sashimono.engine.motion_shapes import TrailPaths
from sashimono.engine.render.backdrop import BLACK, CHECKER_ROWS, Backdrop
from sashimono.engine.render.camera import CameraStage, StageMark, screen_box
from sashimono.engine.render.groups import grouped
from sashimono.engine.render.invalidate import image_paths
from sashimono.engine.render.moving_text import MAX_SPRITE_SCREENS, Sprite, SpriteShelf, spot_of
from sashimono.engine.render.outline import canvas_scale, is_generated, media_pixel_size
from sashimono.engine.render.script_bake import BAKE_CANVAS_LIMIT, ScriptEffectBaker
from sashimono.engine.render.script_shader import ScriptShaderRunner
from sashimono.engine.render.scripts import (
    ScriptStage,
    has_lua_script,
    is_scene_change,
    is_scripted_kind,
    requested_effects,
    scene_change_progress,
    script_catalog,
    script_effects,
    split_effects,
    text_font,
)
from sashimono.engine.shapes3d import (
    Model,
    ModelStore,
    props_vertices,
    read_model_texture,
    shape_of,
    shape_vertices,
    solid_kind,
    stands_in_3d,
)
from sashimono.engine.sources import (
    MAX_CANVAS,
    Frame,
    StrokeEffects,
    corner_points_centred,
    has_stroke_effects,
    render_source_framed,
    source_canvas,
    source_position,
    text_sprite_canvas,
)

__all__ = ["FrameRenderer", "RenderQuality"]

_log = logging.getLogger(__name__)


#: RGBA の 4 バイトをリトルエンディアンの 32bit 1 つとして読んだとき、α が 1 以上なら
#: この値以上になる（α が一番上の桁に来る） 並びの向きを型に書いてあるので、機械の
#: 向きに関係なく同じ値になる
_INKED = 1 << 24

#: 色の付いた範囲（画素、左・上・右・下 どれも整数）
_Box = tuple[int, int, int, int]


def _packed(image: np.ndarray) -> np.ndarray | None:
    """RGBA uint8 の絵を、1 画素 1 つの 32bit の 2 次元配列として見る 写しは作らない

    見られない並び（uint8 でない・4 つ組でない・1 画素の中が飛び飛び）は ``None``
    """
    if image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 4:
        return None
    if image.strides[2] != 1 or image.strides[1] != 4:
        return None
    try:
        return image.view(np.dtype("<u4"))[..., 0]
    except ValueError:
        return None


def _content_box(image: np.ndarray) -> _Box | None:
    """絵の中で色が付いている範囲（画素、左・上・右・下） 何も無ければ ``None``

    テキストや図形は画面と同じ大きさの絵で届く 角丸や中心基準の動きは、この範囲を
    絵の大きさとして扱わないと、画面の角や画面の中央を基準にしてしまう

    エフェクトを積んだクリップは描くたびにここを通るので、絵の全体を α だけ飛び飛びに
    読む素直な書き方では 4K で 1 枚 10ms 掛かっていた（Issue #128 3 枚重ねで 30ms）
    答えは素直な書き方と同じまま、読む量を減らす

    - 縁の 1 周を先に見る 上と下の行に色があれば上下は絵の端、左と右の列に色が
      あれば左右は絵の端と決まり、その向きは探さなくてよい 動画のような不透明な絵は
      4 辺とも決まってここで終わる（4K で 0.02ms）
    - 決まらない向きは全体を読むしかない 色の無い画素がどこにあっても答えが変わりうる
      1 画素を 32bit 1 つとして読み、行ごとの最大で色のある行を探してから、その行の間
      だけで列を探す α を 1 バイトずつ飛び飛びに読むより 3〜8 倍速い
    """
    alpha = image[..., 3]
    height, width = int(alpha.shape[0]), int(alpha.shape[1])
    if height == 0 or width == 0:
        return None
    rows_known = bool(alpha[0].any() and alpha[-1].any())
    columns_known = bool(alpha[:, 0].any() and alpha[:, -1].any())
    if rows_known and columns_known:
        return 0, 0, width, height
    pixels = _packed(image)
    if rows_known:
        top, bottom = 0, height
    else:
        if pixels is None:
            rows = np.flatnonzero(alpha.any(axis=1))
        else:
            rows = np.flatnonzero(pixels.max(axis=1) >= _INKED)
        if rows.size == 0:
            return None
        top, bottom = int(rows[0]), int(rows[-1]) + 1
    if columns_known:
        return 0, top, width, bottom
    # 色のある行はどれも top から bottom の間にあるので、列はその間だけ見れば足りる
    if pixels is None:
        columns = np.flatnonzero(alpha[top:bottom].any(axis=0))
    else:
        columns = np.flatnonzero(pixels[top:bottom].max(axis=0) >= _INKED)
    return int(columns[0]), top, int(columns[-1]) + 1, bottom


def _object_box(image: np.ndarray, framed: Frame | None = None) -> Frame | None:
    """オブジェクトの入れ物（画素、左・上・右・下）

    ふつうは色の付いた範囲 文字の枠を持つテキスト（AviUtl2 の組み方）は、その枠と
    色の付いた範囲を合わせた範囲にする AviUtl2 のテキストの入れ物は送り幅 x 行の高さの
    枠で、字の形より上下左右に 20 画素ほど広い 字の形で代わりにすると、画像合成が出る
    範囲・万華鏡の中心・分割したマスの動く量がその分ずれる 字が枠からはみ出すとき
    （斜体の張り出しや縁取り）に切れないよう、色の付いた範囲も含める
    """
    return _merged_box(_content_box(image), framed)


def _merged_box(box: _Box | None, framed: Frame | None) -> Frame | None:
    """色の付いた範囲と文字の枠を合わせた入れ物 決め方は :func:`_object_box`"""
    if framed is None:
        return None if box is None else (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    if box is None:
        return framed
    return (
        min(framed[0], box[0]),
        min(framed[1], box[1]),
        max(framed[2], box[2]),
        max(framed[3], box[3]),
    )


@dataclass(slots=True)
class _CameraScreen:
    """カメラ制御で撮っている間の、それまでに撮った絵を重ねた画面を作る物（:meth:`_draw_camera`）"""

    #: 板を ``upto`` 枚まで撮って、カメラより下の絵の上へ重ねた画面を作る 2 つ目は置き場の役目
    make: Callable[[StageMark, str], Compositor]
    #: 今までに撮った板と立体の数
    count: Callable[[], StageMark]
    #: 撮った絵ごとの、撮る前の板と立体の数 直前オブジェクトが描き直すときに同じ画面を作る
    marks: dict[ClipId, StageMark] = field(default_factory=dict)


def _split_at_filters(
    visible: Sequence[tuple[int, Track, Clip]], camera: int, shots: Sequence[_Shot]
) -> tuple[list[_Shot], dict[int, list[_Shot]]]:
    """カメラ制御（並びの位置 ``camera``）が撮る物を、間にあるフィルタと場面切り替えで分ける

    返すのは、すぐ撮る物と、境の位置ごとの「その境を描いた後に撮る物」
    フィルタは下に重ねた絵へ掛かる 撮る物を 1 枚にまとめて重ねてからフィルタを描くと、
    フィルタより上の物にまで掛かる（赤・反転・緑で緑まで反転する） 場面切り替えも下に重ねた
    絵を後の場面として取り込むので、上の物を先に重ねると切り替えで動いたり消えたりする
    1 枚にまとめるグループが受け持つフィルタは境にしない グループの板の中で掛かり、外の重ねでは
    描かれない（境にすると、その上の物を撮る時が来ずに消える）
    """
    inside = {member.id for shot in shots for member in shot.members}
    filters = [
        position
        for position, (_, track, clip) in enumerate(visible)
        if position > camera
        and track.id not in inside
        and (clip.is_filter or (clip.source is not None and clip.source.kind == "transition"))
    ]
    if not filters:
        return list(shots), {}
    positions = {track.id: position for position, (_, track, _) in enumerate(visible)}
    now: list[_Shot] = []
    later: dict[int, list[_Shot]] = {}
    for shot in shots:
        at = positions.get(shot.track.id, camera)
        after = max((position for position in filters if position < at), default=None)
        if after is None:
            now.append(shot)
        else:
            later.setdefault(after, []).append(shot)
    return now, later


def _placed_bounds(
    box: tuple[float, float, float, float] | None,
    image: np.ndarray | None,
    placement: Placement,
    image_width: int = 0,
    image_height: int = 0,
) -> tuple[float, float, float, float] | None:
    """絵の中の範囲を、置いた先（画面の画素）の範囲へ写す"""
    if box is None:
        return None
    if image is not None:
        image_height, image_width = int(image.shape[0]), int(image.shape[1])
    scale_x = placement.width / max(image_width, 1)
    scale_y = placement.height / max(image_height, 1)
    left, top, right, bottom = box
    return (
        placement.left + left * scale_x,
        placement.top + top * scale_y,
        placement.left + right * scale_x,
        placement.top + bottom * scale_y,
    )


#: はみ出した素材を通すバッファの一辺の上限（画素） エフェクトの係は RGBA16F のバッファを
#: 何枚も持つ 一辺 12000 の画像を画素で置くと 1 枚で 1GB を超え、GPU のメモリが尽きる
#: 焼き込みの作業場（:data:`~sashimono.engine.render.script_bake.BAKE_CANVAS_LIMIT`）と同じ値
#: 8K の動画（7680）は超えるので前の道（画面の大きさで切ってから掛ける）で描く
SPILL_LIMIT = BAKE_CANVAS_LIMIT


def _spilling_buffer(
    placement: Placement, screen_width: int, screen_height: int, limit: int = SPILL_LIMIT
) -> tuple[int, int] | None:
    """画面からはみ出して置いた絵を、はみ出した所ごと収めるバッファの大きさ 収まれば ``None``

    画面との差を偶数にそろえる 奇数だと画面の中心へ半画素ずれて重なり、絵が 1 画素ぼける
    一辺が ``limit`` を超える大きさは作らず ``None``（画面の大きさで切ってから掛ける前の道） 作ると
    GPU のメモリが尽きるか、作れずにフレームごと描けなくなる
    """
    spill_x = math.ceil(placement.width - screen_width - 1e-6)
    spill_y = math.ceil(placement.height - screen_height - 1e-6)
    if spill_x <= 0 and spill_y <= 0:
        return None
    size = (
        screen_width + max(0, spill_x + spill_x % 2),
        screen_height + max(0, spill_y + spill_y % 2),
    )
    return size if max(size) <= limit else None


def _object_sized(image: np.ndarray, found: Frame | None) -> tuple[np.ndarray, tuple[float, float]]:
    """入れ物 ``found``（:func:`_object_box`）だけを切り出した絵と、画面の中心からのずれ
    （画素、Y は下が正） 入れ物が無ければ元の絵

    AviUtl のスクリプトは ``obj.w`` ``obj.h`` をオブジェクト自身の大きさとして読む
    画面と同じ大きさの絵を渡すと、画面の幅で位置を計算してしまう

    入れ物は呼ぶ側で求めて渡す 作った絵の入れ物はレンダラが覚えているので、
    ここで探し直すと毎フレーム絵の全体を読むことになる（Issue #128）
    """
    if found is None:
        return image, (0.0, 0.0)
    height, width = int(image.shape[0]), int(image.shape[1])
    # 枠は小数で届く 内側へ丸めると枠の端の字が欠けるので外側へ広げ、絵の中に収める
    left = max(0, math.floor(found[0]))
    top = max(0, math.floor(found[1]))
    right = min(width, math.ceil(found[2]))
    bottom = min(height, math.ceil(found[3]))
    if right <= left or bottom <= top:
        return image, (0.0, 0.0)
    if (left, top, right, bottom) == (0, 0, width, height):
        return image, (0.0, 0.0)
    offset = ((left + right) / 2.0 - width / 2.0, (top + bottom) / 2.0 - height / 2.0)
    return image[top:bottom, left:right], offset


def _resized(image: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """RGBA uint8 の絵を ``size``（幅, 高さ）へ引き伸ばす 画質を落とした合成の絵を、
    スクリプトへ画面の画素の絵として渡すため（:meth:`FrameRenderer._draw_scripted`）

    滑らかには伸ばさず、升目を並べるだけにする スクリプトの後で同じ所へ縮め戻すので、
    分母の升目がそろっていれば元の画素へそのまま戻る 滑らかに伸ばすと、行きと帰りで
    2 回補間され、絵に何もしないスクリプトでも下の絵がぼける
    """
    height, width = int(image.shape[0]), int(image.shape[1])
    data = np.ascontiguousarray(image, dtype=np.uint8)
    source = QImage(data.tobytes(), width, height, width * 4, QImage.Format.Format_RGBA8888)
    scaled = source.scaled(
        max(1, size[0]),
        max(1, size[1]),
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.FastTransformation,
    ).convertToFormat(QImage.Format.Format_RGBA8888)
    stride = scaled.bytesPerLine()
    raw = np.frombuffer(scaled.constBits(), dtype=np.uint8, count=stride * scaled.height())
    rows = raw.reshape(scaled.height(), stride)[:, : scaled.width() * 4]
    return rows.reshape(scaled.height(), scaled.width(), 4).copy()


def _as_corners(points: tuple[tuple[float, float], ...] | None) -> Corners | None:
    """4 点の組を四隅の型へ 数が合わなければ ``None``"""
    if points is None or len(points) != 4:
        return None
    return (points[0], points[1], points[2], points[3])


#: シーンの入れ子の深さの上限は :data:`sashimono.core.projection.MAX_SCENE_DEPTH` を使う
#: 循環はコマンドとファイルの読み込みで止めてあるが、深く積んだだけでも描画の手間が掛け算で
#: 増える 画面の外から来た壊れたプロジェクトで固まらないための最後の歯止め 欄の Lua が走る所を
#: 数える所（:mod:`sashimono.ai.field_lua`）も同じ値で降りる 別々に持つと、数えない深さで走る

#: 同時に開いておくデコーダの上限 素材ごとにコンテナとスレッドを抱えるので、
#: 際限なく開くとファイルハンドルとメモリを食い潰す
MAX_OPEN_DECODERS = 8

#: 作った絵を覚えておくクリップの数 1 枚で画面 1 枚ぶんのメモリを使う
#: 画面より大きく作った絵（はみ出す図形やテキスト）は、画面何枚ぶんかで数える（:func:`_make_room`）
MAX_GENERATED_CACHE = 48


def _make_room(cache: OrderedDict[ClipId, _Made], image: np.ndarray, screen_bytes: int) -> None:
    """``image`` を覚える前に、古い絵から捨てて画面 :data:`MAX_GENERATED_CACHE` 枚ぶんに収める

    数ではなく大きさで数える 画面より大きい絵は 1 枚で画面の何倍にもなり（一辺 8192 まで
    広げると 256MB）、数だけで数えると長いテロップを並べたタイムラインでメモリを食い潰す
    画面と同じ大きさ以下の絵は 1 枚で 1 つ分なので、今までと同じ数だけ覚える
    入れ替える絵は呼ぶ側が先に外しておく（入れ替えでは関係ないクリップの絵を捨てない）
    """

    def weight(picture: np.ndarray) -> int:
        return max(1, -(-int(picture.nbytes) // max(1, screen_bytes)))

    used = sum(weight(made.image) for made in cache.values())
    needed = weight(image)
    while cache and used + needed > MAX_GENERATED_CACHE:
        _, dropped = cache.popitem(last=False)
        used -= weight(dropped.image)


#: レイヤーごとの並列デコードに使うスレッドの数の既定 1 なら並べない
#: PyAV のデコードは GIL を解放するので、別の素材どうしなら本当に重なる
#: （1080p 3 枚重ねで 1.80 倍、4K 2 枚重ねで 1.50 倍 ``tools/bench_export.py``）
DEFAULT_DECODE_THREADS = 4

#: 並列デコードのスレッド数として受け付ける上限 デコーダ 1 つが
#: :data:`MAX_OPEN_DECODERS` 本までしか開かないので、それを超えて並べても相手がいない
MAX_DECODE_THREADS = MAX_OPEN_DECODERS

#: デコーダ 1 つを指す鍵（素材とストリーム番号） 先読みはこの鍵ごとに 1 本だけ走らせる
#: 同じデコーダを 2 スレッドから触ると、コンテナの位置が食い違って絵が壊れる
_DecodeKey = tuple[MediaId, int]


#: 値が止まっていても時計で絵が変わる図形
#: 星空は粒が時間で流れ、移動軌跡は線が時間で伸びる（固定速度） 載せ忘れると、
#: 最初のフレームの絵を覚えたまま使い回して、止まった星空になる
_CLOCK_SHAPES = frozenset({"concentration", "starfield", "motion_trail", "waveform"})


#: 絵をこちらで作るクリップか 外枠の計算（:mod:`sashimono.engine.render.outline`）と
#: 同じ物を使う 別々に持つと、枠の置き方と描く置き方が食い違う
_is_generated = is_generated


#: 画面より大きな板の絵を縮めて描き直す下限 これより大きな物は端が切れたまま板にする
_SMALLEST_PLANE = 1.0 / 8.0


def _shrunk(scale: float) -> Effect:
    """画面の中央を支点に ``scale`` 倍へ縮める変形（板の絵を合成先へ収めるため）"""
    definition = registry.get("transform")
    params = definition.default_params() if definition is not None else {}
    params["scale"] = AnimatedValue(scale * 100.0)
    # 固定の欄にする 部分フィルタは固定の欄の手前で範囲を閉じる ふつうの効果にすると範囲の
    # 中でだけ縮み、範囲の外の絵は画面の端で切れたまま板になる
    return Effect(kind="transform", params=params, fixed=True)


def _fitting_shrink(layer: Compositor, box: _Box, shrink: float) -> float:
    """``shrink`` 倍で描いて端に掛からなかった中身（``box``）が、ちょうど収まる倍率

    縮める変形は画面の中央を支点にするので、中央から各辺までの長さは倍率に比例する
    """
    centre_x, centre_y = layer.width / 2.0, layer.height / 2.0
    left, top, right, bottom = box
    reach = max(
        (centre_x - left) / centre_x,
        (right - centre_x) / centre_x,
        (centre_y - top) / centre_y,
        (bottom - centre_y) / centre_y,
        1e-6,
    )
    return min(shrink / reach, 1.0)


def _reaches_layer(layer: Compositor, box: _Box) -> bool:
    """描いた絵（中身の範囲 ``box``）が合成先の端に掛かったか（切れているかもしれない）"""
    left, top, right, bottom = box
    return left <= 0 or top <= 0 or right >= layer.width or bottom >= layer.height


def _source_time(clip: Clip, media: MediaItem, frame: int, rate: FrameRate) -> Fraction:
    """``clip`` を ``frame`` に描くとき、素材のどの時刻を読むか

    先読みと本番で同じ式を使う ずれると先読みが当たらず、並べた意味が消える
    絵を止めたクリップ（:attr:`Clip.hold_at`）は止めた時刻より先を読まない 先読みも
    同じ時刻を頼むので、止めた後の時刻をデコードしに行かず、デコーダも同じ位置に
    留まって読み直さない
    """
    if media.is_still:
        # 静止画は時間を持たない 常に先頭を返す
        return Fraction(0)
    return clip.picture_time(frame - clip.timeline_start, rate)


#: 音声波形の音を読むデコーダの鍵 素材の道・音声ストリームの番号・読むレート
WaveformKey = tuple[Path, int, int]

#: 音声波形の音を、時刻のどれだけ前から読み始めるか（サンプル 読んだ後で捨てる）
#: 理由は :meth:`FrameRenderer._waveform_audio` に書いた
_WAVEFORM_PREROLL = 512


def _waveform_key(project: Project, clip: Clip, source: GeneratedSource) -> WaveformKey | None:
    """このクリップの音声波形が読む音の鍵 読む音が無ければ ``None``"""
    path: Path | None = None
    if clip.media_id is not None:
        media = project.find_media(clip.media_id)
        if media is not None:
            path = Path(media.path)
    if path is None:
        written = source.params.get("audio_path")
        if isinstance(written, str) and written:
            path = Path(written)
    if path is None:
        return None
    return path, clip.stream_index, project.settings.sample_rate


#: 覚えておく絵の鍵のうち、音声波形が読む音（``WaveformKey``）が入る位置
#: 末尾（設定の指紋）の 1 つ前に置く 先頭から数えると、途中に項目を足したときに
#: 別の項目を読んで判定が崩れる
_HEARD_AT = -2


def _hears(key: object) -> bool:
    """覚えておいた絵が、音声波形のものか（鍵のその位置に読む音が入っている）"""
    return isinstance(key, tuple) and len(key) >= 2 and key[_HEARD_AT] is not None


def _waveform_keys(project: Project) -> set[WaveformKey]:
    """プロジェクトの音声波形が読む音の鍵をすべて 入れ子のシーンの中も見る"""
    keys: set[WaveformKey] = set()
    for timeline in (project.timeline, *(scene.timeline for scene in project.scenes)):
        for track in timeline.tracks:
            for clip in track.clips:
                source = clip.source
                if source is None or source.params.get("shape") != "waveform":
                    continue
                key = _waveform_key(project, clip, source)
                if key is not None:
                    keys.add(key)
    return keys


def _varies_over_time(source: GeneratedSource) -> bool:
    """フレームごとに絵が変わる生成オブジェクトか

    キーフレームの付いた値、埋め込んだ Lua、時間を数えるタイマー、集中線の
    切り替えのように時計を見るものは、毎フレーム作り直す
    """
    for value in source.params.values():
        if isinstance(value, AnimatedValue) and value.is_animated:
            return True
    # 縁取りの層の値と、層に掛けたエフェクトの値も見る 層に掛けられるのは時刻で変わらない
    # エフェクトだけ（:data:`~sashimono.effects.strokes.STROKE_EFFECT_KINDS`）なので、
    # キーフレームが無ければ同じ絵のまま
    for stroke in source.strokes:
        for value in (
            *stroke.params.values(),
            *(v for effect in stroke.effects for v in effect.params.values()),
        ):
            if isinstance(value, AnimatedValue) and value.is_animated:
                return True
    if source.params.get("timer_format"):
        return True
    if source.params.get("shape") in _CLOCK_SHAPES:
        return True
    text = source.params.get("text")
    return isinstance(text, str) and has_embedded(text)


#: テキストの設定の位置 動いても字の形は変わらず、置く所だけが変わる
_POSITION = ("pos_x", "pos_y")


def _still_text(source: GeneratedSource) -> GeneratedSource | None:
    """位置だけが動くテキストなら、位置を 0 に止めたテキスト それ以外は ``None``（#295）

    止めても時間で変わる物（大きさや文字送りのキーフレーム・タイマー・縁取りの層の値）は
    字の形そのものが変わるので、今までどおりフレームごとに作り直す 位置の止まった
    テキストも今までの道で描く（1 枚を覚えて使い回しているので、置き直すまでもない）
    """
    if source.kind != "text":
        return None
    moving = False
    for name in _POSITION:
        value = source.params.get(name)
        moving |= isinstance(value, AnimatedValue) and value.is_animated
    if not moving:
        return None
    still = replace(
        source, params={**source.params, **{name: AnimatedValue(0.0) for name in _POSITION}}
    )
    return None if _varies_over_time(still) else still


def _fingerprint(params: dict[str, ParamValue]) -> tuple[tuple[str, str], ...]:
    """生成オブジェクトの設定の指紋 値が同じなら同じ絵になる

    アニメーションの値も丸ごと文字にする キーフレームの有無で分けると、
    動く値を持つクリップの絵を毎フレーム作り直すことになる（フレームは鍵の別の項目）
    """
    return tuple(sorted((name, repr(value)) for name, value in params.items()))


@dataclass(frozen=True, slots=True)
class RenderQuality:
    """プレビューの解像度を落として再生を軽くするための設定

    ``divisor`` が 2 なら縦横半分 合成そのものが軽くなるので、重いタイムラインでも
    実時間再生を維持できる 書き出しでは常に 1 を使う
    """

    divisor: int = 1

    def __post_init__(self) -> None:
        if self.divisor < 1:
            raise ValueError(f"分母は 1 以上必要: {self.divisor}")

    def apply(self, width: int, height: int) -> tuple[int, int]:
        return max(1, width // self.divisor), max(1, height // self.divisor)


FULL_QUALITY = RenderQuality(1)


@dataclass(frozen=True, slots=True)
class _Shot:
    """カメラ制御が板にする物 1 つ（:meth:`FrameRenderer._camera_targets`）"""

    track: Track
    clip: Clip
    #: 1 枚にまとめるグループ制御が受け持つトラック（グループごと 1 枚の板にする）
    members: tuple[Track, ...]
    #: 切り抜く形にする、並びのすぐ下の物（``clip_to_below`` のときだけ）
    below: tuple[Track, Clip] | None


#: 丸める前の入れ物を要る効果（種類と効き方） AviUtl2 と同じエッジ抽出は、縁の画素を絵が
#: どれだけ覆うかで不透明度を割り戻してから境を読む
_EXACT_KINDS: frozenset[tuple[str, str]] = frozenset({("edge_detect", "aviutl")})

#: 丸める前の入れ物を覚えておく本数
_EXACT_LIMIT = 64


def _touches_edge(box: _Box, image: np.ndarray) -> bool:
    """色の付いた範囲が絵の 4 辺のどれかに触れているか"""
    height, width = int(image.shape[0]), int(image.shape[1])
    return box[0] <= 0 or box[1] <= 0 or box[2] >= width or box[3] >= height


def _text_of(source: GeneratedSource) -> str | None:
    """テキストの本文（埋め込みの Lua を走らせた後の物） テキストでなければ ``None``"""
    text = source.params.get("text") if source.kind == "text" else None
    return text if isinstance(text, str) else None


def _needs_exact(effect: Effect) -> bool:
    """丸める前の入れ物を要る効果か（:data:`_EXACT_KINDS`）"""
    manner = effect.params.get("manner")
    return effect.enabled and isinstance(manner, str) and (effect.kind, manner) in _EXACT_KINDS


#: 作った絵の番号（:attr:`_Made.serial`）
_MADE_SERIALS = itertools.count(1)


@dataclass(slots=True)
class _Made:
    """作って覚えた絵 1 枚ぶん（:meth:`FrameRenderer._generate`）"""

    #: 同じ絵になるかを見分ける鍵（設定・大きさ・フレームなど）
    key: object
    image: np.ndarray
    #: 文字の枠（AviUtl2 の組み方のテキストだけが持つ :func:`_object_box`）
    framed: Frame | None
    #: 色の付いた範囲（:func:`_content_box`） 要るまで探さないので、探したかは
    #: :attr:`scanned` で見る 動かない字幕や図形は同じ絵を毎フレーム描くのに、
    #: エフェクトを積むと範囲を毎回全体から探していた（1080p の図形 20 本で 1 フレーム
    #: 48ms Issue #128） 絵と同じ所に持つので、絵が作り直されれば一緒に消える
    box: _Box | None = None
    scanned: bool = False
    #: 位置だけが動くテキスト（:meth:`FrameRenderer._moving_text`）で、字の絵を置いた所
    #: （左, 上, 幅, 高さ） 次のコマはこの所だけを消して絵を使い回す それ以外の絵は ``None``
    sprite_at: tuple[int, int, int, int] | None = None
    #: 描いた本文（埋め込みの Lua を走らせた後） 丸める前の入れ物を測る絵
    #: （:meth:`FrameRenderer._exact_box`）は Lua を走らせ直さずこれを使う
    #: テキストでなければ ``None``
    text: str | None = None
    #: 作った順の番号 丸める前の入れ物の覚え（:meth:`FrameRenderer._exact_box`）の鍵
    #: 鍵（設定とフレーム）が同じでも、作り直した絵（音声の素材を復旧した波形など）は別の番号に
    #: なり、前の絵で測った範囲を使い続けない
    serial: int = field(default_factory=lambda: next(_MADE_SERIALS))


#: :func:`_clip_to_cut` の答え 範囲が切り出した所を丸ごと含む（板の四隅のままでよい）
_WHOLE_CUT = (0.0, 0.0, 0.0, 0.0)

#: :func:`_clip_to_cut` の答え 範囲と切り出した所が重ならない（板に何も描いていない）
#: :data:`_WHOLE_CUT` と違う値にする 同じ値の組は 1 つの物にまとめられ、``is`` で見分けられない
_NO_OVERLAP = (0.0, 0.0, -1.0, -1.0)

#: :meth:`FrameRenderer._moved_corners` の答え 板に何も描いていないと分かっている
#: 範囲が分からない（``None``）とは分ける 分からないときは縁を画面全体にするので、何も無い画面を
#: 板の中と見て、後ろの透明度の反転が白ではなく黒で不透明にする
_NOTHING_DRAWN: tuple[tuple[float, float], ...] = ()


def _clip_to_cut(
    cut: tuple[tuple[float, float], ...], extent: tuple[float, float, float, float]
) -> tuple[float, float, float, float] | None:
    """動いた後の範囲（左・上・右・下）と切り出した所（四隅）を重ねた範囲

    切り出した所が軸に沿った四角なら重ねた四角 斜めの切り出しは重ねた所が四角にならないので、
    範囲が切り出した所を丸ごと含むときだけ :data:`_WHOLE_CUT`（板の四隅のまま）を返す
    重ならなければ :data:`_NO_OVERLAP` 斜めの切り出しを一部だけ含むときは ``None``
    （重ねた所は :func:`_cut_polygon` で多角形として求める）
    """
    left, top, right, bottom = extent
    xs = sorted({round(x, 6) for x, _ in cut})
    ys = sorted({round(y, 6) for _, y in cut})
    low_x, high_x = min(x for x, _ in cut), max(x for x, _ in cut)
    low_y, high_y = min(y for _, y in cut), max(y for _, y in cut)
    if len(xs) <= 2 and len(ys) <= 2:
        left, right = max(left, low_x), min(right, high_x)
        top, bottom = max(top, low_y), min(bottom, high_y)
        if left >= right or top >= bottom:
            return _NO_OVERLAP
        return (left, top, right, bottom)
    if left <= low_x and right >= high_x and top <= low_y and bottom >= high_y:
        return _WHOLE_CUT
    if right <= low_x or left >= high_x or bottom <= low_y or top >= high_y:
        return _NO_OVERLAP
    return None


def _cut_polygon(
    cut: tuple[tuple[float, float], ...], extent: tuple[float, float, float, float]
) -> list[tuple[float, float]]:
    """斜めの切り出し（凸の四角）と範囲（左・上・右・下）を重ねた多角形 頂点は最大 8 つ

    四隅の口（板の四隅と描く係）は 4 点しか持てないので、この多角形は四隅へは渡さず、
    写した先の外接の四角を範囲にし、形は別の口（効果の係の ``mask``）で渡す
    （:meth:`FrameRenderer._moved_corners`）
    """
    left, top, right, bottom = extent
    edges: tuple[tuple[int, float, bool], ...] = (
        (0, left, True),
        (0, right, False),
        (1, top, True),
        (1, bottom, False),
    )
    points = list(cut)
    for axis, limit, low in edges:
        kept: list[tuple[float, float]] = []
        for index, current in enumerate(points):
            previous = points[index - 1]
            inside_now = current[axis] >= limit if low else current[axis] <= limit
            inside_before = previous[axis] >= limit if low else previous[axis] <= limit
            if inside_now != inside_before:
                span = current[axis] - previous[axis]
                share = (limit - previous[axis]) / span if span else 0.0
                kept.append(
                    (
                        previous[0] + (current[0] - previous[0]) * share,
                        previous[1] + (current[1] - previous[1]) * share,
                    )
                )
            if inside_now:
                kept.append(current)
        points = kept
        if not points:
            break
    return points


#: 描く側（:data:`~sashimono.engine.gpu.glutil.MAPPED_VERTEX_SHADER` の帯）が板を描く 2 つの三角
#: （四隅の番号 左上・右上・右下・左下, 板の中の位置 左上が (0, 0) 右下が (1, 1)） 絵の位置
#: （UV）は三角ごとに板の中の位置へ平らに対応し、板の中の位置が四隅へ射影で写る
_DRAWN_TRIANGLES: tuple[tuple[tuple[int, int, int], tuple[tuple[float, float], ...]], ...] = (
    ((3, 2, 0), ((0.0, 1.0), (1.0, 1.0), (0.0, 0.0))),
    ((2, 0, 1), ((1.0, 1.0), (0.0, 0.0), (1.0, 0.0))),
)
#: 板の中の位置の四隅（左上・右上・右下・左下）
_UNIT_CORNERS = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))


def _cross(origin: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    return (a[0] - origin[0]) * (b[1] - origin[1]) - (a[1] - origin[1]) * (b[0] - origin[0])


def _on_board(
    triangle: tuple[tuple[float, float], ...],
    unit: tuple[tuple[float, float], ...],
    point: tuple[float, float],
) -> tuple[float, float]:
    """絵の位置の三角 ``triangle`` の中の ``point`` が、板の中のどこ（``unit`` の三角の中）に来るか

    描く側は三角ごとに絵の位置を板の中の位置へ平らに割り振る（透視の補正は板の中の位置で
    平ら） 1 つの射影で写すと、凹んだ・辺の交わる切り出しで写しが壊れ、交わる点の近くで
    写せなくなる（PR #649 の 23 回目のレビュー）
    """
    a, b, c = triangle
    whole = _cross(a, b, c)
    first = _cross(point, b, c) / whole
    second = _cross(a, point, c) / whole
    third = 1.0 - first - second
    return (
        unit[0][0] * first + unit[1][0] * second + unit[2][0] * third,
        unit[0][1] * first + unit[1][1] * second + unit[2][1] * third,
    )


def _drawn_parts(
    cut: tuple[tuple[float, float], ...],
) -> list[tuple[tuple[tuple[float, float], ...], tuple[tuple[float, float], ...]]]:
    """切り出した四隅（絵の位置）を、描く側が描く 2 つの三角に分ける（絵の位置の三角, 板の三角）

    形がどうでも（凹んだ四角・辺の交わる四角でも）描く側はこの 2 つの三角を描く 三角は凸なので、
    範囲で切っても 1 つ 7 頂点まで（:data:`~sashimono.effects.edges.MASK_POINTS` に収まる）
    面積の無い三角は何も描かないので外す
    """
    parts = []
    for corners, unit in _DRAWN_TRIANGLES:
        triangle = tuple(cut[index] for index in corners)
        if abs(_cross(*triangle)) > 1e-9:
            parts.append((triangle, unit))
    return parts


def _rect_points(rect: Placement) -> tuple[tuple[float, float], ...]:
    """四角の四隅 左上・右上・右下・左下"""
    right, bottom = rect.left + rect.width, rect.top + rect.height
    return ((rect.left, rect.top), (right, rect.top), (right, bottom), (rect.left, bottom))


def _keeps_shape(effects: tuple[Effect, ...]) -> bool:
    """効果の並びが絵の形（どこに絵があるか）を変えないか 色だけを変える物（塗る・色調）だけ

    中身を動かさない物（``keeps_content``）でも、縁を削る物（``moves_edges`` を持つ切り抜き）は
    形を変える 分からない種類は変えると見る（範囲を写し直す方へ倒す）
    """
    for effect in effects:
        if not effect.enabled:
            continue
        definition = registry.get(effect.kind)
        if definition is None or not definition.keeps_content or definition.moves_edges is not None:
            return False
    return True


class _PlainNormal(str):
    """通常以外の合成のクリップを、中間の画面へ通常で描くために置き換えた印（#648）

    値は ``"normal"`` そのもので、比べる所や書き出す所からはふつうの通常に見える
    :func:`_blend_of` は型でこの印を見分け、越える色を見ずにふつうの通常で描く 合成をただの
    通常へ置き換えると、元が加算などのクリップでも 1 を越える色を受け取る重ね方を選び、中間の
    画面の値が前の版から変わる 印を文字列の値で持つと、作品やプリセットにその名前を書いて選べて
    しまう 読み込んだ値はいつもただの ``str`` なので、型で持てばレンダラの中でしか作れない
    """

    __slots__ = ()


_PLAIN_NORMAL = _PlainNormal(BlendMode.NORMAL)


class _StagedNormal(str):
    """通常の合成のクリップを、後で縮めて重ねる空の画面へ描くために置き換えた印（#655）

    1 を越える色を止めずに置かせる（:attr:`BlendMode.OVER_UNIT_KEEP`） そこで止めると、縮めた
    絵を本当の下の絵へ重ねるときに足す分が残らない 型で持つ訳は :class:`_PlainNormal` と同じ
    """

    __slots__ = ()


_STAGED_NORMAL = _StagedNormal(BlendMode.NORMAL)


def _picks_rows(effects: Sequence[Effect]) -> bool:
    """画面の行を選ぶ効果（:attr:`EffectDefinition.picks_rows`）が、切らずに積まれているか"""
    for effect in effects:
        if effect.enabled:
            definition = registry.get(effect.kind)
            if definition is not None and definition.picks_rows:
                return True
    return False


def _is_plain(blend: str) -> bool:
    """:data:`_PLAIN_NORMAL` の印か"""
    return isinstance(blend, _PlainNormal)


def _as_normal(clip: Clip, **changes: Any) -> Clip:
    """中間の画面へ描くため合成を通常にしたクリップ 元が通常以外か、もう印が付いていれば
    :data:`_PLAIN_NORMAL` にする
    """
    plain = _is_plain(clip.blend_mode) or _selected(clip.blend_mode) != BlendMode.NORMAL
    return replace(clip, blend_mode=_PLAIN_NORMAL if plain else BlendMode.NORMAL, **changes)


def _selected(blend: str) -> str:
    """作品の合成の値 選べる合成（:attr:`BlendMode.ALL`）に無い名前はどれも通常として読む

    レンダラが決める合成（``over_unit`` など）や置き換えの印と同じ名前（``normal_plain``）を
    作品やプリセットに書いても内部の重ね方へ入れない 前の版では、知らない名前は合成の係で通常の
    係数に落ち、合成の係が内部で使う名前（``replace`` など）はその重ね方で描いていた どれも
    作品の値として選ぶ物ではない（読み込みは選べる名前だけを書く）ので通常にそろえる
    名前ごとに足すと、新しい内部の名前を足すたびに同じ漏れが出る
    """
    return blend if blend in BlendMode.ALL else BlendMode.NORMAL


def _blend_of(
    clip: Clip,
    effects: tuple[Effect, ...],
    *,
    staging: str | None = None,
    draws: Callable[[Effect], bool] = lambda _: True,
) -> str:
    """クリップを重ねる合成 通常の重ね方で、掛ける効果に 1 を越える色を出す物があれば
    :attr:`BlendMode.OVER_UNIT` に替える（#648）

    ``effects`` はその描画で実際に GPU へ渡す効果の並び（台本が頼んだ効果も入る） クリップに
    保存した並びで決めると、台本から頼んだ効果は見落とし、掛けない効果では替わってしまう
    係数の重ね方は 1 を越えた色を合成の前に切り、AviUtl2 の色ずれの B の組が灰の上で暗く
    沈む 越える物を持たない描画は今の重ね方のまま（下の絵を写さないので速い） 通常
    以外の合成は越えた分の混ぜ方が決まっていないので、今の切る道のまま描く

    ``staging`` は空の一時の画面へ置くとき（:meth:`FrameRenderer._draw_placed_first`）の、元の
    クリップの合成 一時の画面へはいつも通常で置く 元が通常なら越えた分を止めずに置く
    :attr:`BlendMode.OVER_UNIT_KEEP` にし（そこで止めると、後で本当の下の絵へ重ねるときに足す分が
    残らない）、元が通常以外なら越えた分を見ずに前と同じ通常で置く（後ろの効果が受け取る値を
    前の版から変えない）

    ``draws`` は GPU が実際に掛けられる効果か シェーダを組めずに省く効果まで数えると、絵は
    変わらないのに、下の絵を写す遅い道を毎フレーム通る（#668 のレビュー）

    加算で重ねる光（AviUtl2 と同じ効き方の フレア と レンズフレア）は :attr:`BlendMode.ADD_LIGHT`
    ふつうの加算は「下と色を足して白で切る」後に不透明度で混ぜるので、薄い光が明るい絵の上で
    弱くなる 光かは ``effects`` でなくクリップの中身で見る（:func:`is_light`）
    """
    if staging is not None:
        plain = _is_plain(clip.blend_mode) or _is_plain(staging)
        if _selected(staging) == BlendMode.NORMAL and not plain and _exceeds_unit(effects, draws):
            return BlendMode.OVER_UNIT_KEEP
        return BlendMode.NORMAL
    if _is_plain(clip.blend_mode):
        return BlendMode.NORMAL
    if isinstance(clip.blend_mode, _StagedNormal):
        return BlendMode.OVER_UNIT_KEEP if _exceeds_unit(effects, draws) else BlendMode.NORMAL
    blend = _selected(clip.blend_mode)
    if blend == BlendMode.NORMAL and _exceeds_unit(effects, draws):
        return BlendMode.OVER_UNIT
    if blend == BlendMode.ADD and is_light(clip):
        return BlendMode.ADD_LIGHT
    return blend


def _exceeds_unit(effects: tuple[Effect, ...], draws: Callable[[Effect], bool]) -> bool:
    """効果の並びに、今の値で 1 を越える色を出す物があるか（無効にした物と、GPU が掛けられない
    物は数えない）"""
    for effect in effects:
        if not effect.enabled:
            continue
        definition = registry.get(effect.kind)
        if definition is not None and definition.exceeds_unit_with(effect.params) and draws(effect):
            return True
    return False


def _extent(
    corners: tuple[tuple[float, float], ...] | None, target: Compositor
) -> tuple[float, float, float, float] | None:
    """四隅の外接の範囲（左・上・右・下） 合成の外へ出た所は切る 写せないか、何も描いていない
    （:data:`_NOTHING_DRAWN`）か、合成の外なら ``None``
    """
    if not corners:
        return None
    xs = [x for x, _ in corners]
    ys = [y for _, y in corners]
    left = max(0.0, min(xs))
    top = max(0.0, min(ys))
    right = min(float(target.width), max(xs))
    bottom = min(float(target.height), max(ys))
    if right <= left or bottom <= top:
        return None
    return (left, top, right, bottom)


def _scaled_frame(box: Frame | None, scale_x: float, scale_y: float) -> Frame | None:
    """範囲（左・上・右・下）を縮めた合成の画素へ直す"""
    if box is None:
        return None
    return (box[0] * scale_x, box[1] * scale_y, box[2] * scale_x, box[3] * scale_y)


def _call_transform(call: DrawCall, offset: tuple[float, float]) -> Transform:
    """スクリプトの描画 1 つの置き方（画面の画素）"""
    return Transform(
        x=call.x + offset[0],
        y=call.y + offset[1],
        zoom=call.zoom,
        rotation=call.rz,
        aspect=call.aspect,
        pivot_x=call.cx,
        pivot_y=call.cy,
        scale_x=call.sx,
        scale_y=call.sy,
        z=call.z,
        # obj.rx と obj.ry は、こちらの板の回し方（:func:`rotate`）と向きが逆 AviUtl2 に
        # 1 軸ずつ回した板を描かせて確かめた（#593 そのまま渡すと差 5.8 裏返すと 0.1
        # 本体の 起き上がる(シーンチェンジ) も逆へ倒れていた） obj.rz は同じ向き
        rotation_x=-call.rx,
        rotation_y=-call.ry,
    )


#: 画面の大きさで描く置き場（:class:`_FullSize`）を、使わないコマが何回続いたら放すか
#: 作れなかったときに、次に試すまで待つコマの数も同じ
_FULL_SIZE_IDLE = 300


@dataclass(slots=True)
class _FullSize:
    """画質を落としたプレビューで、画面の大きさのまま描く 1 組の置き場（#655）

    いつもの置き場を使い回すと、行を選ぶ効果を持つクリップの前後で毎コマ大きさが変わり、
    そのたびにバッファを作り直す 下の絵を溜めている最中のキャンバスも壊れる
    """

    compositor: Compositor
    effects: EffectProcessor
    spill: EffectProcessor | None = None
    grab: Framebuffer | None = None
    nested: dict[int, Compositor] = field(default_factory=dict)
    layers: dict[tuple[str, int], Compositor] = field(default_factory=dict)
    cameras: dict[int, CameraStage] = field(default_factory=dict)
    #: 最後に使ってから描いたコマの数
    idle: int = 0

    def release(self) -> None:
        self.effects.release()
        if self.spill is not None:
            self.spill.release()
        if self.grab is not None:
            self.grab.release()
        for stage in self.cameras.values():
            stage.release()
        for compositor in (*self.nested.values(), *self.layers.values(), self.compositor):
            compositor.release()


class FrameRenderer:
    """タイムラインの指定フレームを 1 枚の画像に合成する

    GL コンテキストを持つので、生成したスレッドの上でだけ使うこと 再生用と
    書き出し用で別インスタンスにする

    ``context`` を省略すると自前でオフスクリーンのコンテキストを作る Qt の
    ウィジェットの中から使うときは、すでに current になっているので
    :class:`~sashimono.engine.gpu.CurrentGLContext` を渡す
    """

    def __init__(
        self,
        project: Project,
        *,
        context: GLScope | None = None,
        quality: RenderQuality = FULL_QUALITY,
        proxies: ProxyStore | None = None,
        decode_threads: int = DEFAULT_DECODE_THREADS,
        scripts: ScriptSnapshot | None = None,
        rain_passes: int | None = None,
    ) -> None:
        self._project = project
        self._quality = quality
        #: 書き出しが描く台本の写し（:mod:`sashimono.compat.aviutl.snapshot`） あれば共有の
        #: 一覧ではなくこれだけで描く プレビューは ``None``（変えた所で描き直す）
        self._script_snapshot = scripts
        #: プレビューで雨を描く回数の上限（設定の「プレビューでは雨を軽く描く」）
        #: **書き出しでは必ず None** 指定の拡散のまま、要るだけ描画を分けて描く
        self._rain_passes = rain_passes
        #: 使えないので捨てた控えの素材 作り直しを頼む側が拾う
        self._discarded: set[MediaId] = set()
        #: プレビュー用の控えの置き場 既定は使わない
        #: **書き出しでは必ず None** 混ざると、画面では気付かないまま
        #: 低解像度の絵が最終出力に入る
        self._proxies = proxies
        self._owns_context = context is None
        self._context = context if context is not None else OffscreenGLContext()

        width, height = quality.apply(*project.settings.resolution)
        with self._context:
            self._compositor = Compositor(width, height, encoded=self._encoded)
            # エフェクト処理は合成と同じ全画面四角形を使い回す
            self._effects = EffectProcessor(width, height, self._compositor.quad)
            self._effects.canvas_encoded = self._encoded
        #: 画面からはみ出す大きさに置いた素材を通す係（:meth:`_spill_effects`） 使うまで作らない
        self._spill: EffectProcessor | None = None
        #: はみ出した素材を通すバッファの一辺の上限 初めて使うときに GPU の上限と
        #: :data:`SPILL_LIMIT` の小さい方を読む 試験は小さい値を入れて、超えたときの動きを確かめる
        self.spill_limit: int | None = None
        # 画素で決める設定を合成の画素へ縮める割合 画質を落としたプレビューで 1 より小さい
        self._effects.pixel_scale = self._scale[0]
        #: 素材ごとのデコーダ 最近使ったものを残す
        self._decoders: OrderedDict[_DecodeKey, VideoDecoder] = OrderedDict()
        #: レイヤーごとの並列デコードに使うスレッドの数 1 なら並べない
        self._decode_threads = max(1, min(int(decode_threads), MAX_DECODE_THREADS))
        #: 先読みの走り係 並べないなら作らない
        self._decode_pool: ThreadPoolExecutor | None = None
        #: いま先読み中のデコーダ 鍵ごとに 1 本だけ 値は（頼んだ時刻, 結果）
        #: 鍵ごとに 1 本に絞ることが、同じデコーダを 2 スレッドから触らない保証になる
        self._decoding: dict[_DecodeKey, tuple[Fraction, Future[np.ndarray | None]]] = {}
        #: トラックごとの転送用テクスチャ 毎フレーム作り直すと確保と解放で時間を食う
        self._textures: dict[str, Texture] = {}
        #: AviUtl スクリプトを走らせる係 使うまで作らない
        self._scripts: ScriptStage | None = None
        #: スクリプトが積んだ効果を、その場で絵へ掛ける係（#176） GPU の物は使うまで作らない
        self._script_baker = ScriptEffectBaker()
        #: スクリプトの ``obj.pixelshader`` を GPU で描く係（#593） GL の物は使うまで作らない
        self._script_shader = ScriptShaderRunner()
        #: フレームバッファのクリップが画面を写し取る先 使うまで作らない
        self._grab: Framebuffer | None = None
        #: クリップごとに作った絵 同じ設定と同じフレームなら作り直さない
        self._generated: OrderedDict[ClipId, _Made] = OrderedDict()
        #: 丸める前の入れ物（:meth:`_exact_box`） 縮めた絵（:attr:`_Made.serial`）ごとに 1 つ
        self._exact: OrderedDict[ClipId, tuple[int, Frame | None]] = OrderedDict()
        #: 位置だけが動くテキストの、位置を 0 にして描いた字の絵（#295 :meth:`_moving_text`）
        self._sprites = SpriteShelf()
        #: 丸める前の入れ物を測るための、画面の画素で描いた字の絵（:meth:`_exact_box`）
        #: 表示の棚と分ける 字の鍵は大きさの比を含むので、同じ棚に入れると縮めた字と等倍の字が
        #: 毎フレーム入れ替わり、どちらも描き直しになる
        self._measured_sprites = SpriteShelf()
        #: このフレームで作品の欄の Lua を走らせたときに変えた記録の出どころを戻す関数
        #: 走らせていなければ ``None``（:meth:`_note_field_lua`）
        self._field_lua_undo: Callable[[], None] | None = None
        #: 入れ子のシーンを描く合成先 深さごとに 1 つ 使うまで作らない
        self._nested: dict[int, Compositor] = {}
        #: クリップを下のクリップの形で切り抜くときに使う合成先（役目と深さごと）
        self._layers: dict[tuple[str, int], Compositor] = {}
        #: いま重ねている段で、自分の絵を描いたクリップ（下から順） 直前オブジェクトが写す相手
        #: 段ごと（:meth:`_compose_tracks`）に作り直す 入れ子のシーンや場面切り替えの中の
        #: クリップを、外の直前オブジェクトの相手にしないため
        self._drawn: list[tuple[Track, Clip]] = []
        #: いま重ねているタイムラインの絵を描くトラックの並び（描かない物も含む）
        #: グループ制御が受け持つ本数を数える（:meth:`_compose_timeline`）
        self._picture_order: tuple[Track, ...] = ()
        #: 段ごとに、最後に写し取ったフレームバッファのクリップ 写し取った絵は
        #: ``framebuffer_seen`` の合成先にある（:meth:`_draw_previous` が下の写しに使う）
        self._framebuffer_seen: dict[int, str] = {}
        #: 写し取った絵を置く合成先の役目 切り抜く形を描く間（:meth:`_capture`）は別の役目にする
        self._seen_role = "framebuffer_seen"
        #: 音声波形が音を読むデコーダ（道ごと） 映像のデコーダとは別に持つ
        self._audio: OrderedDict[WaveformKey, AudioDecoder] = OrderedDict()
        #: 開けなかった音 毎フレーム開き直さないために覚えておく
        self._audio_missing: set[WaveformKey] = set()
        #: 移動軌跡の道の置き場 描くたびに頭から位置を引き直さないために覚えておく
        #: レンダラごとに持つ 共有すると、1 つを閉じたときに他のレンダラの道まで消える
        self._trail_paths = TrailPaths()
        #: クリップごとのレイヤー番号（スクリプトの ``obj.layer``） プロジェクトごとに 1 度数える
        self._layer_numbers: tuple[Project, dict[int, int], dict[ClipId, int]] | None = None
        #: 読んだモデルファイル（#592） 同じファイルをコマごとに読み直さない
        self._models = ModelStore()
        #: モデルの材質の絵（パスと合成の符号化ごと）と、絵を持たない立体に貼る白
        #: モデルの材質の絵 読んだ時の絵の更新時刻と大きさも持ち、変われば読み直す
        self._solid_textures: dict[tuple[object, ...], tuple[tuple[int, ...], Texture]] = {}
        self._white: Texture | None = None
        #: カメラ制御の板を集めて奥行きで描く係（#592） 入れ子の深さごとに持つ
        #: 1 つを使い回すと、板にしたシーンの中のカメラが外のカメラの集めた板と置き場を消す
        self._cameras: dict[int, CameraStage] = {}
        #: カメラ制御の板を描いている間に、描いたクリップの入れ物（``u_object`` 合成の画素）
        #: を覚える 板の変形の支点を、切り抜いた後の中身ではなく元の入れ物で決めるため
        #: 2 つ目はエフェクトを掛ける前の入れ物（変形の支点） 3 つ目は掛けた後の入れ物で、
        #: 領域拡張が広げた分を含む（反転の軸 いつもの重ねの反転は広げた入れ物の中心で裏返す）
        self._seeing_objects = False
        self._object_seen: tuple[ClipId, Frame | None, Frame | None] | None = None
        #: カメラ制御の板を描いている間の、その絵の板の置き方（クリップと固定の変形）
        #: 板の絵に掛けるモーションブラーへ、外で掛ける置き方の動きを渡す（:meth:`_following`）
        self._placing_now: tuple[ClipId, tuple[Effect, ...]] | None = None
        #: カメラ制御で撮っている間の、それまでに撮った絵を重ねた画面を作る物
        #: フレームバッファとスクリプトの画面が、カメラより下の絵と先に撮った板を写す
        self._camera_screen: _CameraScreen | None = None
        #: 撮っている最中のカメラ制御（入れ子の深さごと） 立体を絵にするため別に撮る時
        #: （:meth:`_draw_standing`）に、使っている最中の深さの板の置き場と係を避け、撮っている
        #: カメラの見方と光を借りる
        self._shooting: dict[int, Clip] = {}
        #: カメラ制御の板の絵を描いている間の、スクリプトが画面を読む時に作る絵（クリップと作る物）
        #: 読まれる時まで作らない（:meth:`_screen_of`）
        self._screen_later: tuple[ClipId, Callable[[], Compositor]] | None = None
        #: カメラ制御で撮るか 偽ならカメラ制御を無いものとして、受け持つ物を平らに描く
        #: （プレビューの「正面から見た絵」） 書き出しは作り直さずに使うので必ず真
        self._camera_view = True
        #: 3D の品質（影の細かさと深度ぼけの滑らかさ） 書き出しはいつも高 プレビューは
        #: 設定の値を入れる（:meth:`set_scene_quality`）
        self._scene_quality = "high"
        #: 画質を落としたプレビューで、行を選ぶ効果を持つ物を画面の大きさで描く置き場（#655）
        #: 使うまで作らない 持たない作品では GPU のメモリも重さも増えない
        self._full_size: _FullSize | None = None
        #: 置き場を作れなかった後、次に試すまでのコマの数 0 なら試してよい
        self._full_size_wait = 0
        self._closed = False

    @property
    def project(self) -> Project:
        return self._project

    @property
    def size(self) -> tuple[int, int]:
        return self._compositor.width, self._compositor.height

    def set_project(self, project: Project) -> None:
        """編集後のプロジェクトに差し替える

        解像度が変わればフレームバッファも作り直す 参照されなくなった素材の
        デコーダはここで閉じる 開いたままだとファイルを差し替えられない
        """
        previous = self._project
        self._project = project
        # 先読みが走ったままデコーダを閉じると、走っているスレッドが解放済みの
        # コンテナを触る 閉じる前に必ず受け取り終える
        self._settle_decodes()

        if project.settings.resolution != previous.settings.resolution:
            self._resize(*self._quality.apply(*project.settings.resolution))
        if project.settings.blending != previous.settings.blending:
            # 入れ子や切り抜きの合成先も同じ方法にそろえる 1 つでも残ると、そこで
            # 符号化した値とリニアの値が混ざり、入れ子のシーンだけ明るさが変わる
            for compositor in (self._compositor, *self._nested.values(), *self._layers.values()):
                compositor.encoded = self._encoded
            self._effects.canvas_encoded = self._encoded

        alive = {m.id for m in project.media}
        # 付け替えた素材（#447）のデコーダも閉じる ID が同じなので、閉じないと前のファイルの絵を出す
        moved = moved_media(previous, project)
        for key in [k for k in self._decoders if k[0] not in alive or k[0] in moved]:
            self._decoders.pop(key).close()

        # 音声波形の音も、使われなくなったものは閉じる 開いたままだと、クリップを消しても
        # レンダラを閉じるまで音声ファイルを差し替えられない
        # 開けなかった記録は忘れる 後から置いた素材を、差し替えのたびに読み直せるように
        # 移動軌跡の覚えた道も捨てる 長い道は 1 本で数十 MB あり、使わなくなった
        # プロジェクトのぶんを残さない（次に描くときに今のフレームまで引き直す）
        # 置き場はこのレンダラのもの 書き出しのような別のレンダラの道は捨てない
        self._trail_paths.clear()
        heard = _waveform_keys(project)
        for sound in [k for k in self._audio if k not in heard]:
            self._audio.pop(sound).close()
        if self._audio_missing:
            self._audio_missing.clear()
            # 音が無くて空で描いた波形の絵も忘れる 鍵（設定とフレーム）は同じなので、
            # 残しておくと素材を置いた後も空の絵を使い回す
            for clip_id in [cid for cid, made in self._generated.items() if _hears(made.key)]:
                del self._generated[clip_id]

        # 使われなくなったエフェクトの画像を GPU から手放す 手放さないと、模様を
        # 差し替えるたびに前の画像が閉じるまで残り、長く編集するほどメモリを食う
        with self._context:
            self._effects.retain_images(image_paths(project))
            if self._spill is not None:
                self._spill.retain_images(image_paths(project))
            if self._full_size is not None:
                self._full_size.effects.retain_images(image_paths(project))
                if self._full_size.spill is not None:
                    self._full_size.spill.retain_images(image_paths(project))

    def set_rain_passes(self, passes: int | None) -> None:
        """雨を描く回数の上限を変える ``None`` で上限を置かない（指定の拡散のまま描く）

        覚えた絵は呼ぶ側が捨てる（プレビューの控え） ここでは次に描く絵から効く
        """
        self._rain_passes = passes

    def set_decode_threads(self, threads: int) -> None:
        """レイヤーごとの並列デコードのスレッド数を変える 1 で並べない

        走り係は畳んでから作り直す 減らしたのに前の本数のまま走り続けると、
        設定で減らした意味が無い
        """
        wanted = max(1, min(int(threads), MAX_DECODE_THREADS))
        if wanted == self._decode_threads:
            return
        self._shutdown_decodes()
        self._decode_threads = wanted

    def set_quality(self, quality: RenderQuality) -> None:
        self._quality = quality
        self._resize(*quality.apply(*self._project.settings.resolution))

    @property
    def camera_view(self) -> bool:
        return self._camera_view

    def set_camera_view(self, enabled: bool) -> None:
        """カメラ制御を通して撮るか、無いものとして正面から平らに描くか（#592）

        正面から見る絵は、カメラを動かして置き場が分からなくなった物を探すためのもの
        貯めた絵はどちらで描いたかを持たないので、切り替えた側（プレビュー）が捨てる
        """
        self._camera_view = bool(enabled)

    @property
    def scene_quality(self) -> str:
        return self._scene_quality

    def set_scene_quality(self, quality: str) -> None:
        """3D の品質（``standard`` / ``high``） 描く絵が変わるので、貯めた絵は呼ぶ側が捨てる"""
        self._scene_quality = "standard" if quality == "standard" else "high"

    def _resize(self, width: int, height: int) -> None:
        # 大きさが変われば要るメモリも変わる 前に作れなかった覚えは引き継がない
        self._full_size_wait = 0
        with self._context:
            self._compositor.resize(width, height)
            self._effects.resize(width, height)
        self._effects.pixel_scale = self._scale[0]

    @property
    def _scale(self) -> tuple[float, float]:
        """合成の画素 1 つが画面の画素いくつ分かの逆数（:func:`canvas_scale`） 書き出しは 1"""
        return canvas_scale(
            self._project.settings.resolution,
            (self._compositor.width, self._compositor.height),
        )

    @property
    def _encoded(self) -> bool:
        """sRGB で符号化した値のまま重ねるか（プロジェクトの重ね合わせの設定）"""
        return self._project.settings.blending == Blending.SRGB

    @property
    def compositor(self) -> Compositor:
        """合成結果を直接画面へ出したいときの逃げ道 プレビューが使う"""
        return self._compositor

    @property
    def context(self) -> GLScope:
        """合成に使う GL コンテキスト :meth:`compose` の結果を GPU の上で続けて使う所が入る

        書き出しの色変換（#372）は、合成と同じコンテキストで読み戻しのバッファを作る
        別のコンテキストで作ると、合成の結果のテクスチャが見えない
        """
        return self._context

    def compose(self, frame: int, *, underlay: bool = True, backdrop: Backdrop = BLACK) -> None:
        """``frame`` を合成する 結果は CPU へ戻さず GPU 上に残る

        画面に出すだけなら往復が要らない :meth:`render` はこれを呼んでから
        読み出しているだけ ``underlay`` が偽なら最後の黒を敷かず、透けたまま残す
        ``backdrop`` は黒の代わりに敷く地 プレビューだけが渡す（#456） 書き出しと
        スナップショットは渡さないので、何も映らない所は今まで通り黒で出る
        """
        if self._closed:
            raise RuntimeError("閉じたレンダラは使えない")

        # 透明な下地の上で重ね、最後に黒を敷く 黒の上で重ねると、乗算などの合成が
        # 下に何も無い所でも黒と混ざる（YMM4 は透明な所では上の絵をそのまま出す）
        # 写し取る絵（フレームバッファ）は、写すときに黒を敷く（YMM4 と同じ）
        self._compositor.begin((0.0, 0.0, 0.0, 0.0))
        try:
            self._compose_timeline(self._project.timeline, frame, depth=0)
        except BaseException:
            # 描く側が投げたときは、先読みを受け取るだけにして元の失敗を残す
            # ここで先読みの失敗を投げ直すと、本当の原因がそれに置き換わって消える
            self._settle_decodes()
            raise
        finally:
            # 欄の Lua の出どころはこのフレームの中だけ 次のフレームは走らせるまで元のまま
            # （持ち越す配布スクリプトのランタイムは、ランタイムの方で持ち越す）
            if self._field_lua_undo is not None:
                self._field_lua_undo()
                self._field_lua_undo = None
            # 片付けに失敗した欄の Lua のランタイムは、コマの境で捨てる
            # （:meth:`ScriptStage.end_frame`）
            if self._scripts is not None:
                self._scripts.end_frame()
            # カメラの板の置き場は、近ごろのコマで使わなかった余りを放す（コマの区切りで数える）
            # 描く途中で投げたコマも 1 コマと数える 数えないと、落ちるコマが続く間は余りを放さない
            for camera in self._cameras.values():
                camera.end_frame()
            self._rest_full_size()
        # 使われなかった先読みを必ず回収する 置き去りにすると、次のフレームで
        # 同じデコーダへ頼んだときに前の走りと重なり、例外も誰も受け取らない
        self._drain_decodes()
        if underlay:
            self._compositor.underlay(
                backdrop.color,
                second=backdrop.second,
                # 1 目は合成先の高さで決める 画質を下げて小さく描いても、画面の上では
                # 同じ大きさの目に見える
                cell=max(1, round(self._compositor.height / CHECKER_ROWS)),
            )

    def _compose_timeline(self, timeline: Timeline, frame: int, *, depth: int) -> None:
        """1 本のタイムラインを、いまの合成先へ重ねる シーンの入れ子でも同じ道を通る

        映像トラックと混合トラックを、並びの順（先頭が一番奥）に重ねる
        （:class:`~sashimono.core.model.Timeline` の重なり順）
        """
        # グループ制御が受け持つ本数は、描かないトラックも含めた並びで数える（AviUtl は
        # 非表示のレイヤーも番号として数える） 入れ子のシーンでは中の並びへ差し替えて戻す
        outer = self._picture_order
        self._picture_order = timeline.picture_tracks()
        try:
            self._compose_tracks(list(timeline.active_picture_tracks()), frame, depth)
        finally:
            self._picture_order = outer

    def _compose_tracks(
        self,
        tracks: list[Track],
        frame: int,
        depth: int,
        *,
        started_before: int | None = None,
    ) -> None:
        """下のトラックから順に重ねる 場面切り替えは、それより下のトラックを見て描き直す

        ``started_before`` を渡すと、その時刻より前に始まったクリップだけを重ねる
        場面切り替えの前の場面を作るため

        絵を描かないクリップ（混合トラックの音だけのクリップ）はここで外す 残すと
        すぐ上のクリップの切り抜き（``clip_to_below``）の相手になり、形の無い物で
        切り抜いて何も映らない
        """
        rate = self._project.rate
        screen = self._project.settings.resolution
        # 風景の生成物は描くエフェクトを先頭に足しておく ここで足せば、切り抜き・残像・
        # グループ制御のどの道で描いても同じ絵になる
        visible = [
            (index, track, with_scenery(clip, screen, self._rain_passes))
            for index, track in enumerate(tracks)
            if (clip := track.clip_at(frame)) is not None
            and (started_before is None or clip.timeline_start < started_before)
            and self._project.draws_clip(track, clip)
        ]
        # 描き始める前に、この段のクリップぶんのデコードを走らせておく
        # 描きながら 1 本ずつデコードすると、重ねた枚数だけ待ちが直列に並ぶ
        self._prefetch_decodes([clip for _, _, clip in visible], frame, rate)
        outer_drawn = self._drawn
        self._drawn = []
        try:
            self._compose_visible(tracks, visible, frame, rate, depth)
        finally:
            self._drawn = outer_drawn

    def _compose_visible(
        self,
        tracks: list[Track],
        visible: list[tuple[int, Track, Clip]],
        frame: int,
        rate: FrameRate,
        depth: int,
    ) -> None:
        """:meth:`_compose_tracks` が選んだクリップを下から重ねる"""
        if not self._camera_view or depth >= MAX_SCENE_DEPTH:
            # 正面から見る表示ではカメラ制御を無いものとして通す 並びから外しておけば、
            # カメラを挟んだ切り抜き（下の形と上のクリップ）もいつもどおりつながる
            # 入れ子の上限の深さでもカメラは撮れない（板を重ねる合成先が 1 段深い） 受け持つ物を
            # 束ねて外の重ねから外したままにすると、どちらの道でも描かれず素材が消える
            visible = [entry for entry in visible if not entry[2].is_camera]
        below: Compositor | None = None
        drawn_tracks = {track.id for track in tracks}
        if self._stages_rows and self._rows_need_all(visible, frame, drawn_tracks):
            whole = self._try_full_size(
                partial(self._compose_visible, tracks, visible, frame, rate, depth)
            )
            if whole is not None:
                # この段の合成先はまだ空なので、縮めた値をそのまま入れる ふつうに重ねると、
                # 1 を越えて溜まった色（#648）がここで切れる
                self._put_shrunk(whole, blend=BlendMode.REPLACE)
                return
        # カメラ制御の候補は今回描く物（``visible``）の中のカメラだけ トラックの並び全部から選ぶと、
        # 場面切り替えの前の場面で外した後のカメラが手前の範囲を切り、奥のカメラが撮るはずの物が
        # どちらにも撮られず正面のまま出る 本数を数える並びはトラックのまま
        # （:attr:`_picture_order`）
        cameras = {track.id for _, track, clip in visible if clip.is_camera}
        entries = [(track, clip) for _, track, clip in visible]
        together = composites(self._picture_order, tracks, entries, frame, stands=stands_in_3d)
        partners = self._cut_partners(visible)
        #: 1 枚の絵にまとめて描いたトラック 外の重ねでは描かない
        bundled: set[TrackId] = set()
        #: フィルタより上で撮る物 そのフィルタ（並びの位置）を描いた後に撮る
        later_shots: dict[int, list[tuple[Track, Clip, list[_Shot]]]] = {}
        for position, (index, track, clip) in enumerate(visible):
            if track.id in bundled:
                continue
            if clip.is_camera:
                # カメラ制御は自分では描かない 受け持つトラックの絵を板にして 3D に置き、
                # ここで 1 枚の絵として重ねる
                shots = self._camera_targets(track, frame, visible, cameras, partners)
                for shot in shots:
                    bundled.add(shot.track.id)
                    bundled.update(member.id for member in shot.members)
                now, later = _split_at_filters(visible, position, shots)
                for after, part in later.items():
                    later_shots.setdefault(after, []).append((track, clip, part))
                self._draw_camera(track, clip, now, frame, rate, depth, drawn_tracks)
                below = None
                continue
            if stands_in_3d(clip):
                # 立体（立方体・球体・簡易変形・小物・モデル）はカメラ制御が無くても、
                # 既定のカメラで撮った絵にする（AviUtl2 もカメラ制御の無いレイヤーで立体に描いた）
                groups = self._applied_groups(track.id, frame, drawn_tracks)
                standing = grouped(clip, groups, frame) if groups else clip
                if clip.clip_to_below:
                    # 下の形で切る 相手を渡さずに撮ると、下に絵があっても立体ごと消える
                    # （#654 の CodeRabbit） 相手はいつもの重ねと同じ並びのすぐ下の物
                    partner_entry = partners.get(position)
                    if partner_entry is not None:
                        partner_track, partner = partner_entry
                        partner_groups = self._applied_groups(partner_track.id, frame, drawn_tracks)
                        if partner_groups:
                            partner = grouped(partner, partner_groups, frame)
                        shape = self._capture(partner_track, partner, frame, rate, depth)
                        self._draw_clipped(track, standing, frame, rate, depth, shape)
                else:
                    self._draw_standing(track, standing, frame, rate, depth)
                self._drawn.append((track, standing))
                below = None
                continue
            if clip.is_group:
                # グループ制御は自分では描かない 1 本ずつに掛ける物は、受け持つクリップを
                # 描くときに当てる 1 枚にまとめる物は、ここで受け持つトラックを 1 枚に描いて
                # から掛ける 下の形も残さない（上のクリップの切り抜きの相手にならない）
                if group_as_one(clip):
                    targets = list(together.members[track.id])
                    groups = self._applied_groups(track.id, frame, drawn_tracks)
                    bundled.update(other.id for other in targets)
                    self._draw_group(track, clip, targets, groups, frame, rate, depth)
                below = None
                continue
            if clip.is_transition:
                self._draw_transition(tracks[:index], clip, frame, rate, depth)
                # 場面切り替えより上でカメラが撮る物は、切り替えを描いた後に撮る（フィルタと同じ）
                for camera_track, camera, part in later_shots.pop(position, ()):
                    self._draw_camera(camera_track, camera, part, frame, rate, depth, drawn_tracks)
                below = None
                continue
            if clip.is_filter:
                # 切り抜きや残像の道へは入れない どちらもクリップ 1 本だけを透明な所へ
                # 描き直すので、下の絵を持たないフィルタは何も描かない（形も残さない）
                self._draw_filter(track, clip, frame, rate, depth)
                # カメラの範囲の中でも、フィルタより上の物はフィルタを描いた後に撮る 撮った
                # 絵をまとめて先に重ねると、上の物までフィルタが掛かる（いつもの重ねと違う）
                for camera_track, camera, part in later_shots.pop(position, ()):
                    self._draw_camera(camera_track, camera, part, frame, rate, depth, drawn_tracks)
                below = None
                continue
            groups = self._applied_groups(track.id, frame, drawn_tracks)
            original = clip
            if groups:
                clip = grouped(original, groups, frame)
            if clip.clip_to_below:
                if below is None and position in partners:
                    # すぐ下の相手をカメラが板にした・間にカメラ制御がある（範囲の境をまたぐ）
                    # ときは、ここで相手の形だけを平らに描く 正面から見る表示（カメラを
                    # 並びから外す）と同じ相手で切る
                    partner_track, partner = partners[position]
                    partner_groups = self._applied_groups(partner_track.id, frame, drawn_tracks)
                    if partner_groups:
                        partner = grouped(partner, partner_groups, frame)
                    below = self._capture(partner_track, partner, frame, rate, depth)
                self._draw_clipped(track, clip, frame, rate, depth, below)
            else:
                self._draw_trail(track, original, frame, rate, depth, groups)
                self._draw_clip(track, clip, frame, rate, depth)
            above = visible[position + 1][2] if position + 1 < len(visible) else None
            # すぐ上のクリップがこのクリップの形で切り抜くなら、形を取っておく
            below = (
                self._capture(track, clip, frame, rate, depth)
                if above is not None and above.clip_to_below
                else None
            )
            # 自分の絵を持つクリップだけを数える フィルタと場面切り替えは写す絵を持たない
            # それらを挟んだときに AviUtl がどれを写すかは測っていない
            self._drawn.append((track, clip))

    def _applied_groups(
        self, track_id: TrackId, frame: int, drawn: Collection[TrackId]
    ) -> list[tuple[Track, Clip]]:
        """``track_id`` の絵へ 1 本ずつ掛けるグループ制御 近い物から

        受け持つ本数は描かない物も含めた並び（``_picture_order``）で数え、当てるのは
        ``drawn``（描くトラック ミュートやソロで外れた物を除く）の制御だけ 1 枚にまとめる
        物はここでは当てない（受け持つトラックを 1 枚に描いてから掛ける :meth:`_draw_group`）
        いつもの重ねもカメラ制御の板もここを通る 片方だけで絞ると、ミュートしたグループ制御が
        カメラの中でだけ効く
        """
        return applied_groups(self._picture_order, track_id, frame, drawn)

    def _rows_need_all(
        self,
        visible: list[tuple[int, Track, Clip]],
        frame: int,
        drawn: Collection[TrackId],
    ) -> bool:
        """この段を丸ごと画面の大きさで描かないと、行を選ぶ効果が正しく掛からないか（#655）

        効果を掛ける相手が自分の絵ではなく、この段に重ねた絵（フィルタ・場面切り替え・
        フレームバッファ・直前オブジェクト・カメラ制御）なら、縮めて溜めた後では行がもう無い
        絵を 1 枚に描いてから読み戻してスクリプトへ渡す物（シーンなど）と、撮った絵へ掛ける
        立体も同じ ほかの物は自分だけを画面の大きさで描けば足りる（:meth:`_finely`）
        """
        if not any(_picks_rows(c.effects) or _picks_rows(c.after_effects) for _, _, c in visible):
            return False
        for _, track, clip in visible:
            if clip.is_filter or clip.is_camera or clip.is_transition:
                if _picks_rows(clip.effects) or _picks_rows(clip.after_effects):
                    return True
                continue
            shown = grouped(clip, self._applied_groups(track.id, frame, drawn), frame)
            if not _picks_rows(shown.effects):
                continue
            if clip.source is not None and clip.source.kind in (
                "framebuffer",
                PREVIOUS_OBJECT.kind,
            ):
                return True
            if solid_kind(clip) is not None:
                return True
            baked = clip.scene_id is not None or group_as_one(clip) or is_scenery(clip)
            if baked and split_effects(shown.effects)[1]:
                return True
        return False

    @property
    def _stages_rows(self) -> bool:
        """行を選ぶ効果のために、画面の大きさで描き分けるか（#655）

        等倍の合成先（書き出しと、:meth:`_at_full_size` の中）では要らない 中では合成先ごと
        差し替えてあるので :attr:`_scale` がちょうど 1 になり、もう 1 度入ることは無い
        """
        return self._full_size_wait == 0 and self._scale != (1.0, 1.0)

    def _try_full_size(self, draw: Callable[[], None]) -> Compositor | None:
        """``draw`` を画面の大きさで描いた合成先 GPU のメモリが足りなければ ``None``

        足りないときは置き場を放し、呼ぶ側が縮めたまま描く（解除は素通しになる） 投げると、
        解除を 1 つ足しただけで、画質を落として動いていたプレビューが何も映らなくなる
        しばらくは試さない 毎コマ試すと、作りかけては放す分だけ再生が止まる
        """
        drawn = list(self._drawn)
        try:
            with self._at_full_size() as whole:
                draw()
            return whole
        except (ShaderError, GLError) as error:
            if isinstance(error, GLError) and error.err != GL.GL_OUT_OF_MEMORY:
                # メモリのほかの失敗は描く側の誤り 素通しの絵で隠すと気付けない
                raise
            _log.warning(
                "画面の大きさで描く GPU のメモリが足りず、インターレース解除を掛けずに描く: %s",
                error,
            )
            self._full_size_wait = _FULL_SIZE_IDLE
            # 途中まで描いた物を「すぐ下に描いた物」に残すと、描き直しで直前オブジェクトが
            # 自分より上の物を写す
            self._drawn = drawn
            full, self._full_size = self._full_size, None
            if full is not None:
                full.release()
            return None

    @contextmanager
    def _at_full_size(self) -> Iterator[Compositor]:
        """この間に描く物を、画質を落とす前の画面の大きさの空の合成先へ描く（#655）

        合成先の大きさから決まる物（:attr:`_scale`・重ねる合成先・エフェクトの係）を 1 組ごと
        差し替えるので、中で通る道は等倍の書き出しと同じになる 覚えた絵とデコーダは共有する
        返した合成先は、次にここへ入るまで使える
        """
        size = self._project.settings.resolution
        full = self._full_size
        if full is not None and (
            (full.compositor.width, full.compositor.height) != size
            or full.compositor.encoded != self._encoded
        ):
            # 中の合成先も全部同じ大きさと同じ混ぜ方で作ってある 作品の設定が変わったときだけの
            # ことなので、1 つずつ直さずに作り直す
            self._full_size = None
            full.release()
            full = None
        if full is None:
            # 1 画素で作って覚えてから広げる 初めから画面の大きさで作ると、途中でメモリが
            # 足りなくなったときに、作りかけたバッファを誰からも放せない
            compositor = Compositor(1, 1, encoded=self._encoded)
            try:
                full = _FullSize(compositor, EffectProcessor(1, 1, compositor.quad))
            except BaseException:
                compositor.release()
                raise
            self._full_size = full
            full.effects.canvas_encoded = self._encoded
            full.effects.retain_images(image_paths(self._project))
            full.compositor.resize(*size)
            full.effects.resize(*size)
        full.idle = 0
        held = self._compositor, self._effects, self._spill, self._grab
        held_stages = self._nested, self._layers, self._cameras
        # 写し取った画面の覚えは、外の置き場の絵を指す 中で同じ深さを見ても絵が無い
        held_seen = self._framebuffer_seen
        self._compositor, self._effects = full.compositor, full.effects
        self._spill, self._grab = full.spill, full.grab
        self._nested, self._layers, self._cameras = full.nested, full.layers, full.cameras
        self._framebuffer_seen = {}
        try:
            full.compositor.begin((0.0, 0.0, 0.0, 0.0))
            yield full.compositor
        finally:
            # 使うまで作らない物は、中で作った物を覚え直す
            full.spill, full.grab = self._spill, self._grab
            self._compositor, self._effects, self._spill, self._grab = held
            self._nested, self._layers, self._cameras = held_stages
            self._framebuffer_seen = held_seen

    def _put_shrunk(self, whole: Compositor, *, blend: str, opacity: float = 1.0) -> None:
        """画面の大きさで描いた絵を、今の合成先の大きさへ面積の平均で縮めて重ねる"""
        width, height = self._compositor.width, self._compositor.height
        self._compositor.draw_handle(
            whole.canvas.color,
            Placement(0.0, 0.0, float(width), float(height)),
            opacity=opacity,
            flip=False,
            blend=blend,
            premultiplied=True,
        )

    def _finely(
        self,
        clip: Clip,
        effects: tuple[Effect, ...],
        opacity: float,
        draw: Callable[[Clip], None],
        *,
        staging: str | None = None,
    ) -> bool:
        """``clip`` だけを画面の大きさで描き、縮めてから今の合成先へ重ねる（#655）

        ``draw`` には、不透明度を 1、合成を通常にしたクリップを渡す どちらも下の絵と混ぜる
        ときの値なので、縮めた絵を重ねる所で当てる ``effects`` は GPU で掛ける並び（重ね方を
        決める :func:`_blend_of`） ``staging`` も同じ
        メモリが足りず描けなければ偽を返す 今の合成先は変えていないので、呼ぶ側がそのまま描く
        """
        plain = _is_plain(clip.blend_mode) or _selected(clip.blend_mode) != BlendMode.NORMAL
        # 光の中へ移した不透明度は戻さない この後は 1 枚の絵として重ねるので、ここでしか掛けられない
        bare = replace(
            clip,
            blend_mode=_PLAIN_NORMAL if plain else _STAGED_NORMAL,
            opacity=AnimatedValue(1.0),
        )
        seen = self._object_seen
        scale_x, scale_y = self._scale
        whole = self._try_full_size(partial(draw, bare))
        if whole is None:
            self._object_seen = seen
            return False
        found = self._object_seen
        if found is not None and found is not seen:
            # カメラ制御の板の支点に使う入れ物は、画面の画素で覚えている 板は今の合成先の画素で
            # 読むので直す 直さないと、支点が 2 倍・4 倍の所へ飛ぶ
            self._object_seen = (
                found[0],
                _scaled_frame(found[1], scale_x, scale_y),
                _scaled_frame(found[2], scale_x, scale_y),
            )
        self._put_shrunk(whole, blend=self._blend(clip, effects, staging=staging), opacity=opacity)
        return True

    def _rest_full_size(self) -> None:
        """画面の大きさで描く置き場のコマの区切り しばらく使わなければ GPU から放す

        1080p で 100MB を越える 効果を外した後やその場面を過ぎた後も持ち続けると、画質を落として
        空けたメモリを使ってしまう すぐ放すと、クリップの切れ目ごとにシェーダから組み直す
        """
        if self._full_size_wait:
            self._full_size_wait -= 1
        full = self._full_size
        if full is None:
            return
        for camera in full.cameras.values():
            camera.end_frame()
        full.idle += 1
        if full.idle > _FULL_SIZE_IDLE:
            self._full_size = None
            full.release()

    def _draw_trail(
        self,
        track: Track,
        clip: Clip,
        frame: int,
        rate: FrameRate,
        depth: int,
        groups: Sequence[tuple[Track, Clip]] = (),
    ) -> None:
        """残像（``after_image``）を積んだクリップの、前のフレームの絵を薄くして先に描く

        1 フレーム前ほど濃く、強さの累乗で薄れる クリップの頭より前は描かない
        エフェクトはフレームごとに独立して描けるので、前のフレームを描き直せば済む
        """
        for earlier, faded in self._trail_samples(clip, groups, frame):
            # 前のコマを描く間に書いた記録は、再生ヘッドのコマの物と分ける（AI へ返す欄の Lua の
            # 記録を描き直す時 :func:`~sashimono.compat.aviutl.report.drawing_elsewhen`）
            with drawing_elsewhen():
                self._draw_clip(track, faded, earlier, rate, depth)

    def _trail_samples(
        self, clip: Clip, groups: Sequence[tuple[Track, Clip]], frame: int
    ) -> Iterator[tuple[int, Clip]]:
        """残像の前のフレームの絵（時刻と、そのときの置き方で薄くしたクリップ） 古い物から

        カメラ制御の板も同じ物を使う 板では前のフレームの絵をそのときの置き方で別の板にする
        """
        current = grouped(clip, groups, frame)
        trail = next((e for e in current.effects if e.enabled and e.kind == "after_image"), None)
        if trail is None:
            return
        local_frame = frame - clip.timeline_start
        strength = trail.params.get("strength")
        keep = strength.at(local_frame) if isinstance(strength, AnimatedValue) else 50.0
        fade = min(max(keep / 100.0, 0.0), 0.99)
        samples = trail.params.get("samples")
        count = int(samples) if isinstance(samples, int | float) else 12
        for back in range(min(count, local_frame), 0, -1):
            weight = fade**back
            if weight < 0.02:
                continue
            earlier = frame - back
            sample = grouped(clip, groups, earlier)
            faded = replace(
                sample,
                effects=tuple(e for e in sample.effects if e.kind != "after_image"),
                opacity=AnimatedValue(sample.opacity.at(earlier - sample.timeline_start) * weight),
            )
            yield earlier, faded

    def _draw_transition(
        self, tracks: list[Track], clip: Clip, frame: int, rate: FrameRate, depth: int
    ) -> None:
        """下のトラックの絵を、前の場面から後の場面へ切り替える（YMM4 の ``TransitionItem``）

        決まりは YMM4 に描かせた試験（``tools/ymm4_probes.py`` の 4 回目）と、
        配布されている場面切り替え 11 本を YMM4 で書き出した絵から読んだ

        - 後の場面は、いまの時刻の下の絵そのもの
        - 前の場面は、**切り替えの頭より前に始まったクリップだけ**の絵 頭と同時か後に
          始まったクリップは入れない（前に何も無ければ透明で、書き出すと黒）
          入れると、テンプレートだけを置いたときに前の場面にも後の場面が映り、
          黒からの切り替えが最初から明るく出る（ペイントトランジションで差が 249）
        - 前の場面は、範囲の中で終わる前の場面のクリップの終わり（切れ目）の直前で止まる
          それより前は動き続ける 範囲の中で終わるものが無ければ止めない
        - 進み具合は範囲の頭から終わりまで 押し出しとスライドは画面 1 枚分を動く
        - 切り替え（switch）は範囲の真ん中で入れ替わる 切れ目ではない
          （じわっと抽象化切り替えは長さ 40、切れ目 30 で、YMM4 は 20 から後の場面を出す）
        - 上のトラックには効かない
        - 場面に掛けるエフェクトは、場面の中身が描かれた範囲を絵の大きさとして見る
          原点は画面の中央のまま（:meth:`_transition_scene`）
        """
        if depth >= MAX_SCENE_DEPTH:
            return
        start, end = clip.timeline_start, clip.timeline_end
        # 前の場面に入らないクリップの終わりで止めると、前の場面のクリップが範囲の途中で
        # 動かなくなる 前の場面に入るもの（頭より前に始まったもの）だけを見る
        cut = max(
            (
                other.timeline_end
                for track in tracks
                for other in track.clips
                if other.enabled
                and self._project.draws_picture(track, other)
                and other.timeline_start < start
                and start < other.timeline_end <= end
            ),
            default=end,
        )
        before_frame = min(frame, cut - 1)
        local_frame = frame - start
        params = clip.source.params if clip.source is not None else {}
        style = str(params.get("style", "fade"))
        target = str(params.get("target", "after"))
        angle = params.get("angle")
        degrees = angle.at(local_frame) if isinstance(angle, AnimatedValue) else 0.0
        progress = ease(
            local_frame / clip.duration,
            str(params.get("easing", "linear")),
            str(params.get("easing_mode", "in")),
        )

        width, height = self._compositor.width, self._compositor.height
        full = Placement(0.0, 0.0, float(width), float(height))
        outer = self._compositor
        after = self._layer("transition_after", depth)
        after.begin((0.0, 0.0, 0.0, 0.0))
        after.draw_handle(outer.canvas.color, full, flip=False, premultiplied=True)
        before = self._layer("transition_before", depth)
        self._compositor = before
        try:
            before.begin((0.0, 0.0, 0.0, 0.0))
            # 止める前で、映るクリップがどれも頭より前に始まっているなら、前の場面は
            # 後の場面と同じ絵 描き直さずに写す
            if before_frame == frame and not self._starts_within(tracks, frame, start):
                before.draw_handle(after.canvas.color, full, flip=False, premultiplied=True)
            elif before_frame != frame:
                # 止めた前の場面は別の時刻の絵 書いた記録は再生ヘッドのコマの物と分ける
                with drawing_elsewhen():
                    self._compose_tracks(tracks, before_frame, depth + 1, started_before=start)
            else:
                self._compose_tracks(tracks, before_frame, depth + 1, started_before=start)
        finally:
            self._compositor = outer

        # AviUtl のシーンチェンジのスクリプトは前の場面に掛ける効果ではなく、切り替えそのもの
        # 前の場面の効果に混ぜると、場面へ掛けられないスクリプトとして数えられて何も起きない
        # 積んだ順にすべて走らせる 先頭の 1 本だけにすると、2 本目以降が描かれず記録にも残らない
        # 外すのは走らせる物（有効な物）だけ 切った物は前の場面の列に残し、ほかの切った効果と
        # 同じく何もしない
        scene_changes = tuple(e for e in clip.effects if e.enabled and is_scene_change(e.kind))
        before_image = self._transition_scene(
            before,
            tuple(e for e in clip.effects if not any(e is s for s in scene_changes)),
            "before",
            clip,
            local_frame,
            rate,
            depth,
        )
        after_image = self._transition_scene(
            after, clip.after_effects, "after", clip, local_frame, rate, depth
        )

        outer.begin((0.0, 0.0, 0.0, 0.0))
        if scene_changes and self._draw_scene_change(
            scene_changes,
            before_image,
            after_image,
            clip,
            local_frame,
            rate,
            scene_change_progress(local_frame, clip.duration),
        ):
            return
        direction = (math.cos(math.radians(degrees)), math.sin(math.radians(degrees)))
        travel = abs(direction[0]) * width + abs(direction[1]) * height

        def moved(amount: float) -> Placement:
            # 角度 0 で右へ、90 で下へ（画面の Y は下が正）
            return Placement(
                direction[0] * amount, direction[1] * amount, float(width), float(height)
            )

        def put(
            image: Compositor,
            placement: Placement = full,
            opacity: float = 1.0,
            blend: str = BlendMode.NORMAL,
        ) -> None:
            outer.draw_handle(
                image.canvas.color,
                placement,
                opacity=opacity,
                flip=False,
                blend=blend,
                premultiplied=True,
            )

        if style == "switch":
            put(before_image if local_frame * 2 < clip.duration else after_image)
        elif style == "fade":
            # YMM4 は黒の上の絵として sRGB の値のまま混ぜる リニアで混ぜると中間が明るく浮く
            put(before_image)
            outer.underlay((0.0, 0.0, 0.0, 1.0))
            put(after_image, opacity=progress, blend=BlendMode.SRGB_MIX)
        elif style == "push":
            put(after_image, moved(-(1.0 - progress) * travel))
            put(before_image, moved(progress * travel))
        elif style == "slide" and target == "before":
            put(after_image)
            put(before_image, moved(progress * travel))
        elif style == "slide":
            put(before_image)
            put(after_image, moved(-(1.0 - progress) * travel))
        elif target == "before":
            # 重ねるだけ 手前にする場面を後に描く
            put(after_image)
            put(before_image)
        else:
            put(before_image)
            put(after_image)

    def _draw_scene_change(
        self,
        effects: tuple[Effect, ...],
        before_image: Compositor,
        after_image: Compositor,
        clip: Clip,
        local_frame: int,
        rate: FrameRate,
        progress: float,
    ) -> bool:
        """AviUtl のシーンチェンジのスクリプトで、いまの合成先へ切り替えの絵を描く（#196）

        前の場面をオブジェクト、後の場面をフレームバッファとして走らせ、後の場面の上へ
        スクリプトの描画を重ねる（:meth:`ScriptStage.run_scene_change` 向きもそこに書いた）
        走らなければ ``False`` を返し、呼ぶ側が切り替え方どおりに描く（素通し）

        どちらの場面も黒を敷いて渡す AviUtl のフレームバッファは何も無い所も不透明な黒で
        （:meth:`_screen_picture`）、前の場面も同じ画面を描いた物なので同じにした
        前後の場面の取り方・進み具合・黒を敷くことは、実物の AviUtl で測っていない
        """
        stage = self._script_stage()
        if stage is None:  # pragma: no cover - 係は必ず作れる
            return False
        if has_lua_script(effects):
            self._note_field_lua()
        calls, failed = stage.run_scene_change(
            clip,
            effects,
            self._screen_picture(before_image),
            self._screen_picture(after_image),
            frame=local_frame,
            fps=float(rate.fps),
            progress=progress,
        )
        if failed:
            # ffi が要るスクリプト（sigma のディザ 4 本）はここへ来る 利用者の決定で ffi は
            # 許さない（配布スクリプトから任意のメモリや DLL に触れられるため） 何が走らずに
            # 素通しになったのかを、スクリプトの名前で数えて残す 何本も積んだときも数えるのは
            # 走らなかった物だけ 走った物まで数えると、どれを直せばよいか分からない
            # 前のフレームの欄の Lua の値を持ち越した配布スクリプトは、走らないかを画素で
            # 決められる 走らなかった数も欄の Lua の出どころにし、絵を送らない人の所では
            # ほかの道と同じく AI へ渡さない
            with field_lua_origin(stage.ran_from_field_lua):
                for effect in failed:
                    entry = self._script_source().get(effect.kind)
                    label = entry.label if entry is not None else effect.kind
                    global_report.note_missing(
                        f"シーンチェンジのスクリプトが走らない（素通し）: {label}"
                    )
            return False
        outer = self._compositor
        full = Placement(0.0, 0.0, float(outer.width), float(outer.height))
        outer.draw_handle(after_image.canvas.color, full, flip=False, premultiplied=True)
        outer.underlay((0.0, 0.0, 0.0, 1.0))
        self._draw_calls(self._texture_for("scene_change"), clip, calls, (), local_frame, rate, 1.0)
        return True

    def _starts_within(self, tracks: list[Track], frame: int, start: int) -> bool:
        """前の場面を描き直さず、いまの合成結果（後の場面）を写して済ませてよいかを決める

        頭以降に始まったクリップが映っていると、前の場面は後の場面と別の絵になる
        それでも写すと、前の場面に後の場面が混ざって黒から出る切り替えが明るくなる
        映っていなければ同じ絵なので、描き直す手間を省ける（``True`` は描き直しが要る）
        絵を描かないクリップは映っていないので数えない
        """
        return any(
            clip.enabled
            and clip.timeline_start >= start
            and self._project.draws_picture(track, clip)
            for track in tracks
            if (clip := track.clip_at(frame)) is not None
        )

    def _transition_scene(
        self,
        image: Compositor,
        effects: tuple[Effect, ...],
        role: str,
        clip: Clip,
        local_frame: int,
        rate: FrameRate,
        depth: int,
    ) -> Compositor:
        """場面にエフェクトを掛けた絵 掛けるものが無ければそのまま返す

        エフェクトの結果は次に掛けるまでしか残らない（中のバッファを使い回す）ので、
        別の合成先へ描き写してから返す
        """
        gpu_effects, scripts = split_effects(effects)
        # 切ったスクリプトは描かないので数えない 数えると、切ったシーンチェンジ（前の場面の
        # 列に残る）まで場面へ掛けられない穴として出る
        if any(script.enabled for script in scripts):
            global_report.note_missing("場面切り替えに積んだ AviUtl スクリプト")
        if not self._effects.has_work(gpu_effects):
            return image
        box = image.content_box()
        result = self._effects.apply(
            image.canvas,
            gpu_effects,
            frame=local_frame,
            fps=float(rate.fps),
            flip_source=False,
            duration=clip.duration,
            # 場面の絵の大きさは、中身が描かれた範囲 画面全体を絵の大きさにすると、
            # 中心点の「下端」が画面の下端になって図形ごと画面の外へ回り（ローテンション
            # トランジション）、タイルが画面の高さごとに並んで隙間が空く（リール回転風）
            # YMM4 の書き出しでは、どちらも図形の範囲で回り、並んでいた
            bounds=None
            if box is None
            else (float(box[0]), float(box[1]), float(box[2]), float(box[3])),
            # 原点は画面の中央のまま 図形のマスクは範囲ではなく原点に置かれる
            # （円形端から暗転の円は、図形が右へ寄っていても画面の中央から開いた）
            origin=(image.width / 2.0, image.height / 2.0),
            premultiplied=True,
        )
        done = self._layer(f"transition_{role}_done", depth)
        done.begin((0.0, 0.0, 0.0, 0.0))
        full = Placement(0.0, 0.0, float(done.width), float(done.height))
        done.draw_handle(result.color, full, flip=False)
        return done

    def render(self, frame: int, *, transparent: bool = False) -> np.ndarray:
        """``frame`` の合成結果を sRGB の ``(高さ, 幅, 4)`` uint8 で返す

        映像トラックを下から順に重ねる タイムラインの下のトラックが奥、
        上のトラックが手前という Premiere / AviUtl と同じ並び

        ``transparent`` なら黒を敷かず、ストレートアルファで返す プリセットの見本の絵（#277）は
        地を表示の側で選べる（暗い地・明るい地・市松）ので、黒を焼き込むと白以外の地で見られない
        """
        with self._context:
            self.compose(frame, underlay=not transparent)
            return self._compositor.read(straight=transparent)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # 走っている先読みを先に片付ける デコーダを閉じてからスレッドが動くと、
        # 解放済みのコンテナを触って落ちる 例外は握り潰す ここは後始末で、
        # 読めなかった素材より「必ず手放す」方が大事
        self._shutdown_decodes()
        # 覚えた移動軌跡の道も手放す 閉じたレンダラのぶんを次のプロジェクトまで残さない
        self._trail_paths.clear()
        self._sprites.clear()
        self._measured_sprites.clear()
        for decoder in self._decoders.values():
            decoder.close()
        self._decoders.clear()
        for audio in self._audio.values():
            audio.close()
        self._audio.clear()
        with self._context:
            for texture in self._textures.values():
                texture.release()
            self._textures.clear()
            self._effects.release()
            if self._spill is not None:
                self._spill.release()
                self._spill = None
            self._script_baker.release()
            self._script_shader.release()
            if self._grab is not None:
                self._grab.release()
            for _seen, texture in self._solid_textures.values():
                texture.release()
            self._solid_textures.clear()
            if self._white is not None:
                self._white.release()
                self._white = None
            for stage in self._cameras.values():
                stage.release()
            self._cameras.clear()
            for nested in (*self._nested.values(), *self._layers.values()):
                nested.release()
            self._nested.clear()
            self._layers.clear()
            if self._full_size is not None:
                self._full_size.release()
                self._full_size = None
            self._compositor.release()
        if self._owns_context:
            self._context.release()
        if self._scripts is not None:
            # Lua のランタイムを返す 配布物の DLL を読んだ物は次の描画係が使い回す
            self._scripts.close()
            self._scripts = None

    def _draw_clip(
        self,
        track: Track,
        clip: Clip,
        frame: int,
        rate: FrameRate,
        depth: int = 0,
        *,
        below: Compositor | None = None,
    ) -> None:
        """クリップ 1 本を描く

        ``below`` はスクリプトの ``frm`` とフレームバッファが写す合成先 別の合成先へ
        描き分けるとき（:meth:`_draw_into`）に、下の絵を溜めた外側を渡す
        """
        if self._stages_rows and _picks_rows(clip.effects):
            gpu_only, scripts = split_effects(clip.effects)
            # スクリプトを積んだ物はここでは分けない 絵は画質によらず画面の画素で渡していて、
            # 描画ごとに分ける（:meth:`_draw_calls`） ここで 1 枚にまとめると、描画 1 つずつに
            # 当たる合成モードと、スクリプトが読む下の画面が変わる
            if not scripts and self._finely(
                clip,
                gpu_only,
                clip.opacity.at(frame - clip.timeline_start),
                lambda bare: self._draw_clip(track, bare, frame, rate, depth, below=below),
            ):
                return
        if clip.scene_id is not None:
            self._draw_scene(track, clip, frame, rate, depth)
            return
        if clip.source is not None and clip.source.kind == "framebuffer":
            self._draw_framebuffer(track, clip, frame, rate, depth, below=below)
            return
        if clip.source is not None and clip.source.kind == PREVIOUS_OBJECT.kind:
            self._draw_previous(track, clip, frame, rate, depth)
            return
        local_frame = frame - clip.timeline_start
        opacity = clip.opacity.at(local_frame)
        gpu_effects, scripts = split_effects(clip.effects)
        if scripts and is_scenery(clip):
            self._draw_scripted_scenery(track, clip, gpu_effects, frame, rate, depth, below)
            return
        # スクリプトは画面の画素で数える（:meth:`_draw_scripted`） 画質を落としていても
        # 書き出しと同じ大きさの絵を渡す 縮めた絵を渡すと obj.w から決める位置や大きさがずれる
        image = (
            self._generate(clip, frame, rate, screen=True)
            if scripts and _is_generated(clip)
            else self._image_for(clip, frame, rate)
        )
        if image is None:
            return

        if scripts:
            # スクリプトは渡した絵を書き換えることがある 覚えておいた絵は渡さない
            # 生成オブジェクトは画面と同じ大きさで作るので、AviUtl と同じ「自分の大きさ」
            # （obj.w / obj.h）になるよう、色の付いた所だけを切り出して渡す
            cropped, offset = (
                _object_sized(image, self._object_box_of(clip, image))
                if _is_generated(clip)
                else (image, (0.0, 0.0))
            )
            self._draw_scripted(
                track,
                clip,
                cropped.copy(),
                gpu_effects,
                local_frame,
                rate,
                opacity,
                offset=offset,
                below=below,
            )
            return

        # 丸める前の入れ物は送る前に測る 測るときに縁取りの層のエフェクトを GPU で掛けるので、
        # 送った後に測ると、この後に読むテクスチャの結び付きを変えうる
        exact = self._exact_box(clip, image, gpu_effects, local_frame)
        texture = self._texture_for(track.id)
        texture.upload(image)

        screen_width, screen_height = self._compositor.width, self._compositor.height
        if _is_generated(clip) and (texture.width > screen_width or texture.height > screen_height):
            # 画面より大きく作った生成オブジェクト 縮めて収めず、画面の中心に等倍で置く
            self._draw_oversized(
                texture, image, clip, gpu_effects, local_frame, rate, opacity, exact=exact
            )
            return

        placement = self._media_placement(clip, texture)
        self._see_object(clip, image, placement)
        if not self._effects.has_work(gpu_effects):
            # エフェクトが無ければ中間バッファを通さない 全画面のパスが 1 回
            # 増えるだけで、エフェクト無しのクリップでも再生の余裕が削られる
            self._compositor.draw(
                texture, placement=placement, opacity=opacity, blend=self._blend(clip, gpu_effects)
            )
            return

        limit = self._spill_limit()
        buffer = _spilling_buffer(placement, screen_width, screen_height, limit)
        if buffer is None and _spilling_buffer(placement, screen_width, screen_height, 10**9):
            global_report.note_missing(
                f"画面からはみ出した所のエフェクト（置いた絵 {placement.width:.0f}x"
                f"{placement.height:.0f} が上限 {limit} を超え、画面の外は切って描いた）"
            )
        if buffer is not None:
            self._draw_spilling(
                texture,
                image,
                clip,
                gpu_effects,
                local_frame,
                rate,
                opacity,
                placement,
                buffer,
                exact=exact,
            )
            return

        result = self._effects.apply(
            texture,
            gpu_effects,
            frame=local_frame,
            fps=float(rate.fps),
            source_rect=placement.to_clip(self._compositor.width, self._compositor.height),
            duration=clip.duration,
            bounds=_placed_bounds(self._object_box_of(clip, image), image, placement),
            exact_bounds=_placed_bounds(exact, image, placement),
            following=self._following(clip),
        )
        self._see_grown(clip, self._effects, 0.0, 0.0)
        # エフェクトを通した結果は画面いっぱいで GL の向き 収め直しも反転も要らない
        self._compositor.draw_handle(
            result.color,
            Placement(0.0, 0.0, float(self._compositor.width), float(self._compositor.height)),
            opacity=opacity,
            flip=False,
            blend=self._blend(clip, gpu_effects),
        )

    def _draw_scripted_scenery(
        self,
        track: Track,
        clip: Clip,
        gpu_effects: tuple[Effect, ...],
        frame: int,
        rate: FrameRate,
        depth: int,
        below: Compositor | None,
    ) -> None:
        """スクリプトを積んだ風景の生成物を描く 風景を先に絵にしてからスクリプトへ渡す

        風景は描くエフェクト（:func:`~sashimono.effects.scenery.with_scenery` が先頭に足す）が
        GPU で描くので、CPU で作る絵は透明のまま 渡すとスクリプトは透明な画素を読み、描く
        エフェクトを後から掛けるとスクリプトの書き換えを上書きする 描くエフェクトだけで 1 枚
        描いて読み戻し、残りのエフェクトはスクリプトの後に掛ける（シーンや写しと同じ形）
        """
        drawings = tuple(effect for effect in gpu_effects if is_drawing(effect))
        rest = tuple(effect for effect in gpu_effects if not is_drawing(effect))
        # 光の中へ移した不透明度は戻さない この後は絵として渡るので、ここでしか掛けられない
        bare = _as_normal(clip, effects=drawings, opacity=AnimatedValue(1.0))
        layer = self._layer("scenery_scripted", depth)
        outer = self._compositor
        self._compositor = layer
        try:
            layer.begin((0.0, 0.0, 0.0, 0.0))
            self._draw_clip(track, bare, frame, rate, depth, below=below)
        finally:
            self._compositor = outer
        local_frame = frame - clip.timeline_start
        # ストレートアルファで読む 事前乗算のまま渡すと、半透明の粒が暗くなる
        self._draw_scripted(
            track,
            clip,
            layer.read(straight=True),
            rest,
            local_frame,
            rate,
            clip.opacity.at(local_frame),
            on_canvas=True,
            below=below,
        )

    def _draw_spilling(
        self,
        texture: Texture,
        image: np.ndarray,
        clip: Clip,
        gpu_effects: tuple[Effect, ...],
        local_frame: int,
        rate: FrameRate,
        opacity: float,
        placement: Placement,
        buffer: tuple[int, int],
        *,
        exact: Frame | None = None,
    ) -> None:
        """画面からはみ出す大きさに置いた素材（画素で置いた 4K を 1080p の作品に置いた物、
        縦の作品に作り替えた横の動画 #334）を、はみ出した所ごとエフェクトに通して置く

        画面の大きさのバッファへ置いてからエフェクトを掛けると、はみ出した所がそこで切れ、
        縮めたり動かしたりしても切れたままになる（縦の作品に作り替えた横の動画で、枠を寄せた
        側が黒い帯になった） 画面と絵の両方を含む大きさのバッファで掛け、画面の中心に重ねて置く
        バッファの中心は画面の中心と同じなので、位置の計算（画素）は変わらない
        """
        screen_width, screen_height = self._compositor.width, self._compositor.height
        width, height = buffer
        inner = Placement(
            placement.left + (width - screen_width) / 2.0,
            placement.top + (height - screen_height) / 2.0,
            placement.width,
            placement.height,
        )
        effects = self._spill_effects(width, height)
        result = effects.apply(
            texture,
            gpu_effects,
            frame=local_frame,
            fps=float(rate.fps),
            source_rect=inner.to_clip(width, height),
            duration=clip.duration,
            bounds=_placed_bounds(self._object_box_of(clip, image), image, inner),
            exact_bounds=_placed_bounds(exact, image, inner),
            # 画面はバッファの真ん中 バッファの端を画面の端と見ると、縮めて画面に収めた絵の
            # 外周が暗いまま残る（#493）
            screen=(float(screen_width), float(screen_height)),
            following=self._following(clip),
        )
        self._see_grown(clip, effects, (screen_width - width) / 2.0, (screen_height - height) / 2.0)
        self._compositor.draw_handle(
            result.color,
            Placement(
                (screen_width - width) / 2.0,
                (screen_height - height) / 2.0,
                float(width),
                float(height),
            ),
            opacity=opacity,
            flip=False,
            blend=self._blend(clip, gpu_effects),
        )

    def _spill_limit(self) -> int:
        """はみ出した素材を通すバッファの一辺の上限 GL のコンテキストの中で読む"""
        if self.spill_limit is None:
            self.spill_limit = min(
                SPILL_LIMIT,
                int(GL.glGetIntegerv(GL.GL_MAX_TEXTURE_SIZE)),
                int(GL.glGetIntegerv(GL.GL_MAX_RENDERBUFFER_SIZE)),
            )
        return self.spill_limit

    def _blend(self, clip: Clip, effects: tuple[Effect, ...], *, staging: str | None = None) -> str:
        """クリップを重ねる合成（:func:`_blend_of`） 掛けられない効果は数えない"""
        return _blend_of(clip, effects, staging=staging, draws=self._effects.draws)

    def _spill_effects(self, width: int, height: int) -> EffectProcessor:
        """はみ出した素材を通す、画面の物とは別のエフェクトの係（大きさが同じなら使い回す）

        画面の係を毎フレーム大きくして戻すと、そのたびにバッファを作り直す 1080p の動画を縦の
        1080x1920 に作り替えた作品で、1 フレームの描く時間が 7 ms から 15 ms に延びた
        別に持てば作り直すのは大きさが変わったときだけになる
        """
        effects = self._spill
        if effects is None:
            # 1 画素で作って覚えてから広げる（:meth:`_at_full_size` と同じ訳）
            effects = EffectProcessor(1, 1, self._compositor.quad)
            effects.retain_images(image_paths(self._project))
            self._spill = effects
        effects.resize(width, height)
        effects.canvas_encoded = self._encoded
        effects.pixel_scale = self._scale[0]
        return effects

    def _media_placement(self, clip: Clip, texture: Texture) -> Placement:
        """絵を置く矩形（合成先の画素）

        ``native_size`` のクリップは素材の画素の大きさで画面の中央に置く（YMM4・AviUtl の
        拡大率 100%） 大きさは届いた絵ではなく**素材の解像度**から出す 控え（プロキシ）は
        縮めて作るので、届いた絵の大きさで置くと控えの有無で大きさが変わる プレビューの
        解像度を落としているときは、プロジェクトの解像度に対する割合で縮める
        それ以外（前の版のクリップ・生成オブジェクト）は縦横比を保って画面に収める
        """
        width, height = self._compositor.width, self._compositor.height
        size = self._native_size(clip) if clip.native_size else None
        if size is None:
            return fit_placement(texture.width, texture.height, width, height)
        project_width, project_height = self._project.settings.resolution
        placed_width = size[0] * width / max(project_width, 1)
        placed_height = size[1] * height / max(project_height, 1)
        return Placement(
            (width - placed_width) / 2.0,
            (height - placed_height) / 2.0,
            placed_width,
            placed_height,
        )

    def _native_size(self, clip: Clip) -> tuple[int, int] | None:
        """素材の映像の、回転を当てた後の画素の大きさ 分からなければ ``None``

        外枠の計算（:func:`media_pixel_size`）と同じ物 別々に持つと枠と絵の大きさが食い違う
        """
        return media_pixel_size(self._project, clip)

    def object_extent(
        self, clip: Clip, frame: int
    ) -> tuple[tuple[float, float, float, float], tuple[int, int]] | None:
        """生成オブジェクトの入れ物（画素 左・上・右・下）と絵の大きさ 外枠を出すため

        描く道と同じ入れ物（:meth:`_object_box_of` 文字の枠も含む）を返す 画面より大きい絵
        （:meth:`_draw_oversized`）も同じ はみ出す長さのテキストだけ入れ物が変わらないように

        **GL を使わない** 絵は CPU で作り、同じ設定なら描いたときに覚えた物を使う 別のスレッドの
        先読みが出した絵には、画面の側のレンダラはまだ何も作っていない 選んだクリップの
        1 本ぶんだけここで作る（テキスト 1 枚で数ミリ秒 動かない字幕なら次からは覚えた物）
        """
        if not is_generated(clip):
            return None
        if is_scenery(clip):
            return self._scenery_extent()
        if split_effects(clip.effects)[1] or _picks_rows(clip.effects):
            # スクリプトか行を選ぶ効果（#655）を積んだ物は、描く側が画面の画素で作った絵を使う
            # 合成の画素で作り直すと、選んでいる間は描くたびに 2 つの大きさを作り直すことになる
            # 枠はスクリプト次第で近い値でしかないので、画面の画素の入れ物を合成の画素へ縮めて返す
            return self._screen_extent(clip, frame)
        image = self._generate(clip, frame, self._project.rate, gpu=False)
        if image is None:
            return None
        height, width = int(image.shape[0]), int(image.shape[1])
        box = self._object_box_of(clip, image)
        if box is None:
            return None
        return box, (width, height)

    def content_extent(
        self, clip: Clip, frame: int
    ) -> tuple[tuple[float, float, float, float], tuple[int, int]] | None:
        """:meth:`object_extent` と同じ形で、色の付いた範囲だけを返す（完成物の検査 #337）

        字幕が画面からはみ出すかは、見えている字の範囲で決める AviUtl2 の文字の枠は
        字の無い余白まで含むので、入れると字の収まった字幕まではみ出すと言ってしまう
        スクリプトを積んだ物は描く側の絵の作り方が違うので :meth:`object_extent` に任せる
        """
        if not is_generated(clip) or is_scenery(clip) or split_effects(clip.effects)[1]:
            return self.object_extent(clip, frame)
        image = self._generate(clip, frame, self._project.rate, gpu=False)
        if image is None:
            return None
        box = _merged_box(self._content_box_of(clip, image), None)
        if box is None:
            return None
        return box, (int(image.shape[1]), int(image.shape[0]))

    def _scenery_extent(self) -> tuple[tuple[float, float, float, float], tuple[int, int]]:
        """風景の生成物の入れ物 画面の全体

        風景は GPU のシェーダで画面の大きさの絵を描くので、CPU で作る絵は透明のまま
        透明な絵から範囲を探すと見つからず、選んでも枠と手で動かす所が出ない 絵を読み戻さずに
        済むよう、描く範囲（画面の全体）をそのまま返す
        """
        width, height = self._compositor.width, self._compositor.height
        return (0.0, 0.0, float(width), float(height)), (width, height)

    def _exact_box(
        self,
        clip: Clip,
        image: np.ndarray,
        gpu_effects: tuple[Effect, ...],
        local_frame: int,
    ) -> Frame | None:
        """画質を落としたプレビューで、生成オブジェクトの入れ物を画素の格子へ丸める前の値
        （``image`` の画素 左・上・右・下）

        縮めて作った絵の色の付いた範囲は、縁の画素が半ば覆われていても丸ごと入れる 画面の画素で
        作った絵の範囲を縮めれば、縁の画素を絵がどれだけ覆うかが分かる（:data:`_EXACT_KINDS`
        の効果だけが使う） 画面の画素の絵は縮めた絵が変わったときだけ作り直す（動かない図形や
        字幕なら 1 回） 要らないときは ``None``（``bounds`` と同じ）

        画面の画素の絵は表示の絵と同じく縁取りの層のエフェクトまで掛けて作る（広げた影の分も
        範囲に入れる） 覚えた絵と字の取り置きは変えない（:meth:`_generate` の ``keep``）
        """
        if self._scale == (1.0, 1.0) or not _is_generated(clip):
            return None
        if not any(_needs_exact(effect) for effect in gpu_effects):
            return None
        made = self._generated.get(clip.id)
        if made is None or made.image is not image:
            return None
        hit = self._exact.get(clip.id)
        if hit is not None and hit[0] == made.serial:
            box = hit[1]
        else:
            screen = self._generate(
                clip,
                clip.timeline_start + local_frame,
                self._project.rate,
                screen=True,
                keep=False,
                text=made.text,
            )
            box = None
            if screen is not None:
                content = _content_box(screen)
                # 範囲が絵の端に触れたら測らない 画面の画素の絵は一辺 MAX_CANVAS（8192）で切れる
                # ので、切れた縁を範囲にすると、表示の絵には無い境をエッジ抽出が読む（解像度は
                # 設定の画面で 8192 までだが、ファイルから読んだ作品は上限を通らない） 触れただけで
                # 切れていない絵（画面いっぱいの図形）も、表示の範囲で読むのと同じ絵になる
                if content is not None and _touches_edge(content, screen):
                    content = None
                if content is not None:
                    # 2 つの絵は同じ所を真ん中に作る 大きさの比で割ると、はみ出す物に足す余白
                    # （縮めても同じ画素数）のぶん範囲がずれるので、真ん中からの距離を縮める
                    scale_x, scale_y = self._scale
                    middle_x, middle_y = screen.shape[1] / 2.0, screen.shape[0] / 2.0
                    to_x, to_y = image.shape[1] / 2.0, image.shape[0] / 2.0
                    box = _merged_box(
                        (
                            to_x + (content[0] - middle_x) * scale_x,
                            to_y + (content[1] - middle_y) * scale_y,
                            to_x + (content[2] - middle_x) * scale_x,
                            to_y + (content[3] - middle_y) * scale_y,
                        ),
                        made.framed,
                    )
            self._exact[clip.id] = (made.serial, box)
            while len(self._exact) > _EXACT_LIMIT:
                self._exact.popitem(last=False)
        return box

    def _screen_extent(
        self, clip: Clip, frame: int
    ) -> tuple[tuple[float, float, float, float], tuple[int, int]] | None:
        """:meth:`object_extent` を画面の画素で作った絵から求め、合成の画素へ縮めた物"""
        image = self._generate(clip, frame, self._project.rate, screen=True, gpu=False)
        if image is None:
            return None
        height, width = int(image.shape[0]), int(image.shape[1])
        box = self._object_box_of(clip, image)
        if box is None:
            return None
        scale_x, scale_y = self._scale
        return (
            (box[0] * scale_x, box[1] * scale_y, box[2] * scale_x, box[3] * scale_y),
            (max(1, round(width * scale_x)), max(1, round(height * scale_y))),
        )

    def _layer(self, role: str, depth: int) -> Compositor:
        """クリップ 1 本ぶんを描く透明な合成先 役目と入れ子の深さごとに使い回す"""
        width, height = self._compositor.width, self._compositor.height
        key = (role, depth)
        layer = self._layers.get(key)
        if layer is None:
            # 1 画素で作って覚えてから広げる（:meth:`_at_full_size` と同じ訳）
            layer = Compositor(1, 1, encoded=self._encoded)
            self._layers[key] = layer
        layer.resize(width, height)
        return layer

    def _draw_into(
        self,
        layer: Compositor,
        track: Track,
        clip: Clip,
        frame: int,
        rate: FrameRate,
        depth: int,
        *,
        trail: bool = False,
        below: Compositor | None = None,
    ) -> None:
        """``clip`` だけを空の ``layer`` へ描く ``trail`` なら残像（:meth:`_draw_trail`）も描く

        ``below`` はフレームバッファとスクリプトの画面が写す絵 省けば今の合成先（下の絵を
        溜めた外側）
        """
        outer = self._compositor
        self._compositor = layer
        try:
            layer.begin((0.0, 0.0, 0.0, 0.0))
            if trail:
                self._draw_trail(track, clip, frame, rate, depth)
            # 描く先は空の layer に切り替えてある スクリプトが画面（frm）として写すのは
            # 下の絵を溜めた outer 空の方を写すと、下の絵ではなく黒を写す
            self._draw_clip(
                track, clip, frame, rate, depth, below=below if below is not None else outer
            )
        finally:
            self._compositor = outer

    def _capture(
        self, track: Track, clip: Clip, frame: int, rate: FrameRate, depth: int
    ) -> Compositor:
        """上のクリップに切り抜きの形として使わせるため、このクリップだけを別に描く

        **不透明度は当てない** 切り抜く形は、その絵が下へ重なるときの薄さではなく
        形そのもの 当てると、薄い形で切り抜かれた上のクリップまで同じだけ薄くなる
        （木製看板テロップは、板の下に不透明度 56.4%（YMM4 の設定の値）の陰の図形を敷いている
        当てていたころは板が 56.4% しか出ず、下の木枠が透けて見えていた）
        不透明度は、この形で切り抜いたクリップ自身を描くときに当たる

        形を描く間にフレームバッファが写し取った画面は、直前オブジェクトが写す絵（最初に描いた
        ときに写し取った物 :meth:`_draw_previous`）とは別の所へ置き、覚えも戻す 同じ所へ置くと、
        切り抜く直前オブジェクトの写しが、形のために後から取り直した画面（カメラの中では撮った
        板の無いカメラより下の絵だけ）になる（#650 の承認の講評）
        """
        layer = self._layer("below", depth)
        shape = at_full_opacity(clip)
        outer_role, outer_seen = self._seen_role, self._framebuffer_seen.get(depth)
        self._seen_role = "framebuffer_seen_shape"
        try:
            if stands_in_3d(shape):
                # 立体（立体の効果・小物・モデル）は撮った絵を形にする いつもの絵の道で描くと、
                # 小物とモデルは生成の絵を持たないので透明に、立体の効果の物は平らな板の形になり、
                # 上のクリップが消えるか違う形で切れる（#654 の CodeRabbit）
                self._paint(layer, partial(self._draw_standing, track, shape, frame, rate, depth))
            else:
                self._draw_into(layer, track, shape, frame, rate, depth)
        finally:
            self._seen_role = outer_role
            if outer_seen is None:
                self._framebuffer_seen.pop(depth, None)
            else:
                self._framebuffer_seen[depth] = outer_seen
        return layer

    def _draw_clipped(
        self,
        track: Track,
        clip: Clip,
        frame: int,
        rate: FrameRate,
        depth: int,
        below: Compositor | None,
    ) -> None:
        """すぐ下のクリップの形で切り抜いて重ねる（YMM4 の「上のオブジェクトでクリッピング」）

        下にクリップが無ければ、切り抜く形が無いので何も見えない 合成モードは、切り抜く前の
        透明な合成先で当てる（下の絵とは通常で重ねる）
        """
        if below is None:
            return
        layer = self._layer("clipped", depth)
        if stands_in_3d(clip):
            # 立体は撮った絵を下の形で切る（:meth:`_draw_standing`）
            self._paint(layer, partial(self._draw_standing, track, clip, frame, rate, depth))
        else:
            self._draw_into(layer, track, clip, frame, rate, depth)
        full = Placement(0.0, 0.0, float(layer.width), float(layer.height))
        layer.draw_handle(
            below.canvas.color, full, flip=False, blend=BlendMode.MASK, premultiplied=True
        )
        self._compositor.draw_handle(layer.canvas.color, full, flip=False, premultiplied=True)

    def _draw_oversized(
        self,
        texture: Texture,
        image: np.ndarray,
        clip: Clip,
        gpu_effects: tuple[Effect, ...],
        local_frame: int,
        rate: FrameRate,
        opacity: float,
        *,
        exact: Frame | None = None,
    ) -> None:
        """画面より大きい絵を、画面の中心に等倍で置く

        エフェクトは絵と同じ大きさのバッファで掛ける 画面の大きさのバッファへ先に
        置くと、そこで端が切れ、あとから回したり動かしたりしたときに切れ目が見える
        バッファの中心は画面の中心と同じなので、位置の計算（画素）は変わらない
        """
        screen_width, screen_height = self._compositor.width, self._compositor.height
        placed = Placement(
            (screen_width - texture.width) / 2.0,
            (screen_height - texture.height) / 2.0,
            float(texture.width),
            float(texture.height),
        )
        self._see_object(clip, image, placed)
        if not self._effects.has_work(gpu_effects):
            self._compositor.draw(
                texture, placement=placed, opacity=opacity, blend=self._blend(clip, gpu_effects)
            )
            return
        self._effects.resize(texture.width, texture.height)
        try:
            result = self._effects.apply(
                texture,
                gpu_effects,
                frame=local_frame,
                fps=float(rate.fps),
                duration=clip.duration,
                # 画面に収まる絵と同じ入れ物（AviUtl2 の組み方のテキストなら文字の枠も入れる）
                # 色の付いた範囲だけにすると、はみ出す長さの字だけ効果の基準が変わる
                bounds=self._object_box_of(clip, image),
                exact_bounds=exact,
                screen=(float(screen_width), float(screen_height)),
                following=self._following(clip),
            )
            self._see_grown(clip, self._effects, placed.left, placed.top)
            self._compositor.draw_handle(
                result.color,
                placed,
                opacity=opacity,
                flip=False,
                blend=self._blend(clip, gpu_effects),
            )
        finally:
            self._effects.resize(screen_width, screen_height)

    def _draw_scene(
        self, track: Track, clip: Clip, frame: int, rate: FrameRate, depth: int
    ) -> None:
        """入れ子のシーンを別の合成先に描き、1 本のクリップとして重ねる

        シーンの中の時刻は、クリップの ``source_in``（秒）と速度で決まる 素材の
        クリップと同じ決まりなので、分割やトリムをしても中身がずれない

        シーンのキャンバスは透明から始める 黒で始めると、シーンを重ねた場所の
        下の絵が隠れる
        """
        scene = self._project.find_scene(clip.scene_id) if clip.scene_id else None
        if scene is None or depth >= MAX_SCENE_DEPTH:
            return
        # 秒のまま足してから 1 度だけフレームへ落とす 別々に切り捨てると端数が 2 回落ち、
        # 1 フレーム前の絵になることがある 絵を止めた時刻も素材のクリップと同じく効かせる
        local_frame = frame - clip.timeline_start
        scene_frame = seconds_to_frame(clip.picture_time(local_frame, rate), rate)

        nested = self._nested_layer(depth + 1)
        outer = self._compositor
        # カメラの板の絵として描いている間の覚え（画面を遅らせて作る物・板の置き方・撮った画面を
        # 作る物）は、シーンの中へ持ち込まない 覚えはクリップの ID で照らすので、シーンの中に外の
        # シーンのクリップと同じ ID の物があると、中のスクリプトが外の撮った画面を読み、中の絵が
        # 外の置き方でぶれる（シーンをまたぐ ID の重なりは断っていない） 撮った画面を作る物を
        # 持ち込むと、シーンの中のフレームバッファや直前オブジェクトの描き直しが、シーンの絵では
        # なく外のカメラの画面を写す シーンの絵そのもののブラーと画面は、戻した後の
        # :meth:`_draw_nested` が使う
        held = self._screen_later, self._placing_now, self._camera_screen
        self._screen_later = self._placing_now = self._camera_screen = None
        self._compositor = nested
        try:
            nested.begin((0.0, 0.0, 0.0, 0.0))
            self._compose_timeline(scene.timeline, scene_frame, depth=depth + 1)
        finally:
            self._compositor = outer
            self._screen_later, self._placing_now, self._camera_screen = held
        self._draw_nested(track, clip, nested, local_frame, rate)

    def _nested_layer(self, depth: int) -> Compositor:
        """入れ子の絵（シーン・1 枚にまとめるグループ制御）を描く合成先 深さごとに使い回す"""
        width, height = self._compositor.width, self._compositor.height
        nested = self._nested.get(depth)
        if nested is None:
            # 1 画素で作って覚えてから広げる（:meth:`_at_full_size` と同じ訳）
            nested = Compositor(1, 1, encoded=self._encoded)
            self._nested[depth] = nested
        nested.resize(width, height)
        return nested

    def _draw_group(
        self,
        track: Track,
        group: Clip,
        targets: list[Track],
        groups: list[tuple[Track, Clip]],
        frame: int,
        rate: FrameRate,
        depth: int,
    ) -> None:
        """「1 枚の絵として扱う」グループ制御 受け持つトラックを 1 枚に重ねてから掛ける

        入れ子のシーンと同じ道で描く（透明から始めた合成先へ重ね、その絵へエフェクトと
        不透明度を掛けて外へ重ねる） 1 本ずつに掛けると、重なった半透明どうしが透けて、
        下の物が上の物越しに見える
        """
        if depth >= MAX_SCENE_DEPTH or not targets:
            return
        group = grouped(group, groups, frame)
        # 1 枚にまとめた後の絵の行を選ぶので、受け持つ物ごと画面の大きさで描く
        if (
            self._stages_rows
            and _picks_rows(group.effects)
            and self._finely(
                group,
                split_effects(group.effects)[0],
                group.opacity.at(frame - group.timeline_start),
                lambda bare: self._draw_group(track, bare, targets, [], frame, rate, depth),
            )
        ):
            return
        nested = self._nested_layer(depth + 1)
        outer = self._compositor
        self._compositor = nested
        try:
            nested.begin((0.0, 0.0, 0.0, 0.0))
            self._compose_tracks(targets, frame, depth + 1)
        finally:
            self._compositor = outer
        self._draw_nested(track, group, nested, frame - group.timeline_start, rate)

    def _cut_partners(
        self, visible: list[tuple[int, Track, Clip]]
    ) -> dict[int, tuple[Track, Clip]]:
        """``visible`` の何番目の切り抜く物（``clip_to_below``）が、どのクリップの形で切るか

        相手は並びのすぐ下に描く物 カメラ制御は間に挟まっても数えない（正面から見る表示で
        カメラを並びから外したときと同じ相手） 相手がカメラの範囲の内でも外でも同じ物を使う
        範囲の中だけから探すと、範囲の端の切り抜く物が相手を失い、カメラの絵でも平らな絵でも
        描かれなくなる すぐ下が下の絵へ掛ける物（フィルタ・場面切り替え）・グループ制御・
        1 枚にまとめるグループの受け持つ物なら、いつもの重ねと同じく相手は無い
        """
        order = self._picture_order
        # 実際に集めるか（:func:`composites`）ではなく、届く物をすべて相手から外す 立体のグループ
        # 制御や入れ子の先まで外すのは今までの絵のまま 狭めると、描かなかった切り抜きが急に出る
        bundled: set[TrackId] = set()
        for _, track, clip in visible:
            if clip.is_group and group_as_one(clip):
                bundled.update(
                    other.id
                    for _, other, _ in visible
                    if group_reaches(order, track.id, clip, other.id)
                )
        partners: dict[int, tuple[Track, Clip]] = {}
        for position, (_, _, clip) in enumerate(visible):
            if not clip.clip_to_below:
                continue
            earlier = next(
                (entry for entry in reversed(visible[:position]) if not entry[2].is_camera), None
            )
            if earlier is None:
                continue
            _, other, partner = earlier
            if (
                partner.is_group
                or partner.is_filter
                or (partner.source is not None and partner.source.kind == "transition")
                or other.id in bundled
            ):
                continue
            partners[position] = (other, partner)
        return partners

    def _camera_targets(
        self,
        camera: Track,
        frame: int,
        visible: list[tuple[int, Track, Clip]],
        cameras: Collection[TrackId],
        partners: Mapping[int, tuple[Track, Clip]],
    ) -> list[_Shot]:
        """カメラ制御が板にして撮る物 下から

        選ぶのは ``visible``（いつもの重ねが描く物 場面切り替えの前の場面では、頭より前に
        始まった物だけ）から いつもの重ねとカメラで描く物の条件を分けると、前の場面に後の
        場面の絵が入るような食い違いが出る
        下の絵へ掛ける物（フィルタ・場面切り替え）と、1 本ずつに掛けるグループ制御・ほかの
        カメラ制御は板にしない それらはいつもの重ねの道で、カメラの絵を含む下の絵へ掛かる
        1 枚にまとめるグループ制御は、受け持つトラックごと 1 枚の板にする 受け持つ物を
        別々に撮ると、外の重ねでグループがもう 1 度描き、動かしたカメラの絵に正面の絵が重なる
        ``cameras`` は今回描くカメラ制御のトラック（:meth:`_compose_visible`）
        ``partners`` は切り抜く物の相手（:meth:`_cut_partners`）
        """
        order = self._picture_order
        entries = [(track, clip) for _, track, clip in visible]
        together = composites(order, [t for t, _ in entries], entries, frame, stands=stands_in_3d)
        members, held = together.filmed, together.held_filmed
        shots: list[_Shot] = []
        for position, (_, other, clip) in enumerate(visible):
            if (
                other.id == camera.id
                or other.id in held
                or not camera_reaches(order, camera.id, frame, other.id, drawn=cameras)
            ):
                continue
            if clip.is_filter or (clip.controls_others and other.id not in members):
                continue
            if clip.source is not None and clip.source.kind == "transition":
                continue
            # 切り抜く相手は、いつもの重ねと同じく並びのすぐ下に描いた物（:meth:`_cut_partners`）
            # 範囲の外の物でもよい 間にフィルタやまとめた絵があれば相手は無い（何も描かない）
            shots.append(_Shot(other, clip, members.get(other.id, ()), partners.get(position)))
        return shots

    def _camera_stage(self, depth: int) -> CameraStage:
        """入れ子の深さ ``depth`` のカメラ制御が板を集める係"""
        stage = self._cameras.get(depth)
        if stage is None:
            stage = CameraStage()
            self._cameras[depth] = stage
        return stage

    def _draw_camera(
        self,
        track: Track,
        camera: Clip,
        shots: list[_Shot],
        frame: int,
        rate: FrameRate,
        depth: int,
        drawn: Collection[TrackId],
        *,
        picture: tuple[tuple[Effect, ...], Clip] | None = None,
    ) -> None:
        """カメラ制御 受け持つトラックの絵を 1 本ずつ板にし、3D に置いて撮ってから重ねる

        ``picture`` は（効果, 撮る立体のクリップ） 渡せば、撮った絵へカメラ自身の効果と不透明度の
        代わりにその効果を掛ける（立体 1 つを絵にする時 :meth:`_draw_standing`） 効果の経過と
        長さは立体のクリップの物 カメラの物で数えると、カメラより後に始まる立体の効果が、
        始まりの所から途中の値で掛かる（#654 の CodeRabbit） カメラの動きはカメラの時刻のまま

        板の絵はいつもの道で描く（効果・スクリプト・入れ子のシーンもそのまま） 外すのは
        固定の変形だけで、その値は板を置く位置・回転・奥行きになる 合成モードは
        板どうしの重なりに使わない（奥行きで前後を決めるので、下の絵が決まらない）
        """
        if depth >= MAX_SCENE_DEPTH or camera.source is None:
            return
        resolution = self._project.settings.resolution
        local = frame - camera.timeline_start
        view = camera_view(
            camera.source.params,
            local,
            resolution,
            camera.effects,
            rate=rate,
            start=camera.timeline_start,
        )
        layer = self._layer("camera", depth)
        stage = self._camera_stage(depth)
        stage.begin()
        # 同じ奥行きを半分ずつ混ぜるのは AviUtl1 と AviUtl2 のどちらから読んだ物も同じ
        mix = camera.source.params.get("manner") in ("aviutl", "aviutl2")
        blur = camera.source.params.get("depth_blur")
        lighting = scene_lighting(camera.effects, local)
        bloom = scene_bloom(camera.effects, local)
        depth_blur = max(blur.at(local), 0.0) if isinstance(blur, AnimatedValue) else 0.0
        outer = self._compositor

        def finish(target: Compositor, *, keep: bool, upto: StageMark | None = None) -> None:
            stage.finish(
                target,
                view,
                mix=mix,
                lighting=lighting,
                bloom=bloom,
                depth_blur=depth_blur,
                quality=self._scene_quality,
                resolution=resolution,
                keep=keep,
                upto=upto,
            )

        def screen_so_far(upto: StageMark, role: str) -> Compositor:
            # カメラより下に重ねた絵の上へ、それまでに撮った板と立体（``upto`` まで）を撮って
            # 重ねる 板だけを写すと、先に撮った赤の上のフレームバッファが黒い画面を写す
            # 光と深度ぼけも撮り終えた絵と同じに当てる
            shot_so_far = self._layer("camera_so_far", depth)
            shot_so_far.begin((0.0, 0.0, 0.0, 0.0))
            finish(shot_so_far, keep=True, upto=upto)
            # 置き場は役目（``role``）ごとに分ける 直前オブジェクトが下の物の画面を作り直しても、
            # 自分の画面を上書きしない
            shown = self._layer(role, depth)
            shown.begin((0.0, 0.0, 0.0, 0.0))
            whole = Placement(0.0, 0.0, float(shown.width), float(shown.height))
            for picture in (outer, shot_so_far):
                shown.draw_handle(picture.canvas.color, whole, flip=False, premultiplied=True)
            return shown

        outer_screen = self._camera_screen
        outer_shooting = self._shooting.get(depth)
        self._camera_screen = _CameraScreen(screen_so_far, lambda: stage.count)
        self._shooting[depth] = camera
        try:
            # 直前オブジェクトが写す「すぐ下に描いた物」は板の中でも数え、描き終えた後も残す
            # （いつもの重ねで描いた物と同じ） 外の一覧へ戻すと、カメラの範囲の外のすぐ上に
            # 置いた直前オブジェクトが、カメラの撮った物を写せずに何も描かない
            for order, shot in enumerate(shots):
                self._shoot(stage, layer, shot, order, frame, rate, depth, drawn, view)
        finally:
            self._camera_screen = outer_screen
            if outer_shooting is None:
                del self._shooting[depth]
            else:
                self._shooting[depth] = outer_shooting
        nested = self._nested_layer(depth + 1)
        nested.begin((0.0, 0.0, 0.0, 0.0))
        finish(nested, keep=False)
        if picture is None:
            self._draw_nested(track, camera, nested, local, rate)
            return
        effects, solid = picture
        shown = replace(
            at_full_opacity(camera),
            effects=effects,
            timeline_start=solid.timeline_start,
            duration=solid.duration,
        )
        if _is_plain(camera.blend_mode) or (
            _selected(camera.blend_mode) == BlendMode.NORMAL
            and _selected(solid.blend_mode) != BlendMode.NORMAL
        ):
            # 撮った絵へ掛ける効果は立体の絵の物 カメラが通常でも立体が加算などなら、越える色を
            # 見ずに前と同じ通常で描く（カメラの合成は変えない 板へ描くのは中間の画面）
            shown = replace(shown, blend_mode=_PLAIN_NORMAL)
        self._draw_nested(track, shown, nested, frame - solid.timeline_start, rate)

    def _draw_standing(
        self, track: Track, clip: Clip, frame: int, rate: FrameRate, depth: int
    ) -> None:
        """立体のクリップ 1 つ（立体の効果・小物・モデル）を既定のカメラで撮り、今の合成先へ重ねる

        切り抜く物（:meth:`_draw_clipped`）と直前オブジェクトの描き直し（:meth:`_draw_previous`）
        が使う いつもの絵の道（:meth:`_draw_clip`）で描くと、小物とモデルは生成の絵を持たないので
        透明に、立体の効果の物は平らな板のままになる（#654 の CodeRabbit） ``clip`` は当てる
        グループ制御を当て終えた物 撮った物は外の「すぐ下に描いた物」へ足さない（呼ぶ側が足す）
        """
        inner = depth
        while inner in self._shooting:
            inner += 1
        render, rest = _solid_picture_effects(clip)
        # 切り抜きは呼ぶ側が撮った絵に当てる 残すと、撮る所で相手の無い切り抜く物として何も描かない
        rest = replace(rest, clip_to_below=False)
        outer_drawn = self._drawn
        self._drawn = list(outer_drawn)
        try:
            self._draw_camera(
                track,
                _lone_camera(clip),
                [_Shot(track, rest, (), None)],
                frame,
                rate,
                inner,
                (),
                picture=(render, clip),
            )
        finally:
            self._drawn = outer_drawn

    def _solid(
        self, clip: Clip, local: int, rate: FrameRate
    ) -> tuple[np.ndarray, list[tuple[int, int, int, bool]]] | None:
        """自分で形を持つ物の頂点と絵（ランダム小物配置・モデルファイル） 描けなければ ``None``"""
        source = clip.source
        if source is None:
            return None
        if source.kind == PROPS_KIND:
            vertices = props_vertices(source.params, local, local / float(rate.fps))
            parts = [(self._white_texture().handle, 0, len(vertices), False)]
        else:
            file = source.params.get("file")
            if not isinstance(file, str) or not file:
                return None
            model = self._models.get(
                Path(file),
                source.params.get("adjust") is True,
                outside=source.params.get("outside_ai") is True,
            )
            if model is None:
                return None
            vertices = model.vertices.copy()
            parts = [
                (self._model_texture(model, texture), first, count, False)
                for texture, first, count in model.parts
            ]
        # 不透明度は頂点の色の濃さへ（立体は板の絵を持たないので、ここで掛ける）
        vertices[:, 11] *= max(0.0, min(1.0, clip.opacity.at(local)))
        return vertices, parts

    def _white_texture(self) -> Texture:
        if self._white is None:
            self._white = Texture.from_array(np.full((1, 1, 4), 255, dtype=np.uint8), srgb=False)
        return self._white

    def _model_texture(self, model: Model, path: Path | None) -> int:
        """モデルの材質の絵 読めない・開いてよくなければ白（材質の色だけで描く）

        鍵には読んだ OBJ のフォルダと範囲も入れる 素材ライブラリの登録を変えた時に、前の範囲で
        読んだ絵を使い回さない 読み直す時は :func:`read_model_texture` が読む直前に確かめ直す
        """
        if path is None:
            return self._white_texture().handle
        encoded = self._compositor.encoded
        key = (str(path), encoded, model.folder, model.scope, model.frozen is not None)
        if model.frozen is not None:
            # 書き出しの写しの絵は変わらない ファイルを見に行かない（:func:`freeze_outside_models`）
            seen: tuple[int, ...] = (id(model.frozen),)
        else:
            try:
                found = path.stat()
            except OSError:
                return self._white_texture().handle
            # 実体（装置と番号）も見る 同じ日時と大きさのままリンクで別の物へ差し替えても読み直す
            seen = (found.st_mtime_ns, found.st_size, found.st_ino, found.st_dev)
        held = self._solid_textures.get(key)
        if held is not None and held[0] == seen:
            return held[1].handle
        if held is not None:
            # 同じ場所の絵を差し替えた 古い絵は放して読み直す（モデルの読み直しとは別に見る
            # MTL や OBJ を変えずに絵だけを描き直すこともある #654 の CodeRabbit）
            held[1].release()
            del self._solid_textures[key]
        data = read_model_texture(model, path)
        image = read_image_data(data) if data is not None else None
        if image is None:
            return self._white_texture().handle
        # 板の絵と同じく事前乗算で持つ 合成がリニアなら、先に sRGB をリニアへ戻してから掛け、
        # 戻した値のまま（GPU で戻さない形で）置く sRGB の値に掛けてから GPU に戻させると、
        # 半分の白が 0.5 ではなく 0.22 になり、材質の絵や縁が暗くなる（#654 の CodeRabbit）
        alpha = image[..., 3:4].astype(np.float32) / 255.0
        colour = image[..., :3].astype(np.float32) / 255.0
        if not encoded:
            colour = np.where(colour <= 0.04045, colour / 12.92, ((colour + 0.055) / 1.055) ** 2.4)
        premultiplied = np.concatenate([colour * alpha, alpha], axis=2) * 255.0
        texture = Texture.from_array(
            np.clip(premultiplied + 0.5, 0, 255).astype(np.uint8), srgb=False
        )
        self._solid_textures[key] = (seen, texture)
        return texture.handle

    def _shoot(
        self,
        stage: CameraStage,
        layer: Compositor,
        shot: _Shot,
        order: int,
        frame: int,
        rate: FrameRate,
        depth: int,
        drawn: Collection[TrackId],
        view: CameraView,
    ) -> None:
        """カメラが撮る物 1 つを板にする いつもの重ねと同じ条件（当てるグループ制御・
        切り抜き・残像・1 枚にまとめるグループ）をここで板の作り方へ移す
        """
        resolution = self._project.settings.resolution
        target = shot.track
        groups = self._applied_groups(target.id, frame, drawn)
        clip = grouped(shot.clip, groups, frame) if groups else shot.clip
        if shot.clip.clip_to_below:
            if shot.below is None:
                return
            # 切り抜く形は下の絵の形 いつもの重ねと同じく、下も上も描画の欄まで当てた平らな絵で
            # 切り、画面の面（奥行き 0）の板にする 既定のカメラならいつもの絵と同じになる
            # 固定の変形を外して切ると、下と上で置き方が違うときに切る所がずれる
            below_track, below_clip = shot.below
            below_groups = self._applied_groups(below_track.id, frame, drawn)
            if below_groups:
                below_clip = grouped(below_clip, below_groups, frame)
            shape = self._capture(below_track, below_clip, frame, rate, depth)
            self._paint(layer, lambda: self._draw_clipped(target, clip, frame, rate, depth, shape))
            # 材質設定とカメラ制御オプションは切り抜く側の物も板へ渡す 渡さないと光沢度は既定の 70、
            # 向きは標準、裏面も描くままになり、置いた設定が効かない（#653 の CodeRabbit）
            own = frame - shot.clip.timeline_start
            facing, cull = plane_option(shot.clip.effects, own)
            stage.add(
                layer,
                (),
                0,
                resolution,
                order,
                view=view,
                facing=facing,
                cull=cull,
                gloss=gloss_of(shot.clip.effects, own),
            )
            self._drawn.append((target, clip))
            return
        if not shot.members and solid_kind(clip) is not None and _solid_picture_effects(clip)[0]:
            # 絵へ掛ける効果（色反転など）の付いた小物とモデルは、撮っているカメラで自分だけを
            # 撮って効果を掛け、その絵を撮った所へ戻す板にする（:meth:`CameraStage.add_shot`）
            # 頂点で置くだけでは効果を黙って捨て、足した効果が効かない（#654 の CodeRabbit）
            # 板にするので、ほかの板との前後は立体の中心の奥行きで決まり（立体どうしの食い込みは
            # 持たない）、影は落とさない
            render, rest = _solid_picture_effects(clip)
            camera_clip = self._shooting[depth]
            inner = depth + 1
            while inner in self._shooting:
                inner += 1
            outer_drawn = self._drawn
            self._drawn = list(outer_drawn)
            try:
                self._paint(
                    layer,
                    partial(
                        self._draw_camera,
                        target,
                        _as_normal(at_full_opacity(camera_clip)),
                        [_Shot(target, rest, (), None)],
                        frame,
                        rate,
                        inner,
                        (),
                        picture=(render, clip),
                    ),
                )
            finally:
                self._drawn = outer_drawn
            # 撮った絵は撮っているカメラの遠近が掛かり済み 遠近を打ち消す板で画面の同じ所へ戻す
            # いつもの板にすると同じ遠近がもう一度掛かる（#654 の CodeRabbit）
            _, placing = flat_effects(rest.effects)
            own = frame - clip.timeline_start
            centre = plane_pose(placing, own, None, solid=True)[:3, 3]
            stage.add_shot(layer, resolution, order, view, tuple(float(v) for v in centre))
            self._drawn.append((target, clip))
            return
        if not shot.members and solid_kind(clip) is not None:
            # 自分で形を持つ物（ランダム小物配置・モデルファイル）は絵を描かずに頂点で置く
            own = frame - clip.timeline_start
            solid = self._solid(clip, own, rate)
            if solid is not None:
                _, placing = flat_effects(clip.effects)
                _, cull = plane_option(clip.effects, own)
                vertices, parts = solid
                stage.add_solid(
                    placing,
                    own,
                    order,
                    vertices,
                    parts,
                    gloss=gloss_of(clip.effects, own),
                    cull=cull,
                    self_lit=_self_lit(clip),
                )
                self._drawn.append((target, clip))
            return
        if not shot.members:
            # 残像は前のフレームの絵を、そのときの置き方で別の板にする（いつもの重ねと同じく
            # 自分より先に描く） 今の置き方の板に重ねると、動いた跡が残らない
            for earlier, faded in self._trail_samples(shot.clip, groups, frame):
                flat, placing = flat_effects(faded.effects)
                # 前のコマの板を描く間の記録も、再生ヘッドのコマの物と分ける（:meth:`_draw_trail`）
                with drawing_elsewhen():
                    self._plane(
                        stage,
                        layer,
                        target,
                        _as_normal(faded, effects=flat),
                        placing,
                        earlier,
                        rate,
                        depth,
                        order,
                        view,
                    )
        flat, placing = flat_effects(clip.effects)
        picture = _as_normal(clip, effects=flat)
        self._plane(
            stage, layer, target, picture, placing, frame, rate, depth, order, view, shot.members
        )
        if not shot.members:
            self._drawn.append((target, clip))

    def _plane(
        self,
        stage: CameraStage,
        layer: Compositor,
        track: Track,
        picture: Clip,
        placing: Sequence[Effect],
        frame: int,
        rate: FrameRate,
        depth: int,
        order: int,
        view: CameraView,
        members: tuple[Track, ...] = (),
    ) -> None:
        """固定の変形を外した ``picture`` を ``layer`` に描き、``placing`` で置く板にする

        ``members`` があれば 1 枚にまとめるグループ制御で、受け持つトラックを 1 枚に描く
        板の絵は画面の大きさの合成先に描く 画面より大きな物（素材の画素で置いた大きな絵を
        縮めて置く物・奥へ置いて小さく撮る大きな板など）は端で切れるので、切れたら縮めて
        描き直し、置くときに同じだけ広げる 中身の範囲は 1 回だけ測り、板にする所へ渡す
        （測るたびに GPU を待つ）
        """
        resolution = self._project.settings.resolution
        shrink = 1.0
        # 板の中の入れ子のシーンにもカメラがあると、そちらもここを通る 外の覚えを戻す
        outer_seeing, outer_seen = self._seeing_objects, self._object_seen
        outer_placing = self._placing_now
        outer_later = self._screen_later
        # フレームバッファとスクリプトの画面は、カメラより下の絵と先に撮った板を写す 板を描く
        # 合成先の外側（カメラより下の絵だけ）を写すと、先に撮った物が入らない 作るのは
        # 先に撮った板をすべて描き直す重い仕事なので、読まれる時まで待つ（位置を動かすだけの
        # スクリプトを積んだ絵が並ぶと、読まないのに板の数の二乗だけ描き直す） いつも読む
        # フレームバッファだけは先に作る
        camera = self._camera_screen
        made: list[Compositor] = []
        # この絵を撮る前の板と立体の数 直前オブジェクトが後でこの絵を描き直すときも、同じ画面を作る
        upto = camera.count() if camera is not None else StageMark(0, 0)
        if camera is not None:
            camera.marks[picture.id] = upto

        def screen_now() -> Compositor:
            if not made and camera is not None:
                made.append(camera.make(upto, "camera_screen"))
            return made[0] if made else self._compositor

        screen = (
            screen_now()
            if camera is not None
            and picture.source is not None
            and picture.source.kind == "framebuffer"
            else None
        )
        if camera is not None:
            self._screen_later = (picture.id, screen_now)
        self._seeing_objects = True
        try:
            fitted = False
            while True:
                drawn = (
                    picture
                    if shrink == 1.0
                    else replace(picture, effects=(*picture.effects, _shrunk(shrink)))
                )
                self._object_seen = None
                # 縮めて描くときは、縮めた後に戻してから置く（3D で同じだけ広げる） 置き方の
                # 動きを縮めた絵の上で数えると、動きが縮めた割合だけ大きく見える
                self._placing_now = (
                    picture.id,
                    tuple(placing) if shrink == 1.0 else (_shrunk(1.0 / shrink), *placing),
                )
                if members:
                    self._paint(
                        layer,
                        partial(
                            self._draw_group, track, drawn, list(members), [], frame, rate, depth
                        ),
                    )
                else:
                    self._draw_into(layer, track, drawn, frame, rate, depth, below=screen)
                box = layer.content_box()
                if fitted or box is None:
                    break
                if shrink <= _SMALLEST_PLANE or not _reaches_layer(layer, box):
                    # 半分ずつ縮めると、ちょうど収まる大きさより小さく描いてから広げることが
                    # ある（画面の 2 倍の絵は 1/2 でちょうど端に触れ、1/4 で描いて 4 倍に広げて
                    # ぼやける） 収まった範囲から、1 つ前の倍率でちょうど収まっていたと分かれば
                    # そこへ戻して、もう 1 度だけ描く 2 のべき乗でない倍率（ちょうど収まる倍率）
                    # にすると、画素が半端に混ざって AviUtl2 との差が増えた（probe9 m_big400_ref
                    # 0.00 → 0.25）
                    fit = _fitting_shrink(layer, box, shrink) if shrink < 1.0 else shrink
                    if fit < shrink * 2.0 * 0.999:
                        break
                    shrink, fitted = shrink * 2.0, True
                    continue
                shrink /= 2.0
            seen = self._object_seen
        finally:
            self._seeing_objects, self._object_seen = outer_seeing, outer_seen
            self._placing_now = outer_placing
            self._screen_later = outer_later
        if box is None:
            return
        # 入れ物は縮める前の値（変形より前に決まる） 自分の絵の物だけを使う 入れ子のシーンや
        # スクリプトの中で描いた別のクリップの入れ物を使うと、支点が中の物の所になる
        pivot = mirror = None
        if seen is not None and seen[0] == picture.id:
            if seen[1] is not None:
                pivot = screen_box(layer, seen[1], resolution)
            if seen[2] is not None:
                mirror = screen_box(layer, seen[2], resolution)
        own = frame - picture.timeline_start
        # カメラ制御オプションと材質設定は板の絵を作る側（固定の変形でない物）に残っている
        facing, cull = plane_option(picture.effects, own)
        shape = shape_of(picture.effects)
        if shape is not None:
            # 立方体・球体・簡易変形は描いた絵を形の面に貼る
            stage.add_shape(
                layer,
                placing,
                own,
                resolution,
                order,
                shape_vertices(shape, own, placing),
                box=box,
                shrink=shrink,
                gloss=gloss_of(picture.effects, own),
                cull=cull,
                pivot=pivot,
                mirror=mirror,
            )
            return
        stage.add(
            layer,
            placing,
            own,
            resolution,
            order,
            view=view,
            shrink=shrink,
            facing=facing,
            cull=cull,
            gloss=gloss_of(picture.effects, own),
            box=box,
            pivot=pivot,
            mirror=mirror,
        )

    def _paint(self, layer: Compositor, draw: Callable[[], None]) -> None:
        """空にした ``layer`` を合成先にして ``draw`` を描く"""
        outer = self._compositor
        self._compositor = layer
        try:
            layer.begin((0.0, 0.0, 0.0, 0.0))
            draw()
        finally:
            self._compositor = outer

    def _see_object(
        self, clip: Clip, image: np.ndarray, placement: Placement, bounds: Frame | None = None
    ) -> None:
        """カメラ制御の板を描いている間だけ、``clip`` の入れ物（合成の画素）を覚える"""
        if not self._seeing_objects:
            return
        if bounds is None:
            bounds = _placed_bounds(self._object_box_of(clip, image), image, placement)
        # エフェクトが無ければ入れ物は変わらない 掛けたときは :meth:`_see_grown` が書き換える
        self._object_seen = (clip.id, bounds, bounds)

    def _following(self, clip: Clip) -> tuple[Effect, ...]:
        """``clip`` がカメラ制御の板の絵なら、外で掛ける板の置き方（モーションブラーが数える物）

        入れ子のシーンやスクリプトの中で描いた別のクリップには渡さない その置き方で動くのは
        板の絵の全体で、中の 1 本ではない
        """
        placing = self._placing_now
        if placing is None or placing[0] != clip.id:
            return ()
        return placing[1]

    def _see_grown(self, clip: Clip, effects: EffectProcessor, left: float, top: float) -> None:
        """エフェクトを掛けた後の入れ物を覚える ``left``・``top`` はバッファを置いた所（合成の画素）

        領域拡張の後の反転は広げた入れ物の中心で裏返す 掛ける前の入れ物だけを覚えると、
        カメラ制御の板へ後から掛ける反転が広げた分だけずれる
        """
        seen = self._object_seen
        if not self._seeing_objects or seen is None or seen[0] != clip.id:
            return
        x0, y0, x1, y1 = effects.object_box
        self._object_seen = (clip.id, seen[1], (x0 + left, y0 + top, x1 + left, y1 + top))

    def _draw_nested(
        self, track: Track, clip: Clip, nested: Compositor, local_frame: int, rate: FrameRate
    ) -> None:
        """入れ子に描いた 1 枚の絵へ、`clip` のエフェクトと不透明度を掛けて今の合成先へ重ねる"""
        outer = self._compositor
        width, height = outer.width, outer.height
        gpu_effects, scripts = split_effects(clip.effects)
        full = Placement(0.0, 0.0, float(width), float(height))
        opacity = clip.opacity.at(local_frame)
        if scripts:
            # スクリプトは CPU の画像を書き換える作り シーンの絵を 1 枚読み戻して渡す
            # （毎フレームの往復になるので、スクリプトを積んだシーンだけで行う）
            # ストレートアルファで読む 事前乗算のまま渡すと、シーンの半透明の所が暗くなる
            self._draw_scripted(
                track,
                clip,
                nested.read(straight=True),
                gpu_effects,
                local_frame,
                rate,
                opacity,
                on_canvas=True,
            )
            return
        if not self._effects.has_work(gpu_effects):
            outer.draw_handle(
                nested.canvas.color,
                full,
                opacity=opacity,
                flip=False,
                blend=self._blend(clip, gpu_effects),
                premultiplied=True,
            )
            return
        result = self._effects.apply(
            nested.canvas,
            gpu_effects,
            frame=local_frame,
            fps=float(rate.fps),
            flip_source=False,
            duration=clip.duration,
            premultiplied=True,
            following=self._following(clip),
        )
        outer.draw_handle(
            result.color, full, opacity=opacity, flip=False, blend=self._blend(clip, gpu_effects)
        )

    def _draw_framebuffer(
        self,
        track: Track,
        clip: Clip,
        frame: int,
        rate: FrameRate,
        depth: int = 0,
        *,
        below: Compositor | None = None,
    ) -> None:
        """それまでに重ねた画面を写し取り、エフェクトを掛けて重ねる

        キャンバスは描いている最中なので、そのまま読みながら同じキャンバスへ描くことは
        できない いったん別のバッファへ写す キャンバスは事前乗算アルファで溜まって
        いるので、そう伝えて渡す 合成は透明な下地から始まるので、伝えないと半透明の
        縁が暗くなる

        ``below`` は別の空の合成先へ描き分けているとき（:meth:`_draw_into`）の、下の絵を
        溜めた外側 いまの合成先は空なので、そちらを写すと黒い画面で全体を覆う

        AviUtl スクリプトを積んでいれば、写し取った画面を CPU へ読み戻して渡す
        毎フレームの往復になるので、積んでいるクリップだけで行う
        """
        local_frame = frame - clip.timeline_start
        gpu_effects, scripts = split_effects(clip.effects)
        width, height = self._compositor.width, self._compositor.height
        screen = below if below is not None else self._compositor
        with self._context:
            if self._grab is None:
                self._grab = Framebuffer(width, height)
            self._grab.resize(width, height)
            GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, screen.canvas.handle)
            GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER, self._grab.handle)
            GL.glBlitFramebuffer(
                0, 0, width, height, 0, 0, width, height, GL.GL_COLOR_BUFFER_BIT, GL.GL_NEAREST
            )
            # 写し取った画面は黒の上に置いた絵にする YMM4 は何も無い所も不透明な黒として
            # 写すので、反転すると白くなる 透明のまま渡すと反転しても黒のまま残る
            # AviUtl2 は透明のまま写す（``transparent``） 半分に縮めて重ねた写しの黒い所が、
            # 下の四角を隠さなかった（#195）
            origin = clip.source
            if origin is None or origin.params.get("transparent") is not True:
                self._compositor.underlay((0.0, 0.0, 0.0, 1.0), target=self._grab)
            # 直前オブジェクトが写すのは、このとき写し取った絵（:meth:`_draw_previous`）
            # 後から写し直すと、自分が置いた縮めた写しまで入る（#195 の探り po05）
            seen = self._layer(self._seen_role, depth)
            seen.begin((0.0, 0.0, 0.0, 0.0))
            seen.draw_handle(
                self._grab.color,
                Placement(0.0, 0.0, float(width), float(height)),
                flip=False,
                premultiplied=True,
            )
            self._framebuffer_seen[depth] = clip.id
            if scripts:
                grabbed = self._layer("framebuffer", depth)
                grabbed.begin((0.0, 0.0, 0.0, 0.0))
                grabbed.draw_handle(
                    self._grab.color,
                    Placement(0.0, 0.0, float(width), float(height)),
                    flip=False,
                    premultiplied=True,
                )
                self._draw_scripted(
                    track,
                    clip,
                    grabbed.read(),
                    gpu_effects,
                    local_frame,
                    rate,
                    clip.opacity.at(local_frame),
                    on_canvas=True,
                )
                return
            source: Framebuffer = self._grab
            if self._effects.has_work(gpu_effects):
                source = self._effects.apply(
                    self._grab,
                    gpu_effects,
                    frame=local_frame,
                    fps=float(rate.fps),
                    flip_source=False,
                    duration=clip.duration,
                    premultiplied=True,
                    following=self._following(clip),
                )
            self._compositor.draw_handle(
                source.color,
                Placement(0.0, 0.0, float(width), float(height)),
                opacity=clip.opacity.at(local_frame),
                flip=False,
                blend=self._blend(clip, gpu_effects),
                # エフェクトを通した結果はストレートアルファ 写しただけなら事前乗算のまま
                premultiplied=source is self._grab,
            )

    def _draw_previous(
        self, track: Track, clip: Clip, frame: int, rate: FrameRate, depth: int
    ) -> None:
        """すぐ下に描いたクリップの絵を、自分の描画の欄で置き直す（AviUtl の 直前オブジェクト）

        AviUtl2 に描かせると、下の四角の位置は足されず自分の位置にだけ写り、下に掛けた
        単色化は写った（#195） 下のクリップの描画の欄（反転・配置）を外して画面の真ん中に
        描き、その絵を入れ子のシーンと同じく 1 枚の絵として自分のエフェクトへ渡す

        下の不透明度と合成方法も写さない AviUtl ではどちらも位置と同じ 標準描画 の項目で、
        写さなかった位置と同じ扱いにした AviUtl2 で測り、下を不透明度 50 にしても写しは
        不透明のまま、灰の下地の上で下を加算にしても写しは通常で重なった 下が上のオブジェクトで
        クリッピングされていても、写しは切る前の絵だった 下に何も無ければ何も描かない
        """
        before = self._drawn
        if not before:
            return
        below_track, below_clip = before[-1]
        below_clip = at_full_opacity(below_clip)
        picture = _as_normal(
            below_clip,
            effects=tuple(
                effect
                for effect in below_clip.effects
                if not (effect.fixed and effect.kind in PICTURE_FIXED)
            ),
        )
        # 直前オブジェクトを重ねたときは下の写しをさらに写す 段ごとに合成先を分けないと、
        # 写している最中の絵へ下の写しを描き込んでしまう
        layer = self._layer(f"previous{len(before)}", depth)
        if (
            below_clip.source is not None
            and below_clip.source.kind == "framebuffer"
            and self._framebuffer_seen.get(depth) == below_clip.id
        ):
            # 下がフレームバッファなら、写し取ったときの絵をそのまま使う AviUtl2 で下の四角を
            # 写したフレームバッファ（拡大率 50・Y -250）を写すと、下の四角が元の大きさで
            # 自分の位置にだけ出た（#195 の探り po05） 描き直すと、フレームバッファが置いた
            # 縮めた写しまで写し取られて入る フレームバッファのエフェクトは掛けていない
            # （測っていない）
            layer.begin((0.0, 0.0, 0.0, 0.0))
            layer.draw_handle(
                self._layer("framebuffer_seen", depth).canvas.color,
                Placement(0.0, 0.0, float(layer.width), float(layer.height)),
                flip=False,
                premultiplied=True,
            )
        else:
            # 下のクリップにとっての「すぐ下」は、自分より 1 つ前まで
            self._drawn = before[:-1]
            # カメラの中では、下の物のスクリプトが読む画面を、下の物を撮った時の画面にする
            # （:meth:`_plane` と同じく読まれる時に作る） 描き直す合成先は空の板なので、そのまま
            # では写しだけが空の画面を読む
            camera = self._camera_screen
            outer_later = self._screen_later
            if camera is not None and below_clip.id in camera.marks:
                upto = camera.marks[below_clip.id]
                self._screen_later = (
                    below_clip.id,
                    lambda: camera.make(upto, f"camera_screen_previous{len(before)}"),
                )
            try:
                if stands_in_3d(picture):
                    # 立体は撮り直す いつもの絵の道で描くと、小物とモデルは透明に、立体の効果の
                    # 物は平らな板になる（#654 の CodeRabbit）
                    self._paint(
                        layer,
                        partial(self._draw_standing, below_track, picture, frame, rate, depth),
                    )
                else:
                    # 残像は本体とは別に前のフレームを描いて作る ここで描かないと、下のクリップ
                    # には付いている残像が写しにだけ無い
                    self._draw_into(layer, below_track, picture, frame, rate, depth, trail=True)
            finally:
                self._drawn = before
                self._screen_later = outer_later

        local_frame = frame - clip.timeline_start
        opacity = clip.opacity.at(local_frame)
        gpu_effects, scripts = split_effects(clip.effects)
        full = Placement(0.0, 0.0, float(layer.width), float(layer.height))
        if scripts:
            # スクリプトは CPU の画像を書き換える作り 写した絵を 1 枚読み戻して渡す
            # ストレートアルファで読む 事前乗算のまま渡すと、半透明の所が暗くなる
            self._draw_scripted(
                track,
                clip,
                layer.read(straight=True),
                gpu_effects,
                local_frame,
                rate,
                opacity,
                on_canvas=True,
            )
            return
        if not self._effects.has_work(gpu_effects):
            self._compositor.draw_handle(
                layer.canvas.color,
                full,
                opacity=opacity,
                flip=False,
                blend=self._blend(clip, gpu_effects),
                premultiplied=True,
            )
            return
        result = self._effects.apply(
            layer.canvas,
            gpu_effects,
            frame=local_frame,
            fps=float(rate.fps),
            flip_source=False,
            duration=clip.duration,
            premultiplied=True,
            following=self._following(clip),
        )
        self._compositor.draw_handle(
            result.color, full, opacity=opacity, flip=False, blend=self._blend(clip, gpu_effects)
        )

    def _draw_filter(
        self, track: Track, clip: Clip, frame: int, rate: FrameRate, depth: int
    ) -> None:
        """それまでに重ねた絵へエフェクトを掛けて、掛けた絵で置き換える（フィルタのクリップ）

        フレームバッファ（:meth:`_draw_framebuffer`）と違い、黒を敷かず上へも重ねない
        黒を敷くと入れ子のシーンの中で外の絵を隠し、上へ重ねると縮めたり動かしたりする
        エフェクトで元の絵が後ろに残る 不透明度は掛ける前と後の混ぜ具合で、
        合成方法は使わない（AviUtl のフィルタオブジェクトにも無い）

        掛けるのはいまの合成先に溜まった絵だけ シーンの中なら、そのシーンの下の段だけに効く
        """
        gpu_effects, scripts = split_effects(clip.effects)
        if not scripts and not self._effects.has_work(gpu_effects):
            return
        local_frame = frame - clip.timeline_start
        opacity = clip.opacity.at(local_frame)
        if opacity <= 0.0:
            return
        outer = self._compositor
        width, height = outer.width, outer.height
        full = Placement(0.0, 0.0, float(width), float(height))
        # 描いている最中のキャンバスは、読みながら同じ所へ描けない 先に別の合成先へ写す
        before = self._layer("filter_before", depth)
        before.begin((0.0, 0.0, 0.0, 0.0))
        before.draw_handle(outer.canvas.color, full, flip=False, premultiplied=True)
        after = self._layer("filter_after", depth)
        after.begin((0.0, 0.0, 0.0, 0.0))
        if scripts:
            # スクリプトは CPU の画像を書き換える作り 写した絵を 1 枚読み戻して渡す
            # 不透明度はここでは当てない 置き換えるときに混ぜ具合として 1 度だけ当てる
            # スクリプトの絵は素材と同じストレートアルファとして重なる 事前乗算のまま
            # 渡すと、半透明の所で不透明度が 2 回掛かって暗くなる
            self._compositor = after
            try:
                self._draw_scripted(
                    track,
                    _as_normal(clip),
                    before.read(straight=True),
                    gpu_effects,
                    local_frame,
                    rate,
                    1.0,
                    on_canvas=True,
                    # 合成先は空の after に切り替えてある 画面として写すのは下の絵を
                    # 溜めた outer 空の方を写すと黒一色の絵で下の絵を置き換える
                    below=outer,
                )
            finally:
                self._compositor = outer
        else:
            result = self._effects.apply(
                before.canvas,
                gpu_effects,
                frame=local_frame,
                fps=float(rate.fps),
                flip_source=False,
                duration=clip.duration,
                premultiplied=True,
            )
            after.draw_handle(result.color, full, flip=False)
        outer.draw_handle(
            after.canvas.color,
            full,
            opacity=opacity,
            flip=False,
            blend=BlendMode.REPLACE,
            premultiplied=True,
        )

    def _draw_scripted(
        self,
        track: Track,
        clip: Clip,
        image: np.ndarray,
        gpu_effects: tuple[Effect, ...],
        local_frame: int,
        rate: FrameRate,
        opacity: float,
        offset: tuple[float, float] = (0.0, 0.0),
        *,
        on_canvas: bool = False,
        below: Compositor | None = None,
    ) -> None:
        """AviUtl スクリプトを積んだクリップを描く

        ``below`` は ``obj.copybuffer`` の ``frm`` で読む合成先（:meth:`_screen_picture`）

        スクリプトは「何回・どこへ・どう変形して描くか」を返す 1 回とは限らない
        （残像や複製を作るスクリプトがある）ので、返ってきた分だけ合成する

        スクリプトは**画面（プロジェクトの解像度）の画素**で動かす 画質を落としたプレビューでも、
        スクリプトが見る画面の大きさ・絵の大きさ（obj.w）・トラックバーの値は書き出しと同じで、
        返ってきた位置と大きさを描く直前に合成の画素へ縮める スクリプトの値はどれが画素かを
        定義から読めない（``--track@`` に単位が無い）ので、値ではなく結果の方を縮める
        ``on_canvas`` は ``image`` が合成の画素の絵（写し取った画面・シーン）のとき 画面の
        画素へ引き伸ばしてから渡す
        """
        stage = self._script_stage()
        if stage is None:
            return

        scale_x, scale_y = self._scale
        if on_canvas and (scale_x, scale_y) != (1.0, 1.0):
            image = _resized(image, self._project.settings.resolution)
        #: 描画ごとに掛ける効果の並び（配置の固定の欄より前） 無ければ前と同じ組み方
        orders: tuple[tuple[Effect, ...], ...] | None = None
        if has_lua_script(clip.effects):
            self._note_field_lua()
            # 欄に書いた Lua（#594）の前の GPU の効果は、Lua を走らせる前の絵へ掛ける
            # 並びのまま渡し、掛けずに残った物だけを後で掛ける
            wanted = {id(effect) for effect in gpu_effects if not effect.fixed}
            ordered = tuple(
                effect
                for effect in clip.effects
                if effect.enabled and (is_scripted_kind(effect.kind) or id(effect) in wanted)
            )
            # 下に重ねた画面（frm）は作品の欄の Lua にも読ませる AviUtl2 のスクリプト制御も
            # obj.copybuffer で読め、読んで今の絵に混ぜる作品がある 欄の Lua のランタイムは
            # io・os・load と DLL のモジュールを持たないので、読んだ画素を外へ出す道は無く、
            # 届くのはこのフレームの絵だけ（#594 で確かめた） 止めると AviUtl2 と違う絵になる
            calls, orders = stage.run_ordered(
                clip,
                ordered,
                image,
                frame=local_frame,
                fps=float(rate.fps),
                layer=self._layer_number(clip, track),
                framebuffer=lambda: self._screen_picture(self._screen_of(clip, below)),
            )
            gpu_effects = tuple(effect for effect in gpu_effects if effect.fixed)
        else:
            calls = stage.run(
                clip,
                script_effects(clip.effects),
                image,
                frame=local_frame,
                fps=float(rate.fps),
                layer=self._layer_number(clip, track),
                framebuffer=lambda: self._screen_picture(self._screen_of(clip, below)),
            )
        self._draw_calls(
            self._texture_for(track.id),
            clip,
            calls,
            gpu_effects,
            local_frame,
            rate,
            opacity,
            offset,
            orders=orders,
        )

    def _draw_calls(
        self,
        texture: Texture,
        clip: Clip,
        calls: tuple[DrawCall, ...],
        gpu_effects: tuple[Effect, ...],
        local_frame: int,
        rate: FrameRate,
        opacity: float,
        offset: tuple[float, float] = (0.0, 0.0),
        *,
        orders: tuple[tuple[Effect, ...], ...] | None = None,
        staging: str | None = None,
    ) -> None:
        """スクリプトが返した描画を、いまの合成先へ順に重ねる

        位置と大きさは画面の画素で返ってくるので、描く直前に合成の画素へ縮める
        （:meth:`_draw_scripted`）
        ``orders`` は描画ごとに掛ける効果の並び（:meth:`ScriptStage.run_ordered`） GPU の効果と
        ``obj.effect`` の要求を欄の並びどおりに混ぜてある 無ければ GPU の効果を要求の前に置く
        ``staging`` は :meth:`_draw_placed_first` が空の一時の画面へ置くときの元の合成 元が通常なら
        1 を越える色を止めずに置き、止めるのは本当の下の絵へ重ねる最後の 1 回にする（#648）
        """
        scale_x, scale_y = self._scale
        screen_width, screen_height = self._project.settings.resolution

        def shrunk(point: tuple[float, float]) -> tuple[float, float]:
            return point[0] * scale_x, point[1] * scale_y

        # スクリプトが obj.effect で頼んだ効果は、置き場所を決める固定の欄（配置・反転）より
        # 先に掛ける AviUtl でもスクリプトの中の効果は 標準描画 の前に掛かる 後に掛けると、
        # 動かした後の絵を切ることになり、位置を変えた菱形が斜めの切り落としで消えていた
        leading = tuple(effect for effect in gpu_effects if not effect.fixed)
        placing = tuple(effect for effect in gpu_effects if effect.fixed)
        for index, call in enumerate(calls):
            ahead = orders[index] if orders is not None else leading + requested_effects(call)
            combined = ahead + placing
            alpha = opacity * call.alpha
            # スクリプトの絵は画面の画素で届いている 縮めて置いてからでは行を選べない
            # ``obj.effect`` で頼んだ物は走らせるまで分からないので、ここで 1 つずつ見る
            if (
                self._stages_rows
                and _picks_rows(combined)
                and self._finely(
                    clip,
                    combined,
                    alpha,
                    partial(
                        self._draw_lone_call,
                        texture,
                        replace(call, alpha=1.0),
                        combined,
                        local_frame,
                        rate,
                        offset,
                    ),
                    staging=staging,
                )
            ):
                continue
            texture.upload(call.image)
            transform = _call_transform(call, offset)
            # 切ってあるオフスクリーン描画は境目にしない 境目にすると、掛からない効果のために
            # 後ろの効果が画面の上へ回り、画面の端から数えて切る
            cut = next(
                (
                    at
                    for at, effect in enumerate(combined)
                    if effect.enabled and effect.kind == OFFSCREEN_KIND
                ),
                None,
            )
            plain = (
                call.quad is None
                and transform.is_flat
                and transform.matrix(screen_width, screen_height) == IDENTITY
            )
            if cut is not None and not plain:
                self._draw_placed_first(
                    texture,
                    clip,
                    call,
                    combined[:cut],
                    combined[cut:],
                    local_frame,
                    rate,
                    opacity,
                    offset,
                )
                continue

            if call.quad is not None:
                shifted = tuple((x + offset[0], y + offset[1], z) for x, y, z in call.quad)
                # 遠近は画面の画素で写してから縮める カメラの距離は画面の画素で決まっている
                projected = [project(point, screen_width, screen_height) for point in shifted]
                points = [shrunk(point) for point in projected if point is not None]
                if len(points) != 4:
                    # カメラを越えた隅がある 写せる隅だけで描くと形の違う板になる
                    continue
                uv = None
                if call.uv is not None:
                    uv = tuple(
                        (u / max(texture.width, 1), v / max(texture.height, 1)) for u, v in call.uv
                    )
                self._draw_on_quad(
                    texture,
                    (points[0], points[1], points[2], points[3]),
                    _as_corners(uv),
                    combined,
                    local_frame,
                    rate,
                    alpha,
                    self._blend(clip, combined, staging=staging),
                    clip.duration,
                    _content_box(call.image) if combined else None,
                )
                continue

            if not transform.is_flat:
                corners = transform.corners(
                    texture.width, texture.height, screen_width, screen_height
                )
                if corners is None:
                    continue
                self._draw_on_quad(
                    texture,
                    (
                        shrunk(corners[0]),
                        shrunk(corners[1]),
                        shrunk(corners[2]),
                        shrunk(corners[3]),
                    ),
                    None,
                    combined,
                    local_frame,
                    rate,
                    alpha,
                    self._blend(clip, combined, staging=staging),
                    clip.duration,
                    _content_box(call.image) if combined else None,
                )
                continue

            placed = transform.placement(texture.width, texture.height, screen_width, screen_height)
            placement = Placement(
                placed.left * scale_x,
                placed.top * scale_y,
                placed.width * scale_x,
                placed.height * scale_y,
            )
            # 回転の行列はクリップ空間（画面の幅と高さを 1 にした物差し）で決まるので、
            # 画面の画素で求めた物がそのまま小さい合成にも当たる
            matrix = transform.matrix(screen_width, screen_height)

            if not self._effects.has_work(combined):
                self._compositor.draw(
                    texture,
                    placement=placement,
                    opacity=opacity * call.alpha,
                    blend=self._blend(clip, combined, staging=staging),
                    matrix=matrix,
                )
                continue

            result = self._effects.apply(
                texture,
                combined,
                frame=local_frame,
                fps=float(rate.fps),
                source_rect=placement.to_clip(self._compositor.width, self._compositor.height),
                duration=clip.duration,
                bounds=_placed_bounds(_content_box(call.image), call.image, placement),
                # 結果を回して重ねる物は、バッファの端が画面の中に見える
                screen=None if matrix == IDENTITY else OFF_SCREEN,
            )
            self._compositor.draw_handle(
                result.color,
                Placement(0.0, 0.0, float(self._compositor.width), float(self._compositor.height)),
                opacity=opacity * call.alpha,
                flip=False,
                blend=self._blend(clip, combined, staging=staging),
                matrix=matrix,
            )

    def _draw_lone_call(
        self,
        texture: Texture,
        call: DrawCall,
        effects: tuple[Effect, ...],
        local_frame: int,
        rate: FrameRate,
        offset: tuple[float, float],
        clip: Clip,
    ) -> None:
        """スクリプトの描画 1 つだけを、決まった効果の並びで今の合成先へ描く（:meth:`_finely`）"""
        self._draw_calls(
            texture,
            replace(clip, effects=effects),
            (call,),
            (),
            local_frame,
            rate,
            1.0,
            offset,
            orders=(effects,),
        )

    def _draw_placed_first(
        self,
        texture: Texture,
        clip: Clip,
        call: DrawCall,
        head: tuple[Effect, ...],
        tail: tuple[Effect, ...],
        local_frame: int,
        rate: FrameRate,
        opacity: float,
        offset: tuple[float, float],
    ) -> None:
        """オフスクリーン描画を持つ、回すか四隅で置く描画 置いてから後ろの効果を画面へ掛ける

        オフスクリーン描画の後ろの効果は、置き終えた画面の座標で掛ける約束（クリッピングは
        画面の端から切る） 回す行列や四隅は効果を掛けた後に当たるので、効果の係には画面を
        渡せない 前の効果だけを掛けて空の画面へ置き、画面の大きさの絵へ後ろを掛けて重ねる
        合成モードは重ねるときに当てる 空の画面へ置くときに当てると、下の絵が無いまま混ぜる
        """
        layer = self._layer("placed_first", 0)
        outer = self._compositor
        # 形を変えない効果（塗る・色を変える）だけなら置いた板のまま 掛けた後の範囲を写し直すと、
        # 絵の一部を切り出して貼る板で、貼った所と範囲が食い違う
        moved = self._effects.has_work(head) and not _keeps_shape(head)
        self._compositor = layer
        try:
            layer.begin((0.0, 0.0, 0.0, 0.0))
            self._draw_calls(
                texture,
                # 掛けるのは前の効果だけなので、クリップの効果も前だけにする 後ろに残すと、
                # 後ろにだけある効果の印（1 を越える色 #648）で置く道まで替わる
                _as_normal(clip, effects=head),
                # クリップの不透明度と描画ごとの不透明度（call.alpha）は、後ろの効果を掛けた後に
                # 重ねるときに掛ける 回さずに描く道と同じ 先に掛けると、透明度の反転が薄めた
                # （0 なら透明な）層を不透明にして画面を覆い、回したときだけ違う絵になる
                (replace(call, alpha=1.0),),
                (),
                local_frame,
                rate,
                1.0,
                offset,
                orders=(head,),
                # 元の合成を渡す 置き換えた通常で決めると、加算などのクリップでも越えた分を残す
                staging=clip.blend_mode,
            )
        finally:
            self._compositor = outer
        # 四隅は描いた後に求める 絵は描くときに板の絵へ送るので、前に求めると前の描画の
        # 絵の大きさで写す
        corners = self._placed_corners(texture, call, offset)
        if moved:
            # 前の効果は絵を動かし、広げ、切りうる 掛けた後の絵の範囲を、置いたときと同じ
            # 写し方で画面へ写して後ろへ渡す 置く前の板のままだと、動いた絵の抜けた所が
            # 板の中と見られ、透明度の反転で黒く不透明になる
            corners, mask = self._moved_corners(texture, call, offset, corners)
        else:
            mask = None
        full = Placement(0.0, 0.0, float(outer.width), float(outer.height))
        bounds = _extent(corners, outer)
        if bounds is not None and mask is not None:
            # 斜めの切り出しと動いた範囲が一部だけ重なる 重ねた所の外接の四角で範囲を狭め、
            # 重ねた所の形も添える 四角だけでは、四角と板の両方に入る交差の外（板の中の三角）を
            # 透明度の反転が絵の中と見て黒で不透明にする 重ならなければ何も描いていない時と同じ
            xs = [x for piece in mask for x, _ in piece]
            ys = [y for piece in mask for _, y in piece]
            left, top = max(bounds[0], min(xs)), max(bounds[1], min(ys))
            right, bottom = min(bounds[2], max(xs)), min(bounds[3], max(ys))
            bounds = (left, top, right, bottom) if left < right and top < bottom else None
        if corners is not None and bounds is None:
            # 板に何も描いていないか、板が合成の外 範囲が分からないときと違い、縁を画面の
            # 真ん中の大きさの無い四角にして渡す 後ろの透明度の反転は画面全体を板の外として
            # 白にする 描画ごと省くと、その白い画面まで消える
            middle_x, middle_y = outer.width * 0.5, outer.height * 0.5
            bounds = (middle_x, middle_y, middle_x, middle_y)
            corners = None
            mask = None
        result = self._effects.apply(
            layer.canvas,
            tail,
            frame=local_frame,
            fps=float(rate.fps),
            flip_source=False,
            duration=clip.duration,
            # 置いた絵が載る範囲を絵の縁として渡す 渡さないと縁が画面全体になり、後ろの
            # 透明度の反転が絵の外の何も無い所を縁の中と見て、白でなく黒で不透明にする
            # 斜めの板は外接の四角の角が板の外なので、四隅も渡して形で見分けさせる
            bounds=bounds,
            quad=corners,
            mask=mask,
            premultiplied=True,
        )
        outer.draw_handle(
            result.color,
            full,
            opacity=opacity * call.alpha,
            flip=False,
            blend=self._blend(clip, head + tail),
        )

    def _moved_corners(
        self,
        texture: Texture,
        call: DrawCall,
        offset: tuple[float, float],
        corners: tuple[tuple[float, float], ...] | None,
    ) -> tuple[
        tuple[tuple[float, float], ...] | None,
        tuple[tuple[tuple[float, float], ...], ...] | None,
    ]:
        """前の効果を掛けた後の絵の範囲を、置いた板と同じ写し方で写した四隅（合成の画素）と、
        板の中で絵を描いた凸の多角形の並び（合成の画素 板の四隅で足りれば ``None``）

        効果は合成の大きさのバッファの中で、置き場（:meth:`_draw_calls` と同じ）へ置いた絵に
        掛かり、置き場の四角から板の四隅への写しで画面へ貼られる 写せなければ四隅は ``None``
        （後ろは範囲を知らずに掛ける）
        """
        if corners is None:
            return None, None
        width, height = self._compositor.width, self._compositor.height
        transform = _call_transform(call, offset)
        source: tuple[tuple[float, float], ...]
        if call.quad is not None or not transform.is_flat:
            scale_x, scale_y = self._scale
            placed_width, placed_height = texture.width * scale_x, texture.height * scale_y
            anchor = Placement(
                (width - placed_width) / 2.0,
                (height - placed_height) / 2.0,
                placed_width,
                placed_height,
            )
            if call.quad is not None and call.uv is not None:
                # 絵の一部を切り出して貼る板 切り出した四隅（バッファの中の位置）が板の四隅へ
                # 写る（:meth:`_draw_on_quad` と同じ対応）
                source = tuple(
                    (
                        anchor.left + u / max(texture.width, 1) * anchor.width,
                        anchor.top + v / max(texture.height, 1) * anchor.height,
                    )
                    for u, v in call.uv
                )
            else:
                source = _rect_points(anchor)
        else:
            screen_width, screen_height = self._project.settings.resolution
            placed = transform.placement(texture.width, texture.height, screen_width, screen_height)
            scale_x, scale_y = self._scale
            anchor = Placement(
                placed.left * scale_x,
                placed.top * scale_y,
                placed.width * scale_x,
                placed.height * scale_y,
            )
            source = _rect_points(anchor)
        rows = homography(
            (source[0], source[1], source[2], source[3]),
            (corners[0], corners[1], corners[2], corners[3]),
        )
        if rows is None:
            # 潰れた UV（四隅が一直線）は写しを作れないが、描く側は一次の写しで板全体へ貼る
            # 範囲ごと捨てると、後ろの透明度の反転が画面全体を板の中と見て、板の外を黒で
            # 不透明にする 板の四隅は描いた所を囲むので、そのまま渡す（PR #649 の 39 回目）
            return corners, None
        left, top, right, bottom = self._effects.picture_extent()
        if call.quad is not None and call.uv is not None:
            # 切り出して貼る板は、切り出した所の外を描かない（:meth:`_draw_on_quad`） 動いた後の
            # 範囲を切り出した所の外まで写すと、何も描いていない板の外を板の中と取り違え、
            # 透明度の反転がそこを黒で不透明にする 切り出した所と重ねた所までにする
            clipped = _clip_to_cut(source, (left, top, right, bottom))
            if clipped is _NO_OVERLAP:
                return _NOTHING_DRAWN, None
            if clipped is None:
                # 範囲が斜めの切り出しを一部だけ含む 重ねた所は 8 頂点までの多角形で、四隅の
                # 口へは渡せない 板の四隅のまま、写した多角形を形として別に添える
                # 範囲を捨てると、後ろの透明度の反転が画面全体を板の中と見て黒で覆う
                # 描く側と同じ 2 つの三角に分けて切り、三角ごとの対応で板へ写す
                # （:func:`_drawn_parts`）
                board = homography(_UNIT_CORNERS, (corners[0], corners[1], corners[2], corners[3]))
                if board is None:
                    return corners, None
                pieces: list[tuple[tuple[float, float], ...]] = []
                for triangle, unit in _drawn_parts(source):
                    kept = _cut_polygon(triangle, (left, top, right, bottom))
                    if len(kept) < 3:
                        continue
                    polygon = self._mapped_polygon(
                        board, [_on_board(triangle, unit, point) for point in kept]
                    )
                    if polygon is None:
                        return corners, None
                    pieces.append(polygon)
                if not pieces:
                    return _NOTHING_DRAWN, None
                return corners, tuple(pieces)
            if clipped is _WHOLE_CUT:
                # 範囲が斜めの切り出しを丸ごと含む 描いたのは板の中だけなので板の四隅のまま
                return corners, None
            left, top, right, bottom = clipped
        moved: list[tuple[float, float]] = []
        for x, y in ((left, top), (right, top), (right, bottom), (left, bottom)):
            u, v, w = rows @ np.array((x, y, 1.0))
            if abs(w) < 1e-9:
                return None, None
            moved.append((float(u / w), float(v / w)))
        return tuple(moved), None

    @staticmethod
    def _mapped_polygon(
        rows: np.ndarray, polygon: list[tuple[float, float]]
    ) -> tuple[tuple[float, float], ...] | None:
        """多角形を ``rows`` で写した多角形 写せなければ ``None``

        板の写し（射影）は直線を直線へ写すので、頂点だけを写せば凸の形のまま
        """
        mapped: list[tuple[float, float]] = []
        for x, y in polygon:
            u, v, w = rows @ np.array((x, y, 1.0))
            if abs(w) < 1e-9:
                return None
            mapped.append((float(u / w), float(v / w)))
        return tuple(mapped)

    def _placed_corners(
        self, texture: Texture, call: DrawCall, offset: tuple[float, float]
    ) -> tuple[tuple[float, float], ...] | None:
        """描画が置かれる板の四隅（合成の画素、左上が原点） 写せなければ ``None``"""
        scale_x, scale_y = self._scale
        screen_width, screen_height = self._project.settings.resolution
        if call.quad is not None:
            shifted = [(x + offset[0], y + offset[1], z) for x, y, z in call.quad]
            points = [project(point, screen_width, screen_height) for point in shifted]
        else:
            corners = _call_transform(call, offset).corners(
                texture.width, texture.height, screen_width, screen_height
            )
            points = list(corners) if corners is not None else []
        placed = [point for point in points if point is not None]
        if len(placed) != 4:
            return None
        return tuple((x * scale_x, y * scale_y) for x, y in placed)

    def _note_field_lua(self) -> None:
        """このフレームで作品の欄の Lua を走らせる ここから後にこのフレームで書く記録は、
        すべて欄の Lua の出どころにする（絵を送らない人の所では AI へ渡さない）

        欄の Lua は画面の画素を読み、描いた絵・置いた値・数のどれにも画素から作った物を入れて
        後ろへ渡せる 受け取る道（上のクリップが読む画面・場面切り替えの前後の場面・失敗した
        ときの素通しの数・スクリプトが診断に混ぜた値）を 1 本ずつ見分けると、見分けていない道が
        残る そこで、走らせた所から後は道を問わずにまとめて印を付ける 走らせる前に書いた記録は
        このフレームの欄の Lua の画素を知りえない 前のフレームから持ち越す物は配布スクリプトの
        ランタイムだけで、そちらはランタイムが印を持ち越す（:class:`LuaScriptRuntime`）
        """
        if self._field_lua_undo is None:
            self._field_lua_undo = start_field_lua_origin()

    def _layer_number(self, clip: Clip, track: Track | None = None) -> int:
        """スクリプトへ渡す ``obj.layer`` 絵を描くトラックの奥から何本目か（1 から）

        混合トラックでは AviUtl のレイヤー番号と同じ（:mod:`sashimono.compat.layers`） 0 のまま
        渡すと、PSDToolKit のようにレイヤー番号で字幕や口パクの状態を分けるスクリプトで、
        別のレイヤーのオブジェクトどうしが同じ状態を書き換え合う
        どこにも無いクリップ（切り替えの途中に作る物など）は 1

        ``track`` は置かれたトラック 分かる所では渡す フィルタや切り抜きは描く前にクリップを
        作り直す（``replace``）ので、実体で引けずに識別子へ落ち、別のシーンに同じ識別子の
        クリップがあるとそちらの番号になる トラックはタイムラインの物をそのまま渡している
        """
        cached = self._layer_numbers
        if cached is None or cached[0] is not self._project:
            # クリップの実体で引く 識別子だけで引くと、別のシーンに同じ識別子のクリップがある
            # プロジェクト（識別子はタイムラインをまたいで重ならないと確かめていない）で、後から
            # 数えたシーンの番号が前の番号を上書きする 実体はプロジェクトを持っている間は
            # 生きているので ``id()`` が変わらない 描くときに作り直したクリップは識別子で引く
            # （そのときは先に数えたメインのタイムラインの番号）
            by_object: dict[int, int] = {}
            by_id: dict[ClipId, int] = {}
            timelines = (self._project.timeline, *(s.timeline for s in self._project.scenes))
            for timeline in timelines:
                # 絵を描くトラック（映像と混合）をまとめて奥から数える 種類ごとに数えると、
                # 映像と混合のトラックが並ぶタイムラインで両方に同じ番号が渡り、番号で状態を
                # 分けるスクリプトで別のトラックの状態が混ざる 混合だけなら今までと同じ番号
                for layer, placing in enumerate(timeline.picture_tracks(), 1):
                    by_object[id(placing)] = layer
                    for placed in placing.clips:
                        by_object[id(placed)] = layer
                        by_id.setdefault(placed.id, layer)
            cached = (self._project, by_object, by_id)
            self._layer_numbers = cached
        _, by_object, by_id = cached
        if track is not None and id(track) in by_object:
            return by_object[id(track)]
        return by_object.get(id(clip), by_id.get(clip.id, 1))

    def _screen_of(self, clip: Clip, below: Compositor | None) -> Compositor | None:
        """スクリプトを積んだ ``clip`` が画面として読む合成先

        カメラ制御の板の絵なら、ここで初めて先に撮った板を重ねた絵を作る（:meth:`_plane`）
        """
        later = self._screen_later
        if later is not None and later[0] == clip.id:
            return later[1]()
        return below

    def _screen_picture(self, below: Compositor | None = None) -> np.ndarray:
        """それまでに重ねた画面を、スクリプトへ渡す絵にする（``obj.copybuffer`` の ``frm``）

        ``below`` は読む合成先 省けばいまの合成先 フィルタのクリップは掛けた結果を空の
        合成先へ描くので、下の絵を溜めた外側の合成先を渡す（:meth:`_draw_filter`）

        AviUtl のフレームバッファは何も描いていない所も不透明な黒 :meth:`_draw_framebuffer`
        と同じく黒を敷いて写す 透明のまま渡すと、アクリル矩形のように下の絵をぼかして
        透かす板が、何も無い所で透明になって消える

        描いている最中の合成先は読みながら同じ所へ描けないので、いったん別の所へ写す
        大きさは画面の画素 画質を落としたプレビューでも、スクリプトが切り出す量
        （``obj.w`` から決める）は書き出しと同じにしておく（:meth:`_draw_scripted`）
        """
        source = below if below is not None else self._compositor
        width, height = source.width, source.height
        with self._context:
            if self._grab is None:
                self._grab = Framebuffer(width, height)
            self._grab.resize(width, height)
            GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, source.canvas.handle)
            GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER, self._grab.handle)
            GL.glBlitFramebuffer(
                0, 0, width, height, 0, 0, width, height, GL.GL_COLOR_BUFFER_BIT, GL.GL_NEAREST
            )
            source.underlay((0.0, 0.0, 0.0, 1.0), target=self._grab)
            copied = self._layer("script_framebuffer", 0)
            copied.begin((0.0, 0.0, 0.0, 0.0))
            copied.draw_handle(
                self._grab.color,
                Placement(0.0, 0.0, float(width), float(height)),
                flip=False,
                premultiplied=True,
            )
            picture = copied.read()
        if self._scale != (1.0, 1.0):
            picture = _resized(picture, self._project.settings.resolution)
        return picture

    def _draw_on_quad(
        self,
        texture: Texture,
        corners: Corners,
        uv: Corners | None,
        effects: tuple[Effect, ...],
        local_frame: int,
        rate: FrameRate,
        opacity: float,
        blend: str,
        duration: int = 0,
        box: tuple[int, int, int, int] | None = None,
    ) -> None:
        """絵を四角形へ貼る エフェクトがあれば、先に平らなまま掛けてから貼る

        エフェクトは画面と同じ大きさのバッファで動く 傾けてから掛けると、
        ぼかしや縁取りの幅まで遠近で歪む 平らな板に掛けてから板ごと傾けるのが
        AviUtl の見え方と同じ

        絵は画面の画素の大きさで届く（スクリプトの絵） 画質を落としていれば、バッファへは
        合成の画素へ縮めて置く 縮めずに置くと、エフェクトの掛かり方が絵に対して半分になり、
        小さいバッファから絵がはみ出して切れる
        """
        width, height = self._compositor.width, self._compositor.height
        own = Placement(0.0, 0.0, float(texture.width), float(texture.height))
        if not self._effects.has_work(effects):
            self._compositor.draw_mapped(
                texture.handle,
                source=own,
                anchor=own,
                corners=corners,
                opacity=opacity,
                blend=blend,
                uv=uv,
            )
            return

        scale_x, scale_y = self._scale
        placed_width, placed_height = texture.width * scale_x, texture.height * scale_y
        centred = Placement(
            (width - placed_width) / 2.0,
            (height - placed_height) / 2.0,
            placed_width,
            placed_height,
        )
        result = self._effects.apply(
            texture,
            effects,
            frame=local_frame,
            fps=float(rate.fps),
            source_rect=centred.to_clip(width, height),
            duration=duration,
            bounds=_placed_bounds(box, None, centred, texture.width, texture.height),
            # この後で四角へ貼るので、バッファの端は画面の端ではない
            screen=OFF_SCREEN,
        )
        if uv is not None:
            # 絵の一部だけを貼るときは、切り出す四隅を結果のバッファの中の位置へ
            # 読み替えて貼る 外接矩形にまとめると、斜めに切り出した形が崩れる
            # 結果のバッファは GL の向き（下が 0）なので、縦は裏返す
            placed = tuple(
                (
                    (centred.left + u * centred.width) / width,
                    1.0 - (centred.top + v * centred.height) / height,
                )
                for u, v in uv
            )
            self._compositor.draw_mapped(
                result.color,
                source=own,
                anchor=own,
                corners=corners,
                opacity=opacity,
                blend=blend,
                uv=_as_corners(placed),
            )
            return
        self._compositor.draw_mapped(
            result.color,
            source=Placement(0.0, 0.0, float(width), float(height)),
            anchor=centred,
            corners=corners,
            opacity=opacity,
            flip=False,
            blend=blend,
        )

    def _script_source(self) -> ScriptCatalog | ScriptSnapshot:
        """台本を引く所 書き出しは写し、プレビューは共有の一覧"""
        if self._script_snapshot is not None:
            return self._script_snapshot
        return script_catalog()

    def _script_stage(self) -> ScriptStage | None:
        """スクリプトを走らせる係 初めて必要になったときに作る

        Lua ランタイムの用意は数ミリ秒かかる スクリプトを使わない
        プロジェクトでその代金を払わせない
        """
        if self._scripts is None:
            self._scripts = ScriptStage(
                self._script_source(),
                screen=self._project.settings.resolution,
                apply_effects=self._script_baker.apply,
                run_shader=self._script_shader.run,
            )
        else:
            # スクリプトへ見せる画面は画質に関わらずプロジェクトの解像度（:meth:`_draw_scripted`）
            self._scripts.set_screen(*self._project.settings.resolution)
        # 自分が描いている作品の値を入れる 作品を替えるまで、古い作品は古い値のまま描く
        self._scripts.set_field_lua_held(self._project.field_lua_held)
        return self._scripts

    def _waveform_audio(
        self, clip: Clip, source: GeneratedSource, local_frame: int, rate: FrameRate
    ) -> tuple[np.ndarray, int] | None:
        """音声波形が描く音と、そのレート 1 チャンネルで、今の時刻から

        線は横幅ぶん、スペクトラムは頭の :func:`spectrum_window` ぶんを使う
        サンプルはプロジェクトの音のレート（AviUtl2 は 44.1kHz の書き出しで 1 画素
        1 サンプルだった） クリップの外（頭より前・終わりより先）は 0 実物も最後の
        フレームでは、終わりから先が平らな線になっていた（素材の続きを読むと、そこに音が出る）
        """
        if source.kind != "shape" or source.params.get("shape") != "waveform":
            return None
        decoder = self._audio_decoder_for(clip, source)
        if decoder is None:
            return None
        sample_rate = decoder.sample_rate
        seconds = clip.source_in + local_frame * rate.frame_duration * clip.speed
        end_ms = source.params.get("audio_end_ms")
        remaining: Fraction | None = None
        if isinstance(end_ms, int) and not isinstance(end_ms, bool) and end_ms >= 0:
            remaining = (Fraction(end_ms, 1000) - seconds) * sample_rate / clip.speed
            if remaining <= 0:
                # 読む範囲（AviUtl の 再生範囲）をもう過ぎている 実物は平らな線も出さず、
                # 何も描かなかった（再生位置を 10,10 にした見本が 81 フレームとも真っ黒）
                return None

        width = source.params.get("width")
        # 横幅は素の数でも持てる（設定の決まり） 数を既定の 800 に置き換えると、
        # 描く幅より読む音が短くなり、右側が平らな線になる
        if isinstance(width, AnimatedValue):
            wide = width.at(local_frame)
        elif isinstance(width, int | float) and not isinstance(width, bool):
            wide = float(width)
        else:
            wide = 800.0
        # 描く大きさの上限より多くは読まない 壊れた横幅で何億サンプルも読んで止まらないように
        span = max(1, round(min(wide, float(MAX_CANVAS)))) if math.isfinite(wide) else 800
        count = max(span, spectrum_window(sample_rate))
        speed = float(clip.speed)
        # 読み始めは時刻の少し前 デコーダはシークした所からリサンプラを作り直すので、
        # 読み始めの位置で同じ時刻のサンプルが僅かに変わる（この曲で振幅 0.01〜0.05）
        # 前と同じ位置から読み、実物と突き合わせた線の絵を変えない（時刻ちょうどから
        # 読むと、76 フレーム目の差が 0.50 から 0.78 へ開いた）
        lead = int(_WAVEFORM_PREROLL * speed)
        first = int(seconds * sample_rate) - lead
        raw = decoder.read(first, lead + int(np.ceil(count * speed)) + 1)[lead:]
        # float32 のまま平均する 既定の float64 にすると、毎フレーム型を変えて配列を作り直す
        mono = raw.mean(axis=1, dtype=np.float32) if raw.ndim == 2 else raw
        # 速く回すと 1 画素に何サンプルも入る 間引いて 1 画素 1 サンプルに合わせる
        picked = (np.arange(count) * speed).astype(int).clip(0, max(len(mono) - 1, 0))
        samples = mono[picked].astype(np.float32) if len(mono) else np.zeros(count, np.float32)
        # 今の時刻からの位置（サンプル） クリップの終わりより先を 0 にする
        # 窓は今の時刻から先だけを見るので、クリップの頭より前は読まない
        offset = np.arange(count)
        after = float((clip.duration - local_frame) * rate.frame_duration * sample_rate)
        samples[offset >= round(after)] = 0.0
        if remaining is not None:
            samples[offset >= int(np.ceil(float(remaining)))] = 0.0
        return samples, sample_rate

    def _audio_decoder_for(self, clip: Clip, source: GeneratedSource) -> AudioDecoder | None:
        """音声波形の音を読む係 素材を持つクリップならその素材、無ければ設定の道

        素材とストリームの番号とレートの組で持つ 道だけで持つと、音声を複数持つ素材で
        2 本目を選んだクリップにも 1 本目の波形が出る
        """
        key = _waveform_key(self._project, clip, source)
        if key is None:
            return None
        decoder = self._audio.get(key)
        if decoder is not None:
            self._audio.move_to_end(key)
            return decoder
        if key in self._audio_missing:
            return None
        path, stream_index, rate = key
        stream = stream_index if stream_index else None
        try:
            decoder = AudioDecoder(path, sample_rate=rate, channels=2, stream_index=stream)
            if decoder.info.channels == 1:
                # モノラルの素材を 2 チャンネルへ広げると、変換が振幅を 0.7 倍に落とす
                # 素材のままの 1 チャンネルで読み、波形の振れ幅を変えない
                decoder.close()
                decoder = AudioDecoder(path, sample_rate=rate, channels=1, stream_index=stream)
        except (ProbeError, OSError):
            # 開けない音は何度も開き直さない 毎フレーム探しに行って再生が止まる
            # （プロジェクトを差し替えたときに忘れて、置き直した素材を読み直す）
            self._audio_missing.add(key)
            return None
        self._audio[key] = decoder
        while len(self._audio) > MAX_OPEN_DECODERS:
            _, evicted = self._audio.popitem(last=False)
            evicted.close()
        return decoder

    def _image_for(self, clip: Clip, frame: int, rate: FrameRate) -> np.ndarray | None:
        """クリップの元絵 素材由来と生成オブジェクトの両方をここで扱う"""
        if _is_generated(clip):
            return self._generate(clip, frame, rate)
        return self._decode(clip, frame, rate)

    def _generate(
        self,
        clip: Clip,
        frame: int,
        rate: FrameRate,
        *,
        screen: bool = False,
        gpu: bool = True,
        keep: bool = True,
        text: str | None = None,
    ) -> np.ndarray | None:
        """素材を持たないクリップ（テキスト・図形）の絵を作る

        ふつうは合成の画素で作る（画質を落としたプレビューでは縮めて作る）
        ``screen`` なら画面（プロジェクトの解像度）の画素で作る スクリプトへ渡す絵で、
        スクリプトは書き出しと同じ大きさの絵を相手に位置や大きさを数える

        縁取りの層のエフェクト（#273）は GPU で掛ける ``gpu`` が偽（外枠を出すだけで、
        GL のコンテキストの外から呼ばれる :meth:`object_extent`）なら、描いて覚えた絵があれば
        それを返し、無ければ層のエフェクトを掛けずに作る（覚えない 覚えると、次に描くときに
        掛けた絵を作り直すことになり、選んでいる間は描くたびに 2 回作る）

        ``keep`` が偽なら覚えた絵を読みも書きもしない（範囲を測るだけの絵 :meth:`_exact_box`）
        覚えた絵は 1 クリップに 1 枚なので、測る絵で置き換えると表示の絵を毎フレーム作り直す
        位置だけが動くテキストの字は、測る側の棚（:attr:`_measured_sprites`）に取り置く
        本文に埋め込みの Lua があっても走らせ直さず、表示の絵を描いたときの本文 ``text`` を使う
        Lua の状態は描く物すべてで共有なので、走らせ直すと測った本文が表示と違ったり、走らせた
        跡が後のクリップに見えたりする 本文が無ければ測らない（``None``）
        """
        source = clip.source
        if source is None:
            return None
        local_frame = frame - clip.timeline_start
        spoken = source.params.get("text") if source.kind == "text" else None
        if isinstance(spoken, str) and has_embedded(spoken) and not keep:
            if text is None:
                return None
            source = source.with_param("text", text)
        elif isinstance(spoken, str) and has_embedded(spoken):
            # 埋め込んだ Lua は描くたびに走らせる 時刻で数え上げる字幕のように、
            # フレームごとに文字が変わるため
            stage = self._script_stage()
            if stage is not None:
                expanded = stage.expand_text(
                    spoken,
                    frame=local_frame,
                    fps=float(rate.fps),
                    duration=clip.duration,
                    # 設定欄の書体を ``obj.getfont`` から読めるようにする
                    # 渡さないと、合成フォントのエイリアスが大きさも字間も
                    # 既定値で組み、設定欄をいじっても絵が変わらない
                    font=text_font(source.params, local_frame),
                    layer=self._layer_number(clip),
                )
                source = source.with_param("text", expanded)
        # 画面の左上から数えた線の点（YMM4 のペン）は、ここで画面の大きさを引いて中心からの点へ
        # 直す 絵を描く所は広げた絵や縮めたプレビューの大きさしか知らず、画面の左上が分からない
        source = corner_points_centred(source, *self._project.settings.resolution)
        if screen:
            canvas, scale = self._project.settings.resolution, (1.0, 1.0)
        else:
            canvas, scale = (self._compositor.width, self._compositor.height), self._scale
        width, height = source_canvas(
            source, *canvas, frame=local_frame, scale=scale, fps=float(rate.fps)
        )
        # 測る絵で縁取りの層のエフェクトを掛けきれなかった印（:meth:`_stroke_baker`）
        # 表示の絵とは違う層で求めた範囲を使わないよう、立ったら測らない（``None``）
        failed: list[bool] | None = None if keep else []
        moved = self._moving_text(
            clip,
            source,
            local_frame,
            rate,
            (width, height),
            scale,
            gpu=gpu,
            keep=keep,
            failed=failed,
        )
        if failed:
            return None
        if moved is not None:
            return moved
        # 同じ絵をもう一度作らない テキストは 1 枚で数ミリ秒かかり、動かない字幕を
        # 何本も重ねたタイムラインでは、そこが再生の足を引っ張る
        # 時間で変わらない絵は、フレームを鍵に入れない（毎フレーム作り直さない）
        when = local_frame if _varies_over_time(source) else -1
        # 長さも鍵に入れる 移動軌跡の先端の向きはクリップの終わりまでの動きで決まるので、
        # 伸び縮みさせただけのクリップに前の長さの絵を出さないように
        # 切り出し位置と速度は音声波形が読む音の位置を決める 変えたのに前の波形が出ないように
        key = (
            source.kind,
            width,
            height,
            scale,
            when,
            clip.duration,
            clip.source_in,
            clip.speed,
            # 縁取りの層も鍵に入れる 層を足しても前の絵が出続けないように
            # 読む音（:data:`_HEARD_AT`）より前に置く 後ろへ足すと、読む音を見る所が設定の
            # 指紋を読み、音の無い波形があるだけで、どの文字や図形の絵も作り直しになる
            repr(source.strokes) if source.strokes else None,
            # 音声波形は読む音（素材の道・ストリーム・レート）も鍵に入れる 素材を
            # 繋ぎ直したりストリームを選び直したりしても、前の音の波形が出ないように
            _waveform_key(self._project, clip, source)
            if source.params.get("shape") == "waveform"
            else None,
            _fingerprint(source.params),
        )
        cached = self._generated.get(clip.id) if keep else None
        if cached is not None and cached.key == key:
            return cached.image
        baked = has_stroke_effects(source)
        stroke_effects = None
        if baked and gpu:
            stroke_effects = self._stroke_baker(clip, local_frame, rate, scale, failed=failed)
        heard = self._waveform_audio(clip, source, local_frame, rate)
        image, framed = render_source_framed(
            source,
            width,
            height,
            frame=local_frame,
            fps=float(rate.fps),
            duration=clip.duration,
            audio=heard[0] if heard is not None else None,
            audio_rate=heard[1] if heard is not None else 44100,
            trail_paths=self._trail_paths,
            scale=scale,
            stroke_effects=stroke_effects,
        )
        if failed:
            return None
        if image is not None and ((baked and not gpu) or not keep):
            return image
        if image is not None:
            self._generated.pop(clip.id, None)
            screen_width, screen_height = self._project.settings.resolution
            _make_room(self._generated, image, screen_width * screen_height * 4)
            self._generated[clip.id] = _Made(key, image, framed, text=_text_of(source))
        return image

    def _moving_text(
        self,
        clip: Clip,
        source: GeneratedSource,
        local_frame: int,
        rate: FrameRate,
        canvas: tuple[int, int],
        scale: tuple[float, float],
        *,
        gpu: bool,
        keep: bool = True,
        failed: list[bool] | None = None,
    ) -> np.ndarray | None:
        """位置だけが動くテキストの ``canvas`` の大きさの絵 当てはまらなければ ``None``（#295）

        位置を 0 にした字を、位置の端数（:mod:`~sashimono.engine.render.moving_text`）ごとに
        1 枚だけ描いて覚え、整数の画素ぶんは置く所を動かす 今までは位置が変わるたびに
        字を組み直して塗り、字幕 20 本が動くと 1 コマに 0.4 秒かかっていた

        層のエフェクトを持つ字で ``gpu`` が偽（:meth:`_generate`）なら、覚えた絵が無ければ
        描かずに ``None`` を返す（呼ぶ側が今までどおり掛けずに作る） 掛けずに描いた絵を
        覚えると、その端数の位置へ来るたびに縁のエフェクトが抜けた字が出る

        ``keep`` が偽（範囲を測るだけ :meth:`_generate`）なら、覚えた絵を読みも書きもせず、
        字は表示と別の棚（:attr:`_measured_sprites`）に取り置く ``failed`` は
        :meth:`_stroke_baker` へ渡す印 立ったら字を取り置かずに ``None`` を返す
        """
        still = _still_text(source)
        if still is None:
            return None
        fps = float(rate.fps)
        size = text_sprite_canvas(still, *canvas, frame=local_frame, scale=scale, fps=fps)
        if size is None:
            return None
        spot = spot_of(source_position(source, local_frame), scale, canvas, size)
        # 字の絵の鍵 位置は入れない（端数は ``spot.cell`` で分ける） 字の設定が 1 つでも
        # 変われば別の鍵になり、そのクリップの前の絵は捨てて描き直す
        sprite_key = (
            size,
            scale,
            _fingerprint(still.params),
            repr(still.strokes) if still.strokes else None,
        )
        # 読む音の所（:data:`_HEARD_AT`）は空にしておく 字は音を読まないので、音の無い波形が
        # あっても捨てない
        key = ("moving", sprite_key, spot, canvas, None, ())
        cached = self._generated.get(clip.id) if keep else None
        if cached is not None and cached.key == key:
            return cached.image
        shelf = self._sprites if keep else self._measured_sprites
        sprite = shelf.get(clip.id, sprite_key, spot.cell)
        if sprite is None:
            baked = has_stroke_effects(still)
            if baked and not gpu:
                return None
            shifted = still.with_param("pos_x", AnimatedValue(spot.shift[0])).with_param(
                "pos_y", AnimatedValue(spot.shift[1])
            )
            drawn, framed = render_source_framed(
                shifted,
                *size,
                frame=local_frame,
                fps=fps,
                duration=clip.duration,
                scale=scale,
                stroke_effects=(
                    self._stroke_baker(clip, local_frame, rate, scale, failed=failed)
                    if baked
                    else None
                ),
            )
            if drawn is None or failed:
                return None
            sprite = Sprite(drawn, framed, _content_box(drawn))
            screen_width, screen_height = self._project.settings.resolution
            budget = screen_width * screen_height * 4 * MAX_SPRITE_SCREENS
            shelf.put(clip.id, sprite_key, spot.cell, sprite, budget)
        # 前のコマに置いた絵があれば、置いた所だけを消して使い回す
        reuse = None
        if cached is not None and cached.sprite_at is not None:
            reuse = (cached.image, cached.sprite_at)
        image, framed, box, known = sprite.placed(spot.offset, canvas, reuse)
        if not keep:
            return image
        self._generated.pop(clip.id, None)
        screen_width, screen_height = self._project.settings.resolution
        _make_room(self._generated, image, screen_width * screen_height * 4)
        # 色の付いた範囲は字の絵から分かっている エフェクトを積んだ字で、置くたびに
        # 画面 1 枚ぶんを探し直さない（:meth:`_content_box_of`）
        self._generated[clip.id] = _Made(
            key,
            image,
            framed,
            box=box,
            scanned=known,
            sprite_at=(*spot.offset, *size),
            text=_text_of(source),
        )
        return image

    def _stroke_baker(
        self,
        clip: Clip,
        local_frame: int,
        rate: FrameRate,
        scale: tuple[float, float],
        *,
        failed: list[bool] | None = None,
    ) -> StrokeEffects:
        """縁取りの層の絵に、その層のエフェクトを GPU で掛ける手（#273）

        掛ける係はスクリプトの焼き込みと同じ物を使う 描画の作業場を使うと、描いている
        途中のクリップの絵を壊す 画質を落としたプレビューでは、画素で決める設定を合成の
        画素へ縮めて掛ける（層の絵も縮めて描いてある）

        ``failed`` を渡すと（範囲を測る絵 :meth:`_exact_box`）、層を掛けきれないとき（作業場の
        上限を超える・余白を縮めないと収まらない）はレポートへ何も残さず ``failed`` へ印を足す
        縮めた表示の絵は上限に収まって掛けられているので、残すと利用者へ誤って知らせる
        """
        too_large = None if failed is None else (lambda: failed.append(True))

        def bake(image: np.ndarray, effects: tuple[Effect, ...]) -> np.ndarray:
            with self._context:
                return self._script_baker.apply_within(
                    image,
                    effects,
                    frame=local_frame,
                    fps=float(rate.fps),
                    duration=clip.duration,
                    pixel_scale=scale[0],
                    too_large=too_large,
                )

        return bake

    def _content_box_of(self, clip: Clip, image: np.ndarray) -> _Box | None:
        """``image`` の色の付いた範囲 作って覚えた絵なら、1 度だけ探して覚える

        覚えるのは :attr:`_generated` が今も持っている絵に限る 素材から取り出した絵は
        毎フレーム別の物で、覚えても当たらないうえ、手放すまで画面 1 枚ぶん抱える
        作って覚えた絵はどこからも書き換えない（スクリプトへは写しを渡す）ので、
        同じ物なら範囲も同じ
        """
        made = self._generated.get(clip.id)
        if made is None or made.image is not image:
            return _content_box(image)
        if not made.scanned:
            made.box = _content_box(image)
            made.scanned = True
        return made.box

    def _object_box_of(self, clip: Clip, image: np.ndarray) -> Frame | None:
        """クリップの入れ物（:func:`_object_box`） 範囲は :meth:`_content_box_of` から取る"""
        return _merged_box(self._content_box_of(clip, image), self._frame_of(clip, image))

    def _frame_of(self, clip: Clip, image: np.ndarray) -> Frame | None:
        """いま描いた生成オブジェクトの文字の枠 無ければ ``None``

        覚えた絵と同じ物を描いているときだけ返す 違う絵（入れ替わった直後など）に
        前の枠を当てると、別の大きさの入れ物で効果を掛けてしまう
        """
        cached = self._generated.get(clip.id)
        if cached is None or cached.image is not image:
            return None
        return cached.framed

    def _decode(self, clip: Clip, frame: int, rate: FrameRate) -> np.ndarray | None:
        assert clip.media_id is not None
        media = self._project.find_media(clip.media_id)
        if media is None or not media.has_video:
            return None

        key = (clip.media_id, clip.stream_index)
        source_time = _source_time(clip, media, frame, rate)
        pending = self._decoding.pop(key, None)
        if pending is not None:
            when, future = pending
            # 必ず受け取ってから自分で触る 受け取らずに触ると、同じデコーダを
            # 2 スレッドが同時に進めることになり、絵が飛ぶ
            # 例外もここで投げ直す 握り潰すと、読めない素材が黒いまま書き出される
            image = future.result()
            if when == source_time:
                return image

        decoder = self._decoder_for(*key)
        if decoder is None:
            return None
        return decoder.frame_at(source_time)

    def _pool(self) -> ThreadPoolExecutor:
        """先読みの走り係 使うまで作らない"""
        if self._decode_pool is None:
            self._decode_pool = ThreadPoolExecutor(
                max_workers=self._decode_threads, thread_name_prefix="sashimono-decode"
            )
        return self._decode_pool

    def _decode_request(
        self, clip: Clip, frame: int, rate: FrameRate
    ) -> tuple[_DecodeKey, Fraction] | None:
        """``clip`` を描くときに素材から取り出すフレーム 先読みに向かないものは ``None``

        向かないのは、絵を素材から取らないもの（生成オブジェクト・入れ子のシーン・
        場面切り替え・画面の写し取り）と、**残像を積んだもの** 残像は同じデコーダへ
        前のフレームを先に頼むので、いまのフレームを先読みしても読み直しになり、
        戻る向きのシークまで増える
        """
        if clip.media_id is None or clip.scene_id is not None or _is_generated(clip):
            return None
        source = clip.source
        if source is not None and source.kind in ("transition", "framebuffer"):
            return None
        if any(effect.enabled and effect.kind == "after_image" for effect in clip.effects):
            return None
        media = self._project.find_media(clip.media_id)
        if media is None or not media.has_video:
            return None
        return (clip.media_id, clip.stream_index), _source_time(clip, media, frame, rate)

    def prime(self, frame: int) -> None:
        """``frame`` で映る素材のデコードを、描く前から裏で走らせておく GL は触らない

        先読みを別のスレッドで描くと（:mod:`sashimono.engine.render.background`）、
        画面の側のデコーダは、貯めた所を再生している間は止まったまま残る
        貯めた所の端を越えた 1 コマ目で、頭の鍵フレームから読み直すことになり、
        再生がそこで 1 度引っかかる（GOP 250 の 1080p を 3 枚重ねて 129ms）
        再生を始めたときに端のコマを頼んでおけば、端へ着くまでに読み進めておける

        受け取るのは描く側の :meth:`_decode` で、並列デコードと同じ仕組みを通る
        同じデコーダを 2 スレッドから触らない約束はそのまま守られる
        並列デコードを切っている（1 本）ときは何もしない 1 を選んだ人は、描く所の
        ほかでデコードが走ることを望んでいない
        """
        if self._closed:
            return
        rate = self._project.rate
        placed: list[tuple[Clip, int]] = []
        self._visible_clips(self._project.timeline, frame, rate, 0, placed)
        requests = [
            request
            for clip, at in placed
            if (request := self._decode_request(clip, at, rate)) is not None
        ]
        self._submit_decodes(requests, minimum=1)

    def _visible_clips(
        self,
        timeline: Timeline,
        frame: int,
        rate: FrameRate,
        depth: int,
        placed: list[tuple[Clip, int]],
    ) -> None:
        """``frame`` で映るクリップと、そのクリップの中で使うフレームを集める

        入れ子のシーンの中へも入る シーンの中は外と別の時刻で動くので、描く道
        （:meth:`_draw_scene`）と同じ式で中のフレームを出す 入らないと、シーンの中の
        素材は端を越えたところで鍵フレームから読み直し、頼んだ意味が無くなる
        深さの上限も描く道と同じ 描かない段のデコーダを開いても使われない
        """
        for track in timeline.active_picture_tracks():
            clip = track.clip_at(frame)
            # 描く道（:meth:`_compose_tracks`）と同じ物だけを頼む 描かないクリップの
            # デコーダを開くと、使われない絵のために走り係を 1 本塞ぐ
            if clip is None or not clip.enabled or not self._project.draws_picture(track, clip):
                continue
            if clip.scene_id is None:
                placed.append((clip, frame))
                continue
            scene = self._project.find_scene(clip.scene_id)
            if scene is None or depth >= MAX_SCENE_DEPTH:
                continue
            local_frame = frame - clip.timeline_start
            scene_frame = seconds_to_frame(clip.picture_time(local_frame, rate), rate)
            self._visible_clips(scene.timeline, scene_frame, rate, depth + 1, placed)

    def _prefetch_decodes(
        self, clips: list[Clip], frame: int, rate: FrameRate, *, minimum: int = 2
    ) -> None:
        """この段で描くクリップのデコードを、デコーダごとに分けて先に走らせる

        並べてよいのは**別々のデコーダ**の間だけなので、同じ鍵の 2 本目は出さない
        結果は変わらない :meth:`VideoDecoder.frame_at` は、いまの読み位置に関係なく
        同じ時刻には同じ絵を返す（届かなければシークして読み直す）
        先に走らせた絵が使われずに終わっても、捨てるだけで絵には出ない

        ``minimum`` 本より少なければ走らせない 描く直前なら、1 本だけ渡しても
        受け渡しの分だけ遅い 描くより前から頼む :meth:`prime` は 1 本でも渡す
        """
        if self._decode_threads <= 1:
            return
        requests = [
            request
            for clip in clips
            if (request := self._decode_request(clip, frame, rate)) is not None
        ]
        self._submit_decodes(requests, minimum=minimum)

    def _submit_decodes(
        self, candidates: list[tuple[_DecodeKey, Fraction]], *, minimum: int
    ) -> None:
        """頼みを走り係へ出す 同じ鍵は 1 本だけ、本数は走り係の数まで

        同じ鍵の 2 本目を出さないことが、同じデコーダを 2 スレッドから触らない保証
        入れ子のシーンの中と外で同じ素材を使っていても、先に来た方だけを頼む
        """
        if self._decode_threads <= 1:
            return
        requests: list[tuple[_DecodeKey, Fraction]] = []
        taken = set(self._decoding)
        for request in candidates:
            if request[0] in taken:
                continue
            taken.add(request[0])
            requests.append(request)
        if len(requests) < minimum:
            # 相手がいないなら走り係を起こさない 1 本だけ渡しても、受け渡しの分だけ遅い
            return
        # 走り係の本数より多く頼まない 多く頼んでも順番待ちになるだけで、その間
        # デコーダを開いたまま抱え込み、開けるデコーダの上限（8 本）を押し上げる
        # あふれた分は、描く順に :meth:`_decode` がそのまま読む
        requests = requests[: self._decode_threads]
        pool = self._pool()
        for key, when in requests:
            # デコーダを開くのはこちらの側 開く所（ファイルを掴み、控えを見に行く）まで
            # スレッドへ出すと、同じ鍵を 2 回開いて別のデコーダを 2 つ持つことがある
            decoder = self._decoder_for(*key)
            if decoder is None:
                continue
            self._decoding[key] = (when, pool.submit(decoder.frame_at, when))

    def _drain_decodes(self) -> None:
        """使われずに残った先読みを、全部受け取ってから捨てる

        受け取らずに捨てると、失敗した先読みの例外が誰にも届かず、素材が読めない
        まま黒い絵が書き出される 走ったままのスレッドが次のフレームの先読みと
        同じデコーダで重なることにもなる
        """
        pending = list(self._decoding.values())
        self._decoding.clear()
        error: Exception | None = None
        for _, future in pending:
            try:
                future.result()
            except Exception as exc:
                # 最初の失敗を覚えて、残りも必ず受け取ってから投げ直す
                # ここで抜けると、受け取っていない先読みが残る
                if error is None:
                    error = exc
        # 受け取り終えた所で、先読みを守るために超えていた分を閉じる
        # ここで減らさないと、同じ素材を描き続ける間は誰も減らす者がいない
        # （:meth:`_decoder_for` は既にある鍵ならすぐ返るので通らない）
        self._trim_decoders()
        if error is not None:
            raise error

    def _settle_decodes(self) -> None:
        """走っている先読みを受け取り終える デコーダを閉じ替える前に必ず呼ぶ

        例外は投げ直さない 絵を作る道ではなく後始末なので、ここで投げると
        デコーダを掴んだままファイルを差し替えられなくなる
        """
        try:
            self._drain_decodes()
        except Exception:
            self._decoding.clear()

    def _shutdown_decodes(self) -> None:
        """先読みを止めて走り係を畳む デコーダを閉じる前に必ず通る"""
        self._settle_decodes()
        if self._decode_pool is not None:
            self._decode_pool.shutdown(wait=True)
            self._decode_pool = None

    def _decoder_for(self, media_id: MediaId, stream_index: int) -> VideoDecoder | None:
        key = (media_id, stream_index)
        existing = self._decoders.get(key)
        if existing is not None:
            self._decoders.move_to_end(key)
            return existing

        media = self._project.find_media(media_id)
        if media is None:
            return None
        decoder = self._open(media, stream_index)
        if decoder is None:
            return None

        self._decoders[key] = decoder
        # **いま開いたもの自身**は閉じない 先に開いた分が全部先読み中だと、
        # 残る相手が自分だけになり、開いた直後に閉じたデコーダを呼ぶ側へ返してしまう
        # （9 本以上の別素材が同時に映るフレームでそうなる）
        self._trim_decoders(keep=key)
        return decoder

    def _trim_decoders(self, *, keep: _DecodeKey | None = None) -> None:
        """開いたままのデコーダを上限まで減らす

        **先読みが走っているデコーダは閉じない** 読んでいる最中に閉じると、
        走っているスレッドが解放済みのコンテナを触って落ちる
        閉じる相手がいなければ、上限を一時的に超えたままにする 上限は
        「開きっぱなしを増やさない」ための目安で、正しさの条件ではない
        超えた分は :meth:`_drain_decodes` が受け取り終えた所で閉じる
        """
        spare = [k for k in self._decoders if k not in self._decoding and k != keep]
        for old in spare[: max(0, len(self._decoders) - MAX_OPEN_DECODERS)]:
            self._decoders.pop(old).close()

    def _open(self, media: MediaItem, stream_index: int) -> VideoDecoder | None:
        """素材を開く 控えが使えなければ捨てて、元の素材で開き直す

        壊れた控えには 2 通りある 開けないもの（書きかけのまま落ちた等）と、
        **見出しは読めるのに 1 枚も出せないもの**（途中で切れたファイル）
        後者はそのまま掴むと、そのクリップだけ白いまま何も映らない
        置き場から捨てておけば、次の求めで作り直せる
        """
        path, index = self._source_for(media, stream_index)
        if path != media.path:
            decoder = self._usable(path, index)
            if decoder is not None:
                return decoder
            if self._proxies is not None:
                self._proxies.discard(media)
                # 捨てただけでは作り直されない 控えを作る係へ伝える道が要る
                # 伝えないと、その回だけでなく**そのあとずっと**元の素材を読む
                self._discarded.add(media.id)
        return self._usable(media.path, stream_index)

    def _usable(self, path: Path, stream_index: int | None) -> VideoDecoder | None:
        """開けて、1 枚目を出せるなら返す

        開けるかどうかだけでは足りない 見出しだけ正しいファイルを掴むと、
        映らない理由が分からないまま残る 確かめるのは開いた 1 回だけで、
        描くたびには走らない

        時刻 0 で確かめてよいのは、:meth:`VideoDecoder._decode_at` が
        まだ 1 枚も読んでいないときに**読めた 1 枚目をそのまま採る**ため
        先頭が 0 より後から始まる素材（切り出したもの）でも絵が返る
        ここは ``test_a_source_starting_after_zero_still_plays`` で見張る
        """
        try:
            decoder = VideoDecoder(path, stream_index)
        except ProbeError:
            # オフライン素材や壊れたファイル ここで落とすと、1 本壊れただけで
            # プロジェクト全体が開けなくなる そのクリップだけ映らない扱いにする
            return None
        if decoder.frame_at(Fraction(0)) is None:
            decoder.close()
            return None
        return decoder

    def set_proxies(self, proxies: ProxyStore | None) -> None:
        """控えの置き場を差し替える 開いているデコーダは閉じる

        閉じないと、すでに開いているものは元のファイル（または古い控え）を
        掴んだままになり、設定を変えても見た目が変わらない
        """
        if proxies is self._proxies:
            return
        self._proxies = proxies
        self.reopen_sources()

    def take_discarded(self) -> set[MediaId]:
        """捨てた控えの素材を取り出して忘れる

        呼ぶ側が作り直しを頼む 取り出した時点で忘れるので、同じ素材を
        何度も作り直すことにはならない
        """
        found, self._discarded = self._discarded, set()
        return found

    def stale_images(self) -> frozenset[str]:
        """エフェクトが読む画像のうち、前に読んだときから書き換わったもののパス

        プロジェクトは同じままなので、編集の差分からは分からない 呼ぶ側が
        :func:`~sashimono.engine.render.image_spans` でその画像を使う範囲を出し、
        先読みした絵を捨てる GL は触らない
        """
        stale = self._effects.stale_images()
        full = self._full_size
        others = (self._spill, *((full.effects, full.spill) if full is not None else ()))
        return stale.union(*(other.stale_images() for other in others if other is not None))

    def reopen_sources(self, media_ids: Collection[MediaId] | None = None) -> None:
        """デコーダを閉じる 次に要るときに開き直す

        控えができた直後に呼ぶ 開きっぱなしだと、先にプレビューした素材は
        元のファイルを掴んだままになり、控えができても切り替わらない

        ``media_ids`` を渡すと、その素材のぶんだけ閉じる 全部閉じると、
        別の素材の控えができるたびに再生中のクリップまで開き直しと
        シークが走り、素材の本数だけ再生が途切れる
        """
        # 先読みが走ったまま閉じると、走っているスレッドが解放済みのコンテナを触る
        self._settle_decodes()
        for key in [k for k in self._decoders if media_ids is None or k[0] in media_ids]:
            self._decoders.pop(key).close()

    def _source_for(self, media: MediaItem, stream_index: int) -> tuple[Path, int | None]:
        """実際に読むファイル 控えがあればそちら

        控えは映像 1 本だけを持つので、元のストリーム番号は渡さない
        渡すと、元では 3 本目だった番号を控えの中で探して見つからない
        """
        if self._proxies is None or not media.video_streams:
            return media.path, stream_index
        # 控えに入っているのは**1 本目の映像**だけ 2 本目を指しているクリップに
        # 渡すと、別の絵が映る（素材によっては本編と副音声の絵が入れ替わる）
        #
        # どの映像を指しているかは :class:`VideoDecoder` と同じ読み方で決める
        # 番号で比べるだけだと、音が先に入っている素材（映像が 1 番から始まる）で
        # 既定の 0 が当たらず、控えがあるのに黙って使われない
        first = media.video_streams[0]
        chosen = next((s for s in media.video_streams if s.index == stream_index), first)
        if chosen.index != first.index:
            return media.path, stream_index
        found = self._proxies.find(media)
        return (media.path, stream_index) if found is None else (found, None)

    def _texture_for(self, key: str) -> Texture:
        texture = self._textures.get(key)
        if texture is None:
            texture = Texture(1, 1)
            self._textures[key] = texture
        return texture


def _self_lit(clip: Clip) -> bool:
    """光源が無くても陰を付けるか ランダム小物配置の球形だけ（AviUtl2 の見え方）"""
    source = clip.source
    return (
        source is not None
        and source.kind == PROPS_KIND
        and source.params.get("shape", "sphere") == "sphere"
    )


#: 立体の撮り方を決める効果（絵へ掛けない） 光沢度と向き・裏面は撮る時に読む
_SOLID_SETTINGS = frozenset({MATERIAL, CAMERA_OPTION})


def _solid_picture_effects(clip: Clip) -> tuple[tuple[Effect, ...], Clip]:
    """小物とモデルの、撮った絵へ掛ける効果と、それを外したクリップ

    小物とモデルは板の絵を持たないので、色反転やぼかしなどは撮った絵へ掛ける 置き方（固定の
    変形）と撮り方の設定（材質・カメラ制御オプション）は外さない 立体の効果の物と、ほかの物は
    板の絵へ掛けるので何も外さない
    """
    if solid_kind(clip) is None:
        return (), clip
    flat, _placing = flat_effects(clip.effects)
    # 描画の欄（固定の反転など）は絵へ掛けない 立体の置き方の側の物で、撮った絵に掛けると
    # 反転しない既定の値でも効果の道を通って色が丸まり、.aup2 のモデルの差が 1 から 7 へ増えた
    render = tuple(
        effect
        for effect in flat
        if effect.enabled and not effect.fixed and effect.kind not in _SOLID_SETTINGS
    )
    if not render:
        return (), clip
    kept = tuple(effect for effect in clip.effects if effect not in render)
    return render, replace(clip, effects=kept)


def _lone_camera(clip: Clip) -> Clip:
    """カメラ制御の外の立体を撮る既定のカメラ（クリップと同じ時間に置いたカメラ制御）

    不透明度と合成モードは立体の絵の側が持つので、カメラの側は既定のまま重ねる
    """
    return replace(
        clip,
        source=CAMERA.create(),
        media_id=None,
        scene_id=None,
        effects=(),
        opacity=AnimatedValue(1.0),
    )
