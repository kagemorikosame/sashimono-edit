"""エフェクトチェーンの実行

クリップ 1 本ぶんの絵に、エフェクトを順に掛ける 2 枚のフレームバッファを
交互に使い（ピンポン）、1 つのエフェクトの出力が次の入力になる

シェーダのコンパイルは初回だけ行い、以降は使い回す エフェクトを付け外しする
たびにコンパイルが走ると、パラメータをスライダーで動かしただけで固まる
"""

from __future__ import annotations

import bisect
import itertools
import logging
import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from OpenGL import GL

from sashimono.core.commands.fixed import PICTURE_FIXED
from sashimono.core.model import AnimatedValue, Effect, Interpolation, Keyframe, ParamValue
from sashimono.effects import EffectDefinition, registry
from sashimono.effects.definition import ClockMoment, QuadMoment, object_pivot, turned_object
from sashimono.effects.edges import (
    IDENTITY,
    MASK_PIECES,
    MASK_POINTS,
    Affine,
    EdgeStep,
    PictureEdges,
    flip_affine,
    flipped_edges,
    inverse,
    inverted_edges,
    moved_board,
    moves_picture,
    placed_edges,
    then,
    transform_affine,
    transformed_box,
    transformed_edges,
)
from sashimono.effects.optics import MOTION_SAMPLES
from sashimono.effects.retouch import OFFSCREEN_KIND
from sashimono.effects.sampling import AREA_SAMPLING
from sashimono.effects.spec import (
    CheckSpec,
    ColorSpec,
    FileSpec,
    GradientSpec,
    GridSpec,
    SelectSpec,
    TrackSpec,
    ValueSpec,
)
from sashimono.engine.gpu.glutil import (
    FULL_RECT,
    VERTEX_SHADER,
    Framebuffer,
    Program,
    ScreenQuad,
    ShaderError,
    Texture,
)
from sashimono.engine.gpu.images import EffectImages

__all__ = ["OFF_SCREEN", "EffectProcessor", "piece_grid", "srgb_to_linear"]

#: :meth:`EffectProcessor.apply` の ``screen`` へ渡す 結果のバッファの端が画面の端にならない絵
#: （焼き込みの作業場・後で回すか四角へ貼る絵） 画面の端として扱うと、画面の中に見える縁が硬くなる
OFF_SCREEN = (0.0, 0.0)


_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Compiled:
    """コンパイル済みのエフェクト"""

    definition: EffectDefinition
    program: Program


def srgb_to_linear(value: float) -> float:
    """sRGB の 0..1 をリニアへ

    色パラメータは sRGB で持っている（ユーザーが指定するのも画面に出るのも
    sRGB だから） シェーダはリニアで動くので、渡す直前に 1 度だけ変換する
    """
    if value <= 0.04045:
        return value / 12.92
    return float(((value + 0.055) / 1.055) ** 2.4)


def _set_gradient(program: Program, spec: GradientSpec, value: tuple[float, ...]) -> None:
    """色の止まりの並び（#364）を ``名前_count`` ``名前_colors`` ``名前_offsets`` へ

    数は**毎回**渡す uniform の値はプログラムに残るので、並びを持たない（前からの色の項目で
    塗る）クリップが、前に描いた別のクリップの止まりで塗られる
    色は sRGB のまま渡す シェーダは sRGB のまま混ぜるので、リニアへ往復させると端数が揺れる
    """
    stops = GradientSpec.stops(value)
    program.set_int(f"{spec.name}_count", len(stops))
    if not stops:
        return
    program.set_vec4_array(f"{spec.name}_colors", [colour for _, colour in stops])
    program.set_float_array(f"{spec.name}_offsets", [position for position, _ in stops])


#: 表の四角（:class:`~sashimono.effects.definition.Quads`）を 1 回に描く枚数 頂点シェーダの
#: uniform は最低で float 1024 個しか約束されていない 1 枚 12 個なので、64 枚で 768 個に収める
QUAD_BATCH = 64


