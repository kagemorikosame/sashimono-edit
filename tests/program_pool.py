"""macOS の CI の描き手でだけ、捨てたシェーダのプログラムを次のレンダラで使い回す（#687）

macOS の仮の機械のソフトウェアの描き手は、組んだプログラムを初めて描く時に、CPU の命令へ作り直す
8x8 の絵を 1 枚重ねるだけで 2 秒近く、プレビューの 1 コマで数秒かかる 試験はレンダラを 5,000 回ほど
作り直すので、macOS の CI の時間のほとんどがこの作り直しになっていた 組むのと繋ぐのは速い

捨てる時に消さずに預かり、同じ本文の物を頼まれたら渡す 渡す前に uniform を全部 0 へ戻すので、
組んだばかりの物と同じ状態から始まる 同時に使う物どうしで同じプログラムを持つことは無い
アプリは変えない ほかの描き手（Linux の CI と本物の GPU）では、毎回組む今の形のまま走る
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from typing import Any

import numpy as np
from OpenGL import GL
from PySide6.QtGui import QOpenGLContext

from sashimono.engine.gl_format import SHADER_VERSION_LINE
from sashimono.engine.gpu.glutil import IDENTITY, Program
from tests.platform_skips import APPLE_SOFTWARE_RENDERER

__all__ = ["ProgramPool", "install"]

#: 預かる所の鍵 コンテキストの番号・頂点の本文・断片の本文・版の行
Key = tuple[int, str, str, str]

#: 行列の uniform を入れる GL の呼び出しと、数の個数
_MATRICES: dict[int, tuple[Callable[..., None], int]] = {
    int(GL.GL_FLOAT_MAT2): (GL.glUniformMatrix2fv, 4),
    int(GL.GL_FLOAT_MAT3): (GL.glUniformMatrix3fv, 9),
    int(GL.GL_FLOAT_MAT4): (GL.glUniformMatrix4fv, 16),
}
_FLOATS: dict[int, tuple[Callable[..., None], int]] = {
    int(GL.GL_FLOAT): (GL.glUniform1fv, 1),
    int(GL.GL_FLOAT_VEC2): (GL.glUniform2fv, 2),
    int(GL.GL_FLOAT_VEC3): (GL.glUniform3fv, 3),
    int(GL.GL_FLOAT_VEC4): (GL.glUniform4fv, 4),
}
_INTS: dict[int, tuple[Callable[..., None], int]] = {
    int(GL.GL_INT_VEC2): (GL.glUniform2iv, 2),
    int(GL.GL_INT_VEC3): (GL.glUniform3iv, 3),
    int(GL.GL_INT_VEC4): (GL.glUniform4iv, 4),
    int(GL.GL_BOOL_VEC2): (GL.glUniform2iv, 2),
    int(GL.GL_BOOL_VEC3): (GL.glUniform3iv, 3),
    int(GL.GL_BOOL_VEC4): (GL.glUniform4iv, 4),
}
_UINTS: dict[int, tuple[Callable[..., None], int]] = {
    int(GL.GL_UNSIGNED_INT): (GL.glUniform1uiv, 1),
    int(GL.GL_UNSIGNED_INT_VEC2): (GL.glUniform2uiv, 2),
    int(GL.GL_UNSIGNED_INT_VEC3): (GL.glUniform3uiv, 3),
    int(GL.GL_UNSIGNED_INT_VEC4): (GL.glUniform4uiv, 4),
}

_PROPERTY = "sashimono_test_context"
_numbers = itertools.count(1)


def _context_number() -> int | None:
    """今のコンテキストの番号 無ければ ``None``

    番号はコンテキストそのものに書いて持たせる Python の側の ``id`` は、壊れたコンテキストの
    番号が次の物に付き、もう無いプログラムを渡してしまう
    """
    context = QOpenGLContext.currentContext()
    if context is None:
        return None
    number = context.property(_PROPERTY)
    if number is None:
        number = next(_numbers)
        context.setProperty(_PROPERTY, number)
    return int(number)


def _zero(handle: int) -> None:
    """使うプログラムの uniform を、組んだばかりの時と同じ 0 へ戻す"""
    for index in range(int(GL.glGetProgramiv(handle, GL.GL_ACTIVE_UNIFORMS))):
        raw, size, kind = GL.glGetActiveUniform(handle, index)
        location = GL.glGetUniformLocation(handle, raw)
        if location < 0:
            continue
        kind, size = int(kind), int(size)
        if kind in _MATRICES:
            put, width = _MATRICES[kind]
            put(location, size, GL.GL_FALSE, np.zeros(size * width, np.float32))
        elif kind in _FLOATS:
            put, width = _FLOATS[kind]
            put(location, size, np.zeros(size * width, np.float32))
        elif kind in _UINTS:
            put, width = _UINTS[kind]
            put(location, size, np.zeros(size * width, np.uint32))
        else:
            # 残りは整数・真偽・絵の読み口（sampler）の 1 つの数
            put, width = _INTS.get(kind, (GL.glUniform1iv, 1))
            put(location, size, np.zeros(size * width, np.int32))


class ProgramPool:
    """捨てたプログラムの預かり所"""

    def __init__(self) -> None:
        self._idle: dict[Key, list[dict[str, Any]]] = {}
        self._build = Program.__init__
        self._delete = Program.release

    def build(
        self,
        program: Program,
        vertex_source: str,
        fragment_source: str,
        *,
        version_line: str = SHADER_VERSION_LINE,
    ) -> None:
        """``Program.__init__`` の代わり 預かった物があれば 0 へ戻して渡し、無ければ組む"""
        number = _context_number()
        key = (number or 0, vertex_source, fragment_source, version_line)
        waiting = self._idle.get(key)
        if number is None or not waiting:
            self._build(program, vertex_source, fragment_source, version_line=version_line)
            program.__dict__["pool_key"] = key
            return
        program.__dict__.update(waiting.pop())
        # 前の持ち主が入れた値の控えを残すと、同じ値を入れ直す呼び出しが省かれ、0 のまま描く
        program._values = {}
        program.use()
        _zero(program.handle)
        program.set_mat3("u_transform", IDENTITY)

    def release(self, program: Program) -> None:
        """``Program.release`` の代わり 消さずに預かる 組んだ所と違うコンテキストなら消す"""
        key = program.__dict__.get("pool_key")
        if not program.handle:
            return
        if key is None or key[0] != _context_number():
            self._delete(program)
            return
        self._idle.setdefault(key, []).append(dict(program.__dict__))
        program.handle = 0


def install() -> None:
    """プログラムを組む所と捨てる所へ挟む その場の描き手が macOS のソフトウェアの物のときだけ効く"""
    pool = ProgramPool()

    def apple() -> bool:
        raw = GL.glGetString(GL.GL_RENDERER) or b""
        return APPLE_SOFTWARE_RENDERER in raw.decode("ascii", "replace").lower()

    def build(program: Program, *args: Any, **kwargs: Any) -> None:
        (pool.build if apple() else pool._build)(program, *args, **kwargs)

    def release(program: Program) -> None:
        # 預かった印の無い物は、pool.release が今までどおり消す
        pool.release(program)

    Program.__init__ = build  # type: ignore[method-assign,assignment]
    Program.release = release  # type: ignore[method-assign,assignment]
