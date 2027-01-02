"""AviUtl2 本体のフィルタのうち、写す先を新しく作った 8 つ（#594）

拡張色設定・ライト・簡易変形・メッシュ変形・ノイズ除去・インターレース解除・オフスクリーン描画・
スクリプト制御 効き方は 2026-12-19 に AviUtl2 v2.1.6a へ ``tools/aviutl_filter_probes.py --sixth``
の見本を書き出させて測った 測った数をここへ定数で持ち、読み込みと描き方がその数を出すかを見る
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sashimono.compat.aviutl.exo import parse_exo
from sashimono.compat.aviutl.mapping import map_object, script_filter_effects
from sashimono.compat.aviutl.objapi import DrawCall
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND, with_fixed_items
from sashimono.core.io.presets import FORMAT_VERSION as PRESET_VERSION
from sashimono.core.io.presets import Preset
from sashimono.core.io.serialize import project_from_dict, project_to_dict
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
from sashimono.effects.motion import MESH_MAX_TRIANGLES
from sashimono.effects.retouch import OFFSCREEN_KIND
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE
from sashimono.effects.sources import SHAPE
from sashimono.engine.decode import probe_media
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer, RenderQuality

RATE = FrameRate(60)


def _body(content: str, *filters: str) -> str:
    """中身 1 つに ``filters`` を積んだ本文 各要素は ``名前\\n項目=値`` の形"""
    name, _, params = content.partition("\n")
    blocks = ["[Object]", "frame=0,59", "[Object.0]", f"effect.name={name}"]
    blocks.extend(line for line in params.splitlines() if line)
    for index, block in enumerate(filters, start=1):
        filter_name, _, body = block.partition("\n")
        blocks.append(f"[Object.{index}]")
        blocks.append(f"effect.name={filter_name}")
        blocks.extend(line for line in body.splitlines() if line)
    last = len(filters) + 1
    blocks += [f"[Object.{last}]", "effect.name=標準描画", "X=0.00"]
    return "\n".join(blocks) + "\n"


SQUARE = "図形\n図形の種類=四角形\nサイズ=200\n色=ffffff"


def _mapped(
    *filters: str, content: str = SQUARE
) -> tuple[GeneratedSource | None, list[Effect], CompatibilityReport]:
    report = CompatibilityReport()
    item = map_object(parse_exo(_body(content, *filters)).objects[0], RATE, report=report)
    assert item is not None
    return item.clip.source, list(item.clip.effects), report


def _one(*filters: str) -> tuple[Effect, CompatibilityReport]:
    _, effects, report = _mapped(*filters)
    assert len(effects) == 1, [effect.kind for effect in effects]
    return effects[0], report


def _luma_key(values: dict[str, float | str]) -> Effect:
    """読み込んだ ルミナンスキー AviUtl2 が保存した初期値に ``values`` を重ねる"""
    fields = {"基準輝度": "2048", "輝度範囲": "512", "モード": "暗い部分を透過"}
    fields |= {
        key: value if isinstance(value, str) else f"{value:g}" for key, value in values.items()
    }
    effect, _ = _one(
        "ルミナンスキー\n" + "\n".join(f"{key}={value}" for key, value in fields.items())
    )
    return effect


def _static(effect: Effect, name: str) -> float:
    value = effect.params[name]
    assert isinstance(value, AnimatedValue)
    return value.static


class TestTables:
    def test_light_maps_each_field(self) -> None:
        """欄の名前を取り違えると、読んだ ライト が既定の強さで光り、記録にも出ない"""
        effect, report = _one("ライト\n強さ=150.0\n拡散=40\n比率=-30.0\n逆光=1\n色=ff8000")
        assert effect.kind == "light"
        assert _static(effect, "strength") == 150.0
        assert _static(effect, "spread") == 40.0
        assert _static(effect, "ratio") == -30.0
        assert effect.params["backlight"] is True
        colour = effect.params["color"]
        assert isinstance(colour, tuple)
        assert colour[:3] == pytest.approx((1.0, 128 / 255, 0.0), abs=1e-3)
        assert report.is_empty

    def test_noise_reduction_maps_each_field(self) -> None:
        """範囲 と しきい値 を取り違えると、均す強さが大きく変わったまま黙って読める"""
        effect, report = _one("ノイズ除去\n強さ=50.0\n範囲=5\nしきい値=40")
        assert effect.kind == "noise_reduction"
        assert (_static(effect, "strength"), _static(effect, "range")) == (50.0, 5.0)
        assert _static(effect, "threshold") == 40.0
        assert report.is_empty

    @pytest.mark.parametrize(
        ("name", "field"), [("奇数", "odd"), ("偶数", "even"), ("二重化", "double")]
    )
    def test_deinterlace_reads_the_three_methods(self, name: str, field: str) -> None:
        """選び肢の名前が外れると、どの方法も既定の 奇数 で描かれる"""
        effect, report = _one(f"インターレース解除\n解除方法={name}")
        assert effect.kind == "deinterlace"
        assert effect.params["field"] == field
        assert report.is_empty

    def test_offscreen_becomes_the_place_here_effect(self) -> None:
        """写さないと、後ろのフィルタが絵の座標で掛かり、クリッピングが絵を切ってしまう"""
        effect, report = _one("オフスクリーン描画")
        assert effect.kind == OFFSCREEN_KIND
        assert report.is_empty


class TestScriptControl:
    def test_the_script_keeps_its_lines(self) -> None:
        """``\\n`` を戻さないと、2 行目からが 1 行目の続きとして読まれ Lua が止まる"""
        effect, report = _one("スクリプト制御\nスクリプト=obj.ox = 100\\nobj.alpha = 0.5")
        assert effect.kind == SCRIPT_CONTROL_KIND
        assert effect.params[SCRIPT_SOURCE] == "obj.ox = 100\nobj.alpha = 0.5"
        assert report.is_empty

    def test_an_empty_script_adds_nothing(self) -> None:
        """空の台本を積むと、Lua の実行を毎コマ空回りさせる"""
        _, effects, report = _mapped("スクリプト制御\nスクリプト=")
        assert effects == []
        assert report.is_empty

    def test_a_colour_field_given_as_a_number_is_read_as_rgb(self) -> None:
        """``obj.effect("縁取り","縁色",0xff0000)`` は AviUtl2 で赤い縁になった"""
        (effect,) = script_filter_effects("縁取り", {"縁色": 0xFF0000, "サイズ": 3})
        colour = effect.params["color"]
        assert isinstance(colour, tuple)
        assert colour[:3] == pytest.approx((1.0, 0.0, 0.0))


def _corners(effect: Effect) -> list[tuple[float, float]]:
    return [(_static(effect, f"point{i}_x"), _static(effect, f"point{i}_y")) for i in range(4)]


class TestSimpleDeform:
    def test_eight_numbers_are_the_corners_from_the_centre(self) -> None:
        """f6sd04: 左上を 9 だけ右へ寄せた台形 外形の左が 819 になった（四角は 810 から）"""
        effect, report = _one(
            "簡易変形\n時間経過=0.00\n分割数=30\n座標=-141,-150,150,-150,150,150,-150,150"
        )
        assert effect.kind == "mesh_deform"
        assert effect.params["absolute"] is True
        # Y は上が正へ返す 並びは同じ一周（左上・右上・右下・左下）
        assert _corners(effect) == [(-141, 150), (150, 150), (150, -150), (-150, -150)]
        assert report.is_empty

    def test_a_still_time_stays_on_the_first_set(self) -> None:
        """f6sd06 f6sd07: 動かない 時間経過 は 50 でも 100 でも 1 組目の絵だった"""
        numbers = ",".join(["-150,-150,150,-150,150,150,-150,150"] + ["0"] * 8)
        effect, _ = _one(f"簡易変形\n時間経過=100.00\n分割数=30\n座標={numbers}")
        assert _corners(effect)[0] == (-150, 150)

    def test_a_moving_time_walks_toward_the_second_set(self) -> None:
        """割合を掛け損ねると、動かした 時間経過 でも 1 組目のまま止まる"""
        numbers = ",".join(["-150,-150,150,-150,150,150,-150,150"] + ["0"] * 8)
        effect, _ = _one(f"簡易変形\n時間経過=0.00,100.00,直線移動,0\n分割数=30\n座標={numbers}")
        value = effect.params["point0_x"]
        assert isinstance(value, AnimatedValue)
        assert value.at(0) == pytest.approx(-150.0)
        assert value.at(59) == pytest.approx(0.0, abs=1e-6)

    def test_braces_are_not_read(self) -> None:
        """f6sd03: ``{}`` で囲んだ座標は AviUtl2 でも元の絵のままだった"""
        _, effects, report = _mapped(
            "簡易変形\n分割数=30\n座標={-100,-150,150,-150,150,150,-150,150}"
        )
        assert effects == []
        assert "簡易変形の座標の書き方" in report.missing

    def test_the_division_becomes_triangles(self) -> None:
        """f6sd05 f6sd15 f6sd16: 分割数 n は絵を n x n に割った三角で描いた

        写し損ねると、分割数 1 の台形が双一次で描かれ、AviUtl2 と升目の線の折れ方が違う
        （差 47） 細かい 分割数 も三角のまま渡す（30 で双一次とほぼ同じ絵）
        """
        body = "座標=-100,-150,150,-150,150,150,-150,150"
        for divisions in (1, 4, 30):
            effect, report = _one(f"簡易変形\n分割数={divisions}\n{body}")
            assert effect.params["triangles"] == divisions
            assert report.is_empty

    def test_a_division_past_the_limit_stays_smooth(self) -> None:
        """上限を越える 分割数 は双一次で描く 越えたまま渡すと小升が細かすぎて重い"""
        effect, _ = _one(
            f"簡易変形\n分割数={MESH_MAX_TRIANGLES + 1}\n座標=-100,-150,150,-150,150,150,-150,150"
        )
        assert effect.params.get("triangles", 0) == 0


def _grid(columns: int, rows: int) -> list[tuple[float, float]]:
    return [
        (-150 + 300 * column / (columns - 1), -150 + 300 * row / (rows - 1))
        for row in range(rows)
        for column in range(columns)
    ]


class TestMeshDeform:
    def test_a_grid_keeps_the_row_order_and_flips_y(self) -> None:
        """並びや Y の向きを取り違えると、格子が上下に裏返って絵が折れる"""
        numbers = []
        for row in (-150, 0, 150):
            for column in (-150, 0, 150):
                numbers += [column + (20 if (row, column) == (0, 0) else 0), row]
        body = ",".join(str(value) for value in numbers)
        effect, report = _one(
            f"メッシュ変形\n変形率=50.0\n横格子点=3\n縦格子点=3\n分割数=30\n座標={body}"
        )
        assert effect.params["absolute"] is True
        assert _static(effect, "amount") == 50.0
        grid = effect.params["grid"]
        assert isinstance(grid, tuple)
        assert grid[:2] == (3.0, 3.0)
        assert grid[2:4] == (-150.0, 150.0)
        assert grid[2 + 2 * 4 : 2 + 2 * 4 + 2] == (20.0, -0.0)
        assert report.is_empty

    def test_the_division_is_shared_by_the_cells(self) -> None:
        """f6ms04 f6ms08 f6ms09: 3x3 の格子の 分割数 1・2・4 は升ごとに 1・1・2 に割った

        升ごとに 分割数 のまま割ると、2 と 4 で AviUtl2 との差が 26 と 8 に開く
        """
        body = ",".join(str(value) for point in _grid(3, 3) for value in point)
        for divisions, expected in ((1, 1), (2, 1), (4, 2)):
            effect, _ = _one(
                f"メッシュ変形\n横格子点=3\n縦格子点=3\n分割数={divisions}\n座標={body}"
            )
            assert effect.params["triangles"] == expected

    def test_two_by_two_uses_the_corner_sliders(self) -> None:
        """2x2 の並び（左上・右上・左下・右下）を一周の順へ直さないと、四隅がねじれる"""
        effect, _ = _one(
            "メッシュ変形\n横格子点=2\n縦格子点=2\n分割数=30\n座標=-140,-150,150,-150,-150,150,150,150"
        )
        assert _corners(effect) == [(-140, 150), (150, 150), (150, -150), (-150, -150)]
        assert "grid" not in effect.params or effect.params["grid"] == ()

    def test_a_count_that_does_not_fit_the_grid_draws_the_picture_as_is(self) -> None:
        """数の合わない座標を格子に入れると、足りない点が 0 に寄って絵が潰れる"""
        _, effects, report = _mapped("メッシュ変形\n横格子点=3\n縦格子点=3\n座標=1,2,3")
        assert effects == []
        assert report.is_empty

    def test_a_grid_past_the_shader_limit_is_counted(self) -> None:
        """シェーダの配列を越える格子を黙って渡すと、点がはみ出して描けない"""
        body = ",".join(["0"] * (10 * 2 * 2))
        _, effects, report = _mapped(f"メッシュ変形\n横格子点=10\n縦格子点=2\n座標={body}")
        assert effects == []
        assert any("格子点" in name for name in report.missing)


class TestExtendedColour:
    def test_it_recolours_a_shape_right_after_the_content(self) -> None:
        """f6ex05: 赤い四角の後ろの 拡張色設定（R0 G0 B255）で青い四角になった"""
        source, effects, report = _mapped(
            "拡張色設定\nR=0\nG=0\nB=255\n色空間=RGB", content=SQUARE.replace("ffffff", "ff0000")
        )
        assert source is not None
        assert source.params["color"] == (0.0, 0.0, 1.0, 1.0)
        assert effects == []
        assert report.is_empty

    def test_it_does_nothing_after_another_filter(self) -> None:
        """f6ex07: ぼかし や クリッピング の後ろでは色が変わらなかった"""
        source, effects, report = _mapped(
            "ぼかし\n範囲=5",
            "拡張色設定\nR=0\nG=0\nB=255",
        )
        assert source is not None
        assert source.params["color"] == (1.0, 1.0, 1.0, 1.0)
        assert [effect.kind for effect in effects] == ["blur"]
        assert report.is_empty


class TestSaved:
    def test_the_new_fields_survive_a_save_and_load(self) -> None:
        """足した欄が保存で落ちると、開き直した作品だけ違う絵になる"""
        effects = (
            registry.require("light").create(strength=150.0, backlight=True),
            registry.require("noise_reduction").create(threshold=30.0),
            registry.require("deinterlace").create(field="double"),
            registry.require("mesh_deform").create(absolute=True, amount=40.0),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 1\nobj.oy = 2"),
        )
        project = _project(GeneratedSource(kind=SHAPE.kind, params={}), effects)
        loaded = project_from_dict(project_to_dict(project))
        clip = loaded.timeline.tracks[0].clips[0]
        assert clip.effects == project.timeline.tracks[0].clips[0].effects

    def test_a_preset_with_the_aviutl_mesh_is_refused_by_older_versions(self) -> None:
        """0.2.9 までの本体は 点を絵の真ん中からの位置で持つ・変形率・三角で描く分割数 を捨て、
        点を前からのずれとして読んで崩れた絵を黙って当てる 新しい版で書いて止めさせる
        """
        definition = registry.require("mesh_deform")
        for changes in ({"absolute": True}, {"amount": 50.0}, {"triangles": 2}):
            written = Preset(name="互換", effects=(definition.create(**changes),)).to_dict()
            assert written["version"] == PRESET_VERSION
        plain = Preset(name="標準", effects=(definition.create(point0_x=10.0),)).to_dict()
        assert plain["version"] == 1

    def test_an_old_mesh_deform_opens_as_offsets(self) -> None:
        """足す前の作品の mesh_deform には absolute と amount が無い 前と同じずらしで開く"""
        definition = registry.require("mesh_deform")
        params = definition.normalize({"point0_x": AnimatedValue(10.0)})
        assert params["absolute"] is False
        assert isinstance(params["amount"], AnimatedValue)
        assert params["amount"].static == 100.0


WIDTH, HEIGHT = 400, 300


def _project(
    source: GeneratedSource | None, effects: tuple[Effect, ...], media: MediaItem | None = None
) -> Project:
    project = Project.create(ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(30)))
    if media is not None:
        project = project.with_media((media,))
        clip = Clip(
            timeline_start=0, duration=30, media_id=media.id, effects=effects, native_size=True
        )
    else:
        clip = Clip(timeline_start=0, duration=30, source=source, effects=effects)
    track = Track(kind=TrackKind.VIDEO, clips=(clip,))
    return project.with_timeline(project.timeline.__class__(rate=project.rate, tracks=(track,)))


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


@pytest.fixture
def draw(gl: OffscreenGLContext) -> Callable[[Project], np.ndarray]:
    def render(project: Project) -> np.ndarray:
        renderer = FrameRenderer(project, context=gl)
        try:
            return np.asarray(renderer.render(0))
        finally:
            renderer.close()

    return render


def _png(path: Path, grey: np.ndarray) -> MediaItem:
    from PySide6.QtGui import QImage

    height, width = grey.shape
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    rgba[..., :3] = grey[..., None]
    rgba[..., 3] = 255
    image = QImage(rgba.tobytes(), width, height, width * 4, QImage.Format.Format_RGBA8888)
    assert image.save(str(path))
    return probe_media(path)


def _square(*effects: Effect) -> Project:
    return _project(SHAPE.create(width=100.0, height=100.0, color=(1.0, 1.0, 1.0, 1.0)), effects)


def _painted(image: np.ndarray) -> tuple[int, int, int, int]:
    ys, xs = np.nonzero(image[..., :3].max(axis=2) > 16)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


class TestDrawn:
    def test_noise_reduction_pulls_a_lone_peak_by_the_threshold_rule(
        self, draw: Callable[[Project], np.ndarray], tmp_path: Path
    ) -> None:
        """f6dn08: 128 の地に 146 の 1 画素 既定（範囲 2・しきい値 20）で真ん中は 144 になった

        差 18 は しきい値 20 との差の 2 だけ効き、5x5 の 24 個で 146 - 2 x 24 / 25
        """
        # 大きさは偶数にする 奇数だと画面の画素の間に置かれ、1 画素の山が 2x2 へ割れる
        grey = np.full((50, 50), 128, dtype=np.uint8)
        grey[25, 25] = 146
        media = _png(tmp_path / "peak.png", grey)
        effect = registry.require("noise_reduction").create()
        image = draw(_project(None, (effect,), media))
        red = image[..., 0].astype(int)
        y, x = np.unravel_index(int(np.argmax(red)), red.shape)
        assert abs(red[y, x] - 144) <= 1
        assert abs(red[y, x + 1] - 128) <= 1

    def test_deinterlace_rebuilds_the_odd_rows_from_their_neighbours(
        self, draw: Callable[[Project], np.ndarray], tmp_path: Path
    ) -> None:
        """f6il01: 奇数 は 0 から数えて偶数の行を残し、ほかの行を上下の平均で埋めた"""
        grey = np.zeros((40, 40), dtype=np.uint8)
        grey[0::2] = 200
        grey[1::2] = 40
        media = _png(tmp_path / "fields.png", grey)
        effect = registry.require("deinterlace").create(field="odd")
        image = draw(_project(None, (effect,), media))
        top, left = (HEIGHT - 40) // 2, (WIDTH - 40) // 2
        rows = image[top + 2 : top + 38, left + 20, 0].astype(int)
        assert np.all(np.abs(rows - 200) <= 1)

    def test_light_spreads_a_halo_by_the_spread(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """f6lt01: 光の外形は 拡散 の分だけ広がった"""
        effect = registry.require("light").create(spread=20.0)
        plain = _painted(draw(_square()))
        lit = _painted(draw(_square(effect)))
        assert lit[0] < plain[0] and lit[2] > plain[2]
        assert plain[0] - lit[0] <= 21

    def test_offscreen_moves_later_filters_to_the_screen(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """f6of02: オフスクリーン描画 の後ろの クリッピング は画面の端から数える

        上 60 は画面の上の何も無い所を切るだけで、絵は欠けない
        """
        crop = registry.require("crop").create(top=60.0)
        cut = _painted(draw(_square(crop)))
        kept = _painted(draw(_square(registry.require(OFFSCREEN_KIND).create(), crop)))
        assert cut[1] - kept[1] >= 59
        assert kept == _painted(draw(_square()))

    def test_a_lua_script_moves_the_object(self, draw: Callable[[Project], np.ndarray]) -> None:
        """f6sc01: ``obj.ox = 100`` で四角が右へ 100 動いた"""
        effect = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 100")
        plain = _painted(draw(_square()))
        moved = _painted(draw(_square(effect)))
        assert moved[0] - plain[0] == pytest.approx(100, abs=1)


def _fixed_square(*effects: Effect, x: float = 0.0, scale: float = 100.0) -> Project:
    """配置（固定の欄）を持つ四角 ``x`` は配置の X ``scale`` は配置の拡大率"""
    clip = Clip(
        timeline_start=0,
        duration=30,
        source=SHAPE.create(width=100.0, height=100.0, color=(1.0, 1.0, 1.0, 1.0)),
        effects=effects,
    )
    clip = with_fixed_items(clip, picture=True)
    placed = tuple(
        effect.with_param("pos_x", AnimatedValue(x)).with_param("scale", AnimatedValue(scale))
        if effect.fixed and effect.kind == TRANSFORM_EFFECT_KIND
        else effect
        for effect in clip.effects
    )
    project = Project.create(ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(30)))
    track = Track(kind=TrackKind.VIDEO, clips=(replace(clip, effects=placed),))
    return project.with_timeline(project.timeline.__class__(rate=project.rate, tracks=(track,)))


class TestReviewed:
    """PR #649 のレビューで見つかった食い違い"""

    def test_two_offscreens_place_once(self, draw: Callable[[Project], np.ndarray]) -> None:
        """オフスクリーン描画を 2 つ積んでも配置は 1 回 掛け直すと X 100 が 200 動く"""
        offscreen = registry.require(OFFSCREEN_KIND).create()
        once = _painted(draw(_fixed_square(offscreen, x=100.0)))
        twice = _painted(draw(_fixed_square(offscreen, offscreen, x=100.0)))
        assert twice == once

    def test_grid_sizes_that_are_not_numbers_are_counted(self) -> None:
        """``横格子点=inf`` を整数にすると例外で読み込みごと止まる 記録して効果を省く"""
        _, effects, report = _mapped("メッシュ変形\n横格子点=inf\n縦格子点=3\n座標=1,2")
        assert effects == []
        assert any("横格子点" in name for name in report.missing)

    def test_a_still_value_with_an_expression_is_counted(self) -> None:
        """参照式の旗は値が同じでも時間で変わる 頭の値へ止めたら記録に出す"""
        _, _, report = _mapped(
            "拡張色設定\nR=0,0,直線移動,8|255\nG=0\nB=255",
            content=SQUARE,
        )
        assert any("拡張色設定のR" in name for name in report.missing)

    def test_the_preset_version_does_not_depend_on_how_a_value_is_written(self) -> None:
        """``"amount": 50`` や ``"absolute": "1"`` も描く側は同じ絵にする 版も同じにする"""
        for params in ({"amount": 50}, {"absolute": "1"}, {"triangles": 2.0}):
            effect = Effect(kind="mesh_deform", params=params)  # type: ignore[arg-type]
            assert Preset(name="互換", effects=(effect,)).to_dict()["version"] == PRESET_VERSION
        for params in ({"amount": 100}, {"absolute": 0}, {"triangles": 0}):
            effect = Effect(kind="mesh_deform", params=params)  # type: ignore[arg-type]
            assert Preset(name="標準", effects=(effect,)).to_dict()["version"] == 1

    def test_a_twisted_cell_still_finds_its_triangle(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """双一次で引けないねじれた升でも、三角に入る画素は描く 引けた所だけ見ると穴が開く"""
        # レビューで挙がった形を半分に縮めた物（画面に収めるため 縮めても升のねじれは同じ）
        corners = ((-100.0, -50.0), (-150.0, 100.0), (-100.0, -150.0), (0.0, 0.0))
        params: dict[str, Any] = {"absolute": True, "triangles": 4}
        for index, (x, y) in enumerate(corners):
            params[f"point{index}_x"] = x
            params[f"point{index}_y"] = -y
        effect = registry.require("mesh_deform").create(**params)
        image = draw(_square(effect))
        # 絵の真ん中から (-122.75, 29.25)（Y は下が正）の画素
        assert image[int(HEIGHT / 2 + 29.25), int(WIDTH / 2 - 122.75), :3].max() > 100

    def test_denoise_after_a_move_reads_the_moved_picture(
        self, draw: Callable[[Project], np.ndarray], tmp_path: Path
    ) -> None:
        """動かした後の絵を元の範囲で切ると、範囲 0 でも別の画素を読んで色が変わる"""
        ramp = np.tile(np.linspace(0, 255, 40).astype(np.uint8), (40, 1))
        media = _png(tmp_path / "ramp.png", ramp)
        move = registry.require("transform").create(pos_x=80.0)
        idle = registry.require("noise_reduction").create(range=0.0)
        moved = draw(_project(None, (move,), media))
        denoised = draw(_project(None, (move, idle), media))
        assert np.abs(moved.astype(int) - denoised.astype(int)).max() <= 1

    def test_deinterlace_after_a_move_still_works(
        self, draw: Callable[[Project], np.ndarray], tmp_path: Path
    ) -> None:
        """動かした後の絵を元の範囲で見ると、絵の外と見なして何もしなかった"""
        grey = np.zeros((40, 40), dtype=np.uint8)
        grey[0::2] = 200
        grey[1::2] = 40
        media = _png(tmp_path / "fields.png", grey)
        move = registry.require("transform").create(pos_x=80.0)
        effect = registry.require("deinterlace").create(field="odd")
        image = draw(_project(None, (move, effect), media))
        top, left = (HEIGHT - 40) // 2, (WIDTH - 40) // 2 + 80
        rows = image[top + 2 : top + 38, left + 20, 0].astype(int)
        assert np.all(np.abs(rows - 200) <= 1)

    def test_deinterlace_picks_rows_in_a_half_quality_preview(
        self, gl: OffscreenGLContext, tmp_path: Path
    ) -> None:
        """1/2 画質の 1 画素は画面の 2 行を混ぜた物 縮める前の行を選ばないと、書き出しで消える
        行の色（200）がプレビューに残る（掛かる道ごとの試験は ``test_deinterlace_preview.py``）"""
        grey = np.zeros((40, 40), dtype=np.uint8)
        grey[0::2] = 200
        grey[1::2] = 40
        media = _png(tmp_path / "fields.png", grey)
        effect = registry.require("deinterlace").create(field="even")
        renderer = FrameRenderer(
            _project(None, (effect,), media), context=gl, quality=RenderQuality(2)
        )
        try:
            image = np.asarray(renderer.render(0)).astype(int)
        finally:
            renderer.close()
        top, left = (HEIGHT - 40) // 4, (WIDTH - 40) // 4
        rows = image[top + 2 : top + 18, left + 10, 0]
        assert np.all(np.abs(rows - 40) <= 1)

    def test_a_lua_script_runs_after_the_effects_before_it(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """反転の後ろの Lua が読み込んだ赤い四角は赤いまま 後へ回すと水色に反転していた"""
        invert = registry.require("invert").create()
        script = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.load("figure", "四角形", 0xff0000, 100)'
        )
        image = draw(_square(invert, script))
        painted = image[..., :3].max(axis=2) > 100
        assert painted.any()
        red = image[painted][:, :3].mean(axis=0)
        assert red[0] > 200 and red[1] < 60 and red[2] < 60

    def test_a_failed_lua_script_passes_the_picture_through(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """途中で止まった Lua の書きかけ（位置）は後ろへ渡さない 止まる前の絵のまま描く"""
        script = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 100\nerror('x')")
        assert _painted(draw(_square(script))) == _painted(draw(_square()))


def _red_square(*effects: Effect) -> Project:
    return _project(SHAPE.create(width=100.0, height=100.0, color=(1.0, 0.0, 0.0, 1.0)), effects)


def _mean_colour(image: np.ndarray) -> np.ndarray:
    """明るい画素の平均の色 何も描かれなければ検査を落とす"""
    painted = image[..., :3].max(axis=2) > 100
    assert painted.any()
    return np.asarray(image[painted][:, :3].mean(axis=0))


def _mesh_cover(corners: tuple[tuple[float, float], ...], n: int) -> tuple[np.ndarray, np.ndarray]:
    """三角で描いた升がどの画素を覆うかを CPU で数える 返すのは 確かに中・確かに外 の 2 枚

    ``corners`` は左上・右上・右下・左下（スライダの順）の絵の真ん中からの位置（Y は下が正）
    三角の境の画素は丸めで揺れるので、どちらにも入れない
    """
    tl, tr, br, bl = (np.array([WIDTH / 2 + x, HEIGHT / 2 + y]) for x, y in corners)
    ys, xs = np.mgrid[0:HEIGHT, 0:WIDTH]
    points = np.stack([xs + 0.5, ys + 0.5], axis=-1)
    best = np.full((HEIGHT, WIDTH), -np.inf)

    def at(s: float, t: float) -> np.ndarray:
        return np.asarray((tl * (1 - s) + tr * s) * (1 - t) + (bl * (1 - s) + br * s) * t)

    def cross(u: np.ndarray, v: np.ndarray) -> np.ndarray:
        return np.asarray(u[..., 0] * v[..., 1] - u[..., 1] * v[..., 0])

    for i in range(n):
        for j in range(n):
            a, b = at(j / n, i / n), at((j + 1) / n, i / n)
            c, d = at((j + 1) / n, (i + 1) / n), at(j / n, (i + 1) / n)
            for p, q, r in ((a, b, d), (b, c, d)):
                area = float(cross(q - p, r - p))
                if abs(area) < 1e-6:
                    continue
                wp = cross(q - points, r - points) / area
                wq = cross(r - points, p - points) / area
                weight = np.minimum(np.minimum(wp, wq), 1 - wp - wq)
                best = np.maximum(best, weight)
    return best > 0.02, best < -0.1


class TestReviewedAgain:
    """PR #649 の 2 回目のレビューで見つかった食い違い"""

    def test_grid_sizes_written_but_unreadable_are_counted(self) -> None:
        """``横格子点=foo`` を既定の 5 と読むと、座標の数が合わない格子で黙って描く 記録して省く"""
        coords = ",".join("0" for _ in range(20))
        _, effects, report = _mapped(f"メッシュ変形\n横格子点=foo\n縦格子点=2\n座標={coords}")
        assert effects == []
        assert any("横格子点" in name for name in report.missing)
        _, effects, report = _mapped(f"メッシュ変形\n横格子点=foo\n縦格子点=bar\n座標={coords}")
        assert effects == []
        assert any("横格子点" in name for name in report.missing)
        assert any("縦格子点" in name for name in report.missing)

    def test_an_amount_past_the_range_needs_the_new_preset_version(self) -> None:
        """``AnimatedValue(150)`` は描く側が 150% で掛ける

        100 へ収めて版 1 で書くと、前の版が変形率を知らずに違う絵を描く
        """
        effect = Effect(kind="mesh_deform", params={"amount": AnimatedValue(150.0)})
        assert Preset(name="互換", effects=(effect,)).to_dict()["version"] == PRESET_VERSION

    @pytest.mark.parametrize(
        "corners",
        [
            # ねじれた升 双一次の逆が升の外の有限の値を返し、近くだけ見ると三角を取り逃がした
            # レビューで挙がった形を半分に縮めた物 直す前は 932 画素が欠けた
            ((-25.0, 25.0), (50.0, -50.0), (-50.0, -50.0), (75.0, -75.0)),
            # 凸な升 囲む四角の中で升の外の画素は探さずに透明にする
            ((-50.0, -50.0), (50.0, -50.0), (0.0, 25.0), (-50.0, 50.0)),
            # 凹んだ升 四隅の凸包の外は探さない 凸包の中の空いた所は総当たりで確かめる
            ((-50.0, -50.0), (50.0, -50.0), (-15.0, -10.0), (-50.0, 50.0)),
        ],
    )
    def test_the_triangles_cover_what_they_should(
        self, draw: Callable[[Project], np.ndarray], corners: tuple[tuple[float, float], ...]
    ) -> None:
        """三角が覆う画素は描き、覆わない画素は描かない CPU で数えた覆い方と比べる"""
        params: dict[str, Any] = {"absolute": True, "triangles": 4}
        for index, (x, y) in enumerate(corners):
            params[f"point{index}_x"] = x
            params[f"point{index}_y"] = -y
        image = draw(_square(registry.require("mesh_deform").create(**params)))
        inside, outside = _mesh_cover(corners, 4)
        lit = image[..., :3].max(axis=2) > 100
        assert inside.sum() > 100
        assert lit[inside].all()
        assert not lit[outside].any()

    def test_offscreen_before_a_lua_script_keeps_the_picture(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """Lua の前の焼き込みは画面を知らない（OFF_SCREEN） 空の画面として外を消すと絵が消える"""
        invert = registry.require("invert").create()
        offscreen = registry.require(OFFSCREEN_KIND).create()
        script = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 0")
        colour = _mean_colour(draw(_red_square(invert, offscreen, script)))
        assert colour[0] < 60 and colour[1] > 200 and colour[2] > 200

    def test_deinterlace_counts_rows_from_a_moved_full_screen_picture(
        self, draw: Callable[[Project], np.ndarray], tmp_path: Path
    ) -> None:
        """全画面の絵を 1 行動かすと範囲の数は元と同じ 元の範囲で数えると逆の行を残す"""
        grey = np.zeros((HEIGHT, WIDTH), dtype=np.uint8)
        grey[0::2] = 200
        grey[1::2] = 40
        media = _png(tmp_path / "fields.png", grey)
        move = registry.require("transform").create(pos_y=1.0)
        effect = registry.require("deinterlace").create(field="odd")
        image = draw(_project(None, (move, effect), media))
        rows = image[20 : HEIGHT - 20, WIDTH // 2, 0].astype(int)
        assert np.all(np.abs(rows - 200) <= 1)

    def test_an_obj_effect_before_still_comes_first(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """Lua の ``obj.effect`` の単色化は後ろの反転より先 反転を先に掛けると赤のまま残る

        後ろに空の Lua があっても無くても同じ 片方だけ直すと、空の Lua を足すと色が変わる
        """
        tint = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.effect("単色化", "色", 0xff0000, "強さ", 100, "輝度を保持する", 0)'
        )
        invert = registry.require("invert").create()
        empty = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 0")
        for effects in ((tint, invert), (tint, invert, empty)):
            colour = _mean_colour(draw(_square(*effects)))
            assert colour[0] < 60 and colour[1] > 200 and colour[2] > 200

    def test_a_saved_draw_keeps_the_effects_after_it(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """``obj.draw()`` で残した描画にも後ろの反転が掛かる 空の Lua を足して赤へ戻らない"""
        drawn = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.draw()")
        invert = registry.require("invert").create()
        empty = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 0")
        before = _mean_colour(draw(_red_square(drawn, invert)))
        after = _mean_colour(draw(_red_square(drawn, invert, empty)))
        assert before[0] < 60 and before[1] > 200
        assert np.abs(before - after).max() <= 2

    def test_a_failed_lua_script_leaves_the_buffer_as_it_was(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """止まった Lua が退避バッファへ描いた画素は、後ろの Lua が読み戻しても出てこない"""
        target = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.setoption("drawtarget", "tempbuffer", 200, 200)'
        )
        failing = registry.require(SCRIPT_CONTROL_KIND).create(source='obj.draw(0, 0)\nerror("x")')
        reading = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.setoption("drawtarget", "framebuffer")\nobj.load("tempbuffer")'
        )
        image = draw(_square(target, failing, reading))
        assert not (image[..., :3].max(axis=2) > 100).any()


class TestReviewedThird:
    """PR #649 の 3 回目のレビューで見つかった食い違い"""

    def test_an_amount_the_renderer_drops_keeps_the_old_preset_version(self) -> None:
        """``1e31`` は描くときに既定の 100 へ戻る 版を上げると、前の版で同じ絵を開けなくなる"""
        for static in (1e31, -1e31):
            effect = Effect(kind="mesh_deform", params={"amount": AnimatedValue(static)})
            assert Preset(name="標準", effects=(effect,)).to_dict()["version"] == 1
        effect = Effect(kind="mesh_deform", params={"amount": AnimatedValue(150.0)})
        assert Preset(name="互換", effects=(effect,)).to_dict()["version"] == PRESET_VERSION
        # 境の数はコア層が写して持つ 描く側と食い違うと、また版が描き方とずれる
        from sashimono.core.io.serialize import _GPU_FLOAT_LIMIT
        from sashimono.effects.spec import GPU_FLOAT_LIMIT

        assert _GPU_FLOAT_LIMIT == GPU_FLOAT_LIMIT

    def test_a_crop_after_offscreen_keeps_counting_from_the_screen(
        self, draw: Callable[[Project], np.ndarray], tmp_path: Path
    ) -> None:
        """余白だけを切るクリッピングの後も、行は画面の上から数える 素材の端から数えると逆の行"""
        grey = np.zeros((42, 40), dtype=np.uint8)
        grey[0::2] = 200
        grey[1::2] = 40
        media = _png(tmp_path / "fields.png", grey)
        offscreen = registry.require(OFFSCREEN_KIND).create()
        crop = registry.require("crop").create(top=60.0)
        effect = registry.require("deinterlace").create(field="odd")
        plain = draw(_project(None, (offscreen, effect), media))
        cropped = draw(_project(None, (offscreen, crop, effect), media))
        assert np.abs(plain.astype(int) - cropped.astype(int)).max() <= 1

    def test_a_lens_blur_settled_before_a_lua_script_keeps_its_size(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """レンズブラーは大きさを変えない 焼き込みで広げると、後ろの Lua が読む obj.w が変わる"""
        blur = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.effect("レンズブラー", "範囲", 4)'
        )
        invert = registry.require("invert").create()
        width = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = obj.w")
        left = _painted(draw(_red_square(blur, invert, width)))[0]
        moved = _painted(
            draw(_red_square(registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 100")))
        )[0]
        assert abs(left - moved) <= 2

    def test_offscreen_before_a_lua_script_cuts_at_the_screen(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """オフスクリーン描画の後ろのクリッピングは、Lua の前でも画面の端から数える

        画面を知らない作業場で焼くと、左 160 が作業場の端から数えられて四角に届かない
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        crop = registry.require("crop").create(left=160.0)
        script = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 0")
        cut = _painted(draw(_square(offscreen, crop)))
        assert cut[0] == 160
        assert _painted(draw(_square(offscreen, crop, script))) == cut

    def test_effects_after_a_drawing_lua_come_after_its_effects(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """Lua が効果を付けて描いた絵へ、並びで後ろの反転は後から掛かる 先に掛けると赤のまま"""
        drawn = registry.require(SCRIPT_CONTROL_KIND).create(
            source=(
                'obj.effect("単色化", "色", 0xff0000, "強さ", 100, "輝度を保持する", 0)\nobj.draw()'
            )
        )
        invert = registry.require("invert").create()
        colour = _mean_colour(draw(_square(drawn, invert)))
        assert colour[0] < 60 and colour[1] > 200 and colour[2] > 200

    def test_a_lua_script_in_the_project_does_not_load_dll_modules(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """作品の欄の Lua は手元の DLL のモジュールを読まない 開いただけで DLL を走らせる先を選べる

        配布スクリプトからは前と同じく読む 欄の Lua が標準の表（``math.sin``）や大域変数へ
        置いた関数を配布スクリプトが呼んでも、DLL へは届かない 同じランタイムで走らせると、
        置いた関数が配布スクリプトの中で走り、読まない決まりを回って DLL を呼べた
        """
        from sashimono.compat.aviutl import native
        from sashimono.compat.aviutl import runtime as runtime_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        (tmp_path / "板.mod2").write_bytes(b"MZ")
        calls: list[str] = []

        class Fake:
            names = ("scan",)
            path = tmp_path / "板.mod2"

            def call(self, name: str, args: list[Any]) -> list[Any]:
                calls.append(name)
                return [1]

        monkeypatch.setattr(native, "load", lambda path: Fake())
        # DLL を読んだランタイムは手の空いた物の一覧へ返る 試験ごとの一覧にしないと、
        # 後の試験が手放せない物を借りる
        monkeypatch.setattr(runtime_module, "_IDLE_RUNTIMES", [])
        native.set_enabled(True)
        catalog = ScriptCatalog(roots=(tmp_path,))
        entry = catalog.add_text(
            "aviutl:試験/板呼び.anm:0",
            'obj.module("板").scan()\npcall(math.sin, 0)\nif planted then pcall(planted) end',
        )
        field = registry.require(SCRIPT_CONTROL_KIND).create(
            source=(
                'direct = obj.module("板")\n'
                'math.sin = function() return obj.module("板").scan() end\n'
                'planted = function() return obj.module("板").scan() end'
            )
        )
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(catalog, screen=(64, 64))
        try:
            stage.run_ordered(
                clip,
                (field, Effect(kind=entry.identifier, params={})),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
            # 配布スクリプトが自分で呼んだ 1 回だけ
            assert calls == ["scan"]
            runtime = stage._field_runtime
            assert runtime is not None
            assert runtime._lua.globals()["direct"] is None
            # 配布スクリプトのランタイムの標準の表は差し替わっていない
            assert stage._runtime._lua.eval("math.sin(0)") == 0
        finally:
            stage.close()
            native.set_enabled(True)


class TestReviewedFourth:
    """PR #649 の 4 回目のレビューで見つかった食い違い"""

    def test_an_effect_between_two_drawing_luas_stays_before_the_later_requests(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """間の反転は、後ろの Lua が付けた単色化より先 後ろへ回すと右の四角が水色になる"""
        first = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.draw(-100, 0)")
        invert = registry.require("invert").create()
        second = registry.require(SCRIPT_CONTROL_KIND).create(
            source=(
                'obj.effect("単色化", "色", 0xff0000, "強さ", 100, "輝度を保持する", 0)'
                "\nobj.draw(100, 0)"
            )
        )
        colour = _mean_colour(draw(_square(first, invert, second)))
        assert colour[0] > 200 and colour[1] < 60 and colour[2] < 60

    def test_a_request_after_offscreen_stays_on_the_screen_side(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """オフスクリーン描画の後ろの要求は、縮めた後の絵に掛ける

        Lua の前の焼き込みで先に掛けると、空の Lua を足しただけでぼけ幅が半分になる
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        blur = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.effect("ぼかし", "範囲", 20)'
        )
        empty = registry.require(SCRIPT_CONTROL_KIND).create(source="obj.ox = 0")
        plain = draw(_fixed_square(offscreen, blur, scale=50.0)).astype(int)
        padded = draw(_fixed_square(offscreen, blur, empty, scale=50.0)).astype(int)
        assert np.abs(plain - padded).max() <= 2


class TestReviewedFifth:
    """PR #649 の 5 回目のレビューで見つかった食い違い"""

    def test_a_field_lua_does_not_point_at_the_plugin_setting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DLL を読まないランタイムでは、汎用プラグインを探す設定を入れても見つからない

        「設定で探せる」と記録すると、作品の欄の Lua で設定を入れても直らない所へ案内する
        """
        from sashimono.compat.aviutl import native, plugin
        from sashimono.compat.aviutl.objapi import ObjectState
        from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image

        monkeypatch.setattr(plugin, "may_provide", lambda name: True)
        native.set_enabled(True)
        report = CompatibilityReport()
        runtime = LuaScriptRuntime(report=report, instruction_limit=200_000, allow_dll=False)
        runtime.set_roots((tmp_path,))
        runtime.run('m = obj.module("無い")', ObjectState(image=blank_image(8, 8)))
        assert not any("汎用プラグイン" in line for line in report.lines())

    def test_reading_the_size_after_offscreen_does_not_blur_first(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """オフスクリーン描画の後ろの Lua が obj.w を読んでも、ぼかしは縮めた後に掛かる

        読むときに要求を先に掛けると、50% へ縮める前にぼかし、ぼけ幅が倍になる
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        plain = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.effect("ぼかし", "範囲", 20)'
        )
        reading = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.effect("ぼかし", "範囲", 20)\nlocal w = obj.w'
        )
        expected = draw(_fixed_square(offscreen, plain, scale=50.0)).astype(int)
        actual = draw(_fixed_square(offscreen, reading, scale=50.0)).astype(int)
        assert np.abs(expected - actual).max() <= 2

    def test_a_request_does_not_inherit_the_number_of_a_dropped_one(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """捨てられた要求と同じ番地を得た要求が、古い番号で並びの前へ回らない

        番地の重なりは CPython の割り当て次第なので、番地を返す関数を差し替えて必ず重ねる
        重なると、後ろの Lua の青い単色化が間の反転より先に掛かり、右の四角が黄色になる
        """
        from sashimono.engine.render import scripts as scripts_module

        monkeypatch.setattr(scripts_module, "id", lambda value: 1, raising=False)
        first = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.effect("単色化", "色", 0xff0000, "強さ", 100, "輝度を保持する", 0)'
        )
        second = registry.require(SCRIPT_CONTROL_KIND).create(
            source='obj.load("figure", "四角形", 0xffffff, 100)\nobj.draw(-100, 0)'
        )
        invert = registry.require("invert").create()
        third = registry.require(SCRIPT_CONTROL_KIND).create(
            source=(
                'obj.effect("単色化", "色", 0x0000ff, "強さ", 100, "輝度を保持する", 0)'
                "\nobj.draw(100, 0)"
            )
        )
        colour = _mean_colour(draw(_square(first, second, invert, third)))
        assert colour[0] < 60 and colour[1] < 60 and colour[2] > 200

    @pytest.mark.parametrize(
        ("source", "left"),
        [
            # 四角は画面の 150..250 回しても同じ所にあり、画面の 160 で切れる
            pytest.param("obj.rz = 90", 160, id="回す"),
            # 右へ 50 ずらした四隅 画面の 200..300 にあり、画面の 160 では切れない
            pytest.param(
                "obj.drawpoly(0, -50, 0, 100, -50, 0, 100, 50, 0, 0, 50, 0)", 200, id="四隅"
            ),
        ],
    )
    def test_offscreen_after_a_turned_drawing_cuts_at_the_screen(
        self, draw: Callable[[Project], np.ndarray], source: str, left: int
    ) -> None:
        """回すか四隅で置く Lua の描画でも、オフスクリーン描画の後ろは画面の端から切る

        置く前の作業場で切ると、作業場の端から数えた 160 で切り、置いた後の位置がずれる
        """
        script = registry.require(SCRIPT_CONTROL_KIND).create(source=source)
        offscreen = registry.require(OFFSCREEN_KIND).create()
        crop = registry.require("crop").create(left=160.0)
        assert _painted(draw(_square(script, offscreen, crop)))[0] == left


def _field(source: str) -> Effect:
    """作品の欄に書いた Lua（スクリプト制御）"""
    return registry.require(SCRIPT_CONTROL_KIND).create(source=source)


class TestReviewedSixth:
    """PR #649 の 6 回目のレビューで見つかった食い違い"""

    def test_a_crop_after_offscreen_from_lua_counts_from_the_screen(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """オフスクリーン描画の後ろの Lua の クリッピング も、欄の物と同じく画面の端から切る

        置く前の絵をその場で切ると、幅 100 の絵を左から 160 切って何も残らない
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        expected = _painted(draw(_square(offscreen, registry.require("crop").create(left=160.0))))
        lua = _field('obj.effect("クリッピング", "左", 160)')
        actual = draw(_square(offscreen, lua))
        assert expected[0] == 160
        assert _painted(actual) == expected

    def test_a_resize_after_offscreen_from_lua_shrinks_the_screen(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """オフスクリーン描画の後ろの リサイズ は、画面へ置いた絵を画面の真ん中を中心に縮める

        置く前の絵を縮めると、X 100 に置いた四角が X 100 のまま小さくなるだけで、真ん中へ寄らない
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        lua = _field('obj.effect("リサイズ", "拡大率", 50)')
        left, _, right, _ = _painted(draw(_fixed_square(offscreen, lua, x=100.0)))
        assert right - left == pytest.approx(50, abs=2)
        assert (left + right) / 2 == pytest.approx(WIDTH / 2 + 50, abs=2)

    def test_writing_back_the_read_pixels_keeps_the_later_blur(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """getpixeldata で読んで putpixeldata で書き戻しても、オフスクリーン描画の後ろのぼかしは残る

        書き戻すときに積んだ要求を捨てると、ぼかしが消える
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        plain = _field('obj.effect("ぼかし", "範囲", 20)')
        round_trip = _field(
            'obj.effect("ぼかし", "範囲", 20)\n'
            "local data, w, h = obj.getpixeldata()\n"
            'obj.putpixeldata("object", data, w, h)'
        )
        expected = draw(_fixed_square(offscreen, plain, scale=50.0)).astype(int)
        actual = draw(_fixed_square(offscreen, round_trip, scale=50.0)).astype(int)
        assert np.abs(expected - actual).max() <= 2

    def test_a_buffer_keeps_the_later_blur_until_it_is_read_back(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """退避したバッファの画素を読んでも、オフスクリーン描画の後ろのぼかしは縮めた後に掛かる

        読むときにバッファの絵へ先に掛けると、50% へ縮める前にぼかし、ぼけ幅が倍になる
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        plain = _field('obj.effect("ぼかし", "範囲", 20)')
        buffered = _field(
            'obj.effect("ぼかし", "範囲", 20)\n'
            'obj.copybuffer("tmp", "obj")\n'
            'local data = obj.getpixeldata("tmp")\n'
            'obj.copybuffer("obj", "tmp")'
        )
        expected = draw(_fixed_square(offscreen, plain, scale=50.0)).astype(int)
        actual = draw(_fixed_square(offscreen, buffered, scale=50.0)).astype(int)
        assert np.abs(expected - actual).max() <= 2

    def test_a_disabled_offscreen_does_not_cut_at_the_screen(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """切ってあるオフスクリーン描画は、回して描く配布スクリプトの後ろでも境目にならない

        境目にすると、後ろの クリッピング が画面の端から数えて切り、置く前の絵を切らなくなる
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text("aviutl:試験/回す.anm:0", "obj.rz = 90")
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        script = Effect(kind=entry.identifier, params={})
        disabled = replace(registry.require(OFFSCREEN_KIND).create(), enabled=False)
        crop = registry.require("crop").create(left=30.0)
        expected = _painted(draw(_square(script, crop)))
        assert _painted(draw(_square(script, disabled, crop))) == expected

    def test_a_field_lua_cannot_call_a_dll_function_left_in_an_option(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配布スクリプトが obj.setoption へ置いた DLL の関数を、作品の欄の Lua から呼べない

        作ったランタイム（DLL を読む方）の決まりで見ると、欄の Lua が受け取って呼べる
        """
        from sashimono.compat.aviutl import native
        from sashimono.compat.aviutl import runtime as runtime_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        (tmp_path / "板.mod2").write_bytes(b"MZ")
        calls: list[str] = []

        class Fake:
            names = ("scan",)
            path = tmp_path / "板.mod2"

            def call(self, name: str, args: list[Any]) -> list[Any]:
                calls.append(name)
                return [1]

        monkeypatch.setattr(native, "load", lambda path: Fake())
        monkeypatch.setattr(runtime_module, "_IDLE_RUNTIMES", [])
        native.set_enabled(True)
        catalog = ScriptCatalog(roots=(tmp_path,))
        entry = catalog.add_text(
            "aviutl:試験/板置き.anm:0", 'obj.setoption("板", obj.module("板").scan)'
        )
        field = _field('local scan = obj.getoption("板")\nif scan then scan() end')
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(catalog, screen=(64, 64))
        try:
            stage.run_ordered(
                clip,
                (Effect(kind=entry.identifier, params={}), field),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
            assert calls == []
        finally:
            stage.close()
            native.set_enabled(True)

    def test_an_obj_kept_by_a_field_lua_expires(self) -> None:
        """作品の欄の Lua が大域変数へ取っておいた obj と関数は、次の実行から使えない

        使えると、前のクリップの状態や画面を読む口を後から呼べる
        """
        from sashimono.compat.aviutl.objapi import ObjectState
        from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image

        runtime = LuaScriptRuntime(report=CompatibilityReport(), allow_dll=False, isolate_runs=True)
        first = ObjectState(image=blank_image(8, 8))
        assert not runtime.run("saved = obj\nread = obj.getpixel", first).failed
        second = ObjectState(image=blank_image(4, 4))
        assert runtime.run("local w = saved.w", second).failed
        assert runtime.run("read(0, 0)", second).failed
        assert runtime.run("saved.ox = 5", second).failed
        assert first.ox == 0
        # 今の obj はそのまま使える
        assert not runtime.run("obj.ox = obj.w", second).failed
        assert second.ox == 4

    def test_a_field_lua_does_not_bake_past_a_saved_buffer(self) -> None:
        """退避したバッファがあれば、欄の Lua の前の効果を今の絵へ掛けない

        掛けて並びから除くと、効果の前に退避した絵を後で読み戻したときに、その効果が掛からない
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        def apply(image: np.ndarray, effects: tuple[Effect, ...], *rest: Any) -> np.ndarray | None:
            out = image.copy()
            for effect in effects:
                if effect.kind == "invert":
                    out[..., :3] = 255 - out[..., :3]
            return out

        catalog = ScriptCatalog(roots=())
        save = catalog.add_text("aviutl:試験/退避.anm:0", 'obj.copybuffer("tmp", "obj")')
        restore = catalog.add_text("aviutl:試験/戻す.anm:0", 'obj.copybuffer("obj", "tmp")')
        invert = registry.require("invert").create()
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(catalog, screen=(64, 64), apply_effects=apply)
        image = np.zeros((8, 8, 4), dtype=np.uint8)
        image[..., 3] = 255
        try:
            calls, orders = stage.run_ordered(
                clip,
                (
                    Effect(kind=save.identifier, params={}),
                    invert,
                    _field("obj.ox = 0"),
                    Effect(kind=restore.identifier, params={}),
                ),
                image,
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        (call,) = calls
        inverted = int(call.image[0, 0, 0]) == 255
        assert inverted or any(effect.kind == "invert" for effect in orders[0])

    def test_records_of_a_field_lua_are_tagged(self) -> None:
        """作品の欄の Lua が書いた記録には印が付く 絵を送らない人の所で AI へ渡す前に除く目印

        印が無いと、欄の Lua が読んだ画素を debug_print の文へ埋めて AI へ渡せる
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, global_report
        from sashimono.engine.render.scripts import ScriptStage

        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        try:
            stage.run_ordered(
                clip,
                (_field('debug_print("画素 6594")'),),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        missing, _, _ = global_report.records()
        names = [name for name, _ in missing if "画素 6594" in name]
        assert names == [FIELD_LUA_TAG + "debug_print: 画素 6594"]


def _over_white(*effects: Effect) -> Project:
    """白い画面の上に四角（``effects`` を積む）を重ねた作品 透明な所と黒い所を見分ける"""
    project = Project.create(ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(30)))
    ground = Clip(
        timeline_start=0,
        duration=30,
        source=SHAPE.create(width=float(WIDTH), height=float(HEIGHT), color=(1.0, 1.0, 1.0, 1.0)),
    )
    square = Clip(
        timeline_start=0,
        duration=30,
        source=SHAPE.create(width=100.0, height=100.0, color=(1.0, 0.0, 0.0, 1.0)),
        effects=effects,
    )
    tracks = (
        Track(kind=TrackKind.VIDEO, clips=(ground,)),
        Track(kind=TrackKind.VIDEO, clips=(square,)),
    )
    return project.with_timeline(project.timeline.__class__(rate=project.rate, tracks=tracks))


class TestReviewedSixthFollowUp:
    """PR #649 の 6 回目のレビューの後に残した物"""

    def test_a_flip_given_only_vertical_does_not_flip_sideways(self) -> None:
        """obj.effect("反転","上下反転",1) は上下だけ 渡さなかった 左右反転 は AviUtl2 の既定の 0

        こちらの効果の既定（左右 真）で埋めると、左右にも裏返る 埋めるのは欄の Lua と本体の台本
        （配布のスクリプトは前の省略値のまま PR #649 の 43 回目のレビュー）
        """
        (effect,) = script_filter_effects("反転", {"上下反転": 1.0}, aviutl_manner=True)
        assert effect.params["vertical"] is True
        assert effect.params["horizontal"] is False

    @pytest.mark.parametrize(
        ("name", "field", "expected"),
        [
            # AviUtl2 v2.1.6a が保存した初期値 範囲 5・輝度を保持する 1・サイズ 12・強さ 40
            ("ぼかし", "radius", 5.0),
            ("単色化", "keep_luma", True),
            ("モザイク", "size", 12.0),
            ("グロー", "intensity", 40.0),
        ],
    )
    def test_items_not_given_take_the_aviutl2_defaults(
        self, name: str, field: str, expected: float | bool
    ) -> None:
        """欄の Lua と本体の台本で渡さなかった項目は AviUtl2 の初期値で掛かる こちらの既定とは
        数が違う（配布のスクリプトは前の省略値のまま PR #649 の 43 回目のレビュー）"""
        for manner, builtin in ((True, False), (False, True)):
            (effect,) = script_filter_effects(name, {}, aviutl_manner=manner, builtin=builtin)[:1]
            value = effect.params[field]
            assert (value.static if isinstance(value, AnimatedValue) else value) == expected

    @pytest.mark.parametrize(
        ("name", "field", "expected"),
        [
            # 前の版の配布のスクリプトの省略値（効果の側の既定） ぼかしの範囲 8・モザイクの大きさ 16
            ("ぼかし", "radius", 8.0),
            ("モザイク", "size", 16.0),
        ],
    )
    def test_a_distributed_script_keeps_the_old_defaults(
        self, name: str, field: str, expected: float
    ) -> None:
        """配布のスクリプトの obj.effect は、渡さなかった項目を AviUtl2 の初期値で埋めない
        渡した値は今までどおり効く（PR #649 の 43 回目のレビュー）

        埋めると、保存済みの作品の配布のスクリプトが、作品を変えずにぼかしの範囲 8 から 5、
        モザイクの大きさ 16 から 12 の絵に変わる
        """
        (effect,) = script_filter_effects(name, {})[:1]
        value = effect.params[field]
        assert isinstance(value, AnimatedValue)
        assert value.static == expected
        (given,) = script_filter_effects(name, {"範囲" if name == "ぼかし" else "サイズ": 3})[:1]
        value = given.params[field]
        assert isinstance(value, AnimatedValue)
        assert value.static == 3

    def test_an_old_script_keeps_the_old_monochrome_default(self) -> None:
        """壊れると、前からある台本の 単色化 が AviUtl2 の省略値（明るさを保つ）で塗られ、
        保存済みの作品が台本を変えずに淡い色へ変わる（#593 と #594 の取り込みで食い違った所）"""
        (effect,) = script_filter_effects("単色化", {})
        assert effect.params.get("keep_luma") is False

    def test_the_alias_alpha_inversion_is_read(self) -> None:
        """エイリアスの 反転 の 透明度反転 は 反転 の 透明度を反転 へ写る 前は記録に回って落ちた"""
        effect, report = _one("反転\n上下反転=0\n左右反転=0\n輝度反転=0\n色相反転=0\n透明度反転=1")
        assert effect.kind == "flip"
        assert effect.params["alpha"] is True
        assert effect.params["horizontal"] is False
        assert not any("透明度反転" in line for line in report.lines())

    def test_a_preset_with_alpha_inversion_is_refused_by_older_versions(self) -> None:
        """透明度を反転 を入れた反転は新しい版で書く 前の版は欄を捨て、入れ替えないまま当てる"""
        definition = registry.require("flip")
        inverted = Preset(name="反転", effects=(definition.create(alpha=True),)).to_dict()
        plain = Preset(name="反転", effects=(definition.create(),)).to_dict()
        assert inverted["version"] == PRESET_VERSION
        assert plain["version"] == 1

    @pytest.mark.parametrize(
        "kind", ["light", "noise_reduction", "deinterlace", OFFSCREEN_KIND, SCRIPT_CONTROL_KIND]
    )
    def test_a_preset_with_a_new_kind_is_written_as_the_new_version(self, kind: str) -> None:
        """0.2.10 で足した効果を持つプリセットは新しい版で書く 前の版は知らない種類を描かない"""
        effect = registry.require(kind).create()
        assert Preset(name="新しい", effects=(effect,)).to_dict()["version"] == PRESET_VERSION

    def test_alpha_inversion_after_offscreen_turns_the_rest_of_the_screen(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """オフスクリーン描画の後ろの Lua の 透明度反転 は、画面へ置いた後の絵に GPU で掛かる

        置く前の絵に掛けると四角の大きさの中だけが入れ替わり、絵の外の白い地が見えたまま残る
        画面の大きさの入れ物に掛かれば、透明だった画面の残りが白く不透明になる（AviUtl2 の f6sc10）
        """
        offscreen = registry.require(OFFSCREEN_KIND).create()
        lua = _field('obj.effect("反転", "透明度反転", 1)')
        image = draw(_over_white(offscreen, lua)).astype(int)
        middle = image[HEIGHT // 2, WIDTH // 2, :3]
        # 四角は不透明だったので透明になり、白い地が見える 画面の残りは白く不透明になる
        # （AviUtl2 の f6sc10 黒の地の上の試験は TestReviewedSeventh）
        assert middle.min() > 225

    def test_the_effect_list_for_ai_shows_alpha_inversion(self) -> None:
        """AI が読むエフェクトの一覧に 反転 の 透明度を反転 が出る 出ないと AI が掛けられない"""
        from sashimono.ai.operations import _list_effects

        listed = _list_effects(None, {"kind": "flip"})  # type: ignore[arg-type]
        assert isinstance(listed, dict)
        (row,) = listed["effects"]
        names = {parameter["name"]: parameter for parameter in row["parameters"]}
        assert names["alpha"]["type"] == "check"


class TestAlphaInversionEdges:
    """透明度を反転した後の入れ物の範囲（PR #649 の 6 回目の後に残した物）"""

    def test_the_edges_after_alpha_inversion_are_the_whole_buffer(self) -> None:
        """透明度を反転したらバッファ全体が絵になる 裏返すだけなら前と同じく縁を裏返す"""
        from sashimono.effects.edges import EdgeStep, PictureEdges

        flip = registry.require("flip")
        assert flip.moves_edges is not None
        checks = {"alpha": True}
        step = EdgeStep(
            number=lambda name: 0.0,
            checked=lambda name: checks.get(name, False),
            pivot=lambda: (16.0, 16.0),
            placed=(0.0, 0.0, 32.0, 32.0),
            buffer=(0.0, 0.0, 48.0, 40.0),
        )
        cropped = PictureEdges((8.0, 0.0, 32.0, 32.0), (0.5, 0.5, 0.5, 0.5))
        moved = flip.moves_edges(cropped, step)
        assert moved is not None
        assert moved.box == (0.0, 0.0, 48.0, 40.0)
        checks.update(alpha=False, horizontal=True)
        turned = flip.moves_edges(cropped, step)
        assert turned is not None
        assert turned.box == (0.0, 0.0, 24.0, 32.0)

    def test_a_crop_then_alpha_inversion_makes_the_whole_picture_opaque(
        self, gl: OffscreenGLContext
    ) -> None:
        """切った後で透明度を反転すると、絵の縁は入れ物（u_picture 切った後の範囲）全体になる

        AviUtl2 の クリッピング は絵を小さくするので、切った所は入れ物の外で、反転しても
        透明のまま 入れ物の中は全部不透明になるので、縁が前のままだと ノイズ除去 と
        インターレース解除 が縁の外を読まずに端の画素を読み直し、変形は縁の外を透明として扱う
        """
        from sashimono.engine.gpu.effects import EffectProcessor
        from sashimono.engine.gpu.glutil import ScreenQuad, Texture

        image = np.full((32, 32, 4), 255, dtype=np.uint8)
        with gl:
            quad = ScreenQuad()
            processor = EffectProcessor(32, 32, quad)
            texture = Texture(32, 32)
            try:
                texture.upload(image)
                processor.apply(
                    texture,
                    (
                        registry.require("crop").create(left=8.0),
                        registry.require("flip").create(horizontal=False, alpha=True),
                    ),
                    frame=0,
                    fps=30.0,
                )
                assert processor._picture() == (8.0, 0.0, 32.0, 32.0)
                assert processor._edges is not None
                assert processor._edges.box == (8.0, 0.0, 32.0, 32.0)
            finally:
                texture.release()
                processor.release()
                quad.release()


class TestReviewedSeventh:
    """PR #649 の 7 回目のレビュー"""

    def test_the_luminance_key_reads_twelve_bit_luma(self) -> None:
        """ルミナンスキー の 基準輝度 と 輝度範囲 は 0〜4096 2048 は真ん中の灰（しきい値 50）

        百分率のまま入れると上限の 100 で切られ、白まで半分透ける
        """
        read, _ = _one("ルミナンスキー\n基準輝度=2048\n輝度範囲=512\nモード=暗い部分を透過")
        assert _static(read, "threshold") == 50.0
        assert _static(read, "smoothness") == 12.5

    def test_a_script_luminance_key_keeps_the_previous_mapping(self) -> None:
        """スクリプトの obj.effect は前の写し方のまま（#644 の決まり） 描くたびに写すので、
        直すと保存済みの作品のスクリプトの見た目まで変わる 渡さなかった項目も前と同じ既定
        """
        defaults = registry.require("luminance_key").create().params
        (effect,) = script_filter_effects("ルミナンスキー", {})
        assert effect.params["threshold"] == defaults["threshold"]
        assert effect.params["smoothness"] == defaults["smoothness"]
        assert effect.params["manner"] == "native"
        (given,) = script_filter_effects("ルミナンスキー", {"基準輝度": 30.0})
        assert _static(given, "threshold") == 30.0

    def test_a_script_colour_key_is_not_filled_with_twelve_bit_ranges(self) -> None:
        """前の写し方の カラーキー は 色差範囲 を % で読む AviUtl2 の初期値 400 で埋めると
        上限の 100 に張り付き、渡さなかっただけで絵が全部抜ける
        """
        defaults = registry.require("color_key").create().params
        (effect,) = script_filter_effects("カラーキー", {})
        assert effect.params["tolerance"] == defaults["tolerance"]
        assert effect.params["key_color"] == defaults["key_color"]

    def test_a_default_does_not_override_an_alias_given(self) -> None:
        """発光 の 範囲 を渡したら、同じ所へ写る 拡散 の初期値で上書きしない（欄の Lua の写し方）"""
        (effect,) = script_filter_effects("発光", {"範囲": 10.0}, aviutl_manner=True)
        assert _static(effect, "spread") == 10.0

    @pytest.mark.parametrize("name", ["グロー", "発光", "ノイズ", "色ずれ"])
    def test_a_script_glow_keeps_the_look_it_was_saved_with(self, name: str) -> None:
        """配布のスクリプトの obj.effect は 0.2.9 と同じ写し方（標準の効き方）のまま 壊れると、
        点滅などと違ってこの 4 つだけ AviUtl2 の効き方になり、保存済みの作品のスクリプトの
        グローやノイズの見た目が黙って変わる 欄の Lua は読み込みと同じ AviUtl2 の効き方"""
        (legacy,) = script_filter_effects(name, {})
        assert legacy.params.get("manner", "native") == "native"
        (field,) = script_filter_effects(name, {}, aviutl_manner=True)
        assert field.params["manner"] != "native"

    def test_a_script_glow_reads_its_fields_as_before(self) -> None:
        """前の写し方は しきい値 を割合へ直さず、広がりを標準の 範囲 へ入れる（0.2.9 と同じ絵）"""
        (glow,) = script_filter_effects("グロー", {"拡散": 30.0, "しきい値": 0.5})
        assert _static(glow, "radius") == 30.0
        assert _static(glow, "threshold") == 0.5
        (light,) = script_filter_effects("発光", {"範囲": 12.0})
        assert _static(light, "radius") == 12.0

    def test_a_field_lua_cannot_load_a_dll_through_a_saved_loader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配布スクリプトが置いた obj.module を、作品の欄の Lua から呼んでも DLL を読まない

        読むときに DLL は初期化まで走るので、呼ぶときに断っても遅い
        """
        from sashimono.compat.aviutl import native
        from sashimono.compat.aviutl import runtime as runtime_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        (tmp_path / "板.mod2").write_bytes(b"MZ")
        loaded: list[Path] = []

        class Fake:
            names = ("scan",)
            path = tmp_path / "板.mod2"

            def call(self, name: str, args: list[Any]) -> list[Any]:
                return [1]

        def load(path: Path) -> Fake:
            loaded.append(path)
            return Fake()

        monkeypatch.setattr(native, "load", load)
        monkeypatch.setattr(runtime_module, "_IDLE_RUNTIMES", [])
        native.set_enabled(True)
        catalog = ScriptCatalog(roots=(tmp_path,))
        entry = catalog.add_text(
            "aviutl:試験/ローダー置き.anm:0", 'obj.setoption("loader", obj.module)'
        )
        field = _field('local loader = obj.getoption("loader")\nif loader then loader("板") end')
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(catalog, screen=(64, 64))
        try:
            stage.run_ordered(
                clip,
                (Effect(kind=entry.identifier, params={}), field),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
            assert loaded == []
            # 配布スクリプトからは今までどおり読める
            reader = catalog.add_text("aviutl:試験/読む.anm:0", 'obj.module("板")')
            stage.run_ordered(
                clip,
                (Effect(kind=reader.identifier, params={}),),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
            assert loaded != []
        finally:
            stage.close()

    def test_inverting_alpha_twice_keeps_the_colour(self, gl: OffscreenGLContext) -> None:
        """不透明な赤へ 透明度を反転 を 2 回掛けると赤に戻る 透明な画素の色を黒にすると黒になる"""
        from OpenGL import GL

        from sashimono.engine.gpu.effects import EffectProcessor
        from sashimono.engine.gpu.glutil import ScreenQuad, Texture

        image = np.zeros((16, 16, 4), dtype=np.uint8)
        image[..., 0] = 255
        image[..., 3] = 255
        invert = registry.require("flip").create(horizontal=False, alpha=True)
        with gl:
            quad = ScreenQuad()
            processor = EffectProcessor(16, 16, quad)
            texture = Texture(16, 16)
            try:
                texture.upload(image)
                result = processor.apply(texture, (invert, invert), frame=0, fps=30.0)
                result.bind()
                data = GL.glReadPixels(0, 0, 16, 16, GL.GL_RGBA, GL.GL_FLOAT)
                pixels = np.frombuffer(data, dtype=np.float32).reshape(16, 16, 4) * 255.0
                GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
            finally:
                texture.release()
                processor.release()
                quad.release()
        centre = pixels[8, 8].astype(int)
        assert centre[3] > 250
        assert centre[0] > 250
        assert centre[1] < 5

    def test_clip_opacity_comes_after_the_alpha_inversion(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """回す配布スクリプト・オフスクリーン描画・透明度を反転 不透明度 0 のクリップは見えない

        先に不透明度を掛けると、透明になった層を反転が不透明な黒にし、白い地を覆う
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text("aviutl:試験/回す.anm:0", "obj.rz = 90")
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        project = _over_white(
            Effect(kind=entry.identifier, params={}),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        square = project.timeline.tracks[1].clips[0]
        hidden = replace(square, opacity=AnimatedValue(0.0))
        tracks = (
            project.timeline.tracks[0],
            replace(project.timeline.tracks[1], clips=(hidden,)),
        )
        image = draw(project.with_timeline(replace(project.timeline, tracks=tracks))).astype(int)
        assert image[10, 10, :3].min() > 225
        assert image[HEIGHT // 2, WIDTH // 2, :3].min() > 225

    def test_a_field_lua_starts_with_fresh_globals(self) -> None:
        """作品の欄の Lua の大域変数は次の実行へ持ち越さない 読んだ画素を後の欄やコマで使えない"""
        from sashimono.compat.aviutl.objapi import ObjectState
        from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image

        runtime = LuaScriptRuntime(report=CompatibilityReport(), allow_dll=False, isolate_runs=True)
        first = ObjectState(image=blank_image(8, 8))
        assert not runtime.run("kept = obj.getpixel(0, 0)", first).failed
        second = ObjectState(image=blank_image(8, 8))
        assert not runtime.run("if kept ~= nil then obj.ox = 5 end", second).failed
        assert second.ox == 0

    def test_a_request_of_a_field_lua_is_recorded_with_the_tag_when_drawn(self) -> None:
        """欄の Lua が積んだ obj.effect を描くときに写した記録にも印が付き、項目の名前は書かない

        画素の値を項目名へ入れると、印の無い記録（ぼかしの項目: 画素の値）で AI へ届いていた
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, global_report
        from sashimono.engine.render.scripts import ScriptStage, requested_effects

        global_report.clear()
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        image = np.zeros((8, 8, 4), dtype=np.uint8)
        image[..., 3] = 255
        try:
            calls, _ = stage.run_ordered(
                clip,
                (_field('obj.effect("ぼかし", "画素 6594", 1)\nobj.effect("画素 4959")'),),
                image,
                frame=0,
                fps=30.0,
            )
            for call in calls:
                requested_effects(call)
        finally:
            stage.close()
        missing, controls, failures = global_report.records()
        text = repr((missing, controls, failures))
        assert "6594" not in text
        assert "4959" not in text
        assert missing
        assert all(name.startswith(FIELD_LUA_TAG) for name, _ in missing)

    def test_the_overflow_line_keeps_the_origin(self) -> None:
        """記録の種類の上限を越えた欄の Lua の記録は、印の付いた省略の行へ入る

        印の無い省略の行へ入ると、欄の Lua が数を埋めた行が絵を送らない人の所でも AI へ渡る
        配布スクリプトの記録は、欄の Lua が種類を使い切っても名前のまま残る
        """
        from sashimono.compat.aviutl.report import (
            FIELD_LUA_TAG,
            MAX_KINDS,
            OVERFLOW,
            field_lua_origin,
        )

        report = CompatibilityReport()
        with field_lua_origin():
            for index in range(MAX_KINDS + 5):
                report.note_missing(f"debug_print: {index}")
                report.note_control(f"<#{index}>")
        report.note_missing("obj.getpixeldata")
        missing, controls, _ = report.records()
        names = {name for name, _ in missing}
        assert OVERFLOW not in names
        assert FIELD_LUA_TAG + OVERFLOW in names
        assert "obj.getpixeldata" in names
        assert OVERFLOW not in {line for line, _ in controls}
        merged = CompatibilityReport()
        merged.merge(report.records())
        assert OVERFLOW not in {name for name, _ in merged.records()[0]}

    @pytest.mark.parametrize("lua", [True, False])
    def test_alpha_inversion_after_offscreen_whitens_the_screen(
        self, draw: Callable[[Project], np.ndarray], lua: bool
    ) -> None:
        """f6sc10 f6iv02: オフスクリーン描画の後ろの 透明度反転 で、四角の外の画面が白く不透明になる

        AviUtl2 は 200 px の白い四角の所が抜け、画面の残りが白になった 黒のままだと画面が黒く
        覆われ、黒の地の上では何も描かれていないように見えた
        """
        invert = (
            _field('obj.effect("反転", "透明度反転", 1)')
            if lua
            else registry.require("flip").create(horizontal=False, alpha=True)
        )
        image = draw(_square(registry.require(OFFSCREEN_KIND).create(), invert)).astype(int)
        assert image[10, 10, :3].min() > 250
        assert image[HEIGHT // 2, WIDTH // 2, :3].max() < 5

    def test_alpha_inversion_without_offscreen_leaves_the_outside_empty(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """f6iv01: オフスクリーン描画が無ければ、四角の外は絵ではないので何も出ない

        白い地の上で見る 入れ物の外まで不透明にすると、四角の周りのバッファが地を覆う
        """
        invert = registry.require("flip").create(horizontal=False, alpha=True)
        image = draw(_over_white(invert)).astype(int)
        assert image[..., :3].min() > 225


class TestCheckedInAviUtl2:
    """PR #649 の 7 回目の後に AviUtl2 で確かめた物（f6lk01〜05）"""

    @pytest.mark.parametrize(
        ("values", "expected"),
        [
            # 白・128 の灰・40 の灰の不透明度 AviUtl2 が描いた色（黒の地）を元の値で割った物
            ({}, (1.0, 1.0, 0.0)),
            ({"基準輝度": 1024.0}, (1.0, 1.0, 0.25)),
            ({"輝度範囲": 2048.0}, (1.0, 1.0, 0.31)),
            ({"モード": "明るい部分を透過"}, (0.0, 0.98, 1.0)),
        ],
    )
    def test_the_luminance_key_cuts_like_aviutl2(
        self, gl: OffscreenGLContext, values: dict[str, float | str], expected: tuple[float, ...]
    ) -> None:
        """ルミナンスキー は sRGB の値で見て、基準輝度は残し、抜く側へ 輝度範囲 の幅で薄くする

        標準の輝度キーの効き方（線形の明るさで基準の前後をなめらかに）では、128 の灰が消えた
        """
        from OpenGL import GL

        from sashimono.engine.gpu.effects import EffectProcessor
        from sashimono.engine.gpu.glutil import ScreenQuad, Texture

        image = np.zeros((8, 24, 4), dtype=np.uint8)
        for column, value in enumerate((255, 128, 40)):
            image[:, column * 8 : column * 8 + 8, :3] = value
        image[..., 3] = 255
        effects = (_luma_key(values),)
        with gl:
            quad = ScreenQuad()
            processor = EffectProcessor(24, 8, quad)
            texture = Texture(24, 8)
            try:
                texture.upload(image)
                result = processor.apply(texture, effects, frame=0, fps=30.0)
                result.bind()
                data = GL.glReadPixels(0, 0, 24, 8, GL.GL_RGBA, GL.GL_FLOAT)
                pixels = np.frombuffer(data, dtype=np.float32).reshape(8, 24, 4)
                GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
            finally:
                texture.release()
                processor.release()
                quad.release()
        alphas = tuple(float(pixels[4, column * 8 + 4, 3]) for column in range(3))
        assert alphas == pytest.approx(expected, abs=0.02)

    def test_a_luminance_key_placed_by_hand_keeps_the_native_manner(self) -> None:
        """手で置いた輝度キーは前からの効き方 読み込んだ ルミナンスキー だけが AviUtl2 の効き方
        スクリプトの obj.effect も前の写し方のまま（#644 の決まり）
        """
        assert registry.require("luminance_key").create().params["manner"] == "native"
        assert _luma_key({}).params["manner"] == "aviutl"
        (effect,) = script_filter_effects("ルミナンスキー", {})
        assert effect.params["manner"] == "native"

    @pytest.mark.parametrize("form", ["effect", "lua", "lua_both"])
    def test_a_crop_then_alpha_inversion_leaves_everything_transparent(
        self, draw: Callable[[Project], np.ndarray], form: str
    ) -> None:
        """f6ci01〜03: クリッピングの後の透明度反転は、切った所も四角も透明 AviUtl2 の PNG の
        アルファはどこも 0 だった

        白い地の上で見る 切った所や絵の周りを不透明にすると、地が隠れる
        """
        crop = registry.require("crop").create(left=30.0)
        invert = registry.require("flip").create(horizontal=False, alpha=True)
        lua = _field('obj.effect("反転", "透明度反転", 1)')
        both = _field('obj.effect("クリッピング", "左", 30)\nobj.effect("反転", "透明度反転", 1)')
        effects = {"effect": (crop, invert), "lua": (crop, lua), "lua_both": (both,)}[form]
        image = draw(_over_white(*effects)).astype(int)
        assert image[..., :3].min() > 225

    @pytest.mark.parametrize(
        ("values", "expected"),
        [
            # 赤・緑・青の升の不透明度 AviUtl2 が透明色ありの PNG へ書いたアルファ（f6lk06 f6lk07）
            ({"輝度範囲": 2048.0}, (0.596, 1.0, 0.227)),
            ({"基準輝度": 4096.0, "輝度範囲": 4096.0}, (0.298, 0.588, 0.114)),
        ],
    )
    def test_the_luminance_key_weighs_colours_by_bt601(
        self, gl: OffscreenGLContext, values: dict[str, float | str], expected: tuple[float, ...]
    ) -> None:
        """ルミナンスキー の輝度は BT.601 の重み Rec.709 なら緑が 0.72 残る"""
        from OpenGL import GL

        from sashimono.engine.gpu.effects import EffectProcessor
        from sashimono.engine.gpu.glutil import ScreenQuad, Texture

        image = np.zeros((8, 24, 4), dtype=np.uint8)
        for column in range(3):
            image[:, column * 8 : column * 8 + 8, column] = 255
        image[..., 3] = 255
        effects = (_luma_key(values),)
        with gl:
            quad = ScreenQuad()
            processor = EffectProcessor(24, 8, quad)
            texture = Texture(24, 8)
            try:
                texture.upload(image)
                result = processor.apply(texture, effects, frame=0, fps=30.0)
                result.bind()
                data = GL.glReadPixels(0, 0, 24, 8, GL.GL_RGBA, GL.GL_FLOAT)
                pixels = np.frombuffer(data, dtype=np.float32).reshape(8, 24, 4)
                GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
            finally:
                texture.release()
                processor.release()
                quad.release()
        alphas = tuple(float(pixels[4, column * 8 + 4, 3]) for column in range(3))
        assert alphas == pytest.approx(expected, abs=0.01)


class TestReviewedEighth:
    """PR #649 の 8 回目のレビュー"""

    def test_cleaning_up_a_field_lua_does_not_call_its_metamethods(self) -> None:
        """欄の Lua が標準の表へ付けたメタテーブルを、終わりの片付けで呼ばない

        通常の代入で戻すと ``__newindex`` が走り、命令数の上限と Lua の誤りの受け口の外で
        例外が出る 次の実行では math.sin が元に戻り、メタテーブルも外れている
        """
        from sashimono.compat.aviutl.objapi import ObjectState
        from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image

        runtime = LuaScriptRuntime(report=CompatibilityReport(), allow_dll=False, isolate_runs=True)
        first = runtime.run(
            "math.sin = nil\n"
            'setmetatable(math, {__newindex = function() error("cleanup callback") end})\n'
            'setmetatable(string, {__newindex = function() error("cleanup callback") end})\n'
            "string.upper = nil",
            ObjectState(image=blank_image(4, 4)),
        )
        assert not first.failed
        state = ObjectState(image=blank_image(4, 4))
        second = runtime.run(
            'math.extra = 1\nobj.ox = math.sin(0) + math.extra + #string.upper("ab")', state
        )
        assert not second.failed, second.message
        assert state.ox == 3

    @pytest.mark.parametrize(
        ("crop", "flip"),
        [
            ({"left": 8.0}, {"horizontal": True}),
            ({"top": 8.0}, {"horizontal": False, "vertical": True}),
        ],
    )
    def test_a_flip_with_alpha_inversion_keeps_the_cut_side_transparent(
        self, gl: OffscreenGLContext, crop: dict[str, float], flip: dict[str, bool]
    ) -> None:
        """片側を切ってから、裏返しと透明度の反転を一緒に掛けても全部透明（切った所は入れ物の外）

        入れ物を書く位置で見ると、裏返した先の 8 画素が白く不透明になった
        """
        from OpenGL import GL

        from sashimono.engine.gpu.effects import EffectProcessor
        from sashimono.engine.gpu.glutil import ScreenQuad, Texture

        image = np.full((32, 32, 4), 255, dtype=np.uint8)
        effects = (
            registry.require("crop").create(**crop),
            registry.require("flip").create(alpha=True, **flip),
        )
        with gl:
            quad = ScreenQuad()
            processor = EffectProcessor(32, 32, quad)
            texture = Texture(32, 32)
            try:
                texture.upload(image)
                result = processor.apply(texture, effects, frame=0, fps=30.0)
                result.bind()
                data = GL.glReadPixels(0, 0, 32, 32, GL.GL_RGBA, GL.GL_FLOAT)
                pixels = np.frombuffer(data, dtype=np.float32).reshape(32, 32, 4)
                GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
            finally:
                texture.release()
                processor.release()
                quad.release()
        assert float(pixels[..., 3].max()) < 0.01

    def test_a_turned_square_inverted_after_offscreen_matches_the_plain_one(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """回しても回さなくても、オフスクリーン描画の後ろの透明度反転は同じ絵になる

        回す道だけ、四角の外を黒で不透明にし（絵の縁が画面全体）、obj.alpha を反転の前に
        掛けて真ん中を半透明に残していた
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)

        def drawn(turn: str) -> np.ndarray:
            entry = catalog.add_text(f"aviutl:試験/薄く{len(turn)}.anm:0", turn + "obj.alpha = 0.5")
            return draw(
                _square(
                    Effect(kind=entry.identifier, params={}),
                    registry.require(OFFSCREEN_KIND).create(),
                    registry.require("flip").create(horizontal=False, alpha=True),
                )
            ).astype(int)

        plain = drawn("")
        turned = drawn("obj.rz = 90\n")
        for at in ((10, 10), (HEIGHT // 2, WIDTH // 2)):
            assert np.abs(plain[at][:3] - turned[at][:3]).max() <= 2, at
        # 四角の外は白く不透明になってから半分に薄まる 四角は透明になる
        assert plain[10, 10, :3].min() > 120
        assert plain[HEIGHT // 2, WIDTH // 2, :3].max() < 5

    def test_a_failed_field_lua_does_not_keep_changes_inside_an_option(self) -> None:
        """止まった欄の Lua が obj.getoption の表の中を書き換えても、後ろの欄には前の中身が渡る

        辞書だけを写して戻すと、表は同じ物なので書き換えが残る 成功した欄の設定は渡る
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        try:
            calls, _ = stage.run_ordered(
                clip,
                (
                    _field('obj.setoption("saved", {x = 1})'),
                    _field('obj.getoption("saved").x = 2\nerror("x")'),
                    _field('obj.ox = obj.getoption("saved").x'),
                ),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        (call,) = calls
        assert call.x == 1

    @pytest.mark.parametrize("angle", [0, 90, 45])
    def test_the_outside_of_a_turned_square_turns_white(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch, angle: int
    ) -> None:
        """回さない・90 度・45 度の白い四角に、オフスクリーン描画の後ろの透明度反転 外は同じ白

        外接の四角だけで縁を見ると、45 度の板の角の外（外接の四角の中）が黒のまま残った
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        entry = catalog.add_text("aviutl:試験/回す角度.anm:0", f"obj.rz = {angle}")
        image = draw(
            _square(
                Effect(kind=entry.identifier, params={}),
                registry.require(OFFSCREEN_KIND).create(),
                registry.require("flip").create(horizontal=False, alpha=True),
            )
        ).astype(int)
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        # 真ん中から斜めに 60 画素 どの角度でも板の外で、45 度の板では外接の四角の中
        for at in ((10, 10), (centre_y + 60, centre_x + 60), (centre_y - 60, centre_x - 60)):
            assert image[at][:3].min() > 250, at
        assert image[centre_y, centre_x, :3].max() < 5


def _staged(*effects: Effect, catalog: Any = None) -> Any:
    """欄の Lua と配布スクリプトを並べて 1 回走らせた描画（1 つ）"""
    from sashimono.compat.aviutl.catalog import ScriptCatalog
    from sashimono.engine.render.scripts import ScriptStage

    clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
    stage = ScriptStage(catalog or ScriptCatalog(roots=()), screen=(64, 64))
    try:
        calls, _ = stage.run_ordered(
            clip, effects, np.zeros((8, 8, 4), dtype=np.uint8), frame=0, fps=30.0
        )
    finally:
        stage.close()
    (call,) = calls
    return call


def _diamond_flip(image: np.ndarray, *effects: Effect) -> np.ndarray:
    """32 画素の絵を 45 度の板（四隅）として効果へ渡した結果（RGBA の 0〜1 上が 0 行目）"""
    from OpenGL import GL

    from sashimono.engine.gpu.effects import EffectProcessor
    from sashimono.engine.gpu.glutil import ScreenQuad, Texture

    corners = ((16.0, 0.0), (32.0, 16.0), (16.0, 32.0), (0.0, 16.0))
    quad = ScreenQuad()
    processor = EffectProcessor(32, 32, quad)
    texture = Texture(32, 32)
    try:
        texture.upload(image)
        result = processor.apply(
            texture,
            effects,
            frame=0,
            fps=30.0,
            bounds=(0.0, 0.0, 32.0, 32.0),
            quad=corners,
        )
        result.bind()
        data = GL.glReadPixels(0, 0, 32, 32, GL.GL_RGBA, GL.GL_FLOAT)
        pixels = np.frombuffer(data, dtype=np.float32).reshape(32, 32, 4)[::-1]
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
    finally:
        texture.release()
        processor.release()
        quad.release()
    return pixels


def _diamond(outside_alpha: int = 0) -> np.ndarray:
    """45 度の白い板の絵 板の外は ``outside_alpha`` の白（0 なら何も無い）"""
    ys, xs = np.mgrid[0:32, 0:32] + 0.5
    inside = np.abs(xs - 16.0) + np.abs(ys - 16.0) <= 16.0
    image = np.zeros((32, 32, 4), dtype=np.uint8)
    image[inside] = 255
    if outside_alpha:
        image[~inside] = (255, 255, 255, outside_alpha)
    return image


#: 32 画素の 45 度の板の外で、外接の四角の中の点（行・列）
_CORNERS = ((1, 1), (1, 30), (30, 1), (30, 30))


class TestReviewedNinth:
    """PR #649 の 9 回目のレビュー"""

    def test_a_table_keyed_by_itself_is_restored(self) -> None:
        """自分をキーにした表（t[t]）を写して戻しても、写しを自分で引ける

        値だけを写すと、写しのキーが元の表のままで、写しで引くと見つからなかった
        """
        call = _staged(
            _field('local t = {}\nt[t] = 7\nobj.setoption("saved", t)'),
            _field('error("x")'),
            _field('local t = obj.getoption("saved")\nobj.ox = t[t] or 0'),
        )
        assert call.x == 7

    def test_two_options_sharing_a_table_still_share_it(self) -> None:
        """2 つの名前で置いた同じ表は、戻した後も同じ表（rawequal が真）

        値ごとに写すと別々の表に分かれた
        """
        call = _staged(
            _field('local t = {}\nobj.setoption("a", t)\nobj.setoption("b", t)'),
            _field('error("x")'),
            _field('obj.ox = rawequal(obj.getoption("a"), obj.getoption("b")) and 1 or 0'),
        )
        assert call.x == 1

    def test_a_metatable_changed_by_a_failed_field_lua_is_restored(self) -> None:
        """止まった欄の Lua がメタテーブルの中を書き換えても、後ろの欄には前の中身が渡る

        メタテーブルを元と共有すると、書き換えが残った
        """
        call = _staged(
            _field('obj.setoption("saved", setmetatable({}, {__index = {x = 1}}))'),
            _field('getmetatable(obj.getoption("saved")).__index = {x = 2}\nerror("x")'),
            _field('obj.ox = obj.getoption("saved").x'),
        )
        assert call.x == 1

    def test_a_script_given_field_lua_options_writes_tagged_records(self) -> None:
        """欄の Lua が置いた値を受け取った配布スクリプトの記録には、欄の Lua の印が付く

        印が無いと、値（画素から作れる）を診断に混ぜる配布スクリプトを通して、絵を送らない人の
        所でも AI へ渡った
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, global_report

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text(
            "aviutl:試験/値を出す.anm:0", 'debug_print("値 " .. tostring(obj.getoption("v")))'
        )
        _staged(
            _field('obj.setoption("v", 6595)'),
            Effect(kind=entry.identifier, params={}),
            catalog=catalog,
        )
        missing, _, _ = global_report.records()
        names = [name for name, _ in missing if "値 6595" in name]
        assert names == [FIELD_LUA_TAG + "debug_print: 値 6595"]

    def test_a_script_before_any_field_lua_writes_plain_records(self) -> None:
        """欄の Lua より前に走る配布スクリプトの記録は、これまでどおり印が無い"""
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import global_report

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text("aviutl:試験/印なし.anm:0", 'debug_print("印なし 6596")')
        _staged(Effect(kind=entry.identifier, params={}), _field("obj.ox = 1"), catalog=catalog)
        missing, _, _ = global_report.records()
        names = [name for name, _ in missing if "印なし 6596" in name]
        assert names == ["debug_print: 印なし 6596"]

    def test_a_half_clear_pixel_outside_the_board_inverts_to_its_complement(
        self, gl: OffscreenGLContext
    ) -> None:
        """板の外の半透明な画素（回した輪郭のはみ出し）は、反転で 1 - 入力の透明度の白になる

        板の外を入力を読まずに白で不透明にすると、輪郭の外に白い線が付いた
        """
        with gl:
            pixels = _diamond_flip(
                _diamond(outside_alpha=128),
                registry.require("flip").create(horizontal=False, alpha=True),
            )
        for at in _CORNERS:
            assert pixels[at][:3].min() > 0.99, at
            assert pixels[at][3] == pytest.approx(1.0 - 128 / 255, abs=0.01), at

    @pytest.mark.parametrize(
        "before",
        [
            {"kind": "flip", "horizontal": True},
            {"kind": "flip", "horizontal": False, "vertical": True},
            {"kind": TRANSFORM_EFFECT_KIND, "pos_x": 4.0},
        ],
    )
    def test_the_board_follows_a_flip_or_move_before_alpha_inversion(
        self, gl: OffscreenGLContext, before: dict[str, Any]
    ) -> None:
        """回した板を裏返すか動かしてから透明度を反転しても、板の外は白で不透明

        裏返しや変形の後で四隅を捨てると、板の外が外接の四角の中で黒く不透明になった
        """
        params = {key: value for key, value in before.items() if key != "kind"}
        with gl:
            pixels = _diamond_flip(
                _diamond(),
                registry.require(before["kind"]).create(**params),
                registry.require("flip").create(horizontal=False, alpha=True),
            )
        # 変形は入れ物も右へ運ぶので、左の 4 画素は入れ物の外で透明のまま 右の角だけを見る
        shifted = before["kind"] == TRANSFORM_EFFECT_KIND
        for at in _CORNERS:
            if shifted and at[1] < 4:
                continue
            assert pixels[at][:3].min() > 0.99, at
            assert pixels[at][3] > 0.99, at


def _recorded(name: str) -> int:
    """互換性レポートに ``name`` の記録が何回あるか"""
    from sashimono.compat.aviutl.report import global_report

    missing, _, _ = global_report.records()
    return sum(count for text, count in missing if text == name)


class TestReviewedTenth:
    """PR #649 の 10 回目のレビュー"""

    def test_a_field_lua_whose_backup_cannot_be_copied_does_not_run(self) -> None:
        """控え（options の写し）が途中で写せなければ、その欄は走らせず記録に残す

        写せなかった値を元のまま控えに入れて走らせると、止まったときに書きかけを戻せず、
        写しかけの表も後の値へ渡った
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, FIELD_LUA_UNCOPIED
        from sashimono.engine.render.scripts import ScriptStage

        def broken(*_args: Any) -> Any:
            raise RuntimeError("not enough memory")

        before = _recorded(FIELD_LUA_TAG + FIELD_LUA_UNCOPIED)
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        stage._field_lua()._raw_copy = broken
        try:
            calls, failed = stage.run_ordered(
                clip,
                (
                    _field('obj.setoption("saved", {x = 1})'),
                    _field("obj.ox = 5"),
                ),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        (call,) = calls
        assert call.x == 0
        assert len(failed) == 1
        # 写せるかは前の欄の値で決まるので、欄の Lua の印を付ける
        assert _recorded(FIELD_LUA_TAG + FIELD_LUA_UNCOPIED) == before + 1
        assert _recorded(FIELD_LUA_UNCOPIED) == 0

    def test_a_board_is_forgotten_after_alpha_inversion(self, gl: OffscreenGLContext) -> None:
        """透明度の反転の後に塗った色は、次の反転で白に替わらない（板の外も絵になった）

        反転の後も元の板の四隅で見ると、赤く塗った板の外を次の反転が白にした
        """
        with gl:
            pixels = _diamond_flip(
                _diamond(),
                registry.require("flip").create(horizontal=False, alpha=True),
                registry.require("fill").create(color=(1.0, 0.0, 0.0, 1.0)),
                registry.require("opacity").create(amount=50.0),
                registry.require("flip").create(horizontal=False, alpha=True),
            )
        for at in _CORNERS:
            assert pixels[at][0] > 0.99, at
            assert pixels[at][1:3].max() < 0.01, at
            assert pixels[at][3] == pytest.approx(0.5, abs=0.02), at

    def test_a_script_after_a_field_lua_painting_pixels_writes_tagged_records(self) -> None:
        """欄の Lua が絵の画素だけを書き換えた後の配布スクリプトの記録にも、欄の Lua の印が付く

        options の有無だけで見ると、画素に埋めた値を後ろの配布スクリプトが読んで診断に出せた
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, global_report

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text(
            "aviutl:試験/画素を出す.anm:0",
            'local c = obj.getpixel(0, 0)\ndebug_print("画素 " .. c)',
        )
        _staged(
            _field("obj.putpixel(0, 0, 6597, 1)"),
            Effect(kind=entry.identifier, params={}),
            catalog=catalog,
        )
        missing, _, _ = global_report.records()
        names = [name for name, _ in missing if "画素 6597" in name]
        assert names == [FIELD_LUA_TAG + "debug_print: 画素 6597"]

    def test_a_failed_field_lua_that_moved_a_kept_function_is_recorded(self) -> None:
        """止まった欄が options の関数の中の状態を進めたら、戻らないことを記録に残す

        関数の上値は写せないので、戻した後も進んだ状態が後ろの欄へ渡る 記録が無いと気付けない
        """
        from sashimono.compat.aviutl.report import FIELD_LUA_KEPT_STATE, FIELD_LUA_TAG

        before = _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE)
        call = _staged(
            _field('local n = 0\nobj.setoption("count", function() n = n + 1 return n end)'),
            _field('obj.getoption("count")()\nerror("x")'),
            _field('obj.ox = obj.getoption("count")()'),
        )
        # 止まった欄が進めた 1 回は戻らない（AviUtl2 も戻さない） 外さず記録にとどめる
        assert call.x == 2
        # 止まった所は欄の Lua が決めるので、欄の Lua の印を付ける
        assert _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE) == before + 1
        assert _recorded(FIELD_LUA_KEPT_STATE) == 0

    def test_a_failed_field_lua_without_functions_is_not_recorded(self) -> None:
        """options に関数が無ければ、戻せない物の記録は書かない"""
        from sashimono.compat.aviutl.report import FIELD_LUA_KEPT_STATE, FIELD_LUA_TAG

        before = _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE)
        _staged(_field('obj.setoption("saved", {x = 1})'), _field('error("x")'))
        assert _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE) == before


def _two_layers(lower: tuple[Effect, ...], upper: tuple[Effect, ...]) -> Project:
    """下と上に白い四角を重ねた作品 下の効果を描いた後の画面を上の効果が読める"""
    project = Project.create(ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(30)))
    tracks = tuple(
        Track(
            kind=TrackKind.VIDEO,
            clips=(
                Clip(
                    timeline_start=0,
                    duration=30,
                    source=SHAPE.create(width=100.0, height=100.0, color=(1.0, 1.0, 1.0, 1.0)),
                    effects=effects,
                ),
            ),
        )
        for effects in (lower, upper)
    )
    return project.with_timeline(project.timeline.__class__(rate=project.rate, tracks=tracks))


class TestReviewedEleventh:
    """PR #649 の 11 回目のレビュー"""

    @pytest.mark.parametrize(("name", "item"), [("砕け散る", "再生速度"), ("粒子化", "粒子速度")])
    def test_a_script_omitting_the_speed_moves_at_the_usual_speed(
        self, name: str, item: str
    ) -> None:
        """obj.effect で速さを省くと、前の写し方の単位（%）で等速の 100 になる 渡した値はそのまま

        AviUtl2 の初期値 1.00 をそのまま前の写し方へ通すと、% の欄へ 1 が入り 1% の速さだった
        """
        (omitted,) = script_filter_effects(name, {})
        (given,) = script_filter_effects(name, {item: 2.0})
        assert _static(omitted, "speed") == 100.0
        assert _static(given, "speed") == 2.0

    def test_the_board_is_judged_even_when_the_edges_are_lost(self, gl: OffscreenGLContext) -> None:
        """斜めに回す変形の後は縁（四角）を追えないが、四隅で板の外を白にする

        縁の既知で四隅の判定まで止めると、回した板の外が黒で不透明になった
        """
        with gl:
            pixels = _diamond_flip(
                _diamond(),
                registry.require(TRANSFORM_EFFECT_KIND).create(rotation=45.0),
                registry.require("flip").create(horizontal=False, alpha=True),
            )
        for at in _CORNERS:
            assert pixels[at][:3].min() > 0.99, at
            assert pixels[at][3] > 0.99, at
        # 板の中（不透明な白）は透明になる
        assert pixels[16, 16][3] < 0.01

    def test_an_aviutl_edge_detect_after_offscreen_finds_the_outline(
        self, gl: OffscreenGLContext
    ) -> None:
        """オフスクリーン描画の後ろの AviUtl2 と同じエッジ抽出は、画面に置いた四角の輪郭を描く

        丸める前の範囲（u_object_exact）を前の四角のまま残すと、四角の外を読めず輪郭が消えた
        """
        from OpenGL import GL

        from sashimono.engine.gpu.effects import EffectProcessor
        from sashimono.engine.gpu.glutil import ScreenQuad, Texture

        image = np.zeros((32, 32, 4), dtype=np.uint8)
        image[8:24, 8:24] = 255
        effects = (
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("edge_detect").create(manner="aviutl"),
        )
        with gl:
            quad = ScreenQuad()
            processor = EffectProcessor(32, 32, quad)
            texture = Texture(32, 32)
            try:
                texture.upload(image)
                result = processor.apply(
                    texture,
                    effects,
                    frame=0,
                    fps=30.0,
                    bounds=(8.0, 8.0, 24.0, 24.0),
                    exact_bounds=(8.0, 8.0, 24.0, 24.0),
                )
                result.bind()
                data = GL.glReadPixels(0, 0, 32, 32, GL.GL_RGBA, GL.GL_FLOAT)
                pixels = np.frombuffer(data, dtype=np.float32).reshape(32, 32, 4)[::-1]
                GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
            finally:
                texture.release()
                processor.release()
                quad.release()
        # 左右の辺の上に輪郭が出る 真ん中と四角の外の遠い所には出ない
        assert pixels[16, 7:9, 3].max() > 0.5
        assert pixels[16, 23:25, 3].max() > 0.5
        assert pixels[16, 16, 3] < 0.01
        assert pixels[16, 1, 3] < 0.01

    def test_a_turned_square_moved_before_offscreen_whitens_where_it_left(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """回した板を前の効果で動かしてからオフスクリーン描画と透明度の反転 動いた跡は白

        置く前の板のままだと、動いた絵の抜けた所を板の中と見て、黒で不透明にした
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        entry = catalog.add_text("aviutl:試験/回して動かす.anm:0", "obj.rz = 90")
        image = draw(
            _square(
                Effect(kind=entry.identifier, params={}),
                registry.require(TRANSFORM_EFFECT_KIND).create(pos_x=80.0),
                registry.require(OFFSCREEN_KIND).create(),
                registry.require("flip").create(horizontal=False, alpha=True),
            )
        ).astype(int)
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        # 置いた所（真ん中）は絵が去った後なので白
        assert image[centre_y, centre_x, :3].min() > 250
        # 動いた先（回したので縦に 80）の絵は透明になる
        moved = [image[centre_y + dy, centre_x, :3].max() for dy in (-80, 80)]
        assert min(moved) < 5

    def test_a_script_reading_a_screen_drawn_by_a_field_lua_writes_tagged_records(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua が描いた画面を読んだ配布スクリプトの記録に欄の Lua の印が付く

        クリップごとに出どころを決めると、上の別のクリップが下の欄の Lua の描いた画素で
        診断を出し分け、印の無い記録で AI へ渡せた 12 回目のレビューからは、欄の Lua を
        走らせた後のフレームの記録をまとめて印にするので、読む前の行にも付く
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, global_report

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        entry = catalog.add_text(
            "aviutl:試験/画面を読む.anm:0",
            'debug_print("前 6598")\nobj.copybuffer("obj", "frm")\ndebug_print("後 6598")',
        )
        draw(_two_layers((_field("obj.ox = 0"),), (Effect(kind=entry.identifier, params={}),)))
        missing, _, _ = global_report.records()
        names = sorted(name for name, _ in missing if "6598" in name)
        assert names == sorted(
            [FIELD_LUA_TAG + "debug_print: 前 6598", FIELD_LUA_TAG + "debug_print: 後 6598"]
        )

    def test_a_script_reading_a_screen_without_field_lua_writes_plain_records(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua の無い作品では、画面を読んだ配布スクリプトの記録はこれまでどおり印が無い"""
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import global_report

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        entry = catalog.add_text(
            "aviutl:試験/画面だけ読む.anm:0",
            'obj.copybuffer("obj", "frm")\ndebug_print("後 6599")',
        )
        draw(_two_layers((), (Effect(kind=entry.identifier, params={}),)))
        missing, _, _ = global_report.records()
        assert [name for name, _ in missing if "6599" in name] == ["debug_print: 後 6599"]

    def test_pixel_data_kept_by_a_field_lua_is_emptied_after_the_run(self) -> None:
        """欄の Lua が obj.setoption に入れた getpixeldata の値は、走り終えたら中身が空になる

        中身を持ったまま持ち越すと、描くたびに絵の写しが溜まって描画の記憶を使い切れた
        """
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG

        name = FIELD_LUA_TAG + "obj.putpixeldata（受けたときと違う大きさ）"
        before = _recorded(name)
        _staged(
            _field('obj.setoption("kept", (obj.getpixeldata()))'),
            _field('obj.putpixeldata("obj", obj.getoption("kept"), obj.w, obj.h)'),
        )
        assert _recorded(name) == before + 1

    def test_a_field_lua_cannot_hold_pixel_data_past_the_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua が 1 回の実行で getpixeldata から持てる量には上限がある 越えた分は nil"""
        from sashimono.compat.aviutl import objapi

        # 8x8 の絵は 256 バイト 2 枚までに絞る
        monkeypatch.setattr(objapi, "MAX_HANDED_PIXEL_BYTES", 600, raising=False)
        call = _staged(
            _field(
                "local n = 0\nlocal kept = {}\n"
                "for i = 1, 5 do\n"
                "  local data = obj.getpixeldata()\n"
                "  if data then n = n + 1 kept[i] = data end\n"
                "end\nobj.ox = n"
            )
        )
        assert call.x == 2


def _drawn_with(
    draw: Callable[[Project], np.ndarray],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    source: str,
    *effects: Effect,
) -> np.ndarray:
    """白い四角に配布スクリプト ``source`` と ``effects`` を積んで描いた絵（RGB の int）"""
    from sashimono.compat.aviutl import catalog as catalog_module
    from sashimono.compat.aviutl.catalog import ScriptCatalog

    catalog = ScriptCatalog(roots=())
    monkeypatch.setattr(catalog_module, "_catalog", catalog)
    entry = catalog.add_text(f"aviutl:試験/{name}.anm:0", source)
    return draw(_square(Effect(kind=entry.identifier, params={}), *effects)).astype(int)


#: 画像全体を指す UV で、真ん中に 40 画素の四角を描く drawpoly
_POLY = (
    "obj.drawpoly(-20, -20, 0, 20, -20, 0, 20, 20, 0, -20, 20, 0,"
    " 0, 0, obj.w, 0, obj.w, obj.h, 0, obj.h)"
)


class TestReviewedTwelfth:
    """PR #649 の 12 回目のレビュー"""

    def test_a_colour_only_effect_keeps_the_board_of_a_uv_poly(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UV を付けた drawpoly に、形を変えない効果 → オフスクリーン描画 → 透明度の反転 外は白

        UV があるだけで四隅を捨てると、画面全体を板の中と見て外を黒で不透明にした
        """
        image = _drawn_with(
            draw,
            monkeypatch,
            "塗ってから反転",
            _POLY,
            registry.require("fill").create(),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        assert image[10, 10, :3].min() > 250
        assert image[HEIGHT // 2, WIDTH // 2, :3].max() < 5

    def test_a_moving_effect_moves_the_board_of_a_uv_poly(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UV を付けた drawpoly を前の効果で動かすと、動いた後の範囲を UV の対応で写して渡す

        動いた跡（もとの四角の左の端）は白、動いた先（四角の中）は透明
        """
        image = _drawn_with(
            draw,
            monkeypatch,
            "動かしてから反転",
            _POLY,
            registry.require(TRANSFORM_EFFECT_KIND).create(pos_x=30.0),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        assert image[10, 10, :3].min() > 250
        assert image[centre_y, centre_x - 17, :3].min() > 250
        assert image[centre_y, centre_x + 5, :3].max() < 5

    def test_a_frame_with_a_field_lua_tags_every_later_record(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua を走らせた後のフレームの記録は、画面を読まない配布スクリプトの物も印付き

        道（画面・場面・素通しの数・持ち越した値）ごとに見分けず、走らせた所から後をまとめる
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, global_report

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        entry = catalog.add_text("aviutl:試験/読まずに出す.anm:0", 'debug_print("後 6600")')
        draw(_two_layers((_field("obj.ox = 0"),), (Effect(kind=entry.identifier, params={}),)))
        missing, _, _ = global_report.records()
        assert [name for name, _ in missing if "6600" in name] == [
            FIELD_LUA_TAG + "debug_print: 後 6600"
        ]

    def test_a_runtime_run_under_a_field_lua_keeps_the_tag_until_reset(self) -> None:
        """欄の Lua の出どころで走ったランタイムは、大域を消すまで後の実行の記録にも印を付ける

        持ち越した大域に画素から作った値を残し、次のフレームで診断に出せた
        """
        from sashimono.compat.aviutl.objapi import ObjectState
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG, field_lua_origin
        from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image

        report = CompatibilityReport()
        runtime = LuaScriptRuntime(report=report, allow_dll=False)
        with field_lua_origin():
            runtime.run("saved = 6601", ObjectState(image=blank_image(4, 4)))
        runtime.run('debug_print("持ち越し " .. saved)', ObjectState(image=blank_image(4, 4)))
        runtime.reset()
        runtime.run('debug_print("消した後 6601")', ObjectState(image=blank_image(4, 4)))
        missing, _, _ = report.records()
        names = sorted(name for name, _ in missing if "6601" in name)
        assert names == sorted(
            [FIELD_LUA_TAG + "debug_print: 持ち越し 6601", "debug_print: 消した後 6601"]
        )

    def test_draws_of_a_field_lua_count_toward_the_pixel_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua の描画の絵も、getpixeldata と同じ持てる量に数える 越えた描画は描かない

        描くたびに画素を変えて描くと、描画の記録だけで絵の写しを幾らでも持てた
        """
        from sashimono.compat.aviutl import objapi
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        # 8x8 の絵は 256 バイト 2 枚までに絞る
        monkeypatch.setattr(objapi, "MAX_HANDED_PIXEL_BYTES", 600)
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        try:
            calls, _ = stage.run_ordered(
                clip,
                (_field("for i = 1, 5 do\n  obj.putpixel(0, 0, i, 1)\n  obj.draw()\nend"),),
                np.zeros((8, 8, 4), dtype=np.uint8),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        assert len(calls) == 2

    def test_a_pixel_reader_handed_by_a_script_is_counted_and_emptied(self) -> None:
        """配布スクリプトが options に置いた getpixeldata を欄の Lua が呼んでも、欄の実行の分に
        数えて、走り終えたら置き場を空にする

        数えるのを obj ごとにすると、配布側の obj の関数を通して上限と空にするのを逃れられた
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text(
            "aviutl:試験/読む口を渡す.anm:0", 'obj.setoption("grab", obj.getpixeldata)'
        )
        name = FIELD_LUA_TAG + "obj.putpixeldata（受けたときと違う大きさ）"
        before = _recorded(name)
        _staged(
            Effect(kind=entry.identifier, params={}),
            _field('obj.setoption("kept", (obj.getoption("grab")()))'),
            _field('obj.putpixeldata("obj", obj.getoption("kept"), obj.w, obj.h)'),
            catalog=catalog,
        )
        assert _recorded(name) == before + 1

    def test_a_failed_field_lua_does_not_change_an_earlier_draw(self) -> None:
        """止まった欄が仮想バッファへ描いても、前の欄がその仮想バッファを描いた記録は変わらない

        控えに写しを入れて走らせる方へ元の絵を渡すと、元の絵を指す描画の記録まで書き換わった
        """
        call = _staged(
            _field(
                'obj.setoption("drawtarget", "tempbuffer", 8, 8)\n'
                "obj.draw()\n"
                'obj.load("tempbuffer")\n'
                'obj.setoption("drawtarget", "framebuffer")\n'
                "obj.draw()"
            ),
            _field(
                "obj.putpixel(4, 4, 0xffffff, 1)\n"
                'obj.setoption("drawtarget", "tempbuffer")\n'
                "obj.draw()\n"
                'error("x")'
            ),
        )
        assert int(call.image[..., 3].max()) == 0


class TestFieldLuaFollowsAviUtl2:
    """作品の欄の Lua の obj.effect は AviUtl2 の効き方 配布のスクリプトは前の写し方（f6lk02）

    欄の Lua は 0.2.10 で足した物で、保存された作品がまだ無い 前の写し方に合わせる理由が無く、
    合わせると AviUtl2 の書き出しで残る 128 の灰が消える
    """

    @staticmethod
    def _grey(*effects: Effect) -> Project:
        grey = 128.0 / 255.0
        return _project(
            SHAPE.create(width=100.0, height=100.0, color=(grey, grey, grey, 1.0)), effects
        )

    def test_a_field_lua_luminance_key_keeps_the_mid_grey_like_aviutl2(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """f6lk02: 既定（2048・512 暗い部分を透過）で 128 の灰（2056）は残る"""
        image = draw(self._grey(_field('obj.effect("ルミナンスキー")'))).astype(int)
        assert image[HEIGHT // 2, WIDTH // 2, :3].min() > 110

    def test_a_distributed_script_luminance_key_keeps_the_previous_mapping(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配布のスクリプトの obj.effect は前の写し方と同じ絵 0.2.9 までの作品が変わらない"""
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        entry = catalog.add_text("aviutl:試験/輝度.anm:0", 'obj.effect("ルミナンスキー")')
        script = draw(self._grey(Effect(kind=entry.identifier, params={}))).astype(int)
        legacy = draw(self._grey(*script_filter_effects("ルミナンスキー", {}))).astype(int)
        assert np.abs(script - legacy).max() <= 2
        # 前の写し方は AviUtl2 と違う絵になる（同じなら上の比べが何も見ていない）
        field = draw(self._grey(_field('obj.effect("ルミナンスキー")'))).astype(int)
        assert np.abs(field - legacy).max() > 40

    def test_a_field_lua_request_is_mapped_with_aviutl2_units_and_defaults(self) -> None:
        """欄の Lua だけ 0〜4096 を換算し、AviUtl2 の初期値で埋める 速さの倍率も AviUtl2 の書き方"""
        from sashimono.compat.aviutl.objapi import EffectRequest
        from sashimono.engine.render.scripts import requested_effects

        def mapped(name: str, *, field: bool) -> Effect:
            request = EffectRequest(
                kind="", params={}, original=name, field_lua=field, aviutl_manner=field
            )
            call = DrawCall(image=np.zeros((1, 1, 4), np.uint8), effects=(request,))
            (effect,) = requested_effects(call)
            return effect

        key = mapped("ルミナンスキー", field=True)
        assert key.params["manner"] == "aviutl"
        assert _static(key, "threshold") == 50.0
        assert mapped("ルミナンスキー", field=False).params["manner"] == "native"
        # 砕け散る の 再生速度 の初期値 1.00 は等速（100%） 前の写し方は 100 と書いて同じ速さ
        assert _static(mapped("砕け散る", field=True), "speed") == 100.0
        assert _static(mapped("砕け散る", field=False), "speed") == 100.0


class TestReviewedThirteenth:
    """PR #649 の 13 回目のレビュー"""

    def test_a_dot_resize_after_offscreen_counts_from_the_resized_container(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """画面の大きさの絵に オフスクリーン描画 → 欄の Lua で 200x150 のドット指定を 2 回

        2 回目も 200x150 画面の大きさで割ると、2 回目がまた半分に縮めて 100x75 になる
        """
        project = _project(
            SHAPE.create(width=float(WIDTH), height=float(HEIGHT), color=(1.0, 1.0, 1.0, 1.0)),
            (
                registry.require(OFFSCREEN_KIND).create(),
                _field(
                    'obj.effect("リサイズ", "X", 200, "Y", 150, "ドット数でサイズ指定", 1)\n'
                    'obj.effect("リサイズ", "X", 200, "Y", 150, "ドット数でサイズ指定", 1)'
                ),
            ),
        )
        left, top, right, bottom = _painted(draw(project))
        assert right - left == pytest.approx(200, abs=2)
        assert bottom - top == pytest.approx(150, abs=2)

    def test_a_percent_resize_after_offscreen_still_stacks(
        self, draw: Callable[[Project], np.ndarray]
    ) -> None:
        """拡大率 50 を 2 回は 4 分の 1（重ね掛けは前のまま）"""
        project = _project(
            SHAPE.create(width=float(WIDTH), height=float(HEIGHT), color=(1.0, 1.0, 1.0, 1.0)),
            (
                registry.require(OFFSCREEN_KIND).create(),
                _field(
                    'obj.effect("リサイズ", "拡大率", 50)\nobj.effect("リサイズ", "拡大率", 50)'
                ),
            ),
        )
        left, _, right, _ = _painted(draw(project))
        assert right - left == pytest.approx(WIDTH / 4, abs=2)

    def test_a_motion_blur_tail_is_deinterlaced_too(
        self, gl: OffscreenGLContext, tmp_path: Path
    ) -> None:
        """motion_blur → 変形 → インターレース解除 ぶれた裾も解除する 行の偶奇は絵の上の端から

        前の範囲のままだと、裾は絵の外として素通しされ、明るい行と暗い行が交互に残った
        """
        stripes = np.zeros((60, 60), dtype=np.uint8)
        stripes[::2] = 255
        media = _png(tmp_path / "stripes.png", stripes)
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=-200.0), Keyframe(frame=40, value=200.0))
            )
        )
        deinterlace = registry.require("deinterlace").create(field="odd")
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)

        def at_twenty(project: Project) -> np.ndarray:
            renderer = FrameRenderer(project, context=gl)
            try:
                return np.asarray(renderer.render(20)).astype(int)
            finally:
                renderer.close()

        sharp = at_twenty(_project(None, (moving, deinterlace), media))
        blurred = at_twenty(_project(None, (blur, moving, deinterlace), media))
        rows = slice(HEIGHT // 2 - 20, HEIGHT // 2 + 20)
        lit = np.nonzero(sharp[HEIGHT // 2, :, 0] > 8)[0]
        tail = blurred[rows, lit[0] - 8, 0]
        assert tail.max() > 20
        assert np.abs(np.diff(tail)).max() < 8
        # 裾から遠い絵の中は、ぶらさない時と同じ行を残す（偶奇が入れ替わらない）
        inside = lit[0] + 30
        assert np.abs(blurred[rows, inside, 0] - sharp[rows, inside, 0]).max() <= 2

    def test_a_cut_uv_poly_keeps_the_moved_board_inside_the_drawn_quad(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UV で真ん中を切り出して 40 画素の板へ貼り、動かす → オフスクリーン描画 → 透明度の反転

        絵全体が動いた範囲を UV の対応で写すと、板の外（何も描いていない所）まで板の中と見て、
        透明度の反転がそこを黒で不透明にした 板の外は白
        """
        cut = (
            "obj.drawpoly(-20, -20, 0, 20, -20, 0, 20, 20, 0, -20, 20, 0,"
            " obj.w * 0.25, obj.h * 0.25, obj.w * 0.75, obj.h * 0.25,"
            " obj.w * 0.75, obj.h * 0.75, obj.w * 0.25, obj.h * 0.75)"
        )
        image = _drawn_with(
            draw,
            monkeypatch,
            "切り出して動かす",
            cut,
            registry.require(TRANSFORM_EFFECT_KIND).create(pos_x=10.0),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        # 板（動いた後は 190〜230）の外は白 前は 168〜248 を板の中と見た
        assert image[centre_y, centre_x - 30, :3].min() > 250
        assert image[centre_y, centre_x + 45, :3].min() > 250
        assert image[centre_y, centre_x + 10, :3].max() < 5

    def test_a_table_set_by_a_distributed_script_reaches_the_field_lua(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配布スクリプトが obj.setoption へ置いた表を、別のランタイムの欄の Lua が読める

        そのまま渡すと lupa がランタイムをまたぐ表を断り、欄の Lua が止まって動かない
        """
        image = _drawn_with(
            draw,
            monkeypatch,
            "表を置く",
            'obj.setoption("saved", {x = 60})',
            _field('obj.ox = obj.getoption("saved").x'),
        )
        left, _, right, _ = _painted(image)
        assert (left + right) / 2 == pytest.approx(WIDTH / 2 + 60, abs=2)

    def test_a_table_set_by_the_field_lua_reaches_a_distributed_script(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """逆向き 欄の Lua が置いた表を後ろの配布スクリプトが読める"""
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        entry = catalog.add_text("aviutl:試験/表を読む.anm:0", 'obj.ox = obj.getoption("saved").x')
        image = draw(
            _square(
                _field('obj.setoption("saved", {x = -60})'),
                Effect(kind=entry.identifier, params={}),
            )
        ).astype(int)
        left, _, right, _ = _painted(image)
        assert (left + right) / 2 == pytest.approx(WIDTH / 2 - 60, abs=2)

    def test_a_function_is_not_handed_across_runtimes(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """関数は渡さない 欄の Lua からは見えず（表の中の関数も落ちる）、配布スクリプトには戻る

        欄の Lua へ配布スクリプトの上値や DLL の口を渡さないため ランタイムを分けた理由そのもの
        """
        from sashimono.compat.aviutl import catalog as catalog_module
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        monkeypatch.setattr(catalog_module, "_catalog", catalog)
        put = catalog.add_text(
            "aviutl:試験/関数を置く.anm:0",
            'obj.setoption("f", function() return 40 end)\n'
            'obj.setoption("t", {g = function() return 1 end, x = 20})',
        )
        call = catalog.add_text(
            "aviutl:試験/関数を呼ぶ.anm:0", 'obj.ox = obj.ox + obj.getoption("f")()'
        )
        image = draw(
            _square(
                Effect(kind=put.identifier, params={}),
                _field(
                    'local t = obj.getoption("t")\n'
                    'if obj.getoption("f") == nil and t.g == nil then obj.ox = t.x end'
                ),
                Effect(kind=call.identifier, params={}),
            )
        ).astype(int)
        left, _, right, _ = _painted(image)
        assert (left + right) / 2 == pytest.approx(WIDTH / 2 + 60, abs=2)


def _field_draws(*sources: str) -> tuple[DrawCall, ...]:
    """8x8 の絵に欄の Lua ``sources`` を順に積んで 1 フレーム走らせた描画"""
    from sashimono.compat.aviutl.catalog import ScriptCatalog
    from sashimono.engine.render.scripts import ScriptStage

    clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
    stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
    try:
        calls, _ = stage.run_ordered(
            clip,
            tuple(_field(source) for source in sources),
            np.zeros((8, 8, 4), dtype=np.uint8),
            frame=0,
            fps=30.0,
        )
    finally:
        stage.close()
    return calls


#: 画素を変えて 2 回描く欄の Lua 8x8 の絵は 256 バイトなので 512 バイト持つ
_DRAW_TWICE = "for i = 1, 2 do\n  obj.putpixel(0, 0, i, 1)\n  obj.draw()\nend"


class TestPixelsSharedAcrossFieldLuas:
    """持てる絵の量は、1 つのクリップの 1 つのフレームの欄の Lua 全部で 1 つ"""

    def test_draws_of_several_field_luas_share_one_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua を 2 つ積んでも、合わせて上限（2 枚）までしか描かない

        実行ごとに数え直していたので、欄を並べた数だけ上限を越えて絵を溜められた
        """
        from sashimono.compat.aviutl import objapi

        monkeypatch.setattr(objapi, "MAX_HANDED_PIXEL_BYTES", 600)
        assert len(_field_draws(_DRAW_TWICE, _DRAW_TWICE)) == 2

    def test_emptied_pixel_data_frees_the_shared_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """前の欄が getpixeldata で持った分は、走り終えて空にしたら次の欄が使える

        外さないと、もう持っていない絵の分だけ後ろの欄が描けなくなる
        """
        from sashimono.compat.aviutl import objapi

        monkeypatch.setattr(objapi, "MAX_HANDED_PIXEL_BYTES", 600)
        grab = 'obj.setoption("a", (obj.getpixeldata()))\nobj.setoption("b", (obj.getpixeldata()))'
        assert len(_field_draws(grab, _DRAW_TWICE)) == 2

    def test_each_frame_starts_with_a_fresh_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """フレームが変われば数え直す 前のフレームの描画は残らないので持ち越さない

        持ち越すと、上限まで描いた欄の Lua が次のフレームから何も描けなくなる
        """
        from sashimono.compat.aviutl import objapi

        monkeypatch.setattr(objapi, "MAX_HANDED_PIXEL_BYTES", 600)
        assert len(_field_draws(_DRAW_TWICE)) == 2
        assert len(_field_draws(_DRAW_TWICE)) == 2


class TestReviewedFourteenth:
    """PR #649 の 14 回目のレビュー"""

    def test_a_script_after_a_field_lua_keeps_the_previous_mapping(self) -> None:
        """欄の Lua の後ろの配布スクリプトの obj.effect も前の写し方 記録の出どころだけ欄の Lua

        出どころの印で写し方まで決めていたので、空の欄の Lua を前に置くだけで配布スクリプトの
        ルミナンスキー が AviUtl2 の効き方になり、128 の灰が残るなど見た目が変わった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text("aviutl:試験/輝度.anm:0", 'obj.effect("ルミナンスキー")')
        script = Effect(kind=entry.identifier, params={})
        (request,) = _staged(_field(""), script, catalog=catalog).effects
        assert request.field_lua
        assert not request.aviutl_manner
        (alone,) = _staged(script, catalog=catalog).effects
        assert not alone.aviutl_manner
        (field,) = _staged(_field('obj.effect("ルミナンスキー")')).effects
        assert field.aviutl_manner

    def test_a_self_referencing_table_from_a_field_lua_reaches_the_script(self) -> None:
        """欄の Lua が置いた自分を指す表を写しても、後ろの配布スクリプトは走る

        同じ表かを Python の id で見ていたので、自分を指す所を同じ表と分からず深さの上限で
        写すのに失敗し、後ろの配布スクリプトを走らせなかった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text(
            "aviutl:試験/自分を指す.anm:0",
            'local t = obj.getoption("saved")\nif t.self == t then obj.ox = 20 end',
        )
        call = _staged(
            _field('local t = {}\nt.self = t\nobj.setoption("saved", t)'),
            Effect(kind=entry.identifier, params={}),
            catalog=catalog,
        )
        assert call.x == 20

    def test_a_shared_child_table_stays_one_table(self) -> None:
        """2 か所から指す表は、写した後も 1 つの表 別々に写すと片方を書き換えても他方が古い"""
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        entry = catalog.add_text(
            "aviutl:試験/同じ子.anm:0",
            'local t = obj.getoption("saved")\nif rawequal(t.a, t.b) then obj.ox = 5 end',
        )
        call = _staged(
            _field('local c = {}\nobj.setoption("saved", {a = c, b = c})'),
            Effect(kind=entry.identifier, params={}),
            catalog=catalog,
        )
        assert call.x == 5

    def test_functions_in_a_table_come_back_to_the_scripts(self) -> None:
        """配布スクリプトの表の中の関数は、欄の Lua を挟んでも後ろの配布スクリプトへ戻る

        欄の Lua へ渡すときに落とした関数を戻していなかったので、空の欄の Lua を挟むだけで
        後ろの配布スクリプトの ``obj.getoption("saved").g()`` が止まった 欄の Lua が書き換えた
        普通の値は後ろへ渡る
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = catalog.add_text(
            "aviutl:試験/関数を入れた表.anm:0",
            'obj.setoption("saved", {g = function() return 40 end, x = 20})',
        )
        call = catalog.add_text(
            "aviutl:試験/表の関数を呼ぶ.anm:0",
            'local t = obj.getoption("saved")\nobj.ox = t.g() + t.x',
        )
        scripts = (Effect(kind=put.identifier, params={}), Effect(kind=call.identifier, params={}))
        assert _staged(scripts[0], _field(""), scripts[1], catalog=catalog).x == 60
        changed = _field('local t = obj.getoption("saved")\nif t.g == nil then t.x = 30 end')
        assert _staged(scripts[0], changed, scripts[1], catalog=catalog).x == 70

    def test_a_function_sees_the_table_the_field_lua_changed(self) -> None:
        """配布スクリプトの関数が捕まえた表と、欄の Lua を挟んで戻った表は同じ値を見る
        欄の Lua が書き換えた値・消した鍵・入れ子の表の書き換えのどれも、関数から見える

        戻すときに新しい表を作っていたので、関数（上値）は元の表を見続け、受け取った表と
        食い違った（PR #649 の 25 回目のレビュー）
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = catalog.add_text(
            "aviutl:試験/表を捕まえた関数.anm:0",
            "local t = {x = 20, y = 5, child = {v = 1}}\n"
            "t.g = function() return t.x + (t.y or 100) + t.child.v * 1000 end\n"
            'obj.setoption("saved", t)',
        )
        call = catalog.add_text(
            "aviutl:試験/捕まえた関数を呼ぶ.anm:0",
            'local t = obj.getoption("saved")\n'
            "obj.ox = t.g()\n"
            "obj.oy = t.x + (t.y or 100) + t.child.v * 1000",
        )
        changed = _field('local s = obj.getoption("saved")\ns.x = 30\ns.y = nil\ns.child.v = 2')
        result = _staged(
            Effect(kind=put.identifier, params={}),
            changed,
            Effect(kind=call.identifier, params={}),
            catalog=catalog,
        )
        assert (result.x, result.y) == (2130, 2130)

    def test_a_function_sees_the_table_after_a_stopped_field_lua(self) -> None:
        """止まった欄の Lua を戻した後も、配布スクリプトの関数が捕まえた表と次の台本が受け取る表は
        同じ表 次の台本の書き換えが関数から見える

        戻すときに控えの写しを渡していたので、関数（上値）は元の表を見続け、受け取った表と
        食い違った（PR #649 の 27 回目のレビュー）
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = catalog.add_text(
            "aviutl:試験/表を捕まえた関数を置く.anm:0",
            'local t = {x = 20}\nt.g = function() return t.x end\nobj.setoption("saved", t)',
        )
        call = catalog.add_text(
            "aviutl:試験/書き換えてから関数を呼ぶ.anm:0",
            'local t = obj.getoption("saved")\nt.x = t.x + 30\nobj.ox = t.g()\nobj.oy = t.x',
        )
        stopped = _field('obj.getoption("saved").x = 99\nerror("止まる")')
        result = _staged(
            Effect(kind=put.identifier, params={}),
            stopped,
            Effect(kind=call.identifier, params={}),
            catalog=catalog,
        )
        assert (result.x, result.y) == (50, 50)

    def test_a_write_back_that_fails_halfway_leaves_the_original_table_as_it_was(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua から戻った表を元の表へ書き戻す途中で落ちたら、元の表は書き戻す前の中身のまま

        途中までの書き換えが元の表に残ると、写せなかったので走らせない台本の後ろで、配布
        スクリプトの表が欠けたまま残った（PR #649 の 27 回目のレビュー）
        """
        from sashimono.compat.aviutl.runtime import Dropped, LuaScriptRuntime

        scripts = LuaScriptRuntime(allow_dll=False)
        field = LuaScriptRuntime(allow_dll=False, isolate_runs=True)
        original = scripts._lua.eval("{a = 1, b = 2, child = {v = 1}}")
        dropped: list[Dropped] = []
        handed = field.adopt_values([original], scripts, dropped)
        assert handed is not None
        (copy,) = handed
        copy["a"] = 10
        copy["b"] = None
        copy["c"] = 3
        copy["child"]["v"] = 2
        real = scripts._raw_set
        broken: list[bool] = []

        def fails_once_on_c(table: Any, key: Any, value: Any) -> Any:
            if key == "c" and not broken:
                broken.append(True)
                raise MemoryError("書き戻しの途中で落ちる")
            return real(table, key, value)

        monkeypatch.setattr(scripts, "_raw_set", fails_once_on_c)
        assert scripts.adopt_values([copy], field, dropped) is None
        assert broken
        assert dict(original.items()).keys() == {"a", "b", "child"}
        assert (original["a"], original["b"], original["child"]["v"]) == (1, 2, 1)

    def test_a_write_back_is_the_last_step_after_the_links_are_made(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua から戻った表の付け替え（写しを元の表へ引く所）で落ちたら、元の表は書き戻す前の
        中身のまま 受け取る側は写せなかったとして走らせない

        元の表へ書いてから付け替えていたので、付け替えで落ちると、受け取る側は飛ばすのに
        元の表だけが書き換わって残った（PR #649 の 28 回目のレビュー）
        """
        from sashimono.compat.aviutl.runtime import Dropped, LuaScriptRuntime

        scripts = LuaScriptRuntime(allow_dll=False)
        field = LuaScriptRuntime(allow_dll=False, isolate_runs=True)
        original = scripts._lua.eval("{a = 1, b = 2}")
        dropped: list[Dropped] = []
        handed = field.adopt_values([original], scripts, dropped)
        assert handed is not None
        (copy,) = handed
        copy["a"] = 10
        copy["b"] = None

        def fails(table: Any, key: Any) -> Any:
            raise MemoryError("付け替えの途中で落ちる")

        monkeypatch.setattr(scripts, "_raw_get", fails)
        assert scripts.adopt_values([copy], field, dropped) is None
        assert (original["a"], original["b"]) == (1, 2)

    def test_a_snapshot_settles_both_runtimes_or_neither(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """止まった欄を控えへ戻す時、欄の Lua と配布スクリプトの両方の表を書き戻すか、どちらも
        書き戻さないか 配布スクリプトの側で落ちたら、先に書いた欄の Lua の側も戻し、options は
        控えの写しのまま

        欄の Lua の側を確定した後で配布スクリプトの側が落ちると、欄の Lua の側だけが書き戻って
        options は写しを指したまま残った（PR #649 の 29 回目のレビュー）
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.objapi import ObjectState
        from sashimono.engine.render.scripts import ScriptStage

        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        field = stage._field_lua()
        scripts = stage._runtime
        theirs = field._lua.eval("{x = 1}")
        ours = scripts._lua.eval("{x = 1}")
        seens: list[Any] = []
        snapshot = stage._copy_options({"f": theirs, "s": ours}, seens)
        assert snapshot is not None
        # 止まった欄が書き換えた所
        theirs["x"] = 99
        ours["x"] = 99
        state = ObjectState(image=np.zeros((4, 4, 4), dtype=np.uint8))
        state.options = dict(snapshot)

        def fails(table: Any, metatable: Any) -> Any:
            raise MemoryError("配布スクリプトの側で落ちる")

        monkeypatch.setattr(scripts, "_set_metatable", fails)
        assert not stage._settle_snapshot(state, seens)
        assert (theirs["x"], ours["x"]) == (99, 99)
        assert state.options["f"]["x"] == 1

    def test_a_metatable_comes_back_to_the_scripts(self) -> None:
        """表のメタテーブルも、欄の Lua を挟んで配布スクリプトへ戻る 欄の Lua へは渡さない"""
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = catalog.add_text(
            "aviutl:試験/メタテーブルの表.anm:0",
            'obj.setoption("saved", setmetatable({}, {__index = function() return 7 end}))',
        )
        call = catalog.add_text(
            "aviutl:試験/メタテーブルを読む.anm:0", 'obj.ox = obj.getoption("saved").any'
        )
        hidden = _field('if obj.getoption("saved").any == nil then obj.oy = 3 end')
        result = _staged(
            Effect(kind=put.identifier, params={}),
            hidden,
            Effect(kind=call.identifier, params={}),
            catalog=catalog,
        )
        assert (result.x, result.y) == (7, 3)

    def test_a_motion_blur_then_zoom_keeps_the_deinterlaced_rows(
        self, gl: OffscreenGLContext, tmp_path: Path
    ) -> None:
        """motion_blur → 変形（150%）→ インターレース解除 絵の中はぶらさない時と同じ行を残す

        ぼかしで広げた入れ物の上の端から行を数えていたので、広げた幅（118 画素）が拡大で
        奇数（177 画素）になり、横へぶらしただけで残す行が逆になった
        """
        stripes = np.zeros((64, 60), dtype=np.uint8)
        stripes[::2] = 255
        media = _png(tmp_path / "stripes.png", stripes)
        moving = registry.require("transform").create(
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=-40.0), Keyframe(frame=40, value=40.0))
            ),
            scale=150.0,
        )
        deinterlace = registry.require("deinterlace").create(field="odd")
        blur = registry.require("motion_blur").create(shutter=2.0, samples=10)

        def at_twenty(project: Project) -> np.ndarray:
            renderer = FrameRenderer(project, context=gl)
            try:
                return np.asarray(renderer.render(20)).astype(int)
            finally:
                renderer.close()

        sharp = at_twenty(_project(None, (moving, deinterlace), media))
        blurred = at_twenty(_project(None, (blur, moving, deinterlace), media))
        rows = slice(HEIGHT // 2 - 30, HEIGHT // 2 + 30)
        centre = WIDTH // 2
        # 横へぶらしても横に一様な縞の中は変わらない 行の偶奇が同じなら同じ絵
        assert sharp[rows, centre, 0].max() - sharp[rows, centre, 0].min() < 250
        assert np.abs(blurred[rows, centre, 0] - sharp[rows, centre, 0]).max() <= 2

    def test_a_cut_uv_poly_moved_off_its_cut_turns_the_screen_white(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UV で真ん中を切り出して貼った板の絵を、切り出した所の外まで動かす → オフスクリーン
        描画 → 透明度の反転 板に何も描いていないので画面全体が白

        重ならない時を範囲が分からない時と同じに渡していたので、縁が画面全体になり、何も無い
        画面を板の中と見て黒で不透明にした
        """
        cut = (
            "obj.drawpoly(-20, -20, 0, 20, -20, 0, 20, 20, 0, -20, 20, 0,"
            " obj.w * 0.25, obj.h * 0.25, obj.w * 0.75, obj.h * 0.25,"
            " obj.w * 0.75, obj.h * 0.75, obj.w * 0.25, obj.h * 0.75)"
        )
        image = _drawn_with(
            draw,
            monkeypatch,
            "切り出しの外へ動かす",
            cut,
            registry.require(TRANSFORM_EFFECT_KIND).create(pos_x=100.0),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        for x in (centre_x, centre_x + 100, 20):
            assert image[centre_y, x, :3].min() > 250

    def test_a_slanted_uv_cut_moved_part_way_keeps_the_outside_white(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UV で斜め（ひし形）に切り出して貼った板の絵を、切り出しに一部だけ掛かる所まで動かす
        → オフスクリーン描画 → 透明度の反転 板から離れた所は白（PR #649 の 20 回目のレビュー）

        重ねた所が四角にならないので範囲を捨てていた 範囲が画面全体になり、何も描いていない
        板の外まで板の中と見て、透明度の反転が黒で不透明にした
        """
        cut = (
            "obj.drawpoly(-20, -20, 0, 20, -20, 0, 20, 20, 0, -20, 20, 0,"
            " obj.w * 0.5, obj.h * 0.2, obj.w * 0.8, obj.h * 0.5,"
            " obj.w * 0.5, obj.h * 0.8, obj.w * 0.2, obj.h * 0.5)"
        )
        image = _drawn_with(
            draw,
            monkeypatch,
            "斜めに切り出して少し動かす",
            cut,
            registry.require(TRANSFORM_EFFECT_KIND).create(pos_x=50.0),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        for x in (20, centre_x - 60, centre_x + 60, WIDTH - 20):
            assert image[centre_y, x, :3].min() > 250
        assert image[20, centre_x, :3].min() > 250
        # 板の中でも、切り出しと動いた範囲を重ねた三角の外は何も描いていないので白
        # 外接の四角だけを渡すと、四角と板の両方に入るこの所が黒で不透明になった（21 回目）
        assert image[165, 185, :3].min() > 250
        # 重ねた三角の中は描いた絵（透明な所の無い絵を反転して黒）のまま
        assert image[135, 215, :3].max() < 5

    def test_draws_of_a_stopped_field_lua_free_the_shared_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """止まった欄の Lua の描画は戻すので、その分は後ろの欄が使える

        戻しても数えたままだったので、本当には持っていない絵の分で後ろの欄の描画を断った
        """
        from sashimono.compat.aviutl import objapi

        monkeypatch.setattr(objapi, "MAX_HANDED_PIXEL_BYTES", 600)
        stopped = _DRAW_TWICE + '\nerror("止める")'
        assert len(_field_draws(stopped, _DRAW_TWICE)) == 2

    def test_an_image_still_held_after_a_stop_stays_counted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """止まった欄が前の欄と同じ絵を描いていたら、戻した後も持つのでその分は外さない

        外すと持つ量を少なく見誤り、後ろの欄が上限（2 枚）を越えて描ける
        """
        from sashimono.compat.aviutl import objapi

        monkeypatch.setattr(objapi, "MAX_HANDED_PIXEL_BYTES", 600)
        calls = _field_draws("obj.draw()", 'obj.draw()\nerror("止める")', _DRAW_TWICE)
        assert len(calls) == 2


def _scripted(catalog: Any, name: str, source: str) -> Effect:
    """``catalog`` に足した配布スクリプト ``source`` の効果"""
    entry = catalog.add_text(f"aviutl:試験/{name}.anm:0", source)
    return Effect(kind=entry.identifier, params={})


class TestReviewedFifteenth:
    """PR #649 の 15 回目のレビュー"""

    def test_a_table_keyed_by_itself_keeps_its_function(self) -> None:
        """``t[t]`` に置いた関数は、欄の Lua を挟んでも写し戻した ``t`` のキーで引ける

        足し直す対のキーを元の表のまま入れたので、写し戻した ``t`` では ``t[t]`` が nil になった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = _scripted(
            catalog,
            "自分をキーにする",
            'local t = {}\nt[t] = function() return 7 end\nobj.setoption("saved", t)',
        )
        call = _scripted(
            catalog, "自分のキーで引く", 'local t = obj.getoption("saved")\nobj.ox = t[t]()'
        )
        assert _staged(put, _field(""), call, catalog=catalog).x == 7

    def test_a_metatable_follows_the_changed_child(self) -> None:
        """``__index`` が指す子の表も写し戻した子へ付け替える 欄の Lua が子を書き換えても、
        じかに読んだ値と継承で読んだ値が同じになる 関数のメタメソッドも戻る

        元のメタテーブルのまま付け直したので、``__index`` だけが書き換える前の子を指した
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = _scripted(
            catalog,
            "子を継ぐ",
            "local c = {v = 1}\n"
            "local t = setmetatable({child = c}, {__index = c, __call = function() return 4 end})\n"
            'obj.setoption("saved", t)',
        )
        call = _scripted(
            catalog,
            "継いだ値を読む",
            'local t = obj.getoption("saved")\n'
            "if t.v == t.child.v then obj.ox = t.v end\nobj.oy = t()",
        )
        changed = _field('obj.getoption("saved").child.v = 9')
        result = _staged(put, changed, call, catalog=catalog)
        assert (result.x, result.y) == (9, 4)

    def test_functions_come_back_after_a_stopped_field_lua(self) -> None:
        """止まった欄の Lua を控えへ戻した後も、表の中の関数は後ろの配布スクリプトへ戻る

        控えの写しへ戻しても落とした物の記録が元の表を指したままで、足し直せなかった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = _scripted(
            catalog,
            "関数の表",
            'obj.setoption("saved", {g = function() return 40 end, x = 2})',
        )
        call = _scripted(
            catalog, "関数を呼ぶ", 'local t = obj.getoption("saved")\nobj.ox = t.g() + t.x'
        )
        stopped = _field('obj.getoption("saved").x = 5\nerror("止める")')
        assert _staged(put, _field(""), stopped, call, catalog=catalog).x == 42

    def test_scripts_run_without_making_the_field_lua_runtime(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """欄の Lua を持たない作品では欄の Lua のランタイムを作らない 作れない環境でも
        配布スクリプトは前のように走る

        受け渡し元を選ぶ所で作っていたので、作るのに失敗すると配布スクリプトまで描けなかった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        def refuse(self: ScriptStage) -> None:
            raise RuntimeError("欄の Lua のランタイムを作れない")

        monkeypatch.setattr(ScriptStage, "_field_lua", refuse)
        catalog = ScriptCatalog(roots=())
        put = _scripted(catalog, "置く", 'obj.setoption("saved", {x = 3})')
        call = _scripted(catalog, "読む", 'obj.ox = obj.getoption("saved").x')
        assert _staged(put, call, catalog=catalog).x == 3


class TestReviewedSixteenth:
    """PR #649 の 16 回目のレビュー"""

    def test_a_shared_metatable_stays_shared(self) -> None:
        """同じメタテーブルを分け合う 2 つの表は、欄の Lua を挟んで付け替えた後も分け合う

        表ごとに付け替えた新しいメタテーブルを作っていたので、片方の ``__index`` を替えても
        もう片方は前の子を読んだ
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = _scripted(
            catalog,
            "分け合うメタテーブル",
            "local c = {v = 1}\nlocal m = {__index = c}\n"
            'obj.setoption("saved", {c = c, a = setmetatable({}, m), b = setmetatable({}, m)})',
        )
        call = _scripted(
            catalog,
            "片方を替える",
            'local t = obj.getoption("saved")\ngetmetatable(t.a).__index = {v = 9}\nobj.ox = t.b.v',
        )
        assert _staged(put, _field(""), call, catalog=catalog).x == 9

    def test_remapping_after_a_stop_grows_with_the_tables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """止まった欄を戻すときの付け替えは、表の数に比例する回数で済む（2 千個の子の表）

        記録ごとに分け合う一覧をすべて付け替えていたので、表の数の 2 乗の回数だけ引いた
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render import scripts

        count = 2000
        calls = 0
        copied = scripts._copied

        def counted(table: Any, seens: list[Any]) -> Any:
            nonlocal calls
            calls += 1
            return copied(table, seens)

        monkeypatch.setattr(scripts, "_copied", counted)
        catalog = ScriptCatalog(roots=())
        put = _scripted(
            catalog,
            "子の多い表",
            "local m = {__index = function() return 1 end}\nlocal t = {}\n"
            f"for i = 1, {count} do t[i] = setmetatable({{}}, m) end\n"
            'obj.setoption("saved", t)',
        )
        call = _scripted(
            catalog,
            "子を読む",
            'local t = obj.getoption("saved")\nobj.ox = #t + t[1].any',
        )
        result = _staged(put, _field(""), _field('error("止める")'), call, catalog=catalog)
        assert result.x == count + 1
        assert 0 < calls <= 4 * count

    def test_a_field_table_keeps_its_metatable_after_a_stopped_field_lua(self) -> None:
        """欄の Lua の表を配布スクリプトが引き取った後、次の欄が止まっても、その次の欄は
        元のメタテーブルの付いた表を受け取る

        止まった欄の引き取りで返す記録を使い切ったまま控えへ戻したので、その次の欄には
        関数やメタテーブルが落ちた表が渡った
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        middle = _scripted(catalog, "間の配布", "obj.oy = 1")
        put = _field(
            'obj.setoption("saved", setmetatable({}, {__index = function() return 5 end}))'
        )
        read = _field('obj.ox = obj.getoption("saved").any')
        result = _staged(put, middle, _field('error("止める")'), read, catalog=catalog)
        assert result.x == 5

    def test_an_option_table_outlives_the_script_coroutine(self) -> None:
        """``obj.setoption`` で受けた表は、台本を走らせたコルーチンが片付いた後も読める

        受けた値がコルーチンの Lua の状態を指したままで、ごみ集めの後に中を読むと片付いた
        状態を触り、Linux では表の多い試験が落ちた（CI の Segmentation fault）
        """
        from sashimono.compat.aviutl.objapi import ObjectState
        from sashimono.compat.aviutl.runtime import LuaScriptRuntime

        runtime = LuaScriptRuntime(instruction_limit=1_000_000)
        state = ObjectState(image=np.zeros((4, 4, 4), np.uint8))
        result = runtime.run(
            "local t = {}\nfor i = 1, 300 do t[i] = {i} end\n"
            'obj.setoption("saved", t)\nobj.setoption("f", function() return 3 end)',
            state,
        )
        assert not result.failed
        for _ in range(3):
            runtime._lua.execute("collectgarbage('collect')")
        saved = state.options["saved"]
        assert sum(len(list(item.values())) for _, item in saved.items()) == 300
        assert state.options["f"]() == 3


class TestReviewedSeventeenth:
    """PR #649 の 17 回目のレビュー"""

    def test_a_metatable_kept_in_a_field_is_the_same_table(self) -> None:
        """普通の欄にも置いたメタテーブルは、写し戻した後もその欄の表と同じ表

        メタテーブル用に別の表を作っていたので、``getmetatable(t.a).__index`` を替えても
        ``t.m.__index`` は前のままだった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog

        catalog = ScriptCatalog(roots=())
        put = _scripted(
            catalog,
            "欄にも置くメタテーブル",
            "local m = {__index = {v = 1}}\n"
            'obj.setoption("saved", {m = m, a = setmetatable({}, m)})',
        )
        call = _scripted(
            catalog,
            "メタテーブルを替える",
            'local t = obj.getoption("saved")\n'
            "getmetatable(t.a).__index = {v = 9}\nobj.ox = t.m.__index.v",
        )
        assert _staged(put, _field(""), call, catalog=catalog).x == 9

    def test_field_lua_draws_per_frame_have_a_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """同じ絵を何度描いても、欄の Lua 全部の描画の数は上限まで 越えた欄は記録して止める

        同じ絵は絵の量に 1 度しか数えないので、描画の数だけで描く側の仕事を幾らでも積めた
        """
        from sashimono.compat.aviutl import objapi
        from sashimono.compat.aviutl.report import FIELD_LUA_TAG

        monkeypatch.setattr(objapi, "MAX_FIELD_LUA_DRAWS", 3)
        name = FIELD_LUA_TAG + "obj.draw（作品の欄の Lua の描画の数が上限を越えた）"
        before = _recorded(name)
        draw_twice = "obj.draw()\nobj.draw()"
        assert len(_field_draws(draw_twice, draw_twice)) == 2
        assert _recorded(name) == before + 1


#: 凹んで辺の交わる UV の四隅と、それを切る範囲（どちらも絵の幅と高さに対する割合）
#: 割らずに範囲で切ると 11 頂点になり、透明度の反転へ渡す形の頂点の上限（8）を越える
_TANGLED_UV = ((0.47, 0.92), (0.86, 0.05), (0.76, 0.87), (0.88, 0.32))
_TANGLED_EXTENT = (0.59, 0.51, 0.8, 0.73)


def _masked_flip(image: np.ndarray, mask: Any) -> np.ndarray:
    """32 画素の絵を、描いた形 ``mask`` を添えて透明度の反転へ渡した結果（RGBA の 0〜1）"""
    from OpenGL import GL

    from sashimono.engine.gpu.effects import EffectProcessor
    from sashimono.engine.gpu.glutil import ScreenQuad, Texture

    quad = ScreenQuad()
    processor = EffectProcessor(32, 32, quad)
    texture = Texture(32, 32)
    try:
        texture.upload(image)
        result = processor.apply(
            texture,
            (registry.require("flip").create(horizontal=False, alpha=True),),
            frame=0,
            fps=30.0,
            bounds=(0.0, 0.0, 32.0, 32.0),
            mask=mask,
        )
        result.bind()
        data = GL.glReadPixels(0, 0, 32, 32, GL.GL_RGBA, GL.GL_FLOAT)
        pixels = np.frombuffer(data, dtype=np.float32).reshape(32, 32, 4)[::-1]
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
    finally:
        texture.release()
        processor.release()
        quad.release()
    return pixels


class TestReviewedTwentySecond:
    """PR #649 の 22 回目のレビュー"""

    def test_a_tangled_uv_cut_is_split_into_convex_pieces_within_the_limit(self) -> None:
        """凹んだ・辺の交わる UV の切り出しは描く側と同じ三角 2 つに割ってから切る 1 つは上限まで

        割らずに切ると 11 頂点になり、透明度の反転へ渡す所で上限を越えて描画が止まった
        """
        from sashimono.effects.edges import MASK_PIECES, MASK_POINTS
        from sashimono.engine.render.renderer import _cut_polygon, _drawn_parts

        pieces = [_cut_polygon(part, _TANGLED_EXTENT) for part, _ in _drawn_parts(_TANGLED_UV)]
        assert len(pieces) <= MASK_PIECES
        assert all(len(piece) <= MASK_POINTS for piece in pieces)
        assert len(_cut_polygon(_TANGLED_UV, _TANGLED_EXTENT)) > MASK_POINTS

    def test_a_tangled_uv_cut_cropped_part_way_draws_and_keeps_the_outside_white(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """凹んで辺の交わる UV で切り出して貼った板の絵を、切り出しに一部だけ掛かるように切る
        → オフスクリーン描画 → 透明度の反転 止まらずに描き、板から離れた所は白

        割らずに切った形を渡していたので、頂点の上限を越えて描画が例外で止まった
        """
        coords = ", ".join(f"obj.w * {u}, obj.h * {v}" for u, v in _TANGLED_UV)
        left, top, right, bottom = (round(value * 100) for value in _TANGLED_EXTENT)
        image = _drawn_with(
            draw,
            monkeypatch,
            "絡んだ切り出しを切る",
            f"obj.drawpoly(-20, -20, 0, 20, -20, 0, 20, 20, 0, -20, 20, 0, {coords})",
            registry.require("crop").create(
                left=left, top=top, right=100 - right, bottom=100 - bottom
            ),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        # 板の中でも切り出しの外（2 つの三角の間）は白、切り出しの中は描いた絵を反転した黒
        assert image[135, 184, :3].min() > 250
        assert image[150, 184, :3].max() < 5
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        for x in (20, centre_x - 60, centre_x + 60, WIDTH - 20):
            assert image[centre_y, x, :3].min() > 250
        assert image[20, centre_x, :3].min() > 250

    def test_a_coloured_pixel_outside_the_mask_keeps_its_colour(
        self, gl: OffscreenGLContext
    ) -> None:
        """描いた形の外でも、透明でない画素（モーションブラーの裾）は反転で色を残す 透明な所だけ白

        形の外をすべて白にすると、形は置いた時の物なので、後ろの効果が形の外へ広げた裾まで白くなった
        """
        image = np.zeros((32, 32, 4), dtype=np.uint8)
        image[:16, :16] = 255
        image[24:30, 24:30] = (255, 0, 0, 128)
        mask = (((0.0, 0.0), (16.0, 0.0), (16.0, 16.0), (0.0, 16.0)),)
        with gl:
            pixels = _masked_flip(image, mask)
        assert pixels[27, 27, 0] > 0.99
        assert pixels[27, 27, 1:3].max() < 0.01
        assert pixels[27, 27, 3] == pytest.approx(1.0 - 128 / 255, abs=0.01)
        assert pixels[20, 4, :3].min() > 0.99
        assert pixels[20, 4, 3] > 0.99
        assert pixels[8, 8, 3] < 0.01


#: 辺の交わる（蝶の形の）UV の四隅 辺が真ん中 (0.5, 0.5) で交わる
_BOWTIE_UV = ((0.2, 0.25), (0.8, 0.8), (0.85, 0.2), (0.25, 0.75))


class TestReviewedTwentyThird:
    """PR #649 の 23 回目のレビュー"""

    def test_a_bowtie_uv_cut_keeps_its_shape_when_the_crossing_stays_in_range(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """辺の交わる UV の切り出しを、交わる点が残るように一部だけ切る → オフスクリーン描画 →
        透明度の反転 板の中でも描いていない所は白

        切り出しを 1 つの射影で板へ写していたので、交わる点で写せずに形を捨て、板の四隅を
        範囲にして、描いていない所を黒で不透明にした
        """
        coords = ", ".join(f"obj.w * {u}, obj.h * {v}" for u, v in _BOWTIE_UV)
        image = _drawn_with(
            draw,
            monkeypatch,
            "蝶の形の切り出しを切る",
            f"obj.drawpoly(-20, -20, 0, 20, -20, 0, 20, 20, 0, -20, 20, 0, {coords})",
            registry.require("crop").create(left=30),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        # 板の左の端（切った範囲の外 描いていない所）は白 描いた所は白い絵を反転した黒
        assert image[140, 182, :3].min() > 250
        assert image[140, 200, :3].max() < 5
        assert image[HEIGHT // 2, 20, :3].min() > 250


def _spoil_reset(stage: Any, at: int) -> tuple[Any, list[int]]:
    """欄の Lua のランタイムの ``at`` 度目の片付け（reset）を Lua のメモリの上限で落とす

    落としたランタイムと、片付けを呼んだ回数（落とした回も数える）を返す 回数で、注入した失敗が
    実際に起きたかを確かめる
    """
    from sashimono.compat.aviutl import runtime as runtime_module

    lua = runtime_module._load_module()
    assert lua is not None
    broken = stage._field_lua()
    resets = [0]
    original = broken.reset

    def fails_once() -> None:
        resets[0] += 1
        if resets[0] == at:
            raise lua.LuaMemoryError("not enough memory")
        original()

    broken.reset = fails_once
    return broken, resets


def _image() -> np.ndarray:
    return np.zeros((8, 8, 4), dtype=np.uint8)


class TestReviewedThirtyFourth:
    """PR #649 の 34 回目と 37 回目のレビュー"""

    def test_a_field_lua_whose_cleanup_fails_is_put_back_and_the_rest_of_the_frame_skips_field_luas(
        self,
    ) -> None:
        """欄の Lua が走り終えた後の大域の戻し（reset）が Lua のメモリの上限で落ちても、その欄は
        失敗として走らせる前の控えへ戻る そのクリップの残りの欄の Lua は走らせず、クリップを
        描き終えた境でランタイムを捨て、同じコマで次に描くクリップは新しいランタイムで走る
        コマの終わりまで捨てずにいた時は、同じコマの後のクリップの欄の Lua まで走らなかった
        （38 回目）

        例外のまま投げていたので、失敗の結果を返せず、控えへ戻す所も飛ばしてフレームごと落ちた
        コマの途中でランタイムを替えると、古い表を指す控えや記録を付け替える道が要り、付け
        替え損ねた所から後ろの台本が止まった（37 回目）
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_SPOILED, FIELD_LUA_TAG
        from sashimono.engine.render.scripts import ScriptStage

        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        broken, resets = _spoil_reset(stage, 1)
        skipped = _recorded(FIELD_LUA_TAG + FIELD_LUA_SPOILED)
        try:
            calls, failed, _ = stage._run(
                clip, (_field("obj.ox = 5"), _field("obj.oy = 6")), _image(), frame=0, fps=30.0
            )
            (call,) = calls
            assert (call.x, call.y) == (0, 0)
            assert len(failed) == 2
            # 注入した失敗が起き、後ろの欄は走らせなかった
            assert resets == [1]
            assert broken.spoiled
            assert _recorded(FIELD_LUA_TAG + FIELD_LUA_SPOILED) == skipped + 1
            # 同じコマで次に描くクリップは、新しいランタイムで欄の Lua を走らせる（38 回目）
            calls, failed, _ = stage._run(
                clip, (_field("obj.ox = 7"),), _image(), frame=0, fps=30.0
            )
            (call,) = calls
            assert call.x == 7
            assert not failed
            assert stage._field_runtime is not broken
        finally:
            stage.close()


class TestReviewedThirtySixth:
    """PR #649 の 36 回目と 37 回目のレビュー"""

    def test_a_distributed_script_still_calls_a_function_in_its_table_after_a_field_lua_fails(
        self,
    ) -> None:
        """配布スクリプトが置いた関数入りの表を欄の Lua が受け取り、後の欄の片付けが落ちても、
        後ろの配布スクリプトはその関数を呼べる 落ちた後の欄の Lua は走らない

        欄の Lua のランタイムを途中で替えていた時は、写した表の記録が古いランタイムの表を指した
        まま残り、写し戻す時に関数を足し直せずに黙って消えた 後ろの台本は ``g()`` で止まり、
        位置が動かない 欄の Lua の関数は元から配布スクリプトへ渡さないので、関数は配布
        スクリプトの側で置く
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        catalog = ScriptCatalog(roots=())
        put = catalog.add_text(
            "aviutl:試験/関数を置く.anm:0",
            'obj.setoption("saved", {x = 7, g = function() return 40 end})',
        )
        call_it = catalog.add_text(
            "aviutl:試験/関数を呼ぶ.anm:0", 'obj.ox = obj.getoption("saved").g()'
        )
        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(catalog, screen=(64, 64))
        broken, resets = _spoil_reset(stage, 2)
        try:
            calls, failed, _ = stage._run(
                clip,
                (
                    Effect(kind=put.identifier, params={}),
                    _field('obj.oz = obj.getoption("saved").x'),
                    _field("obj.oy = 3"),
                    _field("obj.oy = 4"),
                    Effect(kind=call_it.identifier, params={}),
                ),
                _image(),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        (call,) = calls
        assert (call.x, call.y, call.z) == (40, 0, 7)
        assert len(failed) == 2
        assert resets == [2]
        assert broken.spoiled

    def test_the_tables_a_failed_field_lua_runtime_held_are_reported_once(self) -> None:
        """片付けに失敗した欄の Lua のランタイムを捨てる時、持っていた表を新しい方へ移せない事を
        1 度だけ記録に残す 何度も書くと、人と AI は同じ食い違いを何度も探しに行く 書かないと、
        次のコマの欄の Lua が前の欄の値を受け取れない理由に辿り着けない
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_KEPT_STATE, FIELD_LUA_TAG
        from sashimono.engine.render.scripts import ScriptStage

        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        broken, resets = _spoil_reset(stage, 2)
        before = _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE)
        try:
            stage._run(
                clip,
                (
                    _field('obj.setoption("saved", {x = 7})'),
                    _field("obj.oy = 3"),
                    _field("obj.oy = 4"),
                    _field("obj.oy = 5"),
                ),
                _image(),
                frame=0,
                fps=30.0,
            )
            assert resets == [2]
            assert broken.spoiled
            # クリップを描き終えた境で捨てた後は、コマの境で何もしない
            stage.end_frame()
        finally:
            stage.close()
        assert _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE) == before + 1


class TestReviewedThirtyEighth:
    """PR #649 の 38 回目のレビュー"""

    def test_a_table_that_could_not_be_written_back_is_reported_as_split(self) -> None:
        """止まった欄の Lua を戻す時に元の表へ書き戻せなければ（書き戻しの準備で落ちても）、関数が
        無くても、後ろの台本の見る表が配布スクリプトの持つ元の表と分かれた事を記録に残す

        関数とコルーチンを探す記録だけで見ていたので、表だけの options では何も残らず、後の
        書き換えが分かれても、元の表へ戻った時と見分けられなかった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.compat.aviutl.report import FIELD_LUA_KEPT_STATE, FIELD_LUA_TAG
        from sashimono.engine.render.scripts import ScriptStage

        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        planned: list[int] = []

        def fails(*_args: Any) -> Any:
            planned.append(1)
            raise MemoryError("not enough memory")

        stage._field_lua().plan_settle = fails  # type: ignore[method-assign,assignment]
        before = _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE)
        try:
            calls, failed, _ = stage._run(
                clip,
                (
                    _field('obj.setoption("saved", {x = 1})'),
                    _field('obj.getoption("saved").x = 2\nerror("止める")'),
                    _field('obj.ox = obj.getoption("saved").x'),
                ),
                _image(),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        (call,) = calls
        # 注入した書き戻しの失敗が起き、控えの写しのまま続いた
        assert planned
        assert len(failed) == 1
        assert call.x == 1
        assert _recorded(FIELD_LUA_TAG + FIELD_LUA_KEPT_STATE) == before + 1


def _fixed_transform(**values: Any) -> Effect:
    """クリップが最初から持つ配置（固定の欄）"""
    from sashimono.core.commands.fixed import fixed_effect

    placed = fixed_effect(TRANSFORM_EFFECT_KIND)
    for name, value in values.items():
        placed = placed.with_param(name, value)
    return placed


class TestReviewedThirtyNinth:
    """PR #649 の 39 回目のレビュー"""

    def test_a_motion_blur_after_offscreen_follows_the_placement_drawn_first(
        self, gl: OffscreenGLContext
    ) -> None:
        """オフスクリーン描画 → 変形（200%）→ モーションブラー → 固定の配置 の順で、固定の配置の
        X を動かすと、描いたとおり（固定の配置が先で 200% が後）の動きでぶらす

        動きの並びを元の順のまま求めたので、前倒しした固定の配置の動きを 200% の後に重ね、
        ぶれの長さが描いた絵の動き（20 画素）の半分になった
        """
        moving = AnimatedValue(
            keyframes=(Keyframe(frame=9, value=40.0), Keyframe(frame=10, value=50.0))
        )
        placed = _fixed_transform(pos_x=moving)
        zoom = registry.require(TRANSFORM_EFFECT_KIND).create(scale=200.0)
        blur = registry.require("motion_blur").create(shutter=1.0, samples=21)
        offscreen = registry.require(OFFSCREEN_KIND).create()
        figure = SHAPE.create(width=20.0, height=20.0, color=(1.0, 1.0, 1.0, 1.0))

        def at_ten(*effects: Effect) -> np.ndarray:
            renderer = FrameRenderer(_project(figure, effects), context=gl)
            try:
                return np.asarray(renderer.render(10)).astype(int)
            finally:
                renderer.close()

        # 前倒しを使わずに同じ順（固定の配置 → 200% → ブラー）で描いた物が見本
        expected = _painted(at_ten(placed, zoom, blur))
        drawn = _painted(at_ten(offscreen, zoom, blur, placed))
        sharp = _painted(at_ten(placed, zoom))
        # 見本は 20 画素ぶれる 元の順のままだと 10 画素しかぶれない
        assert sharp[0] - expected[0] >= 15
        assert abs(drawn[0] - expected[0]) <= 2
        assert abs(drawn[2] - expected[2]) <= 2

    def test_a_board_placed_deeper_is_shrunk_with_the_picture(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """drawpoly の 40 画素の板 → オフスクリーン描画 → 奥へ置く変形（Z 1024）→ 透明度の反転

        板の四隅を平面の動きだけで運んだので、奥へ置いて 20 画素に縮んだ絵の外の帯まで板の中と
        見て、透明度の反転がそこを黒で不透明にした 板の外は白
        """
        image = _drawn_with(
            draw,
            monkeypatch,
            "奥へ置く板",
            _POLY,
            registry.require(OFFSCREEN_KIND).create(),
            registry.require(TRANSFORM_EFFECT_KIND).create(pos_z=1024.0),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        # 縮んだ板は中心から 10 画素まで その外の 15 画素の所は白 前は 20 画素まで板の中と見た
        assert image[centre_y, centre_x + 15, :3].min() > 250
        assert image[centre_y, centre_x - 15, :3].min() > 250
        assert image[centre_y, centre_x, :3].max() < 5

    def test_a_picture_placed_deeper_before_offscreen_keeps_a_shrunk_extent(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """drawpoly の 40 画素の板 → 奥へ置く変形（Z 1024）→ オフスクリーン描画 → 透明度の反転

        奥行きへ置いた変形の後は入れ物の範囲も追わず、縮む前の範囲から板を置き直したので、
        20 画素に縮んだ絵の外の帯まで板の中と見て、透明度の反転がそこを黒で不透明にした
        """
        image = _drawn_with(
            draw,
            monkeypatch,
            "奥へ置いてから画面へ",
            _POLY,
            registry.require(TRANSFORM_EFFECT_KIND).create(pos_z=1024.0),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        assert image[centre_y, centre_x + 15, :3].min() > 250
        assert image[centre_y, centre_x - 15, :3].min() > 250
        assert image[centre_y, centre_x, :3].max() < 5

    def test_the_camera_distance_for_edges_matches_the_renderer(self) -> None:
        """縁の計算のカメラの距離は描く側と同じ値 違うと、奥へ置いた板の四隅が描いた絵とずれる"""
        from sashimono.effects.edges import CAMERA_DISTANCE as EDGE_CAMERA
        from sashimono.engine.gpu.projection import CAMERA_DISTANCE

        assert EDGE_CAMERA == CAMERA_DISTANCE

    def test_a_collapsed_uv_keeps_the_board_as_the_extent(
        self, draw: Callable[[Project], np.ndarray], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """四隅が一直線に潰れた UV を 40 画素の板へ貼り、動かす → オフスクリーン描画 → 透明度の反転

        写しを作れない時に板の四隅と範囲の両方を捨てたので、後ろの透明度の反転が画面全体を
        板の中と見て、板の外を黒で不透明にした 板の外は白
        """
        collapsed = (
            "obj.drawpoly(-20, -20, 0, 20, -20, 0, 20, 20, 0, -20, 20, 0,"
            " 0, obj.h * 0.5, obj.w, obj.h * 0.5, obj.w, obj.h * 0.5, 0, obj.h * 0.5)"
        )
        image = _drawn_with(
            draw,
            monkeypatch,
            "潰れた UV",
            collapsed,
            registry.require(TRANSFORM_EFFECT_KIND).create(pos_x=10.0),
            registry.require(OFFSCREEN_KIND).create(),
            registry.require("flip").create(horizontal=False, alpha=True),
        )
        centre_y, centre_x = HEIGHT // 2, WIDTH // 2
        # 板（動いた後は 190〜230）の外は白
        assert image[centre_y, centre_x - 30, :3].min() > 250
        assert image[centre_y, centre_x + 45, :3].min() > 250
        assert image[20, 20, :3].min() > 250

    def test_an_effect_before_a_field_lua_skips_the_figure_it_draws_later(self) -> None:
        """欄の Lua A が描く → GPU の効果 → 欄の Lua L が図形を読み込んで描く の順で、効果は A の
        描画にだけ掛け、L の描画には掛けない

        保存した描画があると効果を後へ回し、どの描画にも掛けたので、並びで効果より後ろの
        L が描いた図形にも効果が掛かった
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog
        from sashimono.engine.render.scripts import ScriptStage

        baked: list[tuple[str, ...]] = []

        def apply(image: np.ndarray, effects: tuple[Effect, ...], *_args: Any) -> np.ndarray | None:
            baked.append(tuple(effect.kind for effect in effects))
            return image

        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64), apply_effects=apply)
        flip = registry.require("flip").create(horizontal=True)
        try:
            calls, failed, orders = stage._run(
                clip,
                (
                    _field("obj.draw()"),
                    flip,
                    _field('obj.load("figure", "四角形", 0xffffff, 10)\nobj.draw()'),
                ),
                _image(),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        assert not failed
        assert len(calls) == 2
        assert [effect.kind for effect in orders[0]] == ["flip"]
        assert [effect.kind for effect in orders[1]] == []
        # 今の絵（L が読み込む前の絵）には掛けた
        assert ("flip",) in baked


class TestReviewedFortieth:
    """PR #649 の 40 回目のレビュー"""

    def test_a_held_field_lua_does_not_run_and_is_reported(self) -> None:
        """欄の Lua を止めている作品（AI が開いた作品）は走らせず、止めた事を記録に出す
        AI の欄の Lua を許す設定を入れれば、作品の値より上で効いて走る

        走らせると、AI の欄の Lua を許していない人の所で、AI が選んだ作品の欄の Lua が
        画面の画素を読む 記録が無いと、なぜ描かれないのかが人にも AI にも分からない
        """
        from sashimono.compat.aviutl.catalog import ScriptCatalog, set_field_lua_allowed
        from sashimono.compat.aviutl.report import FIELD_LUA_HELD
        from sashimono.engine.render.scripts import ScriptStage

        clip = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=())
        stage = ScriptStage(ScriptCatalog(roots=()), screen=(64, 64))
        before = _recorded(FIELD_LUA_HELD)
        try:
            stage.set_field_lua_held(True)
            held, failed, _ = stage._run(
                clip, (_field("obj.ox = 50"),), _image(), frame=0, fps=30.0
            )
            set_field_lua_allowed(True)
            try:
                allowed, _, _ = stage._run(
                    clip, (_field("obj.ox = 50"),), _image(), frame=0, fps=30.0
                )
            finally:
                set_field_lua_allowed(False)
        finally:
            stage.close()
        assert [call.x for call in held] == [0]
        assert len(failed) == 1
        assert _recorded(FIELD_LUA_HELD) == before + 1
        assert [call.x for call in allowed] == [50]

    def test_an_old_project_keeps_its_hold_while_a_new_one_is_drawn(
        self, gl: OffscreenGLContext
    ) -> None:
        """止める値は作品が持つ 先読みの働き手がまだ描いている古い作品（AI が開いた作品）の
        コマは、新しい作品を描いた後も止めたまま描く（PR #649 の 41 回目のレビュー）

        プロセスの値で持つと、新しい作品で外した値を古い作品のコマが読み、許していない
        欄の Lua が画素を読む
        """
        figure = SHAPE.create(width=20.0, height=20.0, color=(1.0, 1.0, 1.0, 1.0))
        plain = _project(figure, ())
        lua = _project(figure, (_field("obj.ox = 100"),))
        held = replace(lua, field_lua_held=True)

        def render(renderer: FrameRenderer) -> np.ndarray:
            return np.asarray(renderer.render(0)).astype(int)

        old = FrameRenderer(held, context=gl)
        new = FrameRenderer(lua, context=gl)
        flat = FrameRenderer(plain, context=gl)
        try:
            unmoved = render(flat)
            first = render(old)
            moved = render(new)
            again = render(old)
        finally:
            for renderer in (old, new, flat):
                renderer.close()
        assert np.abs(moved - unmoved).max() > 100
        assert np.abs(first - unmoved).max() <= 1
        assert np.abs(again - unmoved).max() <= 1

    def test_the_export_child_gets_the_hold_and_the_allowance(self) -> None:
        """止める値は作品と一緒に子へ渡り、許す設定は子へ写す 写さないと、書き出しでだけ
        欄の Lua が走るか、許したのに止まる
        """
        import pickle

        from sashimono.compat.aviutl.catalog import field_lua_allowed, set_field_lua_allowed
        from sashimono.compat.aviutl.snapshot import ScriptSnapshot
        from sashimono.engine.encode.export_job import AviUtlRuntime

        held = replace(_project(None, ()), field_lua_held=True)
        assert pickle.loads(pickle.dumps(held)).field_lua_held
        set_field_lua_allowed(True)
        try:
            runtime = AviUtlRuntime.capture()
            snapshot = ScriptSnapshot({}, field_lua_allowed=field_lua_allowed())
        finally:
            set_field_lua_allowed(False)
        assert runtime.field_lua_allowed
        assert snapshot.field_lua_allowed
        try:
            runtime.apply()
            assert field_lua_allowed()
        finally:
            set_field_lua_allowed(False)

    def test_a_blur_after_offscreen_ignores_a_move_inside_the_closed_filter(
        self, gl: OffscreenGLContext
    ) -> None:
        """部分フィルタ → 動く変形 → オフスクリーン描画 → モーションブラー 部分フィルタは
        オフスクリーン描画で閉じるので、範囲の中だけの動きでは範囲の外の絵をぶらさない

        動きを数える計画がオフスクリーン描画で範囲を閉じなかったので、絵と交わらない範囲の
        中の動きを絵全体の動きに数え、絵までぶらした
        """
        region = registry.require("partial_filter").create(
            center_x=-1000.0, center_y=0.0, region_width=50, region_height=400
        )
        sliding = registry.require(TRANSFORM_EFFECT_KIND).create(
            pos_x=AnimatedValue(
                keyframes=(Keyframe(frame=0, value=0.0), Keyframe(frame=40, value=200.0))
            )
        )
        offscreen = registry.require(OFFSCREEN_KIND).create()
        blur = registry.require("motion_blur").create(shutter=4.0, samples=16)
        figure = SHAPE.create(width=60.0, height=60.0, color=(1.0, 1.0, 1.0, 1.0))

        def at_twenty(*effects: Effect) -> np.ndarray:
            renderer = FrameRenderer(_project(figure, effects), context=gl)
            try:
                return np.asarray(renderer.render(20)).astype(int)
            finally:
                renderer.close()

        sharp = at_twenty(region, sliding, offscreen)
        blurred = at_twenty(region, sliding, offscreen, blur)
        assert np.abs(sharp - blurred).max() <= 1
