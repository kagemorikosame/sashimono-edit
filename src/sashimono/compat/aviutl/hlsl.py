"""AviUtl2 のスクリプトのピクセルシェーダ（HLSL）を、こちらの GPU で走る GLSL へ移す（#593）

AviUtl2 はスクリプトの頭の ``--[[pixelshader@登録名: … ]]`` に HLSL を書かせ、
``obj.pixelshader`` で走らせる（lua.txt） 本体の 図形ワイプ(シーンチェンジ) が使う

移せるのは画素ごとの計算の小さな部分だけ

- 入力は ``float4 名前(float4 pos : SV_Position[, float2 uv : TEXCOORD]) : SV_Target``
- 資源は ``Texture2D 名前 : register(tN);`` 読み方は ``名前[int2(…)]`` と
  ``名前.Sample(…, uv)``（標本の状態は捨て、こちらの線形補間で読む）
- 定数は ``cbuffer 名前 : register(b0) { float a; float2 b; … }`` HLSL の詰め方
  （16 バイトの境をまたがない）で ``obj.pixelshader`` の定数の配列から取る
- 型（``floatN`` ``intN`` ``uintN`` ``bool`` ``half``）と、よく使う組み込みの関数

それより先（行列・構造体・``static`` の配列・型の暗黙の切り詰めなど）は移せない 移した物が
GLSL として通らないときも、呼ぶ側が理由を互換性レポートに残して描かない
座標の向きは変えない 画素の座標（``SV_Position``）も資源の行も上が 0 のまま渡し、
受け取る側（:mod:`sashimono.engine.render.script_shader`）が同じ向きで読み戻す
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["HlslError", "PixelShader", "shader_blocks", "translate_pixel_shader"]


class HlslError(ValueError):
    """移せない HLSL 理由を持つ"""


@dataclass(frozen=True, slots=True)
class PixelShader:
    """GLSL にしたピクセルシェーダ"""

    #: 断片シェーダの本文 版の行（``#version``）は組む側が頭に付ける
    source: str
    #: ``register(tN)`` の N の順の資源の名前 ``sampler2D`` の uniform の名前と同じ
    textures: tuple[str, ...]
    #: 定数の配列（float）の長さ 定数を持たなければ 0
    constants: int


#: ``--[[pixelshader@登録名:`` から ``]]`` まで Lua の長い注釈なので、本文としては走らない
_BLOCK = re.compile(r"--\[\[pixelshader@(?P<name>[A-Za-z_]\w*):[^\n]*\n(?P<body>.*?)\]\]", re.S)


def shader_blocks(source: str) -> dict[str, str]:
    """スクリプトの本文に書かれたピクセルシェーダ ``{登録名: HLSL}``"""
    return {match.group("name"): match.group("body") for match in _BLOCK.finditer(source)}


#: 型の名前 長い名前から置き換える（``float4`` の前に ``float`` を置き換えない）
_TYPES = {
    "float4": "vec4",
    "float3": "vec3",
    "float2": "vec2",
    "float1": "float",
    "half4": "vec4",
    "half3": "vec3",
    "half2": "vec2",
    "half": "float",
    "int4": "ivec4",
    "int3": "ivec3",
    "int2": "ivec2",
    "uint4": "uvec4",
    "uint3": "uvec3",
    "uint2": "uvec2",
    "bool4": "bvec4",
    "bool3": "bvec3",
    "bool2": "bvec2",
}

#: 名前が違うだけの組み込みの関数
_FUNCTIONS = {
    "lerp": "mix",
    "frac": "fract",
    "rsqrt": "inversesqrt",
    "atan2": "_atan2",
    "ddx": "dFdx",
    "ddy": "dFdy",
}

#: HLSL から移した本文にだけ許す拡張 求める OpenGL を 4.1 へ下げる前（#678）は GLSL 4.30 で
#: 組んでいたので、スカラーの成分の繰り返し（``x.xxx``）・波かっこの初期値・配列の配列を使う台本が
#: 通っていた 4.10 の決まりだけにすると、今まで描けていた台本が Windows でも描けなくなる
#: ``enable`` は拡張の無い機械（macOS）では警告だけになる そこでも通るよう、よく出る書き方は
#: :func:`_plain_glsl` が 4.10 の形へ書き換える 書き換えられない物（配列の配列など）は macOS だけ
#: 通らず、ほかの通らない HLSL と同じく理由が互換性レポートに残る
_EXTENSIONS = """#extension GL_ARB_shading_language_420pack : enable
#extension GL_ARB_arrays_of_arrays : enable"""