class EffectProcessor:
    """エフェクトを順に適用する

    GL コンテキストが current な状態で使うこと ``quad`` は
    :class:`~sashimono.engine.gpu.Compositor` と共有する
    """

    def __init__(self, width: int, height: int, quad: ScreenQuad) -> None:
        self._quad = quad
        self._buffers = (Framebuffer(width, height), Framebuffer(width, height))
        #: エフェクトに入ってきた元の絵 ``u_source`` として渡す
        #: グローや影は「ぼかした結果」と「元の絵」の両方を要るので、
        #: ピンポンで上書きされる前に取っておく必要がある
        self._source = Framebuffer(width, height)
        #: 部分フィルタへ来たときの絵 後ろのエフェクトを掛け終えたら、範囲の外をこれへ戻す
        #: 使うまで作らない 部分フィルタを積まないクリップで画面 1 枚ぶんの GPU メモリを取らない
        self._held: Framebuffer | None = None
        self._blit = Program(VERTEX_SHADER, _BLIT_FRAGMENT)
        self._programs: dict[str, _Compiled | None] = {}
        #: エフェクトが読む画像（画像合成の絵、縁取りの模様）
        self._images = EffectImages()
        self._front = 0
        self._object: tuple[float, float, float, float] = (0.0, 0.0, float(width), float(height))
        self._origin: tuple[float, float] = (float(width) * 0.5, float(height) * 0.5)
        #: 絵の中身が載りうる範囲（u_content） 素材を置いた直後は u_object と同じ
        self._content: tuple[float, float, float, float] = self._object
        #: 絵の範囲を画素の格子へ丸める前の値（u_object_exact） 画質を落としたプレビューの
        #: 生成オブジェクトでだけ u_object と違い、縁の画素を絵がどれだけ覆うかが分かる
        #: 入れ物を変えるエフェクト（回す・広げる）は u_object と同じ変形をこちらにも掛けて追う
        self._exact: tuple[float, float, float, float] = self._object
        #: 画面がバッファのどこか（u_screen）と、絵の縁（u_edges 追えなくなったら None）
        self._screen: tuple[float, float, float, float] = self._object
        self._edges: PictureEdges | None = None
        #: 置いた板の四隅（画素、GL の向き 左上・右上・右下・左下） 回した板の縁の内外を形で
        #: 見分ける（u_quad） 縁（u_edges）は外接の四角なので、斜めの板の角の外も縁の中になる
        #: 板を運べない物（粒・ぼかし・奥への傾き）と透明度の反転の後は追わない（None）
        #: 運び方は :func:`moved_board`
        self._board: tuple[tuple[float, float], ...] | None = None
        #: 板の中で絵を描いた形（画素、GL の向き 凸の多角形を :data:`MASK_PIECES` まで 頂点は
        #: 1 つ :data:`MASK_POINTS` まで） 斜めに切り出した所と動いた範囲を重ねた所は 8 頂点までの
        #: 多角形になり、四隅（u_quad）では持てない 持たないと、外接の四角と板の両方に入る交差の
        #: 外を絵の中と見て、透明度の反転が黒で不透明にする 運び方は板と同じ（:func:`moved_board`）
        self._mask: tuple[tuple[tuple[float, float], ...], ...] | None = None
        #: 画面の大きさを知らない絵（:data:`OFF_SCREEN`）か 印の (0, 0) は空の画面ではない
        #: 空の四角として扱うと、オフスクリーン描画が画面の外としてバッファをすべて消す
        self._unscreened = False
        #: いまの絵の入れ物の範囲（u_picture） 置いた範囲から始め、オフスクリーン描画の後は
        #: 画面 縁を動かすエフェクト（変形・クリッピング）は同じ動かし方で動かす 動かし方が
        #: 分からない物の後は None 絵の縁（u_edges）とは別に持つ 縁は素材の中身の端なので、
        #: オフスクリーン描画の後に余白だけを切ると、画面ではなく素材の端から数え直す
        #: 範囲の数の一致でも見分けない 全画面の絵を動かした後は数が同じでも元の範囲ではない
        self._picture_box: tuple[float, float, float, float] | None = self._object
        #: インターレース解除が行を数える基準の範囲（u_row_top） 入れ物と同じく動かすが、
        #: モーションブラーで入れ物を裾まで広げても広げない 広げた上の端から数えると、後ろで
        #: 拡大したときに広げた幅も拡大されて、残す行の偶奇がぼかしの有無で入れ替わる
        self._row_box: tuple[float, float, float, float] | None = self._object
        self._duration = 0
        #: 事前乗算で渡される絵（合成先のキャンバス）が sRGB で符号化した値か
        #: 重ね合わせを sRGB で行うプロジェクトで真にする（:class:`Compositor` の ``encoded``）
        #: 素材のテクスチャやエフェクトの結果はどちらでもリニアなので、事前乗算の絵だけに効く
        self.canvas_encoded = False
        #: 合成の画素 1 つが画面（プロジェクトの解像度）の画素いくつ分かの逆数
        #: 等倍の書き出しは 1、1/2 画質のプレビューは 0.5 画素で決める設定
        #: （:attr:`TrackSpec.in_pixels`）はこれを掛けてから渡す 掛けないと、小さく
        #: 合成したプレビューで位置もぼかしの強さも 2 倍・4 倍に出る（Issue #151）
        self.pixel_scale = 1.0

    @property
    def width(self) -> int:
        return self._buffers[0].width

    @property
    def height(self) -> int:
        return self._buffers[0].height

    @property
    def object_box(self) -> tuple[float, float, float, float]:
        """最後に掛けた並びの後の入れ物（``u_object`` 画素 左・上・右・下 左上が原点）

        領域拡張は入れ物を広げ、その後の反転はこの広げた入れ物の中心で裏返す カメラ制御の
        板へ反転を後から掛けるとき（#592）、掛ける前の入れ物で裏返すと広げた分だけずれる
        """
        height = float(self.height)
        left, bottom, right, top = self._object
        return (left, height - top, right, height - bottom)

    def resize(self, width: int, height: int) -> None:
        for buffer in (*self._buffers, self._source):
            buffer.resize(width, height)
        if self._held is not None:
            self._held.resize(width, height)

    def has_work(self, effects: tuple[Effect, ...]) -> bool:
        """描画を伴うエフェクトが 1 つでもあるか

        無ければ中間バッファを経由せず、素材をそのまま合成できる エフェクトの
        無いクリップで全画面のパスが 1 回増えるのは、そのまま再生の余裕を削る
        既定のままの配置と反転（:meth:`EffectDefinition.is_idle`）は数えない 置いた
        クリップすべてに付くので、数えると全クリップが中間バッファを通る
        """
        return any(
            self._compile(effect) is not None and not _idle(effect)
            for effect in effects
            if effect.enabled
        )

    def apply(
        self,
        source: Texture | Framebuffer,
        effects: tuple[Effect, ...],
        *,
        frame: int,
        fps: float,
        source_rect: tuple[float, ...] = FULL_RECT,
        flip_source: bool = True,
        duration: int = 0,
        bounds: tuple[float, float, float, float] | None = None,
        origin: tuple[float, float] | None = None,
        premultiplied: bool = False,
        screen: tuple[float, float] | None = None,
        exact_bounds: tuple[float, float, float, float] | None = None,
        quad: tuple[tuple[float, float], ...] | None = None,
        mask: tuple[tuple[tuple[float, float], ...], ...] | None = None,
        following: tuple[Effect, ...] = (),
    ) -> Framebuffer:
        """``source`` にエフェクトを掛けた結果のバッファを返す

        ``source_rect`` は、入力をバッファのどこに置くかをクリップ空間で指定する
        素材とプロジェクトの解像度が違うときに、ここで収める

        ``duration`` はクリップの長さ（フレーム） 登場と退場の動き（YMM4 の
        ``InOut*``）は終わりから逆算するので、長さを知らないと退場が始まらない

        ``bounds`` は絵の中身が実際にある範囲（画素、左・上・右・下、左上が原点）
        省くと ``source_rect`` 全体 テキストや図形は画面と同じ大きさの絵で届くので、
        全体を基準にすると角丸が画面の角に付き、中心基準の動きが画面の中央で回る

        ``origin`` は絵の原点（画素、左上が原点） 省くと ``bounds`` の中央
        範囲の中央と原点が離れる絵（場面切り替えの場面）だけが渡す

        ``screen`` は画面の大きさ（合成の画素） 画面はバッファの中心に重なる 省くとバッファが
        そのまま画面 画面の端に掛かった縁を変形が見分けるのに使う（:data:`OFF_SCREEN`）

        ``exact_bounds`` は ``bounds`` を画素の格子へ丸める前の範囲（同じ向き） 画質を落とした
        プレビューの生成オブジェクトは縮めた絵の色の付いた画素から範囲を取るので、縁の画素が
        半ば覆われていても丸ごと絵の中に入る 縁の画素の覆う割合を要るエフェクト（AviUtl2 と
        同じエッジ抽出）だけが ``u_object_exact`` で読む 省くと ``bounds`` と同じ
        ``quad`` は置いた板の四隅（画素、左上が原点 左上・右上・右下・左下） 回して置いた絵だけが
        渡す 透明度を反転するとき、斜めの板の角の外（何も無い所）を板の中と取り違えない
        ``mask`` は板の中で絵を描いた凸の多角形の並び（同じ向き :data:`MASK_PIECES` まで 頂点は
        1 つ :data:`MASK_POINTS` まで） 斜めに切り出して貼った板の、切り出した所の一部だけを
        描いたときに渡す 透明度の反転は、どの形にも入らない透明な画素を何も無い所として白にする

        ``following`` は並びの後ろで、ここでは描かずに外で掛ける固定の変形（カメラ制御の板の
        置き方 #592） 描かないが、モーションブラーの動きには並びの続きとして数える 数えないと、
        板を置く変形だけで動く絵がカメラの中でぶれない
        """
        self._front = 0
        self._draw_source(source, source_rect, flip_source, premultiplied)
        width, height = float(self.width), float(self.height)
        #: 絵が置かれた範囲（画素、GL の向き） 角丸や中心基準の動きが使う
        left, bottom, right, top = (float(v) for v in source_rect[:4])
        placed = (
            (left + 1.0) * 0.5 * width,
            (bottom + 1.0) * 0.5 * height,
            (right + 1.0) * 0.5 * width,
            (top + 1.0) * 0.5 * height,
        )
        if bounds is not None:
            left_px, top_px, right_px, bottom_px = bounds
            self._object = (left_px, height - bottom_px, right_px, height - top_px)
        else:
            self._object = placed
        if exact_bounds is not None:
            left_px, top_px, right_px, bottom_px = exact_bounds
            self._exact = (left_px, height - bottom_px, right_px, height - top_px)
        else:
            self._exact = self._object
        if origin is not None:
            self._origin = (origin[0], height - origin[1])
        else:
            self._origin = (
                (self._object[0] + self._object[2]) * 0.5,
                (self._object[1] + self._object[3]) * 0.5,
            )
        self._duration = max(duration, 0)
        self._content = self._object
        self._picture_box = self._object
        self._row_box = self._object
        self._unscreened = screen == OFF_SCREEN
        seen_width, seen_height = screen or (width, height)
        self._screen = (
            (width - seen_width) * 0.5,
            (height - seen_height) * 0.5,
            (width + seen_width) * 0.5,
            (height + seen_height) * 0.5,
        )
        self._edges = placed_edges(self._object, placed, (source.width, source.height))
        self._board = None if quad is None else tuple((x, height - y) for x, y in quad)
        if mask is not None and (
            not 1 <= len(mask) <= MASK_PIECES
            or any(not 3 <= len(piece) <= MASK_POINTS for piece in mask)
        ):
            sizes = [len(piece) for piece in mask]
            raise ValueError(f"形は {MASK_PIECES} つまで 頂点は 3 から {MASK_POINTS} まで: {sizes}")
        self._mask = (
            None
            if mask is None
            else tuple(tuple((x, height - y) for x, y in piece) for piece in mask)
        )

        #: 部分フィルタの範囲をどこで開け閉めするか 描くのも動きを数えるのもこの 1 つに従う
        #: 別々に数えると、範囲の中だけの動きを絵全体の動きに数える（またはその逆）
        whole = (*effects, *following)
        planned_whole = self._scope_plan(whole)
        plan = planned_whole[: len(effects)]
        #: 開いている部分フィルタ 後ろのエフェクトはこの範囲の中だけに効く
        scope: tuple[_Compiled, Effect] | None = None
        #: モーションブラーが動きを求める並び（変形と反転、支点の決まる範囲を変える物）
        #: ブラーより後ろの変形の動きも要るので、描く前に並び全体を拾っておく 外で掛ける
        #: 置き方（``following``）も続きとして入れる 並べるのは実際に描く順 オフスクリーン
        #: 描画が前倒しで掛ける配置は、その位置へ移す 元の並びのままだと、前倒しした固定の
        #: 配置の動きを後ろの変形の後に重ね、ブラーの長さが描いた絵の動きと食い違う
        #: （PR #649 の 39 回目のレビュー）
        drawn = (*_drawing_order(effects), *range(len(effects), len(whole)))
        path = _Path(
            self._motion_moves(tuple(whole[i] for i in drawn), [planned_whole[i] for i in drawn]),
            self._object,
        )
        #: 並びのうち、今のエフェクトより前にある動きの数
        passed = 0
        #: オフスクリーン描画が前倒しで掛けた配置（並びの番号） 後ろで同じ物を掛け直さない
        placed_early: set[int] = set()
        for index, effect in enumerate(effects):
            if index in placed_early:
                continue
            if effect.kind == OFFSCREEN_KIND and effect.enabled:
                if scope is not None:
                    # 配置は範囲の外にある（固定の欄と同じ） 閉じてから置く
                    self._close_scope(*scope, frame=frame, fps=fps)
                    scope = None
                early = self._place_early(effects, index, frame=frame, fps=fps, done=placed_early)
                placed_early |= early
                # 前倒しで掛けた配置の動きはここで済んだ 後ろのブラーが掛け直さないよう数える
                for later in early:
                    ahead = plan[later]
                    if ahead is not None and _counts_for_motion(ahead.compiled.definition):
                        passed += 1
                continue
            planned = plan[index]
            if planned is None:
                continue
            compiled = planned.compiled
            if _counts_for_motion(compiled.definition):
                passed += 1
            # 何もしない値の物はパスを通さない 通すと 1 回ごとに画素を読み直すだけ遅くなる
            # ただし変形は止まっている時刻でも、ぶらす時刻に動いていれば動きに数える
            if planned.idle:
                continue
            if compiled.definition.blurs_motion:
                # ブラーは並びの今の所で掛ける（部分フィルタの範囲もそのまま効く） 後ろの
                # 変形の動きは、今の絵の向きと大きさへ直してから重ねる
                seen = path.seen_from(planned.scope)
                self._blur_motion(compiled, effect, seen, passed, frame=frame)
                continue
            if planned.closes and scope is not None:
                self._close_scope(*scope, frame=frame, fps=fps)
                scope = None
            if planned.opens:
                self._copy(self._buffers[self._front], self._held_buffer())
                scope = (compiled, effect)
                continue
            self._apply_one(compiled, effect, frame=frame, fps=fps, later=effects[index + 1 :])
        if scope is not None:
            self._close_scope(*scope, frame=frame, fps=fps)

        return self._buffers[self._front]

    def _place_early(
        self,
        effects: tuple[Effect, ...],
        index: int,
        *,
        frame: int,
        fps: float,
        done: set[int] | frozenset[int] = frozenset(),
    ) -> set[int]:
        """オフスクリーン描画（#594） 後ろにあるクリップの配置（反転・変形）をここで掛ける

        AviUtl2 はオブジェクトを配置して画面の大きさの絵にし、後ろのフィルタを画面の絵に
        掛けた 後ろの クリッピング は画面の端から切り、縁取り は縮めた後の絵に付いた
        配置した後は画面を絵の範囲として後ろへ渡す 返すのは掛けた配置の並びの番号

        ``done`` は前のオフスクリーン描画が掛けた配置 2 つ積んだときに掛け直すと、X は 2 回
        動き、左右反転は元の向きへ戻る
        """
        placed: set[int] = set()
        rest = tuple(i for i in range(index + 1, len(effects)) if i not in done)
        for later in rest:
            item = effects[later]
            if not (item.fixed and item.kind in PICTURE_FIXED):
                continue
            placed.add(later)
            if not item.enabled or _idle(item):
                continue
            compiled = self._compile(item)
            if compiled is None:
                continue
            following = tuple(effects[i] for i in rest if i not in placed)
            self._apply_one(compiled, item, frame=frame, fps=fps, later=following)
        # 画面を知らない絵（焼き込みの作業場・後で回す絵）には切る画面が無い バッファ全体を
        # 画面の大きさの入れ物として後ろへ渡す 画面の中心はバッファの中心なので原点は同じ
        if self._unscreened:
            screen = (0.0, 0.0, float(self.width), float(self.height))
        else:
            self._clear_outside_screen()
            screen = self._screen
        self._object = screen
        # 丸める前の範囲も画面へそろえる 前の絵の範囲のまま残すと、後ろの AviUtl2 と同じ
        # エッジ抽出が前の絵の外を読まず、画面に置いた絵の輪郭が消える
        self._exact = screen
        self._origin = ((screen[0] + screen[2]) * 0.5, (screen[1] + screen[3]) * 0.5)
        self._content = screen
        self._picture_box = screen
        self._row_box = screen
        return placed

    def _clear_outside_screen(self) -> None:
        """画面の外の画素を消す オフスクリーン描画の入れ物は画面の大きさ

        画面より大きい絵は、はみ出した所ごとバッファに置かれている 残すと、後ろのぼかしが
        画面の端で画面の外の画素を読んで混ぜる（AviUtl2 の入れ物には画面の外が無い）
        """
        left, bottom, right, top = (round(value) for value in self._screen)
        width, height = self.width, self.height
        if (left, bottom, right, top) == (0, 0, width, height):
            return
        target = self._buffers[self._front]
        target.bind()
        GL.glClearColor(0.0, 0.0, 0.0, 0.0)
        GL.glEnable(GL.GL_SCISSOR_TEST)
        try:
            bands = (
                (0, 0, width, max(bottom, 0)),
                (0, max(top, 0), width, max(height - top, 0)),
                (0, bottom, max(left, 0), max(top - bottom, 0)),
                (max(right, 0), bottom, max(width - right, 0), max(top - bottom, 0)),
            )
            for x, y, w, h in bands:
                if w <= 0 or h <= 0:
                    continue
                GL.glScissor(x, y, w, h)
                GL.glClear(GL.GL_COLOR_BUFFER_BIT)
        finally:
            GL.glDisable(GL.GL_SCISSOR_TEST)

    def picture_extent(self) -> tuple[float, float, float, float]:
        """最後に掛けた並びの後の絵の範囲（画素、左・上・右・下、左上が原点）

        縁を追えていれば縁、追えなければ入れ物 前の効果を掛けた絵を後で置き直す描き方
        （:meth:`~sashimono.engine.render.renderer.FrameRenderer._draw_placed_first`）が、
        動いた後の絵の形を後ろの効果へ渡すのに使う
        """
        edges = self._edges
        left, bottom, right, top = (
            edges.box if edges is not None and edges.known else self._picture()
        )
        return (left, float(self.height) - top, right, float(self.height) - bottom)

    def release(self) -> None:
        for buffer in (*self._buffers, self._source):
            buffer.release()
        if self._held is not None:
            self._held.release()
            self._held = None
        for compiled in self._programs.values():
            if compiled is not None:
                compiled.program.release()
        self._programs.clear()
        self._images.release()
        self._blit.release()

    # --- 内部 ---

    def _draw_source(
        self,
        source: Texture | Framebuffer,
        rect: tuple[float, ...],
        flip: bool,
        premultiplied: bool = False,
    ) -> None:
        """素材を先頭のバッファへ置く フレームバッファなら、その色のテクスチャを読む"""
        target = self._buffers[self._front]
        target.bind(clear=(0.0, 0.0, 0.0, 0.0))
        GL.glDisable(GL.GL_BLEND)
        self._blit.use()
        self._blit.set_vec4("u_rect", rect)
        self._blit.set_bool("u_flip", flip)
        # エフェクトはストレートアルファで受け取る 事前乗算で溜まった絵は戻してから置く
        self._blit.set_bool("u_premultiplied", premultiplied)
        # エフェクトはリニアで動く sRGB で重ねたキャンバスを符号化したまま渡すと、
        # ぼかしやグローの広がりが暗く沈み、戻すときにもう 1 度符号化されて白っぽく浮く
        self._blit.set_bool("u_decode", premultiplied and self.canvas_encoded)
        handle = source.color if isinstance(source, Framebuffer) else source.handle
        self._blit.bind_texture("u_texture", handle)
        self._quad.draw()

    def _held_buffer(self) -> Framebuffer:
        if self._held is None:
            self._held = Framebuffer(self.width, self.height)
        return self._held

    def _close_scope(self, compiled: _Compiled, effect: Effect, *, frame: int, fps: float) -> None:
        """部分フィルタを閉じる 範囲の外を、部分フィルタへ来たときの絵へ戻す

        部分フィルタのシェーダは ``u_source`` を「掛ける前」、``u_texture`` を「掛けた後」
        として範囲で混ぜる 取っておいた絵を ``u_source`` に置いてから掛ける
        """
        self._copy(self._held_buffer(), self._source)
        self._apply_one(compiled, effect, frame=frame, fps=fps, keep_source=True)

    def _apply_one(
        self,
        compiled: _Compiled,
        effect: Effect,
        *,
        frame: int,
        fps: float,
        keep_source: bool = False,
        later: tuple[Effect, ...] = (),
    ) -> None:
        """エフェクト 1 つを、必要なパス数だけ掛ける

        ``keep_source`` が真なら ``u_source`` を書き換えない（部分フィルタを閉じるとき）
        ``later`` はこの後ろに掛かる並び 縁に手を入れてよいかを決める（:meth:`_screen_before`）
        """
        definition = compiled.definition
        program = compiled.program
        # 縁を見るエフェクトにだけ渡す ほかのシェーダへまで毎回送ると、その分だけ遅い
        edge_aware = definition.moves_edges is not None
        screen = self._screen_before(later, frame) if edge_aware else self._screen

        # 元の絵を控えておく u_source を使うエフェクト（グロー・影）が要る
        if not keep_source:
            self._copy(self._buffers[self._front], self._source)

        clocks = self._clocks(definition, effect, frame, fps)
        for index in range(definition.passes_for(effect.params, frame)):
            source_buffer = self._buffers[self._front]
            target = self._buffers[1 - self._front]

            target.bind(clear=(0.0, 0.0, 0.0, 0.0))
            GL.glDisable(GL.GL_BLEND)
            program.use()
            program.set_vec4("u_rect", FULL_RECT)
            program.set_bool("u_flip", False)
            program.set_vec2("u_size", (float(target.width), float(target.height)))
            program.set_int("u_pass", index)
            program.set_float("u_frame", float(frame))
            program.set_float("u_time", float(frame) / fps if fps else 0.0)
            program.set_float("u_fps", fps)
            program.set_float("u_duration", float(self._duration) / fps if fps else 0.0)
            # 倍精度で引いてから渡す シェーダで引くと、10 時間の終わりで 1/256 秒刻みになる
            remaining = float(self._duration - frame) / fps if fps else 0.0
            program.set_float("u_remaining", remaining)
            program.set_vec4("u_object", self._object)
            program.set_vec4("u_object_exact", self._exact)
            program.set_vec2("u_origin", self._origin)
            program.set_vec4("u_content", self._content)
            # 使うシェーダだけが受け取る（無い uniform への設定は GL が黙って捨てる）
            program.set_vec4("u_picture", self._picture())
            program.set_float("u_row_top", self._row_top())
            if edge_aware:
                self._set_edges(program, screen)
            program.set_float("u_pixel_scale", self.pixel_scale)
            program.bind_texture("u_texture", source_buffer.color, unit=0)
            program.bind_texture("u_source", self._source.color, unit=1)
            self._set_parameters(program, definition, effect, frame)
            for name, numbers in clocks.items():
                program.set_vec4_array(name, numbers)

            if definition.pieces is not None:
                self._draw_pieces(program, definition, effect, frame, target)
                continue
            if definition.quads is not None:
                self._draw_quads(program, definition, effect, frame, fps, target)
                continue
            self._quad.draw()
            self._front = 1 - self._front

        # 入れ物を動かしてから縁を動かすと、縁を動かす関数が見る入れ物（``EdgeStep.picture``）が
        # もう動いた後になり、透明度を反転して裏返す 反転 で入れ物を 2 度裏返す どちらも掛ける
        # 前の入れ物から動かし、縁を動かした後で入れ物を替える
        moved_picture = (
            self._moved_picture(definition, effect, frame, self._picture_box)
            if not definition.keeps_content
            else self._picture_box
        )
        moved_rows = (
            self._moved_picture(definition, effect, frame, self._row_box)
            if not definition.keeps_content
            else self._row_box
        )
        step = self._edge_step(definition, effect, frame)
        self._move_edges(definition, step)
        if self._board is not None and not definition.keeps_content:
            # 縁と同じ手掛かり（掛ける前の入れ物と置いた範囲）で四隅も運ぶ
            self._board = moved_board(definition.moves_edges, self._board, step)
        if self._mask is not None and not definition.keeps_content:
            moved = [moved_board(definition.moves_edges, piece, step) for piece in self._mask]
            # 1 つでも追えなければ形ごと捨てる 残りだけで見ると、追えない形の所を形の外と取り違える
            self._mask = (
                None
                if any(piece is None for piece in moved)
                else tuple(piece for piece in moved if piece is not None)
            )
        self._picture_box = moved_picture
        self._row_box = moved_rows
        self._grow_object(definition, effect, frame)
        if not definition.keeps_content:
            if self._edges is not None and definition.moves_edges is None:
                # 縁をどう動かしたか分からない物（粒・ぼかし）の後の縁は、当てにしない
                self._edges = replace(self._edges, known=False)
            # 中身をどこへ動かしたかは分からない（変形・揺れ・散らす物）ので、後ろの
            # エフェクトにはバッファ全体を中身の範囲として渡す u_object で決めると、
            # 前の変形で広げた絵の粒や欠片が元の大きさで切れる（#199）
            self._content = (0.0, 0.0, float(self.width), float(self.height))

    def _scope_plan(self, effects: tuple[Effect, ...]) -> list[_Placed | None]:
        """並びの 1 つずつが、どの部分フィルタの範囲で効くか（描けない物は None）

        描く :meth:`apply` と動きを数える :meth:`_motion_moves` の両方がこれに従う
        """
        plan: list[_Placed | None] = []
        scope: int | None = None
        for index, effect in enumerate(effects):
            if effect.kind == OFFSCREEN_KIND and effect.enabled:
                # 描く側（:meth:`apply`）はオフスクリーン描画の所で範囲を閉じる ここで閉じないと、
                # 後ろのブラーが範囲の中の動きを絵全体の動きに数え、範囲の外の絵までぶらす
                # （PR #649 の 40 回目のレビュー）
                scope = None
            compiled = self._compile(effect)
            if compiled is None or not effect.enabled:
                plan.append(None)
                continue
            definition = compiled.definition
            idle = _idle(effect)
            closes = opens = False
            # 描かない物（何もしない値・その場で掛けるブラー）は範囲を開け閉めしない
            if not idle and not definition.blurs_motion:
                # クリップが最初から持つ欄（配置・反転）は範囲の外にある 閉じずに掛けると、
                # 部分フィルタを足したクリップの X を動かしたとき、範囲の中の絵だけが動く
                # 次の部分フィルタでも前の範囲を閉じる 入れ子にしないのは AviUtl の
                # 部分フィルタと同じ 入れ子にすると、並びだけ見てどこまで効くか読めない
                closes = scope is not None and (effect.fixed or definition.scopes_following)
                if closes:
                    scope = None
                if definition.scopes_following:
                    opens = True
                    scope = index
            plan.append(_Placed(compiled, idle, closes, opens, scope))
        return plan

    def _motion_moves(self, effects: tuple[Effect, ...], plan: list[_Placed | None]) -> list[_Move]:
        """並びのうち、モーションブラーの動きと支点に関わる物（並びの順）

        反転も動きに数える 右へ動く絵を左右反転すると、画面では左へ動く 範囲を広げる物と
        回す物は、後ろの変形の支点を時刻ごとに動かすので一緒に並べる
        ブラーが無ければ拾わない（描くたびに並びを 2 度なめない）
        どの部分フィルタの中にあるかは、描くのと同じ ``plan`` から取る
        """
        if not any(effect.kind == "motion_blur" and effect.enabled for effect in effects):
            return []
        return [
            _Move(placed.compiled.definition, effect, placed.scope)
            for effect, placed in zip(effects, plan, strict=True)
            if placed is not None and _counts_for_motion(placed.compiled.definition)
        ]

    def _blur_motion(
        self, compiled: _Compiled, effect: Effect, path: _Path, passed: int, *, frame: int
    ) -> None:
        """並びの変形の動きに沿って、今の絵をぶらす（:attr:`EffectDefinition.blurs_motion`）

        シャッターが開いていた ``frame - shutter`` から ``frame`` までを等しく分けた時刻ごとに、
        変形を掛け合わせた動きを求め、今の位置からその時刻の位置への動きをシェーダへ渡す
        どの時刻でも動かなければ掛けない（止まった絵を読み直すだけ遅くなる）

        ``passed`` は並びのうちブラーより前にある動きの数 後ろの変形を掛ける前の絵をぶらすので、
        最後の絵の上の動きを、今の絵の向きと大きさへ直して渡す（後ろの変形で挟む）
        """
        definition = compiled.definition
        # 欄の上限（10）を越える値も切らない 読み込んだ作品は表示の範囲を越える値を正しく
        # 使っていることがある（:meth:`TrackSpec.scaled_at`） 重さは調べる時刻と重ねる数の
        # 上限（:data:`MOTION_PROBES` :data:`MOTION_SAMPLES`）で抑える
        shutter = max(_number(definition, effect, "shutter", frame, 1.0), 0.0)
        spec = definition.spec("samples")
        raw = effect.params.get("samples")
        count = (
            spec.coerce(spec.default_value() if raw is None else raw)
            if isinstance(spec, ValueSpec)
            else 2
        )
        count = min(max(int(count), 2), MOTION_SAMPLES)
        before = self._placement_at(path, frame, passed)
        undo = inverse(before)
        if undo is None:
            # 前の変形で潰れた絵（拡大率 0）は何も写っていない
            return
        now = self._placement_at(path, frame)
        frame_of = _Frame(now=now, before=before, undo=undo)
        # 動きの大きさは仕上がりの画素で測る 後ろで拡大すると、今の絵の上の 2 画素が
        # 仕上がりで拡大率の倍に開き段に見える 止まりの判定も、今の絵の上で小さすぎる動きが
        # 拡大で見える大きさになるので仕上がりで比べる（描く動きは今の絵の上のまま）
        later = then(undo, now)
        left, bottom, right, top = self._object
        corners = [
            _moved(before, point)
            for point in ((left, bottom), (right, bottom), (left, top), (right, top))
        ]
        spans = _moving_spans(path, frame, shutter)
        if spans is None:
            # キーの時刻が float に直せない（ファイルに書かれた桁外れの整数） 動きを測れないので
            # 掛けずに描く 例外のままだと、ブラーだけでなくフレームの描画ごと止まる
            return
        steps = self._motion_steps(path, frame_of, _even_moments(frame, shutter, count))
        # 等しく分けた時刻だけでは、間のキーで動いて戻る動き（0→100→0）や、制御点が
        # 0..1 の外のベジェで窓の両端だけ同じ所にいる動きを見落とす 動くキー区間の端と
        # 真ん中と曲線の山の時刻も見て、どこでも動かないときだけ掛けない
        moments, measured = _probe_moments(spans, frame, shutter, count)
        probed = self._motion_at(path, frame_of, moments)
        probes = [step for _, step in probed]
        complete = len(measured) == len(spans)
        if complete and all(_still(step, corners, later) for step in probes):
            # 調べきれなかった時は止まりと決めない 落とした区間の中だけで動いているかもしれない
            return
        # 重ねた絵の間が 2 画素より開くと、ぼけではなく何枚もの絵に見える 速い動きでは
        # 決めた数より多く重ねる（上限まで） 遅い動きを数だけ重ねても読む量が増えるだけ
        gap = max(
            (_travel(first, second, corners, later) for first, second in itertools.pairwise(steps)),
            default=0.0,
        )
        # 道のりの全体（キーの時刻を含めて測った長さ）も、2 画素ずつで埋まる数にする
        length = sum(
            _travel(first, second, corners, later) for first, second in itertools.pairwise(probes)
        )
        if not (math.isfinite(gap) and math.isfinite(length)):
            # 1 つずつの値は有限でも、掛け合わせた動きが float に収まらない 整数へ切り上げる
            # 所で例外になると、ブラーだけでなくフレームの描画ごと止まる 何も見えない動き
            # なので、止まった絵と同じに扱って掛けない
            return

        # 区間を受け持つ時刻は、調べた時刻の中から選ぶ 区間ごとに改めて並びを読むと、読む数が
        # 調べる時刻の上限の外で増える（変形の数に比べて 2 乗に）
        distances = sorted(
            (moment, _travel(IDENTITY, step, corners, later)) for moment, step in probed
        )
        times, widths = _drawn_moments(
            spans,
            frame,
            shutter,
            max(count, _sample_count(gap, length, count)),
            _Probed(distances, measured),
        )
        steps, weights = self._weighted_steps(path, frame_of, times, widths)
        if all(_still(step, corners, later) for step in steps):
            # 描く時刻ではどれも止まっている 重ねても同じ絵になる
            return
        program = compiled.program
        source_buffer = self._buffers[self._front]
        target = self._buffers[1 - self._front]
        target.bind(clear=(0.0, 0.0, 0.0, 0.0))
        GL.glDisable(GL.GL_BLEND)
        program.use()
        program.set_vec4("u_rect", FULL_RECT)
        program.set_bool("u_flip", False)
        program.set_vec2("u_size", (float(target.width), float(target.height)))
        program.set_float("u_pixel_scale", self.pixel_scale)
        program.bind_texture("u_texture", source_buffer.color, unit=0)
        program.set_int("u_motion_count", len(steps))
        program.set_vec4_array("u_motion_linear", [step[:4] for step in steps])
        program.set_vec2_array("u_motion_shift", [(step[4], step[5]) for step in steps])
        program.set_float_array("u_motion_weight", weights)
        self._quad.draw()
        self._front = 1 - self._front
        if self._edges is not None:
            # ぶれた裾は縁ではない 後ろで縁を当てにして硬くしない
            self._edges = replace(self._edges, known=False)
        self._content = (0.0, 0.0, float(self.width), float(self.height))
        if self._picture_box is not None:
            # ぶれた裾は入れ物の外へ伸びる 前の範囲のままだと、後ろのインターレース解除や
            # ノイズ除去が裾を絵の外として素通しする 裾はどこまで伸びたか追わずバッファ全体まで
            # 広げる 行を数える基準（``_row_box``）は広げない
            left, bottom, right, top = self._picture_box
            self._picture_box = (
                min(left, 0.0),
                min(bottom, 0.0),
                max(right, float(self.width)),
                max(top, float(self.height)),
            )

    def _motion_at(
        self, path: _Path, frame_of: _Frame, moments: list[float]
    ) -> list[tuple[float, Affine]]:
        """:meth:`_motion_steps` と同じ動きを、どの時刻の物かと組にして返す"""
        found: list[tuple[float, Affine]] = []
        for moment in moments:
            step = self._motion_steps(path, frame_of, [moment])
            if step:
                found.append((moment, step[0]))
        return found

    def _motion_steps(self, path: _Path, frame_of: _Frame, moments: list[float]) -> list[Affine]:
        """``moments`` の時刻ごとに、今の絵のどこを読むかの動き

        最後の絵の上では、今の位置から時刻 ``moment`` の位置へ戻す動き（今の配置の後に
        その時刻の配置の逆） ブラーは後ろの変形を掛ける前の絵に掛けるので、前の変形の逆で
        今の絵から最後の絵へ上げ、最後の絵の上で動かし、前の変形で今の絵へ下ろす
        後ろに変形が無ければ、上げて下ろす分は打ち消し合う
        """
        steps: list[Affine] = []
        for moment in moments:
            back = inverse(self._placement_at(path, moment))
            if back is None:
                # 潰れて戻せない時刻（拡大率 0）は何も写らない その時刻は数えずに飛ばす
                continue
            steps.append(then(then(then(frame_of.undo, frame_of.now), back), frame_of.before))
        return steps

    def _weighted_steps(
        self, path: _Path, frame_of: _Frame, times: list[float], widths: list[float]
    ) -> tuple[list[Affine], list[float]]:
        """描く時刻ごとの動きと、足して 1 になる重み（受け持つ時間の幅の割合）

        潰れて戻せない時刻は :meth:`_motion_steps` と同じく飛ばし、残りの幅で割る
        """
        steps: list[Affine] = []
        kept: list[float] = []
        for moment, width in zip(times, widths, strict=True):
            found = self._motion_steps(path, frame_of, [moment])
            if found:
                steps.append(found[0])
                kept.append(width)
        total = sum(kept)
        if total <= 0:
            return steps, [1.0 / len(steps)] * len(steps) if steps else []
        return steps, [width / total for width in kept]

    def _placement_at(self, path: _Path, moment: float, upto: int | None = None) -> Affine:
        """並びの変形を ``upto`` 個目の手前まで（省けば全部）掛けた、``moment`` での動き

        ``moment`` はフレーム（端数も可） 支点を決める範囲も、その時刻の値で並びの順に
        広げたり回したりしながら求める 今の範囲を使うと、範囲を広げる量が動く並びで、
        過去の時刻の支点がずれる
        """
        placed = IDENTITY
        box = path.start
        for move in path.moves[:upto]:
            definition = move.definition
            # 反転は透明度の反転も持つので縁は inverted_edges で動かす 裏返す動きは同じ
            if move.places and definition.moves_edges in (flipped_edges, inverted_edges):
                placed = then(placed, flip_affine(self._move_step(move, moment, box)))
            elif move.places and definition.moves_edges is transformed_edges:
                placed = then(placed, transform_affine(self._move_step(move, moment, box)))
            # 数えない動きでも、範囲を広げたり回したりした分は描く側に残る（
            # :meth:`_grow_object` は部分フィルタの中でも範囲を変え、閉じても戻さない）
            box = self._grown_box(move, moment, box)
        return placed

    def _grown_box(
        self, move: _Move, moment: float, box: tuple[float, float, float, float]
    ) -> tuple[float, float, float, float]:
        """``moment`` での :meth:`_grow_object` と同じ決まりで広げた範囲"""
        definition = move.definition
        # 描くときに飛ばす物（何も変えない値）は範囲も変えない :meth:`apply` と同じ決まり
        if definition.is_idle(move.effect):
            return box
        if definition.turns_object:
            box = turned_object(box, self._move_step(move, moment, box).pivot())
        if definition.expands_object is None:
            return box
        top, bottom, left, right = (
            _number(definition, move.effect, name, moment, self.pixel_scale)
            for name in definition.expands_object
        )
        return (box[0] - left, box[1] - bottom, box[2] + right, box[3] + top)

    def _move_step(
        self, move: _Move, moment: float, box: tuple[float, float, float, float]
    ) -> EdgeStep:
        """変形 1 つの ``moment`` での手掛かり 支点はその時刻に変形を掛ける時の範囲で決める"""
        scale = self.pixel_scale

        def number(name: str) -> float:
            return _number(move.definition, move.effect, name, moment, scale)

        def checked(name: str) -> bool:
            return _checked(move.definition, move.effect, name)

        def pivot() -> tuple[float, float]:
            return object_pivot(
                _choice(move.definition, move.effect, "pivot_h"),
                _choice(move.definition, move.effect, "pivot_v"),
                (number("anchor_x"), number("anchor_y")),
                box,
                (float(self.width), float(self.height)),
                self._origin,
            )

        return EdgeStep(number=number, checked=checked, pivot=pivot, placed=box)

    def _draw_pieces(
        self,
        program: Program,
        definition: EffectDefinition,
        effect: Effect,
        frame: int,
        target: Framebuffer,
    ) -> None:
        """中身の範囲に掛かる升目を 1 つずつ四角として ``target`` へ描き、先頭のバッファへ戻す

        欠片は重なりうるので、事前乗算で描いた順に重ねる エフェクトの間はストレートアルファで
        受け渡すので、重ね終えてから戻す 描いた後の先頭（``_front``）は変わらない
        """
        cell = _piece_size(definition, effect, frame, self.pixel_scale)
        first, columns, rows = piece_grid(self._content, cell, self.width, self.height)
        program.set_float("u_cell", cell)
        program.set_ivec2("u_first", first)
        program.set_int("u_columns", max(columns, 1))

        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
        self._quad.draw_instanced(columns * rows)
        GL.glDisable(GL.GL_BLEND)

        self._put_back(target)

    def _draw_quads(
        self,
        program: Program,
        definition: EffectDefinition,
        effect: Effect,
        frame: int,
        fps: float,
        target: Framebuffer,
    ) -> None:
        """CPU で作った表の四角を順に ``target`` へ重ね、先頭のバッファへ戻す

        :meth:`_draw_pieces` と同じく、描いた後の先頭（``_front``）は変わらない
        """
        quads = definition.quads
        assert quads is not None
        x, y = self.width * 0.5, self.height * 0.5
        content = self._content
        table = quads.table(
            definition.normalize(dict(effect.params)),
            QuadMoment(
                frame=frame,
                fps=fps,
                duration=self._duration,
                scale=self.pixel_scale,
                reach=math.hypot(
                    max(abs(content[0] - x), abs(content[2] - x)),
                    max(abs(content[1] - y), abs(content[3] - y)),
                ),
                half_width=x,
                half_height=y,
            ),
        )
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA)
        for start in range(0, len(table), QUAD_BATCH):
            batch = table[start : start + QUAD_BATCH]
            program.set_vec4_array("u_quads", batch.reshape(-1, 4).tolist())
            self._quad.draw_instanced(len(batch))
        GL.glDisable(GL.GL_BLEND)
        self._put_back(target, encoded=quads.encoded)

    def _put_back(self, target: Framebuffer, *, encoded: bool = False) -> None:
        """事前乗算で重ねた ``target`` を、ストレートアルファに戻して先頭のバッファへ書く

        ``encoded`` は重ねた値が sRGB で符号化した物か（リニアへ戻す）
        """
        # 読み終えた入力のバッファへ書く 入力はもう読まない
        self._buffers[self._front].bind(clear=(0.0, 0.0, 0.0, 0.0))
        self._blit.use()
        self._blit.set_bool("u_premultiplied", True)
        self._blit.set_bool("u_decode", encoded)
        self._blit.set_vec4("u_rect", FULL_RECT)
        self._blit.set_bool("u_flip", False)
        self._blit.bind_texture("u_texture", target.color)
        self._quad.draw()

    def _picture(self) -> tuple[float, float, float, float]:
        """いまの絵の範囲（画素、左・下・右・上） 前のエフェクトが動かした後の範囲

        ``u_object`` は変形で動かない 動かした後もそちらで端を切ると、動いた絵が元の位置の
        画素を読む（#594 ノイズ除去・インターレース解除） 入れ物の範囲を追えていればその範囲、
        追えなければ中身が載りうる範囲（``u_content``）を使う
        """
        if self._picture_box is not None:
            return self._picture_box
        return self._content

    def _row_top(self) -> float:
        """インターレース解除が行を数え始める上の端 追えていなければ入れ物の上の端"""
        if self._row_box is not None:
            return self._row_box[3]
        return self._picture()[3]

    def _moved_picture(
        self,
        definition: EffectDefinition,
        effect: Effect,
        frame: int,
        box: tuple[float, float, float, float] | None,
    ) -> tuple[float, float, float, float] | None:
        """中身を動かすエフェクトの後の範囲 ``box``（入れ物か行の基準）を縁と同じ動かし方で
        動かす 分からなければ None

        ``u_object`` が広がる前に呼ぶ（:meth:`_move_edges` と同じ）
        """
        if definition.moves_edges is None or box is None:
            return None
        step = self._edge_step(definition, effect, frame)
        if definition.moves_edges is transformed_edges:
            # 奥行きへ置いた変形も入れ物は運べる（縁と違い端数をそろえなくてよい）
            found = transformed_box(box, step)
        else:
            moved = definition.moves_edges(PictureEdges(box, (0.5, 0.5, 0.5, 0.5)), step)
            found = None if moved is None else moved.box
        if found is None or not all(map(math.isfinite, found)):
            return None
        return found

    def _set_edges(self, program: Program, screen: tuple[float, float, float, float]) -> None:
        """画面の範囲と絵の縁を渡す"""
        program.set_vec4("u_screen", screen)
        # 追えなくなった縁はバッファ全体 画素の境目から探す方だけが効く
        edges = self._edges
        whole = (0.0, 0.0, float(self.width), float(self.height))
        program.set_vec4("u_edges", whole if edges is None else edges.box)
        program.set_vec4("u_edge_soft", (0.5,) * 4 if edges is None else edges.soft)
        program.set_bool("u_edge_known", edges is not None and edges.known)
        board = self._board
        program.set_bool("u_quad_known", board is not None)
        if board is not None:
            program.set_vec4("u_quad_a", (*board[0], *board[1]))
            program.set_vec4("u_quad_b", (*board[2], *board[3]))
        mask = self._mask
        program.set_bool("u_mask_known", mask is not None)
        if mask is not None:
            for name, piece in zip(("a", "b"), (*mask, (), ()), strict=False):
                program.set_int(f"u_mask_count_{name}", len(piece))
                if piece:
                    program.set_vec2_array(f"u_mask_{name}", piece)

    def _screen_before(
        self, later: tuple[Effect, ...], frame: int
    ) -> tuple[float, float, float, float]:
        """``later`` を掛け終えて画面になる所が今のどこか 幅 0 なら縁に手を入れない

        後ろに動かす物（もう 1 つの変形・揺れ）があれば手を入れない 今の画面の端で硬くした縁や、
        はみ出しのバッファの画面の外へ伸びた帯が、動いた先で画面の中に見える 最後の変形は
        前の変形でなまった幅（:class:`PictureEdges` の ``soft``）ごと端を満たすので暗くはならない
        """
        following: list[tuple[EffectDefinition, Effect]] = []
        for effect in later:
            if not effect.enabled or _idle(effect):
                continue
            compiled = self._compile(effect)
            if compiled is None:
                continue
            definition = compiled.definition
            if definition.keeps_content or definition.scopes_following:
                continue
            if definition.screen_before is None:
                return (0.0, 0.0, 0.0, 0.0)
            following.append((definition, effect))
        screen: PictureEdges | None = PictureEdges(self._screen, (0.5, 0.5, 0.5, 0.5))
        for definition, effect in reversed(following):
            if screen is None or definition.screen_before is None:
                break
            screen = definition.screen_before(screen, self._edge_step(definition, effect, frame))
        return (0.0, 0.0, 0.0, 0.0) if screen is None else screen.box

    def _move_edges(self, definition: EffectDefinition, step: EdgeStep) -> None:
        """縁を動かすエフェクトの後で、絵の縁を動かす

        ``u_object`` が広がる前に呼ぶ シェーダは広がる前の範囲で支点を決めている
        """
        if definition.moves_edges is None or self._edges is None:
            return
        moved = definition.moves_edges(self._edges, step)
        # 桁の外の値（壊れたファイル）は掛け算で無限になる 次の変形が画素へ丸めるときに
        # 例外になり、そのコマの描画が止まるので、追うのをやめる
        if moved is not None and not all(map(math.isfinite, (*moved.box, *moved.soft))):
            moved = None
        self._edges = moved

    def _edge_step(self, definition: EffectDefinition, effect: Effect, frame: int) -> EdgeStep:
        """縁を動かす関数へ渡す、このエフェクトの手掛かり"""
        return EdgeStep(
            number=lambda name: _number(definition, effect, name, frame, self.pixel_scale),
            checked=lambda name: _checked(definition, effect, name),
            pivot=lambda: self._pivot(definition, effect, frame),
            placed=self._object,
            buffer=(0.0, 0.0, float(self.width), float(self.height)),
            picture=self._picture(),
            pixel_scale=self.pixel_scale,
        )

    def _pivot(
        self, definition: EffectDefinition, effect: Effect, frame: int
    ) -> tuple[float, float]:
        """支点（合成の画素） シェーダと同じ決まり（:func:`object_pivot`）"""
        return object_pivot(
            _choice(definition, effect, "pivot_h"),
            _choice(definition, effect, "pivot_v"),
            (
                _number(definition, effect, "anchor_x", frame, self.pixel_scale),
                _number(definition, effect, "anchor_y", frame, self.pixel_scale),
            ),
            self._object,
            (float(self.width), float(self.height)),
            self._origin,
        )

    def _grow_object(self, definition: EffectDefinition, effect: Effect, frame: int) -> None:
        """入れ物を広げるエフェクトの後で、絵の置かれた範囲を広げる

        広げないと、後ろに積んだミラーや角丸が**広げる前の範囲**で動く
        AviUtl の 領域拡張 → ミラー は、広げたぶんだけ鏡像が離れる並べ方
        """
        if definition.turns_object:
            # 丸める前の範囲にも同じ支点で同じ変形を掛けて追う 丸めた範囲で置き換えると、縁の
            # 画素の覆う割合が 1 になり、縮めたプレビューだけ外形に枠の線が出る 支点は描く側
            # （シェーダは u_object から決める）と同じ物を 1 回だけ求めて両方に使う 丸める前の
            # 範囲から別に求めると、端を支点にしたとき回した範囲が描いた絵とずれ、縁の 1 画素の
            # 行の覆う割合が 1 より小さく出て不透明度がずれる
            pivot = self._pivot(definition, effect, frame)
            self._object = turned_object(self._object, pivot)
            self._exact = turned_object(self._exact, pivot)
        if definition.expands_object is None:
            return
        top, bottom, left, right = (
            _number(definition, effect, name, frame, self.pixel_scale)
            for name in definition.expands_object
        )
        self._object = (
            self._object[0] - left,
            self._object[1] - bottom,
            self._object[2] + right,
            self._object[3] + top,
        )
        self._exact = (
            self._exact[0] - left,
            self._exact[1] - bottom,
            self._exact[2] + right,
            self._exact[3] + top,
        )

    def _clocks(
        self, definition: EffectDefinition, effect: Effect, frame: int, fps: float
    ) -> Mapping[str, Sequence[tuple[float, ...]]]:
        """時刻から倍精度で出しておく数（:attr:`EffectDefinition.clock`） 無いエフェクトは空"""
        if definition.clock is None:
            return {}
        numbers: dict[str, float] = {}
        start: dict[str, float] = {}
        moving: set[str] = set()
        for spec in definition.parameters:
            if isinstance(spec, TrackSpec):
                value = spec.coerce(effect.params.get(spec.name))
                numbers[spec.name] = spec.scaled_at(value, frame, self.pixel_scale)
                if value.is_animated:
                    moving.add(spec.name)
                    start[spec.name] = spec.scaled_at(value, 0, self.pixel_scale)
            elif isinstance(spec, SelectSpec):
                numbers[spec.name] = float(
                    spec.index_of(spec.coerce(effect.params.get(spec.name, spec.default)))
                )
        # シェーダが画面の画素へ戻すとき（scenery_half）と同じ下限で割る
        scale = max(self.pixel_scale, 1e-4)
        return definition.clock(
            numbers,
            ClockMoment(
                frame=frame,
                time=frame / fps if fps else 0.0,
                width=self.width / scale,
                height=self.height / scale,
                pixel_scale=self.pixel_scale,
                fps=fps,
                start={**numbers, **start},
                moving=frozenset(moving),
            ),
        )

    def _set_parameters(
        self, program: Program, definition: EffectDefinition, effect: Effect, frame: int
    ) -> None:
        """パラメータを uniform へ 名前はそのまま使う

        値は仕様の型へ寄せてから渡す ファイルから読んだ値は型までしか確かめて
        いないので、数のはずの所に文字が、整数の所に 32 ビットを超える数が入りうる
        そのまま渡すと GL の呼び出しが例外を投げ、プレビューも書き出しも止まる

        画像は 2 番のユニットから順に繋ぐ 0 と 1 は ``u_texture`` と ``u_source``
        """
        unit = 2
        for spec in definition.parameters:
            value: ParamValue | None = effect.params.get(spec.name)
            if value is None:
                value = spec.default_value()

            if isinstance(spec, TrackSpec):
                program.set_float(
                    spec.name, spec.scaled_at(spec.coerce(value), frame, self.pixel_scale)
                )
            elif isinstance(spec, ColorSpec):
                color = spec.coerce(value)
                program.set_vec4(
                    spec.name,
                    (
                        srgb_to_linear(color[0]),
                        srgb_to_linear(color[1]),
                        srgb_to_linear(color[2]),
                        color[3],
                    ),
                )
            elif isinstance(spec, SelectSpec):
                program.set_int(spec.name, spec.index_of(spec.coerce(value)))
            elif isinstance(spec, CheckSpec):
                program.set_bool(spec.name, spec.coerce(value))
            elif isinstance(spec, ValueSpec):
                program.set_int(spec.name, spec.coerce(value))
            elif isinstance(spec, GridSpec):
                self._set_grid(program, spec, spec.coerce(value))
            elif isinstance(spec, GradientSpec):
                _set_gradient(program, spec, spec.coerce(value))
            elif isinstance(spec, FileSpec) and spec.texture:
                unit = self._bind_image(program, spec, spec.coerce(value), unit)

    def _set_grid(self, program: Program, spec: GridSpec, value: tuple[float, ...]) -> None:
        """格子の点を uniform へ 点数は**毎回**渡す

        uniform の値はプログラムに残るので、格子の無いクリップが、前に描いた
        別のクリップの点数を引き継いで、覚えのない歪み方をする

        点をスカラーの uniform にしないのは、9x9 で 162 個になるため
        ``vec2`` の配列 1 本なら、点数が増えても送り方が変わらない
        """
        columns, rows = spec.size(value)
        program.set_int(f"{spec.name}_columns", columns)
        program.set_int(f"{spec.name}_rows", rows)
        if columns < 2 or rows < 2:
            return
        scale = self.pixel_scale if spec.pixels else 1.0
        points = [
            (value[2 + index * 2] * scale, value[3 + index * 2] * scale)
            for index in range(columns * rows)
        ]
        program.set_vec2_array(f"{spec.name}_points", points)

    def _bind_image(self, program: Program, spec: FileSpec, path: str, unit: int) -> int:
        """画像を次の空いたテクスチャユニットへ繋ぐ 次に使うユニットを返す

        大きさは**毎回**渡す uniform の値はプログラムに残るので、画像を外した
        クリップが、前に描いた別のクリップの大きさを引き継いで空の画像を読む
        """
        texture = self._images.get(path)
        if texture is None:
            program.set_vec2(f"{spec.name}_size", (0.0, 0.0))
            return unit
        program.bind_texture(spec.name, texture.handle, unit=unit)
        # 大きさは画像の画素ではなく、画像を等倍で置いたときに占める合成の画素で渡す
        # 画像は画面の画素 1 つに画像の画素 1 つで重なる物なので、画質を落とした
        # プレビューでは画像も同じだけ縮めて置かないと、模様だけ 2 倍に出る
        program.set_vec2(
            f"{spec.name}_size",
            (float(texture.width) * self.pixel_scale, float(texture.height) * self.pixel_scale),
        )
        return unit + 1

    def retain_images(self, keep: Collection[str]) -> None:
        """``keep`` に無い画像を GPU から手放す GL が current な所で呼ぶこと"""
        self._images.retain(keep)

    def stale_images(self) -> frozenset[str]:
        """前に読んだときから書き換わった画像のパス GL は触らない"""
        return self._images.stale()

    def _copy(self, source: Framebuffer, target: Framebuffer) -> None:
        target.bind(clear=(0.0, 0.0, 0.0, 0.0))
        GL.glDisable(GL.GL_BLEND)
        self._blit.use()
        self._blit.set_bool("u_premultiplied", False)
        self._blit.set_bool("u_decode", False)
        self._blit.set_vec4("u_rect", FULL_RECT)
        self._blit.set_bool("u_flip", False)
        self._blit.bind_texture("u_texture", source.color)
        self._quad.draw()

    def draws(self, effect: Effect) -> bool:
        """シェーダを組めて、実際に掛けられるエフェクトか 組めない物は省いて描く"""
        return self._compile(effect) is not None

    def _compile(self, effect: Effect) -> _Compiled | None:
        """エフェクトのシェーダを用意する 描画を伴わないものは ``None``

        コンパイルに失敗したエフェクトも ``None`` を覚えて、二度と試さない
        毎フレーム失敗し続けると、ログが埋まるうえに描画が止まる
        """
        if effect.kind in self._programs:
            return self._programs[effect.kind]

        definition = registry.get(effect.kind)
        compiled: _Compiled | None = None
        if definition is not None and definition.fragment_shader is not None:
            try:
                vertex = VERTEX_SHADER
                if definition.pieces is not None:
                    vertex = definition.pieces.vertex_shader
                elif definition.quads is not None:
                    vertex = definition.quads.vertex_shader.replace("QUAD_BATCH", str(QUAD_BATCH))
                compiled = _Compiled(
                    definition=definition,
                    program=Program(vertex, definition.fragment_shader),
                )
            except ShaderError as error:
                # 1 度だけ残す 黙って捨てると、エフェクトが何も起きないまま
                # 「値の写し間違い」を探すことになる（実際に閃光で 1 度やった）
                _log.warning("エフェクト %s のシェーダを組めなかった: %s", effect.kind, error)
                compiled = None

        self._programs[effect.kind] = compiled
        return compiled


