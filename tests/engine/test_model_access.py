"""モデルのファイルを開いてよいかの決まり（#654 の CodeRabbit の講評）

OBJ と、それが指す MTL と絵を開く所は :func:`shapes3d.authorize_model_file` 1 つを通す
編集の側（外の AI が置く時）と描く側と持ち出し用パッケージが、同じ決まりで開く物を決める
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from sashimono.core.model_scope import ModelScope, scope_now, set_scope_source
from sashimono.engine import shapes3d
from sashimono.engine.encode.export_job import AviUtlRuntime

_TRIANGLE = "v 0 0 0\nv 1 0 0\nv 0 1 0\n"


def _colours(model: shapes3d.Model) -> set[tuple[float, ...]]:
    return {tuple(round(float(c), 2) for c in row[8:11]) for row in model.vertices}


def test_a_library_next_to_the_obj_folder_is_never_opened(tmp_path: Path) -> None:
    """OBJ のフォルダの外の MTL は、本人が置いたモデルでも開かない 外を指す OBJ を渡されると、
    アプリの権限で別の場所や共有のフォルダを開く（読む範囲を外す道は作らない）
    """
    (tmp_path / "models").mkdir()
    (tmp_path / "外.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = tmp_path / "models" / "形.obj"
    obj.write_text(f"mtllib ../外.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    model = shapes3d.load_model(obj, False)
    assert model is not None
    assert [place.name for place in model.refused] == ["外.mtl"]
    assert (1.0, 0.0, 0.0) not in _colours(model)


@pytest.mark.skipif(
    sys.platform == "win32", reason="大文字と小文字を区別するフォルダを作れる所だけ"
)
def test_a_sibling_folder_that_differs_only_in_case_is_outside(tmp_path: Path) -> None:
    """大文字と小文字をそろえて比べると、区別するフォルダの中の ``Models`` と ``models`` を同じと
    見て、兄弟のフォルダの MTL を OBJ のフォルダの中と見誤る（#654 の CodeRabbit）
    """
    upper, lower = tmp_path / "Models", tmp_path / "models"
    upper.mkdir()
    try:
        lower.mkdir()
    except FileExistsError:
        pytest.skip("大文字と小文字を区別しないフォルダ")
    (lower / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = upper / "形.obj"
    obj.write_text(f"mtllib ../models/a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    model = shapes3d.load_model(obj, False)
    assert model is not None
    assert [place.name for place in model.refused] == ["a.mtl"]


def _link_folder(link: Path, target: Path) -> None:
    """``link`` を ``target`` を指すフォルダのリンクにする Windows は特権の要らない接合点"""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _swapped_before_opening(
    monkeypatch: pytest.MonkeyPatch, name: str, folder: Path, outside: Path
) -> None:
    """``name`` を開く直前に、``folder`` を ``outside`` を指すリンクへ差し替える（1 度だけ）"""
    plain = os.open
    swapped: list[bool] = []

    def opening(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if not swapped and Path(str(path)).name == name:
            swapped.append(True)
            folder.rename(folder.with_name(folder.name + "-前"))
            _link_folder(folder, outside)
        return plain(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", opening)


def test_a_library_swapped_after_the_check_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """確かめた名前を後から開き直すと、その間にフォルダをリンクへ差し替えられた時、範囲の外の
    MTL を読む（#654 の CodeRabbit） 開いた物の実体の場所で確かめ直し、同じ手のまま読む
    """
    models, outside = tmp_path / "models", tmp_path / "外"
    (models / "sub").mkdir(parents=True)
    outside.mkdir()
    (models / "sub" / "a.mtl").write_text("newmtl red\nKd 0 0 1\n", encoding="utf-8")
    (outside / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = models / "形.obj"
    obj.write_text(f"mtllib sub/a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    _swapped_before_opening(monkeypatch, "a.mtl", models / "sub", outside)
    model = shapes3d.load_model(obj, False)
    assert model is not None
    assert (1.0, 0.0, 0.0) not in _colours(model)
    assert [place.name for place in model.refused] == ["a.mtl"]


def test_a_picture_swapped_after_loading_is_not_read(tmp_path: Path) -> None:
    """読んだ時に確かめた絵の場所も、後でリンクへ差し替えられると範囲の外を指す 描く直前に
    確かめ直す（#654 の CodeRabbit） 覚えた場所の名前で読むと、範囲の外の画像を読む
    """
    models, outside = tmp_path / "models", tmp_path / "外"
    (models / "tex").mkdir(parents=True)
    outside.mkdir()
    (models / "tex" / "a.png").write_bytes(b"inside")
    (outside / "a.png").write_bytes(b"outside")
    (models / "a.mtl").write_text("newmtl pic\nKd 1 1 1\nmap_Kd tex/a.png\n", encoding="utf-8")
    obj = models / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl pic\nf 1 2 3\n", encoding="utf-8")
    model = shapes3d.load_model(obj, False)
    assert model is not None
    ((texture, _first, _count),) = model.parts
    assert texture is not None
    assert shapes3d.read_model_texture(model, texture) == b"inside"
    (models / "tex").rename(models / "tex-前")
    _link_folder(models / "tex", outside)
    assert shapes3d.read_model_texture(model, texture) is None


def test_a_special_file_is_not_read_forever(tmp_path: Path) -> None:
    """大きさを見てから丸ごと読むと、大きさを 0 と言う特別なファイル（``/dev/zero`` や名前付きの
    管）で読み終わらず、画面ごと止まる（#654 の CodeRabbit） 開いた物が普通のファイルかを確かめて
    から読む 管は書く人が来るまで開くのも止まるので、止まったかを別のスレッドで見る
    """
    obj = tmp_path / "形.obj"
    if sys.platform == "win32":
        pytest.skip("名前付きの管を作れる所だけ")
    else:
        os.mkfifo(obj)
    found: dict[str, object] = {}

    def load() -> None:
        found["model"] = shapes3d.load_model(obj, False)

    worker = threading.Thread(target=load, daemon=True)
    worker.start()
    worker.join(5.0)
    stuck = worker.is_alive()
    if stuck:
        # 止まった読み手を、書き手として開いて閉じることで終わらせる（試験の後に残さない）
        with obj.open("wb"):
            pass
        worker.join(5.0)
    assert not stuck
    assert found["model"] is None
    assert shapes3d.model_dependencies(obj, ModelScope(project_folder=str(tmp_path))) == ()


def test_the_obj_itself_is_checked_before_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外の AI の範囲の外の OBJ は、中の MTL を調べるためにも読まない 先に読むと、断る編集でも
    範囲の外のファイルを開く（#654 の CodeRabbit の講評）
    """
    inside, outside = tmp_path / "作品", tmp_path / "外"
    inside.mkdir()
    outside.mkdir()
    obj = outside / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}f 1 2 3\n", encoding="utf-8")
    read: list[Path] = []
    plain = os.open

    def watched(path: object, flags: int, *args: object, **kwargs: object) -> int:
        read.append(Path(str(path)))
        return plain(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", watched)
    scope = ModelScope(project_folder=str(inside))
    assert shapes3d.model_dependencies(obj, scope) == ()
    assert shapes3d.load_model(obj, False, scope=scope) is None
    assert all(path.name != "形.obj" for path in read)


def test_an_outside_ai_model_keeps_to_the_deepest_registration(tmp_path: Path) -> None:
    """外の AI が置いたモデルは、AI に使わせる分類の登録の中でも、使わせない分類で登録した子の
    フォルダの MTL と絵を開かない（編集の側のいちばん深い登録の決まりと同じ） 描く時も同じ関数で
    断る（置いた時の記録だけで済ませない）
    """
    shared = tmp_path / "共有"
    private = shared / "非公開"
    private.mkdir(parents=True)
    (private / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib 非公開/a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    scope = ModelScope(
        folders=((str(shared), "効果音"), (str(private), "動画")), ai_categories=("効果音",)
    )
    model = shapes3d.load_model(obj, False, scope=scope)
    assert model is not None
    assert (1.0, 0.0, 0.0) not in _colours(model)
    assert shapes3d.model_dependencies(obj, scope) == model.refused
    # 本人が置いた物（範囲を渡さない）は OBJ のフォルダの下なので読む
    own = shapes3d.load_model(obj, False)
    assert own is not None and (1.0, 0.0, 0.0) in _colours(own)


def test_the_renderer_store_uses_the_current_scope_for_outside_models(tmp_path: Path) -> None:
    """描く側は、外の AI の印の付いたモデルを、画面が渡した今の範囲で開く 範囲を知らなければ
    何も使わせない（空の範囲）
    """
    (tmp_path / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = tmp_path / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    store = shapes3d.ModelStore()
    set_scope_source(None)
    try:
        assert store.get(obj, False, outside=True) is None
        set_scope_source(lambda: ModelScope(project_folder=str(tmp_path)))
        model = store.get(obj, False, outside=True)
        assert model is not None and (1.0, 0.0, 0.0) in _colours(model)
    finally:
        set_scope_source(None)


def test_the_renderer_store_does_not_ask_about_a_model_after_its_scope_is_taken_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外の AI の印の付いたモデルは、範囲を取り消した後は日時も見ずに断る 先に stat を打つと、
    取り消した共有のフォルダへも問い合わせる（#654 の CodeRabbit の講評）
    """
    shared = tmp_path / "共有"
    shared.mkdir()
    obj = shared / "形.obj"
    obj.write_text(f"{_TRIANGLE}f 1 2 3\n", encoding="utf-8")
    store = shapes3d.ModelStore()
    try:
        set_scope_source(
            lambda: ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))
        )
        assert store.get(obj, False, outside=True) is not None
        set_scope_source(lambda: ModelScope(project_folder=str(tmp_path / "作品")))
        asked: list[str] = []
        real_stat, real_realpath = os.stat, os.path.realpath

        def counted_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            asked.append(os.fspath(path) if not isinstance(path, int) else "")
            return real_stat(path, *args, **kwargs)

        def counted_realpath(path: Any, *args: Any, **kwargs: Any) -> str:
            asked.append(os.fspath(path))
            return str(real_realpath(path, *args, **kwargs))

        monkeypatch.setattr(os, "stat", counted_stat)
        monkeypatch.setattr(os.path, "realpath", counted_realpath)
        assert store.get(obj, False, outside=True) is None
        monkeypatch.undo()
        assert str(obj) not in asked
    finally:
        set_scope_source(None)


def test_an_export_child_is_stopped_when_the_scope_is_narrowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """書き出しの子は始めた時の範囲の写しで描く 途中で外の AI に使わせる場所を狭めたら、子を止めて
    理由を出し、書いた物を置かない 止めないと、取り消した後のコマにも取り消した場所の素材が入る
    （#654 の CodeRabbit の講評）
    """
    from dataclasses import replace

    from sashimono.core.model import (
        Clip,
        GeneratedSource,
        Project,
        ProjectSettings,
        Track,
        TrackKind,
    )
    from sashimono.core.timebase import FrameRate
    from sashimono.effects.sources import MODEL
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportError, ExportSettings

    shared = tmp_path / "共有"
    shared.mkdir()
    (shared / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    params = {**MODEL.default_params(), "file": str(obj), "outside_ai": True}
    clip = Clip(timeline_start=0, duration=30, source=GeneratedSource(MODEL.kind, params))
    project = Project.create(ProjectSettings(width=64, height=36, frame_rate=FrameRate(30)))
    track = Track(kind=TrackKind.VIDEO, name="映像 1", clips=(clip,))
    project = replace(project, timeline=replace(project.timeline, tracks=(track,)))
    current = [ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))]
    asked: list[bool] = []

    def fake(_job: object, kwargs: dict[str, Any], **options: Any) -> export_job.ExportOutcome:
        stop = options["should_cancel"]
        asked.append(bool(stop and stop()))
        # 書き出しの途中で、本人が素材ライブラリの分類を AI に使わせない物へ替えた
        current[0] = ModelScope(project_folder=str(tmp_path / "作品"))
        stopped = bool(stop and stop())
        asked.append(stopped)
        written = kwargs["settings"].path
        written.write_bytes(b"made")
        return export_job.ExportOutcome(path=str(written), notes=(), cancelled=stopped)

    monkeypatch.setattr(export_job, "run_in_process", fake)
    target = tmp_path / "出力.mp4"
    set_scope_source(lambda: current[0])
    try:
        with pytest.raises(ExportError, match="狭まった"):
            export_job.export_anywhere(
                project, ExportSettings(path=target, video_codec="libx264"), separate_process=True
            )
    finally:
        set_scope_source(None)
    assert asked == [False, True]
    assert not target.exists()
    # 仮のファイル（.出力.….writing.mp4）も残さない
    assert not [path for path in tmp_path.iterdir() if path.name.lstrip(".").startswith("出力")]


def _outside_model_project(obj: Path) -> Any:
    """外の AI の印の付いたモデルのクリップを 1 つ持つ作品"""
    from dataclasses import replace

    from sashimono.core.model import (
        Clip,
        GeneratedSource,
        Project,
        ProjectSettings,
        Track,
        TrackKind,
    )
    from sashimono.core.timebase import FrameRate
    from sashimono.effects.sources import MODEL

    params = {**MODEL.default_params(), "file": str(obj), "outside_ai": True}
    clip = Clip(timeline_start=0, duration=30, source=GeneratedSource(MODEL.kind, params))
    project = Project.create(ProjectSettings(width=64, height=36, frame_rate=FrameRate(30)))
    track = Track(kind=TrackKind.VIDEO, name="映像 1", clips=(clip,))
    return replace(project, timeline=replace(project.timeline, tracks=(track,)))


def test_an_export_child_is_stopped_when_the_scope_narrows_just_before_placing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """子が書き終えてから置くまでの間に範囲が狭まっても、置かずに止める 置く直前に見ないと、最後に
    見た後に狭まった時、狭まる前の範囲で描いた物を書き終えた物として置く（#654 の CodeRabbit）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportError, ExportSettings

    shared = tmp_path / "共有"
    shared.mkdir()
    obj = shared / "形.obj"
    obj.write_text(f"{_TRIANGLE}f 1 2 3\n", encoding="utf-8")
    current = [ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))]

    def fake(_job: object, kwargs: dict[str, Any], **options: Any) -> export_job.ExportOutcome:
        stop = options["should_cancel"]
        assert not (stop and stop())
        written = kwargs["settings"].path
        written.write_bytes(b"made")
        # 子が書き終えて返る間に、本人が範囲を取り消した
        current[0] = ModelScope(project_folder=str(tmp_path / "作品"))
        return export_job.ExportOutcome(path=str(written), notes=())

    monkeypatch.setattr(export_job, "run_in_process", fake)
    target = tmp_path / "出力.mp4"
    set_scope_source(lambda: current[0])
    try:
        with pytest.raises(ExportError, match="狭まった"):
            export_job.export_anywhere(
                _outside_model_project(obj),
                ExportSettings(path=target, video_codec="libx264"),
                separate_process=True,
            )
    finally:
        set_scope_source(None)
    assert not [path for path in tmp_path.iterdir() if path.name.lstrip(".").startswith("出力")]


def test_an_export_child_is_not_stopped_when_a_wider_scope_shows_more_refused_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """範囲を広げて MTL が新しく見え、その中の別の絵が断られるだけなら止めない 子が読みうる物の
    許しは 1 つも失われていない 断った物の差で決めると、広げただけの書き出しを止める（#654 の
    CodeRabbit）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportSettings

    shared = tmp_path / "共有"
    hidden = shared / "材質"
    private = hidden / "非公開"
    private.mkdir(parents=True)
    # 絵の名前は OBJ のフォルダから数える
    mtl = "newmtl red\nKd 1 0 0\nmap_Kd 材質/非公開/t.png\n"
    (hidden / "a.mtl").write_text(mtl, encoding="utf-8")
    (private / "t.png").write_bytes(b"png")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib 材質/a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    folders = ((str(shared), "効果音"), (str(hidden), "動画"), (str(private), "動画"))
    current = [ModelScope(folders=folders, ai_categories=("効果音",))]
    asked: list[bool] = []

    def fake(_job: object, kwargs: dict[str, Any], **options: Any) -> export_job.ExportOutcome:
        stop = options["should_cancel"]
        asked.append(bool(stop and stop()))
        # 本人が MTL のフォルダを AI に使わせる分類へ替えた（絵のフォルダは使わせないまま）
        wider = ((str(shared), "効果音"), (str(hidden), "効果音"), (str(private), "動画"))
        current[0] = ModelScope(folders=wider, ai_categories=("効果音",))
        asked.append(bool(stop and stop()))
        written = kwargs["settings"].path
        written.write_bytes(b"made")
        return export_job.ExportOutcome(path=str(written), notes=())

    monkeypatch.setattr(export_job, "run_in_process", fake)
    target = tmp_path / "出力.mp4"
    set_scope_source(lambda: current[0])
    try:
        export_job.export_anywhere(
            _outside_model_project(obj),
            ExportSettings(path=target, video_codec="libx264"),
            separate_process=True,
        )
    finally:
        set_scope_source(None)
    assert asked == [False, False]
    assert target.read_bytes() == b"made"


def test_the_export_child_gets_the_scope(tmp_path: Path) -> None:
    """書き出しの子は画面を持たない 範囲を渡さないと、プレビューで色の付いた外の AI のモデルが
    書き出しでだけ灰色になる
    """
    scope = ModelScope(project_folder=str(tmp_path), ai_categories=("効果音",))
    set_scope_source(lambda: scope)
    try:
        runtime = AviUtlRuntime.capture()
        set_scope_source(None)
        assert scope_now() == ModelScope()
        runtime.apply()
        assert scope_now() == scope
    finally:
        set_scope_source(None)


def _run_as_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    obj: Path,
    current: list[ModelScope],
    during: Any,
) -> tuple[shapes3d.Model | None, list[Path], list[bool]]:
    """外の AI のモデルを 1 つ持つ作品を子で書き出す形で、子の中でモデルを読む

    子は ``run_in_process`` の差し替えの中で、渡された写しを当て（:meth:`AviUtlRuntime.apply`）
    てから、描く側と同じ道（``ModelStore`` と :func:`shapes3d.read_model_texture`）で引く
    ``during`` は子が始まった後・描く前に呼ぶ 子の中で開いた場所を数えて返す
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportSettings

    opened: list[Path] = []
    plain = shapes3d._open_checked
    got: list[shapes3d.Model | None] = []
    stops: list[bool] = []

    def counted(path: Path, *args: Any, **kwargs: Any) -> Any:
        opened.append(path)
        return plain(path, *args, **kwargs)

    def fake(_job: object, kwargs: dict[str, Any], **options: Any) -> export_job.ExportOutcome:
        kwargs["runtime"].apply()
        during()
        monkeypatch.setattr(shapes3d, "_open_checked", counted)
        model = shapes3d.ModelStore().get(obj, False, outside=True)
        got.append(model)
        if model is not None:
            for texture, _first, _count in model.parts:
                if texture is not None:
                    shapes3d.read_model_texture(model, texture)
        monkeypatch.setattr(shapes3d, "_open_checked", plain)
        stops.append(bool(options["should_cancel"]()))
        written = kwargs["settings"].path
        written.write_bytes(b"made")
        return export_job.ExportOutcome(path=str(written), notes=(), cancelled=False)

    monkeypatch.setattr(export_job, "run_in_process", fake)
    set_scope_source(lambda: current[0])
    try:
        export_job.export_anywhere(
            _outside_model_project(obj),
            ExportSettings(path=tmp_path / "出力.mp4", video_codec="libx264"),
            separate_process=True,
        )
    finally:
        set_scope_source(None)
        freeze = getattr(shapes3d, "freeze_outside_models", None)
        if freeze is not None:
            freeze(None)
    return got[0], opened, stops


def test_an_export_child_does_not_read_a_texture_added_after_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """書き出しを始めた後に MTL へ足した絵は、その絵のフォルダを取り消した後も子が読まない
    子が始めた時の範囲で MTL を読み直すと、取り消した場所の絵を、親が見張れないまま開く
    （#654 の CodeRabbit の講評）
    """
    shared = tmp_path / "共有"
    # 絵は OBJ の下の、別の分類で登録したフォルダに置く（OBJ の外の絵は初めから開かない）
    pictures = shared / "絵の置き場"
    pictures.mkdir(parents=True)
    (pictures / "t.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    library = shared / "a.mtl"
    library.write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    both = ((str(shared), "効果音"), (str(pictures), "絵"))
    current = [ModelScope(folders=both, ai_categories=("効果音", "絵"))]

    def add_and_take_back() -> None:
        # 始めた後に絵を足し、その絵のフォルダを AI に使わせない分類へ替える
        library.write_text("newmtl red\nKd 1 0 0\nmap_Kd 絵の置き場/t.png\n", encoding="utf-8")
        current[0] = ModelScope(folders=both, ai_categories=("効果音",))

    model, opened, stops = _run_as_child(tmp_path, monkeypatch, obj, current, add_and_take_back)
    assert model is not None
    assert all(texture is None for texture, _first, _count in model.parts)
    assert opened == []
    # 子が描く物（始めた時に読んだ OBJ と MTL）の場所は今も許されているので止めない
    assert stops == [False]


def test_an_export_child_does_not_read_an_obj_that_appears_after_it_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """始めた時に無かった OBJ は、途中で現れても子は読まず描かない（プレビューと同じく断った物）
    読むと、始めた時に確かめていない物を、親が見張れないまま開く（#654 の CodeRabbit）
    """
    shared = tmp_path / "共有"
    shared.mkdir()
    obj = shared / "形.obj"
    current = [ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))]

    def appear() -> None:
        obj.write_text(f"{_TRIANGLE}f 1 2 3\n", encoding="utf-8")

    model, opened, _stops = _run_as_child(tmp_path, monkeypatch, obj, current, appear)
    assert model is None
    assert opened == []