#: GLSL に無い組み込みの関数 型ごとに足す
_HELPERS = """
vec4 _fetch(sampler2D image, ivec2 at) {
    vec4 c = texelFetch(image, at, 0);
    return vec4(c.rgb * c.a, c.a);
}
vec4 _sample(sampler2D image, vec2 at) {
    vec4 c = texture(image, at);
    return vec4(c.rgb * c.a, c.a);
}
float saturate(float x) { return clamp(x, 0.0, 1.0); }
vec2 saturate(vec2 x) { return clamp(x, 0.0, 1.0); }
vec3 saturate(vec3 x) { return clamp(x, 0.0, 1.0); }
vec4 saturate(vec4 x) { return clamp(x, 0.0, 1.0); }
float fmod(float x, float y) { return x - y * trunc(x / y); }
vec2 fmod(vec2 x, vec2 y) { return x - y * trunc(x / y); }
vec3 fmod(vec3 x, vec3 y) { return x - y * trunc(x / y); }
vec4 fmod(vec4 x, vec4 y) { return x - y * trunc(x / y); }
// x が -0.0 の時に角が 180 度逆になる描き手がある（effects の angle_of と同じ #678）
float _atan2(float y, float x) { return atan(y, x == 0.0 ? 1e-30 : x); }
vec2 _atan2(vec2 y, vec2 x) { return vec2(_atan2(y.x, x.x), _atan2(y.y, x.y)); }
vec3 _atan2(vec3 y, vec3 x) { return vec3(_atan2(y.xy, x.xy), _atan2(y.z, x.z)); }
vec4 _atan2(vec4 y, vec4 x) { return vec4(_atan2(y.xy, x.xy), _atan2(y.zw, x.zw)); }
"""

#: 移せない書き方 見つけたら理由にして断る
_UNSUPPORTED = (
    (re.compile(r"\b(?:float|half|int)\d?x\d\b"), "行列"),
    (re.compile(r"\bstruct\b"), "構造体"),
    (re.compile(r"\bstatic\b"), "static"),
    (re.compile(r"\bmul\s*\("), "mul"),
    (re.compile(r"\bclip\s*\("), "clip"),
    (re.compile(r"\bTexture(?:1D|3D|Cube|2DArray)\b|\bRWTexture"), "2 次元でない資源"),
    (re.compile(r"\.(?:Load|SampleLevel|SampleGrad|SampleBias|Gather)\s*\("), "資源の読み方"),
    # 繰り返しは描くのと同じ処理の中で GPU が回し切るまで戻らず、Lua の命令数の上限でも
    # 止められない 作品の台本 1 つでプレビューと書き出しが止まりうるので移さない
    # 本体の台本（図形ワイプ）は繰り返しを使わない
    (re.compile(r"\b(?:for|while|do)\b"), "繰り返し"),
)

#: GLSL の予約語のうち HLSL で名前に使える物
_GLSL_RESERVED = (
    "input",
    "output",
    "sample",
    "texture",
    "filter",
    "common",
    "partition",
    "active",
    "union",
    "resource",
    "precision",
    "lowp",
    "mediump",
    "highp",
    "superp",
    "attribute",
    "varying",
    "buffer",
    "smooth",
    "flat",
    "layout",
    "subroutine",
    "patch",
    "noperspective",
    "coherent",
    "readonly",
    "writeonly",
    "restrict",
    "invariant",
    "double",
    "fixed",
    "long",
    "short",
    "unsigned",
    "sizeof",
    "cast",
    "namespace",
    "using",
    "external",
    "interface",
    "goto",
    "inline",
    "noinline",
    "public",
    "extern",
    "volatile",
    "class",
    "template",
    "this",
    "typedef",
    "enum",
    "asm",
)

