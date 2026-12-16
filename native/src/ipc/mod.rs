//! 起動中のアプリと `--mcp` の子をつなぐ通り道（#559 を #611 で Rust へ移し、OS に依らなくした）
//!
//! Windows は名前付きパイプ、Linux と macOS は Unix ドメインソケットを使う 守りは 3 つの OS で同じに保つ
//!
//! - 今のユーザーだけが開ける Windows はパイプの DACL に今のユーザーの SID だけを書く Unix は
//!   ソケットを今のユーザーだけが入れる置き場（0700）に置き、ソケットも 0600 にする
//! - 名前の横取りを断る Windows は最初の 1 本を `FILE_FLAG_FIRST_PIPE_INSTANCE` で作る Unix は
//!   ソケットの隣の錠（`flock`）を取れた 1 つだけが受ける 取れたのに残っているソケットは、前に
//!   落ちたアプリの残りなので消してから作り直す 置き場の持ち主と権限が違えば作らない
//! - 相手の持ち主を確かめる Windows は繋いだパイプのサーバのプロセスのユーザー（SID）を見る
//!   Linux は `SO_PEERCRED` macOS は `getpeereid` で相手のユーザー（uid）を見る アプリの側も、
//!   繋いできた相手が今のユーザーでなければ何も読まずに閉じる（Windows の DACL と同じ働き）
//! - 別の PC からの接続を断る Windows は `PIPE_REJECT_REMOTE_CLIENTS` Unix ドメインソケットは
//!   その PC の中でしか繋がらない
//!
//! ここは運ぶだけで、1 通の形（長さの頭と JSON）と上限は Python の側（`external/pipe.py`）が決める
//! 待つ所はすべて GIL を放し、止める合図（[`IpcEvent`]）と一緒に待つ 合図が立ったら待つのを
//! やめて `None` を返す（Python の側が止めた・取り消したと見分ける）