def test_an_export_child_opens_no_model_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """子は始めた時に親が読んだ写しで OBJ と MTL と絵を描き、モデルのファイルを開かない
    開くと、始めた後に差し替えた物や範囲の外へ向けた物を、親が見張れないまま読む（#654 の
    CodeRabbit の講評）
    """
    shared = tmp_path / "共有"
    shared.mkdir()
    (shared / "t.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (shared / "a.mtl").write_text("newmtl red\nKd 1 0 0\nmap_Kd t.png\n", encoding="utf-8")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    current = [ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))]
    model, opened, stops = _run_as_child(tmp_path, monkeypatch, obj, current, lambda: None)
    assert model is not None
    assert (1.0, 0.0, 0.0) in _colours(model)
    assert [texture for texture, _first, _count in model.parts if texture is not None]
    assert opened == []
    # 範囲は変えていないので止めない
    assert stops == [False]


def _shared_model(tmp_path: Path, texture: str = "t.png") -> tuple[Path, ModelScope]:
    """絵を 1 枚使う外の AI のモデルと、それを読んでよい範囲"""
    shared = tmp_path / "共有"
    shared.mkdir(exist_ok=True)
    (shared / texture).write_bytes(b"\x89PNG\r\n\x1a\n")
    (shared / "a.mtl").write_text(f"newmtl red\nKd 1 0 0\nmap_Kd {texture}\n", encoding="utf-8")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    return obj, ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))


