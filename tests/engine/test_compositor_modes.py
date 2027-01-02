"""合成モードの追加分と、奥行きのある配置

合成モードは数値で押さえる 混ぜ方を取り違えても「少し色が違う」にしか
見えず、配布物の見た目と並べるまで気付けない 奥行きは、四隅がどこへ来るかで
押さえる
"""

from __future__ import annotations

from collections.abc import Iterator

import numpy as np
import pytest
from OpenGL import GL

from sashimono.engine.gpu import (
    BlendMode,
    Compositor,
    GLContextError,
    OffscreenGLContext,
    Placement,
    Texture,
    Transform,
)
from sashimono.engine.gpu.glutil import Framebuffer
from sashimono.engine.gpu.projection import (
    CAMERA_DISTANCE,
    Corners,
    homography,
    project,
    rotate,
)


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _corners(transform: Transform, *sizes: int) -> Corners:
    corners = transform.corners(sizes[0], sizes[1], sizes[2], sizes[3])
    assert corners is not None
    return corners


def _solid(width: int, height: int, value: int) -> np.ndarray:
    image = np.full((height, width, 4), value, dtype=np.uint8)
    image[..., 3] = 255
    return image


def _mix(gl_context: OffscreenGLContext, below: int, above: int, mode: str) -> int:
    with gl_context:
        compositor = Compositor(8, 8)
        try:
            return _mix_on(compositor, below, above, mode)
        finally:
            compositor.release()


def _mix_on(compositor: Compositor, below: int, above: int, mode: str) -> int:
    """今ある合成器で重ねる 何十通りも見る試験が、そのたびにシェーダを組み直さないため（#687）"""
    base = Texture.from_array(_solid(8, 8, below))
    top = Texture.from_array(_solid(8, 8, above))
    compositor.begin()
    compositor.draw(base)
    compositor.draw(top, blend=mode)
    result = compositor.read()
    base.release()
    top.release()
    return int(result[4, 4, 0])


def _linear(value: int) -> float:
    c = value / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _encoded(value: float) -> int:
    c = min(max(value, 0.0), 1.0)
    return round((c * 12.92 if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055) * 255)


