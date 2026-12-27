"""AviUtl スクリプトを描画の流れに組み込む

スクリプトは 1 枚の画像と描画パラメータを書き換える その結果は「何回・どこへ・
どう変形して描くか」の一覧（:class:`~sashimono.compat.aviutl.objapi.DrawCall`）に
なるので、レンダラはそれを順に合成すればよい

**Lua は Qt を知らない** テキストや図形を作る ``obj.load`` は
:func:`~sashimono.engine.sources.render_source` に委ねる 互換層をエンジンから
切り離しておくと、互換層だけをテストできる
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping
from dataclasses import fields
from functools import partial
from typing import Any

import numpy as np

from sashimono.compat.aviutl import PREFIX
from sashimono.compat.aviutl.catalog import (
    SCRIPT_SUFFIXES,
    ScriptCatalog,
    field_lua_allowed,
    script_catalog,
    user_shader_setting,
)
from sashimono.compat.aviutl.control import lua_value
from sashimono.compat.aviutl.mapping import script_filter_effects
from sashimono.compat.aviutl.objapi import (
    DrawCall,
    EffectRequest,
    ObjectState,
    bake_segment,
    clip_state,
    first_segment,
    release_pixels,
    sharing_pixels,
)
from sashimono.compat.aviutl.report import (
    FIELD_LUA_HELD,
    FIELD_LUA_KEPT_STATE,
    FIELD_LUA_SPOILED,
    FIELD_LUA_UNCOPIED,
    CompatibilityReport,
    field_lua_item_record,
    field_lua_origin,
    global_report,
)
from sashimono.compat.aviutl.runtime import (
    FOREIGN,
    Dropped,
    LuaScriptRuntime,
    acquire_runtime,
    blank_image,
    release_runtime,
    remap_dropped,
)
from sashimono.compat.aviutl.snapshot import (
    ScriptSnapshot,
    ShaderCondition,
    field_lua_kind,
    note_missing,
    note_run,
    note_seen,
    run_epoch,
)
from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND
from sashimono.core.model import AnimatedValue, Clip, Effect, GeneratedSource, ParamValue
from sashimono.effects.definition import registry
from sashimono.effects.retouch import OFFSCREEN_KIND
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE
from sashimono.effects.spec import ParameterSpec, TrackSpec
from sashimono.engine.sources import drawn_bold_italic, render_source

__all__ = [
    "ScriptStage",
    "has_lua_script",
    "is_scene_change",
    "is_scripted_kind",
    "requested_effects",
    "scene_change_progress",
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


def _snapshot(
    state: ObjectState, copy_options: Callable[[dict[str, Any]], dict[str, Any] | None]
) -> dict[str, Any] | None:
    """走らせる前の ``obj`` の写し 入れ物（並び・辞書・絵）は複製して、後の書き換えから守る

    退避バッファ（``buffers``）は中の絵も複製し、走らせる方が写しを使う 辞書だけ写すと、
    バッファへの描画は同じ配列を書き換えるので、止まった Lua が描きかけた画素を後ろの Lua が
    読み戻し、同じ配列を指す描画の記録の絵も変わる
    ``obj.setoption`` で置いた値（``options``）は、Lua の表なら中身ごと写す（``copy_options``）
    辞書だけ写すと、止まった Lua が ``obj.getoption("saved").x = 2`` と表の中を書き換えた分が
    後ろの欄に残る 写せなければ ``None``
    """
    copied: dict[str, Any] = {}
    for item in fields(state):
        value = getattr(state, item.name)
        if item.name == "buffers":
            # 走らせる方へ写しを渡し、控えには元の絵を残す 描画の記録（``DrawCall.image``）は
            # 元の絵を指すことがある（読み戻した仮想バッファを描いた物） 控えの方を写すと、
            # 止まった Lua が仮想バッファへ描いた画素が、同じ絵を指す前の欄の描画にまで残る
            # 成功したときも、描き終えた描画の絵は後の書き換えで変わらない方が正しい
            state.buffers = {name: image.copy() for name, image in value.items()}
        elif item.name == "options":
            value = copy_options(value)
            if value is None:
                return None
        elif isinstance(value, np.ndarray | list | dict):
            value = value.copy()
        copied[item.name] = value
    return copied


def _restore(state: ObjectState, copied: dict[str, Any]) -> None:
    for name, value in copied.items():
        setattr(state, name, value)


def _copied(table: Any, seens: list[Any]) -> Any:
    """``table`` の控えの写し（:meth:`LuaScriptRuntime.copy_tables` の覚えで引く）

    無ければ元のまま
    """
    for seen in seens:
        try:
            found = seen[table]
        except Exception:
            # 覚えと違うランタイムの表 lupa はランタイムをまたぐ表を断る
            continue
        if found is not None:
            return found
    return table


def _held_images(state: ObjectState) -> list[np.ndarray]:
    """``state`` が持つ絵（記録の絵・いまの絵・バッファ）"""
    return [call.image for call in state.draws] + [state.image, *state.buffers.values()]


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


def scene_change_progress(local_frame: int, duration: int) -> float:
    """``obj.getvalue("scenechange")`` が返す進み具合

    AviUtl2 は区間の頭のコマで 0、最後のコマで 1 を返す（#593 で本体のドアとページめくりを
    40 コマで書き出し、``コマ / 長さ`` と ``コマ / (長さ - 1)`` で描いた絵と比べた 後者は差が
    平均 0.34 前者は 2.84） ``コマ / 長さ`` だと最後のコマでも 1 に届かず、半分で切り替える
    台本（発光・レンズブラー）が AviUtl2 より 1 コマ遅れて後の場面へ移る
    """
    if duration <= 1:
        return 1.0
    return min(max(local_frame / (duration - 1), 0.0), 1.0)


class ScriptStage:
    """クリップに積まれた AviUtl スクリプトを走らせる係

    Lua ランタイムは 1 つを使い回す フレームごとに作り直すと、標準ライブラリの
    用意だけで描画の余裕を食う
    """

    def __init__(
        self,
        catalog: ScriptCatalog | ScriptSnapshot,
        *,
        screen: tuple[int, int],
        apply_effects: ApplyEffects | None = None,
        run_shader: Callable[..., np.ndarray] | None = None,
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
            run_shader=run_shader,
        )
        #: 作品の欄に書いた Lua（スクリプト制御 #594）を走らせる別のランタイム 使うときに作る
        #: 配布スクリプトと同じランタイムで走らせると、欄の Lua が標準の表や大域変数へ置いた
        #: 関数を後の配布スクリプトが呼び、DLL を読まない決まりを回って届く 分けても欄の Lua
        #: どうしは同じランタイムなので、AviUtl2 と同じく大域変数を次のコマへ持ち越せる
        self._field_runtime: LuaScriptRuntime | None = None
        #: 前の 1 回（:meth:`_run`）の結果が欄の Lua の影響を受けたか（:attr:`ran_from_field_lua`）
        self._ran_from_field_lua = False
        #: 描いている作品の欄の Lua を止めているか（:meth:`set_field_lua_held`）
        self._held = False
        self._closed = False
        # 共通処理のファイル（.mod2）はスクリプトと同じ場所に置かれている
        self._runtime.set_roots(catalog.roots)
        #: 書き出しの写し あれば台本・モジュール・設定をここから取り、共有の一覧を見ない
        self._snapshot = catalog if isinstance(catalog, ScriptSnapshot) else None
        self._runtime.use_snapshot(self._snapshot)

    def _user_shaders(self) -> bool:
        """利用者の台本のシェーダを走らせるか 写しがあれば写しを取った時の設定"""
        if self._snapshot is not None:
            return self._snapshot.user_shaders
        return user_shader_setting()

    def set_field_lua_held(self, held: bool) -> None:
        """描いている作品の欄の Lua を止めているか

        値は :attr:`~sashimono.core.model.Project.field_lua_held`

        描く係が描く度に、自分の描いている作品の値を入れる プロセスの値を読むと、先読みの
        働き手がまだ描いている古い作品のコマに、新しい作品の値が効く
        """
        self._held = held

    def _field_lua_held(self) -> bool:
        """作品の欄の Lua を止めるか 許す設定は作品の値より上で効く 写しがあれば写しを
        取った時の設定"""
        if not self._held:
            return False
        if self._snapshot is not None:
            return not self._snapshot.field_lua_allowed
        return not field_lua_allowed()

    def set_screen(self, width: int, height: int) -> None:
        self._screen = (width, height)

    def close(self) -> None:
        """ランタイムを返す 描画係を閉じるときに呼ぶ この後は走らせない"""
        if self._closed:
            return
        self._closed = True
        # 使い回すランタイムに写しを残さない 次の描画係が前の書き出しの写しで描く
        self._runtime.use_snapshot(None)
        release_runtime(self._runtime)
        # DLL を読まないので手放してよい 描画係の手を握ったまま残さない
        self._field_runtime = None

    def _note_kept_state(self, options: dict[str, Any]) -> None:
        """止まった欄を戻した後の options に、戻せない物（関数・コルーチン）があれば記録する

        外さずに記録にとどめる 外すと成功した前の欄が渡した関数を後ろの欄が呼べず、何も
        戻さない AviUtl2 よりも絵が大きく変わる 記録なら、戻らなかったことが利用者に分かる
        """
        values = list(options.values())
        if any(runtime.holds_state(values) for runtime in (self._field_lua(), self._runtime)):
            # 止まった所は欄の Lua が決める（読んだ画素で止められる） 記録の有無で画素を
            # 運べるので、欄の Lua の出どころにして、絵を送らない人の所では AI へ渡さない
            with field_lua_origin():
                global_report.note_missing(FIELD_LUA_KEPT_STATE)

    def _copy_options(
        self, options: dict[str, Any], seens: list[Any] | None = None
    ) -> dict[str, Any] | None:
        """Lua の表の値を、持ち主のランタイム（欄の Lua か配布スクリプト）で中身ごと写す

        ランタイムごとに options 全体を 1 度で写す 値ごとに写すと、2 つの名前で置いた同じ表が
        戻した後に別の表になる どこかで写せなければ ``None``（欠けた写しは使わない）
        ``seens`` には、元の表から写しを引ける覚えをランタイムごとに足す
        （:meth:`LuaScriptRuntime.copy_tables`）
        """
        keys = list(options)
        values = [options[key] for key in keys]
        for runtime in (self._field_lua(), self._runtime):
            # 前のランタイムが写した物は渡さない 写しはもう前のランタイムの表
            left = [index for index, value in enumerate(values) if value is options[keys[index]]]
            copied = runtime.copy_tables([values[index] for index in left], seens)
            if copied is None:
                return None
            for index, value in zip(left, copied, strict=True):
                values[index] = value
        return dict(zip(keys, values, strict=True))

    def _settle_snapshot(self, state: ObjectState, seens: list[Any]) -> bool:
        """止まった欄を戻した options（控えの写し）の中身を、走らせる前の元の表へ書き戻し、
        options を元の表へ戻す 書き戻せなければ偽（options は控えの写しのまま）

        控えの写しを次の台本へ渡すと、元の表を捕まえた関数（上値）が元の表を見続け、受け取った
        表と別の状態を見る（PR #649 の 27 回目のレビュー 写し戻しの道（25 回目）と同じ
        :meth:`LuaScriptRuntime.settle_tables` を通す） 止まった欄は元の表を書き換えている事が
        ある（欄の Lua の表はそのまま渡る）ので、書き戻すのは控えの中身
        覚え（``seens``）は :meth:`_copy_options` がランタイムの順に 1 つずつ足した物
        """
        runtimes = (self._field_lua(), self._runtime)
        if len(seens) != len(runtimes):
            return False
        # 両方のランタイムの段取りを先に作り終えてから両方を確定する 片方を確定した後に
        # もう片方の準備や確定で落ちると、先の方だけが書き換わって残る（PR #649 の 29 回目の
        # レビュー） 後の方で落ちたら、先に確定した方も控えの中身へ戻す
        try:
            plans = [
                runtime.plan_settle(list(seen.items()))
                for runtime, seen in zip(runtimes, seens, strict=True)
            ]
            homes = [home for home, _ in plans]
            settled = {key: _copied(value, homes) for key, value in state.options.items()}
        except Exception:
            # 元の表はまだ触っていない 写しのまま続ける
            return False
        committed: list[tuple[LuaScriptRuntime, list[Any]]] = []
        try:
            for runtime, (_, steps) in zip(runtimes, plans, strict=True):
                runtime.commit_settle(steps)
                committed.append((runtime, steps))
        except Exception:
            # 落ちた方は commit_settle が戻している 先に確定した方も戻す
            for runtime, steps in reversed(committed):
                runtime.undo_settle(steps)
            return False
        # 確定した後は Python の辞書を置き換えるだけ（落ちない） options は両方とも元の表を指す
        state.options.clear()
        state.options.update(settled)
        return True

    def _hand_options(
        self, state: ObjectState, runtime: LuaScriptRuntime, dropped: list[Dropped]
    ) -> dict[str, Any] | None:
        """``runtime`` を走らせる前に、別のランタイムが options へ置いた物をその側へ写す

        表はこのランタイムの表へ写して置き直す（:meth:`LuaScriptRuntime.adopt_values`） 渡せない
        物（別のランタイムの関数など）は走る間だけ外し、外した物を返す 走り終えたら
        :meth:`_put_back` で、その名前を走った方が使わなかったときだけ戻す 写せなければ ``None``
        表の中で落とした物は ``dropped`` に覚え、その表が元のランタイムへ戻るときに足し直す
        """
        options = state.options
        keys = list(options)
        if runtime is self._field_runtime:
            other = self._runtime
        elif self._field_runtime is None:
            # 欄の Lua をまだ走らせていない 欄の Lua の物は options に無いので写す物も無い
            # ここで欄の Lua のランタイムを作ると、欄の Lua を持たない作品まで、作れない環境で
            # 配布スクリプトが走らなくなる
            return {}
        else:
            other = self._field_runtime
        adopted = runtime.adopt_values([options[key] for key in keys], other, dropped)
        if adopted is None:
            return None
        hidden: dict[str, Any] = {}
        for key, value in zip(keys, adopted, strict=True):
            if value is FOREIGN:
                hidden[key] = options.pop(key)
            elif value is not options[key]:
                options[key] = value
        return hidden

    @staticmethod
    def _put_back(state: ObjectState, hidden: dict[str, Any]) -> None:
        """外した物を戻す 走った方が同じ名前へ置き直した物は、そちらを残す"""
        for key, value in hidden.items():
            state.options.setdefault(key, value)

    @property
    def ran_from_field_lua(self) -> bool:
        """前に走らせた 1 回の結果（走らなかった効果を含む）が作品の欄の Lua の影響を受けたか

        呼ぶ側が走らなかった物を記録に書くときに、欄の Lua の出どころにするかを決める
        ランタイムの中の出どころは走り終えると外れるので、ここで覚えて渡す
        """
        return self._ran_from_field_lua

    def _field_lua(self) -> LuaScriptRuntime:
        """作品の欄に書いた Lua を走らせるランタイム DLL のモジュールを読まない"""
        if self._field_runtime is None:
            runtime = LuaScriptRuntime(
                render_source=self._render_source,
                apply_effects=self._apply_requested if self._apply_effects is not None else None,
                # 欄の Lua は画面の画素を読める 実行の中で書いた記録には印が付き、絵を送らない
                # 人の所では AI へ渡さない（:func:`~sashimono.compat.aviutl.report.field_lua_origin`
                # ``isolate_runs`` のランタイムの実行が出どころを決める）
                report=global_report,
                allow_dll=False,
                isolate_runs=True,
            )
            runtime.set_roots(self._catalog.roots)
            # 書き出しなら、欄の Lua が読むモジュールも書き出しの始めに固めた写しから取る
            # 付けないと、書き出しの途中で書き換えたモジュールを読む（PR #649 の Codex P2）
            runtime.use_snapshot(self._snapshot)
            self._field_runtime = runtime
        return self._field_runtime

    def _field_lua_spoiled(self) -> bool:
        """欄の Lua のランタイムが、走り終えた後の片付けに失敗したままか

        （:attr:`LuaScriptRuntime.spoiled`）
        """
        return self._field_runtime is not None and self._field_runtime.spoiled

    def end_frame(self) -> None:
        """1 コマを描き終えた 片付けに失敗した欄の Lua のランタイムが残っていれば捨てる

        ふつうはクリップを描き終えた所（:meth:`_run`）で捨ててある ここは描く途中で投げた時の
        取り残しを拾う
        """
        self._discard_spoiled()

    def _discard_spoiled(self) -> None:
        """片付けに失敗した欄の Lua のランタイムを捨てる 次に走らせる時に新しい物を作る

        1 つのクリップの実行（:meth:`_run`）の中では替えない（PR #649 の 37 回目） options と
        控えの写しと落とした物の記録は古いランタイムの表を指しており、途中で替えると、その
        すべてを新しい方へ付け替える道が要り、付け替え損ねた所から後ろの台本が止まった その
        クリップの残りの欄の Lua は走らせず、配布スクリプトは古い方の表をそのまま受け取って走る
        クリップを描き終えた境で捨てる（38 回目） コマの終わりまで待つと、同じコマで後に描く
        別のクリップの欄の Lua まで走らない 次のクリップは新しい ``obj`` で始まるので、古い表を
        指す物は残らない 古い方の表は移さないので、移せなかった事を 1 度だけ記録に残す
        """
        if not self._field_lua_spoiled():
            return
        self._field_runtime = None
        with field_lua_origin():
            global_report.note_missing(FIELD_LUA_KEPT_STATE)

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
        draws, _, _ = self._run(
            clip,
            effects,
            image,
            frame=frame,
            fps=fps,
            layer=layer,
            framebuffer=framebuffer,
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
    ) -> tuple[tuple[DrawCall, ...], tuple[tuple[Effect, ...], ...]]:
        """GPU の効果も並びのまま渡して走らせ、描画の一覧と、描画ごとに掛ける効果の並びを返す

        欄に書いた Lua（``lua_script``）の前に積んだ GPU の効果は、走らせる前の絵へ掛ける
        後へ回すと、Lua が読み込んだ図形まで前の効果（反転など）が掛かる（#594）
        配布スクリプトの前の効果は、前からと同じく後へ回す
        描画ごとの並びは、後へ回した GPU の効果と、その描画の ``obj.effect`` の要求を、
        効果の欄の並びどおりに混ぜた物（配置の固定の欄は含まない）
        """
        draws, _, orders = self._run(
            clip,
            effects,
            image,
            frame=frame,
            fps=fps,
            layer=layer,
            framebuffer=framebuffer,
        )
        return draws, orders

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
        draws, failed, _ = self._run(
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
    ) -> tuple[tuple[DrawCall, ...], tuple[Effect, ...], tuple[tuple[Effect, ...], ...]]:
        """1 つのクリップのスクリプトを走らせる（:meth:`_run_clip`）

        走り終えた境で、片付けに失敗した欄の Lua のランタイムを捨てる（:meth:`_discard_spoiled`）
        """
        try:
            return self._run_clip(
                clip,
                effects,
                image,
                frame=frame,
                fps=fps,
                layer=layer,
                framebuffer=framebuffer,
                scenechange=scenechange,
            )
        finally:
            self._discard_spoiled()

    def _run_clip(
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
    ) -> tuple[tuple[DrawCall, ...], tuple[Effect, ...], tuple[tuple[Effect, ...], ...]]:
        """スクリプトを順に走らせ、描画の一覧と、走らなかった効果と、描画ごとの効果の並びを返す

        描画ごとの並びは :meth:`run_ordered` を見る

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
        #: 後へ回した GPU の効果と、その前に走ったスクリプトの数
        pending: list[tuple[Effect, int]] = []
        #: 今の絵へ掛けた GPU の効果のうち、掛ける前に保存してあった描画にも掛ける物
        #: （掛けた時の描画の数, 効果, その前に走ったスクリプトの数）
        #: 描画の数より前の描画だけに掛ける
        held: list[tuple[int, Effect, int]] = []
        #: obj.effect の要求と、積んだスクリプトの番号（1 から） 要求は描画や退避
        #: バッファへ同じ物が写されて渡るので、物で引ける
        slots: _Slots = []
        ran = 0
        #: 欄の Lua が走った後か 後ろの配布スクリプトの記録は欄の Lua の出どころにする
        #: 欄の Lua は画面の画素を読めるので、置いた値（``obj.setoption``）・書き換えた絵や
        #: バッファ・位置などの数のどれにも画素から作った物を入れて後ろへ渡せる
        handed = False
        #: ランタイムをまたいで写すときに表の中で落とした物（:meth:`_hand_options`）
        dropped: list[Dropped] = []
        # 一覧はこのコマの頭で 1 つ取る 途中で読み直されても、前と後の台本を 1 つのコマに混ぜない
        # 記録の世代は一覧より先に取る 間に読み直されたら、古い一覧に古い世代が付いて記録されない
        # （読み直した後に終わった古いプレビューが、捨てた記録を作り直さない）
        epoch = run_epoch()
        entries = self._catalog.entries()
        # 持てる絵の量は、このクリップのこのフレームの欄の Lua 全部で 1 つ 欄の Lua の描画は
        # 記録に残って次の欄へ渡るので、欄ごとに数え直すと欄の数だけ上限を越えて溜まる
        with sharing_pixels():
            for effect in effects:
                if not is_scripted_kind(effect.kind):
                    pending.append((effect, ran))
                    continue
                ran += 1
                if effect.kind == SCRIPT_CONTROL_KIND and self._field_lua_held():
                    # AI が開いた作品の欄の Lua は、人が走らせると決めるまで走らせない 止めた事は
                    # 記録に出す（印は付けない 画素から作った物ではなく、AI にも止めた訳が要る）
                    global_report.note_missing(FIELD_LUA_HELD)
                    failed.append(effect)
                    continue
                if effect.kind == SCRIPT_CONTROL_KIND:
                    if pending:
                        self._bake_pending(
                            state, pending, slots, frame, fps, max(1, clip.duration), held
                        )
                    # 欄に書いた Lua 置き場のスクリプトと同じく 1 つの obj を渡していく
                    # 走らせる前の obj を写しておく 途中で止まった（誤り・命令数の上限）ときに、
                    # 動かしかけた位置や積みかけた描画を後ろへ渡さず、前の状態のまま続ける
                    #: 控えの写しを元の表から引く覚え 止まって控えへ戻したときに使う
                    if self._field_lua_spoiled():
                        # 前の欄の片付けに失敗した 大域が一部だけ戻ったランタイムで走らせると、
                        # 前の欄の値や読んだ画素が見える このコマでは走らせない（:meth:`end_frame`）
                        with field_lua_origin():
                            global_report.note_missing(FIELD_LUA_SPOILED)
                        failed.append(effect)
                        continue
                    raw_source = effect.params.get(SCRIPT_SOURCE, "")
                    written = raw_source if isinstance(raw_source, str) else ""
                    field_kind = field_lua_kind(written)
                    if self._snapshot is not None and self._snapshot.note_drawn(field_kind):
                        # 書き出しで、プレビューの後に読むモジュールが替わった欄の Lua は走らせずに
                        # 断る（配布スクリプトと同じ 下の note_drawn）
                        failed.append(effect)
                        continue
                    seens: list[Any] = []
                    before = _snapshot(state, partial(self._copy_options, seens=seens))
                    if before is None:
                        # 控えが無いまま走らせると、止まったときに書きかけを戻せない 走らせずに
                        # 止まった欄と同じく扱う
                        # 写せるかは前の欄が置いた値の大きさで決まる（画素で決められる）
                        with field_lua_origin():
                            global_report.note_missing(FIELD_LUA_UNCOPIED)
                        failed.append(effect)
                        continue
                    #: 引き取る前の落とした物の記録 止まったら控えと一緒に戻す
                    kept = list(dropped)
                    hidden = self._hand_options(state, self._field_lua(), dropped)
                    if hidden is None:
                        with field_lua_origin():
                            global_report.note_missing(FIELD_LUA_UNCOPIED)
                        failed.append(effect)
                        continue
                    _apply_params(state, effect, frame)
                    state.settle_limit = _settle_limit(state, pending, slots)
                    # 本文ごとの名前で走らせ、読んだモジュールをプレビューの記録と書き出しの写しへ
                    # 入れる（テキストに埋め込んだ Lua と同じ）
                    field_runtime = self._field_lua()
                    # 写しは走らせる度に付け直す 欄の Lua のランタイムは走り終えると大域と一緒に
                    # 写しも外す（:meth:`LuaScriptRuntime.reset`） 作る時だけ付けると、同じ
                    # 書き出しの次のコマから今のファイルのモジュールを読み、途中の書き換えが
                    # 絵に混ざる（#666 の CodeRabbit）
                    field_runtime.use_snapshot(self._snapshot)
                    result = field_runtime.run(
                        written,
                        state,
                        script=_SCRIPT_CONTROL_LABEL,
                        kind=field_kind,
                        epoch=epoch,
                    )
                    if self._snapshot is None:
                        note_seen(field_kind, epoch)
                    self._put_back(state, hidden)
                    if result.failed:
                        dropped_images = [call.image for call in state.draws]
                        dropped_draws = len(state.draws) - len(before["draws"])
                        _restore(state, before)
                        # 走らせる前に引き取った記録も戻す 写し戻したときに使い切った記録が
                        # 無いと、戻した表を次の欄が引き取っても関数やメタテーブルを足せない
                        dropped[:] = kept
                        settled = self._settle_snapshot(state, seens)
                        if not settled:
                            # 元の表へ書き戻せなかった options は控えの写しのまま 落とした物の
                            # 記録が指す表も写しへ付け替える 元の表のままだと、写し戻すときに
                            # 対応する表が見つからず、配布スクリプトが置いた関数を足し直せない
                            remap_dropped(dropped, partial(_copied, seens=seens))
                        # 戻して手放した描画の絵は持つ量から外す 戻した後も持つ絵は外さない
                        release_pixels(dropped_images, _held_images(state), dropped_draws)
                        failed.append(effect)
                        if settled:
                            self._note_kept_state(state.options)
                        else:
                            # 書き戻せなかった（準備で落ちた時も） 後ろの台本が見る表は控えの
                            # 写しで、配布スクリプトが自分で持つ元の表（上値など）とは別の表に
                            # なる 中身が同じでも後の書き換えが分かれるので、関数が無くても
                            # 戻らない事を残す（PR #649 の 38 回目）
                            with field_lua_origin():
                                global_report.note_missing(FIELD_LUA_KEPT_STATE)
                    # 止まった欄も、戻せない関数の中の状態へ書けるので同じに見る
                    handed = True
                    state.settle_limit = None
                    _note_requests(state, slots, ran)
                    continue
                if self._snapshot is not None and self._snapshot.note_drawn(effect.kind):
                    # 書き出しで、プレビューと違う台本を描こうとしたら断る どのコマで何を描くかは
                    # ここだけが知る（切り替えの前の場面・残像・シーンの時刻） 一覧から消えた
                    # 台本も失敗として描く前に見る 断る台本は走らせない 走らせると、書き出す
                    # 範囲の外から間接に描く道（切り替えの前の場面・残像）で、確かめていない
                    # 設定の DLL を初期化する（書き出しは後で断っても、初期化の副作用は戻らない
                    # PR #646 の CodeRabbit の講評）
                    failed.append(effect)
                    continue
                entry = entries.get(effect.kind)
                if entry is None:
                    # 手元に無いスクリプトは走らせていない シーンチェンジでは、失敗と同じく
                    # 切り替え方どおりに描き直してもらう プレビューでは、代わりの描き方を
                    # 確かめた事として覚える（覚えないと、消えた台本の前の記録と比べ続けて
                    # 書き出せない）
                    if self._snapshot is None:
                        note_missing(effect.kind, epoch)
                    failed.append(effect)
                    continue
                hidden = self._hand_options(state, self._runtime, dropped)
                if hidden is None:
                    # 欄の Lua が置いた表を写せなかった 欠けた値で走らせない
                    with field_lua_origin(handed):
                        global_report.note_missing(FIELD_LUA_UNCOPIED)
                    failed.append(effect)
                    continue
                # 欄は本文と同じ時に読んだ見出しから取る 登録簿の定義は読み直しの途中で
                # 本文より先や後に入れ替わりうる
                _apply_params(state, effect, frame, entry.header.parameters)
                state.settle_limit = _settle_limit(state, pending, slots)
                allowed = entry.trusted or self._user_shaders()
                # 欄の Lua の値を受け取った配布スクリプトの記録は欄の Lua の出どころにする
                # 値を診断へ出す（未対応の呼び出しの名前や回数に混ぜる）スクリプトがあると、
                # 絵を送らない人の所でも画素から作った物が普通の記録として AI へ渡る
                # 記録の文では見分けられない
                with field_lua_origin(handed):
                    result = self._runtime.run(
                        entry.source,
                        state,
                        header=entry.header,
                        script=entry.label,
                        # 本体の台本のフォルダは共通処理（.mod2 は DLL のことがある）を探す所に
                        # しない 本体の隣は利用者の置き場ではなく、そこまで信じる所を広げない
                        # 本体の台本は共通処理を使わない 探すのは利用者の置き場だけ
                        folder=None if entry.builtin else entry.folder,
                        # 本体の印を確かめた本体の台本だけをいつも走らせる 場所を見つけただけの
                        # フォルダの台本は、利用者の台本と同じく設定に従う
                        allow_shaders=allowed,
                        kind=effect.kind,
                        epoch=epoch,
                        builtin=entry.builtin,
                    )
                self._put_back(state, hidden)
                state.settle_limit = None
                outcome = result.shader_outcome
                # 描く条件はシェーダを呼んだ時だけ作る 呼ばない台本の毎コマに、効果の値の
                # 要約を作らない
                condition = _shader_condition(clip, effect, frame, scenechange) if outcome else None
                if self._snapshot is None:
                    # プレビューで走らせた本文と GPU の描き方を覚える 書き出しの始めに写しと比べる
                    note_run(
                        effect.kind,
                        entry,
                        epoch,
                        shader=outcome,
                        condition=condition,
                        allowed=allowed,
                    )
                elif condition is not None:
                    # 書き出しで、同じ条件のプレビューと違う描き方（GPU か代わりの描き方か）に
                    # なったら断る
                    self._snapshot.note_shader(effect.kind, condition, outcome)
                if result.failed or (scenechange is not None and result.shader_refused):
                    # シェーダを飛ばした（走らせない設定・定義が無い・移せない・通らない）
                    # シーンチェンジは描くはずの物を描いていない 描かなかった物として通すと、
                    # obj.pixelshader だけで描く台本が区間の頭から後の場面になる 失敗と同じく
                    # 切り替え方どおり（真ん中で入れ替える）に描き直してもらう
                    failed.append(effect)
                _note_requests(state, slots, ran)

        # 欄の Lua を走らせたか、配布スクリプトのランタイムが前のフレームの欄の Lua の出どころを
        # 持ち越していれば、どれが走らなかったかも画素で決められる
        self._ran_from_field_lua = handed or self._runtime.carries_field_lua
        # シーンチェンジは描かなかったら何も重ねない 自動で 1 回描くと、本体の
        # 図形で隠す(放射)(シーンチェンジ) の最後のコマ（図形を 1 つも描かない）に、読み込んだ
        # 白い図形が真ん中に出た AviUtl2 の書き出しには出ない（#593）
        draws = tuple(state.draws) if scenechange is not None else state.result()
        # 描画ごとに、その描画より前の並びにあって掛けていない効果だけを混ぜる 今の絵へ
        # 掛けた効果は、掛ける前に保存してあった描画にだけ掛ける 全部の描画へ掛けると、欄の
        # Lua が後で読み込んで描いた図形にも前の効果が掛かる（PR #649 の 39 回目のレビュー）
        orders = tuple(
            _ordered(
                [*((effect, slot) for count, effect, slot in held if index < count), *pending],
                call.effects,
                slots,
            )
            for index, call in enumerate(draws)
        )
        return draws, tuple(failed), orders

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
        pending: list[tuple[Effect, int]],
        slots: _Slots,
        frame: int,
        fps: float,
        duration: int,
        held: list[tuple[int, Effect, int]],
    ) -> None:
        """欄に書いた Lua の前の GPU の効果を、いまの絵へ掛ける 掛けた物は ``pending`` から除く

        前の Lua が ``obj.effect`` で積んだ要求と混ぜ、並びどおりに頭から掛ける 要求を残した
        まま後ろの効果を掛けると、要求は描くときに掛かり順が入れ替わる
        保存した描画（``obj.draw``）があるときも今の絵へ掛け、保存した描画にも掛けるよう
        ``held`` に残す 保存した描画は今の絵と別の絵なので、今の絵へ掛けて並びから除くだけでは
        保存した描画の効果が消える 後へ回して全部の描画へ掛けると、後ろの欄の Lua が読み込んで
        描いた図形にも、並びで前の効果が掛かる
        退避したバッファ（``obj.copybuffer("tmp", "obj")``）があるときは掛けない 前の効果の
        後で退避した絵は、効果を掛けずに退避してある（効果は描くときに掛ける約束） 今の絵に
        だけ掛けて並びから除くと、後でバッファを読み戻したときに効果が消える
        オフスクリーン描画に着いたら止める ここは画面を知らない作業場で、オフスクリーン
        描画とその後ろの物（効果も要求も）は画面の座標で掛ける約束を守れない 後へ回して
        画面の上で掛ける 掛けられなかった物も前と同じく後へ回す
        """
        if self._apply_effects is None or state.buffers:
            return
        drawn = len(state.draws)
        while pending or state.effects:
            effect_key = float(pending[0][1]) if pending else math.inf
            request_key = _request_key(state.effects[0], slots) if state.effects else math.inf
            if state.effects and (not pending or request_key < effect_key):
                count = first_segment(state.effects)
                # 要求の続きのうち、次の GPU の効果より前の物だけを 1 度に掛ける
                count = next(
                    (
                        index
                        for index, request in enumerate(state.effects[:count])
                        if _request_key(request, slots) > effect_key
                    ),
                    count,
                )
                image = bake_segment(
                    state.image, tuple(state.effects[:count]), self._apply_requested
                )
                if image is None:
                    return
                if image is not state.image:
                    state.image = image
                    state.image_shared = False
                del state.effects[:count]
                continue
            if _is_offscreen(pending[0][0]):
                return
            sides = _cut_sides(pending[0][0], frame)
            if sides is not None:
                # クリッピングは絵を小さくして掛ける（AviUtl2 と同じ） GPU で掛けると大きさは
                # そのままで切った所が透明になり、続く欄の Lua の 透明度反転 がそこを不透明に
                # する（AviUtl2 の f6ci02 は切った所も透明のまま） obj.w も切った後の大きさになる
                clip_state(state, sides)
                if drawn:
                    held.append((drawn, *pending[0]))
                del pending[0]
                continue
            # GPU の効果の続きのうち、次の要求とオフスクリーン描画とクリッピングより前の物を
            # 1 度に掛ける
            count = 0
            while (
                count < len(pending)
                and pending[count][1] < request_key
                and not _is_offscreen(pending[count][0])
                and _cut_sides(pending[count][0], frame) is None
            ):
                count += 1
            group = [effect for effect, _ in pending[:count]]
            if not self._bake_effects(state, group, frame, fps, duration):
                return
            if drawn:
                held.extend((drawn, effect, slot) for effect, slot in pending[:count])
            del pending[:count]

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