def test_an_export_is_stopped_when_the_scope_narrows_while_its_models_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """書き出しのモデルの写しを読んでいる間に範囲を狭めたら、子を起こさずに止める 読んだ後の範囲を
    見張りの基準にすると、狭めた範囲が基準になって確かめず、取り消した素材で書き出す（#654 の
    CodeRabbit の講評）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportError, ExportSettings

    obj, scope = _shared_model(tmp_path)
    current = [scope]
    plain = shapes3d._walk

    def narrowing(path: Path, used: ModelScope | None, *rest: Any) -> Any:
        walked = plain(path, used, *rest)
        current[0] = ModelScope(project_folder=str(tmp_path / "作品"))
        return walked

    started: list[object] = []

    def fake(_job: object, kwargs: dict[str, Any], **options: Any) -> export_job.ExportOutcome:
        started.append(kwargs)
        stopped = bool(options["should_cancel"]())
        written = kwargs["settings"].path
        written.write_bytes(b"made")
        return export_job.ExportOutcome(path=str(written), notes=(), cancelled=stopped)

    monkeypatch.setattr(shapes3d, "_walk", narrowing)
    monkeypatch.setattr(export_job, "run_in_process", fake)
    target = tmp_path / "出力.mp4"
    set_scope_source(lambda: current[0])
    try:
        with pytest.raises(ExportError, match="狭まった"):
            export_job.export_anywhere(
                _outside_model_project(obj),
                ExportSettings(path=target, video_codec="libx264"),
                separate_process=True,
            )
    finally:
        set_scope_source(None)
    assert not target.exists()
    # 子は起こさない（偽の子が止めの印を見て止まるのに任せない）
    assert started == []


def test_an_audio_only_export_does_not_read_the_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """音声だけの書き出しはモデルを描かないので、写しを読まず空の写しを渡す 読むと、音声だけの人に
    素材の読み込みを待たせ、範囲が狭まれば音声まで断る（#654 の CodeRabbit の講評）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportSettings

    obj, scope = _shared_model(tmp_path)
    walked: list[Path] = []
    plain = shapes3d._walk

    def counted(path: Path, used: ModelScope | None, *rest: Any) -> Any:
        walked.append(path)
        return plain(path, used, *rest)

    sent: list[Any] = []

    def fake(_job: object, kwargs: dict[str, Any], **options: Any) -> export_job.ExportOutcome:
        sent.append(kwargs["runtime"])
        written = kwargs["settings"].path
        written.write_bytes(b"made")
        return export_job.ExportOutcome(path=str(written), notes=(), cancelled=False)

    monkeypatch.setattr(shapes3d, "_walk", counted)
    monkeypatch.setattr(export_job, "run_in_process", fake)
    set_scope_source(lambda: scope)
    try:
        export_job.export_anywhere(
            _outside_model_project(obj),
            ExportSettings(path=tmp_path / "出力.wav"),
            separate_process=True,
        )
    finally:
        set_scope_source(None)
    assert walked == []
    assert [runtime.models for runtime in sent] == [()]


