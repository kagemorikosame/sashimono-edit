"""スクリプトの ``obj.pixelshader`` を GPU で走らせる（#593）

HLSL から移した GLSL（:mod:`sashimono.compat.aviutl.hlsl`）を、資源の絵を貼って 1 回描き、
読み戻す GL のコンテキストが current な所（描画係の中）で使う

値は AviUtl2 のバッファの値のまま見せる（sRGB の符号のまま、アルファは事前乗算） シェーダは
``color *= 1 - mask.a`` のように事前乗算の値を返す書き方をする こちらの絵はストレートなので、
移した GLSL が読むときに事前乗算へ、返すときにストレートへ直す（``hlsl`` の ``_fetch`` と
``main``） CPU で絵ごと直すと 640x360 の 3 枚で 1 コマ 15ms かかった
行は上が 0 のまま上げ、同じ向きで読み戻すので、``SV_Position`` の Y も上が 0 になる
（GL の ``gl_FragCoord`` の 0 は最初に上げた行）
"""

from __future__ import annotations

import numpy as np
from OpenGL import GL

from sashimono.compat.aviutl.hlsl import HlslError, PixelShader
from sashimono.engine.gl_format import SCRIPT_SHADER_VERSION_LINE
from sashimono.engine.gpu.glutil import (
    FULL_RECT,
    VERTEX_SHADER,
    Program,
    ScreenQuad,
    ShaderError,
    placed_fragment,
)

__all__ = ["ScriptShaderError", "ScriptShaderRunner", "script_program"]

#: 覚えておく GLSL の数 本体の台本は 1 本 1 つで、数本あれば足りる 越えたら古い物から捨てる
_PROGRAM_CACHE = 8

#: 1 つの理由を残す長さ 互換性レポートの 1 件は 200 字で切れる 長くすると、4.30 の無い macOS では
#: 「その版は無い」が場所を取り、直す手掛かりになる 4.10 の理由が切れる
_REASON_LENGTH = 70


class ScriptShaderError(ShaderError, HlslError):
    """移した GLSL がどの書き方でも組めない 理由は 1 行で、互換性レポートへそのまま残せる"""


def script_program(shader: PixelShader) -> Program:
    """台本のシェーダを、この機械が受ける書き方で組む 通らなければ ``ShaderError``

    先に、求める版を 4.1 へ下げる前と同じ本文を同じ 4.30 で組む 組めればほかの物は使わない
    書き換えた物から先に試すと、書き換えの穴がそのまま、今まで描けていた機械の後戻りになる
    （#680 の審査） コンテキストの答える版では選ばない 4.1 と答えて 4.30 の本文を受ける
    ドライバもある
    """
    try:
        return Program(VERTEX_SHADER, shader.source, version_line=SCRIPT_SHADER_VERSION_LINE)
    except ShaderError as exc:
        reasons = [str(exc)]
    for source in shader.older:
        try:
            return Program(VERTEX_SHADER, placed_fragment(source))
        except ShaderError as exc:
            reasons.append(str(exc))
    # 1 つ目は台本を書いた人の形の理由 4.30 の無い機械では「その版は無い」だけなので、
    # 4.10 の理由も添える
    told = [f"4.30 {_first_error(reasons[0])}"]
    told += [f"4.10 {_first_error(reason)}" for reason in reasons[1:][-1:]]
    raise ScriptShaderError(" / ".join(told))


def _first_error(reason: str) -> str:
    """描き手の理由から誤りの 1 行を取る 本文ごと残すと互換性レポートの 1 件が何十行にもなる"""
    lines = [line.strip() for line in reason.splitlines() if line.strip()]
    found = next((line for line in lines if "error" in line.lower()), lines[0] if lines else "")
    return found.removeprefix("シェーダのコンパイルに失敗: ")[:_REASON_LENGTH]


