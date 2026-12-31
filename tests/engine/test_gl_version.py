"""求める OpenGL（4.1）より新しい書き方が入らないための見張り（#678）

macOS の OpenGL は 4.1 までで、4.2 以降の関数やシェーダの書き方が 1 つ入ると、macOS だけ
映像が出ない PR では macOS を走らせず、手元の Windows の描き手は新しい書き方も黙って通す事が
あるので、GL の無い機械でも走る見張り（書き方を読むだけ）と、実際に組む見張りの両方を置く
"""

from __future__ import annotations

import ast
import functools
import importlib
import logging
import pkgutil
import re
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from OpenGL import GL

import sashimono.effects
import sashimono.engine.gpu
from sashimono.compat.aviutl.hlsl import translate_pixel_shader
from sashimono.core.model import Effect
from sashimono.effects import registry
from sashimono.engine.gl_format import (
    PREFERRED_GL_VERSION,
    REQUIRED_GL_NAME,
    REQUIRED_GL_VERSION,
    SHADER_VERSION_LINE,
    preferred_surface_format,
)
from sashimono.engine.gpu import GLContextError, OffscreenGLContext, glutil
from sashimono.engine.gpu.compositor import Transform
from sashimono.engine.gpu.effects import EffectProcessor
from sashimono.engine.gpu.glutil import (
    FULL_RECT,
    IDENTITY,
    MAPPED_VERTEX_SHADER,
    VERTEX_SHADER,
    Framebuffer,
    Program,
    ScreenQuad,
    ShaderError,
    mapped_fragment,
    placed_fragment,
)

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / "src" / "sashimono"

#: PyOpenGL が関数と定数を分けて持つ版の一覧
GL_VERSIONS = (
    *((1, minor) for minor in range(6)),
    *((2, minor) for minor in range(2)),
    *((3, minor) for minor in range(4)),
    *((4, minor) for minor in range(7)),
)

#: GLSL 4.20 以降の語 求める版で組める物には出てこない
NEWER_GLSL = re.compile(
    r"\bbinding\s*=|\bimage(?:Load|Store|Size|Atomic\w+)\b|\b[iu]?image(?:1D|2D|3D|Cube|Buffer)\w*\b"
    r"|\batomic\w+|\btextureQueryLevels\b|\bstd430\b|\bgl_(?:WorkGroup|LocalInvocation|GlobalInvocation)"
    r"|\bbarrier\s*\(|\bshared\b|\b(?:un)?pack(?:Half2x16|Snorm2x16)\b|\blocal_size_"
    r"|^\s*(?:const\s+)?(?:float|int|uint|[iub]?vec[234])\s+\w+\s*\[[^\]]*\]\s*\["
    r"|^\s*(?:layout\s*\([^)]*\)\s*)?(?:readonly\s+|writeonly\s+)?buffer\b",
    re.M,
)


@functools.cache
def _names_newer_than_required() -> frozenset[str]:
    """求める版より後の OpenGL で初めて入った関数と定数の名前 PyOpenGL の版ごとの表から引く"""
    known: set[str] = set()
    newer: set[str] = set()
    for major, minor in GL_VERSIONS:
        module = importlib.import_module(f"OpenGL.raw.GL.VERSION.GL_{major}_{minor}")
        names = {name for name in vars(module) if name.startswith(("gl", "GL_"))}
        (known if (major, minor) <= REQUIRED_GL_VERSION else newer).update(names)
    return frozenset(newer - known)


def _gl_names(path: Path) -> set[str]:
    """``path`` が使う GL の名前 ``GL.glX`` の形と、``from OpenGL.GL import glX`` の形"""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("OpenGL"):
            found.update(alias.name for alias in node.names)
    return found


def _shader_texts() -> dict[str, str]:
    """本体が持つシェーダの本文 モジュールの頭の文字列と、登録されたエフェクトの物"""
    texts: dict[str, str] = {}
    for package in (sashimono.engine.gpu, sashimono.effects):
        for info in pkgutil.iter_modules(package.__path__, f"{package.__name__}."):
            module = importlib.import_module(info.name)
            for name, value in vars(module).items():
                if isinstance(value, str) and "void main() {" in value:
                    texts[f"{info.name}.{name}"] = value
    for definition in registry.all():
        if definition.fragment_shader is not None:
            texts[definition.kind] = definition.fragment_shader
    return texts