def test_models_sharing_a_texture_hold_it_once(tmp_path: Path) -> None:
    """同じ絵を使う 2 つのモデルの写しは、絵を 1 度だけ読んで同じ中身を持つ モデルごとに読むと、
    同じ大きな絵をモデルの数だけ持つ（#654 の CodeRabbit の講評）
    """
    obj, scope = _shared_model(tmp_path)
    other = obj.with_name("別.obj")
    other.write_bytes(obj.read_bytes())
    opened: list[Path] = []
    plain = shapes3d._open_checked

    def counted(path: Path, purpose: Any, **kwargs: Any) -> Any:
        # 開いて場所を確かめるだけの物（read=False）は数えない 中身を読んだ数を見る
        if purpose == "texture" and kwargs.get("read", True):
            opened.append(path)
        return plain(path, purpose, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shapes3d, "_open_checked", counted)
        frozen = shapes3d.freeze_models([str(obj), str(other)], scope)
    first, second = (files for _value, files in frozen)
    assert first is not None and second is not None
    assert first.textures[0][2] is second.textures[0][2]
    assert len([path for path in opened if path.name == "t.png"]) == 1


def test_an_export_whose_models_are_too_large_is_written_in_this_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """書き出しの写しの合わせた量が上限を越えたら、子を使わずに同じプロセスで書く 始める前に断ると、
    子の要らない書き出しまで断る 絵を落として続けると完成した動画だけ白い材質になる（#654 の
    CodeRabbit の講評）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportSettings

    obj, scope = _shared_model(tmp_path)
    started: list[object] = []
    here: list[object] = []
    monkeypatch.setattr(export_job, "run_in_process", lambda *a, **k: started.append(a))

    def written_here(_project: object, settings: ExportSettings, **_options: Any) -> Path:
        here.append(settings)
        settings.path.write_bytes(b"made")
        return settings.path

    monkeypatch.setattr(export_job, "export_project", written_here)
    monkeypatch.setattr(shapes3d, "MAX_FROZEN_MODEL_BYTES", obj.stat().st_size + 1)
    target = tmp_path / "出力.mp4"
    set_scope_source(lambda: scope)
    try:
        assert (
            export_job.export_anywhere(
                _outside_model_project(obj),
                ExportSettings(path=target, video_codec="libx264"),
                separate_process=True,
            )
            == target
        )
    finally:
        set_scope_source(None)
    assert started == []
    assert len(here) == 1
    assert target.read_bytes() == b"made"


def test_an_export_in_this_process_is_not_placed_when_a_drawn_model_is_taken_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じプロセスの書き出しは、描いた後に描くのに使った外の AI のモデルの物の許しが失われたら
    置かない 描くたびの確かめでは、描き終えたコマから素材を抜けない 写す側の見張り
    （``ScopeGuard``）も狭まったと答える（#654 の CodeRabbit）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import CANCELLED_MESSAGE, ExportError, ExportSettings

    obj, scope = _shared_model(tmp_path)
    current = [scope]

    def drawn_then_taken_back(_project: object, settings: ExportSettings, **options: Any) -> Path:
        # 描く側と同じ道でモデルを引く（書き出しのスレッドで描いた事になる）
        assert shapes3d.ModelStore().get(obj, False, outside=True) is not None
        current[0] = ModelScope(project_folder=str(tmp_path / "作品"))
        # 置く直前の中止の確かめ（place_export と同じ）
        if options["should_cancel"]():
            raise ExportError(CANCELLED_MESSAGE)
        settings.path.write_bytes(b"made")
        return settings.path

    monkeypatch.setattr(export_job, "export_project", drawn_then_taken_back)
    guard = export_job.ScopeGuard()
    target = tmp_path / "出力.mp4"
    set_scope_source(lambda: current[0])
    try:
        with pytest.raises(ExportError, match="狭まった"):
            export_job.export_anywhere(
                _outside_model_project(obj),
                ExportSettings(path=target, video_codec="libx264"),
                separate_process=False,
                guard=guard,
            )
        assert guard.narrowed()
    finally:
        set_scope_source(None)
    assert not target.exists()


def test_an_export_in_this_process_watches_the_picture_it_actually_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じプロセスの書き出しは、絵を読むたびに実際に読んだ実体の場所も見張る 初めの描画の後に
    絵をほかの許した場所へのリンクに替え、その場所の許しを取り消したら置かない 読んだ時に覚えた
    場所だけを見ると、取り消した場所の絵で描いたまま置く（#654 の CodeRabbit の講評）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import CANCELLED_MESSAGE, ExportError, ExportSettings

    shared = tmp_path / "共有"
    other = shared / "別"
    (shared / "tex").mkdir(parents=True)
    other.mkdir()
    (shared / "tex" / "t.png").write_bytes(b"\x89PNG\r\n\x1a\nfirst")
    (other / "t.png").write_bytes(b"\x89PNG\r\n\x1a\nother")
    (shared / "a.mtl").write_text("newmtl red\nKd 1 0 0\nmap_Kd tex/t.png\n", encoding="utf-8")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    folders = ((str(shared), "効果音"), (str(other), "動画"))
    current = [ModelScope(folders=folders, ai_categories=("効果音", "動画"))]

    def drawn_twice(_project: object, settings: ExportSettings, **options: Any) -> Path:
        model = shapes3d.ModelStore().get(obj, False, outside=True)
        assert model is not None
        ((texture, _first, _count),) = model.parts
        assert texture is not None
        assert shapes3d.read_model_texture(model, texture) is not None
        (shared / "tex").rename(shared / "tex-前")
        _link_folder(shared / "tex", other)
        assert shapes3d.read_model_texture(model, texture) == b"\x89PNG\r\n\x1a\nother"
        # 読んだ先（別）だけを取り消す 初めに読んだ場所（共有の下）は許したまま
        current[0] = ModelScope(folders=folders, ai_categories=("効果音",))
        if options["should_cancel"]():
            raise ExportError(CANCELLED_MESSAGE)
        settings.path.write_bytes(b"made")
        return settings.path

    monkeypatch.setattr(export_job, "export_project", drawn_twice)
    target = tmp_path / "出力.mp4"
    set_scope_source(lambda: current[0])
    try:
        with pytest.raises(ExportError, match="狭まった"):
            export_job.export_anywhere(
                _outside_model_project(obj),
                ExportSettings(path=target, video_codec="libx264"),
                separate_process=False,
                guard=export_job.ScopeGuard(),
            )
    finally:
        set_scope_source(None)
    assert not target.exists()


def test_a_shared_library_removed_while_freezing_is_kept_from_the_first_read(
    tmp_path: Path,
) -> None:
    """同じ書き出しの中で、2 つ目の OBJ を読む前に共有の MTL を消されても、1 つ目で持った本文を
    使い回す 使い回さないと、同じ MTL を使う OBJ の片方だけが材質を失う（#654 の CodeRabbit）
    """
    obj, scope = _shared_model(tmp_path)
    other = obj.with_name("別.obj")
    other.write_bytes(obj.read_bytes())
    library = obj.with_name("a.mtl")
    calls: list[int] = []

    def remove(_places: tuple[Path, ...]) -> bool:
        calls.append(1)
        if len(calls) == 2:
            library.unlink()
        return False

    frozen = shapes3d.freeze_models([str(obj), str(other)], scope, should_stop=remove)
    # 消した後に 2 つ目を読んだ事を見る（消さずに通ると、ふつうの使い回しで通ってしまう）
    assert len(calls) == 2
    assert not library.exists()
    first, second = (files for _value, files in frozen)
    assert first is not None and second is not None
    assert first.libraries and second.libraries
    assert second.libraries[0][2] is first.libraries[0][2]
    assert [name for name, _place, _data in second.textures] == ["t.png"]


def test_a_library_refused_on_the_second_obj_is_not_taken_from_the_first(tmp_path: Path) -> None:
    """前に持った本文を使い回すのは、今は無い物だけ 同じフォルダの 2 つの OBJ が同じ MTL を指す時、
    2 つ目を読む前に MTL のファイルを範囲の外へのリンクに替えたら、1 つ目の本文があっても
    2 つ目には使わない 使うと、今の決まりで断る物を前の中身のまま描く（#654 の CodeRabbit）
    """
    obj, scope = _shared_model(tmp_path)
    other = obj.with_name("別.obj")
    other.write_bytes(obj.read_bytes())
    library = obj.with_name("a.mtl")
    outside = tmp_path / "外"
    outside.mkdir()
    (outside / "a.mtl").write_text("newmtl red\nKd 0 0 1\n", encoding="utf-8")
    probe = tmp_path / "試しのリンク"
    try:
        probe.symlink_to(outside / "a.mtl")
    except OSError as exc:
        pytest.skip(f"ファイルのリンクを作れない: {exc}")
    probe.unlink()
    calls: list[int] = []

    def swap(_places: tuple[Path, ...]) -> bool:
        calls.append(1)
        if len(calls) == 2:
            library.unlink()
            library.symlink_to(outside / "a.mtl")
        return False

    frozen = shapes3d.freeze_models([str(obj), str(other)], scope, should_stop=swap)
    assert len(calls) == 2
    assert library.is_symlink()
    first, second = (files for _value, files in frozen)
    assert first is not None and first.libraries
    assert second is not None and second.libraries == ()


def test_freezing_stops_when_the_parsed_materials_pass_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """解いた材質の合わせた数が上限を越えたら、写しを作らずに :class:`ModelFreezeError`（呼ぶ側は
    同じプロセスで書く） 中身のバイトだけを数えると、短い材質の行を並べた MTL で解いた材質を
    本文の何十倍も持つ（#654 の CodeRabbit の講評）
    """
    obj, scope = _shared_model(tmp_path)
    obj.with_name("a.mtl").write_text(
        "newmtl red\nKd 1 0 0\nnewmtl blue\nKd 0 0 1\n", encoding="utf-8"
    )
    monkeypatch.setattr(shapes3d, "MAX_FROZEN_MATERIALS", 1)
    with pytest.raises(shapes3d.ModelFreezeError) as raised:
        shapes3d.freeze_models([str(obj)], scope)
    assert raised.value.limit == 1


def test_an_export_written_in_this_process_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写しが上限を越えて子を使わずに書いた時は、隔離が無い事を知らせに 1 行出す 黙ると、子で
    書く前提で使う人に分からない（#654 の CodeRabbit）
    """
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportSettings

    obj, scope = _shared_model(tmp_path)
    monkeypatch.setattr(export_job, "run_in_process", lambda *a, **k: pytest.fail("子を起こした"))

    def written_here(_project: object, settings: ExportSettings, **_options: Any) -> Path:
        settings.path.write_bytes(b"made")
        return settings.path

    monkeypatch.setattr(export_job, "export_project", written_here)
    monkeypatch.setattr(shapes3d, "MAX_FROZEN_MATERIALS", 0)
    notes: list[str] = []
    set_scope_source(lambda: scope)
    try:
        export_job.export_anywhere(
            _outside_model_project(obj),
            ExportSettings(path=tmp_path / "出力.mp4", video_codec="libx264"),
            separate_process=True,
            notice=notes.append,
        )
    finally:
        set_scope_source(None)
    assert notes == [export_job.IN_PROCESS_NOTICE]