_TEXTURE = re.compile(r"\bTexture2D(?:\s*<[^>]*>)?\s+(\w+)\s*:\s*register\s*\(\s*t(\d+)\s*\)\s*;")
_SAMPLER = re.compile(r"\bSamplerState\s+\w+\s*(?::\s*register\s*\(\s*s\d+\s*\))?\s*;")
_CBUFFER = re.compile(r"\bcbuffer\s+\w+\s*:\s*register\s*\(\s*b0\s*\)\s*\{(?P<body>[^}]*)\}\s*;?")
_MEMBER = re.compile(r"^\s*(float|float2|float3|float4|int|uint|bool)\s+(\w+)\s*$")
_FLOAT_SUFFIX = re.compile(r"(?<![\w.])(\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?[fFhH]\b")


def translate_pixel_shader(hlsl: str, entry: str) -> PixelShader:
    """``entry`` を入口にした HLSL を GLSL へ 移せなければ :class:`HlslError`"""
    body = _strip_comments(hlsl)
    # HLSL では使えて GLSL では予約された名前（本体の 図形ワイプ の ``input`` など）をずらす
    body = re.sub(rf"\b({'|'.join(_GLSL_RESERVED)})\b", r"\1_", body)
    for pattern, reason in _UNSUPPORTED:
        if pattern.search(body):
            raise HlslError(f"{reason}を使う HLSL は移せない")

    textures: dict[int, str] = {}
    for match in _TEXTURE.finditer(body):
        textures[int(match.group(2))] = match.group(1)
    if sorted(textures) != list(range(len(textures))):
        raise HlslError("資源の番号（register(tN)）が 0 から続いていない")
    body = _TEXTURE.sub("", body)
    body = _SAMPLER.sub("", body)

    uniforms, setup, constants, body = _constants(body)
    body = _signature(body, entry)
    for name in textures.values():
        body = _texel_reads(body, name)
        body = re.sub(rf"\b{name}\s*\.\s*Sample\s*\(\s*\w+\s*,", f"_sample({name},", body)
    for hlsl_name, glsl_name in sorted(_TYPES.items(), key=lambda item: -len(item[0])):
        body = re.sub(rf"\b{hlsl_name}\b", glsl_name, body)
        uniforms = re.sub(rf"\b{hlsl_name}\b", glsl_name, uniforms)
        setup = re.sub(rf"\b{hlsl_name}\b", glsl_name, setup)
    for hlsl_name, glsl_name in _FUNCTIONS.items():
        body = re.sub(rf"\b{hlsl_name}\s*\(", f"{glsl_name}(", body)
    body = _FLOAT_SUFFIX.sub(lambda match: match.group(0)[:-1], body)
    spreads, body = _plain_glsl(body)

    declared = "\n".join(f"uniform sampler2D {textures[index]};" for index in sorted(textures))
    source = "\n".join(
        (
            _EXTENSIONS,
            "in vec2 v_uv;",
            "out vec4 frag_color;",
            declared,
            uniforms,
            _HELPERS + spreads,
            body,
            "void main() {",
            setup,
            f"    vec4 color = {_ENTRY}(vec4(gl_FragCoord.xy, gl_FragCoord.z, 1.0), v_uv);",
            # 返すのは事前乗算 読み戻した側がストレートの絵として使うので、ここで戻す
            "    float alpha = clamp(color.a, 0.0, 1.0);",
            "    frag_color = alpha > 0.0 ? vec4(clamp(color.rgb / alpha, 0.0, 1.0), alpha)"
            " : vec4(0.0);",
            "}",
        )
    )
    return PixelShader(
        source=source,
        textures=tuple(textures[index] for index in sorted(textures)),
        constants=constants,
    )


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


#: 同じ成分を 2 つ以上並べる読み（``a.xxx``） スカラーにも使えるのは GLSL 4.20 から
_SPREAD = re.compile(r"\.(x{2,4}|r{2,4})\b")

#: 波かっこの初期値（``float w[3] = {…}`` と ``float2 v = {…}``） GLSL は 4.20 から
#: 入れ子の波かっこ（配列の配列）は 4.10 に無いので触らない
_BRACE_VALUE = re.compile(
    r"\b(float|int|uint|bool|[iub]?vec[234])(\s+\w+\s*)(\[[^\]]*\]\s*)?=\s*\{([^{}]*)\}"
)

