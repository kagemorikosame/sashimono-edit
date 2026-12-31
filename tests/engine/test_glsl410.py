"""HLSL の書き方の揺れを、組んで描いた値まで見る（#678 #680 の審査）

求める OpenGL を 4.1 に下げたとき、4.30 で通っていた書き方を 4.10 の形へ直す 直し方が文字の並びを
当てにしていて、``c .xxxx`` のように空白が入るだけで台本が描けなくなった 値は 4.30 で組んでいた版
（求める版を下げる前）で同じ本文を描いた物で、直しても絵が変わらない事を見る

アプリは直す前の本文を 4.30 で組み、組めない時だけ 4.10 の本文を順に試す 直した本文を使うのは
macOS だけだが、手元と CI の Linux でも、どの組み方でも同じ値になるかを見る
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable, Iterator
from dataclasses import replace

import numpy as np
import pytest
from OpenGL import GL

from sashimono.compat.aviutl.glsl410 import plain_glsl
from sashimono.compat.aviutl.hlsl import PixelShader, translate_pixel_shader
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.engine.gl_format import SCRIPT_SHADER_VERSION_LINE, SHADER_VERSION_LINE
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import (
    FULL_RECT,
    VERTEX_SHADER,
    Framebuffer,
    Program,
    ScreenQuad,
    ShaderError,
    placed_fragment,
)
from sashimono.engine.render import script_shader
from sashimono.engine.render.script_shader import (
    ScriptShaderError,
    ScriptShaderRunner,
    script_program,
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
    "return 整数 成分": (
        "float2 pair(float v) { int2 k = int2(1, 2); return k; }",
        "return float4(pair(a) * a, 0, 1);",
        (0.5, 1.0, 0.0, 1.0),
    ),
    "return(整数)": (
        "float one(float v) { if (v > 9) return(2); return 1 ; }",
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
    "字句の途中の改行": ("#define VALUE 0.\\\n5", "return VALUE.xxxx;", (1.0, 1.0, 1.0, 0.5)),
    "大域の初期値が使うマクロ": (
        "const float4 K = float4(0.1, 0.2, 0.3, 0.4);\n#define INNER (K).xxxx\n"
        "#define OUTER INNER\nconst float4 V = OUTER;",
        "return V * 5;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "大域の初期値の波かっこの中": (
        "const float4 K = float4(0.1, 0.2, 0.3, 0.4);\nconst float4 V[1] = {K.xxxx};",
        "return V[0] * 5;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "たどるマクロ": (
        "#define INDIRECT SUM\n#define SUM p + q",
        "float4 p = float4(0.1, 0.2, 0.3, 0.4), q = float4(0.2, 0.3, 0.4, 0.5); "
        "return INDIRECT.xxxx;",
        (0.5, 0.6667, 0.8333, 0.6),
    ),
    "引数をそのまま返すマクロ": (
        "#define SAME(v) v",
        "float4 p = float4(0.1, 0.2, 0.3, 0.4), q = float4(0.2, 0.3, 0.4, 0.5); "
        "return SAME(p + q).xxxx;",
        (0.5, 0.6667, 0.8333, 0.6),
    ),
    "別の関数の同じ名前の const": (
        "float unused(float v) { const int n = int(v); return float(n); }",
        "const int n = 2; const int m = n; float w[m] = {0.5, 1.0}; return w[0].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "const の引数": (
        "float value(const int n) { const int m = n; float w[2] = {0.5, 1.0}; return w[m]; }",
        "return value(0).xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "マクロの長さ": (
        "#define SIZE 2",
        "const int n = SIZE; float w[n] = {0.5, 1.0}; return w[0].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "1 つの宣言に両方": (
        "",
        "const int n = 2, i = int(b.x), j = 1; float w[n] = {0.5, 1.0}; "
        "return float4(w[i], w[j], 0, 1);",
        (0.5, 1.0, 0.0, 1.0),
    ),
    "大域の atan2": (
        "const float ANGLE = atan2(1.0, 1.0);",
        "return (ANGLE * a).xxxx;",
        (1.0, 1.0, 1.0, 0.3927),
    ),
    "配列の長さの atan2": (
        "",
        "const int n = int(atan2(1.0, 0.0) * 1.5); float w[n]; w[0] = a; return w[0].xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "case の三項": (
        "",
        "const int n = 2; const int m = 1; "
        "switch (int(a * 2.0)) { case (false ? n : m): return 0.5.xxxx; } return b.xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "case の括弧の無い三項": (
        "",
        "const int n = 2; const int m = 1; "
        "switch (int(a * 2.0)) { case false ? n : m: return a.xxxx; } return b.xxxx;",
        (1.0, 1.0, 1.0, 0.5),
    ),
    "計算した atan2": ("", "return (atan2(b.y, b.x) * 0.5).xxxx;", (1.0, 1.0, 1.0, 0.6245)),
    "return の , 演算子": (
        "float2 last(float v, float2 w) { return v, w; }",
        "return float4(last(a, b), 0, 1);",
        (0.25, 0.75, 0.0, 1.0),
    ),
    "_spread4 と _atan2 という名前": (
        "float _spread4(float v) { return v * 0.5; }\nfloat _atan2(float y, float x) { return y; }",
        "return (_spread4(a) + _atan2(a, b.x) + atan2(0.0, 1.0)).xxxx;",
        (1.0, 1.0, 1.0, 0.75),
    ),
}

#: 書き換えない書き方 4.10 に無い（配列の配列）か、包むと値が変わりうる（中身がまとまって
#: いないマクロ） macOS では通らず、理由が互換性レポートに残る
LEFT_ALONE = {"マクロ .xxxx", "マクロの中 v.xxxx", "式のマクロ", "配列の配列"}

#: 書き換えない書き方を機械が受けるかを見る、一番小さい本文 試験の対象そのもので見ると、
#: 対象が壊れた時に、受けない機械だと思って飛ばしてしまう
_SWIZZLE_PROBE = "float v = 0.5; frag_color = v.xxxx;"
_ARRAY_PROBE = "float w[1][1] = {{0.5}}; frag_color = vec4(w[0][0]);"
_EXTENSIONS = (
    "#extension GL_ARB_shading_language_420pack : enable\n"
    "#extension GL_ARB_arrays_of_arrays : enable\n"
)


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _shader(name: str) -> PixelShader:
    outside, body, _ = BODIES[name]
    return translate_pixel_shader(
        "cbuffer c0 : register(b0) { float a; float2 b; };\n"
        f"{outside}\nfloat4 main(float4 pos : SV_Position) : SV_Target {{ {body} }}\n",
        "main",
    )


def _without_extensions(source: str) -> str:
    return "\n".join(line for line in source.splitlines() if not line.startswith("#extension"))


def _drawn(
    context: OffscreenGLContext, build: Callable[[], Program], constants: int
) -> list[float]:
    # 組めない本文を順に試すので、組む所も後片付けの中に入れる 外に置くと試すたびに残る
    with context, contextlib.ExitStack() as held:
        quad = ScreenQuad()
        held.callback(quad.release)
        target = Framebuffer(4, 4, internal_format=GL.GL_RGBA32F)
        held.callback(target.release)
        program = build()
        held.callback(program.release)
        target.bind(clear=(0.0, 0.0, 0.0, 0.0))
        GL.glDisable(GL.GL_BLEND)
        program.use()
        program.place(FULL_RECT, target.viewport)
        values = np.array([0.5, 0.25, 0.75, 0.0][:constants], np.float32)
        GL.glUniform1fv(program.location("u_constants"), constants, values)
        quad.draw()
        raw = GL.glReadPixels(1, 1, 1, 1, GL.GL_RGBA, GL.GL_FLOAT)
        return [float(value) for value in np.frombuffer(raw, np.float32)]


def _older(source: str) -> Callable[[], Program]:
    return functools.partial(Program, VERTEX_SHADER, placed_fragment(source))


def _first_that_builds(context: OffscreenGLContext, shader: PixelShader) -> list[float] | None:
    """拡張の無い 4.1 の機械（macOS）が描く値 4.10 の本文を順に試す どれも組めなければ ``None``"""
    for text in shader.older:
        try:
            return _drawn(context, _older(_without_extensions(text)), shader.constants)
        except ShaderError:
            continue
    return None


@pytest.mark.parametrize("name", BODIES)
def test_a_script_draws_as_it_did_before_the_required_version_was_lowered(
    gl: OffscreenGLContext, name: str
) -> None:
    # 下限を 4.1 へ下げただけで、今まで描けていた台本が消えるか、違う絵になる
    shader = _shader(name)
    if name in LEFT_ALONE and not _accepts(gl, name, older_only=False):
        pytest.skip("GLSL 4.30 も、4.20 からの書き方を許す拡張も無い")
    build = functools.partial(script_program, shader)
    assert _drawn(gl, build, shader.constants) == pytest.approx(BODIES[name][2], abs=1e-3)


def _accepts(context: OffscreenGLContext, name: str, *, older_only: bool) -> bool:
    """この機械が ``name`` に要る書き方を受けるか ``older_only`` は拡張の無い 4.10 だけで見る"""
    probe = _ARRAY_PROBE if name == "配列の配列" else _SWIZZLE_PROBE
    text = f"out vec4 frag_color;\nvoid main() {{ {probe} }}\n"
    ways = [(text, SHADER_VERSION_LINE)]
    if not older_only:
        ways += [(text, SCRIPT_SHADER_VERSION_LINE), (_EXTENSIONS + text, SHADER_VERSION_LINE)]
    with context:
        for source, version_line in ways:
            try:
                Program(VERTEX_SHADER, source, version_line=version_line).release()
            except ShaderError:
                continue
            return True
    return False


@pytest.mark.parametrize("name", [name for name in BODIES if name not in LEFT_ALONE])
def test_a_machine_with_only_the_required_version_draws_the_same(
    gl: OffscreenGLContext, name: str
) -> None:
    # macOS で台本が描けないか、値が変わる 書き換えた本文（最後の物）だけでも見る
    shader = _shader(name)
    expected = pytest.approx(BODIES[name][2], abs=1e-3)
    assert _first_that_builds(gl, shader) == expected
    rewritten = shader.older[-1]
    assert _drawn(gl, _older(_without_extensions(rewritten)), shader.constants) == expected


@pytest.mark.parametrize("name", sorted(LEFT_ALONE))
def test_what_cannot_be_rewritten_is_left_and_not_drawn_wrong(
    gl: OffscreenGLContext, name: str
) -> None:
    # 決められない物を包むと、組めて違う絵が黙って出る 組めないか、正しい値かのどちらか
    drawn = _first_that_builds(gl, _shader(name))
    if drawn is None:
        # 書き方を受ける機械でまで組めないなら、受けないからではなく本文が壊れている
        assert not _accepts(gl, name, older_only=True)
    else:
        assert drawn == pytest.approx(BODIES[name][2], abs=1e-3)


@pytest.mark.parametrize(
    ("y", "x", "angle"),
    [
        ("b.x * 1e-32", "a - 0.5", 1.0),
        ("b.x * -1e-32", "a - 0.5", -1.0),
        ("a", "-(a - 0.5)", 1.0),
        ("a - 0.5", "a - 0.5", 0.0),
        ("a - 0.5", "a", 0.0),
        ("a", "a", 0.5),
        ("float2(a, b.x * 1e-32)", "float2(a - 0.5, a - 0.5)", 1.0),
    ],
)
def test_the_angle_on_the_axis_does_not_depend_on_the_size(
    gl: OffscreenGLContext, y: str, x: str, angle: float
) -> None:
    # x が 0 の時に小さい数を代わりに渡すと、y がもっと小さい時に角が 0 へ倒れ、違う絵が黙って出る
    # 角 -π/2..π/2 を 0.25..0.75 の明るさにして読む
    last = ".y" if y.startswith("float2") else ""
    shader = translate_pixel_shader(
        "cbuffer c0 : register(b0) { float a; float2 b; };\n"
        "float4 main(float4 pos : SV_Position) : SV_Target {\n"
        f"  return float4(0, 0, 0, atan2({y}, {x}){last} * 0.15915494 + 0.5);\n}}\n",
        "main",
    )
    corrected = [text for text in shader.older if "_atan2" in text]
    # 差し替えた本文を作らなくなると、下の比べが 1 度も走らずに通ってしまう
    assert corrected
    for text in corrected:
        drawn = _drawn(gl, _older(_without_extensions(text)), shader.constants)
        assert drawn[3] == pytest.approx(0.5 + angle / 4, abs=1e-4)


@pytest.mark.parametrize("refused", [0, 1, 2, 9])
def test_the_older_texts_are_tried_only_after_the_original_is_refused(
    monkeypatch: pytest.MonkeyPatch, refused: int
) -> None:
    # 組めている台本に書き換えた物を使うと、書き換えの穴がそのまま Windows と Linux の後戻りになる
    tried: list[tuple[str, str]] = []

    class Recorded:
        def __init__(
            self, _vertex: str, fragment: str, *, version_line: str = SHADER_VERSION_LINE
        ) -> None:
            tried.append((fragment, version_line))
            if len(tried) <= refused:
                raise ShaderError(f"シェーダのコンパイルに失敗: 警告\nerror {len(tried)}\n本文")

    monkeypatch.setattr(script_shader, "Program", Recorded)
    shader = _shader("return 整数")
    assert len(shader.older) == 2
    expected = [
        (shader.source, "#version 430 core"),
        *((placed_fragment(text), "#version 410 core") for text in shader.older),
    ]
    if refused < len(expected):
        script_program(shader)
    else:
        # 直す手掛かりに、台本の形の理由と 4.10 の理由の両方を残す
        with pytest.raises(ScriptShaderError, match=r"^4\.30 error 1 / 4\.10 error 3$"):
            script_program(shader)
    assert tried == expected[: refused + 1]


def test_the_reason_of_the_older_version_fits_in_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 4.30 の無い機械の 1 つ目の理由は長い版の一覧で、2 つ目が切れると何を直せばよいか分からない
    def refuse(_vertex: str, _fragment: str, *, version_line: str = SHADER_VERSION_LINE) -> None:
        if "430" in version_line:
            raise ShaderError(f"0:1(10): error: GLSL 4.30 is not supported. {'1.10, ' * 40}")
        raise ShaderError("0:27(3): warning: x\n0:33(40): error: `nothing_here' undeclared")

    monkeypatch.setattr(script_shader, "Program", refuse)
    report = CompatibilityReport()
    with pytest.raises(ScriptShaderError) as caught:
        script_program(_shader("return 整数"))
    report.note_missing(f"obj.pixelshader（GLSL が通らない: {caught.value}）")
    (line,) = report.missing
    assert "4.30 is not supported" in line
    assert "4.10 0:33(40): error: `nothing_here' undeclared" in line


def test_the_original_text_is_not_rewritten() -> None:
    # 4.30 で組む本文に手を入れると、組み方を分けた意味が無くなる
    shader = _shader("計算した atan2")
    assert "atan(b.y, b.x) * 0.5).xxxx" in shader.source
    assert "#extension" not in shader.source
    assert "_spread" not in shader.source
    assert "_atan2(b.y, b.x) * 0.5).xxxx" in shader.older[0]
    assert "_spread" not in shader.older[0]


def test_an_unused_resource_does_not_clash_with_the_added_functions(
    gl: OffscreenGLContext,
) -> None:
    # 使っていない資源の名前は本文に残らない 宣言まで見ないと同じ名前の関数を足し、macOS で組めない
    shader = translate_pixel_shader(
        "Texture2D _spread4 : register(t0);\nTexture2D _atan2 : register(t1);\n"
        "cbuffer c0 : register(b0) { float a; float _spread3; };\n"
        "float4 main(float4 pos : SV_Position) : SV_Target {\n"
        "  return float4(a.xxx, 1) * a.xxxx * (atan2(a, a) * 1.2732395);\n}\n",
        "main",
    )
    drawn = _drawn(gl, _older(_without_extensions(shader.older[-2])), shader.constants)
    assert drawn == pytest.approx((0.5, 0.5, 0.5, 0.5), abs=1e-3)


@pytest.mark.parametrize("older", [False, True])
@pytest.mark.parametrize(
    "name", ["u_uv_of_pixel", "_atan2", "_spread4", "u_uv_of_pixel_2", "color"]
)
def test_a_script_may_use_the_names_the_app_adds(
    gl: OffscreenGLContext, name: str, older: bool
) -> None:
    # 足した宣言と同じ名前の資源があると型がぶつかり、前の版で描けていた台本が組めない
    hlsl = (
        f"Texture2D {name} : register(t0);\n"
        "float4 main(float4 pos : SV_Position) : SV_Target {\n"
        f"  return {name}[int2(pos.xy)] * (atan2(1.0, 1.0) * 1.2732395).xxxx;\n}}\n"
    )
    shader = translate_pixel_shader(hlsl, "main")
    if older:
        # 4.30 を断る機械の代わり 組めない本文を先に置く
        shader = replace(shader, source="void main() { refused }")
    image = np.zeros((4, 4, 4), np.uint8)
    image[...] = (10, 120, 240, 255)
    with gl:
        runner = ScriptShaderRunner()
        try:
            drawn = runner.run(shader, [image], (4, 4), [])
        finally:
            runner.release()
    assert np.abs(drawn.astype(int) - image).max() <= 1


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
    assert plain_glsl(body) == body
