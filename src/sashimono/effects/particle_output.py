"""パーティクル出力 自分の絵を粒にして放つ（AviUtl2 の同じ名前の置き方と同じ動き）

``particles``（YMM4 のパーティクルに合わせた物）と分けて持つ あちらは今のフレームの値 1 組で
すべての粒を描くが、こちらは粒ごとに**生まれた時の値**で動く 放つ所を横へ動かすと、放った粒は
その場に残って跡を引く シェーダの項目は今の値しか受け取れないので、粒の位置と向きを CPU で
表にしてから四角として描く（:class:`~sashimono.effects.definition.Quads`）

動き方は AviUtl2 v2.1.6a に描かせた絵から測った（#595 ``tools/aviutl_generator_probes.py`` の
``xpt`` ``ypt`` ``zpt`` ``wpt`` ``vpt``） 乱数で決まる物は 1 粒ずつは合わせられないので、
散らばり方で合わせる
"""

from __future__ import annotations

import functools
import math
from collections.abc import Callable, Mapping
from typing import Any

import numpy as np

from sashimono.core.i18n import tr_later
from sashimono.core.model import AnimatedValue, ParamValue
from sashimono.effects.builtin import PRELUDE
from sashimono.effects.definition import EffectDefinition, QuadMoment, Quads, registry
from sashimono.effects.edges import CAMERA_DISTANCE
from sashimono.effects.spec import GPU_FLOAT_LIMIT, CheckSpec, TrackSpec

__all__ = [
    "MAX_DRAWN",
    "PARTICLE_OUTPUT",
    "drawn_at_head",
    "drawn_range",
    "highest_rate",
    "particle_table",
    "register_particle_output",
]

PARTICLE_OUTPUT = "particle_output"

#: 1 枚に描く粒の上限 画面に掛かる粒だけを数える 越えたら古い粒から描かない
#: ``particles`` の上限と同じ数 重さは粒の面積の合計なので、小さい粒ならこの数でも軽い
MAX_DRAWN = 4096

#: 1 枚で動きを計算する粒の上限 寿命 0 の粒は消えないので、長いクリップでは数が増え続ける
#: 上限が無いと、数分のクリップの終わりで 1 枚の計算だけで秒の単位になる
_MAX_ALIVE = 65536

#: 1 秒に放つ粒の数の上限 これより多いと、時刻の端数の幅の中だけで何万粒にもなる
_MAX_RATE = 1e10

#: 粒の番号の上限 番号は 64 ビットの整数で持ち、時刻を出す時は float へ直すので、float で
#: 正確に数えられる所に置く 越えると、同じ時刻の粒が並ぶか、整数に収まらずに 1 枚も描けない
_MAX_INDEX = 2**53

#: 生まれた時の値がこの大きさに届いたら、壊れた数と見て既定へ戻す
_SOUND = 1e9

#: 生まれた時の値ではなく、1 枚に 1 つの値で使う項目
_SHARED = frozenset({"rate", "stop_before", "seed"})

#: 1 枚で 1 つずつ寿命を見る粒の上限 ふつうは寿命の跳ぶ所や尽きる境目の数千で済む 式で幅を
#: 囲めない曲線（ベジェの制御点の x が 0..1 の外）では、とうに消えた粒を先頭まで調べることに
#: なり、手間が作品の長さに比例する 越えたらそれより古い粒は描かない
_MAX_EXAMINED = 1 << 18

#: 生まれた時の値を覚える 1 区間の粒の数 大きいほど、飛んだ先で要らない粒まで引く
_BLOCK = 1024

#: 1 つの項目で覚える区間の数 続いた :data:`_MAX_ALIVE` 個が端の半端も含めて収まる数より多く取る
#: 足りないと、寿命の無い粒を毎フレーム引き直す
_BLOCKS = _MAX_ALIVE // _BLOCK + 16

