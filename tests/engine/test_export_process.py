"""書き出しを別のプロセスで走らせる（#453）

子を本当に起こして書き出させるのは 1 本だけ（GL と FFmpeg を子で読むので数秒かかる）
戻る道（子を起こせない・子で GL を作れない・子が落ちた）は、子を起こす所を差し替えて確かめる
"""

from __future__ import annotations

import pickle
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from sashimono.compat.aviutl import native, plugin
from sashimono.compat.aviutl import snapshot as snapshot_module
from sashimono.compat.aviutl.catalog import ScriptCatalog, script_catalog, set_script_catalog
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.aviutl.snapshot import ScriptSnapshot, note_run, take_snapshot
from sashimono.core import model_scope
from sashimono.core.commands import Document, insert_media
from sashimono.core.model import Effect, Project, ProjectSettings
from sashimono.core.timebase import FrameRate
from sashimono.effects.definition import registry
from sashimono.engine.decode import probe_media
from sashimono.engine.encode import ExportError, ExportSettings
from sashimono.engine.encode import export_job as job_module
from sashimono.engine.encode.export_job import (
    GL_UNAVAILABLE_MARK,
    AviUtlRuntime,
    ExportOutcome,
    export_anywhere,
)
from sashimono.engine.worker import (
    WorkerCrashedError,
    WorkerFailedError,
    WorkerUnavailableError,
)
from tests.media_fixtures import SampleMedia

pytestmark = pytest.mark.usefixtures("gpu")


@pytest.fixture
def project(sample_av: SampleMedia) -> Project:
    document = Document(
        Project.create(ProjectSettings(width=320, height=240, frame_rate=FrameRate(30)))
    )
    for command in insert_media(document.project, probe_media(sample_av.path)):
        document.execute(command)
    return document.project


def test_a_child_writes_the_file(project: Project, tmp_path: Path) -> None:
    """壊れると、設定で別のプロセスを選んだ書き出しが何も書かずに終わるか、進み具合が出ない"""
    seen: list[float] = []
    target = tmp_path / "out.mp4"
    written = export_anywhere(
        project, ExportSettings(path=target), separate_process=True, progress=seen.append
    )
    assert written == target and target.stat().st_size > 0
    assert seen and seen[-1] == pytest.approx(1.0)


def _fake_run(outcome: object, *, write: bytes | None = None) -> object:
    """子の代わり ``write`` を渡すと、子が書いたように渡された書き出し先へ書く"""

    def run(_job: object, options: dict[str, Any], **_kwargs: object) -> object:
        if write is not None:
            Path(options["settings"].path).write_bytes(write)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return run