def _idle(effect: Effect) -> bool:
    """絵を何も変えない値のエフェクトか（既定のままの配置と反転）"""
    definition = registry.get(effect.kind)
    return definition is not None and definition.is_idle(effect)


@dataclass(frozen=True, slots=True)
class _Placed:
    """並びの 1 つの描き方 :meth:`EffectProcessor._scope_plan` が決める"""

    compiled: _Compiled
    #: 何もしない値で、パスを通さない
    idle: bool
    #: 掛ける前に、開いている部分フィルタの範囲を閉じる
    closes: bool
    #: 部分フィルタで、後ろの範囲を開く
    opens: bool
    #: 効く範囲（開いた部分フィルタの並びの番号） 範囲の外なら None
    scope: int | None


@dataclass(frozen=True, slots=True)
class _Move:
    """モーションブラーの動きに数えるエフェクト 1 つ（変形・反転・範囲を広げる物と回す物）"""

    definition: EffectDefinition
    effect: Effect
    #: 中にある部分フィルタの並びの番号 範囲の外なら None
    scope: int | None = None
    #: 動きに数えるか 偽なら範囲を広げたり回したりした分だけ追う（:meth:`_Path.seen_from`）
    places: bool = True


@dataclass(frozen=True, slots=True)
class _Frame:
    """ブラーを掛ける時の配置 最後の配置・ブラーの前までの配置とその逆"""

    now: Affine
    before: Affine
    undo: Affine


