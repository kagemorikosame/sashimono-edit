//! このプロセスのメモリを測る（#454 #455 を #612 で Rust へ移した）
//!
//! 止まりの記録（`sashimono.stall_watch`）とメモリの内訳の測り（`tools/bench_memory.py`）が読む
//! 2 つの数（バイト）を、3 つの OS でそろえた意味で返す
//!
//! - 載っている分（resident） 今この時点で物理メモリに載っている分 Windows は作業セット、
//!   Linux は `VmRSS`、macOS は `resident_size` 前の Python の版はほかの OS で起動からの山
//!   （`ru_maxrss`）を出していて、減ったことを読めなかった
//! - 自分だけの分（private） ほかのプロセスと分け合わず、このプロセスだけが確保した分
//!   物理に載っているか退避されているかを問わない 増え続けているかを見るのはこちら
//!   Windows はコミット（`PrivateUsage`）、Linux は無名の載っている分と退避の和
//!   （`RssAnon` + `VmSwap`）、macOS は `phys_footprint`（アクティビティモニタの「メモリ」）
//!   Windows だけは確保して 1 度も触っていない頁まで数えるので、ほかの OS より大きく出る
//!
//! 測れない OS（上の 3 つ以外）と、OS が答えを返さなかったときは `None` 診断のための値なので、
//! 呼ぶ側は止めずに欄を空にする

use pyo3::prelude::*;

/// ある時点のメモリ（バイト）
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Usage {
    pub resident: u64,
    pub private: u64,
}

/// 今のメモリ 測れなければ `None`
pub fn current() -> Option<Usage> {
    platform::current()
}

/// Linux の `/proc/self/status` の文から読む 試験で文を渡せるように OS の呼び出しと分ける
///
/// 単位は kB（実際は KiB）と決まっている 欄が 1 つでも無ければ `None`（古い核は `RssAnon` を
/// 持たない 4.5 より前）
pub fn parse_status(text: &str) -> Option<Usage> {
    let field = |name: &str| -> Option<u64> {
        let line = text.lines().find(|line| line.starts_with(name))?;
        let value = line[name.len()..].split_whitespace().next()?;
        value.parse::<u64>().ok()?.checked_mul(1024)
    };
    let resident = field("VmRSS:")?;
    let private = field("RssAnon:")?.checked_add(field("VmSwap:").unwrap_or(0))?;
    Some(Usage { resident, private })
}

#[cfg(windows)]
mod platform {
    use super::Usage;
    use std::ffi::c_void;

    /// `PROCESS_MEMORY_COUNTERS_EX`（psapi.h） 並びが 1 つでもずれると別の欄を読む
    // 欄の多くは読まないが、核が書く並びと大きさを合わせるために全部並べる
    #[allow(dead_code)]
    #[repr(C)]
    #[derive(Default)]
    struct Counters {
        cb: u32,
        page_fault_count: u32,
        peak_working_set_size: usize,
        working_set_size: usize,
        quota_peak_paged_pool_usage: usize,
        quota_paged_pool_usage: usize,
        quota_peak_non_paged_pool_usage: usize,
        quota_non_paged_pool_usage: usize,
        pagefile_usage: usize,
        peak_pagefile_usage: usize,
        private_usage: usize,
    }

    // K32 の名前は kernel32 に入っている psapi.dll を読まずに済み、crate も足さない
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetCurrentProcess() -> *mut c_void;
        fn K32GetProcessMemoryInfo(process: *mut c_void, counters: *mut Counters, cb: u32) -> i32;
    }

    pub fn current() -> Option<Usage> {
        let mut counters = Counters {
            cb: size_of::<Counters>() as u32,
            ..Counters::default()
        };
        // SAFETY: GetCurrentProcess は自分を指す仮のハンドルを返すだけで閉じなくてよい
        // counters は cb に書いた大きさの書ける場所で、呼んでいる間だけ貸す
        let ok =
            unsafe { K32GetProcessMemoryInfo(GetCurrentProcess(), &mut counters, counters.cb) };
        if ok == 0 {
            return None;
        }
        Some(Usage {
            resident: counters.working_set_size as u64,
            private: counters.private_usage as u64,
        })
    }
}

