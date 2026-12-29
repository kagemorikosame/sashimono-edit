"""生成オブジェクトの定義 テキストと図形

素材を持たないクリップの中身 エフェクトと同じパラメータ仕様に載せてあるので、
設定 UI もプリセットも同じ実装で扱える

描画はここではなく :mod:`sashimono.engine.sources` が行う テキストの整形と縁取りは
Qt の描画系に任せるのが現実的で、その依存をこの層に持ち込みたくない
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from sashimono.core.i18n import tr_later
from sashimono.core.model import (
    CAMERA_KIND,
    CAMERA_LAYERS,
    FILTER_KIND,
    GROUP_AS_ONE,
    GROUP_KIND,
    GROUP_LAYERS,
    AnimatedValue,
    GeneratedSource,
    ParamValue,
)
from sashimono.effects.easing import EASING_KINDS, EASING_MODES
from sashimono.effects.fills import fill_names, fill_specs, fill_unused
from sashimono.effects.spec import (
    CheckSpec,
    ColorSpec,
    FileSpec,
    FontSpec,
    FontStyleSpec,
    ParameterSpec,
    ParamInput,
    SelectSpec,
    TextSpec,
    TrackSpec,
    ValueSpec,
)

__all__ = [
    "CAMERA",
    "CAMERA_DISTANCE",
    "FILTER",
    "FRAMEBUFFER",
    "GROUP",
    "MODEL",
    "MODEL_KIND",
    "PREVIOUS_OBJECT",
    "PROPS",
    "PROPS_KIND",
    "PROP_SHAPES",
    "SHAPE",
    "TEXT",
    "TRANSITION",
    "SourceDefinition",
    "Unlock",
    "source_registry",
]


@dataclass(frozen=True, slots=True)
class Unlock:
    """灰色の欄を使えるようにする切り替え 設定パネルが理由の添え書きにボタンで出す

    理由の文だけでは、どこを変えれば使えるのかを探しに行くことになる 原因の欄（組み方）が
    遠くにあると結び付けられず、使えない欄を不具合だと受け取られた（#301）
    """

    #: 欄を使えなくしている設定の呼び名 灰色の欄の中に「〜では選べません」と出す
    cause: str
    #: ボタンの文字
    button: str
    #: ボタンの説明 押すと何が変わるかを、押す前に読めるようにする
    detail: str
    #: 今の値から、変える項目と新しい値を作る クリップごとに呼ぶ（行揃えはクリップで違う）
    switch: Callable[[Mapping[str, ParamValue]], Mapping[str, ParamValue]]


@dataclass(frozen=True, slots=True)
class SourceDefinition:
    """1 種類の生成オブジェクト"""

    kind: str
    label: str
    parameters: tuple[ParameterSpec, ...] = ()
    #: 今の値で使わない項目の名前を返す 設定パネルはこれを出さない（値は消さずに残す）
    #: 図形の種類や切り替え方で使う項目が変わる物だけが持つ 全部を並べると、図形の
    #: 設定に 60 近い欄が並び、どれを動かせば変わるのかが分からない
    unused: Callable[[Mapping[str, ParamValue]], frozenset[str]] | None = None
    #: 今の値では効かない項目と、その理由 設定パネルは欄を灰色にして理由を添える（値は残す）
    #: 隠さないのは、別の設定（組み方・スタイルなど）を変えれば使える項目だと分かるようにするため
    #: 隠すと「太字が消えた」と見え、スタイルを既定に戻せば使えることに気付けない
    locked: Callable[[Mapping[str, ParamValue]], Mapping[str, str]] | None = None
    #: :attr:`locked` の理由ごとの切り替え 同じ切り替えで解ける理由は同じ物を指す
    #: 設定パネルは同じ物のボタンを 1 つにまとめる（2 つ出すと、別々の操作に見える）
    unlocks: Mapping[str, Unlock] = field(default_factory=dict)
    #: 設定パネルで、項目をどの項目のすぐ後ろに出すか（項目の名前 → 前に来る項目の名前）
    #: 足した項目は定義の末尾に置く（保存した値の並びと既存の項目の位置を動かさない）ので、
    #: そのまま並べると関係する欄から遠い底に出て見つけられない
    placed_after: Mapping[str, str] = field(default_factory=dict)

    def display_order(self, specs: Sequence[ParameterSpec]) -> list[ParameterSpec]:
        """``specs`` を設定パネルに出す順にする :attr:`placed_after` の項目を前の項目の後ろへ

        前に来る項目が ``specs`` に無い（隠れている）ときは定義の位置のまま 同じ項目の後ろへ
        いくつも動かすときは定義の順に並べる
        """
        names = {spec.name for spec in specs}
        order = [spec.name for spec in self.parameters]

        def anchor_of(name: str) -> str | None:
            """前に来る項目 隠れていれば、その項目の前に来る項目へさかのぼる

            さかのぼらないと、前の項目が隠れた欄（線形の基準・円形の中心など）が底に出る
            隠れた項目が動かす項目でなければ、定義でその 1 つ前の項目へさかのぼる（図形の
            背景は高さを隠すので、高さの後ろに置いた塗りの欄が底に出ていた #364）
            """
            seen: set[str] = set()
            anchor = self.placed_after.get(name)
            while anchor is not None and anchor not in names and anchor not in seen:
                seen.add(anchor)
                above = self.placed_after.get(anchor)
                if above is None and anchor in order:
                    index = order.index(anchor)
                    above = order[index - 1] if index > 0 else None
                anchor = above
            return anchor if anchor in names else None

        anchors = {spec.name: anchor_of(spec.name) for spec in specs}
        moved = [s for s in specs if anchors[s.name] is not None]
        ordered: list[ParameterSpec] = []

        def place(spec: ParameterSpec) -> None:
            ordered.append(spec)
            for follower in moved:
                if anchors[follower.name] == spec.name:
                    place(follower)

        for spec in specs:
            if spec not in moved:
                place(spec)
        return ordered

    def unused_names(self, params: Mapping[str, ParamValue]) -> frozenset[str]:
        """``params`` のときに使わない項目 :attr:`unused` が無ければ空"""
        return self.unused(params) if self.unused is not None else frozenset()

    def locked_reasons(self, params: Mapping[str, ParamValue]) -> Mapping[str, str]:
        """``params`` のときに効かない項目と理由 :attr:`locked` が無ければ空"""
        return self.locked(params) if self.locked is not None else {}

    def unlock_for(self, reason: str) -> Unlock | None:
        """理由 ``reason`` で灰色の欄を使えるようにする切り替え 無ければ ``None``"""
        return self.unlocks.get(reason)

    def spec(self, name: str) -> ParameterSpec | None:
        for parameter in self.parameters:
            if parameter.name == name:
                return parameter
        return None

    def default_params(self) -> dict[str, ParamValue]:
        return {spec.name: spec.default_value() for spec in self.parameters}

    def create(self, **overrides: ParamInput) -> GeneratedSource:
        params = self.default_params()
        for name, value in overrides.items():
            spec = self.spec(name)
            if spec is not None:
                params[name] = spec.coerce(value)
        return GeneratedSource(kind=self.kind, params=params)


def _still_zero(value: ParamValue | None) -> bool:
    """動かない 0 か（キーフレームで動く値は、途中で 0 でなくなるので使う側に数える）"""
    if value is None:
        return True
    if isinstance(value, AnimatedValue):
        return not value.keyframes and value.static == 0
    return False


def _text_unused(params: Mapping[str, ParamValue]) -> frozenset[str]:
    """テキストの設定で使わない項目

    描く所（:mod:`sashimono.engine.sources` の ``_draw_text``）が読まない物だけ
    - タイマーの書式が空なら、タイマーの初めの値・速さ・数え下げ・長さを読まない
    - タイマーの書式があれば、文字の代わりに時間を出すので文字を読まない
    - 数え下げを切っていれば、数え下げる長さを読まない
    - 縦書きは行揃えを読まない（列の揃えは縦の基準で決まる） 組み方は読む（AviUtl2 の組み方は
      字の送りと字の置き方を AviUtl2 に合わせる #312 の続き）
    - 縁取りの太さが 0 なら縁取りの色、影のずらしとぼかしが 0 なら影の色を読まない
      （文字の中の制御文字で縁や影を付けたときは、制御文字の色を使う）
    - 塗りが単色ならグラデーションの項目を、グラデーションなら色を読まない（#312）
      影も同じ 影を描かないときは影の塗りの項目をどれも読まない
    """
    unused: set[str] = set()
    if not str(params.get("timer_format", "") or ""):
        unused |= {"timer_start", "timer_rate", "timer_countdown", "timer_length"}
    else:
        unused.add("text")
        countdown = params.get("timer_countdown")
        if not (countdown is True or (isinstance(countdown, int) and countdown)):
            unused.add("timer_length")
    vertical = params.get("vertical")
    if vertical is True or (isinstance(vertical, int) and vertical):
        unused.add("align")
    if _still_zero(params.get("border_width")):
        unused.add("border_color")
    unused |= fill_unused(params, TEXT_FILL, "color")
    if all(_still_zero(params.get(name)) for name in ("shadow_x", "shadow_y", "shadow_blur")):
        unused.add("shadow_color")
        unused |= set(fill_names(SHADOW_FILL))
    else:
        unused |= fill_unused(params, SHADOW_FILL, "shadow_color")
    return frozenset(unused)


#: 字の塗りと影の塗りの項目の頭（:func:`sashimono.effects.fills.fill_specs`）
TEXT_FILL = "fill"
SHADOW_FILL = "shadow_fill"


def _text_placed_after() -> dict[str, str]:
    """塗りの項目を色の欄のすぐ後ろへ、影の塗りの項目を影の色の欄のすぐ後ろへ出す

    前に来る項目は 1 つ前の塗りの項目にしてつなぐ 色の欄はグラデーションのときに隠れるので、
    色の欄そのものの後ろとだけ決めると、隠れた欄を探して定義の末尾の底に出てしまう
    頭の項目（塗りの種類）だけは色の欄の 1 つ前の欄（大きさ・影のぼかし）の後ろに置き、
    色の欄の前に出す 種類を選んでから色かバーを触る、の順に上から読める
    """
    placed: dict[str, str] = {}
    for prefix, anchor in ((TEXT_FILL, "size"), (SHADOW_FILL, "shadow_blur")):
        previous = anchor
        for name in fill_names(prefix):
            placed[name] = previous
            previous = name
    return placed


#: AviUtl2 の組み方で折り返しの欄を使えない理由 設定パネルの欄に添える
AVIUTL_NO_WRAP = tr_later(
    "AviUtl2 の組み方は折り返しません AviUtl2 のテキストに自動で折り返す項目が無いため"
    "（標準の組み方にすると使えます）"
)
#: AviUtl2 の組み方でスタイルの欄を使えない理由
AVIUTL_NO_STYLE = tr_later(
    "AviUtl2 の組み方はスタイルを使いません AviUtl2 はファミリ名と太字・斜体だけで字を選ぶため"
    "（標準の組み方にすると使えます）"
)


def _native_layout(params: Mapping[str, ParamValue]) -> Mapping[str, ParamValue]:
    """組み方を標準にするときに変える値

    横の基準も行揃えに合わせる AviUtl2 の組み方は行揃えで塊ごと寄せる（左寄せなら枠の左端が
    位置に来る）が、標準の組み方は塊を横の基準で置き、行揃えは塊の中の行どうしにしか効かない
    組み方だけを変えると、左寄せの字が塊の幅の半分だけ右へ跳ぶ（Yu Gothic UI の大きさ 100 の
    1 行で 357 画素） 合わせると、太字でない 1 行の字は 1 画素以内に収まる
    """
    align = params.get("align", "center")
    anchor = align if align in ("left", "center", "right") else "center"
    return {"layout": "native", "anchor": anchor}


#: AviUtl2 の組み方で使えない欄を、標準の組み方へ切り替えて使えるようにする
#: 説明の幅は 2026-10-12 に測った 書体は Yu Gothic UI・Noto Sans JP・メイリオ・MS UI Gothic・
#: ルイカ、大きさは 34・60・100 1 行と 2〜3 行、行揃え 3 通り、太字、字間 10 を 2 つの組み方で
#: 描き、字の外形の上下左右の端がいちばん動いた量 ルイカは行の高さの持ち方が違い、行の間が動く
TO_NATIVE_LAYOUT = Unlock(
    cause=tr_later("AviUtl2 の組み方"),
    button=tr_later("組み方を「標準」にする"),
    detail=tr_later(
        "組み方を「標準」に変えて、この欄を使えるようにします（取り消しで戻せます）\n"
        "AviUtl2 の組み方は、字の送りと位置を AviUtl2 に合わせた組み方です"
        " 標準にすると、字の位置や幅が次のくらい変わることがあります"
        "（行揃えに合わせて横の基準も変え、字の塊の位置は保ちます）\n"
        "・太字でない 1 行: ほとんどの書体で 2 画素以内（ルイカで 6 画素まで）\n"
        "・太字: 字の大きさの 5〜13%（大きさ 100 で 5〜13 画素）\n"
        "・2 行以上: ほとんどの書体で 1 画素以内 ルイカは行の間が変わり、大きさ 100 の"
        " 3 行で 24 画素\n"
        "・字間を空けているとき: 字間の半分ほど\n"
        "AviUtl2 で作った見た目にそろえたいときは、AviUtl2 の組み方のままにしてください"
    ),
    switch=_native_layout,
)
#: スタイルを選んでいる間、太字と斜体を使えない理由
STYLE_DECIDES_WEIGHT = tr_later(
    "スタイルを選んでいる間は使いません（太さと傾きはスタイルが決めます）"
)


def _text_locked(params: Mapping[str, ParamValue]) -> Mapping[str, str]:
    """テキストの設定で、今は効かない項目とその理由

    描く所（:mod:`sashimono.engine.sources` の ``_draw_text`` と ``_text_font``）と同じ条件にする
    - AviUtl2 の組み方（横書き）は折り返さない AviUtl2 のテキストには折り返しの項目が無く、
      長い文は画面からはみ出す（PSDToolKit の自動折り返しのような追加の部品で補う物）
      合わせる相手に無い動きを足すと、読み込んだ AviUtl2 の作品の行が変わる
    - AviUtl2 の組み方（横書き）はスタイルも読まない AviUtl2 の太字は輪郭を自前で太らせる
      作りで、太さを持つスタイルと重ねたときの見た目を測っていない
    - 縦書きは AviUtl2 の組み方でも標準の縦書きで描くので、折り返しもスタイルも効く
    - 標準の組み方でスタイルを選んでいれば、太字と斜体を読まない スタイルが太さを
      持つ所へ太字を重ねると二重に太くなる
    """
    vertical = params.get("vertical")
    if params.get("layout") == "aviutl" and not (
        vertical is True or (isinstance(vertical, int) and vertical)
    ):
        return {"wrap_width": AVIUTL_NO_WRAP, "font_style": AVIUTL_NO_STYLE}
    if str(params.get("font_style", "") or ""):
        return {"bold": STYLE_DECIDES_WEIGHT, "italic": STYLE_DECIDES_WEIGHT}
    return {}


TEXT = SourceDefinition(
    kind="text",
    label=tr_later("テキスト"),
    unused=_text_unused,
    parameters=(
        TextSpec("text", tr_later("文字"), "テキスト"),
        FontSpec("font", tr_later("フォント")),
        TrackSpec("size", tr_later("サイズ"), 4, 512, 64, step=1, unit="px"),
        ColorSpec("color", tr_later("色"), (1.0, 1.0, 1.0, 1.0)),
        CheckSpec("bold", tr_later("太字"), False),
        CheckSpec("italic", tr_later("斜体"), False),
        # 書体に無い字は代わりの書体の標準の太さで出る（#494） 入れると足りない分だけ太らせる
        # 既定は切 既にある作品と、代わりの細い字で測って合わせた互換の見た目を変えない
        # 使う所では設定パネルと検査（missing_glyph）がこの欄を勧める
        CheckSpec("match_fallback", tr_later("無い字の太さをそろえる"), False),
        SelectSpec(
            "align",
            tr_later("行揃え"),
            (("left", tr_later("左")), ("center", tr_later("中央")), ("right", tr_later("右"))),
            "center",
        ),
        # AviUtl の「文字揃え」は横と縦の 2 つを 1 つにまとめた呼び方をする
        # （``中央揃え[下]`` など） こちらは別々に持つ まとめると、片方だけを
        # 変えたいときに全部の組み合わせを並べることになる
        SelectSpec(
            "valign",
            tr_later("縦の基準"),
            (("top", tr_later("上")), ("middle", tr_later("中")), ("bottom", tr_later("下"))),
            "middle",
        ),
        # 横の基準 行揃えは行どうしの揃え方で、文字の塊は位置を真ん中にして置く
        # YMM4 の基準位置（BasePoint）の左右は塊の端を位置に合わせる（左上なら左の端が位置）
        # 真ん中に置いたまま読むと、左上の 4 文字の H が 130 画素ほど左へずれた（#198）
        # 既定の ``center`` は今までの置き方のまま 既にある作品の見た目を変えない
        SelectSpec(
            "anchor",
            tr_later("横の基準"),
            (("left", tr_later("左")), ("center", tr_later("中")), ("right", tr_later("右"))),
            "center",
        ),
        TrackSpec("line_spacing", tr_later("行間"), -50, 200, 0, step=1, unit="px"),
        TrackSpec("letter_spacing", tr_later("字間"), -20, 100, 0, step=1, unit="px"),
        TrackSpec("border_width", tr_later("縁取りの太さ"), 0, 64, 0, step=1, unit="px"),
        ColorSpec("border_color", tr_later("縁取りの色"), (0.0, 0.0, 0.0, 1.0)),
        # 影は「文字の飾り」として文字と一緒に描く クリップ全体に掛ける
        # 影エフェクトとは別物で、こちらは 1 文字ずつの輪郭に付く
        TrackSpec("shadow_x", tr_later("影の X"), -200, 200, 0, step=1, unit="px"),
        TrackSpec("shadow_y", tr_later("影の Y"), -200, 200, 0, step=1, unit="px"),
        TrackSpec("shadow_blur", tr_later("影のぼかし"), 0, 64, 0, step=1, unit="px"),
        ColorSpec("shadow_color", tr_later("影の色"), (0.0, 0.0, 0.0, 1.0)),
        CheckSpec("vertical", tr_later("縦書き"), False),
        TrackSpec("reveal", tr_later("文字送り"), 0, 100, 100, step=1, unit="%"),
        # タイマー 書式が空でなければ、文字の代わりに時間を出す（YMM4 のタイマーの図形）
        # 書式は .NET の時間の書式（h m s f、\\ で文字をそのまま出す）
        TextSpec("timer_format", tr_later("タイマーの書式"), "", multiline=False),
        TrackSpec(
            "timer_start",
            tr_later("タイマーの初めの値"),
            -360000,
            360000,
            0,
            step=0.01,
            unit=tr_later("秒"),
        ),
        TrackSpec("timer_rate", tr_later("タイマーの速さ"), -10000, 10000, 100, unit="%"),
        CheckSpec("timer_countdown", tr_later("数え下げる"), False),
        ValueSpec("timer_length", tr_later("数え下げる長さ"), 0, minimum=0, maximum=10**9),
        TrackSpec("pos_x", "X", -4000, 4000, 0, step=1, unit="px"),
        TrackSpec("pos_y", "Y", -4000, 4000, 0, step=1, unit="px"),
        # 組み方 AviUtl2 から読んだテキストだけが ``aviutl`` を持つ
        # AviUtl2 はテキストの入れ物を字の形ではなく文字の枠（送り幅 x 行の高さ）にし、
        # 太字の太らせ方も Qt と違う 画像合成・縁取りの模様・万華鏡・オブジェクト分割は
        # この入れ物を基準に動くので、字の形で代わりにすると位置も大きさもずれる（#64）
        # 既定の ``native`` は今までの組み方のまま 既にある作品の見た目を変えない
        SelectSpec(
            "layout",
            tr_later("組み方"),
            (("native", tr_later("標準")), ("aviutl", tr_later("AviUtl2 と同じ"))),
            "native",
        ),
        # 折り返しの幅（画面の画素 #249） 行がこの幅に届く前に、禁則と英単語の切れ目を守って
        # 折り返す 縦書きは列の高さで折り返す 0 は折り返さない（既定） 既にある作品と、
        # 手で改行したテキストの見た目を変えない YMM4 の MaxWidth と WordWrap に当たる
        TrackSpec("wrap_width", tr_later("折り返しの幅"), 0, 8000, 0, step=1, unit="px"),
        # フォントのファミリの中のスタイル（#248） 設定パネルはフォントの欄のすぐ下に出す
        # 並びの末尾に置いたのは、保存した値の並びと既存の項目の位置を動かさないため
        FontStyleSpec("font_style", tr_later("スタイル")),
        # 塗りと影の塗りの種類とグラデーション（#312） 既定は単色で、前の版の作品は項目を
        # 持たないので前からの色で塗る（1 画素も変わらない） 設定パネルでは色の欄の
        # すぐ上に出す（:func:`_text_placed_after`）
        *fill_specs(TEXT_FILL),
        *fill_specs(SHADOW_FILL, tr_later("影")),
    ),
    locked=_text_locked,
    unlocks={AVIUTL_NO_WRAP: TO_NATIVE_LAYOUT, AVIUTL_NO_STYLE: TO_NATIVE_LAYOUT},
    placed_after=_text_placed_after(),
)


#: 移動軌跡の先端と星空の粒に使える形 AviUtl の図形（``obj.load("figure")``）に当たる
#: 三角形は円に内接する形 AviUtl2 の先端を測ると、大きさ 48 で高さ 36・底辺 41 だった
_FIGURE_CHOICES = (
    ("ellipse", tr_later("円")),
    ("rect", tr_later("四角形")),
    ("inscribed_triangle", tr_later("三角形")),
    ("pentagon", tr_later("五角形")),
    ("hexagon", tr_later("六角形")),
    ("star", tr_later("星型")),
)


#: 図形の種類ごとの専用の項目 描く所（:mod:`sashimono.engine.sources`）が読む物だけ
_SHAPE_OWN: dict[str, frozenset[str]] = {
    "rounded": frozenset({"corner_radius"}),
    "fan": frozenset({"span"}),
    "arrow": frozenset({"bar_length", "bar_thickness"}),
    "superformula": frozenset({"formula_m", "formula_n"}),
    "polyline": frozenset(
        {"points", "points_from", "line_type", "closed", "fill_color", "dash"}
        | {"trim_start", "trim_end"}
    ),
    "concentration": frozenset(
        {"density", "line_thickness", "line_length", "softness", "center_gap"}
        | {"fill_frame", "flicker"}
    ),
    "motion_trail": frozenset(
        {"trail_interval", "trail_min_step", "trail_core", "trail_band", "trail_speed"}
        | {"trail_head_size", "trail_head_angle", "trail_head_offset", "trail_head_shape"}
    ),
    "starfield": frozenset(
        {"star_count", "star_speed", "star_spread", "star_depth", "star_size", "star_shape"}
        | {"star_fade_in", "star_fade_out"}
    ),
    "waveform": frozenset(
        {"audio_path", "wave_volume", "wave_spectrum", "wave_mirror", "wave_columns"}
        | {"wave_rows", "wave_gap_x", "wave_gap_y", "audio_end_ms"}
    ),
}
#: 輪郭の形（パス）で描く図形だけが使う項目 線・集中線・軌跡・星空・音声波形は別の道で描く
_OUTLINED = frozenset({"outline_only", "line_align", "rotation"})
#: 専用の道で描く図形
_OWN_WAY = frozenset({"polyline", "concentration", "motion_trail", "starfield", "waveform"})


def _shape_unused(params: Mapping[str, ParamValue]) -> frozenset[str]:
    """図形の種類で使わない項目

    ほかの種類の専用の項目を隠す 大きさ・位置・線の太さも、描く所が読まない種類では隠す
    （背景は画面の全体、軌跡と星空は画面の座標、線は点の広がりで大きさが決まる）
    """
    shape = str(params.get("shape", "rect"))
    unused = set().union(*(own for kind, own in _SHAPE_OWN.items() if kind != shape))
    if shape in _OWN_WAY:
        unused |= _OUTLINED
    if shape in ("background", "polyline", "motion_trail", "starfield"):
        unused |= {"width", "height"}
    if shape == "concentration":
        # 集中線の大きさは幅だけで決まる（円の直径）
        unused |= {"height", "line_width"}
    if shape in ("motion_trail", "starfield"):
        unused |= {"pos_x", "pos_y"}
    if shape in ("starfield", "waveform"):
        unused.add("line_width")
    if shape in _OWN_WAY:
        # 塗りのグラデーション（#364）は輪郭の形で描く図形だけ 専用の道で描く物は色で塗る
        unused |= set(fill_names(SHAPE_FILL))
    else:
        unused |= fill_unused(params, SHAPE_FILL, "color")
    # 図形の基準は図形の枠全体だけ（行も字も無い） 字のための選び方を出すと、選んでも変わらない
    unused.add(f"{SHAPE_FILL}_basis")
    return frozenset(unused)


#: 図形の塗りの項目の頭（:func:`sashimono.effects.fills.fill_specs` テキストの字の塗りと同じ名前）
SHAPE_FILL = "fill"


def _shape_placed_after() -> dict[str, str]:
    """塗りの項目を色の欄のすぐ上に出す（テキストの :func:`_text_placed_after` と同じ並べ方）

    頭の項目（塗りの種類）は色の欄の 1 つ前の欄（高さ）の後ろに置く 高さを読まない図形（背景）
    では、高さの前の欄へさかのぼる（:meth:`SourceDefinition.display_order`）
    """
    placed: dict[str, str] = {}
    previous = "height"
    for name in fill_names(SHAPE_FILL):
        placed[name] = previous
        previous = name
    return placed


SHAPE = SourceDefinition(
    kind="shape",
    label=tr_later("図形"),
    unused=_shape_unused,
    parameters=(
        SelectSpec(
            "shape",
            tr_later("種類"),
            (
                ("rect", tr_later("矩形")),
                ("rounded", tr_later("角丸矩形")),
                ("ellipse", tr_later("楕円")),
                ("triangle", tr_later("三角形")),
                ("pentagon", tr_later("五角形")),
                ("hexagon", tr_later("六角形")),
                ("star", tr_later("星")),
                ("background", tr_later("背景")),
                ("inscribed_triangle", tr_later("三角形（円に内接）")),
                ("fan", tr_later("扇")),
                ("arrow", tr_later("矢印")),
                ("superformula", tr_later("スーパーフォーミュラ")),
                ("polyline", tr_later("線")),
                ("concentration", tr_later("集中線")),
                ("motion_trail", tr_later("移動軌跡")),
                ("starfield", tr_later("星空")),
                ("waveform", tr_later("音声波形")),
            ),
            "rect",
        ),
        TrackSpec("width", tr_later("幅"), 1, 8000, 400, step=1, unit="px"),
        TrackSpec("height", tr_later("高さ"), 1, 8000, 400, step=1, unit="px"),
        ColorSpec("color", tr_later("色"), (1.0, 1.0, 1.0, 1.0)),
        TrackSpec("corner_radius", tr_later("角の丸み"), 0, 500, 24, step=1, unit="px"),
        TrackSpec("line_width", tr_later("線の太さ"), 0, 200, 0, step=1, unit="px"),
        CheckSpec("outline_only", tr_later("線のみ"), False),
        # 線をどこへ引くか 既定は AviUtl2 と同じ**内側**
        # 内側なら「幅」がそのまま外形になる 中央に引くと線の太さの半分
        # （太さ 20 で約 10 画素）外へはみ出し、幅 400 の図形が 420 に見える（#87）
        # 前の版で作った作品を開くと、輪郭だけの図形が線の太さぶん小さくなる
        # 元の見た目に戻したいときは ``輪郭の中央`` を選ぶ
        # YMM4 も内側に引くが、読み込む側が大きさを太さぶん縮めて写しているので、
        # `compat/ymm4/template.py` は ``center`` を明に渡す（二重に細るのを防ぐ）
        SelectSpec(
            "line_align",
            tr_later("線の位置"),
            (("inside", tr_later("図形の内側")), ("center", tr_later("輪郭の中央"))),
            "inside",
        ),
        TrackSpec("span", tr_later("扇の角度"), 0, 360, 360, unit=tr_later("度")),
        TrackSpec("bar_length", tr_later("矢印の軸の長さ"), 0, 1000, 50, unit="%"),
        TrackSpec("bar_thickness", tr_later("矢印の軸の太さ"), 0, 1000, 50, unit="%"),
        TrackSpec("formula_m", tr_later("スーパーフォーミュラ M"), 0, 100, 4, step=0.1),
        TrackSpec("formula_n", tr_later("スーパーフォーミュラ N"), 0.05, 100, 1, step=0.05),
        TextSpec("points", tr_later("線の点（x,y;x,y 中心から）"), "", multiline=False),
        # 点の数え方 YMM4 のペンは画面の左上から数える（下が正） 画面の大きさは描くときに引く
        SelectSpec(
            "points_from",
            tr_later("線の点の基準"),
            (
                ("center", tr_later("中心から（上が正）")),
                ("corner", tr_later("画面の左上から（下が正）")),
            ),
            "center",
        ),
        SelectSpec(
            "line_type",
            tr_later("線の種類"),
            (("straight", tr_later("直線")), ("quadratic", tr_later("2 次ベジェ"))),
            "straight",
        ),
        CheckSpec("closed", tr_later("線を閉じる"), False),
        ColorSpec("fill_color", tr_later("線の中の色"), (1.0, 1.0, 1.0, 0.0)),
        TextSpec(
            "dash", tr_later("破線（線の太さに対する長さ、カンマ区切り）"), "", multiline=False
        ),
        TrackSpec("trim_start", tr_later("線を描き始める位置"), 0, 100, 0, unit="%"),
        TrackSpec("trim_end", tr_later("線を描き終える位置"), 0, 100, 100, unit="%"),
        TrackSpec("density", tr_later("集中線の本数"), 1, 1000, 80, step=1),
        # 100% で線が隙間なく並ぶ それより上は重なる（AviUtl の濃い集中線がここを使う）
        TrackSpec("line_thickness", tr_later("集中線の太さ"), 0, 400, 50, unit="%"),
        TrackSpec("line_length", tr_later("集中線の長さ"), 0, 100, 70, unit="%"),
        TrackSpec("softness", tr_later("集中線のぼかし"), 0, 100, 50, unit="%"),
        TrackSpec("center_gap", tr_later("集中線の真ん中の空き"), 0, 4000, 0, step=1, unit="px"),
        # AviUtl の集中線は画面いっぱい YMM4 のものは「幅」の円に収まる
        # 空きの有無で分けると、空きを 0 にした AviUtl の集中線が
        # 小さな円に縮んでしまうので、届く先は別の項目で持つ
        CheckSpec("fill_frame", tr_later("集中線を画面いっぱいに"), False),
        TrackSpec("flicker", tr_later("集中線の切り替え"), 0, 240, 5, unit=tr_later("回/秒")),
        # 移動軌跡（AviUtl2 の ``ライン(移動軌跡)``） X と Y の動きをたどって線を引く
        # 線は ``線の太さ`` の円を一定の間隔で押して作る 間隔を広げると点線になる
        TrackSpec("trail_interval", tr_later("軌跡の点の間隔"), 0, 1000, 10, unit="%"),
        TrackSpec("trail_min_step", tr_later("軌跡の点の最小間隔"), 0, 1000, 2, step=1, unit="px"),
        TrackSpec("trail_core", tr_later("軌跡の点の大きさ"), 0, 100, 100, unit="%"),
        TrackSpec("trail_band", tr_later("軌跡の点をつなぐ帯の太さ"), 0, 100, 0, unit="%"),
        # 0 なら動きの時刻どおり 正の値なら、1 フレームにその画素ずつ道をたどって伸びる
        TrackSpec(
            "trail_speed",
            tr_later("軌跡の伸びる速さ（0 で動きどおり）"),
            0,
            100,
            0,
            unit=tr_later("px/フレーム"),
        ),
        TrackSpec("trail_head_size", tr_later("軌跡の先端の大きさ"), 0, 500, 48, step=1, unit="px"),
        TrackSpec("trail_head_angle", tr_later("軌跡の先端の角度"), 0, 360, 0, unit=tr_later("度")),
        # 50% で図形の中心が今の位置に来る 大きいほど進む向きへ出る
        TrackSpec("trail_head_offset", tr_later("軌跡の先端の位置"), -500, 500, 70, unit="%"),
        SelectSpec(
            "trail_head_shape", tr_later("軌跡の先端の形"), _FIGURE_CHOICES, "inscribed_triangle"
        ),
        # 星空（AviUtl2 の ``星``） 粒が奥から手前へ流れてくる
        TrackSpec("star_count", tr_later("星の数"), 1, 5000, 1500, step=1),
        # 負にすると手前から奥へ流れる
        TrackSpec("star_speed", tr_later("星の速さ"), -50, 50, 6, step=0.1),
        TrackSpec("star_spread", tr_later("星の広がり"), 0, 50, 12, step=0.1),
        TrackSpec("star_depth", tr_later("星の奥行き"), 0, 50, 20, step=0.1),
        TrackSpec("star_size", tr_later("星の大きさ"), 1, 100, 30, step=1, unit="px"),
        SelectSpec("star_shape", tr_later("星の形"), _FIGURE_CHOICES, "ellipse"),
        TrackSpec(
            "star_fade_in",
            tr_later("星のフェードイン"),
            0,
            10,
            0.15,
            step=0.01,
            unit=tr_later("秒"),
        ),
        TrackSpec(
            "star_fade_out",
            tr_later("星のフェードアウト"),
            0,
            10,
            0.15,
            step=0.01,
            unit=tr_later("秒"),
        ),
        # 音声波形（AviUtl2 の ``音声波形表示``） 素材の音を今の時刻から 1 画素 1 サンプルで描く
        # クリップが素材を持てばそちらを使い、無ければこの道の音を読む
        # ファイルの場所なので場所の欄（FileSpec） 文字の欄にしていたので、AI へ送る物の決まり
        # （名前と場所を断った人には伏せる #391）で字幕と文字に数えられ、場所が伏せずに出た
        # 値は前と同じ文字なので、保存した作品・互換の読み込み・描き方は変わらない
        FileSpec("audio_path", tr_later("音声波形の音声ファイル")),
        TrackSpec("wave_volume", tr_later("音声波形の音量"), 0, 500, 100, unit="%"),
        # 周波数ごとの大きさを下から塗る（AviUtl2 の スペクトラム表示）
        CheckSpec("wave_spectrum", tr_later("音声波形をスペクトラムにする"), False),
        # スペクトラムの棒を上下の真ん中に置く（AviUtl2 の ミラー表示） 線には効かない
        CheckSpec("wave_mirror", tr_later("音声波形のスペクトラムを上下の真ん中に置く"), False),
        # 0 なら 1 画素ずつ 数を決めると、その升目の数の絵に描いてから引き伸ばす
        TrackSpec("wave_columns", tr_later("音声波形の横の升目"), 0, 4000, 0, step=1),
        TrackSpec("wave_rows", tr_later("音声波形の縦の升目"), 0, 4000, 0, step=1),
        TrackSpec("wave_gap_x", tr_later("音声波形の升目の横のすき間"), 0, 100, 0, unit="%"),
        TrackSpec("wave_gap_y", tr_later("音声波形の升目の縦のすき間"), 0, 100, 0, unit="%"),
        # 素材のこのミリ秒より先は描かない（AviUtl の 再生範囲 の終わり） 負なら素材の終わりまで
        # 整数しか持てない項目なのでミリ秒 秒で持つと 80.448 秒が 80 秒に切れる
        ValueSpec(
            "audio_end_ms",
            tr_later("音声波形を読む終わり（ミリ秒 負で最後まで）"),
            -1,
            minimum=-1,
            # 上限は設定画面の整数の欄が持てる所まで それでも 24 日を超える 10**10 に
            # していた頃は、設定画面へ出すたびに int のあふれの警告が出ていた（#148）
            maximum=2**31 - 1,
        ),
        TrackSpec("pos_x", "X", -4000, 4000, 0, step=1, unit="px"),
        TrackSpec("pos_y", "Y", -4000, 4000, 0, step=1, unit="px"),
        TrackSpec("rotation", tr_later("回転"), -3600, 3600, 0, unit=tr_later("度")),
        # 塗りの種類とグラデーション（#364 テキストの #312 と同じ組） 基準は図形の枠全体で、
        # 塗りと線（縁）の両方をこれで塗る 既定は単色で、前の版の作品は項目を持たないので
        # 前からの色で塗る（1 画素も変わらない） 設定パネルでは色の欄のすぐ上に出す
        *fill_specs(SHAPE_FILL),
    ),
    placed_after=_shape_placed_after(),
)


#: それまでに重ねた画面を、そのまま素材として使う（YMM4 の ``FrameBufferItem``）
#: 下にある絵へぼかしや色調補正を掛けた帯を作るのに使われる 絵は CPU では作らず、
#: レンダラが GPU の中で写し取る（:mod:`sashimono.engine.render.renderer`）
#: ``transparent`` は何も無い所を透明のまま写す（AviUtl2 のフレームバッファ） 既定の偽は
#: YMM4 と同じく不透明な黒として写す（#143 反転で周りが白くなる）
FRAMEBUFFER = SourceDefinition(
    kind="framebuffer",
    label=tr_later("フレームバッファ"),
    parameters=(CheckSpec("transparent", tr_later("何も無い所を透明のまま写す"), False),),
)


#: 下のトラックを重ね終えた絵へ、クリップのエフェクトを掛ける（AviUtl のフィルタオブジェクト）
#: 掛けた絵で下の絵を**置き換える** 上に重ねるフレームバッファと違い、黒を敷かないので
#: 透明な所は透明のまま残る（入れ子のシーンの中で使っても、外の絵を黒で隠さない）
#: 不透明度は掛ける前と後の混ぜ具合 合成方法は使わない（AviUtl のフィルタオブジェクトにも無い）
#: 絵はレンダラが GPU の中で作る（:mod:`sashimono.engine.render.renderer`）
FILTER = SourceDefinition(kind=FILTER_KIND, label=tr_later("フィルタ"))


#: 手前のレイヤーのオブジェクトを、1 本ずつ自分の配置と不透明度とエフェクトで動かす
#: （AviUtl の拡張編集のグループ制御） 自分では何も描かない 掛け方は
#: :mod:`sashimono.engine.render.groups` 対象レイヤー数の既定は AviUtl と同じ 1
GROUP = SourceDefinition(
    kind=GROUP_KIND,
    label=tr_later("グループ制御"),
    parameters=(
        ValueSpec(
            GROUP_LAYERS, tr_later("対象レイヤー数（0 で手前の全部）"), 1, minimum=0, maximum=1000
        ),
        CheckSpec(GROUP_AS_ONE, tr_later("1 枚の絵として扱う（重なりが透けない）"), False),
    ),
)


#: 既定のカメラの奥行き（画素 手前が負） 画面からカメラまでの距離で、変形の奥行き Z の
#: 遠近（:data:`sashimono.engine.gpu.projection.CAMERA_DISTANCE`）と同じ値 既定のカメラで
#: 撮った絵が、カメラ制御の無い絵と画素まで同じになる（AviUtl2 でも同じだった）
CAMERA_DISTANCE = 1024.0


#: 手前のレイヤーのオブジェクトを 3D に置き、カメラから見た絵にまとめる（AviUtl2 のカメラ制御
#: #592） 自分では何も描かない 撮り方は :mod:`sashimono.engine.render.camera`
#: 位置と目標は画面の中央が原点で、Y は上が正、Z は奥が正（変形の Z と同じ）
#: 視野角 0 は既定の遠近（画面から 1024 画素） 0 より大きいと画面の高さに対する縦の視野角
#: 効き方は同じ奥行きの重なり方 標準は後のレイヤーが前（タイムラインの重なり順と同じ）
#: AviUtl2 と同じは半分ずつ混ぜる .aup2 から読んだ物だけがそちらを使う
CAMERA = SourceDefinition(
    kind=CAMERA_KIND,
    label=tr_later("カメラ制御"),
    parameters=(
        ValueSpec(
            CAMERA_LAYERS, tr_later("対象レイヤー数（0 で手前の全部）"), 0, minimum=0, maximum=1000
        ),
        TrackSpec("pos_x", tr_later("カメラ X"), -100000, 100000, 0, step=1, unit="px"),
        TrackSpec("pos_y", tr_later("カメラ Y"), -100000, 100000, 0, step=1, unit="px"),
        TrackSpec(
            "pos_z", tr_later("カメラ Z"), -100000, 100000, -CAMERA_DISTANCE, step=1, unit="px"
        ),
        TrackSpec("target_x", tr_later("目標 X"), -100000, 100000, 0, step=1, unit="px"),
        TrackSpec("target_y", tr_later("目標 Y"), -100000, 100000, 0, step=1, unit="px"),
        TrackSpec("target_z", tr_later("目標 Z"), -100000, 100000, 0, step=1, unit="px"),
        TrackSpec("roll", tr_later("傾き"), -3600, 3600, 0, unit=tr_later("度")),
        TrackSpec("fov", tr_later("視野角（0 で標準）"), 0, 179, 0, unit=tr_later("度")),
        # 焦点（目標）から奥行きが離れた物ほどぼかす 0 はぼかさない 古い .sme はこの欄が
        # 無く 0 で開く（#592）
        TrackSpec("depth_blur", tr_later("深度ぼけ"), 0, 100, 0),
        # 欄の名前と値はグローやノイズの効き方（``manner``）とそろえる ``aviutl`` は同じ奥行きを
        # 半分ずつ混ぜるだけ（AviUtl1 の .exo から読んだ物） ``aviutl2`` はそれに AviUtl2 で
        # 測った真上・手前の限りなどの決まりを足す（.aup2 と AviUtl2 の .object .exo #664）
        # AviUtl1 は測っていないので、AviUtl2 の決まりを当てると .exo の見た目が変わる
        SelectSpec(
            "manner",
            tr_later("効き方"),
            (
                ("native", tr_later("標準")),
                ("aviutl", tr_later("AviUtl と同じ")),
                ("aviutl2", tr_later("AviUtl2 と同じ")),
            ),
            "native",
        ),
    ),
)


#: 立体の生成オブジェクト（#592 の 3 本目） どれもカメラ制御の中では立体のまま撮られ、
#: 外では既定のカメラで撮った絵になる（AviUtl2 もカメラ制御の無いレイヤーで立体に描いた）
#: 描き方は :mod:`sashimono.engine.shapes3d` と :mod:`sashimono.engine.render.camera`
PROPS_KIND = "props_3d"
MODEL_KIND = "model_3d"

#: ランダム小物配置の形 並びの番号を Rust（native/src/mesh3d.rs の Prop）へ渡す
PROP_SHAPES = (
    ("sphere", tr_later("球形")),
    ("triangle", tr_later("三角形")),
    ("square", tr_later("四角形")),
    ("star", tr_later("星型")),
    ("shard", tr_later("破片")),
    ("cube", tr_later("立方体")),
    ("diamond", tr_later("ひし形")),
)

#: 小さな立体を空間へばらまいて回す（AviUtl2 のランダム小物配置(カメラ制御)）
#: 置き場・大きさ・回り方は乱数の種で決まり、プレビューと書き出しでそろう
PROPS = SourceDefinition(
    kind=PROPS_KIND,
    label=tr_later("ランダム小物配置"),
    parameters=(
        TrackSpec("count", tr_later("数"), 0, 10000, 1000, step=1),
        TrackSpec(
            "range", tr_later("範囲（中心から各軸の半分の幅）"), 0, 100000, 4000, step=1, unit="px"
        ),
        TrackSpec("size", tr_later("サイズ"), 0, 10000, 20, step=1, unit="px"),
        TrackSpec("spin", tr_later("回転速度"), -10000, 10000, 50, unit=tr_later("度/秒")),
        ColorSpec("color", tr_later("色"), (1.0, 1.0, 1.0, 1.0), with_alpha=False),
        SelectSpec("shape", tr_later("形状"), PROP_SHAPES, "sphere"),
        CheckSpec("random_color", tr_later("ランダム色"), False),
        ValueSpec("seed", tr_later("乱数の種"), 0, minimum=0, maximum=2**31 - 1),
    ),
)

#: 3D のモデル（OBJ）を読んで立体として置く（AviUtl2 のモデルファイル）
#: OBJ の 1 を 100 画素として置く（AviUtl2 で ±1 の立方体が 1 辺 200 画素の面になった）
#: 座標系を調整は Z を手前へ返す（OBJ のふつうの右手の座標） 既定は AviUtl2 と同じく返さない
MODEL = SourceDefinition(
    kind=MODEL_KIND,
    label=tr_later("モデルファイル"),
    parameters=(
        FileSpec(
            "file",
            tr_later("ファイル"),
            filter="OBJ (*.obj);;すべてのファイル (*)",
        ),
        CheckSpec("adjust", tr_later("座標系を調整（Z を手前へ返す）"), False),
        # MTL と絵はいつも OBJ のフォルダの下の物だけを読む（外す欄は作らない
        # :func:`~sashimono.engine.shapes3d.authorize_model_file`） 外の AI が置いた・ファイルを
        # 替えたモデルは見張りが入れて置き、OBJ と MTL と絵を、外の AI に使わせてよい場所
        # （素材ライブラリの登録の決まり）の中の物だけ読む（#654 の CodeRabbit の講評） 本人が
        # 中を確かめたら切ってよい
        CheckSpec(
            "outside_ai", tr_later("外の AI が置いた（AI に使わせる場所の物だけ読む）"), False
        ),
    ),
)


#: すぐ下に重ねたクリップの絵を、自分の位置へ写す（AviUtl の ``直前オブジェクト``）
#: 写すのは下のクリップのエフェクトを掛けた絵で、下のクリップの描画の欄（反転・配置）と
#: 不透明度・合成方法は写さない 置く位置・大きさは自分の描画の欄で決める
#: AviUtl2 に描かせて、下の位置は足されず、下に掛けた単色化は写ることを確かめた（#195）
#: 絵はレンダラが GPU の中で作る（:mod:`sashimono.engine.render.renderer`）
PREVIOUS_OBJECT = SourceDefinition(kind="previous_object", label=tr_later("直前オブジェクト"))


def _transition_unused(params: Mapping[str, ParamValue]) -> frozenset[str]:
    """切り替え方で使わない項目

    向きは押し出しとスライドだけが動かす向き 動かす・手前にする場面はスライドと重ねるだけ
    イージングは進み具合を使う物だけ（切り替えは真ん中で入れ替わり、重ねるは進まない）
    """
    style = str(params.get("style", "fade"))
    unused: set[str] = set()
    if style not in ("push", "slide"):
        unused.add("angle")
    if style not in ("slide", "overlay"):
        unused.add("target")
    if style in ("switch", "overlay"):
        unused |= {"easing", "easing_mode"}
    return frozenset(unused)


#: 下のトラックの絵を、前の場面から後の場面へ切り替える（YMM4 の ``TransitionItem``）
#: 前の場面はクリップに掛けたエフェクト、後の場面は ``Clip.after_effects`` を通す
#: 絵はレンダラが GPU の中で作る（:mod:`sashimono.engine.render.renderer`）
TRANSITION = SourceDefinition(
    kind="transition",
    label=tr_later("場面切り替え"),
    unused=_transition_unused,
    parameters=(
        SelectSpec(
            "style",
            tr_later("切り替え方"),
            (
                ("switch", tr_later("切り替え")),
                ("fade", tr_later("クロスフェード")),
                ("push", tr_later("押し出し")),
                ("slide", tr_later("スライド")),
                ("overlay", tr_later("重ねる")),
            ),
            "fade",
        ),
        TrackSpec("angle", tr_later("向き"), -360, 360, 0, unit=tr_later("度")),
        SelectSpec(
            "target",
            tr_later("動かす・手前にする場面"),
            (("before", tr_later("前")), ("after", tr_later("後"))),
            "after",
        ),
        SelectSpec("easing", tr_later("イージング"), EASING_KINDS, "linear"),
        SelectSpec("easing_mode", tr_later("イージングの向き"), EASING_MODES, "in"),
    ),
)


class SourceRegistry:
    """生成オブジェクトの一覧"""

    def __init__(self, definitions: tuple[SourceDefinition, ...]) -> None:
        self._definitions = {definition.kind: definition for definition in definitions}

    def register(self, definition: SourceDefinition) -> None:
        """一覧に足す 同じ種類を 2 度足すのは書き間違いなので断る

        風景の生成物（:mod:`sashimono.effects.scenery`）は描くシェーダを持つので、
        エフェクトの一覧へ載せるのと同じ所で足す ここで作る一覧へ並べると、
        エフェクトの定義とこのモジュールが互いを読み込み合う
        """
        if definition.kind in self._definitions:
            raise ValueError(f"生成オブジェクトの種類が重複している: {definition.kind}")
        self._definitions[definition.kind] = definition

    def get(self, kind: str) -> SourceDefinition | None:
        return self._definitions.get(kind)

    def all(self) -> tuple[SourceDefinition, ...]:
        return tuple(self._definitions.values())

    def __contains__(self, kind: object) -> bool:
        return kind in self._definitions


source_registry = SourceRegistry(
    (
        TEXT,
        SHAPE,
        FRAMEBUFFER,
        FILTER,
        GROUP,
        CAMERA,
        PROPS,
        MODEL,
        TRANSITION,
        PREVIOUS_OBJECT,
    )
)
