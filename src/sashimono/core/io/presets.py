"""プリセット クリップの見た目を名前付きで保存し、ほかのクリップへ当てる

保存するのはクリップの見た目ひとそろい（#275）

* 足したエフェクトの列（場面切り替えの後の場面の列も） 1 つのエフェクトだけでなく
  列ごと持つのは、見た目のほとんどが複数のエフェクトの組み合わせでできているため
  （縁取り + 影 + グロー、など）
* テキストや図形の中身（文字・色・大きさ・縁取り・影など）
* 最初から持つ欄（描画・音声）の値と、不透明度・合成モード・下で切り抜く
* 保存したクリップの長さ 当てる先の長さへキーフレームを伸び縮みさせるのに使う

エイリアス（:mod:`sashimono.core.io.aliases`）は「クリップを置き直す」物、プリセットは
「いまあるクリップに当てる」物 当て方（文字や位置を当てるか）は
:mod:`sashimono.core.commands.preset` が決める

プロジェクトファイルと同じ JSON の形を使う 前の版のプリセット（エフェクトの列だけ）は
項目を足しただけなので、そのまま読めて当てられる
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from sashimono.core import userdirs
from sashimono.core.io.atomic import write_atomic
from sashimono.core.io.serialize import (
    BROKEN_VALUE_ERRORS,
    NEWER_FIELDS,
    NEWER_KINDS,
    NEWER_MANNERS,
    ProjectFileError,
    effect_from_json,
    effect_to_json,
    json_text,
    source_from_json,
    source_to_json,
)
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    ParamValue,
    uses_gradient,
)

__all__ = [
    "FORMAT_NAME",
    "LEGACY_FORMAT_NAMES",
    "LEGACY_SUFFIXES",
    "SUFFIX",
    "TRASH_FOLDER",
    "Preset",
    "PresetStore",
    "clip_values_for",
    "default_preset_root",
]

FORMAT_NAME = "sashimono-preset"
#: 読める一番新しい版 2 でテキストの縁取りの層（中身の ``strokes`` #272）を足した
#: 版 1 の本体は知らない項目を捨てて読むので、層を持つプリセットを版 1 のまま書くと、
#: 前の版では縁が 1 本も無い見た目を黙って当てる（層へ移した字は前からの縁の太さが 0）
#: 層を持つプリセットだけを版 2 で書き、前の版には「新しい形式」で読ませない
#: 層を持たないプリセットは版 1 のまま書く 前の版でも今までどおり読める（#288 の決まり）
#: 版 3 で塗り・影・縁取りの層の色のグラデーション（#312）を足した 版 2 までの本体は
#: 項目を知らずに単色で当てるので、グラデーションを使う物だけを版 3 で書き、前の版には
#: 「新しい形式」で読ませない 使わない物は前と同じ版（層があれば 2、無ければ 1）で書く
#: 図形の塗りのグラデーションと、エフェクト（グラデーション・模様で塗る）の色のバーの並び
#: （#364）も同じ理由で版 3 で書く
#: 版 4 でエフェクトの効き方の欄（``manner`` #597 #598 #602）を足した 0.2.9 までの本体は
#: 欄を知らずに捨て、AviUtl2 と同じ効き方のグローやノイズを標準の効き方で黙って当てる
#: 標準でない効き方を選んだエフェクトを持つ物だけ版 4 で書く 版 3 は 0.2.9 が書いたので足さない
#: 同じ版 4 で点滅・振動・震える・砕け散る・リール回転・エッジ抽出の効き方と
#: 粒子化（#600 #604）も足した
#: 同じ 4 で四隅の変形の AviUtl2 の読み方と、反転の 透明度を反転（``alpha``）、ライトなど
#: 5 つの種類と輝度キーの効き方（#594）も足した
#: 版 5 でカラーキー・極座標・レンズブラーの効き方（#599 #601）と、極座標の拡大率と回転、
#: モーションブラー（#603）を足した 版 4 を読む本体もこれらの欄と種類を知らずに捨て、前の
#: 描き方で黙って当てる 同じ版 4 のまま書くと、その本体は断らずに読んでしまう
#: 同じ版 5 でカメラ制御と、変形の Z・中心 Z・AviUtl2 と同じ傾ける順（#592）も足した
#: 同じ版 5 で風景の生成物・周辺ボケ光量と、部分フィルタの縦の境目のぼかし（#595）も足した
#: 版 4 を読む本体は、風景を描かず、周辺ボケ光量を掛けず、縦のぼかしを横と同じ幅で黙って当てる
#: 使った物だけ版 5 で書き、ほかは今までの版のまま（作品の版 12 と同じ物）
FORMAT_VERSION = 5
#: グロー・ノイズ・色ずれ・点滅・振動・砕け散る・登場などの効き方と粒子化、#594 の種類と
#: 四隅の変形と反転（版 4 で足した物）だけを使うプリセットを書く版
_MANNER_VERSION = 4
#: グラデーションを使う（効き方は標準の）プリセットを書く版
_GRADIENT_VERSION = 3
#: 縁取りの層を持つ（グラデーションは使わない）プリセットを書く版
_LAYERED_VERSION = 2
#: 縁取りの層もグラデーションも持たないプリセットを書く版
_PLAIN_VERSION = 1
SUFFIX = ".smep"

#: 読むときだけ受け付ける、昔の名前と拡張子 書くときは常に新しい名前で書く
#: プリセットは作り直せない物なので、改名前に保存したものが一覧から消えると、
#: 本人には「プリセットが全部消えた」に見える
# 旧名を残す: ここから（名前の一括置換でも書き換えない 古い版のファイルを読むのに要る）
LEGACY_FORMAT_NAMES = ("kumiki-preset", "novaedit-preset")
LEGACY_SUFFIXES = (".kmkp", ".nvpreset")
# 旧名を残す: ここまで

#: 置き場の中のごみ箱 管理の画面（#276）で消した物をここへ移し、戻せるようにする
#: 置き場の中に置くのは、置き場を別の所へ移したり試験で差し替えたりしても、ごみ箱が
#: 一緒に付いて行くため 点で始まる名前は分類の名前に使えない（:func:`_safe_name` が外す）
TRASH_FOLDER = ".trash"

#: ファイル名に使えない文字 Windows の制限に合わせる
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


#: 場面切り替えの中身の種類 ``core.commands.fixed`` と同じ値（読み書きの層から命令の層を読まない）
_TRANSITION = "transition"


def clip_values_for(clip: Clip, *, picture: bool) -> frozenset[str]:
    """``clip`` が読む、クリップ自身の値（不透明度・合成モード・切り抜き）の名前

    設定パネルの描画の組が出す物と同じ 読まない値を保存すると、既定のままの値が
    見た目の一部として残り、当てた先の値を上書きする（#275）
    * 絵を描かないクリップと場面切り替えはどれも読まない
    * フィルタとグループ制御は不透明度だけ（フィルタは掛ける前と後の混ぜ具合、グループ制御は
      受け持つクリップへ掛ける） 合成モードと切り抜きは描き方の道に無い
    """
    if not picture or (clip.source is not None and clip.source.kind == _TRANSITION):
        return frozenset()
    if clip.is_filter or clip.controls_others:
        return frozenset({"opacity"})
    return frozenset({"opacity", "blend_mode", "clip_to_below"})


#: クリップ自身の値を書くときの入れ物の種類 書き方はテキストの中身と同じ ``params`` の辞書
#: 不透明度はキーフレームを持つ動く値なので、エフェクトの値と同じ書き方にそろえる
_CLIP_VALUES = "clip"


@dataclass(frozen=True, slots=True)
class Preset:
    """名前付きの見た目 :meth:`capture` でクリップから作る"""

    name: str
    #: 足したエフェクトの列（最初から持つ欄は :attr:`fixed` に分けて持つ）
    effects: tuple[Effect, ...] = ()
    #: テキストや図形のプリセットではここに中身が入る
    source: GeneratedSource | None = None
    #: 分類 UI のフォルダ分けに使う
    category: str = "ユーザー"
    #: 場面切り替えの後の場面に足したエフェクト
    after_effects: tuple[Effect, ...] = ()
    #: 最初から持つ欄（描画・音声）の値 当てるときは当てる先の同じ欄へ値を写す
    fixed: tuple[Effect, ...] = ()
    #: 不透明度 絵を描かないクリップから保存したときは ``None``（当てても触らない）
    opacity: AnimatedValue | None = None
    #: 合成モード ``None`` は上と同じく触らない
    blend_mode: str | None = None
    #: 下のクリップで切り抜くか ``None`` は上と同じく触らない
    clip_to_below: bool | None = None
    #: 保存したクリップの長さ（フレーム） キーフレームを当てる先の長さへ合わせるのに使う
    #: 前の版のプリセットは持たない（``None``） そのときは合わせずにそのまま当てる
    span: int | None = None
    #: 保存したクリップが絵を描いたか・音を鳴らしたか 当てる先のエフェクトのうち、どちらの
    #: 側（映像・音）を入れ替えてよいかを決める 映像の見た目を保存した物で音のクリップの
    #: 残響を消さないため 項目の無いファイルは ``None``（中身から推し量る
    #: :func:`sashimono.core.commands.preset.origin_sides`）
    picture: bool | None = None
    sound: bool | None = None

    def __post_init__(self) -> None:
        # 足したエフェクトの列には固定の印（クリップが最初から持つ項目）を持たせない
        # 印のまま足すと、当てるたびに外せないエフェクトが増えていく 保存する側で外し
        # 忘れても、ここを通れば外れる 欄の値は :attr:`fixed` に分けて持つ
        for name in ("effects", "after_effects"):
            effects: tuple[Effect, ...] = getattr(self, name)
            if any(effect.fixed for effect in effects):
                object.__setattr__(
                    self, name, tuple(replace(effect, fixed=False) for effect in effects)
                )
        if not all(effect.fixed for effect in self.fixed):
            # 逆に欄の値には印を付けておく 読み直したときに足したエフェクトと見分けるため
            object.__setattr__(
                self, "fixed", tuple(replace(effect, fixed=True) for effect in self.fixed)
            )

    @classmethod
    def capture(
        cls,
        name: str,
        clip: Clip,
        *,
        picture: bool = True,
        sound: bool = False,
        category: str = "ユーザー",
    ) -> Preset:
        """``clip`` の見た目を写したプリセット

        ``picture`` は絵を描くクリップか 偽なら不透明度・合成モード・切り抜きを持たない
        音だけのクリップの不透明度は既定のまま意味が無く、持つと絵のクリップへ当てたときに
        向こうの不透明度を 100% へ戻してしまう 絵を描いても読まない値（フィルタの合成モード
        など :func:`clip_values_for`）も同じ理由で持たない ``sound`` は音を鳴らすクリップか
        どちらも、当てるときにどちらの側のエフェクトを入れ替えるかに使う
        """
        values = clip_values_for(clip, picture=picture)
        return cls(
            name=name,
            effects=tuple(effect for effect in clip.effects if not effect.fixed),
            source=clip.source,
            category=category,
            after_effects=tuple(effect for effect in clip.after_effects if not effect.fixed),
            fixed=tuple(effect for effect in clip.effects if effect.fixed),
            opacity=clip.opacity if "opacity" in values else None,
            blend_mode=clip.blend_mode if "blend_mode" in values else None,
            clip_to_below=clip.clip_to_below if "clip_to_below" in values else None,
            span=clip.duration,
            picture=picture,
            sound=sound,
        )

    @property
    def has_look(self) -> bool:
        """当てられる中身を 1 つでも持つか 何も持たない物は保存しても当てて何も変わらない"""
        return bool(
            self.effects
            or self.after_effects
            or self.fixed
            or self.source is not None
            or self.opacity is not None
            or self.blend_mode is not None
            or self.clip_to_below is not None
        )

    def to_dict(self) -> dict[str, object]:
        values: dict[str, ParamValue] = {}
        if self.opacity is not None:
            values["opacity"] = self.opacity
        if self.blend_mode is not None:
            values["blend_mode"] = self.blend_mode
        if self.clip_to_below is not None:
            values["clip_to_below"] = self.clip_to_below
        return {
            "format": FORMAT_NAME,
            "version": _version_of(self.source, (*self.effects, *self.after_effects, *self.fixed)),
            "name": self.name,
            "category": self.category,
            # 前の版の本体はこの 2 つだけを読む 版の数字を上げずに項目を足したので、
            # 前の版でも足したエフェクトだけは当てられる（上げると一覧から消える）
            "effects": [effect_to_json(effect) for effect in self.effects],
            "source": source_to_json(self.source) if self.source is not None else None,
            "after_effects": [effect_to_json(effect) for effect in self.after_effects],
            "fixed": [effect_to_json(effect) for effect in self.fixed],
            "clip": source_to_json(GeneratedSource(kind=_CLIP_VALUES, params=values))
            if values
            else None,
            "span": self.span,
            "picture": self.picture,
            "sound": self.sound,
        }

    @classmethod
    def from_dict(cls, data: object) -> Preset:
        """:meth:`to_dict` の出力から戻す 壊れた値はどの段で見つかっても ProjectFileError

        エフェクトの値の変換（数・キーフレーム）は素の ValueError や TypeError を出す 素のまま
        漏らすと、一覧の読み飛ばしを抜けて壊れた 1 つで一覧全体が出なくなる（#515 の試験で
        見つけた）
        """
        try:
            return cls._from_dict(data)
        except ProjectFileError:
            raise
        except BROKEN_VALUE_ERRORS as exc:
            raise ProjectFileError(f"プリセットに壊れた値がある: {exc}") from exc

    @classmethod
    def _from_dict(cls, data: object) -> Preset:
        if not isinstance(data, dict):
            raise ProjectFileError("プリセットがオブジェクトではない")
        if data.get("format") not in (FORMAT_NAME, *LEGACY_FORMAT_NAMES):
            raise ProjectFileError("Sashimono のプリセットではない")
        version = data.get("version", 0)
        if not isinstance(version, int) or version > FORMAT_VERSION:
            raise ProjectFileError(f"新しい形式のプリセット (version {version})")

        source_raw = data.get("source")
        clip_raw = data.get("clip")
        values = source_from_json(clip_raw).params if clip_raw is not None else {}
        opacity = values.get("opacity")
        blend_mode = values.get("blend_mode")
        clip_to_below = values.get("clip_to_below")
        span = data.get("span")
        if span is not None and (not isinstance(span, int) or isinstance(span, bool) or span < 1):
            raise ProjectFileError(f"span が 1 以上の整数ではない: {span!r}")

        return cls(
            name=str(data.get("name", "無題")),
            effects=_effects(data, "effects"),
            source=source_from_json(source_raw) if source_raw is not None else None,
            category=str(data.get("category", "ユーザー")),
            after_effects=_effects(data, "after_effects"),
            fixed=_effects(data, "fixed"),
            # 型の違う値は持たない（触らない）扱いにする 手で書き換えたファイルの 1 項目の
            # 誤りで、プリセットごと一覧から消すより、ほかの中身を当てられる方がよい
            opacity=opacity if isinstance(opacity, AnimatedValue) else None,
            blend_mode=blend_mode if isinstance(blend_mode, str) else None,
            clip_to_below=clip_to_below if isinstance(clip_to_below, bool) else None,
            span=span,
            picture=_flag(data.get("picture")),
            sound=_flag(data.get("sound")),
        )

    def instantiate(self) -> tuple[Effect, ...]:
        """このプリセットを適用するためのエフェクト列を返す

        ID を振り直す 同じプリセットを 2 回適用したときに ID が衝突すると、
        片方を消したつもりで両方消える 固定の印も付けない（:meth:`__post_init__` と同じ理由）
        """
        return tuple(
            Effect(kind=effect.kind, params=dict(effect.params), enabled=effect.enabled)
            for effect in self.effects
        )


def _version_of(source: GeneratedSource | None, effects: tuple[Effect, ...] = ()) -> int:
    """プリセットを書く版 前の版の本体が読んで黙って違う見た目を当てる物だけ版を上げる

    図形の塗りのグラデーションと、エフェクトの色のバーで並べた止まり（#364）も版 3 で書く
    版 2 までの本体は項目を知らず、図形を単色で、エフェクトを前からの 2 色や「色 1」… で塗る
    """
    held = (*effects, *(e for stroke in (source.strokes if source else ()) for e in stroke.effects))
    # 風景の生成物（#595）は中身の種類で決まる エフェクトだけを見ると、雨のプリセットを版 4 で
    # 書き、版 4 を読む本体が描けない雨を黙って空の絵で当てる
    if (source is not None and source.kind in _NEWER_KINDS) or any(
        _is_newer(effect) for effect in held
    ):
        return FORMAT_VERSION
    if any(
        _has_manner(effect) or _has_aviutl_mesh(effect) or _has_alpha_flip(effect)
        for effect in held
    ):
        return _MANNER_VERSION
    if any(_has_stops(effect) for effect in held):
        return _GRADIENT_VERSION
    if source is None:
        return _PLAIN_VERSION
    if source.kind in ("text", "shape") and uses_gradient(source.params, source.strokes):
        return _GRADIENT_VERSION
    return _LAYERED_VERSION if source.strokes else _PLAIN_VERSION


#: 標準でない効き方の名前 エフェクトの種類ごと（:mod:`sashimono.effects.builtin` の選択肢）
#: 種類で引くのは、スクリプトの欄が同じ ``manner`` という名前を持ちうるため 知らない名前は
#: 描く側が標準の効き方へ戻すので、前の版でも同じ絵になる（版を上げない）
_MANNERS: dict[str, frozenset[str]] = {
    "glow": frozenset({"aviutl_glow", "aviutl_light"}),
    "noise": frozenset({"aviutl"}),
    "color_shift": frozenset({"aviutl"}),
    "fill": frozenset({"aviutl"}),
    # #600 #604 点滅・振動と震える・砕け散る・リール回転・エッジ抽出
    "repeat_opacity": frozenset({"aviutl"}),
    "random_move": frozenset({"aviutl", "aviutl_tremble"}),
    "crash": frozenset({"aviutl"}),
    "reel_spin": frozenset({"aviutl"}),
    "edge_detect": frozenset({"aviutl"}),
    # #594 輝度キー
    "luminance_key": frozenset({"aviutl"}),
    # #605 #606 起き上がって登場・何処からともなく登場
    "inout_getup": frozenset({"aviutl"}),
    "inout_blur": frozenset({"aviutl"}),
}

#: 版 4 で足したエフェクトの種類 0.2.9 までの本体は知らない種類を黙って描かないので、
#: 持つプリセットは版 4 で書き、前の版には新しい形式として読ませない（粒子化 #600
#: ライト・ノイズ除去・インターレース解除・オフスクリーン描画・スクリプト制御 #594）
_NEW_KINDS = frozenset(
    {"dissolve", "light", "noise_reduction", "deinterlace", "offscreen", "lua_script"}
)


def _has_manner(effect: Effect) -> bool:
    """標準でない効き方（AviUtl2 と同じ効き方 #597〜#606）を選んだエフェクトか
    版 4 で足した種類（:data:`_NEW_KINDS`）も同じく版 4 で書く

    前の版は ``manner`` を知らずに捨て、標準の効き方で違う絵を黙って当てる
    """
    if effect.kind in _NEW_KINDS:
        return True
    manner = effect.params.get("manner")
    return isinstance(manner, str) and manner in _MANNERS.get(effect.kind, frozenset())


def _has_aviutl_mesh(effect: Effect) -> bool:
    """AviUtl2 の 簡易変形・メッシュ変形 と同じ読み方を選んだ四隅の変形か（#594）

    点を絵の真ん中からの位置で持つ・変形率・三角で描く分割数 は、前の版が知らずに捨てる
    捨てると点を前からのずれとして読み、絵が大きく崩れたまま黙って当たる

    値は描く側の仕様（``CheckSpec`` ``TrackSpec`` ``ValueSpec`` の ``coerce``）と同じ読み方で
    見る ファイルに ``"amount": 50`` や ``"absolute": "1"`` と書かれていても描く側は同じ絵に
    するので、書き方で版が変わると前の版へ違う絵が黙って届く コア層は効果の仕様を読まない
    ので、ここで同じ読み方を持つ
    """
    if effect.kind != "mesh_deform":
        return False
    return (
        _checked(effect.params.get("absolute"))
        or _moved_amount(effect.params.get("amount"))
        or _whole(effect.params.get("triangles")) > 0
    )


def _has_alpha_flip(effect: Effect) -> bool:
    """透明度を反転 を入れた反転か（#594） 0.2.9 までの本体は欄を知らずに捨て、透明な所と
    不透明な所を入れ替えないまま黙って当てる
    """
    return effect.kind == "flip" and _checked(effect.params.get("alpha"))


def _checked(value: object) -> bool:
    """``CheckSpec.coerce`` と同じ読み方の真偽 無い・読めない値は偽（既定）"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


