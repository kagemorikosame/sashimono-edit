"""カメラ制御（#592）の板を、奥行きで前後を決めて描く

カメラ制御が受け持つクリップは、1 本ずつ絵にしてから板として 3D に置く（板の置き方は
:mod:`sashimono.engine.camera3d`） ここは置いた板を合成先へ描く所

前後の決まりは AviUtl2 に描かせて測った

- 不透明な所は画素ごとに奥行きで決まる 交わる 2 枚は交わった線で前後が入れ替わる
  → 不透明な画素だけで深さのバッファを作る（1 回目）
- 半透明の所は描く順に依らず奥から手前へ重なる 透明な所（円の角）は奥の物を隠さない
  → 2 回目に、半透明の画素だけを板の奥行きの順（奥から）に、深さを書かずに重ねる
  1 回目の深さで試すので、不透明な物の後ろへ回った半透明は隠れる

同じ奥行きの不透明な 2 枚は、既定では後のレイヤーが前（深さの比べを「以下」にして後から
描く） AviUtl2 は半分ずつ混ぜる（3 枚なら後の物ほど半分ずつ重なる） カメラ制御の効き方で
AviUtl2 と同じを選ぶと、1 回目に 1 枚描くたびに深さを写し取り、前の物と同じ奥行きの画素
だけを半分の濃さで重ねる
写し取りは 1 枚ごとに要るので、.aup2 から読んだ物だけが使う

深さは線形の奥行き（カメラからの距離を :data:`~sashimono.engine.camera3d.FAR` で割った値）で
書く GL の既定の深さは奥ほど粗くなり、1024 画素先で 1 画素の違いが 1e-6 ほどしか無く、
同じ奥行きかどうかを見分けられない
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from OpenGL import GL

from sashimono.engine.camera3d import FAR, CameraView
from sashimono.engine.gpu.glutil import Framebuffer, Program, ScreenQuad, ShaderError

__all__ = ["DepthScene", "Plane"]

#: 不透明と見なす下限 8 ビットに書き出したとき 255 に丸まる幅
_OPAQUE = 254.5 / 255.0

#: 同じ奥行きと見なす幅（画素） 同じ面の 2 枚でも、四隅から補間した奥行きはわずかにずれる
_SAME_DEPTH = 0.05

_VERTEX_SHADER = """
#version 430 core
layout(location = 0) in vec2 a_position;
out vec2 v_uv;
out float v_depth;
// 四隅のクリップ空間の位置 並びは左下・右下・左上・右上（ScreenQuad の頂点の順）
uniform vec4 u_clip[4];
// 四隅のカメラからの奥行き（画素）
uniform float u_depth[4];
void main() {
    gl_Position = u_clip[gl_VertexID];
    v_depth = u_depth[gl_VertexID];
    // 板の絵は GL の向き（下が 0）で写してある
    v_uv = a_position * 0.5 + 0.5;
}
"""

_FRAGMENT_SHADER = """
#version 430 core
in vec2 v_uv;
in float v_depth;
out vec4 frag_color;
uniform sampler2D u_texture;
// 0 不透明な所だけ（深さを作る） 1 半透明な所だけ
uniform int u_pass;
uniform float u_opaque;
uniform float u_far;
// 同じ奥行きの物を半分ずつ混ぜる（AviUtl2 の決まり） u_previous は前までの深さの写し
uniform bool u_mix;
uniform sampler2D u_previous;
uniform float u_same;
void main() {
    vec4 color = texture(u_texture, v_uv);  // 事前乗算のまま
    bool opaque = color.a >= u_opaque;
    if (u_pass == 0 ? !opaque : (opaque || color.a <= 0.0)) discard;
    float depth = v_depth / u_far;
    gl_FragDepth = depth;
    if (u_pass == 0 && u_mix) {
        float before = texelFetch(u_previous, ivec2(gl_FragCoord.xy), 0).r;
        if (before < 1.0 && abs(before - depth) * u_far <= u_same) color *= 0.5;
    }
    frag_color = color;
}
"""


@dataclass(frozen=True, slots=True)
class Plane:
    """1 枚の板

    ``texture`` は板の絵（事前乗算 GL の向き）、``corners`` は四隅の空間の位置
    （左下・右下・左上・右上 Y 下向きの空間 画素） ``order`` はレイヤーの順（奥の物ほど小さい）
    """

    texture: int
    corners: tuple[tuple[float, float, float], ...]
    order: int


class DepthScene:
    """深さのバッファを持つ描画先 色は渡された合成先のキャンバスへ書く"""

    def __init__(self) -> None:
        self._program = Program(_VERTEX_SHADER, _FRAGMENT_SHADER)
        self._quad = ScreenQuad()
        self._framebuffer = 0
        self._depth = 0
        self._copy_framebuffer = 0
        self._copy = 0
        self._size = (0, 0)
        self._color = 0

    def _prepare(self, canvas: Framebuffer) -> None:
        """``canvas`` の色へ深さを添えた描画先を用意する 大きさか色が変われば作り直す"""
        size = (canvas.width, canvas.height)
        if self._framebuffer and size == self._size and canvas.color == self._color:
            return
        self._release_targets()
        self._size, self._color = size, canvas.color
        self._depth = _depth_texture(*size)
        self._framebuffer = int(GL.glGenFramebuffers(1))
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._framebuffer)
        GL.glFramebufferTexture2D(
            GL.GL_FRAMEBUFFER, GL.GL_COLOR_ATTACHMENT0, GL.GL_TEXTURE_2D, canvas.color, 0
        )
        GL.glFramebufferTexture2D(
            GL.GL_FRAMEBUFFER, GL.GL_DEPTH_ATTACHMENT, GL.GL_TEXTURE_2D, self._depth, 0
        )
        _check_complete()
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)

    def _prepare_copy(self) -> None:
        """同じ奥行きを混ぜるときの、深さの写し先"""
        if self._copy_framebuffer:
            return
        self._copy = _depth_texture(*self._size)
        self._copy_framebuffer = int(GL.glGenFramebuffers(1))
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._copy_framebuffer)
        GL.glFramebufferTexture2D(
            GL.GL_FRAMEBUFFER, GL.GL_DEPTH_ATTACHMENT, GL.GL_TEXTURE_2D, self._copy, 0
        )
        GL.glDrawBuffer(GL.GL_NONE)
        GL.glReadBuffer(GL.GL_NONE)
        _check_complete()
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)

    def render(
        self, canvas: Framebuffer, planes: Sequence[Plane], view: CameraView, *, mix: bool = False
    ) -> None:
        """``planes`` を ``view`` から撮って ``canvas``（透明から始めた物）へ描く"""
        if not planes:
            return
        self._prepare(canvas)
        width, height = self._size
        to_clip = view.clip_matrix() @ view.view_matrix()
        to_view = view.view_matrix()
        placed = []
        for plane in planes:
            points = np.array([[*corner, 1.0] for corner in plane.corners], dtype=np.float64)
            clip = points @ to_clip.T
            depth = (points @ to_view.T)[:, 2]
            placed.append((plane, clip, depth))

        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._framebuffer)
        GL.glViewport(0, 0, width, height)
        GL.glClearDepth(1.0)
        GL.glClear(GL.GL_DEPTH_BUFFER_BIT)
        GL.glEnable(GL.GL_DEPTH_TEST)
        GL.glDisable(GL.GL_CULL_FACE)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFuncSeparate(
            GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA, GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA
        )
        program = self._program
        program.use()
        program.set_float("u_opaque", _OPAQUE)
        program.set_float("u_far", FAR)
        program.set_float("u_same", _SAME_DEPTH)
        program.set_bool("u_mix", mix)
        try:
            # 1 回目 不透明な所 描く順はレイヤーの順（同じ奥行きでは後の物が前）
            GL.glDepthFunc(GL.GL_LEQUAL)
            GL.glDepthMask(GL.GL_TRUE)
            program.set_int("u_pass", 0)
            if mix:
                self._prepare_copy()
            for plane, clip, depth in sorted(placed, key=lambda item: item[0].order):
                if mix:
                    self._copy_depth()
                    program.use()
                    program.bind_texture("u_previous", self._copy, unit=1)
                self._draw(plane, clip, depth)
            # 2 回目 半透明な所 奥の板から（同じ奥行きならレイヤーの順）
            GL.glDepthMask(GL.GL_FALSE)
            program.set_bool("u_mix", False)
            program.set_int("u_pass", 1)
            for plane, clip, depth in sorted(
                placed, key=lambda item: (-float(np.mean(item[2])), item[0].order)
            ):
                self._draw(plane, clip, depth)
        finally:
            GL.glDepthMask(GL.GL_TRUE)
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glActiveTexture(GL.GL_TEXTURE0)
            GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)

    def _copy_depth(self) -> None:
        width, height = self._size
        GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, self._framebuffer)
        GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER, self._copy_framebuffer)
        GL.glBlitFramebuffer(
            0, 0, width, height, 0, 0, width, height, GL.GL_DEPTH_BUFFER_BIT, GL.GL_NEAREST
        )
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._framebuffer)

    def _draw(self, plane: Plane, clip: np.ndarray, depth: np.ndarray) -> None:
        program = self._program
        program.set_vec4_array("u_clip", [tuple(float(v) for v in row) for row in clip])
        program.set_float_array("u_depth", [float(v) for v in depth])
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glBindTexture(GL.GL_TEXTURE_2D, plane.texture)
        program.set_int("u_texture", 0)
        self._quad.draw()

    def _release_targets(self) -> None:
        for framebuffer in (self._framebuffer, self._copy_framebuffer):
            if framebuffer:
                GL.glDeleteFramebuffers(1, [framebuffer])
        for texture in (self._depth, self._copy):
            if texture:
                GL.glDeleteTextures([texture])
        self._framebuffer = self._copy_framebuffer = 0
        self._depth = self._copy = 0
        self._size = (0, 0)
        self._color = 0

    def release(self) -> None:
        self._release_targets()
        self._program.release()
        self._quad.release()


def _depth_texture(width: int, height: int) -> int:
    texture = int(GL.glGenTextures(1))
    GL.glBindTexture(GL.GL_TEXTURE_2D, texture)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_NEAREST)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_NEAREST)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)
    GL.glTexImage2D(
        GL.GL_TEXTURE_2D,
        0,
        GL.GL_DEPTH_COMPONENT32F,
        width,
        height,
        0,
        GL.GL_DEPTH_COMPONENT,
        GL.GL_FLOAT,
        None,
    )
    GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
    return texture


def _check_complete() -> None:
    status = GL.glCheckFramebufferStatus(GL.GL_FRAMEBUFFER)
    if status != GL.GL_FRAMEBUFFER_COMPLETE:
        raise ShaderError(f"奥行きの描画先を構成できない: 0x{status:x}")