_VERTEX = """
#version 430 core
layout(location = 0) in vec2 a_position;
out vec2 v_uv;
out vec2 v_source;
flat out float v_alpha;

uniform vec2 u_size;
uniform vec4 u_content;
uniform float u_pixel_scale;
// 粒 1 つに 3 つ (位置 xyz, 不透明度) (絵の横の向き xyz) (絵の縦の向き xyz)
uniform vec4 u_quads[QUAD_BATCH * 3];

void main() {
    // 粒の中心は、絵の範囲の中央ではなく合成先の真ん中（変形の支点の既定と同じ）
    // 三角形は範囲の中央と回る中心がずれるので、範囲で決めると回した粒が 10 画素ずれる
    vec2 centre = u_size * 0.5;
    // 絵の中身の外へ 1 画素広げる 広げないと、回した粒の縁が四角の端で切れてぎざぎざになる
    vec2 middle = (u_content.xy + u_content.zw) * 0.5;
    vec2 extent = (u_content.zw - u_content.xy) * 0.5 + 1.0;
    v_source = middle + a_position * extent;
    vec2 local = v_source - centre;
    vec4 place = u_quads[gl_InstanceID * 3];
    vec3 at = place.xyz + u_quads[gl_InstanceID * 3 + 1].xyz * local.x
            + u_quads[gl_InstanceID * 3 + 2].xyz * local.y;
    v_alpha = place.w;
    // 奥行きは w に入れる GL が四角の中を遠近に合わせて補うので、傾けた粒の絵も正しく縮む
    // カメラより手前へ来た所は w が 0 以下になり、GL が切り落とす
    float w = 1.0 + at.z / (CAMERA_DISTANCE * u_pixel_scale);
    vec2 pixel = centre * w + at.xy;
    v_uv = vec2(0.0);
    gl_Position = vec4(pixel / u_size * 2.0 - vec2(w), 0.0, w);
}
""".replace("CAMERA_DISTANCE", repr(CAMERA_DISTANCE))

_FRAGMENT = (
    PRELUDE
    + """
in vec2 v_source;
flat in float v_alpha;

void main() {
    vec4 c = sample_pixel(v_source);
    // AviUtl2 は重なった半透明の粒を sRGB の値のまま混ぜる 符号化した値で重ね、描き終えてから
    // エンジンがリニアへ戻す（Quads.encoded）
    vec3 rgb = clamp(c.rgb, 0.0, 1.0);
    rgb = mix(rgb * 12.92, 1.055 * pow(rgb, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, rgb));
    float alpha = c.a * v_alpha;
    frag_color = vec4(rgb * alpha, alpha);
}
"""
)


