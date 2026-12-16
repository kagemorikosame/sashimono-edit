//! Sashimono Edit の Rust で書いた部品（拡張モジュール `sashimono.native._ext`）
//!
//! 機能ごとに 1 つのモジュールを置き、そのモジュールの `register` で Python へ出す関数を足す
//! Python の側は `src/sashimono/native/` の薄い包みから呼ぶ（型の写しは `_ext.pyi`）
//! 名前は `<機能>_<動き>` にそろえる 1 つの拡張に平たく並ぶので、頭で機能を分ける
//!
//! 足し方は docs/development.md の「Rust で部品を書く」

use pyo3::prelude::*;

mod buffers;
mod ipc;
mod limiter;
mod memory;

#[pymodule]
fn _ext(module: &Bound<'_, PyModule>) -> PyResult<()> {
    ipc::register(module)?;
    limiter::register(module)?;
    memory::register(module)?;
    Ok(())
}