@dataclass(frozen=True)
class _Path:
    """動きを求める並びと、その前の絵の置かれた範囲"""

    moves: list[_Move]
    start: tuple[float, float, float, float]

    def seen_from(self, scope: int | None) -> _Path:
        """部分フィルタ ``scope`` の中（範囲の外なら None）に置いたブラーから見た並び

        ブラーと違う部分フィルタの中の動きは、前でも後ろでも動きに数えない その動きは
        範囲の中の絵だけを動かす 範囲がどこを選ぶか（形や縁のぼかし）は画素ごとに決まり、
        絵全体を 1 つの動きでぶらすブラーからは分けられないので、数えると範囲の外の
        止まった絵までぶれる 数えない動きで動いた絵は、その動きの分はぶれない
        ただし並びからは抜かない 範囲を広げたり回したりした分は、描く側で範囲を閉じても
        残り、後ろの変形の支点を動かす（:attr:`_Move.places` を偽にして範囲だけ追う）
        どの範囲にも入らない動きと、ブラーと同じ範囲の中の動きは数える（範囲の外の絵には
        ブラーも掛からない）
        """
        if all(move.scope is None or move.scope == scope for move in self.moves):
            return self
        return _Path(
            [
                move if move.scope is None or move.scope == scope else replace(move, places=False)
                for move in self.moves
            ],
            self.start,
        )


