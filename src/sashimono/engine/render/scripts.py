"""AviUtl スクリプトを描画の流れに組み込む

スクリプトは 1 枚の画像と描画パラメータを書き換える その結果は「何回・どこへ・
どう変形して描くか」の一覧（:class:`~sashimono.compat.aviutl.objapi.DrawCall`）に
なるので、レンダラはそれを順に合成すればよい

**Lua は Qt を知らない** テキストや図形を作る ``obj.load`` は
:func:`~sashimono.engine.sources.render_source` に委ねる 互換層をエンジンから
切り離しておくと、互換層だけをテストできる
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import fields
from typing import Any

import numpy as np

from sashimono.compat.aviutl import PREFIX
from sashimono.compat.aviutl.catalog import SCRIPT_SUFFIXES, ScriptCatalog, script_catalog
from sashimono.compat.aviutl.control import lua_value
from sashimono.compat.aviutl.mapping import script_filter_effects
from sashimono.compat.aviutl.objapi import (
    DrawCall,
    EffectRequest,
    ObjectState,
    bake_segment,
    first_segment,
)
from sashimono.compat.aviutl.runtime import acquire_runtime, blank_image, release_runtime
from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND
from sashimono.core.model import AnimatedValue, Clip, Effect, GeneratedSource, ParamValue
from sashimono.effects.definition import registry
from sashimono.effects.retouch import OFFSCREEN_KIND
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE
from sashimono.engine.sources import drawn_bold_italic, render_source

__all__ = [
    "ScriptStage",
    "has_lua_script",
    "is_scene_change",
    "is_scripted_kind",
    "requested_effects",
    "script_catalog",
    "script_effects",
    "split_effects",
    "text_font",
]


#: 欄に書いた Lua が失敗したときの記録の名前
_SCRIPT_CONTROL_LABEL = "スクリプト制御"

#: 積んだ効果を絵へ掛けて返す関数 ``(絵, 効果, フレーム, fps, クリップの長さ) -> 絵``
#: 掛けられないとき（GPU の作れる大きさを超える）は ``None``
#: GPU を持つレンダラが渡す（:class:`~sashimono.engine.render.script_bake.ScriptEffectBaker`）
ApplyEffects = Callable[[np.ndarray, tuple[Effect, ...], int, float, int], np.ndarray | None]


def is_scripted_kind(kind: str) -> bool:
    """Lua で走らせる種類か 配布スクリプトと、欄に書いた Lua（スクリプト制御 #594）"""
    return kind.startswith(PREFIX) or kind == SCRIPT_CONTROL_KIND


def has_lua_script(effects: tuple[Effect, ...]) -> bool:
    """欄に Lua を書く効果（スクリプト制御 #594）を有効で積んでいるか"""
    return any(e.kind == SCRIPT_CONTROL_KIND and e.enabled for e in effects)


def _snapshot(state: ObjectState) -> dict[str, Any]:
    """走らせる前の ``obj`` の写し 入れ物（並び・辞書・絵）は複製して、後の書き換えから守る

    退避バッファ（``buffers``）は中の絵も複製する 辞書だけ写すと、バッファへの描画は
    同じ配列を書き換えるので、止まった Lua が描きかけた画素を後ろの Lua が読み戻す
    """
    copied: dict[str, Any] = {}
    for item in fields(state):
        value = getattr(state, item.name)
        if item.name == "buffers":
            value = {name: image.copy() for name, image in value.items()}
        elif isinstance(value, np.ndarray | list | dict):
            value = value.copy()
        copied[item.name] = value
    return copied


def _restore(state: ObjectState, copied: dict[str, Any]) -> None:
    for name, value in copied.items():
        setattr(state, name, value)


def split_effects(effects: tuple[Effect, ...]) -> tuple[tuple[Effect, ...], tuple[Effect, ...]]:
    """エフェクトを「GPU で処理するもの」と「スクリプト」に分ける"""
    gpu = tuple(e for e in effects if not is_scripted_kind(e.kind))
    scripts = tuple(e for e in effects if is_scripted_kind(e.kind))
    return gpu, scripts