class TestShaderBlends:
    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            (BlendMode.LIGHTEN, max),
            (BlendMode.DARKEN, min),
        ],
    )
    def test_compare_keeps_one_side(
        self, gl_context: OffscreenGLContext, mode: str, expected: object
    ) -> None:
        # 取り違えると、比較(明) で暗い方が残るような反対の絵になる
        assert _mix(gl_context, 60, 200, mode) == expected(60, 200)  # type: ignore[operator]
        assert _mix(gl_context, 200, 60, mode) == expected(60, 200)  # type: ignore[operator]

    def test_subtract_never_goes_negative(self, gl_context: OffscreenGLContext) -> None:
        # 負の値が残ると、次に加算したときに下の絵が暗く沈む
        assert _mix(gl_context, 60, 200, BlendMode.SUBTRACT) == 0
        # 混ぜる式は符号化した値のまま計算する（AviUtl と YMM4 に合わせた）
        assert abs(_mix(gl_context, 200, 60, BlendMode.SUBTRACT) - (200 - 60)) <= 1

    def test_the_modes_mix_in_srgb(self, gl_context: OffscreenGLContext) -> None:
        # リニアで混ぜると、乗算やスクリーンの中間が配布物と違う明るさになる
        assert abs(_mix(gl_context, 200, 100, BlendMode.MULTIPLY) - round(200 * 100 / 255)) <= 2
        screen = 255 - (255 - 200) * (255 - 100) / 255
        assert abs(_mix(gl_context, 200, 100, BlendMode.SCREEN) - round(screen)) <= 2
        assert abs(_mix(gl_context, 200, 100, BlendMode.ADD) - 255) <= 1

    @pytest.mark.parametrize("encoded", [False, True], ids=["linear", "srgb"])
    def test_replacing_keeps_the_picture_colour(
        self, gl_context: OffscreenGLContext, encoded: bool
    ) -> None:
        """置き換えは、上の絵の色をそのまま置く sRGB で重ねるキャンバスでも暗くならない

        sRGB のキャンバスへリニアの値のまま混ぜると、灰色 128 が 55 ほどまで沈む
        （#191 のレビュー 事前乗算で読むように変えたときに符号化が抜けた）
        """
        with gl_context:
            compositor = Compositor(8, 8, encoded=encoded)
            base = Texture.from_array(_solid(8, 8, 30))
            top = Texture.from_array(_solid(8, 8, 128))
            compositor.begin()
            compositor.draw(base)
            compositor.draw(top, blend=BlendMode.REPLACE)
            result = compositor.read()
            compositor.release()
            base.release()
            top.release()
        assert abs(int(result[4, 4, 0]) - 128) <= 1

    def test_overlay_follows_the_backdrop(self, gl_context: OffscreenGLContext) -> None:
        # 暗い下地では乗算、明るい下地ではスクリーンになる 反対にすると
        # コントラストを強めるはずが弱める
        assert abs(_mix(gl_context, 40, 180, BlendMode.OVERLAY) - round(2 * 40 * 180 / 255)) <= 2
        screen = 255 - 2 * (255 - 230) * (255 - 180) / 255
        assert abs(_mix(gl_context, 230, 180, BlendMode.OVERLAY) - round(screen)) <= 2

    def test_every_mode_has_a_way_to_draw(self, gl_context: OffscreenGLContext) -> None:
        # 一覧にあるのに描き方が無いと、選んでも通常と同じに見える
        # 比較(明)(暗) はどちらが上かで通常と重なるので、上下を入れ替えた組も見る
        pairs = ((100, 150), (150, 100))
        with gl_context:
            compositor = Compositor(8, 8)
            try:
                mixed = {
                    mode: [_mix_on(compositor, below, above, mode) for below, above in pairs]
                    for mode in BlendMode.ALL
                }
            finally:
                compositor.release()
        for mode, values in mixed.items():
            # 輝度は上の明るさを下の色へ移す 灰色どうしでは上の色そのものになり、通常と重なる
            if mode in (BlendMode.NORMAL, BlendMode.LUMINOSITY):
                continue
            assert values != mixed[BlendMode.NORMAL], f"{mode} が通常と同じ"

    def test_extended_modes_mix_in_srgb(self, gl_context: OffscreenGLContext) -> None:
        # YMM4 の合成は sRGB のまま混ぜる 差の絶対値なら符号化した値の差がそのまま出る
        assert abs(_mix(gl_context, 200, 50, BlendMode.DIFFERENCE) - 150) <= 1
        # ハードミックスは足して 1 を超えるかどうかで白か黒
        assert _mix(gl_context, 200, 100, BlendMode.HARD_MIX) >= 254
        assert _mix(gl_context, 100, 100, BlendMode.HARD_MIX) <= 1


