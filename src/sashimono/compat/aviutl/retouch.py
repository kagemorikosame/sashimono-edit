"""AviUtl2 本体のフィルタのうち、写す先の無かった 8 つの読み方（#594）

拡張色設定・ライト・簡易変形・メッシュ変形・ノイズ除去・インターレース解除・オフスクリーン描画・
スクリプト制御 効き方は AviUtl2 に描かせて測った（``tools/aviutl_filter_probes.py --sixth``
測った数は :mod:`sashimono.effects.retouch` と試験 ``tests/compat/test_aviutl_retouch.py``）

表で写せる物（ライト・ノイズ除去・インターレース解除・オフスクリーン描画）は
:mod:`sashimono.compat.aviutl.mapping` の対応表へ足す 値を組み直す物（変形・スクリプト・色）は
ここの関数で読む

- 簡易変形 の 座標 は数を ``,`` で並べた物（``{}`` で囲むと AviUtl2 は読まずに元の絵のまま
  描いた） 8 個なら四隅（左上・右上・右下・左下 絵の真ん中から数え Y は下が正）、16 個なら
  2 組の四隅で、時間経過 を動かすと値の割合（0〜100）で 2 組目へ寄った 動かない 時間経過 は
  50 でも 100 でも 1 組目のままだった 四隅の間は双一次で埋まった（升目の絵の外れ 0.7%）
- メッシュ変形 の 座標 は 横格子点 x 縦格子点 の点を左上から行ごとに並べた物 格子の升の間は
  双一次で埋まり（外れ 1.4% 以内）、変形率 50 は元の位置との真ん中だった 座標 が空か数が
  合わなければ元の絵のまま
- 分割数 が小さいと升を 2 つの三角で描いた（分割数 1 の台形で升目の線が折れた） こちらは
  双一次で描くので、小さな 分割数 は近いだけとして数える
- 拡張色設定 は 図形 と テキスト の色を R G B（0〜255）に塗り替えた 画像には効かず、ぼかし や
  クリッピング の後ろに置くと何も変わらなかった 中身のすぐ後ろの物だけを中身の色として読む
- スクリプト制御 の スクリプト は改行を ``\\n`` で書いた 1 行 そのまま Lua として走った
"""

from __future__ import annotations

import math

from sashimono.compat.aviutl.exo import ExoEntry
from sashimono.compat.aviutl.motion import animated_value, parse_motion
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.model import AnimatedValue, Effect, GeneratedSource, ParamValue
from sashimono.effects.motion import MESH_MAX_POINTS
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE

__all__ = [
    "DEFORM_FILTERS",
    "EXTENDED_COLOUR",
    "SCRIPT_CONTROL",
    "deform_effect",
    "extended_colour",
    "script_control_effect",
]

#: 中身の色を塗り替えるフィルタの名前
EXTENDED_COLOUR = "拡張色設定"
#: 欄に書いた Lua を走らせるフィルタの名前
SCRIPT_CONTROL = "スクリプト制御"
#: 点を動かして絵を曲げるフィルタの名前
DEFORM_FILTERS = frozenset({"簡易変形", "メッシュ変形"})

#: これより小さな 分割数 は、AviUtl2 が三角で描いた折れ目が見える 双一次では近いだけ
#: 1 で目に見えて折れ、既定の 30 と 50 では双一次と升目の線が合った
FINE_DIVISIONS = 8

#: 色を持つ中身 拡張色設定 が色を塗り替えた物（図形・テキスト）
_COLOURED = frozenset({"shape", "text"})


def _numbers(raw: str) -> tuple[float, ...] | None:
    """座標の欄（``,`` で並べた数）を読む 空なら空の組 読めない物があれば ``None``"""
    text = raw.strip()
    if not text:
        return ()
    try:
        values = tuple(float(part) for part in text.split(","))
    except ValueError:
        return None
    return values if all(math.isfinite(value) for value in values) else None


def _divisions(entry: ExoEntry, log: CompatibilityReport) -> None:
    """分割数 を読む 細かければ双一次と同じ絵 粗いものは近いだけとして数える"""
    motion = parse_motion(entry.params.get("分割数"))
    if motion is not None and motion.first < FINE_DIVISIONS:
        log.note_missing(f"{entry.name}の分割数（{FINE_DIVISIONS} より粗い三角の折れ目）")


