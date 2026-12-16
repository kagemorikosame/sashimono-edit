//! Windows の通り道 名前付きパイプ（#559 の Python の版の守りをそのまま移した）
//!
//! Win32 の関数は自分で宣言する 使うのは kernel32 と advapi32 の 30 ほどだけで、windows-sys の
//! crate を足すと、組み込む crate とその使用許諾の写しが OS ごとに増える

use std::ffi::c_void;
use std::ptr::{null, null_mut};
use std::sync::{Mutex, PoisonError};
use std::time::Duration;

use super::{Failure, deadline};

type Handle = isize;
type Bool = i32;

#[repr(C)]
struct Overlapped {
    internal: usize,
    internal_high: usize,
    offset: u32,
    offset_high: u32,
    event: Handle,
}

#[repr(C)]
struct SecurityAttributes {
    length: u32,
    descriptor: *mut c_void,
    inherit: Bool,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateNamedPipeW(
        name: *const u16,
        open_mode: u32,
        pipe_mode: u32,
        instances: u32,
        out_size: u32,
        in_size: u32,
        default_timeout: u32,
        attributes: *const SecurityAttributes,
    ) -> Handle;
    fn ConnectNamedPipe(pipe: Handle, overlapped: *mut Overlapped) -> Bool;
    fn CreateFileW(
        name: *const u16,
        access: u32,
        share: u32,
        attributes: *const c_void,
        disposition: u32,
        flags: u32,
        template: Handle,
    ) -> Handle;
    fn ReadFile(
        file: Handle,
        buffer: *mut c_void,
        size: u32,
        read: *mut u32,
        overlapped: *mut Overlapped,
    ) -> Bool;
    fn WriteFile(
        file: Handle,
        buffer: *const c_void,
        size: u32,
        written: *mut u32,
        overlapped: *mut Overlapped,
    ) -> Bool;
    fn GetOverlappedResult(
        file: Handle,
        overlapped: *mut Overlapped,
        moved: *mut u32,
        wait: Bool,
    ) -> Bool;
    fn CancelIoEx(file: Handle, overlapped: *mut Overlapped) -> Bool;
    fn CreateEventW(
        attributes: *const c_void,
        manual: Bool,
        initial: Bool,
        name: *const u16,
    ) -> Handle;
    fn SetEvent(event: Handle) -> Bool;
    fn ResetEvent(event: Handle) -> Bool;
    fn WaitForSingleObject(handle: Handle, milliseconds: u32) -> u32;
    fn WaitForMultipleObjects(
        count: u32,
        handles: *const Handle,
        all: Bool,
        milliseconds: u32,
    ) -> u32;
    fn CloseHandle(handle: Handle) -> Bool;
    fn WaitNamedPipeW(name: *const u16, milliseconds: u32) -> Bool;
    fn GetNamedPipeServerProcessId(pipe: Handle, process: *mut u32) -> Bool;
    fn GetNamedPipeClientProcessId(pipe: Handle, process: *mut u32) -> Bool;
    fn OpenProcess(access: u32, inherit: Bool, process: u32) -> Handle;
    // 戻りの型は memory.rs の宣言と合わせる（同じ関数を違う形で宣言すると clippy が断る）
    fn GetCurrentProcess() -> *mut c_void;
    fn LocalFree(memory: *mut c_void) -> *mut c_void;
    fn GetLastError() -> u32;
}

#[link(name = "advapi32")]
unsafe extern "system" {
    fn OpenProcessToken(process: Handle, access: u32, token: *mut Handle) -> Bool;
    fn GetTokenInformation(
        token: Handle,
        class: i32,
        information: *mut c_void,
        length: u32,
        returned: *mut u32,
    ) -> Bool;
    fn ConvertSidToStringSidW(sid: *mut c_void, text: *mut *mut u16) -> Bool;
    fn ConvertStringSidToSidW(text: *const u16, sid: *mut *mut c_void) -> Bool;
    fn ConvertStringSecurityDescriptorToSecurityDescriptorW(
        text: *const u16,
        revision: u32,
        descriptor: *mut *mut c_void,
        size: *mut u32,
    ) -> Bool;
    fn GetSecurityInfo(
        handle: Handle,
        kind: i32,
        information: u32,
        owner: *mut *mut c_void,
        group: *mut *mut c_void,
        dacl: *mut *mut c_void,
        sacl: *mut *mut c_void,
        descriptor: *mut *mut c_void,
    ) -> u32;
    fn ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor: *mut c_void,
        revision: u32,
        information: u32,
        text: *mut *mut u16,
        length: *mut u32,
    ) -> Bool;
}

