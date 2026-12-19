"""カメラ制御（#592）が受け持つクリップの絵を板にして、3D に置いて撮る

レンダラ（:mod:`sashimono.engine.render.renderer`）は、受け持つクリップを 1 本ずつ透明な
合成先へ描く（固定の変形は外して 3D の置き方に回す :func:`~sashimono.engine.camera3d.flat_effects`）
ここではその絵の色の付いた所だけを板の絵として写し取り、板の四隅を空間に置いて、
:class:`~sashimono.engine.gpu.scene3d.DepthScene` で描く

板の絵を全部写し取ってから描くのは、半透明の所を奥から順に重ねるため 1 本ずつ描いては
捨てると、後から来た奥の板を前の板の後ろへ回せない 写し取るのは色の付いた範囲だけなので、
小さな物を何枚置いても画面の大きさのバッファを並べずに済む
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
from OpenGL import GL

from sashimono.core.model import Effect
from sashimono.engine.camera3d import CameraView, plane_pose
from sashimono.engine.gpu import Compositor, Framebuffer
from sashimono.engine.gpu.scene3d import DepthScene, Plane

__all__ = ["CameraStage"]


class CameraStage:
    """板の絵の置き場と、奥行きで描く係 使うまで GL の物を作らない"""

    def __init__(self) -> None:
        self._scene: DepthScene | None = None
        self._buffers: list[Framebuffer] = []
        self._planes: list[Plane] = []

    def begin(self) -> None:
        """1 つのカメラの板を集め始める"""
        self._planes = []

    def add(
        self,
        layer: Compositor,
        placing: Sequence[Effect],
        frame: int,
        resolution: tuple[int, int],
        order: int,
    ) -> None:
        """``layer`` に描いた 1 本の絵を板にする ``placing`` は固定の変形（近い物から）

        ``layer`` は合成の画素（画質を落としたプレビューでは小さい） 板の大きさと位置は
        画面の画素で決める カメラの遠近は画面の画素で決まっている
        """
        box = layer.content_box()
        if box is None:
            return
        left, top, right, bottom = box
        width, height = right - left, bottom - top
        index = len(self._planes)
        while len(self._buffers) <= index:
            self._buffers.append(Framebuffer(1, 1))
        buffer = self._buffers[index]
        buffer.resize(width, height)
        GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, layer.canvas.handle)
        GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER, buffer.handle)
        # 合成先は GL の向き（下が 0） 画像の向きの範囲を下から数え直す
        GL.glBlitFramebuffer(
            left,
            layer.height - bottom,
            right,
            layer.height - top,
            0,
            0,
            width,
            height,
            GL.GL_COLOR_BUFFER_BIT,
            GL.GL_NEAREST,
        )
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
        # 遠くへ置いた板は大きく縮む 縮めた段の絵を持たないと、細かい模様がちらつく
        GL.glBindTexture(GL.GL_TEXTURE_2D, buffer.color)
        GL.glGenerateMipmap(GL.GL_TEXTURE_2D)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR_MIPMAP_LINEAR)
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)

        screen_width, screen_height = resolution
        scale_x = layer.width / max(screen_width, 1)
        scale_y = layer.height / max(screen_height, 1)

        def centred(x: float, y: float) -> tuple[float, float]:
            # 合成の画素（左上が原点）を、画面の中央が原点の画面の画素へ
            return x / scale_x - screen_width / 2.0, y / scale_y - screen_height / 2.0

        x0, y0 = centred(left, top)
        x1, y1 = centred(right, bottom)
        pose = plane_pose(placing, frame, (x0, y0, x1, y1))
        # 左下・右下・左上・右上（Y 下向きの空間なので下は y1）
        flat = ((x0, y1), (x1, y1), (x0, y0), (x1, y0))
        corners: list[tuple[float, float, float]] = []
        for x, y in flat:
            placed = pose @ np.array([x, y, 0.0, 1.0])
            corners.append((float(placed[0]), float(placed[1]), float(placed[2])))
        self._planes.append(Plane(texture=buffer.color, corners=tuple(corners), order=order))

    def finish(self, target: Compositor, view: CameraView, *, mix: bool) -> None:
        """集めた板を ``target``（透明から始めた合成先）へ描く"""
        if not self._planes:
            return
        if self._scene is None:
            self._scene = DepthScene()
        self._scene.render(target.canvas, self._planes, view, mix=mix)
        self._planes = []

    def release(self) -> None:
        for buffer in self._buffers:
            buffer.release()
        self._buffers.clear()
        if self._scene is not None:
            self._scene.release()
            self._scene = None
