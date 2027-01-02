"""macOS の CI で使い回すプログラム（tests/program_pool.py #687）が、組んだばかりの物と同じこと

使うのは macOS の仮の機械だけだが、状態が残る誤りは、そこで描く試験を間違って通すか落とす
どの OpenGL でも同じように働くので、ここで確かめる
"""

from __future__ import annotations

import gc
from collections.abc import Iterator

import numpy as np
import pytest
from OpenGL import GL

from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import Program
from tests.program_pool import ProgramPool

VERTEX = """
uniform mat3 u_transform;
uniform vec4 u_rect;
void main() { gl_Position = vec4((u_transform * vec3(u_rect.xy, 1.0)).xy, 0.0, 1.0); }
"""
FRAGMENT = """
uniform float u_amount;
uniform vec2 u_list[3];
uniform ivec2 u_size;
uniform uint u_seed;
uniform bool u_on;
uniform mat4 u_view;
uniform sampler2D u_texture;
out vec4 frag_color;
void main() {
    vec4 seen = texture(u_texture, u_list[0] + u_list[1] + u_list[2] + vec2(u_size));
    frag_color = u_view * seen * u_amount * float(u_seed) * (u_on ? 1.0 : 0.5);
}
"""


@pytest.fixture
def context() -> Iterator[OffscreenGLContext]:
    try:
        made = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield made
    made.release()


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> ProgramPool:
    made = ProgramPool()
    monkeypatch.setattr(Program, "__init__", lambda self, *a, **k: made.build(self, *a, **k))
    monkeypatch.setattr(Program, "release", lambda self: made.release(self))
    return made


def _values(program: Program) -> dict[str, list[float]]:
    """GL が持っている uniform の値を全部読む"""
    found: dict[str, list[float]] = {}
    for index in range(int(GL.glGetProgramiv(program.handle, GL.GL_ACTIVE_UNIFORMS))):
        raw, size, _kind = GL.glGetActiveUniform(program.handle, index)
        name = raw.decode() if isinstance(raw, bytes) else str(raw)
        for at in range(int(size)):
            each = name.replace("[0]", f"[{at}]")
            values = np.zeros(16, np.float32)
            location = GL.glGetUniformLocation(program.handle, each)
            GL.glGetUniformfv(program.handle, location, values)
            found[each] = values.tolist()
    return found


@pytest.mark.usefixtures("pool")
def test_a_reused_program_starts_as_a_new_one(context: OffscreenGLContext) -> None:
    """前の持ち主の値が残ると、値を入れ忘れたエフェクトが macOS の CI でだけ正しく描けて見える"""
    with context:
        first = Program(VERTEX, FRAGMENT)
        fresh = _values(first)
        handle = first.handle
        first.set_float("u_amount", 3.0)
        first.set_vec4("u_rect", (1.0, 2.0, 3.0, 4.0))
        first.set_bool("u_on", True)
        first.set_int("u_texture", 5)
        first.set_mat3("u_transform", (2.0, 0.0, 1.0, 0.0, 2.0, 1.0, 0.0, 0.0, 1.0))
        GL.glUniform2fv(first.location("u_list"), 3, np.ones(6, np.float32))
        GL.glUniform2i(first.location("u_size"), 7, 8)
        GL.glUniform1ui(first.location("u_seed"), 9)
        GL.glUniformMatrix4fv(first.location("u_view"), 1, GL.GL_FALSE, np.ones(16, np.float32))
        used = _values(first)
        assert all(used[name] != fresh[name] for name in fresh), "値を入れていない uniform がある"
        first.release()
        again = Program(VERTEX, FRAGMENT)
        assert again.handle == handle
        assert _values(again) == fresh
        # 前の値の控えが残ると、同じ値を入れる呼び出しが省かれて 0 のまま描く
        again.set_float("u_amount", 3.0)
        assert _values(again)["u_amount"][0] == 3.0
        again.release()


@pytest.mark.usefixtures("pool")
def test_two_programs_in_use_are_never_the_same(context: OffscreenGLContext) -> None:
    """同時に使う 2 つが同じ物だと、片方のレンダラの値でもう片方が描く 捨てた物に触れても
    次の持ち主を壊さない
    """
    with context:
        first, second = Program(VERTEX, FRAGMENT), Program(VERTEX, FRAGMENT)
        assert first.handle != second.handle
        first.release()
        third = Program(VERTEX, FRAGMENT)
        first.release()
        fourth = Program(VERTEX, FRAGMENT)
        assert len({second.handle, third.handle, fourth.handle}) == 3
        assert Program(VERTEX, FRAGMENT + "// 違う本文\n").handle not in (third.handle, 0)


@pytest.mark.usefixtures("pool")
def test_a_program_does_not_cross_contexts(context: OffscreenGLContext) -> None:
    """別のコンテキストの番号を渡すと、無いプログラムか、関係の無いプログラムで描く"""
    with context:
        Program(VERTEX, FRAGMENT).release()
    other = OffscreenGLContext()
    try:
        with other:
            made = Program(VERTEX, FRAGMENT)
            assert GL.glIsProgram(made.handle)
            assert GL.glGetProgramiv(made.handle, GL.GL_LINK_STATUS)
            assert _values(made)["u_amount"][0] == 0.0
    finally:
        other.release()


def test_a_discarded_context_leaves_nothing_behind(
    context: OffscreenGLContext, pool: ProgramPool
) -> None:
    """捨てたコンテキストの控えが残ると、CI の途中でメモリが増え続ける"""
    with context:
        Program(VERTEX, FRAGMENT).release()
    other = OffscreenGLContext()
    with other:
        Program(VERTEX, FRAGMENT).release()
    assert len(pool._idle) == 2
    other.release()
    del other
    gc.collect()
    assert len(pool._idle) == 1