#: 小数の ``const`` 初期値に計算した値を置けるのは GLSL 4.20 から 整数の物は配列の長さに
#: 使われうるので残す
_CONST_FLOAT = re.compile(r"\bconst\s+(?=(?:float|vec[234])\b)")

#: 関数の名前ではない語 ``return (a).xxx`` の ``return`` を呼び出しと取り違えない
_NOT_A_CALL = ("return", "else", "if", "case")


def _plain_glsl(body: str) -> tuple[str, str]:
    """GLSL 4.20 からの書き方を 4.10 の形へ直す 返すのは足す関数の宣言と、直した本文

    macOS の OpenGL は 4.1 までで、:data:`_EXTENSIONS` の拡張も無い（#678） 型を調べずに
    済ませるため、成分の繰り返しは型ごとに重ねた関数の呼び出しにして GLSL に選ばせる
    """
    body = _BRACE_VALUE.sub(_brace_value, body)
    # 関数の中だけ 外の const は 4.10 でも定数の値しか置けず、外すと意味が変わりうる
    pieces: list[str] = []
    done = 0
    for match in _CONST_FLOAT.finditer(body):
        if body.count("{", 0, match.start()) > body.count("}", 0, match.start()):
            pieces.append(body[done : match.start()])
            done = match.end()
    body = "".join(pieces) + body[done:]

    widths: set[int] = set()
    while (spread := _SPREAD.search(body)) is not None:
        start = _operand_start(body, spread.start())
        operand = body[start : spread.start()]
        if not operand:
            raise HlslError(f"成分の読み {spread.group(0)} の左が読めない")
        width = len(spread.group(1))
        widths.add(width)
        body = f"{body[:start]}_spread{width}({operand}){body[spread.end() :]}"
    return "".join(_spread_functions(width) for width in sorted(widths)), body


def _brace_value(match: re.Match[str]) -> str:
    kind, name, length, values = match.groups()
    # 終わりの余分な , は波かっこでだけ許される
    inner = values.strip().removesuffix(",")
    return f"{kind}{name}{length or ''}= {kind}{'[]' if length else ''}({inner})"


def _operand_start(body: str, end: int) -> int:
    """``end`` の手前で終わる式（``a``・``c.a``・``0.5``・``f(x)[0]``・``(a + b)``）の始まり"""
    cursor = end
    after_index = False
    while True:
        run = cursor
        while run > 0 and (body[run - 1].isalnum() or body[run - 1] in "_."):
            run -= 1
        word = body[run:cursor]
        closes = run > 0 and body[run - 1] in ")]"
        first = cursor == end
        if not closes or not (word.startswith(".") or (not word and (first or after_index))):
            return run
        opening = _opening(body, run - 1)
        after_index = body[run - 1] == "]"
        cursor = opening
        if not after_index:
            # 呼び出しの名前と括弧の間には空白を置ける（``f (x).xxx``）
            named = opening
            while named > 0 and body[named - 1].isspace():
                named -= 1
            called = re.search(r"[A-Za-z_]\w*$", body[:named])
            if called is None or called.group(0) in _NOT_A_CALL:
                return opening
            cursor = named


def _opening(body: str, closing: int) -> int:
    """``closing`` の閉じ括弧と組になる開き括弧の位置"""
    depth = 0
    for index in range(closing, -1, -1):
        if body[index] in ")]":
            depth += 1
        elif body[index] in "([":
            depth -= 1
            if depth == 0:
                return index
    raise HlslError("括弧が閉じていない")


def _spread_functions(width: int) -> str:
    """最初の成分を ``width`` 個並べる関数 スカラーとベクトルの型ごとに重ねる"""
    lines = []
    for scalar, vector in (("float", "vec"), ("int", "ivec"), ("uint", "uvec"), ("bool", "bvec")):
        for size in (1, 2, 3, 4):
            kind = scalar if size == 1 else f"{vector}{size}"
            first = "v" if size == 1 else "v.x"
            lines.append(
                f"{vector}{width} _spread{width}({kind} v) {{ return {vector}{width}({first}); }}\n"
            )
    return "".join(lines)


#: 移した入口の名前 HLSL の名前のままだと、``main`` という登録名で GLSL の ``main`` と重なる
_ENTRY = "_hlsl_entry"


