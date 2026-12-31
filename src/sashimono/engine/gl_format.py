"""アプリ全体で使う OpenGL のサーフェス形式

:mod:`sashimono.engine.gpu` から分けて置く 形式は ``QApplication`` を作る前に決める必要があり、
起動画面（#526）は ``QApplication`` の直後に出す ``sashimono.engine.gpu`` の頭は合成と
エフェクトの部品（numpy・OpenGL）まで読み、冷えた機械では 6 秒ほど掛かる 形式を決めるためだけに
そこを読むと、その間は起動画面を出せず、何も映らないまま待たせる
"""

from __future__ import annotations

from PySide6.QtGui import QSurfaceFormat

__all__ = [
    "PREFERRED_GL_VERSION",
    "REQUIRED_GL_NAME",
    "REQUIRED_GL_VERSION",
    "SCRIPT_SHADER_VERSION_LINE",
    "SHADER_VERSION_LINE",
    "preferred_surface_format",
    "shader_version_line",
]

#: 受ける OpenGL の下限 macOS の OpenGL は 4.1 までなので、それより上を求めると
#: macOS では映像が 1 枚も描けない（#678） 上げずに済むよう、4.2 以降の機能（計算シェーダ・
#: 画像の読み書き・記憶域のバッファ・``glTexStorage2D`` など）は使わない
#: 見張りは ``tests/engine/test_gl_version.py``
REQUIRED_GL_VERSION = (4, 1)

#: 画面の文言と例外に出す版の書き方
REQUIRED_GL_NAME = f"{REQUIRED_GL_VERSION[0]}.{REQUIRED_GL_VERSION[1]}"


def shader_version_line(version: tuple[int, int]) -> str:
    """GLSL の版の行 ``(4, 1)`` なら 4.10 の行"""
    return f"#version {version[0]}{version[1]}0 core"


#: シェーダの頭に付ける版の行 上の版から作り、シェーダの本文には書かない
#: 本文ごとに書くと、求める版を変えたときに 1 つだけ古い版が残り、その 1 つだけ組めない
SHADER_VERSION_LINE = shader_version_line(REQUIRED_GL_VERSION)

#: コンテキストを作る時に頼む版 使うのは台本の HLSL から移した本文だけ 台本は他人が書いた物で、
#: 4.20 からの読み替え（``x.xxx``・整数の ``return`` など）に頼る書き方を数え切れない 下限を 4.1 へ
#: 下げる前と同じ版で組めるうちは、同じ物を組む（#680 の審査）
#: 4.1 を頼むと、上の版を持っていてもちょうど 4.1 を返すドライバがある（NVIDIA の Windows）
#: 持っていない版を頼んでも断られず、Qt が一番上の版を返す（macOS と 4.1 に縛った Mesa で 4.1）
PREFERRED_GL_VERSION = (4, 3)

#: 台本の本文を、書き換えずに組む時の版の行
SCRIPT_SHADER_VERSION_LINE = shader_version_line(PREFERRED_GL_VERSION)


def preferred_surface_format() -> QSurfaceFormat:
    """アプリ全体で使うサーフェス形式

    ``QApplication`` を作る前に :meth:`QSurfaceFormat.setDefaultFormat` へ渡すこと
    後から設定してもウィジェットのコンテキストには反映されない
    """
    fmt = QSurfaceFormat()
    fmt.setVersion(*PREFERRED_GL_VERSION)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    fmt.setDepthBufferSize(0)
    fmt.setStencilBufferSize(0)
    fmt.setSwapBehavior(QSurfaceFormat.SwapBehavior.DoubleBuffer)
    return fmt
