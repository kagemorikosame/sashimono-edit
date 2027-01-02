"""PyOpenGL が「今のコンテキスト」を尋ねる先を、Linux で Qt にそろえる（#688）

PyOpenGL は頂点の並びを渡す所などで今のコンテキストを尋ね、答えが無ければ例外にする
尋ねる先は環境変数（``XDG_SESSION_TYPE`` など）から GLX か EGL のどちらかに決め打つが、Qt が
どちらで作るかは別の決まり（選んだ画面の土台）による Wayland の机で X11 の土台を使う
（GNOME や ``QT_QPA_PLATFORM=xcb``）と食い違い、コンテキストはあるのに「無い」と言われて
1 枚も描けない コンテキストを作るのは必ず Qt なので、Qt に尋ねればどの組み合わせでも合う

GL の関数そのものは、どちらの道（``glXGetProcAddress`` ``eglGetProcAddress``）から引いても
libglvnd が今のコンテキストへ振り分けるので、直すのは尋ねる先だけでよい
Windows と macOS は道が 1 つしか無いので触らない
"""

from __future__ import annotations

import sys

from OpenGL import platform as gl_platform
from PySide6.QtGui import QOpenGLContext

__all__ = ["follow_qt_context", "qt_current_context"]


def qt_current_context() -> int | None:
    """Qt が今のスレッドで current にしているコンテキストの番号（C++ の場所） 無ければ ``None``"""
    # 使う所で読む 頭で読むと、Qt の欠けた配布版で自己診断がここで止まる（context.py と同じ）
    import shiboken6

    context = QOpenGLContext.currentContext()
    if context is None:
        return None
    return int(shiboken6.getCppPointer(context)[0])


def follow_qt_context(*, active: bool | None = None) -> None:
    """PyOpenGL の尋ねる先を Qt に替える 何度呼んでもよい"""
    if active is None:
        active = sys.platform.startswith("linux")
    if not active:
        return
    for holder in (gl_platform, gl_platform.PLATFORM):
        for name in ("GetCurrentContext", "CurrentContextIsValid"):
            setattr(holder, name, qt_current_context)
