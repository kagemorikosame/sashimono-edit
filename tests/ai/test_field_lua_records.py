"""AI へ返す作品の欄の Lua の記録は、1 枚描き直したその回の物だけ（PR #649 の 32 回目）

アプリの互換の記録は溜めた物で、どのシーン・どの中身・どのフレームで出たかを持たず、配布
スクリプトが持ち越した値から後で出た物も混ざる 画面で描いて溜まった記録が、描き直しで出ない
なら AI へは送らないことを、本物の描き手で確かめる
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from sashimono.ai.host import CompatReport
from sashimono.ai.operations import _get_compat_report
from sashimono.compat.aviutl import catalog as catalog_module
from sashimono.compat.aviutl.catalog import ScriptCatalog
from sashimono.compat.aviutl.report import global_report
from sashimono.core.model import Clip, Effect, Project, ProjectSettings, Track, TrackKind
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND
from sashimono.effects.sources import SHAPE
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer
from sashimono.engine.render.field_lua_probe import field_lua_records
from tests.ai.conftest import FakeHost


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


@pytest.fixture(autouse=True)
def fresh_report() -> Iterator[None]:
    # アプリで 1 つの記録を使うので、前の試験の記録を持ち込まない
    global_report.clear()
    yield
    global_report.clear()


def _field(source: str) -> Effect:
    return registry.require(SCRIPT_CONTROL_KIND).create(source=source)


def _project(*effects: Effect) -> Project:
    """``effects`` を積んだ四角が 1 つだけの作品"""
    project = Project.create(ProjectSettings(width=64, height=64, frame_rate=FrameRate(30)))
    square = Clip(timeline_start=0, duration=30, source=SHAPE.create(), effects=effects)
    track = Track(kind=TrackKind.VIDEO, clips=(square,))
    return project.with_timeline(project.timeline.__class__(rate=project.rate, tracks=(track,)))


def _screen(project: Project, gl: OffscreenGLContext, *frames: int) -> None:
    """画面の描き手と同じく、1 つの描き手で続けて描く 記録はアプリの記録へ溜まる"""
    renderer = FrameRenderer(project, context=gl)
    try:
        for frame in frames:
            renderer.render(frame)
    finally:
        renderer.close()


def _sent(host: FakeHost, view: Project, frame: int, gl: OffscreenGLContext) -> str:
    """絵を送ってよい人の所で AI へ返す互換性レポート（``view`` は人が見ている作品とシーン）"""
    host.compat = CompatReport.of(global_report, scripts=0, folders=())
    host.fresh_records = field_lua_records(view, frame, context=gl)
    host.frame = frame
    return json.dumps(_get_compat_report(host, {}), ensure_ascii=False)


def test_records_from_another_scene_at_the_same_frame_are_not_sent(
    host: FakeHost, gl: OffscreenGLContext
) -> None:
    """壊れると、メインで描いた同じフレームの番号の記録（そこの画素から作れる）を、シーンを
    開いて見ている人の確かめで送る 溜めた記録はどのシーンで出たかを持たないため"""
    main = _project(_field('debug_print("メインの画素 1010")'))
    _screen(main, gl, 0)
    scene = _project(_field('debug_print("シーンの画素 2020")'))
    sent = _sent(host, replace(main, timeline=scene.timeline), 0, gl)
    assert "シーンの画素 2020" in sent
    assert "メインの画素 1010" not in sent


def test_records_drawn_before_a_clip_was_removed_are_not_sent(
    host: FakeHost, gl: OffscreenGLContext
) -> None:
    """壊れると、欄の Lua を持つクリップを除いた後も、除く前に同じフレームで出た記録を今の作品の
    物として送る 溜めた記録は描き直しても置き換わらないため"""
    before = _project(_field('debug_print("除く前の画素 3030")'))
    _screen(before, gl, 0)
    after = _project()
    sent = _sent(host, after, 0, gl)
    assert "除く前の画素 3030" not in sent
    assert '"summary": "未対応の呼び出しはありません"' in sent


def test_a_value_carried_by_a_distributed_script_is_not_sent(
    host: FakeHost, gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """壊れると、配布スクリプトが先のフレームで欄の Lua から受け取った値を持ち越して後のフレームの
    診断に使った記録を、後のフレームの物として送る 先のフレームの画素から作れる"""
    catalog = ScriptCatalog(roots=(tmp_path,))
    keeper = catalog.add_text(
        "aviutl:試験/持ち越す.anm:0",
        'local v = obj.getoption("v")\n'
        "if v then KEPT = v end\n"
        'if KEPT then debug_print("持ち越し " .. KEPT .. " " .. obj.frame) end',
    )
    monkeypatch.setattr(catalog_module, "_catalog", catalog)
    project = _project(
        _field('if obj.frame == 0 then obj.setoption("v", "画素 4040") end'),
        Effect(kind=keeper.identifier, params={}),
    )
    _screen(project, gl, 0, 5)
    carried = [name for name, _ in global_report.records()[0] if "持ち越し 画素 4040 5" in name]
    # 画面の描き手では、先のフレームの値が後のフレームの記録に出ている（試験の前提）
    assert carried
    sent = _sent(host, project, 5, gl)
    assert "画素 4040" not in sent


def test_nothing_from_a_field_lua_is_sent_when_the_frame_cannot_be_drawn_again(
    host: FakeHost, gl: OffscreenGLContext, tmp_path: Path
) -> None:
    """壊れると、見つからない素材があって人が見ている絵と同じ絵を描き直せない時に、溜めた記録か
    違う絵から出た記録を、確かめた絵の物として送る"""
    from sashimono.core.model import MediaItem

    project = _project(_field('debug_print("画素 5050")'))
    _screen(project, gl, 0)
    lost = MediaItem(path=tmp_path / "無い.png")
    project = replace(project, media=(lost,))
    assert field_lua_records(project, 0, context=gl) is None
    sent = _sent(host, project, 0, gl)
    assert "画素 5050" not in sent


def test_the_drawn_again_frame_is_the_playhead_and_other_records_stay(host: FakeHost) -> None:
    """壊れると、描き直すフレームが人の見ているフレームとずれるか、欄の Lua でない記録（配布
    スクリプトの未実装の API）まで描き直しの 1 枚の物に替わって消える"""
    from sashimono.compat.aviutl.report import CompatibilityReport, field_lua_origin

    recorded = CompatibilityReport()
    recorded.note_missing("obj.getpixeldata")
    with field_lua_origin():
        recorded.note_missing("debug_print: 溜めた画素 6060")
    fresh = CompatibilityReport()
    with field_lua_origin():
        fresh.note_missing("debug_print: 描き直した画素 7070")
    host.compat = CompatReport.of(recorded, scripts=0, folders=())
    host.fresh_records = fresh.records()
    host.frame = 12
    sent = json.dumps(_get_compat_report(host, {}), ensure_ascii=False)
    assert host.redrawn == [12]
    assert '"obj.getpixeldata"' in sent
    assert "描き直した画素 7070" in sent
    assert "溜めた画素 6060" not in sent
    assert '"summary": "未実装 API 2 種"' in sent