def script_effects(effects: tuple[Effect, ...]) -> tuple[Effect, ...]:
    return tuple(e for e in effects if is_scripted_kind(e.kind) and e.enabled)


def is_scene_change(kind: str) -> bool:
    """シーンチェンジ（``.scn`` ``.scn2``）のスクリプトを指す種別か

    種別の中のファイル名の拡張子で見る（``aviutl:フォルダ/@ディザσ.scn:ディザワイプ(時計)``）
    一覧に引きに行かないのは、スクリプトが手元に無い機械でも前の場面の効果と取り違えない
    ため 取り違えると、前の場面へ掛けるスクリプトとして数えられ、場面も切り替わらない
    """
    if not kind.startswith(PREFIX):
        return False
    path = kind[len(PREFIX) :].rpartition(":")[0]
    suffix = path[path.rfind(".") :].lower() if "." in path else ""
    return SCRIPT_SUFFIXES.get(suffix) == "scn"


class ScriptStage:
    """クリップに積まれた AviUtl スクリプトを走らせる係

    Lua ランタイムは 1 つを使い回す フレームごとに作り直すと、標準ライブラリの
    用意だけで描画の余裕を食う
    """

    def __init__(
        self,
        catalog: ScriptCatalog,
        *,
        screen: tuple[int, int],
        apply_effects: ApplyEffects | None = None,
    ) -> None:
        self._catalog = catalog
        self._screen = screen
        #: ``obj.effect`` で積んだ効果を、絵を読む・変える呼び出しの前に掛ける（#176）
        self._apply_effects = apply_effects
        #: いま走らせているクリップのフレーム・fps・長さ 効果の動きが時刻を見る
        self._timing: tuple[int, float, int] = (0, 30.0, 1)
        # 借りる 配布物の DLL を読んだランタイムは手放せない（手放すと落ちる）ので、前の
        # 描画係が返した物を使い回す 毎回作ると、閉じた描画係の数だけ積み上がる
        self._runtime = acquire_runtime(
            render_source=self._render_source,
            apply_effects=self._apply_requested if apply_effects is not None else None,
        )
        self._closed = False
        # 共通処理のファイル（.mod2）はスクリプトと同じ場所に置かれている
        self._runtime.set_roots(catalog.roots)

    def set_screen(self, width: int, height: int) -> None:
        self._screen = (width, height)

    def close(self) -> None:
        """ランタイムを返す 描画係を閉じるときに呼ぶ この後は走らせない"""
        if self._closed:
            return
        self._closed = True
        release_runtime(self._runtime)

    def run(
        self,
        clip: Clip,
        effects: tuple[Effect, ...],
        image: np.ndarray,
        *,
        frame: int,
        fps: float,
        layer: int = 0,
        framebuffer: Callable[[], np.ndarray | None] | None = None,
    ) -> tuple[DrawCall, ...]:
        """スクリプトを順に走らせ、描画の一覧を返す

        1 つの状態を渡していくのは AviUtl と同じ 前のスクリプトが動かした位置に、
        次のスクリプトがさらに手を入れる形になる

        ``framebuffer`` はそれまでに下へ重ねた画面を読む関数（``obj.copybuffer`` の ``frm``）
        画面の画素の大きさで、ストレートアルファの絵を返す
        """
        draws, _, _, _ = self._run(
            clip, effects, image, frame=frame, fps=fps, layer=layer, framebuffer=framebuffer
        )
        return draws

    def run_ordered(
        self,
        clip: Clip,
        effects: tuple[Effect, ...],
        image: np.ndarray,
        *,
        frame: int,
        fps: float,
        layer: int = 0,
        framebuffer: Callable[[], np.ndarray | None] | None = None,
    ) -> tuple[tuple[DrawCall, ...], tuple[Effect, ...], tuple[Effect, ...]]:
        """GPU の効果も並びのまま渡して走らせ、描画の一覧と後に回した GPU の効果を返す

        欄に書いた Lua（``lua_script``）の前に積んだ GPU の効果は、走らせる前の絵へ掛ける
        後へ回すと、Lua が読み込んだ図形まで前の効果（反転など）が掛かる（#594）
        配布スクリプトの前の効果は、前からと同じく後へ回す
        後に回した効果は 2 つに分けて返す 最初のスクリプトより前の物は、描画ごとの
        ``obj.effect`` の要求より先に、後ろの物は要求の後に掛ける
        """
        draws, _, ahead, behind = self._run(
            clip,
            effects,
            image,
            frame=frame,
            fps=fps,
            layer=layer,
            framebuffer=framebuffer,
        )
        return draws, ahead, behind

    def run_scene_change(
        self,
        clip: Clip,
        effects: tuple[Effect, ...],
        before: np.ndarray,
        after: np.ndarray,
        *,
        frame: int,
        fps: float,
        progress: float,
    ) -> tuple[tuple[DrawCall, ...], tuple[Effect, ...]]:
        """シーンチェンジのスクリプトを積んだ順に走らせ、描画の一覧と走らなかった効果を返す

        何本も積んだときは、アニメーション効果と同じく 1 つの ``obj`` を順に渡していく
        （前のスクリプトが削った絵に、次のスクリプトがさらに手を入れる）

        **前の場面をオブジェクト、後の場面をフレームバッファ**に入れて走らせる 返した描画を
        フレームバッファ（後の場面）の上へ重ねた物がその時刻の絵になる 進み具合（0〜1）は
        ``obj.getvalue("scenechange")`` で読ませる

        向きは配布物 4 本（sigma の ``@ディザσ.scn``）の書かれ方から読んだ どれも進み具合が
        0 のときオブジェクトをそのまま描き、1 に近づくほどオブジェクトを削って（ディザで
        抜く・扇や図形や斜めに切る）フレームバッファを見せる 逆に入れると、4 本とも後の
        場面から始まって前の場面で終わる 実物の AviUtl で並べて測ってはいない

        走らなかった効果を返すのは、失敗したときの描画（前の場面をそのまま 1 回）を重ねると、
        最後まで前の場面のまま切り替わらないため 空でなければ、呼ぶ側は切り替え方どおりに
        描き直し、走らなかった物だけを数える（走った物まで数えると、どれを直せばよいか分からない）
        """
        draws, failed, _, _ = self._run(
            clip,
            effects,
            before,
            frame=frame,
            fps=fps,
            framebuffer=lambda: after,
            scenechange=progress,
        )
        return draws, failed

    def _run(
        self,
        clip: Clip,
        effects: tuple[Effect, ...],
        image: np.ndarray,
        *,
        frame: int,
        fps: float,
        layer: int = 0,
        framebuffer: Callable[[], np.ndarray | None] | None = None,
        scenechange: float | None = None,
    ) -> tuple[tuple[DrawCall, ...], tuple[Effect, ...], tuple[Effect, ...], tuple[Effect, ...]]:
        """スクリプトを順に走らせ、描画の一覧と、走らなかった効果と、後へ回した GPU の効果を返す

        後へ回した効果は、最初のスクリプトより前の物と後ろの物に分けて返す

        ``effects`` に GPU の効果が混ざっていれば、欄に書いた Lua の前で今の絵へ掛ける
        掛けられない（GPU を持たない）ときと、配布スクリプトの前の物は後へ回す
        """
        state = ObjectState(
            image=image,
            screen_w=self._screen[0],
            screen_h=self._screen[1],
            frame=frame,
            totalframe=max(1, clip.duration),
            framerate=fps,
            layer=layer,
            framebuffer=framebuffer,
            scenechange=scenechange,
        )
        self._timing = (frame, fps, max(1, clip.duration))
        state.base_x, state.base_y = _placed_at(clip, frame)

        failed: list[Effect] = []
        pending: list[Effect] = []
        #: ``pending`` の頭のうち、最初のスクリプトより前に並んだ物の数 描くときに
        #: スクリプトが積んだ要求より先に掛ける 残りは要求の後に掛ける
        ahead = 0
        ran = False
        for effect in effects:
            if not is_scripted_kind(effect.kind):
                pending.append(effect)
                if not ran:
                    ahead += 1
                continue
            ran = True
            if effect.kind == SCRIPT_CONTROL_KIND:
                if pending:
                    done = self._bake_pending(
                        state, pending, ahead, frame, fps, max(1, clip.duration)
                    )
                    del pending[:done]
                    ahead = max(0, ahead - done)
                # 欄に書いた Lua 置き場のスクリプトと同じく 1 つの obj を渡していく
                # 走らせる前の obj を写しておく 途中で止まった（誤り・命令数の上限）ときに、
                # 動かしかけた位置や積みかけた描画を後ろへ渡さず、前の状態のまま続ける
                before = _snapshot(state)
                _apply_params(state, effect, frame)
                written = effect.params.get(SCRIPT_SOURCE, "")
                result = self._runtime.run(
                    written if isinstance(written, str) else "",
                    state,
                    script=_SCRIPT_CONTROL_LABEL,
                    embedded=True,
                )
                if result.failed:
                    _restore(state, before)
                    failed.append(effect)
                continue
            entry = self._catalog.get(effect.kind)
            if entry is None:
                # 手元に無いスクリプトは走らせていない シーンチェンジでは、失敗と同じく
                # 切り替え方どおりに描き直してもらう
                failed.append(effect)
                continue
            _apply_params(state, effect, frame)
            result = self._runtime.run(
                entry.source,
                state,
                header=entry.header,
                script=entry.label,
                folder=entry.folder,
            )
            if result.failed:
                failed.append(effect)

        return state.result(), tuple(failed), tuple(pending[:ahead]), tuple(pending[ahead:])

    def expand_text(
        self,
        text: str,
        *,
        frame: int,
        fps: float,
        duration: int,
        font: dict[str, Any] | None = None,
        layer: int = 0,
    ) -> str:
        """テキスト欄に埋め込んだ Lua を、そのフレームの文字にする

        ``font`` はそのテキストオブジェクトの書体の設定 ``obj.getfont`` が
        これを返す 渡さないと、合成フォントのエイリアスのように
        ``obj.getfont`` で大きさや字間を取って組むスクリプトが、
        設定欄に書いた値ではなく既定値で組む

        ``layer`` は ``obj.layer`` PSDToolKit の字幕はテキストの Lua でレイヤー番号ごとに
        字幕の状態を置き、同じレイヤーの吹き出しがそれを読む
        """
        state = ObjectState(
            image=blank_image(1, 1),
            screen_w=self._screen[0],
            screen_h=self._screen[1],
            frame=frame,
            totalframe=max(1, duration),
            framerate=fps,
            layer=layer,
            font=dict(font) if font else {},
        )
        return self._runtime.expand_text(text, state)

    def _bake_pending(
        self,
        state: ObjectState,
        pending: list[Effect],
        ahead: int,
        frame: int,
        fps: float,
        duration: int,
    ) -> int:
        """欄に書いた Lua の前の GPU の効果を、いまの絵へ掛ける 返すのは頭から掛けた数

        並びどおりに掛ける 最初のスクリプトより前の物（``ahead``）、前の Lua が ``obj.effect``
        で積んだ要求、その後ろの物の順 要求を残したまま後ろの物を掛けると、要求は描くときに
        掛かり順が入れ替わる
        保存した描画（``obj.draw``）があれば掛けない 保存した描画は今の絵と別の絵なので、
        掛けた印だけが付いて効果が消える
        オフスクリーン描画から後ろは掛けない ここは画面を知らない作業場で、オフスクリーン
        描画の後ろの効果は画面の座標で掛ける約束を守れない 後へ回して画面の上で掛ける
        掛けられなかった物は前と同じく後へ回す
        """
        if self._apply_effects is None or state.draws:
            return 0
        cut = next(
            (index for index, effect in enumerate(pending) if effect.kind == OFFSCREEN_KIND),
            len(pending),
        )
        done = 0
        head = min(ahead, cut)
        if head and state.effects:
            if not self._bake_effects(state, pending[:head], frame, fps, duration):
                return 0
            done = head
        if not self._settle_requests(state):
            return done
        if cut > done and self._bake_effects(state, pending[done:cut], frame, fps, duration):
            done = cut
        return done

    def _bake_effects(
        self, state: ObjectState, effects: list[Effect], frame: int, fps: float, duration: int
    ) -> bool:
        """GPU の効果をいまの絵へ掛ける 掛けられなければ偽"""
        assert self._apply_effects is not None
        baked = self._apply_effects(state.writable_image(), tuple(effects), frame, fps, duration)
        if baked is None:
            return False
        state.image = baked
        state.image_shared = False
        return True

    def _settle_requests(self, state: ObjectState) -> bool:
        """``obj.effect`` で積んだ要求をいまの絵へ掛ける 後ろの効果を先に掛けてよくなれば真

        保存した描画（``obj.draw``）があれば掛けない 要求は描画ごとにも写してあるので、
        今の絵だけに掛けると描画の側と食い違う
        """
        if self._apply_effects is None or state.draws:
            return False
        image = state.image
        while state.effects:
            count = first_segment(state.effects)
            settled = bake_segment(image, tuple(state.effects[:count]), self._apply_requested)
            if settled is None:
                break
            image = settled
            del state.effects[:count]
        if image is not state.image:
            state.image = image
            state.image_shared = False
        return not state.effects

    def _apply_requested(
        self, image: np.ndarray, requests: tuple[EffectRequest, ...]
    ) -> np.ndarray | None:
        """``obj.effect`` で積んだ効果を、いまの絵へ掛ける"""
        if self._apply_effects is None:  # pragma: no cover - 渡されたときだけランタイムへ渡す
            return image
        frame, fps, duration = self._timing
        # 描くときと同じ写し方をする（:func:`requested_effects`） 別に写すと、焼き込んだときだけ
        # 項目名や Y の向きが違って掛かる
        effects = tuple(effect for request in requests for effect in _to_effects(request))
        return self._apply_effects(image, effects, frame, fps, duration)

    def _render_source(
        self, kind: str, params: dict[str, object], width: int, height: int
    ) -> np.ndarray:
        """``obj.load`` から呼ばれる テキストや図形を絵にする"""
        source = GeneratedSource(kind=kind, params=_as_params(kind, params))
        drawn = render_source(source, max(1, width), max(1, height))
        if drawn is None:  # pragma: no cover - 種類は呼び出し側が決めている
            return np.zeros((max(1, height), max(1, width), 4), dtype=np.uint8)
        return drawn


