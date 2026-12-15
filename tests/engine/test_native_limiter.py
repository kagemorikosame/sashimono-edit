"""リミッターの Rust の版（#607）が numpy の版と同じ音を出すか

本番は Rust の版（``native/src/limiter.rs``）を通り、numpy の版（``limit_numpy``
``reduction_numpy``）は比べるために残してある 2 つが食い違うと、Rust へ移した日から書き出しの
音量やリミッターの効き方が黙って変わる
"""

from __future__ import annotations

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sashimono import native
from sashimono.effects.audio import AudioContext
from sashimono.effects.limiter import limit, limit_numpy, reduction, reduction_numpy

RATE = 48_000


def _loud(frames: int, channels: int, seed: int, scale: float = 1.5) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return (rng.standard_normal((frames, channels)) * scale).astype(np.float32)


def _assert_same_sound(rust: np.ndarray, python: np.ndarray) -> None:
    # 違ってよいのは対数と指数の丸めの分だけ float32 の 1 単位ほど
    assert rust.dtype == python.dtype == np.float32
    assert rust.shape == python.shape
    np.testing.assert_allclose(rust, python, rtol=1e-6, atol=1e-7)


@pytest.mark.parametrize("channels", [1, 2, 6])
@pytest.mark.parametrize("release", [10.0, 150.0, 1000.0])
def test_the_rust_limiter_matches_the_numpy_one(channels: int, release: float) -> None:
    """同じ音と値で、Rust の版と numpy の版が同じ音を返す

    食い違うと、移した版から山の抑え方（絞る量と戻る速さ）が変わり、書き出しの音量が前の版と
    合わなくなる チャンネルの数と戻る速さの端も通す
    """
    samples = _loud(RATE, channels, seed=channels)
    values = {"ceiling": -1.0, "release": release}
    context = AudioContext(0, RATE, RATE)
    _assert_same_sound(limit(samples, values, context), limit_numpy(samples, values, context))


def test_the_part_read_only_as_history_is_silent_in_both() -> None:
    """前の音として読んだだけの所（``keep_from`` より前）は、どちらの版も 0 にする

    Rust の版が頭まで書くと、ミキサが前の音を読み直した分が 2 度鳴る
    """
    samples = _loud(RATE, 2, seed=3)
    values = {"ceiling": -3.0, "release": 150.0}
    context = AudioContext(0, RATE, RATE, keep_from=12_345)
    rust = limit(samples, values, context)
    _assert_same_sound(rust, limit_numpy(samples, values, context))
    assert not rust[:12_345].any()
    assert rust[12_345:].any()


def test_quiet_sound_is_returned_as_it_is() -> None:
    """上限を越えない音は、受け取った配列をそのまま返す（写さない）

    写すと、山の無い大半のクリップで 1 区切りごとに配列を 1 本余計に作り、Rust へ移して
    軽くしたはずの所が重くなる numpy の版も同じ物を返す
    """
    samples = _loud(4_800, 2, seed=4, scale=0.1)
    values = {"ceiling": 0.0, "release": 150.0}
    context = AudioContext(0, RATE, 4_800)
    assert limit(samples, values, context) is samples
    assert limit_numpy(samples, values, context) is samples


def test_float64_and_strided_input_is_limited_like_numpy() -> None:
    """float64 の音や飛び飛びの切り出しを渡しても、numpy の版と同じ float32 の音を返す

    Rust の側は C の並びの float32 しか読まない 包みが写さずに渡すと、呼ぶ所によって
    例外で止まる
    """
    wide = _loud(9_600, 4, seed=5).astype(np.float64)
    samples = wide[::2, ::2]
    assert not samples.flags.c_contiguous
    values = {"ceiling": -6.0, "release": 50.0}
    context = AudioContext(0, RATE, len(samples))
    _assert_same_sound(limit(samples, values, context), limit_numpy(samples, values, context))


def test_a_nan_sample_does_not_silence_the_rest() -> None:
    """NaN の標本が 1 つあっても、その後の音は NaN にならない（numpy の版とわざと違う所）

    numpy の版は NaN を絞る量に混ぜ、その後のクリップの音がすべて NaN（書き出しで無音か雑音）に
    なる Rust の版は山を数える所で NaN を飛ばす
    """
    samples = _loud(4_800, 2, seed=6)
    samples[100, 0] = np.nan
    out = limit(samples, {"ceiling": -1.0, "release": 150.0}, AudioContext(0, RATE, 4_800))
    assert np.isnan(out[100, 0])
    assert np.isfinite(np.delete(out, 100, axis=0)).all()


