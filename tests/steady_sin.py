"""macOS の CI の描き手でだけ、シェーダの ``sin`` を四則だけの式に替える（#678）

macOS の仮の機械のソフトウェアの描き手は、同じ数の ``sin`` を描く途中から違う値にする
1 色で塗るだけのシェーダで ``fract(sin(x) * 43758.5)`` を描くと、数枚描いた所で絵の途中から
別の値になった（描きながらシェーダを組み直していると見られる） 雨・雪・ノイズはこの式で
乱数を作るので、コマごとに粒が別の所へ移る

``sin`` だけを下の式に替えると、乱数を使う試験はどれも通る 落ちる理由が ``sin`` だけなので、
試験を飛ばさずに替えて走らせ、残りの式を macOS でも確かめる アプリのシェーダは替えない
替えると乱数の値が変わり、どの機械でも作品の粒の並びが前の版と変わる
"""

from __future__ import annotations

import re

from OpenGL import GL

from sashimono.engine.gl_format import SHADER_VERSION_LINE
from sashimono.engine.gpu import glutil
from tests.platform_skips import APPLE_SOFTWARE_RENDERER

__all__ = ["install", "steady"]

_SINE = re.compile(r"\bsin\s*\(")

#: π を 2 つに分けて引き、桁の落ちを抑える 残りは -π/2..π/2 の級数（11 次まで 誤差 1e-7 ほど）
_BODY = """TYPE steady_sin(TYPE x) {
    TYPE turns = floor(x / 3.14159265358979 + 0.5);
    TYPE r = (x - turns * 3.140625) - turns * 0.00096765358979;
    TYPE q = r * r;
    TYPE tail = 1.0 / 362880.0 - q / 39916800.0;
    TYPE series = 1.0 - q * (1.0 / 6.0 - q * (1.0 / 120.0 - q * (1.0 / 5040.0 - q * tail)));
    return (1.0 - 2.0 * mod(turns, 2.0)) * r * series;
}
"""
_FUNCTIONS = "".join(_BODY.replace("TYPE", name) for name in ("float", "vec2", "vec3", "vec4"))


def steady(source: str) -> str:
    """``sin`` を呼ぶ所を替えた本文 呼ばないシェーダはそのまま"""
    if not _SINE.search(source):
        return source
    lines = _SINE.sub("steady_sin(", source).split("\n")
    # #extension は、ほかの文より前に無いと組めない
    extensions = [at for at, line in enumerate(lines) if line.startswith("#extension")]
    lines.insert(extensions[-1] + 1 if extensions else 0, _FUNCTIONS)
    return "\n".join(lines)


def install() -> None:
    """シェーダを組む所へ挟む その場の描き手が macOS のソフトウェアの物のときだけ替える"""
    plain = glutil._compile

    def compiled(kind: int, source: str, version_line: str = SHADER_VERSION_LINE) -> int:
        raw = GL.glGetString(GL.GL_RENDERER) or b""
        apple = APPLE_SOFTWARE_RENDERER in raw.decode("ascii", "replace").lower()
        return plain(kind, steady(source) if apple else source, version_line)

    glutil._compile = compiled
