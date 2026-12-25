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

from collections import deque
from collections.abc import Sequence

import numpy as np
from OpenGL import GL

from sashimono.core.model import Effect
from sashimono.engine.camera3d import CameraView, plane_pose
from sashimono.engine.gpu import Compositor, Framebuffer
from sashimono.engine.gpu.scene3d import DepthScene, Plane

__all__ = ["CameraStage", "screen_box"]


#: 置き場の余りを決めるときに見る、近ごろ描いたコマの数 板の多い場面を過ぎたら、これだけの
#: コマを描いた後に余りを放す
_RECENT_FRAMES = 32


class CameraStage:
    """板の絵の置き場と、奥行きで描く係 使うまで GL の物を作らない"""

    def __init__(self) -> None:
        self._scene: DepthScene | None = None
        self._buffers: list[Framebuffer] = []
        self._planes: list[Plane] = []
        #: このカメラで写し取った絵の数（置き場を使う数）
        self._captured = 0
        #: 近ごろ撮り終えたカメラが使った置き場の数 多い場面を過ぎた後の余りを放すのに使う
        self._recent: deque[int] = deque(maxlen=_RECENT_FRAMES)
        #: 今のコマで撮り終えたカメラのうち、一番多く使った置き場の数
        self._used = 0

    def begin(self) -> None:
        """1 つのカメラの板を集め始める"""
        self._planes = []
        self._captured = 0

    def _capture(self, layer: Compositor, box: tuple[int, int, int, int]) -> Framebuffer:
        """``layer`` の ``box``（合成の画素 左上が原点）を写し取った絵"""
        left, top, right, bottom = box
        width, height = right - left, bottom - top
        index = self._captured
        self._captured += 1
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
        return buffer

    def add(
        self,
        layer: Compositor,
        placing: Sequence[Effect],
        frame: int,
        resolution: tuple[int, int],
        order: int,
        *,
        shrink: float = 1.0,
        box: tuple[int, int, int, int] | None = None,
        pivot: tuple[float, float, float, float] | None = None,
        mirror: tuple[float, float, float, float] | None = None,
    ) -> None:
        """``layer`` に描いた 1 本の絵を板にする ``placing`` は固定の変形（近い物から）

        ``shrink`` は絵を縮めて描いた倍率（置くときに同じだけ広げる）
        ``box`` は呼ぶ側が測った中身の範囲 測り直すと GPU を待つ読み戻しが板ごとにもう 1 回入る
        ``pivot`` は変形の支点を決める絵の入れ物（``u_object`` 画面の画素 画面の中央が原点）
        切り抜きは中身の範囲だけを狭め、入れ物は変えない 中身の範囲で支点を決めると、
        左半分を切った四角を真ん中を支点に回したとき、残った右半分がその場で回ってしまう
        （いつもの重ねでは元の四角の真ん中の周りで左へ回る） 省けば中身の範囲
        ``mirror`` はエフェクトを掛けた後の入れ物（同じ座標） 反転はこの中心で裏返す 領域拡張が
        入れ物を広げると、いつもの重ねの反転は広げた入れ物の中心が軸になる 省けば ``pivot``

        ``layer`` は合成の画素（画質を落としたプレビューでは小さい） 板の大きさと位置は
        画面の画素で決める カメラの遠近は画面の画素で決まっている
        """
        if box is None:
            box = layer.content_box()
        if box is None:
            return
        buffer = self._capture(layer, box)
        placed_box = screen_box(layer, box, resolution, shrink)
        x0, y0, x1, y1 = placed_box
        turning = pivot if pivot is not None else placed_box
        pose = plane_pose(placing, frame, turning, mirror if mirror is not None else turning)
        # 左下・右下・左上・右上（Y 下向きの空間なので下は y1）
        flat = ((x0, y1), (x1, y1), (x0, y0), (x1, y0))
        corners: list[tuple[float, float, float]] = []
        for x, y in flat:
            placed = pose @ np.array([x, y, 0.0, 1.0])
            corners.append((float(placed[0]), float(placed[1]), float(placed[2])))
        self._planes.append(Plane(texture=buffer.color, corners=tuple(corners), order=order))

    @property
    def count(self) -> int:
        """これまでに集めた板の数（:meth:`finish` の ``upto`` に渡す印）"""
        return len(self._planes)

    def finish(
        self,
        target: Compositor,
        view: CameraView,
        *,
        mix: bool,
        keep: bool = False,
        upto: int | None = None,
    ) -> None:
        """集めた板を ``target``（透明から始めた合成先）へ描く

        ``keep`` なら描いた後も板を残す 撮る途中で、それまでに撮った絵を画面として読む物
        （フレームバッファ・スクリプトの画面）に渡すために使う ``upto`` を渡すと、その数
        （:attr:`count`）までに集めた板だけを描く（板は残す） 直前オブジェクトが下の物を描き
        直すとき、下の物を撮った時の画面を作り直すため
        """
        planes = self._planes if upto is None else self._planes[:upto]
        if planes:
            if self._scene is None:
                self._scene = DepthScene()
            self._scene.render(target.canvas, planes, view, mix=mix)
        if not keep and upto is None:
            self._planes = []
            self._used = max(self._used, self._captured)

    def end_frame(self) -> None:
        """1 コマを描き終えた 近ごろのどのコマも使わなかった置き場を放す

        置き場は板ごとに 1 つ持ち、板の多い場面を過ぎても残していた 画面を広く覆う板が多い
        作品では、少ない場面へ戻っても GPU のメモリをその分だけ持ち続け、プレビューや書き出しの
        余力が減る（#650 の CodeRabbit） コマごとに一番多く使った数を覚え、近ごろのコマの
        一番多い数を超える物だけを放す 撮ったカメラの回数で覚えると、同じ深さで 1 コマに
        何度も撮る作品（何も撮らないカメラが並ぶ など）で、毎コマ使う置き場まで放して作り直す
        撮るカメラの無いコマも 0 として数える
        """
        self._recent.append(self._used)
        self._used = 0
        wanted = max(self._recent)
        for buffer in self._buffers[wanted:]:
            buffer.release()
        del self._buffers[wanted:]

    def release(self) -> None:
        for buffer in self._buffers:
            buffer.release()
        self._buffers.clear()
        if self._scene is not None:
            self._scene.release()
            self._scene = None


def screen_box(
    layer: Compositor,
    box: tuple[float, float, float, float],
    resolution: tuple[int, int],
    shrink: float = 1.0,
) -> tuple[float, float, float, float]:
    """合成の画素の範囲を、画面の中央が原点の画面の画素へ（縮めて描いた分は戻す）"""
    screen_width, screen_height = resolution
    scale_x = layer.width / max(screen_width, 1)
    scale_y = layer.height / max(screen_height, 1)
    left, top, right, bottom = box
    return (
        (left / scale_x - screen_width / 2.0) / shrink,
        (top / scale_y - screen_height / 2.0) / shrink,
        (right / scale_x - screen_width / 2.0) / shrink,
        (bottom / scale_y - screen_height / 2.0) / shrink,
    )
