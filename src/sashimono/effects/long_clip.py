"""長いクリップでも止まらない、時刻から作る数

``u_time`` は単精度で、10 時間では 1/256 秒刻みになる 乱数の元に時刻を掛けて渡すと ``sin`` の
桁も落ち、値の種類が減って、どのフレームも同じ絵で止まる（#676）

ここでは時刻に比例する量を CPU の倍精度で「整数の番号」と「端数」に分けて渡す
番号の小さいうちは前からの乱数の式（``hash``）のまま、大きくなったら整数のまま混ぜる乱数
（``far_hash``）へ移る 前からの式を残すのは、乱数の元の丸めが 1 つ違うだけで別の値になり、
今までに作った作品の頭の絵が変わるため
移る所は番号（何回目・どの升目・どの粒）ごとに決める 時刻で一斉に移すと、つながって動く模様が
その瞬間に跳ぶ
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from sashimono.effects.definition import ClockMoment

__all__ = [
    "EXACT_LIMIT",
    "FAR_RANDOM",
    "MOVED_CELLS",
    "TICKS",
    "TICK_LIMIT",
    "column",
    "flowing",
    "moved_cells",
    "random_clock",
    "tick",
    "ticks_at",
    "turn",
    "whole",
]

_UINT = 2**32

#: シェーダの ``vec4`` へ渡す 4 つの数
Vector = tuple[float, float, float, float]

#: 整数のまま混ぜる乱数 番号がどれだけ大きくても値の種類が減らない
#: ``number`` が 1 違うだけの番号どうしも、似た値にならない
FAR_RANDOM = """
// CPU が 16 ビットずつに分けて渡した 32 ビットの整数（long_clip.py の whole）
int whole_number(vec2 parts) { return int(parts.x) * 65536 + int(parts.y); }
// column は long_clip.py の column 使う番号を 1 つだけ返す
// 番号の小さいうちは near_number（単精度の割り算） 移る手前からは CPU の番号
int tick_number(vec4 column, float near_number) {
    return column.w > 0.5 ? whole_number(column.xy) : int(near_number);
}
// どちらの乱数で引くかは、使う番号そのものだけで決める CPU の旗で決めると、割り算の丸めで番号が
// 1 つ違ったフレームだけ、番号と違う側の乱数を引いて跳ぶ
bool tick_far(vec4 column, int number) { return number < 0 || number >= int(column.z); }
uint far_mix(uint v) {
    v ^= v >> 16; v *= 0x85ebca6bu;
    v ^= v >> 13; v *= 0xc2b2ae35u;
    return v ^ (v >> 16);
}
// salt は 0.1 刻みまで 小数のままビットへ直すと、足し算の丸めが GPU ごとに違った時に別の値になる
float far_hash(int number, float salt) {
    uint which = uint(int(floor(salt * 10.0 + 0.5)));
    uint mixed = far_mix(uint(number) * 0x9e3779b9u + far_mix(which + 0x5bd1u));
    return float(mixed >> 8) / 16777216.0;
}
float far_hash(ivec3 cell, float salt) {
    uint mixed = far_mix(uint(cell.x) + 0x9e3779b9u);
    mixed = far_mix(mixed ^ (uint(cell.y) * 0x85ebca6bu + 0x3c6ef372u));
    return far_hash(int(mixed ^ (uint(cell.z) * 0xc2b2ae35u)), salt);
}
"""


def whole(number: float) -> tuple[float, float]:
    """整数を 16 ビットずつに分ける 単精度の uniform では 2 の 24 乗より大きい整数が丸まる"""
    wrapped = int(number) % _UINT
    if wrapped >= _UINT // 2:
        wrapped -= _UINT
    high, low = divmod(wrapped, 65536)
    return float(high), float(low)


def tick(value: float) -> int:
    """何回目か 区切りちょうどの時刻が倍精度の丸めで 1 つ前へ落ちないよう、少しだけ足す"""
    return math.floor(value + 1e-6) if math.isfinite(value) else 0


def turn(time: float, period: float) -> float:
    """``period`` 秒の繰り返しの中のどこか（0〜1） ``u_time / period`` の小数部"""
    return time % period / period


def column(number: int, limit: int) -> Vector:
    """``number`` 回目の乱数の元 番号（2 つ）と、別の乱数で引く最初の番号、CPU の番号を使うか

    シェーダの割り算は番号を 1 つ違えうるので、その分だけ手前から CPU の番号を使う そこから
    先のシェーダの番号は、どの GPU でも同じになる
    """
    return (*whole(number), float(limit), 1.0 if number >= limit - 2 else 0.0)


#: 何回目かの乱数が、前からの式で 256 個に 60 種類ほどを保てる所まで
TICK_LIMIT = 8192

#: 間隔ごとに選び直す乱数の番号（:func:`random_clock`）
TICKS = (
    FAR_RANDOM
    + """