@settings(max_examples=60, deadline=None)
@given(
    frames=st.integers(1, 3_000),
    channels=st.integers(1, 3),
    ceiling=st.floats(-20.0, 20.0),
    release=st.floats(10.0, 1000.0),
    keep=st.integers(0, 3_500),
    scale=st.floats(0.01, 20.0),
    seed=st.integers(0, 2**32 - 1),
)
def test_any_values_in_range_match_numpy(
    frames: int, channels: int, ceiling: float, release: float, keep: int, scale: float, seed: int
) -> None:
    """欄の範囲の値ならどれでも、Rust の版が numpy の版と同じ音を返す

    決めた値の試験だけでは、上限が音より大きい・前の音が全部の長さを越えるなどの端で
    食い違っても気付けない
    """
    samples = _loud(frames, channels, seed=seed, scale=scale)
    values = {"ceiling": ceiling, "release": release}
    context = AudioContext(0, RATE, frames, keep_from=keep)
    rust = limit(samples, values, context)
    python = limit_numpy(samples, values, context)
    assert (rust is samples) == (python is samples)
    _assert_same_sound(np.asarray(rust), np.asarray(python))


@pytest.mark.parametrize("interval", [1 / RATE, 0.1 / 20])
def test_the_rust_reduction_matches_the_numpy_one(interval: float) -> None:
    """絞る量の均し方が numpy の版と同じ 音量の見積もり（#494）もこれを通る

    食い違うと、AI が音量をそろえるときの見積もりと、実際に書き出した音量がずれる
    """
    rng = np.random.default_rng(7)
    wanted = np.where(rng.random(20_000) < 0.05, rng.random(20_000), 0.0)
    np.testing.assert_allclose(
        reduction(wanted, interval, 0.15), reduction_numpy(wanted, interval, 0.15), rtol=1e-9
    )


def test_aliasing_and_readonly_arrays_are_refused() -> None:
    """入力と出力に同じ配列や読み出し専用の配列を渡すと、黙って書かずに例外にする

    同じ配列を許すと書いた値を読み直して音が変わり、読み出し専用の配列へ書くと numpy が
    分け合っている別の配列（素材の写し）まで書き換わる
    """
    samples = _loud(100, 2, seed=8)
    with pytest.raises(ValueError, match="同じ配列"):
        native.limiter_limit(samples, samples, 0.5, 0.99, 0)
    frozen = np.empty_like(samples)
    frozen.flags.writeable = False
    with pytest.raises(ValueError, match="書き込める"):
        native.limiter_limit(samples, frozen, 0.5, 0.99, 0)
    with pytest.raises(ValueError, match="形が違う"):
        native.limiter_limit(samples, np.empty((100, 1), np.float32), 0.5, 0.99, 0)
    with pytest.raises(ValueError, match="長さが違う"):
        native.limiter_reduction(np.zeros(3), np.zeros(4), 0.9)


def test_a_missing_extension_says_how_to_build_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """拡張が無いときは、何を走らせれば直るかを言う例外にする

    素の ModuleNotFoundError のままだと、開発者は Rust の部品を組む道具があることに
    気付けない
    """
    import sys

    monkeypatch.setitem(sys.modules, native.EXTENSION, None)
    with pytest.raises(native.ExtensionMissingError, match=r"build_native\.py"):
        native.limiter_reduction(np.zeros(1), np.zeros(1), 0.5)


def test_misaligned_input_is_copied_before_rust_reads_it() -> None:
    """型の幅に揃っていない配列を渡しても、包みが揃えた写しを渡し numpy の版と同じ音を返す

    揃えずに渡すと、Rust が揃っていない場所を読む（約束を破る）か、例外で止まる
    """
    raw = np.zeros(4_800 * 2 * 4 + 1, dtype=np.uint8)
    samples = np.frombuffer(raw.data, dtype=np.float32, count=4_800 * 2, offset=1).reshape(-1, 2)
    assert not samples.flags.aligned
    loud = _loud(4_800, 2, seed=9)
    raw[1:] = np.frombuffer(loud.tobytes(), dtype=np.uint8)
    values = {"ceiling": -1.0, "release": 150.0}
    context = AudioContext(0, RATE, 4_800)
    _assert_same_sound(limit(samples, values, context), limit_numpy(samples, values, context))
    # 揃えずに直に渡せば、Rust の口（PyO3）が読む前に断る
    with pytest.raises(BufferError, match="aligned"):
        native.limiter_limit(samples, np.empty_like(loud), 0.5, 0.99, 0)