const INVALID_HANDLE: Handle = -1;
const PIPE_ACCESS_DUPLEX: u32 = 0x0000_0003;
const FILE_FLAG_OVERLAPPED: u32 = 0x4000_0000;
const FILE_FLAG_FIRST_PIPE_INSTANCE: u32 = 0x0008_0000;
const PIPE_TYPE_BYTE: u32 = 0;
const PIPE_READMODE_BYTE: u32 = 0;
const PIPE_WAIT: u32 = 0;
const PIPE_REJECT_REMOTE_CLIENTS: u32 = 0x0000_0008;
const PIPE_UNLIMITED_INSTANCES: u32 = 255;
const GENERIC_READ: u32 = 0x8000_0000;
const GENERIC_WRITE: u32 = 0x4000_0000;
const OPEN_EXISTING: u32 = 3;
const SECURITY_SQOS_PRESENT: u32 = 0x0010_0000;
const SECURITY_IDENTIFICATION: u32 = 0x0001_0000;
const ERROR_FILE_NOT_FOUND: u32 = 2;
const ERROR_ACCESS_DENIED: u32 = 5;
const ERROR_BROKEN_PIPE: u32 = 109;
const ERROR_PIPE_BUSY: u32 = 231;
const ERROR_NO_DATA: u32 = 232;
const ERROR_PIPE_NOT_CONNECTED: u32 = 233;
const ERROR_PIPE_CONNECTED: u32 = 535;
const ERROR_IO_PENDING: u32 = 997;
const WAIT_OBJECT_0: u32 = 0;
const WAIT_TIMEOUT: u32 = 0x102;
const INFINITE: u32 = 0xFFFF_FFFF;
const TOKEN_QUERY: u32 = 0x0008;
const TOKEN_USER: i32 = 1;
const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
const SDDL_REVISION_1: u32 = 1;
const SE_KERNEL_OBJECT: i32 = 6;
const DACL_SECURITY_INFORMATION: u32 = 0x0000_0004;
/// パイプの中の溜め（バイト） 1 通の大きさはこれに縛られない（溜めを越える分は読まれるまで待つ）
const BUFFER: u32 = 64 * 1024;
/// パイプの名前の頭 後ろにユーザーの SID を付ける 名前付きパイプの名前は同じ PC の全部の
/// ユーザーで 1 つの並びなので、ユーザーごとに分ける
const PREFIX: &str = r"\\.\pipe\SashimonoEdit-mcp-";

fn last_error() -> u32 {
    // SAFETY: 引数の無い問い合わせ
    unsafe { GetLastError() }
}

fn os(what: &str, code: u32) -> Failure {
    Failure::Os(format!("{what}に失敗しました（Windows のエラー {code}）"))
}

/// NUL で終わる UTF-16 途中に NUL があれば断る（そこで名前が切れ、別の名前を開く）
fn wide(text: &str) -> Result<Vec<u16>, Failure> {
    if text.contains('\0') {
        return Err(Failure::Invalid("名前に NUL がある".into()));
    }
    Ok(text.encode_utf16().chain(Some(0)).collect())
}

/// `LocalAlloc` で返された UTF-16 の文字を読んで放す
///
/// # Safety
/// `text` は Windows が返した NUL で終わる文字で、ほかに放す所が無いこと
unsafe fn take_local_text(text: *mut u16) -> String {
    let mut length = 0;
    // SAFETY: NUL で終わる（呼ぶ側の約束）
    while unsafe { *text.add(length) } != 0 {
        length += 1;
    }
    // SAFETY: 上で数えた長さだけ読む
    let value = String::from_utf16_lossy(unsafe { std::slice::from_raw_parts(text, length) });
    // SAFETY: Windows が LocalAlloc で返した物
    unsafe { LocalFree(text.cast()) };
    value
}

/// 閉じ忘れないハンドル
struct Owned(Handle);

impl Drop for Owned {
    fn drop(&mut self) {
        if self.0 != 0 && self.0 != INVALID_HANDLE {
            // SAFETY: 自分だけが持つハンドル
            unsafe { CloseHandle(self.0) };
        }
    }
}