def test_an_export_keeps_a_model_that_a_scene_change_draws_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """書き出す範囲の外のクリップのモデルも写しに入れる 場面切り替えは前の場面のコマを描き直すので、
    範囲に重なるクリップだけを写すと、プレビューで見えるモデルが書き出しで消える（#654 の
    CodeRabbit）
    """
    from dataclasses import replace

    from sashimono.core.model import Clip, GeneratedSource, Track, TrackKind
    from sashimono.effects.sources import MODEL
    from sashimono.engine.encode import export_job
    from sashimono.engine.encode.exporter import ExportSettings

    obj, scope = _shared_model(tmp_path)
    project = _outside_model_project(obj)
    # 後ろに本人の物のクリップを置き、範囲 [35, 36) はモデルのクリップ [0, 30) に重ならない
    params = {**MODEL.default_params(), "file": str(obj)}
    later = Clip(timeline_start=30, duration=10, source=GeneratedSource(MODEL.kind, params))
    track = Track(kind=TrackKind.VIDEO, name="映像 2", clips=(later,))
    project = replace(
        project, timeline=replace(project.timeline, tracks=(*project.timeline.tracks, track))
    )
    sent: list[Any] = []

    def fake(_job: object, kwargs: dict[str, Any], **_options: Any) -> export_job.ExportOutcome:
        sent.append(kwargs["runtime"])
        written = kwargs["settings"].path
        written.write_bytes(b"made")
        return export_job.ExportOutcome(path=str(written), notes=(), cancelled=False)

    monkeypatch.setattr(export_job, "run_in_process", fake)
    set_scope_source(lambda: scope)
    try:
        export_job.export_anywhere(
            project,
            ExportSettings(path=tmp_path / "出力.mp4", video_codec="libx264", frame_range=(35, 36)),
            separate_process=True,
        )
        ((runtime,),) = (sent,)
        assert [value for value, files in runtime.models if files is not None] == [
            str(Path(str(obj)))
        ]
        shapes3d.freeze_outside_models(dict(runtime.models))
        assert shapes3d.ModelStore().get(obj, False, outside=True) is not None
    finally:
        shapes3d.freeze_outside_models(None)
        set_scope_source(None)


