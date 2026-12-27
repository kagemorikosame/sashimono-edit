//! Linux と macOS の通り道 Unix ドメインソケット（#611）
//!
//! 置き場（本人の決め 2026-12-16 今のユーザーだけが入れる所を OS ごとに選ぶ）
//!
//! - Linux は `XDG_RUNTIME_DIR`（ログインの間だけある今のユーザーの置き場 systemd が 0700 で作る）の
//!   下の `sashimono-edit` 持ち主が違う・ほかのユーザーに開いている・無いときは
//!   `/tmp/sashimono-edit-<uid>` を 0700 で作る（tmux と同じ形） `/tmp` は誰でも作れるので、
//!   先に別のユーザーが作っていたら使わずに断る（作品の問いを他人の置き場へ送らない）
//! - macOS は `confstr(_CS_DARWIN_USER_TEMP_DIR)` が返す今のユーザーだけの一時の置き場
//!   （`/var/folders/…/T/`）の下の `sashimono-edit` 環境変数の `TMPDIR` は書き換えられるので読まない
//!
//! - OS の置き場の下ではソケットの名前が上限を越える・文字にならないときも `/tmp` の置き場にする
//! - `--mcp` の側は既定の置き場・systemd の決まった置き場（`/run/user/<uid>`）・`/tmp` の置き場を
//!   順に試す 子の環境に `XDG_RUNTIME_DIR` が無くても、アプリが受けうる置き場へ届く
//!
//! どの置き場も、使う前に持ち主が今のユーザーで、ほかのユーザーの権限が無い（0700）ことを
//! 確かめる 置き場の中は今のユーザーしか触れないので、確かめた後に差し替えられることも無い
//!
//! 横取り ソケットの隣の錠（`<名前>.lock` の `flock`）を取れた 1 つだけが受ける 錠は持ち主の
//! プロセスが終われば OS が外すので、落ちたアプリの錠は残らない 錠を取れたのに残っている
//! ソケットは前に落ちたアプリの残りなので、ソケットなら消して作り直す（ソケットでない物は消さない）

use std::ffi::c_int;
#[cfg(target_os = "macos")]
use std::ffi::{CStr, OsStr};
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use super::{Failure, deadline};

/// 置き場の名前 今のユーザーの置き場の下に作る
const FOLDER: &str = "sashimono-edit";
/// ほかのユーザーと組の権限 置き場とソケットにはどれも付けない
const OTHERS: u32 = 0o077;

fn os(what: &str, error: &io::Error) -> Failure {
    Failure::Os(format!("{what}に失敗しました（{error}）"))
}

fn euid() -> u32 {
    // SAFETY: 引数の無い問い合わせ 失敗しない
    unsafe { libc::geteuid() }
}