def test_the_app_takes_the_version_macos_has() -> None:
    # 下限を上げると、macOS ではコンテキストを断って映像が 1 枚も描けない
    assert REQUIRED_GL_VERSION == (4, 1)
    # 頼む版を下げると、ちょうど頼んだ版を返すドライバで、台本を前と同じ版で組めなくなる
    fmt = preferred_surface_format()
    assert (fmt.majorVersion(), fmt.minorVersion()) == PREFERRED_GL_VERSION == (4, 3)
    assert SHADER_VERSION_LINE == "#version 410 core"


def test_no_call_is_newer_than_the_required_version() -> None:
    # 4.2 以降の関数は、手元の Windows では動き、macOS で呼んだ瞬間に落ちる
    newer = _names_newer_than_required()
    assert {"glDispatchCompute", "glTexStorage2D", "glCreateTextures"} <= newer  # 表が引けている
    used = {
        f"{path.relative_to(ROOT)}: {name}"
        for path in SOURCES.rglob("*.py")
        for name in _gl_names(path) & newer
    }
    assert not used


def test_the_shader_version_is_written_in_one_place() -> None:
    # 本文に版を書くと、求める版を変えたときにその 1 つだけが古い版のまま残る
    written = [
        str(path.relative_to(ROOT))
        for path in SOURCES.rglob("*.py")
        if re.search(r"#version\s+\d", path.read_text(encoding="utf-8"))
    ]
    assert not written


def test_no_shader_uses_a_newer_word() -> None:
    # 手元の描き手は版の行より新しい書き方も通す事があり、組めただけでは見つからない
    texts = _shader_texts()
    assert len(texts) > 100  # 集め方が壊れて空を調べていない
    found = {
        name: match.group(0) for name, text in texts.items() if (match := NEWER_GLSL.search(text))
    }
    assert not found


@pytest.mark.parametrize(
    "line",
    [
        "layout(binding = 0) uniform sampler2D u_a;",
        "layout(std430) buffer Data { float a[]; };",
        "buffer Data { float a[]; };",
        "layout(rgba8) uniform image2D u_out;",
        "imageStore(u_out, ivec2(0), vec4(1.0));",
        "int levels = textureQueryLevels(u_a);",
        "    float heights[10][10];",
    ],
)
def test_the_watch_sees_newer_words(line: str) -> None:
    # 見張りの正規表現が壊れると、新しい書き方が入っても黙って通る
    assert NEWER_GLSL.search(line)


def test_the_texts_name_the_same_version() -> None:
    # 版だけ変えて文を直し忘れると、使える機械の人に「使えない」と伝える
    # 起動の検査（check_clean_machine.ps1）は窓の文を探すので、食い違うと必ず落ちる
    for name in (
        "README.md",
        "README.en.md",
        "docs/evaluation.md",
        "tools/check_clean_machine.ps1",
    ):
        text = (ROOT / name).read_text(encoding="utf-8-sig")
        assert set(re.findall(r"OpenGL (\d\.\d)", text)) == {REQUIRED_GL_NAME}, name


@pytest.fixture
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    with context:
        yield context
    context.release()


def test_a_shader_with_its_own_version_is_refused(gl: OffscreenGLContext) -> None:
    # 通すと版の行が 2 つ並び、描き手ごとに違う文の誤りになって原因が読めない
    del gl
    with pytest.raises(ShaderError, match="#version"):
        Program(VERTEX_SHADER, "#version 430 core\nvoid main() {}\n")


def test_every_effect_builds(gl: OffscreenGLContext, caplog: pytest.LogCaptureFixture) -> None:
    # 組めないエフェクトは記録だけ残して素通しになる 絵を見る試験の無い物はここでしか見つからない
    del gl
    quad = ScreenQuad()
    processor = EffectProcessor(8, 8, quad)
    failed = []
    with caplog.at_level(logging.WARNING):
        for definition in registry.all():
            if definition.fragment_shader is None:
                continue
            if not processor.draws(Effect(kind=definition.kind)):
                failed.append(definition.kind)
    processor.release()
    quad.release()
    assert not failed, caplog.text


