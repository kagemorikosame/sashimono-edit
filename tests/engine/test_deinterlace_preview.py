"""画質を落としたプレビューのインターレース解除が、書き出しを縮めた絵と同じになること（#655）

縮めた合成の 1 画素は画面の 2 行以上を混ぜた物で、残す行を後から選べない 壊れると、1/2 や 1/4 の
プレビューでは縞を混ぜた色が出て、書き出すと残した行の色になる（画面で決めた色と違う動画が出る）

素材は偶数の行と奇数の行で色を大きく変えてある 行を選べていなければ、どの場面も 2 を大きく越える
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from OpenGL import GL
from OpenGL.error import GLError

from sashimono.compat.aviutl import catalog as catalog_module
from sashimono.compat.aviutl.catalog import ScriptCatalog, set_script_catalog
from sashimono.core.commands import AddClip, AddMedia, AddScene, AddTrack, InScene, new_scene
from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND, with_fixed_items
from sashimono.core.model import (
    CAMERA_LAYERS,
    FILTER_KIND,
    GROUP_AS_ONE,
    GROUP_KIND,
    GROUP_LAYERS,
    AnimatedValue,
    Blending,
    Clip,
    Effect,
    GeneratedSource,
    MediaItem,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.region import PARTIAL_FILTER
from sashimono.effects.scenery import FLARE
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND
from sashimono.effects.sources import (
    CAMERA,
    FRAMEBUFFER,
    PREVIOUS_OBJECT,
    SHAPE,
    TRANSITION,
)
from sashimono.engine.decode import probe_media
from sashimono.engine.gpu import (
    Compositor,
    EffectProcessor,
    Framebuffer,
    GLContextError,
    OffscreenGLContext,
    Placement,
    Texture,
)
from sashimono.engine.render import FrameRenderer, RenderQuality
from sashimono.engine.render import renderer as renderer_module

#: 1/2 でも 1/4 でも割り切れる大きさ 割り切れないと、縮めた等倍の絵と升目がずれる
SETTINGS = ProjectSettings(width=320, height=176, frame_rate=FrameRate(30))

#: 等倍の書き出しを縮めた絵との差の上限（0..255 どの画素でも）
LIMIT = 2.0


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _gl_error(code: int) -> Exception:
    """GL の失敗を作る

    PyOpenGL の版によって :class:`GLError` に型が無く、直に呼ぶと古い版を入れる CI の mypy だけが
    落ちる 型の無い物として 1 か所で呼ぶ
    """
    make: Any = GLError
    error: Exception = make(code)
    return error


def _write(path: Path, pixels: np.ndarray) -> MediaItem:
    from PySide6.QtGui import QImage

    height, width = pixels.shape[:2]
    data = np.ascontiguousarray(pixels)
    image = QImage(data.tobytes(), width, height, width * 4, QImage.Format.Format_RGBA8888)
    assert image.save(str(path))
    return probe_media(path)


def _striped(height: int, width: int) -> np.ndarray:
    """偶数の行は橙、奇数の行は青い縞 横は 16 画素ごとに明るさが変わる（左右の位置も比べる）"""
    pixels = np.zeros((height, width, 4), dtype=np.uint8)
    pixels[0::2] = (230, 120, 20, 255)
    pixels[1::2] = (10, 60, 200, 255)
    dark = (np.arange(width) // 16) % 2 == 1
    pixels[:, dark, :3] //= 2
    return pixels


@pytest.fixture
def striped(tmp_path: Path) -> MediaItem:
    return _write(tmp_path / "縞.png", _striped(96, 160))


@pytest.fixture
def no_scripts() -> Iterator[None]:
    """手元のスクリプトの置き場を見ない 欄の Lua だけを走らせる

    終わったら前の一覧へ戻す 空のまま残すと、同じプロセスで後に走る、置き場の一覧を読む試験が
    スクリプトを見つけられない
    """
    saved = catalog_module._catalog
    set_script_catalog(ScriptCatalog(roots=()))
    yield
    if saved is None:
        # まだ誰も読んでいなかった 次に引いた所が置き場を走査する形へ戻す
        catalog_module._catalog = None
    else:
        set_script_catalog(saved)


def _deinterlace(field: str = "odd") -> Effect:
    return registry.require("deinterlace").create(field=field)


def _placed(clip: Clip, **values: float | str) -> Clip:
    clip = with_fixed_items(clip, picture=True)
    effects = []
    for effect in clip.effects:
        if effect.fixed and effect.kind == TRANSFORM_EFFECT_KIND:
            for name, value in values.items():
                effect = effect.with_param(
                    name, value if isinstance(value, str) else AnimatedValue(value)
                )
        effects.append(effect)
    return replace(clip, effects=tuple(effects))


def _picture(media: MediaItem, *effects: Effect, **placement: float | str) -> Clip:
    return _placed(
        Clip(timeline_start=0, duration=10, media_id=media.id, native_size=True, effects=effects),
        **placement,
    )


def _ground() -> Clip:
    """画面いっぱいの暗い緑 下の絵と混ざる所（不透明度・合成モード）も比べる

    加算しても白で切れない暗さにする 切れる所の縁は、縮めてから足すと、足して切ってから縮めた
    書き出しとわずかに違う（行を選ぶ効果の無いクリップの、画質を落としたプレビューも同じ）
    """
    source = SHAPE.create(width=320.0, height=176.0, color=(0.05, 0.09, 0.07, 1.0))
    return Clip(timeline_start=0, duration=10, source=source)


def _made(kind: str, *effects: Effect, **params: int | bool) -> Clip:
    source = GeneratedSource(kind=kind, params=dict(params))
    return Clip(timeline_start=0, duration=10, source=source, effects=effects)


def _project(
    media: MediaItem,
    *clips: Clip,
    scene: tuple[Clip, ...] = (),
    settings: ProjectSettings = SETTINGS,
) -> Project:
    """``clips`` を下から 1 本ずつのトラックに置いた作品 ``scene`` は入れ子のシーンの中身で、
    ``scene_id="中"`` のクリップが指す"""
    project = AddMedia(media).apply(Project.create(settings))
    scene_id = None
    if scene:
        inner = new_scene(project, "中")
        scene_id = inner.id
        project = AddScene(inner).apply(project)
        for clip in scene:
            track = Track(kind=TrackKind.VIDEO)
            project = InScene(inner.id, AddTrack(track)).apply(project)
            project = InScene(inner.id, AddClip(track.id, clip)).apply(project)
    for clip in clips:
        if clip.scene_id == "中":
            clip = replace(clip, scene_id=scene_id)
        track = Track(kind=TrackKind.VIDEO)
        project = AddClip(track.id, clip).apply(AddTrack(track).apply(project))
    return project


def _render(
    project: Project, context: OffscreenGLContext, divisor: int = 1, frame: int = 0
) -> np.ndarray:
    renderer = FrameRenderer(project, context=context, quality=RenderQuality(divisor))
    try:
        image: np.ndarray = renderer.render(frame)[..., :3].astype(np.float32)
        return image
    finally:
        renderer.close()


def _shrunk(image: np.ndarray, divisor: int, *, linear: bool = False) -> np.ndarray:
    """等倍の絵を ``divisor`` 画素四方の平均で縮める ``linear`` は光の量に直して平均する"""
    values = image / 255.0
    if linear:
        values = np.where(values <= 0.04045, values / 12.92, ((values + 0.055) / 1.055) ** 2.4)
    height, width = image.shape[0] // divisor, image.shape[1] // divisor
    mean: np.ndarray = values.reshape(height, divisor, width, divisor, -1).mean(axis=(1, 3))
    if linear:
        mean = np.where(mean <= 0.0031308, mean * 12.92, 1.055 * mean ** (1 / 2.4) - 0.055)
    shrunk: np.ndarray = mean * 255.0
    return shrunk


def _scene_clip(*effects: Effect) -> Clip:
    return Clip(timeline_start=0, duration=10, scene_id="中", effects=effects)  # type: ignore[arg-type]


def _region() -> Effect:
    """部分フィルタ 後ろの解除が、この範囲の中だけに効く"""
    return registry.require(PARTIAL_FILTER).create(region_width=96.0, region_height=48.0)


def _camera(layers: int, *effects: Effect) -> Clip:
    source = CAMERA.create().with_param(CAMERA_LAYERS, layers)
    return Clip(timeline_start=0, duration=10, source=source, effects=effects)


def _previous(*effects: Effect) -> Clip:
    return _placed(
        Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create(), effects=effects)
    )


def _pasted(media: MediaItem) -> Clip:
    """白い四角へ画像合成で縞を貼ってから解除する"""
    paste = registry.require("image_blend").create(image_file=str(media.path))
    source = SHAPE.create(width=160.0, height=96.0, color=(1.0, 1.0, 1.0, 1.0))
    return Clip(timeline_start=0, duration=10, source=source, effects=(paste, _deinterlace()))


def _lua(code: str) -> Effect:
    return registry.require(SCRIPT_CONTROL_KIND).create(source=code)


#: 効果の掛かる道ごとの作品 左の名前は落ちたときに、どの道かが分かるように付ける
SCENES: dict[str, Callable[[MediaItem], Project]] = {
    "奇数の行": lambda m: _project(m, _picture(m, _deinterlace("odd"))),
    "偶数の行": lambda m: _project(m, _picture(m, _deinterlace("even"))),
    "二重化": lambda m: _project(m, _picture(m, _deinterlace("double"))),
    "動かして縮めた": lambda m: _project(
        m, _ground(), _picture(m, _deinterlace(), pos_x=24.0, pos_y=-16.0, scale=50.0)
    ),
    "変形の後": lambda m: _project(
        m, _picture(m, registry.require("transform").create(pos_y=3.0), _deinterlace())
    ),
    "画面からはみ出す": lambda m: _project(m, _picture(m, _deinterlace(), scale=300.0)),
    "半透明": lambda m: _project(
        m, _ground(), replace(_picture(m, _deinterlace()), opacity=AnimatedValue(0.4))
    ),
    "加算": lambda m: _project(
        m, _ground(), replace(_picture(m, _deinterlace()), blend_mode="add")
    ),
    "下の形で切り抜く": lambda m: _project(
        m, _ground(), replace(_picture(m, _deinterlace()), clip_to_below=True)
    ),
    "切り抜く形": lambda m: _project(
        m,
        _picture(m, _deinterlace()),
        replace(_ground(), clip_to_below=True, opacity=AnimatedValue(0.5)),
    ),
    "部分フィルタ": lambda m: _project(m, _picture(m, _region(), _deinterlace())),
    "画像合成の後": lambda m: _project(m, _ground(), _pasted(m)),
    "グループ制御": lambda m: _project(
        m, _placed(_made(GROUP_KIND, _deinterlace(), **{GROUP_LAYERS: 1}), pos_x=16.0), _picture(m)
    ),
    "1 枚にまとめるグループ制御": lambda m: _project(
        m,
        _ground(),
        _made(GROUP_KIND, _deinterlace(), **{GROUP_LAYERS: 1, GROUP_AS_ONE: True}),
        _picture(m),
    ),
    "フィルタ": lambda m: _project(m, _ground(), _picture(m), _made(FILTER_KIND, _deinterlace())),
    "グループ制御が受け持つフレームバッファ": lambda m: _project(
        m,
        _picture(m),
        _made(GROUP_KIND, _deinterlace(), **{GROUP_LAYERS: 1}),
        _placed(Clip(timeline_start=0, duration=10, source=FRAMEBUFFER.create())),
    ),
    "フレームバッファ": lambda m: _project(
        m,
        _picture(m),
        Clip(timeline_start=0, duration=10, source=FRAMEBUFFER.create(), effects=(_deinterlace(),)),
    ),
    "下に何も無い直前オブジェクト": lambda m: _project(
        m, _previous(), _picture(m), _made(FILTER_KIND, _deinterlace())
    ),
    "直前オブジェクト": lambda m: _project(m, _picture(m), _previous(_deinterlace())),
    "解除した物を写す直前オブジェクト": lambda m: _project(
        m, _picture(m, _deinterlace()), _previous()
    ),
    "シーンに掛ける": lambda m: _project(m, _scene_clip(_deinterlace()), scene=(_picture(m),)),
    "シーンの中": lambda m: _project(m, _scene_clip(), scene=(_picture(m, _deinterlace()),)),
    "カメラ制御の中": lambda m: _project(m, _camera(1), _picture(m, _deinterlace())),
    "カメラ制御に掛ける": lambda m: _project(m, _camera(1, _deinterlace()), _picture(m)),
    "場面切り替え": lambda m: _project(
        m,
        _picture(m),
        Clip(
            timeline_start=0,
            duration=10,
            source=TRANSITION.create(style="switch"),
            after_effects=(_deinterlace(),),
        ),
    ),
    "スクリプトと一緒": lambda m: _project(
        m, _ground(), _picture(m, _lua("obj.ox = 16"), _deinterlace())
    ),
    "スクリプトが頼む": lambda m: _project(
        m, _ground(), _picture(m, _lua('obj.effect("インターレース解除")'))
    ),
    "スクリプトを積んだシーン": lambda m: _project(
        m, _scene_clip(_lua("obj.ox = 16"), _deinterlace()), scene=(_picture(m),)
    ),
}


@pytest.mark.parametrize("divisor", (2, 4))
@pytest.mark.parametrize("name", SCENES)
def test_the_preview_is_the_export_shrunk(
    gl_context: OffscreenGLContext,
    striped: MediaItem,
    no_scripts: None,
    name: str,
    divisor: int,
) -> None:
    # 使う人に起きる事 行を選べない道が 1 つでも残ると、その置き方だけプレビューで縞の色が
    # 混ざり、画面で見て決めた色と違う動画が書き出される
    project = SCENES[name](striped)
    # 場面切り替えは真ん中を過ぎると後の場面だけになる ほかの場面はどのコマも同じ絵
    full = _render(project, gl_context, frame=8)
    light = _render(project, gl_context, divisor, frame=8)
    shrunk = _shrunk(full, divisor)
    assert light.shape == shrunk.shape
    assert full.max() > 50
    worst = float(np.abs(light - shrunk).max())
    assert worst <= LIMIT, f"{name} 1/{divisor}: {worst}"


def test_the_linear_blending_is_shrunk_as_light(
    gl_context: OffscreenGLContext, striped: MediaItem
) -> None:
    # 光の量で重ねる作品（前の版で作った物）は、ほかの絵と同じく光の量で縮める 符号化した値で
    # 縮めると、その作品だけ明るい所と暗い所の境が暗く沈む
    settings = replace(SETTINGS, blending=Blending.LINEAR)
    project = _project(striped, _picture(striped, _deinterlace()), settings=settings)
    shrunk = _shrunk(_render(project, gl_context), 2, linear=True)
    assert np.abs(_render(project, gl_context, 2) - shrunk).max() <= LIMIT


def test_a_picture_in_the_camera_keeps_its_pivot(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 左を切った絵をカメラの中で回す 支点は切る前の絵の真ん中 画面の画素で覚えた入れ物を合成の
    # 画素へ直さないと、解除を足しただけで、プレビューの絵が離れた所を中心に回って飛ぶ
    pixels = np.full((64, 96, 4), 255, dtype=np.uint8)
    pixels[..., :3] = (200, 90, 40)
    flat = _write(tmp_path / "一色.png", pixels)
    crop = registry.require("crop").create(left=48.0)
    turned: dict[str, float | str] = {"rotation": 180.0, "pivot_h": "center", "pivot_v": "middle"}
    plain = _picture(flat, crop, **turned)
    cleaned = _picture(flat, _deinterlace(), crop, **turned)
    expected, drawn = (
        _render(_project(flat, _camera(1), clip), gl_context, 2) for clip in (plain, cleaned)
    )
    assert expected.max() > 100
    assert np.abs(expected - drawn).max() <= LIMIT


def test_a_colour_over_white_still_shines_through(gl_context: OffscreenGLContext) -> None:
    # 色ずれの光る組は 1 を越える色を下の絵へ足す 画面の大きさの空の画面へ置く所で止めると、
    # 解除を足しただけで、半透明に重ねた光が暗く沈む
    source = SHAPE.create(width=160.0, height=96.0, color=(0.9, 0.9, 0.9, 1.0))
    shift = registry.require("color_shift").create(shift=16.0, manner="aviutl", pair="rg_b")
    clip = Clip(timeline_start=0, duration=10, source=source, effects=(shift,))
    cleaned = replace(clip, effects=(_deinterlace(), shift))
    ground = replace(_ground(), source=SHAPE.create(width=320.0, height=176.0, color=(0.4,) * 4))
    project = Project.create(SETTINGS)
    pictures = []
    for top in (clip, cleaned):
        made = project
        for placed in (ground, top):
            track = Track(kind=TrackKind.VIDEO)
            made = AddClip(track.id, placed).apply(AddTrack(track).apply(made))
        pictures.append(_render(made, gl_context, 2))
    assert np.abs(pictures[0] - pictures[1]).max() <= LIMIT


def test_a_faint_light_stays_faint(gl_context: OffscreenGLContext) -> None:
    # 光は不透明度を描くエフェクトの中に持つ 画面の大きさで描く所でそれまで 1 へ戻すと、薄くした
    # 光がプレビューでだけ元の明るさで光る
    source = FLARE.create(manner="aviutl")
    drawn = []
    for strength in (1.0, 0.3):
        light = Clip(
            timeline_start=0,
            duration=10,
            source=source,
            effects=(_deinterlace(),),
            opacity=AnimatedValue(strength),
        )
        track = Track(kind=TrackKind.VIDEO)
        project = AddClip(track.id, light).apply(AddTrack(track).apply(Project.create(SETTINGS)))
        full = _shrunk(_render(project, gl_context), 2)
        drawn.append(_render(project, gl_context, 2))
        assert np.abs(drawn[-1] - full).max() <= LIMIT
    assert drawn[0].max() > drawn[1].max() + 50


def test_detail_finer_than_a_preview_pixel_is_averaged(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 1 画素ごとの白黒の縦線は、縮めると灰色になる 近くの 2 画素だけを補って読むと、1/4 では線を
    # 読み飛ばし、プレビューだけに書き出しに無い縞（モアレ）が出る
    pixels = np.zeros((96, 160, 4), dtype=np.uint8)
    pixels[:, ::4, :3] = 255
    pixels[..., 3] = 255
    media = _write(tmp_path / "細い縦線.png", pixels)
    project = _project(media, _picture(media, _deinterlace()))
    for divisor in (2, 4):
        shrunk = _shrunk(_render(project, gl_context), divisor)
        assert np.abs(_render(project, gl_context, divisor) - shrunk).max() <= LIMIT


@pytest.mark.parametrize("size", ((321, 177), (1366, 768)))
def test_full_size_drawing_is_entered_once_per_clip(
    gl_context: OffscreenGLContext,
    striped: MediaItem,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
) -> None:
    # 中へ入った後も縮めた合成だと見ると、同じクリップを止まるまで描き直し、プレビューが
    # RecursionError で消える 画質の分母で割り切れない大きさでも 1 回で済むこと
    scales: list[tuple[float, float]] = []
    real = FrameRenderer._try_full_size

    def watched(self: FrameRenderer, draw: Callable[[], None]) -> Compositor | None:
        def seen() -> None:
            scales.append(self._scale)
            draw()

        return real(self, seen)

    monkeypatch.setattr(FrameRenderer, "_try_full_size", watched)
    settings = replace(SETTINGS, width=size[0], height=size[1])
    for divisor in (2, 4):
        scales.clear()
        _render(
            _project(striped, _picture(striped, _deinterlace()), settings=settings),
            gl_context,
            divisor,
        )
        assert scales == [(1.0, 1.0)]


@pytest.mark.parametrize(
    ("name", "allowed"),
    [
        (name, allowed)
        for name, most in (
            # 1 本だけを描く物は 6 枚で足りるので、尽きる所までにする
            ("奇数の行", 4),
            ("スクリプトと一緒", 4),
            ("フィルタ", 6),
            ("1 枚にまとめるグループ制御", 6),
            ("直前オブジェクト", 6),
            ("下に何も無い直前オブジェクト", 6),
        )
        for allowed in range(0, most + 1, 2)
    ],
)
def test_a_full_gpu_still_shows_the_preview(
    gl_context: OffscreenGLContext,
    striped: MediaItem,
    no_scripts: None,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    allowed: int,
) -> None:
    # 画面の大きさのバッファが取れない GPU では、解除を掛けずに今まで通り映す 投げると、画質を
    # 落として動いていた作品が、解除を 1 つ足しただけで何も映らなくなる
    # ``allowed`` は取れる枚数 合成先・効果の係・途中で足す層のどこで尽きても同じ
    # 作りかけたバッファを残すと、試し直すたびに空きが減り、ほかの作品まで描けなくなる
    alive: set[int] = set()
    taken = 0
    real_build, real_release = Framebuffer._build, Framebuffer.release

    def build(self: Framebuffer) -> None:
        nonlocal taken
        if (self.width, self.height) == (320, 176):
            taken += 1
            if taken > allowed:
                raise _gl_error(GL.GL_OUT_OF_MEMORY)
        real_build(self)
        alive.add(id(self))

    def release(self: Framebuffer) -> None:
        alive.discard(id(self))
        real_release(self)

    project = SCENES[name](striped)
    plain = replace(
        project,
        timeline=replace(
            project.timeline,
            tracks=tuple(
                replace(
                    track,
                    clips=tuple(
                        replace(
                            clip,
                            effects=tuple(e for e in clip.effects if e.kind != "deinterlace"),
                        )
                        for clip in track.clips
                    ),
                )
                for track in project.timeline.tracks
            ),
        ),
    )
    expected = _render(plain, gl_context, 2)
    monkeypatch.setattr(Framebuffer, "_build", build)
    monkeypatch.setattr(Framebuffer, "release", release)
    monkeypatch.setattr(renderer_module, "_FULL_SIZE_IDLE", 2)
    renderer = FrameRenderer(project, context=gl_context, quality=RenderQuality(2))
    try:
        seen = renderer.render(0)[..., :3].astype(np.float32)
        assert taken > allowed, "枚数が足りてしまい、尽きたときの動きを見ていない"
        assert renderer._full_size is None
        assert np.abs(seen - expected).max() <= LIMIT
        kept = len(alive)
        tried = taken
        # 待つ間は試さない 毎コマ試すと再生が止まる
        renderer.render(0)
        assert taken == tried
        # 試し直しても、作りかけは残らない
        taken = 0
        for _ in range(3):
            renderer.render(0)
        assert taken > allowed
        assert len(alive) == kept
        # 空きが戻れば、解除の掛かった絵に戻る
        allowed = 10**6
        for _ in range(3):
            restored = renderer.render(0)[..., :3].astype(np.float32)
    finally:
        renderer.close()
    assert np.array_equal(restored, _render(project, gl_context, 2))
    assert not alive


def test_a_failed_effect_processor_releases_its_compositor(
    gl_context: OffscreenGLContext, striped: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 効果の係を作れないとき、先に作った合成先を放さないと、試し直すたびに GPU に 1 組ずつ残る
    renderer = FrameRenderer(
        _project(striped, _picture(striped, _deinterlace())),
        context=gl_context,
        quality=RenderQuality(2),
    )
    made: list[Compositor] = []
    released: list[Compositor] = []
    real_init, real_release = Compositor.__init__, Compositor.release

    def init(self: Compositor, width: int, height: int, *, encoded: bool = False) -> None:
        real_init(self, width, height, encoded=encoded)
        made.append(self)

    def release(self: Compositor) -> None:
        released.append(self)
        real_release(self)

    def failing(self: EffectProcessor, *_: object) -> None:
        raise _gl_error(GL.GL_OUT_OF_MEMORY)

    with monkeypatch.context() as patch:
        patch.setattr(Compositor, "__init__", init)
        patch.setattr(Compositor, "release", release)
        patch.setattr(EffectProcessor, "__init__", failing)
        renderer.render(0)
        assert made and made == released
    renderer.close()


def test_other_gl_errors_are_not_hidden(
    gl_context: OffscreenGLContext, striped: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    # メモリのほかの失敗まで素通しの絵で隠すと、描く側の誤りが「解除が効かない」としか見えない
    # 縮めた合成では失敗させない 両方で失敗させると、隠した後の描き直しが投げて見分けられない
    real = FrameRenderer._draw_clip

    def broken(self: FrameRenderer, *args: Any, **kwargs: Any) -> None:
        if self._scale == (1.0, 1.0):
            raise _gl_error(GL.GL_INVALID_OPERATION)
        real(self, *args, **kwargs)

    renderer = FrameRenderer(
        _project(striped, _picture(striped, _deinterlace())),
        context=gl_context,
        quality=RenderQuality(2),
    )
    monkeypatch.setattr(FrameRenderer, "_draw_clip", broken)
    try:
        with pytest.raises(GLError):
            renderer.render(0)
    finally:
        renderer.close()


def test_a_work_without_it_never_makes_the_full_size_stage(
    gl_context: OffscreenGLContext, striped: MediaItem
) -> None:
    # 解除を使わない作品まで画面の大きさの置き場を持つと、画質を落として軽くしたはずの
    # プレビューが、GPU のメモリと重さを等倍と同じだけ使う 切ってある解除も数えない
    off = replace(_deinterlace(), enabled=False)
    for clip in (_picture(striped), _picture(striped, off)):
        renderer = FrameRenderer(
            _project(striped, _ground(), clip), context=gl_context, quality=RenderQuality(2)
        )
        try:
            renderer.render(0)
            assert renderer._full_size is None
        finally:
            renderer.close()


def test_only_the_clip_that_picks_rows_is_drawn_at_full_size(
    gl_context: OffscreenGLContext, striped: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 解除を持つクリップが 1 本あるだけで全部を等倍で描くと、重ねた本数ぶんプレビューが重くなる
    drawn: list[tuple[bool, tuple[int, int]]] = []
    real = FrameRenderer._media_placement

    def watched(self: FrameRenderer, clip: Clip, texture: Texture) -> Placement:
        drawn.append((renderer_module._picks_rows(clip.effects), self.size))
        return real(self, clip, texture)

    monkeypatch.setattr(FrameRenderer, "_media_placement", watched)
    project = _project(striped, _picture(striped), _picture(striped, _deinterlace()))
    _render(project, gl_context, 2)
    assert drawn == [(False, (160, 88)), (True, (320, 176))]


def test_the_full_size_stage_is_released_when_it_rests(
    gl_context: OffscreenGLContext, striped: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 解除を外した後も持ち続けると、画質を落として空けた GPU のメモリが閉じるまで戻らない
    # 続けて使う間に放すと、毎コマ作り直して再生が止まる
    monkeypatch.setattr(renderer_module, "_FULL_SIZE_IDLE", 3)
    project = _project(striped, _picture(striped, _deinterlace()))
    renderer = FrameRenderer(project, context=gl_context, quality=RenderQuality(2))
    try:
        renderer.render(0)
        kept = renderer._full_size
        for frame in range(6):
            renderer.render(frame)
        assert kept is not None and renderer._full_size is kept
        renderer.set_project(_project(striped, _picture(striped)))
        for frame in range(4):
            renderer.render(frame)
        assert renderer._full_size is None
    finally:
        renderer.close()


def test_a_changed_resolution_and_blending_reach_the_full_size_stage(
    gl_context: OffscreenGLContext, striped: MediaItem
) -> None:
    # 作品の大きさか重ね方を変えた後に前の置き場を使い回すと、解除を持つクリップだけが前の
    # 大きさと明るさで出る 開き直した時の絵と同じになること
    project = _project(striped, _picture(striped, _deinterlace()))
    renderer = FrameRenderer(project, context=gl_context, quality=RenderQuality(2))
    try:
        renderer.render(0)
        for settings in (
            replace(SETTINGS, width=480, height=272),
            replace(SETTINGS, blending=Blending.LINEAR),
        ):
            changed = replace(project, settings=settings)
            renderer.set_project(changed)
            seen = renderer.render(0)[..., :3].astype(np.float32)
            assert np.array_equal(seen, _render(changed, gl_context, 2))
    finally:
        renderer.close()
