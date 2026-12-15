"""Windows の書体や GPU に頼る試験を、それが無い機械で理由つきで飛ばす（#609）

CI の Linux と macOS には Windows の書体が無く、Linux の GL は Mesa のソフトウェアの描き方
（llvmpipe）になる そこでは字の形や画素の丸めが変わり、画素の位置や値で比べる試験は合わない
黙って飛ばさず、何が無いかを理由に出す
"""

from __future__ import annotations

import functools
import sys

import pytest
from PySide6.QtGui import QFontDatabase

from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.sources import AVIUTL_DEFAULT_FONT

#: 字の既定の書体 描く所（``engine.sources._text_font``）と同じ名前
TEXT_FONT = AVIUTL_DEFAULT_FONT

#: 画素を比べる試験が合わない GL の描き手（名前の一部） どれも CPU で描くソフトウェアの物
SOFTWARE_RENDERERS = ("llvmpipe", "softpipe", "software rasterizer")


def require_font(family: str = TEXT_FONT) -> None:
    """``family`` が入っていなければ試験を飛ばす QApplication を作った後に呼ぶ"""
    if family not in QFontDatabase.families():
        pytest.skip(
            f"書体 {family} が無い（Windows の書体） 代わりの書体では字の形と大きさが違い、"
            "描いた画素の位置を比べられない"
        )


def require_ui_glyphs(text: str) -> None:
    """Linux で ``text`` に ASCII の外の字があれば試験を飛ばす

    日本語の字は、描く道（字を並べて使い回すか、毎回 drawText で並べるか）で Linux（fontconfig）
    だけ画素まで揃わなかった（#609 の CI） 書体が字を持つかを Qt に問うても、代わりの書体まで
    含めて「ある」と答えるので見分けられず、OS と字の種類で分ける Windows と macOS では揃う
    """
    if not sys.platform.startswith("linux"):
        return
    foreign = sorted({ch for ch in text if not ch.isascii()})
    if foreign:
        pytest.skip(
            f"Linux では {''.join(foreign)} を代わりの書体で描き、描く道ごとに画素まで揃わない"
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


#: :func:`require_hardware_gl` の既定の理由
ROUNDING = "縁の塗りと値の丸めが GPU と違い、画素の値を比べられない"
#: 描く速さに頼る試験の理由
SLOW = "1 コマを描くのに GPU の何倍もかかり、待つ上限の中で描き終わらない"


def require_hardware_gl(why: str = ROUNDING) -> None:
    """GL がソフトウェアの描き手なら試験を飛ばす ``why`` は何が合わないか"""
    renderer = gl_renderer()
    if any(name in renderer.lower() for name in SOFTWARE_RENDERERS):
        pytest.skip(f"GL がソフトウェアの描き手（{renderer}） {why}")