def _shader_condition(
    clip: Clip, effect: Effect, frame: int, scenechange: float | None
) -> ShaderCondition:
    """台本 ``effect`` の ``obj.pixelshader`` の描き方を比べる描く条件

    同じクリップの同じ効果を、同じ長さ・同じコマ・同じ値で描いた物どうしだけを比べる 長さは台本の
    ``obj.totalframe`` で、台本はそれでシェーダを呼び分けられる（入れないと、プレビューの後に
    クリップを詰めただけで違う描き方と見て断る PR #646 の CodeRabbit の指摘） 値は並びのまま
    文字にして要約する（プレビューと書き出しは同じ作品の写しなので、並びも同じ）
    """
    values = hashlib.sha256(repr(effect.params).encode("utf-8", "surrogatepass")).hexdigest()
    return (str(clip.id), str(effect.id), max(1, clip.duration), frame, scenechange, values)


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


def _apply_params(
    state: ObjectState,
    effect: Effect,
    frame: int,
    specs: tuple[ParameterSpec, ...] | None = None,
) -> None:
    """設定欄の値を ``obj`` から見える形へ移す

    ``track0``…``track3`` と ``check0`` は AviUtl の決まった名前へ、それ以外は
    名前付きの値として置く スクリプトはどちらの書き方もする
    ``specs`` は走らせる本文と同じ時に読んだ欄（:attr:`ScriptEntry.header`） 省くと登録簿から引く
    """
    if specs is None:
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