fn set_flags(fd: RawFd) -> io::Result<()> {
    // SAFETY: 自分が持つ fd の印を変えるだけ
    unsafe {
        let flags = libc::fcntl(fd, libc::F_GETFL);
        if flags < 0 || libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) < 0 {
            return Err(io::Error::last_os_error());
        }
        let flags = libc::fcntl(fd, libc::F_GETFD);
        if flags < 0 || libc::fcntl(fd, libc::F_SETFD, flags | libc::FD_CLOEXEC) < 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

/// 止める・取り消す合図 自分宛てのパイプに 1 バイト書いて、読み書きと一緒に poll で待てる
///
/// 立っている印とパイプの 1 バイトは同じ錠の中で一緒に変える（立っている間だけ 1 バイトある）
/// 別々に変えると、下ろす所が後から立てた分の 1 バイトまで読み捨て、立っているのに待つ所が
/// 起きない順序ができる（PR #637 の CodeRabbit） 待つ所は 1 バイトを読まずに印だけを見る
pub struct Event {
    flag: Mutex<bool>,
    reader: OwnedFd,
    writer: OwnedFd,
}

impl Event {
    pub fn new() -> Result<Self, Failure> {
        let mut fds = [0 as c_int; 2];
        // SAFETY: 2 つの fd を受ける並びを渡す
        if unsafe { libc::pipe(fds.as_mut_ptr()) } != 0 {
            return Err(os("待つ合図を作るの", &io::Error::last_os_error()));
        }
        // SAFETY: pipe が返したばかりの fd で、ほかに持ち手は無い
        let (reader, writer) =
            unsafe { (OwnedFd::from_raw_fd(fds[0]), OwnedFd::from_raw_fd(fds[1])) };
        for fd in [&reader, &writer] {
            set_flags(fd.as_raw_fd()).map_err(|error| os("待つ合図を作るの", &error))?;
        }
        Ok(Self {
            flag: Mutex::new(false),
            reader,
            writer,
        })
    }

    pub fn set(&self) {
        let mut flag = self.flag.lock().unwrap_or_else(PoisonError::into_inner);
        if !*flag {
            *flag = true;
            let byte = 1_u8;
            // SAFETY: 1 バイトを書くだけ 立っている間は 1 バイトしか無いので溜めは満ちない
            unsafe { libc::write(self.writer.as_raw_fd(), (&raw const byte).cast(), 1) };
        }
    }

    pub fn clear(&self) {
        let mut flag = self.flag.lock().unwrap_or_else(PoisonError::into_inner);
        if *flag {
            *flag = false;
            let mut buffer = [0_u8; 64];
            // SAFETY: 受け皿の大きさだけ読む（非同期の fd なので、無ければすぐ戻る）
            while unsafe {
                libc::read(
                    self.reader.as_raw_fd(),
                    buffer.as_mut_ptr().cast(),
                    buffer.len(),
                )
            } > 0
            {}
        }
    }

    pub fn is_set(&self) -> bool {
        *self.flag.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn wait(&self, timeout: Option<Duration>) -> Result<bool, Failure> {
        let until = timeout.and_then(deadline);
        loop {
            if self.is_set() {
                return Ok(true);
            }
            let mut fds = [libc::pollfd {
                fd: self.reader.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            }];
            let wait = match (timeout, until) {
                (None, _) | (Some(_), None) => -1,
                (Some(_), Some(until)) => {
                    let left = until.saturating_duration_since(Instant::now());
                    if left.is_zero() {
                        return Ok(self.is_set());
                    }
                    poll_milliseconds(left)
                }
            };
            // SAFETY: 1 つの並びを待つ
            if unsafe { libc::poll(fds.as_mut_ptr(), 1, wait) } < 0 {
                let error = io::Error::last_os_error();
                if error.kind() != io::ErrorKind::Interrupted {
                    return Err(os("合図を待つの", &error));
                }
            }
        }
    }
}

/// poll に渡すミリ秒 端数を切り上げる 切り捨てると、残りが 1 ミリ秒未満の間 0 で回り続ける
fn poll_milliseconds(left: Duration) -> c_int {
    c_int::try_from(left.as_nanos().div_ceil(1_000_000)).unwrap_or(c_int::MAX)
}

/// 待つ関数へ渡すミリ秒（Python の口 `ipc_wait_milliseconds`） 限り無く待つのは -1
pub fn wait_milliseconds(timeout: Option<Duration>) -> i64 {
    timeout.map_or(-1, |left| i64::from(poll_milliseconds(left)))
}

/// 待った結果
enum Ready {
    Io,
    Cancelled,
    TimedOut,
}

/// 1 回待った結果 `fd` が求めた状態か・どれかの合図のパイプが読めるか
struct Polled {
    io: bool,
    signalled: bool,
}

/// `once` で 1 回ずつ待ち、入出力か合図か上限（`until`）まで回る 読み書きが先に来ていれば
/// それを返す（Windows の版と同じく、入出力を合図より先に見る） `until` が無ければ限り無く待つ
fn wait_with(
    until: Option<Instant>,
    cancels: &[Arc<Event>],
    mut once: impl FnMut(c_int) -> io::Result<Polled>,
) -> io::Result<Ready> {
    loop {
        let milliseconds = until.map_or(-1, |until| {
            poll_milliseconds(until.saturating_duration_since(Instant::now()))
        });
        let polled = match once(milliseconds) {
            Ok(polled) => polled,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        };
        if polled.io {
            return Ok(Ready::Io);
        }
        // 合図のパイプに 1 バイトあるのは立っている間だけ（Event の説明）
        if polled.signalled && cancels.iter().any(|event| event.is_set()) {
            return Ok(Ready::Cancelled);
        }
        if until.is_some_and(|until| Instant::now() >= until) {
            return Ok(Ready::TimedOut);
        }
    }
}

/// `fd` が `events` の状態になるか、合図か上限まで待つ 上限が表せないほど先なら限り無く待つ
fn wait(
    fd: RawFd,
    events: libc::c_short,
    timeout: Option<Duration>,
    cancels: &[Arc<Event>],
) -> io::Result<Ready> {
    wait_with(timeout.and_then(deadline), cancels, |milliseconds| {
        let mut fds = vec![libc::pollfd {
            fd,
            events,
            revents: 0,
        }];
        fds.extend(cancels.iter().map(|event| libc::pollfd {
            fd: event.reader.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        }));
        let count = libc::nfds_t::try_from(fds.len()).unwrap_or(libc::nfds_t::MAX);
        // SAFETY: 並びの長さを渡す
        if unsafe { libc::poll(fds.as_mut_ptr(), count, milliseconds) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Polled {
            io: fds[0].revents != 0,
            signalled: fds[1..].iter().any(|polled| polled.revents != 0),
        })
    })
}

/// 読めるのを待つ物を先に OS へ登録しておく見張り（Linux は epoll macOS は kqueue）
///
/// 見張りの読み（`started` を渡す読み）は、登録を済ませてから待たずに 1 度見て、読めなかった
/// ときだけ `started` を立てる poll は待つ呼び出しの中で初めて登録するので、見てから待ち始める
/// までの間は OS の側に見張りが無い（PR #637 の CodeRabbit） Windows が読みを出し終えてから
/// 立てるのと同じ順にそろえる 読めた（相手がもう閉じていた・何かを送っていた）ときは
/// 立てずに読み、見張りが切れたと見てから立てる
struct Watch<'a> {
    queue: OwnedFd,
    fd: RawFd,
    cancels: &'a [Arc<Event>],
}

impl<'a> Watch<'a> {
    fn new(fd: RawFd, cancels: &'a [Arc<Event>]) -> io::Result<Self> {
        let queue = new_queue()?;
        // 同じ合図が 2 度渡ることがある（止めと取り消しが同じ物など） epoll は同じ fd を 2 度
        // 足すと EEXIST で断るので、登録する fd だけ重ねない（PR #637 の CodeRabbit）
        let mut watched: Vec<RawFd> = Vec::with_capacity(1 + cancels.len());
        for item in std::iter::once(fd).chain(cancels.iter().map(|event| event.reader.as_raw_fd()))
        {
            if !watched.contains(&item) {
                watched.push(item);
            }
        }
        register(&queue, &watched)?;
        Ok(Self { queue, fd, cancels })
    }

    /// 登録した物を 1 回待つ
    fn once(&self, milliseconds: c_int) -> io::Result<Polled> {
        let ready = ready_fds(&self.queue, 1 + self.cancels.len(), milliseconds)?;
        Ok(Polled {
            io: ready.contains(&self.fd),
            signalled: ready.iter().any(|fd| *fd != self.fd),
        })
    }

    /// 待たずに読めるか
    fn ready_now(&self) -> io::Result<bool> {
        loop {
            match self.once(0) {
                Ok(polled) => return Ok(polled.io),
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => return Err(error),
            }
        }
    }

    fn wait(&self, until: Option<Instant>) -> io::Result<Ready> {
        wait_with(until, self.cancels, |milliseconds| self.once(milliseconds))
    }
}

#[cfg(target_os = "linux")]
fn new_queue() -> io::Result<OwnedFd> {
    // SAFETY: 引数は印だけ
    let raw = unsafe { libc::epoll_create1(libc::EPOLL_CLOEXEC) };
    if raw < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: 作ったばかりの fd で、ほかに持ち手は無い
    Ok(unsafe { OwnedFd::from_raw_fd(raw) })
}

#[cfg(target_os = "linux")]
fn register(queue: &OwnedFd, fds: &[RawFd]) -> io::Result<()> {
    for &fd in fds {
        let mut event = libc::epoll_event {
            events: u32::try_from(libc::EPOLLIN).unwrap_or(1),
            u64: u64::try_from(fd).unwrap_or(u64::MAX),
        };
        // SAFETY: 開いている fd を、受け皿を渡して足す
        if unsafe { libc::epoll_ctl(queue.as_raw_fd(), libc::EPOLL_CTL_ADD, fd, &raw mut event) }
            != 0
        {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

/// 登録した物のうち読める（閉じた・誤りも含む）物の fd
#[cfg(target_os = "linux")]
fn ready_fds(queue: &OwnedFd, count: usize, milliseconds: c_int) -> io::Result<Vec<RawFd>> {
    let mut events = vec![libc::epoll_event { events: 0, u64: 0 }; count];
    let room = c_int::try_from(events.len()).unwrap_or(c_int::MAX);
    // SAFETY: 受け皿と大きさを渡す
    let got =
        unsafe { libc::epoll_wait(queue.as_raw_fd(), events.as_mut_ptr(), room, milliseconds) };
    let Ok(got) = usize::try_from(got) else {
        return Err(io::Error::last_os_error());
    };
    Ok(events[..got]
        .iter()
        .map(|event| RawFd::try_from(event.u64).unwrap_or(-1))
        .collect())
}

#[cfg(target_os = "macos")]
fn new_queue() -> io::Result<OwnedFd> {
    // SAFETY: 引数の無い呼び出し
    let raw = unsafe { libc::kqueue() };
    if raw < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: 作ったばかりの fd で、ほかに持ち手は無い
    let queue = unsafe { OwnedFd::from_raw_fd(raw) };
    // SAFETY: 自分が持つ fd の印を変えるだけ 子のプロセスへ渡さない
    if unsafe { libc::fcntl(queue.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(queue)
}

#[cfg(target_os = "macos")]
fn register(queue: &OwnedFd, fds: &[RawFd]) -> io::Result<()> {
    let changes: Vec<libc::kevent> = fds
        .iter()
        .map(|&fd| {
            // SAFETY: 0 で埋めた変更に、見る物と種類を書く
            let mut change: libc::kevent = unsafe { std::mem::zeroed() };
            change.ident = usize::try_from(fd).unwrap_or(usize::MAX);
            change.filter = libc::EVFILT_READ;
            change.flags = libc::EV_ADD;
            change
        })
        .collect();
    let count = c_int::try_from(changes.len()).unwrap_or(c_int::MAX);
    // SAFETY: 変更の並びと長さを渡す 受け皿は渡さない（登録だけ）
    let registered = unsafe {
        libc::kevent(
            queue.as_raw_fd(),
            changes.as_ptr(),
            count,
            std::ptr::null_mut(),
            0,
            std::ptr::null(),
        )
    };
    if registered < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// 登録した物のうち読める（閉じた・誤りも含む）物の fd
#[cfg(target_os = "macos")]
fn ready_fds(queue: &OwnedFd, count: usize, milliseconds: c_int) -> io::Result<Vec<RawFd>> {
    // SAFETY: 受け皿を 0 で埋める kevent は数と印だけの構造
    let mut events: Vec<libc::kevent> = vec![unsafe { std::mem::zeroed() }; count];
    let room = c_int::try_from(events.len()).unwrap_or(c_int::MAX);
    let timeout = (milliseconds >= 0).then(|| libc::timespec {
        tv_sec: libc::time_t::from(milliseconds / 1000),
        tv_nsec: libc::c_long::from(milliseconds % 1000) * 1_000_000,
    });
    let limit = timeout
        .as_ref()
        .map_or(std::ptr::null(), std::ptr::from_ref);
    // SAFETY: 受け皿と大きさ、上限（無ければ限り無く待つ）を渡す
    let got = unsafe {
        libc::kevent(
            queue.as_raw_fd(),
            std::ptr::null(),
            0,
            events.as_mut_ptr(),
            room,
            limit,
        )
    };
    let Ok(got) = usize::try_from(got) else {
        return Err(io::Error::last_os_error());
    };
    Ok(events[..got]
        .iter()
        .map(|event| RawFd::try_from(event.ident).unwrap_or(-1))
        .collect())
}

/// `path` が今のユーザーだけの置き場か 持ち主が違う・ほかのユーザーに開いている・
/// 置き場でない（指し先の印も含む）なら断る
fn check_private(path: &Path, follow: bool) -> Result<(), Failure> {
    let meta = if follow {
        fs::metadata(path)
    } else {
        fs::symlink_metadata(path)
    };
    let meta = match meta {
        Ok(meta) => meta,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            return Err(Failure::NotFound(format!(
                "置き場 {} が無い",
                path.display()
            )));
        }
        Err(error) => return Err(os("置き場を調べるの", &error)),
    };
    if !meta.is_dir() || meta.uid() != euid() || meta.mode() & OTHERS != 0 {
        return Err(Failure::Denied(format!(
            "置き場 {} が今のユーザーだけの物ではない（持ち主 {} 権限 {:o}）",
            path.display(),
            meta.uid(),
            meta.mode() & 0o7777
        )));
    }
    Ok(())
}

/// 今のユーザーだけが入れる、OS が用意した置き場 無ければ `None`
#[cfg(target_os = "macos")]
fn system_folder() -> Option<PathBuf> {
    let mut buffer = vec![0_u8; 1024];
    // SAFETY: 受け皿の大きさを渡す 返り値は要る大きさ（NUL を含む） 0 は失敗
    let needed = unsafe {
        libc::confstr(
            libc::_CS_DARWIN_USER_TEMP_DIR,
            buffer.as_mut_ptr().cast(),
            buffer.len(),
        )
    };
    if needed == 0 || needed > buffer.len() {
        return None;
    }
    let text = CStr::from_bytes_until_nul(&buffer).ok()?;
    let path = PathBuf::from(OsStr::from_bytes(text.to_bytes()));
    check_private(&path, true).ok()?;
    Some(path)
}

/// 今のユーザーだけが入れる、OS が用意した置き場 無ければ `None`
#[cfg(target_os = "linux")]
fn system_folder() -> Option<PathBuf> {
    let path = PathBuf::from(std::env::var_os("XDG_RUNTIME_DIR")?);
    if !path.is_absolute() {
        return None;
    }
    check_private(&path, true).ok()?;
    Some(path)
}

/// systemd がログインの間だけ作る今のユーザーの置き場（`XDG_RUNTIME_DIR` の既定の値）
///
/// 外の AI が環境を絞って `--mcp` の子を起こすと、子には `XDG_RUNTIME_DIR` が無く、アプリは
/// それを持つことがある 環境変数に頼らずにアプリの置き場を探せるよう、決まった場所も試す
/// （PR #637 の CodeRabbit） 今のユーザーだけの物でなければ候補にしない
#[cfg(target_os = "linux")]
fn session_folder() -> Option<PathBuf> {
    let path = PathBuf::from(format!("/run/user/{}", euid()));
    check_private(&path, true).ok()?;
    Some(path.join(FOLDER))
}

/// macOS の置き場は環境変数で変わらないので、ほかに探す所は無い
#[cfg(target_os = "macos")]
fn session_folder() -> Option<PathBuf> {
    None
}

/// OS の置き場が無いときの置き場
fn fallback_folder() -> PathBuf {
    PathBuf::from(format!("/tmp/{FOLDER}-{}", euid()))
}

/// 既定のソケットの名前（`mcp.sock`） 文字にならない・Unix ドメインソケットの名前の上限
/// （終わりの NUL を除いて Linux は 107 バイト macOS は 103 バイト）を越えるなら `None`
///
/// 使えない置き場を選ぶと、アプリは受け口を作れず、子は繋ぐ前に値の誤りで止まり、
/// ほかの置き場を試さない（PR #637 の CodeRabbit）
fn socket_name(folder: &Path) -> Option<String> {
    let name = folder
        .join("mcp.sock")
        .into_os_string()
        .into_string()
        .ok()?;
    // SAFETY: 大きさを知るためだけに 0 で埋めた住所を作る
    let address: libc::sockaddr_un = unsafe { std::mem::zeroed() };
    (name.len() < address.sun_path.len()).then_some(name)
}

/// 受け口を置く置き場 OS の置き場でソケットの名前が作れなければ `/tmp` の置き場にする
/// アプリと子が同じ決め方をするので、どちらも同じ所を選ぶ
fn folder() -> PathBuf {
    system_folder()
        .map(|base| base.join(FOLDER))
        .filter(|folder| socket_name(folder).is_some())
        .unwrap_or_else(fallback_folder)
}

/// `--mcp` の側が繋ぎに行く名前 アプリの置き場は環境で変わる（アプリには `XDG_RUNTIME_DIR` が
/// あり、外の AI が起こした子には無い など）ので、選びうる置き場を順に探す（PR #637 の CodeRabbit）
/// 既定の置き場 → systemd の決まった置き場 → `/tmp` の置き場 名前を作れない置き場は飛ばす
pub fn endpoints() -> Result<Vec<String>, Failure> {
    let mut names: Vec<String> = Vec::new();
    for folder in [Some(folder()), session_folder(), Some(fallback_folder())]
        .into_iter()
        .flatten()
    {
        if let Some(name) = socket_name(&folder)
            && !names.contains(&name)
        {
            names.push(name);
        }
    }
    if names.is_empty() {
        return Err(Failure::Invalid("受け口の名前を作れる置き場が無い".into()));
    }
    Ok(names)
}

pub fn endpoint(tag: Option<&str>) -> Result<String, Failure> {
    let file = match tag {
        Some(tag) => format!("mcp-{tag}.sock"),
        None => "mcp.sock".to_owned(),
    };
    folder()
        .join(file)
        .into_os_string()
        .into_string()
        .map_err(|_| Failure::Invalid("置き場の名前が文字にならない".into()))
}

pub fn current_user() -> Result<String, Failure> {
    Ok(euid().to_string())
}

pub fn canonical_user(text: &str) -> Result<String, Failure> {
    Ok(text.to_owned())
}

/// 受け口の名前の置き場 名前は置き場の中のファイルでなければならない
fn parent(path: &Path) -> Result<&Path, Failure> {
    match path.parent() {
        Some(parent) if path.is_absolute() && !parent.as_os_str().is_empty() => Ok(parent),
        _ => Err(Failure::Invalid(format!(
            "受け口の名前 {} は置き場の中の絶対の場所で渡す",
            path.display()
        ))),
    }
}

fn lock_path(path: &Path) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(".lock");
    PathBuf::from(name)
}

/// 受け口の錠を取る（待たない） 取れれば真 ほかが持っていれば偽
///
/// macOS は繋ぐ側が錠を一瞬だけ覗く（[`listener_alive`]） 覗いている間に重なっても、起動した
/// アプリが「別の Sashimono が受け付けている」と誤って断らないよう、少しだけ取り直す 覗くのは
/// 錠を取って外すだけの間なので、1 ミリ秒ずつ数回で足りる
fn take_lock(lock: &fs::File) -> io::Result<bool> {
    const TRIES: u32 = if cfg!(target_os = "macos") { 20 } else { 1 };
    for attempt in 1..=TRIES {
        // SAFETY: 開いたファイルに錠を掛ける（待たない）
        if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
            return Ok(true);
        }
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::WouldBlock {
            return Err(error);
        }
        if attempt < TRIES {
            std::thread::sleep(Duration::from_millis(1));
        }
    }
    Ok(false)
}

/// 受け口の錠をほかが持っているか（アプリが受け付けているか）
///
/// macOS は待ちの列が満ちたときも、誰も受けていない残りのソケットと同じ `ECONNREFUSED` を返す
/// 見分けないと、繋ぎが重なっただけで外の AI に「アプリが起動していない」と答える（#611 の
/// macOS の試験の揺れ） 錠は受けているアプリだけが持つので、取れなければ動いている
#[cfg(target_os = "macos")]
fn listener_alive(path: &Path) -> bool {
    let Ok(file) = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(lock_path(path))
    else {
        return false;
    };
    // SAFETY: 開いたばかりのファイルに共有の錠を試す（待たない） 取れたら閉じれば外れる
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) } == 0 {
        return false;
    }
    io::Error::last_os_error().kind() == io::ErrorKind::WouldBlock
}

/// Linux は待ちの列が満ちると `EAGAIN` を返すので、`ECONNREFUSED` は誰も受けていない印
#[cfg(target_os = "linux")]
fn listener_alive(_path: &Path) -> bool {
    false
}

/// 相手のユーザー（uid）
#[cfg(target_os = "linux")]
fn peer_user(fd: RawFd) -> Option<u32> {
    let mut credentials = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let mut length = libc::socklen_t::try_from(size_of::<libc::ucred>()).ok()?;
    // SAFETY: 受け皿と大きさを渡す
    let asked = unsafe {
        libc::getsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            (&raw mut credentials).cast(),
            &mut length,
        )
    };
    (asked == 0).then_some(credentials.uid)
}

/// 相手のユーザー（uid）
#[cfg(target_os = "macos")]
fn peer_user(fd: RawFd) -> Option<u32> {
    let mut uid: libc::uid_t = 0;
    let mut gid: libc::gid_t = 0;
    // SAFETY: 受け皿を渡す
    let asked = unsafe { libc::getpeereid(fd, &mut uid, &mut gid) };
    (asked == 0).then_some(uid)
}

/// 書き込みで相手が閉じていたときに、プロセスを落とす知らせ（SIGPIPE）を出させない
#[cfg(target_os = "macos")]
fn quiet_pipe(fd: RawFd) -> io::Result<()> {
    let on: c_int = 1;
    let length = libc::socklen_t::try_from(size_of::<c_int>()).unwrap_or(4);
    // SAFETY: 値と大きさを渡す
    if unsafe {
        libc::setsockopt(
            fd,
            libc::SOL_SOCKET,
            libc::SO_NOSIGPIPE,
            (&raw const on).cast(),
            length,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn quiet_pipe(_fd: RawFd) -> io::Result<()> {
    // Linux は書くたびに MSG_NOSIGNAL を付ける
    Ok(())
}

#[cfg(target_os = "macos")]
const SEND_FLAGS: c_int = 0;
#[cfg(target_os = "linux")]
const SEND_FLAGS: c_int = libc::MSG_NOSIGNAL;

/// アプリの受け口
pub struct Listener {
    socket: UnixListener,
    path: PathBuf,
    /// 作ったソケットの印（機械・番号） 閉じるときに、同じ物のときだけ消す
    identity: (u64, u64),
    /// 名前の錠 持っている間はほかの Sashimono が同じ名前で受けない 捨てると OS が外す
    _lock: fs::File,
}

impl Listener {
    pub fn bind(name: &str) -> Result<Self, Failure> {
        let path = PathBuf::from(name);
        let folder = parent(&path)?;
        // 置き場が無ければ今のユーザーだけの権限で作る 親（XDG_RUNTIME_DIR・/tmp）は作らない
        match fs::DirBuilder::new().mode(0o700).create(folder) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(os("置き場を作るの", &error)),
        }
        check_private(folder, false)?;
        let lock = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
            .open(lock_path(&path))
            .map_err(|error| os("受け口の錠を開くの", &error))?;
        if !take_lock(&lock).map_err(|error| os("受け口の錠を掛けるの", &error))? {
            return Err(Failure::InUse(
                "同じ名前の受け口が先にある（別の Sashimono Edit が受け付けている）".into(),
            ));
        }
        match fs::symlink_metadata(&path) {
            Ok(meta) => {
                use std::os::unix::fs::FileTypeExt;
                // 錠を持つのは自分だけなので、残っているのは前に落ちたアプリのソケット 置き場は
                // 今のユーザーだけの物なので、ほかのユーザーが置いた物ではない ソケットでない物は
                // 何か分からないので消さずに断る
                if !meta.file_type().is_socket() {
                    return Err(Failure::InUse(format!(
                        "受け口の名前 {} にソケットでない物がある",
                        path.display()
                    )));
                }
                fs::remove_file(&path).map_err(|error| os("残ったソケットを消すの", &error))?;
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(os("受け口の名前を調べるの", &error)),
        }
        let socket = UnixListener::bind(&path).map_err(|error| {
            if error.kind() == io::ErrorKind::InvalidInput {
                Failure::Invalid(format!("受け口の名前 {} が長すぎる", path.display()))
            } else {
                os("ソケットを作るの", &error)
            }
        })?;
        // 置き場が 0700 なのでほかのユーザーは入れないが、ソケットも今のユーザーだけにそろえる
        // （置き場の権限を後から緩められても開かれない）
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))
            .map_err(|error| os("ソケットの権限を変えるの", &error))?;
        socket
            .set_nonblocking(true)
            .map_err(|error| os("ソケットを作るの", &error))?;
        let meta = fs::symlink_metadata(&path).map_err(|error| os("ソケットを調べるの", &error))?;
        Ok(Self {
            socket,
            identity: (meta.dev(), meta.ino()),
            path,
            _lock: lock,
        })
    }

    pub fn accept(&self, stop: &Arc<Event>) -> Result<Option<Connection>, Failure> {
        let fd = self.socket.as_raw_fd();
        loop {
            match wait(fd, libc::POLLIN, None, std::slice::from_ref(stop))
                .map_err(|error| os("接続を待つの", &error))?
            {
                Ready::Io => {}
                Ready::Cancelled | Ready::TimedOut => return Ok(None),
            }
            let stream = match self.socket.accept() {
                Ok((stream, _)) => stream,
                Err(error)
                    if matches!(
                        error.kind(),
                        io::ErrorKind::WouldBlock
                            | io::ErrorKind::Interrupted
                            | io::ErrorKind::ConnectionAborted
                    ) =>
                {
                    continue;
                }
                Err(error) => return Err(os("接続を受けるの", &error)),
            };
            let owned = OwnedFd::from(stream);
            if stop.is_set() {
                // 繋がった時には止めるよう頼まれていた 受けた接続は渡さずに閉じる
                return Ok(None);
            }
            // 相手が今のユーザーでなければ何も読まずに閉じる（Windows の DACL と同じく、
            // root や別のユーザーには作品を渡さない）
            if peer_user(owned.as_raw_fd()) != Some(euid()) {
                continue;
            }
            // 整えられない接続は渡さずに閉じる macOS は、受ける前に相手が閉じきった接続の
            // SO_NOSIGPIPE を EINVAL で断る（送ってすぐ切った外の AI） 印を付けずに渡すと、
            // 答えを書いたときの SIGPIPE でアプリごと落ちうる 相手はもう答えを受け取れないので、
            // 頼みを動かさずに捨てるのが、切れた相手の頼みで作品を変えない守り（#560）にも合う
            // Linux は印が要らず、渡した後に見張りが切れを拾う（#611 の macOS の試験の揺れ）
            if set_flags(owned.as_raw_fd())
                .and_then(|()| quiet_pipe(owned.as_raw_fd()))
                .is_err()
            {
                continue;
            }
            return Ok(Some(Connection { fd: owned }));
        }
    }

    pub fn security(&self) -> Result<String, Failure> {
        let meta =
            fs::symlink_metadata(&self.path).map_err(|error| os("ソケットを調べるの", &error))?;
        let folder = fs::symlink_metadata(parent(&self.path)?)
            .map_err(|error| os("置き場を調べるの", &error))?;
        Ok(format!(
            "uid={} mode={:o} dir_uid={} dir_mode={:o}",
            meta.uid(),
            meta.mode() & 0o7777,
            folder.uid(),
            folder.mode() & 0o7777
        ))
    }
}

impl Drop for Listener {
    fn drop(&mut self) {
        // 自分が作ったソケットのときだけ消す 錠はこの後で File が捨てられて外れるので、
        // 消すまでの間にほかの Sashimono が作った物を消すことは無い
        if let Ok(meta) = fs::symlink_metadata(&self.path)
            && (meta.dev(), meta.ino()) == self.identity
        {
            let _ = fs::remove_file(&self.path);
        }
    }
}

/// 1 本の接続
pub struct Connection {
    fd: OwnedFd,
}

impl Connection {
    pub fn connect(name: &str, limit: Duration) -> Result<Self, Failure> {
        let path = PathBuf::from(name);
        // 置き場が今のユーザーだけの物でなければ繋がない（先に置き場を作った別のユーザーの
        // ソケットへ作品の問いを送らない）
        check_private(parent(&path)?, false)?;
        match fs::symlink_metadata(&path) {
            Ok(_) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return Err(Failure::NotFound("受け口が無い".into()));
            }
            Err(error) => return Err(os("受け口を調べるの", &error)),
        }
        let bytes = path.as_os_str().as_bytes();
        // SAFETY: 0 で埋めた住所に名前を写す（長さは下で確かめる）
        let mut address: libc::sockaddr_un = unsafe { std::mem::zeroed() };
        if bytes.len() >= address.sun_path.len() {
            return Err(Failure::Invalid(format!(
                "受け口の名前 {} が長すぎる",
                path.display()
            )));
        }
        address.sun_family = libc::sa_family_t::try_from(libc::AF_UNIX).unwrap_or_default();
        for (slot, byte) in address.sun_path.iter_mut().zip(bytes) {
            *slot = *byte as libc::c_char;
        }
        // SAFETY: ソケットを 1 つ作る
        let raw = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_STREAM, 0) };
        if raw < 0 {
            return Err(os("ソケットを作るの", &io::Error::last_os_error()));
        }
        // SAFETY: 作ったばかりの fd で、ほかに持ち手は無い
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        set_flags(fd.as_raw_fd())
            .and_then(|()| quiet_pipe(fd.as_raw_fd()))
            .map_err(|error| os("ソケットを作るの", &error))?;
        let length = libc::socklen_t::try_from(size_of::<libc::sockaddr_un>())
            .unwrap_or(libc::socklen_t::MAX);
        // 表せないほど先の期限は無いのと同じ（満員なら空くまで待つ）
        let until = deadline(limit);
        loop {
            // SAFETY: 住所と大きさを渡す
            let connected =
                unsafe { libc::connect(fd.as_raw_fd(), (&raw const address).cast(), length) };
            if connected == 0 {
                return Ok(Self { fd });
            }
            let error = io::Error::last_os_error();
            match error.raw_os_error() {
                Some(libc::EINTR) => continue,
                Some(libc::EINPROGRESS) => {
                    let left = until.map(|until| until.saturating_duration_since(Instant::now()));
                    match wait(fd.as_raw_fd(), libc::POLLOUT, left, &[])
                        .map_err(|error| os("繋ぐのを待つの", &error))?
                    {
                        Ready::Io => {}
                        Ready::Cancelled | Ready::TimedOut => {
                            return Err(Failure::Timeout("受け口が空かない".into()));
                        }
                    }
                    let mut code: c_int = 0;
                    let mut size = libc::socklen_t::try_from(size_of::<c_int>()).unwrap_or(4);
                    // SAFETY: 受け皿と大きさを渡す
                    unsafe {
                        libc::getsockopt(
                            fd.as_raw_fd(),
                            libc::SOL_SOCKET,
                            libc::SO_ERROR,
                            (&raw mut code).cast(),
                            &mut size,
                        )
                    };
                    if code == 0 {
                        return Ok(Self { fd });
                    }
                    return Err(refused(&io::Error::from_raw_os_error(code)));
                }
                // 受け口の待ちの列が満ちている（Linux は EAGAIN macOS は錠を持つアプリが居るのに
                // ECONNREFUSED） 少し待って繋ぎ直す
                // 待つのは残りの時間までにし、繋ぎ直す前に期限を見る 見ないと、期限を過ぎてから
                // 繋がった物を返す（PR #637 の CodeRabbit） 最初の 1 回は期限が 0 でも試す
                Some(code)
                    if code == libc::EAGAIN
                        || (code == libc::ECONNREFUSED && listener_alive(&path)) =>
                {
                    let pause = Duration::from_millis(5);
                    let pause = match until {
                        None => pause,
                        Some(until) => {
                            let left = until.saturating_duration_since(Instant::now());
                            if left.is_zero() {
                                return Err(Failure::Timeout("受け口が空かない".into()));
                            }
                            pause.min(left)
                        }
                    };
                    std::thread::sleep(pause);
                    if until.is_some_and(|until| Instant::now() >= until) {
                        return Err(Failure::Timeout("受け口が空かない".into()));
                    }
                }
                _ => return Err(refused(&error)),
            }
        }
    }

    pub fn read(
        &self,
        size: usize,
        timeout: Option<Duration>,
        cancels: &[Arc<Event>],
        started: Option<&Event>,
    ) -> Result<Option<Vec<u8>>, Failure> {
        // 0 で埋めない 1 回で届くのは溜めの分（数十 KiB）だけなので、大きく取った受け皿を毎回
        // 埋めると、上限に近い 1 通で読むたびに無駄に書く（#611 の速さの測りで遅くなった）
        let mut buffer: Vec<u8> = Vec::with_capacity(size);
        // 見張りの読みは、待つ物を OS へ登録してから待たずに 1 度見る（Watch の説明） 読めれば
        // started を立てずに読む 読めなければ started を立てる ここから後に相手が閉じても、
        // 登録した見張りが拾う（Windows の読みを出し終えた時と同じ）
        let until = timeout.and_then(deadline);
        let watch = match started {
            Some(event) => {
                let watch = Watch::new(self.fd.as_raw_fd(), cancels)
                    .map_err(|error| os("読むのを見張るの", &error))?;
                if !watch
                    .ready_now()
                    .map_err(|error| os("読むのを待つの", &error))?
                {
                    // 読めないまま止めの合図が立っていれば、started を立てずに止める 立ててから
                    // 見ると、止めた後に見張りが始まったと取られ、外の AI の編集が始まりうる
                    // （PR #637 の CodeRabbit）
                    if cancels.iter().any(|item| item.is_set()) {
                        return Ok(None);
                    }
                    event.set();
                }
                Some(watch)
            }
            None => None,
        };
        loop {
            let ready = match &watch {
                Some(watch) => watch.wait(until),
                None => wait(self.fd.as_raw_fd(), libc::POLLIN, timeout, cancels),
            };
            match ready.map_err(|error| os("読むのを待つの", &error))? {
                Ready::Io => {}
                Ready::Cancelled => return Ok(None),
                Ready::TimedOut => {
                    return Err(Failure::Timeout("相手が時間内に何も送らなかった".into()));
                }
            }
            // SAFETY: 受け皿の大きさだけ読む
            let got = unsafe {
                libc::recv(
                    self.fd.as_raw_fd(),
                    buffer.as_mut_ptr().cast(),
                    buffer.capacity(),
                    0,
                )
            };
            if got >= 0 {
                // SAFETY: recv が頭から got バイトを書いた（got は受け皿の大きさ以下）
                unsafe { buffer.set_len(usize::try_from(got).unwrap_or(0)) };
                return Ok(Some(buffer));
            }
            let error = io::Error::last_os_error();
            match error.kind() {
                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted => {}
                // macOS は相手が閉じたソケットに ENOTCONN（NotConnected）を返す 閉じた事として
                // 扱わないと、呼ぶ側に OS の失敗として届き、外の AI が受け口の再起動を待たずに
                // 止まる（macOS の CI で test_pipe が os error 57 で落ちた #646 の子）
                io::ErrorKind::ConnectionReset
                | io::ErrorKind::BrokenPipe
                | io::ErrorKind::NotConnected => {
                    return Ok(Some(Vec::new()));
                }
                _ => return Err(os("ソケットを読むの", &error)),
            }
        }
    }

    pub fn write(
        &self,
        data: &[u8],
        timeout: Option<Duration>,
        cancels: &[Arc<Event>],
    ) -> Result<Option<usize>, Failure> {
        loop {
            match wait(self.fd.as_raw_fd(), libc::POLLOUT, timeout, cancels)
                .map_err(|error| os("書くのを待つの", &error))?
            {
                Ready::Io => {}
                Ready::Cancelled => return Ok(None),
                Ready::TimedOut => {
                    return Err(Failure::Timeout("相手が答えを受け取らなかった".into()));
                }
            }
            // SAFETY: 渡された物の長さだけ書く
            let sent = unsafe {
                libc::send(
                    self.fd.as_raw_fd(),
                    data.as_ptr().cast(),
                    data.len(),
                    SEND_FLAGS,
                )
            };
            if sent >= 0 {
                return Ok(Some(usize::try_from(sent).unwrap_or(0)));
            }
            let error = io::Error::last_os_error();
            match error.kind() {
                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted => {}
                // 読む時と同じく、macOS の ENOTCONN も相手が閉じた事として扱う
                io::ErrorKind::ConnectionReset
                | io::ErrorKind::BrokenPipe
                | io::ErrorKind::NotConnected => return Ok(Some(0)),
                _ => return Err(os("ソケットに書くの", &error)),
            }
        }
    }

    pub fn peer_is_same_user(&self) -> bool {
        peer_user(self.fd.as_raw_fd()) == Some(euid())
    }
}

