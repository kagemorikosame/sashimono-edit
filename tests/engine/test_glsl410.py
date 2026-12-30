"""HLSL の書き方の揺れを、組んで描いた値まで見る（#678 #680 の審査）

求める OpenGL を 4.1 に下げたとき、4.30 で通っていた書き方を 4.10 の形へ直す 直し方が文字の並びを
当てにしていて、``c .xxxx`` のように空白が入るだけで台本が描けなくなった 値は 4.30 で組んでいた版
（求める版を下げる前）で同じ本文を描いた物で、直しても絵が変わらない事を見る
"""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
import pytest
from OpenGL import GL

from sashimono.compat.aviutl.glsl410 import plain_glsl
from sashimono.compat.aviutl.hlsl import translate_pixel_shader
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import (
    FULL_RECT,
    VERTEX_SHADER,
    Framebuffer,
    Program,
    ScreenQuad,
)

#: 名前: (関数の外に書く行, 入口の本文, 描いた値) 定数は a = 0.5、b = (0.25, 0.75)
BODIES: dict[str, tuple[str, str, tuple[float, float, float, float]]] = {
    "c .xxxx": ("", "float4 c=float4(a,b,1); return c .xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "c. xxxx": ("", "float4 c=float4(a,b,1); return c. xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "c 改行 .xxxx": ("", "float4 c=float4(a,b,1); return c\n  .\n xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "c .x .xxxx": ("", "float4 c=float4(a,b,1); return c .x .xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "values [0].xxxx": (
        "",
        "float values[2]={a,1.0}; return values [0].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "values[0] .xxxx": (
        "",
        "float values[2]={a,1.0}; return values[0] .xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "f (x) [0] .xxxx": (
        "float2 pair(float v) { return float2(v, 1.0); }",
        "return pair (a) [0] .xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "(a + b) .xxx": ("", "return float4((a + b.x) .xxx,1);", (0.75, 0.75, 0.75, 1.0)),
    "コメントが挟まる": (
        "",
        "float4 c=float4(a,b,1); return c /* 色 */ . /* 全部 */ xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "行コメント": ("", "float4 c=float4(a,b,1); return c // 色\n .xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "return (a) .xxx": (
        "float3 three(float v) { return (v) .xxx; }",
        "return float4(three(a),1);",
        (0.5, 0.5, 0.5, 1.0),
    ),
    "return(a).xxxx": ("", "return(a).xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "0.5 .xxxx": ("", "return 0.5 .xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "0.5.xxxx": ("", "return 0.5.xxxx;", (1.0, 1.0, 1.0, 0.5)),
    ".5.xxxx": ("", "return .5.xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "0.5f.xxxx": ("", "return 0.5f.xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "1..xxxx": ("", "return 1..xxxx*a;", (1.0, 1.0, 1.0, 0.5)),
    "1.xxxx": ("", "return 1.xxxx;", (1.0, 1.0, 1.0, 1.0)),
    "1 .xxxx": ("", "return 1 .xxxx*a;", (1.0, 1.0, 1.0, 0.5)),
    "1 .xxxx だけ": ("", "return 1 .xxxx;", (1.0, 1.0, 1.0, 1.0)),
    "int4 k = 1 .xxxx": ("", "int4 k = 1 .xxxx; return float4(k)*a;", (1.0, 1.0, 1.0, 0.5)),
    "(1).xxxx": ("", "return (1).xxxx*a;", (1.0, 1.0, 1.0, 0.5)),
    "5e-1.xxxx": ("", "return 5e-1.xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "重ね a.xxx.xx": ("", "return float4(a.xxx.xx, b);", (0.6667, 0.6667, 0.3333, 0.75)),
    "入れ子": ("", "return ((a.xx + b).xxx .x) .xxxx;", (1.0, 1.0, 1.0, 0.75)),
    "-a.xxx": ("", "return float4(1 - a.xxx, 1);", (0.5, 0.5, 0.5, 1.0)),
    "a.rrrr": ("", "return a .rrrr;", (1.0, 1.0, 1.0, 0.5)),
    "三項": ("", "return a > 0.5 ? a.xxxx : b.xxxx;", (1.0, 1.0, 1.0, 0.25)),
    "tex": ("", "return a.xxxx * saturate (b) .xxxx;", (1.0, 1.0, 1.0, 0.125)),
    "波かっこ 空白": ("", "float2 w  =  { a , 1.0 } ; return float4(w,0,1);", (0.5, 1.0, 0.0, 1.0)),
    "波かっこ 改行": (
        "",
        "float w\n[ 2 ]\n=\n{\n a,\n 1.0\n};\nreturn w[0].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "波かっこ 終わりの ,": ("", "float w[2] = {a, 1.0,}; return w[0].xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "波かっこ 長さ無し": ("", "float w[] = {a, 1.0}; return w[0].xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "波かっこ 宣言 2 つ": (
        "",
        "float w[2] = {a, 1.0}, v[2] = {b.x, b.y}; return float4(w[0], v[0], v[1], 1);",
        (0.5, 0.25, 0.75, 1.0),
    ),
    "波かっこ 2 つ目だけ": (
        "",
        "float s = a, w[2] = {b.x, 1.0}; return float4(s, w[0], w[1], 1);",
        (0.5, 0.25, 1.0, 1.0),
    ),
    "入れ子の波かっこ": (
        "",
        "float2 w[2] = {{a, 1.0}, {b.x, b.y}}; return float4(w[0], w[1]);",
        (0.6667, 1.0, 0.3333, 0.75),
    ),
    "入れ子と ,": (
        "",
        "float2 w[2] = { {a, 1.0,}, {b.x, b.y}, }; return float4(w[0], w[1]);",
        (0.6667, 1.0, 0.3333, 0.75),
    ),
    "整数の値の波かっこ": (
        "",
        "float w[2] = {1, 0}; return float4(w[0]*a, w[1], 0, 1);",
        (0.5, 0.0, 0.0, 1.0),
    ),
    "波かっこの中の繰り返し": (
        "",
        "float2 w[2] = {a.xx, b .xx}; return float4(w[0], w[1]);",
        (1.0, 1.0, 1.0, 0.25),
    ),
    "配列の配列": (
        "",
        "float w[2][2] = {{a, 1.0}, {b.x, b.y}}; return float4(w[0][0], w[0][1], w[1][0], 1);",
        (0.5, 1.0, 0.25, 1.0),
    ),
    "const float": ("", "const float q = a * 2.0; return q .xxxx * 0.5;", (1.0, 1.0, 1.0, 0.5)),
    "const 宣言 2 つ": (
        "",
        "const float p = 0.5, q = a * 2.0; return float4(p, q, p, 1);",
        (0.5, 1.0, 0.5, 1.0),
    ),
    "const 改行": ("", "const\n float3\n q = a.xxx; return float4(q, 1);", (0.5, 0.5, 0.5, 1.0)),
    "const float から配列の長さ": (
        "",
        "const float s = 2.0; const int n = int(s); "
        "float w[n]; w[0] = a; w[1] = 1.0; return w[0].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "const int の長さ": (
        "",
        "const int n = 2; float w[n] = {a, 1.0}; return w[0].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "const int 計算した値": (
        "",
        "const int i = int(a * 2.0); return float4(i,i,i,2)*0.5;",
        (0.5, 0.5, 0.5, 1.0),
    ),
    "const int で添え字": (
        "",
        "float w[2] = {a, 1.0}; const int i = int(b.y); return w[i].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "const int3 繰り返し": (
        "",
        "const int3 k = int(a*2.0).xxx; return float4(k, 2)*0.5;",
        (0.5, 0.5, 0.5, 1.0),
    ),
    "大域の const": (
        "const float3 K = float3(1.0, 0.5, 0.25);",
        "return float4(K * a, 1);",
        (0.5, 0.25, 0.125, 1.0),
    ),
    "大域の const の波かっこ": (
        "const float3 KB = {1.0, 0.5, 0.25};",
        "return float4(KB * a, 1);",
        (0.5, 0.25, 0.125, 1.0),
    ),
    "大域の const の繰り返し": (
        "const float3 KX = 0.5 .xxx;",
        "return float4(KX * a, 1);",
        (0.25, 0.25, 0.25, 1.0),
    ),
    "大域の配列": (
        "const float KA[2] = {1.0, 0.5};",
        "return KA[1].xxxx * a;",
        (1.0, 1.0, 1.0, 0.25),
    ),
    "マクロ": ("#define HALF 0.5", "return HALF.xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "マクロの中 (v).xxxx": ("#define SPLAT(v) (v).xxxx", "return SPLAT(a);", (1.0, 1.0, 1.0, 0.5)),
    "マクロの中 v.xxxx": ("#define RAW(v) v.xxxx", "return RAW(a);", (1.0, 1.0, 1.0, 0.5)),
    "式のマクロ": ("#define SUM b.y+a", "float4 q = SUM.xxxx; return q;", (1.0, 1.0, 1.0, 1.0)),
    "マクロ .xxxx": ("#define ALL .xxxx", "return a ALL;", (1.0, 1.0, 1.0, 0.5)),
    "行の続き": ("#define LONG(v) \\\n    ((v) .xxxx)", "return LONG(a);", (1.0, 1.0, 1.0, 0.5)),
    "return 整数": (
        "float one(float v) { return 1; }",
        "return one(a).xxxx * a;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "switch": (
        "",
        "const int k = 1; switch (int(a*2.0)) { case k: return a.xxxx; } return b.xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "const の成分から配列の長さ": (
        "",
        "const int2 n = int2(2, 2).xx; float w[n.x]; "
        "w[0] = a; w[1] = 1.0; return w[1] .xxxx * w[0];",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "名前の一部が const と同じ": (
        "",
        "float k = a; const float kk = k * 2.0; float w[2] = {kk, k}; return w[0].xxxx * w[1];",
        (1.0, 1.0, 1.0, 0.5),
    ),
}

#: 拡張が要る書き方 4.10 に無い（配列の配列）か、包むと値が変わりうる（まとまっていないマクロ）
#: ので残す
EXTENSION_ONLY = {"マクロ .xxxx", "マクロの中 v.xxxx", "式のマクロ", "配列の配列"}


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _source(name: str) -> tuple[str, int]:
    outside, body, _ = BODIES[name]
    shader = translate_pixel_shader(
        "cbuffer c0 : register(b0) { float a; float2 b; };\n"
        f"{outside}\nfloat4 main(float4 pos : SV_Position) : SV_Target {{ {body} }}\n",
        "main",
    )
    return shader.source, shader.constants


def _without_extensions(source: str) -> str:
    return "\n".join(line for line in source.splitlines() if not line.startswith("#extension"))


def _drawn(context: OffscreenGLContext, source: str, constants: int) -> list[float]:
    with context:
        quad = ScreenQuad()
        target = Framebuffer(4, 4, internal_format=GL.GL_RGBA32F)
        program = Program(VERTEX_SHADER, source)
        try:
            target.bind(clear=(0.0, 0.0, 0.0, 0.0))
            GL.glDisable(GL.GL_BLEND)
            program.use()
            program.place(FULL_RECT, target.viewport)
            values = np.array([0.5, 0.25, 0.75, 0.0][:constants], np.float32)
            GL.glUniform1fv(program.location("u_constants"), constants, values)
            quad.draw()
            raw = GL.glReadPixels(1, 1, 1, 1, GL.GL_RGBA, GL.GL_FLOAT)
            return [float(value) for value in np.frombuffer(raw, np.float32)]
        finally:
            program.release()
            target.release()
            quad.release()


@pytest.mark.parametrize("name", [name for name in BODIES if name not in EXTENSION_ONLY])
def test_a_script_draws_the_same_without_the_extensions(gl: OffscreenGLContext, name: str) -> None:
    # 拡張の無い macOS で台本が描けない・値が変わる Windows では拡張が通してしまうので、
    # 拡張の行を外しても見る
    source, constants = _source(name)
    expected = pytest.approx(BODIES[name][2], abs=1e-3)
    assert _drawn(gl, _without_extensions(source), constants) == expected
    assert _drawn(gl, source, constants) == expected


@pytest.mark.parametrize("name", sorted(EXTENSION_ONLY))
def test_what_cannot_be_rewritten_is_left_to_the_extensions(
    gl: OffscreenGLContext, name: str
) -> None:
    # 直せない書き方を断ったり崩したりすると、前の版で描けていた台本が Windows でも消える
    with gl:
        count = GL.glGetIntegerv(GL.GL_NUM_EXTENSIONS)
        known = {bytes(GL.glGetStringi(GL.GL_EXTENSIONS, index)) for index in range(count)}
    if not {b"GL_ARB_shading_language_420pack", b"GL_ARB_arrays_of_arrays"} <= known:
        pytest.skip("4.20 からの書き方を許す拡張が無い")
    assert _drawn(gl, *_source(name)) == pytest.approx(BODIES[name][2], abs=1e-3)


@pytest.mark.parametrize(
    "body",
    [
        "return .xxxx;",
        "vec4 f() { return (a.xxxx; }",
        "vec4 f() { float w[2] = {1.0, 2.0; }",
        "vec4 f() { return a].xx; }",
        "#define OPEN (\nvec4 f() { return OPEN a).xxxx; }",
    ],
)
def test_what_cannot_be_read_is_left_as_it_is(body: str) -> None:
    # 読めない所で例外を出すと、GLSL の誤りの理由が残らず、拡張のある機械で通る物まで断る
    assert plain_glsl(body) == ("", body)