#: ``obj.effect`` の要求と、積んだスクリプトの番号 要求そのものを持って ``is`` で引く
#: ``id`` だけで引くと、捨てられた要求の番地を後の要求が得たときに古い番号を引き継ぎ、
#: 並びの前へ回る（Lua の obj.copybuffer や焼き込みで要求は途中で捨てられる）
#: 持つのは 1 回の実行の間だけなので、増えるのはその実行で積んだ要求の数まで
_Slots = list[tuple[EffectRequest, int]]


def _note_requests(state: ObjectState, slots: _Slots, slot: int) -> None:
    """いまの ``obj`` に残る ``obj.effect`` の要求のうち、まだ番号の無い物に ``slot`` を付ける"""
    held = [*state.effects]
    for call in state.draws:
        held.extend(call.effects)
    for carried in state.buffer_effects.values():
        held.extend(carried)
    for request in held:
        if _slot_of(request, slots) is None:
            slots.append((request, slot))


def _settle_limit(
    state: ObjectState, pending: list[tuple[Effect, int]], slots: _Slots
) -> int | None:
    """走らせる Lua が絵を読む前に掛けてよい要求の数 まだ掛けていないオフスクリーン描画が
    無ければ ``None``（全部）

    オフスクリーン描画より前に積んだ要求だけを掛けてよい その後ろの要求とこれから積む要求は、
    画面へ置いた後の絵に掛ける約束（:attr:`ObjectState.settle_limit`）
    """
    boundary = next((slot for effect, slot in pending if _is_offscreen(effect)), None)
    if boundary is None:
        return None
    count = 0
    for request in state.effects:
        if _request_key(request, slots) > boundary:
            break
        count += 1
    return count