#: 描く側が壊れた数と同じに既定へ戻す大きさ（:data:`sashimono.effects.spec.GPU_FLOAT_LIMIT`）
#: コア層は効果の仕様を読まないので、同じ数を持つ 変えるときは両方そろえる
_GPU_FLOAT_LIMIT = 1e30


def _moved_amount(value: object) -> bool:
    """変形率が既定の 100 から動いているか ``TrackSpec.coerce`` と同じ読み方で見る

    数は 0..100 に収める ``AnimatedValue`` は収めない ``TrackSpec.coerce`` はそのまま持ち、
    描く側も 150 なら 150% で掛ける ここで収めると 150 を既定と見て版 1 で書き、前の版が
    変形率を知らないまま違う絵を描く ただし描く側が既定へ戻す値（無限・GPU の float に
    収まらない大きさ ``TrackSpec.scaled_at``）は既定と同じ 版を上げると前の版で開けなくなる
    """
    if isinstance(value, AnimatedValue):
        if value.keyframes:
            return True
        static = value.static
        if not math.isfinite(static) or abs(static) > _GPU_FLOAT_LIMIT:
            return False
        return static != 100.0
    if isinstance(value, bool | int | float):
        try:
            number = float(value)
        except OverflowError:
            return False
        return math.isfinite(number) and min(max(number, 0.0), 100.0) != 100.0
    return False


