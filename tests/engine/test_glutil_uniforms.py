"""シェーダへ同じ値を入れ直さない所（#593）

エフェクトの 1 パスは 30 を越える uniform を入れ直し、ほとんどは前のパスと同じ値
PyOpenGL は呼び出しごとに誤りを確かめるので、省かないと本体の 図形で隠す(シーンチェンジ) の
1 コマが倍近く掛かる 省きすぎると、値を変えたのにシェーダが古い値で描く
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest
from OpenGL import GL

from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import VERTEX_SHADER, Program

FRAGMENT = """#version 430 core
in vec2 v_uv;
out vec4 frag_color;
uniform float u_amount;
uniform vec4 u_tint;
void main() {
    frag_color = u_tint * u_amount;
}
"""


@pytest.fixture
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    with context:
        yield context
    context.release()


def _counting(monkeypatch: pytest.MonkeyPatch, name: str) -> list[Any]:
    """``GL`` の関数を呼んだ回数を数える 呼び出し自体は本物へ渡す"""
    calls: list[Any] = []
    real = getattr(GL, name)

    def wrapper(*args: Any) -> Any:
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(GL, name, wrapper)
    return calls


def _value(program: Program, name: str, size: int) -> list[float]:
    out = np.zeros(size, dtype=np.float32)
    GL.glGetUniformfv(program.handle, program.location(name), out)
    return [float(v) for v in out]


class TestUniformCache:
    def test_the_same_value_is_not_sent_twice(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 省けないと、エフェクトの 1 パスごとに 30 余りの GL の呼び出しが戻って重くなる
        del gl
        program = Program(VERTEX_SHADER, FRAGMENT)
        program.use()
        floats = _counting(monkeypatch, "glUniform1f")
        vectors = _counting(monkeypatch, "glUniform4f")
        program.set_float("u_amount", 0.5)
        program.set_float("u_amount", 0.5)
        program.set_vec4("u_tint", (1.0, 0.0, 0.0, 1.0))
        program.set_vec4("u_tint", (1.0, 0.0, 0.0, 1.0))
        assert len(floats) == 1
        assert len(vectors) == 1
        program.release()

    def test_a_changed_value_reaches_the_shader(self, gl: OffscreenGLContext) -> None:
        # 覚えた値と比べ損ねると、変えた値が届かずに前の値のまま描く
        del gl
        program = Program(VERTEX_SHADER, FRAGMENT)
        program.use()
        program.set_float("u_amount", 0.5)
        program.set_float("u_amount", 0.25)
        program.set_vec4("u_tint", (1.0, 0.0, 0.0, 1.0))
        program.set_vec4("u_tint", (0.0, 1.0, 0.0, 1.0))
        assert _value(program, "u_amount", 1) == [0.25]
        assert _value(program, "u_tint", 4) == [0.0, 1.0, 0.0, 1.0]
        program.release()

    def test_each_program_keeps_its_own_values(self, gl: OffscreenGLContext) -> None:
        # uniform の値はプログラムごとに GL が持つ 片方へ入れた値で、もう片方を省いてはならない
        del gl
        first = Program(VERTEX_SHADER, FRAGMENT)
        second = Program(VERTEX_SHADER, FRAGMENT)
        first.use()
        first.set_float("u_amount", 0.75)
        second.use()
        second.set_float("u_amount", 0.75)
        assert _value(second, "u_amount", 1) == [0.75]
        first.release()
        second.release()