def _is_offscreen(effect: Effect) -> bool:
    """画面へ置く境目になるオフスクリーン描画か 切ってある物は境目にしない

    切ってある物を境目にすると、掛からない効果のために後ろの要求が画面の上へ回り、
    置く前の絵に掛けるはずの物まで画面の端から数えて掛かる
    """
    return effect.enabled and effect.kind == OFFSCREEN_KIND


def _slot_of(request: EffectRequest, slots: _Slots) -> int | None:
    """要求を積んだスクリプトの番号 番号の無い物は ``None``"""
    return next((slot for held, slot in slots if held is request), None)


def _request_key(request: EffectRequest, slots: _Slots) -> float:
    """要求の並びの位置 積んだスクリプトの番号 n の要求は、その前の GPU の効果（n - 1 個の
    スクリプトの後ろ）より後、後ろの効果（n 個の後ろ）より前 番号の無い物は最後に掛ける
    """
    slot = _slot_of(request, slots)
    return math.inf if slot is None else slot - 0.5


def _ordered(
    pending: list[tuple[Effect, int]],
    requests: tuple[EffectRequest, ...],
    slots: _Slots,
) -> tuple[Effect, ...]:
    """後へ回した GPU の効果と 1 つの描画の要求を、効果の欄の並びどおりに混ぜる

    GPU の効果の位置は前に走ったスクリプトの数、要求の位置は積んだスクリプトの番号から
    半分前 描画ごとに混ぜるのは、要求が描画ごとに違うため まとめて前か後に置くと、
    間の Lua が効果を付けて描いた絵に、並びで前の効果が後から掛かる
    """
    keyed: list[tuple[float, int, tuple[Effect, ...]]] = [
        (float(slot), index, (effect,)) for index, (effect, slot) in enumerate(pending)
    ]
    keyed.extend(
        (_request_key(request, slots), len(pending) + index, _to_effects(request))
        for index, request in enumerate(requests)
    )
    keyed.sort(key=lambda item: (item[0], item[1]))
    return tuple(effect for _, _, group in keyed for effect in group)


