"""外の AI の通り道（Rust の ``native/src/ipc/`` #611）の薄い包み

Windows は名前付きパイプ、Linux と macOS は Unix ドメインソケット 守り（今のユーザーだけ・
横取りを断る・相手の持ち主を確かめる・別の PC を断る）は Rust の側にあり、ここでは持たない
1 通の形と上限、受け口の席や世代は :mod:`sashimono.external.pipe` が決める

拡張は呼んだ時に初めて読む（:mod:`sashimono.native` の約束） ``--mcp`` の子は道具を使うたびに
起こされうるので、読み込みは通り道を使う時だけにする

例外は OS の物で返す 受け口が無い ``FileNotFoundError`` 権限で断られた・置き場や相手が今の
ユーザーの物でない ``PermissionError`` 同じ名前が先にある ``FileExistsError`` 上限の時間を
過ぎた ``TimeoutError`` ほかの失敗 ``OSError``
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sashimono.native import _loading

if TYPE_CHECKING:
    from sashimono.native._ext import IpcConnection, IpcEvent, IpcListener

__all__ = [
    "canonical_user",
    "connect",
    "current_user",
    "endpoint",
    "endpoints",
    "event",
    "listen",
    "wait_milliseconds",
]


def event() -> IpcEvent:
    """止める・取り消す合図 読み書きと一緒に待てる"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.IpcEvent()


def listen(name: str) -> IpcListener:
    """``name`` の受け口を作る 同じ名前が先にあれば ``FileExistsError``"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.IpcListener(name)


def connect(name: str, timeout: float) -> IpcConnection:
    """``name`` の受け口へ繋ぐ 満員なら ``timeout`` 秒まで空きを待つ"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.ipc_connect(name, timeout)


def endpoint(tag: str | None = None) -> str:
    """今のユーザーの受け口の名前 ``tag`` を渡すと同じ置き場の別の名前（試験が使う）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.ipc_name(tag)


def endpoints() -> list[str]:
    """``--mcp`` の側が繋ぎに行く名前 先頭が既定の名前で、続くのはアプリが環境によって選びうる
    ほかの置き場（Linux でアプリと子の ``XDG_RUNTIME_DIR`` が食い違ったときの systemd の
    ``/run/user/<uid>`` と ``/tmp`` の置き場） ソケットの名前を作れない置き場は飛ばす
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.ipc_endpoints()


def current_user() -> str:
    """今のユーザー Windows は SID Unix は uid"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.ipc_current_user()


def canonical_user(text: str) -> str:
    """ユーザーの書き方をそろえる（Windows の SDDL の別名を ``S-1-5-…`` へ直す）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.ipc_canonical_user(text)


def wait_milliseconds(timeout: float | None) -> int:
    """上限の秒を OS の待つ関数へ渡すミリ秒へ直した値（試験が切り上げを確かめる）

    正の端数は切り上げ、0 は 0（待たずに見る） ``None`` は限り無く待つ印（Windows は
    ``INFINITE`` の 0xFFFFFFFF Unix は -1）
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.ipc_wait_milliseconds(timeout)
