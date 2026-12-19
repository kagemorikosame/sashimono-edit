"""AviUtl2 に描かせて測った カラーキー・極座標変換・レンズブラー・モーションブラー（#599 #601 #603）

測った絵は ``tools/aviutl_filter_probes.py --key-polar-blur`` の見本を AviUtl2 v2.1.6a に
書き出させた物 決まりの数をここへ定数で持ち、読み込みと描き方がその数を出すかを見る
効き方が今の描き方と違う物は「AviUtl2 と同じ効き方」の選択肢を足し、読み込んだ物だけが使う
既定は前からの描き方なので、前から作った作品（.sme）の見た目は変わらない
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from sashimono.compat.aviutl.exo import ExoEntry
from sashimono.compat.aviutl.mapping import _filter
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.commands import AddMedia
from sashimono.core.commands.fixed import with_fixed_items
from sashimono.core.io.presets import FORMAT_VERSION as PRESET_VERSION
from sashimono.core.io.presets import Preset
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Keyframe,
    MediaItem,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.sources import SHAPE
from sashimono.effects.spec import SelectSpec
from sashimono.engine.decode import probe_media
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer

WIDTH, HEIGHT = 600, 600

#: カラーキーの見本の基準色（8 ビット）
KEY = (140, 100, 120)


def _entry(name: str, **params: str) -> ExoEntry:
    return ExoEntry(name=name, params=params)


def _mapped(name: str, **params: str) -> tuple[Effect, CompatibilityReport]:
    report = CompatibilityReport()
    effect = _filter(_entry(name, **params), (), report)
    assert effect is not None
    return effect, report


def _value(value: object) -> float:
    assert isinstance(value, AnimatedValue)
    return value.at(0)


# --- 読み込み ------------------------------------------------------------------------------


class TestReading:
    def test_the_colour_key_reads_both_ranges(self) -> None:
        # 前は 色差範囲 400 を色の差の % へ入れて上限 100 に張り付き、絵が全部抜けた
        effect, report = _mapped(
            "カラーキー", 輝度範囲="400", 色差範囲="300", 境界補正="0", 基準色="8c6478"
        )
        assert effect.kind == "color_key"
        assert effect.params["measure"] == "luma_chroma"
        assert _value(effect.params["luma_range"]) == 400.0
        assert _value(effect.params["chroma_range"]) == 300.0
        assert effect.params["feather"] is False
        assert effect.enabled
        assert not report.lines()

    def test_a_colour_key_without_a_colour_removes_nothing(self) -> None:
        # 名前だけ書いたカラーキー（基準色が空）は AviUtl2 で 3 色の升が全部残った
        effect, _ = _mapped("カラーキー", 輝度範囲="400", 色差範囲="400", 境界補正="1", 基準色="")
        assert not effect.enabled

    def test_the_polar_transform_reads_every_item(self) -> None:
        # 拡大率・回転・渦巻を落とすと、AviUtl2 で大きく回した輪が元の大きさと向きで出る
        effect, report = _mapped(
            "極座標変換", 中心幅="10", 拡大率="200.00", 回転="90.00", 渦巻="1.000"
        )
        assert effect.params["fit"] == "perimeter"
        assert _value(effect.params["zoom"]) == 200.0
        assert _value(effect.params["rotation"]) == 90.0
        # 渦巻 は外の端で何周ねじるか 1 で 1 周（前は 1 度として読んでいた）
        assert _value(effect.params["twist"]) == 360.0
        assert not report.lines()

    def test_a_polar_zoom_below_a_hundred_is_a_hundred(self) -> None:
        # 拡大率 50 の絵は 100 と 1 画素も違わなかった
        effect, _ = _mapped("極座標変換", 拡大率="50.00")
        assert _value(effect.params["zoom"]) == 100.0

    def test_the_lens_blur_reads_the_light_and_the_shape(self) -> None:
        # 光の強さを落とすと明るい点が 151 のところ 64 ほどに沈み、形は円のままになる
        effect, report = _mapped("レンズブラー", 範囲="5", 光の強さ="32.0", 形状="六角形")
        assert effect.params["method"] == "aviutl2"
        assert _value(effect.params["light"]) == 32.0
        assert effect.params["shape"] == "hexagon"
        # 明るさの倍率は元のまま 光の強さを入れると暗い板になっていた（#170）
        assert _value(effect.params["brightness"]) == 100.0
        assert not report.lines()

    def test_an_unknown_lens_shape_is_recorded(self) -> None:
        # 八角形 は AviUtl2 でも円のまま描かれた（本体の知らない名前）
        _, report = _mapped("レンズブラー", 範囲="5", 形状="八角形")
        assert any("形状" in line for line in report.lines())

    def test_the_motion_blur_becomes_a_shutter_blur(self) -> None:
        # 前は残像へ写していて、動きに沿うぶれでなく前のフレームの写しが並んだ
        effect, report = _mapped("モーションブラー", 間隔="1.00", 分解能="10", 残像="0")
        assert effect.kind == "motion_blur"
        assert _value(effect.params["shutter"]) == 1.0
        assert effect.params["samples"] == 10
        assert not report.lines()

    @pytest.mark.parametrize(
        ("name", "params"),
        [
            ("カラーキー", {"基準色": "8c6478"}),
            ("極座標変換", {"拡大率": "100.00"}),
            ("レンズブラー", {"範囲": "5"}),
        ],
    )
    def test_a_preset_with_the_aviutl2_way_is_refused_by_older_versions(
        self, name: str, params: dict[str, str]
    ) -> None:
        # 0.2.9 までの本体は足した欄を捨てて前の描き方で黙って当てるので、版 4 で書く
        # 前の描き方のままの物は前と同じ版で、前の版でもこれまでどおり読める
        effect, _ = _mapped(name, **params)
        written = Preset(name="互換", effects=(effect,)).to_dict()
        assert written["version"] == PRESET_VERSION == 4
        assert Preset.from_dict(json.loads(json.dumps(written))).effects == (effect,)
        plain = Preset(name="前と同じ", effects=(Effect(effect.kind),)).to_dict()
        assert plain["version"] == 1

    def test_the_preset_ways_match_the_effects(self) -> None:
        # 版を決める表とエフェクトの選択肢がずれると、新しい描き方のプリセットが前の版へ黙って届く
        from sashimono.core.io.presets import _WAYS

        for kind, (name, ways) in _WAYS.items():
            spec = registry.require(kind).spec(name)
            assert isinstance(spec, SelectSpec)
            assert {key for key, _ in spec.choices} - {spec.default_value()} == ways

    @pytest.mark.parametrize(
        ("kind", "name", "old"),
        [
            ("color_key", "measure", "distance"),
            ("polar", "fit", "height"),
            ("lens_blur", "method", "rings"),
        ],
    )
    def test_an_old_project_keeps_the_old_look(self, kind: str, name: str, old: str) -> None:
        # 足した欄の無い前の .sme は、前からの描き方で開く
        assert registry.require(kind).normalize({})[name] == old


# --- 描き方 --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _render(gl: OffscreenGLContext, project: Project, frame: int = 0) -> np.ndarray:
    renderer = FrameRenderer(project, context=gl)
    try:
        return np.asarray(renderer.render(frame))[..., :3]
    finally:
        renderer.close()


def _one_clip(clip: Clip, base: Project | None = None) -> Project:
    project = base or Project.create(
        ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(60))
    )
    track = Track(kind=TrackKind.VIDEO, clips=(clip,))
    return project.with_timeline(replace(project.timeline, tracks=(track,)))


def _shape(source: GeneratedSource, *effects: Effect) -> Project:
    return _one_clip(Clip(timeline_start=0, duration=60, source=source, effects=effects))


def _square(colour: tuple[int, int, int], size: int = 100) -> GeneratedSource:
    return SHAPE.create(
        shape="rect", width=size, height=size, color=(*(c / 255.0 for c in colour), 1.0)
    )


def _write_png(path: Path, rgb: np.ndarray) -> Path:
    from PySide6.QtGui import QImage

    height, width = rgb.shape[:2]
    rgba = np.dstack([rgb, np.full((height, width), 255, np.uint8)]).copy()
    image = QImage(rgba.data, width, height, width * 4, QImage.Format.Format_RGBA8888)
    assert image.save(str(path))
    return path


def _picture(path: Path, *effects: Effect) -> Project:
    """画像を等倍で画面の真ん中に置く"""
    media: MediaItem = probe_media(path)
    base = AddMedia(media).apply(
        Project.create(ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(60)))
    )
    placed = with_fixed_items(
        Clip(timeline_start=0, duration=60, media_id=media.id, native_size=True), picture=True
    )
    return _one_clip(replace(placed, effects=(*effects, *placed.effects)), base)


class TestColourKey:
    """輝度と Cb Cr を 5 段ずつずらした升で測った（BT.601 0〜4096 の段 未満で抜ける）"""

    @pytest.mark.parametrize(
        ("offset", "removed"),
        [
            # 輝度だけ 3 色へ同じ量 400 は 8 ビットで 25 段に当たり、20 は抜けて 25 と 30 は残った
            # 25 は境から 0.1 段しか離れず、GPU の丸めで抜けうる（llvmpipe）ので 30 で見る
            ((20, 20, 20), True),
            ((30, 30, 30), False),
            # Cb だけ（BT.601 で Y と Cr を動かさない向き） 20 段目が抜け、25 段目（境から
            # 1 段の 401）と 30 段目が残った 25 段目は輝度と同じわけで 30 段目で見る
            ((0, -7, 35), True),
            ((0, -10, 53), False),
        ],
    )
    def test_the_ranges_match_aviutl2(
        self, gl: OffscreenGLContext, offset: tuple[int, int, int], removed: bool
    ) -> None:
        # 境を 1 段でも取り違えると、基準色に近い肌や服の色まで抜けたり残ったりする
        key, _ = _mapped(
            "カラーキー", 輝度範囲="400", 色差範囲="400", 境界補正="0", 基準色="8c6478"
        )
        colour = (KEY[0] + offset[0], KEY[1] + offset[1], KEY[2] + offset[2])
        image = _render(gl, _shape(_square(colour), key))
        centre = int(image[HEIGHT // 2, WIDTH // 2].max())
        assert (centre == 0) == removed

    def test_a_zero_range_keeps_even_the_key(self, gl: OffscreenGLContext) -> None:
        # 未満で比べないと、範囲 0 で基準色そのものが抜けて AviUtl2 と違う絵になる
        key, _ = _mapped("カラーキー", 輝度範囲="0", 色差範囲="400", 境界補正="0", 基準色="8c6478")
        image = _render(gl, _shape(_square(KEY), key))
        assert int(image[HEIGHT // 2, WIDTH // 2].max()) > 100

    def test_the_border_fix_thins_the_edge_to_two_thirds(self, gl: OffscreenGLContext) -> None:
        # 抜いた所（絵の外も）と接する残った画素は、周り 3x3 の平均 直線の境で 6/9（170）
        key, _ = _mapped(
            "カラーキー", 輝度範囲="400", 色差範囲="400", 境界補正="1", 基準色="000000"
        )
        image = _render(gl, _shape(_square((255, 255, 255)), key))
        row = image[HEIGHT // 2, :, 0].astype(int)
        lit = np.nonzero(row)[0]
        assert row[WIDTH // 2] == 255
        assert row[lit[0]] == pytest.approx(170, abs=3)
        assert row[lit[-1]] == pytest.approx(170, abs=3)


class TestPolar:
    @pytest.mark.parametrize(
        ("size", "diameter"),
        # 周の長さ（幅と高さの和の 2 倍）が円周になる AviUtl2 で 255・255・319・160
        [((300, 100), 255), ((200, 200), 255), ((400, 100), 319), ((200, 50), 160)],
    )
    def test_the_outline_matches_aviutl2(
        self, gl: OffscreenGLContext, size: tuple[int, int], diameter: int
    ) -> None:
        # 絵の高さで巻く前の決まりに戻ると、AviUtl2 で 255 の輪が 200 で描かれる
        polar, _ = _mapped("極座標変換", 中心幅="0", 拡大率="100.00", 回転="0.00", 渦巻="0.000")
        width, height = size
        source = SHAPE.create(shape="rect", width=width, height=height, color=(1.0, 1.0, 1.0, 1.0))
        image = _render(gl, _shape(source, polar))
        lit = np.nonzero(image[HEIGHT // 2, :, 0] >= 128)[0]
        assert lit[-1] + 1 - lit[0] == pytest.approx(diameter, abs=2)

    def test_the_core_widens_the_ring_and_the_hole(self, gl: OffscreenGLContext) -> None:
        # 中心幅 50 の 300x100 は外の直径 355、穴の半径 59（AviUtl2）
        polar, _ = _mapped("極座標変換", 中心幅="50")
        source = SHAPE.create(shape="rect", width=300, height=100, color=(1.0, 1.0, 1.0, 1.0))
        image = _render(gl, _shape(source, polar))
        row = image[HEIGHT // 2, WIDTH // 2 :, 0]
        lit = np.nonzero(row >= 128)[0]
        assert lit[0] == pytest.approx(59, abs=2)
        assert lit[-1] + 1 == pytest.approx(177, abs=2)

    def test_the_rotation_turns_clockwise(self, gl: OffscreenGLContext) -> None:
        # 絵の左端は真上の継ぎ目にあり、反時計回りに巻く 回転 90 で継ぎ目が右（3 時）へ
        polar, _ = _mapped("極座標変換", 回転="90.00")
        rgb = np.zeros((100, 300, 3), np.uint8)
        rgb[:, :150] = (255, 0, 0)
        rgb[:, 150:] = (0, 0, 255)
        image = self._pattern(gl, rgb, polar)
        centre = WIDTH // 2
        # 継ぎ目の時計回りの側（下）が絵の右端の青、反時計回りの側（上）が左端の赤
        assert image[centre + 10, centre + 90, 2] > 200
        assert image[centre - 10, centre + 90, 0] > 200

    def _pattern(self, gl: OffscreenGLContext, rgb: np.ndarray, polar: Effect) -> np.ndarray:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            path = _write_png(Path(folder) / "pattern.png", rgb)
            return _render(gl, _picture(path, polar))


class TestLensBlur:
    """黒地に白い点（半径 6）を範囲 20 でぼかした真ん中の明るさ（AviUtl2）"""

    @pytest.mark.parametrize(("light", "centre"), [(0, 37), (10, 71), (32, 151), (60, 194)])
    def test_the_bright_dot_matches_aviutl2(
        self, gl: OffscreenGLContext, tmp_path: Path, light: int, centre: int
    ) -> None:
        # 明るさの重みが崩れると、夜景の光のぼけが AviUtl2 より暗く平らになる
        lens, _ = _mapped("レンズブラー", 範囲="20", 光の強さ=f"{light}.0", 形状="円")
        y, x = np.mgrid[0:200, 0:200]
        dot = ((x - 100 + 0.5) ** 2 + (y - 100 + 0.5) ** 2 <= 36).astype(np.uint8) * 255
        path = _write_png(tmp_path / "dot.png", np.dstack([dot, dot, dot]))
        image = _render(gl, _picture(path, lens))
        assert int(image[HEIGHT // 2, WIDTH // 2, 0]) == pytest.approx(centre, abs=6)

    def test_a_uniform_area_is_left_alone(self, gl: OffscreenGLContext) -> None:
        # 重みを戻し損ねると、一様な所まで明るさが変わって画面全体の色がずれる
        lens, _ = _mapped("レンズブラー", 範囲="10", 光の強さ="60.0")
        image = _render(gl, _shape(_square((128, 128, 128), 200), lens))
        assert int(image[HEIGHT // 2, WIDTH // 2, 0]) == pytest.approx(128, abs=2)

    def test_the_triangle_points_up(self, gl: OffscreenGLContext, tmp_path: Path) -> None:
        # 点のぼけは絞りの形のまま写る 三角は頂点が上（AviUtl2）
        lens, _ = _mapped("レンズブラー", 範囲="40", 光の強さ="32.0", 形状="三角形")
        y, x = np.mgrid[0:200, 0:200]
        dot = ((x - 100 + 0.5) ** 2 + (y - 100 + 0.5) ** 2 <= 36).astype(np.uint8) * 255
        path = _write_png(tmp_path / "dot.png", np.dstack([dot, dot, dot]))
        image = _render(gl, _picture(path, lens))[..., 0]
        rows = np.nonzero((image > image.max() / 2).any(axis=1))[0]
        above, below = HEIGHT // 2 - rows[0], rows[-1] - HEIGHT // 2
        # 上へ 40 ほど、下へ 23 ほど（測った絵）
        assert above > below + 10


class TestMotionBlur:
    def _moving(self, *effects: Effect) -> Project:
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=-200.0), Keyframe(frame=40, value=200.0))
            )
        )
        return _shape(_square((255, 255, 255), 60), *effects, moving)

    def test_the_trail_spans_the_shutter(self, gl: OffscreenGLContext) -> None:
        # 1 フレームに 10 画素進む シャッター 2 フレームなら後ろへ 20 画素ぶれ、前の端は
        # 今の位置のまま
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)
        sharp = _render(gl, self._moving(), 20)
        blurred = _render(gl, self._moving(blur), 20)
        row_sharp = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0]
        row = blurred[HEIGHT // 2, :, 0].astype(int)
        lit = np.nonzero(row > 8)[0]
        assert lit[-1] == pytest.approx(row_sharp[-1], abs=1)
        assert lit[0] == pytest.approx(row_sharp[0] - 20, abs=2)
        # 尾は真ん中ほど濃く、端ほど薄い
        assert 0 < row[lit[0] + 2] < 128 < row[row_sharp[0] + 30]

    def test_a_still_object_is_left_alone(self, gl: OffscreenGLContext) -> None:
        # 止まった物までぶらすと、文字や背景がいつもにじんで見える
        blur = registry.require("motion_blur").create(shutter=2.0)
        source = _square((255, 255, 255), 60)
        assert np.array_equal(_render(gl, _shape(source)), _render(gl, _shape(source, blur)))

    def test_a_fast_move_is_not_split_into_copies(self, gl: OffscreenGLContext) -> None:
        # 重ねる数より速く動いても、重ねた絵の間を 2 画素までに詰める（段にならない）
        blur = registry.require("motion_blur").create(shutter=4.0, samples=2)
        row = _render(gl, self._moving(blur), 20)[HEIGHT // 2, :, 0].astype(int)
        lit = np.nonzero(row > 8)[0]
        tail = row[lit[0] : lit[0] + 40]
        assert np.abs(np.diff(tail)).max() < 20

    def test_a_flip_after_the_move_turns_the_trail(self, gl: OffscreenGLContext) -> None:
        # 右へ動く絵を左右反転すると画面では左へ動く 反転を動きに数えないと、尾が進む側
        # （左）へ伸びて、絵の前にぶれが出る
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)
        flip = registry.require("flip").create(horizontal=True)
        sharp = _render(gl, self._moving(flip), 20)
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=-200.0), Keyframe(frame=40, value=200.0))
            )
        )
        blurred = _render(gl, _shape(_square((255, 255, 255), 60), blur, moving, flip), 20)
        before = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0]
        after = np.nonzero(blurred[HEIGHT // 2, :, 0] > 8)[0]
        assert after[0] == pytest.approx(before[0], abs=1)
        assert after[-1] == pytest.approx(before[-1] + 20, abs=2)

    @pytest.mark.parametrize(("size", "blurred"), [(50, False), (4000, True)])
    def test_a_partial_filter_holds_the_blur_in(
        self, gl: OffscreenGLContext, size: int, blurred: bool
    ) -> None:
        # 部分フィルタの後ろのブラーは、並びの最後へ遅らせても範囲の中だけに効く
        # 範囲を絵と交わらない所に置くと、範囲の外の絵がぶれる契約破りになっていた
        region = registry.require("partial_filter").create(
            center_x=0.0, center_y=250.0, region_width=size, region_height=size
        )
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)
        moving = replace(
            registry.require("transform").create(
                pos_x=AnimatedValue(
                    keyframes=(Keyframe(frame=0, value=-200.0), Keyframe(frame=40, value=200.0))
                )
            ),
            fixed=True,
        )
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, moving), 20)
        image = _render(gl, _shape(source, region, blur, moving), 20)
        assert (not np.array_equal(sharp, image)) == blurred

    def test_a_blur_in_an_open_feathered_filter_is_mixed_once(self, gl: OffscreenGLContext) -> None:
        # 部分フィルタが並びの最後まで開いたままブラーを含むと、前は一度閉じた絵をぶらして
        # からもう 1 度閉じていた 範囲の外の絵が 2 度混ざり、範囲の中の尾まで暗く沈んだ
        # 範囲の真ん中寄りの尾は、範囲の無いブラーと同じ明るさになる
        def render(*head: Effect) -> np.ndarray:
            blur = registry.require("motion_blur").create(shutter=4.0, samples=16)
            moving = registry.require("transform").create(
                pos_x=AnimatedValue(
                    keyframes=(Keyframe(frame=0, value=0.0), Keyframe(frame=40, value=200.0))
                )
            )
            image = _render(gl, _shape(_square((255, 255, 255), 60), *head, blur, moving), 20)
            return image[HEIGHT // 2, :, 0].astype(int)

        region = registry.require("partial_filter").create(
            center_x=0.0, center_y=0.0, region_width=200, region_height=200, feather=40
        )
        whole = render()
        held = render(region)
        lit = np.nonzero(whole > 8)[0]
        tail = slice(lit[0], lit[0] + 12)
        assert np.abs(held[tail] - whole[tail]).max() <= 2
        # 範囲の外の端は、範囲の無い絵より暗い（範囲の外を戻している）
        assert held[lit[-1] - 25] < whole[lit[-1] - 25] - 100


class TestLensBlurEdge:
    def test_a_white_shape_keeps_a_white_skirt(self, gl: OffscreenGLContext) -> None:
        # 範囲 18 は 1 回目の均しで半画素の所を読む ストレートアルファのまま補間すると
        # 透明な所の黒が縁へ混ざり、白い形の裾が白地の上で灰に沈む 細い線ほど縁の割合が
        # 大きいので、幅 2 の白い線で見る（直す前は真ん中が 253）
        lens, _ = _mapped("レンズブラー", 範囲="18", 光の強さ="0.0")
        back = Clip(
            timeline_start=0,
            duration=60,
            source=SHAPE.create(shape="background", color=(1.0, 1.0, 1.0, 1.0)),
        )
        line = Clip(
            timeline_start=0,
            duration=60,
            source=SHAPE.create(shape="rect", width=2, height=200, color=(1.0, 1.0, 1.0, 1.0)),
            effects=(lens,),
        )
        project = Project.create(
            ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(60))
        )
        tracks = (
            Track(kind=TrackKind.VIDEO, clips=(back,)),
            Track(kind=TrackKind.VIDEO, clips=(line,)),
        )
        image = _render(gl, project.with_timeline(replace(project.timeline, tracks=tracks)))
        assert int(image[HEIGHT // 2, WIDTH // 2 - 30 : WIDTH // 2 + 30].min()) >= 254