def requested_effects(call: DrawCall) -> tuple[Effect, ...]:
    """``obj.effect`` で頼まれたフィルタを、こちらのエフェクトへ"""
    return tuple(effect for request in call.effects for effect in _to_effects(request))


def _to_effects(request: EffectRequest) -> tuple[Effect, ...]:
    """項目名と値はエイリアスの読み込みと同じ対応表で写す

    以前はここに別の小さな表を持っていて、``輝度`` と ``明るさ`` が同じ項目へ入り、
    Y の向きも直していなかった 1 つの頼みが 2 つになることがある（クリッピング の
    中心の位置を変更 は切った後の平行移動が続く）
    """
    if request.field_lua:
        effects = _field_lua_effects(request)
    else:
        effects = script_filter_effects(
            request.original,
            request.params,
            aviutl_manner=request.aviutl_manner,
            builtin=request.builtin,
        )
    if not effects:  # pragma: no cover - 対応表にある名前しか頼まれない
        return (Effect(kind=request.kind, params={}),)
    return effects


def _cut_sides(effect: Effect, frame: int) -> tuple[int, int, int, int] | None:
    """絵を小さくして掛けられる クリッピング なら、切る 上・下・左・右 の画素 ほかは ``None``

    縁をぼかす物は GPU に任せる（切り口のぼかしは CPU で描かない）
    """
    if not effect.enabled or effect.kind != "crop":
        return None
    definition = registry.require("crop")
    values = []
    for name in ("top", "bottom", "left", "right", "feather"):
        spec = definition.spec(name)
        raw = effect.params.get(name)
        if not isinstance(spec, TrackSpec):  # pragma: no cover - 定義が持つ数の欄
            return None
        value = float(
            spec.scaled_at(spec.coerce(spec.default_value() if raw is None else raw), frame, 1.0)
        )
        if not math.isfinite(value):
            return None
        values.append(value)
    if values[4] > 0.0:
        return None
    top, bottom, left, right = (max(0, round(value)) for value in values[:4])
    return (top, bottom, left, right)


def _field_lua_effects(request: EffectRequest) -> tuple[Effect, ...]:
    """作品の欄の Lua が積んだ要求を写す 記録は欄の Lua の出どころで、決まった文だけを書く

    写すのは欄の Lua の実行が終わった後（描くとき・焼き込むとき）なので、実行の中の出どころは
    もう無い 要求が持つ出どころで書き直す 項目の名前や値は Lua が組み立てられる（読んだ画素の
    値を入れられる）ので、写したときの記録の文（``ぼかしの項目: …``）は書かず、表にある
    フィルタ名だけの決まった文にする
    """
    scratch = CompatibilityReport()
    with field_lua_origin():
        effects = script_filter_effects(
            request.original, request.params, report=scratch, aviutl_manner=request.aviutl_manner
        )
        if not scratch.is_empty:
            global_report.note_missing(field_lua_item_record(request.original))
    return effects