use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use pyo3::exceptions::{
    PyFileExistsError, PyFileNotFoundError, PyOSError, PyPermissionError, PyTimeoutError,
    PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

#[cfg(any(target_os = "linux", target_os = "macos"))]
mod unix;
#[cfg(any(target_os = "linux", target_os = "macos"))]
use unix as sys;
#[cfg(windows)]
mod windows;
#[cfg(windows)]
use windows as sys;

/// 通り道で起きた失敗 Python の例外の種類で分け、`external/pipe.py` が訳の文へ直す
#[derive(Debug)]
pub enum Failure {
    /// 受け口が無い（アプリが起動していない・設定が切）
    NotFound(String),
    /// 権限で断られた・置き場や相手が今のユーザーの物ではない
    Denied(String),
    /// 同じ名前の受け口が先にある（別の Sashimono か、名前を横取りした物）
    InUse(String),
    /// 上限の時間までに終わらなかった
    Timeout(String),
    /// 渡された名前や値がおかしい
    Invalid(String),
    /// OS の呼び出しの失敗
    Os(String),
}

impl From<Failure> for PyErr {
    fn from(failure: Failure) -> Self {
        match failure {
            Failure::NotFound(text) => PyFileNotFoundError::new_err(text),
            Failure::Denied(text) => PyPermissionError::new_err(text),
            Failure::InUse(text) => PyFileExistsError::new_err(text),
            Failure::Timeout(text) => PyTimeoutError::new_err(text),
            Failure::Invalid(text) => PyValueError::new_err(text),
            Failure::Os(text) => PyOSError::new_err(text),
        }
    }
}

/// 秒の上限を待つ長さへ直す `None` は限り無く待つ
fn limit(timeout: Option<f64>) -> PyResult<Option<Duration>> {
    match timeout {
        None => Ok(None),
        // Duration にできない大きさ（1e30 秒など）は panic させずに断る
        Some(seconds) => Duration::try_from_secs_f64(seconds).map(Some).map_err(|_| {
            PyValueError::new_err("timeout は 0 以上で、表せる大きさの秒か None で渡す")
        }),
    }
}

/// 今から `wait` 後の時刻 時計で表せないほど先なら `None`（限り無く待つのと同じ）
///
/// `Instant` へ足すと、表せる範囲を越えたときに panic する（1e19 秒など）
pub fn deadline(wait: Duration) -> Option<Instant> {
    Instant::now().checked_add(wait)
}

/// 1 回の読みで取る受け皿の上限（バイト） 読みは届いた分だけを返すので、大きく頼まれても
/// ここで切る 頼まれた大きさのまま取ると、途方も無い大きさで確保に失敗して落ちる
const MAX_READ: usize = 1024 * 1024;

/// 止める・取り消す合図 立てるまで待つ所を、読み書きと一緒に待てる（Windows はイベント、
/// Unix は自分宛てのパイプ） 一度立てたら `clear` で下ろすまで立ったまま
#[pyclass(frozen, module = "sashimono.native._ext")]
pub struct IpcEvent {
    inner: Arc<sys::Event>,
}

#[pymethods]
impl IpcEvent {
    #[new]
    fn new() -> PyResult<Self> {
        Ok(Self {
            inner: Arc::new(sys::Event::new()?),
        })
    }

    fn set(&self) {
        self.inner.set();
    }

    fn clear(&self) {
        self.inner.clear();
    }

    fn is_set(&self) -> bool {
        self.inner.is_set()
    }

    /// 立つまで待つ 上限の秒までに立てば真 GIL を放して待つ
    #[pyo3(signature = (timeout))]
    fn wait(&self, py: Python<'_>, timeout: Option<f64>) -> PyResult<bool> {
        let wait = limit(timeout)?;
        let inner = Arc::clone(&self.inner);
        Ok(py.detach(move || inner.wait(wait))?)
    }
}

/// 合図の並びを、GIL を放した閉包へ渡せる形へ写す 元の Python の物は呼ぶ側が持ち続ける
fn events(cancel: &[Bound<'_, IpcEvent>]) -> Vec<Arc<sys::Event>> {
    cancel
        .iter()
        .map(|event| Arc::clone(&event.get().inner))
        .collect()
}

/// アプリの受け口 作った時点で名前を持ち、[`IpcListener::close`] か捨てるまで手放さない
#[pyclass(frozen, module = "sashimono.native._ext")]
pub struct IpcListener {
    inner: Mutex<Option<Arc<sys::Listener>>>,
}

impl IpcListener {
    fn listener(&self) -> PyResult<Arc<sys::Listener>> {
        self.inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
            .ok_or_else(|| PyOSError::new_err("受け口はもう閉じた"))
    }
}

#[pymethods]
impl IpcListener {
    /// `name` の受け口を作る 同じ名前が先にあれば `FileExistsError`
    #[new]
    fn new(py: Python<'_>, name: String) -> PyResult<Self> {
        let listener = py.detach(move || sys::Listener::bind(&name))?;
        Ok(Self {
            inner: Mutex::new(Some(Arc::new(listener))),
        })
    }

    /// 次の接続を待つ `stop` が立ったら `None` 繋いだ相手が今のユーザーでなければ閉じて次を待つ
    ///
    /// 繋がった時に `stop` が立っていたら、受けた接続も渡さずに `None`（止めた後に答えない）
    fn accept(&self, py: Python<'_>, stop: Bound<'_, IpcEvent>) -> PyResult<Option<IpcConnection>> {
        let listener = self.listener()?;
        let stop = Arc::clone(&stop.get().inner);
        let accepted = py.detach(move || listener.accept(&stop))?;
        Ok(accepted.map(IpcConnection::wrap))
    }

    /// 受け口を閉じて名前を手放す 2 回目からは何もしない
    fn close(&self, py: Python<'_>) {
        let taken = self
            .inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        // 最後の持ち手が捨てたときに閉じる（受け付けの途中なら、それが戻ったとき）
        py.detach(move || drop(taken));
    }

    /// 受け口に付いている権限（試験が今のユーザーだけかを確かめる）
    ///
    /// Windows は DACL の SDDL Unix は `uid=<持ち主> mode=<権限> dir_uid=<置き場の持ち主> dir_mode=<置き場の権限>`
    fn security(&self) -> PyResult<String> {
        Ok(self.listener()?.security()?)
    }
}

/// 1 本の接続 読み書きは GIL を放して待ち、合図が立ったら `None` を返す
#[pyclass(frozen, module = "sashimono.native._ext")]
pub struct IpcConnection {
    inner: Mutex<Option<Arc<sys::Connection>>>,
}

impl IpcConnection {
    fn wrap(connection: sys::Connection) -> Self {
        Self {
            inner: Mutex::new(Some(Arc::new(connection))),
        }
    }

    fn connection(&self) -> PyResult<Arc<sys::Connection>> {
        self.inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
            .ok_or_else(|| PyOSError::new_err("接続はもう閉じた"))
    }
}

#[pymethods]
impl IpcConnection {
    /// `size` バイトまで読む（1 回は 1 MiB まで） 届いた分だけを返す 相手が閉じていれば空
    /// 合図が立てば `None` 上限の時間を過ぎたら `TimeoutError`
    ///
    /// `started` を渡すと、読みを OS に登録し終え（Windows は読みを出し、Unix は epoll・kqueue に
    /// 足し）、待たずに見て読めなかったときに立てる その場で読めた（相手がもう閉じていた・
    /// 何かを送っていた）ときは立てずに戻る アプリの見張り（`external/pipe.py`）は、これが
    /// 立つまで答えを作り始めない 立つ前に相手が切れても、読みがすぐ終わって気付ける
    #[pyo3(signature = (size, timeout, cancel, started = None))]
    fn read<'py>(
        &self,
        py: Python<'py>,
        size: usize,
        timeout: Option<f64>,
        cancel: Vec<Bound<'py, IpcEvent>>,
        started: Option<Bound<'py, IpcEvent>>,
    ) -> PyResult<Option<Bound<'py, PyBytes>>> {
        let connection = self.connection()?;
        let wait = limit(timeout)?;
        let cancels = events(&cancel);
        let started = started.map(|event| Arc::clone(&event.get().inner));
        let size = size.min(MAX_READ);
        let got = py.detach(move || connection.read(size, wait, &cancels, started.as_deref()))?;
        Ok(got.map(|data| PyBytes::new(py, &data)))
    }

    /// `data` の頭から書けた分のバイト数を返す 相手が閉じていれば 0 合図が立てば `None`
    #[pyo3(signature = (data, timeout, cancel))]
    fn write(
        &self,
        py: Python<'_>,
        data: &[u8],
        timeout: Option<f64>,
        cancel: Vec<Bound<'_, IpcEvent>>,
    ) -> PyResult<Option<usize>> {
        let connection = self.connection()?;
        let wait = limit(timeout)?;
        let cancels = events(&cancel);
        Ok(py.detach(move || connection.write(data, wait, &cancels))?)
    }

    /// 相手のプロセスが今のユーザーで動いているか 確かめられなければ偽
    fn peer_is_same_user(&self, py: Python<'_>) -> PyResult<bool> {
        let connection = self.connection()?;
        Ok(py.detach(move || connection.peer_is_same_user()))
    }

    /// 接続を閉じる 読み書きの途中なら、それが戻ったときに閉じる
    fn close(&self, py: Python<'_>) {
        let taken = self
            .inner
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .take();
        py.detach(move || drop(taken));
    }
}