def test_a_shared_library_changed_while_freezing_stays_consistent(tmp_path: Path) -> None:
    """2 つの OBJ が使う MTL を、写しを読む途中で書き換えても、収める MTL の本文と絵の依存が
    食い違わない 2 つ目で読み直すと、古い本文を収めて新しい本文の絵を依存にし、子では絵を失う
    （#654 の CodeRabbit）
    """
    obj, scope = _shared_model(tmp_path, "old.png")
    other = obj.with_name("別.obj")
    other.write_bytes(obj.read_bytes())
    library = obj.with_name("a.mtl")
    calls: list[int] = []

    def rewrite(_places: tuple[Path, ...]) -> bool:
        calls.append(1)
        if len(calls) == 2:
            (obj.parent / "new.png").write_bytes(b"\x89PNG\r\n\x1a\nnew")
            library.write_text("newmtl red\nKd 1 0 0\nmap_Kd new.png\n", encoding="utf-8")
        return False

    frozen = shapes3d.freeze_models([str(obj), str(other)], scope, should_stop=rewrite)
    first, second = (files for _value, files in frozen)
    assert first is not None and second is not None
    assert second.libraries[0][2] is first.libraries[0][2]
    model = shapes3d.model_from_files(second, False)
    assert model is not None
    textures = [texture for texture, _first, _count in model.parts if texture is not None]
    assert [texture.name for texture in textures] == ["old.png"]
    assert shapes3d.read_model_texture(model, textures[0]) is not None