fn refused(error: &io::Error) -> Failure {
    match error.raw_os_error() {
        // 残ったソケットに誰も居ない・名前が無い アプリが起動していない
        Some(libc::ECONNREFUSED | libc::ENOENT) => Failure::NotFound("受け口が無い".into()),
        Some(libc::EACCES | libc::EPERM) => Failure::Denied("受け口の権限で断られた".into()),
        _ => os("アプリの受け口へ繋ぐの", error),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 繋がっていないソケット どの Unix でも send が ENOTCONN を返す（macOS では相手が閉じた後にも
    /// 返る 閉じた後の競りは起こし方が決まらないので、繋がっていない物で同じ失敗を起こす）
    fn unconnected() -> Connection {
        // SAFETY: 引数は定数で、返った手は下で OwnedFd に渡す
        let raw = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_STREAM, 0) };
        assert!(raw >= 0, "ソケットを作れない");
        // SAFETY: 作ったばかりで誰も持っていない手を 1 度だけ渡す
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        set_flags(fd.as_raw_fd()).expect("ソケットの旗を立てられない");
        Connection { fd }
    }

    #[test]
    fn writing_to_a_socket_that_is_not_connected_counts_as_closed() {
        let connection = unconnected();
        let written = connection.write(b"x", Some(Duration::from_secs(5)), &[]);
        assert!(matches!(written, Ok(Some(0))), "閉じた事にならない");
    }
}
