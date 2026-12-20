"""obj.pixelshader を GPU で走らせる係（#593）"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest
from OpenGL import GL

from sashimono.compat.aviutl.hlsl import translate_pixel_shader
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render.script_shader import ScriptShaderRunner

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