class TestOverUnit:
    """1 を越える色を受け取る重ね方（#648）は、1 以下の色ならふつうの重ね方と同じ絵になる

    1 を越える絵は素材からは作れないので、越えた分の効き方は色ずれの B の組を描く試験
    （tests/compat/test_aviutl_glow_noise_shift.py）で見る ここでは下の絵に溜まった 1 を越える
    値（リニアの標準のグローなどが残す物）を、浮動小数の画面を直に塗って作る
    """

    @staticmethod
    def _canvas(compositor: Compositor) -> np.ndarray:
        """合成途中の画面を浮動小数のまま（事前乗算 8 ビットへ丸めると 1 を越えた分が見えない）"""
        GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, compositor.canvas.handle)
        raw = GL.glReadPixels(0, 0, compositor.width, compositor.height, GL.GL_RGBA, GL.GL_FLOAT)
        return np.frombuffer(raw, dtype=np.float32).reshape(compositor.height, compositor.width, 4)

    def _draw(
        self,
        gl_context: OffscreenGLContext,
        blend: str,
        *,
        encoded: bool,
        background: tuple[float, float, float, float],
        hdr: float | None = None,
    ) -> np.ndarray:
        rng = np.random.default_rng(648)
        # 下も上も半透明の色の絵 透明な所・不透明な所・半端な所が混ざる
        below = rng.integers(0, 256, (16, 16, 4), dtype=np.uint8)
        above = rng.integers(0, 256, (16, 16, 4), dtype=np.uint8)
        above[:4, :, 3] = 0
        above[4:8, :, 3] = 255
        with gl_context:
            compositor = Compositor(16, 16, encoded=encoded)
            base = Texture.from_array(below)
            top = Texture.from_array(above)
            plate = Framebuffer(16, 16)
            compositor.begin(background)
            if hdr is None:
                compositor.draw(base)
            else:
                # 1 を越える値の溜まった下の絵 事前乗算のまま置くので、値はそのまま画面へ入る
                plate.bind(clear=(hdr, hdr, hdr, 1.0))
                compositor.draw_handle(
                    plate.color, Placement(0.0, 0.0, 16.0, 16.0), flip=False, premultiplied=True
                )
            compositor.draw(top, opacity=0.7, blend=blend)
            result = self._canvas(compositor).copy()
            compositor.release()
            plate.release()
            base.release()
            top.release()
        return result

    @pytest.mark.parametrize("encoded", [False, True], ids=["linear", "srgb"])
    @pytest.mark.parametrize(
        "background", [(0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0, 0.0)], ids=["black", "clear"]
    )
    def test_colours_up_to_one_look_the_same(
        self,
        gl_context: OffscreenGLContext,
        encoded: bool,
        background: tuple[float, float, float, float],
    ) -> None:
        # 下の絵を写して混ぜる道へ替えても、今の作品の見た目は変えない 透明な画面から始めると
        # 半透明どうしの不透明度の足し方まで比べられる（黒の上では下の不透明度がいつも 1）
        normal = self._draw(gl_context, BlendMode.NORMAL, encoded=encoded, background=background)
        over = self._draw(gl_context, BlendMode.OVER_UNIT, encoded=encoded, background=background)
        assert np.abs(normal - over).max() <= 1.0 / 255.0

    @pytest.mark.parametrize("encoded", [False, True], ids=["linear", "srgb"])
    @pytest.mark.parametrize("blend", [BlendMode.OVER_UNIT, BlendMode.OVER_UNIT_KEEP])
    def test_a_bright_backdrop_is_not_cut(
        self, gl_context: OffscreenGLContext, encoded: bool, blend: str
    ) -> None:
        # 上の色が 1 以下なら、下の絵に溜まった 1 を越える値も止めない 止めると、越える色を
        # 出す効果の強さが 0 でも、道が替わるだけで下の明るい所が暗くなる
        clear = (0.0, 0.0, 0.0, 0.0)
        normal = self._draw(
            gl_context, BlendMode.NORMAL, encoded=encoded, background=clear, hdr=2.0
        )
        over = self._draw(gl_context, blend, encoded=encoded, background=clear, hdr=2.0)
        assert normal[..., :3].max() > 1.2
        assert np.abs(normal - over).max() <= 1.0 / 255.0

    @pytest.mark.parametrize("encoded", [False, True], ids=["linear", "srgb"])
    def test_light_is_added_to_the_picture_below(
        self, gl_context: OffscreenGLContext, encoded: bool
    ) -> None:
        # 薄い光を、足して白で切ってから不透明度で混ぜると、明るい絵の上で弱くなる
        # リニアの作品でも同じ量（sRGB の値）を足す 違うと、設定で光の強さが変わる
        def lit(level: int, alpha: int) -> float:
            with gl_context:
                compositor = Compositor(8, 8, encoded=encoded)
                base = Texture.from_array(np.full((8, 8, 4), (*[level] * 3, 255), dtype=np.uint8))
                top = Texture.from_array(np.full((8, 8, 4), (*[255] * 3, alpha), dtype=np.uint8))
                compositor.begin((0.0, 0.0, 0.0, 1.0))
                compositor.draw(base)
                compositor.draw(top, blend=BlendMode.ADD_LIGHT)
                result = float(compositor.read()[4, 4, 0])
                compositor.release()
                base.release()
                top.release()
            return result

        assert lit(192, 30) == pytest.approx(222.0, abs=1.0)
        assert lit(230, 20) == pytest.approx(250.0, abs=1.0)
        assert lit(230, 60) == 255.0

    def test_light_looks_the_same_whatever_is_put_below_first(
        self, gl_context: OffscreenGLContext
    ) -> None:
        # 透明な所へ描いて後から黒を敷いた光は、黒の上へ描いた光と同じ明るさ 食い違うと、
        # リニアの作品で、シーンの中や透過で書き出した光だけが明るくなる（26 が 89 に見えた）
        def shown(encoded: bool, base_alpha: int, alpha: int) -> tuple[float, float]:
            with gl_context:
                compositor = Compositor(8, 8, encoded=encoded)
                black = Compositor(8, 8, encoded=encoded)
                base = Texture.from_array(
                    np.full((8, 8, 4), (128, 128, 128, base_alpha), dtype=np.uint8)
                )
                top = Texture.from_array(np.full((8, 8, 4), (*[255] * 3, alpha), dtype=np.uint8))
                compositor.begin((0.0, 0.0, 0.0, 0.0))
                found = []
                full = Placement(0.0, 0.0, 8.0, 8.0)
                compositor.draw(base)
                for draw in (False, True):
                    if draw:
                        compositor.draw(top, blend=BlendMode.ADD_LIGHT)
                    black.begin((0.0, 0.0, 0.0, 1.0))
                    black.draw_handle(compositor.canvas.color, full, flip=False, premultiplied=True)
                    found.append(float(black.read()[4, 4, 0]))
                compositor.release()
                black.release()
                base.release()
                top.release()
            return found[0], found[1]

        for base_alpha in (0, 128, 255):
            for alpha in (26, 77):
                for encoded in (True, False):
                    before, after = shown(encoded, base_alpha, alpha)
                    # 半透明の下地は、光を足す前からリニアと sRGB で見え方が違う（64 と 90）
                    # 増えた量はどちらも光の量と同じ
                    assert after - before == pytest.approx(alpha, abs=1.5), (base_alpha, encoded)

    @pytest.mark.parametrize("encoded", [False, True], ids=["linear", "srgb"])
    def test_two_lights_add_up_as_measured(
        self, gl_context: OffscreenGLContext, encoded: bool
    ) -> None:
        """AviUtl2 に同じ光を 2 枚重ねさせた明るさ（``fad_twice_*``） 何も無い所の 2 枚目は
        重ねた後の不透明度で止まる 黒の上と同じに足すと、重なった光だけが明る過ぎる"""

        def shown(alpha: int, under: float) -> float:
            compositor.begin((0.0, 0.0, 0.0, under))
            top = Texture.from_array(np.full((8, 8, 4), (*[255] * 3, alpha), dtype=np.uint8))
            for _ in range(2):
                compositor.draw(top, blend=BlendMode.ADD_LIGHT)
            compositor.underlay((0.0, 0.0, 0.0, 1.0))
            top.release()
            return float(compositor.read()[4, 4, 0])

        with gl_context:
            compositor = Compositor(8, 8, encoded=encoded)
            for alpha, bare, black in (
                (20, 38.5, 40.7),
                (40, 73.6, 80.5),
                (80, 133.9, 160.0),
                (128, 191.7, 255.0),
                (200, 242.7, 255.0),
            ):
                assert shown(alpha, 0.0) == pytest.approx(bare, abs=1.5), alpha
                assert shown(alpha, 1.0) == pytest.approx(black, abs=1.5), alpha
            compositor.release()

    @pytest.mark.parametrize("encoded", [False, True], ids=["linear", "srgb"])
    def test_light_does_not_darken_a_bright_backdrop(
        self, gl_context: OffscreenGLContext, encoded: bool
    ) -> None:
        # 下の絵に溜まった 1 を越える値を白で止めると、光の届いた所だけが暗く沈む
        clear = (0.0, 0.0, 0.0, 0.0)
        drawn = self._draw(
            gl_context, BlendMode.ADD_LIGHT, encoded=encoded, background=clear, hdr=2.0
        )
        assert drawn[..., :3].min() >= 2.0 - 1.0 / 255.0