fn new_event() -> Result<Owned, Failure> {
    // SAFETY: 名前の無い手動で下ろすイベントを作る
    let event = unsafe { CreateEventW(null(), 1, 0, null()) };
    if event == 0 {
        return Err(os("待つ合図を作るの", last_error()));
    }
    Ok(Owned(event))
}

/// 止める・取り消す合図
pub struct Event(Owned);

// SAFETY: イベントのハンドルはどのスレッドから使ってもよい
unsafe impl Send for Event {}
// SAFETY: 同上 立てる・下ろす・見るは OS がまとめて守る
unsafe impl Sync for Event {}

impl Event {
    pub fn new() -> Result<Self, Failure> {
        Ok(Self(new_event()?))
    }

    pub fn set(&self) {
        // SAFETY: 自分が持つイベント
        unsafe { SetEvent(self.0.0) };
    }

    pub fn clear(&self) {
        // SAFETY: 自分が持つイベント
        unsafe { ResetEvent(self.0.0) };
    }

    pub fn is_set(&self) -> bool {
        // SAFETY: 待たずに見るだけ
        unsafe { WaitForSingleObject(self.0.0, 0) == WAIT_OBJECT_0 }
    }

    pub fn wait(&self, timeout: Option<Duration>) -> Result<bool, Failure> {
        // SAFETY: 自分が持つイベントを待つ
        let waited = unsafe { WaitForSingleObject(self.0.0, milliseconds(timeout)) };
        match waited {
            WAIT_OBJECT_0 => Ok(true),
            WAIT_TIMEOUT => Ok(false),
            _ => Err(os("合図を待つの", last_error())),
        }
    }
}

/// 重ねた入出力 1 つの終わり方
enum Io {
    Done(u32),
    Failed(u32),
    Cancelled,
    TimedOut,
}

fn milliseconds(timeout: Option<Duration>) -> u32 {
    // 正の端数はミリ秒へ切り上げる 切り捨てると wait(0.0005) が 0（待たずに見るだけ）になる
    // （PR #637 の CodeRabbit） 0 はそのまま 0 で、INFINITE（0xFFFFFFFF）にならないよう 1 つ手前で止める
    timeout.map_or(INFINITE, |wait| {
        u32::try_from(wait.as_nanos().div_ceil(1_000_000))
            .map_or(INFINITE - 1, |value| value.min(INFINITE - 1))
    })
}

/// 待つ関数へ渡すミリ秒（Python の口 `ipc_wait_milliseconds`）
pub fn wait_milliseconds(timeout: Option<Duration>) -> i64 {
    i64::from(milliseconds(timeout))
}

/// 重ねた入出力を 1 つ始め、終わるか合図か上限まで待つ
///
/// 合図か上限で止めたら、取り消しが済むまで待ってから戻る 済む前に受け皿や OVERLAPPED を
/// 捨てると、OS が後から消えた所へ書く 待つこと自体の失敗（WAIT_FAILED）は取り消しと取り違えずに
/// 失敗として返す（取り消していないのに取り消したと外の AI へ返さない PR #566 の CodeRabbit）
fn overlapped(
    handle: Handle,
    timeout: Option<Duration>,
    cancels: &[std::sync::Arc<Event>],
    started: Option<&Event>,
    start: impl FnOnce(*mut Overlapped) -> Bool,
) -> Result<Io, Failure> {
    let event = new_event()?;
    let mut request = Box::new(Overlapped {
        internal: 0,
        internal_high: 0,
        offset: 0,
        offset_high: 0,
        event: event.0,
    });
    let pointer: *mut Overlapped = &mut *request;
    let mut moved = 0_u32;
    if start(pointer) != 0 {
        // その場で終わった 運んだ量は OVERLAPPED から読む
        // SAFETY: 終わった入出力の結果を読むだけ
        if unsafe { GetOverlappedResult(handle, pointer, &mut moved, 0) } == 0 {
            return Ok(Io::Failed(last_error()));
        }
        return Ok(Io::Done(moved));
    }
    let code = last_error();
    if code != ERROR_IO_PENDING {
        return Ok(Io::Failed(code));
    }
    let mut handles = vec![event.0];
    handles.extend(cancels.iter().map(|item| item.0.0));
    let count = u32::try_from(handles.len()).unwrap_or(u32::MAX);
    // 入出力を出し終えた ここから後に相手が閉じれば、出した読みが終わって気付ける
    // started を立てる前に止めの合図を見る 立っていれば立てずに取り消す 立ててから見ると、
    // 止めた後に見張りが始まったと取られ、外の AI の編集が始まりうる（PR #637 の CodeRabbit）
    let waited = match started {
        Some(_) if cancels.iter().any(|item| item.is_set()) => WAIT_OBJECT_0 + 1,
        _ => {
            if let Some(event) = started {
                event.set();
            }
            // SAFETY: どのハンドルもこの呼び出しの間生きている（合図は呼ぶ側の Arc が持つ）
            unsafe { WaitForMultipleObjects(count, handles.as_ptr(), 0, milliseconds(timeout)) }
        }
    };
    if waited == WAIT_OBJECT_0 {
        // SAFETY: 終わった入出力の結果を読むだけ
        if unsafe { GetOverlappedResult(handle, pointer, &mut moved, 0) } == 0 {
            return Ok(Io::Failed(last_error()));
        }
        return Ok(Io::Done(moved));
    }
    let failure = last_error();
    // SAFETY: 自分が始めた入出力だけを取り消し、取り消しが済むまで待つ
    unsafe {
        CancelIoEx(handle, pointer);
        GetOverlappedResult(handle, pointer, &mut moved, 1);
    }
    if waited == WAIT_TIMEOUT {
        return Ok(Io::TimedOut);
    }
    if waited > WAIT_OBJECT_0 && waited < WAIT_OBJECT_0 + count {
        return Ok(Io::Cancelled);
    }
    Err(os("パイプの読み書きを待つの", failure))
}

