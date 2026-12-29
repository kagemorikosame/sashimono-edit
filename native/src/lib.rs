//! Sashimono Edit の Rust で書いた部品（拡張モジュール `sashimono.native._ext`）
//!
//! 機能ごとに 1 つのモジュールを置き、そのモジュールの `register` で Python へ出す関数を足す
//! Python の側は `src/sashimono/native/` の薄い包みから呼ぶ（型の写しは `_ext.pyi`）
//! 名前は `<機能>_<動き>` にそろえる 1 つの拡張に平たく並ぶので、頭で機能を分ける
//!
//! 足し方は docs/development.md の「Rust で部品を書く」

use pyo3::prelude::*;

mod buffers;
mod cpu;
// 外の AI の通り道は、守りを試した Windows・Linux・macOS だけで組む（PR #637 の Copilot）
#[cfg(any(windows, target_os = "linux", target_os = "macos"))]
mod ipc;
mod limiter;
mod memory;
mod mesh3d;
mod raster;
mod safe_io;

#[pymodule]
fn _ext(module: &Bound<'_, PyModule>) -> PyResult<()> {
    cpu::register(module)?;
    #[cfg(any(windows, target_os = "linux", target_os = "macos"))]
    ipc::register(module)?;
    limiter::register(module)?;
    memory::register(module)?;
    mesh3d::register(module)?;
    raster::register(module)?;
    safe_io::register(module)?;
    Ok(())
}
