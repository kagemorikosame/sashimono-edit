"""AviUtl の ``obj`` API

AviUtl のスクリプトは、1 つのオブジェクト（画像バッファ + 描画パラメータ）を
書き換えることで効果を作る ここではその「オブジェクト」を :class:`ObjectState`
として持ち、Lua から触れる窓口を :class:`ObjApi` が提供する

**描画は 2 段になっている** スクリプトが :meth:`ObjApi.draw` を呼ばなければ、
実行後の状態で 1 回だけ描かれる（AviUtl と同じ） 呼べばその回数だけ描かれ、
自動描画は行われない 移動やコピーを作るスクリプトはこの仕組みで動いている

画像は RGBA の uint8、ストレートアルファ AviUtl は内部で BGRA だが、ここで
合わせると読み書きのたびに並べ替えが要るので、境界（``getpixel`` など）でだけ
AviUtl の見え方に合わせる
"""

from __future__ import annotations

import codecs
import math
import random
import re
from collections.abc import Buffer, Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np

from sashimono.compat.aviutl import raster
from sashimono.compat.aviutl.hlsl import HlslError, PixelShader, translate_pixel_shader
from sashimono.compat.aviutl.mapping import script_filter_kind
from sashimono.compat.aviutl.native import PixelData
from sashimono.compat.aviutl.report import (
    FIELD_LUA_UNKNOWN_FILTER,
    CompatibilityReport,
    from_field_lua,
    global_report,
)

__all__ = [
    "LUA_ENCODING",
    "SHADER_FALLBACK",
    "SHADER_GPU",
    "DrawCall",
    "EffectRequest",
    "LuaError",
    "ObjApi",
    "ObjectState",
    "lua_text",
]

#: ``obj.pixelshader`` 1 回の描き方（:attr:`ObjApi.shader_trace`） GPU で走らせて描いた
SHADER_GPU = "gpu"
#: 描かずに飛ばした（走らせない設定・定義が無い・移せない・通らない）
SHADER_FALLBACK = "fallback"


class LuaError(RuntimeError):
    """スクリプトの読み込みか実行に失敗した

    ``obj`` の窓口（:class:`ObjApi`）も投げるので、ランタイムではなくこちらに置く
    """


#: Lua とやり取りする文字の符号化の名前 lupa のランタイムにこの名前を渡す
#:
#: 中身は UTF-8 で、読めないバイトだけを ``surrogateescape``（U+DC80〜U+DCFF の 1 文字）
#: で持つ lupa の既定の UTF-8 は読めないバイトで例外を出すので、ダイアログの
#: ``"\255"`` のような値は、Python から Lua へ渡す所でも、スクリプトが Python の
#: 窓口（``obj.名前 = 値`` など）へ返す所でも落ちていた ふつうの UTF-8 の文字
#: （日本語など）は、どちらの向きも UTF-8 そのままで変わらない
LUA_ENCODING = "sashimono_lua_bytes"


def _lua_codec(name: str) -> codecs.CodecInfo | None:
    if name != LUA_ENCODING:
        return None
    utf8 = codecs.lookup("utf-8")

    def encode(text: str, errors: str = "strict") -> tuple[bytes, int]:
        del errors
        return utf8.encode(text, "surrogateescape")

    def decode(data: Buffer, errors: str = "strict") -> tuple[str, int]:
        del errors
        return utf8.decode(data, "surrogateescape")

    return codecs.CodecInfo(encode=encode, decode=decode, name=LUA_ENCODING)


codecs.register(_lua_codec)

#: ``surrogateescape`` で表せない代用符号 U+DC80〜U+DCFF の外にあるもの
_FOREIGN_SURROGATE = re.compile("[\ud800-\udc7f\udd00-\udfff]")


def lua_text(value: Any, report: CompatibilityReport | None = None) -> Any:
    """Lua へ渡す値 バイトに戻せない文字だけを置き換える

    読めないバイト（U+DC80〜U+DCFF）は :data:`LUA_ENCODING` がそのままのバイトで渡す
    それ以外の対になっていない代用符号（``\\ud800`` など）は、どのバイトにも
    戻せないので lupa へ渡す所で例外になり、スクリプトの失敗としても扱われずに
    描画ごと落ちる U+FFFD に置き換え、置き換えたことを記録に残す
    """
    if isinstance(value, str) and _FOREIGN_SURROGATE.search(value):
        (report or global_report).note_missing("Lua へ渡せない文字（対になっていない代用符号）")
        return _FOREIGN_SURROGATE.sub("\ufffd", value)
    return value


#: AviUtl の図形名と、こちらの図形の対応
FIGURE_NAMES: dict[str, str] = {
    "円": "ellipse",
    "四角形": "rect",
    "三角形": "triangle",
    "五角形": "pentagon",
    "六角形": "hexagon",
    "星形": "star",
    "背景": "background",
}


@dataclass(frozen=True, slots=True)
class EffectRequest:
    """``obj.effect`` で頼まれたフィルタ"""

    kind: str
    params: dict[str, float | str]
    #: AviUtl での呼ばれ方 記録に残すため
    original: str = ""
    #: 作品の欄の Lua が積んだ要求か 後で効果へ写すときの記録も同じ出どころで書く
    #: （:func:`~sashimono.compat.aviutl.report.field_lua_origin`） 写すのは欄の Lua の
    #: 実行が終わった後（描くとき）なので、実行の中の出どころはもう残っていない
    field_lua: bool = False
    #: AviUtl2 と同じ効き方と初期値で写すか 作品の欄の Lua（0.2.10 で足した物）だけが立てる
    #: 配布のスクリプトは前の写し方のまま 0.2.9 までに保存した作品の見た目を変えない
    #: 欄の Lua はまだ保存された作品が無いので、AviUtl2 に合わせても変わる絵が無い
    aviutl_manner: bool = False
    #: AviUtl2 本体の台本が頼んだか 本体の台本だけ、単色化 の効き方と省略値を AviUtl2 に合わせる
    #: 前からある台本（利用者の物）は前の写し方のまま 変えると保存済みの作品の見た目が変わる
    builtin: bool = False


@dataclass(slots=True)
class DrawCall:
    """1 回分の描画

    値の意味は AviUtl に合わせる 位置は画面中央からのずれ、``rz`` は度、
    ``zoom`` は 1.0 が等倍、``aspect`` は正で横が縮む
    """

    image: np.ndarray
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    zoom: float = 1.0
    alpha: float = 1.0
    rx: float = 0.0
    ry: float = 0.0
    rz: float = 0.0
    aspect: float = 0.0
    sx: float = 1.0
    sy: float = 1.0
    cx: float = 0.0
    cy: float = 0.0
    cz: float = 0.0
    effects: tuple[EffectRequest, ...] = ()
    #: ``obj.drawpoly`` の四隅（画面中央からの ``x, y, z``、左上・右上・右下・左下）
    #: これがあるときは位置・回転・拡大を使わず、この四角形へ貼る
    quad: tuple[tuple[float, float, float], ...] | None = None
    #: 四隅に対応する絵の中の位置（画素） ``None`` なら絵全体
    uv: tuple[tuple[float, float], ...] | None = None


@dataclass(slots=True)
class ObjectState:
    """スクリプトが触る 1 オブジェクト"""

    image: np.ndarray
    #: 画面（プロジェクト）の大きさ
    screen_w: int = 1920
    screen_h: int = 1080
    #: オブジェクトの中での位置 AviUtl と同じで 0 始まり
    frame: int = 0
    totalframe: int = 1
    framerate: float = 30.0
    layer: int = 0
    index: int = 0
    num: int = 1

    #: 表示基準座標 ``obj.x`` ``obj.y`` ``obj.z``（画面中央から、Y は下が正）
    #: クリップの配置の欄の値 描くときはこの後で配置の欄が位置を足すので、ここは
    #: 読ませるだけで ``ox`` のように描く位置へは足さない 0 のままにすると、
    #: 画面を写して自分の位置の所を切り出すアクリル矩形が、動かしても画面の
    #: 真ん中の絵を映す
    base_x: float = 0.0
    base_y: float = 0.0
    base_z: float = 0.0

    ox: float = 0.0
    oy: float = 0.0
    oz: float = 0.0
    rx: float = 0.0
    ry: float = 0.0
    rz: float = 0.0
    cx: float = 0.0
    cy: float = 0.0
    cz: float = 0.0
    zoom: float = 1.0
    alpha: float = 1.0
    aspect: float = 0.0
    #: 軸ごとの倍率 拡張描画のスクリプトが使う 1.0 が等倍
    sx: float = 1.0
    sy: float = 1.0
    sz: float = 1.0

    #: ``obj.track0`` … の値
    track: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0])
    check0: bool = False
    #: 名前付きパラメータ（``--track@`` や ``--dialog`` で作られたもの）
    values: dict[str, Any] = field(default_factory=dict)

    #: 明示的に呼ばれた描画 空なら実行後に 1 回だけ自動で描く
    draws: list[DrawCall] = field(default_factory=list)
    #: 積まれたフィルタ 描くときに GPU で掛ける 間に絵を読む・変える呼び出しが来たら
    #: その場で掛けて空にする（:meth:`ObjApi._settle_effects`）
    effects: list[EffectRequest] = field(default_factory=list)
    #: ``obj.load("buffer")`` などで使う作業用バッファ
    buffers: dict[str, np.ndarray] = field(default_factory=dict)
    #: バッファの絵にまだ掛けていない効果 効果を積んだ絵を写したが先に掛けられなかった
    #: （焼き込みの上限や GPU の大きさの上限）とき、絵と一緒に持ち運ぶ 絵を読み戻せば
    #: 効果も積み直すので、描くときに正しい順で掛かる（:meth:`ObjApi.lua_copybuffer`）
    buffer_effects: dict[str, tuple[EffectRequest, ...]] = field(default_factory=dict)
    #: ``obj.setfont`` で決めた書体 ``obj.mes`` が使う
    font: dict[str, Any] = field(default_factory=dict)
    #: ``obj.setoption`` で設定した描画オプション
    options: dict[str, Any] = field(default_factory=dict)
    #: :attr:`image` を描画の記録やバッファと共有している 画素を書き換える前に
    #: 複製する 描くたびに複製すると、何十回も描くスクリプトで画像の数だけ写す
    image_shared: bool = False
    #: フレームバッファ（それまでに下へ重ねた画面）を読む関数 描く側が渡す
    #: 画面を読み戻すのは重いので、``obj.copybuffer(…, "frm")`` が呼ばれたときだけ読む
    framebuffer: Callable[[], np.ndarray | None] | None = None
    #: シーンチェンジの進み具合（0〜1） ``obj.getvalue("scenechange")`` が返す
    #: シーンチェンジとして走らせるときだけ描く側が入れる ほかのスクリプトでは ``None``
    scenechange: float | None = None
    #: 絵を読む・変える呼び出しの前に掛けてよい要求の数（``effects`` の頭から） ``None`` なら全部
    #: 描く側が、まだ掛けていないオフスクリーン描画より前の要求の数を入れる（#594） その後ろの
    #: 要求は画面へ置いた後の絵に掛ける約束なので、先に掛けると縮める前にぼかしてしまう
    settle_limit: int | None = None

    @property
    def width(self) -> int:
        return int(self.image.shape[1])

    @property
    def height(self) -> int:
        return int(self.image.shape[0])

    @property
    def time(self) -> float:
        return self.frame / self.framerate if self.framerate else 0.0

    @property
    def totaltime(self) -> float:
        return self.totalframe / self.framerate if self.framerate else 0.0

    def snapshot(self) -> DrawCall:
        """いまの状態を 1 回分の描画にする"""
        self.image_shared = True
        return DrawCall(
            image=self.image,
            x=self.ox,
            y=self.oy,
            z=self.oz,
            zoom=self.zoom,
            alpha=self.alpha,
            rx=self.rx,
            ry=self.ry,
            rz=self.rz,
            aspect=self.aspect,
            sx=self.sx,
            sy=self.sy,
            cx=self.cx,
            cy=self.cy,
            cz=self.cz,
            effects=tuple(self.effects),
        )

    def writable_image(self) -> np.ndarray:
        """画素を書き換えてよい画像 共有していれば先に複製する

        共有したまま書くと、記録済みの描画まで最後の状態で描かれる
        """
        if self.image_shared:
            self.image = self.image.copy()
            self.image_shared = False
        return self.image

    def result(self) -> tuple[DrawCall, ...]:
        """描画の一覧 明示的な描画が無ければ自動描画を 1 つ"""
        return tuple(self.draws) if self.draws else (self.snapshot(),)


#: 書き換えられる値 ここに無い名前への代入は無視して記録する
_WRITABLE = frozenset(
    {
        "ox",
        "oy",
        "oz",
        "rx",
        "ry",
        "rz",
        "cx",
        "cy",
        "cz",
        "zoom",
        "alpha",
        "aspect",
        # 軸ごとの倍率 拡張描画のスクリプトがこれで縦横を別々に伸ばす
        "sx",
        "sy",
        "sz",
    }
)

#: 読み出し専用の値
_READABLE = frozenset(
    {
        "x",
        "y",
        "z",
        "w",
        "h",
        "screen_w",
        "screen_h",
        "framerate",
        "frame",
        "time",
        "totalframe",
        "totaltime",
        "layer",
        "index",
        "num",
        "check0",
    }
)

#: 番号として返すだけのもの AviUtl では内部の識別子
_IDENTIFIERS = {"id", "effect_id", "objectindex"}