def _random(index: np.ndarray, salt: int, seed: int) -> np.ndarray:
    """粒の番号ごとの 0..1 の乱数 同じ番号と種ならいつも同じ値

    順に引く乱数にすると、フレームごとに数え始めの番号が変わり、同じ粒の値が入れ替わる
    番号から直に作る（64 ビットの混ぜ合わせ splitmix64 の形）
    """
    with np.errstate(over="ignore"):
        x = index.astype(np.uint64) * np.uint64(0x9E3779B97F4A7C15)
        x += np.uint64((salt * 0xD1342543DE82EF95 + seed * 0xA0761D6478BD642F) % (1 << 64))
        x = (x ^ (x >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
        x = (x ^ (x >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
        x ^= x >> np.uint64(31)
    result: np.ndarray = (x >> np.uint64(11)).astype(np.float64) / float(1 << 53)
    return result


class _Lane:
    """動く項目 1 つの、粒の番号ごとの生まれた時の値 番号の区間（:data:`_BLOCK`）ごとに覚える

    先頭の粒からの表にすると、長いクリップの後ろへ移っただけで、もう居ない粒の値まで全部
    引く（1 時間・1 秒 2000 個で 800 万個） 値は番号だけで決まるので、要る区間だけを引いても、
    先頭から再生した時と途中へ飛んだ時で同じになる
    """

    def __init__(self, value: AnimatedValue, moment: Callable[[np.ndarray], np.ndarray]) -> None:
        self._value = value
        self._moment = moment
        # 区間ごとの表は 1 つ 8KB 項目 1 つの分はここで頭打ちになる
        self._block = functools.lru_cache(maxsize=_BLOCKS)(self._evaluated)

    def _evaluated(self, number: int) -> np.ndarray:
        index = np.arange(number * _BLOCK, (number + 1) * _BLOCK, dtype=np.int64)
        return np.array([self._value.at(float(f)) for f in self._moment(index)], dtype=np.float64)

    def __call__(self, index: np.ndarray) -> np.ndarray:
        found = np.empty(len(index), dtype=np.float64)
        numbers = index // _BLOCK
        # 番号は新しい順に並んでいるので、同じ区間の粒は続いている
        starts = np.flatnonzero(np.diff(numbers, prepend=-1))
        for start, end in zip(starts, [*starts[1:], len(index)], strict=True):
            number = int(numbers[start])
            found[start:end] = self._block(number)[index[start:end] - number * _BLOCK]
        return found


@functools.lru_cache(maxsize=64)
def _walked(value: AnimatedValue, fps: float, per_second: float, offset: float) -> _Lane:
    """1 秒に ``per_second`` 個ずつ生まれる粒の、生まれた時の値

    出力頻度が動かなければ粒の生まれる時刻は変わらないので、クリップで 1 度だけ引けばよい
    毎フレーム引き直すと、寿命の無い粒の数だけ補間を解くことになる
    """
    return _Lane(value, lambda index: _born_frame(index, fps, per_second) + offset)


@functools.lru_cache(maxsize=16)
def _scattered(value: AnimatedValue, length: int, offset: float, seed: int) -> _Lane:
    """動く道筋の時刻を粒ごとに乱数で選んだときの値（移動範囲の座標からランダムに出力）"""
    span = max(length - 1, 0)
    return _Lane(value, lambda index: _random(index, 1, seed) * span + offset)


def highest_rate(duration: float, fps: float) -> float:
    """長さ ``duration`` フレームのクリップで、1 秒に放つ粒の数の上限

    頻度だけで止めると、とても長いクリップの後ろで番号が :data:`_MAX_INDEX` を越える
    今の時刻ではなくクリップの長さで決める 時刻で決めると、粒の間隔がフレームごとに変わる
    """
    # 番号の区間（:data:`_BLOCK`）の終わりまで引くので、その分を空ける
    return min(_MAX_RATE, (_MAX_INDEX - 2 * _BLOCK) * fps / max(duration, 1))


def drawn_at_head(name: str, value: AnimatedValue) -> float:
    """動かさずに使う項目（``stop_before`` と ``seed``）の、描く時に使う値 クリップの頭で読む"""
    return _SPECS[name].scaled_at(value, 0, 1.0)


def drawn_range(
    name: str, value: AnimatedValue, start: float | None = None, end: float | None = None
) -> tuple[float, float]:
    """動く項目の、描く時に使う値の幅 ``start`` を省くとキーの全部で見る

    描く側は壊れた数を既定へ戻す 読み込みの見積もりが生の値で数えると、既定で描いた粒が上限を
    越えて切られても記録が出ない 描く側もここで見て、読み方の違いを作らない
    """
    default = _SPECS[name].default
    # 粒ごとに読まない項目は :meth:`TrackSpec.scaled_at` が、ほかは :meth:`_Births._tidy` が
    # 既定へ戻す 上限が違い、上限ちょうどは前の方だけが壊れた数に入らない
    shared = name in _SHARED
    limit = GPU_FLOAT_LIMIT if shared else _SOUND
    if not value.is_animated:
        level = value.static
        fine = abs(level) <= limit if shared else abs(level) < limit
        return (level, level) if fine else (default, default)
    keys = value.keyframes
    # 粒はフレームの間にも生まれる 整数のフレームの幅で見ると、その間の山で寿命が延びた粒を、
    # 生きているのに飛ばす
    low, high = value.bounds(
        keys[0].frame if start is None else start,
        keys[-1].frame if end is None else end,
        between=True,
    )
    if -limit < low and high < limit:
        return low, high
    # 幅は丸めの分だけ外れうるので、全部が既定になると言うのは、はっきり越えた時だけ
    if low > limit * (1.0 + 1e-9) or high < -limit * (1.0 + 1e-9):
        return default, default
    if math.isnan(low) or math.isnan(high):
        return -limit, limit
    return min(max(low, -limit), default), max(min(high, limit), default)


def _born_frame(index: Any, fps: float, per_second: float) -> Any:
    """``index`` 番目の粒が生まれるフレーム（端数も持つ） 時刻を求める所はどこもこれを使う

    掛ける順を変えると最後の桁が違い、寿命が跳ぶ境目の粒が、頻度にキーを足しただけで消える
    先に掛けて最後に 1 度だけ割ると、割り切れる粒はちょうどのフレームになる
    """
    return index * fps / per_second


class _Births:
    """いま居る粒の番号と、生まれた時刻 値は生まれた時のフレームで引く"""

    def __init__(self, params: Mapping[str, ParamValue], moment: QuadMoment) -> None:
        self._params = params
        self._moment = moment
        self._fps = moment.fps if moment.fps > 0.0 else 60.0
        self._now = moment.frame / self._fps
        rate = params["rate"]
        assert isinstance(rate, AnimatedValue)
        spec = _SPECS["rate"]
        self._per_second = min(
            max(spec.scaled_at(rate, moment.frame, 1.0), 0.0),
            highest_rate(max(moment.duration, moment.frame + 1), self._fps),
        )
        self.seed = round(self.now("seed"))
        self._steady = not rate.is_animated
        self._place(np.zeros(0, dtype=np.int64))
        if self._per_second <= 0.0 or moment.frame < 0:
            return
        # k 番目の粒は k / 出力頻度 秒に生まれる 頻度が動くと、今の頻度で全部の粒の時刻が
        # 決まり直す（5 から 40 へ動かすと、半ばの粒の間隔はどこも今の頻度の間隔だった）
        # 端数で 1 粒遅れないよう、ごく小さい幅を足して切り捨てる
        # 終わりの 出力終了調整 秒は放たない 境目の時刻ちょうどの粒は出る
        # 粒の数の上限より先に当てる 後にすると、放たなかった粒の番号が上限を埋めて、
        # 放つのを止めた後も残るはずの粒が途中で全部消える
        last = moment.duration / self._fps - self.now("stop_before")
        newest = min(
            math.floor(self._now * self._per_second + 1e-6),
            math.floor((last + 1e-6) * self._per_second),
        )
        self._place(self._alive(newest))

    def _place(self, index: np.ndarray) -> None:
        self.index = index
        born = index / self._per_second if len(index) else np.zeros(0)
        self.frame = _born_frame(index, self._fps, self._per_second) if len(index) else born
        self.age = np.maximum(self._now - born, 0.0)

    def _alive(self, newest: int) -> np.ndarray:
        """寿命の残る粒の番号 新しい順に :data:`_MAX_ALIVE` 個まで

        番号の幅ごとに消える時刻（生まれた時刻 + 寿命）の幅を出し、全部が消えた所を丸ごと
        飛ばす 1 粒ずつ見ると、長いクリップの後ろでは、とうに消えた粒を数えるだけで秒の単位に
        なる 生まれた時刻と寿命の幅を別々に出して足すと、寿命が時刻と逆に減って全部が同時に
        消える粒で、いつまでも決まらない 先に新しい粒の番号で切ると、寿命の短い粒が後から
        続く時に、まだ残る古い粒が消える
        """
        life = self._params["lifetime"]
        assert isinstance(life, AnimatedValue)
        found: list[np.ndarray] = []
        room, unseen = _MAX_ALIVE, _MAX_EXAMINED
        # 下で 1 粒ずつ見る時の端数の幅（1e-6）と時刻の丸めより広く取る
        margin = 1e-5 + self._now * 1e-14
        waiting = [(0, newest)] if newest >= 0 else []
        while waiting and room > 0 and unseen > 0:
            low, high = waiting.pop()
            first, last = (_born_frame(n, self._fps, self._per_second) for n in (low, high))
            shortest, longest = drawn_range("lifetime", life, first, last)
            soonest, latest = life.bounds(first, last, between=True, drift=1.0 / self._fps)
            # 寿命 0 以下は消えない 混ざる幅は飛ばさずに分ける
            if shortest > 0.0 and latest < self._now - margin:
                continue
            if longest <= 0.0 or (shortest > 0.0 and soonest > self._now + margin):
                # 幅の中の全部が残っている 1 粒ずつ見なくてよい
                kept = np.arange(high, max(low, high - room + 1) - 1, -1, dtype=np.int64)
                room -= len(kept)
                found.append(kept)
                continue
            if high - low >= _BLOCK:
                middle = (low + high) // 2
                waiting += [(low, middle), (middle + 1, high)]
                continue
            self._place(np.arange(high, low - 1, -1, dtype=np.int64))
            unseen -= len(self.index)
            lives = self.at_birth("lifetime")
            kept = self.index[(lives <= 0.0) | (self.age <= lives + 1e-6)][:room]
            room -= len(kept)
            found.append(kept)
        return np.concatenate(found) if found else np.zeros(0, dtype=np.int64)

    def now(self, name: str) -> float:
        """動かさずに使う項目の、クリップの頭の値"""
        value = self._params[name]
        assert isinstance(value, AnimatedValue)
        return drawn_at_head(name, value)

    def _tidy(self, name: str, numbers: np.ndarray) -> np.ndarray:
        # 壊れた数は既定へ戻す 1 粒の NaN が四角の頂点へ渡ると、画面のどこへ描かれるか決まらない
        spec = _SPECS[name]
        fine = np.isfinite(numbers) & (np.abs(numbers) < _SOUND)
        return np.where(fine, numbers, spec.default)

    def at_birth(self, name: str, *, offset: float = 0.0, scattered: bool = False) -> np.ndarray:
        """粒ごとの、生まれた時の値 ``scattered`` なら道筋の乱数の時刻の値"""
        value = self._params[name]
        assert isinstance(value, AnimatedValue)
        if not value.is_animated or not len(self.index):
            return self._tidy(name, np.full(len(self.index), value.at(0)))
        if scattered:
            lane = _scattered(value, self._moment.duration, offset, self.seed)
            return self._tidy(name, lane(self.index))
        if self._steady:
            return self._tidy(name, _walked(value, self._fps, self._per_second, offset)(self.index))
        return self._tidy(name, np.array([value.at(float(f) + offset) for f in self.frame]))


def _moving(births: _Births, *, scattered: bool) -> tuple[np.ndarray, np.ndarray]:
    """生まれた時に、放つ所が 1 フレームで動く量（右と上が正） 止まっていれば 0

    先のフレームとの差で見る 動いて止まる道筋では、止まったちょうどの粒から動かなくなった
    """

    def change(name: str) -> np.ndarray:
        here = births.at_birth(name, scattered=scattered)
        moved: np.ndarray = births.at_birth(name, offset=1.0, scattered=scattered) - here
        return moved

    return change("emitter_x"), change("emitter_y")


def _tumble(births: _Births, spin: np.ndarray) -> np.ndarray:
    """3D ランダム回転 粒ごとの乱数の軸で乱数の角だけ回す行列（粒の数 x 3 x 3）

    四角を 40 粒描かせた面積の平均は等倍の 0.62 倍で、向きの一様な軸で一様な角だけ回した
    ときの 0.61 と合う 回転の速さを付けると、0 からその速さまでの一様な乱数の速さで、その軸の
    周りに回り続ける（1 秒 10 回転の 75 粒で、1 フレーム 0.7〜59.5 度・平均 31.2 度）
    """
    index, seed = births.index, births.seed
    up = _random(index, 4, seed) * 2.0 - 1.0
    around = _random(index, 5, seed) * 2.0 * math.pi
    flat = np.sqrt(np.maximum(1.0 - up * up, 0.0))
    x, y, z = flat * np.cos(around), flat * np.sin(around), up
    speed = _random(index, 7, seed) * spin
    angle = np.radians(_random(index, 6, seed) * 360.0 + speed * births.age)
    c, s = np.cos(angle), np.sin(angle)
    t = 1.0 - c
    rows = [
        [t * x * x + c, t * x * y - s * z, t * x * z + s * y],
        [t * x * y + s * z, t * y * y + c, t * y * z - s * x],
        [t * x * z - s * y, t * y * z + s * x, t * z * z + c],
    ]
    return np.stack([np.stack(row, axis=-1) for row in rows], axis=-2)


def particle_table(params: Mapping[str, ParamValue], moment: QuadMoment) -> np.ndarray:
    """いま描く粒の表（粒の数 x 12） 新しい粒から並べ、古い粒ほど手前へ重なる

    1 粒は (位置 xyz, 不透明度) (絵の横の向き xyz, 0) (絵の縦の向き xyz, 0) 位置は画面の中央からの
    合成の画素（右と上と奥が正）、向きは大きさを掛けた後の物
    """
    births = _Births(params, moment)
    if not len(births.index):
        return np.zeros((0, 12), dtype=np.float32)
    age = births.age
    zoom = (births.at_birth("size") + births.at_birth("growth") * age) * 0.01
    fading = births.at_birth("transparency") + births.at_birth("fade_speed") * age
    alpha = np.clip(1.0 - fading * 0.01, 0.0, 1.0)

    scattered = params["random_place"] is True
    x = births.at_birth("emitter_x", scattered=scattered)
    y = births.at_birth("emitter_y", scattered=scattered)
    z = births.at_birth("emitter_z", scattered=scattered)
    across = np.zeros(len(age))
    upward = np.zeros(len(age))
    follow, turn_along = params["follow_direction"] is True, params["follow_rotation"] is True
    if follow or turn_along:
        across, upward = _moving(births, scattered=scattered)
    heading = np.arctan2(across, upward)

    spread = births.at_birth("spread")
    aim = births.at_birth("emit_angle") + (_random(births.index, 2, births.seed) - 0.5) * spread
    aim = np.radians(aim)
    travelled = births.at_birth("speed") * age + 0.5 * births.at_birth("acceleration") * age * age
    if follow:
        # 向き 0 は動きの逆へ 動いていない間に生まれた粒は、放つ向きが無く、その場に残る
        aim = aim + heading
        travelled = np.where((across == 0.0) & (upward == 0.0), 0.0, travelled)
    x = x - np.sin(aim) * travelled
    y = y - np.cos(aim) * travelled - 0.5 * births.at_birth("gravity") * age * age

    spin = births.at_birth("spin")
    tumbling = params["tumble"] is True
    # 3D ランダム回転のときの回転の速さは、粒ごとの軸の周りに効く
    turned = births.at_birth("rotation") + (0.0 if tumbling else spin * age)
    angle = np.radians(turned) + (heading if turn_along else 0.0)
    c, s = np.cos(angle), np.sin(angle)
    none = np.zeros(len(age))
    # 時計回りが正（画面で見て） 上が正の座標では (横, 縦) の向きがこうなる
    wide = np.stack([c, -s, none], axis=-1)
    tall = np.stack([s, c, none], axis=-1)
    if tumbling:
        matrix = _tumble(births, spin)
        wide = np.einsum("nij,nj->ni", matrix, wide)
        tall = np.einsum("nij,nj->ni", matrix, tall)

    scale = moment.scale
    place = np.stack([x, y, z], axis=-1) * scale
    seen = (zoom > 1e-4) & (alpha > 0.0) & _on_screen(place, zoom, moment)
    place, wide, tall = place[seen], wide[seen], tall[seen]
    table = np.zeros((len(place), 12), dtype=np.float32)
    table[:, 0:3] = place
    table[:, 3] = alpha[seen]
    table[:, 4:7] = wide * zoom[seen, None]
    table[:, 8:11] = tall * zoom[seen, None]
    return table[:MAX_DRAWN]


def _on_screen(place: np.ndarray, zoom: np.ndarray, moment: QuadMoment) -> np.ndarray:
    """画面に掛かりうる粒か 画面の外の粒は消えずに飛び続け（戻っても来る）ので、描く数から外す

    向きに関わらず収まる円で見る 傾けた粒は円の手前の端ほど大きく映るので、その奥行きで測る
    """
    camera = CAMERA_DISTANCE * moment.scale
    radius = moment.reach * zoom
    near = 1.0 + (place[:, 2] - radius) / camera
    far = 1.0 + (place[:, 2] + radius) / camera
    x = np.abs(place[:, 0])
    y = np.abs(place[:, 1])
    close = near > 1e-3
    width, height = moment.half_width, moment.half_height
    inside = (x - radius <= width * far) & (y - radius <= height * far)
    # 奥行きがカメラの近くをまたぐ粒は、円で測れないので描く側に任せる 全部が後ろなら描かない
    seen: np.ndarray = np.where(close, inside, far > 0.0)
    return seen


_DEGREES = tr_later("度")

_PARAMETERS: tuple[TrackSpec | CheckSpec, ...] = (
    TrackSpec("rate", tr_later("1 秒の数"), 0, 2000, 20, step=0.1),
    TrackSpec("speed", tr_later("速さ"), -10000, 10000, 400, unit=tr_later("px/秒"), pixels=False),
    TrackSpec(
        "acceleration",
        tr_later("加速度"),
        -100000,
        100000,
        0,
        unit=tr_later("px/秒²"),
        pixels=False,
    ),
    TrackSpec("emit_angle", tr_later("放つ角度（0 で下・90 で左）"), -3600, 3600, 0, unit=_DEGREES),
    TrackSpec("spread", tr_later("広がり"), 0, 360, 30, unit=_DEGREES),
    TrackSpec(
        "gravity",
        tr_later("重力"),
        -100000,
        100000,
        0,
        unit=tr_later("px/秒²"),
        pixels=False,
    ),
    TrackSpec(
        "lifetime",
        tr_later("寿命（0 で消えない）"),
        0,
        3600,
        0,
        step=0.01,
        unit=tr_later("秒"),
    ),
    TrackSpec(
        "stop_before",
        tr_later("終わりの放たない時間"),
        0,
        3600,
        0,
        step=0.01,
        unit=tr_later("秒"),
    ),
    # 位置は画面の画素のまま受け取り、表を作り終えてから合成の画素へ縮める（QuadMoment.scale）
    TrackSpec(
        "emitter_x", tr_later("放つ位置 X"), -10000, 10000, 0, step=1, unit="px", pixels=False
    ),
    TrackSpec(
        "emitter_y", tr_later("放つ位置 Y"), -10000, 10000, 0, step=1, unit="px", pixels=False
    ),
    TrackSpec(
        "emitter_z", tr_later("放つ位置 Z"), -10000, 10000, 0, step=1, unit="px", pixels=False
    ),
    TrackSpec("size", tr_later("大きさ"), 0, 10000, 100, unit="%"),
    TrackSpec("growth", tr_later("拡大の速さ"), -10000, 10000, 0, unit=tr_later("%/秒")),
    TrackSpec("rotation", tr_later("回転"), -3600, 3600, 0, unit=_DEGREES),
    TrackSpec("spin", tr_later("回転の速さ"), -36000, 36000, 0, unit=tr_later("度/秒")),
    TrackSpec("transparency", tr_later("透明度"), 0, 100, 0, unit="%"),
    TrackSpec("fade_speed", tr_later("透明になる速さ"), -10000, 10000, 0, unit=tr_later("%/秒")),
    CheckSpec("random_place", tr_later("動く道筋のどこかから放つ"), False),
    CheckSpec("follow_direction", tr_later("放つ角度を動く向きに合わせる"), False),
    CheckSpec("follow_rotation", tr_later("回転を動く向きに合わせる"), False),
    CheckSpec("tumble", tr_later("粒ごとに 3D でばらばらに回す"), False),
    TrackSpec("seed", tr_later("乱数の種"), 0, 100000, 0, step=1),
)

_SPECS: dict[str, TrackSpec] = {s.name: s for s in _PARAMETERS if isinstance(s, TrackSpec)}


def register_particle_output() -> None:
    """一覧へ登録する 何度呼んでも 1 回だけ"""
    if PARTICLE_OUTPUT in registry:
        return
    registry.register(
        EffectDefinition(
            kind=PARTICLE_OUTPUT,
            label=tr_later("パーティクル出力"),
            category=tr_later("動き"),
            parameters=_PARAMETERS,
            fragment_shader=_FRAGMENT,
            quads=Quads(vertex_shader=_VERTEX, table=particle_table, encoded=True),
        )
    )
