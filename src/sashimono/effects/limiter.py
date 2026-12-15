"""音の山を上限で抑えるリミッター（#414）

通しの確かめで、作品の音量が配信の基準（-14 LUFS）に 3.8〜6 LU 届かなかった 全部のクリップへ
同じだけ掛ける ``normalize_loudness`` は、一瞬の山が天井（-1 dBFS）に当たった所で止まるため
山だけを抑えれば、平均の大きさ（ラウドネス）を上げられる

**先の音を読まない** ミキサは前の音しか読み直さない（:attr:`EffectDefinition.audio_history`）
先読みのあるリミッター（山の手前から絞り始める物）は、出す音を遅らせないと作れず、遅らせると
同じクリップの絵と音がずれる ここでは山の標本で即座に絞り、そこから ``release`` で戻す
上限を越える標本は 1 つも出ない（掛ける量は標本ごとに上限から決める）

戻り方は指数 ある標本の絞る量は、それまでの標本の絞りたい量を経過時間で減らした物の最大
前の音は ``release`` の :data:`_HISTORY_TIMES` 倍だけ読む それより前の山の名残は e の -10 乗
（約 0.005%）で、聞き分けられない 塊の切り方が違っても同じ音になる

計算は Rust（``native/src/limiter.rs`` #607）で標本ごとに 1 度だけ通す numpy の版
（:func:`limit_numpy` :func:`reduction_numpy`）は、指数の最大を対数の累積の最大
（``np.maximum.accumulate``）に直して求めていて、途中の配列を 8 本ほど作る 比べる間は消さずに
残し、同じ入力で同じ値になることを試験が、速さを ``tools/bench_native.py`` が見る
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import numpy as np

from sashimono import native

if TYPE_CHECKING:
    from sashimono.effects.audio import AudioContext

__all__ = [
    "CEILING_DB_RANGE",
    "DEFAULT_CEILING_DB",
    "DEFAULT_RELEASE_MS",
    "RELEASE_MS_RANGE",
    "limit",
    "limit_numpy",
    "limiter_history",
    "reduction",
    "reduction_numpy",
]

#: 上限（dBFS）の範囲と既定 既定は配信の多くが求める -1 dBTP（音量をそろえる道具の天井と同じ）
#: リミッターはトラックの音量と定位の前に掛かる 0 dB を越える値は、トラックの音量を下げたときに
#: 書き出しで止まる所をそろえるために使う（:func:`ceiling_before_fader`） 0 dB で止めると、-6 dB の
#: トラックの山は -7 dBFS で止まり、その分だけ平均も基準に届かない（#499） ミキサはクリップの音を
#: 途中で [-1, 1] に切らないので、越えた値も浮動小数のままトラックの音量で下がる
CEILING_DB_RANGE = (-20.0, 20.0)
DEFAULT_CEILING_DB = -1.0
#: 戻る速さ（ミリ秒） 短いと話し声の 1 音ごとに音量が揺れて濁り（歪み）、長いと山の後の言葉まで
#: 小さく聞こえる 話し声で山の後の音節（100〜200 ms）を潰さない長さを既定にした
RELEASE_MS_RANGE = (10.0, 1000.0)
DEFAULT_RELEASE_MS = 150.0
#: 前の音を読む長さ（戻る速さの何倍） 名残が e の -10 乗まで減る所
_HISTORY_TIMES = 10.0


def _release_seconds(values: dict[str, float]) -> float:
    low, high = RELEASE_MS_RANGE
    return float(np.clip(values.get("release", DEFAULT_RELEASE_MS), low, high)) / 1000.0


def limiter_history(values: dict[str, float]) -> float:
    """前の音を読む長さ（秒）"""
    return _release_seconds(values) * _HISTORY_TIMES


def ceiling_before_fader(ceiling_db: float, fader_db: float) -> float:
    """後に掛かる倍率 ``fader_db`` の分を引いた、リミッターの欄に置ける上限

    置く所と、抑えた後の見積もり（#494）が同じ式を通る 範囲で止まると、書き出しで止まる所は
    頼んだ上限から離れる
    """
    low, high = CEILING_DB_RANGE
    return float(np.clip(ceiling_db - fader_db, low, high))


def reduction(wanted: np.ndarray, interval: float, release: float) -> np.ndarray:
    """絞りたい量の並び（``interval`` 秒おき）を、戻る速さ ``release`` 秒で均した絞る量

    リミッターと、抑えた後の音量の見積もり（#494）が同じ式を通る 別々に書くと見積もりがずれる
    """
    # C の並びで整列した配列だけを Rust へ渡す（揃っていれば写さない） 整列していない配列を
    # Rust が読むと、型の幅に揃っていない場所から読むことになる
    source = np.require(wanted, dtype=np.float64, requirements=["C", "A"])
    out = np.empty(len(source), dtype=np.float64)
    native.limiter_reduction(source, out, math.exp(-interval / release))
    return out


def reduction_numpy(wanted: np.ndarray, interval: float, release: float) -> np.ndarray:
    """:func:`reduction` の numpy の版 Rust の版と比べるために残す（本番では呼ばない）"""
    step = -interval / release
    index = np.arange(len(wanted), dtype=np.float64)
    # 絞る量 h[n] = max(wanted[n], h[n-1] * a) a = e^step
    # = a^n * max_{k<=n}(wanted[k] * a^-k) を対数で求める 0 は -inf で最大に効かない
    with np.errstate(divide="ignore"):
        logs = np.log(wanted) - index * step
    return np.asarray(np.exp(np.maximum.accumulate(logs) + index * step))


def _ceiling(values: dict[str, float]) -> float:
    low, high = CEILING_DB_RANGE
    return float(
        10.0 ** (float(np.clip(values.get("ceiling", DEFAULT_CEILING_DB), low, high)) / 20.0)
    )


def limit(samples: np.ndarray, values: dict[str, float], context: AudioContext) -> np.ndarray:
    """``ceiling`` dBFS を越える山を絞る 左右は同じだけ絞る（定位を動かさない）

    1 つも越えなければ受け取った配列をそのまま返す（写さない） 越えたときは float32 の
    新しい配列を返す
    """
    if len(samples) == 0:
        return samples
    source = np.require(samples, dtype=np.float32, requirements=["C", "A"])
    out = np.empty_like(source)
    keep = min(max(context.keep_from, 0), len(samples))
    decay = math.exp(-1.0 / max(context.sample_rate, 1) / _release_seconds(values))
    if not native.limiter_limit(source, out, _ceiling(values), decay, keep):
        return samples
    return out


def limit_numpy(samples: np.ndarray, values: dict[str, float], context: AudioContext) -> np.ndarray:
    """:func:`limit` の numpy の版 Rust の版と比べるために残す（本番では呼ばない）"""
    if len(samples) == 0:
        return samples
    ceiling = _ceiling(values)
    peaks = np.abs(samples).max(axis=1).astype(np.float64)
    # 標本ごとの絞りたい量（0 は絞らない） 上限より大きい標本だけが正になる
    wanted = 1.0 - np.minimum(1.0, ceiling / np.maximum(peaks, 1e-12))
    if not np.any(wanted > 0.0):
        return samples
    keep = min(max(context.keep_from, 0), len(samples))
    held = reduction_numpy(wanted, 1.0 / max(context.sample_rate, 1), _release_seconds(values))
    gain = (1.0 - held).astype(np.float32)
    out = samples * gain[:, None]
    if keep:
        # 前の音として読んだだけの所は使われない 長さだけそろえる
        out[:keep] = 0.0
    return np.asarray(out, dtype=np.float32)
