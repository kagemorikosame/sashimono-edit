//! 音の山を上限で抑えるリミッター（#414 を #607 で Rust へ移した）
//!
//! 決まり（先を読まない・山の標本で即座に絞る・`release` の指数で戻る）は Python の版
//! （`src/sashimono/effects/limiter.py` の `limit_numpy` と `reduction_numpy`）と同じ
//! numpy には「前の標本の絞る量を減らした物と比べる」繰り返しを書く道が無く、対数を取って
//! 累積の最大で求めていた 配列を 8 本ほど作っては捨てるので、標本の数だけメモリを何度も通る
//! ここでは標本ごとに 1 度だけ通し、途中の配列を作らない
//!
//! 値の違いは対数と指数の丸めの分だけ（相対で 1e-12 ほど） float32 へ戻した後では、
//! ほとんどの標本で同じ値になり、違っても 1 単位（ulp）
//! NaN の標本だけは扱いが違う Python の版は NaN を絞る量に混ぜて、その後の音がすべて NaN に
//! なる ここでは山を数える所で NaN を飛ばし、NaN はその標本にだけ残す

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::buffers::{readable, separate, shape_2d, writable};

/// 絞る量を均す `held[n] = max(wanted[n], held[n-1] * decay)`（`held[-1]` は 0）
///
/// `decay` は 1 標本で戻る割合 `e^(-間隔 / release)`
/// 音量の見積もり（`engine/checks/loudness.py` #494）もこれを通る 別に書くと見積もりがずれる
pub fn reduction(wanted: &[f64], decay: f64, out: &mut [f64]) {
    let mut held = 0.0_f64;
    for (want, slot) in wanted.iter().zip(out.iter_mut()) {
        held = want.max(held * decay);
        *slot = held;
    }
}

/// `ceiling` を越える山を絞った音を `out` へ書く 左右は同じだけ絞る（定位を動かさない）
///
/// 1 つも越えなければ偽を返し、`out` の中身は使わない（呼ぶ側は元の配列をそのまま返す）
/// `keep` より前の標本は前の音として読むだけの所で、0 を書く（長さだけそろえる）
pub fn limit(
    samples: &[f32],
    channels: usize,
    ceiling: f64,
    decay: f64,
    keep: usize,
    out: &mut [f32],
) -> bool {
    let mut held = 0.0_f64;
    let mut over = false;
    let frames = samples
        .chunks_exact(channels)
        .zip(out.chunks_exact_mut(channels));
    for (index, (input, output)) in frames.enumerate() {
        // f32::max は NaN でない方を返す NaN を山に数えない（上の説明）
        let peak = f64::from(input.iter().fold(0.0_f32, |peak, x| peak.max(x.abs())));
        // Python の版と同じ式で求める 越えたかを peak > ceiling で決めると、割った値が丸めで
        // ちょうど 1 になる山（わずかに越えた物）の扱いが Python の版と食い違う
        let wanted = 1.0 - (ceiling / peak.max(1e-12)).min(1.0);
        over |= wanted > 0.0;
        held = wanted.max(held * decay);
        if index < keep {
            output.fill(0.0);
            continue;
        }
        let gain = (1.0 - held) as f32;
        for (slot, value) in output.iter_mut().zip(input) {
            *slot = value * gain;
        }
    }
    over
}

/// [`reduction`] を Python から呼ぶ口 `wanted` と `out` は同じ長さの float64 の配列
#[pyfunction]
fn limiter_reduction(
    py: Python<'_>,
    wanted: PyBuffer<f64>,
    out: PyBuffer<f64>,
    decay: f64,
) -> PyResult<()> {
    let source = readable(&wanted, "wanted")?;
    let mut target = writable(&out, "out")?;
    separate(&source, &target)?;
    if wanted.item_count() != out.item_count() {
        return Err(PyValueError::new_err("wanted と out の長さが違う"));
    }
    py.detach(move || {
        // SAFETY: wanted と out はこの関数の終わりまで生きている 重なりは separate で断った
        unsafe { reduction(source.slice(), decay, target.slice_mut()) }
    });
    Ok(())
}

/// [`limit`] を Python から呼ぶ口 `samples` と `out` は同じ形（標本, チャンネル）の float32 の配列
#[pyfunction]
fn limiter_limit(
    py: Python<'_>,
    samples: PyBuffer<f32>,
    out: PyBuffer<f32>,
    ceiling: f64,
    decay: f64,
    keep: usize,
) -> PyResult<bool> {
    let (_, channels) = shape_2d(&samples, "samples")?;
    if shape_2d(&out, "out")? != shape_2d(&samples, "samples")? {
        return Err(PyValueError::new_err("samples と out の形が違う"));
    }
    if channels == 0 {
        return Ok(false);
    }
    let source = readable(&samples, "samples")?;
    let mut target = writable(&out, "out")?;
    separate(&source, &target)?;
    Ok(py.detach(move || {
        // SAFETY: samples と out はこの関数の終わりまで生きている 重なりは separate で断った
        unsafe {
            limit(
                source.slice(),
                channels,
                ceiling,
                decay,
                keep,
                target.slice_mut(),
            )
        }
    }))
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(limiter_reduction, module)?)?;
    module.add_function(wrap_pyfunction!(limiter_limit, module)?)?;
    Ok(())
}
