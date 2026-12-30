"""Windows の書体や GPU に頼る試験を、それが無い機械で理由つきで飛ばす（#609）

CI の Linux と macOS には Windows の書体が無く、GL は Linux が Mesa の llvmpipe、macOS が
Apple Software Renderer で、どちらも CPU で描く そこでは
字の形や画素の丸めが変わり、画素の位置や値で比べる試験は合わない
黙って飛ばさず、何が無いかを理由に出す
"""

from __future__ import annotations

import functools

import pytest
from PySide6.QtGui import QFontDatabase

from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.sources import AVIUTL_DEFAULT_FONT

#: 字の既定の書体 描く所（``engine.sources._text_font``）と同じ名前
TEXT_FONT = AVIUTL_DEFAULT_FONT

#: 画素を比べる試験が合わない GL の描き手（名前の一部） どれも CPU で描くソフトウェアの物
APPLE_SOFTWARE_RENDERER = "apple software renderer"
SOFTWARE_RENDERERS = (
    "llvmpipe",
    "softpipe",
    "software rasterizer",
    APPLE_SOFTWARE_RENDERER,
)


def require_font(family: str = TEXT_FONT) -> None:
    """``family`` が入っていなければ試験を飛ばす QApplication を作った後に呼ぶ"""
    if family not in QFontDatabase.families():
        pytest.skip(
            f"書体 {family} が無い（Windows の書体） 代わりの書体では字の形と大きさが違い、"
            "描いた画素の位置を比べられない"
        )


@functools.cache
def gl_renderer() -> str:
    """この機械の GL の描き手の名前 作れなければ空"""
    try:
        context = OffscreenGLContext()
    except GLContextError:
        return ""
    try:
        context.make_current()
        from OpenGL.GL import GL_RENDERER, glGetString

        raw = glGetString(GL_RENDERER)
        return raw.decode("ascii", "replace") if raw else ""
    except Exception:
        # 名前は飛ばす理由に使うだけ 取れなくても試験は走らせる
        return ""
    finally:
        context.release()


#: 描く速さに頼る試験の理由
SLOW = "1 コマを描くのに GPU の何倍もかかり、待つ上限の中で描き終わらない"


#: macOS の仮の機械の描き手が、同じ数の ``sin`` を描く途中から違う値にする（#678）
#: 1 色で塗るだけのシェーダで ``fract(sin(x) * 43758.5)`` を描くと、数枚描いた所で絵の途中から
#: 別の値になった（描きながらシェーダを組み直していると見られる） 乱数の値が変わるので、
#: 粒や筋が別の所へ移る 番号ごとの値が時刻で変わらない事を画素で比べる試験は合わない
APPLE_SINE = "同じ数の sin が描く途中で変わり、乱数で置く物が別の所へ移る"

#: 同じ描き手は、画面よりずっと大きい四角を、大きさによって丸ごと落とす（#678） 頂点の奥行きを
#: 0 に、色を 1 色にしても同じ大きさで消え、画面に収まる大きさでは消えなかった
APPLE_HUGE_SHAPES = "画面よりずっと大きい四角が、大きさによって丸ごと消える"


#: 同じ描き手は、頂点の間を補う座標が粗い（#678） 拡大も移動もしない 640 画素の四角で、読む位置が
#: 右端へ行くほどずれて 0.1 画素、重ね描き 2 回で 0.2 画素になった（手元の GPU は 0）
APPLE_COORDINATES = "読む座標の補間が粗く、置き直すたびに縁が 0.1 画素ずつずれる"


def require_not_apple_software(why: str) -> None:
    """macOS の仮の機械のソフトウェアの描き手（CI）なら試験を飛ばす 本物の GPU では走る"""
    renderer = gl_renderer()
    if APPLE_SOFTWARE_RENDERER in renderer.lower():
        pytest.skip(f"GL が macOS のソフトウェアの描き手（{renderer}） {why}")


def require_hardware_gl(why: str) -> None:
    """GL がソフトウェアの描き手なら試験を飛ばす ``why`` は何が合わないか"""
    renderer = gl_renderer()
    if any(name in renderer.lower() for name in SOFTWARE_RENDERERS):
        pytest.skip(f"GL がソフトウェアの描き手（{renderer}） {why}")
