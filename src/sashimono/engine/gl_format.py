"""アプリ全体で使う OpenGL のサーフェス形式

:mod:`sashimono.engine.gpu` から分けて置く 形式は ``QApplication`` を作る前に決める必要があり、
起動画面（#526）は ``QApplication`` の直後に出す ``sashimono.engine.gpu`` の頭は合成と
エフェクトの部品（numpy・OpenGL）まで読み、冷えた機械では 6 秒ほど掛かる 形式を決めるためだけに
そこを読むと、その間は起動画面を出せず、何も映らないまま待たせる
"""

from __future__ import annotations

from PySide6.QtGui import QSurfaceFormat

__all__ = [
    "REQUIRED_GL_NAME",
    "REQUIRED_GL_VERSION",
    "SHADER_VERSION_LINE",
    "preferred_surface_format",
]

#: 要求する OpenGL のバージョン macOS の OpenGL は 4.1 までなので、それより上を求めると
#: macOS では映像が 1 枚も描けない（#678） 上げずに済むよう、4.2 以降の機能（計算シェーダ・
#: 画像の読み書き・記憶域のバッファ・``glTexStorage2D`` など）は使わない
#: 見張りは ``tests/engine/test_gl_version.py``
REQUIRED_GL_VERSION = (4, 1)

#: 画面の文言と例外に出す版の書き方
REQUIRED_GL_NAME = f"{REQUIRED_GL_VERSION[0]}.{REQUIRED_GL_VERSION[1]}"

#: シェーダの頭に付ける版の行 上の版から作り、シェーダの本文には書かない
#: 本文ごとに書くと、求める版を変えたときに 1 つだけ古い版が残り、その 1 つだけ組めない
SHADER_VERSION_LINE = f"#version {REQUIRED_GL_VERSION[0]}{REQUIRED_GL_VERSION[1]}0 core"


def preferred_surface_format() -> QSurfaceFormat:
    """アプリ全体で使うサーフェス形式

    ``QApplication`` を作る前に :meth:`QSurfaceFormat.setDefaultFormat` へ渡すこと
    後から設定してもウィジェットのコンテキストには反映されない
    """
    fmt = QSurfaceFormat()
    fmt.setVersion(*REQUIRED_GL_VERSION)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    fmt.setDepthBufferSize(0)
    fmt.setStencilBufferSize(0)
    fmt.setSwapBehavior(QSurfaceFormat.SwapBehavior.DoubleBuffer)
    return fmt