@pytest.mark.parametrize(
    "failure",
    [
        WorkerUnavailableError("起こせない"),
        WorkerFailedError(f"RuntimeError: {GL_UNAVAILABLE_MARK}: 版が足りない"),
    ],
)
def test_it_falls_back_to_this_process(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """壊れると、子を起こせない機械や子で GL を作れない機械（リモート接続など）で書き出せない"""
    monkeypatch.setattr(job_module, "run_in_process", _fake_run(failure))
    target = tmp_path / "out.mp4"
    assert export_anywhere(project, ExportSettings(path=target), separate_process=True) == target
    assert target.stat().st_size > 0


@pytest.mark.parametrize(
    "failure", [WorkerCrashedError("落ちた"), None], ids=["crashed", "stopped"]
)
def test_nothing_is_left_beside_the_target(
    project: Project,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | None,
) -> None:
    """壊れると、子が落ちたか猶予を過ぎて止めたとき、書きかけの仮のファイルが書き出し先に残る

    子は親が決めた仮のファイルへ直に書く（子の中でもう 1 つ作らない PR #547 の指摘）
    """
    target = tmp_path / "x.mp4"
    target.write_bytes(b"before")
    monkeypatch.setattr(job_module, "run_in_process", _fake_run(failure, write=b"half"))
    with pytest.raises(ExportError):
        export_anywhere(project, ExportSettings(path=target), separate_process=True)
    assert target.read_bytes() == b"before"
    assert sorted(item.name for item in tmp_path.iterdir()) == ["x.mp4"]


def test_a_cancel_after_the_child_finished_keeps_the_previous_file(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、子が書き終えた後に押した中止を見ずに、前のファイルを置き換える"""
    target = tmp_path / "x.mp4"
    target.write_bytes(b"before")
    done = ExportOutcome(path="", notes=())
    monkeypatch.setattr(job_module, "run_in_process", _fake_run(done, write=b"after"))
    with pytest.raises(ExportError, match="中止"):
        export_anywhere(
            project,
            ExportSettings(path=target),
            separate_process=True,
            should_cancel=lambda: True,
        )
    assert target.read_bytes() == b"before"
    assert sorted(item.name for item in tmp_path.iterdir()) == ["x.mp4"]


def test_an_export_error_in_the_child_reads_as_is(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、書き出しの失敗の文の頭に型の名前が付いて利用者に出るか、スレッドで書き直して倍待たせる"""
    monkeypatch.setattr(
        job_module, "run_in_process", _fake_run(WorkerFailedError("ExportError: 書けない"))
    )
    called: list[object] = []
    monkeypatch.setattr(job_module, "export_project", lambda *a, **k: called.append(a))
    with pytest.raises(ExportError, match=r"^書けない$"):
        export_anywhere(project, ExportSettings(path=tmp_path / "x.mp4"), separate_process=True)
    assert called == []


def test_a_crash_is_not_retried_here(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、素材のせいで子が落ちたとき、同じ素材をアプリの中で読み直してアプリごと落ちる"""
    monkeypatch.setattr(job_module, "run_in_process", _fake_run(WorkerCrashedError("落ちた")))
    called: list[object] = []
    monkeypatch.setattr(job_module, "export_project", lambda *a, **k: called.append(a))
    with pytest.raises(ExportError, match="落ちた"):
        export_anywhere(project, ExportSettings(path=tmp_path / "x.mp4"), separate_process=True)
    assert called == []


def test_notes_from_the_child_reach_the_caller(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、子が別のエンコーダで書き直したことが利用者に伝わらない（#365）"""
    monkeypatch.setattr(
        job_module,
        "run_in_process",
        _fake_run(ExportOutcome(path="", notes=("CPU で書いた",)), write=b"done"),
    )
    notes: list[str] = []
    export_anywhere(
        project, ExportSettings(path=tmp_path / "x.mp4"), separate_process=True, notice=notes.append
    )
    assert notes == ["CPU で書いた"]


def test_cancelling_in_the_child_reads_as_cancelled(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、取り消した書き出しが「書き出しました」と出て、無いファイルを指す"""
    monkeypatch.setattr(job_module, "run_in_process", _fake_run(None))
    with pytest.raises(ExportError, match="中止"):
        export_anywhere(project, ExportSettings(path=tmp_path / "x.mp4"), separate_process=True)


@pytest.mark.parametrize(
    "result",
    [WorkerCrashedError("落ちた"), None],
    ids=["落ちた子", "止めた子"],
)
def test_a_child_that_did_not_finish_leaves_the_target_as_it_was(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: object
) -> None:
    """壊れると、子が落ちた・猶予を過ぎて止めたとき、途中で切れた動画が残るか、前からあった
    ファイルまで消える"""
    target = tmp_path / "x.mp4"
    target.write_bytes(b"before")
    monkeypatch.setattr(job_module, "run_in_process", _fake_run(result, write=b"half"))
    with pytest.raises(ExportError):
        export_anywhere(project, ExportSettings(path=target), separate_process=True)
    assert target.read_bytes() == b"before"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["x.mp4"]


def test_a_finished_child_replaces_the_target(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、子が書き終えても書き出し先が前のままか、仮のファイルが横に残る"""
    target = tmp_path / "x.mp4"
    target.write_bytes(b"before")
    monkeypatch.setattr(
        job_module, "run_in_process", _fake_run(ExportOutcome(path="", notes=()), write=b"new")
    )
    assert export_anywhere(project, ExportSettings(path=target), separate_process=True) == target
    assert target.read_bytes() == b"new"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["x.mp4"]


def _child_records() -> CompatibilityReport:
    """子の中で溜まった記録の代わり"""
    child = CompatibilityReport()
    child.note_missing("obj.getpixeldata")
    child.note_control("<#zz>")
    child.note_failure("ぼかし.anm", "壊れた")
    return child


@pytest.mark.parametrize(
    "outcome",
    [
        ExportOutcome(path="", notes=()),
        ExportOutcome(path="", notes=(), error="書けない"),
        ExportOutcome(path="", notes=(), cancelled=True),
    ],
    ids=["書けた", "失敗した", "取り消した"],
)
def test_compat_records_from_the_child_reach_this_process(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: ExportOutcome
) -> None:
    """壊れると、別のプロセスで書き出したときに AviUtl スクリプトの未対応 API や失敗が子と一緒に
    消え、書き出しで効果が素通しになった訳を互換性の一覧から辿れない"""
    parent = CompatibilityReport()
    parent.note_missing("obj.getpixeldata")
    monkeypatch.setattr(job_module, "global_report", parent)
    sent = ExportOutcome(
        path=outcome.path,
        notes=outcome.notes,
        records=_child_records().records(),
        error=outcome.error,
        cancelled=outcome.cancelled,
    )
    monkeypatch.setattr(job_module, "run_in_process", _fake_run(sent, write=b"done"))
    settings = ExportSettings(path=tmp_path / "x.mp4")
    if outcome.error is None and not outcome.cancelled:
        export_anywhere(project, settings, separate_process=True)
    else:
        with pytest.raises(ExportError, match="書けない" if outcome.error else "中止"):
            export_anywhere(project, settings, separate_process=True)
    missing, controls, failures = parent.records()
    assert missing == (("obj.getpixeldata", 2),)
    assert controls == (("<#zz>", 1),)
    assert failures == (("ぼかし.anm", "壊れた"),)


@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (ExportError("書けない"), "書けない"),
        (ValueError("妙な値"), "ValueError: 妙な値"),
    ],
)
def test_the_child_returns_a_failure_with_its_records(
    project: Project,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    reason: str,
) -> None:
    """壊れると、子で書き出しが失敗したときに例外だけが管を渡り、互換性の記録が子と一緒に消える
    失敗の文の形（書き出しの失敗はそのまま・ほかは ``型: 文``）が変わると、利用者に出る文が変わる"""
    child = _child_records()
    monkeypatch.setattr(job_module, "global_report", child)

    def fail(*_args: object, **_kwargs: object) -> Path:
        raise raised

    monkeypatch.setattr(job_module, "write_export", fail)
    outcome = job_module.export_job(
        progress=lambda _value: None,
        should_cancel=lambda: False,
        project=project,
        settings=ExportSettings(path=tmp_path / "x.mp4"),
        runtime=AviUtlRuntime.capture(),
    )
    assert outcome is not None
    assert outcome.error == reason and not outcome.cancelled
    assert outcome.records == child.records()


def test_the_child_returns_a_cancel_with_its_records(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、取り消した書き出しが失敗として画面に出るか、取り消すまでの記録が消える"""
    child = _child_records()
    monkeypatch.setattr(job_module, "global_report", child)

    def cancelled(*_args: object, **_kwargs: object) -> Path:
        raise ExportError("書き出しを中止した")

    monkeypatch.setattr(job_module, "write_export", cancelled)
    outcome = job_module.export_job(
        progress=lambda _value: None,
        should_cancel=lambda: True,
        project=project,
        settings=ExportSettings(path=tmp_path / "x.mp4"),
        runtime=AviUtlRuntime.capture(),
    )
    assert outcome is not None
    assert outcome.cancelled and outcome.error is None
    assert outcome.records == child.records()


@pytest.fixture
def runtime_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """プロセスごとの設定を試験の後で戻す（ほかの試験へ持ち越さない）"""
    monkeypatch.setattr(native, "_enabled", native.enabled())
    monkeypatch.setattr(plugin, "_scan_all", plugin.scan_all())
    # 外の AI のモデルの範囲を返す物は、同じプロセスで先に走った画面やコマンドラインの試験が
    # 置いたままのことがある 置いていない形（空の範囲）から始める
    monkeypatch.setattr(model_scope, "_source", None)


@pytest.mark.usefixtures("runtime_restored")
@pytest.mark.parametrize(
    "runtime",
    [AviUtlRuntime(native_modules=False, all_plugins=True), AviUtlRuntime(True, False)],
    ids=["DLL を切り全部探す", "既定"],
)
def test_the_child_gets_the_aviutl_settings_of_this_process(
    project: Project,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runtime: AviUtlRuntime,
) -> None:
    """壊れると、本人が DLL を読むのを切っていても、別のプロセスの書き出しでは読んで走らせる
    子は spawn で起こすので、渡さないとプロセスごとの値が既定へ戻る"""
    native.set_enabled(runtime.native_modules)
    plugin.set_scan_all(runtime.all_plugins)
    sent: list[AviUtlRuntime] = []

    def run(_job: object, options: dict[str, Any], **_kwargs: object) -> object:
        sent.append(options["runtime"])
        Path(options["settings"].path).write_bytes(b"done")
        return ExportOutcome(path="", notes=())

    monkeypatch.setattr(job_module, "run_in_process", run)
    export_anywhere(project, ExportSettings(path=tmp_path / "x.mp4"), separate_process=True)
    # 台本の写しは別の試験で見る（test_the_child_gets_the_snapshot_itself） モデルの写しは
    # 外の AI のモデルを使わない作品なので空（中身は test_model_access の書き出しの子の試験で見る）
    assert [replace(each, scripts=None) for each in sent] == [replace(runtime, models=())]


@pytest.mark.usefixtures("runtime_restored")
def test_the_child_applies_the_settings_before_drawing(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、子が親の設定を受け取っても既定のまま描き、切った DLL を読む"""
    native.set_enabled(True)
    plugin.set_scan_all(False)
    seen: list[tuple[bool, bool]] = []

    def draw(*_args: object, **_kwargs: object) -> Path:
        seen.append((native.enabled(), plugin.scan_all()))
        return tmp_path / "x.mp4"

    monkeypatch.setattr(job_module, "write_export", draw)
    job_module.export_job(
        progress=lambda _value: None,
        should_cancel=lambda: False,
        project=project,
        settings=ExportSettings(path=tmp_path / "x.mp4"),
        runtime=AviUtlRuntime(native_modules=False, all_plugins=True),
    )
    assert seen == [(False, True)]


#: 子が同じ台本を読んだかを比べる試験の台本
SCRIPT_KIND = "aviutl:比べる.anm2:0"


@pytest.fixture
def scripts_restored(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """共有の台本の一覧と本体の設定を試験の後で戻す"""
    from sashimono.compat.aviutl import catalog as catalog_module

    monkeypatch.setattr(catalog_module, "_catalog", catalog_module._catalog)
    monkeypatch.setattr(catalog_module, "_builtin_folder", catalog_module._builtin_folder)
    monkeypatch.setattr(catalog_module, "_builtin_enabled", catalog_module._builtin_enabled)
    monkeypatch.setattr(catalog_module, "_user_shaders", catalog_module._user_shaders)
    yield
    registry.unregister(SCRIPT_KIND)


def _use_script(text: str) -> None:
    catalog = ScriptCatalog(roots=())
    catalog.add_text(SCRIPT_KIND, text)
    set_script_catalog(catalog)


def _with_script(project: Project) -> Project:
    track = project.timeline.tracks[0]
    clip = replace(track.clips[0], effects=(Effect(kind=SCRIPT_KIND, params={}),))
    tracks = (replace(track, clips=(clip, *track.clips[1:])), *project.timeline.tracks[1:])
    return project.with_timeline(replace(project.timeline, tracks=tracks))


def _sending(monkeypatch: pytest.MonkeyPatch) -> list[AviUtlRuntime]:
    """子を起こす代わりに、子へ渡す値を覚えて書き上げたことにする"""
    sent: list[AviUtlRuntime] = []

    def run(_job: object, options: dict[str, Any], **_kwargs: object) -> object:
        sent.append(options["runtime"])
        Path(options["settings"].path).write_bytes(b"done")
        return ExportOutcome(path="", notes=())

    monkeypatch.setattr(job_module, "run_in_process", run)
    return sent


@pytest.mark.usefixtures("runtime_restored", "scripts_restored")
def test_the_child_gets_the_snapshot_itself(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、子が自分の一覧とファイルから台本を読み直し、親が確かめた物と別の本文で描く"""
    _use_script("obj.draw()\n")
    sent = _sending(monkeypatch)
    export_anywhere(
        _with_script(project), ExportSettings(path=tmp_path / "x.mp4"), separate_process=True
    )
    (runtime,) = sent
    assert isinstance(runtime.scripts, ScriptSnapshot)
    # 子へはバイト列にして渡る 戻した写しが同じ本文を持つ
    copied = pickle.loads(pickle.dumps(runtime))
    entry = copied.scripts.get(SCRIPT_KIND)
    assert entry is not None and entry.source.strip() == "obj.draw()"


def _job(project: Project, target: Path, runtime: AviUtlRuntime) -> None:
    job_module.export_job(
        progress=lambda _value: None,
        should_cancel=lambda: False,
        project=project,
        settings=ExportSettings(path=target),
        runtime=runtime,
    )


@pytest.mark.usefixtures("runtime_restored", "scripts_restored")
def test_the_child_draws_from_the_parents_snapshot(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、親が写しを取った後に台本が書き換わると、子が新しい本文で描く"""
    _use_script("obj.draw()\n")
    runtime = AviUtlRuntime.capture(take_snapshot([SCRIPT_KIND]))
    _use_script("obj.alpha = 0.5\nobj.draw()\n")
    given: list[object] = []
    monkeypatch.setattr(
        job_module, "write_export", lambda *args, **kwargs: given.append(kwargs["scripts"])
    )
    _job(project, tmp_path / "x.mp4", runtime)
    assert given == [runtime.scripts]


@pytest.mark.usefixtures("runtime_restored", "scripts_restored")
def test_the_parent_refuses_a_module_that_changed_after_the_preview(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、台本が require で読むモジュールだけを書き換えても、子が新しい値で描く
    比べるのは書き出しの始めの 1 回だけで、子を起こす前に断る"""
    from sashimono.compat.aviutl.objapi import ObjectState
    from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image

    helper = tmp_path / "helper.lua"
    helper.write_text("return { alpha = 0.5 }\n", "utf-8")
    _use_script("obj.draw()\n")
    preview = LuaScriptRuntime(report=CompatibilityReport())
    preview.set_roots((tmp_path,))
    preview.run(
        'local h = require("helper")\nobj.alpha = h.alpha\n',
        ObjectState(image=blank_image(4, 4)),
        kind=SCRIPT_KIND,
    )
    helper.write_text("return { alpha = 1.0 }\n", "utf-8")
    sent = _sending(monkeypatch)
    with pytest.raises(ExportError, match="プレビューで確かめた後"):
        export_anywhere(
            _with_script(project), ExportSettings(path=tmp_path / "x.mp4"), separate_process=True
        )
    assert sent == []


@pytest.mark.usefixtures("runtime_restored", "scripts_restored")
def test_an_audio_only_export_does_not_compare_the_scripts(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、音声だけの書き出しが、描かない映像の台本が変わっただけで断られる"""
    _use_script("obj.draw()\n")
    entry = script_catalog().get(SCRIPT_KIND)
    assert entry is not None
    note_run(SCRIPT_KIND, entry)
    script_catalog().add_text(SCRIPT_KIND, "obj.alpha = 0.5\nobj.draw()\n")
    sent = _sending(monkeypatch)
    export_anywhere(
        _with_script(project), ExportSettings(path=tmp_path / "x.wav"), separate_process=True
    )
    (runtime,) = sent
    assert runtime.scripts is None
    assert snapshot_module._runs