/// プロセスを動かしているユーザーの SID（文字の形）
fn token_user_sid(process: Handle) -> Result<String, Failure> {
    let mut token: Handle = 0;
    // SAFETY: 問い合わせの権限だけで開く
    if unsafe { OpenProcessToken(process, TOKEN_QUERY, &mut token) } == 0 {
        return Err(os("プロセスの権限を開くの", last_error()));
    }
    let token = Owned(token);
    let mut size = 0_u32;
    // SAFETY: 大きさだけを問う（受け皿は無し）
    unsafe { GetTokenInformation(token.0, TOKEN_USER, null_mut(), 0, &mut size) };
    // TOKEN_USER の頭は指し先なので、指し先の並びにそろえた受け皿で受ける
    let mut buffer = vec![0_usize; (size as usize).div_ceil(size_of::<usize>()).max(1)];
    // SAFETY: 受け皿は size バイト以上ある
    if unsafe {
        GetTokenInformation(
            token.0,
            TOKEN_USER,
            buffer.as_mut_ptr().cast(),
            size,
            &mut size,
        )
    } == 0
    {
        return Err(os("ユーザーを読むの", last_error()));
    }
    // TOKEN_USER の頭は SID_AND_ATTRIBUTES で、その頭が SID への指し先
    let sid = buffer[0] as *mut c_void;
    let mut text = null_mut();
    // SAFETY: sid は受け皿の中を指す（受け皿はこの関数の終わりまで生きている）
    if unsafe { ConvertSidToStringSidW(sid, &mut text) } == 0 {
        return Err(os("SID を文字にするの", last_error()));
    }
    // SAFETY: Windows が返した文字
    Ok(unsafe { take_local_text(text) })
}

pub fn current_user() -> Result<String, Failure> {
    // SAFETY: 自分のプロセスの擬似ハンドル（閉じなくてよい）
    token_user_sid(unsafe { GetCurrentProcess() } as Handle)
}

/// SDDL の SID（`LA` などの別名も）を `S-1-5-…` の形に直す
///
/// Windows は SDDL へ書き戻すとき、よく知られた SID を別名で書く 組み込みの Administrator で
/// 動かすと今のユーザーが `LA` になる（CI の機械） 文字のまま比べると、正しい権限を違うと見誤る
pub fn canonical_user(text: &str) -> Result<String, Failure> {
    let name = wide(text)?;
    let mut sid = null_mut();
    // SAFETY: NUL で終わる文字を渡す
    if unsafe { ConvertStringSidToSidW(name.as_ptr(), &mut sid) } == 0 {
        return Err(os("SID を読むの", last_error()));
    }
    let mut out = null_mut();
    // SAFETY: Windows が返した SID
    let converted = unsafe { ConvertSidToStringSidW(sid, &mut out) };
    let code = last_error();
    // SAFETY: Windows が LocalAlloc で返した物
    unsafe { LocalFree(sid) };
    if converted == 0 {
        return Err(os("SID を文字にするの", code));
    }
    // SAFETY: Windows が返した文字
    Ok(unsafe { take_local_text(out) })
}