def deform_effect(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    """簡易変形 と メッシュ変形 を 四隅の変形（``mesh_deform``）へ 元の絵のままなら ``None``"""
    raw = entry.params.get("座標", "")
    values = _numbers(raw)
    if values is None:
        log.note_missing(f"{entry.name}の座標の書き方")
        return None
    _divisions(entry, log)
    if entry.name == "簡易変形":
        return _simple_deform(entry, values, points, log)
    return _mesh_deform(entry, values, points, log)


def _corners(corners: list[tuple[AnimatedValue, AnimatedValue]]) -> dict[str, ParamValue]:
    """四隅（左上・右上・右下・左下）を ``mesh_deform`` の欄へ 並びは同じ一周の順"""
    params: dict[str, ParamValue] = {"absolute": True}
    for index, (x, y) in enumerate(corners):
        params[f"point{index}_x"] = x
        params[f"point{index}_y"] = y
    return params


def _simple_deform(
    entry: ExoEntry, values: tuple[float, ...], points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    if not values:
        return None
    if len(values) not in (8, 16):
        log.note_missing(f"簡易変形の座標の数 {len(values)}")
        return None
    first = values[:8]
    if len(values) == 8:
        corners = [
            (AnimatedValue(first[2 * i]), AnimatedValue(-first[2 * i + 1])) for i in range(4)
        ]
        return Effect(kind="mesh_deform", params=_corners(corners))
    second = values[8:]
    raw = entry.params.get("時間経過")
    motion = parse_motion(raw)
    if motion is None or not motion.moves:
        # 動かない 時間経過 は 50 でも 100 でも 1 組目のままだった
        corners = [
            (AnimatedValue(first[2 * i]), AnimatedValue(-first[2 * i + 1])) for i in range(4)
        ]
        return Effect(kind="mesh_deform", params=_corners(corners))

    def toward(start: float, end: float, flip: float) -> AnimatedValue:
        # 時間経過 の値の割合だけ 2 組目へ寄る 動きの付け方（中間点・移動方法）は 時間経過 のまま
        return animated_value(
            raw,
            points=points,
            log=log,
            label="簡易変形の時間経過",
            convert=lambda value: flip * (start + (end - start) * value / 100.0),
        )

    corners = [
        (
            toward(first[2 * i], second[2 * i], 1.0),
            toward(first[2 * i + 1], second[2 * i + 1], -1.0),
        )
        for i in range(4)
    ]
    return Effect(kind="mesh_deform", params=_corners(corners))


def _mesh_deform(
    entry: ExoEntry, values: tuple[float, ...], points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    columns = int(entry.number("横格子点", 5.0))
    rows = int(entry.number("縦格子点", 5.0))
    if not values or len(values) != columns * rows * 2:
        # 座標 の数が格子と合わなければ、AviUtl2 は元の位置の格子で描く（絵は変わらない）
        return None
    if not (2 <= columns <= MESH_MAX_POINTS and 2 <= rows <= MESH_MAX_POINTS):
        log.note_missing(f"メッシュ変形の格子点 {columns}x{rows}（{MESH_MAX_POINTS} まで）")
        return None
    amount = animated_value(
        entry.params.get("変形率"),
        points=points,
        log=log,
        label="メッシュ変形の変形率",
        default=100.0,
        convert=lambda value: min(max(value, 0.0), 100.0),
    )
    params: dict[str, ParamValue] = {"absolute": True, "amount": amount}
    if columns == 2 and rows == 2:
        # 2x2 は四隅のスライダへ 並びは 左上・右上・左下・右下 なので一周の順へ直す
        order = (0, 1, 3, 2)
        corners = [(AnimatedValue(values[2 * i]), AnimatedValue(-values[2 * i + 1])) for i in order]
        params.update(_corners(corners))
        return Effect(kind="mesh_deform", params=params)
    flat: list[float] = [float(columns), float(rows)]
    for index in range(columns * rows):
        # Y は上が正へ 格子の並び（左上から行ごと）は同じなので並べ替えない
        flat += [values[2 * index], -values[2 * index + 1]]
    params["grid"] = tuple(flat)
    return Effect(kind="mesh_deform", params=params)


def script_control_effect(entry: ExoEntry) -> Effect | None:
    """スクリプト制御 を欄に書いた Lua のエフェクトへ 空なら何もしないので ``None``"""
    source = entry.text("スクリプト")
    if not source.strip():
        return None
    return Effect(kind=SCRIPT_CONTROL_KIND, params={SCRIPT_SOURCE: source})


def extended_colour(
    entry: ExoEntry, source: GeneratedSource | None, *, at_head: bool, log: CompatibilityReport
) -> GeneratedSource | None:
    """拡張色設定 を中身の色へ 塗り替えた中身を返す（変わらなければ受け取った物のまま）

    AviUtl2 で色が変わったのは、図形 と テキスト のすぐ後ろに置いたときだけ 画像や、ぼかし・
    クリッピング の後ろでは何も変わらなかったので、そこでは読んで捨てる
    """
    if source is None or not at_head or source.kind not in _COLOURED:
        return source
    channels: list[float] = []
    for key in ("R", "G", "B"):
        motion = parse_motion(entry.params.get(key, "255"))
        if motion is None:
            log.note_missing(f"AviUtl の数として読めない値: 拡張色設定の{key}")
            return source
        if motion.moves:
            # 中身の色は 1 色で持つ 動かしても頭の値で塗る
            log.note_missing(f"AviUtl の動く値を写せない項目: 拡張色設定の{key}")
        channels.append(min(max(motion.first / 255.0, 0.0), 1.0))
    colour = (channels[0], channels[1], channels[2], 1.0)
    recoloured = source.with_param("color", colour)
    fill = source.params.get("fill_color")
    if isinstance(fill, tuple) and len(fill) == 4 and fill[3] > 0.0:
        recoloured = recoloured.with_param("fill_color", colour)
    return recoloured
