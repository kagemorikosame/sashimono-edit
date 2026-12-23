"""AviUtl2 に描かせて測った カラーキー・極座標変換・レンズブラー・モーションブラー（#599 #601 #603）

測った絵は ``tools/aviutl_filter_probes.py --key-polar-blur`` の見本を AviUtl2 v2.1.6a に
書き出させた物 決まりの数をここへ定数で持ち、読み込みと描き方がその数を出すかを見る
効き方が今の描き方と違う物は「AviUtl2 と同じ効き方」の選択肢を足し、読み込んだ物だけが使う
既定は前からの描き方なので、前から作った作品（.sme）の見た目は変わらない
"""

from __future__ import annotations

import json
import math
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
from sashimono.core.io.serialize import ProjectFileError
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Interpolation,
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
from sashimono.engine.decode import probe_media
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import Program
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
        assert effect.params["manner"] == "aviutl"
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
        assert effect.params["manner"] == "aviutl"
        assert _value(effect.params["zoom"]) == 200.0
        assert _value(effect.params["rotation"]) == 90.0
        # 渦巻 は外の端で何周ねじるか 1 で 1 周（前は 1 度として読んでいた）
        assert _value(effect.params["twist"]) == 360.0
        assert not report.lines()

    @pytest.mark.parametrize("name", ["カラーキー", "極座標変換", "レンズブラー"])
    def test_script_requests_keep_the_previous_mapping(self, name: str) -> None:
        # スクリプトの obj.effect は描くたびに写す AviUtl2 と同じ効き方を選ぶと、保存済みの
        # 作品のスクリプトの見た目まで変わる（#645 の点滅などと同じ決まり）
        from sashimono.compat.aviutl.mapping import script_filter_effects

        (effect,) = script_filter_effects(name, {}, report=CompatibilityReport())
        assert effect.params.get("manner", "native") == "native"

    def test_a_script_colour_key_without_a_colour_stays_on(self) -> None:
        # 読み込みでは基準色の無いカラーキーを切るが、スクリプトの obj.effect は前どおり
        # 有効なまま既定の色を抜く 切ると保存済みの作品のスクリプトの見た目が変わる
        from sashimono.compat.aviutl.mapping import script_filter_effects

        (effect,) = script_filter_effects("カラーキー", {}, report=CompatibilityReport())
        assert effect.enabled
        loaded, _ = _mapped("カラーキー")
        assert not loaded.enabled

    def test_script_requests_keep_the_previous_polar_twist_and_motion_blur(self) -> None:
        # 渦巻 は前のまま度として写し、拡大率は写さない モーションブラーは前のまま残像
        from sashimono.compat.aviutl.mapping import script_filter_effects

        report = CompatibilityReport()
        (polar,) = script_filter_effects("極座標変換", {"渦巻": 1.0, "拡大率": 2.0}, report=report)
        assert _value(polar.params["twist"]) == 1.0
        assert _value(polar.params["zoom"]) == 100.0
        (blur,) = script_filter_effects("モーションブラー", {}, report=report)
        assert blur.kind == "after_image"

    def test_a_polar_zoom_is_read_as_it_is(self) -> None:
        # 100 より下を 100 にするのは描く側 読み込みで切ると、動く値のキーの間がずれる
        effect, _ = _mapped("極座標変換", 拡大率="50.00")
        assert _value(effect.params["zoom"]) == 50.0

    def test_a_preset_with_a_motion_blur_is_refused_by_older_versions(self) -> None:
        # 版 4 までを読む本体はモーションブラーの種類を知らず、ぶれない絵を黙って当てるので
        # 版 5 で書く
        blur = registry.require("motion_blur").create()
        written = Preset(name="ぶれ", effects=(blur,)).to_dict()
        assert written["version"] == PRESET_VERSION == 5
        assert Preset.from_dict(json.loads(json.dumps(written))).effects == (blur,)

    def test_a_native_polar_with_a_new_value_is_refused_by_older_versions(self) -> None:
        # 拡大率と回転は標準の効き方でも絵を変える 版 4 までを読む本体は欄を捨てて拡大も回転も
        # 無い絵を黙って当てるので版 5 で書く 既定のままなら前の版でも同じ絵なので版 1
        zoomed = registry.require("polar").create(zoom=200.0)
        turned = registry.require("polar").create(
            rotation=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=0.0), Keyframe(frame=10, value=90.0))
            )
        )
        for effect in (zoomed, turned):
            assert Preset(name="新しい", effects=(effect,)).to_dict()["version"] == 5
        plain = registry.require("polar").create(zoom=100.0, rotation=0.0)
        assert Preset(name="前と同じ", effects=(plain,)).to_dict()["version"] == 1

    def test_a_reader_of_version_4_refuses_what_it_would_draw_differently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 版 4 を読む本体（グローなどの効き方まで知る）も、この版で足した種類・効き方・欄は
        # 知らずに捨てる 版 4 のまま書くと断らずに前の描き方で当てる（PR #644 の指摘）
        from sashimono.core.io import presets

        newer = (
            registry.require("motion_blur").create(),
            registry.require("polar").create(zoom=200.0),
            registry.require("polar").create(manner="aviutl"),
            registry.require("color_key").create(manner="aviutl"),
            registry.require("lens_blur").create(manner="aviutl"),
        )
        glow = registry.require("glow").create(manner="aviutl_glow")
        written = [Preset(name="新しい", effects=(effect, glow)).to_dict() for effect in newer]
        known = Preset(name="版 4", effects=(glow,)).to_dict()
        monkeypatch.setattr(presets, "FORMAT_VERSION", 4)
        for data in written:
            with pytest.raises(ProjectFileError, match="新しい形式"):
                Preset.from_dict(data)
        # 版 4 で足した効き方だけの物は、版 4 を読む本体でもこれまでどおり読める
        assert Preset.from_dict(known).effects == (glow,)

    def test_the_lens_blur_reads_the_light_and_the_shape(self) -> None:
        # 光の強さを落とすと明るい点が 151 のところ 64 ほどに沈み、形は円のままになる
        effect, report = _mapped("レンズブラー", 範囲="5", 光の強さ="32.0", 形状="六角形")
        assert effect.params["manner"] == "aviutl"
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
        # 版 4 までを読む本体は足した欄を捨てて前の描き方で黙って当てるので、版 5 で書く
        # 前の描き方のままの物は前と同じ版で、前の版でもこれまでどおり読める
        effect, _ = _mapped(name, **params)
        written = Preset(name="互換", effects=(effect,)).to_dict()
        assert written["version"] == PRESET_VERSION == 5
        assert Preset.from_dict(json.loads(json.dumps(written))).effects == (effect,)
        plain = Preset(name="前と同じ", effects=(Effect(effect.kind),)).to_dict()
        assert plain["version"] == 1

    @pytest.mark.parametrize("kind", ["color_key", "polar", "lens_blur"])
    def test_an_old_project_keeps_the_old_look(self, kind: str) -> None:
        # 足した欄の無い前の .sme は、前からの描き方（標準の効き方）で開く 選んだ効き方を
        # 前の版へ黙って渡さない表（presets._MANNERS）も、この 3 つを知っている
        from sashimono.core.io.presets import _NEW_MANNERS

        assert registry.require(kind).normalize({})["manner"] == "native"
        assert _NEW_MANNERS[kind] == frozenset({"aviutl"})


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

    def test_a_small_zoom_is_cut_after_the_keys_are_mixed(self, gl: OffscreenGLContext) -> None:
        # 拡大率が 50 から 200 へ動く途中（フレーム 10 で 100）は、静止した 100 と同じ大きさ
        # キーの 50 を先に 100 へ切ると、途中が 133 になって輪が大きく描かれる
        polar, _ = _mapped("極座標変換")
        moving = replace(
            polar,
            params={
                **polar.params,
                "zoom": AnimatedValue(
                    keyframes=(Keyframe(frame=0, value=50.0), Keyframe(frame=30, value=200.0))
                ),
            },
        )
        source = SHAPE.create(shape="rect", width=300, height=100, color=(1.0, 1.0, 1.0, 1.0))
        # フレーム 0 の 50 も 100 と同じ大きさ（AviUtl2）
        for frame in (0, 10):
            image = _render(gl, _shape(source, moving), frame)
            lit = np.nonzero(image[HEIGHT // 2, :, 0] >= 128)[0]
            assert lit[-1] + 1 - lit[0] == pytest.approx(255, abs=2)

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

    def test_every_motion_blur_is_drawn(self, gl: OffscreenGLContext) -> None:
        # 2 つ積むと前は後ろの 1 つだけが描かれ、前のブラーの値を変えても絵が変わらなかった
        long = registry.require("motion_blur").create(shutter=4.0, samples=16)
        short = registry.require("motion_blur").create(shutter=0.5, samples=4)
        both = _render(gl, self._moving(long, short), 20)
        alone = _render(gl, self._moving(short), 20)
        assert not np.array_equal(both, alone)

    def test_a_move_out_and_back_inside_the_shutter_is_blurred(
        self, gl: OffscreenGLContext
    ) -> None:
        # シャッターの両端で同じ所にいても、間のキーで 100 画素動いていればぶれる
        # 両端だけを見ると止まっていると決めて、何も描かなかった
        blur = registry.require("motion_blur").create(shutter=10.0, samples=2)
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(
                    Keyframe(frame=10, value=0.0),
                    Keyframe(frame=15, value=100.0),
                    Keyframe(frame=20, value=0.0),
                )
            )
        )
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, moving), 20)
        blurred = _render(gl, _shape(source, blur, moving), 20)
        row = blurred[HEIGHT // 2, :, 0].astype(int)
        # 尾は右（100 画素先まで行って戻った道）へ伸びる
        right = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0][-1]
        assert row[right + 50] > 8

    def test_the_pivot_follows_a_growing_area(self, gl: OffscreenGLContext) -> None:
        # 左へ広がる範囲の左端を支点に 2 倍へ拡大すると、絵は時刻ごとに左へ動く 過去の時刻の
        # 支点に今の範囲を使うと動きが無いと見なし、ぶれが出なかった
        grow = registry.require("expand_area").create(
            left=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=0.0), Keyframe(frame=40, value=200.0))
            )
        )
        zoom = registry.require("transform").create(scale=200.0, pivot_h="left")
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, grow, zoom), 20)
        blurred = _render(gl, _shape(source, blur, grow, zoom), 20)
        assert not np.array_equal(sharp, blurred)

    @staticmethod
    def _sliding() -> Effect:
        """横へ 1 フレームに 5 画素動く変形（フレーム 20 で X 100）"""
        return registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=0.0), Keyframe(frame=40, value=200.0))
            )
        )

    @staticmethod
    def _region(x: float, width: float) -> Effect:
        return registry.require("partial_filter").create(
            center_x=x, center_y=0.0, region_width=width, region_height=400
        )

    def test_a_later_filter_does_not_undo_an_earlier_blur(self, gl: OffscreenGLContext) -> None:
        # 範囲 A のブラーの後ろに、絵と交わらない範囲 B のブラーを置いても A のブラーは残る
        # 前は B を閉じると、B を開いた時の（A のブラーの掛からない）絵へ戻っていた
        def blur() -> Effect:
            return registry.require("motion_blur").create(shutter=4.0, samples=16)

        source = _square((255, 255, 255), 60)
        head = (self._sliding(), self._region(0.0, 4000), blur())
        alone = _render(gl, _shape(source, *head), 20)
        both = _render(gl, _shape(source, *head, self._region(-1000.0, 50), blur()), 20)
        assert np.abs(alone.astype(int) - both.astype(int)).max() <= 1

    def test_a_later_filter_keeps_its_own_colour(self, gl: OffscreenGLContext) -> None:
        # 範囲 A のブラーの後ろで範囲 B を赤く塗ると、B の中は赤のまま 前はブラーを並びの
        # 最後へ遅らせていたので、塗った後の絵を A のブラーがぶらし、B の端へ白が混ざった
        blur = registry.require("motion_blur").create(shutter=4.0, samples=16)
        red = registry.require("fill").create(color=(1.0, 0.0, 0.0, 1.0))
        source = _square((255, 255, 255), 60)
        effects = (self._sliding(), self._region(0.0, 4000), blur, self._region(100.0, 40), red)
        image = _render(gl, _shape(source, *effects), 20)
        inside = image[HEIGHT // 2, WIDTH // 2 + 84 : WIDTH // 2 + 116]
        assert int(inside[:, 0].min()) > 100
        assert int(inside[:, 1:].max()) <= 2

    def test_a_curve_that_returns_inside_the_shutter_is_blurred(
        self, gl: OffscreenGLContext
    ) -> None:
        # シャッターの間にキーが無くても、制御点の y が 0..1 の外のベジェは窓の両端で同じ所に
        # いて、間で動く 両端だけを見ると止まっていると決めて、何も描かなかった
        # x を 1/3 と 2/3 に置くと進み具合は時間に比例し、フレーム 10 と 20 で同じ値になる
        # 両端の値は、フレーム 10 と 20 で X が 0（画面の真ん中）に来るように選んだ
        start = 6200 / 9
        curve = Keyframe(
            frame=0,
            value=start,
            interpolation=Interpolation.BEZIER,
            control_points=(1 / 3, -29 / 6, 2 / 3, -6.0),
        )
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(keyframes=(curve, Keyframe(frame=30, value=start + 200.0)))
        )
        blur = registry.require("motion_blur").create(shutter=10.0, samples=2)
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, moving), 20)
        blurred = _render(gl, _shape(source, blur, moving), 20)
        assert not np.array_equal(sharp, blurred)
        # 間では左へ 100 画素ほど行って戻る 尾は左へ伸びる
        left = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0][0]
        assert int(blurred[HEIGHT // 2, left - 50, 0]) > 8

    def test_a_later_zoom_keeps_the_copies_close_on_screen(self, gl: OffscreenGLContext) -> None:
        # 後ろで 4 倍にして 1 フレームに 20 画素動かすと、仕上がりでは 40 画素ぶれる 拡大前の
        # 絵の上の 10 画素で重ねる数を決めると、仕上がりで 8 画素おきの段になった
        blur = registry.require("motion_blur").create(shutter=2.0, samples=2)
        moving = registry.require("transform").create(
            scale=400.0,
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=-400.0), Keyframe(frame=40, value=400.0))
            ),
        )
        row = _render(gl, _shape(_square((255, 255, 255), 40), blur, moving), 20)
        trail = row[HEIGHT // 2, :, 0].astype(int)
        lit = np.nonzero(trail > 8)[0]
        # 段になると、拡大で均された後も同じ明るさの平らな所が 4 画素ずつ続く
        assert np.diff(trail[lit[0] : lit[0] + 36]).min() > 0

    def test_a_move_held_in_a_later_filter_does_not_blur_outside_it(
        self, gl: OffscreenGLContext
    ) -> None:
        # ブラーの後ろで、絵と交わらない範囲の中だけを動かしても、絵は動かないのでぶれない
        # 前は範囲を見ずにその動きを絵全体の動きに数え、範囲の外の絵までぶらしていた
        blur = registry.require("motion_blur").create(shutter=4.0, samples=16)
        source = _square((255, 255, 255), 60)
        tail = (self._region(-1000.0, 50), self._sliding())
        sharp = _render(gl, _shape(source, *tail), 20)
        blurred = _render(gl, _shape(source, blur, *tail), 20)
        assert np.abs(sharp.astype(int) - blurred.astype(int)).max() <= 1

    def test_a_fixed_move_after_a_partial_filter_is_blurred(self, gl: OffscreenGLContext) -> None:
        # 足したエフェクトはクリップの配置の前に入るので、部分フィルタの後ろに配置が来る
        # 配置は範囲を閉じてから絵全体に掛かる 前は配置を範囲の中の動きと数えて除き、
        # ブラーの尾が消えていた
        blur = registry.require("motion_blur").create(shutter=4.0, samples=16)
        placed = replace(self._sliding(), fixed=True)
        source = _square((255, 255, 255), 60)
        tail = (self._region(-1000.0, 50), placed)
        sharp = _render(gl, _shape(source, *tail), 20)
        blurred = _render(gl, _shape(source, blur, *tail), 20)
        left = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0][0]
        # 1 フレームに 5 画素、シャッター 4 フレームで、尾は左へ 20 画素伸びる
        assert int(blurred[HEIGHT // 2, left - 10, 0]) > 8

    def test_a_tiny_move_made_large_by_a_later_zoom_is_blurred(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ブラーの所では 0.008 画素の動きも、後ろで 512 倍にすると仕上がりで 4 画素動く
        # 前は止まりの判定を拡大前の画素でしていて、ブラーを描かなかった
        names: list[str] = []
        original = Program.set_int

        def spy(program: Program, name: str, value: int) -> None:
            names.append(name)
            original(program, name, value)

        monkeypatch.setattr(Program, "set_int", spy)
        blur = registry.require("motion_blur").create(shutter=2.0, samples=2)
        creep = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=0.0), Keyframe(frame=40, value=0.16))
            )
        )

        def zoom() -> Effect:
            return registry.require("transform").create(scale=800.0)

        _render(gl, _shape(_square((255, 255, 255), 2), blur, creep, zoom(), zoom(), zoom()), 20)
        assert "u_motion_count" in names

    def test_a_long_shutter_from_a_file_is_kept(self, gl: OffscreenGLContext) -> None:
        # キーで持つ値は欄の上限（10）で切られずに届く 1 フレームに 10 画素動く絵を
        # シャッター 20 でぶらすと尾は 200 画素 前は 10 で切って 100 画素に縮めていた
        blur = registry.require("motion_blur").create(
            shutter=AnimatedValue(static=20.0), samples=16
        )
        sharp = _render(gl, self._moving(), 20)
        blurred = _render(gl, self._moving(blur), 20)
        left = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0][0]
        lit = np.nonzero(blurred[HEIGHT // 2, :, 0] > 8)[0]
        # 尾の端は重ねた 1 枚分の薄さなので、数画素は閾値の下に沈む
        assert lit[0] == pytest.approx(left - 200, abs=8)

    def test_a_short_move_among_many_keys_is_blurred(self, gl: OffscreenGLContext) -> None:
        # 1 フレームごとに同じ値のキーがある並びでも、シャッター 20 の窓の古い側（最後の
        # 10 フレームより前）の 3〜5 の行き来をぶらす 前はシャッターを 10 で切って窓から
        # 落とし、止まっていると決めて何も描かなかった
        blur = registry.require("motion_blur").create(shutter=AnimatedValue(static=20.0), samples=2)
        spike = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(
                    Keyframe(frame=3, value=0.0),
                    Keyframe(frame=4, value=100.0),
                    Keyframe(frame=5, value=0.0),
                )
            ),
            pos_y=AnimatedValue(
                keyframes=tuple(Keyframe(frame=key, value=0.0) for key in range(-1000, 21))
            ),
        )
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, spike), 20)
        blurred = _render(gl, _shape(source, blur, spike), 20)
        right = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0][-1]
        assert int(blurred[HEIGHT // 2, right + 50, 0]) > 8

    def test_an_area_grown_in_a_filter_still_moves_the_pivot(self, gl: OffscreenGLContext) -> None:
        # 部分フィルタの中で左へ広げた範囲は、範囲を閉じても残り、後ろの配置の左端を支点に
        # した拡大の支点を左へずらす 前は広げた分も動きから抜き、元の範囲の左端を支点に
        # ぶらして尾が 7 画素ずれた
        # 絵の全体を覆う範囲なので、部分フィルタの無い並びと同じ絵になる
        grow = registry.require("expand_area").create(left=100.0)
        zoom = replace(
            registry.require("transform").create(
                scale=AnimatedValue(
                    keyframes=(Keyframe(frame=0, value=100.0), Keyframe(frame=40, value=200.0))
                ),
                pivot_h="left",
            ),
            fixed=True,
        )
        blur = registry.require("motion_blur").create(shutter=4.0, samples=16)
        source = _square((255, 255, 255), 60)
        alone = _render(gl, _shape(source, grow, zoom, blur), 20)
        held = _render(gl, _shape(source, self._region(0.0, 4000), grow, zoom, blur), 20)
        assert np.abs(alone.astype(int) - held.astype(int)).max() <= 2

    def test_a_big_move_among_many_small_keys_is_blurred(self, gl: OffscreenGLContext) -> None:
        # シャッター 1000 の窓に、わずかに動く Y のキーが 1 フレームごとにあり、X は 1〜7 で
        # 100 画素行って戻る 調べる時刻の上限で X の行き来を落とし、等しく分けた 2 枚も
        # 止まっていて、前は何も描かなかった 値の大きく変わる区間を先に調べ、調べた時刻でも描く
        blur = registry.require("motion_blur").create(
            shutter=AnimatedValue(static=1000.0), samples=2
        )
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(
                    Keyframe(frame=1, value=0.0),
                    Keyframe(frame=4, value=100.0),
                    Keyframe(frame=7, value=0.0),
                )
            ),
            pos_y=AnimatedValue(
                keyframes=tuple(Keyframe(frame=key, value=key * 1e-9) for key in range(1001))
            ),
        )
        source = _square((255, 255, 255), 60)

        def drawn(*effects: Effect) -> np.ndarray:
            clip = Clip(timeline_start=0, duration=1100, source=source, effects=effects)
            return _render(gl, _one_clip(clip), 1000)

        sharp = drawn(moving)
        blurred = drawn(blur, moving)
        right = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0][-1]
        # 尾は右の 100 画素先に出る 窓の 1000 フレームのうち動くのは 6 フレームだけなので、
        # 写る長さに比べた重みでごく薄い（255 の 6/1000 で 2 まで） 調べた時刻を等しい重みで
        # 重ねると、短い動きが 2/64 も写って 8 になっていた
        tail = int(blurred[HEIGHT // 2, right + 70, 0])
        assert 0 < tail <= 4

    def test_a_move_cancelled_at_the_probed_times_is_blurred(self, gl: OffscreenGLContext) -> None:
        # 2 倍の絵で、X は 0〜4 フレームに 0→100 の直線、支点の X は同じ端のベジェ（制御点
        # (1/3,1,2/3,0)） 合わせた位置は 0・2・4 フレームでずれが 0 になり、1 と 3 で
        # 18.75 画素ずれる 前は欄ごとの端と真ん中と山だけを見て止まりと決め、何も描かなかった
        def line() -> AnimatedValue:
            return AnimatedValue(
                keyframes=(Keyframe(frame=0, value=0.0), Keyframe(frame=4, value=100.0))
            )

        curve = Keyframe(
            frame=0,
            value=0.0,
            interpolation=Interpolation.BEZIER,
            control_points=(1 / 3, 1.0, 2 / 3, 0.0),
        )
        moving = registry.require("transform").create(
            scale=200.0,
            pos_x=line(),
            anchor_x=AnimatedValue(keyframes=(curve, Keyframe(frame=4, value=100.0))),
        )
        blur = registry.require("motion_blur").create(shutter=4.0, samples=2)
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, moving), 4)
        assert not np.array_equal(_render(gl, _shape(source, blur, moving), 4), sharp)

    def test_keys_at_the_same_times_are_exposed_once(self, gl: OffscreenGLContext) -> None:
        # X と同じ時刻に、見えないほど小さく動く Y のキーを足しても、ぶれの濃さは変わらない
        # 前は同じ時間の範囲を欄ごとに足し、動いた 6 フレームを 2 度受け持って濃くなった
        def drawn(*keys_y: Keyframe) -> np.ndarray:
            moving = registry.require("transform").create(
                pos_x=AnimatedValue(
                    keyframes=(
                        Keyframe(frame=1, value=0.0),
                        Keyframe(frame=4, value=100.0),
                        Keyframe(frame=7, value=0.0),
                    )
                ),
                pos_y=AnimatedValue(keyframes=keys_y) if keys_y else 0.0,
            )
            blur = registry.require("motion_blur").create(
                shutter=AnimatedValue(static=1000.0), samples=2
            )
            source = _square((255, 255, 255), 60)
            clip = Clip(timeline_start=0, duration=1100, source=source, effects=(blur, moving))
            return _render(gl, _one_clip(clip), 1000)

        alone = drawn()
        both = drawn(
            Keyframe(frame=1, value=0.0),
            Keyframe(frame=4, value=1e-9),
            Keyframe(frame=7, value=0.0),
        )
        assert np.array_equal(alone, both)

    def test_a_curve_returning_inside_a_long_window_is_blurred(
        self, gl: OffscreenGLContext
    ) -> None:
        # X はベジェで 0・50・100 フレームに同じ所へ戻り、20 と 80 では 60 画素ずれる 小さく
        # 動く Y のキーが 1 フレームごとにあり、調べる時刻の上限に届く 前は X の区間の端と
        # 真ん中だけを見て止まりと決め、何も描かなかった 曲線の山の時刻も調べる
        blur = registry.require("motion_blur").create(
            shutter=AnimatedValue(static=1000.0), samples=2
        )
        curve = Keyframe(
            frame=-100,
            value=-3750.0,
            interpolation=Interpolation.BEZIER,
            control_points=(1 / 3, 13 / 9, 2 / 3, 8 / 9),
        )
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(keyframes=(curve, Keyframe(frame=100, value=0.0))),
            pos_y=AnimatedValue(
                keyframes=tuple(Keyframe(frame=key, value=key * 1e-9) for key in range(1001))
            ),
        )
        source = _square((255, 255, 255), 60)

        def drawn(*effects: Effect) -> np.ndarray:
            clip = Clip(timeline_start=0, duration=1100, source=source, effects=effects)
            return _render(gl, _one_clip(clip), 1000)

        sharp = drawn(moving)
        blurred = drawn(blur, moving)
        right = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0][-1]
        assert int(blurred[HEIGHT // 2, right + 20, 0]) > 0

    def test_a_key_too_far_for_a_float_draws_without_the_blur(self, gl: OffscreenGLContext) -> None:
        # ファイルに書かれた桁外れのキーの時刻（float にできない整数） 保持の区間なので今の
        # 値は読めるが、前は動きを調べる所で float へ直して例外になり、描画ごと止まった
        far = Keyframe(frame=-(10**400), value=0.0, interpolation=Interpolation.HOLD)
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(keyframes=(far, Keyframe(frame=20, value=100.0)))
        )
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, moving), 20)
        assert np.array_equal(_render(gl, _shape(source, blur, moving), 20), sharp)

    def test_keys_too_far_apart_for_a_float_are_read_between_frames(
        self, gl: OffscreenGLContext
    ) -> None:
        # 両端の時刻は float に収まっても、差（10 の 308 乗の 2 倍）が収まらない区間 ブラーは
        # 端数の時刻で配置を読むので、前は引く所で整数が float へ直されて溢れ、フレームの
        # 描画ごと止まった 整数の時刻での読みは前と同じ（整数どうしの割り算）
        keys = (Keyframe(frame=-(10**308), value=0.0), Keyframe(frame=10**308, value=100.0))
        moving = registry.require("transform").create(pos_x=AnimatedValue(keyframes=keys))
        assert AnimatedValue(keyframes=keys).at(20.5) == pytest.approx(50.0)
        assert AnimatedValue(keyframes=keys).at(20) == pytest.approx(50.0)
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)
        source = _square((255, 255, 255), 60)
        sharp = _render(gl, _shape(source, moving), 20)
        assert np.array_equal(_render(gl, _shape(source, blur, moving), 20), sharp)

    def test_a_huge_gap_keeps_the_sample_count_in_range(self) -> None:
        # 有限でも大きな間（float の上限の 1/63 より大きい）に重ねる数を掛けると無限大になり、
        # 前は整数へ切り上げる所で例外になってフレームの描画ごと止まった
        from sashimono.effects.optics import MOTION_SAMPLES
        from sashimono.engine.gpu.effects import _sample_count

        assert _sample_count(3e306, 0.0, 64) == MOTION_SAMPLES
        assert _sample_count(0.0, 1.7e308, 2) == MOTION_SAMPLES
        # 上限に届かない所は前と同じ数
        assert _sample_count(10.0, 0.0, 2) == 6
        assert _sample_count(0.0, 40.0, 2) == 21

    def test_an_overflowing_move_is_drawn_without_the_blur(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1 つずつの値は有限でも、掛け合わせた動きの長さが float に収まらないことがある
        # 前は整数へ切り上げる所で例外になり、フレームの描画ごと止まった
        # 作るには極端な値の変形を何段も重ねる要があるので、長さを測る所を無限大にして見る
        import sashimono.engine.gpu.effects as processing

        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)
        sharp = _render(gl, self._moving(), 20)
        monkeypatch.setattr(processing, "_travel", lambda *_: math.inf)
        assert np.array_equal(_render(gl, self._moving(blur), 20), sharp)

    def test_the_ends_of_every_span_are_probed_before_the_splits(self) -> None:
        # X が 2 フレームごとに向きを変え、窓に 20 の動く区間がある 前は区間を等しく分けた
        # 時刻を区間ごとに先に入れ、15 区間ほどで調べる時刻の上限（128）を使い切って、後の
        # 区間は端も真ん中も調べなかった
        from types import SimpleNamespace

        from sashimono.engine.gpu.effects import MOTION_PROBES, _moving_spans, _probe_moments

        keys = tuple(Keyframe(frame=2 * k, value=float(k % 2) * (k + 1)) for k in range(21))
        moving = registry.require("transform").create(pos_x=AnimatedValue(keyframes=keys))
        path = SimpleNamespace(moves=[SimpleNamespace(effect=moving)])
        spans = _moving_spans(path, 40.0, 40.0)  # type: ignore[arg-type]
        assert spans is not None and len(spans) == 20
        moments, measured = _probe_moments(spans, 40.0, 40.0, 2)
        assert len(moments) <= MOTION_PROBES
        for span in spans:
            assert {span.start, (span.start + span.end) * 0.5, span.end} <= set(moments)
        # 等しく分けた時刻は残りの枠にだけ入る 入りきらなかった区間は測りきっていない
        assert len(measured) < len(spans)

    def test_a_span_beyond_the_probes_is_drawn_even_if_it_looked_still(self) -> None:
        # 調べる枠からあふれた区間は、調べた所で止まっていても足す 前は測っていない区間も
        # 止まっていると決めて飛ばし、その区間の中の動きを描かなかった
        from sashimono.engine.gpu.effects import _drawn_moments, _Probed, _Span

        span = _Span(start=3.0, end=4.0, size=1.0, held=False, essential=(3.0, 3.5, 4.0), splits=())
        still = _Probed(distances=[(3.0, 0.0), (3.5, 0.0), (4.0, 0.0)], measured=frozenset())
        times, widths = _drawn_moments([span], 10.0, 10.0, 2, still)
        assert len(times) == 3 and widths[-1] == pytest.approx(1.0)
        # 測りきって止まっていた区間は足さない
        known = replace(still, measured=frozenset({span.key}))
        assert _drawn_moments([span], 10.0, 10.0, 2, known)[0] == [10.0, 0.0]

    def test_an_unmeasured_span_seen_still_at_its_ends_is_drawn_inside(self) -> None:
        # 枠が尽きて区間の端だけを調べ、どちらも止まって見えた 前は止まった端を代表にして
        # 足し、同じ止まった絵が増えるだけで区間の内側の動きを描かなかった
        from sashimono.engine.gpu.effects import _drawn_moments, _Probed, _Span

        span = _Span(start=3.0, end=4.0, size=1.0, held=False, essential=(3.0, 3.5, 4.0), splits=())
        ends = _Probed(distances=[(3.0, 0.0), (4.0, 0.0)], measured=frozenset())
        times, _ = _drawn_moments([span], 10.0, 10.0, 2, ends)
        assert len(times) == 3 and 3.0 < times[-1] < 4.0
        # 調べた時刻の間の一番広い所の真ん中を選ぶ（調べていない所）
        some = _Probed(distances=[(3.0, 0.0), (3.2, 0.0), (4.0, 0.0)], measured=frozenset())
        assert _drawn_moments([span], 10.0, 10.0, 2, some)[0][-1] == pytest.approx(3.6)

    def test_an_added_span_takes_its_full_width(self) -> None:
        # 窓 0〜10 を 2 枚（10 と 0 が 5 ずつ受け持つ）で描き、0.5〜3 と 3.1〜7 の動きを足す
        # どちらも 0 の時刻に近い所を描くので、前は 0 の残りの 2.5 で打ち切って、後の区間が
        # 長さ 3.9 の所を 2.5 しか受け持たなかった 足りない分は 10 の時刻から移す
        from sashimono.engine.gpu.effects import _drawn_moments, _Probed, _Span

        first = _Span(start=0.5, end=3.0, size=2.0, held=False, essential=(0.5, 3.0), splits=())
        second = _Span(start=3.1, end=7.0, size=1.0, held=False, essential=(3.1, 7.0), splits=())
        probed = _Probed(
            distances=[(1.0, 50.0), (3.5, 50.0)], measured=frozenset({first.key, second.key})
        )
        times, widths = _drawn_moments([first, second], 10.0, 10.0, 2, probed)
        assert times == [10.0, 0.0, 1.0, 3.5]
        assert widths[2:] == pytest.approx([2.5, 3.9])
        assert sum(widths) == pytest.approx(10.0)
        assert min(widths) >= 0.0

    def test_many_curves_at_the_same_times_are_read_within_the_probes(
        self, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 128 の変形が同じ 14〜15 フレームに X を 0→1/128 動かし、制御点 (1/3, 1.1+j/128,
        # 2/3, -1) で山の時刻がそれぞれ違う 同じ時間の区間にまとめた後の山は 257 になり、
        # 前は受け持つ時刻を選ぶ所でそのすべてに並びを読んでいた（変形の数に比べて 2 乗）
        from sashimono.effects.optics import MOTION_SAMPLES
        from sashimono.engine.gpu.effects import MOTION_PROBES, EffectProcessor

        n = 128
        moves = [
            registry.require("transform").create(
                pos_x=AnimatedValue(
                    keyframes=(
                        Keyframe(
                            frame=14,
                            value=0.0,
                            interpolation=Interpolation.BEZIER,
                            control_points=(1 / 3, 1.1 + j / n, 2 / 3, -1.0),
                        ),
                        Keyframe(frame=15, value=1.0 / n),
                    )
                )
            )
            for j in range(n)
        ]
        blur = registry.require("motion_blur").create(shutter=10.0, samples=2)
        calls = 0
        original = EffectProcessor._placement_at

        def spy(self: EffectProcessor, *args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            return original(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(EffectProcessor, "_placement_at", spy)
        _render(gl, _shape(_square((255, 255, 255), 60), blur, *moves), 20)
        # 調べる時刻と描く時刻（等しく分けた時刻を含む）と、今と前の配置の分まで
        assert 0 < calls <= MOTION_PROBES + 2 * MOTION_SAMPLES + 2

    def test_a_move_held_in_an_earlier_filter_does_not_blur_outside_it(
        self, gl: OffscreenGLContext
    ) -> None:
        # 絵と交わらない範囲の中だけを動かした後、次の範囲の中でぶらしても、絵は動いていない
        # 前は前の範囲の中の動きを絵全体の動きに数え、止まった絵に尾を付けていた
        blur = registry.require("motion_blur").create(shutter=4.0, samples=16)
        source = _square((255, 255, 255), 60)
        head = (self._region(-1000.0, 50), self._sliding(), self._region(0.0, 4000))
        sharp = _render(gl, _shape(source, *head), 20)
        blurred = _render(gl, _shape(source, *head, blur), 20)
        assert np.abs(sharp.astype(int) - blurred.astype(int)).max() <= 1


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

    def test_a_huge_radius_from_a_file_still_draws(self, gl: OffscreenGLContext) -> None:
        # 作品のファイルの範囲は欄の上限で切られない 均しの読む数を止めないと、範囲 100 万で
        # 1 画素ごとに 10 万回読んで描画が止まる 読む間を広げても一様な板の色は変わらない
        # （大きさを変えないので、板の中は板の色だけを読む）
        lens = registry.require("lens_blur").create(
            radius=AnimatedValue(static=1_000_000.0), manner="aviutl", light=32.0, fixed_size=True
        )
        image = _render(gl, _shape(_square((128, 128, 128), 200), lens))
        board = image[HEIGHT // 2 - 90 : HEIGHT // 2 + 90, WIDTH // 2 - 90 : WIDTH // 2 + 90]
        assert np.abs(board.astype(int) - 128).max() <= 2
