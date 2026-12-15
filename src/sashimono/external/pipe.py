r"""起動中のアプリと ``--mcp`` の子をつなぐ Windows の名前付きパイプ（#559）

パイプの名前は ``\\.\pipe\SashimonoEdit-mcp-<ユーザーの SID>`` 名前付きパイプの名前は
同じ PC の全部のユーザーで 1 つの並びなので、ユーザーごとに分ける

守り

- パイプは今のユーザーだけが開ける（DACL に今のユーザーの SID だけを書く 既定の DACL は
  Everyone に読み取りを許すので使わない） 別の PC からの接続も断る（``PIPE_REJECT_REMOTE_CLIENTS``）
- アプリは最初の 1 本を ``FILE_FLAG_FIRST_PIPE_INSTANCE`` で作る 先に同じ名前を作られて
  いたら受け付けない（別の Sashimono か、名前を横取りした物）
- ``--mcp`` の側は、繋いだパイプのサーバのプロセスが今のユーザーで動いているかを見てから
  送る 別のユーザーのパイプへ作品の問いを送らない 相手に自分の権限を借りさせない
  （``SECURITY_IDENTIFICATION``）
- 1 通は長さを先に送り、:data:`~sashimono.external.limits.MAX_MESSAGE_BYTES` を超える物は
  中身を読まずに断る

1 回の接続で 1 往復だけする 繋いだまま持つと、アプリを閉じて開き直したときに子が古い
接続を掴んだまま止まる

1 通の中身は JSON の object で、答えは ``{"ok": true, "result": ...}`` か
``{"ok": false, "error": {"kind": ..., "message": ...}}`` 中身の意味（``method`` と
``params``）はアプリの側（:mod:`sashimono.ai.remote`）と ``--mcp`` の側
（:mod:`sashimono.external.relay`）が決める ここは運ぶだけ

Qt を読まない ``--mcp`` の子もここを使う（:mod:`sashimono.external` の説明）
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import struct
import sys
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from ctypes import wintypes
from functools import partial
from typing import Any

from sashimono.external.limits import MAX_MESSAGE_BYTES

__all__ = [
    "Cancel",
    "CancelledError",
    "NotRunningError",
    "OtherUserError",
    "PipeError",
    "PipeInUseError",
    "PipeServer",
    "connection_closed",
    "current_user_sid",
    "full_sid",
    "pipe_dacl",
    "pipe_name",
    "pipe_security",
    "reply_error",
    "reply_ok",
    "request",
    "supported",
]

#: パイプの名前の頭 後ろにユーザーの SID を付ける
PIPE_PREFIX = "\\\\.\\pipe\\SashimonoEdit-mcp-"
#: 1 通の頭に付ける長さ（4 バイトの符号なし 小さい方が先）
_HEADER = struct.Struct("<I")
#: 繋いでから 1 通目が届くまで待つ上限（秒） 繋いだまま黙る相手で受け口を塞がせない
READ_TIMEOUT = 30.0
#: 答えを書き終えて、相手が受け取って閉じるまで待つ上限（秒）
WRITE_TIMEOUT = 60.0
#: 同時に受ける接続の数 Claude Code と Codex を両方つないでも、道具は 1 つずつ動く
#: （ブリッジが編集画面のスレッドで順に動かす） 送る前の確かめを待つ呼び出しがあっても、
#: ほかの道具の答えが返るよう少し多めに取る
#: 外の AI の接続はそれぞれ 1 本を開けたままにする（#561 ``attach`` 接続の数の上限は
#: :data:`sashimono.ai.remote_clients.MAX_SESSIONS` の 8） その 8 本で埋まっても、道具の呼び出しの
#: 分が残るよう 8 本を足す ここは答えを作る接続（``_slots``）の数で、満員で待つ接続と次を待つ
#: 1 本は別に数える（:meth:`PipeServer._create`）
MAX_CLIENTS = 16
#: 満員のとき、席が空くのを待ってから断るまでの上限（秒） 答えを受け取った相手が閉じてから
#: 席が返るまでには少し間があり、すぐ断ると、答えを受け取ってすぐ次を呼んだ外の AI が訳の
#: 分からない満員で断られる（CI の遅い機械で起きた）
SLOT_WAIT = 1.0  #: アプリが別の呼び出しの答えを書いている間、``--mcp`` の側が空きを待つ上限（秒）
CONNECT_TIMEOUT = 5.0


class PipeError(Exception):
    """パイプで運べなかった 文は人と AI にそのまま見せる"""


class NotRunningError(PipeError):
    """アプリが起動していないか、設定で受け付けていない"""


class OtherUserError(PipeError):
    """パイプの向こうが今のユーザーではない"""


class PipeInUseError(PipeError):
    """同じ名前のパイプが先にある（別の Sashimono か、名前を横取りした物）"""


class _StoppedError(Exception):
    """受け口を止めた 待っている読み書きをやめる"""


class _WatchSetupError(PipeError):
    """1 通の相手が切れたかの見張りを始められない 頼みは動かさずに断る

    答えを作る所（``answer_with``）が投げた :class:`PipeError` と分ける 同じに受けると、
    作りの誤りが見張れなかった訳として返り、記録の係へ届かない（PR #566 の CodeRabbit）
    """


#: 見張りが読みを出し終えるのを待つ上限（秒） 見張りのスレッドはすぐ読みを出すので、これを
#: 越えるのは機械が止まりかけているとき 待ち続けると、受け口の 1 本を塞いだままになる
WATCH_READY_TIMEOUT = 5.0


#: いま答えている 1 通の相手が切れた合図 :class:`PipeServer` が ``handle`` を呼ぶ間だけ立てる
#: 受け口の形（``handle`` の引数）を変えずに、待つ側（許可の窓 #560）へ渡すため
_CONNECTION: ContextVar[threading.Event | None] = ContextVar("pipe_connection", default=None)


def connection_closed() -> threading.Event | None:
    """いま答えている 1 通の相手が切れたら立つ合図 パイプの受け口の外から呼べば ``None``"""
    return _CONNECTION.get()


def supported() -> bool:
    """この OS で名前付きパイプを使えるか 今は Windows だけ"""
    return sys.platform == "win32"


def reply_ok(result: object) -> dict[str, Any]:
    return {"ok": True, "result": result}


def reply_error(kind: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"kind": kind, "message": message}}


#: 断りの文 アプリが起動していないのと設定が切なのは、パイプからは見分けられない
NOT_RUNNING_MESSAGE = (
    "Sashimono Edit が起動していないか、表示 → 設定… の「外の AI からの接続を受け付ける」が"
    "切になっています アプリを起動して設定を入にしてから、繋ぎ直してください"
)
OTHER_USER_MESSAGE = (
    "Sashimono Edit の受け口が今のユーザーの物ではないので、繋ぎませんでした"
    " 別のユーザーのアプリへ作品の問いを送らないためです"
)


# --- Windows の部品 ---

#: Windows の部品を作るか 型の検査はほかの OS でもこの中を読む（sys.platform を直に比べると、
#: mypy がほかの OS で中を飛ばし、下の関数から見える名前がすべて「無い」になる #611 で作り替える）
_ON_WINDOWS = sys.platform == "win32"

if _ON_WINDOWS:
    # ほかの OS の型の検査では WinDLL が無いと言われる（上の _ON_WINDOWS） 走るのは Windows だけ
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]

    _HANDLE = wintypes.HANDLE
    _DWORD = wintypes.DWORD
    _BOOL = wintypes.BOOL
    _LPVOID = wintypes.LPVOID

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", _DWORD),
            ("OffsetHigh", _DWORD),
            ("hEvent", _HANDLE),
        ]

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", _DWORD),
            ("lpSecurityDescriptor", _LPVOID),
            ("bInheritHandle", _BOOL),
        ]

    def _declare(dll: Any, name: str, result: Any, *arguments: Any) -> Callable[..., Any]:
        function = getattr(dll, name)
        function.restype = result
        function.argtypes = list(arguments)
        return function  # type: ignore[no-any-return]  # ctypes の関数は型を持たない

    _CreateNamedPipeW = _declare(
        _kernel32,
        "CreateNamedPipeW",
        _HANDLE,
        wintypes.LPCWSTR,
        _DWORD,
        _DWORD,
        _DWORD,
        _DWORD,
        _DWORD,
        _DWORD,
        ctypes.POINTER(_SecurityAttributes),
    )
    _ConnectNamedPipe = _declare(
        _kernel32, "ConnectNamedPipe", _BOOL, _HANDLE, ctypes.POINTER(_Overlapped)
    )
    _CreateFileW = _declare(
        _kernel32,
        "CreateFileW",
        _HANDLE,
        wintypes.LPCWSTR,
        _DWORD,
        _DWORD,
        _LPVOID,
        _DWORD,
        _DWORD,
        _HANDLE,
    )
    _ReadFile = _declare(
        _kernel32,
        "ReadFile",
        _BOOL,
        _HANDLE,
        _LPVOID,
        _DWORD,
        ctypes.POINTER(_DWORD),
        ctypes.POINTER(_Overlapped),
    )
    _WriteFile = _declare(
        _kernel32,
        "WriteFile",
        _BOOL,
        _HANDLE,
        _LPVOID,
        _DWORD,
        ctypes.POINTER(_DWORD),
        ctypes.POINTER(_Overlapped),
    )
    _GetOverlappedResult = _declare(
        _kernel32,
        "GetOverlappedResult",
        _BOOL,
        _HANDLE,
        ctypes.POINTER(_Overlapped),
        ctypes.POINTER(_DWORD),
        _BOOL,
    )
    _CancelIoEx = _declare(_kernel32, "CancelIoEx", _BOOL, _HANDLE, ctypes.POINTER(_Overlapped))
    _CreateEventW = _declare(_kernel32, "CreateEventW", _HANDLE, _LPVOID, _BOOL, _BOOL, _LPVOID)
    _SetEvent = _declare(_kernel32, "SetEvent", _BOOL, _HANDLE)
    _ResetEvent = _declare(_kernel32, "ResetEvent", _BOOL, _HANDLE)
    _WaitForMultipleObjects = _declare(
        _kernel32, "WaitForMultipleObjects", _DWORD, _DWORD, ctypes.POINTER(_HANDLE), _BOOL, _DWORD
    )
    _CloseHandle = _declare(_kernel32, "CloseHandle", _BOOL, _HANDLE)
    _WaitNamedPipeW = _declare(_kernel32, "WaitNamedPipeW", _BOOL, wintypes.LPCWSTR, _DWORD)
    _GetNamedPipeServerProcessId = _declare(
        _kernel32, "GetNamedPipeServerProcessId", _BOOL, _HANDLE, ctypes.POINTER(wintypes.ULONG)
    )
    _OpenProcess = _declare(_kernel32, "OpenProcess", _HANDLE, _DWORD, _BOOL, _DWORD)
    _GetCurrentProcess = _declare(_kernel32, "GetCurrentProcess", _HANDLE)
    _LocalFree = _declare(_kernel32, "LocalFree", _LPVOID, _LPVOID)
    _OpenProcessToken = _declare(
        _advapi32, "OpenProcessToken", _BOOL, _HANDLE, _DWORD, ctypes.POINTER(_HANDLE)
    )
    _GetTokenInformation = _declare(
        _advapi32,
        "GetTokenInformation",
        _BOOL,
        _HANDLE,
        ctypes.c_int,
        _LPVOID,
        _DWORD,
        ctypes.POINTER(_DWORD),
    )
    _ConvertSidToStringSidW = _declare(
        _advapi32, "ConvertSidToStringSidW", _BOOL, _LPVOID, ctypes.POINTER(wintypes.LPWSTR)
    )
    _ConvertStringSidToSidW = _declare(
        _advapi32, "ConvertStringSidToSidW", _BOOL, wintypes.LPCWSTR, ctypes.POINTER(_LPVOID)
    )
    _ConvertStringSecurityDescriptorToSecurityDescriptorW = _declare(
        _advapi32,
        "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        _BOOL,
        wintypes.LPCWSTR,
        _DWORD,
        ctypes.POINTER(_LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    )
    _GetSecurityInfo = _declare(
        _advapi32,
        "GetSecurityInfo",
        _DWORD,
        _HANDLE,
        ctypes.c_int,
        _DWORD,
        ctypes.POINTER(_LPVOID),
        ctypes.POINTER(_LPVOID),
        ctypes.POINTER(_LPVOID),
        ctypes.POINTER(_LPVOID),
        ctypes.POINTER(_LPVOID),
    )
    _ConvertSecurityDescriptorToStringSecurityDescriptorW = _declare(
        _advapi32,
        "ConvertSecurityDescriptorToStringSecurityDescriptorW",
        _BOOL,
        _LPVOID,
        _DWORD,
        _DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.ULONG),
    )

_INVALID_HANDLE = ctypes.c_void_p(-1).value
_PIPE_ACCESS_DUPLEX = 0x00000003
_FILE_FLAG_OVERLAPPED = 0x40000000
_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_PIPE_TYPE_BYTE = 0x00000000
_PIPE_READMODE_BYTE = 0x00000000
_PIPE_WAIT = 0x00000000
_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
_PIPE_UNLIMITED_INSTANCES = 255
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_SECURITY_SQOS_PRESENT = 0x00100000
_SECURITY_IDENTIFICATION = 0x00010000
_ERROR_FILE_NOT_FOUND = 2
_ERROR_ACCESS_DENIED = 5
_ERROR_BROKEN_PIPE = 109
_ERROR_PIPE_BUSY = 231
_ERROR_NO_DATA = 232
_ERROR_PIPE_CONNECTED = 535
_ERROR_IO_PENDING = 997
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x102
_INFINITE = 0xFFFFFFFF
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SDDL_REVISION_1 = 1
_SE_KERNEL_OBJECT = 6
_DACL_SECURITY_INFORMATION = 0x00000004
#: パイプの中の溜め（バイト） 1 通の大きさはこれに縛られない（溜めを越える分は読まれるまで待つ）
_BUFFER = 64 * 1024


def _last_error() -> int:
    # 読むのは Windows だけ ほかの OS の型の検査には get_last_error が無い
    return int(ctypes.get_last_error())  # type: ignore[attr-defined,unused-ignore]


def _fail(what: str, code: int | None = None) -> PipeError:
    code = _last_error() if code is None else code
    return PipeError(f"{what} に失敗しました（Windows のエラー {code}）")


def _token_user_sid(process: int) -> str:
    """プロセスを動かしているユーザーの SID（文字の形）"""
    token = _HANDLE()
    if not _OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
        raise _fail("プロセスの権限を開くの")
    try:
        size = _DWORD()
        _GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not _GetTokenInformation(token, _TOKEN_USER, buffer, size, ctypes.byref(size)):
            raise _fail("ユーザーを読むの")
        # TOKEN_USER の頭は SID_AND_ATTRIBUTES で、その頭が SID への指し先
        sid = ctypes.cast(buffer, ctypes.POINTER(_LPVOID))[0]
        text = wintypes.LPWSTR()
        if not _ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise _fail("SID を文字にするの")
        try:
            return str(text.value)
        finally:
            _LocalFree(text)
    finally:
        _CloseHandle(token)


def current_user_sid() -> str:
    """今のユーザーの SID"""
    return _token_user_sid(_GetCurrentProcess())


def pipe_name(sid: str | None = None) -> str:
    """今のユーザーのパイプの名前"""
    return PIPE_PREFIX + (sid if sid is not None else current_user_sid())


def pipe_dacl(sid: str) -> str:
    """パイプに付ける権限（SDDL） ``sid`` のユーザーだけに全部を許し、親から受け継がない

    SYSTEM と管理者も書かない 書くと、別の管理者のユーザーが作品を読める
    """
    return f"D:P(A;;GA;;;{sid})"


def full_sid(text: str) -> str:
    """SDDL の SID（``LA`` などの別名も）を ``S-1-5-…`` の形に直す

    Windows は SDDL へ書き戻すとき、よく知られた SID を別名で書く 組み込みの Administrator で
    動かすと今のユーザーが ``LA`` になる（CI の機械） 文字のまま比べると、正しい権限を違うと見誤る
    """
    sid = _LPVOID()
    if not _ConvertStringSidToSidW(text, ctypes.byref(sid)):
        raise _fail("SID を読むの")
    try:
        out = wintypes.LPWSTR()
        if not _ConvertSidToStringSidW(sid, ctypes.byref(out)):
            raise _fail("SID を文字にするの")
        try:
            return str(out.value)
        finally:
            _LocalFree(out)
    finally:
        _LocalFree(sid)


def pipe_security(handle: int) -> str:
    """作ったパイプに付いている権限（SDDL） 試験が、今のユーザーだけかを確かめる"""
    descriptor = _LPVOID()
    dacl = _LPVOID()
    code = _GetSecurityInfo(
        handle,
        _SE_KERNEL_OBJECT,
        _DACL_SECURITY_INFORMATION,
        None,
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if code != 0:
        raise _fail("パイプの権限を読むの", code)
    try:
        text = wintypes.LPWSTR()
        if not _ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, _SDDL_REVISION_1, _DACL_SECURITY_INFORMATION, ctypes.byref(text), None
        ):
            raise _fail("権限を文字にするの")
        try:
            return str(text.value)
        finally:
            _LocalFree(text)
    finally:
        _LocalFree(descriptor)


def server_is_same_user(handle: int) -> bool:
    """繋いだパイプのサーバのプロセスが、今のユーザーで動いているか

    パイプの持ち主（owner）では見ない 管理者として動かしたアプリの物は持ち主が
    Administrators の組になり、同じ人のアプリを別のユーザーと見誤る
    相手のプロセスを開けない（別のユーザーの物）なら違うと見る
    """
    pid = wintypes.ULONG()
    if not _GetNamedPipeServerProcessId(handle, ctypes.byref(pid)):
        return False
    process = _OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not process:
        return False
    try:
        return _token_user_sid(process) == current_user_sid()
    except PipeError:
        return False
    finally:
        _CloseHandle(process)


def _encode(message: object, limit: int) -> bytes:
    body = dump_json(message)
    if len(body) > limit:
        raise PipeError(
            f"1 通が大きすぎます（{len(body)} バイト 上限 {limit} バイト）"
            " offset と limit、言葉や時刻で絞ってください"
        )
    return _HEADER.pack(len(body)) + body


def dump_json(message: object) -> bytes:
    """JSON の UTF-8 のバイト列 単独のサロゲートを含む文字も送れる形にする

    効果の値には読めないバイトを持つ文字（surrogateescape）が入りうる そのまま UTF-8 にすると
    投げて、1 通が届かずに接続が切れる その時だけ全部を ``\\uXXXX`` で書く（ふだんの日本語は
    そのまま書く） 上限は書いた後のバイト数で見る
    """
    try:
        return json.dumps(message, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(message).encode("ascii")


def _refuse_constant(name: str) -> object:
    """JSON に無い数（NaN・Infinity）を読まない Python の既定は読んでしまい、壊れた 1 通が通る"""
    raise ValueError(f"JSON に無い数です: {name}")


def _decode(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8"), parse_constant=_refuse_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PipeError(f"読めない 1 通でした（JSON ではありません: {exc}）") from None
    if not isinstance(value, dict):
        raise PipeError("読めない 1 通でした（JSON の object ではありません）")
    return value


# --- アプリの側 ---


class PipeServer:
    """アプリの受け口 1 通ごとに ``handle`` を別のスレッドで呼び、答えを返す

    ``handle`` は要求の object を受け取り、答えの object（:func:`reply_ok` か
    :func:`reply_error`）を返す 長く待ってよい（送る前の確かめの窓など） ほかの接続は
    別のスレッドで受けるので塞がらない
    """

    def __init__(
        self,
        handle: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        name: str | None = None,
        max_bytes: int = MAX_MESSAGE_BYTES,
        max_clients: int = MAX_CLIENTS,
        read_timeout: float = READ_TIMEOUT,
    ) -> None:
        if not supported():
            raise PipeError("外の AI からの接続は、今は Windows だけで使えます")
        self._handle = handle
        self.name = name if name is not None else pipe_name()
        self._max_bytes = max_bytes
        self._read_timeout = read_timeout
        self._slots = threading.BoundedSemaphore(max_clients)
        self._max_clients = max_clients
        #: 止める合図 受け口を作り直しても同じ物を使い、閉じるのは受け口を捨てるとき
        #: 止めた後も答えを待つ呼び出し（送る前の確かめ）のスレッドが合図を見るので、
        #: 止めるたびに閉じると、閉じた合図か使い回された別の物を待たせることになる
        self._stop_event: int = _CreateEventW(None, True, False, None)
        if not self._stop_event:
            raise _fail("止める合図を作るの")
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: 作ったまま繋がるのを待っているパイプ 止めるときに閉じる
        self._listening: int | None = None
        self._clients: set[threading.Thread] = set()
        #: 接続ごとの 1 通目の期限（受けた時に決める :meth:`_spawn`）
        self._deadlines: dict[int, float] = {}
        #: 作った接続のスレッド（終わったものは wait_clients が外す）
        self._spawned: list[threading.Thread] = []
        #: 止めたか 止めた後に出来上がった答えは送らない（切る前の問いの結果が後から外へ出ない）
        self._stopped = threading.Event()
        #: 開いた回数 接続は受けた時の世代を覚え、答える時に違えば送らない
        self._generation = 0
        #: 満員の時に席が空くのを待つ接続の数 これも越えたら断らずに閉じる（パイプを使い切らない）
        self._waiters = threading.BoundedSemaphore(max_clients)
        sid = current_user_sid()
        self._descriptor = _LPVOID()
        if not _ConvertStringSecurityDescriptorToSecurityDescriptorW(
            pipe_dacl(sid), _SDDL_REVISION_1, ctypes.byref(self._descriptor), None
        ):
            raise _fail("パイプの権限を作るの")
        self._attributes = _SecurityAttributes(
            ctypes.sizeof(_SecurityAttributes), self._descriptor, False
        )

    @property
    def running(self) -> bool:
        """受け付けているか 止めるよう頼んだ後、まだ終わっていない間は偽"""
        thread = self._thread
        return thread is not None and thread.is_alive() and not self._stopped.is_set()

    @property
    def stopping(self) -> bool:
        """止めるよう頼んだ受け付けのスレッドが、まだ終わっていない この間は開き直せない"""
        thread = self._thread
        return thread is not None and thread.is_alive() and self._stopped.is_set()

    def start(self, handle: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        """受け付けを始める 最初のパイプはここで作るので、名前が先にあればここで投げる

        ``handle`` を渡すと、これから受ける接続はそれで答える 前に受けた接続は、受けた時の
        物のまま答える（切って入れ直した後に、前の接続が新しいブリッジへ問いを渡さないように）
        """
        if self.running:
            return
        if self.stopping:
            # 前の受け付けのスレッドがまだ片付けている 重ねて立てると、2 本が同じ名前で受ける
            raise PipeError("前の受け口を閉じている途中です 少し待ってから設定を入れ直してください")
        if handle is not None:
            self._handle = handle
        try:
            first = self._create(first=True)
        except PipeInUseError:
            # 前に止めた時の接続がまだ残っている（または名前を先に取られた） 残りが自分の物でも、
            # 最後の 1 本を閉じた瞬間に同じユーザーの別のアプリが名前を取りうるので、印を外して
            # 作り直すことはしない 残りが終わってから開き直す（呼ぶ側が後でまた試す）
            with self._lock:
                leftover = bool(self._clients)
            if leftover:
                raise PipeError(
                    "前の接続を閉じている途中です 少し待ってから設定を入れ直してください"
                ) from None
            raise
        # 世代を進める 前の世代の接続が開き直した後に答えを作り終えても、その答えは送らない
        self._generation += 1
        self._stopped.clear()
        _ResetEvent(self._stop_event)
        self._listening = first
        thread = threading.Thread(
            target=self._accept, args=(first,), name="sashimono-mcp-pipe", daemon=True
        )
        try:
            thread.start()
        except RuntimeError as exc:
            # 立てられなければ、作った待ち受けを閉じて元へ戻す 残すと、次に開くときに自分の
            # 待ち受けを「先にある」と見て開けない
            self._release_listening(first)
            raise PipeError(f"外の AI の受け口を開けませんでした: {exc}") from None
        self._thread = thread

    def stop(self, timeout: float = 5.0) -> None:
        """受け付けをやめる 待つのは受け付けのスレッドだけで、答えを作っている接続は待たない

        画面のスレッドから呼ぶので、送る前の確かめを待つ接続を待つと画面が止まる 答えを
        作っている接続は、出来上がっても答えを送らずに閉じる 呼ぶ側は先にブリッジを中断させる
        （:meth:`~sashimono.ai.bridge.EditorBridge.cancel`） 残った接続の終わりを待つのは
        :meth:`wait_clients` 待っている呼び出しには相手が切れた合図（:func:`connection_closed`）
        も立てる 外の AI の許可の待ち（#560）はそれを見て、作品を変えずに断る
        """
        thread = self._thread
        if thread is None:
            return
        self._stopped.set()
        _SetEvent(self._stop_event)
        thread.join(timeout)
        if not thread.is_alive():
            # 終わり切っていない受け付けのスレッドは持ったままにする 手放すと、開き直した後に
            # 古いスレッドがまだ動いている（running が偽に見えて 2 本目が立つ）
            self._thread = None

    def wait_clients(self, timeout: float) -> bool:
        """接続のスレッドが終わるまで待つ 上限までに終われば真

        スレッドは自分を一覧から外した後にも、投げた物を記録の係（``threading.excepthook``）へ
        渡す 一覧だけを見ると、渡し終える前に終わったと見なすので、作ったスレッドを全部覚えて
        終わりまで待つ
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            spawned = list(self._spawned)
        for thread in spawned:
            thread.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._spawned = [thread for thread in self._spawned if thread.is_alive()]
            return not self._spawned

    def __del__(self) -> None:
        descriptor = getattr(self, "_descriptor", None)
        if descriptor is not None and descriptor.value:
            _LocalFree(descriptor)
        event = getattr(self, "_stop_event", 0)
        if event:
            _CloseHandle(event)

    def _create(self, *, first: bool) -> int:
        open_mode = _PIPE_ACCESS_DUPLEX | _FILE_FLAG_OVERLAPPED
        if first:
            open_mode |= _FILE_FLAG_FIRST_PIPE_INSTANCE
        handle = _CreateNamedPipeW(
            self.name,
            open_mode,
            _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT | _PIPE_REJECT_REMOTE_CLIENTS,
            # 本数は OS に絞らせない（PIPE_UNLIMITED_INSTANCES） 答えを作る接続・満員で待つ接続・
            # 次を待つ 1 本の和は _slots と _waiters で抑える OS の上限に当てると、次を待つパイプを
            # 作れずに受け付けのスレッドが終わり、以後誰も繋がれない
            _PIPE_UNLIMITED_INSTANCES,
            _BUFFER,
            _BUFFER,
            0,
            ctypes.byref(self._attributes),
        )
        if handle is None or handle == _INVALID_HANDLE:
            code = _last_error()
            if first and code in (_ERROR_ACCESS_DENIED, _ERROR_PIPE_BUSY):
                raise PipeInUseError(
                    "外の AI の受け口を開けませんでした 同じ名前の受け口が先にあります"
                    "（別の Sashimono Edit が受け付けているかもしれません）",
                )
            raise _fail("パイプを作るの", code)
        return int(handle)

    def _accept(self, first: int) -> None:
        # 自分が持つ待ち受けは手元の変数で持つ 共有の _listening は開き直した後の新しい受け付けの
        # 物を指しうるので、終わりの片付けで触るのは自分の物だけにする
        listening: int | None = first
        try:
            while True:
                assert listening is not None
                try:
                    self._wait_io(listening, partial(_ConnectNamedPipe, listening), None)
                except _StoppedError:
                    return
                except PipeError:
                    # 繋ぐ途中で相手が消えた 次のパイプを作ってから、失敗した物を閉じる 先に
                    # 閉じると、最後の 1 本が無くなった間に同じユーザーの別のアプリが名前を取り、
                    # 2 つのアプリが同じ名前で受けうる 作れなければ失敗した物は片付けで閉じる
                    replacement = self._create(first=False)
                    failed, listening = listening, replacement
                    with self._lock:
                        self._listening = replacement
                    _CloseHandle(failed)
                    continue
                # 次のパイプを作ってから、繋がった物を渡す 先に渡すと、作るまでの間に名前の
                # パイプが 1 本も無い時ができ、ほかのプロセスに同じ名前を作られうる
                if self._stopped.is_set():
                    # 繋がった時には止めるよう頼まれていた 新しい待ち受けを作らず、受けた接続は
                    # 片付け（finally）で閉じる
                    return
                connected = listening
                listening = self._create(first=False)
                with self._lock:
                    self._listening = listening
                if not self._slots.acquire(blocking=False):
                    if not self._waiters.acquire(blocking=False):
                        # 待つ接続まで満ちた 断りも返さずに閉じる（相手は繋ぎ直す）
                        _CloseHandle(connected)
                        continue
                    # 席が空くのを少し待ち、空かなければ断る どちらも別のスレッドで行い、待つ間も
                    # 次の接続を塞がない
                    # 受けた時の世代と答え方を渡す 待つ間に切って入れ直しても、前の世代の問いは
                    # 動かさず、新しい答え方（新しいブリッジ）へも渡さない
                    self._spawn(
                        self._serve_when_free, connected, "sashimono-mcp-busy", self._waiters
                    )
                    continue
                self._spawn(self._serve, connected, "sashimono-mcp-client", self._slots)
        finally:
            if listening is not None:
                self._release_listening(listening)

    def _after_check(self) -> None:
        """世代を照らした後、答え始める前 何もしない（試験が差し替えて、この間で止める）"""

    def _release_listening(self, handle: int) -> None:
        """自分の待ち受けを閉じる 共有の印が同じ物を指すときだけ印を外す"""
        with self._lock:
            if self._listening == handle:
                self._listening = None
        _CloseHandle(handle)

    def _spawn(
        self,
        target: Callable[[int, int, Callable[[dict[str, Any]], dict[str, Any]]], None],
        handle: int,
        name: str,
        seat: threading.BoundedSemaphore,
    ) -> bool:
        """接続を受け持つスレッドを立てる 立ててから一覧に載せる（立つ前の物を待たせない）

        立てられなければ、取った枠を返して接続を閉じる
        """
        thread = threading.Thread(
            target=target, args=(handle, self._generation, self._handle), name=name, daemon=True
        )
        with self._lock:
            # 1 通目の期限は受けた時に決める 席の空きを待った後に決めると、繋いでから期限を
            # 過ぎて届いた問いでも動かすことになる
            self._deadlines[handle] = time.monotonic() + self._read_timeout
            try:
                thread.start()
            except RuntimeError:
                self._deadlines.pop(handle, None)
                seat.release()
                _CloseHandle(handle)
                return False
            self._clients.add(thread)
            # 終わった物はここで外す wait_clients を誰も呼ばない（アプリ）と、接続のたびに増える
            self._spawned = [item for item in self._spawned if item.is_alive()]
            self._spawned.append(thread)
        return True

    def _serve_when_free(
        self,
        handle: int,
        generation: int,
        answer: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        got = self._slots.acquire(timeout=SLOT_WAIT)
        if got:
            self._waiters.release()
            # 席を取れた 答えを返す所（_serve）が席と接続の印を返す
            self._serve(handle, generation, answer)
            return
        try:
            self._refuse_busy(handle)
        finally:
            # 断り終えて閉じてから枠を返す 先に返すと、送らずに黙る相手で断りの接続が上限を
            # 越えて増える
            self._waiters.release()
            with self._lock:
                self._clients.discard(threading.current_thread())

    def _refuse_busy(self, handle: int) -> None:
        """満員の断りを返す 中身は動かさないが、送り終えるまでは読む 読まずに閉じると、相手の
        送る所が切れて、断りの答えを受け取れない（アプリが居ないように見える）
        """
        try:
            with contextlib.suppress(PipeError):
                self._receive(handle)
            self._answer(
                handle,
                reply_error(
                    "busy", "Sashimono Edit が別の問いに答えています 少し待って呼び直してください"
                ),
            )
        except _StoppedError:
            pass
        finally:
            _CloseHandle(handle)

    def _serve(
        self,
        handle: int,
        generation: int,
        answer_with: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        try:
            try:
                message = self._receive(handle)
            except _StoppedError:
                return
            except PipeError as exc:
                # 大きすぎる・壊れた 1 通は、中身を動かさずに訳を返す
                self._answer(handle, reply_error("invalid", str(exc)))
                return
            if self._stopped.is_set() or generation != self._generation:
                # 受けた後に切って入れ直した 前の世代の問いは動かさずに閉じる
                return
            # 照らした後に切って入れ直しても、答えるのは受けた時の答え方（answer_with） 試験が
            # この間で止めるための口
            self._after_check()
            try:
                answer, gone = self._answer_watching(handle, message, answer_with)
                if self._stopped.is_set() or generation != self._generation:
                    # 答えを作る間に止めた（設定を切った） 切った後に作品の中身を外へ出さない
                    return
            except _WatchSetupError as exc:
                # 切れたかを見張れない（合図を作れない・見張りが始まらない） 動かさずに訳を返す
                # 作りの誤りではない 答えを作る所が投げた物はここで受けず、下で答えてから記録へ回す
                self._answer(handle, reply_error("internal", str(exc)))
                return
            except Exception as exc:
                # 作りの誤り 答えを返してから投げ直す（記録の係が拾う） 返さないと、
                # 外の AI が答えの来ない問いで待ち続ける
                self._answer(
                    handle, reply_error("internal", f"Sashimono Edit の中で失敗しました: {exc}")
                )
                raise
            # 答えを作った後に相手が切れたか、アプリがこの接続を切った（外の AI の許しを取り消した
            # #561）なら、作った答えの代わりに断りを送る 確かめるのは書き込みを始める直前
            # （:meth:`_answer` の ``cut``）
            self._answer(handle, answer, cut=gone)
        finally:
            _CloseHandle(handle)
            self._slots.release()
            with self._lock:
                self._clients.discard(threading.current_thread())

    def _answer_watching(
        self,
        handle: int,
        message: dict[str, Any],
        answer_with: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> tuple[dict[str, Any], threading.Event]:
        """``answer_with`` を呼ぶ 呼んでいる間、相手が切れたら :func:`connection_closed` の
        合図を立てる 答えと、その合図を返す（送る直前にもう 1 度見る）

        外の AI の編集（#560）は、本人が許可の窓に答えるまで待つ その間に外の AI が終わったり
        時間切れで諦めたりしたら、許可されても編集してはいけない（頼んだ相手はもう結果を
        受け取らず、知らない間に作品が変わる） 1 通を読んだ後の相手は答えを待つだけで何も
        送らないので、1 バイトの読みを出しておけば、相手が閉じたときにだけ終わる
        """
        gone = threading.Event()
        # 見張りに要る合図は、答えを作る前に全部そろえる 作れないまま答えると、相手が切れても
        # 合図が立たず、許した編集が相手の居ない所で動く（PR #566 の CodeRabbit の指摘）
        finished = _CreateEventW(None, True, False, None)
        if not finished:
            raise _WatchSetupError(str(_fail("切れたかを見張る合図を作るの")))
        event = _CreateEventW(None, True, False, None)
        if not event:
            _CloseHandle(finished)
            raise _WatchSetupError(str(_fail("切れたかを見張る合図を作るの")))
        ready = threading.Event()
        watcher = threading.Thread(
            target=self._watch,
            args=(handle, gone, finished, event, ready),
            name="sashimono-mcp-watch",
            daemon=True,
        )
        try:
            watcher.start()
        except BaseException:
            _CloseHandle(event)
            _CloseHandle(finished)
            raise
        token = _CONNECTION.set(gone)
        try:
            # 見張りが読みを出し終えるのを待ってから答えを作る 待たずに作ると、送ってすぐ切った
            # 相手の切れを見張りが拾う前に、自動で承認の編集が動く（PR #566 の CodeRabbit の指摘）
            # 読みを出せずに終わった（すでに切れていた）なら、待ち終えた時には切れた合図も立っている
            if not ready.wait(WATCH_READY_TIMEOUT):
                raise _WatchSetupError("切れたかの見張りが始まらないので、頼みを動かしませんでした")
            return answer_with(message), gone
        finally:
            _CONNECTION.reset(token)
            _SetEvent(finished)
            watcher.join()
            _CloseHandle(finished)

    def _watch(
        self,
        handle: int,
        gone: threading.Event,
        finished: int,
        event: int,
        ready: threading.Event,
    ) -> None:
        """相手が閉じるか、受け口を止めたら ``gone`` を立てる ``finished`` が立ったらやめる

        読みを出し終えたら ``ready`` を立てる（すぐに切れが分かったときは ``gone`` を先に立てる）
        見張れなくなったとき（相手が決まりの外で何かを送った・待つのに失敗した）も ``gone`` を
        立てる 見張れないまま答えを作ると、相手が切れても気付けない
        """
        overlapped = _Overlapped()
        overlapped.hEvent = event
        pointer = ctypes.pointer(overlapped)
        # 受け皿は読み終えるか取り消しが済むまで持つ 先に捨てると OS が消えた所へ書く
        buffer = _scratch()
        try:
            if _ReadFile(handle, buffer, 1, None, pointer):
                # 答えを待つ間に何かを送ってきた 決まりの外で、この先は見張れないので切れたと見る
                gone.set()
                return
            if _last_error() != _ERROR_IO_PENDING:
                gone.set()
                return
            ready.set()
            handles = (_HANDLE * 3)(event, finished, self._stop_event)
            waited = _WaitForMultipleObjects(3, handles, False, _INFINITE)
            if waited != _WAIT_OBJECT_0:
                _CancelIoEx(handle, pointer)
                done = _DWORD()
                # 取り消しが済むまで待つ 済む前に overlapped を捨てると、OS が後から書き込む
                _GetOverlappedResult(handle, pointer, ctypes.byref(done), True)
                if waited != _WAIT_OBJECT_0 + 1:
                    # 受け口を止めた（設定を切った・アプリを閉じる）か、待つのに失敗した どちらも
                    # 答えはもう届けられないか、切れたかを見張れない
                    gone.set()
                return
            # 読みが終わった 相手が閉じた（失敗）か、答えを待つ間に何かを送った（決まりの外）の
            # どちらも、この先は見張れないので切れたと見る 送ってきたときに見逃すと、見張りが
            # 終わったまま、後の切断に気付けない（PR #566 の CodeRabbit の指摘 すぐ読めたときと
            # 同じ扱い）
            done = _DWORD()
            _GetOverlappedResult(handle, pointer, ctypes.byref(done), False)
            gone.set()
        finally:
            # どの終わり方でも待つ側を放す（切れたと分かったときは gone を立てた後）
            ready.set()
            _CloseHandle(event)

    def _before_write(self, cut: threading.Event | None) -> None:
        """答えを符号化した後、書き込みを始める前 何もしない（試験がこの間で接続を切る）"""

    def _answer(
        self, handle: int, answer: dict[str, Any], cut: threading.Event | None = None
    ) -> None:
        """答えを送る ``cut`` が立っていたら、作った答えの代わりに断り（``closed``）を送る

        確かめは符号化を済ませた後、最初の書き込みの直前に置く 前に置くと、符号化している間に
        切った接続へ作品の中身を送る（PR #568 の CodeRabbit の指摘 2 回） 書き込みの途中で
        切ったら残りを書かずに閉じる 書き始めた分は戻せないので、残る窓は最初の書き込みを
        始めてから終わるまでの間だけ
        """
        try:
            self._send(handle, answer, cut)
            # 相手が読み終えて閉じるまで待つ 先にこちらを閉じると、まだ読まれていない答えが
            # 捨てられうる
            # 受け皿は読み終えるまで持つ（partial が持つ） 先に捨てると OS が消えた所へ書く
            self._wait_io(handle, partial(_ReadFile, handle, _scratch(), 1, None), WRITE_TIMEOUT)
        except (PipeError, _StoppedError):
            pass

    def _send(
        self, handle: int, answer: dict[str, Any], cut: threading.Event | None = None
    ) -> None:
        try:
            data = _encode(answer, self._max_bytes)
        except PipeError as exc:
            data = _encode(reply_error("too_large", str(exc)), self._max_bytes)
        self._before_write(cut)
        if cut is not None and cut.is_set():
            data = _encode(reply_error("closed", CUT_MESSAGE), self._max_bytes)
            cut = None
        self._write_all(handle, data, cut)

    def _receive(self, handle: int) -> dict[str, Any]:
        # 頭と中身で 1 つの期限 読むたびに上限を数え直すと、少しずつ送る相手に受け口を
        # いつまでも占められる
        with self._lock:
            deadline = self._deadlines.pop(handle, None)
        if deadline is None:
            deadline = time.monotonic() + self._read_timeout
        header = self._read_exactly(handle, _HEADER.size, deadline)
        (size,) = _HEADER.unpack(header)
        if size > self._max_bytes:
            raise PipeError(f"1 通が大きすぎます（{size} バイト 上限 {self._max_bytes} バイト）")
        return _decode(self._read_exactly(handle, size, deadline))

    def _read_exactly(self, handle: int, size: int, deadline: float) -> bytes:
        chunks = bytearray()
        while len(chunks) < size:
            want = min(size - len(chunks), _BUFFER)
            buffer = ctypes.create_string_buffer(want)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PipeError("相手が時間内に 1 通を送り終えませんでした")
            got = self._wait_io(
                handle,
                partial(_ReadFile, handle, buffer, want, None),
                remaining,
            )
            if got == 0:
                raise PipeError("相手が 1 通の途中で切れました")
            if time.monotonic() > deadline:
                # 読めた後にも見る 最後のかけらが期限の後に届いた物を受けると、期限を過ぎても
                # 少しずつ送り終えた相手の問いを動かすことになる
                raise PipeError("相手が時間内に 1 通を送り終えませんでした")
            chunks += buffer.raw[:got]
        return bytes(chunks)

    def _write_all(self, handle: int, data: bytes, cut: threading.Event | None = None) -> None:
        view = memoryview(data)
        while view:
            if cut is not None and cut.is_set():
                # 書いている途中で切った 残りを書かずに閉じる（相手は途中で切れた 1 通として断る）
                raise PipeError("答えを書いている途中で接続を切りました")
            piece = bytes(view[:_BUFFER])
            buffer = ctypes.create_string_buffer(piece, len(piece))
            sent = self._wait_io(
                handle,
                partial(_WriteFile, handle, buffer, len(piece), None),
                WRITE_TIMEOUT,
            )
            if sent == 0:
                raise PipeError("相手が答えを受け取りませんでした")
            view = view[sent:]

    def _wait_io(self, handle: int, start: Callable[[Any], int], timeout: float | None) -> int:
        """重ねた入出力を 1 つ始め、終わるか止める合図か上限まで待つ 運んだバイト数を返す"""
        return _overlapped_io(handle, start, timeout, self._stop_event)


def _overlapped_io(
    handle: int, start: Callable[[Any], int], timeout: float | None, stop: int
) -> int:
    """重ねた入出力を 1 つ始め、終わるか ``stop`` の合図か上限まで待つ 運んだバイト数を返す

    相手が切れていれば 0 合図で止めたら :class:`_StoppedError` アプリの受け口は止める合図を、
    ``--mcp`` の側は問いを取り消す合図（:class:`Cancel` #560）を渡す
    """
    event = _CreateEventW(None, True, False, None)
    if not event:
        raise _fail("待つ合図を作るの")
    overlapped = _Overlapped()
    overlapped.hEvent = event
    pointer = ctypes.pointer(overlapped)
    try:
        if not start(pointer):
            code = _last_error()
            if code == _ERROR_PIPE_CONNECTED:
                # 作ってから待ち始めるまでの間に繋がった
                return 0
            if code in (_ERROR_BROKEN_PIPE, _ERROR_NO_DATA):
                return 0
            if code != _ERROR_IO_PENDING:
                raise _fail("パイプの読み書き", code)
            handles = (_HANDLE * 2)(event, stop)
            milliseconds = _INFINITE if timeout is None else int(timeout * 1000)
            waited = _WaitForMultipleObjects(2, handles, False, milliseconds)
            if waited != _WAIT_OBJECT_0:
                failure = _last_error() if waited not in (_WAIT_TIMEOUT, _WAIT_OBJECT_0 + 1) else 0
                _CancelIoEx(handle, pointer)
                done = _DWORD()
                # 取り消しが済むまで待つ 済む前に overlapped を捨てると、OS が後から書き込む
                _GetOverlappedResult(handle, pointer, ctypes.byref(done), True)
                if waited == _WAIT_TIMEOUT:
                    raise PipeError("相手が時間内に何も送りませんでした")
                if waited != _WAIT_OBJECT_0 + 1:
                    # 待つこと自体に失敗した（WAIT_FAILED） 止める合図ではないので、取り消し
                    # （:class:`_StoppedError`）と取り違えずに訳を返す（PR #566 の CodeRabbit）
                    raise _fail("パイプの読み書きを待つの", failure)
                raise _StoppedError
        done = _DWORD()
        if not _GetOverlappedResult(handle, pointer, ctypes.byref(done), False):
            code = _last_error()
            if code in (_ERROR_BROKEN_PIPE, _ERROR_NO_DATA):
                return 0
            raise _fail("パイプの読み書き", code)
        return int(done.value)
    finally:
        _CloseHandle(event)


def _scratch() -> ctypes.Array[ctypes.c_char]:
    """相手が閉じるのを待つ読み取りの受け皿 中身は使わない"""
    return ctypes.create_string_buffer(1)


# --- ``--mcp`` の側 ---


def request(
    message: dict[str, Any],
    *,
    name: str | None = None,
    max_bytes: int = MAX_MESSAGE_BYTES,
    connect_timeout: float = CONNECT_TIMEOUT,
    same_user: Callable[[int], bool] | None = None,
    cancel: Cancel | None = None,
) -> dict[str, Any]:
    """アプリへ 1 通送り、答えの 1 通を返す

    アプリが居なければ :class:`NotRunningError`、相手が別のユーザーなら
    :class:`OtherUserError` を投げる ``cancel`` が立ったら答えを待たずに接続を閉じ、
    :class:`CancelledError` を投げる（アプリは相手が切れたと見て、待っている窓を畳む #560）
    ``same_user`` は試験が別のユーザーの相手を真似るための口
    """
    if not supported():
        raise NotRunningError("外の AI からの接続は、今は Windows だけで使えます")
    target = name if name is not None else pipe_name()
    check = same_user if same_user is not None else server_is_same_user
    data = _encode(message, max_bytes)
    stop = cancel if cancel is not None else Cancel()
    if stop.is_set():
        raise CancelledError(CANCELLED_MESSAGE)
    handle = _open(target, connect_timeout)
    try:
        if not check(handle):
            raise OtherUserError(OTHER_USER_MESSAGE)
        _client_write(handle, data, stop)
        (size,) = _HEADER.unpack(_client_read(handle, _HEADER.size, stop))
        if size > max_bytes:
            raise PipeError(f"アプリの答えが大きすぎます（{size} バイト 上限 {max_bytes} バイト）")
        return _decode(_client_read(handle, size, stop))
    finally:
        _CloseHandle(handle)


#: 答えを作った後にアプリが接続を切ったときに、作った答えの代わりに送る断り
CUT_MESSAGE = (
    "Sashimono Edit がこの接続を切りました（外の AI の許しを取り消したか、設定を切りました）"
    " 結果は返しません"
)

CANCELLED_MESSAGE = "外の AI が問いを取り消したので、答えを待たずに接続を閉じました"


class CancelledError(PipeError):
    """外の AI が問いを取り消した（``notifications/cancelled`` #560）"""


class Cancel:
    """1 回の問いを途中でやめる合図 ``--mcp`` の側が、外の AI の取り消しを受けて立てる

    答えを待つ読みを止めて接続を閉じる アプリはそれを相手が切れたと見て、許可の窓などを
    畳み、作品を変えずに終える 外の AI が諦めた後に本人が許して、知らない間に作品が
    変わらないように 待つのは Windows の合図（重ねた入出力と一緒に待てる物）
    """

    def __init__(self) -> None:
        self._event: int = _CreateEventW(None, True, False, None) if supported() else 0
        if supported() and not self._event:
            # 作れないまま待つと、無効な合図を待って失敗し、取り消していないのに取り消しと
            # 見誤る 読み書きを始める前に訳を返す（PR #566 の CodeRabbit の指摘）
            raise _fail("取り消しの合図を作るの")
        self._set = threading.Event()

    @property
    def event(self) -> int:
        return self._event

    def set(self) -> None:
        self._set.set()
        if self._event:
            _SetEvent(self._event)

    def is_set(self) -> bool:
        return self._set.is_set()

    def __del__(self) -> None:
        event = getattr(self, "_event", 0)
        if event:
            _CloseHandle(event)


def _open(target: str, connect_timeout: float) -> int:
    deadline = time.monotonic() + connect_timeout
    while True:
        handle = _CreateFileW(
            target,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            # 相手に自分の権限を借りさせない（名乗りを確かめるだけを許す）
            # 重ねた入出力で開く 答えを待つ読みを、外の AI の取り消しで止められるように
            _SECURITY_SQOS_PRESENT | _SECURITY_IDENTIFICATION | _FILE_FLAG_OVERLAPPED,
            None,
        )
        if handle is not None and handle != _INVALID_HANDLE:
            return int(handle)
        code = _last_error()
        if code == _ERROR_FILE_NOT_FOUND:
            raise NotRunningError(NOT_RUNNING_MESSAGE)
        if code == _ERROR_ACCESS_DENIED:
            # 権限で断られた パイプは今のユーザーの物ではない
            raise OtherUserError(OTHER_USER_MESSAGE)
        if code != _ERROR_PIPE_BUSY:
            raise _fail("アプリの受け口を開くの", code)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PipeError("Sashimono Edit が別の問いに答えています 少し待って呼び直してください")
        _WaitNamedPipeW(target, max(1, int(remaining * 1000)))


def _client_io(handle: int, start: Callable[[Any], int], stop: Cancel) -> int:
    """``--mcp`` の側の読み書き 1 回 取り消されたら :class:`CancelledError`"""
    try:
        moved = _overlapped_io(handle, start, None, stop.event)
    except _StoppedError:
        raise CancelledError(CANCELLED_MESSAGE) from None
    if moved == 0:
        # 答える前にアプリが閉じた（設定を切った・終了した）
        raise NotRunningError("Sashimono Edit が答える前に接続を閉じました " + NOT_RUNNING_MESSAGE)
    return moved


def _client_write(handle: int, data: bytes, stop: Cancel | None = None) -> None:
    stop = stop if stop is not None else Cancel()
    view = memoryview(data)
    while view:
        piece = bytes(view[:_BUFFER])
        # 受け皿は書き終えるまで持つ（partial が持つ） 先に捨てると OS が消えた所を読む
        buffer = ctypes.create_string_buffer(piece, len(piece))
        sent = _client_io(handle, partial(_WriteFile, handle, buffer, len(piece), None), stop)
        view = view[sent:]


def _client_read(handle: int, size: int, stop: Cancel | None = None) -> bytes:
    stop = stop if stop is not None else Cancel()
    chunks = bytearray()
    while len(chunks) < size:
        want = min(size - len(chunks), _BUFFER)
        buffer = ctypes.create_string_buffer(want)
        got = _client_io(handle, partial(_ReadFile, handle, buffer, want, None), stop)
        chunks += buffer.raw[:got]
    return bytes(chunks)
