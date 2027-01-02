//! ファイルを確実に書き換える所の守り（#610）
//!
//! 作品の保存・錠・復旧の控え・AI の書き込みが頼る 4 つの守りを、OS ごとの手段でそろえる
//!
//! - フォルダの押さえ 確かめたフォルダを開いたまま持ち、書き終えるまで別の所へ書かせない
//!   Windows は「消す・名前を変える」を許さない共有で開き、そのフォルダと上のフォルダの改名を止める
//!   Linux と macOS は改名を止められないので、開いたフォルダ（記述子）を基準に作る・改名する・消す
//!   （`openat` `renameat` など） 途中でフォルダをリンクへ差し替えられても、書くのは開いた
//!   フォルダの中だけで、差し替えた先へは書かない
//! - 置き換えない改名 先に同じ名前があれば断る Windows は `MoveFileExW` に置き換えの印を付けない
//!   Linux は `renameat2` の `RENAME_NOREPLACE`、macOS は `renameatx_np` の `RENAME_EXCL`
//!   どちらも使えないファイルシステムでは、ハードリンクを張ってから元の名前を外す（張る所で
//!   先の名前があれば断るので、置き換えないことは同じ 途中で落ちると両方の名前が残るだけ）
//! - 錠のファイル 持ち主が開いたままにしている間は「使っている」 Windows は開いている物を
//!   消せないことで、ほかはカーネルのファイルロック（`flock`）で見分ける
//! - 誰も開いていない時だけ消す Windows は共有を許さず「閉じたら消す」印で開く Linux は
//!   書き込みのリース（`F_SETLEASE`）を取り、自分だけが知る名前へ移してからリースが破られて
//!   いないかを見る（破られていれば元の名前へ戻す） macOS は開いている人を確かめる手段が無いので
//!   消さない
//! - 照らした物だけを消す（#662） Windows は開いた手の印を照らしてから同じ手に消す印を付ける
//!   Linux と macOS は自分だけの仮のフォルダへ移してから照らし、違えば元の名前へ戻す
//!   名前で照らしてから名前で消すと、その間に同じ名前へ替えられた別の物を消す
//!
//! - 読める人の写し（Windows） 前の版で開ける写しを、元の作品のアクセス制御（DACL）を持たせて
//!   作る 持たせないと、写しは置く所のフォルダから広い読み取りを受け継ぎうる Linux と macOS は
//!   権限（`fchmod`）で同じ事をするので、ここでは何もしない
//!
//! Python の側（`core/io/folder_pin.py` `atomic.py` `locks.py`）は OS で分かれずにここを呼ぶ
//! 渡す手（handle）は Windows ではフォルダのハンドル、ほかは記述子 押さえない Windows の手は 0
//! （何も開かない 名前で扱っても、押さえていないのは前と同じ）

use std::ffi::{OsStr, OsString};
use std::io;
use std::path::{Path, PathBuf};