/// Windows の名前は SID だけで決まり、環境で変わらない
pub fn endpoints() -> Result<Vec<String>, Failure> {
    Ok(vec![endpoint(None)?])
}

pub fn endpoint(tag: Option<&str>) -> Result<String, Failure> {
    let sid = current_user()?;
    Ok(match tag {
        Some(tag) => format!("{PREFIX}{sid}-{tag}"),
        None => format!("{PREFIX}{sid}"),
    })
}

/// `pid` のプロセスが今のユーザーで動いているか 開けない（別のユーザーの物）なら違うと見る
fn process_is_same_user(pid: u32) -> bool {
    // SAFETY: 問い合わせの権限だけで開く
    let process = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if process == 0 {
        return false;
    }
    let process = Owned(process);
    match (token_user_sid(process.0), current_user()) {
        (Ok(theirs), Ok(ours)) => theirs == ours,
        _ => false,
    }
}

/// 受け口に付ける権限（自分で放す）
struct Descriptor(*mut c_void);

impl Drop for Descriptor {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: ConvertStringSecurityDescriptorToSecurityDescriptorW が返した物
            unsafe { LocalFree(self.0) };
        }
    }
}

/// アプリの受け口 次に繋ぐ相手を待つパイプを 1 本持ち続け、名前を手放さない
pub struct Listener {
    name: Vec<u16>,
    descriptor: Descriptor,
    /// 次の相手を待つパイプ 繋がったら次の物を作ってから入れ替える
    pending: Mutex<Owned>,
}

// SAFETY: 権限は作った後は読むだけ パイプのハンドルは Mutex で守る
unsafe impl Send for Listener {}
// SAFETY: 同上
unsafe impl Sync for Listener {}

impl Listener {
    pub fn bind(name: &str) -> Result<Self, Failure> {
        let wide_name = wide(name)?;
        // 今のユーザーの SID だけに全部を許し、親から受け継がない（D:P） 既定の DACL は
        // Everyone に読み取りを許す SYSTEM と管理者も書かない 書くと、別の管理者のユーザーが
        // 作品を読める
        let sddl = wide(&format!("D:P(A;;GA;;;{})", current_user()?))?;
        let mut descriptor = null_mut();
        // SAFETY: NUL で終わる文字を渡し、返った物は Descriptor が放す
        if unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl.as_ptr(),
                SDDL_REVISION_1,
                &mut descriptor,
                null_mut(),
            )
        } == 0
        {
            return Err(os("パイプの権限を作るの", last_error()));
        }
        let descriptor = Descriptor(descriptor);
        let first = create(&wide_name, &descriptor, true)?;
        Ok(Self {
            name: wide_name,
            descriptor,
            pending: Mutex::new(first),
        })
    }

    pub fn accept(&self, stop: &std::sync::Arc<Event>) -> Result<Option<Connection>, Failure> {
        loop {
            let handle = self
                .pending
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .0;
            let outcome = overlapped(handle, None, std::slice::from_ref(stop), None, |pointer| {
                // SAFETY: pointer は overlapped が終わりまで持つ
                unsafe { ConnectNamedPipe(handle, pointer) }
            })?;
            let connected = match outcome {
                Io::Done(_) | Io::Failed(ERROR_PIPE_CONNECTED) => true,
                Io::Cancelled => return Ok(None),
                // 上限なしで待つので来ない 来たら繋がらなかったと見る
                Io::TimedOut | Io::Failed(_) => false,
            };
            // 次のパイプを作ってから、繋がった物（または失敗した物）を手放す 先に手放すと、
            // 作るまでの間に名前のパイプが 1 本も無い時ができ、同じユーザーの別のアプリに同じ
            // 名前を作られうる
            if connected && stop.is_set() {
                // 繋がった時には止めるよう頼まれていた 新しい待ち受けを作らず、受けた接続は
                // 閉じる時（close）に待ち受けと一緒に閉じる
                return Ok(None);
            }
            let replacement = create(&self.name, &self.descriptor, false)?;
            let previous = std::mem::replace(
                &mut *self.pending.lock().unwrap_or_else(PoisonError::into_inner),
                replacement,
            );
            if connected {
                return Ok(Some(Connection {
                    handle: previous,
                    server: true,
                }));
            }
            // 繋ぐ途中で相手が消えた 失敗した物はここで閉じる（previous を捨てる）
            drop(previous);
        }
    }

    pub fn security(&self) -> Result<String, Failure> {
        let handle = self
            .pending
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .0;
        let mut descriptor = null_mut();
        let mut dacl = null_mut();
        // SAFETY: 受け皿はこの関数の終わりまで生きている 返った物は下で放す
        let code = unsafe {
            GetSecurityInfo(
                handle,
                SE_KERNEL_OBJECT,
                DACL_SECURITY_INFORMATION,
                null_mut(),
                null_mut(),
                &mut dacl,
                null_mut(),
                &mut descriptor,
            )
        };
        if code != 0 {
            return Err(os("パイプの権限を読むの", code));
        }
        let descriptor = Descriptor(descriptor);
        let mut text = null_mut();
        // SAFETY: Windows が返した権限を文字にする
        if unsafe {
            ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor.0,
                SDDL_REVISION_1,
                DACL_SECURITY_INFORMATION,
                &mut text,
                null_mut(),
            )
        } == 0
        {
            return Err(os("権限を文字にするの", last_error()));
        }
        // SAFETY: Windows が返した文字
        Ok(unsafe { take_local_text(text) })
    }
}