class ScriptShaderRunner:
    """移したピクセルシェーダを描いて読み戻す係 使うまで GL の物を作らない"""

    def __init__(self) -> None:
        self._programs: dict[str, Program] = {}
        #: 組めなかった GLSL と理由 同じ物を毎コマ組み直さない（通らない物は何度組んでも通らない）
        self._failed: dict[str, str] = {}
        self._quad: ScreenQuad | None = None

    def run(
        self,
        shader: PixelShader,
        inputs: list[np.ndarray],
        size: tuple[int, int],
        constants: list[float],
    ) -> np.ndarray:
        """``inputs``（ストレートの RGBA）を資源にして ``size``（幅, 高さ）の絵を描く

        戻すのはストレートの RGBA 移した GLSL が通らなければ
        :class:`~sashimono.engine.gpu.glutil.ShaderError` を投げる（呼ぶ側が記録する）
        """
        program = self._program(shader)
        if self._quad is None:
            self._quad = ScreenQuad()
        width, height = max(1, size[0]), max(1, size[1])
        # 取った物は取った順に覚え、最初に取る前から後片付けの範囲に入れる 2 枚目を上げる所で
        # 失敗すると、1 枚目が誰にも消されずに GL に残り、呼ぶ側は記録して次のコマへ進むので
        # 失敗するたびに溜まる
        textures: list[int] = []
        color = 0
        framebuffer = 0
        try:
            for image in inputs:
                textures.append(self._texture(image))
            color = int(GL.glGenTextures(1))
            framebuffer = int(GL.glGenFramebuffers(1))
            GL.glBindTexture(GL.GL_TEXTURE_2D, color)
            GL.glTexImage2D(
                GL.GL_TEXTURE_2D,
                0,
                GL.GL_RGBA8,
                width,
                height,
                0,
                GL.GL_RGBA,
                GL.GL_UNSIGNED_BYTE,
                None,
            )
            GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, framebuffer)
            GL.glFramebufferTexture2D(
                GL.GL_FRAMEBUFFER, GL.GL_COLOR_ATTACHMENT0, GL.GL_TEXTURE_2D, color, 0
            )
            GL.glViewport(0, 0, width, height)
            GL.glDisable(GL.GL_BLEND)
            GL.glClearColor(0.0, 0.0, 0.0, 0.0)
            GL.glClear(GL.GL_COLOR_BUFFER_BIT)
            program.use()
            program.place(FULL_RECT, (0, 0, width, height))
            for unit, (name, texture) in enumerate(zip(shader.textures, textures, strict=False)):
                program.bind_texture(name, texture, unit)
            if shader.constants:
                values = [float(value) for value in constants[: shader.constants]]
                values += [0.0] * (shader.constants - len(values))
                program.set_float_array("u_constants", values)
            self._quad.draw()
            GL.glPixelStorei(GL.GL_PACK_ALIGNMENT, 1)
            raw = GL.glReadPixels(0, 0, width, height, GL.GL_RGBA, GL.GL_UNSIGNED_BYTE)
        finally:
            GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
            if framebuffer:
                GL.glDeleteFramebuffers(1, [framebuffer])
            held = [handle for handle in (color, *textures) if handle]
            if held:
                GL.glDeleteTextures(held)
        return np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 4).copy()

    def _program(self, shader: PixelShader) -> Program:
        source = shader.source
        reason = self._failed.get(source)
        if reason is not None:
            raise ScriptShaderError(reason)
        program = self._programs.get(source)
        if program is None:
            try:
                program = script_program(shader)
            except ShaderError as exc:
                if len(self._failed) >= _PROGRAM_CACHE:
                    self._failed.pop(next(iter(self._failed)))
                self._failed[source] = str(exc)
                raise
            if len(self._programs) >= _PROGRAM_CACHE:
                oldest = next(iter(self._programs))
                self._programs.pop(oldest).release()
            self._programs[source] = program
        return program

    @staticmethod
    def _texture(image: np.ndarray) -> int:
        """値を変えずに上げる（sRGB として読ませない） 行は上が 0 のまま"""
        handle = int(GL.glGenTextures(1))
        try:
            ScriptShaderRunner._upload(handle, image)
        except BaseException:
            # 取った名前を返す前に失敗した 呼ぶ側は名前を知らないので、ここで消す
            GL.glDeleteTextures([handle])
            raise
        return handle

    @staticmethod
    def _upload(handle: int, image: np.ndarray) -> None:
        height, width = image.shape[:2]
        GL.glBindTexture(GL.GL_TEXTURE_2D, handle)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_LINEAR)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)
        GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 1)
        GL.glTexImage2D(
            GL.GL_TEXTURE_2D,
            0,
            GL.GL_RGBA8,
            width,
            height,
            0,
            GL.GL_RGBA,
            GL.GL_UNSIGNED_BYTE,
            np.ascontiguousarray(image),
        )
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)

    def release(self) -> None:
        for program in self._programs.values():
            program.release()
        self._programs.clear()
        if self._quad is not None:
            self._quad.release()
            self._quad = None