class TestProjection:
    def test_nothing_moves_when_flat(self) -> None:
        # 平らな板の四隅が動くと、今までの見た目が変わる
        corners = _corners(Transform(), 100, 50, 400, 200)
        assert corners == ((150.0, 75.0), (250.0, 75.0), (250.0, 125.0), (150.0, 125.0))

    def test_going_deeper_makes_it_smaller(self) -> None:
        # 奥へ置いたものが小さくならないと、奥行きのあるスクリプトが平らに見える
        near = _corners(Transform(), 100, 100, 400, 400)
        far = _corners(Transform(z=CAMERA_DISTANCE), 100, 100, 400, 400)
        assert far[1][0] - far[0][0] == pytest.approx((near[1][0] - near[0][0]) / 2)

    def test_tilting_backwards_narrows_the_top(self) -> None:
        # X 軸の正で上端が奥へ倒れる 逆だと、起き上がる動きが倒れる動きになる
        corners = _corners(Transform(rotation_x=45), 200, 200, 800, 800)
        top = corners[1][0] - corners[0][0]
        bottom = corners[2][0] - corners[3][0]
        assert top < bottom

    def test_quarter_turn_about_y_is_edge_on(self) -> None:
        # 真横を向いた板は幅が無い このとき射影変換は解けず、描かない
        corners = _corners(Transform(rotation_y=90), 200, 200, 800, 800)
        assert corners[0][0] == pytest.approx(corners[1][0])
        source = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0))
        assert homography(source, corners) is None

    def test_rotation_directions(self) -> None:
        # 右の点を Z で回すと下へ（画面上で時計回り）
        x, y, _ = rotate((1.0, 0.0, 0.0), 0, 0, 90)
        assert (round(x, 6), round(y, 6)) == (0.0, 1.0)
        # 右端を Y で回すと奥へ
        _, _, z = rotate((1.0, 0.0, 0.0), 0, 90, 0)
        assert z == pytest.approx(1.0)

    def test_rotation_order_is_z_then_y_then_x(self) -> None:
        # AviUtl2 は Z → Y → X の順に回す（#593 で 3 軸を回した板を描かせて比べた）
        # 順を違えると、2 軸以上を回す利用者の台本の板が別の向きになる
        # 右の点を Z で 90 度回すと下へ来て、その後の Y の回転では動かない
        x, y, z = rotate((1.0, 0.0, 0.0), 0, 90, 90)
        assert (round(x, 6), round(y, 6), round(z, 6)) == (0.0, 1.0, 0.0)

    def test_points_behind_the_camera_are_not_projected(self) -> None:
        # カメラを越えた点を丸めて写すと、板が巨大な四角形になって画面を覆う
        assert project((10.0, 0.0, -CAMERA_DISTANCE * 2), 100, 100) is None
        assert project((10.0, 0.0, -CAMERA_DISTANCE), 100, 100) is None
        near = project((10.0, 0.0, -CAMERA_DISTANCE + 2), 100, 100)
        assert near is not None
        assert np.isfinite(near[0])

    def test_a_board_crossing_the_camera_is_not_drawn(self) -> None:
        # 1 つの隅でもカメラを越えたら、残りの隅だけで形を作らない
        assert Transform(z=-CAMERA_DISTANCE).corners(100, 100, 400, 400) is None
        crossing = Transform(z=-CAMERA_DISTANCE + 10, rotation_x=80)
        assert crossing.corners(400, 400, 400, 400) is None

    def test_an_unsolvable_homography_is_none(self) -> None:
        # 解けない四隅で例外を投げると、描画が止まって画面が固まる
        flat = ((0.0, 0.0), (0.0, 0.0), (0.0, 0.0), (0.0, 0.0))
        assert homography(flat, flat) is None