uniform vec4 random_column;
"""
)


def ticks_at(interval: float, moment: ClockMoment) -> int:
    """``interval`` 秒ごとに選び直す乱数の何回目か 0 なら毎フレーム"""
    return tick(moment.time / interval) if interval > 0.0 else moment.frame


def random_clock(numbers: Mapping[str, float], moment: ClockMoment) -> dict[str, Sequence[Vector]]:
    """ランダム移動・拡大・回転の乱数の番号"""
    return {"random_column": [column(ticks_at(numbers["interval"], moment), TICK_LIMIT)]}


#: 流れるノイズの升目を、前からの式で引く所まで（升目の番号と、奥行きの層の番号）
_CELL_LIMIT = {"warp": 2048.0, "paint": 4096.0}
_LAYER_LIMIT = {"warp": 128.0, "paint": 4096.0}
#: 流れないノイズは、番号がどれだけ大きくても（細かい升目や遠い位置）前からの式のまま
_NEVER = 4.0e9
#: 頭から見えている広さ（画面の画素） ここまでの升目は、流れていても前からの式のままにする
#: 絵の入れ物の大きさで決めると、入れ物が動きに合わせて広がる時に、決まりが途中で変わる
_SEEN = 4096.0
#: 番号がここを越えたら、頭からでも CPU で分けた物を使う GLSL は 32 ビットに収まらない小数を
#: 整数へ直した値を決めていないので、GPU ごとに違う絵になる
EXACT_LIMIT = 2**30
#: これより長く流れたら、位置を CPU で升目の番号と端数に分けた物を使う（秒）
#: 番号ごとの乱数は変わらないので、移る所で模様は変わらない
SPLIT_AFTER = 60.0

#: 流れるノイズの升目 ``cell_from`` は升目の番号の土台で、``cells_at`` が入れる
MOVED_CELLS = (
    FAR_RANDOM
    + """
uniform vec4 cell_base[8];   // 重ねる段ごとの、流れた升目の番号（横 2 つ 縦 2 つ）
uniform vec4 cell_part[8];   // 流れた升目の端数（横 縦）と、前からの式で引く番号の上限
uniform vec4 layer_base;     // 奥行きの層の番号（2 つ）と端数、前からの式で引く番号の上限
uniform vec4 cells_split;    // 上の数を使うか x が 0 なら u_time から出した位置をそのまま使う

ivec2 cell_from = ivec2(0);
float cell_limit = 0.0;
int layer_from = 0;

ivec2 cell_number(vec2 cell) { return ivec2(cell) + cell_from; }
bool cell_far(ivec2 cell, int layer) {
    return max(abs(float(cell.x)), abs(float(cell.y))) >= cell_limit
        || abs(float(layer)) >= layer_base.w;
}
// index 段目の升目の座標 near_at は u_time から出した座標、pixel_at は流れを抜いた座標
vec2 cells_at(int index, vec2 near_at, vec2 pixel_at) {
    cell_limit = cell_part[index].z;
    if (cells_split.x < 0.5) { cell_from = ivec2(0); return near_at; }
    vec4 base = cell_base[index];
    cell_from = ivec2(whole_number(base.xy), whole_number(base.zw));
    return pixel_at + cell_part[index].xy;
}
// 奥行きの層の番号を layer_from へ入れ、層の間のどこかを返す
float layers_at(float near_z) {
    if (cells_split.x < 0.5) { layer_from = int(floor(near_z)); return fract(near_z); }
    layer_from = whole_number(layer_base.xy);
    return layer_base.z;
}
"""
)


def flowing(numbers: Mapping[str, float], moment: ClockMoment) -> tuple[bool, bool]:
    """模様が横縦と奥行きへ流れるクリップか

    今の速さだけで見ると、キーで速さが 0 を通るフレームだけ「流れない」になり、そのフレームの
    模様が前からの式へ戻って 1 枚だけ入れ替わる
    """
    across, through = (
        any(numbers[name] != 0.0 or name in moment.moving for name in names)
        for names in (("speed_x", "speed_y"), ("speed_z",))
    )
    return across, through


def moved_cells(
    kind: str,
    moment: ClockMoment,
    *,
    travel: tuple[float, float],
    flows: tuple[bool, bool],
    cell: tuple[float, float],
    start_cell: tuple[float, float],
    steps: Sequence[tuple[float, float]],
    depth: float,
) -> dict[str, Sequence[Vector]]:
    """流れるノイズの、升目の番号と端数

    ``travel`` は流れた長さ、``cell`` は升目の大きさ（どちらも合成の画素） ``steps`` は重ねる
    段ごとの（倍率, 足す数）、``depth`` は奥行きの層 ``flows`` は横縦と奥行きが流れるクリップか、
    ``start_cell`` は頭での升目の大きさ どこから別の乱数で引くかを決めるので、時刻で変えない
    """
    base: list[Vector] = []
    part: list[Vector] = []
    seen = _SEEN * moment.pixel_scale / min(start_cell)
    layer = math.floor(depth)
    split = moment.time >= SPLIT_AFTER and any(flows)
    split = split or abs(layer) >= EXACT_LIMIT
    for scale, shift in steps:
        places = [travel[axis] / cell[axis] * scale + shift for axis in (0, 1)]
        numbers = [math.floor(place) for place in places]
        base.append((*whole(numbers[0]), *whole(numbers[1])))
        split = split or max(abs(place) for place in places) >= EXACT_LIMIT
        limit = _CELL_LIMIT[kind] + math.ceil(seen * scale) if flows[0] else _NEVER
        part.append((places[0] - numbers[0], places[1] - numbers[1], limit, 0.0))
    layer_limit = _LAYER_LIMIT[kind] if flows[1] else _NEVER
    return {
        "cell_base": base,
        "cell_part": part,
        "layer_base": [(*whole(layer), depth - layer, layer_limit)],
        "cells_split": [(1.0 if split else 0.0, 0.0, 0.0, 0.0)],
    }