def text_font(params: Mapping[str, ParamValue], frame: int) -> dict[str, Any]:
    """テキストオブジェクトの書体の設定を ``obj`` の書体の形にする

    並びは AviUtl2 の ``obj.setfont`` と同じ（lua.txt）
    ``名前, 大きさ, 装飾, 文字色, 影・縁色, 太字, 斜体, 字間, 行間``
    ``obj.getfont`` はこれをそのまま返す

    名前は ``font`` があればその名前、無ければ空 ここで既定の書体名
    （``Yu Gothic UI``）を作らない AviUtl2 の ``obj.getfont`` も、書体を
    選んでいなければ空を返す（lua.txt「フォント名の初期値は空」）

    ただし ``font`` を持たない読み込み経路（AviUtl1 の ``フォント`` が空の
    エイリアス）と、本当に ``Yu Gothic UI`` を選んだ場合は、ここでは区別できない
    合成フォントの ``decorate`` ``decorate_layout`` は書体名を渡しても渡さなくても
    同じ結果を返すことを実物で確かめてあるので、いまはこの粗さで困らない
    """

    def number(name: str, default: float = 0.0) -> float:
        raw = params.get(name, default)
        value = raw.at(frame) if isinstance(raw, AnimatedValue) else raw
        return float(value) if isinstance(value, int | float) else default

    color = params.get("color")
    name = params.get("font")
    # 太字と斜体は描く字に合わせる スタイルを選んでいると欄の値は灰色で効かず、そのまま
    # 渡すと展開した結果だけが古い値で変わる（:func:`drawn_bold_italic`）
    bold, italic = drawn_bold_italic(params, bool(number("bold")), bool(number("italic")))
    return {
        "name": str(name) if isinstance(name, str) else "",
        "size": number("size", 48.0),
        "bold": bold,
        "italic": italic,
        "color": color,
        "given": (
            str(name) if isinstance(name, str) else "",
            number("size", 48.0),
            # 装飾の番号は縁取りや影の組み合わせから作り直すことになる
            # 取り違えた番号を返すより、装飾なし（0）で通す
            0,
            _number_color(color),
            0x000000,
            bold,
            italic,
            number("letter_spacing"),
            number("line_spacing"),
        ),
    }


