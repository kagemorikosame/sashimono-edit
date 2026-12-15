//! Python から渡された配列（バッファの約束を持つ物 numpy の配列など）を Rust の切れ端として扱う
//!
//! 重い計算の間は GIL を放す（`Python::detach`） 放さないと、音を作る係が回している間
//! 画面の係が Python の行を進められず、再生や操作が引っかかる 放した後は `PyBuffer` の
//! 借り物を閉包へ渡せない（Send でない）ので、場所と長さだけを [`Area`] に写して渡す

use std::ptr::NonNull;

use pyo3::buffer::{Element, PyBuffer};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// 連続した配列の場所と長さ GIL を放した閉包へ渡すための入れ物
///
/// 元の `PyBuffer` を生かしている間だけ使う `PyBuffer` を持っている間は、numpy が配列の
/// 大きさを変えたり捨てたりしない（バッファを貸している配列は resize を断る）
pub struct Area<T> {
    pointer: NonNull<T>,
    length: usize,
}

// SAFETY: 中身は数の並びだけで、指す先は呼ぶ側の PyBuffer が生かしている 書き込む Area は
// 読む Area と重ならないことを `separate` で確かめてから渡す
unsafe impl<T: Send> Send for Area<T> {}

impl<T> Area<T> {
    /// 読むための切れ端
    ///
    /// # Safety
    /// 元の `PyBuffer` が生きていて、同じ所へ書く切れ端が無いこと
    pub unsafe fn slice(&self) -> &[T] {
        // SAFETY: 呼ぶ側が上の約束を守る
        unsafe { std::slice::from_raw_parts(self.pointer.as_ptr(), self.length) }
    }

    /// 書くための切れ端
    ///
    /// # Safety
    /// 元の `PyBuffer` が生きていて、ほかに同じ所を読み書きする切れ端が無いこと
    pub unsafe fn slice_mut(&mut self) -> &mut [T] {
        // SAFETY: 呼ぶ側が上の約束を守る
        unsafe { std::slice::from_raw_parts_mut(self.pointer.as_ptr(), self.length) }
    }

    fn range(&self) -> (usize, usize) {
        let start = self.pointer.as_ptr() as usize;
        (start, start + self.length * size_of::<T>())
    }
}

/// C の並びで連続した配列の場所 飛び飛びの配列（numpy の切り出し `a[::2]` など）は断る
/// 包みの側で `np.ascontiguousarray` を通してから渡す
pub fn readable<T: Element>(buffer: &PyBuffer<T>, name: &str) -> PyResult<Area<T>> {
    let slice = buffer
        .as_slice_ptr()
        .ok_or_else(|| PyValueError::new_err(format!("{name} は C の並びで連続した配列にする")))?;
    // 型の幅に揃っているかは PyBuffer::get が確かめ、揃っていなければ BufferError で断る
    let pointer = slice.cast::<T>();
    Ok(Area {
        pointer,
        length: slice.len(),
    })
}

/// 書き込める連続した配列の場所 読み出し専用の配列へ書くと、numpy が共有している
/// 別の配列（読み込んだ素材の写しなど）を黙って書き換える
pub fn writable<T: Element>(buffer: &PyBuffer<T>, name: &str) -> PyResult<Area<T>> {
    if buffer.readonly() {
        return Err(PyValueError::new_err(format!(
            "{name} は書き込める配列にする"
        )));
    }
    readable(buffer, name)
}

/// 読む配列と書く配列が重なっていないか 重なったまま進めると、書いた値を後で読み直して
/// 結果が Python の版と変わるうえ、Rust の約束（同じ所を指す &[T] と &mut [T]）も破る
pub fn separate<A, B>(read: &Area<A>, write: &Area<B>) -> PyResult<()> {
    let (read_start, read_end) = read.range();
    let (write_start, write_end) = write.range();
    if read_start < write_end && write_start < read_end {
        return Err(PyValueError::new_err("入力と出力に同じ配列を渡せない"));
    }
    Ok(())
}

/// 2 次元（行, 列）の形 1 次元や 3 次元を渡されたときは、何が違うのかを言って断る
pub fn shape_2d<T: Element>(buffer: &PyBuffer<T>, name: &str) -> PyResult<(usize, usize)> {
    match buffer.shape() {
        [rows, columns] => Ok((*rows, *columns)),
        other => Err(PyValueError::new_err(format!(
            "{name} は 2 次元（標本, チャンネル）の配列にする: {} 次元",
            other.len()
        ))),
    }
}
