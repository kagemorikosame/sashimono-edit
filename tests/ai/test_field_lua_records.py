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


def test_drawing_again_does_not_become_the_preview_the_export_is_checked_against(
    gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、台本を読み直した後、人が新しい絵を見る前に AI が互換性レポートを読むと、描き直しで
    走らせた新しい本文がプレビューの記録になり、書き出しの照らしが人の見ていない台本を通す
    描き直しは人が見た絵ではない（PR #649 の 33 回目）"""
    from sashimono.compat.aviutl import snapshot as snapshot_module
    from sashimono.compat.aviutl.catalog import script_catalog, set_script_catalog

    kind = "aviutl:描き直しの照らし.anm2:0"
    monkeypatch.setattr(catalog_module, "_catalog", catalog_module._catalog)
    monkeypatch.setattr(registry, "_definitions", dict(registry._definitions))
    monkeypatch.setattr(snapshot_module, "_runs", {})
    monkeypatch.setattr(snapshot_module, "_stale_runs", {})
    catalog = ScriptCatalog(roots=())
    seen = catalog.add_text(kind, "obj.draw()\n")
    catalog.register_all()
    set_script_catalog(catalog)
    # 人がプレビューで前の本文を見た
    snapshot_module.note_run(kind, seen, snapshot_module.run_epoch())
    # 台本を読み直した 新しい本文はまだ誰も見ていない
    script_catalog().add_text(kind, 'debug_print("新しい本文")\nobj.alpha = 0.5\nobj.draw()\n')
    script_catalog().register_all()
    snapshot_module.forget_runs()
    assert snapshot_module.take_snapshot([kind]).differs_from_preview()
    # 欄の Lua の無いコマは描き直さないので、欄の Lua も積む
    project = _project(_field("obj.ox = 0"), Effect(kind=kind, params={}))
    records = field_lua_records(project, 0, context=gl)
    assert records is not None
    # 描き直しは新しい本文で走った（試験の前提）
    assert any("新しい本文" in name for name, _ in records[0])
    # それでも書き出しの基準は人が見た前の本文のまま 違いを断る
    assert snapshot_module.take_snapshot([kind]).differs_from_preview()


def test_drawing_again_does_not_take_an_idle_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """壊れると、描き直しが手の空いた手放せないランタイム（DLL の関数の表を残した物）を借り、
    前に描いた物から持ち越した値で描き直す"""
    from sashimono.compat.aviutl import runtime as runtime_module
    from sashimono.compat.aviutl.snapshot import probing

    idle = runtime_module.LuaScriptRuntime()
    monkeypatch.setattr(runtime_module, "_IDLE_RUNTIMES", [idle])
    with probing():
        fresh = runtime_module.acquire_runtime()
    assert fresh is not idle
    assert [idle] == runtime_module._IDLE_RUNTIMES
    assert runtime_module.acquire_runtime() is idle


def test_drawing_again_does_not_pile_up_runtimes_holding_a_dll(
    gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """壊れると、配布スクリプトが DLL のモジュールを読む作品で AI が診断を読むたびに、DLL を読んで
    手放せなくなったランタイムが 1 つずつ溜まり、プロセスが終わるまで返らない（Windows は DLL を
    外せない） 描き直しは DLL を読まず、読まなかった事を AI へ返す記録に残す
    （PR #649 の 34 回目）"""
    from sashimono.compat.aviutl import native
    from sashimono.compat.aviutl import runtime as runtime_module
    from sashimono.compat.aviutl.report import FIELD_LUA_PROBE_SKIPPED_DLL, FIELD_LUA_TAG

    (tmp_path / "板.mod2").write_bytes(b"MZ")
    calls: list[str] = []

    class Fake:
        names = ("scan",)
        path = tmp_path / "板.mod2"

        def call(self, name: str, args: list[object]) -> list[object]:
            calls.append(name)
            return [1]

    monkeypatch.setattr(native, "load", lambda path: Fake())
    # 試験ごとの一覧にする 読んだランタイムは手放せず、ほかの試験の物と混ざる
    monkeypatch.setattr(runtime_module, "_PINNED_RUNTIMES", [])
    monkeypatch.setattr(runtime_module, "_IDLE_RUNTIMES", [])
    native.set_enabled(True)
    catalog = ScriptCatalog(roots=(tmp_path,))
    entry = catalog.add_text("aviutl:試験/板読み.anm:0", 'obj.module("板").scan()\nobj.draw()')
    monkeypatch.setattr(catalog_module, "_catalog", catalog)
    project = _project(_field("obj.ox = 0"), Effect(kind=entry.identifier, params={}))
    sent = []
    for _ in range(3):
        records = field_lua_records(project, 0, context=gl)
        assert records is not None
        sent.append(records)
    assert runtime_module._PINNED_RUNTIMES == []
    assert calls == []
    mark = FIELD_LUA_TAG + FIELD_LUA_PROBE_SKIPPED_DLL.format(name="板")
    for missing, _, _ in sent:
        assert (mark, 1) in missing


def test_records_from_earlier_frames_drawn_for_an_afterimage_are_not_sent(
    gl: OffscreenGLContext,
) -> None:
    """壊れると、残像のために描き直しの中で前のコマを描いた時に欄の Lua が出した記録（前のコマの
    画素から作れる）を、再生ヘッドのコマの物として AI へ返す 外した事は件数だけ添える
    （PR #649 の 35 回目）"""
    from sashimono.compat.aviutl.report import FIELD_LUA_PROBE_ASIDE, FIELD_LUA_TAG

    trail = registry.require("after_image").create()
    project = _project(trail, _field('debug_print("コマ " .. obj.frame)'))
    records = field_lua_records(project, 5, context=gl)
    assert records is not None
    missing, _, _ = records
    printed = sorted(name for name, _ in missing if "コマ " in name)
    assert printed == [FIELD_LUA_TAG + "debug_print: コマ 5"]
    aside = dict(missing).get(FIELD_LUA_TAG + FIELD_LUA_PROBE_ASIDE, 0)
    # 残像は前のコマを描いた（試験の前提） 描いた数だけ外した
    assert aside > 0


def test_names_skipped_in_drawing_again_are_kept_once_without_scanning_them_all() -> None:
    """壊れると、汎用プラグインを全部探す設定で 2 万の名前を引く台本の描き直しが、読まずにおいた
    名前の重なりを毎回一覧の頭から見て、名前の比べだけで 2 億回になる 順と重なりの無さは保つ
    （PR #649 の 35 回目）"""
    from sashimono.compat.aviutl.snapshot import note_probe_skipped_dll, probing

    compared = [0]

    class Name(str):
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            compared[0] += 1
            return str.__eq__(self, other)

    names = [Name(f"無い{index}") for index in range(2000)]
    with probing() as skipped:
        for name in names:
            note_probe_skipped_dll(name)
        note_probe_skipped_dll(Name("無い0"))
    assert list(skipped.now) == names
    # 一覧を頭から見ると 2000 * 1999 / 2 回ほど比べる 集合や辞書なら重なった名前の分だけ
    assert compared[0] < 100


def test_a_dll_skipped_only_for_an_earlier_frame_is_not_marked_for_the_playhead(
    gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """壊れると、残像のために描いた前のコマでだけ読まずにおいた DLL を、再生ヘッドのコマで
    走らせていない物として AI へ返し、そのコマの絵に要らない DLL を探させる 外した件数には入る
    （PR #649 の 36 回目）"""
    from sashimono.compat.aviutl import native
    from sashimono.compat.aviutl import runtime as runtime_module
    from sashimono.compat.aviutl.report import (
        FIELD_LUA_PROBE_ASIDE,
        FIELD_LUA_PROBE_SKIPPED_DLL,
        FIELD_LUA_TAG,
    )

    (tmp_path / "板.mod2").write_bytes(b"MZ")
    monkeypatch.setattr(native, "load", lambda path: pytest.fail("描き直しで DLL を読んだ"))
    monkeypatch.setattr(runtime_module, "_PINNED_RUNTIMES", [])
    monkeypatch.setattr(runtime_module, "_IDLE_RUNTIMES", [])
    native.set_enabled(True)
    catalog = ScriptCatalog(roots=(tmp_path,))
    entry = catalog.add_text(
        "aviutl:試験/前だけ板.anm:0", 'if obj.frame < 5 then obj.module("板") end\nobj.draw()'
    )
    monkeypatch.setattr(catalog_module, "_catalog", catalog)
    trail = registry.require("after_image").create()
    project = _project(trail, _field("obj.ox = 0"), Effect(kind=entry.identifier, params={}))
    records = field_lua_records(project, 5, context=gl)
    assert records is not None
    missing = dict(records[0])
    assert FIELD_LUA_TAG + FIELD_LUA_PROBE_SKIPPED_DLL.format(name="板") not in missing
    assert missing.get(FIELD_LUA_TAG + FIELD_LUA_PROBE_ASIDE, 0) >= 1


def test_a_frame_without_a_field_lua_is_not_drawn_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """壊れると、欄の Lua の無い作品でも AI が互換性レポートを読むたびに画面のスレッドで 1 枚
    描き、重い作品では読むたびに手が止まる 返す欄の Lua の記録も無い（PR #649 の 36 回目）"""
    from sashimono.compat.aviutl.report import NO_RECORDS
    from sashimono.engine.render import field_lua_probe

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("欄の Lua の無いコマを描き直した")

    monkeypatch.setattr(field_lua_probe, "FrameRenderer", refuse)
    later = Clip(timeline_start=40, duration=10, source=SHAPE.create(), effects=(_field("x = 1"),))
    project = _project()
    track = Track(kind=TrackKind.VIDEO, clips=(later,))
    project = project.with_timeline(
        project.timeline.__class__(rate=project.rate, tracks=(*project.timeline.tracks, track))
    )
    assert field_lua_records(project, 5) == NO_RECORDS


def test_reading_the_report_again_for_the_same_frame_reuses_the_drawing(
    gl: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、同じ作品・シーン・コマ・台本の版で互換性レポートを続けて読むたびに描き直し、
    画面のスレッドが止まる 作品・コマ・台本の版のどれかが変われば描き直す（PR #649 の 36 回目）"""
    from sashimono.compat.aviutl import snapshot as snapshot_module
    from sashimono.engine.render import field_lua_probe

    drawn: list[int] = []

    class Counting(FrameRenderer):
        def render(self, frame: int, *, transparent: bool = False) -> object:  # type: ignore[override]
            drawn.append(frame)
            return super().render(frame, transparent=transparent)

    monkeypatch.setattr(field_lua_probe, "FrameRenderer", Counting)
    probes = field_lua_probe.FieldLuaProbes()
    project = _project(_field('debug_print("見た " .. obj.frame)'))
    first = probes.records(project, 3, source=project, scene=None, context=gl)
    again = probes.records(project, 3, source=project, scene=None, context=gl)
    assert first is again
    assert drawn == [3]
    probes.records(project, 4, source=project, scene=None, context=gl)
    edited = replace(project)
    probes.records(edited, 4, source=edited, scene=None, context=gl)
    snapshot_module.forget_runs()
    probes.records(edited, 4, source=edited, scene=None, context=gl)
    assert drawn == [3, 4, 4, 4]
