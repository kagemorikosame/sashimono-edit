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

from sashimono.compat.aviutl.glsl410 import plain_glsl
from sashimono.core.identifiers import unused_name

__all__ = ["HlslError", "PixelShader", "shader_blocks", "translate_pixel_shader"]


class HlslError(ValueError):
    """移せない HLSL 理由を持つ"""


@dataclass(frozen=True, slots=True)
class PixelShader:
    """GLSL にしたピクセルシェーダ"""

    #: 断片シェーダの本文 GLSL 4.30 で組む 版の行（``#version``）は組む側が頭に付ける
    source: str
    #: ``register(tN)`` の N の順の資源の名前 ``sampler2D`` の uniform の名前と同じ
    textures: tuple[str, ...]
    #: 定数の配列（float）の長さ 定数を持たなければ 0
    constants: int
    #: ``source`` を組めなかった機械（4.1 しか無い macOS）で、GLSL 4.10 として順に試す本文
    #: 書き換えない物が先で、書き換えた物が後 今まで描けていた機械には、どちらも触れない
    older: tuple[str, ...] = ()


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
    "atan2": "atan",
    "ddx": "dFdx",
    "ddy": "dFdy",
}

#: 4.10 で組む本文にだけ許す拡張 4.30 を受けない機械でも、ドライバがこの拡張を持っていれば、
#: 書き換えなくても通る ``enable`` は拡張の無い機械（macOS）では警告だけになる そこではよく出る
#: 書き方を :mod:`~sashimono.compat.aviutl.glsl410` が 4.10 の形へ書き換える 残りは通らず、ほかの
#: 通らない HLSL と同じく理由が互換性レポートに残る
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
"""

#: 4.10 の本文で ``atan`` の代わりに呼ぶ関数 x が -0.0 の時に角が 180 度逆になる描き手
#: （macOS のソフトウェアの描き手）がある（effects の angle_of と同じ #678） x が 0 の時の角を
#: 直に返す 0 を小さい数へ替えて ``atan`` に渡すと、y がもっと小さい時に角が 0 へ倒れる
_SAFE_ATAN = """
float SAFE_ATAN(float y, float x) {
    return x == 0.0 ? sign(y) * 1.57079632679 : atan(y, x);
}
vec2 SAFE_ATAN(vec2 y, vec2 x) { return vec2(SAFE_ATAN(y.x, x.x), SAFE_ATAN(y.y, x.y)); }
vec3 SAFE_ATAN(vec3 y, vec3 x) { return vec3(SAFE_ATAN(y.xy, x.xy), SAFE_ATAN(y.z, x.z)); }
vec4 SAFE_ATAN(vec4 y, vec4 x) { return vec4(SAFE_ATAN(y.xy, x.xy), SAFE_ATAN(y.zw, x.zw)); }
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
    body = _FLOAT_SUFFIX.sub(lambda match: match.group(0)[:-1], body)

    declared = "\n".join(f"uniform sampler2D {textures[index]};" for index in sorted(textures))
    head = "\n".join(("in vec2 v_uv;", "out vec4 frag_color;", declared, uniforms, _HELPERS))
    tail = "\n".join(
        (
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
    source = "\n".join((head, _named(body, _FUNCTIONS), tail))
    # 角の関数を差し替えた物を先に試す 定数の式の中では自分の関数を呼べず組めないので、
    # 差し替えない物も後ろに置く
    safe = unused_name("_atan2", source)
    bodies = [_named(body, _FUNCTIONS)]
    if re.search(r"\batan2\s*\(", body):
        functions = _SAFE_ATAN.replace("SAFE_ATAN", safe)
        bodies.insert(0, functions + _named(body, _FUNCTIONS | {"atan2": safe}))
    # 足す関数の名前は、本文の外の宣言（使っていない資源や定数も）ともぶつけない
    bodies += [plain_glsl(each, f"{head}\n{tail}") for each in bodies]
    older = [f"{_EXTENSIONS}\n{head}\n{each}\n{tail}" for each in bodies]
    return PixelShader(
        source=source,
        textures=tuple(textures[index] for index in sorted(textures)),
        constants=constants,
        # 直す所の無い本文は、書き換えた物も同じになる
        older=tuple(dict.fromkeys(older)),
    )


def _named(body: str, functions: dict[str, str]) -> str:
    """HLSL の関数の呼び出しを、GLSL の名前にする"""
    for hlsl_name, glsl_name in functions.items():
        body = re.sub(rf"\b{hlsl_name}\s*\(", f"{glsl_name}(", body)
    return body


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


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