use pyo3::exceptions::{PyOSError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

/// フォルダや錠の手 Windows のハンドルも記述子も Python の整数で受け渡す
pub type Handle = i64;

/// フォルダの中の 1 つの名前か 区切りや `..` を含む名前を通すと、`openat` が開いたフォルダの
/// 外を辿り、押さえた意味が無くなる
pub fn plain_name(name: &OsStr) -> bool {
    if name.is_empty() || name == "." || name == ".." {
        return false;
    }
    let text = name.to_string_lossy();
    if text.contains('\0') || text.contains('/') {
        return false;
    }
    // Windows はどちらの斜線も区切り ドライブの印（C:）も名前の外を指す
    !(cfg!(windows) && (text.contains('\\') || text.contains(':')))
}

fn checked(name: &OsStr) -> PyResult<()> {
    if plain_name(name) {
        Ok(())
    } else {
        Err(PyValueError::new_err(format!(
            "フォルダの中の 1 つの名前ではない: {}",
            name.to_string_lossy()
        )))
    }
}

/// io::Error を、Python が同じ失敗に出す例外（FileExistsError PermissionError など）へ変える
///
/// OSError に番号を渡すと Python が種類を選ぶ Windows は winerror を渡し、errno への
/// 写しも Python に任せる 自分で写すと、Python の os が出す例外と種類が食い違う
fn os_error(error: io::Error, filename: &Path) -> PyErr {
    let name = filename.as_os_str().to_os_string();
    match error.raw_os_error() {
        #[cfg(windows)]
        Some(code) => PyOSError::new_err((0, error.to_string(), name, code)),
        #[cfg(not(windows))]
        Some(code) => PyOSError::new_err((code, error.to_string(), name)),
        None => PyOSError::new_err(error.to_string()),
    }
}

/// 控えを置いた結果（[`os::place_inherited`]）
///
/// 最後の権限（数字と許し）は置く所が 1 回で決めて当て、当てた数字を返す 呼ぶ側が別の時点の
/// 数字で付け直すと、その間に棚の既定の ACL が狭まった時に古い広い数字で上書きし、棚を読めずに
/// 持ち主だけにした判断も崩す（#654 の CodeRabbit の講評）
pub struct Placed {
    /// 棚が受け継がせる許しを当て直した
    inherited: bool,
    /// 当てた権限の数字（Linux と macOS Windows は数字を付けないので無い）
    mode: Option<u32>,
    /// 棚の受け継がせる許しを読めず、持ち主だけで置いた（戻す人が別の人なら読めない）
    private: bool,
}

/// 照らして消した結果（[`os::remove_verified`]）
pub enum Removal {
    /// 照らした物を消した
    Removed,
    /// 照らした物と違ったので消さずに残した（替わった物は元の名前にある）
    Kept,
    /// 照らした後に替わった物を元の名前へ戻せず、仮のフォルダに残した（フォルダの中の場所）
    /// Windows は移さずに開いた手で消すので起こらない
    #[cfg_attr(windows, allow(dead_code))]
    Stranded(OsString),
}

#[cfg(unix)]
mod os {
    //! Linux と macOS 開いたフォルダの記述子を基準に扱う

    use std::ffi::{CStr, CString, OsStr, OsString};
    use std::io;
    use std::os::unix::ffi::OsStrExt;
    use std::path::{Component, Path};
    use std::sync::atomic::{AtomicU64, Ordering};

    use super::{Handle, Moved, Placed};

    fn c_text(text: &OsStr) -> io::Result<CString> {
        CString::new(text.as_bytes()).map_err(|_| io::Error::from_raw_os_error(libc::EINVAL))
    }

    fn check(result: libc::c_int) -> io::Result<libc::c_int> {
        if result < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(result)
        }
    }

    fn descriptor(handle: Handle) -> io::Result<libc::c_int> {
        libc::c_int::try_from(handle).map_err(|_| io::Error::from_raw_os_error(libc::EBADF))
    }

    /// 閉じ忘れない記述子
    struct Owned(libc::c_int);

    impl Drop for Owned {
        fn drop(&mut self) {
            // SAFETY: 自分で開いた記述子を 1 度だけ閉じる
            unsafe { libc::close(self.0) };
        }
    }

    fn status(descriptor: libc::c_int) -> io::Result<libc::stat> {
        let mut found = std::mem::MaybeUninit::<libc::stat>::uninit();
        // SAFETY: found は stat 1 つ分の書ける場所 成功したときだけ読む
        check(unsafe { libc::fstat(descriptor, found.as_mut_ptr()) })?;
        // SAFETY: fstat が成功したので埋まっている
        Ok(unsafe { found.assume_init() })
    }

    fn status_at(
        folder: libc::c_int,
        name: &CString,
        flags: libc::c_int,
    ) -> io::Result<libc::stat> {
        let mut found = std::mem::MaybeUninit::<libc::stat>::uninit();
        // SAFETY: name は NUL で終わる found は stat 1 つ分の書ける場所
        check(unsafe { libc::fstatat(folder, name.as_ptr(), found.as_mut_ptr(), flags) })?;
        // SAFETY: fstatat が成功したので埋まっている
        Ok(unsafe { found.assume_init() })
    }

    fn same(left: &libc::stat, right: &libc::stat) -> bool {
        (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)
    }

    /// Linux はパスの記述子（O_PATH）で持つ 読む権利の無いフォルダでも持て、開いた数にも数えない
    #[cfg(target_os = "linux")]
    const FOLDER_FLAGS: libc::c_int = libc::O_PATH | libc::O_DIRECTORY | libc::O_CLOEXEC;
    /// macOS には O_PATH が無い 辿る権利だけで開く（O_SEARCH） 読む権利で開くと、書けて辿れるが
    /// 一覧を読めないフォルダ（前は名前で保存できた）へ保存できなくなる
    #[cfg(target_os = "macos")]
    const FOLDER_FLAGS: libc::c_int = libc::O_SEARCH | libc::O_CLOEXEC;
    /// そのほかの Unix は読むだけで開く（押さえる手段が無いので AI の書き込みは断る）
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    const FOLDER_FLAGS: libc::c_int = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC;

    /// 押さえるときは、根から 1 段ずつリンクを辿らずに開く（[`open_without_links`]）
    pub fn open_folder(path: &Path, hold: bool) -> io::Result<Handle> {
        if hold {
            return open_without_links(path);
        }
        let text = c_text(path.as_os_str())?;
        // SAFETY: text は NUL で終わる
        let opened = check(unsafe { libc::open(text.as_ptr(), FOLDER_FLAGS) })?;
        Ok(Handle::from(opened))
    }

    /// `path`（リンクを辿った後の場所）を、根から 1 段ずつリンクを辿らずに開く 途中か最後が
    /// リンクなら断る（ELOOP か ENOTDIR）
    ///
    /// 名前で開くとリンクを辿る 確かめた後に、開く間だけ外へのリンクへ差し替え、照らす間だけ
    /// 元へ戻されると、開いた記述子は外のフォルダを指したまま照らしも通り、その後の書く所は
    /// すべて外へ届く（PR #638 の Codex の指摘） 辿らずに開けば、記述子は開いた時点でその
    /// 場所の文字どおりのフォルダになる 開いた後の差し替えは、記述子を基準に書くので届かない
    fn open_without_links(path: &Path) -> io::Result<Handle> {
        if !path.is_absolute() {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        // SAFETY: 定数の文字は NUL で終わる
        let mut current = Owned(check(unsafe { libc::open(c"/".as_ptr(), FOLDER_FLAGS) })?);
        for part in path.components() {
            let name = match part {
                Component::RootDir => continue,
                Component::Normal(name) => c_text(name)?,
                // `..` や `.` は辿った後の場所に現れない 現れたら確かめた場所と食い違う
                _ => return Err(io::Error::from_raw_os_error(libc::EINVAL)),
            };
            let flags = FOLDER_FLAGS | libc::O_NOFOLLOW;
            // SAFETY: name は NUL で終わる current は開いている
            let next = Owned(check(unsafe {
                libc::openat(current.0, name.as_ptr(), flags)
            })?);
            // Linux の O_PATH と O_NOFOLLOW はリンクそのものを開けてしまうので、種類を照らす
            if status(next.0)?.st_mode & libc::S_IFMT != libc::S_IFDIR {
                return Err(io::Error::from_raw_os_error(libc::ENOTDIR));
            }
            current = next;
        }
        let opened = current.0;
        std::mem::forget(current);
        Ok(Handle::from(opened))
    }

    pub fn close_folder(handle: Handle) -> io::Result<()> {
        if let Ok(opened) = descriptor(handle) {
            drop(Owned(opened));
        }
        Ok(())
    }

    pub fn folder_is(handle: Handle, path: &Path) -> io::Result<bool> {
        let held = status(descriptor(handle)?)?;
        let text = c_text(path.as_os_str())?;
        let named = status_at(libc::AT_FDCWD, &text, 0)?;
        Ok(same(&held, &named))
    }

    /// 開いたフォルダの中の名前の付け替えをディスクへ書き切る（fsync）
    ///
    /// 中身を書き切っても、新しい名前を置いたフォルダを書き切らないと、電源断で名前ごと消えうる
    /// （#646 の子） フォルダの書き切りを受け付けないファイルシステム（EINVAL・ENOTSUP）は
    /// 書き切れたかを知る手が無いので、断らずに通す（断ると、その置き場へは保存できなくなる）
    pub fn sync_folder(handle: Handle) -> io::Result<()> {
        // 持っている手は辿るだけの権利（Linux の O_PATH macOS の O_SEARCH）で開いてあり、そのまま
        // fsync すると EBADF になる（#666 の Codex P1） 押さえた手を基準に「.」を読む権利で開き
        // 直して書き切る 名前を辿り直さないので、押さえている間に差し替えられた先を書き切らない
        // SAFETY: 自分が持つフォルダの記述子を基準に開き、開いた物は Owned が閉じる
        let opened = Owned(check(unsafe {
            libc::openat(
                descriptor(handle)?,
                c".".as_ptr(),
                libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
            )
        })?);
        // SAFETY: 開き直した自分の記述子を書き切るだけ
        match check(unsafe { libc::fsync(opened.0) }) {
            Ok(_) => Ok(()),
            Err(error) if matches!(error.raw_os_error(), Some(libc::EINVAL | libc::ENOTSUP)) => {
                Ok(())
            }
            Err(error) => Err(error),
        }
    }

    /// 開いたフォルダの身元（装置・番号）
    pub fn folder_identity(handle: Handle) -> io::Result<(u64, u64)> {
        let held = status(descriptor(handle)?)?;
        #[allow(clippy::unnecessary_cast)] // 型の幅は OS ごとに違う
        Ok((held.st_dev as u64, held.st_ino as u64))
    }

    /// 開いたフォルダの本当の場所は照らさない 書く所はすべて記述子が基準なので、場所の文字が
    /// どう変わっても書く先は変わらない（身元は `folder_is` で照らす）
    pub fn real_path(_handle: Handle) -> io::Result<Option<OsString>> {
        Ok(None)
    }

    /// `_access` は Windows のアクセス制御 ここでは [`read_access`] が返さないので来ない
    pub fn create(
        handle: Handle,
        _folder: &Path,
        name: &OsStr,
        mode: u32,
        _access: Option<&[u8]>,
        _keep: bool,
    ) -> io::Result<libc::c_int> {
        let text = c_text(name)?;
        // 必ず新しく作る（O_EXCL） 先に置かれた物（リンクを含む O_NOFOLLOW）の中身へは書かない
        let flags =
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        // SAFETY: text は NUL で終わる mode は作るときの権限（umask が引かれる） 既定の 0o666 は
        // Python の open と同じ 控えの写しは 0o600 で作り、書き終えてから元の権限を付ける
        // 作った後に絞ると、その間に開いた人は絞った後も読める（#639）
        check(unsafe {
            libc::openat(
                descriptor(handle)?,
                text.as_ptr(),
                flags,
                (mode & 0o777) as libc::c_uint,
            )
        })
    }

    /// 権限と時刻を、作った記述子へ合わせる 名前で合わせると、押さえたフォルダを差し替えられた
    /// とき、差し替えた先の同じ名前の物を変える
    pub fn set_stat(created: i64, mode: u32, accessed_ns: i64, written_ns: i64) -> io::Result<()> {
        let created = descriptor(created)?;
        // SAFETY: created は呼んだ側が開いている記述子
        check(unsafe { libc::fchmod(created, (mode & 0o7777) as libc::mode_t) })?;
        let times = [spec(accessed_ns), spec(written_ns)];
        // SAFETY: times は timespec 2 つ分
        check(unsafe { libc::futimens(created, times.as_ptr()) })?;
        Ok(())
    }

    /// 読むだけの印は権限の数字（[`set_stat`]）で付くので、ここへは来ない
    pub fn set_read_only(_created: i64) -> io::Result<()> {
        Ok(())
    }

    /// 作った時の手を持つのは Windows だけで、ほかの OS は名前で消すので、ここへは来ない
    pub fn discard(_opened: i64) -> io::Result<()> {
        Err(io::Error::from(io::ErrorKind::Unsupported))
    }

    /// 読める人は権限（[`set_stat`]）で合わせるので、アクセス制御は持たない
    pub fn read_access(_descriptor: i64) -> io::Result<Option<Vec<u8>>> {
        Ok(None)
    }

    /// 持ち主は uid で比べる（Python の os.geteuid）ので、ここでは何も返さない
    pub fn current_owners() -> io::Result<Vec<Vec<u8>>> {
        Ok(Vec::new())
    }

    /// 受け継ぎは [`access_like_new`] が見るので、ここでは偽
    pub fn lends_files(_folder: &Path) -> io::Result<bool> {
        Ok(false)
    }

    /// トークンの既定の DACL は Windows だけの物
    pub fn default_access() -> io::Result<Option<Vec<u8>>> {
        Ok(None)
    }

    /// 開いたファイルが、権限の数字の外の許し（拡張の ACL）を持つか
    /// macOS は `acl_get_fd` が許しを 1 つでも返すか Linux は POSIX ACL（`system.posix_acl_access`）
    /// があるか 持たない所（ACL を受けないファイルシステム）は偽 それ以外の失敗は OSError
    pub fn has_acl(opened: i64) -> io::Result<bool> {
        let opened = descriptor(opened)?;
        acl_of(opened)
    }

    #[cfg(target_os = "macos")]
    fn acl_of(opened: libc::c_int) -> io::Result<bool> {
        unsafe extern "C" {
            fn acl_get_fd(fd: libc::c_int) -> *mut std::ffi::c_void;
            fn acl_get_entry(
                acl: *mut std::ffi::c_void,
                entry: libc::c_int,
                found: *mut *mut std::ffi::c_void,
            ) -> libc::c_int;
            fn acl_free(object: *mut std::ffi::c_void) -> libc::c_int;
        }
        const ACL_FIRST_ENTRY: libc::c_int = 0;
        // SAFETY: opened は呼んだ側が開いている記述子 返る ACL は acl_free で放す
        let acl = unsafe { acl_get_fd(opened) };
        if acl.is_null() {
            let error = io::Error::last_os_error();
            // 許しが無い（ENOENT）・ACL を受けない所（ENOTSUP）は持たないと見る
            return match error.raw_os_error() {
                Some(libc::ENOENT) | Some(libc::ENOTSUP) => Ok(false),
                _ => Err(error),
            };
        }
        let mut entry: *mut std::ffi::c_void = std::ptr::null_mut();
        // SAFETY: acl は上で取った物 entry は書ける場所
        let found = unsafe { acl_get_entry(acl, ACL_FIRST_ENTRY, &mut entry) } == 0;
        // SAFETY: acl は acl_get_fd が返した物
        unsafe { acl_free(acl) };
        Ok(found)
    }

    #[cfg(target_os = "linux")]
    fn acl_of(opened: libc::c_int) -> io::Result<bool> {
        let name = c"system.posix_acl_access";
        // SAFETY: 大きさだけを聞く（入れ物は渡さない）
        let size = unsafe { libc::fgetxattr(opened, name.as_ptr(), std::ptr::null_mut(), 0) };
        if size >= 0 {
            return Ok(true);
        }
        let error = io::Error::last_os_error();
        match error.raw_os_error() {
            Some(libc::ENODATA) | Some(libc::ENOTSUP) => Ok(false),
            _ => Err(error),
        }
    }

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    fn acl_of(_opened: libc::c_int) -> io::Result<bool> {
        Ok(false)
    }

    /// 仮のファイルを中で作る、自分だけのフォルダの中の名前
    const SHELTERED: &CStr = c"w";

    /// 置き場から受け継ぐ許し（ACL）を持たない、持ち主だけが読み書きできる仮のファイルを作る
    ///
    /// 置き場に受け継がせる ACL（Linux の既定の ACL・macOS の継承の許し）があると、置き場へ
    /// じかに作ったファイルは作った時からそれを持つ 作った後に外しても、外す前に開かれた手は
    /// 後から書く中身を読める（#652 の CodeRabbit の講評） そこで置き場の中に自分だけのフォルダ
    /// `shelter`（0700）を作り、そのフォルダの ACL を外して外れた事を確かめてから、その中に
    /// ファイルを作り、空のまま置き場の `name` へ置き換えずに移す 外した後のフォルダの中は、前に
    /// フォルダを開いていた手からでも開けない（中の名前を引く時に今の許しで見られる） 移しても
    /// ファイルの許しは変わらないので、置き場で ACL を持たない 仮のフォルダは最後に消す
    /// （消せずに残った物は、Python の古い書きかけの片付けが [`remove_shelter`] で消す）
    pub fn create_private(
        handle: Handle,
        name: &OsStr,
        shelter: &OsStr,
    ) -> io::Result<libc::c_int> {
        let folder = descriptor(handle)?;
        let (name, shelter) = (c_text(name)?, c_text(shelter)?);
        // SAFETY: shelter は NUL で終わる
        check(unsafe { libc::mkdirat(folder, shelter.as_ptr(), 0o700) })?;
        let made = sheltered(folder, &name, &shelter);
        // 中は空（移したか、失敗して消した）なので、フォルダごと消す 消せなければ片付けに任せる
        // SAFETY: shelter は NUL で終わる
        unsafe { libc::unlinkat(folder, shelter.as_ptr(), libc::AT_REMOVEDIR) };
        let made = made?;
        let number = made.0;
        std::mem::forget(made);
        Ok(number)
    }

    fn sheltered(folder: libc::c_int, name: &CString, shelter: &CString) -> io::Result<Owned> {
        let inside = private_shelter(folder, shelter)?;
        let flags =
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        // SAFETY: SHELTERED は NUL で終わる
        let created = Owned(check(unsafe {
            libc::openat(inside.0, SHELTERED.as_ptr(), flags, 0o600 as libc::c_uint)
        })?);
        let placed = if acl_of(created.0)? {
            Err(io::Error::from_raw_os_error(libc::EPERM))
        } else {
            rename_new(inside.0, &SHELTERED.to_owned(), folder, name)
        };
        if let Err(error) = placed {
            // SAFETY: SHELTERED は NUL で終わる
            unsafe { libc::unlinkat(inside.0, SHELTERED.as_ptr(), 0) };
            return Err(error);
        }
        Ok(created)
    }

    /// 作ったばかりの仮のフォルダ `shelter` を、自分だけが入れるフォルダに整えて開く
    ///
    /// 写しを作る所（[`sheltered`]）と照らして消す所（[`remove_verified`]）が同じ作りを使う
    /// 消す所でも、置き場の受け継がせる許しで他の人が入れる仮のフォルダへ移すと、照らす前に
    /// 中の物を差し替えられうる
    fn private_shelter(folder: libc::c_int, shelter: &CString) -> io::Result<Owned> {
        let made = readable_shelter(folder, shelter)?;
        let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        // SAFETY: shelter は NUL で終わる
        let inside = Owned(check(unsafe {
            libc::openat(folder, shelter.as_ptr(), flags)
        })?);
        // 作ったフォルダが自分の物か（同じ名前の物を先に置かれたなら mkdirat が断る） 開いた物が
        // 権限を整えた物と同じ実体か（整えた後に名前を差し替えられていないか）も照らす
        let opened = status(inside.0)?;
        // SAFETY: 引数を取らない
        if opened.st_uid != unsafe { libc::geteuid() } || !same(&made, &opened) {
            return Err(io::Error::from_raw_os_error(libc::EPERM));
        }
        drop_acl(inside.0)?;
        if acl_of(inside.0)? || default_acl_of(inside.0)? {
            return Err(io::Error::from_raw_os_error(libc::EPERM));
        }
        // ACL を外すと、Linux はグループの分に ACL の上限（mask）が残りうる 持ち主だけに戻す
        // 親の setgid（中に作る物が親のグループを受け継ぐ印）は残す 落とすと、写しのグループが
        // 保存した人の実効グループになり、持ち主やグループが元と違う写しとして権限が持ち主だけに
        // 絞られ、元の作品を読めたグループの人が写しを読めない（#652 の CodeRabbit の指摘）
        // Linux の mkdirat は親の setgid を受け継ぐので、印が既に合っていれば chmod しない
        // グループの外の人の chmod は setgid を黙って落とすため、要らない chmod で消さない
        let inherit = status(folder)?.st_mode & libc::S_ISGID as libc::mode_t;
        let wanted = 0o700 | inherit;
        let now = status(inside.0)?.st_mode & 0o7777;
        if now != wanted {
            // SAFETY: inside は上で開いた記述子
            check(unsafe { libc::fchmod(inside.0, wanted) })?;
        }
        if status(inside.0)?.st_mode & 0o077 != 0 {
            return Err(io::Error::from_raw_os_error(libc::EPERM));
        }
        Ok(inside)
    }

    /// 作ったばかりの仮のフォルダ `shelter` を、持ち主が読める権限にしてから身元を返す
    ///
    /// umask が持ち主の読みを落とす（0444 など）と、`mkdirat(…, 0700)` は 0300 のフォルダを作り、
    /// 読むために開けず（EACCES）、ACL を外す所まで進めない（PR #646 の CodeRabbit の指摘）
    /// 持ち主の分だけを足し、グループとほかの人の分は落とす（広げない） 自分の作ったフォルダの
    /// 時だけ整える 整えた後に開いた物は、呼ぶ側が同じ実体かを照らす
    ///
    /// 権限は名前で辿り直さず、リンクを辿らずに見た同じ実体へ当てる（[`narrow_to_owner`]）
    /// 見た後に名前をリンクへ替えられると、名前で当てる `fchmodat(…, 0)` はリンクの先（別の人が
    /// 選んだ自分の物）の権限を変えてしまう（PR #646 の 787abf7f への CodeRabbit の指摘）
    fn readable_shelter(folder: libc::c_int, shelter: &CString) -> io::Result<libc::stat> {
        let found = status_at(folder, shelter, libc::AT_SYMLINK_NOFOLLOW)?;
        own_folder(&found)?;
        let mode = found.st_mode & 0o7777;
        if mode & 0o700 == 0o700 {
            return Ok(found);
        }
        narrow_to_owner(folder, shelter, identity(&found), (mode & !0o077) | 0o700)
    }

    /// 身元（装置と番号）を比べられる形にする 型は OS ごとに違う（macOS の装置は符号付き）
    #[allow(clippy::unnecessary_cast)]
    fn identity(found: &libc::stat) -> (u64, u64) {
        (found.st_dev as u64, found.st_ino as u64)
    }

    /// 前に見た身元 `seen` の仮のフォルダ `shelter` の権限を `wanted` にする（[`narrow_to_owner`]）
    /// 見た後に名前を差し替えられた時に、差し替えた先の権限を変えずに断るかを試験で確かめるため
    /// に外へ出す（見てから当てるまでの間は、外からは決まった順で差し替えられない）
    pub fn narrow_shelter(
        handle: Handle,
        shelter: &OsStr,
        seen: (u64, u64),
        wanted: u32,
    ) -> io::Result<()> {
        let folder = descriptor(handle)?;
        let shelter = c_text(shelter)?;
        let wanted = libc::mode_t::try_from(wanted & 0o7777)
            .map_err(|_| io::Error::from_raw_os_error(libc::EINVAL))?;
        narrow_to_owner(folder, &shelter, seen, wanted).map(|_| ())
    }

    /// 自分の持つフォルダ（リンクでない）か
    fn own_folder(found: &libc::stat) -> io::Result<()> {
        // SAFETY: 引数を取らない
        if found.st_mode & libc::S_IFMT != libc::S_IFDIR
            || found.st_uid != unsafe { libc::geteuid() }
        {
            return Err(io::Error::from_raw_os_error(libc::EPERM));
        }
        Ok(())
    }

    /// Linux はパスの記述子（O_PATH と O_NOFOLLOW）で開いて身元（装置・番号・持ち主）を照らし、
    /// その記述子が指す実体へ `/proc/self/fd/N` を通して権限を当てる O_PATH は読む権利も辿る権利も
    /// 要らないので、持ち主の読みも辿りも落ちたフォルダでも開ける 記述子のリンクは開いた実体その物を
    /// 指し、名前を差し替えられても動かない O_PATH の記述子へは `fchmod` が当たらず（EBADF）、
    /// `fchmodat2` の AT_EMPTY_PATH は libc に番号が無い造りがあるので使わない
    ///
    /// /proc の見えない所（入れ物の中など）ではリンクが無い（ENOENT） 棚の既定の ACL や umask が
    /// 仮のフォルダの持ち主の分を落とすとここを通るので、そのままでは控えを置けない（#654 の
    /// CodeRabbit の講評） その時は
    /// 読む権利で、リンクを辿らずに開き直し、見た身元と同じ実体の時だけ `fchmod` で当てる 名前を
    /// 差し替えられても、違う実体なら当てずに断る 開き直すには持ち主の読む権利が要る umask が
    /// 持ち主の読みまで落とした（0444 など）時は、/proc が無ければ整えられずに断る（写しを作らない
    /// 安全な側） `fchmodat2` の AT_EMPTY_PATH なら O_PATH の手へ当てられるが、上の訳で使わない
    #[cfg(target_os = "linux")]
    fn narrow_to_owner(
        folder: libc::c_int,
        shelter: &CString,
        seen: (u64, u64),
        wanted: libc::mode_t,
    ) -> io::Result<libc::stat> {
        let flags = libc::O_PATH | libc::O_NOFOLLOW | libc::O_DIRECTORY | libc::O_CLOEXEC;
        // SAFETY: shelter は NUL で終わる
        let held = Owned(check(unsafe {
            libc::openat(folder, shelter.as_ptr(), flags)
        })?);
        let opened = status(held.0)?;
        own_folder(&opened)?;
        if identity(&opened) != seen {
            return Err(io::Error::from_raw_os_error(libc::EPERM));
        }
        let link = CString::new(format!("/proc/self/fd/{}", held.0))
            .map_err(|_| io::Error::from_raw_os_error(libc::EINVAL))?;
        // SAFETY: link は NUL で終わる 辿る先は held が押さえている実体
        if unsafe { libc::fchmodat(libc::AT_FDCWD, link.as_ptr(), wanted, 0) } != 0 {
            let error = io::Error::last_os_error();
            // held を開いているので、/proc があればリンクは必ずある 無いのは /proc が見えない時
            if error.raw_os_error() != Some(libc::ENOENT) {
                return Err(error);
            }
            let flags = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_DIRECTORY | libc::O_CLOEXEC;
            // SAFETY: shelter は NUL で終わる
            let readable = Owned(check(unsafe {
                libc::openat(folder, shelter.as_ptr(), flags)
            })?);
            if identity(&status(readable.0)?) != seen {
                return Err(io::Error::from_raw_os_error(libc::EPERM));
            }
            // SAFETY: readable は上で開いた記述子
            check(unsafe { libc::fchmod(readable.0, wanted) })?;
        }
        let after = status(held.0)?;
        own_folder(&after)?;
        Ok(after)
    }

    /// macOS とそのほかの Unix には O_PATH が無い 名前で当てる `fchmodat` は、見てから当てるまでに
    /// 同じ名前へ自分の別のフォルダを移されると、そのフォルダの権限を変えてしまう（#654 の CodeRabbit
    /// の講評） そこでリンクを辿らずに開いた手の身元（装置・番号・持ち主）を見た物と照らし、その手へ
    /// `fchmod` で当てる 名前で当てる道は残さない
    ///
    /// 開くには読む権利か辿る権利が要る 読む権利で開けなければ（umask が持ち主の読みを落とした
    /// 0300 など）、辿る権利だけで開ける O_SEARCH（macOS と FreeBSD）で開き直す どちらも無い時
    /// （0200 など）は整えられずに断る（写しを作らない安全な側）
    #[cfg(not(target_os = "linux"))]
    fn narrow_to_owner(
        folder: libc::c_int,
        shelter: &CString,
        seen: (u64, u64),
        wanted: libc::mode_t,
    ) -> io::Result<libc::stat> {
        let held = open_shelter(folder, shelter)?;
        let opened = status(held.0)?;
        own_folder(&opened)?;
        if identity(&opened) != seen {
            return Err(io::Error::from_raw_os_error(libc::EPERM));
        }
        // SAFETY: held は上で開いて身元を照らした記述子
        check(unsafe { libc::fchmod(held.0, wanted) })?;
        let after = status(held.0)?;
        own_folder(&after)?;
        Ok(after)
    }

    /// 仮のフォルダをリンクを辿らずに開く 読む権利で開けなければ辿る権利で開き直す
    #[cfg(not(target_os = "linux"))]
    fn open_shelter(folder: libc::c_int, shelter: &CString) -> io::Result<Owned> {
        let flags = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_DIRECTORY | libc::O_CLOEXEC;
        // SAFETY: shelter は NUL で終わる
        let readable = check(unsafe { libc::openat(folder, shelter.as_ptr(), flags) });
        match readable {
            Ok(number) => Ok(Owned(number)),
            #[cfg(any(target_os = "macos", target_os = "freebsd"))]
            Err(error) if error.raw_os_error() == Some(libc::EACCES) => {
                let flags = libc::O_SEARCH | libc::O_NOFOLLOW | libc::O_DIRECTORY | libc::O_CLOEXEC;
                // SAFETY: shelter は NUL で終わる
                Ok(Owned(check(unsafe {
                    libc::openat(folder, shelter.as_ptr(), flags)
                })?))
            }
            Err(error) => Err(error),
        }
    }

    /// 落ちた書き手が残した仮のフォルダ `shelter` を、中の仮のファイルごと消す
    /// フォルダでなければ（リンクも）断る 身元（装置と番号）が `expected`（呼ぶ側が並べた時に
    /// 見た物）でなければ消さずに断る
    ///
    /// 名前で見てから名前で開き直して消すと、見た後に棚の項目を改名できる別の書き手が、同じ名前へ
    /// 別の実体を置いた時、その実体（の中）を消す（#654 の CodeRabbit の指摘） そこで、見た物・
    /// 権限を整えた物・開いた物・消す直前に名前が指す物のどれもが `expected` と同じ実体かを照らし、
    /// 中のファイルは開いたフォルダの記述子から消す 照らせなければ消さずに残す
    pub fn remove_shelter(handle: Handle, shelter: &OsStr, expected: (u64, u64)) -> io::Result<()> {
        let folder = descriptor(handle)?;
        let shelter = c_text(shelter)?;
        let refused = || io::Error::from_raw_os_error(libc::EPERM);
        let found = status_at(folder, &shelter, libc::AT_SYMLINK_NOFOLLOW)?;
        own_folder(&found)?;
        if identity(&found) != expected {
            return Err(refused());
        }
        // 持ち主の読みを落とす umask で作られた物も開けるようにする（[`readable_shelter`]）
        // 権限は照らした実体へだけ当てる（[`narrow_to_owner`] が身元を照らす）
        let mode = found.st_mode & 0o7777;
        if mode & 0o700 != 0o700 {
            narrow_to_owner(folder, &shelter, expected, (mode & !0o077) | 0o700)?;
        }
        let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        // SAFETY: shelter は NUL で終わる
        let inside = Owned(check(unsafe {
            libc::openat(folder, shelter.as_ptr(), flags)
        })?);
        let opened = status(inside.0)?;
        own_folder(&opened)?;
        if identity(&opened) != expected {
            return Err(refused());
        }
        // 中の仮のファイルは開いたフォルダの記述子から消す 名前で辿り直すと、開いた後に差し替え
        // られた別のフォルダの中の物を消す
        // SAFETY: SHELTERED は NUL で終わる
        if unsafe { libc::unlinkat(inside.0, SHELTERED.as_ptr(), 0) } != 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ENOENT) {
                return Err(error);
            }
        }
        drop(inside);
        // フォルダその物は名前でしか消せない 消す直前に名前が指す物が照らした実体かを見直す
        // 見てから消すまでの間に替えられても、AT_REMOVEDIR は空でないフォルダを消さない
        let last = status_at(folder, &shelter, libc::AT_SYMLINK_NOFOLLOW)?;
        if last.st_mode & libc::S_IFMT != libc::S_IFDIR || identity(&last) != expected {
            return Err(refused());
        }
        // SAFETY: shelter は NUL で終わる
        check(unsafe { libc::unlinkat(folder, shelter.as_ptr(), libc::AT_REMOVEDIR) })?;
        Ok(())
    }

    /// 開いたフォルダ `handle` の中の空のフォルダ `name` を、身元が `expected` の時だけ消す
    /// 消せたら真 違う物なら消さずに偽
    ///
    /// 名前で照らしてから消すと、その間に同じ名前へ替えられた別の空のフォルダを消す 名前に今
    /// ある物を自分だけが知る名前へ 1 度に移してから照らし、違えば元の名前へ戻す（元の名前に
    /// 先に何か置かれていれば戻さずに残す 消しはしない）
    ///
    /// 移すのも戻すのも置き換えない改名（[`exclusive_rename`]）だけで行う 使えない所（古い
    /// カーネル・印を扱えないファイルシステム・呼び出しを断るコンテナ）では、移す前に分かるので
    /// 片付けを見送って偽を返す フォルダはハードリンクを張れないので、ファイル用の張って外す
    /// 改名（[`rename_new`]）へ落ちると戻せず、棚が隠れた名前のまま残る（#652 の CodeRabbit の指摘）
    pub fn remove_empty_folder(
        handle: Handle,
        _folder: &Path,
        name: &OsStr,
        expected: (u64, u64),
    ) -> io::Result<bool> {
        let folder = descriptor(handle)?;
        let name = c_text(name)?;
        let hidden = c_text(OsStr::new(&format!(".sashimono-{}.emptied", unique())))?;
        // 移す先は自分だけが知る名前なので何も上書きしない 移せる事そのものが、戻すのにも同じ
        // 改名が使える確かめになる
        if !exclusive_rename(folder, &name, folder, &hidden)? {
            return Ok(false);
        }
        #[allow(clippy::unnecessary_cast)] // 型の幅は OS ごとに違う
        let matched = status_at(folder, &hidden, libc::AT_SYMLINK_NOFOLLOW).is_ok_and(|found| {
            found.st_mode & libc::S_IFMT == libc::S_IFDIR
                && (found.st_dev as u64, found.st_ino as u64) == expected
        });
        if matched {
            // SAFETY: hidden は NUL で終わる 空でなければ断られる
            if unsafe { libc::unlinkat(folder, hidden.as_ptr(), libc::AT_REMOVEDIR) } == 0 {
                return Ok(true);
            }
            let error = io::Error::last_os_error();
            // 戻せなくても中身は隠れた名前のまま残る（消さない）
            let _ = exclusive_rename(folder, &hidden, folder, &name);
            return Err(error);
        }
        let _ = exclusive_rename(folder, &hidden, folder, &name);
        Ok(false)
    }

    /// フォルダが、中に作る物へ受け継がせる ACL（Linux の既定の ACL）を持つか
    /// macOS は継承の許しも [`acl_of`] が見る許しの 1 つなので、ここでは見ない
    #[cfg(target_os = "linux")]
    fn default_acl_of(opened: libc::c_int) -> io::Result<bool> {
        let name = c"system.posix_acl_default";
        // SAFETY: 大きさだけを聞く（入れ物は渡さない）
        let size = unsafe { libc::fgetxattr(opened, name.as_ptr(), std::ptr::null_mut(), 0) };
        if size >= 0 {
            return Ok(true);
        }
        let error = io::Error::last_os_error();
        match error.raw_os_error() {
            Some(libc::ENODATA) | Some(libc::ENOTSUP) => Ok(false),
            _ => Err(error),
        }
    }

    #[cfg(not(target_os = "linux"))]
    fn default_acl_of(_opened: libc::c_int) -> io::Result<bool> {
        Ok(false)
    }

    #[cfg(target_os = "macos")]
    fn drop_acl(opened: libc::c_int) -> io::Result<()> {
        unsafe extern "C" {
            fn acl_init(count: libc::c_int) -> *mut std::ffi::c_void;
            fn acl_set_fd(fd: libc::c_int, acl: *mut std::ffi::c_void) -> libc::c_int;
            fn acl_free(object: *mut std::ffi::c_void) -> libc::c_int;
        }
        // SAFETY: 空の ACL を作る 返る物は acl_free で放す
        let empty = unsafe { acl_init(0) };
        if empty.is_null() {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: opened は呼んだ側が開いている記述子 empty は上で作った物
        let result = unsafe { acl_set_fd(opened, empty) };
        let error = io::Error::last_os_error();
        // SAFETY: empty は acl_init が返した物
        unsafe { acl_free(empty) };
        if result == 0 {
            return Ok(());
        }
        match error.raw_os_error() {
            Some(libc::ENOTSUP) => Ok(()),
            _ => Err(error),
        }
    }

    /// 開いたフォルダから、読める人の ACL と受け継がせる ACL（既定の ACL）を外す
    #[cfg(target_os = "linux")]
    fn drop_acl(opened: libc::c_int) -> io::Result<()> {
        for name in [c"system.posix_acl_access", c"system.posix_acl_default"] {
            // SAFETY: opened は呼んだ側が開いている記述子 name は 0 で終わる
            if unsafe { libc::fremovexattr(opened, name.as_ptr()) } == 0 {
                continue;
            }
            let error = io::Error::last_os_error();
            match error.raw_os_error() {
                Some(libc::ENODATA) | Some(libc::ENOTSUP) => {}
                _ => return Err(error),
            }
        }
        Ok(())
    }

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    fn drop_acl(_opened: libc::c_int) -> io::Result<()> {
        Ok(())
    }

    fn spec(nanoseconds: i64) -> libc::timespec {
        libc::timespec {
            tv_sec: nanoseconds.div_euclid(1_000_000_000) as libc::time_t,
            tv_nsec: nanoseconds.rem_euclid(1_000_000_000) as _,
        }
    }

    pub fn rename(
        handle: Handle,
        _folder: &Path,
        source: &OsStr,
        target: &OsStr,
        replace: bool,
    ) -> io::Result<Option<Moved>> {
        let folder = descriptor(handle)?;
        let (source, target) = (c_text(source)?, c_text(target)?);
        if replace {
            // SAFETY: どちらも NUL で終わる
            check(unsafe { libc::renameat(folder, source.as_ptr(), folder, target.as_ptr()) })?;
        } else {
            rename_new(folder, &source, folder, &target)?;
        }
        Ok(None)
    }

    /// 照らした一時の物 `source` に、棚が中の物へ受け継がせる許し（Linux の既定の ACL・macOS の
    /// 継承の印の付いた項目）を当て直してから、置き換えずに `target` へ置く 当て直したら真
    ///
    /// 一時の物は、照らし終えるまで棚を読める人に渡さないよう、ACL を外した自分だけのフォルダで
    /// 作る（[`create_private`]） そのまま置くと、棚の受け継がせる許しで控えを読んでいた人
    /// （戻す人）が、新しい控えを読めない（#654 の CodeRabbit の講評） 照らした手を開き直して
    /// 身元が `expected` かを見て、その手に許しと権限の数字 `mode`（省けば今の数字）を当て、名前が
    /// 今もその手の物かを見てから移す 当て直せなければ移さずに消す 棚に受け継がせる許しが無ければ
    /// 許しは当てずに移し、移した後に数字だけを付ける 最後の数字は棚の決まりを通してここで 1 度だけ
    /// 決めて当て、当てた数字を返す（[`Placed`]） `stop_before_placing` は試験が止まった時を作る
    /// ための物 当てた後、移す前に止まったように、消さずに断る `_made` は Windows の作った時の手
    #[allow(clippy::too_many_arguments)] // Windows と同じ形で受ける
    pub fn place_inherited(
        handle: Handle,
        _folder: &Path,
        source: &OsStr,
        target: &OsStr,
        expected: (u64, u128),
        mode: Option<u32>,
        stop_before_placing: bool,
        _made: Option<i64>,
    ) -> io::Result<Placed> {
        let folder = descriptor(handle)?;
        let (from, to) = (c_text(source)?, c_text(target)?);
        let flags =
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK | libc::O_NOCTTY;
        // SAFETY: from は NUL で終わる
        let opened = Owned(check(unsafe {
            libc::openat(folder, from.as_ptr(), flags)
        })?);
        let found = status(opened.0)?;
        #[allow(clippy::unnecessary_cast)] // 型の幅は OS ごとに違う
        let seen = (found.st_dev as u64, u128::from(found.st_ino as u64));
        if found.st_mode & libc::S_IFMT != libc::S_IFREG || seen != expected {
            return Err(io::Error::from_raw_os_error(libc::EACCES));
        }
        #[allow(clippy::unnecessary_cast)] // mode_t の幅は OS ごとに違う
        let asked = mode.unwrap_or((found.st_mode as u32) & 0o7777) & 0o7777;
        let Some(access) = inherited_access(folder)? else {
            // 受け継がせる許しの無い棚は、置いてから数字を付ける 付けてから置くと、その間に
            // 落ちた時に広い数字の一時の物が残る（#653 の CodeRabbit） 付けられなければ置いた物を
            // 外す（持ち主だけの控えを黙って増やさない）
            rename_new(folder, &from, folder, &to)?;
            moved_as_seen(folder, &to, &found)?;
            // SAFETY: 自分で開いた記述子へ権限の数字を当てる
            if let Err(error) = check(unsafe { libc::fchmod(opened.0, asked as libc::mode_t) }) {
                if status_at(folder, &to, libc::AT_SYMLINK_NOFOLLOW)
                    .is_ok_and(|now| same(&now, &found))
                {
                    // SAFETY: to は NUL で終わる
                    unsafe { libc::unlinkat(folder, to.as_ptr(), 0) };
                }
                return Err(error);
            }
            return Ok(Placed {
                inherited: false,
                mode: Some(asked),
                private: lost_readers(opened.0, asked)?,
            });
        };
        // 数字は棚の決まりを通す（棚の既定の ACL との重なり・棚を読めない時は持ち主だけ
        // [`inherited_mode`]） 使い回す控えの照らしも同じ決まりで比べる
        let wanted = access.mode_for(asked);
        #[allow(clippy::unnecessary_cast)] // gid_t の幅は OS ごとに違う
        let gid = found.st_gid as u32;
        // 棚の許しは仮の名のうちに当てる 完成の名前へ移した後に当てると、その間に止まった時に
        // 戻す人が読めない控えが世代として残る（#654 の CodeRabbit の講評） 当てるのは照らし
        // 終えた中身（完成の世代と同じ物）なので、仮の名のうちに読める人は完成の名前でも読める
        // 人で、新しく読めるようになる人はいない 止まって残った仮の名は次の片付けで消す 両方を
        // 同時に満たす道が無いので、戻せない控えを残さない方を選んだ
        let applied = access.apply(opened.0, asked, gid).and_then(|()| {
            // SAFETY: 自分で開いた記述子へ権限の数字を当てる
            check(unsafe { libc::fchmod(opened.0, wanted as libc::mode_t) }).map(drop)
        });
        if let Err(error) = applied {
            // 受け継がないまま置かない 開いた物と同じ実体の時だけ名前を外す
            if status_at(folder, &from, libc::AT_SYMLINK_NOFOLLOW)
                .is_ok_and(|now| same(&now, &found))
            {
                // SAFETY: from は NUL で終わる
                unsafe { libc::unlinkat(folder, from.as_ptr(), 0) };
            }
            return Err(error);
        }
        if stop_before_placing {
            return Err(io::Error::from(io::ErrorKind::Interrupted));
        }
        // 当てた物と、移す名前の物が同じかを見る 違えば移さない（別の物を控えとして置かない）
        if !same(
            &status_at(folder, &from, libc::AT_SYMLINK_NOFOLLOW)?,
            &found,
        ) {
            return Err(io::Error::from_raw_os_error(libc::EACCES));
        }
        rename_new(folder, &from, folder, &to)?;
        moved_as_seen(folder, &to, &found)?;
        let private = lost_readers(opened.0, asked)?;
        Ok(Placed {
            inherited: !access.unreadable(),
            mode: Some(wanted),
            private,
        })
    }

    /// 元の作品を読めた人がいた（`asked` にグループかほかの人の読みがある）のに、できた控え
    /// `opened` は持ち主のほかに誰も読めないか
    ///
    /// 戻す人が保存した人と別なら控えを読めないので、呼ぶ側が知らせ、読める古い世代を片付けない
    /// 棚の既定の ACL を読めたかで決めると、読めても元の作品の数字との積で誰も読めなくなった時に
    /// 知らせず、同じ保存で読める古い世代を消す（#654 の CodeRabbit の講評） 元の作品も持ち主
    /// だけなら、戻す人が読めなくなった訳では無いので偽
    fn lost_readers(opened: libc::c_int, asked: u32) -> io::Result<bool> {
        Ok(asked & 0o044 != 0 && !others_can_read(opened)?)
    }

    /// 開いたファイル `opened` を、持ち主のほかに読める人がいるか（効く読む権利で見る）
    ///
    /// Linux は ACL があれば、持ち主のグループと名前付きの項目はマスクとの重なり、ほかの人は
    /// その項目で見る 無ければ権限の数字のグループとほかの人の分 macOS は数字で誰も読めなければ
    /// ACL の許す項目も見る（[`acl_lends_reading`] 棚の継承の項目は元の作品を読めた人にだけ渡す
    /// ので、置いた時と使い回す時の private を同じ決まりで決める） ほかの Unix は権限の数字だけ
    fn others_can_read(opened: libc::c_int) -> io::Result<bool> {
        #[allow(clippy::unnecessary_cast)] // mode_t の幅は OS ごとに違う
        let mode = (status(opened)?.st_mode as u32) & 0o7777;
        #[cfg(target_os = "linux")]
        if let Some(value) = attribute(c"", Some(opened), c"system.posix_acl_access")? {
            let found = entries(&value);
            let mask = found
                .iter()
                .find(|(tag, _, _)| *tag == ACL_MASK)
                .map_or(0o7, |(_, allowed, _)| *allowed);
            return Ok(found.iter().any(|(tag, allowed, _)| match *tag {
                ACL_USER | ACL_GROUP_OBJ | ACL_GROUP => allowed & mask & 0o4 != 0,
                ACL_OTHER => allowed & 0o4 != 0,
                _ => false,
            }));
        }
        #[cfg(target_os = "macos")]
        if mode & 0o044 == 0 {
            return acl_lends_reading(opened);
        }
        Ok(mode & 0o044 != 0)
    }

    /// 開いたファイル（記述子 `opened`）を持ち主のほかに読める人がいるか（[`others_can_read`]）
    pub fn readable_by_others(opened: i64) -> io::Result<bool> {
        others_can_read(descriptor(opened)?)
    }

    /// 移した後の `to` が、照らして権限を当てた実体 `found` か 違えば成功を返さない
    ///
    /// 最後に照らしてから移すまでの間に、棚の書き手が仮の名前を別の物へ差し替えると、照らして
    /// いない物が `to` へ移る その物には権限を当てていないのに、当てた数字を返すと呼ぶ側が
    /// 正しく置けたと見る（#654 の CodeRabbit の指摘） 違っても名前で消さない その間にさらに
    /// 差し替えられた別の物を消しうる 防ぐのは誤った成功で、差し替えた物を置く事そのものでは無い
    fn moved_as_seen(folder: libc::c_int, to: &CString, found: &libc::stat) -> io::Result<()> {
        if same(&status_at(folder, to, libc::AT_SYMLINK_NOFOLLOW)?, found) {
            Ok(())
        } else {
            Err(io::Error::from_raw_os_error(libc::EACCES))
        }
    }

    /// 権限の数字 `mode` の物を棚 `handle` に今新しく置くと付く数字
    ///
    /// Linux の棚の既定の ACL にマスクがあれば、グループの分はそのマスクとの重なり 数字の
    /// グループの分は ACL のマスクなので、置き換えで当てると、棚のマスクで効いていなかった
    /// 名前付きの許しまで効く（#654 の CodeRabbit の講評） カーネルが作る時も既定のマスクと作る時の
    /// 数字の重なりにする 棚の既定の ACL を読めない時は持ち主だけ（0600 まで） 棚に受け継がせる
    /// 許しが無い・ほかの OS は `mode` のまま 置く所と使い回す控えの照らしが同じ数字を使う
    pub fn inherited_mode(handle: Handle, mode: u32) -> io::Result<u32> {
        let folder = descriptor(handle)?;
        let mode = mode & 0o7777;
        Ok(inherited_access(folder)?.map_or(mode, |access| access.mode_for(mode)))
    }

    /// 開いたファイル `opened` の許しが、棚 `handle` に今新しく置くなら付く物と同じか
    ///
    /// 名前付きの項目（Linux は名前付きの利用者とグループと、マスクがある時の持ち主のグループの
    /// 効く許し macOS はすべての項目）を比べる 持ち主・マスク（無ければグループ）・ほかの人の分は
    /// 権限の数字と同じで、呼ぶ側が数字で比べる 棚に受け継がせる許しが無ければ、名前付きの項目を
    /// 1 つも持たない時だけ真
    ///
    /// `asked` は新しく置くなら求める数字（棚で絞る前 [`place_inherited`] の `asked`） 名前付きの
    /// 項目は置く時と同じくこの数字と重ねる 棚で絞った後の今の物の数字と重ねると、棚の other が
    /// 狭い時に、置く時とは違う狭い項目と比べ、新しく置いた控えまで違う物と見て毎回作り直す
    /// （#654 の CodeRabbit）
    pub fn access_like_new(handle: Handle, opened: i64, asked: u32) -> io::Result<bool> {
        let folder = descriptor(handle)?;
        let opened = descriptor(opened)?;
        let wanted = inherited_access(folder)?;
        let found = status(opened)?;
        #[allow(clippy::unnecessary_cast)] // gid_t の幅は OS ごとに違う
        let gid = found.st_gid as u32;
        Ok(named_entries(opened)?
            == wanted
                .map(|access| access.named(asked & 0o7777, gid))
                .unwrap_or_default())
    }

    /// 棚が中の物へ受け継がせる許し `unreadable` は棚の既定の ACL を読めなかった時（中身は空）
    #[cfg(target_os = "linux")]
    struct Inherited {
        value: Vec<u8>,
        unreadable: bool,
    }

    /// POSIX ACL の拡張属性の頭（版 2）と、1 つの項目（種類・許し・利用者かグループの番号）の大きさ
    #[cfg(target_os = "linux")]
    const ACL_HEAD: usize = 4;
    #[cfg(target_os = "linux")]
    const ACL_ENTRY: usize = 8;
    #[cfg(target_os = "linux")]
    const ACL_USER_OBJ: u16 = 0x01;
    #[cfg(target_os = "linux")]
    const ACL_USER: u16 = 0x02;
    #[cfg(target_os = "linux")]
    const ACL_GROUP_OBJ: u16 = 0x04;
    #[cfg(target_os = "linux")]
    const ACL_GROUP: u16 = 0x08;
    #[cfg(target_os = "linux")]
    const ACL_MASK: u16 = 0x10;
    #[cfg(target_os = "linux")]
    const ACL_OTHER: u16 = 0x20;

    #[cfg(target_os = "linux")]
    impl Inherited {
        /// 持ち主・マスク（無ければグループ）・ほかの人の分を権限の数字 `mode` にしてから 1 度で
        /// 当てる 棚の既定の ACL のまま当ててから数字を付けると、その間は既定の ACL の広い許しで
        /// 一時の物を読める（#654 の CodeRabbit）
        fn apply(&self, opened: libc::c_int, mode: u32, gid: u32) -> io::Result<()> {
            if self.unreadable {
                // 当てる ACL が無い 数字（持ち主だけ [`Inherited::mode_for`]）は呼ぶ側が付ける
                return Ok(());
            }
            let mut value = self.narrowed(mode, gid);
            let mode = self.mode_for(mode);
            let masked = entries(&value).iter().any(|(tag, _, _)| *tag == ACL_MASK);
            for entry in value[ACL_HEAD..].as_chunks_mut::<ACL_ENTRY>().0 {
                let tag = u16::from_le_bytes([entry[0], entry[1]]);
                let class = match tag {
                    ACL_USER_OBJ => Some(mode >> 6),
                    ACL_MASK => Some(mode >> 3),
                    ACL_GROUP_OBJ if !masked => Some(mode >> 3),
                    ACL_OTHER => Some(mode),
                    _ => None,
                };
                if let Some(class) = class {
                    let allowed = u16::try_from(class & 0o7).unwrap_or(0);
                    entry[2..4].copy_from_slice(&allowed.to_le_bytes());
                }
            }
            let name = c"system.posix_acl_access";
            // SAFETY: 自分で開いた記述子へ、組んだ大きさの値を書く
            check(unsafe {
                libc::fsetxattr(opened, name.as_ptr(), value.as_ptr().cast(), value.len(), 0)
            })
            .map(drop)
        }

        /// 権限の数字 `mode` で新しく置いた時に付く、比べる項目 マスクは数字のグループの分
        /// （棚のマスクと重ねた物）になる
        fn named(&self, mode: u32, gid: u32) -> Vec<(u16, u16, u32)> {
            if self.unreadable {
                return Vec::new();
            }
            compared(
                entries(&self.narrowed(mode, gid)),
                Some(u16::try_from((self.mode_for(mode) >> 3) & 0o7).unwrap_or(0)),
            )
        }

        /// 棚の既定の ACL の名前付きの項目を、元の作品を読めた人にだけ残す形にした値
        ///
        /// 名前付きの利用者は元の作品のほかの人の分と、名前付きのグループは控えのグループと同じなら
        /// 元の作品のグループの分、違えばほかの人の分と重ねる 重ねないと、元の作品を読めなかった
        /// 人（グループの外の名前付きの利用者など）が、棚の既定の ACL を通して控えを読める（#654 の
        /// CodeRabbit の講評） マスクとの重なりはこれまでどおり [`Inherited::mode_for`] で付ける
        /// グループは控えのファイルのグループで見る 権限の数字のグループの分が効くのはその
        /// グループなので、数字と同じ相手に同じ許しを渡す
        fn narrowed(&self, mode: u32, gid: u32) -> Vec<u8> {
            let mut value = self.value.clone();
            for entry in value[ACL_HEAD..].as_chunks_mut::<ACL_ENTRY>().0 {
                let tag = u16::from_le_bytes([entry[0], entry[1]]);
                let id = u32::from_le_bytes([entry[4], entry[5], entry[6], entry[7]]);
                let class = match tag {
                    ACL_USER => mode,
                    ACL_GROUP if id == gid => mode >> 3,
                    ACL_GROUP => mode,
                    _ => continue,
                };
                let held = u16::from_le_bytes([entry[2], entry[3]]);
                let allowed = held & u16::try_from(class & 0o7).unwrap_or(0);
                entry[2..4].copy_from_slice(&allowed.to_le_bytes());
            }
            value
        }

        /// 新しく置く物の権限の数字（[`inherited_mode`]） 棚の既定の ACL を読めなければ持ち主
        /// だけ 読めない棚の既定の ACL（拒む項目を含みうる）を当てられないのに、元の作品の数字で
        /// グループやほかの人へ渡すと、棚が拒んだ人まで控えを読める（#654 の CodeRabbit の指摘）
        /// マスクがあれば、グループの分は棚のマスクと重ねる 名前付きの項目があればマスクは必ず
        /// ある（無い ACL はカーネルが受けない）ので、マスクの無い時は数字のまま
        fn mode_for(&self, mode: u32) -> u32 {
            if self.unreadable {
                return mode & 0o600;
            }
            let found = entries(&self.value);
            let allowed = |wanted: u16| {
                found
                    .iter()
                    .find(|(tag, _, _)| *tag == wanted)
                    .map(|(_, allowed, _)| u32::from(*allowed))
            };
            // グループの分はマスク（無ければ持ち主のグループ）と、ほかの人の分は棚の ACL_OTHER と
            // 重ねる ほかの人の分を数字のまま当てると、棚が other::--- で拒んでも、棚へ辿り着ける
            // 人が控えを読める（#654 の CodeRabbit の指摘） 持ち主の分は重ねない 持ち主が読めない
            // 控えは、使い回す時の照らしも片付けもできない
            let group = allowed(ACL_MASK)
                .or_else(|| allowed(ACL_GROUP_OBJ))
                .unwrap_or(0o7);
            let other = allowed(ACL_OTHER).unwrap_or(0o7);
            (mode & !0o077) | (((mode >> 3) & group & 0o7) << 3) | (mode & other & 0o7)
        }

        /// 棚の既定の ACL を読めず、持ち主だけで置くか
        fn unreadable(&self) -> bool {
            self.unreadable
        }
    }

    /// 比べる項目 名前付きの利用者とグループ、マスクがある時は持ち主のグループの効く許し（グループ
    /// の許しとマスクの重なり）も 持ち主・マスク（無ければグループ）・ほかの人の分は権限の数字と同じ
    /// で、呼ぶ側が数字で比べる マスクがある時の持ち主のグループは数字に出ないので、ここで比べないと
    /// 棚の既定の ACL のグループの分だけが違う前の控えを使い回す（#654 の CodeRabbit）
    /// `mask` を渡すとマスクの許しをその値と見る（新しく置く物は権限の数字がマスクになるため）
    #[cfg(target_os = "linux")]
    fn compared(found: Vec<(u16, u16, u32)>, mask: Option<u16>) -> Vec<(u16, u16, u32)> {
        let present = found
            .iter()
            .find(|(tag, _, _)| *tag == ACL_MASK)
            .map(|(_, allowed, _)| mask.unwrap_or(*allowed));
        found
            .into_iter()
            .filter_map(|(tag, allowed, id)| match (tag, present) {
                (ACL_USER | ACL_GROUP, _) => Some((tag, allowed, id)),
                (ACL_GROUP_OBJ, Some(limit)) => Some((tag, allowed & limit, 0)),
                _ => None,
            })
            .collect()
    }

    #[cfg(target_os = "linux")]
    fn entries(value: &[u8]) -> Vec<(u16, u16, u32)> {
        value
            .get(ACL_HEAD..)
            .unwrap_or_default()
            .as_chunks::<ACL_ENTRY>()
            .0
            .iter()
            .map(|entry| {
                (
                    u16::from_le_bytes([entry[0], entry[1]]),
                    u16::from_le_bytes([entry[2], entry[3]]),
                    u32::from_le_bytes([entry[4], entry[5], entry[6], entry[7]]),
                )
            })
            .collect()
    }

    /// 拡張属性 `name` の値 無い・受けない所は `None`
    #[cfg(target_os = "linux")]
    fn attribute(
        place: &CStr,
        opened: Option<libc::c_int>,
        name: &CStr,
    ) -> io::Result<Option<Vec<u8>>> {
        let mut buffer = vec![0u8; 1024];
        loop {
            // SAFETY: buffer は len 分の書ける場所 名前はどれも NUL で終わる
            let read = unsafe {
                match opened {
                    Some(number) => libc::fgetxattr(
                        number,
                        name.as_ptr(),
                        buffer.as_mut_ptr().cast(),
                        buffer.len(),
                    ),
                    None => libc::getxattr(
                        place.as_ptr(),
                        name.as_ptr(),
                        buffer.as_mut_ptr().cast(),
                        buffer.len(),
                    ),
                }
            };
            if let Ok(read) = usize::try_from(read) {
                buffer.truncate(read);
                return Ok(Some(buffer));
            }
            let error = io::Error::last_os_error();
            match error.raw_os_error() {
                Some(libc::ENODATA) | Some(libc::ENOTSUP) => return Ok(None),
                Some(libc::ERANGE) if buffer.len() < 1 << 20 => {
                    let grown = buffer.len() * 4;
                    buffer.resize(grown, 0);
                }
                _ => return Err(error),
            }
        }
    }

    /// 棚の既定の ACL から、中に新しく作る物が受け継ぐ ACL を組む 無ければ `None`
    ///
    /// 棚の手は O_PATH なので拡張属性を読めない（EBADF） まず `/proc/self/fd/N` を通して手の
    /// 指す実体から読む（名前で辿り直さない） これは棚を読む権利が要らないので、書けて辿れるが
    /// 一覧を読めない棚（0300）でも読める（#654 の CodeRabbit の指摘）
    ///
    /// /proc の見えない所（入れ物の中など）ではリンクが無い（ENOENT） その時だけ手から `.` を
    /// O_DIRECTORY で開き直し（手の指すフォルダそのもの）、その記述子へ `fgetxattr` を打つ
    /// （#654 の CodeRabbit の講評） 開き直すには棚を読む権利が要る 読めない（EACCES）なら、棚の
    /// 既定の ACL を当てられないのはその棚の決まりとして、ACL なしで今のまま置く 控えを置けずに
    /// 既定の棚へ逃げると、その棚を使う人に新しい世代が届かない 拡張属性を持たない所（ENOTSUP）と
    /// 既定の ACL の無い棚（ENODATA）も ACL なしで置く ほかのエラーの時だけ止める
    ///
    /// 新しく作る物の許しは、作る時の数字（ファイルは 0666）で持ち主・マスク（無ければグループ）・
    /// ほかの人の分を削った物 カーネルが作る時と同じ
    #[cfg(target_os = "linux")]
    fn inherited_access(folder: libc::c_int) -> io::Result<Option<Inherited>> {
        const NAME: &CStr = c"system.posix_acl_default";
        let place = c_text(OsStr::new(&format!("/proc/self/fd/{folder}")))?;
        let found = match attribute(&place, None, NAME) {
            Err(error) if error.raw_os_error() == Some(libc::ENOENT) => {
                let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC;
                // SAFETY: 定数の文字は NUL で終わる folder は呼ぶ側が持つ棚の手
                let opened = unsafe { libc::openat(folder, c".".as_ptr(), flags) };
                if opened < 0 {
                    let error = io::Error::last_os_error();
                    if error.raw_os_error() == Some(libc::EACCES) {
                        // 置くのは続けるが、持ち主だけにする（[`Inherited::mode_for`]）
                        return Ok(Some(Inherited {
                            value: Vec::new(),
                            unreadable: true,
                        }));
                    }
                    return Err(error);
                }
                let opened = Owned(opened);
                attribute(c"", Some(opened.0), NAME)?
            }
            other => other?,
        };
        let Some(mut value) = found else {
            return Ok(None);
        };
        if value.len() <= ACL_HEAD {
            return Ok(None);
        }
        if !(value.len() - ACL_HEAD).is_multiple_of(ACL_ENTRY)
            || u32::from_le_bytes([value[0], value[1], value[2], value[3]]) != 2
        {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        let masked = entries(&value).iter().any(|(tag, _, _)| *tag == ACL_MASK);
        for entry in value[ACL_HEAD..].as_chunks_mut::<ACL_ENTRY>().0 {
            let tag = u16::from_le_bytes([entry[0], entry[1]]);
            let cut = tag == ACL_USER_OBJ
                || tag == ACL_MASK
                || tag == ACL_OTHER
                || (tag == ACL_GROUP_OBJ && !masked);
            if cut {
                let allowed = u16::from_le_bytes([entry[2], entry[3]]) & 0o6;
                entry[2..4].copy_from_slice(&allowed.to_le_bytes());
            }
        }
        Ok(Some(Inherited {
            value,
            unreadable: false,
        }))
    }

    #[cfg(target_os = "linux")]
    fn named_entries(opened: libc::c_int) -> io::Result<Vec<(u16, u16, u32)>> {
        let value = attribute(c"", Some(opened), c"system.posix_acl_access")?;
        Ok(value
            .map(|value| compared(entries(&value), None))
            .unwrap_or_default())
    }

    #[cfg(target_os = "macos")]
    mod acl {
        //! macOS の ACL の関数（libSystem）
        use std::ffi::c_void;

        pub type Acl = *mut c_void;
        pub type Entry = *mut c_void;
        pub type Flags = *mut c_void;
        pub const ACL_TYPE_EXTENDED: libc::c_int = 0x0000_0100;
        pub const ACL_FIRST_ENTRY: libc::c_int = 0;
        pub const ACL_NEXT_ENTRY: libc::c_int = -1;
        pub const ACL_ENTRY_INHERITED: libc::c_int = 1 << 4;
        pub const ACL_ENTRY_FILE_INHERIT: libc::c_int = 1 << 5;
        pub const ACL_ENTRY_DIRECTORY_INHERIT: libc::c_int = 1 << 6;
        pub const ACL_ENTRY_LIMIT_INHERIT: libc::c_int = 1 << 7;
        pub const ACL_ENTRY_ONLY_INHERIT: libc::c_int = 1 << 8;
        pub type Permset = *mut c_void;
        /// 許す項目（acl_tag_t の ACL_EXTENDED_ALLOW）
        pub const ACL_EXTENDED_ALLOW: libc::c_int = 1;
        // acl_perm_t（sys/acl.h の __DARWIN_ACL_*）
        pub const ACL_READ_DATA: libc::c_int = 1 << 1;
        pub const ACL_WRITE_DATA: libc::c_int = 1 << 2;
        pub const ACL_EXECUTE: libc::c_int = 1 << 3;
        pub const ACL_DELETE: libc::c_int = 1 << 4;
        pub const ACL_APPEND_DATA: libc::c_int = 1 << 5;
        pub const ACL_WRITE_ATTRIBUTES: libc::c_int = 1 << 8;
        pub const ACL_READ_EXTATTRIBUTES: libc::c_int = 1 << 9;
        pub const ACL_WRITE_EXTATTRIBUTES: libc::c_int = 1 << 10;
        pub const ACL_WRITE_SECURITY: libc::c_int = 1 << 12;
        pub const ACL_CHANGE_OWNER: libc::c_int = 1 << 13;
        /// mbr_uuid_to_id が返す種類（membership.h）
        pub const ID_TYPE_UID: libc::c_int = 0;
        pub const ID_TYPE_GID: libc::c_int = 1;

        unsafe extern "C" {
            pub fn acl_get_tag_type(entry: Entry, tag: *mut libc::c_int) -> libc::c_int;
            pub fn acl_get_qualifier(entry: Entry) -> *mut c_void;
            pub fn acl_get_permset(entry: Entry, permset: *mut Permset) -> libc::c_int;
            pub fn acl_get_perm_np(permset: Permset, perm: libc::c_int) -> libc::c_int;
            pub fn acl_delete_perm(permset: Permset, perm: libc::c_int) -> libc::c_int;
            pub fn acl_set_permset(entry: Entry, permset: Permset) -> libc::c_int;
            pub fn mbr_uuid_to_id(
                uuid: *const u8,
                id: *mut libc::id_t,
                kind: *mut libc::c_int,
            ) -> libc::c_int;
            pub fn acl_get_fd_np(fd: libc::c_int, kind: libc::c_int) -> Acl;
            pub fn acl_get_entry(acl: Acl, id: libc::c_int, entry: *mut Entry) -> libc::c_int;
            pub fn acl_get_flagset_np(object: *mut c_void, flags: *mut Flags) -> libc::c_int;
            pub fn acl_get_flag_np(flags: Flags, flag: libc::c_int) -> libc::c_int;
            pub fn acl_add_flag_np(flags: Flags, flag: libc::c_int) -> libc::c_int;
            pub fn acl_delete_flag_np(flags: Flags, flag: libc::c_int) -> libc::c_int;
            pub fn acl_set_flagset_np(object: *mut c_void, flags: Flags) -> libc::c_int;
            pub fn acl_init(count: libc::c_int) -> Acl;
            pub fn acl_create_entry(acl: *mut Acl, entry: *mut Entry) -> libc::c_int;
            pub fn acl_copy_entry(to: Entry, from: Entry) -> libc::c_int;
            pub fn acl_set_fd_np(fd: libc::c_int, acl: Acl, kind: libc::c_int) -> libc::c_int;
            pub fn acl_to_text(acl: Acl, length: *mut libc::ssize_t) -> *mut libc::c_char;
            pub fn acl_free(object: *mut c_void) -> libc::c_int;
        }
    }

    /// acl_free で放す ACL
    #[cfg(target_os = "macos")]
    struct Inherited(acl::Acl);

    #[cfg(target_os = "macos")]
    impl Drop for Inherited {
        fn drop(&mut self) {
            // SAFETY: acl_init か acl_get_fd_np が返した物を 1 度だけ放す
            unsafe { acl::acl_free(self.0) };
        }
    }

    #[cfg(target_os = "macos")]
    impl Inherited {
        /// macOS の ACL は権限の数字と別に効くので、数字は呼ぶ側が後で付ける 当てるのは元の作品を
        /// 読めた人にだけ残す形（[`Inherited::narrowed`]）
        fn apply(&self, opened: libc::c_int, mode: u32, gid: u32) -> io::Result<()> {
            let narrowed = self.narrowed(mode, gid)?;
            // SAFETY: 自分で開いた記述子へ、組んだ ACL を当てる
            check(unsafe { acl::acl_set_fd_np(opened, narrowed.0, acl::ACL_TYPE_EXTENDED) })
                .map(drop)
        }

        /// 権限の数字 `mode` で新しく置いた時に付く項目の文字 組めなければ、どの控えの項目とも
        /// 合わない印を返す（使い回さずに新しく置く 安全な側）
        fn named(&self, mode: u32, gid: u32) -> Vec<String> {
            self.narrowed(mode, gid)
                .map(|narrowed| text_of(narrowed.0))
                .unwrap_or_else(|_| vec![String::from("\0")])
        }

        /// 棚の継承の項目を、元の作品（権限の数字 `mode`）を読めた人にだけ残す形にした ACL
        ///
        /// 許す項目の利用者は元の作品のほかの人の分と、グループは控えのグループ `gid` と同じなら
        /// グループの分、違えばほかの人の分と重ねる 重ねないと、元の作品を読めなかった人が棚の
        /// 継承の項目を通して控えを読める（#654 の CodeRabbit の講評 Linux の
        /// [`Inherited::narrowed`] と同じ決まり） 持ち主（保存した人）の項目は今までどおり 拒む
        /// 項目は狭める側なので残す 許しが無くなった項目も残す（Linux の項目が --- で残るのと同じ
        /// 相手が誰かは変えず、渡す許しだけを狭める） 元の数字で誰にも渡していない権限の変更と
        /// 持ち主の変更は、重ねる項目からは落とす
        fn narrowed(&self, mode: u32, gid: u32) -> io::Result<Inherited> {
            // SAFETY: 空の ACL を作る 返った物は Inherited が放す
            let made = unsafe { acl::acl_init(1) };
            if made.is_null() {
                return Err(io::Error::last_os_error());
            }
            let mut result = Inherited(made);
            // SAFETY: 引数を取らない
            let owner = unsafe { libc::geteuid() };
            let mut id = acl::ACL_FIRST_ENTRY;
            loop {
                let mut entry: acl::Entry = std::ptr::null_mut();
                // SAFETY: self.0 は持っている ACL entry は書ける場所
                if unsafe { acl::acl_get_entry(self.0, id, &mut entry) } != 0 {
                    break;
                }
                id = acl::ACL_NEXT_ENTRY;
                let mut copied: acl::Entry = std::ptr::null_mut();
                // SAFETY: result.0 は acl_init が返した物
                check(unsafe { acl::acl_create_entry(&mut result.0, &mut copied) })?;
                // SAFETY: どちらも有効な項目
                check(unsafe { acl::acl_copy_entry(copied, entry) })?;
                let Some(class) = granted_class(copied, owner, mode, gid)? else {
                    continue;
                };
                narrow_class(copied, class)?;
            }
            Ok(result)
        }

        /// macOS の ACL は権限の数字と別に効くので、数字はそのまま
        fn mode_for(&self, mode: u32) -> u32 {
            mode
        }

        fn unreadable(&self) -> bool {
            false
        }
    }

    /// 許す項目 `entry` が重なるべき元の作品の分（rwx の 3 つの印） 持ち主の項目と拒む項目は
    /// 重ねないので `None` 相手が分からない（番号を引けない）時はほかの人の分（狭い側）
    #[cfg(target_os = "macos")]
    fn granted_class(
        entry: acl::Entry,
        owner: libc::uid_t,
        mode: u32,
        gid: u32,
    ) -> io::Result<Option<u32>> {
        let mut tag: libc::c_int = 0;
        // SAFETY: entry は有効な項目
        check(unsafe { acl::acl_get_tag_type(entry, &mut tag) })?;
        if tag != acl::ACL_EXTENDED_ALLOW {
            return Ok(None);
        }
        // SAFETY: entry は有効な項目 返る物は 16 バイトの GUID で acl_free で放す
        let qualifier = unsafe { acl::acl_get_qualifier(entry) };
        if qualifier.is_null() {
            return Ok(Some(mode & 0o7));
        }
        let mut found: libc::id_t = 0;
        let mut kind: libc::c_int = -1;
        // SAFETY: qualifier は 16 バイトの GUID を指す
        let known = unsafe { acl::mbr_uuid_to_id(qualifier.cast(), &mut found, &mut kind) } == 0;
        // SAFETY: acl_get_qualifier が返した物を 1 度だけ放す
        unsafe { acl::acl_free(qualifier) };
        Ok(match (known, kind) {
            (true, acl::ID_TYPE_UID) if found == owner => None,
            (true, acl::ID_TYPE_GID) if found == gid => Some((mode >> 3) & 0o7),
            _ => Some(mode & 0o7),
        })
    }

    /// 項目 `entry` の許しを元の作品の分 `class`（rwx）と重ねる
    #[cfg(target_os = "macos")]
    fn narrow_class(entry: acl::Entry, class: u32) -> io::Result<()> {
        let read = [acl::ACL_READ_DATA, acl::ACL_READ_EXTATTRIBUTES];
        let write = [
            acl::ACL_WRITE_DATA,
            acl::ACL_APPEND_DATA,
            acl::ACL_DELETE,
            acl::ACL_WRITE_ATTRIBUTES,
            acl::ACL_WRITE_EXTATTRIBUTES,
        ];
        let mut dropped: Vec<libc::c_int> = vec![acl::ACL_WRITE_SECURITY, acl::ACL_CHANGE_OWNER];
        if class & 0o4 == 0 {
            dropped.extend(read);
        }
        if class & 0o2 == 0 {
            dropped.extend(write);
        }
        if class & 0o1 == 0 {
            dropped.push(acl::ACL_EXECUTE);
        }
        let mut permset: acl::Permset = std::ptr::null_mut();
        // SAFETY: entry は有効な項目
        check(unsafe { acl::acl_get_permset(entry, &mut permset) })?;
        for perm in dropped {
            // SAFETY: permset は entry の許し
            check(unsafe { acl::acl_delete_perm(permset, perm) })?;
        }
        // SAFETY: entry へ許しを戻す
        check(unsafe { acl::acl_set_permset(entry, permset) }).map(drop)
    }

    /// 開いたファイル `opened` の ACL に、持ち主のほかの人へ中身を読ませる許す項目があるか
    ///
    /// 拒む項目の並びやグループの顔ぶれまでは見ない 読める人がいると見る側に倒すと古い世代を
    /// 片付ける側になるが、渡す項目は [`Inherited::narrowed`] で元の作品を読めた人にだけ残すので、
    /// 読める人は元の作品も読めた人
    #[cfg(target_os = "macos")]
    fn acl_lends_reading(opened: libc::c_int) -> io::Result<bool> {
        let Some(found) = acl_at(opened)? else {
            return Ok(false);
        };
        // SAFETY: 引数を取らない
        let owner = unsafe { libc::geteuid() };
        let mut id = acl::ACL_FIRST_ENTRY;
        loop {
            let mut entry: acl::Entry = std::ptr::null_mut();
            // SAFETY: found は持っている ACL
            if unsafe { acl::acl_get_entry(found.0, id, &mut entry) } != 0 {
                return Ok(false);
            }
            id = acl::ACL_NEXT_ENTRY;
            // 持ち主の項目と拒む項目は None 読む許しは中身を読む許しで見る
            if granted_class(entry, owner, 0o7, u32::MAX)?.is_none() {
                continue;
            }
            let mut permset: acl::Permset = std::ptr::null_mut();
            // SAFETY: entry は found の項目
            check(unsafe { acl::acl_get_permset(entry, &mut permset) })?;
            // SAFETY: permset は entry の許し
            if unsafe { acl::acl_get_perm_np(permset, acl::ACL_READ_DATA) } == 1 {
                return Ok(true);
            }
        }
    }

    /// ACL の項目ごとの文字（利用者・許す拒む・許し・印） 比べるのに使う
    #[cfg(target_os = "macos")]
    fn text_of(found: acl::Acl) -> Vec<String> {
        let mut length: libc::ssize_t = 0;
        // SAFETY: found は呼んだ側が持つ ACL 返る文字は acl_free で放す
        let text = unsafe { acl::acl_to_text(found, &mut length) };
        if text.is_null() {
            return Vec::new();
        }
        // SAFETY: acl_to_text は NUL で終わる文字を返す
        let lines = unsafe { CStr::from_ptr(text) }
            .to_string_lossy()
            .into_owned();
        // SAFETY: acl_to_text が返した物を 1 度だけ放す
        unsafe { acl::acl_free(text.cast()) };
        // 1 行目は版の見出し
        lines.lines().skip(1).map(str::to_owned).collect()
    }

    /// 記述子 `opened` の ACL 無い・受けない所は `None`
    #[cfg(target_os = "macos")]
    fn acl_at(opened: libc::c_int) -> io::Result<Option<Inherited>> {
        // SAFETY: opened は呼んだ側が開いている記述子
        let found = unsafe { acl::acl_get_fd_np(opened, acl::ACL_TYPE_EXTENDED) };
        if found.is_null() {
            let error = io::Error::last_os_error();
            return match error.raw_os_error() {
                Some(libc::ENOENT) | Some(libc::ENOTSUP) => Ok(None),
                _ => Err(error),
            };
        }
        Ok(Some(Inherited(found)))
    }

    /// 棚の継承の印の付いた項目から、中に新しく作るファイルが受け継ぐ ACL を組む 無ければ `None`
    ///
    /// 受け継いだ項目は継承の印を外し、受け継いだ印を付ける（カーネルが作る時と同じ） 棚の手は
    /// 辿る権利だけで開いた物なので、読めなければ中の「.」を読む手で開き直して読む
    #[cfg(target_os = "macos")]
    fn inherited_access(folder: libc::c_int) -> io::Result<Option<Inherited>> {
        let source = match acl_at(folder) {
            Ok(found) => found,
            Err(_) => {
                let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC;
                // SAFETY: 定数の文字は NUL で終わる
                let opened = Owned(check(unsafe {
                    libc::openat(folder, c".".as_ptr(), flags)
                })?);
                acl_at(opened.0)?
            }
        };
        let Some(source) = source else {
            return Ok(None);
        };
        // SAFETY: 空の ACL を作る 返った物は Inherited が放す
        let made = unsafe { acl::acl_init(1) };
        if made.is_null() {
            return Err(io::Error::last_os_error());
        }
        let mut result = Inherited(made);
        let mut count = 0;
        let mut id = acl::ACL_FIRST_ENTRY;
        loop {
            let mut entry: acl::Entry = std::ptr::null_mut();
            // SAFETY: source は上で取った ACL entry は書ける場所
            if unsafe { acl::acl_get_entry(source.0, id, &mut entry) } != 0 {
                break;
            }
            id = acl::ACL_NEXT_ENTRY;
            let mut flags: acl::Flags = std::ptr::null_mut();
            // SAFETY: entry は source の項目
            check(unsafe { acl::acl_get_flagset_np(entry, &mut flags) })?;
            // SAFETY: flags は entry の印
            if unsafe { acl::acl_get_flag_np(flags, acl::ACL_ENTRY_FILE_INHERIT) } != 1 {
                continue;
            }
            let mut copied: acl::Entry = std::ptr::null_mut();
            // SAFETY: result.0 は acl_init が返した物 入れ物が足りなければ広げて付け替える
            check(unsafe { acl::acl_create_entry(&mut result.0, &mut copied) })?;
            // SAFETY: どちらも有効な項目
            check(unsafe { acl::acl_copy_entry(copied, entry) })?;
            let mut marks: acl::Flags = std::ptr::null_mut();
            // SAFETY: copied は result の項目
            check(unsafe { acl::acl_get_flagset_np(copied, &mut marks) })?;
            for flag in [
                acl::ACL_ENTRY_FILE_INHERIT,
                acl::ACL_ENTRY_DIRECTORY_INHERIT,
                acl::ACL_ENTRY_LIMIT_INHERIT,
                acl::ACL_ENTRY_ONLY_INHERIT,
            ] {
                // SAFETY: marks は copied の印
                check(unsafe { acl::acl_delete_flag_np(marks, flag) })?;
            }
            // SAFETY: 同上
            check(unsafe { acl::acl_add_flag_np(marks, acl::ACL_ENTRY_INHERITED) })?;
            // SAFETY: copied へ印を戻す
            check(unsafe { acl::acl_set_flagset_np(copied, marks) })?;
            count += 1;
        }
        Ok((count > 0).then_some(result))
    }

    #[cfg(target_os = "macos")]
    fn named_entries(opened: libc::c_int) -> io::Result<Vec<String>> {
        Ok(acl_at(opened)?
            .map(|found| text_of(found.0))
            .unwrap_or_default())
    }

    /// そのほかの Unix は受け継ぐ許しを扱わない
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    struct Inherited;

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    impl Inherited {
        fn apply(&self, _opened: libc::c_int, _mode: u32, _gid: u32) -> io::Result<()> {
            Ok(())
        }

        fn named(&self, _mode: u32, _gid: u32) -> Vec<u8> {
            Vec::new()
        }

        fn mode_for(&self, mode: u32) -> u32 {
            mode
        }

        fn unreadable(&self) -> bool {
            false
        }
    }

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    fn inherited_access(_folder: libc::c_int) -> io::Result<Option<Inherited>> {
        Ok(None)
    }

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    fn named_entries(_opened: libc::c_int) -> io::Result<Vec<u8>> {
        Ok(Vec::new())
    }

    #[cfg(test)]
    thread_local! {
        /// 試験が、排他の改名もハードリンクも使えない置き場を差し込む印（スレッドごと） CI の
        /// ディスクはどちらも使えるので、使えない置き場で戻せない時の動きは、差し込まないと
        /// 見えない
        pub static BARE: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    }

    /// 排他の改名もハードリンクも使えない置き場として振る舞うか（試験だけ）
    fn bare_filesystem() -> bool {
        #[cfg(test)]
        return BARE.with(std::cell::Cell::get);
        #[cfg(not(test))]
        false
    }

    #[cfg(target_os = "linux")]
    fn exclusive_rename(
        from_folder: libc::c_int,
        from: &CString,
        to_folder: libc::c_int,
        to: &CString,
    ) -> io::Result<bool> {
        if bare_filesystem() {
            return Ok(false);
        }
        // glibc の renameat2 は 2.28 から 古い glibc の機械でも読めるよう、呼び出しを直に使う
        // SAFETY: どちらの名前も NUL で終わる
        let result = unsafe {
            libc::syscall(
                libc::SYS_renameat2,
                from_folder,
                from.as_ptr(),
                to_folder,
                to.as_ptr(),
                libc::RENAME_NOREPLACE,
            )
        };
        if result == 0 {
            return Ok(true);
        }
        let error = io::Error::last_os_error();
        match error.raw_os_error() {
            // ENOSYS は 3.15 より古いカーネル EINVAL は印を扱えないファイルシステム EPERM は
            // 呼び出しを断る古い seccomp の決まり（コンテナ） 本当に権限が無いときはリンクも断られる
            Some(libc::ENOSYS | libc::EINVAL | libc::EPERM) => Ok(false),
            _ => Err(error),
        }
    }

    #[cfg(target_os = "macos")]
    fn exclusive_rename(
        from_folder: libc::c_int,
        from: &CString,
        to_folder: libc::c_int,
        to: &CString,
    ) -> io::Result<bool> {
        if bare_filesystem() {
            return Ok(false);
        }
        // SAFETY: どちらの名前も NUL で終わる
        let result = unsafe {
            libc::renameatx_np(
                from_folder,
                from.as_ptr(),
                to_folder,
                to.as_ptr(),
                libc::RENAME_EXCL,
            )
        };
        if result == 0 {
            return Ok(true);
        }
        let error = io::Error::last_os_error();
        match error.raw_os_error() {
            // 印を扱えないファイルシステム（FAT や一部のネットワークの所）
            Some(libc::ENOTSUP | libc::EINVAL) => Ok(false),
            _ => Err(error),
        }
    }

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    fn exclusive_rename(
        _from_folder: libc::c_int,
        _from: &CString,
        _to_folder: libc::c_int,
        _to: &CString,
    ) -> io::Result<bool> {
        Ok(false)
    }

    /// 置き換えない改名 先があれば EEXIST（Python では FileExistsError）
    fn rename_new(
        from_folder: libc::c_int,
        from: &CString,
        to_folder: libc::c_int,
        to: &CString,
    ) -> io::Result<()> {
        if exclusive_rename(from_folder, from, to_folder, to)? {
            return Ok(());
        }
        if bare_filesystem() {
            return Err(io::Error::from_raw_os_error(libc::EPERM));
        }
        // 張るのは名前そのもの（リンクなら辿らない 印 0） 先があれば断るので置き換えない
        // SAFETY: どちらの名前も NUL で終わる
        check(unsafe { libc::linkat(from_folder, from.as_ptr(), to_folder, to.as_ptr(), 0) })?;
        // 張れた時点で新しい名前は置けている ここから先の後始末の失敗は置けた結果を覆さない
        // 失敗と返すと、呼ぶ側は置けていない物として戻したり控え直したりし、置けた物と食い違う
        // （PR #638 の CodeRabbit の指摘） 後始末に失敗しても、元の名前が同じ中身の余分な名前と
        // して残るだけで、中身は失わない
        if let Ok(placed) = status_at(to_folder, to, libc::AT_SYMLINK_NOFOLLOW) {
            drop_old_name(from_folder, from, &placed);
        }
        Ok(())
    }

    /// 張った後に元の名前を外す 外すのは、張った物と同じ実体のときだけ
    ///
    /// 張ってから名前で外すと、その間に元の名前へ別のファイルを付け替えられたとき、そちらを
    /// 消す（PR #638 の CodeRabbit の指摘） 元の名前を自分だけが知る名前へ 1 度に移し（移すのは
    /// 名前に今ある物そのもの）、移した物が張った物と同じときだけ消す 違えば元の名前へ戻す
    /// 戻せなければ消さずに残し、張った新しい名前は置けているので成功として返す
    fn drop_old_name(folder: libc::c_int, from: &CString, placed: &libc::stat) {
        // 隠れた名前は元の名前と同じ親フォルダの中に、元の名前を含めずに短く作る 元の名前は錠の
        // ように区切りを含む道筋のこともあり、頭に「.」を足すと親の外（別のフォルダ）を指す
        // 元の名前を含めると、長い名前で名前の長さの上限を超える（PR #638 の CodeRabbit の指摘）
        let bytes = from.as_bytes();
        let parent = bytes
            .iter()
            .rposition(|&byte| byte == b'/')
            .map_or(&bytes[..0], |slash| &bytes[..=slash]);
        let mut hidden = parent.to_vec();
        hidden.extend_from_slice(format!(".sashimono-{}.linked", unique()).as_bytes());
        let Ok(hidden) = c_text(OsStr::from_bytes(&hidden)) else {
            return;
        };
        // 元の名前が無い（別の片付けが先に外した）か移せなければ、そのままにする
        // SAFETY: どちらの名前も NUL で終わる
        if unsafe { libc::renameat(folder, from.as_ptr(), folder, hidden.as_ptr()) } != 0 {
            return;
        }
        match status_at(folder, &hidden, libc::AT_SYMLINK_NOFOLLOW) {
            Ok(moved) if same(placed, &moved) => {
                // SAFETY: hidden は NUL で終わる 自分だけが知る名前を外す
                unsafe { libc::unlinkat(folder, hidden.as_ptr(), 0) };
            }
            _ => {
                // 別の物を移した 張って元の名前へ戻し（先があれば断る）、戻せたら隠れた名前を外す
                // SAFETY: どちらの名前も NUL で終わる
                let back =
                    unsafe { libc::linkat(folder, hidden.as_ptr(), folder, from.as_ptr(), 0) };
                if back == 0 {
                    // SAFETY: hidden は NUL で終わる
                    unsafe { libc::unlinkat(folder, hidden.as_ptr(), 0) };
                }
            }
        }
    }

    /// 開いたフォルダの中の名前を並べる 名前で並べると、差し替えた先の名前を拾う
    /// 並べるには読む権利が要る 開いた手（O_PATH・O_SEARCH）とは別に、その中の「.」を読んで開く
    pub fn list(handle: Handle, _folder: &Path) -> io::Result<Vec<OsString>> {
        let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC;
        // SAFETY: 定数の文字は NUL で終わる
        let opened = check(unsafe { libc::openat(descriptor(handle)?, c".".as_ptr(), flags) })?;
        // SAFETY: opened は今開いた記述子 成功すれば closedir が閉じる
        let stream = unsafe { libc::fdopendir(opened) };
        if stream.is_null() {
            let error = io::Error::last_os_error();
            drop(Owned(opened));
            return Err(error);
        }
        let mut names = Vec::new();
        let result = loop {
            // SAFETY: 終わりと失敗を見分けるため、読む前に errno を 0 にする
            unsafe { *errno() = 0 };
            // SAFETY: stream は開いている
            let entry = unsafe { libc::readdir(stream) };
            if entry.is_null() {
                // SAFETY: errno を読むだけ
                let code = unsafe { *errno() };
                break if code == 0 {
                    Ok(())
                } else {
                    Err(io::Error::from_raw_os_error(code))
                };
            }
            // SAFETY: readdir が返した項目の名前は NUL で終わる
            let name = unsafe { std::ffi::CStr::from_ptr((*entry).d_name.as_ptr()) };
            let bytes = name.to_bytes();
            if bytes != b"." && bytes != b".." {
                names.push(OsStr::from_bytes(bytes).to_os_string());
            }
        };
        // SAFETY: fdopendir で開いた物を 1 度だけ閉じる（記述子も閉じる）
        unsafe { libc::closedir(stream) };
        result.map(|()| names)
    }

    /// 開いたフォルダ `handle` の中のフォルダ `name` を、その手から辿らずに開いて見る
    /// 返すのは（中に物があるか, 今の場所） 今の場所は開いた手から取り、取れなければ無し
    /// （[`place_of`] 覚えた道 `folder` は、今もそこを指す時だけ使う） 名前の道で開き直すと、
    /// 親を改名された後は何も無い所を見て、残りを知らせから落とす（#667 の 9 回目の講評）
    pub fn look_inside(
        handle: Handle,
        folder: &Path,
        name: &OsStr,
    ) -> io::Result<(bool, Option<OsString>)> {
        let text = c_text(name)?;
        let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        // SAFETY: text は NUL で終わる
        let opened = Owned(check(unsafe {
            libc::openat(descriptor(handle)?, text.as_ptr(), flags)
        })?);
        let filled = !list(Handle::from(opened.0), folder)?.is_empty();
        Ok((filled, place_of(opened.0, &folder.join(name))))
    }

    #[cfg(target_os = "linux")]
    fn errno() -> *mut libc::c_int {
        // SAFETY: 今のスレッドの errno の場所を返すだけ
        unsafe { libc::__errno_location() }
    }

    #[cfg(not(target_os = "linux"))]
    fn errno() -> *mut libc::c_int {
        // SAFETY: 今のスレッドの errno の場所を返すだけ
        unsafe { libc::__error() }
    }

    /// 開いたフォルダの中の名前を読むために開く リンクは辿らない 普通のファイルだけを開く
    ///
    /// 待たずに開き（O_NONBLOCK）、普通のファイルでなければ閉じて断る 名前付きパイプへ
    /// 差し替えられたとき、待って開くと書き手が現れるまで止まり、編集画面ごと動かなくなる
    /// （PR #638 の CodeRabbit の指摘） 普通のファイルと分かった後は待つ形へ戻す
    pub fn open_read(handle: Handle, _folder: &Path, name: &OsStr) -> io::Result<libc::c_int> {
        let text = c_text(name)?;
        let flags =
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK | libc::O_NOCTTY;
        // SAFETY: text は NUL で終わる
        let opened = Owned(check(unsafe {
            libc::openat(descriptor(handle)?, text.as_ptr(), flags)
        })?);
        if status(opened.0)?.st_mode & libc::S_IFMT != libc::S_IFREG {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        }
        // SAFETY: 自分の記述子の印を読んで書くだけ
        let current = check(unsafe { libc::fcntl(opened.0, libc::F_GETFL) })?;
        // SAFETY: 同上
        check(unsafe { libc::fcntl(opened.0, libc::F_SETFL, current & !libc::O_NONBLOCK) })?;
        let number = opened.0;
        std::mem::forget(opened);
        Ok(number)
    }

    pub fn unlink(handle: Handle, _folder: &Path, name: &OsStr) -> io::Result<()> {
        let text = c_text(name)?;
        // SAFETY: text は NUL で終わる
        check(unsafe { libc::unlinkat(descriptor(handle)?, text.as_ptr(), 0) })?;
        Ok(())
    }

    /// 照らして消す物を移す、仮のフォルダの中の名前
    const WITHDRAWN: &CStr = c"x";

    /// 照らした物（[`remove_verified`] の 1） 移した後に同じ物かを [`Held::is`] で見分ける
    struct Held {
        /// Linux は辿らずに名前その物を記述子で持つ（O_PATH） 読む権利が無い物でも持て、持って
        /// いる間は番号が使い回されない
        #[cfg(target_os = "linux")]
        _opened: Owned,
        /// 照らした時の身元
        seen: libc::stat,
    }

    impl Held {
        /// 名前に今ある物をリンクを辿らずに持つ
        #[cfg(target_os = "linux")]
        fn take(folder: libc::c_int, text: &CString) -> io::Result<Held> {
            let flags = libc::O_PATH | libc::O_NOFOLLOW | libc::O_CLOEXEC;
            // SAFETY: text は NUL で終わる
            let opened = Owned(check(unsafe {
                libc::openat(folder, text.as_ptr(), flags)
            })?);
            let seen = status(opened.0)?;
            Ok(Held {
                _opened: opened,
                seen,
            })
        }

        /// macOS には O_PATH が無い 読む権利で開くと、読む権利を外した控え（0200 など）を名前で
        /// 消せていたのに消せなくなる（#667 の CodeRabbit の指摘） そこで開かずにリンクを辿らず
        /// 身元を見るだけにし、移した後は作った時刻（改名で変わらず、番号を使い回した別の物なら
        /// 違う）まで比べて、持たずに同じ物かを見分ける
        #[cfg(not(target_os = "linux"))]
        fn take(folder: libc::c_int, text: &CString) -> io::Result<Held> {
            let seen = status_at(folder, text, libc::AT_SYMLINK_NOFOLLOW)?;
            Ok(Held { seen })
        }

        /// 移した物 `moved` が照らした物か 持っている間は番号が使い回されないので装置と番号で足りる
        #[cfg(target_os = "linux")]
        fn is(&self, moved: &libc::stat) -> bool {
            same(moved, &self.seen)
        }

        /// 持っていないので、照らした後に消されて同じ番号が使い回された別の物と分けるため、
        /// 大きさと作った時刻も比べる 属性を変えた時刻は改名で進むので比べられない
        #[cfg(not(target_os = "linux"))]
        fn is(&self, moved: &libc::stat) -> bool {
            same(moved, &self.seen)
                && moved.st_size == self.seen.st_size
                && (moved.st_birthtime, moved.st_birthtime_nsec)
                    == (self.seen.st_birthtime, self.seen.st_birthtime_nsec)
        }
    }

    /// `os.stat` と同じ物差しの印（装置・番号・大きさ・属性を変えた時刻のナノ秒）
    /// Python の `NameStatus.mark` と同じ値 違う作り方で比べると、同じ物でも違うと見て消せない
    /// 時刻は i128 で持つ Python の整数は桁を選ばないので、i64 のナノ秒に収まらない遠い日時
    /// （2262 年より先）の物を渡すと変換で落ち、整理の全体が止まる
    #[allow(clippy::unnecessary_cast)] // 型の幅は OS ごとに違う
    fn mark_of(found: &libc::stat) -> (u64, u128, u64, i128) {
        (
            found.st_dev as u64,
            u128::from(found.st_ino as u64),
            found.st_size as u64,
            i128::from(found.st_ctime as i64) * 1_000_000_000
                + i128::from(found.st_ctime_nsec as i64),
        )
    }

    /// 試験の印 開いたフォルダの中の `name` の今の印（[`mark_of`]）
    #[cfg(test)]
    pub fn mark_at(
        handle: Handle,
        _folder: &Path,
        name: &OsStr,
    ) -> io::Result<(u64, u128, u64, i128)> {
        let text = c_text(name)?;
        Ok(mark_of(&status_at(
            descriptor(handle)?,
            &text,
            libc::AT_SYMLINK_NOFOLLOW,
        )?))
    }

    /// 開いたフォルダの中の普通のファイル `name` を、印が `expected` の時だけ消す
    ///
    /// 名前で照らしてから名前で消すと、その間に同じ名前へ替えられた別の物を消す（#662）
    /// そこで次の順に行う
    ///
    /// 1. 名前に今ある物をリンクを辿らずに見て、印を照らす 違えば何もしない（[`Held`] Linux は
    ///    記述子で持ち、macOS は読む権利に頼らないよう開かずに作った時刻まで覚える 属性を変えた
    ///    時刻は移すだけで進むので、移した後の印は比べられない）
    /// 2. 置き場の中に自分だけの仮のフォルダを作り（[`private_shelter`] 写しを作る所と同じ作り）、
    ///    名前の物が普通のファイルで照らした物のままかをもう 1 度見る 違えば移さない
    /// 3. 名前に今ある物をその中へ 1 度に移す 移した後は、ほかの人は名前で触れない
    /// 4. 移した物が持った物と同じなら、仮のフォルダの中で消す 違えば（2 の後に替えられた）、
    ///    置き換えない改名で元の名前へ戻す（[`put_back`]） 戻せなければ消さずに仮のフォルダに
    ///    残し、その場所を返す（[`super::Removal::Stranded`]）
    ///
    /// 照らすのと移すのの間の窓は POSIX では無くせないが、移してから照らすので消し間違いには
    /// ならない 移してから消すまでの間に落ちると仮のフォルダに物が残る 次に同じフォルダで消す
    /// 時に、中身があれば場所を知らせる（Python の `Folder.find_leftovers` 何も消さない）
    ///
    /// `between` は試験が名前を替える競りを作る口（`"rechecking"` は 1 度目に照らした後・
    /// `"checked"` は 2 度目に照らした後で移す直前・`"sheltered"` は仮のフォルダへ移した後）
    /// Windows と同じく `"checked"` は照らし終えて手を下す直前
    pub fn remove_verified(
        handle: Handle,
        named: &Path,
        name: &OsStr,
        expected: (u64, u128, u64, i128),
        between: &mut dyn FnMut(&str),
    ) -> io::Result<super::Removal> {
        let folder = descriptor(handle)?;
        let text = c_text(name)?;
        let held = Held::take(folder, &text)?;
        // リンクやフォルダへ替わっていれば、覚えた普通のファイルとは別の物
        if !regular(&held.seen) || mark_of(&held.seen) != expected {
            return Ok(super::Removal::Kept);
        }
        let shelter = c_text(OsStr::new(&format!(".sashimono-{}.withdrawing", unique())))?;
        // SAFETY: shelter は NUL で終わる
        check(unsafe { libc::mkdirat(folder, shelter.as_ptr(), 0o700) })?;
        let outcome = withdraw_into(folder, named, &text, &shelter, &held, between);
        if !matches!(outcome, Ok(super::Removal::Stranded(_))) {
            // 中は空（消したか戻したか移さなかった）なので、フォルダごと消す 消せなければ空の
            // まま残る（中身が無いので知らせもしない）
            // SAFETY: shelter は NUL で終わる
            unsafe { libc::unlinkat(folder, shelter.as_ptr(), libc::AT_REMOVEDIR) };
        }
        outcome
    }

    /// 普通のファイルか
    fn regular(found: &libc::stat) -> bool {
        found.st_mode & libc::S_IFMT == libc::S_IFREG
    }

    /// [`remove_verified`] の 2 から 4 照らした物 `held` と照らす
    fn withdraw_into(
        folder: libc::c_int,
        named: &Path,
        text: &CString,
        shelter: &CString,
        held: &Held,
        between: &mut dyn FnMut(&str),
    ) -> io::Result<super::Removal> {
        let inside = private_shelter(folder, shelter)?;
        between("rechecking");
        // 移す前にもう 1 度見る 照らした後にフォルダやリンクへ替わった物を移すと、戻す手が無い
        // 置き場（排他の改名の無い所）ではフォルダを元の名前へ戻せない
        let now = status_at(folder, text, libc::AT_SYMLINK_NOFOLLOW)?;
        if !regular(&now) || !held.is(&now) {
            return Ok(super::Removal::Kept);
        }
        between("checked");
        // 仮のフォルダは作ったばかりで空、自分だけが入れるので、置き換えの無い改名で足りる
        // SAFETY: どちらの名前も NUL で終わる
        check(unsafe { libc::renameat(folder, text.as_ptr(), inside.0, WITHDRAWN.as_ptr()) })?;
        between("sheltered");
        let item = WITHDRAWN.to_owned();
        let matched = status_at(inside.0, &item, libc::AT_SYMLINK_NOFOLLOW)
            .is_ok_and(|moved| regular(&moved) && held.is(&moved));
        if matched {
            // SAFETY: WITHDRAWN は NUL で終わる 自分だけが入れるフォルダの中の物を消す
            if unsafe { libc::unlinkat(inside.0, WITHDRAWN.as_ptr(), 0) } == 0 {
                return Ok(super::Removal::Removed);
            }
            // 消せなければ元の名前へ戻し、消せなかったと返す（名前で消していた前と同じ結果）
            let error = io::Error::last_os_error();
            return match put_back(inside.0, folder, named, text, shelter) {
                super::Removal::Stranded(at) => Ok(super::Removal::Stranded(at)),
                _ => Err(error),
            };
        }
        Ok(put_back(inside.0, folder, named, text, shelter))
    }

    /// 仮のフォルダへ移した物を、置き換えずに元の名前へ戻す 戻せなければ場所を返す
    ///
    /// 普通のファイルは [`rename_new`]（排他の改名が無ければハードリンクを張って外す）で戻す
    /// フォルダはハードリンクを張れないので排他の改名だけで戻す どちらも使えない置き場では
    /// 戻さずに仮のフォルダに残す 消しはしないので、中身は失わない
    /// `named` は呼ぶ側が覚えたフォルダの道（今の場所を確かめる手掛かり）
    fn put_back(
        inside: libc::c_int,
        folder: libc::c_int,
        named: &Path,
        text: &CString,
        shelter: &CString,
    ) -> super::Removal {
        let item = WITHDRAWN.to_owned();
        let directory = status_at(inside, &item, libc::AT_SYMLINK_NOFOLLOW)
            .is_ok_and(|moved| moved.st_mode & libc::S_IFMT == libc::S_IFDIR);
        let back = if directory {
            exclusive_rename(inside, &item, folder, text).unwrap_or(false)
        } else {
            rename_new(inside, &item, folder, text).is_ok()
        };
        if back {
            return super::Removal::Kept;
        }
        // 場所は仮のフォルダの開いた手から今の場所を取る 処理の間に親のフォルダを改名されると、
        // 呼ぶ側が覚えた古い道へ名前をつなげた場所には何も無い 今の場所が分からなければ、
        // フォルダの中の道筋（相対の道）を返す 呼ぶ側は相対の道を「場所が分からない」と知らせ、
        // 古い道へつなげて場所として出さない（#667 の 8 回目の講評）
        let mut at = place_of(inside, &named.join(OsStr::from_bytes(shelter.as_bytes())))
            .unwrap_or_else(|| OsString::from(OsStr::from_bytes(shelter.as_bytes())));
        at.push("/");
        at.push(OsStr::from_bytes(WITHDRAWN.to_bytes()));
        super::Removal::Stranded(at)
    }

    /// 開いたフォルダ `opened` の今の場所（絶対の道） 分からなければ無し
    ///
    /// Linux は `/proc/self/fd/N` を読み、macOS は `F_GETPATH` で聞く 取れなければ、呼ぶ側が
    /// 覚えた道 `guess` を試す どれも開いた手と同じ物（装置と番号）か照らしてから返す 照らさ
    /// ないと、Linux で消えた物に付く「 (deleted)」や、親を改名された後の古い道を場所と取り違える
    fn place_of(opened: libc::c_int, guess: &Path) -> Option<OsString> {
        let held = status(opened).ok()?;
        os_place(opened)
            .into_iter()
            .chain(std::iter::once(guess.as_os_str().as_bytes().to_vec()))
            .find(|found| found.starts_with(b"/") && points_at(found, &held))
            .map(|found| OsStr::from_bytes(&found).to_owned())
    }

    /// 道 `found` の物（リンクは辿らない）が `held` と同じ物か
    fn points_at(found: &[u8], held: &libc::stat) -> bool {
        let Ok(text) = CString::new(found) else {
            return false;
        };
        // SAFETY: stat は値だけの構造体なので 0 で埋めてよい
        let mut named: libc::stat = unsafe { std::mem::zeroed() };
        // SAFETY: text は NUL で終わる 結果は自分の領域へ書かせる
        (unsafe { libc::lstat(text.as_ptr(), &mut named) } == 0)
            && named.st_dev == held.st_dev
            && named.st_ino == held.st_ino
    }

    #[cfg(test)]
    thread_local! {
        /// 試験が、開いた手から今の場所を取れない置き場（ほかの Unix など）を差し込む印
        pub static NO_PLACE: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    }

    /// 開いた手から今の場所を取れない置き場として振る舞うか（試験だけ）
    fn place_unknown() -> bool {
        #[cfg(test)]
        return NO_PLACE.with(std::cell::Cell::get);
        #[cfg(not(test))]
        false
    }

    #[cfg(target_os = "linux")]
    fn os_place(opened: libc::c_int) -> Option<Vec<u8>> {
        use std::os::unix::ffi::OsStringExt;
        if place_unknown() {
            return None;
        }
        std::fs::read_link(format!("/proc/self/fd/{opened}"))
            .ok()
            .map(|found| found.into_os_string().into_vec())
    }

    #[cfg(target_os = "macos")]
    fn os_place(opened: libc::c_int) -> Option<Vec<u8>> {
        if place_unknown() {
            return None;
        }
        let mut buffer = vec![0_u8; libc::PATH_MAX as usize];
        // SAFETY: F_GETPATH は PATH_MAX の長さの領域へ NUL で終わる道を書く
        if unsafe { libc::fcntl(opened, libc::F_GETPATH, buffer.as_mut_ptr()) } != 0 {
            return None;
        }
        let length = buffer.iter().position(|&byte| byte == 0)?;
        buffer.truncate(length);
        Some(buffer)
    }

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    fn os_place(_opened: libc::c_int) -> Option<Vec<u8>> {
        let _ = place_unknown();
        None
    }

    /// Linux 誰も開いていない時だけ消す 開いている人がいれば消さない
    ///
    /// 書き込みのリース（F_SETLEASE）は、ほかに誰もそのファイルを開いていないときだけ取れる
    /// ただしリースは、取った後に相手が開こうとして待つ間に期限で外れうる（PR #638 の CodeRabbit
    /// の指摘） そこで名前をすぐには消さず、次の順で行う
    ///
    /// 1. リースを取る 取れなければ誰かが開いているので消さない
    /// 2. 置き換えない改名で、自分だけが知る名前（`.<名前>.<印>.deleting`）へ 1 度に移し、移した
    ///    物がリースを取った物かを照らす 違えば戻す 元の名前で新しく開こうとする相手は、ここから
    ///    先は「無い」と断られる（書いている物を失うことは無い）
    /// 3. リースがまだ破られていないかを見る 破られていれば、元の名前を外す前に誰かが開いた
    ///    （待っている・期限で通った） そのときは張った名前を元の名前へ戻して消さない 戻せば、
    ///    相手が開いた物にはまた名前が付いているので、相手の更新は消えない
    /// 4. 破られていなければ、自分だけが知る名前を外す この名前を開く相手はいない
    ///
    /// リースの知らせの信号（既定の SIGIO はプロセスごと終わる）は SIGURG に替える SIGURG に
    /// 誰かが受け口を付けていれば、知らせが割り込むので消さない
    #[cfg(target_os = "linux")]
    pub fn delete_if_unheld(
        handle: Handle,
        _folder: &Path,
        name: &OsStr,
        expected: (u64, u128, u64, i64),
    ) -> bool {
        const F_SETSIG: libc::c_int = 10;
        let (Ok(folder), Ok(text)) = (descriptor(handle), c_text(name)) else {
            return false;
        };
        if !signal_is_ignored(libc::SIGURG) {
            return false;
        }
        // O_NONBLOCK 相手がリースを持っていれば、待たずに断られる
        let flags =
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK | libc::O_NOCTTY;
        // SAFETY: text は NUL で終わる
        let Ok(opened) = check(unsafe { libc::openat(folder, text.as_ptr(), flags) }) else {
            return false;
        };
        let file = Owned(opened);
        let Ok(held) = status(file.0) else {
            return false;
        };
        if held.st_mode & libc::S_IFMT != libc::S_IFREG {
            return false;
        }
        // 並べてから開くまでに、同じ名前へ別の物（ほかのアプリが書いている物）を付け替えられて
        // いれば消さない 名前だけで開くと、決めた物とは違う物を消す（PR #638 の CodeRabbit の指摘）
        if identity_of(&held) != expected {
            return false;
        }
        // SAFETY: 自分の記述子の設定だけを変える
        if unsafe { libc::fcntl(file.0, F_SETSIG, libc::SIGURG) } != 0
            || unsafe { libc::fcntl(file.0, libc::F_SETLEASE, libc::F_WRLCK) } != 0
        {
            return false;
        }
        // リースを取るまでの間に、ほかに開いていた書き手が書き換えて閉じたかもしれない（リースは
        // 取った後に開く相手しか止めない） 取った後にもう一度見て、大きさと更新時刻まで並べた
        // ときの物と同じときだけ消す（PR #638 の CodeRabbit の指摘）
        let unchanged = status(file.0).is_ok_and(|now| identity_of(&now) == expected);
        let removed = unchanged && remove_under_lease(folder, &text, name, file.0, &held);
        // SAFETY: 自分のリースを放す 閉じても放れるが、閉じるまでの間に開こうとする相手を待たせない
        unsafe { libc::fcntl(file.0, libc::F_SETLEASE, libc::F_UNLCK) };
        removed
    }

    /// 上の 2 から 4 リースを持ったまま呼ぶ
    #[cfg(target_os = "linux")]
    fn remove_under_lease(
        folder: libc::c_int,
        text: &CString,
        name: &OsStr,
        file: libc::c_int,
        held: &libc::stat,
    ) -> bool {
        let mut hidden = OsString::from(".");
        hidden.push(name);
        hidden.push(format!(".{}.deleting", unique()));
        let Ok(hidden) = c_text(&hidden) else {
            return false;
        };
        // 名前を確かめてから張るのでは、その間に別のアプリが同じ名前へ別のファイルを付け替えると、
        // そちら（開いて書いている物）を移して消す（PR #638 の CodeRabbit の指摘） 置き換えない
        // 改名で 1 度に移し、移した物の身元がリースを取った物かを照らす 置き換えない改名が無い
        // ファイルシステムでは確かめられないので消さない
        match exclusive_rename(folder, text, folder, &hidden) {
            Ok(true) => {}
            _ => return false,
        }
        match status_at(folder, &hidden, libc::AT_SYMLINK_NOFOLLOW) {
            Ok(moved) if same(held, &moved) => {}
            _ => {
                // 移したのは別の物 元の名前へ戻す（戻せなくても消さない 隠れた名前は次の片付けで
                // 呼ぶ側が見つけ、消さずに元の名前へ戻すか人に知らせる）
                let _ = rename_new(folder, &hidden, folder, text);
                return false;
            }
        }
        // SAFETY: 自分の記述子のリースの今の形を読むだけ
        let lease = unsafe { libc::fcntl(file, libc::F_GETLEASE) };
        if lease != libc::F_WRLCK {
            // 元の名前を外すまでに誰かが開いた 名前を戻して、相手の物を残す
            let _ = rename_new(folder, &hidden, folder, text);
            return false;
        }
        // SAFETY: hidden は NUL で終わる 自分だけが知る名前を外す
        unsafe { libc::unlinkat(folder, hidden.as_ptr(), 0) == 0 }
    }

    /// `os.stat` と同じ形の身元（装置・番号・大きさ・更新時刻のナノ秒）
    #[cfg(target_os = "linux")]
    fn identity_of(found: &libc::stat) -> (u64, u128, u64, i64) {
        #[allow(clippy::unnecessary_cast)] // 型の幅は OS ごとに違う
        (
            found.st_dev as u64,
            u128::from(found.st_ino as u64),
            found.st_size as u64,
            (found.st_mtime as i64) * 1_000_000_000 + found.st_mtime_nsec as i64,
        )
    }

    #[cfg(target_os = "linux")]
    fn signal_is_ignored(signal: libc::c_int) -> bool {
        let mut current = std::mem::MaybeUninit::<libc::sigaction>::uninit();
        // SAFETY: 今の受け口を読むだけ（新しい値は渡さない）
        if unsafe { libc::sigaction(signal, std::ptr::null(), current.as_mut_ptr()) } != 0 {
            return false;
        }
        // SAFETY: sigaction が成功したので埋まっている
        let handler = unsafe { current.assume_init() }.sa_sigaction;
        handler == libc::SIG_DFL || handler == libc::SIG_IGN
    }

    /// macOS などは、ほかに開いている人を確かめる手段が無い 確かめられない物は消さない
    /// 消せずに上限を超えた分は、呼ぶ側が人に知らせる（`Expected.waiting`）
    #[cfg(not(target_os = "linux"))]
    pub fn delete_if_unheld(
        _handle: Handle,
        _folder: &Path,
        _name: &OsStr,
        _expected: (u64, u128, u64, i64),
    ) -> bool {
        false
    }

    /// 錠の仮の名前に混ぜる印 同じプロセスの中でも重ならないよう数を足す
    fn unique() -> String {
        static COUNT: AtomicU64 = AtomicU64::new(0);
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|elapsed| elapsed.as_nanos())
            .unwrap_or(0);
        format!(
            "{:x}{:x}{:x}",
            std::process::id(),
            nanos,
            COUNT.fetch_add(1, Ordering::Relaxed)
        )
    }

    /// ロックを掛けてから所定の名前に置く
    ///
    /// 作ってからロックを掛けると、その間に見に来た相手が「ロックが無い = 持ち主がいない」と
    /// 見て消してしまう 仮の名前で作ってロックを掛け、置き換えない改名で置く
    pub fn lock_create(path: &Path) -> io::Result<Option<Handle>> {
        let (Some(folder), Some(name)) = (path.parent(), path.file_name()) else {
            return Err(io::Error::from_raw_os_error(libc::EINVAL));
        };
        let target = c_text(path.as_os_str())?;
        loop {
            let mut temporary = OsString::from(".");
            temporary.push(name);
            temporary.push(format!(".{}", unique()));
            let temporary = c_text(folder.join(temporary).as_os_str())?;
            let flags = libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_CLOEXEC;
            // SAFETY: temporary は NUL で終わる
            let opened = match check(unsafe {
                libc::open(temporary.as_ptr(), flags, 0o666 as libc::c_uint)
            }) {
                Ok(opened) => opened,
                Err(error) if error.raw_os_error() == Some(libc::EEXIST) => continue,
                Err(error) => return Err(error),
            };
            let file = Owned(opened);
            // SAFETY: 自分で開いた記述子にロックを掛ける
            let placed = check(unsafe { libc::flock(file.0, libc::LOCK_EX | libc::LOCK_NB) })
                .and_then(|_| rename_new(libc::AT_FDCWD, &temporary, libc::AT_FDCWD, &target));
            match placed {
                Ok(()) => {
                    let kept = file.0;
                    std::mem::forget(file);
                    return Ok(Some(Handle::from(kept)));
                }
                Err(error) => {
                    // SAFETY: temporary は NUL で終わる 置けなかった仮の名前を片付ける
                    unsafe { libc::unlink(temporary.as_ptr()) };
                    if error.raw_os_error() == Some(libc::EEXIST) {
                        return Ok(None);
                    }
                    return Err(error);
                }
            }
        }
    }

    /// ロックを掛けられたら持ち主はもういない（プロセスが終わると外れる） そのときは片付ける
    ///
    /// 片付けるのはロックを掛けたまま、名前がまだ掛けたファイルを指すときだけ 外してから消すと、
    /// その間に相手が取り直した錠を消す 何度見ても名前が替わり続けるなら、持たれていると答える
    /// （取り違えて消すより、待たせる方が害が小さい）
    pub fn lock_held(path: &Path) -> io::Result<bool> {
        let text = c_text(path.as_os_str())?;
        for _ in 0..3 {
            // SAFETY: text は NUL で終わる
            let opened =
                match check(unsafe { libc::open(text.as_ptr(), libc::O_RDONLY | libc::O_CLOEXEC) })
                {
                    Ok(opened) => opened,
                    Err(error) if error.raw_os_error() == Some(libc::ENOENT) => return Ok(false),
                    Err(error) => return Err(error),
                };
            let file = Owned(opened);
            // SAFETY: 自分で開いた記述子にロックを掛けてみる
            if unsafe { libc::flock(file.0, libc::LOCK_EX | libc::LOCK_NB) } != 0 {
                return Ok(true);
            }
            let held = status(file.0)?;
            match status_at(libc::AT_FDCWD, &text, 0) {
                Ok(named) if same(&held, &named) => {
                    // SAFETY: text は NUL で終わる
                    if unsafe { libc::unlink(text.as_ptr()) } != 0 {
                        let error = io::Error::last_os_error();
                        if error.raw_os_error() != Some(libc::ENOENT) {
                            return Err(error);
                        }
                    }
                    return Ok(false);
                }
                Ok(_) => continue,
                Err(error) if error.raw_os_error() == Some(libc::ENOENT) => return Ok(false),
                Err(error) => return Err(error),
            }
        }
        Ok(true)
    }

    /// ロックを持ったまま消してから閉じる 消すのは名前がまだ自分のファイルを指すときだけ
    pub fn lock_release(path: &Path, handle: Handle) -> io::Result<()> {
        let file = Owned(descriptor(handle)?);
        let held = status(file.0)?;
        let text = c_text(path.as_os_str())?;
        match status_at(libc::AT_FDCWD, &text, 0) {
            Ok(named) if same(&held, &named) => {
                // SAFETY: text は NUL で終わる
                if unsafe { libc::unlink(text.as_ptr()) } != 0 {
                    let error = io::Error::last_os_error();
                    if error.raw_os_error() != Some(libc::ENOENT) {
                        return Err(error);
                    }
                }
                Ok(())
            }
            Ok(_) => Ok(()),
            Err(error) if error.raw_os_error() == Some(libc::ENOENT) => Ok(()),
            Err(error) => Err(error),
        }
    }

    pub fn lock_close(handle: Handle) {
        if let Ok(opened) = descriptor(handle) {
            drop(Owned(opened));
        }
    }

    /// 押さえられない理由 Linux は置き換えない改名（renameat2 3.15 から）がカーネルにあるか
    ///
    /// 無ければ AI の書き込みを断る（本人の決め 守りを弱めない） 有るかは、空の名前を渡して
    /// 呼び、「名前が無い」と「呼び出しが無い」のどちらで断られるかで見る
    #[cfg(target_os = "linux")]
    pub fn hold_problem() -> Option<&'static str> {
        static FOUND: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
        let present = *FOUND.get_or_init(|| {
            let empty = c"";
            // SAFETY: 空の名前を渡すだけで、何も変えない
            let result = unsafe {
                libc::syscall(
                    libc::SYS_renameat2,
                    libc::AT_FDCWD,
                    empty.as_ptr(),
                    libc::AT_FDCWD,
                    empty.as_ptr(),
                    libc::RENAME_NOREPLACE,
                )
            };
            result == 0 || io::Error::last_os_error().raw_os_error() != Some(libc::ENOSYS)
        });
        if present { None } else { Some("kernel") }
    }

    #[cfg(target_os = "macos")]
    pub fn hold_problem() -> Option<&'static str> {
        None
    }

    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    pub fn hold_problem() -> Option<&'static str> {
        Some("os")
    }
}