def _whole(value: object) -> int:
    """``ValueSpec.coerce`` と同じ読み方の整数 無い・読めない値は 0（既定）"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return 0


def _is_newer(effect: Effect) -> bool:
    """版 4 を読む本体が知らない描き方を使うエフェクトか（版 5 で書く物）

    足した種類・既知の種類に足した効き方・標準の効き方でも絵を変える足した欄の 3 つを見る
    種類だけを見ると、知っている種類の足した欄を前の版が捨てて違う絵を当てるのを見落とす
    """
    # 前の版は種類の名前を文字列のまま読んで描けず、黙って無い物として当てる
    # （モーションブラーならぶれない絵）
    if effect.kind in _NEWER_KINDS:
        return True
    manner = effect.params.get("manner")
    if isinstance(manner, str) and manner in _NEW_MANNERS.get(effect.kind, frozenset()):
        return True
    # 既定のまま（極座標なら拡大率 100 と回転 0）なら前と同じ絵なので版を上げない
    defaults = _NEW_VALUES.get(effect.kind, {})
    return any(
        _differs(effect.params.get(name), default) and _takes_effect(effect, name)
        for name, default in defaults.items()
    )


def _takes_effect(effect: Effect, name: str) -> bool:
    """足した欄 ``name`` が絵に効くか 効くのに要る欄（:data:`_NEW_VALUE_NEEDS`）が 0 なら効かない

    種類と値だけで決めると、ぼかし 0 の部分フィルタ（AviUtl2 から読んだ長方形でも縦横比から
    縦の倍率は入る）まで前の版で読めなくなる
    """
    needed = _NEW_VALUE_NEEDS.get(name)
    return needed is None or _differs(effect.params.get(needed), 0.0)


#: 版 5 で足したエフェクトと生成物の種類（版 4 の :data:`_NEW_KINDS` とは段が違う）
#: 風景の生成物と周辺ボケ光量（#595）は作品の版 12 と同じ表
#: （:data:`~sashimono.core.io.serialize.NEWER_KINDS`）から取る 別々に持つと、片方だけ足して、
#: プリセットか作品の一方が前の版へ黙って届く カメラ制御（#592）も同じ表から入る 0.2.9 は
#: カメラを知らず、受け持つ物を撮らずに平らなまま当てる
#: 3D の光・カメラの動き・材質・立体と変形・ランダム小物配置・モデルファイル（#592）も同じ表から
#: 入る 0.2.9 は知らず、光の無い平らな絵か何も無い所を黙って当てる（小物やモデルだけの物も版 5
#: #654 の CodeRabbit の講評） 段は 0.2.9 が読めない一番低い物を守るためにあり、作りかけの
#: 0.2.10 どうしは分けない
_NEWER_KINDS: frozenset[str] = frozenset({"motion_blur", *NEWER_KINDS})

#: 版 5 で既知の種類に足した、標準でない効き方の名前
#: カラーキーの輝度範囲と色差範囲、レンズブラーの光の強さと形はこの効き方の時だけ描くので、
#: 効き方を見れば足りる（標準の効き方では前と同じ絵）
#: 単色化の効き方（#593）は作品の版 12 と同じ表
#: （:data:`~sashimono.core.io.serialize.NEWER_MANNERS`）から取る 別々に持つと、片方だけ足して、
#: プリセットか作品の一方が前の版へ黙って届く
_NEW_MANNERS: dict[str, frozenset[str]] = {
    "color_key": frozenset({"aviutl"}),
    "polar": frozenset({"aviutl"}),
    "lens_blur": frozenset({"aviutl"}),
    # 傾ける順を Y 軸から先にする（#592） 0.2.9 は欄を知らず X 軸から先に傾けて黙って違う絵にする
    # 段は 0.2.9 が読めない一番低い物を守るためにあり、作りかけの 0.2.10 どうしは分けない
    # ので、main にある一番新しい段（版 5）へ足す
    "transform": frozenset({"aviutl"}),
    **NEWER_MANNERS,
}

#: 版 5 で足した、標準の効き方でも絵を変える欄と、前と同じ絵になる既定 ``種類 -> {欄: 既定}``
#: 部分フィルタの縦の境目のぼかし（#595）は作品の版 12 と同じ表
#: （:data:`~sashimono.core.io.serialize.NEWER_FIELDS`）から取る
_NEW_VALUES: dict[str, dict[str, float]] = {
    "polar": {"zoom": 100.0, "rotation": 0.0},
    # 変形の Z と中心 Z（#592） 0.2.9 の変形は欄を持たず、奥へ置いた絵を画面の面に描く
    "transform": {"pos_z": 0.0, "anchor_z": 0.0},
    **NEWER_FIELDS,
}

#: 足した欄が絵に効くのに要る欄 この欄が 0 の間は、足した欄をどう動かしても絵は同じ
#: 縦の倍率は境目のぼかしの幅に掛かるので、ぼかしが 0 なら縦も横も 0 のまま
_NEW_VALUE_NEEDS: dict[str, str] = {"feather_aspect": "feather"}


def _differs(value: object, default: float) -> bool:
    """欄の値が既定と違うか 動く値はどこかで違えば違う扱い（キーの値を見る）"""
    if value is None:
        return False
    if isinstance(value, AnimatedValue):
        points = [key.value for key in value.keyframes] if value.keyframes else [value.static]
        return any(float(point) != default for point in points)
    if isinstance(value, (int, float)):
        return float(value) != default
    # 数でない値は描く側が既定へ戻すので、前の版と同じ絵になる
    return False


def _has_stops(effect: Effect) -> bool:
    """前の版が読むと黙って違う絵にする #364 の項目を持つエフェクトか

    色のバーで止まりを並べた物（並びが空なら前からの色の項目で塗る）と、「グラデーション」で
    既定の S 字でない混ぜ方（直線）を選んだ物 前の版は混ぜ方の項目を知らず S 字で塗る
    """
    stops = effect.params.get("gradient")
    if isinstance(stops, tuple) and bool(stops):
        return True
    mixing = effect.params.get("mixing")
    return effect.kind == "gradient" and mixing is not None and mixing != "smooth"


def _flag(raw: object) -> bool | None:
    """真偽の項目 無い・型が違うときは ``None``（中身から推し量る側へ回す）"""
    return raw if isinstance(raw, bool) else None


def _effects(data: dict[str, object], key: str) -> tuple[Effect, ...]:
    """エフェクトの列を読む 項目が無い（前の版のプリセット）ときは空"""
    raw = data.get(key, [])
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ProjectFileError(f"{key} が配列ではない")
    return tuple(effect_from_json(item) for item in raw)


def default_preset_root() -> Path:
    """プリセットを置く既定の場所

    キャッシュと違い、消えると作り直せない ``%APPDATA%`` に置く
    """
    return userdirs.config_root() / "presets"


@dataclass(slots=True)
class PresetStore:
    """プリセットの読み書き"""

    root: Path = field(default_factory=default_preset_root)

    def path_for(self, preset: Preset) -> Path:
        # 分類もファイル名と同じ決まりで整える 管理の画面（#276）から打った分類に ``..`` や
        # ``/`` が入ると、置き場の外やごみ箱（:data:`TRASH_FOLDER`）へ書いてしまう
        # 前からある ``ユーザー`` は整えても変わらない
        folder = _safe_name(preset.category)
        return self.root / folder / f"{_safe_name(preset.name)}{SUFFIX}"

    def exists(self, preset: Preset) -> bool:
        """同じ分類に同じ名前（同じファイル）のプリセットがもうあるか 旧い拡張子の物も見る

        保存は確かめずに書き換えるので、作り直せないプリセットを黙って消さないよう、
        画面の側が先にこれで上書きしてよいか尋ねる 旧い拡張子の物は書き換えないが、
        新しい方が一覧で勝つので、本人には同じ名前の物が入れ替わったように見える
        """
        current = self.path_for(preset)
        return any(
            path.exists()
            for path in (current, *(current.with_suffix(suffix) for suffix in LEGACY_SUFFIXES))
        )

    def save(self, preset: Preset) -> Path:
        target = self.path_for(preset)
        target.parent.mkdir(parents=True, exist_ok=True)
        # 一時ファイルへ書いてから差し替える プリセットは作り直せないので、
        # 書き込み中に落ちて壊れると手作業で復元することになる
        # 値には読めないバイトを持つ文字が入りうる（json_text を参照）
        write_atomic(target, json_text(preset.to_dict()))
        return target

    def load(self, path: Path) -> Preset:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except OSError as exc:
            raise ProjectFileError(f"プリセットを開けない: {path}") from exc
        except UnicodeDecodeError as exc:
            # JSONDecodeError とは別の ValueError 変えないと、管理の画面の読み込み（#276）で
            # 違うファイルを選んだときに、知らせではなく落ちる
            raise ProjectFileError(f"プリセットが UTF-8 として読めない: {path}") from exc
        # 4300 桁を超える数（JSONDecodeError でない ValueError）と深すぎる入れ子（RecursionError）
        # も JSON の失敗として受ける 受けないと、管理の画面で選んだ細工した 1 つで落ちる（#515）
        except (ValueError, RecursionError) as exc:
            raise ProjectFileError(f"プリセットが JSON として読めない: {path} ({exc})") from exc
        return Preset.from_dict(data)

    def all(self) -> tuple[Preset, ...]:
        """読めるものだけを返す

        壊れた 1 つで一覧全体が出なくなると、他のプリセットまで使えなくなる
        """
        found: list[Preset] = []
        for path in self.files():
            try:
                found.append(self.load(path))
            except ProjectFileError:
                continue
        return tuple(found)

    def delete(self, preset: Preset) -> None:
        # 旧い拡張子の同じ名前も消す 残すと、消したはずのプリセットが一覧に戻ってくる
        current = self.path_for(preset)
        for path in (current, *(current.with_suffix(suffix) for suffix in LEGACY_SUFFIXES)):
            path.unlink(missing_ok=True)

    def files(self) -> list[Path]:
        """一覧に出すファイル 旧い拡張子のものも拾う 管理の画面（#276）も同じ物を並べる

        同じ名前が新旧両方にあるときは新しい方だけを出す 改名前のプリセットを
        上書き保存すると新しい拡張子で書かれ、旧いファイルは残る 両方出すと、
        同じ名前が 2 つ並び、選んだ方によって中身が違う
        """
        if not self.root.is_dir():
            return []
        current = {path for path in self.root.rglob(f"*{SUFFIX}") if not self._trashed(path)}
        legacy = {
            path
            for suffix in LEGACY_SUFFIXES
            for path in self.root.rglob(f"*{suffix}")
            if path.with_suffix(SUFFIX) not in current and not self._trashed(path)
        }
        return sorted(current | legacy)

    def _trashed(self, path: Path) -> bool:
        """ごみ箱（:data:`TRASH_FOLDER`）の中の物か 一覧に出すと、消したはずの物が戻って見える"""
        return TRASH_FOLDER in path.relative_to(self.root).parts


def _safe_name(name: str) -> str:
    """ファイル名に使える形へ 空になったら既定の名前を返す"""
    cleaned = _UNSAFE.sub("_", name).strip().strip(".")
    return cleaned or "無題"