def _signature(body: str, entry: str) -> str:
    """入口の引数から意味付け（``: SV_Position``）を外し、2 つの引数の形にそろえる

    入口は :data:`_ENTRY` へ名前を替える ``main`` のまま残すと、引数と戻り値を持つ ``main`` と
    GLSL の ``void main()`` が並んで通らない
    """
    pattern = re.compile(rf"\bfloat4\s+{entry}\s*\((?P<args>[^)]*)\)\s*:\s*SV_Target\d?\s*\{{")
    match = pattern.search(body)
    if match is None:
        raise HlslError(f"入口 {entry} が見つからない（float4 {entry}(…) : SV_Target）")
    position = "pos_"
    uv = "uv_"
    for argument in match.group("args").split(","):
        if not argument.strip():
            continue
        parts = argument.split(":")
        if len(parts) != 2:
            raise HlslError(f"入口の引数を読めない: {argument.strip()}")
        declaration, semantic = parts[0].split(), parts[1].strip().upper()
        if len(declaration) != 2:
            raise HlslError(f"入口の引数を読めない: {argument.strip()}")
        if semantic == "SV_POSITION":
            position = declaration[1]
        elif semantic.startswith("TEXCOORD"):
            uv = declaration[1]
        else:
            raise HlslError(f"入口の引数の意味付け {semantic} は移せない")
    head = f"float4 {_ENTRY}(float4 {position}, float2 {uv}) {{"
    return body[: match.start()] + head + body[match.end() :]


def _texel_reads(body: str, name: str) -> str:
    """``名前[座標]`` を ``_fetch(名前, ivec2(座標))`` へ 括弧の入れ子を数えて切り出す

    ``_fetch`` は読んだ値を事前乗算にする（AviUtl2 のバッファの値の形）
    """
    out: list[str] = []
    index = 0
    pattern = re.compile(rf"\b{name}\s*\[")
    while (match := pattern.search(body, index)) is not None:
        out.append(body[index : match.start()])
        depth = 1
        cursor = match.end()
        while cursor < len(body) and depth:
            if body[cursor] == "[":
                depth += 1
            elif body[cursor] == "]":
                depth -= 1
            cursor += 1
        if depth:
            raise HlslError(f"{name}[…] の括弧が閉じていない")
        inner = body[match.end() : cursor - 1]
        out.append(f"_fetch({name}, ivec2({inner}))")
        index = cursor
    out.append(body[index:])
    return "".join(out)


def _constants(body: str) -> tuple[str, str, int, str]:
    """``cbuffer … : register(b0)`` を、定数の配列から値を取る大域の変数にする

    返すのは 宣言・``main`` の頭で値を入れる文・定数の数・残りの本文
    HLSL の定数は 4 つの float を 1 組に詰め、ベクトルは組の境をまたがない
    ``obj.pixelshader`` の定数の配列はその並びのまま渡る（lua.txt「float の配列として設定」）
    ``#define`` で置き換えると、``a`` という定数が ``c.a`` の成分の読みまで書き換えて通らない
    """
    match = _CBUFFER.search(body)
    if match is None:
        if re.search(r"\bcbuffer\b", body):
            raise HlslError("register(b0) でない定数は移せない")
        return "", "", 0, body
    lines: list[str] = []
    setup: list[str] = []
    offset = 0
    for member in match.group("body").split(";"):
        if not member.strip():
            continue
        found = _MEMBER.match(member)
        if found is None:
            raise HlslError(f"定数 {member.strip()} は移せない")
        kind, name = found.group(1), found.group(2)
        width = int(kind[-1]) if kind[-1].isdigit() else 1
        if offset % 4 + width > 4:
            offset += 4 - offset % 4
        parts = [f"u_constants[{offset + i}]" for i in range(width)]
        if kind in ("int", "uint", "bool"):
            value = f"{kind}({parts[0]})"
        else:
            value = parts[0] if width == 1 else f"{kind}({', '.join(parts)})"
        lines.append(f"{kind} {name};")
        setup.append(f"    {name} = {value};")
        offset += width
    count = max(offset, 1)
    uniforms = f"uniform float u_constants[{count}];\n" + "\n".join(lines)
    return uniforms, "\n".join(setup), count, body[: match.start()] + body[match.end() :]