def test_every_shader_of_the_engine_builds(gl: OffscreenGLContext) -> None:
    # 影・深度ぼけ・YUV は使うまで組まない 初めて使った時に描画が止まる
    # エフェクトは上の試験が頂点シェーダと組にして見る（モジュールの文字列は継ぎ足す前の物もある）
    del gl
    failed = {}
    for name, text in _shader_texts().items():
        if not name.startswith("sashimono.engine.gpu."):
            continue
        kind = GL.GL_VERTEX_SHADER if "gl_Position" in text else GL.GL_FRAGMENT_SHADER
        try:
            shader = glutil._compile(kind, text)
        except ShaderError as exc:
            failed[name] = str(exc)
        else:
            GL.glDeleteShader(shader)
    assert not failed


def test_the_mapped_shader_builds(gl: OffscreenGLContext) -> None:
    # 四角形へ貼る描画は断片シェーダを文字の置き換えで作る 組にして見ないと入出力の食い違いが残る
    del gl
    from sashimono.engine.gpu import compositor

    for text in (compositor._FRAGMENT_SHADER, compositor._BLEND_FRAGMENT_SHADER):
        Program(MAPPED_VERTEX_SHADER, mapped_fragment(text)).release()


#: GLSL 4.30 では通り 4.10 では通らない書き方を使う HLSL の本文 求める版を下げる前は描けていた
SCRIPT_BODIES = {
    "スカラーの成分の繰り返し": "float x = a; return float4(x.xxx, 1);",
    "式の成分の繰り返し": "return float4((a * b.x).xxx, 1) + 0.5.xxxx;",
    "呼び出しの成分の繰り返し": "return float4(saturate(length (b).xx + b).yx, a.rr);",
    "添え字の成分の繰り返し": "float w[2] = {1.0, a}; return w[int(b.x)].xxxx;",
    "ベクトルの波かっこ": "float2 w = {1.0, a}; return float4(w, 0, 1);",
    "計算した値の const": "const float q = a * 2.0; return float4(q, q, q, 1);",
}


@pytest.mark.parametrize("name", SCRIPT_BODIES)
def test_scripts_do_not_need_an_extension(gl: OffscreenGLContext, name: str) -> None:
    """台本のシェーダは、拡張の無い機械（macOS）でも組める

    Windows の描き手は拡張で通すので、拡張の行を外して組む 外さないと書き換えが壊れても通る
    """
    del gl
    hlsl = (
        "cbuffer c : register(b0) { float a; float2 b; };\n"
        f"float4 main(float4 pos : SV_Position) : SV_Target {{ {SCRIPT_BODIES[name]} }}\n"
    )
    source = translate_pixel_shader(hlsl, "main").older[-1]
    assert "#extension" in source  # 配列の配列などは、拡張のある機械なら 4.1 でも通す
    plain = "\n".join(line for line in source.splitlines() if not line.startswith("#extension"))
    Program(VERTEX_SHADER, plain).release()
    Program(VERTEX_SHADER, source).release()


def test_only_the_repeated_component_is_rewritten() -> None:
    # 左の式を広く取りすぎると return や前の項まで呼び出しに入り、狭いと 0.5 の 5 だけを読む
    body = "return (a+b).xxx * 0.5.xx + c.a.xxxx + f (x)[0].rr + (g).x;"
    hlsl = f"float4 main(float4 pos : SV_Position) : SV_Target {{ {body} }}\n"
    assert (
        "return vec4((_spread3((a+b)) * vec2(0.5) + _spread4(c.a) + _spread2(f (x)[0]) + (g).x));"
        in translate_pixel_shader(hlsl, "main").older[-1]
    )


def test_no_effect_trusts_the_sign_of_zero_in_an_angle() -> None:
    # atan(1, -0.0) を -π/2 と返す描き手（macOS のソフトウェアの描き手）では、縁の反射の上の縁だけが
    # 逆に光った Windows の GPU では見分けが付かないので、書き方で止める
    # 足した数で 0 にならない所（+ 0.001）は、符号の付いた 0 が来ないのでよい
    bare = re.compile(r"(?<![\w.])atan\(([^()]*),([^()]*)\)")
    found = [
        (definition.kind, match.group(0))
        for definition in registry.all()
        for text in (
            definition.fragment_shader or "",
            definition.pieces.vertex_shader if definition.pieces else "",
        )
        # angle_of の中の 1 つは、x が 0 の時を先に分けている
        for match in bare.finditer(re.sub(r"//.*|float angle_of\(.*", "", text))
        if "0.001" not in match.group(2)
    ]
    assert not found


