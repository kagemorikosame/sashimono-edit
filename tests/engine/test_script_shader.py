"""obj.pixelshader を GPU で走らせる係（#593）"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest
from OpenGL import GL

from sashimono.compat.aviutl.hlsl import PixelShader, translate_pixel_shader
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import ShaderError
from sashimono.engine.render.script_shader import ScriptShaderRunner

#: 通らない本文
BROKEN = "void main() { this is not glsl }"

HLSL = (
    "Texture2D a : register(t0);\n"
    "Texture2D b : register(t1);\n"
    "float4 paint(float4 pos : SV_Position) : SV_Target {\n"
    "    return a[int2(pos.xy)] + b[int2(pos.xy)];\n"
    "}\n"
)


@pytest.fixture
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    with context:
        yield context
    context.release()


def test_textures_are_released_when_an_upload_fails(
    gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 2 枚目を上げる所で失敗すると、1 枚目が誰にも消されずに残り、失敗するたびに溜まる
    del gl
    made: list[int] = []
    deleted: list[int] = []
    real_make = GL.glGenTextures
    real_delete = GL.glDeleteTextures

    def make(count: int) -> Any:
        handle = real_make(count)
        made.append(int(handle))
        return handle

    def delete(handles: Any) -> None:
        deleted.extend(int(h) for h in handles)
        real_delete(handles)

    monkeypatch.setattr(GL, "glGenTextures", make)
    monkeypatch.setattr(GL, "glDeleteTextures", delete)
    runner = ScriptShaderRunner()
    shader = translate_pixel_shader(HLSL, "paint")
    good = np.zeros((4, 4, 4), np.uint8)
    broken = np.zeros(5, np.uint8)  # 高さと幅を持たない 上げる所で落ちる
    with pytest.raises(ValueError):
        runner.run(shader, [good, broken], (4, 4), [])
    assert made and sorted(made) == sorted(deleted)
    runner.release()


def test_a_failed_shader_leaves_nothing_and_is_not_built_again(
    gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 通らないシェーダは毎コマ組み直される 先に取った頂点シェーダや失敗した物を残すと、
    # コマごとに GL の物が積もる 同じ物は 2 度目から組まずに断る
    del gl
    made: list[int] = []
    deleted: list[int] = []
    real_create = GL.glCreateShader
    real_delete = GL.glDeleteShader

    def create(kind: int) -> Any:
        handle = real_create(kind)
        made.append(int(handle))
        return handle

    def delete(handle: Any) -> None:
        deleted.append(int(handle))
        real_delete(handle)

    monkeypatch.setattr(GL, "glCreateShader", create)
    monkeypatch.setattr(GL, "glDeleteShader", delete)
    runner = ScriptShaderRunner()
    broken = PixelShader(source=BROKEN, textures=(), constants=0, older=(BROKEN,))
    counts = []
    for _ in range(3):
        with pytest.raises(ShaderError):
            runner.run(broken, [], (4, 4), [])
        counts.append(len(made))
    # 4.30 を受けない機械では、1 度目の組みが頂点シェーダで止まる 数は機械で変わるので、増えない
    # 事を見る
    assert counts[0] > 0
    assert counts == [counts[0]] * 3
    assert sorted(made) == sorted(deleted)
    runner.release()