def _drawing_order(effects: tuple[Effect, ...]) -> list[int]:
    """並びを描く順（並びの番号） オフスクリーン描画は後ろの固定の配置（反転・変形）を
    すぐ後ろへ前倒しで掛ける（:meth:`EffectProcessor._place_early` と同じ選び方）

    前のオフスクリーン描画が掛けた配置は、後ろのオフスクリーン描画で掛け直さない
    """
    order: list[int] = []
    done: set[int] = set()
    for index, effect in enumerate(effects):
        if index in done:
            continue
        order.append(index)
        if effect.kind != OFFSCREEN_KIND or not effect.enabled:
            continue
        for later in range(index + 1, len(effects)):
            item = effects[later]
            if later not in done and item.fixed and item.kind in PICTURE_FIXED:
                done.add(later)
                order.append(later)
    return order


def _counts_for_motion(definition: EffectDefinition) -> bool:
    """モーションブラーの動きと支点に関わるエフェクトか"""
    return moves_picture(definition)


def _even_moments(frame: float, shutter: float, count: int) -> list[float]:
    """シャッターが開いていた間を ``count`` 個に等しく分けた時刻（今から過去へ）"""
    return [frame - shutter * index / (count - 1) for index in range(count)]


@dataclass(frozen=True, slots=True)
class _Span:
    """窓の中で値の動くキー区間 1 つ（窓で切った両端） 同じ時間の範囲の欄はまとめる"""

    start: float
    end: float
    #: 区間の両端で値がどれだけ変わるか どの区間を先に見るかの目安 欄ごとに単位が違う
    #: （画素・%・度）が、並べる順にだけ使う
    size: float
    #: まとめた欄がどれも保持か 保持の区間は中で止まり、終わりの時刻には次の値へ移っている
    held: bool
    #: 先に調べる時刻（端と真ん中と曲線の山） 山は :data:`MOTION_TURNS` 個まで
    essential: tuple[float, ...]
    #: 区間を等しく分けた時刻 :attr:`essential` を全区間ぶん取った残りの枠でだけ調べる
    splits: tuple[float, ...]

    @property
    def key(self) -> tuple[float, float]:
        return (self.start, self.end)

    def owns(self, moment: float) -> bool:
        """``moment`` で描いた絵がこの区間を受け持てるか（保持は終わりを含めない）"""
        return self.start <= moment < self.end if self.held else self.start <= moment <= self.end