fn create(name: &[u16], descriptor: &Descriptor, first: bool) -> Result<Owned, Failure> {
    let attributes = SecurityAttributes {
        length: u32::try_from(size_of::<SecurityAttributes>()).unwrap_or(u32::MAX),
        descriptor: descriptor.0,
        inherit: 0,
    };
    let mut open_mode = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED;
    if first {
        open_mode |= FILE_FLAG_FIRST_PIPE_INSTANCE;
    }
    // SAFETY: 名前は NUL で終わり、権限は Listener が生かしている
    let handle = unsafe {
        CreateNamedPipeW(
            name.as_ptr(),
            open_mode,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            // 本数は OS に絞らせない 同時の接続の数は Python の側（席と待ち）で抑える OS の上限に
            // 当てると、次を待つパイプを作れずに受け付けが終わり、以後誰も繋がれない
            PIPE_UNLIMITED_INSTANCES,
            BUFFER,
            BUFFER,
            0,
            &attributes,
        )
    };
    if handle == INVALID_HANDLE || handle == 0 {
        let code = last_error();
        if first && (code == ERROR_ACCESS_DENIED || code == ERROR_PIPE_BUSY) {
            return Err(Failure::InUse(
                "同じ名前の受け口が先にある（別の Sashimono Edit が受け付けているか、名前を横取りした物）"
                    .into(),
            ));
        }
        return Err(os("パイプを作るの", code));
    }
    Ok(Owned(handle))
}

/// 1 本の接続 アプリの側（server）か `--mcp` の側か
pub struct Connection {
    handle: Owned,
    server: bool,
}

// SAFETY: パイプのハンドルはどのスレッドから使ってもよい 読み書きは呼ぶごとに別の OVERLAPPED を使う
unsafe impl Send for Connection {}
// SAFETY: 同上
unsafe impl Sync for Connection {}

impl Connection {
    pub fn connect(name: &str, wait: Duration) -> Result<Self, Failure> {
        let wide_name = wide(name)?;
        let until = deadline(wait);
        loop {
            // SAFETY: NUL で終わる名前を渡す
            let handle = unsafe {
                CreateFileW(
                    wide_name.as_ptr(),
                    GENERIC_READ | GENERIC_WRITE,
                    0,
                    null(),
                    OPEN_EXISTING,
                    // 相手に自分の権限を借りさせない（名乗りを確かめるだけを許す）
                    // 重ねた入出力で開く 答えを待つ読みを、外の AI の取り消しで止められるように
                    SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION | FILE_FLAG_OVERLAPPED,
                    0,
                )
            };
            if handle != INVALID_HANDLE && handle != 0 {
                return Ok(Self {
                    handle: Owned(handle),
                    server: false,
                });
            }
            let code = last_error();
            match code {
                ERROR_FILE_NOT_FOUND => {
                    return Err(Failure::NotFound("受け口が無い".into()));
                }
                // 権限で断られた パイプは今のユーザーの物ではない
                ERROR_ACCESS_DENIED => {
                    return Err(Failure::Denied("受け口の権限で断られた".into()));
                }
                ERROR_PIPE_BUSY => {}
                _ => return Err(os("アプリの受け口を開くの", code)),
            }
            // 期限が表せないほど先なら、空くまで待ち続ける（WaitNamedPipeW の上限まで 1 回ずつ）
            let remaining =
                until.map(|until| until.saturating_duration_since(std::time::Instant::now()));
            if remaining.is_some_and(|left| left.is_zero()) {
                return Err(Failure::Timeout("受け口が空かない".into()));
            }
            let wait = milliseconds(remaining).max(1);
            // SAFETY: NUL で終わる名前を渡す
            unsafe { WaitNamedPipeW(wide_name.as_ptr(), wait) };
        }
    }

