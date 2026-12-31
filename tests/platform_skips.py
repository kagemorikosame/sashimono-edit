"""Windows の書体や GPU に頼る試験を、それが無い機械で理由つきで飛ばす（#609）

CI の Linux と macOS には Windows の書体が無く、GL は Linux が Mesa の llvmpipe、macOS が
Apple Software Renderer で、どちらも CPU で描く そこでは
字の形や画素の丸めが変わり、画素の位置や値で比べる試験は合わない
黙って飛ばさず、何が無いかを理由に出す
"""

from __future__ import annotations

import functools

import numpy as np
import pytest
from PySide6.QtGui import QFontDatabase, QOpenGLContext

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
    """この機械の GL の描き手の名前 作れなければ空

    コンテキストが current なら、そこから読む 別の物を作って放すと current が外れたままになり、
    描いている途中で絵を比べた試験の、次の描画と後片付けが壊れる
    """
    if QOpenGLContext.currentContext() is not None:
        return _current_renderer()
    try:
        context = OffscreenGLContext()
    except GLContextError:
        return ""
    try:
        context.make_current()
        return _current_renderer()
    except GLContextError:
        # 名前は飛ばす理由に使うだけ 投げると、GL の要らない試験まで飛ばすかの所で落ちる
        return ""
    finally:
        context.release()


def _current_renderer() -> str:
    from OpenGL.GL import GL_RENDERER, glGetString

    try:
        raw = glGetString(GL_RENDERER)
        return raw.decode("ascii", "replace") if raw else ""
    except Exception:
        # 名前は飛ばす理由に使うだけ 取れなくても試験は走らせる
        return ""


#: 描く速さに頼る試験の理由
SLOW = "1 コマを描くのに GPU の何倍もかかり、待つ上限の中で描き終わらない"


#: macOS の仮の機械の描き手は、画面よりずっと大きい四角を、大きさと描いた回数によって丸ごと落とす
#: （#678） 頂点の奥行きを 0 に、色を 1 色にしても同じ大きさで消え、画面に収まる大きさでは
#: 消えなかった 平らに置く四角は画面の端で切って送るので当たらない 当たるのは、奥行きのある板を
#: カメラのすぐ前へ置いた時だけ
APPLE_HUGE_SHAPES = "画面よりずっと大きい四角が、大きさによって丸ごと消える"


def require_not_apple_software(why: str) -> None:
    """macOS の仮の機械のソフトウェアの描き手（CI）なら試験を飛ばす 本物の GPU では走る"""
    renderer = gl_renderer()
    if APPLE_SOFTWARE_RENDERER in renderer.lower():
        pytest.skip(f"GL が macOS のソフトウェアの描き手（{renderer}） {why}")


def same_picture(first: np.ndarray, second: np.ndarray, *, white: float = 255.0) -> bool:
    """同じ物を描き直した 2 枚が、1 画素も違わないか ``white`` は 1.0 の明るさを表す値

    GL で描いた絵どうしを比べる試験は、``np.array_equal`` ではなくこれを使う macOS の仮の機械の
    描き手は、同じ絵を描き直すと数画素が 1/255 だけ違う事がある（#678） 砕け散る を
    描き直して比べると、8,655 組のうち 2,780 組で 9 画素までが違い、差はどれも 1/255 だった
    四角だけの絵は 1 組も違わなかった 描き手がその物の時だけ、1/255 までを同じとみなす
    """
    if first.shape != second.shape:
        return False
    if np.array_equal(first, second):
        return True
    if APPLE_SOFTWARE_RENDERER not in gl_renderer().lower():
        return False
    gap = np.abs(first.astype(np.float64) - second.astype(np.float64)).max()
    return bool(gap <= white / 255.0 + 1e-6)


def assert_same_picture(
    first: np.ndarray, second: np.ndarray, why: object = "絵が違う", *, white: float = 255.0
) -> None:
    """:func:`same_picture` でなければ、違う画素の数と差の大きさを添えて落とす"""
    if same_picture(first, second, white=white):
        return
    if first.shape != second.shape:
        pytest.fail(f"{why} 大きさが違う {first.shape} と {second.shape}")
    gap = np.abs(first.astype(np.float64) - second.astype(np.float64))
    pytest.fail(f"{why} 違う値 {int(np.count_nonzero(gap))} 個 最大の差 {gap.max():g}")


def require_hardware_gl(why: str) -> None:
    """GL がソフトウェアの描き手なら試験を飛ばす ``why`` は何が合わないか"""
    renderer = gl_renderer()
    if any(name in renderer.lower() for name in SOFTWARE_RENDERERS):
        pytest.skip(f"GL がソフトウェアの描き手（{renderer}） {why}")