@dataclass
class _Gathered:
    """:func:`_moving_spans` で同じ時間の範囲の欄を集める途中"""

    size: float
    held: bool
    turns: set[float]


def _moving_spans(path: _Path, frame: float, shutter: float) -> list[_Span] | None:
    """窓（``frame - shutter`` から ``frame``）の中の動くキー区間 変わる量の大きい順

    窓は動く区間と止まる区間に分かれる 両端の値が同じ区間は止まる（補間は両端の値の差に
    進み具合を掛けるので、差が無ければ中でも動かない） 保持の区間も中では止まるが、終わりで
    次の値へ跳ぶので、値が違えば動く区間に数える（跳んだ先と前で絵の位置が違う）
    キーの時刻が float に直せない時は None（呼ぶ側はブラーを掛けない）
    """
    if shutter <= 0:
        return []
    start = frame - shutter
    # 同じ時間の範囲は 1 つにまとめる 欄ごとに別の区間にすると、描く時に同じ時間を
    # 2 度受け持ち、露光の重みを二重に数える（斜めの動きなど、同じ時刻のキー）
    gathered: dict[tuple[float, float], _Gathered] = {}
    for move in path.moves:
        for value in move.effect.params.values():
            if not isinstance(value, AnimatedValue):
                continue
            for left, right in itertools.pairwise(value.keyframes):
                if left.value == right.value or right.frame <= start or left.frame >= frame:
                    continue
                try:
                    first, last = float(left.frame), float(right.frame)
                except OverflowError:
                    return None
                if not (math.isfinite(first) and math.isfinite(last)):
                    return None
                low, high = max(first, start), min(last, float(frame))
                if high <= low:
                    continue
                held = left.interpolation is Interpolation.HOLD
                size = abs(right.value - left.value)
                turns = [t for t in _turning_times(left, first, last) if low < t < high]
                same = gathered.get((low, high))
                if same is None:
                    gathered[(low, high)] = _Gathered(size=size, held=held, turns=set(turns))
                else:
                    same.size = max(same.size, size)
                    same.held = same.held and held
                    same.turns.update(turns)
    spans = []
    for (low, high), found in gathered.items():
        middle = (low + high) * 0.5
        # 制御点の違う欄をまとめると、山の時刻は欄の数だけ増える 等しく選んで数を抑える
        # （まとめた後の 1 区間を調べる数が変形の数に比べて増えない）
        chosen = _thinned(sorted(found.turns - {low, middle, high}), MOTION_TURNS)
        essential = tuple(sorted({low, middle, high, *chosen}))
        # 1 つの欄が単調でも、ほかの欄（支点・拡大率など）と合わせた後の位置は区間の中で
        # 行って戻りうる（直線の X と、同じ端のベジェの支点など） 端と真ん中と山だけでは
        # 合わせた動きが 0 に見えるので、区間を等しく分けた時刻も見る 保持は中で止まる
        splits = (
            ()
            if found.held
            else tuple(
                t
                for t in (
                    low + (high - low) * index / MOTION_PROBE_SPLIT
                    for index in range(1, MOTION_PROBE_SPLIT)
                )
                if t not in essential
            )
        )
        spans.append(
            _Span(
                start=low,
                end=high,
                size=found.size,
                held=found.held,
                essential=essential,
                splits=splits,
            )
        )
    spans.sort(key=lambda span: -span.size)
    return spans


