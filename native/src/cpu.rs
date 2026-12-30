//! この機械の CPU が持つ命令を調べる（#665）
//!
//! Python の標準には調べる口が無い numpy の中の表は公開の口ではなく、版が変わると消えうる

use pyo3::prelude::*;

/// AVX-512 を使えるか OS がレジスタを守るかまで見る（守らない OS では、CPU が持っていても偽）
fn has_avx512() -> bool {
    #[cfg(target_arch = "x86_64")]
    {
        std::arch::is_x86_feature_detected!("avx512f")
    }
    #[cfg(not(target_arch = "x86_64"))]
    {
        false
    }
}

/// [`has_avx512`] を Python から呼ぶ口
#[pyfunction]
fn cpu_has_avx512() -> bool {
    has_avx512()
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(cpu_has_avx512, module)?)?;
    Ok(())
}