class ObjApi:
    """Lua から見える ``obj``

    ここに無い名前が呼ばれたら、落とさずに :class:`CompatibilityReport` へ記録して
    ``nil`` を返す スクリプト 1 つが動かないことより、何が足りないのかが
    分かることを優先する
    """

    def __init__(
        self,
        state: ObjectState,
        *,
        report: CompatibilityReport | None = None,
        script: str = "",
        render_source: Any = None,
        load_module: Any = None,
        load_script_module: Any = None,
        emit: Any = None,
        apply_effects: Any = None,
        expires: bool = False,
        aviutl_manner: bool = False,
        keep: Callable[[Any], Any] | None = None,
        run_shader: Any = None,
        shaders: dict[str, str] | None = None,
        shader_refusal: str = "GPU で走らせる係が無い",
        builtin: bool = False,
    ) -> None:
        self.state = state
        #: 走り終えた後も持つ Lua の値を、ランタイムの元の状態から引き直す関数
        #: （:meth:`~sashimono.compat.aviutl.runtime.LuaScriptRuntime.kept_value`）
        self._keep = keep
        #: AviUtl2 本体の台本を走らせているか（:attr:`EffectRequest.builtin`）
        self._builtin = builtin
        self._report = report if report is not None else global_report
        self._script = script
        #: テキストや図形を絵にする関数 Qt に依存するので外から渡す
        self._render_source = render_source
        #: 共通処理のファイルを読む関数 ランタイムが渡す
        self._load_module = load_module
        #: ``obj.module`` の実体（``.mod2`` を読む） 無ければ ``require`` と同じ物を使う
        self._load_script_module = load_script_module or load_module
        #: テキスト欄に埋め込んだ Lua を走らせているときの書き出し先
        #: そこでの ``obj.mes`` は絵を作るのではなく、本文を書き出す
        self._emit = emit
        #: 積んだ効果をいまの絵へ掛けて返す関数 ``(絵, 効果の組) -> 絵`` 効果は GPU で
        #: 掛けるので外から渡す 無ければ焼き込めない（:meth:`_settle_effects`）
        self._apply_effects = apply_effects
        #: ``obj.pixelshader`` を GPU で走らせる関数 ``(シェーダ, 資源, (幅, 高さ), 定数) -> 絵``
        #: 無ければ走らせられない（GPU を持たない試験や道具）
        self._run_shader = run_shader
        #: 走らせているスクリプトの頭に書かれたピクセルシェーダ ``{登録名: HLSL}``
        self._shaders = shaders or {}
        #: ``run_shader`` が無いときに記録へ残す理由
        self._shader_refusal = shader_refusal
        #: ``obj.pixelshader`` を描かずに飛ばしたか（:meth:`_shader_failed`） 呼ぶ側が、
        #: わざと何も描かない台本と描くはずの物を描けなかった台本を見分ける
        #: （シーンチェンジは前の形へ戻す）
        self.shader_refused = False
        #: ``obj.pixelshader`` を呼んだ順の描き方（GPU で走らせた :data:`SHADER_GPU` か飛ばした
        #: :data:`SHADER_FALLBACK` か） プレビューと書き出しで比べる 走った・飛ばしたの 1 語に
        #: まとめると、一部だけ飛ばした物（走った物の絵は残る）と全部飛ばした物が同じに見え、
        #: プレビューは赤で書き出しは黒でも気付かない（PR #646 の CodeRabbit の指摘）
        self.shader_trace: list[str] = []
        #: この実行で焼き込んだ回数（:data:`MAX_BAKES`）
        self._bakes = 0
        #: 持ち運んだ効果を掛けられなかったバッファ 同じ絵と同じ効果では掛けられない条件
        #: （焼き込みの上限・GPU の大きさの上限・掛ける関数が無い）が変わらないので、絵か効果を
        #: 差し替えるまで掛け直さない 掛け直すと drawpoly の三角形ごとに焼き込みの回数を使い、
        #: 記録も三角形の数だけ増える（:meth:`_settle_buffer`）
        self._unsettled: set[str] = set()
        #: 積んだ効果の数が上限（:data:`MAX_STACKED_EFFECTS`）を越えたことを記録済みか
        self._effects_overflowed = False
        self._random = random.Random(0)
        #: 走り終えたら使えなくするか（:meth:`expire`） 真なら関数も呼ぶたびに見る
        self._expires = expires
        #: ``obj.effect`` を AviUtl2 の効き方で写すか 作品の欄の Lua の実行だけが立てる
        #: 記録の出どころ（:func:`from_field_lua`）とは別に持つ 出どころは欄の Lua が走った後の
        #: 配布スクリプトにも立つので、それで決めると配布スクリプトの見た目が前の欄の Lua の
        #: 有無で変わる
        self._aviutl_manner = aviutl_manner
        #: 走り終えて使えなくした印
        self._expired = False

    def expire(self) -> None:
        """この ``obj`` を使えなくする 後から読み書きや関数の呼び出しが来たら :class:`LuaError`

        作品の欄の Lua は大域変数を次のコマへ持ち越すので、``obj`` や ``obj.getpixel`` を取って
        おくと後の実行から呼べる 呼べると、別のクリップや別の時刻の状態と画面を読める
        """
        self._expired = True

    def _alive(self) -> None:
        if self._expired:
            raise LuaError("走り終えた obj は使えません（取っておいた obj を後の実行で使った）")

    # --- 値の読み書き ---

    def get(self, name: str) -> Any:
        """``obj.名前`` の読み出し"""
        self._alive()
        state = self.state
        if name in _WRITABLE:
            return getattr(state, name)
        if name in ("w", "h"):
            # 大きさは積んだ効果を掛けた後の物 AviUtl の obj.effect はその場で絵を変え、
            # ぼかしや縁取りは絵を広げる 積んだまま読むと、広がる前の大きさが返る
            self._settle_effects(f"obj.{name}")
            return state.width if name == "w" else state.height
        if name in ("x", "y", "z"):
            # 表示基準座標（標準描画の X・Y・Z） 描く側がクリップの配置から入れる
            return getattr(state, f"base_{name}")
        if name in _READABLE:
            return getattr(state, name)
        if name.startswith("track") and name[5:].isdigit():
            slot = int(name[5:])
            return state.track[slot] if slot < len(state.track) else 0.0
        if name.startswith("check") and name[5:].isdigit():
            return 1 if state.check0 else 0
        if name in state.values:
            return lua_text(state.values[name], self._report)
        if name in _IDENTIFIERS:
            return state.index

        method = getattr(self, f"lua_{name}", None)
        if method is not None:
            # 関数そのものも取っておける（``f = obj.getpixel``） 呼ぶときにも使えるかを見る
            return self._checked(method)

        self._report.note_missing(f"obj.{name}")
        return None

    def _checked(self, method: Callable[..., Any]) -> Callable[..., Any]:
        """呼ぶ前に使えるかを見る関数 使えなくしない ``obj`` では包まずに返す

        配布スクリプトは ``obj.getpixel`` をループで何万回も引く 包むと引くたびに関数を作る
        """
        if not self._expires:
            return method

        def call(*args: Any) -> Any:
            self._alive()
            return method(*args)

        return call

    def set(self, name: str, value: Any) -> None:
        """``obj.名前 = 値`` の代入"""
        self._alive()
        if name in _WRITABLE:
            setattr(self.state, name, _as_float(value))
            return
        if name in _READABLE or name in ("w", "h"):
            # AviUtl でも読み出し専用 黙って捨てず、記録に残す
            self._report.note_missing(f"obj.{name} への代入")
            return
        self.state.values[name] = value

    # --- 描画 ---

    def lua_draw(
        self,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        zoom: float | None = None,
        alpha: float | None = None,
        rx: float | None = None,
        ry: float | None = None,
        rz: float | None = None,
    ) -> None:
        """いまの画像を 1 回描く 引数を省くと現在の値を使う"""
        state = self.state
        if self._drawing_to_tempbuffer():
            self._draw_to_tempbuffer(x, y, z, zoom, alpha, rx, ry, rz)
            return
        self._note_screen_blend()
        call = state.snapshot()
        if x is not None:
            call.x = _as_float(x)
        if y is not None:
            call.y = _as_float(y)
        if z is not None:
            call.z = _as_float(z)
        if zoom is not None:
            call.zoom = _as_float(zoom)
        if alpha is not None:
            call.alpha = _as_float(alpha)
        if rx is not None:
            call.rx = _as_float(rx)
        if ry is not None:
            call.ry = _as_float(ry)
        if rz is not None:
            call.rz = _as_float(rz)
        self._keep_draw(call)

    def lua_drawpoly(self, *args: Any) -> None:
        """四隅を指定して描く

        ``obj.drawpoly(x0,y0,z0, x1,y1,z1, x2,y2,z2, x3,y3,z3 [,u0,v0, …, u3,v3] [,alpha])``
        四隅は左上・右上・右下・左下の順で、オブジェクトの位置（``ox`` ``oy`` ``oz``）
        からの相対 ``u`` ``v`` は絵の中の画素で、省くと絵全体を貼る

        位置以外の描画パラメータ（回転・拡大）は掛けない 四隅そのものが形を
        決めるので、掛けると二重に変形する
        """
        if args and _is_table(args[0]):
            self._drawpoly_table(args[0], args[1:])
            return
        values = [_as_float(value) for value in args]
        if len(values) < 12:
            self._report.note_missing("obj.drawpoly（四隅が足りない）")
            return

        if self._drawing_to_tempbuffer():
            # 仮想バッファへはここで CPU が貼る 画面へ描くときに掛かる効果は、ここでは掛からない
            self._settle_before_poly()
            corners = [(values[i], values[i + 1]) for i in range(0, 12, 3)]
            rest = values[12:]
            uvs = None
            if len(rest) >= 8:
                # 数を並べる形の u, v は画素（表の形は 0〜1） 仮想バッファへは 0〜1 で渡す
                image = self.state.image
                uvs = [
                    (rest[i] / max(1, image.shape[1]), rest[i + 1] / max(1, image.shape[0]))
                    for i in range(0, 8, 2)
                ]
                rest = rest[8:]
            alpha = rest[0] if rest else 1.0
            full = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
            self._fill_quad(corners, uvs or full, None, alpha)
            return

        state = self.state
        quad = tuple(
            (values[i] + state.ox, values[i + 1] + state.oy, values[i + 2] + state.oz)
            for i in range(0, 12, 3)
        )
        uv: tuple[tuple[float, float], ...] | None = None
        alpha = 1.0
        rest = values[12:]
        if len(rest) not in (0, 1, 8, 9):
            # 途中で切れた UV を透明度として読むと、絵が薄くなったり消えたりする
            self._report.note_missing("obj.drawpoly（UV か透明度の引数の数が合わない）")
            # 先頭の UV の値を透明度として読むと、0 のとき板ごと消える
            rest = [] if len(rest) < 8 else rest[:9]
        if len(rest) >= 8:
            uv = tuple((rest[i], rest[i + 1]) for i in range(0, 8, 2))
            rest = rest[8:]
        if rest:
            alpha = rest[0]

        self._note_screen_blend()
        call = state.snapshot()
        call.quad = quad
        call.uv = uv
        call.alpha = state.alpha * alpha
        self._keep_draw(call)

    def _keep_draw(self, call: DrawCall) -> None:
        """描画を記録に足す 作品の欄の Lua の実行が持てる絵の量（:func:`holding_pixels`）を
        越える絵は描かずに記録に残す

        描画は絵を持ったまま描く側へ渡るので、描くたびに画素を変えて描く欄の Lua は、
        名前付きのバッファを使わなくても絵の写しを幾らでも持てる
        """
        held = _HELD.get()
        if held is not None and held.draws >= MAX_FIELD_LUA_DRAWS:
            # 描く側の仕事の上限 記録して止める 止まった欄は描画ごと戻る
            self._report.note_missing("obj.draw（作品の欄の Lua の描画の数が上限を越えた）")
            raise LuaError("作品の欄の Lua の描画の数が上限を越えた")
        if held is not None and not held.take(call.image):
            self._report.note_missing("obj.draw（作品の欄の Lua が持てる量を越えた）")
            return
        if held is not None:
            held.draws += 1
        self.state.draws.append(call)

    # --- 仮想バッファ ---

    def _drawing_to_tempbuffer(self) -> bool:
        return str(self.state.options.get("drawtarget", "framebuffer")) == "tempbuffer"

    def _tempbuffer(self) -> np.ndarray:
        """描く先の仮想バッファ まだ無ければ画面の大きさで作る

        仕様書では大きさを省くと「初期化しない」 前に作った物が無いときは、
        何も描かれていない画面と同じ大きさの透明な物として扱う
        """
        state = self.state
        # 重ねる前に、持ち運んできた効果を下の絵へ掛けておく 後で掛けると重ねた物までぼける
        self._settle_buffer("tmp", "仮想バッファへの描画")
        buffer = state.buffers.get("tmp")
        if buffer is None:
            buffer = np.zeros((state.screen_h, state.screen_w, 4), dtype=np.uint8)
            state.buffers["tmp"] = buffer
        return buffer

    def _draw_to_tempbuffer(self, *values: float | None) -> None:
        """``obj.draw`` を仮想バッファへ 座標は引数のまま（オブジェクトの位置は使わない）

        **オブジェクトの透明度（``obj.alpha``）も掛けない** 仕様書は「オブジェクトの
        持っている座標等の設定は反映せず」とする 仮想バッファへ描いてから
        ``obj.load("tempbuffer")`` で読み戻す形（テレビ字幕もこれ）では、読み戻した
        絵を最後に描くときに ``obj.alpha`` が掛かる ここでも掛けると 2 回掛かり、
        透明度 50% が 25% になる 掛けるのは引数で渡された透明度だけ
        """
        x, y, _z, zoom, alpha, rx, ry, rz = values
        if any(value not in (None, 0, 0.0) for value in (rx, ry, rz)) or (
            zoom is not None and _as_float(zoom) != 1.0
        ):
            # 回したり拡げたりして仮想バッファへ描くのは、まだ写していない
            # 黙って等倍で描くと、形の違う絵ができても気づけない
            self._report.note_missing("obj.draw（仮想バッファへ、回転か拡大つき）")
            return
        left = _as_float(x) if x is not None else 0.0
        top = _as_float(y) if y is not None else 0.0
        opacity = _as_float(alpha) if alpha is not None else 1.0
        # 画面へ描くときに掛かる効果は、CPU が貼る仮想バッファには掛からない 先に掛けておく
        if not self._settle_effects("obj.draw", note=False):
            if self._carry_draw(left, top, opacity):
                return
            self._report.note_missing("obj.draw（先に積んだ効果を掛けずに仮想バッファへ描いた）")
        raster.draw_image(
            self._tempbuffer(),
            self.state.image,
            left,
            top,
            opacity,
            blend=self._tempbuffer_blend(),
        )

    def _settle_before_poly(self) -> None:
        """仮想バッファへ ``obj.drawpoly`` で貼る前に、積んだ効果を絵へ掛ける

        四隅で貼った絵は元の絵と形が違うので、効果を持ち運べない 掛けられなければ、掛けずに
        貼ったことを記録する 焼き込みの上限を越えた後は、そこで 1 度記録するだけで、以降の
        貼り付けは黙って効果の無い絵を貼っていた
        """
        if not self._settle_effects("obj.drawpoly", note=False):
            self._report.note_missing(
                "obj.drawpoly（先に積んだ効果を掛けずに仮想バッファへ描いた）"
            )

    def _carry_draw(self, x: float, y: float, alpha: float) -> bool:
        """掛けられなかった効果ごと、絵を空の仮想バッファへそのまま写す 写せたら真

        同じ大きさの空の仮想バッファへ真ん中に不透明なまま描くと、仮想バッファは絵そのものに
        なる 効果も一緒に持っていけば、``obj.load("tempbuffer")`` で読み戻した絵へ描くときに
        正しい順で掛かる 位置や透明度を付けた描き方と、ほかの絵の上へ重ねる描き方は、効果を
        掛けた後の絵でないと重ねられないので写さない sigma の 透明度適用 や PSDToolKit の
        吹き出しは、同じ大きさの仮想バッファへ透明度を付けて描き直すので、ここでは写せない
        （先に掛けられなければ記録に残る）
        """
        state = self.state
        buffer = state.buffers.get("tmp")
        # まだ作っていない仮想バッファは、描くときに画面の大きさの空の物になる
        # （:meth:`_tempbuffer`） 作るのを待たずにその大きさで比べる 無いだけで断ると、
        # 大きさを渡さずに仮想バッファを選んだスクリプトで、画面と同じ大きさの絵の効果が
        # 読み戻したときに消える
        shape = (state.screen_h, state.screen_w, 4) if buffer is None else buffer.shape
        if (
            (x, y, alpha) != (0.0, 0.0, 1.0)
            or _blend_mode(state.options.get("blend", 0)) != "none"
            or "tmp" in state.buffer_effects
            or shape != state.image.shape
            or (buffer is not None and buffer[..., 3].any())
        ):
            return False
        state.buffers["tmp"] = state.image.copy()
        self._carry("tmp", tuple(state.effects))
        return True

    def _tempbuffer_blend(self) -> str:
        """仮想バッファへ重ねる合成モード 写していない物は記録に残して通常で描く"""
        mode = _blend_mode(self.state.options.get("blend", 0))
        if mode in raster.BLENDS:
            return mode
        self._report.note_missing(f'obj.setoption("blend", "{mode}")（仮想バッファへ）')
        return "none"

    def _note_screen_blend(self) -> None:
        """画面へ描くときの合成モードは描画の記録へ渡していない 通常以外なら記録に残す

        黙ると、加算で重ねるつもりの光が通常で描かれた理由が分からない
        """
        mode = _blend_mode(self.state.options.get("blend", 0))
        if mode != "none":
            self._report.note_missing(f'obj.setoption("blend", "{mode}")（画面へ）')

    def _drawpoly_table(self, table: Any, rest: tuple[Any, ...]) -> None:
        """``obj.drawpoly({表}[, 頂点の数, 透明度])`` 頂点の表を並べた形

        仕様書（lua.txt）の 2 つの形のうち、頂点を 1 つずつ表にした形
        （``{x,y,z,u,v}`` か ``{x,y,z,r,g,b,a}``）を扱う 四隅の数を並べた表
        （``{x0,y0,z0,…}``）は、中の表の長さで見分けて記録に残す
        """
        vertices = [_table_values(item) for item in _table_items(table)]
        if not vertices:
            return
        width = len(vertices[0])
        if width in _FLAT_POLY_WIDTHS and all(len(vertex) == width for vertex in vertices):
            # 四隅の数を並べた表を並べた形（``{x0,y0,z0,…,x3,y3,z3,u0,v0,…,u3,v3}`` の表
            # 後ろに法線が付くこともある） 本体の 砕け散る(シーンチェンジ) と
            # 図形ワイプ(シーンチェンジ) が破片をまとめて描く 中の表は数を並べた形の
            # ``obj.drawpoly`` と同じなので 1 つずつそちらへ渡す 後ろの引数は透明度（#593）
            # 法線は使わない（光源を持たない）
            for vertex in vertices:
                self.lua_drawpoly(*vertex[:20], *rest[:1])
            return
        if width not in (5, 7) or any(len(vertex) != width for vertex in vertices):
            self._report.note_missing(f"obj.drawpoly（表の形 {width} 個ずつ）")
            return
        count = int(_as_float(rest[0])) if rest else 4
        alpha = _as_float(rest[1]) if len(rest) > 1 else 1.0
        if count not in (3, 4) or len(vertices) % count != 0:
            self._report.note_missing(f"obj.drawpoly（面の頂点の数 {count}）")
            return
        if not self._drawing_to_tempbuffer():
            # 画面へ直に描く方は、四角形を 1 つずつ今までの描画へ渡す
            # 三角形と頂点の色は、画面へ描く側がまだ持っていない
            if count != 4 or width != 5:
                self._report.note_missing("obj.drawpoly（画面へ、三角形か頂点の色）")
                return
            for face in range(0, len(vertices), 4):
                self._drawpoly_quad_to_screen(vertices[face : face + 4], alpha)
            return
        self._settle_before_poly()
        for face in range(0, len(vertices), count):
            points = vertices[face : face + count]
            corners = [(vertex[0], vertex[1]) for vertex in points]
            if width == 5:
                self._fill_polygon(corners, [(v[3], v[4]) for v in points], None, alpha)
            else:
                colors = [(v[3], v[4], v[5], v[6]) for v in points]
                self._fill_polygon(corners, None, colors, alpha)

    def _drawpoly_quad_to_screen(self, vertices: list[list[float]], alpha: float) -> None:
        self._note_screen_blend()
        state = self.state
        image = state.image
        call = state.snapshot()
        call.quad = tuple(
            (vertex[0] + state.ox, vertex[1] + state.oy, vertex[2] + state.oz)
            for vertex in vertices
        )
        # 表の形の u, v は 0〜1 今までの描画は画素で受ける
        call.uv = tuple(
            (vertex[3] * image.shape[1], vertex[4] * image.shape[0]) for vertex in vertices
        )
        call.alpha = state.alpha * alpha
        self._keep_draw(call)

    def _fill_polygon(
        self,
        corners: list[tuple[float, float]],
        uvs: list[tuple[float, float]] | None,
        colors: list[tuple[float, float, float, float]] | None,
        alpha: float,
    ) -> None:
        if len(corners) == 4:
            self._fill_quad(corners, uvs, colors, alpha)
            return
        raster.draw_triangle(
            self._tempbuffer(),
            tuple(corners),
            texture=self.state.image,
            uvs=tuple(uvs) if uvs is not None else None,
            colors=tuple(colors) if colors is not None else None,
            alpha=alpha,
            blend=self._tempbuffer_blend(),
        )

    def _fill_quad(
        self,
        corners: list[tuple[float, float]],
        uvs: list[tuple[float, float]] | None,
        colors: list[tuple[float, float, float, float]] | None,
        alpha: float,
    ) -> None:
        """四角形を 2 つの三角形に分けて描く（0-1-2 と 0-2-3）"""
        blend = self._tempbuffer_blend()
        for first, second, third in ((0, 1, 2), (0, 2, 3)):
            raster.draw_triangle(
                self._tempbuffer(),
                (corners[first], corners[second], corners[third]),
                texture=self.state.image,
                uvs=(uvs[first], uvs[second], uvs[third]) if uvs is not None else None,
                colors=(colors[first], colors[second], colors[third])
                if colors is not None
                else None,
                alpha=alpha,
                blend=blend,
            )

    def lua_effect(self, *args: Any) -> None:
        """フィルタを積む ``obj.effect("ぼかし", "範囲", 20)``"""
        if not args:
            self._report.note_missing("obj.effect（引数なし）")
            return
        original = str(args[0])
        if original == OFFSCREEN_EFFECT:
            self._offscreen()
            return
        if original == RESIZE_EFFECT:
            self._resize(args[1:])
            return
        # 名前はエイリアスの読み込みと同じ対応表で引く 別の表を持つと、読み込みでは
        # 描けるフィルタがスクリプトからは呼べない（斜めクリッピング・単色化がそうだった）
        kind = script_filter_kind(original)
        if kind is None:
            # 欄の Lua は名前を組み立てられる（読んだ画素の値を入れられる）ので、名前を書かない
            self._report.note_missing(
                FIELD_LUA_UNKNOWN_FILTER if from_field_lua() else f"obj.effect({original})"
            )
            return

        params: dict[str, float | str] = {}
        for index in range(1, len(args) - 1, 2):
            params[str(args[index])] = _as_param(args[index + 1])
        in_place = self._in_place(original, params)
        if in_place is not None:
            # その場で絵を変えるフィルタ 先に積んだ効果は変える前の絵へ掛ける（ぼかしてから
            # 切る・広げる） 掛けられなければ、これも積んで描くときへ回し順を守る（そのときの
            # 大きさは変える前のまま 透明度反転 は GPU の 反転 の 透明度を反転 で掛かる）
            self._settle_effects(f"obj.effect({original})")
            if not self.state.effects and not self._behind_boundary():
                in_place(params)
                return
        request = EffectRequest(
            kind=kind,
            params=params,
            original=original,
            field_lua=from_field_lua(),
            aviutl_manner=self._aviutl_manner,
            builtin=self._builtin,
        )
        effects = self.state.effects
        if self._builtin and effects and _replaces_fill(effects[-1], original, params):
            # 明るさを保つ 単色化 を重ねても、AviUtl2 は後の色だけで塗る（:func:`_replaces_fill`）
            # 本体の 図形で隠す(シーンチェンジ) は図形を描くたびに積み、1 コマで 2700 回の
            # GPU のパスになっていた（1 コマ 128ms） 前の物を差し替えて 1 回にする（#593）
            # 本体の台本だけ（AviUtl2 の効き方と省略値で写すのは本体の台本だけ） 前からある台本は
            # 前の写し方のまま重ねる
            effects[-1] = request
            return
        if len(effects) >= MAX_STACKED_EFFECTS:
            # 先に積んだ分を絵へ焼き込んで列を空ける AviUtl の obj.effect はその場で絵を変える
            # ので、焼いても結果は同じ 本体の 図形で隠す(シーンチェンジ) は図形を 100 回描く
            # たびに 単色化 を積み、焼かずに捨てると 33 個目からの図形が全部同じ色になった（#593）
            self._settle_effects(f"obj.effect({original})", note=False)
        self._stack(request)

    def _behind_boundary(self) -> bool:
        """これから積む効果が、まだ掛けていないオフスクリーン描画の後ろか

        後ろなら、その場で絵を変えるフィルタ（クリッピング・領域拡張・透明度反転・リサイズ）も
        画面へ置いた後の絵に掛ける約束（:attr:`ObjectState.settle_limit`） 置く前の絵をここで
        切ると、画面の端ではなく絵の端から数えて切る 透明度反転 も絵の外（画面の残り）まで
        入れ替わらない 画面の上では GPU の同じ効果が掛かる（オフスクリーン描画の後ろの効果は
        画面の大きさの絵を相手にし、端も画面の端）
        """
        return self.state.settle_limit is not None

    def _stack(self, request: EffectRequest) -> None:
        """要求を積む 積める数の上限（:data:`MAX_STACKED_EFFECTS`）を越えたら捨てて記録する"""
        original = request.original
        if len(self.state.effects) >= MAX_STACKED_EFFECTS:
            # 積んだ効果は描くときに 1 つずつ GPU のパスになる 焼き込みの上限を越えた後や、
            # 焼き込まずに積み続けるスクリプトでは列が命令数の上限まで伸び、1 コマが止まる
            # 越えた分は捨てる 黙ると効果が掛からない理由が分からないので 1 度だけ記録する
            if not self._effects_overflowed:
                self._effects_overflowed = True
                self._report.note_missing(
                    f"obj.effect({original})（積んだ効果が {MAX_STACKED_EFFECTS} 個を越えた）"
                )
            return
        self.state.effects.append(request)

    def _in_place(
        self, original: str, params: dict[str, float | str]
    ) -> Callable[[dict[str, float | str]], None] | None:
        """その場で CPU が掛けるフィルタ 描くときの GPU に任せる物は ``None``

        クリッピング と 領域拡張 は、sigma と PSDToolKit が直後に ``obj.w`` や ``obj.getpixel()``
        で大きさを読む 透明度反転 は sigma が直後に ``alpha_add`` などで重ねて形を作る
        """
        if original == CLIP_EFFECT:
            return self._clip
        if original == EXPAND_EFFECT:
            return self._expand
        if original == INVERT_EFFECT and _inverts_alpha(params):
            return self._invert
        return None

    def _clip(self, values: dict[str, float | str]) -> None:
        """``obj.effect("クリッピング", "上", 10, …, "中心の位置を変更", 1)``

        描くときではなくここで絵を切る 後に続く ``obj.getpixel()`` や ``obj.w`` が切った後の
        大きさを見るため（:meth:`_resize` と同じ） アクリル矩形は画面を写した絵をここで板の
        大きさへ切り、その大きさを読んで次の手順を決める 先に積んだ効果は切る前に掛ける
        （:meth:`_settle_effects` ぼかしの サイズ固定 もそこで扱う） 掛けられなければ、順を
        守って描くときに切る

        ``中心の位置を変更`` が偽なら、残った所は元の場所に留まる（切って真ん中がずれた分だけ
        位置と回転の中心を戻す） 真なら、切った後の絵の真ん中がオブジェクトの位置へ来る
        sigma の 単純図形σ は、画面を写した絵から板の所を切り出して板の位置へ置くのに
        真を渡す 偽と取り違えると、板の中に映る絵が板の位置の分だけずれる
        """
        state = self.state
        amounts = {name: _as_float(values.get(name, 0.0)) for name in ("上", "下", "左", "右")}
        if not all(math.isfinite(value) for value in amounts.values()):
            self._report.note_missing("obj.effect(クリッピング) の量（数ではない）")
            return
        top, bottom, left, right = (
            max(0, round(amounts[name])) for name in ("上", "下", "左", "右")
        )
        clip_state(
            state,
            (top, bottom, left, right),
            recentre=bool(_as_float(values.get("中心の位置を変更", 0.0))),
        )

    def _expand(self, values: dict[str, float | str]) -> None:
        """``obj.effect("領域拡張", "上", 10, "下", 0, "左", 0, "右", 0, "塗りつぶし", 0)``

        描くときではなく、ここで絵の周りを広げる sigma と PSDToolKit は広げた直後に
        ``obj.getpixel()`` や ``obj.w`` で大きさを読み、``obj.copybuffer`` で広げた絵を取っておく
        描くときまで待つと、その間の処理が広げる前の大きさを相手にする

        広げた絵の真ん中がオブジェクトの位置へ来る 位置と回転の中心は戻さない
        .exa の 領域拡張（:data:`~sashimono.effects.warp` の ``expand_area``）と同じく、元の絵は
        広げた量の半分だけずれて見える 戻すと、同じ量を .exa とスクリプトで広げた絵が
        別の場所に出る ``塗りつぶし`` が真なら、広げた所を縁の画素で埋める
        """
        state = self.state
        amounts = {name: _as_float(values.get(name, 0.0)) for name in ("上", "下", "左", "右")}
        if not all(math.isfinite(value) for value in amounts.values()):
            self._report.note_missing("obj.effect(領域拡張) の量（数ではない）")
            return
        # 負の量は AviUtl でも広げない（設定の下限が 0） 切るのは クリッピング の役目
        top, bottom, left, right = (
            max(0, round(amounts[name])) for name in ("上", "下", "左", "右")
        )
        height, width = state.image.shape[:2]
        if max(height + top + bottom, width + left + right) > MAX_FIGURE_SIZE:
            # 量はスクリプトが決める そのまま作ると 1 回で数 GB になるので広げないが、
            # 黙ると大きさが変わらなかった理由が互換性レポートに出ない
            self._report.note_missing(
                f"obj.effect(領域拡張) の大きさ {width + left + right}x{height + top + bottom}"
                f"（上限 {MAX_FIGURE_SIZE} を超えるので広げなかった）"
            )
            return
        if not (top or bottom or left or right):
            return
        fill = bool(_as_float(values.get("塗りつぶし", 0.0)))
        state.image = np.pad(
            state.image,
            ((top, bottom), (left, right), (0, 0)),
            mode="edge" if fill else "constant",
        )
        state.image_shared = False

    def _invert(self, values: dict[str, float | str]) -> None:
        """``obj.effect("反転", "透明度反転", 1)`` 透明な所と不透明な所を入れ替える

        sigma は 内側シャドー・縁取りα・四隅丸め などで、反転した絵を ``alpha_add`` や
        ``alpha_sub`` で重ねて形を作る（:func:`sashimono.compat.aviutl.raster._over`）
        色はそのまま残す 透明だった所は持っていた色（広げた所なら黒）で不透明になり、
        続く 単色化 で塗られる 一緒に渡された 上下反転・左右反転 もここで裏返す
        """
        state = self.state
        image = state.image.copy()
        image[..., 3] = 255 - image[..., 3]
        if _as_float(values.get("上下反転", 0.0)):
            image = image[::-1]
        if _as_float(values.get("左右反転", 0.0)):
            image = image[:, ::-1]
        state.image = np.ascontiguousarray(image)
        state.image_shared = False

    def _offscreen(self) -> None:
        """``obj.effect("オフスクリーン描画")``

        それまでに積んだ効果を絵へ焼き込む物 **積んだ効果が無いときは絵が
        変わらない**（配布物のテレビ字幕は、文字の直後にこれを呼んでいて、この形しか
        確かめていない）
        """
        self._settle_effects("obj.effect(オフスクリーン描画)")

    def _resize(self, args: tuple[Any, ...]) -> None:
        """``obj.effect("リサイズ", "X", 120, "Y", 40, "ドット数でサイズ指定", 1)``

        描画のときではなく、ここで絵の大きさを変える 後に続く ``obj.w`` や
        ``obj.copybuffer`` が変えた後の大きさを見るため sigma の 単純図形σ は
        1 画素の四角を読んでリサイズで幅と高さにする 描くときまで待つと、その間の
        処理が 1 画素の絵を相手にする（以前は X と Y を位置のずれとして GPU へ渡していて、
        1 画素のまま横へずれた）

        ``ドット数でサイズ指定`` が真なら X と Y は画素 偽なら 拡大率 と X・Y の百分率を
        掛ける ``補間なし`` が真なら最も近い画素を取る
        """
        values: dict[str, float] = {}
        for index in range(0, len(args) - 1, 2):
            values[str(args[index])] = _as_float(args[index + 1])
        # 先に積んだ効果は広げる前の絵へ掛ける ぼかしてから広げればぼけ幅も広がる 描くときまで
        # 待つと広げた後の絵へ掛かり、ぼけ幅も縁の太さも元のままになる（#176） 大きさは焼き込んだ
        # 後の絵から測る AviUtl のぼかしは絵を広げるので、拡大率は広がった絵に掛かる
        self._settle_effects("obj.effect(リサイズ)")
        state = self.state
        if self._behind_boundary():
            # 置く前の絵で大きさを変えると、画面の上の効果がその大きさを相手にしてしまう
            # 積んで描くときに掛ける（:meth:`_queued_resize`）
            self._queued_resize(values)
            return
        if values.get("ドット数でサイズ指定", 0.0):
            width = values.get("X", float(state.width))
            height = values.get("Y", float(state.height))
        else:
            zoom = values.get("拡大率", 100.0) / 100.0
            width = state.width * zoom * values.get("X", 100.0) / 100.0
            height = state.height * zoom * values.get("Y", 100.0) / 100.0
        if not (math.isfinite(width) and math.isfinite(height)):
            self._report.note_missing("obj.effect(リサイズ) の大きさ（数ではない）")
            return
        if max(round(width), round(height)) > MAX_FIGURE_SIZE:
            # 大きさはスクリプトが決める そのまま作ると 1 回で数 GB になるので切るが、
            # 黙って切ると要求より小さく描かれた理由が互換性レポートに出ない
            self._report.note_missing(
                f"obj.effect(リサイズ) の大きさ {round(width)}x{round(height)}"
                f"（上限 {MAX_FIGURE_SIZE} で切った）"
            )
        size = (
            max(1, min(round(width), MAX_FIGURE_SIZE)),
            max(1, min(round(height), MAX_FIGURE_SIZE)),
        )
        state.image = raster.resize(state.image, *size, smooth=not values.get("補間なし", 0.0))
        state.image_shared = False

    def _queued_resize(self, values: dict[str, float]) -> None:
        """リサイズ を画面へ置いた後に掛ける要求として積む

        画面の上で掛けるときの絵は画面の大きさ（オフスクリーン描画が画面へ置いた絵）なので、
        ドット数の指定はここで画面の大きさに対する百分率へ直す 写し方（:mod:`mapping`）は
        X と Y を百分率として読む ``補間なし`` は GPU の拡大縮小が持たないので記録する
        """
        if values.get("ドット数でサイズ指定", 0.0):
            # 積んだ要求は前の入れ物に対する百分率なので、ドット数は今の入れ物（前に積んだ
            # リサイズ と クリッピング を当てた後）で割る 画面の大きさで割ると、同じ大きさを
            # 2 回頼んだ 2 回目がまた半分に縮む
            width, height = self._queued_box()
            x = values.get("X", width) / max(1.0, width) * 100.0
            y = values.get("Y", height) / max(1.0, height) * 100.0
        else:
            zoom = values.get("拡大率", 100.0)
            x = zoom * values.get("X", 100.0) / 100.0
            y = zoom * values.get("Y", 100.0) / 100.0
        if not (math.isfinite(x) and math.isfinite(y)):
            self._report.note_missing("obj.effect(リサイズ) の大きさ（数ではない）")
            return
        if values.get("補間なし", 0.0):
            self._report.note_missing("obj.effect(リサイズ) の 補間なし（画面へ置いた後に掛けた）")
        kind = script_filter_kind(RESIZE_EFFECT)
        if kind is None:  # pragma: no cover - 対応表に入っている名前
            return
        params: dict[str, float | str] = {"X": x, "Y": y}
        self._stack(
            EffectRequest(
                kind=kind,
                params=params,
                original=RESIZE_EFFECT,
                field_lua=from_field_lua(),
                aviutl_manner=self._aviutl_manner,
                builtin=self._builtin,
            )
        )

    def _queued_box(self) -> tuple[float, float]:
        """オフスクリーン描画の後ろに積んだ要求を当てた後の入れ物の大きさ（画素）

        入れ物は画面の大きさから始まり、積んだ リサイズ（百分率）と クリッピング（画素）で
        変わる ほかの要求は大きさを変えない
        """
        state = self.state
        width, height = float(state.screen_w), float(state.screen_h)
        for request in state.effects[state.settle_limit or 0 :]:
            params = request.params
            if request.original == RESIZE_EFFECT:
                width *= _finite(params.get("X"), 100.0) / 100.0
                height *= _finite(params.get("Y"), 100.0) / 100.0
            elif request.original == "クリッピング":
                width -= _finite(params.get("左"), 0.0) + _finite(params.get("右"), 0.0)
                height -= _finite(params.get("上"), 0.0) + _finite(params.get("下"), 0.0)
            width, height = max(width, 0.0), max(height, 0.0)
        return width, height

    def _settle_effects(self, caller: str, *, note: bool = True) -> bool:
        """積んだ効果をいまの絵へ掛けてしまう その場で絵を読む・変える呼び出しの前に呼ぶ

        AviUtl の ``obj.effect`` はその場で絵を変える こちらは積んでおいて描くときに GPU で
        まとめて掛けるので、間に絵を読む・変える呼び出しが挟まると順が入れ替わる
        （ぼかし → リサイズ が リサイズ → ぼかし になる #176） 挟まったときだけここで掛ける
        いつも掛けると、効果を積んで描くだけのスクリプトまで 1 回ごとに GPU から読み戻す

        掛ける関数が無い（GPU を持たない試験や道具）ときは焼き込めない 黙ると順が入れ替わった
        理由が分からないので記録に残し、効果は描くときに掛かるまま残す ``note`` が偽なら
        その記録は呼ぶ側に任せる 効果をバッファへ一緒に持ち運べる所（:meth:`lua_copybuffer`）
        では順が入れ替わらないので、記録すると描けている物まで未対応に数える

        積んだ効果が残っていなければ真
        """
        state = self.state
        if not state.effects:
            return True
        original = state.image
        limit = state.settle_limit
        if limit is None:
            image = self._apply_segments(caller, original, state.effects, note=note)
        else:
            # 掛けてよい頭の分だけを掛ける 掛けた分だけ数を減らす
            head = state.effects[: max(0, limit)]
            count = len(head)
            image = self._apply_segments(caller, original, head, note=note)
            applied = count - len(head)
            del state.effects[:applied]
            state.settle_limit = max(0, limit - applied)
            if state.effects and not head and note:
                self._report.note_missing(
                    f"{caller}（オフスクリーン描画の後ろに積んだ効果は、画面へ置いてから掛ける）"
                )
        # 掛ける物が無い（範囲 0 のぼかしなど）と同じ配列が返る そのときに共有の印を消すと、
        # 後の putpixel が記録済みの描画やバッファの絵へ直に書く
        if image is not original:
            state.image = image
            state.image_shared = False
        return not state.effects

    def _apply_segments(
        self,
        caller: str,
        image: np.ndarray,
        effects: list[EffectRequest],
        *,
        note: bool = True,
    ) -> np.ndarray:
        """``effects`` を頭から掛けられるだけ掛けた絵 掛けた分は ``effects`` から除く

        サイズ固定 のぼかしはそれだけで 1 回掛け、掛ける前の大きさへ戻す 前後の効果と
        まとめて掛けると、どこまでがぼかしで広がった分かが分からない 途中で掛けられなく
        なったら、残りは ``effects`` に積んだまま返す
        """
        while effects:
            count = first_segment(effects)
            baked = self._baked(caller, image, tuple(effects[:count]), note=note)
            if baked is None:
                break
            image = baked
            del effects[:count]
        return image

    def _baked(
        self,
        caller: str,
        image: np.ndarray,
        effects: tuple[EffectRequest, ...],
        *,
        note: bool = True,
    ) -> np.ndarray | None:
        """``image`` へ ``effects`` を 1 回で掛けた絵 掛けられなければ ``None``

        掛けられないときの効果は呼ぶ側が持ったままにする 捨てると効果ごと消える
        ``effects`` の最後が サイズ固定 のぼかしなら、それだけが渡される（:func:`first_segment`）
        """
        if self._emit is not None:
            # テキスト欄に埋め込んだ Lua は文字を書き出すだけで、絵（1x1 の作業用）は捨てる
            # 焼き込んでも見える物は変わらない そのうえ GL を使わない範囲の計算
            # （FrameRenderer.object_extent）からも走るので、GPU で掛けると落ちる ただし
            # obj.getpixel の値を文字に使うと掛ける前の絵を読んだ値になるので、記録は残す
            if note:
                self._report.note_missing(
                    f"{caller}（テキスト欄の Lua では先に積んだ効果を掛けない）"
                )
            return None
        apply = self._apply_effects
        if apply is None:
            if note:
                self._report.note_missing(f"{caller}（先に積んだ効果の焼き込み）")
            return None
        if self._bakes >= MAX_BAKES:
            # 1 回ごとに GPU で掛けて読み戻す 効果を積んでは画素を読む繰り返しを許すと、Lua の
            # 命令数の上限の内でも 1 コマが止まるほど重くなる 上限を越えたら焼き込まず、効果は
            # 描くときに掛かるまま残す 黙ると順が違う理由が分からないので 1 度だけ記録する
            if self._bakes == MAX_BAKES:
                self._report.note_missing(
                    f"{caller}（焼き込みが 1 回の実行で {MAX_BAKES} 回を越えた）"
                )
                self._bakes += 1
            return None
        self._bakes += 1
        # 掛ける側が断った（GPU の作れる大きさを超える）ときも None 理由は掛ける側が記録に残す
        return bake_segment(image, effects, apply)

    def _drop_effects(self, *, keep_held: bool = False) -> None:
        """絵を差し替える呼び出しの前に、積んだ効果を捨てる

        AviUtl では効果は差し替える前の絵に掛かって、絵ごと消える 残すと、差し替えた後の
        絵へ描くときに掛かり、読み込んだ図形や文字が前の絵のためのぼかしでぼける

        ``keep_held`` が真なら、オフスクリーン描画の後ろに積んだ要求は残す 読んだ画素を
        書き戻すとき（``obj.putpixeldata``）に使う 読んだ画素は後ろの要求を掛ける前の絵
        （画面へ置いた後に掛ける約束）なので、書き戻した絵にもまだ掛かっていない
        """
        state = self.state
        if keep_held and state.settle_limit is not None:
            del state.effects[: state.settle_limit]
            state.settle_limit = 0
            return
        self.state.effects.clear()
        # 掛けてよい数は捨てた要求の数 残すと、後から積んだオフスクリーン描画の後ろの要求まで
        # その数の内に入り、先に掛かる 差し替えた後に積み直す要求も、どちら側か分からないので
        # 掛けない
        if self.state.settle_limit is not None:
            self.state.settle_limit = 0

    def lua_filter(self, *args: Any) -> None:
        del args
        self._report.note_missing("obj.filter")

    # --- 画像の用意 ---

    def lua_load(self, kind: str = "", *args: Any) -> None:
        """画像バッファを差し替える"""
        name = str(kind)
        if name == "figure":
            self._load_figure(args)
        elif name == "text":
            self._load_text(args)
        elif name in ("buffer", "tmp", "tempbuffer", "object"):
            self._load_buffer((name,) if name != "buffer" else args)
        elif name == "framebuffer":
            self._load_framebuffer(args)
        elif name in ("image", "movie"):
            self._report.note_missing(f'obj.load("{name}")')
        else:
            self._report.note_missing(f'obj.load("{name}")')

    def _load_figure(self, args: tuple[Any, ...]) -> None:
        """``obj.load("figure", 名前, 色, サイズ, 線幅)``"""
        if self._render_source is None:
            self._report.note_missing('obj.load("figure")')
            return
        figure = FIGURE_NAMES.get(str(args[0]) if args else "円", "ellipse")
        color = _color_of(args[1] if len(args) > 1 else 0xFFFFFF)
        size = _as_float(args[2]) if len(args) > 2 else 100.0
        line = _as_float(args[3]) if len(args) > 3 else 0.0

        state = self.state
        if figure == "background":
            width, height = state.screen_w, state.screen_h
            figure = "rect"
        else:
            if not math.isfinite(size):
                # int(NaN) は例外になり、スクリプト全体が止まる
                self._report.note_missing(f'obj.load("figure") の大きさ {size!r}（数ではない）')
                size = 100.0
            if size > MAX_FIGURE_SIZE:
                # 大きさはスクリプトが決める そのまま画像を作ると 1 回で数 GB になる
                self._report.note_missing(
                    f'obj.load("figure") の大きさ {int(size)}（上限で切った）'
                )
            width = height = max(1, min(int(size), MAX_FIGURE_SIZE))
        if line >= min(FILLED_LINE, max(width, height)):
            # 図形より太い線は塗りつぶし sigma の 楕円 は 8000 を渡して塗りつぶしを頼む
            # 輪郭として内側へ引くと、太さが図形を越えて何も残らず、円が透明になる
            line = 0.0
        canvas = self._render_source(
            "shape",
            {
                "shape": figure,
                "width": float(width),
                "height": float(height),
                "color": color,
                "line_width": line,
                "outline_only": line > 0,
                # 図形オブジェクトと同じ描き方をする API なので、輪郭も内側（#87）
                "line_align": "inside",
            },
            _same_parity(max(width, state.screen_w), width),
            _same_parity(max(height, state.screen_h), height),
        )
        # 図形の大きさちょうどの絵にする 描く側は画面の大きさの真ん中に描いて返す
        # 画面の大きさのまま持つと ``obj.w`` が画面の幅になり、図形を 0〜1 で
        # 貼るスクリプト（テレビ字幕の板）が、ほとんど透明な所を貼って板が消える
        top = max(0, (canvas.shape[0] - height) // 2)
        left = max(0, (canvas.shape[1] - width) // 2)
        self._drop_effects()
        self.state.image = np.ascontiguousarray(canvas[top : top + height, left : left + width])

    def _load_text(self, args: tuple[Any, ...]) -> None:
        """``obj.load("text", 本文)`` 書体は :meth:`lua_setfont` の指定に従う"""
        self.lua_mes(str(args[0]) if args else "")

    def _load_framebuffer(self, args: tuple[Any, ...]) -> None:
        """``obj.load("framebuffer"[,x,y,w,h][,alpha])`` それまでに描いた画面を絵にする

        AviUtl2 本体のシーンチェンジ（発光・レンズブラー・リール回転）は、後半で後の場面を
        こうして読み、効果を掛けて描き直す（#593） 読めないと後半も前の場面のまま光る
        ``alpha`` を立てない限り不透明にする（lua.txt の既定は「維持しない」）
        """
        state = self.state
        screen = state.framebuffer() if state.framebuffer is not None else None
        if screen is None:
            self._report.note_missing('obj.load("framebuffer")')
            return
        numbers = [_as_float(value) for value in args if isinstance(value, int | float)]
        keep_alpha = bool(args and isinstance(args[-1], bool) and args[-1])
        image = screen
        if len(numbers) >= 4:
            left, top = max(0, int(numbers[0])), max(0, int(numbers[1]))
            width, height = max(1, int(numbers[2])), max(1, int(numbers[3]))
            image = screen[top : top + height, left : left + width]
            if image.size == 0:
                image = screen[:1, :1]
        image = np.array(image, copy=True)
        if not keep_alpha:
            image[..., 3] = 255
        self._drop_effects()
        state.image = image
        state.image_shared = False

    def _load_buffer(self, args: tuple[Any, ...]) -> None:
        name = _buffer_name(str(args[0]) if args else "tmp")
        stored = self.state.buffers.get(name)
        if stored is None:
            self._report.note_missing(f'obj.load("buffer", "{name}")')
            return
        self._drop_effects()
        # バッファと一緒に持ち運んだ効果は、読み戻した絵へ積み直す（:meth:`lua_copybuffer`）
        self.state.effects.extend(self.state.buffer_effects.get(name, ()))
        self.state.image = stored
        self.state.image_shared = True

    def lua_copybuffer(self, destination: str = "", source: str = "") -> None:
        """バッファをコピーする ``obj.copybuffer("tmp", "obj")``

        名前の付け方は世代でぶれる（``obj`` ``object`` ``tmp`` ``tempbuffer``）
        同じものを指す綴りは同じ扱いにする
        """
        state = self.state
        origin_name = _buffer_name(str(source))
        target_name = _buffer_name(str(destination))
        carried: tuple[EffectRequest, ...] = ()
        if origin_name == "obj" and target_name != "obj":
            # 写す絵は効果を掛けた後の絵 sigma は 領域拡張 や 縁取り の直後に写して取っておく
            # 掛けられなければ、掛けていない絵と効果を一緒に写す 読み戻したときに効果も積み直す
            # ので、描くときに掛かる順は AviUtl と同じ
            self._settle_effects("obj.copybuffer", note=False)
            carried = tuple(state.effects)
        elif origin_name not in ("obj", FRAMEBUFFER):
            carried = state.buffer_effects.get(origin_name, ())

        if origin_name == FRAMEBUFFER:
            origin = state.framebuffer() if state.framebuffer is not None else None
        elif origin_name == "obj":
            origin = state.image
        else:
            origin = state.buffers.get(origin_name)
        if origin is None:
            self._report.note_missing(f'obj.copybuffer(source="{source}")')
            return
        if target_name == FRAMEBUFFER:
            # 画面へ直に書くのは、描く順をこちらの合成に任せている作りでは受けられない
            self._report.note_missing('obj.copybuffer("frm", …)')
            return
        if target_name == "obj":
            if origin_name != "obj":
                self._drop_effects()
                # バッファと一緒に持ち運んだ効果は、読み戻した絵へ積み直す
                state.effects.extend(carried)
            state.image = origin.copy()
            state.image_shared = False
            return
        if target_name not in state.buffers and len(state.buffers) >= MAX_BUFFERS:
            # 名前はスクリプトが決める 毎回違う名前で写されると、画面 1 枚ぶんずつ溜まる
            self._report.note_missing("obj.copybuffer（バッファの数が上限を超えた）")
            return
        state.buffers[target_name] = origin.copy()
        self._carry(target_name, carried)

    def _carry(self, name: str, effects: tuple[EffectRequest, ...]) -> None:
        """バッファ ``name`` の絵にまだ掛けていない効果を覚える 空なら忘れる

        絵を丸ごと差し替えたバッファに前の絵の効果が残ると、読み戻した新しい絵に掛かる
        """
        self._unsettled.discard(name)
        if effects:
            self.state.buffer_effects[name] = effects
        else:
            self.state.buffer_effects.pop(name, None)

    def _settle_buffer(self, name: str, caller: str) -> None:
        """バッファ ``name`` と一緒に持ち運んだ効果を、その絵へ掛けてしまう

        バッファの画素そのものを読む・重ねる前に呼ぶ（仮想バッファへ描く、``getpixeldata``）
        掛けられなければ効果は持ったまま、順が入れ替わったことを記録に残す 読み戻した絵へ
        描くときに掛かるが、その間に重ねた物にまで掛かる
        """
        state = self.state
        effects = state.buffer_effects.get(name)
        stored = state.buffers.get(name)
        if not effects or stored is None or name in self._unsettled:
            return
        if state.settle_limit is not None:
            # まだ掛けていないオフスクリーン描画があるときに持ち運んだ効果は、その後ろの物
            # （前の物は写す前に掛け終えている :meth:`lua_copybuffer`） 画面へ置いた後に掛ける
            # 約束なので、ここで掛けずに読み戻すまで持っておく 掛けずに重ねた物にも、読み戻した
            # 後で同じ効果が掛かるので記録に残す
            self._unsettled.add(name)
            self._report.note_missing(
                f"{caller}（オフスクリーン描画の後ろの効果は、バッファを読み戻すまで掛けない）"
            )
            return
        remaining = list(effects)
        state.buffers[name] = self._apply_segments(caller, stored, remaining, note=False)
        self._carry(name, tuple(remaining))
        if remaining:
            self._unsettled.add(name)
            self._report.note_missing(f"{caller}（バッファと持ち運んだ効果を先に掛けられない）")

    def lua_mes(self, text: Any = "") -> None:
        """テキストを描く ``obj.mes`` と ``obj.load("text", …)`` の実体"""
        if self._emit is not None:
            # テキスト欄の中の Lua から呼ばれている ここで絵にすると、
            # 1x1 の作業用の絵へ描いて捨てることになり、本文が空になる
            # （合成フォントの配布エイリアスは ``obj.mes`` で本文を出す）
            #
            # 値はそのまま渡す 文字にするのは Lua の ``tostring`` の仕事
            # Python の ``str`` で文字にすると、``true`` が ``True``、
            # ``nil`` が ``None`` と出て、同じテキスト欄の ``mes`` と食い違う
            self._emit(text)
            return
        if self._render_source is None:
            self._report.note_missing("obj.mes")
            return
        font = self.state.font
        size = float(font.get("size", 48))
        params = {
            "text": str(text),
            "size": size,
            "font": str(font.get("name", "Yu Gothic UI")),
            "color": _color_of(font.get("color", 0xFFFFFF)),
            "bold": bool(font.get("bold", False)),
            "italic": bool(font.get("italic", False)),
        }
        width = self.state.screen_w
        height = self.state.screen_h
        self._drop_effects()
        self.state.image = self._render_source("text", params, width, height)

    def lua_setfont(self, name: str = "", size: float = 48, *rest: Any) -> None:
        """書体を決める

        引数の数は世代で違う AviUtl1 は ``(名前, サイズ, 装飾, 色, 影色)`` の
        5 つだが、AviUtl2 の配布スクリプトは字間や行間まで渡してくる
        余分は受けて無視する 数が合わないというだけで落とすのは損が大きい
        """
        style = int(_as_float(rest[0])) if len(rest) > 0 else 0
        color = rest[1] if len(rest) > 1 else 0xFFFFFF
        self.state.font = {
            "name": str(name) or "Yu Gothic UI",
            "size": _as_float(size),
            "bold": bool(style & 1),
            "italic": bool(style & 2),
            "color": color,
            # ``obj.getfont`` が返せるように、受けた引数をそのまま覚えておく
            # 装飾や色を作り直すと、AviUtl では往復しても変わらない値が変わる
            "given": (str(name), _as_float(size), *rest),
            "extra": rest[2:],
        }

    def lua_getfont(self) -> Any:
        """いまの書体 ``obj.setfont`` の引数と同じ並びで返す

        AviUtl2 の ``lua.txt`` にある通り 9 つ返す
        ``名前, 大きさ, 装飾, 文字色, 影・縁色, 太字, 斜体, 字間, 行間``
        名前の初期値は**空**（＝既定の書体） 合成フォントの配布エイリアスは
        この名前をそのままプラグインへ渡すので、勝手に既定の書体名を入れると
        AviUtl2 と違う組み方になる

        ``obj.setfont`` で渡された値を覚えておいて返す 作り直すと、
        受け取っていない引数に既定値が入って往復で値が変わる
        """
        given = self.state.font.get("given")
        values: list[Any] = list(given) if isinstance(given, tuple) else ["", 48.0]
        # 足りない分は AviUtl の既定で埋める 短い組を返すと、受け側の
        # ``local a,b,c,d,e,f,g,h = obj.getfont()`` に nil が並ぶ
        defaults: list[Any] = ["", 48.0, 0, 0xFFFFFF, 0x000000, False, False, 0.0, 0.0]
        values.extend(defaults[len(values) :])
        return tuple(values[: len(defaults)])

    # --- 画素 ---

    def lua_getpixel(self, *args: Any) -> Any:
        """1 画素を読む ``kind`` が ``"col"`` なら ``色, 不透明度``

        引数を省くと絵の幅と高さを返す（lua.txt） sigma の 単純図形σ は菱形の角度と
        アクリル矩形の切り出す量をこれで決める 1 画素目の色を返すと、幅が 0xffffff の
        絵として角度を求め、菱形が四角のまま残る

        大きさも色も、先に積んだ効果を掛けた後の絵から読む AviUtl のぼかしは絵を広げる
        """
        # 大きさも obj.w と同じく積んだ効果を掛けた後の物 sigma は 領域拡張 や
        # 縁取り の直後にこれで大きさを読む
        self._settle_effects("obj.getpixel")
        if not args:
            return (self.state.width, self.state.height)
        return self._pixel(*args)

    def _pixel(self, x: Any = 0, y: Any = 0, kind: Any = "col") -> Any:
        image = self.state.image
        column, row = int(_as_float(x)), int(_as_float(y))
        if not (0 <= row < image.shape[0] and 0 <= column < image.shape[1]):
            return (0, 0.0)
        red, green, blue, alpha = (int(v) for v in image[row, column])
        if str(kind) == "rgb":
            return (red, green, blue, alpha / 255.0)
        return ((red << 16) | (green << 8) | blue, alpha / 255.0)

    def lua_putpixel(self, x: int = 0, y: int = 0, *values: Any) -> None:
        # 先に積んだ効果の上へ書く 後で掛けると、書いた画素までぼける
        self._settle_effects("obj.putpixel")
        image = self.state.writable_image()
        column, row = int(_as_float(x)), int(_as_float(y))
        if not (0 <= row < image.shape[0] and 0 <= column < image.shape[1]):
            return
        if len(values) >= 4:
            channels = [int(_as_float(v)) for v in values[:3]]
            alpha = int(_as_float(values[3]) * 255)
        elif values:
            color = int(_as_float(values[0]))
            channels = [(color >> 16) & 0xFF, (color >> 8) & 0xFF, color & 0xFF]
            alpha = int(_as_float(values[1]) * 255) if len(values) > 1 else 255
        else:
            return
        image[row, column] = [*channels, max(0, min(255, alpha))]

    def lua_copypixel(self, dx: int, dy: int, sx: int, sy: int) -> None:
        self._settle_effects("obj.copypixel")
        image = self.state.writable_image()
        target = (int(_as_float(dy)), int(_as_float(dx)))
        origin = (int(_as_float(sy)), int(_as_float(sx)))
        if _inside(image, target) and _inside(image, origin):
            image[target] = image[origin]

    def lua_getpixeldata(self, target: str = "object", order: str = "rgba") -> Any:
        """画像を読む 返すのは ``(データ, 幅, 高さ)``

        仕様書（lua.txt）どおり、データはスクリプトモジュール（DLL）へ渡すための物で、
        Lua からは中身を読めない こちらでも中身の見えない値として渡す
        """
        image = self._pixel_source(str(target))
        if image is None:
            return (None, 0, 0)
        held = _HELD.get()
        if held is not None and not held.fits(image.nbytes):
            self._report.note_missing("obj.getpixeldata（作品の欄の Lua が持てる量を越えた）")
            return (None, 0, 0)
        pixels = image[..., [2, 1, 0, 3]] if str(order).lower() == "bgra" else image
        data = PixelData(pixels.copy(), "bgra" if str(order).lower() == "bgra" else "rgba")
        if held is not None:
            held.hand(data)
        return (data, data.width, data.height)

    def lua_putpixeldata(
        self, target: str = "object", data: Any = None, width: Any = 0, height: Any = 0, *rest: Any
    ) -> None:
        """画像を書く ``obj.getpixeldata`` で受けたデータ（DLL が書き換えた物）を戻す"""
        if not isinstance(data, PixelData):
            self._report.note_missing("obj.putpixeldata（getpixeldata で受けた以外のデータ）")
            return
        w, h = int(_as_float(width)), int(_as_float(height))
        if (w, h) != (data.width, data.height):
            # 大きさを変えて書くと、別の並びとして読むことになり絵が崩れる
            self._report.note_missing("obj.putpixeldata（受けたときと違う大きさ）")
            return
        order = str(rest[0]).lower() if rest else data.order
        pixels = data.pixels[..., [2, 1, 0, 3]] if order == "bgra" else data.pixels
        name = str(target)
        key = _buffer_name(name)
        if key == "obj":
            # 書き戻す絵は getpixeldata で効果を掛け終えた物 残した効果をもう 1 度掛けない
            # オフスクリーン描画の後ろの要求は読む前にも掛けていないので残す
            self._drop_effects(keep_held=True)
            self.state.image = np.ascontiguousarray(pixels.copy())
            self.state.image_shared = False
        elif key == "tmp" or key.startswith("cache:"):
            self.state.buffers[key] = np.ascontiguousarray(pixels.copy())
            # 絵を差し替えたので、前の絵と一緒に持ち運んできた効果は掛けない ただしオフスクリーン
            # 描画の後ろの要求は読む前にも掛けずに持っておいた（:meth:`_settle_buffer`）ので残す
            held = self.state.buffer_effects.get(key, ())
            self._carry(key, held if self.state.settle_limit is not None else ())
        else:
            self._report.note_missing(f'obj.putpixeldata("{name}")')

    def _pixel_source(self, target: str) -> np.ndarray | None:
        key = _buffer_name(target)
        if key == "obj":
            # DLL が受け取るのは効果を掛けた後の絵 掛ける前の絵を渡すと、
            # 書き戻したときに効果ごと消える
            self._settle_effects("obj.getpixeldata")
            return self.state.image
        if key == "tmp" or key.startswith("cache:"):
            # DLL が受け取るのも効果を掛けた後の絵 持ち運んできた効果はここで掛ける
            self._settle_buffer(key, f'obj.getpixeldata("{target}")')
            stored = self.state.buffers.get(key)
            if stored is None:
                self._report.note_missing(f'obj.getpixeldata("{target}")（まだ無いバッファ）')
            return stored
        # フレームバッファ（それまでに描いた画面）は、スクリプトの中からは見えない
        self._report.note_missing(f'obj.getpixeldata("{target}")')
        return None

    def lua_pixeloption(self, *args: Any) -> None:
        del args
        self._report.note_missing("obj.pixeloption")

    # --- 設定と情報 ---

    def lua_setoption(self, name: str = "", *values: Any) -> None:
        key = str(name)
        if key == "blend" and not values:
            # 合成モードを省くと通常（lua.txt の更新履歴） 真を入れると旧形式の 1（加算）に読める
            values = (0,)
        if key == "dst" and values:
            # AviUtl1 の描く先の短い書き方 ``frm`` はフレームバッファ、``tmp`` は仮想バッファで、
            # ``drawtarget`` の ``framebuffer`` ``tempbuffer`` と同じ物（大きさの渡し方も同じ）
            # sigma_lib は仮想バッファへ ``dst`` で描いて形を切り抜き（pizza_cut など）、
            # シーンチェンジのスクリプトは最後に ``frm`` へ戻して描く 読まずにいると
            # 仮想バッファへ描くはずの絵が画面へ出て、切り抜きも効かない
            target = _buffer_name(str(values[0]))
            if target in (FRAMEBUFFER, "tmp"):
                drawtarget = "framebuffer" if target == FRAMEBUFFER else "tempbuffer"
                self.lua_setoption("drawtarget", drawtarget, *values[1:])
                return
        value = values[0] if values else True
        if self._keep is not None:
            # 台本はコルーチンの中で走るので、ここで受けた表や関数はそのコルーチンの状態を指す
            # 走り終えてコルーチンが片付くと、後で中を読んだり手放したりしたときに落ちる
            value = self._keep(value)
        self.state.options[key] = value
        if key == "drawtarget" and values and str(values[0]) == "tempbuffer" and len(values) >= 3:
            # 大きさを渡されたら、その大きさの透明な物で作り直す（仕様書どおり）
            asked = (_as_float(values[1]), _as_float(values[2]))
            if not all(math.isfinite(value) for value in asked):
                self._report.note_missing("obj.setoption（仮想バッファの大きさが数ではない）")
                return
            width = max(1, min(int(asked[0]), MAX_FIGURE_SIZE))
            height = max(1, min(int(asked[1]), MAX_FIGURE_SIZE))
            if (width, height) != (int(asked[0]), int(asked[1])):
                # 大きさはスクリプトが決める そのまま作ると 1 回で数 GB になりうるので
                # 上限で切るが、黙って切ると指定どおりに描けたように見える
                self._report.note_missing(
                    f"obj.setoption（仮想バッファの大きさ {int(asked[0])}x{int(asked[1])} を"
                    f" {width}x{height} に切った）"
                )
            self.state.buffers["tmp"] = np.zeros((height, width, 4), dtype=np.uint8)
            # 作り直した空の仮想バッファに、前の絵と持ち運んだ効果を残さない
            self._carry("tmp", ())
        if key not in ("drawtarget", "blend", "focus_mode", "culling", "billboard", "antialias"):
            # antialias は板の縁をなめらかにするか こちらの板（drawpoly）はいつも同じ描き方で、
            # 本体の 砕け散る(シーンチェンジ) が並べたままの破片で切る所と比べて縁の差は
            # 見えなかった（#593） 数えると 1 コマに破片の数だけ積もる
            self._report.note_missing(f'obj.setoption("{key}")')

    def lua_getoption(self, name: str = "", *args: Any) -> Any:
        del args
        key = str(name)
        if key == "camera_mode":
            return 0
        if key == "gui":
            return False
        return self.state.options.get(key)

    def lua_setanchor(self, name: Any = "", count: Any = 0, *options: Any) -> int:
        """アンカーを編集画面に出す ``obj.setanchor("track", 0, "line")``

        描く絵には何も足さない（lua.txt 「アンカーポイントを表示します」） 変数へ座標を書くのも
        編集画面でアンカーを動かしたときだけで、描くときには変数も値も変えない 記録に残すと、
        sigma の 単純変形σ の 5 本（領域サイズ指定・回転中心・軸指定回転など）が描けているのに
        未対応に数えられる

        返すのはアンカーの数 変数の名前なら渡された数 ``"track"`` や ``"x,y"`` のトラックバーは
        中間点の数だけ点がある物だが、スクリプトから見えるのはいまの時刻の値 1 つだけなので 1
        （``obj.getvalue("track.x", 0, i)`` もいまの値を返す）
        """
        del options
        text = str(name)
        if text == "track" or "," in text:
            return 1
        number = _as_float(count)
        return max(0, int(number)) if math.isfinite(number) else 0

    def lua_getvalue(self, target: str = "", *args: Any) -> Any:
        """設定値を読む ``obj.getvalue("track0")`` など

        AviUtl2 のスクリプトは ``obj.getvalue("track.名前")`` とも書く
        前置きを外して同じものを引く
        """
        del args
        name = str(target)
        if name == "scenechange" and self.state.scenechange is not None:
            return self.state.scenechange
        for candidate in (name, name.split(".", 1)[-1]):
            if candidate in self.state.values:
                return lua_text(self.state.values[candidate], self._report)
            value = self.get(candidate)
            if value is not None and not callable(value):
                return value
        self._report.note_missing(f'obj.getvalue("{name}")')
        return 0.0

    def lua_getpoint(self, *args: Any) -> Any:
        del args
        self._report.note_missing("obj.getpoint")
        return 0

    def lua_getinfo(self, name: str = "", *args: Any) -> Any:
        """環境の情報"""
        del args
        key = str(name)
        state = self.state
        if key == "script_path":
            return ""
        if key == "saving":
            return False
        if key == "image_max":
            return (state.screen_w, state.screen_h)
        if key == "screen_size":
            return (state.screen_w, state.screen_h)
        self._report.note_missing(f'obj.getinfo("{key}")')
        return None

    def lua_getaudio(self, *args: Any) -> Any:
        del args
        self._report.note_missing("obj.getaudio")
        return 0

    def lua_rand(
        self, minimum: int = 0, maximum: int = 1, seed: int | None = None, frame: int | None = None
    ) -> int:
        """同じフレームなら同じ値になる乱数

        毎回ばらつくと、1 フレーム描き直すたびに絵が変わってしまう 種は
        オブジェクトと時間から作る
        """
        low, high = int(_as_float(minimum)), int(_as_float(maximum))
        if low > high:
            low, high = high, low
        base = int(_as_float(seed)) if seed is not None else self.state.index
        step = int(_as_float(frame)) if frame is not None else self.state.frame
        self._random.seed(hash((base, step, low, high)))
        return self._random.randint(low, high)

    def lua_interpolation(self, *args: Any) -> Any:
        """連続した点の間を補間する ``obj.interpolation(t, x0,y0, x1,y1, …)``"""
        if len(args) < 3:
            return 0.0
        position = _as_float(args[0])
        points = [_as_float(value) for value in args[1:]]
        return _catmull_rom(position, points)

    def lua_pixelshader(
        self,
        name: Any = "",
        target: Any = "",
        resources: Any = None,
        constants: Any = None,
        blend: Any = "copy",
        *rest: Any,
    ) -> None:
        """``obj.pixelshader(登録名, 出力先, {資源…}[, {定数…}, 合成, 標本])`` （#593）

        スクリプトの頭の HLSL を GLSL へ移し（:mod:`sashimono.compat.aviutl.hlsl`）、描く側が
        渡した関数で GPU に描かせる 出力先がフレームバッファなら、画面いっぱいの絵として
        描画の列へ積む（こちらは画面へ直に書かず、描く順を合成に任せる作りのため）
        標本の種類（``rest``）は捨てて、端の色を伸ばす線形補間で読む
        """
        del rest
        label = str(name)
        hlsl = self._shaders.get(label)
        if hlsl is None:
            # ``登録名@スクリプト名`` で別のスクリプトのシェーダを借りる形は探さない 本体の台本は
            # 自分の頭に書いた物しか使わず、借りる形の実物を持っていない
            self._shader_failed(f"シェーダ {label} が見つからない")
            return
        if self._run_shader is None:
            self._shader_failed(self._shader_refusal)
            return
        try:
            shader = _translated(hlsl, label)
        except HlslError as exc:
            self._shader_failed(f"HLSL を移せない: {exc}")
            return
        names = (
            [str(item) for item in _table_items(resources)]
            if _is_table(resources)
            else ([str(resources)] if resources is not None else [])
        )
        images: list[np.ndarray] = []
        for resource in names:
            image = self._shader_resource(resource)
            if image is None:
                self._shader_failed(f'資源 "{resource}" を読めない')
                return
            images.append(image)
        destination = _buffer_name(str(target))
        if self._shader_target_size(destination) is None:
            self._shader_failed(f'出力先 "{target}"')
            return
        if (
            destination.startswith("cache:")
            and destination not in self.state.buffers
            and len(self.state.buffers) >= MAX_BUFFERS
        ):
            # 名前は台本が決める 毎回違う名前へ描かれると画面 1 枚ぶんずつ溜まる
            # （:meth:`lua_copybuffer` と同じ上限） GPU に描かせる前に断る
            self._shader_failed("バッファの数が上限を超えた")
            return
        mode = str(blend or "copy")
        if mode != "copy" and not self._settle_target(destination):
            # 重ねる先に積んだ効果を先に掛けられない 掛ける前の絵へ重ねて効果を捨てると、
            # 積んだぼかしが黙って消える 効果は残し、描いた物は捨てて数える
            self._shader_failed("重ねる先の効果を先に掛けられない")
            return
        # 大きさは重ねる先の効果を掛けた後に取る 先に取ると、大きさを広げるぼかしを積んだ
        # 先へ古い大きさで描き、重ねるときに形が合わず下の絵を捨てる
        size = self._shader_target_size(destination)
        if size is None:  # pragma: no cover - 上で確かめた出力先は消えない
            self._shader_failed(f'出力先 "{target}"')
            return
        numbers = _table_values(constants) if _is_table(constants) else []
        try:
            result = self._run_shader(shader, images, size, numbers)
        except Exception as exc:  # 移した GLSL が通らない 描画ごと止めずに数えて残す
            told = str(exc) if isinstance(exc, HlslError) else type(exc).__name__
            self._shader_failed(f"GLSL が通らない: {told}")
            return
        self._put_shader_result(destination, result, mode)
        self.shader_trace.append(SHADER_GPU)

    def _shader_failed(self, reason: str) -> None:
        """``obj.pixelshader`` を描かずに飛ばしたことを数え、呼ぶ側へ伝える印を立てる

        シェーダだけで描く台本は、飛ばすと何も描かない台本と見分けが付かない シーンチェンジで
        それを通すと区間の頭から後の場面になるので、失敗として切り替え方どおりに描き直してもらう
        （:class:`~sashimono.engine.render.scripts.ScriptStage`） 走らせない設定・定義が無い・
        HLSL を移せない・GLSL が通らないなど、描くはずの物を描けなかった所はどれもここを通る
        """
        self._report.note_missing(f"obj.pixelshader（{reason}）")
        self.shader_refused = True
        self.shader_trace.append(SHADER_FALLBACK)

    def _settle_target(self, destination: str) -> bool:
        """``obj.pixelshader`` の重ねる先に積んだ効果を先に掛ける 残らなければ真

        重ねる（``draw`` ``add`` ``mask``）先の絵は、積んだ効果を掛けた後の物でなければ
        ならない 資源に同じ絵を入れたときだけ掛けていて、入れないと掛ける前の絵へ重ねていた
        """
        if destination == "obj":
            return self._settle_effects("obj.pixelshader")
        if destination in self.state.buffers:
            self._settle_buffer(destination, "obj.pixelshader")
            return not self.state.buffer_effects.get(destination)
        return True

    def _shader_resource(self, name: str) -> np.ndarray | None:
        """``obj.pixelshader`` の資源の絵（ストレートの RGBA） 読めなければ ``None``

        積んだ効果を掛けられなければ読めない物とする 掛ける前の絵をシェーダへ渡すと、
        出力を入れる所で効果を捨てる（:meth:`_put_shader_result`）ので、積んだぼかしが黙って消える
        """
        state = self.state
        buffer = _buffer_name(name)
        if buffer == "obj":
            return state.image if self._settle_effects("obj.pixelshader") else None
        if buffer == FRAMEBUFFER:
            if state.draws:
                # こちらは描いた物を後でまとめて合成するので、この時点の画面には後の場面しか無い
                self._report.note_missing("obj.pixelshader（描いた後のフレームバッファを読む）")
            return state.framebuffer() if state.framebuffer is not None else None
        if buffer == "tmp":
            image = self._tempbuffer()
            return None if state.buffer_effects.get("tmp") else image
        stored = state.buffers.get(buffer)
        if stored is not None:
            self._settle_buffer(buffer, "obj.pixelshader")
            if state.buffer_effects.get(buffer):
                return None
            return state.buffers.get(buffer)
        return None

    def _shader_target_size(self, destination: str) -> tuple[int, int] | None:
        """出力先の大きさ（幅, 高さ） 名前の付いたバッファがまだ無ければ画面の大きさ"""
        state = self.state
        if destination == FRAMEBUFFER:
            return state.screen_w, state.screen_h
        if destination == "obj":
            return state.width, state.height
        if destination == "tmp":
            image = self._tempbuffer()
            return image.shape[1], image.shape[0]
        if destination.startswith("cache:") or destination in state.buffers:
            stored = state.buffers.get(destination)
            if stored is None:
                return state.screen_w, state.screen_h
            return stored.shape[1], stored.shape[0]
        return None

    def _put_shader_result(self, destination: str, result: np.ndarray, blend: str) -> None:
        """描いた絵を出力先へ 合成は lua.txt の ``copy`` ``draw`` ``add`` ``mask``"""
        state = self.state
        if destination == FRAMEBUFFER:
            if blend not in ("draw", "copy"):
                self._report.note_missing(f'obj.pixelshader（フレームバッファへの合成 "{blend}"）')
            if blend == "copy":
                # 下を消して書き換える物 こちらは下の絵を消せないので重ねて描く
                self._report.note_missing('obj.pixelshader（フレームバッファへの "copy"）')
            state.draws.append(DrawCall(image=result))
            return
        current = state.image if destination == "obj" else state.buffers.get(destination)
        merged = _shader_blend(current, result, blend, self._report)
        if destination == "obj":
            self._drop_effects()
            state.image = merged
            state.image_shared = False
        else:
            state.buffers[destination] = merged
            self._carry(destination, ())

    def lua_computeshader(self, *args: Any) -> None:
        del args
        self._report.note_missing("obj.computeshader")

    def lua_module(self, name: str = "", *args: Any) -> Any:
        """``obj.module`` — 共通処理のファイルを読む

        配布スクリプトは処理を ``.mod2`` へ切り出していることが多い 読めないと
        本体の 1 行目で落ちるので、ここが通ることの意味は大きい
        """
        del args
        if self._load_script_module is None:
            self._report.note_missing("obj.module")
            return None
        return self._load_script_module(str(name))

    def lua_multiobject(self, *args: Any) -> None:
        del args
        self._report.note_missing("obj.multiobject")


#: ``obj.load("figure")`` の一辺の上限（画素） AviUtl の既定の最大画像サイズより大きい
MAX_FIGURE_SIZE = 4096

#: 名前付きバッファの数の上限 AviUtl の配布スクリプトが使うのは tmp と数個の cache だけ
MAX_BUFFERS = 16

#: 作品の欄の Lua が 1 回の実行で ``obj.getpixeldata`` から持てる画素の量（バイト）
#: 4K の絵（約 32 MiB）で 8 枚 欄の Lua は DLL を呼べないので、使う所は書き戻しだけ
MAX_HANDED_PIXEL_BYTES = 256 * 1024 * 1024

#: 1 つのクリップの 1 つのフレームで、作品の欄の Lua 全部が積める描画の数
#: 同じ絵を何度描いても絵の量（:data:`MAX_HANDED_PIXEL_BYTES`）は 1 度しか数えないが、描画は
#: 1 回ごとに記録に残り、描く側が 1 つずつ絵を送って描く 命令数の上限は実行ごとに掛かるので、
#: 欄を並べると描く側の仕事を幾らでも積めた 粒を散らす台本でも 1 コマに数千ほど
MAX_FIELD_LUA_DRAWS = 20_000


@dataclass(slots=True)
class _HeldPixels:
    """作品の欄の Lua が持つ絵の量（:func:`holding_pixels`）

    数えるのは、走り終えても残る絵（描画の記録の絵と ``obj.getpixeldata`` の置き場）
    名前付きのバッファは数に上限（:data:`MAX_BUFFERS`）があるので数えない
    """

    limit: int
    used: int = 0
    #: 積んだ描画の数（:data:`MAX_FIELD_LUA_DRAWS`）
    draws: int = 0
    #: 数えた絵（同じ絵を何度も描いた物は 1 度だけ数える） 絵を持っておくのは、外すまでに
    #: 絵が消えて同じ番号（``id``）の別の絵が来たときに、数え済みと見誤らないため
    seen: dict[int, np.ndarray] = field(default_factory=dict)
    #: 走り終えたら中身を空にする置き場
    handed: list[PixelData] = field(default_factory=list)

    def fits(self, size: int) -> bool:
        return self.used + size <= self.limit

    def take(self, image: np.ndarray) -> bool:
        """``image`` を持つ分に数える 上限を越えるなら数えずに偽"""
        if id(image) in self.seen:
            return True
        if not self.fits(image.nbytes):
            return False
        self.seen[id(image)] = image
        self.used += image.nbytes
        return True

    def hand(self, data: PixelData) -> None:
        self.seen[id(data.pixels)] = data.pixels
        self.used += data.pixels.nbytes
        self.handed.append(data)

    def empty_handed(self) -> None:
        """置き場の中身を空にして、その分を持つ量から外す

        外さないと、同じフレームの次の欄の Lua が、もう持っていない絵の分だけ持てなくなる
        """
        for data in self.handed:
            if self.seen.pop(id(data.pixels), None) is not None:
                self.used -= data.pixels.nbytes
            data.pixels = np.zeros((0, 0, 4), dtype=np.uint8)
        self.handed.clear()


#: いま走っている作品の欄の Lua の実行が持つ絵の量 欄の Lua の実行の外では ``None``
_HELD: ContextVar[_HeldPixels | None] = ContextVar("held_pixels", default=None)

#: :func:`sharing_pixels` の中で、欄の Lua の実行どうしが分け合う持てる絵の量
_SHARED: ContextVar[_HeldPixels | None] = ContextVar("shared_pixels", default=None)


@contextmanager
def sharing_pixels() -> Iterator[None]:
    """この中で走る作品の欄の Lua の実行すべてで、持てる絵の量を 1 つにする

    1 つのクリップの 1 つのフレームを描く間（効果の欄に積んだ欄の Lua を順に走らせる間）を
    囲む 欄の Lua の描画は走り終えても記録に残って次の欄へ渡るので、実行ごとに数え直すと、
    欄を並べた数だけ上限を越えて絵を持てる

    止まった欄の描画を記録から戻したときは :func:`release_pixels` で外す
    配布スクリプトの実行は数えない（:func:`holding_pixels` に入らない）
    """
    token = _SHARED.set(_HeldPixels(MAX_HANDED_PIXEL_BYTES))
    try:
        yield
    finally:
        _SHARED.reset(token)


def release_pixels(
    dropped: Iterable[np.ndarray], kept: Iterable[np.ndarray], draws: int = 0
) -> None:
    """止まった欄の Lua を戻して記録から外した描画の絵 ``dropped`` を、持つ量から外す

    外さないと、もう持っていない絵の分で同じフレームの後ろの欄の描画を断る 外すのは、
    戻した後の ``obj`` が持つ絵 ``kept``（記録の絵・いまの絵・バッファ）のどれでもなく、
    数えたときと同じ物の時だけ 戻した後もどこかで持つ絵を外すと、持つ量を少なく見誤り、
    上限を越えて溜められる :func:`sharing_pixels` の外では何もしない
    ``draws`` は記録から外した描画の数 描画の数の上限（:data:`MAX_FIELD_LUA_DRAWS`）から外す
    """
    shared = _SHARED.get()
    if shared is None:
        return
    shared.draws = max(0, shared.draws - draws)
    keep = {id(image) for image in kept}
    for image in dropped:
        if id(image) in keep or shared.seen.get(id(image)) is not image:
            continue
        del shared.seen[id(image)]
        shared.used -= image.nbytes


@contextmanager
def holding_pixels(active: bool = True) -> Iterator[None]:
    """この中を作品の欄の Lua の実行 1 回として、持てる絵の量を数え、終わりに置き場を空にする

    数えるのは ``obj`` ではなく実行 配布スクリプトが ``obj.setoption`` に置いた
    ``obj.getpixeldata`` や ``obj.draw`` を欄の Lua が呼んでも、いま走っている欄の Lua の
    実行の分に入り、走り終えたら同じく空になる 置き場を空にするのは、``obj.setoption`` に
    入れて持ち越すと描くたびに絵の写しが溜まるため（Lua のメモリの上限は Python の配列を
    数えない） 欄の Lua は DLL を呼べないので、走り終えた後に中身を使う所は無い

    :func:`sharing_pixels` の中では、その量を前の実行から引き継ぐ（描画の分は残し、空にした
    置き場の分だけ外す）
    """
    # 欄の Lua の実行の中から入り直したときは外の実行の分に入れる 入り直しで新しく数え始めると
    # 上限を逃れられ、終わりに外の実行がまだ使う置き場まで空にする
    if not active or _HELD.get() is not None:
        yield
        return
    held = _SHARED.get() or _HeldPixels(MAX_HANDED_PIXEL_BYTES)
    token = _HELD.set(held)
    try:
        yield
    finally:
        _HELD.reset(token)
        held.empty_handed()


#: 1 回の実行で積んだ効果を焼き込む回数の上限（:meth:`ObjApi._settle_effects`）
#: 実物の配布物は 1 つの処理で数回（sigma の 縁取り → 写す → 単色化 → 写す など）
MAX_BAKES = 64

#: 焼き込まずに積んでおける効果の数の上限（:meth:`ObjApi.lua_effect`） 1 つずつ描くときの
#: GPU のパスになる 実物の配布物が 1 度に積むのは数個（sigma の 単色化 → ぼかし など）
MAX_STACKED_EFFECTS = 32

#: ``obj.drawpoly`` の表の形のうち、四隅の数をそのまま並べた表の長さ（法線なし・あり）
#: lua.txt の ``obj.drawpoly({table}[,alpha])`` 色を並べた形（28 と 40）はまだ描かない
_FLAT_POLY_WIDTHS = (20, 32)

#: フレームバッファ（それまでに下へ重ねた画面）のバッファ名 lua.txt の ``frm``
FRAMEBUFFER = "frm"


#: それまでに積んだ効果を絵へ焼き込むフィルタの名前
OFFSCREEN_EFFECT = "オフスクリーン描画"

#: 絵の大きさをその場で変えるフィルタの名前（:meth:`ObjApi._resize`）
RESIZE_EFFECT = "リサイズ"

#: その場で絵を切るフィルタの名前（:meth:`ObjApi._clip`）
CLIP_EFFECT = "クリッピング"

#: その場で絵を広げるフィルタの名前（:meth:`ObjApi._expand`）
EXPAND_EFFECT = "領域拡張"

#: サイズ固定 を先に掛ける段で扱うフィルタの名前と項目（:meth:`ObjApi._bake`）
BLUR_EFFECT = "ぼかし"
FIXED_SIZE = "サイズ固定"
#: 先に掛ける段でいつも大きさを保つぼかし（:func:`_is_fixed_blur`）
LENS_BLUR_EFFECT = "レンズブラー"

#: 透明度反転 をその場で掛けるフィルタの名前（:meth:`ObjApi._invert`）
INVERT_EFFECT = "反転"

#: 透明度反転 と一緒にその場で掛けられる 反転 の項目 輝度反転・色相反転 は写していない
_INVERT_ITEMS = frozenset({"透明度反転", "上下反転", "左右反転"})

#: ``obj.setoption("blend")`` の旧スクリプトファイル形式の数（lua.txt の並び順）
_BLEND_NUMBERS = (
    "none",
    "add",
    "sub",
    "mul",
    "screen",
    "overlay",
    "light",
    "dark",
    "brightness",
    "chroma",
    "shadow",
    "light_dark",
    "diff",
)
#: ``obj.load("figure")`` の線の太さがこれ以上なら塗りつぶし 図形オブジェクトの読み込み
#: （:mod:`sashimono.compat.aviutl.mapping`）と同じ決まり AviUtl2 の既定値がこの値
FILLED_LINE = 4000.0


def clip_state(
    state: ObjectState, sides: tuple[int, int, int, int], *, recentre: bool = False
) -> None:
    """絵を 上・下・左・右 の画素だけ切って小さくする（AviUtl の クリッピング）

    ``recentre`` が偽なら、残った所は元の場所に留まる（切って真ん中がずれた分だけ位置と
    回転の中心を戻す） スクリプトの ``obj.effect("クリッピング")``（:meth:`ObjApi._clip`）と、作品の
    欄の Lua の前に置いた クリッピング を焼き込むとき（:mod:`sashimono.engine.render.scripts`）
    が使う
    """
    top, bottom, left, right = sides
    height, width = state.image.shape[:2]
    if top + bottom >= height or left + right >= width:
        # 全部切った AviUtl でも何も描かれない 0 画素の絵は作れないので透明な 1 画素
        state.image = np.zeros((1, 1, 4), dtype=np.uint8)
    else:
        # 切り口だけを見る形のままだと、元の絵（描画の記録やバッファと共有している
        # ことがある）と画素を分け合い、後の putpixel が記録済みの絵まで書き換える
        state.image = state.image[top : height - bottom, left : width - right].copy()
    state.image_shared = False
    if not recentre:
        shift_x, shift_y = (left - right) / 2.0, (top - bottom) / 2.0
        state.ox += shift_x
        state.oy += shift_y
        state.cx -= shift_x
        state.cy -= shift_y


def _is_fixed_blur(request: EffectRequest) -> bool:
    """絵の大きさを変えないぼかしか ``サイズ固定`` の付いた ぼかし と、レンズブラー

    レンズブラー を広げないとしたのは AviUtl1 で測った物ではなく、sigma の 磨りガラス矩形 の
    書き方から読んだ物 ぼかし には サイズ固定 を付け、レンズブラー には付けずに、どちらも
    広がりの分だけ大きく切り出してから同じ量を クリッピング で落とす レンズブラー が
    広げるなら、板が四方にぼかしの範囲だけ大きく残る
    """
    if request.original == LENS_BLUR_EFFECT:
        return True
    return request.original == BLUR_EFFECT and bool(_as_float(request.params.get(FIXED_SIZE, 0.0)))


def bake_segment(
    image: np.ndarray,
    requests: tuple[EffectRequest, ...],
    apply: Callable[[np.ndarray, tuple[EffectRequest, ...]], np.ndarray | None],
) -> np.ndarray | None:
    """:func:`first_segment` で区切った 1 つ分を ``image`` へ掛ける 掛けられなければ ``None``

    最後が大きさを変えないぼかし（サイズ固定・レンズブラー）なら、掛けた後に元の大きさへ
    切り戻す 掛ける所ごとに持つと、焼き込む道によってだけ絵の幅が変わり、後ろの Lua が
    読む ``obj.w`` や置き場所が食い違う
    """
    fixed = _is_fixed_blur(requests[-1])
    if fixed:
        # サイズ固定 はここで扱う 写す先の ぼかし へ渡すと、扱えた物まで未対応と記録される
        last = requests[-1]
        kept = {name: value for name, value in last.params.items() if name != FIXED_SIZE}
        requests = (replace(last, params=kept),)
    baked = apply(image, requests)
    if baked is not None and fixed:
        baked = _centre_crop(baked, image.shape[0], image.shape[1])
    return baked


def first_segment(requests: list[EffectRequest]) -> int:
    """積んだ効果のうち、まとめて 1 回で掛ける頭の数

    サイズ固定 のぼかしの前で切り、それ自体は 1 つで掛ける
    """
    for index, request in enumerate(requests):
        if _is_fixed_blur(request):
            return index if index else 1
    return len(requests)


def _centre_crop(image: np.ndarray, height: int, width: int) -> np.ndarray:
    """真ん中を ``width`` x ``height`` だけ残す 掛ける側は広がった分を上下・左右同じ幅で返す"""
    top = (image.shape[0] - height) // 2
    left = (image.shape[1] - width) // 2
    if top <= 0 and left <= 0:
        return image
    top, left = max(0, top), max(0, left)
    return np.ascontiguousarray(image[top : top + height, left : left + width])


def _inverts_alpha(params: dict[str, float | str]) -> bool:
    """``obj.effect("反転", …)`` がその場で掛けられる形か 透明度反転 が真で、ほかは裏返しだけ"""
    return bool(_as_float(params.get("透明度反転", 0.0))) and set(params) <= _INVERT_ITEMS


def _blend_mode(value: Any) -> str:
    """``obj.setoption("blend", 値)`` の値を lua.txt の名前へ 数は旧形式の並び"""
    if isinstance(value, str) and not value.strip().lstrip("-").isdigit():
        return value.strip().lower() or "none"
    raw = _as_float(value)
    if not math.isfinite(raw):
        # int(NaN) や int(無限大) は例外になり、描画ごと止まる 写していない名前として記録させる
        return str(raw)
    number = int(raw)
    return _BLEND_NUMBERS[number] if 0 <= number < len(_BLEND_NUMBERS) else str(number)


def _is_table(value: Any) -> bool:
    """Lua の表か Lua から来た値は、表なら ``items`` を持つ"""
    return not isinstance(value, str | bytes) and callable(getattr(value, "items", None))


def _table_items(table: Any) -> list[Any]:
    """配列として並んだ中身（1 から途切れずに続く所）"""
    items: list[Any] = []
    index = 1
    while True:
        value = table[index] if _has(table, index) else None
        if value is None:
            return items
        items.append(value)
        index += 1


def _has(table: Any, key: Any) -> bool:
    try:
        return table[key] is not None
    except (KeyError, IndexError, TypeError):
        return False


def _table_values(value: Any) -> list[float]:
    if not _is_table(value):
        return []
    return [_as_float(item) for item in _table_items(value)]


def _replaces_fill(last: EffectRequest, original: str, params: dict[str, float | str]) -> bool:
    """続けて積んだ 単色化 が、前の 単色化 を差し替えてよいか

    明るさを保つ（AviUtl2 の既定）強さ 100 の 単色化 を続けて掛けると、AviUtl2 は前の色を
    残さず後の色だけで塗る AviUtl2 に描かせて確かめた（#593 灰色の階調に 黒→赤→灰色 を
    掛けると黒のまま 後の物だけとの差 0.00〜0.14） こちらの塗りは明るさを 0〜1 で切るので、
    順に掛けると前の色で上がった明るさが残り、差が 3.6〜24.9 になる 差し替えないと AviUtl2 と
    違う絵になる 強さを下げた物や明るさを保たない物は前の色が混ざるので差し替えない
    """
    if original != "単色化" or last.original != "単色化":
        return False
    return all(_full_fill(values) for values in (last.params, params))


def _full_fill(params: dict[str, float | str]) -> bool:
    """強さ 100 で明るさを保つ 単色化 か（渡さなかった項目は AviUtl2 の既定）"""
    strength = params.get("強さ", 100)
    keep = params.get("輝度を保持する", 1)
    try:
        return float(strength) >= 100.0 and float(keep) != 0.0
    except ValueError:
        return False


def _translated(hlsl: str, entry: str) -> PixelShader:
    """HLSL を GLSL へ 同じ本文は 1 度だけ移す"""
    key = (hlsl, entry)
    found = _TRANSLATED.get(key)
    if found is None:
        found = translate_pixel_shader(hlsl, entry)
        if len(_TRANSLATED) >= 64:
            _TRANSLATED.clear()
        _TRANSLATED[key] = found
    return found


#: 移した GLSL（:func:`_translated`）
_TRANSLATED: dict[tuple[str, str], PixelShader] = {}


def _shader_blend(
    current: np.ndarray | None, result: np.ndarray, blend: str, report: CompatibilityReport
) -> np.ndarray:
    """``obj.pixelshader`` の結果を出力先へ重ねる 大きさは出力先に合わせて描いてある"""
    if current is None or current.shape != result.shape or blend == "copy":
        if blend not in ("copy", "draw", "add", "mask"):
            report.note_missing(f'obj.pixelshader（合成 "{blend}"）')
        return result
    if blend == "mask":
        out = current.copy()
        out[..., 3] = np.rint(
            current[..., 3].astype(np.float32) * result[..., 3].astype(np.float32) / 255.0
        ).astype(np.uint8)
        return out
    top = result.astype(np.float32) / 255.0
    bottom = current.astype(np.float32) / 255.0
    top_rgb = top[..., :3] * top[..., 3:4]
    bottom_rgb = bottom[..., :3] * bottom[..., 3:4]
    if blend == "add":
        rgb = np.clip(top_rgb + bottom_rgb, 0.0, 1.0)
        alpha = np.clip(top[..., 3:4] + bottom[..., 3:4], 0.0, 1.0)
    else:
        if blend != "draw":
            report.note_missing(f'obj.pixelshader（合成 "{blend}"）')
        rgb = top_rgb + bottom_rgb * (1.0 - top[..., 3:4])
        alpha = top[..., 3:4] + bottom[..., 3:4] * (1.0 - top[..., 3:4])
    safe = np.where(alpha > 0, alpha, 1.0)
    out = np.concatenate([np.where(alpha > 0, rgb / safe, 0.0), alpha], axis=2)
    merged: np.ndarray = np.rint(np.clip(out, 0.0, 1.0) * 255.0).astype(np.uint8)
    return merged


def _buffer_name(name: str) -> str:
    """バッファ名を揃える

    AviUtl は同じものを ``obj`` とも ``object`` とも呼ぶ 綴りの違いだけで
    「バッファが無い」と言われても直しようがない
    """
    cleaned = name.strip().lower()
    if cleaned in ("", "obj", "object"):
        return "obj"
    if cleaned in ("tmp", "temp", "tempbuffer"):
        return "tmp"
    if cleaned == "framebuffer":
        # AviUtl2 の綴り（lua.txt の ``getpixeldata`` など） ``frm`` と同じ物
        return FRAMEBUFFER
    return cleaned


def _inside(image: np.ndarray, position: tuple[int, int]) -> bool:
    row, column = position
    return bool(0 <= row < image.shape[0] and 0 <= column < image.shape[1])


def _finite(value: float | str | None, default: float) -> float:
    """積んだ要求の数の値 数でない・有限でない物は ``default``"""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    number = float(value)
    return number if math.isfinite(number) else default


def _same_parity(canvas: int, figure: int) -> int:
    """図形を真ん中に描く絵の大きさ 図形と偶奇をそろえる

    偶奇が違うと図形の端が画素の真ん中に来て、縁が半透明ににじむ 1 画素の四角
    （sigma の 矩形 がリサイズで広げる元）は 4 画素に 1/4 ずつ散って、どこも不透明にならない
    """
    return canvas + (canvas - figure) % 2


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_param(value: Any) -> float | str:
    if isinstance(value, str):
        return value
    return _as_float(value)


def _color_of(value: Any) -> tuple[float, float, float, float]:
    """AviUtl の ``0xRRGGBB`` を 0..1 の組へ"""
    number = int(_as_float(value))
    return (
        ((number >> 16) & 0xFF) / 255.0,
        ((number >> 8) & 0xFF) / 255.0,
        (number & 0xFF) / 255.0,
        1.0,
    )


def _catmull_rom(position: float, points: list[float]) -> float:
    """点の並びを滑らかに繋いだ曲線の値

    AviUtl の ``obj.interpolation`` は座標の組を受け取るが、ここでは 1 次元の
    値の並びとして扱う 移動の軌跡を作るのに使われるのが主で、その用途では
    軸ごとに呼ばれる
    """
    if not points:
        return 0.0
    if len(points) == 1:
        return points[0]

    span = len(points) - 1
    scaled = min(max(position, 0.0), 1.0) * span
    index = min(int(scaled), span - 1)
    t = scaled - index

    p0 = points[max(0, index - 1)]
    p1 = points[index]
    p2 = points[index + 1]
    p3 = points[min(span, index + 2)]
    return 0.5 * (
        (2 * p1)
        + (-p0 + p2) * t
        + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t * t
        + (-p0 + 3 * p1 - 3 * p2 + p3) * t * t * t
    )


def rgb_to_number(red: float, green: float, blue: float) -> int:
    """``RGB()`` の実体"""
    return (
        (int(min(max(red, 0), 255)) << 16)
        | (int(min(max(green, 0), 255)) << 8)
        | int(min(max(blue, 0), 255))
    )


def hsv_to_number(hue: float, saturation: float, value: float) -> int:
    """``HSV()`` の実体 AviUtl と同じで H は 0..360、S と V は 0..255"""
    h = (float(hue) % 360.0) / 60.0
    s = min(max(float(saturation), 0.0), 255.0) / 255.0
    v = min(max(float(value), 0.0), 255.0)
    if s <= 0.0:
        level = int(v)
        return rgb_to_number(level, level, level)

    sector = math.floor(h)
    fraction = h - sector
    p = v * (1.0 - s)
    q = v * (1.0 - s * fraction)
    t = v * (1.0 - s * (1.0 - fraction))
    table = [(v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q)]
    red, green, blue = table[sector % 6]
    return rgb_to_number(red, green, blue)