def _turning_times(left: Keyframe, first: float, last: float) -> list[float]:
    """キー区間の中で、値が向きを変えうる時刻（曲線の山と谷）

    ベジェは制御点から山の位置を出す（y の 3 次式の傾きが 0 になる所を x へ移す）
    直線と CSS のイージング（制御点の y が 0..1 の中）は山を持たない 名前の付いた曲線
    （Back・Elastic など）は形から出せないので、区間を :data:`MOTION_PROBE_SPLIT` 個に分ける
    """
    span = last - first
    if left.curve:
        return [first + span * index / MOTION_PROBE_SPLIT for index in range(1, MOTION_PROBE_SPLIT)]
    if left.interpolation is not Interpolation.BEZIER or left.control_points is None:
        return []
    x1, y1, x2, y2 = left.control_points
    # y(s) = 3 y1 s (1-s)^2 + 3 y2 s^2 (1-s) + s^3 の傾き a s^2 + b s + c
    a = 3.0 * (3.0 * y1 - 3.0 * y2 + 1.0)
    b = 2.0 * (3.0 * y2 - 6.0 * y1)
    c = 3.0 * y1
    roots: list[float] = []
    if abs(a) < 1e-12:
        if abs(b) > 1e-12:
            roots.append(-c / b)
    else:
        found = b * b - 4.0 * a * c
        if found >= 0.0:
            root = math.sqrt(found)
            roots.extend(((-b - root) / (2.0 * a), (-b + root) / (2.0 * a)))
    times: list[float] = []
    for s in roots:
        if 0.0 < s < 1.0 and math.isfinite(s):
            inv = 1.0 - s
            progress = 3.0 * x1 * s * inv * inv + 3.0 * x2 * s * s * inv + s * s * s
            times.append(first + span * progress)
    return times


def _probe_moments(
    spans: list[_Span], frame: float, shutter: float, count: int
) -> tuple[list[float], frozenset[tuple[float, float]]]:
    """動いたかを調べる時刻（今から過去へ）と、調べるはずの時刻をすべて調べた区間

    1 つの時刻ごとに並びの変形をすべて読むので、:data:`MOTION_PROBES` までにする
    枠は次の順に埋め、入りきらない段は等しく選ぶ（区間ごとには変わる量の大きい順）
    1. 窓の両端
    2. 区間の端と真ん中と曲線の山（全区間ぶん）
    3. 区間を等しく分けた時刻
    4. 窓を等しく分けた時刻
    区間を等しく分けた時刻を区間ごとに先に入れると、区間が 15 ほどで枠が尽き、後の区間を
    1 つも調べられなかった
    """
    if shutter <= 0:
        return [float(frame)], frozenset(span.key for span in spans)
    kept = {float(frame), frame - shutter}

    def take(moments: Iterable[float]) -> bool:
        """枠の残りへ入れ、すべて入ったかを返す"""
        new = sorted(set(moments) - kept)
        room = MOTION_PROBES - len(kept)
        kept.update(_thinned(new, room))
        return len(new) <= room

    whole = {span.key: take(span.essential) for span in spans}
    for span in spans:
        whole[span.key] = take(span.splits) and whole[span.key]
    take(_even_moments(frame, shutter, count))
    measured = frozenset(key for key, done in whole.items() if done)
    return sorted(kept, reverse=True), measured


@dataclass(frozen=True, slots=True)
class _Probed:
    """調べた時刻ごとの、今の位置からの離れ方（仕上がりの画素）"""

    #: ``(時刻, 離れ方)`` 時刻の早い順
    distances: list[tuple[float, float]]
    #: 調べるはずの時刻をすべて調べた区間（:func:`_probe_moments`）
    measured: frozenset[tuple[float, float]]

    def strongest(self, span: _Span) -> tuple[float, float, bool]:
        """区間を受け持つ時刻（調べた中で今の位置から一番離れた所）と、その離れ方と、
        区間の動きを測りきったか

        測りきっていない区間で、調べた時刻がどれも止まって見えた時は、調べた時刻の間の一番
        広い所の真ん中を返す（離れ方は 0） 止まった時刻を返すと、足しても同じ止まった絵に
        なり、調べなかった区間の内側の動きを描けない
        """
        at = bisect.bisect_left(self.distances, (span.start, -math.inf))
        seen: list[float] = []
        best, far = (span.start + span.end) * 0.5, -1.0
        for moment, distance in itertools.islice(self.distances, at, None):
            if moment > span.end:
                break
            if span.owns(moment):
                seen.append(moment)
                if distance > far:
                    best, far = moment, distance
        measured = span.key in self.measured
        if not measured and far < STILL_PIXELS:
            edges = sorted({span.start, span.end, *seen})
            low, high = max(itertools.pairwise(edges), key=lambda pair: pair[1] - pair[0])
            best = (low + high) * 0.5
        return best, max(far, 0.0), measured