def test_an_export_keeps_the_textures_the_preview_draws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """プレビューで読める絵は書き出しの写しでも落とさない 持ち出し用パッケージの絵の合わせた上限で
    読むと、プレビューで描く絵が書き出しでだけ白になる（#654 の CodeRabbit の講評）
    """
    shared = tmp_path / "共有"
    shared.mkdir()
    names = ("a.png", "b.png", "c.png")
    for name in names:
        (shared / name).write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())
    (shared / "a.mtl").write_text(
        "".join(f"newmtl m{n}\nKd 1 0 0\nmap_Kd {name}\n" for n, name in enumerate(names)),
        encoding="utf-8",
    )
    faces = "".join(f"usemtl m{n}\nf 1 2 3\n" for n in range(len(names)))
    obj = shared / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}{faces}", encoding="utf-8")
    scope = ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))
    # パッケージの絵の上限を 2 枚分にする（描く側には無い上限）
    monkeypatch.setattr(shapes3d, "MAX_MODEL_TEXTURE_BYTES", 2 * len(b"\x89PNG\r\n\x1a\na.png"))
    preview = shapes3d.load_model(obj, False, scope=scope)
    assert preview is not None
    drawn = {
        texture.name: shapes3d.read_model_texture(preview, texture)
        for texture, _first, _count in preview.parts
        if texture is not None
    }
    assert sorted(drawn) == sorted(names) and all(drawn.values())
    ((_value, files),) = shapes3d.freeze_models([str(obj)], scope)
    assert files is not None
    frozen = shapes3d.model_from_files(files, False)
    assert frozen is not None
    kept = {
        texture.name: shapes3d.read_model_texture(frozen, texture)
        for texture, _first, _count in frozen.parts
        if texture is not None
    }
    assert kept == drawn


def test_a_packaged_model_rewrites_only_the_files_it_keeps() -> None:
    """パッケージへ収める OBJ と MTL は、収めた名前へ付け替え、注釈と収めない場所を落とす"""
    obj = "# C:/Users/秘密\nmtllib a.mtl\nmtllib ../外.mtl\nv 0 0 0 # 点\n".encode()
    assert shapes3d.rewritten_obj(obj, {"a.mtl": "0002.mtl"}) == b"mtllib 0002.mtl\nv 0 0 0\n"
    mtl = "newmtl a\nKd 1 0 0\nmap_Kd -s 1 1 1 tex/a.png\nmap_Bump C:/Users/秘密/b.png\n".encode()
    assert shapes3d.rewritten_mtl(mtl, {"tex/a.png": "0003.png"}) == (
        b"newmtl a\nKd 1 0 0\nmap_Kd 0003.png\n"
    )


