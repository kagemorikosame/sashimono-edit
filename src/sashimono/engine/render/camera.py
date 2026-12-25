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
from sashimono.engine.camera3d import FAR, CameraView, placed_points, plane_pose
from sashimono.engine.gpu import Compositor, Framebuffer
from sashimono.engine.gpu.post3d import DEPTH_BLUR_SCALE, SceneFinish, blur_reach
from sashimono.engine.gpu.scene3d import DepthScene, Plane
from sashimono.engine.lighting import Bloom, Lighting

#: 3D の品質ごとの 影の絵の 1 辺・影の縁をならす幅・深度ぼけの拾う点の数
#: 高は AviUtl2 と同じ柔らかさ（影の範囲 20000 で縁が 10 画素ほど 影の絵の 1 画素ぶん）
#: 標準は影の絵を半分の細かさにして、縁が倍ほど柔らかく粗くなる
QUALITY = {"standard": (1024, 0, 48), "high": (2048, 0, 160)}

__all__ = ["CameraStage", "screen_box"]


#: 置き場の余りを決めるときに見る、近ごろ描いたコマの数 板の多い場面を過ぎたら、これだけの
#: コマを描いた後に余りを放す
_RECENT_FRAMES = 32


class CameraStage:
    """板の絵の置き場と、奥行きで描く係 使うまで GL の物を作らない"""

    def __init__(self) -> None:
        self._scene: DepthScene | None = None
        self._finish: SceneFinish | None = None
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
        view: CameraView | None = None,
        shrink: float = 1.0,
        facing: str = "standard",
        gloss: float = 70.0,
        cull: bool = False,
        box: tuple[int, int, int, int] | None = None,
        pivot: tuple[float, float, float, float] | None = None,
        mirror: tuple[float, float, float, float] | None = None,
    ) -> None:
        """``layer`` に描いた 1 本の絵を板にする ``placing`` は固定の変形（近い物から）

        ``shrink`` は絵を縮めて描いた倍率（置くときに同じだけ広げる）
        ``facing`` はカメラの方を向くか（カメラ制御オプション 向かせるには ``view`` が要る）
        ``gloss`` は光沢度、``cull`` は裏から見える所を描かないか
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
        # 左下・右下・左上・右上（Y 下向きの空間なので下は y1） 置き方は外枠と同じ物を通す
        # （:func:`~sashimono.engine.camera3d.placed_points`）
        flat = ((x0, y1, 0.0), (x1, y1, 0.0), (x0, y0, 0.0), (x1, y0, 0.0))
        points = placed_points(
            flat,
            placing,
            frame,
            turning,
            mirror if mirror is not None else turning,
            facing=facing,
            view=view,
        )
        corners = tuple((float(p[0]), float(p[1]), float(p[2])) for p in points)
        self._planes.append(
            Plane(
                texture=buffer.color,
                corners=corners,
                order=order,
                gloss=gloss,
                cull=cull,
                # 反転を含むかは置き方の向きの符号で見る（向かせる回しと傾きは符号を変えない）
                mirrored=bool(
                    np.linalg.det(plane_pose(placing, frame, turning, mirror or turning)[:3, :3])
                    < 0.0
                ),
            )
        )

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
        lighting: Lighting | None = None,
        bloom: Bloom | None = None,
        depth_blur: float = 0.0,
        quality: str = "high",
        resolution: tuple[int, int] = (1920, 1080),
        keep: bool = False,
        upto: int | None = None,
    ) -> None:
        """集めた板を ``target``（透明から始めた合成先）へ描く

        ``depth_blur`` はカメラ制御の深度ぼけ、``quality`` は 3D の品質（standard / high）
        ``keep`` なら描いた後も板を残す 撮る途中で、それまでに撮った絵を画面として読む物
        （フレームバッファ・スクリプトの画面）に渡すために使う ``upto`` を渡すと、その数
        （:attr:`count`）までに集めた板だけを描く（板は残す） 直前オブジェクトが下の物を描き
        直すとき、下の物を撮った時の画面を作り直すため
        """
        planes = self._planes if upto is None else self._planes[:upto]
        if planes:
            self._draw(
                target,
                planes,
                view,
                mix=mix,
                lighting=lighting,
                bloom=bloom,
                depth_blur=depth_blur,
                quality=quality,
                resolution=resolution,
            )
        if not keep and upto is None:
            self._planes = []
            self._used = max(self._used, self._captured)

    def _draw(
        self,
        target: Compositor,
        planes: list[Plane],
        view: CameraView,
        *,
        mix: bool,
        lighting: Lighting | None,
        bloom: Bloom | None,
        depth_blur: float,
        quality: str,
        resolution: tuple[int, int],
    ) -> None:
        """``planes`` を ``target`` へ描き、光・深度ぼけ・ブルームの仕上げを当てる"""
        if self._scene is None:
            self._scene = DepthScene()
        shadow_size, shadow_reach, samples = QUALITY.get(quality, QUALITY["high"])
        # ブルームは光が 1 を超えた所だけをにじませる 光源が無ければ何もにじまない（AviUtl2）
        glowing = bloom is not None and lighting is not None
        self._scene.render(
            target.canvas,
            planes,
            view,
            mix=mix,
            lighting=lighting,
            linear=not target.encoded,
            shadow_size=shadow_size,
            shadow_reach=shadow_reach,
            glow=glowing,
            soft_depth=depth_blur > 0.0,
        )
        scale = target.height / max(resolution[1], 1)
        if depth_blur > 0.0:
            if self._finish is None:
                self._finish = SceneFinish()
            focus = float(np.linalg.norm(np.subtract(view.target, view.eye)))
            strength = depth_blur * DEPTH_BLUR_SCALE * scale
            to_view = view.view_matrix()
            depths = [
                float((to_view @ np.array([*corner, 1.0]))[2])
                for plane in planes
                for corner in plane.corners
            ]
            self._finish.depth_blur(
                target.canvas,
                self._scene.soft_depth_texture,
                far=FAR,
                focus=focus,
                strength=strength,
                radius=blur_reach(strength, focus, depths),
                samples=samples,
            )
        if bloom is not None and glowing:
            if self._finish is None:
                self._finish = SceneFinish()
            self._finish.bloom(
                target.canvas,
                self._scene.glow_texture,
                strength=bloom.strength,
                spread=bloom.spread,
                scale=scale,
                linear=not target.encoded,
            )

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
        if self._finish is not None:
            self._finish.release()
            self._finish = None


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