class TestMappedDraw:
    def test_a_trapezoid_is_filled_in_perspective(self, gl_context: OffscreenGLContext) -> None:
        # 上が狭い台形へ貼る 上の行は狭く、下の行は広く塗られる 塗られないと、
        # 傾けた板や drawpoly がまったく映らない
        with gl_context:
            compositor = Compositor(64, 64)
            texture = Texture.from_array(_solid(16, 16, 255))
            compositor.begin()
            drawn = compositor.draw_mapped(
                texture.handle,
                source=Placement(0, 0, 16, 16),
                anchor=Placement(0, 0, 16, 16),
                corners=((24.0, 8.0), (40.0, 8.0), (60.0, 56.0), (4.0, 56.0)),
            )
            result = compositor.read()
            compositor.release()
            texture.release()

        assert drawn
        top = int((result[10, :, 0] > 128).sum())
        bottom = int((result[54, :, 0] > 128).sum())
        assert 0 < top < bottom
        assert result[2, 32, 0] < 16

    def test_a_cut_out_is_read_in_perspective(self, gl_context: OffscreenGLContext) -> None:
        # drawpoly の切り出す四隅（uv）が台形なら、四角形へ射影で読む（#593） 四隅を線形に
        # 混ぜると、2 つの三角形の境（対角線）で絵が折れて、ページめくりの紙に筋が出た
        # 左右対称の台形を切り出すと、絵の真ん中の縦の線は射影なら真ん中にまっすぐ出る
        # 三角形ごとに線形に混ぜると、上の方で左へ寄って折れる（y=0.2 で x=0.4）
        stripes = np.zeros((32, 32, 4), dtype=np.uint8)
        stripes[..., 3] = 255
        stripes[:, 15:17, 0] = 255
        with gl_context:
            compositor = Compositor(32, 32)
            texture = Texture.from_array(stripes)
            compositor.begin((0.0, 0.0, 0.0, 1.0))
            full = Placement(0, 0, 32, 32)
            compositor.draw_mapped(
                texture.handle,
                source=full,
                anchor=full,
                corners=((0.0, 0.0), (32.0, 0.0), (32.0, 32.0), (0.0, 32.0)),
                uv=((0.25, 0.0), (0.75, 0.0), (1.0, 1.0), (0.0, 1.0)),
            )
            result = compositor.read()
            compositor.release()
            texture.release()
        # 黒一色でも argmax は 0 で揃うので、どの行にも線があることを先に見る
        assert all(int(result[row, :, 0].max()) > 128 for row in range(2, 30))
        centres = [float(np.argmax(result[row, :, 0])) for row in range(2, 30)]
        assert max(centres) - min(centres) <= 1.0, centres
        # 上は絵の半分の幅を引き伸ばすので線が太く、下は絵の全体なので細い 台形を捨てて
        # 絵全体を貼ると上下が同じ太さになる
        top = int((result[3, :, 0] > 128).sum())
        bottom = int((result[28, :, 0] > 128).sum())
        assert top > bottom, (top, bottom)

    def test_a_flat_cut_out_keeps_its_row(self, gl_context: OffscreenGLContext) -> None:
        # 四隅が一直線に潰れた切り出し（絵の 1 行を引き伸ばす）は射影変換に解けない 解けないと
        # 前は絵全体を貼っていた 指定した行の色が四角形いっぱいに出ること
        picture = np.zeros((32, 32, 4), dtype=np.uint8)
        picture[..., 3] = 255
        picture[8, :, 0] = 255
        row = 8.5 / 32
        with gl_context:
            compositor = Compositor(32, 32)
            texture = Texture.from_array(picture)
            compositor.begin((0.0, 0.0, 0.0, 1.0))
            full = Placement(0, 0, 32, 32)
            compositor.draw_mapped(
                texture.handle,
                source=full,
                anchor=full,
                corners=((0.0, 0.0), (32.0, 0.0), (32.0, 32.0), (0.0, 32.0)),
                uv=((0.0, row), (1.0, row), (1.0, row), (0.0, row)),
            )
            result = compositor.read()
            compositor.release()
            texture.release()
        assert int(result[..., 0].min()) > 200

    def test_blend_modes_work_on_a_quad_too(self, gl_context: OffscreenGLContext) -> None:
        # 四角形の描画だけ合成モードを無視すると、傾けた板だけ通常で重なる
        with gl_context:
            compositor = Compositor(16, 16)
            base = Texture.from_array(_solid(16, 16, 200))
            top = Texture.from_array(_solid(16, 16, 60))
            compositor.begin()
            compositor.draw(base)
            full = Placement(0, 0, 16, 16)
            compositor.draw_mapped(
                top.handle,
                source=full,
                anchor=full,
                corners=((0.0, 0.0), (16.0, 0.0), (16.0, 16.0), (0.0, 16.0)),
                blend=BlendMode.LIGHTEN,
            )
            result = compositor.read()
            compositor.release()
            base.release()
            top.release()
        assert int(result[8, 8, 0]) == 200