class TestTheLimitsOfTheParts:
    """OBJ が読む MTL と絵の数と量の上限（#654 の CodeRabbit の講評）

    外の AI が置く時は画面の筋で依存を確かめ、パッケージは読んだ中身を持つので、範囲の中の物でも
    数と量に限りが無いと画面を長く止め、メモリを使う 越えた残りは読まずに断った物として出す
    """

    def _model(
        self, folder: Path, libraries: int, pictures: int, *, size: int = 64, unused: int = 0
    ) -> Path:
        """MTL を ``libraries`` 個、それぞれに絵を貼った材質を ``pictures`` 個持つ OBJ 材質はどれも
        面が使う ``unused`` 個の使わない材質（絵付き）を各 MTL の頭に置く
        """
        folder.mkdir(parents=True, exist_ok=True)
        names = []
        faces = []
        for number in range(libraries):
            text = "".join(
                f"newmtl unused{number}_{index}\nKd 1 1 1\nmap_Kd u{number}_{index}.png\n"
                for index in range(unused)
            )
            for index in range(unused):
                (folder / f"u{number}_{index}.png").write_bytes(b"x" * size)
            for index in range(pictures):
                text += f"newmtl m{number}_{index}\nKd 1 0 0\nmap_Kd p{number}_{index}.png\n"
                (folder / f"p{number}_{index}.png").write_bytes(b"x" * size)
                faces.append(f"usemtl m{number}_{index}\nf 1 2 3\n")
            (folder / f"{number}.mtl").write_text(text, encoding="utf-8")
            names.append(f"mtllib {number}.mtl\n")
        obj = folder / "形.obj"
        body = "".join(names) + "v 0 0 0\nv 1 0 0\nv 0 1 0\n" + ("".join(faces) or "f 1 2 3\n")
        obj.write_text(body, encoding="utf-8")
        return obj

    def test_mtl_files_past_the_count_are_not_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 数の上限が無いと、外の AI が MTL を幾つも書いた OBJ を置くたびに画面の筋で全部開く
        obj = self._model(tmp_path / "モデル", 3, 0)
        monkeypatch.setattr(shapes3d, "MAX_MODEL_LIBRARIES", 2)
        opened: list[str] = []
        original = shapes3d._open_checked

        def watched(path: Path, *args: object, **kwargs: object) -> object:
            opened.append(path.name)
            return original(path, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(shapes3d, "_open_checked", watched)
        scope = ModelScope(folders=((str(tmp_path), "効果音"),), ai_categories=("効果音",))
        refused = shapes3d.model_dependencies(obj, scope)
        assert [path.name for path in refused] == ["2.mtl"]
        assert "2.mtl" not in opened

    def test_mtl_files_past_the_total_size_are_not_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 量の上限が無いと、大きな MTL を幾つも読んで中身を持ち続ける
        obj = self._model(tmp_path / "モデル", 3, 1)
        size = (tmp_path / "モデル" / "0.mtl").stat().st_size
        monkeypatch.setattr(shapes3d, "MAX_MODEL_LIBRARY_BYTES", size)
        files = shapes3d.model_files(obj)
        assert files is not None
        assert [name for name, _place, _data in files.libraries] == ["0.mtl"]
        assert sorted(path.name for path in files.refused) == ["1.mtl", "2.mtl"]
        assert [name for name, _place, _data in files.textures] == ["p0_0.png"]

    def test_pictures_past_the_count_and_size_are_not_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 上限が無いと、パッケージが絵を全部読み、書き終えるまでメモリに持つ
        obj = self._model(tmp_path / "モデル", 1, 4)
        monkeypatch.setattr(shapes3d, "MAX_MODEL_TEXTURES", 3)
        monkeypatch.setattr(shapes3d, "MAX_MODEL_TEXTURE_BYTES", 128)
        files = shapes3d.model_files(obj)
        assert files is not None
        # 数で 1 枚 量（64 バイトずつ 2 枚で上限）で 1 枚 断る
        assert [name for name, _place, _data in files.textures] == ["p0_0.png", "p0_1.png"]
        assert sorted(path.name for path in files.refused) == ["p0_2.png", "p0_3.png"]

    def test_an_mtl_that_crosses_the_total_size_is_not_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 読んだ量だけで上限を見ると、上限の手前で大きな MTL を読み、上限をまたいで持つ
        obj = self._model(tmp_path / "モデル", 2, 1)
        first = (tmp_path / "モデル" / "0.mtl").stat().st_size
        second = (tmp_path / "モデル" / "1.mtl").stat().st_size
        monkeypatch.setattr(shapes3d, "MAX_MODEL_LIBRARY_BYTES", first + second - 1)
        files = shapes3d.model_files(obj)
        assert files is not None
        assert [name for name, _place, _data in files.libraries] == ["0.mtl"]
        assert "1.mtl" in [path.name for path in files.refused]

    def test_pictures_stop_at_the_total_even_when_they_are_too_large(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 大きすぎて断る絵の読んだ分を数えないと、断られる絵が続くだけで上限より多く読む 上限を
        # またぐ絵も持たない
        obj = self._model(tmp_path / "モデル", 1, 3, size=80)
        monkeypatch.setattr(shapes3d, "MAX_MODEL_TEXTURE_BYTES", 100)
        files = shapes3d.model_files(obj)
        assert files is not None
        assert [name for name, _place, _data in files.textures] == ["p0_0.png"]
        assert sorted(path.name for path in files.refused) == ["p0_1.png", "p0_2.png"]

    def test_unused_materials_do_not_use_up_the_picture_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # MTL の定義を全部数えると、使わない材質の絵で上限を使い切り、使う材質の絵まで断る
        obj = self._model(tmp_path / "モデル", 1, 1, unused=2)
        monkeypatch.setattr(shapes3d, "MAX_MODEL_TEXTURES", 1)
        files = shapes3d.model_files(obj)
        assert files is not None
        assert [name for name, _place, _data in files.textures] == ["p0_0.png"]
        model = shapes3d.load_model(obj, False)
        assert model is not None
        assert [part[0].name for part in model.parts if part[0] is not None] == ["p0_0.png"]

    def test_an_mtl_refused_for_the_total_size_is_read_after_it_shrinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 合わせた量で断った MTL を見張らないと、その MTL だけを縮めても覚えたモデルが前の材質の
        # まま返る
        folder = tmp_path / "モデル"
        folder.mkdir()
        (folder / "0.mtl").write_text("newmtl a\nKd 0 0 1\n", encoding="utf-8")
        (folder / "1.mtl").write_text("newmtl b\nKd 1 0 0\n" + "#" * 200 + "\n", encoding="utf-8")
        obj = folder / "形.obj"
        obj.write_text(
            "mtllib 0.mtl\nmtllib 1.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl b\nf 1 2 3\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(shapes3d, "MAX_MODEL_LIBRARY_BYTES", 100)
        store = shapes3d.ModelStore()
        first = store.get(obj, False)
        assert first is not None and float(first.vertices[0, 8]) != pytest.approx(1.0)
        (folder / "1.mtl").write_text("newmtl b\nKd 1 0 0\n", encoding="utf-8")
        again = store.get(obj, False)
        assert again is not None and float(again.vertices[0, 8]) == pytest.approx(1.0)

    def test_names_past_the_total_are_not_asked_about_outside(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 合わせた量を使い切った後の MTL の名前を確かめずに見張ると、描くたびに共有のフォルダ
        # （UNC）や .. の先へ stat を打ち、0 の文字を含む名前では例外で落ちる
        folder = tmp_path / "モデル"
        folder.mkdir()
        (folder / "0.mtl").write_text("newmtl a\nKd 1 0 0\n", encoding="utf-8")
        names = [
            "0.mtl",
            "\\\\server\\share\\x.mtl",
            "//server/share/y.mtl",
            "../外.mtl",
            "a\0b.mtl",
        ]
        obj = folder / "形.obj"
        obj.write_text(
            "".join(f"mtllib {name}\n" for name in names) + "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n",
            encoding="utf-8",
        )
        # 0.mtl を読み終えた所で使い切る（1 バイトだと 0.mtl も読む前に断り、使い切った後の道に
        # 届かない）
        monkeypatch.setattr(shapes3d, "MAX_MODEL_LIBRARY_BYTES", (folder / "0.mtl").stat().st_size)
        files = shapes3d.model_files(obj)
        assert files is not None
        assert [name for name, _place, _data in files.libraries] == ["0.mtl"]
        asked: list[str] = []
        real_stat, real_realpath = Path.stat, os.path.realpath

        def is_outside(value: object) -> bool:
            # Linux と macOS の \ は区切りでないので、\\server... はフォルダの中の名前 外へ出る
            # 物（フォルダの下でない場所・.. の先・0 の文字）だけを数える
            text = str(value)
            if "\0" in text or "外" in text:
                return True
            return "server" in text and not text.startswith(str(folder))

        def stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
            if is_outside(self):
                asked.append(str(self))
            return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

        def realpath(value: str, *args: object, **kwargs: object) -> str:
            if is_outside(value):
                asked.append(str(value))
            return real_realpath(value, *args, **kwargs)  # type: ignore[call-overload,no-any-return]

        monkeypatch.setattr(Path, "stat", stat)
        monkeypatch.setattr(os.path, "realpath", realpath)
        store = shapes3d.ModelStore()
        assert store.get(obj, False) is not None
        assert store.get(obj, False) is not None
        assert asked == []