def _number_color(value: object) -> int:
    """色を ``obj.setfont`` が使う 0xRRGGBB の数にする 読めなければ白"""
    if isinstance(value, tuple) and len(value) >= 3:
        red, green, blue = (max(0, min(255, round(float(part) * 255))) for part in value[:3])
        return (red << 16) | (green << 8) | blue
    if isinstance(value, int):
        return int(value)
    return 0xFFFFFF


def _placed_at(clip: Clip, frame: int) -> tuple[float, float]:
    """クリップの配置の欄の位置 ``obj.x`` ``obj.y`` の値（AviUtl に合わせて Y は下が正）

    見るのは固定の欄（標準描画に当たる物）だけ 後から足した変形は、AviUtl でも
    ``座標`` などのフィルタで、表示基準座標には入らない
    """
    placing = next(
        (e for e in clip.effects if e.fixed and e.enabled and e.kind == TRANSFORM_EFFECT_KIND),
        None,
    )
    if placing is None:
        return 0.0, 0.0

    def number(name: str) -> float:
        raw = placing.params.get(name, 0.0)
        value = raw.at(frame) if isinstance(raw, AnimatedValue) else raw
        return float(value) if isinstance(value, int | float) else 0.0

    return number("pos_x"), -number("pos_y")


def _apply_params(state: ObjectState, effect: Effect, frame: int) -> None:
    """設定欄の値を ``obj`` から見える形へ移す

    ``track0``…``track3`` と ``check0`` は AviUtl の決まった名前へ、それ以外は
    名前付きの値として置く スクリプトはどちらの書き方もする
    """
    definition = registry.get(effect.kind)
    specs = definition.parameters if definition is not None else ()

    # 設定欄は効果ごとの物 トラックバーと同じくチェックも戻す 戻さないと、チェックを持たない
    # 後のスクリプトが、前のスクリプトで入れたチェックを自分の物として読む
    state.track = [0.0, 0.0, 0.0, 0.0]
    state.check0 = False
    state.values.clear()
    for spec in specs:
        raw = effect.params.get(spec.name, spec.default_value())
        value = raw.at(frame) if isinstance(raw, AnimatedValue) else raw
        state.values[spec.name] = lua_value(spec, value)

        if spec.name.startswith("track") and spec.name[5:].isdigit():
            slot = int(spec.name[5:])
            if slot < len(state.track):
                state.track[slot] = float(value)  # type: ignore[arg-type]
        elif spec.name == "check0":
            state.check0 = bool(value)