#[cfg(windows)]
mod os {
    //! Windows 押さえたフォルダは消す・名前を変えるを許さずに開いているので、名前で扱っても
    //! 押さえている間はほかの所を指さない

    use std::ffi::{OsStr, OsString, c_void};
    use std::io;
    use std::os::windows::ffi::{OsStrExt, OsStringExt};
    use std::path::Path;

    use super::{Handle, Moved, Placed};

    type RawHandle = isize;

    const INVALID: RawHandle = -1;
    const GENERIC_READ: u32 = 0x8000_0000;
    const GENERIC_WRITE: u32 = 0x4000_0000;
    const DELETE: u32 = 0x0001_0000;
    const READ_CONTROL: u32 = 0x0002_0000;
    const WRITE_DAC: u32 = 0x0004_0000;
    const UNPROTECTED_DACL_SECURITY_INFORMATION: u32 = 0x2000_0000;
    const PROTECTED_DACL_SECURITY_INFORMATION: u32 = 0x8000_0000;
    const FILE_RENAME_INFO_CLASS: i32 = 3;
    const FILE_PERSISTENT_ACLS: u32 = 0x8;
    const ACL_REVISION: u8 = 2;
    const SE_FILE_OBJECT: i32 = 1;
    const DACL_SECURITY_INFORMATION: u32 = 0x4;
    const OWNER_SECURITY_INFORMATION: u32 = 0x1;
    const TOKEN_QUERY: u32 = 0x0008;
    const TOKEN_USER: i32 = 1;
    const TOKEN_OWNER: i32 = 4;
    const TOKEN_DEFAULT_DACL: i32 = 6;
    /// 項目の印 フォルダの中に作るファイルへ受け継がせる
    const OBJECT_INHERIT_ACE: u8 = 0x01;
    const SE_DACL_PROTECTED: u16 = 0x1000;
    const SECURITY_DESCRIPTOR_REVISION: u32 = 1;
    const ERROR_INVALID_FUNCTION: u32 = 1;
    const ERROR_NOT_SUPPORTED: u32 = 50;
    const FILE_LIST_DIRECTORY: u32 = 0x0001;
    const FILE_READ_ATTRIBUTES: u32 = 0x0080;
    const FILE_SHARE_READ: u32 = 0x1;
    const FILE_SHARE_WRITE: u32 = 0x2;
    const FILE_SHARE_DELETE: u32 = 0x4;
    const CREATE_NEW: u32 = 1;
    const OPEN_EXISTING: u32 = 3;
    const FILE_ATTRIBUTE_NORMAL: u32 = 0x80;
    const FILE_ATTRIBUTE_DIRECTORY: u32 = 0x10;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
    const FILE_BASIC_INFO_CLASS: i32 = 0;
    const FILE_ATTRIBUTE_READONLY: u32 = 0x1;
    const FILE_DISPOSITION_INFO_CLASS: i32 = 4;
    const FILE_ID_INFO_CLASS: i32 = 18;
    const FILE_FLAG_BACKUP_SEMANTICS: u32 = 0x0200_0000;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    const MOVEFILE_REPLACE_EXISTING: u32 = 0x1;
    const INVALID_FILE_ATTRIBUTES: u32 = u32::MAX;
    const ERROR_FILE_NOT_FOUND: i32 = 2;
    const ERROR_PATH_NOT_FOUND: i32 = 3;
    const ERROR_ACCESS_DENIED: i32 = 5;
    const ERROR_SHARING_VIOLATION: i32 = 32;
    const ERROR_LOCK_VIOLATION: i32 = 33;
    const ERROR_FILE_EXISTS: i32 = 80;
    const ERROR_ALREADY_EXISTS: i32 = 183;