/// `name` の受け口へ繋ぐ 受け口が無ければ `FileNotFoundError` 権限で断られた・置き場が
/// 今のユーザーの物でなければ `PermissionError` 満員のまま `timeout` 秒を過ぎたら `TimeoutError`
#[pyfunction]
fn ipc_connect(py: Python<'_>, name: String, timeout: f64) -> PyResult<IpcConnection> {
    let wait = limit(Some(timeout))?.unwrap_or_default();
    let connection = py.detach(move || sys::Connection::connect(&name, wait))?;
    Ok(IpcConnection::wrap(connection))
}

/// 今のユーザーの受け口の名前 `tag` を渡すと、同じ置き場の別の名前（試験が使う）
///
/// Windows は `\\.\pipe\SashimonoEdit-mcp-<SID>[-<tag>]` Unix は今のユーザーだけの置き場の
/// `mcp[-<tag>].sock`
#[pyfunction]
#[pyo3(signature = (tag = None))]
fn ipc_name(tag: Option<String>) -> PyResult<String> {
    if let Some(text) = &tag {
        let valid = !text.is_empty()
            && text.len() <= 40
            && text
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_');
        if !valid {
            return Err(PyValueError::new_err("tag は英数字と - _ の 40 文字まで"));
        }
    }
    Ok(sys::endpoint(tag.as_deref())?)
}

/// `--mcp` の側が繋ぎに行く名前 先頭が [`ipc_name`] の既定の名前で、続くのはアプリが環境に
/// よって選びうるほかの置き場（Linux でアプリと子の `XDG_RUNTIME_DIR` が食い違ったときなど）
/// どの名前も、繋ぐ時に置き場と相手の持ち主を確かめる
#[pyfunction]
fn ipc_endpoints() -> PyResult<Vec<String>> {
    Ok(sys::endpoints()?)
}

/// 今のユーザー Windows は SID Unix は uid
#[pyfunction]
fn ipc_current_user() -> PyResult<String> {
    Ok(sys::current_user()?)
}

/// ユーザーの書き方をそろえる Windows は SDDL の別名（`LA` など）を `S-1-5-…` へ直す
/// Unix はそのまま
#[pyfunction]
fn ipc_canonical_user(text: String) -> PyResult<String> {
    Ok(sys::canonical_user(&text)?)
}

/// 上限の秒を OS の待つ関数へ渡すミリ秒へ直す（試験が切り上げを確かめる 実時間で測ると、
/// Windows の時計の分解能で揺れる PR #637 の CodeRabbit） `None` は限り無く待つ印
#[pyfunction]
#[pyo3(signature = (timeout))]
fn ipc_wait_milliseconds(timeout: Option<f64>) -> PyResult<i64> {
    Ok(sys::wait_milliseconds(limit(timeout)?))
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<IpcEvent>()?;
    module.add_class::<IpcListener>()?;
    module.add_class::<IpcConnection>()?;
    module.add_function(wrap_pyfunction!(ipc_connect, module)?)?;
    module.add_function(wrap_pyfunction!(ipc_name, module)?)?;
    module.add_function(wrap_pyfunction!(ipc_endpoints, module)?)?;
    module.add_function(wrap_pyfunction!(ipc_current_user, module)?)?;
    module.add_function(wrap_pyfunction!(ipc_canonical_user, module)?)?;
    module.add_function(wrap_pyfunction!(ipc_wait_milliseconds, module)?)?;
    Ok(())
}