#[cfg(target_os = "linux")]
mod platform {
    use super::Usage;

    pub fn current() -> Option<Usage> {
        // statm は頁の数で、無名の分と退避の分を分けて持たない status は文だが 1 回 2 KB ほどで、
        // 止まりの記録（1 回の止まりに 1 度）には十分速い
        let text = std::fs::read_to_string("/proc/self/status").ok()?;
        super::parse_status(&text)
    }
}

#[cfg(target_os = "macos")]
mod platform {
    use super::Usage;

    /// `task_vm_info`（mach/task_info.h）の `phys_footprint` まで 後ろの欄は読まないので並べない
    /// 渡す数（`TASK_VM_INFO_REV1_COUNT`）で、核はここまでだけを書く
    // 欄の多くは読まないが、核が書く並びを合わせるために phys_footprint まで全部並べる
    #[allow(dead_code)]
    #[repr(C)]
    #[derive(Default)]
    struct TaskVmInfo {
        virtual_size: u64,
        region_count: i32,
        page_size: i32,
        resident_size: u64,
        resident_size_peak: u64,
        device: u64,
        device_peak: u64,
        internal: u64,
        internal_peak: u64,
        external: u64,
        external_peak: u64,
        reusable: u64,
        reusable_peak: u64,
        purgeable_volatile_pmap: u64,
        purgeable_volatile_resident: u64,
        purgeable_volatile_virtual: u64,
        compressed: u64,
        compressed_peak: u64,
        compressed_lifetime: u64,
        phys_footprint: u64,
    }

    const TASK_VM_INFO: i32 = 22;
    const KERN_SUCCESS: i32 = 0;

    // libc の crate にも同じ宣言があるが、古い扱い（mach2 へ移れ）で clippy が警告を出す
    // 使うのは 2 つだけなので、crate を足さずに書く
    unsafe extern "C" {
        static mach_task_self_: u32;
        fn task_info(task: u32, flavor: i32, info: *mut i32, count: *mut u32) -> i32;
    }

    pub fn current() -> Option<Usage> {
        let mut info = TaskVmInfo::default();
        // natural_t（4 バイト）で数える 欄の数ではない
        let mut count = (size_of::<TaskVmInfo>() / size_of::<u32>()) as u32;
        // SAFETY: mach_task_self_ は起動時に決まり書き換わらない info は count に書いた大きさの
        // 書ける場所で、呼んでいる間だけ貸す
        let status = unsafe {
            task_info(
                mach_task_self_,
                TASK_VM_INFO,
                (&mut info as *mut TaskVmInfo).cast(),
                &mut count,
            )
        };
        if status != KERN_SUCCESS {
            return None;
        }
        Some(Usage {
            resident: info.resident_size,
            private: info.phys_footprint,
        })
    }
}

#[cfg(not(any(windows, target_os = "linux", target_os = "macos")))]
mod platform {
    use super::Usage;

    pub fn current() -> Option<Usage> {
        None
    }
}

/// [`current`] を Python から呼ぶ口 `(載っている分, 自分だけの分)` のバイト 測れなければ `None`
#[pyfunction]
fn memory_usage() -> Option<(u64, u64)> {
    current().map(|usage| (usage.resident, usage.private))
}

/// [`parse_status`] を Python から呼ぶ口 Linux の読み方を、Linux でない機械の試験でも通すため
#[pyfunction]
fn memory_parse_status(text: &str) -> Option<(u64, u64)> {
    parse_status(text).map(|usage| (usage.resident, usage.private))
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(memory_usage, module)?)?;
    module.add_function(wrap_pyfunction!(memory_parse_status, module)?)?;
    Ok(())
}