def _as_params(kind: str, values: dict[str, object]) -> dict[str, ParamValue]:
    """``obj.load`` の引数を、生成オブジェクトのパラメータへ

    数値は :class:`AnimatedValue` に包む 生成側はキーフレームを想定した形で
    値を読むため
    """
    del kind
    params: dict[str, ParamValue] = {}
    for name, value in values.items():
        if isinstance(value, str):
            params[name] = value
        elif isinstance(value, tuple):
            params[name] = tuple(float(part) for part in value)
        elif isinstance(value, bool):
            params[name] = int(value)
        elif isinstance(value, int | float):
            params[name] = AnimatedValue(float(value))
    return params


def requested_effects(call: DrawCall) -> tuple[Effect, ...]:
    """``obj.effect`` で頼まれたフィルタを、こちらのエフェクトへ"""
    return tuple(effect for request in call.effects for effect in _to_effects(request))


def _to_effects(request: EffectRequest) -> tuple[Effect, ...]:
    """項目名と値はエイリアスの読み込みと同じ対応表で写す

    以前はここに別の小さな表を持っていて、``輝度`` と ``明るさ`` が同じ項目へ入り、
    Y の向きも直していなかった 1 つの頼みが 2 つになることがある（クリッピング の
    中心の位置を変更 は切った後の平行移動が続く）
    """
    effects = script_filter_effects(request.original, request.params)
    if not effects:  # pragma: no cover - 対応表にある名前しか頼まれない
        return (Effect(kind=request.kind, params={}),)
    return effects