    #[repr(C)]
    #[derive(Default)]
    struct FileTime {
        low: u32,
        high: u32,
    }

    #[repr(C)]
    #[derive(Default)]
    struct FileInformation {
        attributes: u32,
        created: FileTime,
        accessed: FileTime,
        written: FileTime,
        volume: u32,
        size_high: u32,
        size_low: u32,
        links: u32,
        index_high: u32,
        index_low: u32,
    }

    /// `FILE_BASIC_INFO` 時刻の 0 は変えない
    #[repr(C)]
    #[derive(Default)]
    struct FileBasic {
        created: i64,
        accessed: i64,
        written: i64,
        changed: i64,
        attributes: u32,
    }

    #[repr(C)]
    struct FileDisposition {
        delete: u8,
    }

    /// `SECURITY_ATTRIBUTES`
    #[repr(C)]
    struct SecurityAttributes {
        length: u32,
        descriptor: *mut c_void,
        inherit: i32,
    }

    #[repr(C)]
    #[derive(Default)]
    struct FileIdInformation {
        volume: u64,
        file: [u8; 16],
    }

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetFileInformationByHandleEx(
            handle: RawHandle,
            class: i32,
            information: *mut c_void,
            size: u32,
        ) -> i32;
        fn SetFileInformationByHandle(
            handle: RawHandle,
            class: i32,
            information: *const c_void,
            size: u32,
        ) -> i32;
        fn CreateFileW(
            name: *const u16,
            access: u32,
            share: u32,
            security: *const c_void,
            disposition: u32,
            flags: u32,
            template: RawHandle,
        ) -> RawHandle;
        fn CloseHandle(handle: RawHandle) -> i32;
        fn GetFinalPathNameByHandleW(
            handle: RawHandle,
            buffer: *mut u16,
            length: u32,
            flags: u32,
        ) -> u32;
        fn GetFileInformationByHandle(handle: RawHandle, information: *mut FileInformation) -> i32;
        fn MoveFileExW(source: *const u16, target: *const u16, flags: u32) -> i32;
        fn GetVolumeInformationByHandleW(
            handle: RawHandle,
            name: *mut u16,
            name_size: u32,
            serial: *mut u32,
            component: *mut u32,
            flags: *mut u32,
            system: *mut u16,
            system_size: u32,
        ) -> i32;
        fn DeleteFileW(name: *const u16) -> i32;
        fn GetFileAttributesW(name: *const u16) -> u32;
        fn SetFileTime(
            handle: RawHandle,
            created: *const FileTime,
            accessed: *const FileTime,
            written: *const FileTime,
        ) -> i32;
        fn LocalFree(memory: *mut c_void) -> *mut c_void;
        // 戻りの型は memory.rs と ipc の宣言と合わせる（同じ関数を違う形で宣言すると clippy が断る）
        fn GetCurrentProcess() -> *mut c_void;
    }

    #[link(name = "advapi32")]
    unsafe extern "system" {
        fn GetNamedSecurityInfoW(
            name: *const u16,
            kind: i32,
            information: u32,
            owner: *mut *mut c_void,
            group: *mut *mut c_void,
            dacl: *mut *mut c_void,
            sacl: *mut *mut c_void,
            descriptor: *mut *mut c_void,
        ) -> u32;
        fn GetSecurityInfo(
            handle: RawHandle,
            kind: i32,
            information: u32,
            owner: *mut *mut c_void,
            group: *mut *mut c_void,
            dacl: *mut *mut c_void,
            sacl: *mut *mut c_void,
            descriptor: *mut *mut c_void,
        ) -> u32;
        fn SetSecurityInfo(
            handle: RawHandle,
            kind: i32,
            information: u32,
            owner: *const c_void,
            group: *const c_void,
            dacl: *const c_void,
            sacl: *const c_void,
        ) -> u32;
        fn InitializeSecurityDescriptor(descriptor: *mut c_void, revision: u32) -> i32;
        fn SetSecurityDescriptorDacl(
            descriptor: *mut c_void,
            present: i32,
            dacl: *const c_void,
            defaulted: i32,
        ) -> i32;
        fn SetSecurityDescriptorControl(descriptor: *mut c_void, mask: u16, bits: u16) -> i32;
        fn GetSecurityDescriptorLength(descriptor: *const c_void) -> u32;
        fn IsValidSecurityDescriptor(descriptor: *const c_void) -> i32;
        fn GetSecurityDescriptorDacl(
            descriptor: *const c_void,
            present: *mut i32,
            dacl: *mut *mut c_void,
            defaulted: *mut i32,
        ) -> i32;
        fn OpenProcessToken(process: RawHandle, access: u32, token: *mut RawHandle) -> i32;
        fn GetTokenInformation(
            token: RawHandle,
            class: i32,
            information: *mut c_void,
            length: u32,
            returned: *mut u32,
        ) -> i32;
        fn IsValidSid(sid: *const c_void) -> i32;
        fn GetLengthSid(sid: *const c_void) -> u32;
    }

    fn wide(text: &OsStr) -> Vec<u16> {
        text.encode_wide().chain(std::iter::once(0)).collect()
    }

    fn open(
        path: &Path,
        access: u32,
        share: u32,
        disposition: u32,
        flags: u32,
    ) -> io::Result<RawHandle> {
        open_secured(path, access, share, disposition, flags, std::ptr::null())
    }

    /// [`open`] に、作る物のセキュリティ属性（`SECURITY_ATTRIBUTES` 無ければ null）を足した物
    fn open_secured(
        path: &Path,
        access: u32,
        share: u32,
        disposition: u32,
        flags: u32,
        security: *const c_void,
    ) -> io::Result<RawHandle> {
        let name = wide(path.as_os_str());
        // SAFETY: name は 0 で終わる UTF-16 security は null か、呼ぶ側が生かしている属性
        // ハンドルは子のプロセスへ引き継がない（属性の引き継ぎの印は 0）
        let handle = unsafe {
            CreateFileW(
                name.as_ptr(),
                access,
                share,
                security,
                disposition,
                flags,
                0,
            )
        };
        if handle == INVALID {
            Err(io::Error::last_os_error())
        } else {
            Ok(handle)
        }
    }

    fn close(handle: RawHandle) {
        if handle != 0 && handle != INVALID {
            // SAFETY: 自分で開いたハンドルを 1 度だけ閉じる
            unsafe { CloseHandle(handle) };
        }
    }

    fn information(handle: RawHandle) -> io::Result<FileInformation> {
        let mut found = FileInformation::default();
        // SAFETY: found は書ける場所 handle は開いている
        if unsafe { GetFileInformationByHandle(handle, &mut found) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(found)
    }

    fn raw(handle: Handle) -> RawHandle {
        handle as RawHandle
    }

    /// 押さえるときは、中を読む権利で開く 属性を読むだけの権利で開くと共有の決まりが効かず、
    /// 持っていても名前を変えられる（2026-10-15 に手元の NTFS で確かめた）
    /// 押さえないときは、その共有の決まりが効かない属性を読むだけの権利で開く 誰の改名も
    /// 止めずに、書き終えた後に同じフォルダかを照らすための身元だけを持つ 何も開かないと
    /// 照らす物が無く、書いている間に移されて同じ場所へ別のフォルダを置かれても成功を返す
    /// （PR #638 の Copilot の指摘） 中の名前は前と同じく名前で扱う
    pub fn open_folder(path: &Path, hold: bool) -> io::Result<Handle> {
        if hold {
            let handle = open(
                path,
                FILE_LIST_DIRECTORY,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS,
            )?;
            return Ok(handle as Handle);
        }
        match open(
            path,
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
        ) {
            Ok(handle) => Ok(handle as Handle),
            // 属性を読む権利だけを断る権限の形でも、前は名前で保存できた 押さえない書き込み
            // （画面の保存）は前と同じく何も開かずに名前で書く（手 0 照らしは通る） AI の書き込みは
            // 押さえた手（上）を使うので、ここを通らない（PR #638 の CodeRabbit の指摘）
            Err(error) if error.raw_os_error() == Some(ERROR_ACCESS_DENIED) => Ok(0),
            Err(error) => Err(error),
        }
    }

    pub fn close_folder(handle: Handle) -> io::Result<()> {
        close(raw(handle));
        Ok(())
    }

    /// 開いた物とその場所の今の物の身元を比べる 開けなかった押さえない手（0）は名前で書いたので、
    /// 書いた先は名前どおりの場所
    pub fn folder_is(handle: Handle, path: &Path) -> io::Result<bool> {
        if handle == 0 {
            return Ok(true);
        }
        let held = information(raw(handle))?;
        let opened = open(
            path,
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS,
        )?;
        let named = information(opened);
        close(opened);
        let named = named?;
        Ok((held.volume, held.index_high, held.index_low)
            == (named.volume, named.index_high, named.index_low))
    }

    /// Windows はフォルダの名前の付け替えをファイルシステムが記録として書き切る（NTFS の
    /// ジャーナル） フォルダの手は読むために開いており、書き切る（FlushFileBuffers）には書く権利で
    /// 開き直す要があるので、何もしない
    pub fn sync_folder(_handle: Handle) -> io::Result<()> {
        Ok(())
    }

    /// 開いたフォルダの身元（ボリュームの番号・ファイルの番号）
    pub fn folder_identity(handle: Handle) -> io::Result<(u64, u64)> {
        let held = information(raw(handle))?;
        Ok((
            u64::from(held.volume),
            (u64::from(held.index_high) << 32) | u64::from(held.index_low),
        ))
    }

    pub fn real_path(handle: Handle) -> io::Result<Option<OsString>> {
        if handle == 0 {
            return Ok(None);
        }
        let mut buffer = vec![0_u16; 32768];
        // SAFETY: buffer の長さを渡す
        let length = unsafe {
            GetFinalPathNameByHandleW(raw(handle), buffer.as_mut_ptr(), buffer.len() as u32, 0)
        } as usize;
        if length == 0 || length >= buffer.len() {
            return Err(io::Error::last_os_error());
        }
        Ok(Some(OsString::from_wide(&buffer[..length])))
    }

    /// 新しく作る（CREATE_NEW） 共有は Python の open と同じ読み書きだけ ハンドルを返す
    /// `access` が無ければ、読み書きの許しはフォルダから受け継ぐ `access`（[`read_access`] で
    /// 読んだ元の作品のアクセス制御）があれば、その DACL を親から受け継がない印（保護）付きで
    /// 持たせて作る 作った後に絞ると、絞る前に開かれたハンドルは絞った後に書いた中身も読める
    /// （Windows は許しをハンドルを開く時に決める PR #646 の CodeRabbit の指摘） 作る時から
    /// 持たせれば、元の作品を読めない人が開ける間が無い
    /// `keep` が真なら、読み戻す・許しを当て直す・付け替える・消す権利も持つ手で作る 権利は手を開く
    /// 時に決まるので、置き終えるまで名前で開き直さずに済む Windows の権限を保存する共有では、共有の
    /// 側の利用者の SID がこの PC の物と違い、`access` で今の利用者だけに絞ると、作った本人も名前
    /// では開けない（#689）
    pub fn create(
        _handle: Handle,
        folder: &Path,
        name: &OsStr,
        _mode: u32,
        access: Option<&[u8]>,
        keep: bool,
    ) -> io::Result<isize> {
        let path = folder.join(name);
        let wanted = if keep {
            GENERIC_READ | GENERIC_WRITE | READ_CONTROL | WRITE_DAC | DELETE
        } else {
            GENERIC_WRITE
        };
        let share = FILE_SHARE_READ | FILE_SHARE_WRITE;
        let Some(access) = access else {
            return open(&path, wanted, share, CREATE_NEW, FILE_ATTRIBUTE_NORMAL);
        };
        let invalid = || io::Error::new(io::ErrorKind::InvalidData, "アクセス制御の形が違う");
        // 記述子の中の位置は 4 バイトの揃えを前提にする Python の bytes は揃えを約束しないので、
        // 揃えた入れ物へ写してから読む
        let mut aligned = vec![0u64; access.len().div_ceil(8)];
        // SAFETY: aligned は access の長さ以上の書ける場所
        unsafe {
            std::ptr::copy_nonoverlapping(
                access.as_ptr(),
                aligned.as_mut_ptr() as *mut u8,
                access.len(),
            );
        }
        let source = aligned.as_ptr() as *const c_void;
        // SAFETY: source は access の長さ分を持つ 形を確かめてから長さを見る
        if unsafe { IsValidSecurityDescriptor(source) } == 0
            || (unsafe { GetSecurityDescriptorLength(source) } as usize) > access.len()
        {
            return Err(invalid());
        }
        let (mut present, mut defaulted) = (0i32, 0i32);
        let mut dacl: *mut c_void = std::ptr::null_mut();
        // SAFETY: どれも書ける場所 dacl は source の中を指す（aligned が生きている間だけ使う）
        if unsafe { GetSecurityDescriptorDacl(source, &mut present, &mut dacl, &mut defaulted) }
            == 0
        {
            return Err(io::Error::last_os_error());
        }
        if present == 0 || dacl.is_null() {
            return Err(invalid());
        }
        // 絶対形の記述子（64 ビットで 40 バイト）を揃えた入れ物に作り、DACL だけを指させる
        // 持ち主は作る人（既定）のまま
        let mut descriptor = [0u64; 8];
        let target = descriptor.as_mut_ptr() as *mut c_void;
        // SAFETY: target は記述子の大きさ以上の書ける場所 dacl は aligned の中で生きている
        let made = unsafe {
            InitializeSecurityDescriptor(target, SECURITY_DESCRIPTOR_REVISION) != 0
                && SetSecurityDescriptorDacl(target, 1, dacl, 0) != 0
                && SetSecurityDescriptorControl(target, SE_DACL_PROTECTED, SE_DACL_PROTECTED) != 0
        };
        if !made {
            return Err(io::Error::last_os_error());
        }
        let attributes = SecurityAttributes {
            length: std::mem::size_of::<SecurityAttributes>() as u32,
            descriptor: target,
            inherit: 0,
        };
        open_secured(
            &path,
            wanted,
            share,
            CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL,
            &attributes as *const SecurityAttributes as *const c_void,
        )
    }

    /// 開いたファイルのアクセス制御（持ち主と DACL の自己相対の記述子）を読む 読むのは開いた
    /// ハンドルからで、名前は通さない（読んだ物と写す中身が同じファイルの物になる）
    /// 持ち主も読むのは、使い回す写しの持ち主を照らすため 持ち主は許しの並びに関わらず
    /// DACL を書き換えられるので、別の人の写しを使い回すと、その人が後から広げられる
    /// （PR #646 の CodeRabbit の指摘） 作る所（[`create`]）は DACL だけを使う
    /// 制限が無い物は None 読む所がアクセス制御を持たない（FAT・exFAT は DACL の無い記述子を
    /// 返し、問い合わせ自体を受けないファイルシステムは「対応しない」で断る）か、誰でも何でも
    /// できる空の DACL の時で、どちらも写す物が無い（写しは置く所から受け継ぐ方が広くならない）
    /// SMB の共有は相手のアクセス制御をそのまま返すので写す ボリュームの属性は問い合わせない
    /// （`GetVolumeInformationByHandleW` は SMB で使えない PR #646 の CodeRabbit の指摘）
    /// 上の 2 つ以外の失敗は OSError（呼ぶ側は写しを作らずに断る）
    pub fn read_access(descriptor: isize) -> io::Result<Option<Vec<u8>>> {
        let mut dacl: *mut c_void = std::ptr::null_mut();
        let mut found: *mut c_void = std::ptr::null_mut();
        // SAFETY: descriptor は呼んだ側が開いているハンドル 返る記述子は LocalFree で放す
        let status = unsafe {
            GetSecurityInfo(
                descriptor,
                SE_FILE_OBJECT,
                OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut dacl,
                std::ptr::null_mut(),
                &mut found,
            )
        };
        if status == ERROR_INVALID_FUNCTION || status == ERROR_NOT_SUPPORTED {
            return Ok(None);
        }
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        // SAFETY: found は GetSecurityInfo が返した自己相対の記述子 長さの分だけ写して放す
        let bytes = unsafe {
            let length = GetSecurityDescriptorLength(found) as usize;
            let copied = std::slice::from_raw_parts(found as *const u8, length).to_vec();
            LocalFree(found);
            copied
        };
        if dacl.is_null() {
            return Ok(None);
        }
        Ok(Some(bytes))
    }

    /// 許しは DACL（[`read_access`]）で比べるので、ここでは持たないと見る
    pub fn has_acl(_opened: isize) -> io::Result<bool> {
        Ok(false)
    }

    /// 写しの許しは作る時に元の DACL を持たせる（[`create`]）ので、仮のフォルダは使わない
    pub fn create_private(_handle: Handle, _name: &OsStr, _shelter: &OsStr) -> io::Result<isize> {
        Err(io::Error::from(io::ErrorKind::Unsupported))
    }

    /// 仮のフォルダは作らないので、消す物も無い
    pub fn remove_shelter(
        _handle: Handle,
        _shelter: &OsStr,
        _expected: (u64, u64),
    ) -> io::Result<()> {
        Err(io::Error::from(io::ErrorKind::Unsupported))
    }

    /// フォルダ `folder` の中の空のフォルダ `name` を、身元が `expected` の時だけ消す 消せたら真
    ///
    /// 消す印は開いた物そのものに付ける 名前で照らしてから名前で消すと、その間に替えられた
    /// 別の空のフォルダを消す リンク（ジャンクション）は辿らずにリンクそのものを開くので、
    /// 身元が合わず消さない
    pub fn remove_empty_folder(
        _handle: Handle,
        folder: &Path,
        name: &OsStr,
        expected: (u64, u64),
    ) -> io::Result<bool> {
        let handle = open(
            &folder.join(name),
            DELETE | FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
        )?;
        let result = information(handle).and_then(|found| {
            let directory = found.attributes & FILE_ATTRIBUTE_DIRECTORY != 0
                && found.attributes & FILE_ATTRIBUTE_REPARSE_POINT == 0;
            let identity = (
                u64::from(found.volume),
                (u64::from(found.index_high) << 32) | u64::from(found.index_low),
            );
            if !directory || identity != expected {
                return Ok(false);
            }
            let disposition = FileDisposition { delete: 1 };
            // SAFETY: 自分で開いたハンドルへ、大きさを合わせた構造体を渡す 空でなければ断られる
            let marked = unsafe {
                SetFileInformationByHandle(
                    handle,
                    FILE_DISPOSITION_INFO_CLASS,
                    (&raw const disposition).cast(),
                    size_of::<FileDisposition>() as u32,
                ) != 0
            };
            if marked {
                Ok(true)
            } else {
                Err(io::Error::last_os_error())
            }
        });
        close(handle);
        result
    }

    /// 仮のフォルダは作らないので、権限を整える物も無い
    pub fn narrow_shelter(
        _handle: Handle,
        _shelter: &OsStr,
        _seen: (u64, u64),
        _wanted: u32,
    ) -> io::Result<()> {
        Err(io::Error::from(io::ErrorKind::Unsupported))
    }

    /// 今の利用者が新しく作る物の持ち主になりうる SID（トークンの利用者と、既定の持ち主）
    /// 管理者として動く時は既定の持ち主が Administrators になるので、両方を返す 片方だけで
    /// 比べると、自分で作った写しを他人の物と見て、断られた保存のたびに写しが増える
    pub fn current_owners() -> io::Result<Vec<Vec<u8>>> {
        let mut token: RawHandle = 0;
        // SAFETY: GetCurrentProcess は閉じなくてよい疑似ハンドル token は書ける場所
        if unsafe { OpenProcessToken(GetCurrentProcess() as RawHandle, TOKEN_QUERY, &mut token) }
            == 0
        {
            return Err(io::Error::last_os_error());
        }
        let found = token_sids(token);
        // SAFETY: token は上で開いたハンドル
        unsafe { CloseHandle(token) };
        found
    }

    fn token_sids(token: RawHandle) -> io::Result<Vec<Vec<u8>>> {
        let mut sids: Vec<Vec<u8>> = Vec::new();
        for class in [TOKEN_USER, TOKEN_OWNER] {
            let mut needed = 0u32;
            // SAFETY: 大きさだけを聞く（入れ物は渡さない）
            unsafe { GetTokenInformation(token, class, std::ptr::null_mut(), 0, &mut needed) };
            if needed == 0 {
                return Err(io::Error::last_os_error());
            }
            // TOKEN_USER と TOKEN_OWNER はどちらも SID への位置で始まる 揃えた入れ物に受ける
            let mut buffer = vec![0u64; (needed as usize).div_ceil(8)];
            // SAFETY: buffer は needed バイト以上の書ける場所
            if unsafe {
                GetTokenInformation(
                    token,
                    class,
                    buffer.as_mut_ptr() as *mut c_void,
                    needed,
                    &mut needed,
                )
            } == 0
            {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: 先頭は SID への位置で、指す先は buffer の中にある
            let sid = unsafe { *(buffer.as_ptr() as *const *const c_void) };
            // SAFETY: sid は上で取った位置 形を確かめてから長さを見る
            if sid.is_null() || unsafe { IsValidSid(sid) } == 0 {
                return Err(io::Error::new(io::ErrorKind::InvalidData, "SID の形が違う"));
            }
            // SAFETY: sid は長さの分だけ buffer の中にある
            let bytes = unsafe {
                std::slice::from_raw_parts(sid as *const u8, GetLengthSid(sid) as usize).to_vec()
            };
            if !sids.contains(&bytes) {
                sids.push(bytes);
            }
        }
        Ok(sids)
    }

    /// 時刻を、作ったハンドルへ合わせる 名前で合わせない理由は Linux と同じ 同じハンドルで
    /// 合わせると、閉じるときに書いた時刻で上書きされない 権限は合わせない Windows の権限は
    /// 読むだけの印だけで、写しに付けると後の片付けと置き換えが断られる
    pub fn set_stat(
        created: isize,
        _mode: u32,
        accessed_ns: i64,
        written_ns: i64,
    ) -> io::Result<()> {
        let (accessed, written) = (file_time(accessed_ns), file_time(written_ns));
        // SAFETY: created は呼んだ側が開いているハンドル 作った時刻は変えない（null）
        if unsafe { SetFileTime(created, std::ptr::null(), &accessed, &written) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    /// 読むだけの印を、作ったハンドルへ付ける ほかの属性と時刻は変えない
    pub fn set_read_only(created: isize) -> io::Result<()> {
        let basic = FileBasic {
            attributes: information(created)?.attributes | FILE_ATTRIBUTE_READONLY,
            ..FileBasic::default()
        };
        // SAFETY: created は呼んだ側が開いているハンドルで、大きさを合わせた構造体を渡す
        if unsafe {
            SetFileInformationByHandle(
                created,
                FILE_BASIC_INFO_CLASS,
                (&raw const basic).cast(),
                size_of::<FileBasic>() as u32,
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    /// 1601 年からの 100 ns 単位 Python の時刻（1970 年からの ns）から写す
    fn file_time(nanoseconds: i64) -> FileTime {
        let ticks = (nanoseconds.div_euclid(100) + 116_444_736_000_000_000).max(0) as u64;
        FileTime {
            low: ticks as u32,
            high: (ticks >> 32) as u32,
        }
    }

    pub fn close_created(handle: isize) {
        close(handle);
    }

    pub fn rename(
        _handle: Handle,
        folder: &Path,
        source: &OsStr,
        target: &OsStr,
        replace: bool,
    ) -> io::Result<Option<Moved>> {
        let (from, to) = (
            wide(folder.join(source).as_os_str()),
            wide(folder.join(target).as_os_str()),
        );
        // 属性を読むだけの手は、ほかのアプリの共有の決まりに当たらない 開けなければ身元を
        // 返さないだけで、改名は今までどおり行う
        let held = open(
            &folder.join(source),
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
        )
        .ok();
        let before = held.and_then(|held| file_identity(held).ok());
        // 置き換えの印を付けなければ、先があるときに断る（ERROR_ALREADY_EXISTS）
        let flags = if replace {
            MOVEFILE_REPLACE_EXISTING
        } else {
            0
        };
        // SAFETY: どちらも 0 で終わる UTF-16
        let moved = if unsafe { MoveFileExW(from.as_ptr(), to.as_ptr(), flags) } == 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        };
        let after = held.and_then(|held| mark_of(held).ok());
        if let Some(held) = held {
            close(held);
        }
        moved?;
        Ok(before
            .zip(after)
            .map(|((device, inode, _, _), after)| ((device, inode), after)))
    }

    /// 写し終えて照らした一時の物 `source` のフォルダの許しを受け継ぎ直してから、置き換えずに
    /// `target` へ置く 開いた物の身元が `expected`（照らした時に見た物）でなければ何もせずに断る
    ///
    /// 一時の物は、照らし終えるまで棚を読める人に渡さないよう、受け継がない今の利用者だけの DACL で
    /// 作る（[`create`]） そのまま置くと、保存した人と違う人が戻す共有の棚で、新しい控えを戻す人が
    /// 読めない（#654 の CodeRabbit の指摘） 受け継ぎに戻してから最後の名前へ移す 移した後に
    /// 戻すと、その間に止まった時に戻す人が読めない控えが世代として残る（#654 の CodeRabbit の
    /// 講評） 先に戻せば、止まっても残るのは一時の名前だけで、次の保存が片付ける
    ///
    /// 許しを戻すのも置くのも、照らした身元の物を開いた 1 つの手から行う（名前で開き直さない）
    /// 改名は開いた手への付け替え（FileRenameInfo）なので、開いた後に同じ名前へ別の物を置かれても
    /// その物は動かさない 許しを戻せなければ、移さずにその手で消して断る アクセス制御を持たない所
    /// （FAT など）は戻す物が無いのでそのまま移す `stop_before_placing` は試験が止まった時を作る
    /// ための物 戻した後、移す前に止まったように、消さずに断る 権限の数字（`mode`）は Windows に
    /// 無いので見ない いつも受け継ぎ直す
    ///
    /// `made` は作った時の手（[`create`] の `keep`） 渡されれば名前で開かずにその手で行い、閉じない
    /// （持っているのは呼ぶ側） Windows の権限を保存する共有では、作った物を名前で開き直せない（#689）
    #[allow(clippy::too_many_arguments)] // Python から呼ぶ形のまま受ける
    pub fn place_inherited(
        _handle: Handle,
        folder: &Path,
        source: &OsStr,
        target: &OsStr,
        expected: (u64, u128),
        _mode: Option<u32>,
        stop_before_placing: bool,
        made: Option<isize>,
    ) -> io::Result<Placed> {
        let (from, to) = (folder.join(source), folder.join(target));
        let result = if let Some(made) = made {
            place_opened(made, &from, &to, expected, stop_before_placing)
        } else {
            let opened = open(
                &from,
                READ_CONTROL | WRITE_DAC | DELETE | FILE_READ_ATTRIBUTES,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                OPEN_EXISTING,
                FILE_FLAG_OPEN_REPARSE_POINT,
            )?;
            let result = place_opened(opened, &from, &to, expected, stop_before_placing);
            close(opened);
            result
        };
        result.map(|()| Placed {
            inherited: true,
            mode: None,
            private: false,
        })
    }

    /// Windows は権限の数字を付けないので、そのまま
    pub fn inherited_mode(_handle: Handle, mode: u32) -> io::Result<u32> {
        Ok(mode)
    }

    /// Windows の受け継ぎは [`read_access`] の DACL で比べるので、ここではいつも真
    pub fn access_like_new(_handle: Handle, _opened: isize, _asked: u32) -> io::Result<bool> {
        Ok(true)
    }

    /// Windows の控えは棚の DACL を受け継ぐので、持ち主だけになったとは見ない（いつも真）
    pub fn readable_by_others(_opened: isize) -> io::Result<bool> {
        Ok(true)
    }

    fn place_opened(
        opened: RawHandle,
        source: &Path,
        target: &Path,
        expected: (u64, u128),
        stop_before_placing: bool,
    ) -> io::Result<()> {
        let found = identity_of(opened)?;
        if (found.0, found.1) != expected {
            return Err(io::Error::from_raw_os_error(ERROR_ACCESS_DENIED));
        }
        let before = match inherit_access(opened, source) {
            Ok(before) => before,
            Err(error) => {
                let _ = discard(opened);
                return Err(error);
            }
        };
        if stop_before_placing {
            return Err(io::Error::from(io::ErrorKind::Interrupted));
        }
        let Err(error) = rename_opened(opened, target) else {
            return Ok(());
        };
        // 置けなかった物（先の名前がある など）は、絞った許しへ戻してから返す 戻さないと、呼ぶ側が
        // 次の名前で置き直すか片付けるまで、棚を読める人が一時の物を開ける 戻せなければ残さずに消し、
        // 置き直しへ進ませない
        if let Some(before) = before
            && let Err(failed) = before.restore(opened)
        {
            let _ = discard(opened);
            return Err(failed);
        }
        Err(error)
    }

    /// 開いた物に消す印を付ける 開いている手がすべて閉じると消える 名前では開けない物も、作った時の
    /// 手（[`create`] の `keep`）なら消せる（#689）
    pub fn discard(opened: isize) -> io::Result<()> {
        let disposition = FileDisposition { delete: 1 };
        // SAFETY: 呼んだ側が開いているハンドルへ、大きさを合わせた構造体を渡す 消えるのは開いた物だけ
        if unsafe {
            SetFileInformationByHandle(
                opened,
                FILE_DISPOSITION_INFO_CLASS,
                (&raw const disposition).cast(),
                size_of::<FileDisposition>() as u32,
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    /// 許しを当て直す前の記述子（GetSecurityInfo が返した物）と、その中の DACL
    struct Before {
        descriptor: *mut c_void,
        dacl: *mut c_void,
    }

    impl Before {
        /// 受け継がない形だったなら、元の DACL へ戻す 受け継ぐ形だった物は隠す物が無いので何もしない
        fn restore(&self, opened: RawHandle) -> io::Result<()> {
            // SAFETY: descriptor は自己相対の記述子で、頭から 2 バイト目の 2 バイトが印
            let control = unsafe {
                std::ptr::read_unaligned((self.descriptor as *const u8).add(2) as *const u16)
            };
            if self.dacl.is_null() || control & SE_DACL_PROTECTED == 0 {
                return Ok(());
            }
            // SAFETY: dacl は self が生きている間有効な ACL
            let status = unsafe {
                SetSecurityInfo(
                    opened,
                    SE_FILE_OBJECT,
                    DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                    std::ptr::null(),
                    std::ptr::null(),
                    self.dacl,
                    std::ptr::null(),
                )
            };
            if status != 0 {
                return Err(io::Error::from_raw_os_error(status as i32));
            }
            Ok(())
        }
    }

    impl Drop for Before {
        fn drop(&mut self) {
            // SAFETY: GetSecurityInfo が LocalAlloc で返した記述子を 1 度だけ放す
            unsafe { LocalFree(self.descriptor) };
        }
    }

    /// 開いた物を `target` へ付け替える 先があれば置き換えずに断る（ERROR_ALREADY_EXISTS）
    fn rename_opened(opened: RawHandle, target: &Path) -> io::Result<()> {
        let name = wide(target.as_os_str());
        // FILE_RENAME_INFO は置き換えの印（4 バイト）・根のハンドル（8 バイトに揃う）・名前の長さ
        // （バイト）・名前の順 名前は 0 で終わる分まで入れ物に入れる（長さには数えない）
        let head = 2 * size_of::<usize>() + 4;
        let bytes = head + name.len() * 2;
        let mut buffer = vec![0u64; bytes.div_ceil(8)];
        let base = buffer.as_mut_ptr() as *mut u8;
        let length = ((name.len() - 1) * 2) as u32;
        // SAFETY: buffer は bytes 以上の書ける場所 置き換えの印と根のハンドルは 0 のまま
        unsafe {
            std::ptr::copy_nonoverlapping(
                length.to_le_bytes().as_ptr(),
                base.add(2 * size_of::<usize>()),
                4,
            );
            std::ptr::copy_nonoverlapping(
                name.as_ptr() as *const u8,
                base.add(head),
                name.len() * 2,
            );
        }
        // SAFETY: 自分で開いたハンドルへ、上で組んだ大きさの構造体を渡す
        if unsafe {
            SetFileInformationByHandle(
                opened,
                FILE_RENAME_INFO_CLASS,
                base as *const c_void,
                bytes as u32,
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    /// 開いた物の DACL を、明示の許しの無い、親から受け継ぐ形へ戻す
    ///
    /// 受け継がない印を外して空の DACL を当てると、親の受け継がせる許しだけが付く 親が何も受け
    /// 継がせないと誰も読めない物になるので、その時は元の DACL へ戻して断る
    ///
    /// 許しを持てない所（FAT・exFAT）は戻す物が無いので何もしない 読むと「誰でも可」が返り、
    /// 当てようとすると断られるので、エラーの番号では見分けられない（#663）
    ///
    /// 戻り値は当て直す前の許し 置けなかった時に戻すのに使う（許しを持てない所は None）
    fn inherit_access(opened: RawHandle, source: &Path) -> io::Result<Option<Before>> {
        if !keeps_access(opened) {
            return Ok(None);
        }
        let mut before_dacl: *mut c_void = std::ptr::null_mut();
        let mut before: *mut c_void = std::ptr::null_mut();
        // SAFETY: opened は READ_CONTROL で開いたハンドル 返る記述子は LocalFree で放す
        let status = unsafe {
            GetSecurityInfo(
                opened,
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut before_dacl,
                std::ptr::null_mut(),
                &mut before,
            )
        };
        if status == ERROR_NOT_SUPPORTED || status == ERROR_INVALID_FUNCTION {
            return Ok(None);
        }
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        let before = Before {
            descriptor: before,
            dacl: before_dacl,
        };
        // 今の利用者だけに絞った物を名前で開けるか 開けなければ、この PC の SID の効かない共有
        let known = readable(source);
        inherit_from(opened, source, before_dacl, known)?;
        Ok(Some(before))
    }

    /// 開いた物のあるドライブが、ファイルごとの許しを持てるか 尋ねられなければ持てると見る
    /// （許しを当てる今までの道へ進み、当てられなければ断る安全な側）
    fn keeps_access(opened: RawHandle) -> bool {
        let mut flags = 0u32;
        // SAFETY: 要らない値は長さ 0 と NULL で受け取らない flags は呼ぶ間生きている
        let asked = unsafe {
            GetVolumeInformationByHandleW(
                opened,
                std::ptr::null_mut(),
                0,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut flags,
                std::ptr::null_mut(),
                0,
            )
        } != 0;
        !asked || flags & FILE_PERSISTENT_ACLS != 0
    }

    /// 今の利用者が `source` を名前で開いて読めるか 開けた時だけ真 ほかの失敗も確かめられて
    /// いないので読めるとは見ない 読めると見ると、誰も戻せない控えを置きうる 断った時は既定の
    /// 置き場へ控え直すので、控えは失われない
    pub(super) fn readable(source: &Path) -> bool {
        open(
            source,
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
        )
        .map(close)
        .is_ok()
    }

    fn inherit_from(
        opened: RawHandle,
        source: &Path,
        before_dacl: *mut c_void,
        known: bool,
    ) -> io::Result<()> {
        // 空の ACL（版・大きさ 8・許しの数 0） 4 バイトに揃えた入れ物に置く
        let empty: [u32; 2] = [u32::from(ACL_REVISION) | (8 << 16), 0];
        // SAFETY: empty は形の正しい空の ACL で、呼ぶ間生きている
        let status = unsafe {
            SetSecurityInfo(
                opened,
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | UNPROTECTED_DACL_SECURITY_INFORMATION,
                std::ptr::null(),
                std::ptr::null(),
                empty.as_ptr() as *const c_void,
                std::ptr::null(),
            )
        };
        if status == ERROR_NOT_SUPPORTED || status == ERROR_INVALID_FUNCTION {
            return Ok(());
        }
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        if entries_of(opened)? > 0 {
            if known || readable(source) {
                return Ok(());
            }
            // この PC の SID が効かない共有で、棚が受け継がせる許しに置く本人の読む分も無い 置くと、
            // 本人が開いて戻せない控えが世代になり、置けたと見て既定の置き場へも控えない（#695 の
            // CodeRabbit） 絞った許しへ戻して断る
            // SID の効く所（NTFS など）では断らない 保存する人に読む許しの無い棚へも置き、戻す人が
            // 見る棚に直前の版を残す決まり（#653）のまま
            protect_again(opened, before_dacl);
            return Err(io::Error::from_raw_os_error(ERROR_ACCESS_DENIED));
        }
        // 棚が中の物へ何も受け継がせない 受け継ぐ形のままでは誰も読めない物になる 前の作り方
        // （棚へじかに作った時）と同じ、作った人のトークンの既定の許し（普通は作った人と SYSTEM
        // など）を明示で付けて置く 受け継げないからと断ると、前は置けた棚に置けず、既定の棚へ
        // 移ってしまう（#654 の CodeRabbit の講評） 既定の許しも空なら空の DACL のまま置かない
        // 付けた後に自分で読めるかも見る Windows の権限を保存する共有では、既定の許しはこの PC の
        // SID に宛てた物で、共有の側の利用者には効かない 見ずに置くと、誰も戻せない控えが世代に
        // なり、既定の置き場への控え直しも起きない（#689）
        if let Some(fallback) = token_default_dacl()? {
            // SAFETY: 先頭は ACL への位置で、指す先は fallback の中にある
            let dacl = unsafe { *(fallback.as_ptr() as *const *const c_void) };
            if !dacl.is_null() {
                // SAFETY: dacl は fallback が生きている間有効な ACL
                let status = unsafe {
                    SetSecurityInfo(
                        opened,
                        SE_FILE_OBJECT,
                        DACL_SECURITY_INFORMATION | UNPROTECTED_DACL_SECURITY_INFORMATION,
                        std::ptr::null(),
                        std::ptr::null(),
                        dacl,
                        std::ptr::null(),
                    )
                };
                if status == 0 && entries_of(opened)? > 0 && readable(source) {
                    return Ok(());
                }
            }
        }
        protect_again(opened, before_dacl);
        Err(io::Error::from_raw_os_error(ERROR_ACCESS_DENIED))
    }

    /// 当て直せなかった物を、受け継がない元の DACL へ戻す 呼ぶ側はすぐに消すので、戻せなくても
    /// 止めない（消えるまでの間に開ける人を狭めるだけ）
    fn protect_again(opened: RawHandle, before_dacl: *mut c_void) {
        // SAFETY: before_dacl は呼ぶ側が生かしている元の記述子の中の ACL
        unsafe {
            SetSecurityInfo(
                opened,
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION,
                std::ptr::null(),
                std::ptr::null(),
                before_dacl,
                std::ptr::null(),
            )
        };
    }

    /// 開いた物の DACL の許しの数 DACL が無ければ 0
    fn entries_of(opened: RawHandle) -> io::Result<u16> {
        let mut dacl: *mut c_void = std::ptr::null_mut();
        let mut found: *mut c_void = std::ptr::null_mut();
        // SAFETY: opened は READ_CONTROL で開いたハンドル 返る記述子は LocalFree で放す
        let status = unsafe {
            GetSecurityInfo(
                opened,
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut dacl,
                std::ptr::null_mut(),
                &mut found,
            )
        };
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        // ACL の許しの数は頭から 4 バイト目の 2 バイト
        let count = if dacl.is_null() {
            0
        } else {
            // SAFETY: dacl は found の中の ACL を指す
            unsafe { std::ptr::read_unaligned((dacl as *const u8).add(4) as *const u16) }
        };
        // SAFETY: GetSecurityInfo が返した記述子を 1 度だけ放す
        unsafe { LocalFree(found) };
        Ok(count)
    }

    /// フォルダ `folder` が中に作るファイルへ受け継がせる許し（OBJECT_INHERIT_ACE の付いた項目）を
    /// 持つか 使い回す控えが、新しく置く物と同じ形（受け継いだ許しだけか、作った人の既定の許しか）
    /// を決めるため 棚は押さえてあり改名できないので、名前で読んでも押さえた物 アクセス制御を
    /// 持たない所（FAT など）は偽
    pub fn lends_files(folder: &Path) -> io::Result<bool> {
        let name = wide(folder.as_os_str());
        let mut dacl: *mut c_void = std::ptr::null_mut();
        let mut found: *mut c_void = std::ptr::null_mut();
        // SAFETY: name は 0 で終わる UTF-16 返る記述子は LocalFree で放す
        let status = unsafe {
            GetNamedSecurityInfoW(
                name.as_ptr(),
                SE_FILE_OBJECT,
                DACL_SECURITY_INFORMATION,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &mut dacl,
                std::ptr::null_mut(),
                &mut found,
            )
        };
        if status == ERROR_NOT_SUPPORTED || status == ERROR_INVALID_FUNCTION {
            return Ok(false);
        }
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        let lends = if dacl.is_null() {
            false
        } else {
            // SAFETY: dacl は found の中の ACL 頭の 2 バイト目からが大きさ、4 バイト目からが数
            let bytes = unsafe {
                let size = std::ptr::read_unaligned((dacl as *const u8).add(2) as *const u16);
                std::slice::from_raw_parts(dacl as *const u8, usize::from(size))
            };
            acl_entries(bytes)
                .iter()
                .any(|entry| entry[1] & OBJECT_INHERIT_ACE != 0)
        };
        // SAFETY: GetNamedSecurityInfoW が返した記述子を 1 度だけ放す
        unsafe { LocalFree(found) };
        Ok(lends)
    }

    /// 今の利用者のトークンの既定の DACL の中身（ACL のバイト列） 受け継がせる許しの無い棚に
    /// 置く控えはこれを明示で持つ（[`inherit_from`]） 無ければ `None`
    pub fn default_access() -> io::Result<Option<Vec<u8>>> {
        let Some(buffer) = token_default_dacl()? else {
            return Ok(None);
        };
        // SAFETY: 先頭は ACL への位置で、指す先は buffer の中にある
        let dacl = unsafe { *(buffer.as_ptr() as *const *const u8) };
        if dacl.is_null() {
            return Ok(None);
        }
        // SAFETY: dacl は buffer が生きている間有効な ACL 頭の 2 バイト目からが大きさ
        let bytes = unsafe {
            let size = std::ptr::read_unaligned(dacl.add(2) as *const u16);
            std::slice::from_raw_parts(dacl, usize::from(size)).to_vec()
        };
        Ok(Some(bytes))
    }

    /// ACL のバイト列 `acl` の項目（どれも頭から 種類・印・大きさ の並び） 形の崩れた所で止める
    fn acl_entries(acl: &[u8]) -> Vec<&[u8]> {
        let count = acl
            .get(4..6)
            .map_or(0, |raw| u16::from_le_bytes([raw[0], raw[1]]));
        let mut entries = Vec::new();
        let mut position = 8usize;
        for _ in 0..count {
            let Some(head) = acl.get(position..position + 4) else {
                break;
            };
            let length = usize::from(u16::from_le_bytes([head[2], head[3]]));
            let Some(entry) = acl.get(position..position + length).filter(|_| length >= 4) else {
                break;
            };
            entries.push(entry);
            position += length;
        }
        entries
    }

    /// 今の利用者のトークンの既定の DACL（新しく作る物に、受け継ぐ許しが無い時に付く物）
    /// 入れ物の頭は ACL への位置（TOKEN_DEFAULT_DACL） 無ければ `None`
    fn token_default_dacl() -> io::Result<Option<Vec<u64>>> {
        let mut token: RawHandle = 0;
        // SAFETY: GetCurrentProcess は閉じなくてよい疑似ハンドル token は書ける場所
        if unsafe { OpenProcessToken(GetCurrentProcess() as RawHandle, TOKEN_QUERY, &mut token) }
            == 0
        {
            return Err(io::Error::last_os_error());
        }
        let mut needed = 0u32;
        // SAFETY: 大きさだけを聞く（入れ物は渡さない）
        unsafe {
            GetTokenInformation(
                token,
                TOKEN_DEFAULT_DACL,
                std::ptr::null_mut(),
                0,
                &mut needed,
            )
        };
        let result = if needed == 0 {
            Ok(None)
        } else {
            let mut buffer = vec![0u64; (needed as usize).div_ceil(8)];
            // SAFETY: buffer は needed バイト以上の書ける場所
            let read = unsafe {
                GetTokenInformation(
                    token,
                    TOKEN_DEFAULT_DACL,
                    buffer.as_mut_ptr() as *mut c_void,
                    needed,
                    &mut needed,
                )
            };
            if read == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(Some(buffer))
            }
        };
        // SAFETY: token は上で開いたハンドル
        unsafe { CloseHandle(token) };
        result
    }

    fn delete(path: &Path) -> io::Result<()> {
        let name = wide(path.as_os_str());
        // SAFETY: name は 0 で終わる UTF-16
        if unsafe { DeleteFileW(name.as_ptr()) } == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    pub fn unlink(_handle: Handle, folder: &Path, name: &OsStr) -> io::Result<()> {
        delete(&folder.join(name))
    }

    /// 試験の印 フォルダの中の `name` の今の印（[`mark_of`]）
    #[cfg(test)]
    pub fn mark_at(
        _handle: Handle,
        folder: &Path,
        name: &OsStr,
    ) -> io::Result<(u64, u128, u64, i128)> {
        let handle = open(
            &folder.join(name),
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
        )?;
        let found = mark_of(handle);
        close(handle);
        found
    }

    /// フォルダの中の普通のファイル `name` を、印が `expected` の時だけ消す
    ///
    /// 消す物を開き、開いた手の印を照らしてから、同じ手に消す印を付ける 名前で照らしてから
    /// 名前で消すと、その間に同じ名前へ替えられた別の物を消す（#662） 開いた手は名前が替わっても
    /// 開いた物を指すので、照らした後に替えられても消すのは照らした物だけ（替えた方は残る）
    /// 共有は読み書きと消すのを許す 許さないと、ほかのアプリが開いているだけで消せなくなり、
    /// 名前で消していた前より消せない物が増える リンクは辿らずにリンクその物を開くので、印が
    /// 合わず消さない `between` は試験の口（`"checked"` は照らした後）
    pub fn remove_verified(
        _handle: Handle,
        folder: &Path,
        name: &OsStr,
        expected: (u64, u128, u64, i128),
        between: &mut dyn FnMut(&str),
    ) -> io::Result<super::Removal> {
        // フォルダへ替わっていても開けるよう BACKUP_SEMANTICS を付ける 付けないと断られ、別の物に
        // 替わっただけなのに消せなかった失敗として知らせる
        let handle = open(
            &folder.join(name),
            DELETE | FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS,
        )?;
        let result = if mark_of(handle).is_ok_and(|found| found == expected) {
            between("checked");
            let disposition = FileDisposition { delete: 1 };
            // SAFETY: 自分で開いたハンドルへ、大きさを合わせた構造体を渡す
            let marked = unsafe {
                SetFileInformationByHandle(
                    handle,
                    FILE_DISPOSITION_INFO_CLASS,
                    (&raw const disposition).cast(),
                    size_of::<FileDisposition>() as u32,
                ) != 0
            };
            if marked {
                Ok(super::Removal::Removed)
            } else {
                Err(io::Error::last_os_error())
            }
        } else {
            Ok(super::Removal::Kept)
        };
        close(handle);
        result
    }

    /// 押さえたフォルダは改名できないので、名前で並べても押さえた物の中身
    pub fn list(_handle: Handle, folder: &Path) -> io::Result<Vec<OsString>> {
        std::fs::read_dir(folder)?
            .map(|entry| entry.map(|entry| entry.file_name()))
            .collect()
    }

    /// Windows は名前で並べる 押さえていない手は親の改名を止めないが、並べるのも中を見るのも
    /// 同じ名前の道で行うので、見た物と知らせる場所は食い違わない
    pub fn look_inside(
        _handle: Handle,
        folder: &Path,
        name: &OsStr,
    ) -> io::Result<(bool, Option<OsString>)> {
        let place = folder.join(name);
        let filled = std::fs::read_dir(&place)?.next().is_some();
        Ok((filled, Some(place.into_os_string())))
    }

    /// 読むために開く リンクは辿らない（リンクそのものを開く）
    pub fn open_read(_handle: Handle, folder: &Path, name: &OsStr) -> io::Result<isize> {
        open(
            &folder.join(name),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
        )
    }

    /// 共有を一切許さず、閉じたら消す印で開く 誰かが開いていれば開けないので消さない
    /// リンクなら辿らずにリンクそのものを相手にする
    pub fn delete_if_unheld(
        _handle: Handle,
        folder: &Path,
        name: &OsStr,
        expected: (u64, u128, u64, i64),
    ) -> bool {
        let path = folder.join(name);
        // 共有は許さない ほかに開いている人がいれば開けずに断られる 消すのは開いた物の身元を
        // 照らしてから（開いたときに消える作りでは、並べた後に付け替えられた別の物も消す
        // PR #638 の CodeRabbit の指摘）
        let Ok(handle) = open(
            &path,
            DELETE | FILE_READ_ATTRIBUTES,
            0,
            OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT,
        ) else {
            return false;
        };
        let matched = identity_of(handle).is_ok_and(|found| found == expected);
        let marked = matched && {
            let disposition = FileDisposition { delete: 1 };
            // SAFETY: 自分で開いたハンドルへ、大きさを合わせた構造体を渡す
            unsafe {
                SetFileInformationByHandle(
                    handle,
                    FILE_DISPOSITION_INFO_CLASS,
                    (&raw const disposition).cast(),
                    size_of::<FileDisposition>() as u32,
                ) != 0
            }
        };
        close(handle);
        if !marked {
            return false;
        }
        let text = wide(path.as_os_str());
        // SAFETY: text は 0 で終わる UTF-16
        unsafe { GetFileAttributesW(text.as_ptr()) == INVALID_FILE_ATTRIBUTES }
    }

    /// 開いた普通のファイルの身元 Python の `os.stat` と同じ値（装置は 64 ビットのボリュームの
    /// 番号・番号は 128 ビットのファイルの番号 無ければ 64 ビットの番号・更新時刻は 1970 年からの
    /// ナノ秒） 違う作り方で比べると、同じ物でも違うと見て消せない
    fn identity_of(handle: RawHandle) -> io::Result<(u64, u128, u64, i64)> {
        let (device, inode, size, held) = file_identity(handle)?;
        // 身元の更新時刻は前からの i64 のまま（ほかの照らし方と同じ値に保つ 前の換算と同じく
        // 収まらない値は折り返す）
        Ok((device, inode, size, nanoseconds(&held.written) as i64))
    }

    /// 開いた普通のファイルの印 Python の `NameStatus.mark` と同じ値（装置・番号・大きさ・
    /// 作った時刻のナノ秒 `os.stat` の `st_birthtime_ns`） 更新時刻は写しで合わせられるので
    /// 入れない（[`identity_of`] と分ける）
    fn mark_of(handle: RawHandle) -> io::Result<(u64, u128, u64, i128)> {
        let (device, inode, size, held) = file_identity(handle)?;
        Ok((device, inode, size, nanoseconds(&held.created)))
    }

    /// 1601 年からの 100 ナノ秒を 1970 年からのナノ秒へ（Python と同じ換算）
    /// i128 で計算する i64 だと 2262 年より先の時刻で掛け算が溢れ、Python の `os.stat` と違う
    /// 値になって照らしても合わない（作った時刻はアプリの外から好きに付けられる）
    fn nanoseconds(time: &FileTime) -> i128 {
        let ticks = (i128::from(time.high) << 32) | i128::from(time.low);
        (ticks - 116_444_736_000_000_000) * 100
    }

    /// 開いた普通のファイルの装置・番号・大きさ（[`identity_of`] と [`mark_of`] が分け合う）
    fn file_identity(handle: RawHandle) -> io::Result<(u64, u128, u64, FileInformation)> {
        let held = information(handle)?;
        if held.attributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Err(io::Error::from(io::ErrorKind::InvalidInput));
        }
        let mut id = FileIdInformation::default();
        // SAFETY: 大きさを合わせた構造体へ書かせる
        let ok = unsafe {
            GetFileInformationByHandleEx(
                handle,
                FILE_ID_INFO_CLASS,
                (&raw mut id).cast(),
                size_of::<FileIdInformation>() as u32,
            )
        } != 0;
        let index = (u64::from(held.index_high) << 32) | u64::from(held.index_low);
        let (device, inode) = if ok {
            let file = u128::from_le_bytes(id.file);
            (id.volume, if file == 0 { u128::from(index) } else { file })
        } else {
            (u64::from(held.volume), u128::from(index))
        };
        let size = (u64::from(held.size_high) << 32) | u64::from(held.size_low);
        Ok((device, inode, size, held))
    }

    /// 開いたままの錠は消せない 共有は Python の open と同じ読み書きだけ（消すのは許さない）
    ///
    /// 「使用中」で断られ、名前がまだ見えるなら、前の持ち主が消した錠をほかのプロセス
    /// （ウイルス対策・検索の索引など）がまだ開いている（消す途中） 持たれている錠と同じに扱い、
    /// 待つ側に試し直させる 上げると、2 つの窓が続けて同じ物を書いた（#291 #304）だけで、後の方の
    /// 保存や覚え直しが落ちる 名前が無いのは本当に書けない所なので上げる 2 度目は、見に行く間に
    /// 消す途中が終わって名前が空いたとき
    pub fn lock_create(path: &Path) -> io::Result<Option<Handle>> {
        let mut attempt = 0;
        loop {
            let error = match open(
                path,
                GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                CREATE_NEW,
                FILE_ATTRIBUTE_NORMAL,
            ) {
                Ok(handle) => return Ok(Some(handle as Handle)),
                Err(error) => error,
            };
            match error.raw_os_error() {
                Some(ERROR_FILE_EXISTS | ERROR_ALREADY_EXISTS) => return Ok(None),
                Some(ERROR_ACCESS_DENIED) if name_is_seen(path) => return Ok(None),
                Some(ERROR_ACCESS_DENIED) if attempt == 0 => attempt += 1,
                _ => return Err(error),
            }
        }
    }

    /// 名前があるか 消す途中の名前は見ようとしても「使用中」で断られるので、あると見る
    fn name_is_seen(path: &Path) -> bool {
        let text = wide(path.as_os_str());
        // SAFETY: text は 0 で終わる UTF-16
        if unsafe { GetFileAttributesW(text.as_ptr()) } != INVALID_FILE_ATTRIBUTES {
            return true;
        }
        !matches!(
            io::Error::last_os_error().raw_os_error(),
            Some(ERROR_FILE_NOT_FOUND | ERROR_PATH_NOT_FOUND)
        )
    }

    /// 消せたら持ち主はもういない（開いているファイルは消せない）
    pub fn lock_held(path: &Path) -> io::Result<bool> {
        match delete(path) {
            Ok(()) => Ok(false),
            Err(error) => match error.raw_os_error() {
                Some(ERROR_FILE_NOT_FOUND | ERROR_PATH_NOT_FOUND) => Ok(false),
                Some(ERROR_ACCESS_DENIED | ERROR_SHARING_VIOLATION | ERROR_LOCK_VIOLATION) => {
                    Ok(true)
                }
                _ => Err(error),
            },
        }
    }

    /// 閉じてから消す 開いたままでは自分でも消せない
    ///
    /// 閉じた後に消せないのは、待っていた相手がもう同じ名前で取り直して開いているとき
    /// その錠は相手の物なので残す 無いのは、相手が持ち主のいない錠として先に片付けたとき
    pub fn lock_release(path: &Path, handle: Handle) -> io::Result<()> {
        close(raw(handle));
        match delete(path) {
            Ok(()) => Ok(()),
            Err(error) => match error.raw_os_error() {
                Some(
                    ERROR_FILE_NOT_FOUND
                    | ERROR_PATH_NOT_FOUND
                    | ERROR_ACCESS_DENIED
                    | ERROR_SHARING_VIOLATION
                    | ERROR_LOCK_VIOLATION,
                ) => Ok(()),
                _ => Err(error),
            },
        }
    }

    pub fn lock_close(handle: Handle) {
        close(raw(handle));
    }

    pub fn hold_problem() -> Option<&'static str> {
        None
    }
}

/// フォルダを開く `hold` が真なら、書き終えるまで別の所へ書かせない形で持つ（上の説明）
#[pyfunction]
fn safe_io_open_folder(py: Python<'_>, path: PathBuf, hold: bool) -> PyResult<Handle> {
    py.detach(|| os::open_folder(&path, hold))
        .map_err(|error| os_error(error, &path))
}

/// [`safe_io_open_folder`] の手を閉じる
#[pyfunction]
fn safe_io_close_folder(handle: Handle) -> PyResult<()> {
    os::close_folder(handle).map_err(|error| PyOSError::new_err(error.to_string()))
}

/// 持っているフォルダと、`path` に今あるフォルダが同じ物か 無ければ FileNotFoundError
#[pyfunction]
fn safe_io_folder_is(py: Python<'_>, handle: Handle, path: PathBuf) -> PyResult<bool> {
    py.detach(|| os::folder_is(handle, &path))
        .map_err(|error| os_error(error, &path))
}

/// 持っているフォルダの身元（装置・番号） 人が許したときのフォルダと、書くときに押さえた
/// フォルダが同じかを比べるのに使う
#[pyfunction]
fn safe_io_folder_identity(handle: Handle) -> PyResult<(u64, u64)> {
    os::folder_identity(handle).map_err(|error| PyOSError::new_err(error.to_string()))
}

/// 持っているフォルダの中の名前の付け替えを書き切る（Linux と macOS は fsync Windows は何もしない）
#[pyfunction]
fn safe_io_sync_folder(py: Python<'_>, handle: Handle) -> PyResult<()> {
    py.detach(|| os::sync_folder(handle))
        .map_err(|error| PyOSError::new_err(error.to_string()))
}

/// 持っているフォルダの本当の場所（Windows） 照らす要の無い OS では None
#[pyfunction]
fn safe_io_folder_real_path(handle: Handle) -> PyResult<Option<OsString>> {
    os::real_path(handle).map_err(|error| PyOSError::new_err(error.to_string()))
}

/// フォルダの中に `name` を新しく作り、書くための記述子（Python の os.fdopen へ渡す番号）を返す
/// 同じ名前が既にあれば FileExistsError（リンクでも辿らない） `mode` は作るときの権限
/// （Linux と macOS だけ umask が引かれる） `access` は Windows で作る時から持たせる元の作品の
/// アクセス制御（[`safe_io_read_access`] で読んだ物） `keep` は、置き終えるまで名前で開き直さずに
/// 済むよう、読み戻す・許しを当て直す・付け替える権利も取る（Windows だけ [`os::create`]）
#[pyfunction]
#[pyo3(signature = (handle, folder, name, mode = 0o666, access = None, keep = false))]
fn safe_io_create(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
    mode: u32,
    access: Option<Vec<u8>>,
    keep: bool,
) -> PyResult<i64> {
    checked(&name)?;
    let created = py
        .detach(|| os::create(handle, &folder, &name, mode, access.as_deref(), keep))
        .map_err(|error| os_error(error, &folder.join(&name)))?;
    descriptor_for(py, created).inspect_err(|_| {
        // 作った後に番号へ替えられなかった 自分で作った空の名前を残すと、呼ぶ側は作れなかったと
        // 読んで片付けない（作れなかったのが名前の衝突なら、ここへは来ないので先の物は消さない）
        let _ = os::unlink(handle, &folder, &name);
    })
}

/// フォルダの中の名前を、開いたフォルダから並べる 並べられなければ OSError
#[pyfunction]
fn safe_io_list(py: Python<'_>, handle: Handle, folder: PathBuf) -> PyResult<Vec<OsString>> {
    py.detach(|| os::list(handle, &folder))
        .map_err(|error| os_error(error, &folder))
}

/// フォルダの中のフォルダ `name` を、持っている手から開いて見る（[`os::look_inside`]）
/// 返すのは（中に物があるか, 今の場所 分からなければ None）
#[pyfunction]
fn safe_io_look_inside(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
) -> PyResult<(bool, Option<OsString>)> {
    checked(&name)?;
    py.detach(|| os::look_inside(handle, &folder, &name))
        .map_err(|error| os_error(error, &folder.join(&name)))
}

/// フォルダの中の名前を読むために開き、記述子を返す リンクは辿らない
#[pyfunction]
fn safe_io_open_read(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
) -> PyResult<i64> {
    checked(&name)?;
    let opened = py
        .detach(|| os::open_read(handle, &folder, &name))
        .map_err(|error| os_error(error, &folder.join(&name)))?;
    descriptor_for(py, opened)
}

#[cfg(unix)]
fn descriptor_for(_py: Python<'_>, created: libc::c_int) -> PyResult<i64> {
    Ok(i64::from(created))
}

/// Windows のハンドルを C の実行時ライブラリの番号にする Python と同じ実行時ライブラリの表へ
/// 載せるため、Python の msvcrt を通す（拡張が別の表へ載せると、Python から読み書きできない）
#[cfg(windows)]
fn descriptor_for(py: Python<'_>, created: isize) -> PyResult<i64> {
    let opened = py
        .import("msvcrt")
        .and_then(|module| module.call_method1("open_osfhandle", (created, 0)))
        .and_then(|number| number.extract::<i64>());
    if opened.is_err() {
        os::close_created(created);
    }
    opened
}

/// [`safe_io_create`] で作った記述子へ、権限と時刻（ns）を合わせる 名前は通さない
/// Windows は時刻だけ（権限は読むだけの印しか無く、写しに付けると後で消せない）
#[pyfunction]
fn safe_io_set_stat(
    py: Python<'_>,
    descriptor: i64,
    mode: u32,
    accessed_ns: i64,
    written_ns: i64,
) -> PyResult<()> {
    let created = handle_of(py, descriptor)?;
    py.detach(|| os::set_stat(created, mode, accessed_ns, written_ns))
        .map_err(|error| os_error(error, Path::new(&format!("<記述子 {descriptor}>"))))
}

/// [`safe_io_create`] で作った記述子へ、読むだけの印を付ける（Windows だけ ほかの OS は何もしない）
#[pyfunction]
fn safe_io_set_read_only(py: Python<'_>, descriptor: i64) -> PyResult<()> {
    let created = handle_of(py, descriptor)?;
    py.detach(|| os::set_read_only(created))
        .map_err(|error| os_error(error, Path::new(&format!("<記述子 {descriptor}>"))))
}

/// [`safe_io_create`] の `keep` で作った記述子の物を消す（Windows だけ） 手をすべて閉じると消える
#[pyfunction]
fn safe_io_discard(py: Python<'_>, descriptor: i64) -> PyResult<()> {
    let created = handle_of(py, descriptor)?;
    py.detach(|| os::discard(created))
        .map_err(|error| os_error(error, Path::new(&format!("<記述子 {descriptor}>"))))
}

/// 開いたファイル（記述子）のアクセス制御を読む Windows だけ ほかの OS は None
/// 前の版で開ける写しを、元の作品の読める人で作るため（[`safe_io_create`] の `access`）
#[pyfunction]
fn safe_io_read_access(py: Python<'_>, descriptor: i64) -> PyResult<Option<Vec<u8>>> {
    let opened = handle_of(py, descriptor)?;
    py.detach(|| os::read_access(opened))
        .map_err(|error| os_error(error, Path::new(&format!("<記述子 {descriptor}>"))))
}

/// 今の利用者が新しく作る物の持ち主になりうる SID の並び Windows だけ ほかの OS は空
/// 使い回す写しの持ち主を照らすため（[`safe_io_read_access`] が持ち主も返す）
#[pyfunction]
fn safe_io_current_owners(py: Python<'_>) -> PyResult<Vec<Vec<u8>>> {
    py.detach(os::current_owners)
        .map_err(|error| os_error(error, Path::new("<今の利用者>")))
}

/// フォルダが中に作るファイルへ受け継がせる許しを持つか Windows だけ ほかの OS は偽
/// 使い回す控えの許しが、新しく置く物と同じ形かを決めるため
#[pyfunction]
fn safe_io_lends_files(py: Python<'_>, folder: PathBuf) -> PyResult<bool> {
    py.detach(|| os::lends_files(&folder))
        .map_err(|error| os_error(error, &folder))
}

/// 今の利用者のトークンの既定の DACL（ACL のバイト列） Windows だけ ほかの OS は None
/// 受け継がせる許しの無い棚では、控えはこれを明示で持つ 使い回す控えと比べるため
#[pyfunction]
fn safe_io_default_access(py: Python<'_>) -> PyResult<Option<Vec<u8>>> {
    py.detach(os::default_access)
        .map_err(|error| os_error(error, Path::new("<今の利用者>")))
}

/// 開いたファイル（記述子）が、権限の数字の外の許し（macOS の拡張の ACL・Linux の POSIX ACL）を
/// 持つか Windows は偽（許しは [`safe_io_read_access`] の DACL で比べる）
/// 使い回す写しが、権限の数字では見えない許しで別の人に書かせていないかを見るため
#[pyfunction]
fn safe_io_has_acl(py: Python<'_>, descriptor: i64) -> PyResult<bool> {
    let opened = handle_of(py, descriptor)?;
    py.detach(|| os::has_acl(opened))
        .map_err(|error| os_error(error, Path::new(&format!("<記述子 {descriptor}>"))))
}

/// 置き場から受け継ぐ ACL を持たない、持ち主だけの仮のファイル `name` を作り、記述子を返す
/// （Linux と macOS 置き場の中の自分だけのフォルダ `shelter` で作ってから移す Windows は断る）
/// 控えの写しを、置き場の許しで元の作品を読めない人に開かせないため
#[pyfunction]
fn safe_io_create_private(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
    shelter: OsString,
) -> PyResult<i64> {
    checked(&name)?;
    checked(&shelter)?;
    let created = py
        .detach(|| os::create_private(handle, &name, &shelter))
        .map_err(|error| os_error(error, &folder.join(&name)))?;
    descriptor_for(py, created).inspect_err(|_| {
        let _ = os::unlink(handle, &folder, &name);
    })
}

/// 落ちた書き手が残した仮のフォルダ `shelter` を中ごと消す（Linux と macOS） 身元
/// （装置と番号）が `expected` でなければ消さずに断る
#[pyfunction]
fn safe_io_remove_shelter(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    shelter: OsString,
    expected: (u64, u64),
) -> PyResult<()> {
    checked(&shelter)?;
    py.detach(|| os::remove_shelter(handle, &shelter, expected))
        .map_err(|error| os_error(error, &folder.join(&shelter)))
}

/// フォルダの中の空のフォルダ `name` を、身元（[`safe_io_folder_identity`] と同じ値）が
/// `expected` の時だけ消す 消せたら真 違う物なら消さずに偽
#[pyfunction]
fn safe_io_remove_empty_folder(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
    expected: (u64, u64),
) -> PyResult<bool> {
    checked(&name)?;
    py.detach(|| os::remove_empty_folder(handle, &folder, &name, expected))
        .map_err(|error| os_error(error, &folder.join(&name)))
}

/// 前に見た身元（`device` と `inode`）の仮のフォルダ `shelter` の権限を `mode` にする（Linux と
/// macOS） 見た後に名前をリンクや別のフォルダへ替えられたら、替えた先を変えずに断る 試験で
/// 見てから当てるまでの間の差し替えを決まった順で作るために出す
#[pyfunction]
fn safe_io_narrow_shelter(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    shelter: OsString,
    device: u64,
    inode: u64,
    mode: u32,
) -> PyResult<()> {
    checked(&shelter)?;
    py.detach(|| os::narrow_shelter(handle, &shelter, (device, inode), mode))
        .map_err(|error| os_error(error, &folder.join(&shelter)))
}

#[cfg(unix)]
fn handle_of(_py: Python<'_>, descriptor: i64) -> PyResult<i64> {
    Ok(descriptor)
}

/// C の実行時ライブラリの番号から Windows のハンドルを引く 番号を作った msvcrt を通す
#[cfg(windows)]
fn handle_of(py: Python<'_>, descriptor: i64) -> PyResult<isize> {
    py.import("msvcrt")?
        .call_method1("get_osfhandle", (descriptor,))?
        .extract::<isize>()
}

/// 改名した物の身元 `((前の装置, 前の番号), (後の装置, 後の番号, 大きさ, 作った時刻 ns))`
///
/// FAT と exFAT のファイルの番号は、フォルダの中で名前が置かれた場所から作るので、改名で変わる
/// 番号が違うだけで別の物と見ると、USB メモリの上の作品を 1 度も上書きできない（#663） 改名の前から
/// 開いている 1 つの手で前と後を読めば、番号が変わっても同じ物が動いたと言える
type Moved = ((u64, u128), (u64, u128, u64, i128));

/// フォルダの中で名前を付け替える `replace` が偽なら、先に同じ名前があるとき FileExistsError
///
/// Windows は改名した物の身元（[`Moved`]）を返す 開けなかった・普通のファイルでない時と、Linux と
/// macOS（改名で番号が変わらない）は None
#[pyfunction]
fn safe_io_rename(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    source: OsString,
    target: OsString,
    replace: bool,
) -> PyResult<Option<Moved>> {
    checked(&source)?;
    checked(&target)?;
    py.detach(|| os::rename(handle, &folder, &source, &target, replace))
        .map_err(|error| os_error(error, &folder.join(&source)))
}

/// 写し終えて照らした一時の物 `source` に棚が受け継がせる許しを当て直してから、置き換えずに
/// `target` へ置く （当て直したか, 当てた権限の数字, 持ち主だけで置いたか）を返す（[`Placed`]）
/// 開いた物の身元（装置と番号）が `expected` でなければ断る 先があれば FileExistsError `mode` は
/// 付ける権限の数字（Linux と macOS 省けば今の数字 棚の決まりを通してから当てる）
/// `stop_before_placing` は試験が止まった時を作るための物 `made` は作った時の記述子（Windows だけ
/// [`safe_io_create`] の `keep` 渡せば名前で開き直さない 閉じるのは呼ぶ側）
#[pyfunction]
#[pyo3(signature = (handle, folder, source, target, expected, mode=None, stop_before_placing=false, made=None))]
#[allow(clippy::too_many_arguments)] // Python から呼ぶ形のまま受ける
fn safe_io_place_inherited(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    source: OsString,
    target: OsString,
    expected: (u64, u128),
    mode: Option<u32>,
    stop_before_placing: bool,
    made: Option<i64>,
) -> PyResult<(bool, Option<u32>, bool)> {
    checked(&source)?;
    checked(&target)?;
    let made = made.map(|number| handle_of(py, number)).transpose()?;
    py.detach(|| {
        os::place_inherited(
            handle,
            &folder,
            &source,
            &target,
            expected,
            mode,
            stop_before_placing,
            made,
        )
    })
    .map(|placed| (placed.inherited, placed.mode, placed.private))
    .map_err(|error| os_error(error, &folder.join(&source)))
}

/// 権限の数字 `mode` の物を棚に今新しく置くと付く数字（Linux の棚の既定の ACL との重なり
/// 読めない棚では持ち主だけ ほかはそのまま） 置く所と使い回す控えの照らしで同じ決まりを使うため
#[pyfunction]
fn safe_io_inherited_mode(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    mode: u32,
) -> PyResult<u32> {
    py.detach(|| os::inherited_mode(handle, mode))
        .map_err(|error| os_error(error, &folder))
}

/// 開いたファイル（記述子）の許しが、棚に今新しく置くなら付く物と同じか（Linux と macOS
/// Windows はいつも真） 使い回す控えが、棚の受け継がせる許しを持たないまま残らないようにするため
#[pyfunction]
fn safe_io_access_like_new(
    py: Python<'_>,
    handle: Handle,
    descriptor: i64,
    asked: u32,
) -> PyResult<bool> {
    let opened = handle_of(py, descriptor)?;
    py.detach(|| os::access_like_new(handle, opened, asked))
        .map_err(|error| os_error(error, Path::new(&format!("<記述子 {descriptor}>"))))
}

/// 開いたファイル（記述子）を持ち主のほかに読める人がいるか（Linux は ACL の効く読む権利も
/// 見る Windows はいつも真） 使い回す控えが持ち主だけの物かを、置いた時と同じ決まりで見るため
#[pyfunction]
fn safe_io_readable_by_others(py: Python<'_>, descriptor: i64) -> PyResult<bool> {
    let opened = handle_of(py, descriptor)?;
    py.detach(|| os::readable_by_others(opened))
        .map_err(|error| os_error(error, Path::new(&format!("<記述子 {descriptor}>"))))
}

/// フォルダの中の名前を消す
#[pyfunction]
fn safe_io_unlink(py: Python<'_>, handle: Handle, folder: PathBuf, name: OsString) -> PyResult<()> {
    checked(&name)?;
    py.detach(|| os::unlink(handle, &folder, &name))
        .map_err(|error| os_error(error, &folder.join(&name)))
}

/// フォルダの中の普通のファイル `name` を、印（装置・番号・大きさ・触った時刻 `NameStatus.mark`
/// と同じ値）が `expected` の時だけ消す（[`os::remove_verified`]）
///
/// 返すのは（消したか, 仮のフォルダに残した場所） 照らした後に替わった物を元の名前へ戻せない
/// 時（Linux と macOS）だけ、残した場所を返す 場所は取れれば今の絶対の道、取れなければ
/// フォルダの中の道筋 `between` は試験の口 段の名前（`"rechecking"` `"checked"`
/// `"sheltered"`）を渡して呼ぶ 投げた例外は、消し終えてから上げる（途中で止めると、移した物を
/// 仮のフォルダに置いたままにする） 戻せずに残した時は、残した場所を例外の注記に足して上げる
/// （上げるだけだと場所が呼ぶ側へ届かない）
#[pyfunction]
#[pyo3(signature = (handle, folder, name, expected, between=None))]
fn safe_io_remove_verified(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
    expected: (u64, u128, u64, i128),
    between: Option<Py<PyAny>>,
) -> PyResult<(bool, Option<OsString>)> {
    checked(&name)?;
    let mut raised: Option<PyErr> = None;
    let outcome = py.detach(|| {
        let mut hook = |stage: &str| {
            if let Some(hook) = &between {
                Python::attach(|py| {
                    if let Err(error) = hook.call1(py, (stage,)) {
                        raised.get_or_insert(error);
                    }
                });
            }
        };
        os::remove_verified(handle, &folder, &name, expected, &mut hook)
    });
    if let Some(error) = raised {
        if let Ok(Removal::Stranded(at)) = &outcome {
            let place = folder.join(at);
            let note = format!("元の名前へ戻せなかった物を {} に残した", place.display());
            // 注記を足せなくても元の例外は上げる
            let _ = error.value(py).call_method1("add_note", (note,));
        }
        return Err(error);
    }
    match outcome.map_err(|error| os_error(error, &folder.join(&name)))? {
        Removal::Removed => Ok((true, None)),
        Removal::Kept => Ok((false, None)),
        Removal::Stranded(at) => Ok((false, Some(at))),
    }
}

/// フォルダの中の名前の身元
/// `(装置, 番号, 大きさ, 更新時刻 ns, 普通のファイルか, リンクか, 触った時刻 ns)` リンクは辿らない
///
/// 触った時刻は、写した更新時刻に左右されない新しさ Linux と macOS は属性を変えた時刻
/// （時刻を合わせると今になる）、Windows は作った時刻 片付けが、時刻を写した書きかけを
/// 古い物と取り違えて消さないために使う
///
/// 値は Python の os.stat そのもの（`expect_now` が覚えた値と同じ物差しで照らすため）
/// Linux と macOS は開いたフォルダを基準に（dir_fd）、Windows は押さえたフォルダの名前で調べる
#[pyfunction]
fn safe_io_stat<'py>(
    py: Python<'py>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
) -> PyResult<Bound<'py, PyTuple>> {
    checked(&name)?;
    let module = py.import("os")?;
    let options = PyDict::new(py);
    options.set_item("follow_symlinks", false)?;
    #[cfg(unix)]
    let found = {
        let _ = &folder;
        options.set_item("dir_fd", handle)?;
        module.getattr("stat")?.call((name,), Some(&options))?
    };
    #[cfg(windows)]
    let found = {
        let _ = handle;
        module
            .getattr("stat")?
            .call((folder.join(name),), Some(&options))?
    };
    let kinds = py.import("stat")?;
    let mode = found.getattr("st_mode")?;
    #[cfg(unix)]
    let touched = found.getattr("st_ctime_ns")?;
    #[cfg(windows)]
    let touched = found.getattr("st_birthtime_ns")?;
    PyTuple::new(
        py,
        [
            found.getattr("st_dev")?,
            found.getattr("st_ino")?,
            found.getattr("st_size")?,
            found.getattr("st_mtime_ns")?,
            kinds.getattr("S_ISREG")?.call1((&mode,))?,
            kinds.getattr("S_ISLNK")?.call1((&mode,))?,
            touched,
        ],
    )
}

/// 誰も開いていないときだけ消す 消せたら真 確かめられない OS や失敗では消さずに偽
///
/// `expected` は呼ぶ側が並べたときに見た身元（装置・番号・大きさ・更新時刻 `os.stat` と同じ値）
/// 開いた物が違えば消さない
#[pyfunction]
fn safe_io_delete_if_unheld(
    py: Python<'_>,
    handle: Handle,
    folder: PathBuf,
    name: OsString,
    expected: (u64, u128, u64, i64),
) -> PyResult<bool> {
    checked(&name)?;
    Ok(py.detach(|| os::delete_if_unheld(handle, &folder, &name, expected)))
}

/// 錠を新しく作って持つ 持った手を返す 既にあれば None
#[pyfunction]
fn safe_io_lock_create(py: Python<'_>, path: PathBuf) -> PyResult<Option<Handle>> {
    py.detach(|| os::lock_create(&path))
        .map_err(|error| os_error(error, &path))
}

/// 錠を誰かが持っているか 持ち主が終わっていれば片付けて偽
#[pyfunction]
fn safe_io_lock_held(py: Python<'_>, path: PathBuf) -> PyResult<bool> {
    py.detach(|| os::lock_held(&path))
        .map_err(|error| os_error(error, &path))
}

/// 持っている錠を放して片付ける 名前がもう自分の錠でなければ消さない
#[pyfunction]
fn safe_io_lock_release(py: Python<'_>, path: PathBuf, handle: Handle) -> PyResult<()> {
    py.detach(|| os::lock_release(&path, handle))
        .map_err(|error| os_error(error, &path))
}

/// 錠を片付けずに放す（プロセスが落ちたのと同じ形）
#[pyfunction]
fn safe_io_lock_abandon(handle: Handle) {
    os::lock_close(handle);
}

/// この OS で、書き終えるまで別の所へ書かせない守りが効かない理由 効くなら None
///
/// `"kernel"` は Linux のカーネルが置き換えない改名を持たない `"os"` は手段を持たない OS
#[pyfunction]
fn safe_io_hold_problem() -> Option<&'static str> {
    os::hold_problem()
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(safe_io_open_folder, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_close_folder, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_folder_is, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_folder_real_path, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_folder_identity, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_sync_folder, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_create, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_list, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_look_inside, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_open_read, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_set_stat, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_set_read_only, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_discard, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_read_access, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_current_owners, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_lends_files, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_default_access, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_has_acl, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_access_like_new, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_inherited_mode, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_readable_by_others, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_create_private, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_remove_shelter, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_remove_empty_folder, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_narrow_shelter, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_rename, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_place_inherited, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_unlink, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_remove_verified, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_stat, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_delete_if_unheld, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_lock_create, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_lock_held, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_lock_release, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_lock_abandon, module)?)?;
    module.add_function(wrap_pyfunction!(safe_io_hold_problem, module)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 開いたフォルダを書き切れる 辿るだけの権利の手をそのまま fsync すると Linux で EBADF に
    /// なり、書き切りの保存がどれも置いた後に失敗する（#666 の Codex P1）
    #[test]
    fn a_held_folder_can_be_synced() {
        // macOS の一時の置き場は /var がリンク（/private/var）で、押さえる開き方はリンクを辿らずに
        // 断るので、辿った先の場所で開く
        #[cfg(unix)]
        let folder = std::env::temp_dir()
            .canonicalize()
            .expect("一時の置き場を辿れない");
        #[cfg(not(unix))]
        let folder = std::env::temp_dir();
        for hold in [false, true] {
            let handle = os::open_folder(&folder, hold).expect("フォルダを開けない");
            let synced = os::sync_folder(handle);
            os::close_folder(handle).expect("フォルダを閉じられない");
            synced.expect("フォルダを書き切れない");
        }
    }

    /// 試験ごとの空のフォルダ 終わったら中ごと消す
    struct Scratch(PathBuf);

    impl Scratch {
        fn new(label: &str) -> Scratch {
            // macOS の一時の置き場はリンクの先なので辿った場所で作る（上の試験と同じ）
            let base = std::env::temp_dir()
                .canonicalize()
                .expect("一時の置き場を辿れない");
            let nanos = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|elapsed| elapsed.as_nanos())
                .unwrap_or(0);
            let path = base.join(format!("sashimono-{label}-{}-{nanos}", std::process::id()));
            std::fs::create_dir(&path).expect("試験のフォルダを作れない");
            Scratch(path)
        }
    }

    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// 読めるかを確かめられない時は読めると見ない 見ると、受け継がせる許しの無い棚の共有に、誰も
    /// 戻せない控えを置く（#689） 断られる以外の失敗の見本は、無い名前
    #[cfg(windows)]
    #[test]
    fn a_file_that_cannot_be_checked_is_not_readable() {
        let folder = Scratch::new("readable");
        let path = folder.0.join("控え");
        assert!(!os::readable(&path));
        std::fs::write(&path, b"data").expect("試験の物を書けない");
        assert!(os::readable(&path));
    }

    /// `name` を照らして消す `between` は照らした後に呼ぶ
    fn remove(
        folder: &Path,
        name: &str,
        expected: (u64, u128, u64, i128),
        between: &mut dyn FnMut(&str),
    ) -> io::Result<Removal> {
        let handle = os::open_folder(folder, false).expect("フォルダを開けない");
        let outcome = os::remove_verified(handle, folder, OsStr::new(name), expected, between);
        os::close_folder(handle).expect("フォルダを閉じられない");
        outcome
    }

    fn mark(folder: &Path, name: &str) -> (u64, u128, u64, i128) {
        let handle = os::open_folder(folder, false).expect("フォルダを開けない");
        let found = os::mark_at(handle, folder, OsStr::new(name));
        os::close_folder(handle).expect("フォルダを閉じられない");
        found.expect("印を取れない")
    }

    /// 照らした物と同じなら消す（消せた時の動きは名前で消していた前と同じ）
    #[test]
    fn a_checked_file_is_removed() {
        let scratch = Scratch::new("removed");
        std::fs::write(scratch.0.join("写し.sme"), b"before").expect("書けない");
        let expected = mark(&scratch.0, "写し.sme");
        let outcome = remove(&scratch.0, "写し.sme", expected, &mut |_| {});
        assert!(matches!(outcome, Ok(Removal::Removed)));
        let left: Vec<_> = std::fs::read_dir(&scratch.0)
            .expect("並べられない")
            .collect();
        assert!(left.is_empty(), "仮のフォルダや元の名前が残った");
    }

    /// 読む権利を外した控えも、名前で消していた前と同じく消せる（#667 の CodeRabbit の指摘）
    #[cfg(unix)]
    #[test]
    fn an_unreadable_file_is_removed() {
        use std::os::unix::fs::PermissionsExt;

        let scratch = Scratch::new("unreadable");
        let named = scratch.0.join("写し.sme");
        std::fs::write(&named, b"before").expect("書けない");
        std::fs::set_permissions(&named, std::fs::Permissions::from_mode(0o200))
            .expect("権限を変えられない");
        let expected = mark(&scratch.0, "写し.sme");
        let outcome = remove(&scratch.0, "写し.sme", expected, &mut |_| {});
        assert!(matches!(outcome, Ok(Removal::Removed)));
        assert!(!named.exists());
    }

    /// 印が違えば消さない
    #[test]
    fn a_different_file_is_kept() {
        let scratch = Scratch::new("kept");
        std::fs::write(scratch.0.join("写し.sme"), b"before").expect("書けない");
        let (device, inode, size, touched) = mark(&scratch.0, "写し.sme");
        let outcome = remove(
            &scratch.0,
            "写し.sme",
            (device, inode, size + 1, touched),
            &mut |_| {},
        );
        assert!(matches!(outcome, Ok(Removal::Kept)));
        assert_eq!(
            std::fs::read(scratch.0.join("写し.sme")).expect("読めない"),
            b"before"
        );
    }

    /// 照らした後に同じ名前へ替えられても、替えた方は消さない（#662）
    #[test]
    fn a_file_swapped_after_the_check_is_left() {
        let scratch = Scratch::new("swapped");
        let named = scratch.0.join("写し.sme");
        let moved = scratch.0.join("退けた.sme");
        std::fs::write(&named, b"ours").expect("書けない");
        let expected = mark(&scratch.0, "写し.sme");
        let outcome = remove(&scratch.0, "写し.sme", expected, &mut |stage| {
            if stage == "checked" {
                std::fs::rename(&named, &moved).expect("退けられない");
                std::fs::write(&named, b"theirs").expect("替えられない");
            }
        });
        assert!(outcome.is_ok());
        assert_eq!(std::fs::read(&named).expect("替えた物が無い"), b"theirs");
        // Windows は開いた手で照らした物（退けた名前の物）を消す Linux と macOS は替えた方を
        // 戻して何も消さない
        #[cfg(windows)]
        assert!(matches!(outcome, Ok(Removal::Removed)) && !moved.exists());
        #[cfg(unix)]
        assert!(matches!(outcome, Ok(Removal::Kept)) && moved.exists());
        let left = std::fs::read_dir(&scratch.0).expect("並べられない").count();
        assert_eq!(
            left,
            if cfg!(windows) { 1 } else { 2 },
            "仮のフォルダが残った"
        );
    }

    /// 替えた物を戻す前に元の名前へまた置かれたら、仮のフォルダに残して場所を返す
    #[cfg(unix)]
    #[test]
    fn a_swapped_file_that_cannot_go_back_stays_in_the_shelter() {
        let scratch = Scratch::new("stranded");
        let named = scratch.0.join("写し.sme");
        let moved = scratch.0.join("退けた.sme");
        std::fs::write(&named, b"ours").expect("書けない");
        let expected = mark(&scratch.0, "写し.sme");
        let outcome = remove(&scratch.0, "写し.sme", expected, &mut |stage| match stage {
            "checked" => {
                std::fs::rename(&named, &moved).expect("退けられない");
                std::fs::write(&named, b"theirs").expect("替えられない");
            }
            "sheltered" => std::fs::write(&named, b"third").expect("置けない"),
            _ => {}
        });
        let Ok(Removal::Stranded(at)) = outcome else {
            panic!("仮のフォルダに残した場所を返さない");
        };
        assert_eq!(
            std::fs::read(scratch.0.join(&at)).expect("残した物が無い"),
            b"theirs"
        );
        assert_eq!(
            std::fs::read(&named).expect("後から置いた物が無い"),
            b"third"
        );
        assert_eq!(std::fs::read(&moved).expect("退けた物が無い"), b"ours");
    }

    /// 中の物の数（仮のフォルダが残っていないかを見る）
    #[cfg(unix)]
    fn entries(folder: &Path) -> usize {
        std::fs::read_dir(folder).expect("並べられない").count()
    }

    /// 照らした後にフォルダへ替わった物は移さない 戻す手が無い置き場ではフォルダを戻せない
    #[cfg(unix)]
    #[test]
    fn a_name_that_became_a_folder_is_not_moved() {
        let scratch = Scratch::new("folder");
        let named = scratch.0.join("写し.sme");
        std::fs::write(&named, b"ours").expect("書けない");
        let expected = mark(&scratch.0, "写し.sme");
        let outcome = remove(&scratch.0, "写し.sme", expected, &mut |stage| {
            if stage == "rechecking" {
                std::fs::remove_file(&named).expect("消せない");
                std::fs::create_dir(&named).expect("作れない");
                std::fs::write(named.join("人の物"), b"theirs").expect("置けない");
            }
        });
        assert!(matches!(outcome, Ok(Removal::Kept)));
        assert_eq!(
            std::fs::read(named.join("人の物")).expect("人の物が無い"),
            b"theirs"
        );
        assert_eq!(entries(&scratch.0), 1, "仮のフォルダが残った");
    }

    /// 移す直前にフォルダへ替わった物は、排他の改名で元の名前へ戻す
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    #[test]
    fn a_folder_swapped_in_just_before_moving_goes_back() {
        let scratch = Scratch::new("folder-back");
        let named = scratch.0.join("写し.sme");
        let moved = scratch.0.join("退けた.sme");
        std::fs::write(&named, b"ours").expect("書けない");
        let expected = mark(&scratch.0, "写し.sme");
        let outcome = remove(&scratch.0, "写し.sme", expected, &mut |stage| {
            if stage == "checked" {
                std::fs::rename(&named, &moved).expect("退けられない");
                std::fs::create_dir(&named).expect("作れない");
                std::fs::write(named.join("人の物"), b"theirs").expect("置けない");
            }
        });
        assert!(matches!(outcome, Ok(Removal::Kept)));
        assert_eq!(
            std::fs::read(named.join("人の物")).expect("戻っていない"),
            b"theirs"
        );
        assert_eq!(std::fs::read(&moved).expect("退けた物が無い"), b"ours");
        assert_eq!(entries(&scratch.0), 2, "仮のフォルダが残った");
    }

    /// 排他の改名もハードリンクも使えない置き場でも、照らした物は消せる（消せる・消せないは
    /// 戻す手の有無で変わらない）
    #[cfg(unix)]
    #[test]
    fn a_checked_file_is_removed_where_nothing_can_be_put_back() {
        let scratch = Scratch::new("bare-removed");
        std::fs::write(scratch.0.join("写し.sme"), b"before").expect("書けない");
        let expected = mark(&scratch.0, "写し.sme");
        os::BARE.with(|bare| bare.set(true));
        let outcome = remove(&scratch.0, "写し.sme", expected, &mut |_| {});
        os::BARE.with(|bare| bare.set(false));
        assert!(matches!(outcome, Ok(Removal::Removed)));
        assert_eq!(entries(&scratch.0), 0, "消えていないか仮のフォルダが残った");
    }

    /// 排他の改名もハードリンクも使えない置き場で、移す直前に替えられた物（ファイルでも
    /// フォルダでも）は、消さずに仮のフォルダに残して場所を返す
    #[cfg(unix)]
    #[test]
    fn a_swapped_item_stays_in_the_shelter_where_nothing_can_be_put_back() {
        for folder_like in [false, true] {
            let scratch = Scratch::new("bare-stranded");
            let named = scratch.0.join("写し.sme");
            let moved = scratch.0.join("退けた.sme");
            std::fs::write(&named, b"ours").expect("書けない");
            let expected = mark(&scratch.0, "写し.sme");
            os::BARE.with(|bare| bare.set(true));
            let outcome = remove(&scratch.0, "写し.sme", expected, &mut |stage| {
                if stage == "checked" {
                    std::fs::rename(&named, &moved).expect("退けられない");
                    if folder_like {
                        std::fs::create_dir(&named).expect("作れない");
                        std::fs::write(named.join("人の物"), b"theirs").expect("置けない");
                    } else {
                        std::fs::write(&named, b"theirs").expect("替えられない");
                    }
                }
            });
            os::BARE.with(|bare| bare.set(false));
            let Ok(Removal::Stranded(at)) = outcome else {
                panic!("戻せない時に仮のフォルダに残した場所を返さない");
            };
            let left = scratch.0.join(&at);
            let kept = if folder_like {
                left.join("人の物")
            } else {
                left
            };
            assert_eq!(std::fs::read(kept).expect("残した物が無い"), b"theirs");
            assert_eq!(std::fs::read(&moved).expect("退けた物が無い"), b"ours");
        }
    }

    /// 処理の間に親のフォルダが改名されても、残した場所は今の場所で返す 古い道へつなげると、
    /// 知らせた場所に何も無い（#667 の 7 回目の講評）
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    #[test]
    fn the_place_left_follows_a_renamed_folder() {
        let scratch = Scratch::new("renamed");
        let shelf = scratch.0.join("棚");
        let renamed = scratch.0.join("移した棚");
        std::fs::create_dir(&shelf).expect("作れない");
        std::fs::write(shelf.join("写し.sme"), b"ours").expect("書けない");
        let expected = mark(&shelf, "写し.sme");
        let outcome = remove(&shelf, "写し.sme", expected, &mut |stage| match stage {
            "checked" => {
                std::fs::rename(shelf.join("写し.sme"), shelf.join("退けた.sme"))
                    .expect("退けられない");
                std::fs::write(shelf.join("写し.sme"), b"theirs").expect("替えられない");
            }
            "sheltered" => {
                std::fs::rename(&shelf, &renamed).expect("改名できない");
                std::fs::write(renamed.join("写し.sme"), b"third").expect("置けない");
            }
            _ => {}
        });
        let Ok(Removal::Stranded(at)) = outcome else {
            panic!("仮のフォルダに残した場所を返さない");
        };
        let at = PathBuf::from(at);
        assert!(
            at.starts_with(&renamed),
            "古い場所を返した: {}",
            at.display()
        );
        assert_eq!(std::fs::read(&at).expect("残した物が無い"), b"theirs");
    }

    /// 開いた手から今の場所を取れない置き場では、覚えた道が今もそこを指す時だけ場所として返す
    /// 親が改名されていれば、古い道を返さずにフォルダの中の道筋（相対の道）を返す 呼ぶ側は
    /// それを「場所が分からない」と知らせる（#667 の 8 回目の講評）
    #[cfg(unix)]
    #[test]
    fn without_the_place_of_the_handle_an_old_path_is_not_returned() {
        for moved in [false, true] {
            let scratch = Scratch::new("unknown");
            let shelf = scratch.0.join("棚");
            let renamed = scratch.0.join("移した棚");
            std::fs::create_dir(&shelf).expect("作れない");
            std::fs::write(shelf.join("写し.sme"), b"ours").expect("書けない");
            let expected = mark(&shelf, "写し.sme");
            os::NO_PLACE.with(|unknown| unknown.set(true));
            let outcome = remove(&shelf, "写し.sme", expected, &mut |stage| match stage {
                "checked" => {
                    std::fs::rename(shelf.join("写し.sme"), shelf.join("退けた.sme"))
                        .expect("退けられない");
                    std::fs::write(shelf.join("写し.sme"), b"theirs").expect("替えられない");
                }
                "sheltered" => {
                    let now = if moved {
                        std::fs::rename(&shelf, &renamed).expect("改名できない");
                        &renamed
                    } else {
                        &shelf
                    };
                    std::fs::write(now.join("写し.sme"), b"third").expect("置けない");
                }
                _ => {}
            });
            os::NO_PLACE.with(|unknown| unknown.set(false));
            let Ok(Removal::Stranded(at)) = outcome else {
                panic!("仮のフォルダに残した場所を返さない");
            };
            let at = PathBuf::from(at);
            if moved {
                assert!(at.is_relative(), "古い場所を返した: {}", at.display());
                let left = renamed.join(&at);
                assert_eq!(std::fs::read(left).expect("残した物が無い"), b"theirs");
            } else {
                assert!(
                    at.starts_with(&shelf),
                    "覚えた道で返さない: {}",
                    at.display()
                );
                assert_eq!(std::fs::read(&at).expect("残した物が無い"), b"theirs");
            }
        }
    }
}
