"""macOS の CI でだけ使う ``sin`` の式（:mod:`tests.steady_sin`）が、ふつうの ``sin`` と同じ値か

式が違うと、macOS で走らせた試験が別の絵を見ている事になる macOS を走らせるのは main と夜だけ
なので、どの機械でも確かめる
"""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
import pytest
from OpenGL import GL

from sashimono.compat.aviutl.hlsl import translate_pixel_shader
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import FULL_RECT, VERTEX_SHADER, Framebuffer, Program, ScreenQuad
from tests.steady_sin import steady

WIDTH = 512


@pytest.fixture
def gl() -> Iterator[None]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    with context:
        yield
    context.release()


@pytest.mark.usefixtures("gl")
@pytest.mark.parametrize(("start", "step"), [(-7.0, 0.027), (-900.0, 3.7), (0.0, 1e-4)])
def test_it_is_the_same_wave(start: float, step: float) -> None:
    # 値がずれると、乱数（sin を 4 万倍した端数）で置く粒が、macOS の試験でだけ別の並びになる
    source = steady(
        "out vec4 frag_color;\nuniform float start;\nuniform float step_;\nvoid main() {\n"
        "    float x = start + floor(gl_FragCoord.x) * step_;\n"
        "    frag_color = vec4(sin(x), sin(vec2(x, -x)), sin(vec4(x)).w);\n}\n"
    )
    assert "steady_sin(x)" in source
    program = Program(VERTEX_SHADER, source)
    target = Framebuffer(WIDTH, 1, internal_format=GL.GL_RGBA32F)
    quad = ScreenQuad()
    try:
        target.bind()
        GL.glDisable(GL.GL_BLEND)
        program.use()
        program.set_vec4("u_rect", FULL_RECT)
        program.set_float("start", start)
        program.set_float("step_", step)
        quad.draw()
        raw = GL.glReadPixels(0, 0, WIDTH, 1, GL.GL_RGBA, GL.GL_FLOAT)
    finally:
        program.release()
        target.release()
        quad.release()
    shown = np.frombuffer(raw, np.float32).reshape(WIDTH, 4)
    wave = np.sin(np.float32(start) + np.arange(WIDTH, dtype=np.float32) * np.float32(step))
    # 単精度の x の丸めの分だけ、大きい数ほど外れる
    allowed = 2e-6 + abs(start) * 1e-6
    for column, sign in ((0, 1.0), (1, 1.0), (2, -1.0), (3, 1.0)):
        assert np.abs(shown[:, column] - sign * wave).max() < allowed


@pytest.mark.usefixtures("gl")
def test_a_script_with_extensions_still_builds() -> None:
    # 台本のシェーダは #extension で始まる その前に式を足すと組めない
    hlsl = "float4 main(float4 pos : SV_Position) : SV_Target { return sin(pos).xxxx; }\n"
    source = steady(translate_pixel_shader(hlsl, "main").older[-1])
    assert source.startswith("#extension")
    Program(VERTEX_SHADER, source).release()


def test_a_shader_without_sin_is_untouched() -> None:
    # 名前の終わりが sin の別の関数まで替えると、macOS でだけシェーダが組めない
    source = "void main() { float x = asin(0.5) + my_sin(1.0); }\n"
    assert steady(source) is source