class TestContentBox:
    """合成途中の絵のどこに中身があるか（場面切り替えの場面の絵の範囲に使う）"""

    def test_the_box_is_where_the_picture_is_in_image_rows(
        self, gl_context: OffscreenGLContext
    ) -> None:
        # GL の行は下から数える 上下を取り違えると、場面の図形の上端と下端が入れ替わり、
        # 中心点の「下端」で回す場面切り替えが図形の上端で回る
        with gl_context:
            compositor = Compositor(40, 20)
            patch = Texture.from_array(_solid(10, 4, 255))
            compositor.begin((0.0, 0.0, 0.0, 0.0))
            compositor.draw(patch, placement=Placement(5.0, 2.0, 10.0, 4.0))
            box = compositor.content_box()
            compositor.begin((0.0, 0.0, 0.0, 0.0))
            empty = compositor.content_box()
            compositor.release()
            patch.release()
        assert box == (5, 2, 15, 6)
        assert empty is None

    def test_a_faint_picture_still_has_a_box(self, gl_context: OffscreenGLContext) -> None:
        """8 ビットへ丸めると 0 になるほど薄い絵でも、範囲を持つ

        キャンバスを 8 ビットで読んでから測ると、薄い場面が空に見え、回転やタイルが
        画面全体を基準にしてしまう
        """
        with gl_context:
            compositor = Compositor(40, 20)
            patch = Texture.from_array(_solid(10, 4, 255))
            compositor.begin((0.0, 0.0, 0.0, 0.0))
            compositor.draw(patch, placement=Placement(20.0, 10.0, 10.0, 4.0), opacity=0.001)
            faint = compositor.content_box()
            compositor.release()
            patch.release()
        assert faint == (20, 10, 30, 14)