    pub fn read(
        &self,
        size: usize,
        timeout: Option<Duration>,
        cancels: &[std::sync::Arc<Event>],
        started: Option<&Event>,
    ) -> Result<Option<Vec<u8>>, Failure> {
        let want = u32::try_from(size).unwrap_or(u32::MAX);
        // 受け皿は取り消しが済むまで生かす（overlapped が戻るまでこの関数が持つ）
        // 0 で埋めない 1 回で届くのはパイプの溜めの分（64 KiB）までなので、大きく取った受け皿を
        // 毎回埋めると、上限に近い 1 通で読むたびに無駄に書く（#611 の速さの測りで遅くなった）
        let mut buffer: Vec<u8> = Vec::with_capacity(want as usize);
        let handle = self.handle.0;
        let pointer = buffer.as_mut_ptr();
        let outcome = overlapped(handle, timeout, cancels, started, |request| {
            // SAFETY: 受け皿と OVERLAPPED は入出力が終わるか取り消しが済むまで生きている
            unsafe { ReadFile(handle, pointer.cast(), want, null_mut(), request) }
        })?;
        match outcome {
            Io::Done(moved) => {
                // SAFETY: ReadFile が頭から moved バイトを書いた（moved は受け皿の大きさ以下）
                unsafe { buffer.set_len((moved as usize).min(buffer.capacity())) };
                Ok(Some(buffer))
            }
            Io::Failed(ERROR_BROKEN_PIPE | ERROR_NO_DATA | ERROR_PIPE_NOT_CONNECTED) => {
                Ok(Some(Vec::new()))
            }
            Io::Failed(code) => Err(os("パイプの読み書き", code)),
            Io::Cancelled => Ok(None),
            Io::TimedOut => Err(Failure::Timeout("相手が時間内に何も送らなかった".into())),
        }
    }

    pub fn write(
        &self,
        data: &[u8],
        timeout: Option<Duration>,
        cancels: &[std::sync::Arc<Event>],
    ) -> Result<Option<usize>, Failure> {
        let size = u32::try_from(data.len()).unwrap_or(u32::MAX);
        let handle = self.handle.0;
        let pointer = data.as_ptr();
        let outcome = overlapped(handle, timeout, cancels, None, |request| {
            // SAFETY: 書く物と OVERLAPPED は入出力が終わるか取り消しが済むまで生きている
            unsafe { WriteFile(handle, pointer.cast(), size, null_mut(), request) }
        })?;
        match outcome {
            Io::Done(moved) => Ok(Some(moved as usize)),
            Io::Failed(ERROR_BROKEN_PIPE | ERROR_NO_DATA | ERROR_PIPE_NOT_CONNECTED) => Ok(Some(0)),
            Io::Failed(code) => Err(os("パイプの読み書き", code)),
            Io::Cancelled => Ok(None),
            Io::TimedOut => Err(Failure::Timeout("相手が答えを受け取らなかった".into())),
        }
    }

    /// 相手のプロセスが今のユーザーで動いているか
    ///
    /// パイプの持ち主（owner）では見ない 管理者として動かしたアプリの物は持ち主が
    /// Administrators の組になり、同じ人のアプリを別のユーザーと見誤る
    pub fn peer_is_same_user(&self) -> bool {
        let mut pid = 0_u32;
        // SAFETY: 相手のプロセスの番号を問うだけ
        let asked = unsafe {
            if self.server {
                GetNamedPipeClientProcessId(self.handle.0, &mut pid)
            } else {
                GetNamedPipeServerProcessId(self.handle.0, &mut pid)
            }
        };
        asked != 0 && process_is_same_user(pid)
    }
}