def test_a_quad_is_cut_at_the_edge_of_the_screen(gl: OffscreenGLContext) -> None:
    # 画面よりずっと大きい四角を丸ごと落とす描き手では、4000 画素の図形を置いた背景が消えた
    # 送る四角が画面に収まっていて、読む座標は切る前の四角の物のままかを見る
    del gl
    program = Program(
        VERTEX_SHADER,
        placed_fragment(
            "in vec2 v_uv;\nout vec4 frag_color;\nvoid main() {\n    frag_color = v_uv.xyxy;\n}\n"
        ),
    )
    huge = (-20.0, -30.0, 25.0, 0.5)
    program.use()
    program.place(huge, (0, 0, 200, 100))
    rect = np.zeros(4, np.float32)
    GL.glGetUniformfv(program.handle, program.location("u_rect"), rect)
    matrix = np.zeros(9, np.float32)
    GL.glGetUniformfv(program.handle, program.location("u_uv_of_pixel"), matrix)
    program.release()
    assert rect.tolist() == [-1.0, -1.0, 1.0, 0.5]
    # GL は列優先で返す 画面の真ん中（クリップ空間の 0, 0）が元の四角の何割の所か
    u, v, _ = matrix.reshape(3, 3).T @ np.array([100.0, 50.0, 1.0])
    assert u == pytest.approx(20.0 / 45.0, abs=1e-5)
    assert v == pytest.approx(30.0 / 30.5, abs=1e-5)


def test_the_place_of_a_pixel_is_not_interpolated(gl: OffscreenGLContext) -> None:
    """平らに置く描画は、読む座標を自分の画素の場所から求める

    補間の細かさは描き手ごとに違い、macOS のソフトウェアの描き手は 1920 画素で 0.056 画素ずれた
    反転・ずらし・回転・描く範囲の端の余白のどれでも、置き方の式どおりの所を読む
    """
    del gl
    size = (1920, 1080)
    target = Framebuffer(*size, internal_format=GL.GL_RGBA32F)
    quad = ScreenQuad()
    program = Program(
        VERTEX_SHADER,
        placed_fragment(
            "in vec2 v_uv;\nout vec4 frag_color;\nvoid main() {\n"
            "    frag_color = vec4(v_uv, 0.0, 1.0);\n}\n"
        ),
    )
    turn = Transform(x=30.0, y=-20.0, rotation=30.0).matrix(*size)
    xs, ys = np.meshgrid(np.arange(size[0]) + 0.5, np.arange(size[1]) + 0.5)
    try:
        for rect, viewport, flip, matrix in (
            (FULL_RECT, (0, 0, *size), False, IDENTITY),
            (FULL_RECT, (0, 0, *size), True, IDENTITY),
            ((-0.5, -0.75, 0.8, 0.9), (0, 0, *size), False, IDENTITY),
            (FULL_RECT, (100, 40, 1600, 900), True, IDENTITY),
            ((-0.5, -0.5, 0.5, 0.5), (0, 0, *size), True, turn),
        ):
            target.bind(clear=(-9.0, -9.0, -9.0, -9.0))
            GL.glViewport(*viewport)
            GL.glDisable(GL.GL_BLEND)
            program.use()
            program.place(rect, viewport, flip=flip, transform=matrix)
            quad.draw()
            raw = GL.glReadPixels(0, 0, *size, GL.GL_RGBA, GL.GL_FLOAT)
            shown = np.frombuffer(raw, np.float32).reshape(size[1], size[0], 4)
            inside = shown[..., 3] > 0
            # 頂点シェーダと同じ向きに、読んだ座標から画素の場所へ戻す
            v = 1.0 - shown[..., 1].astype(np.float64) if flip else shown[..., 1]
            x = rect[0] + (rect[2] - rect[0]) * shown[..., 0]
            y = rect[1] + (rect[3] - rect[1]) * v
            m = np.asarray(matrix).reshape(3, 3)
            px = viewport[0] + (m[0, 0] * x + m[0, 1] * y + m[0, 2] + 1.0) * viewport[2] / 2.0
            py = viewport[1] + (m[1, 0] * x + m[1, 1] * y + m[1, 2] + 1.0) * viewport[3] / 2.0
            assert inside.sum() > 100_000
            assert np.abs(px - xs)[inside].max() < 0.002
            assert np.abs(py - ys)[inside].max() < 0.002
            # 塗った所は絵の中だけ
            assert shown[inside][:, :2].min() > -1e-3
            assert shown[inside][:, :2].max() < 1.001
    finally:
        program.release()
        quad.release()
        target.release()