def _drawn_moments(
    spans: list[_Span], frame: float, shutter: float, count: int, probed: _Probed
) -> tuple[list[float], list[float]]:
    """描く時刻と、それぞれが受け持つ時間の幅

    窓を ``count`` 個に等しく分けた時刻が、同じ幅ずつ受け持つ（区間の時間の長さに比べて
    割り振る形 今までの描き方と同じ絵） その時刻が中に 1 つも入らない動く区間（等しく
    分けた間より短い行き来や跳び）には、変わる量の大きい区間から 1 枚ずつ足す 足した時刻は
    調べた時刻のうち区間の中で今の位置から一番離れた所で、区間の長さの分を受け持つ
    その分は近い等しく分けた時刻から順に、残りの幅のある所から移す（シャッターが開いた間の
    どの時刻も、写る長さに比べて重なる）
    足さないのは、測りきって見える動き（1/100 画素以上）が無かった区間だけ 調べる枠から
    あふれた区間は、測った所が止まっていても足す（測らなかった所で動いているかもしれない）
    :data:`MOTION_SAMPLES` に収まらない時は、等しく分けた数を減らして足す枠を空ける
    （等しく分けた数は 2 まで）
    """

    def extras(times: list[float], room: int) -> list[tuple[float, float]]:
        """足す時刻と、それが受け持つ時間の幅"""
        picked: list[tuple[float, float]] = []
        #: 足した区間の時間の範囲 重なる所を 2 度受け持たない（露光の重みを二重に数えない）
        taken: list[tuple[float, float]] = []
        for span in spans:
            if len(picked) >= room:
                break
            if any(span.start < moment < span.end for moment in times):
                continue
            moment, far, measured = probed.strongest(span)
            if measured and far < STILL_PIXELS:
                continue
            width = _uncovered(span.start, span.end, taken)
            if width > 0.0:
                picked.append((moment, width))
                taken.append(span.key)
        return picked

    times = _even_moments(frame, shutter, count)
    added = extras(times, MOTION_SAMPLES - 2)
    if not added:
        return times, [1.0] * len(times)
    if count + len(added) > MOTION_SAMPLES:
        count = max(2, MOTION_SAMPLES - len(added))
        times = _even_moments(frame, shutter, count)
        added = extras(times, MOTION_SAMPLES - count)
    widths = [shutter / count] * count
    for moment, width in added:
        # 一番近い時刻の残りだけで打ち切ると、同じ時刻の近くに足した区間が集まった時に
        # 後の区間の重みが 0 になる 足りない分は次に近い時刻から移す（重みの総和は同じ）
        moved = 0.0
        for index in sorted(range(count), key=lambda index: abs(times[index] - moment)):
            if moved >= width:
                break
            part = min(width - moved, widths[index])
            widths[index] -= part
            moved += part
        times.append(moment)
        widths.append(moved)
    return times, widths


def _uncovered(start: float, end: float, taken: list[tuple[float, float]]) -> float:
    """``start`` から ``end`` のうち、``taken`` の範囲のどれにも入らない長さ"""
    covered = 0.0
    edge = start
    for low, high in sorted(taken):
        low, high = max(low, edge), min(high, end)
        if high > low:
            covered += high - low
            edge = high
    return max(end - start - covered, 0.0)


def _thinned(moments: list[float], limit: int) -> list[float]:
    """並んだ時刻から ``limit`` 個を等しく選ぶ（2 個以上なら両端を残す）"""
    if len(moments) <= limit:
        return moments
    if limit <= 0:
        return []
    if limit == 1:
        return [moments[len(moments) // 2]]
    last = len(moments) - 1
    return [moments[round(index * last / (limit - 1))] for index in range(limit)]


#: 動くキー区間を、動いたか調べるために等しく分ける数 欄ごとの山は形から出せても、ほかの欄と
#: 合わせた後の行き来は出せない 名前の付いた曲線（Back・Elastic など）も形から山を出せない
MOTION_PROBE_SPLIT = 8
#: 同じ時間の範囲にまとめた 1 区間で調べる曲線の山の数の上限 制御点の違う欄をまとめると
#: 山は欄の数だけ増える（256 の変形で 500 を越える）
MOTION_TURNS = MOTION_PROBE_SPLIT - 1
#: 1 つのブラーが 1 フレームで動きを調べる時刻の上限 1 時刻ごとに並びの変形をすべて読む
#: 描く絵の数の上限（:data:`MOTION_SAMPLES` の 64）の 2 倍にして、キーの時刻をほぼ残す
MOTION_PROBES = 128


#: モーションブラーで重ねた絵の間をどこまで開けてよいか（合成の画素）
MOTION_GAP = 2.0


def _sample_count(gap: float, length: float, count: int) -> int:
    """重ねる数 隣の絵の間 ``gap`` と道のり ``length`` を 2 画素ずつで埋める（上限まで）

    掛けたり割ったりする前に上限と比べる 有限でも大きな ``gap`` に ``count - 1`` を
    掛けると無限大になり、整数へ切り上げる所で例外になって描画が止まる
    """
    most = MOTION_SAMPLES - 1
    if gap >= most * MOTION_GAP / (count - 1) or length >= most * MOTION_GAP:
        return MOTION_SAMPLES
    by_gap = math.ceil(gap * (count - 1) / MOTION_GAP)
    by_length = math.ceil(length / MOTION_GAP)
    return min(max(by_gap, by_length) + 1, MOTION_SAMPLES)


def _moved(move: Affine, point: tuple[float, float]) -> tuple[float, float]:
    x, y = point
    return (move[0] * x + move[1] * y + move[4], move[2] * x + move[3] * y + move[5])


def _travel(
    first: Affine, second: Affine, corners: list[tuple[float, float]], later: Affine
) -> float:
    """今の絵の四隅を 2 つの動きで運んだ先が、仕上がりでどれだけ離れるか（一番離れる隅）

    ``later`` はブラーより後ろの変形 運んだ先をそれで仕上がりの画素へ移してから測る
    """
    far = 0.0
    for point in corners:
        a, b = _moved(then(first, later), point), _moved(then(second, later), point)
        distance = math.hypot(a[0] - b[0], a[1] - b[1])
        if not math.isfinite(distance):
            # 掛け合わせた動きが float に収まらない NaN は max で読み飛ばされ、止まりに
            # 見えてしまうので、無限大として返す（呼ぶ側はブラーを掛けない）
            return math.inf
        far = max(far, distance)
    return far


#: 見えない動きの大きさ（仕上がりの画素） これより小さく動いても絵は変わらない
STILL_PIXELS = 0.01


def _still(move: Affine, corners: list[tuple[float, float]], later: Affine) -> bool:
    """仕上がりの画素で動かないか 1/100 画素より小さい動きは見えない"""
    return _travel(IDENTITY, move, corners, later) < STILL_PIXELS


def _number(
    definition: EffectDefinition, effect: Effect, name: str, frame: float, scale: float
) -> float:
    """エフェクトの数の項目を 1 つ、シェーダへ渡すのと同じ形で読む 読めなければ 0

    値の通し方は :meth:`EffectProcessor._set_parameters` と**同じにする**
    （``spec.coerce`` と :meth:`TrackSpec.scaled_at` を通す） 別の読み方をすると、
    シェーダへ渡る値と入れ物を広げる量が食い違い、後ろのエフェクトだけずれる
    """
    spec = definition.spec(name)
    if not isinstance(spec, TrackSpec):
        return 0.0
    value = effect.params.get(name)
    raw = spec.default_value() if value is None else value
    return float(spec.scaled_at(spec.coerce(raw), frame, scale))


def _checked(definition: EffectDefinition, effect: Effect, name: str) -> bool:
    """真偽の項目を 1 つ、シェーダへ渡すのと同じ形で読む 項目が無ければ偽"""
    spec = definition.spec(name)
    if not isinstance(spec, CheckSpec):
        return False
    value = effect.params.get(name)
    return spec.coerce(spec.default_value() if value is None else value)


def _choice(definition: EffectDefinition, effect: Effect, name: str) -> str:
    """選択肢の項目を 1 つ読む 項目が無ければ空（支点なら絵の中央の扱い）"""
    spec = definition.spec(name)
    if not isinstance(spec, SelectSpec):
        return ""
    value = spec.coerce(effect.params.get(name))
    return value if isinstance(value, str) else ""


def piece_grid(
    content: tuple[float, float, float, float], cell: float, width: int, height: int
) -> tuple[tuple[int, int], int, int]:
    """中身の範囲（左・下・右・上）に掛かる升目 左下の升目の番号・横の数・縦の数を返す

    欠片は元の絵の中身の範囲にしか無い そこに掛かる升目だけを描けば、散った後でも
    元の絵を割った数より多くは描かない u_object ではなく u_content で切る
    前の変形で広げた絵は u_object の外まである（#199）
    バッファの外でも切る 外の画素は元から無い（読めば透明）ので描いても何も出ず、
    画面より大きく置いた絵で四角の数だけが膨らむ

    右と上の端は、端に少しでも掛かる升目まで数える 画質を落とすと升目の一辺も中身の端も
    半端な数になり、端の画素の中心だけで数えると、中身の残る最後の升目が丸ごと抜ける
    """
    left, bottom, right, top = content
    left, bottom = max(left, 0.0), max(bottom, 0.0)
    right, top = min(right, float(width)), min(top, float(height))
    first = (math.floor(left / cell), math.floor(bottom / cell))
    columns = max(math.ceil(right / cell) - first[0], 0)
    rows = max(math.ceil(top / cell) - first[1], 0)
    return first, columns, rows


def _piece_size(definition: EffectDefinition, effect: Effect, frame: int, scale: float) -> float:
    """升目の一辺（合成の画素） 下限（画面の画素）より小さくしない

    下限も画面の画素なので縮めてから比べる 縮めないと、画質を落としたプレビューでだけ
    細かい欠片が下限で太り、書き出しと割れ方が変わる 数でない値（NaN・無限）は下限に
    寄せる そのまま割ると升目の数が求まらず、描く数が壊れる
    """
    pieces = definition.pieces
    assert pieces is not None
    minimum = pieces.minimum * scale
    size = _number(definition, effect, pieces.size, frame, scale)
    return size if math.isfinite(size) and size > minimum else minimum


_BLIT_FRAGMENT = (
    """
#version 430 core
in vec2 v_uv;
out vec4 frag_color;
uniform sampler2D u_texture;
uniform bool u_premultiplied;
// 渡された絵が sRGB で符号化した値か（sRGB で重ねた合成先のキャンバス）
uniform bool u_decode;
"""
    + AREA_SAMPLING
    + """
void main() {
    // 素材を枠へ収めて縮めるときも、変形のエフェクトと同じく事前乗算で平均する
    // GL の補間のままだと、透明な所に残った色が縁へにじむ（#179）
    vec4 color = area_premul(u_texture, v_uv, dFdx(v_uv), dFdy(v_uv), u_premultiplied);
    color = color.a > 0.0001 ? vec4(color.rgb / color.a, color.a) : vec4(0.0);
    if (u_decode) {
        // 上は切らない sRGB のキャンバスで 1 を越えるのは、1 を越える色を受け取る重ね方
        // （BlendMode.OVER_UNIT_KEEP #648）で置いた所だけで、切ると後ろの効果と最後の重ね方へ
        // 越えた分が届かない 1 以下の値は前と同じ
        vec3 c = max(color.rgb, 0.0);
        color.rgb = mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c));
    }
    frag_color = color;
}
"""
)
