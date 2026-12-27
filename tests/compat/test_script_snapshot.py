"""書き出しが描く台本の写し（#593 :mod:`sashimono.compat.aviutl.snapshot`）

書き出しは始めに台本・モジュール・設定の写しを取り、描く間はそれだけを見る 試験は、プレビューで
走らせた時の記録と写しの比べ方、写しで走らせた時にファイルや一覧を読み直さないことを確かめる
"""

from __future__ import annotations

import ctypes
import dataclasses
import hashlib
import pickle
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from sashimono.compat.aviutl import catalog as catalog_module
from sashimono.compat.aviutl import native, plugin
from sashimono.compat.aviutl import runtime as runtime_module
from sashimono.compat.aviutl import snapshot as snapshot_module
from sashimono.compat.aviutl.catalog import (
    ScriptCatalog,
    script_catalog,
    set_script_catalog,
    set_user_shader_setting,
)
from sashimono.compat.aviutl.objapi import ObjectState
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.aviutl.runtime import LuaScriptRuntime, blank_image
from sashimono.compat.aviutl.snapshot import (
    ScriptSnapshot,
    entry_digest,
    file_digest,
    take_snapshot,
)
from sashimono.core.model import Clip, Effect
from sashimono.effects.definition import registry
from sashimono.engine.render.scripts import ScriptStage

KIND = "aviutl:写す.anm2:0"
OTHER = "aviutl:ほか.anm2:0"
USES_HELPER = 'local h = require("helper")\nobj.alpha = h.alpha\n'


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch) -> Callable[..., ScriptCatalog]:
    """共有の一覧を差し替える口 試験の後で一覧・登録簿・設定を戻す"""
    monkeypatch.setattr(catalog_module, "_catalog", catalog_module._catalog)
    monkeypatch.setattr(catalog_module, "_user_shaders", catalog_module._user_shaders)
    monkeypatch.setattr(registry, "_definitions", dict(registry._definitions))

    def use(*, roots: tuple[Path, ...] = (), **bodies: str) -> ScriptCatalog:
        catalog = ScriptCatalog(roots=roots)
        names = {"main": KIND, "other": OTHER}
        for key, body in bodies.items():
            catalog.add_text(names[key], body)
        set_script_catalog(catalog)
        return catalog

    return use


def _run(runtime: LuaScriptRuntime, source: str, kind: str, folder: Path | None = None) -> float:
    """台本を走らせ、``obj.alpha`` を返す 失敗したら落とす"""
    state = ObjectState(image=blank_image(4, 4))
    result = runtime.run(source, state, folder=folder, kind=kind)
    assert not result.failed, result.message
    return state.alpha


def _preview(roots: tuple[Path, ...]) -> LuaScriptRuntime:
    """プレビューの描画係と同じく、写しを持たないランタイム"""
    runtime = LuaScriptRuntime(report=CompatibilityReport())
    runtime.set_roots(roots)
    return runtime


def _drawing(snapshot: ScriptSnapshot) -> LuaScriptRuntime:
    """書き出しの描画係と同じく、写しで走らせるランタイム"""
    runtime = LuaScriptRuntime(report=CompatibilityReport())
    runtime.set_roots(snapshot.roots)
    runtime.use_snapshot(snapshot)
    return runtime


class TestDigest:
    def test_a_file_is_hashed_in_pieces(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、大きい DLL の要約を作るたびに丸ごとメモリへ読む
        （上限で切ると変化に気付かない）"""
        data = bytes(range(256)) * 41
        target = tmp_path / "big.mod2"
        target.write_bytes(data)
        monkeypatch.setattr(snapshot_module, "_CHUNK", 1000)

        def whole(*_args: object) -> bytes:
            raise AssertionError("丸ごと読んだ")

        monkeypatch.setattr(Path, "read_bytes", whole)
        assert file_digest(target) == hashlib.sha256(data).hexdigest()
        target.write_bytes(data[:-1] + b"\0")
        assert file_digest(target) != hashlib.sha256(data).hexdigest()

    def test_an_oversized_lua_module_is_not_copied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、上限を超えたモジュールを写しへ丸ごと読み、子へ送るのにメモリを使い切る"""
        (tmp_path / "helper.lua").write_text("return { alpha = 0.5 }\n", "utf-8")
        monkeypatch.setattr(snapshot_module, "FILE_LIMIT", 8)
        copied = snapshot_module.read_module(tmp_path / "helper.lua", native=False)
        assert copied.data is None
        # 要約は大きさに関わらず作る 後で中身が変わったことには気付ける
        assert copied.digest == file_digest(tmp_path / "helper.lua")
        snapshot = ScriptSnapshot({}, roots=(tmp_path,))
        runtime = _drawing(snapshot)
        assert _run(
            runtime, 'local h = require("helper")\nobj.alpha = h and 0.1 or 0.9\n', KIND
        ) == (pytest.approx(0.9))
        assert any("helper.lua" in name for name in runtime._report.failures)

    def test_the_digest_of_a_script_covers_body_and_trust(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、本文や本体の印（シェーダを走らせるか）が変わっても同じ台本と見なす"""
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        assert entry_digest(entry) == entry_digest(entry)
        assert entry_digest(entry) != entry_digest(catalog.add_text(KIND, "obj.alpha = 0\n"))
        from dataclasses import replace

        assert entry_digest(entry) != entry_digest(replace(entry, trusted=not entry.trusted))


class TestPreviewRecords:
    def test_a_cached_module_brings_its_own_reads(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、控えから返したモジュールの先（leaf）を後の台本が使った物として覚えず、
        leaf だけを書き換えた後の書き出しを断らない"""
        (tmp_path / "mid.lua").write_text(
            'local leaf = require("leaf")\nreturn { alpha = leaf.alpha }\n', "utf-8"
        )
        (tmp_path / "leaf.lua").write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n", other="obj.draw()\n")
        runtime = _preview((tmp_path,))
        body = 'local m = require("mid")\nobj.alpha = m.alpha\n'
        assert _run(runtime, body, KIND) == pytest.approx(0.5)
        assert _run(runtime, body, OTHER) == pytest.approx(0.5)
        leaf = str((tmp_path / "leaf.lua").resolve())
        assert leaf in snapshot_module._runs[OTHER].files
        (tmp_path / "leaf.lua").write_text("return { alpha = 1.0 }\n", "utf-8")
        assert take_snapshot([OTHER]).differs_from_preview()

    def test_the_digest_is_of_the_bytes_that_ran(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、走らせた後に読み直して要約を作り、間に保存された新しい本文の要約が付く
        プレビューは古い本文で描いたのに、写しの新しい本文と同じに見えて断らない"""
        helper = tmp_path / "helper.lua"
        helper.write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n")
        original = snapshot_module.read_module

        def saved_right_after(path: Path, *, native: bool) -> Any:
            copied = original(path, native=native)
            helper.write_text("return { alpha = 1.0 }\n", "utf-8")
            return copied

        monkeypatch.setattr(runtime_module, "read_module", saved_right_after)
        assert _run(_preview((tmp_path,)), USES_HELPER, KIND) == pytest.approx(0.5)
        assert take_snapshot([KIND]).differs_from_preview()

    def test_a_plugin_module_is_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、汎用プラグインの DLL を差し替えても、プレビューと違う DLL で書き上げる"""
        library = tmp_path / "fake.aux2"
        library.write_bytes(b"MZ first")
        monkeypatch.setattr(native, "enabled", lambda: True)
        # 置き場の表に無いプラグインを選べるのは、全部を読んで探す設定の時だけ
        monkeypatch.setattr(plugin, "_scan_all", True)
        monkeypatch.setattr(
            plugin, "script_module", lambda name, **_: SimpleNamespace(path=library, names=())
        )
        shared(main="obj.draw()\n")
        _run(_preview(()), 'local m = obj.module("fake")\nobj.alpha = m and 0.5 or 0.1\n', KIND)
        assert not take_snapshot([KIND]).differs_from_preview()
        library.write_bytes(b"MZ second")
        assert take_snapshot([KIND]).differs_from_preview()

    def test_unused_scripts_do_not_refuse(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、作品が描かない台本の読んだモジュールが変わっただけで書き出しを断る"""
        (tmp_path / "helper.lua").write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n", other="obj.draw()\n")
        _run(_preview((tmp_path,)), USES_HELPER, OTHER)
        (tmp_path / "helper.lua").write_text("return { alpha = 1.0 }\n", "utf-8")
        assert not take_snapshot([KIND]).differs_from_preview()
        assert take_snapshot([KIND, OTHER]).differs_from_preview()

    def test_a_changed_body_is_found_once_at_the_start(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、プレビューの後に台本の本文が入れ替わっても、確かめた絵と別の絵を書き出す"""
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        snapshot_module.note_run(KIND, entry)
        assert not take_snapshot([KIND]).differs_from_preview()
        script_catalog().add_text(KIND, "obj.alpha = 0.5\nobj.draw()\n")
        assert take_snapshot([KIND]).differs_from_preview()


class TestDrawingFromTheSnapshot:
    def test_a_module_changed_during_export_is_not_seen(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、書き出しの途中でモジュールを書き換えた（そして戻した）時、前と後の
        本文で描いたコマが混ざる 写しで描けば、終わりに比べなくても最初の本文のまま"""
        helper = tmp_path / "helper.lua"
        helper.write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        _run(_preview((tmp_path,)), USES_HELPER, KIND)
        snapshot = take_snapshot([KIND])
        helper.write_text("return { alpha = 1.0 }\n", "utf-8")
        runtime = _drawing(snapshot)
        assert _run(runtime, USES_HELPER, KIND, folder=tmp_path) == pytest.approx(0.5)
        runtime.reset()
        runtime.use_snapshot(snapshot)
        helper.write_text("return { alpha = 0.5 }\n", "utf-8")
        assert _run(runtime, USES_HELPER, KIND, folder=tmp_path) == pytest.approx(0.5)
        assert snapshot.refused is None

    def test_the_child_does_not_look_the_name_up_again(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、子が名前を探し直し、後から台本の隣に置かれた同じ名前のモジュールを選ぶ"""
        root = tmp_path / "root"
        own = tmp_path / "own"
        root.mkdir()
        own.mkdir()
        (root / "helper.lua").write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(root,))
        _run(_preview((root,)), USES_HELPER, KIND, folder=own)
        # 子へ渡すのと同じく、いったんバイト列にして戻す
        snapshot = pickle.loads(pickle.dumps(take_snapshot([KIND])))
        (own / "helper.lua").write_text("return { alpha = 1.0 }\n", "utf-8")
        assert _run(_drawing(snapshot), USES_HELPER, KIND, folder=own) == pytest.approx(0.5)
        # 写しが無ければ、先に見る台本の隣の物を選ぶ（試験が探し方の向きを取り違えていない）
        assert _run(_preview((root,)), USES_HELPER, KIND, folder=own) == pytest.approx(1.0)

    def test_settings_are_taken_at_the_start(self, shared: Callable[..., ScriptCatalog]) -> None:
        """壊れると、書き出しの途中で設定画面のシェーダの許可を変えた所から別の描き方になる"""
        from sashimono.engine.render.scripts import ScriptStage

        shared(main="obj.draw()\n")
        set_user_shader_setting(False)
        snapshot = take_snapshot([KIND])
        stage = ScriptStage(snapshot, screen=(16, 16))
        try:
            set_user_shader_setting(True)
            assert stage._user_shaders() is False
        finally:
            stage.close()

    def test_a_replaced_plugin_refuses_the_export(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、写しを取った後に差し替えた汎用プラグインの DLL で黙って描く"""
        library = tmp_path / "fake.aux2"
        library.write_bytes(b"MZ first")
        monkeypatch.setattr(native, "enabled", lambda: True)
        # 置き場の表に無いプラグインを選べるのは、全部を読んで探す設定の時だけ
        monkeypatch.setattr(plugin, "_scan_all", True)
        monkeypatch.setattr(
            plugin, "script_module", lambda name, **_: SimpleNamespace(path=library, names=())
        )
        shared(main="obj.draw()\n")
        body = 'local m = obj.module("fake")\nobj.alpha = m and 0.5 or 0.1\n'
        _run(_preview(()), body, KIND)
        snapshot = take_snapshot([KIND])
        library.write_bytes(b"MZ second")
        assert _run(_drawing(snapshot), body, KIND) == pytest.approx(0.1)
        assert snapshot.refused is not None

    def test_a_plugin_that_appears_later_is_not_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、プレビューではファイルの .mod2 を使った台本が、
        後から置かれたプラグインで描く"""
        found: list[Any] = [None]
        monkeypatch.setattr(native, "enabled", lambda: True)
        monkeypatch.setattr(plugin, "script_module", lambda name, **_: found[0])
        (tmp_path / "fake.lua").write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = 'local m = obj.module("fake")\nobj.alpha = m.alpha or 0.1\n'
        _run(_preview((tmp_path,)), body, KIND)
        snapshot = take_snapshot([KIND])
        found[0] = SimpleNamespace(path=tmp_path / "fake.aux2", names=())
        assert _run(_drawing(snapshot), body, KIND) == pytest.approx(0.5)
        assert snapshot.refused is None


class TestIndependentScan:
    def test_an_independent_scan_keeps_the_shared_definitions(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、別の置き場を単独で走査しただけで、共有の一覧の有効な定義が登録簿から消える"""
        good = tmp_path / "good"
        bad = tmp_path / "bad"
        good.mkdir()
        bad.mkdir()
        (good / "同じ.anm2").write_text("--track0:量,0,10,5\nobj.draw()\n", "utf-8")
        (bad / "同じ.anm2").write_text(
            "--track0:量,0,10,5\n--track0:量,0,10,5\nobj.draw()\n", "utf-8"
        )
        shared_catalog = ScriptCatalog(roots=(good,))
        shared_catalog.scan()
        set_script_catalog(shared_catalog)
        (identifier,) = shared_catalog.entries()
        assert registry.get(identifier) is not None
        alone = ScriptCatalog(roots=(bad,))
        alone.scan()
        assert identifier not in alone.entries()
        assert registry.get(identifier) is not None


@pytest.fixture(autouse=True)
def _no_snapshot_left() -> Iterator[None]:
    """使い回すランタイムに写しを残したまま、ほかの試験へ渡さない"""
    yield
    with runtime_module._IDLE_LOCK:
        for runtime in runtime_module._IDLE_RUNTIMES:
            assert runtime._snapshot is None


def test_only_drawn_scripts_are_taken() -> None:
    """壊れると、切った効果や置いていないシーンの台本まで写しへ入れ、描かない台本が
    プレビューの後に変わっただけで書き出しを断る"""
    from dataclasses import replace

    from sashimono.core.model import Clip, Effect, Project, ProjectSettings
    from sashimono.core.model.project import Scene
    from sashimono.core.model.timeline import Track, TrackKind
    from sashimono.core.timebase import FrameRate
    from sashimono.engine.package.plan import drawn_script_kinds

    def kind(name: str) -> str:
        return f"aviutl:{name}.anm2:0"

    def clip(*names: str, enabled: bool = True) -> Clip:
        effects = tuple(
            Effect(kind=kind(name), params={}, enabled=name != "切った") for name in names
        )
        return Clip(timeline_start=0, duration=30, effects=effects, enabled=enabled)

    def timeline_of(project: Project, *clips: Clip) -> object:
        tracks = tuple(
            Track(kind=TrackKind.MIXED, name=f"レイヤー {index}", clips=(each,))
            for index, each in enumerate(clips)
        )
        return replace(project.timeline, tracks=tracks)

    project = Project.create(ProjectSettings(frame_rate=FrameRate(30)))
    placed = Scene(name="置いた", timeline=timeline_of(project, clip("中")))  # type: ignore[arg-type]
    unplaced = Scene(name="置かない", timeline=timeline_of(project, clip("外")))  # type: ignore[arg-type]
    main = timeline_of(
        project,
        clip("本編", "切った"),
        clip("切ったクリップ", enabled=False),
        Clip(timeline_start=30, duration=30, scene_id=placed.id),
    )
    project = replace(project, timeline=main, scenes=(placed, unplaced))  # type: ignore[arg-type]
    assert drawn_script_kinds(project) == (kind("本編"), kind("中"))


class TestOnlyTheSnapshot:
    """写しがある間は写しに記録した物だけを使い、今のファイル・設定・名前の探索へ行かない"""

    def test_a_changed_dll_setting_refuses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、写しを取った後に DLL を読む設定を切ると、DLL の関数が無いまま書き上げる"""
        monkeypatch.setattr(native, "enabled", lambda: False)
        snapshot = ScriptSnapshot({}, roots=(tmp_path,), native_modules=True)
        _run(_drawing(snapshot), 'local m = obj.module("dll")\nobj.alpha = 0.5\n', KIND)
        assert snapshot.refused is not None

    @pytest.mark.parametrize("call", ["require", "obj.module"])
    def test_the_format_comes_from_the_snapshot(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog], call: str
    ) -> None:
        """壊れると、写した Lua のモジュールを DLL の頭へ書き換えただけで、写した本文を使わずに
        nil で描き上げる"""
        name = "helper.lua" if call == "require" else "helper.mod2"
        (tmp_path / name).write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = f'local h = {call}("helper")\nobj.alpha = h and h.alpha or 0.9\n'
        assert _run(_preview((tmp_path,)), body, KIND) == pytest.approx(0.5)
        snapshot = take_snapshot([KIND])
        (tmp_path / name).write_bytes(b"MZ\x90\x00 not lua any more")
        assert _run(_drawing(snapshot), body, KIND) == pytest.approx(0.5)
        assert snapshot.refused is None

    def test_a_recorded_plugin_is_read_from_its_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、写しに記録したプラグインを名前で探し直し、後から置かれた別のプラグインまで
        初期化する（その副作用は書き出しを断っても戻らない）"""
        library = tmp_path / "fake.aux2"
        library.write_bytes(b"MZ first")
        monkeypatch.setattr(native, "enabled", lambda: True)
        # 置き場の表に無いプラグインを選べるのは、全部を読んで探す設定の時だけ
        monkeypatch.setattr(plugin, "_scan_all", True)
        fake = SimpleNamespace(path=library, names=())
        monkeypatch.setattr(plugin, "script_module", lambda name, **_: fake)
        shared(main="obj.draw()\n")
        body = 'local m = obj.module("fake")\nobj.alpha = m and 0.5 or 0.1\n'
        _run(_preview(()), body, KIND)
        snapshot = take_snapshot([KIND])
        searched: list[str] = []
        read: list[Path] = []

        def search(name: str, **_: object) -> object:
            searched.append(name)
            return fake

        def at(path: Path, name: str, **_: object) -> object:
            read.append(path)
            return fake

        monkeypatch.setattr(plugin, "script_module", search)
        monkeypatch.setattr(plugin, "script_module_at", at)
        assert _run(_drawing(snapshot), body, KIND) == pytest.approx(0.5)
        assert searched == []
        assert read == [library.resolve()]
        assert snapshot.refused is None

    def test_reading_at_a_path_stays_in_the_plugin_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、写しに書かれた場所なら置き場の外の DLL でも読み込んで走らせる"""
        outside = tmp_path / "outside.aux2"
        outside.write_bytes(b"MZ")
        monkeypatch.setattr(native, "enabled", lambda: True)
        monkeypatch.setattr(plugin, "default_plugin_roots", lambda: (tmp_path / "Plugin",))

        def never(_path: Path) -> dict[str, object]:
            raise AssertionError("置き場の外を読んだ")

        monkeypatch.setattr(plugin, "_load", never)
        report = CompatibilityReport()
        assert plugin.script_module_at(outside, "fake", report=report) is None
        assert report.missing

    def test_a_dll_read_from_the_snapshot_is_recorded_later(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、書き出しで読んだ DLL の表を後のプレビューが使い回した時に記録せず、
        その DLL を差し替えても次の書き出しの始めに気付かない"""
        library = tmp_path / "dll.mod2"
        library.write_bytes(b"MZ the library")
        monkeypatch.setattr(native, "enabled", lambda: True)
        monkeypatch.setattr(native, "load", lambda path: SimpleNamespace(path=path, names=()))
        monkeypatch.setattr(runtime_module, "_PINNED_RUNTIMES", [])
        monkeypatch.setattr(ctypes.pythonapi, "Py_IncRef", lambda _obj: None)
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = 'local m = obj.module("dll")\nobj.alpha = m and 0.5 or 0.1\n'
        snapshot = take_snapshot([KIND])
        runtime = _drawing(snapshot)
        assert _run(runtime, body, KIND) == pytest.approx(0.5)
        assert KIND not in snapshot_module._runs
        runtime.use_snapshot(None)
        runtime.set_roots((tmp_path,))
        assert _run(runtime, body, KIND) == pytest.approx(0.5)
        assert str(library.resolve()) in snapshot_module._runs[KIND].files
        library.write_bytes(b"MZ another library")
        assert take_snapshot([KIND]).differs_from_preview()

    def test_repeated_requires_do_not_multiply_the_records(self, tmp_path: Path) -> None:
        """壊れると、前の段を 2 度 require するモジュールを重ねるだけで、控えが段の数だけ
        倍々に増え、Lua の命令数の上限の効かない所で固まる"""
        (tmp_path / "m0.lua").write_text("return {}\n", "utf-8")
        for level in range(1, 13):
            (tmp_path / f"m{level}.lua").write_text(
                f'require("m{level - 1}")\nrequire("m{level - 1}")\nreturn {{}}\n', "utf-8"
            )
        runtime = _preview((tmp_path,))
        _run(runtime, 'require("m12")\nobj.alpha = 0.5\n', KIND)
        top = runtime._deps[(tmp_path / "m12.lua").resolve()]
        assert len(top) <= 2 * 13

    def test_the_preview_records_are_copied_with_the_list(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、写しの後にプレビューが書き足した記録や、読み直しで消えた記録で比べる
        書き足しの最中なら辞書の大きさが変わって書き出しの始めが落ち、消えれば比べずに通す"""
        helper = tmp_path / "helper.lua"
        helper.write_text("return { alpha = 0.5 }\n", "utf-8")
        shared(main="obj.draw()\n")
        _run(_preview((tmp_path,)), USES_HELPER, KIND)
        helper.write_text("return { alpha = 1.0 }\n", "utf-8")
        snapshot = take_snapshot([KIND])
        snapshot_module.note_file(KIND, tmp_path / "later.lua", "後から", native=False)
        assert str(tmp_path / "later.lua") not in snapshot._preview[KIND].files
        snapshot_module.forget_runs()
        assert snapshot.differs_from_preview()
        # 子へは記録を渡さない（子は比べない）
        assert pickle.loads(pickle.dumps(snapshot))._preview == {}


def test_muted_tracks_and_track_effects_are_not_taken() -> None:
    """壊れると、ミュートしたトラックや、描く側が読まないトラック全体の効果の台本まで写しへ入れ、
    描かない台本の書き換えで書き出しを断る"""
    from dataclasses import replace

    from sashimono.core.model import Clip, Effect, Project, ProjectSettings
    from sashimono.core.model.timeline import Track, TrackKind
    from sashimono.core.timebase import FrameRate
    from sashimono.engine.package.plan import drawn_script_kinds

    def clip(name: str) -> Clip:
        effect = Effect(kind=f"aviutl:{name}.anm2:0", params={})
        return Clip(timeline_start=0, duration=30, effects=(effect,))

    track_effect = Effect(kind="aviutl:トラック.anm2:0", params={})
    tracks = (
        Track(kind=TrackKind.MIXED, name="映る", clips=(clip("映る"),), effects=(track_effect,)),
        Track(kind=TrackKind.MIXED, name="消音", clips=(clip("消音"),), muted=True),
    )
    project = Project.create(ProjectSettings(frame_rate=FrameRate(30)))
    project = project.with_timeline(replace(project.timeline, tracks=tracks))
    assert drawn_script_kinds(project) == ("aviutl:映る.anm2:0",)


class TestEighthReview:
    """写しに切り替える時の表・古いプレビューの記録・実パス・範囲・探す設定（8 回目）"""

    def test_a_lua_table_is_not_kept_as_a_dll(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、Lua として読んだ .mod2 を DLL へ書き換えた後も、写しで描く時に古い Lua の
        表を返し、写しに記録した DLL ではなく前の Lua の結果で描く"""
        module = tmp_path / "helper.mod2"
        module.write_text("return { alpha = 0.5 }\n", "utf-8")
        monkeypatch.setattr(native, "enabled", lambda: True)
        monkeypatch.setattr(native, "load", lambda path: SimpleNamespace(path=path, names=()))
        monkeypatch.setattr(runtime_module, "_PINNED_RUNTIMES", [])
        monkeypatch.setattr(ctypes.pythonapi, "Py_IncRef", lambda _obj: None)
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = 'local h = obj.module("helper")\nobj.alpha = h and h.alpha or 0.9\n'
        runtime = _preview((tmp_path,))
        assert _run(runtime, body, KIND) == pytest.approx(0.5)
        module.write_bytes(b"MZ now a library")
        snapshot_module.forget_runs()
        snapshot = take_snapshot([KIND])
        runtime.use_snapshot(snapshot)
        assert _run(runtime, body, KIND) == pytest.approx(0.9)

    def test_a_stale_preview_does_not_record_again(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、一覧を読み直した後に終わった古いプレビューが、捨てた記録を古い本文と
        モジュールで作り直し、次の書き出しが描かない古い物と比べて断る"""
        (tmp_path / "helper.lua").write_text("return { alpha = 0.5 }\n", "utf-8")
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        old = snapshot_module.run_epoch()
        snapshot_module.forget_runs()
        snapshot_module.note_run(KIND, entry, old)
        runtime = _preview((tmp_path,))
        state = ObjectState(image=blank_image(4, 4))
        assert not runtime.run(USES_HELPER, state, kind=KIND, epoch=old).failed
        assert KIND not in snapshot_module._runs
        # 今の世代で走らせた物は記録する
        _run(runtime, USES_HELPER, KIND)
        assert KIND in snapshot_module._runs

    def test_the_lookup_keeps_the_real_path(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、写しの後にモジュールの置き場のリンクを付け替えた時、写した本文の代わりに
        付け替えた先を読んで描く"""
        first = tmp_path / "first"
        second = tmp_path / "second"
        for folder, alpha in ((first, "0.5"), (second, "1.0")):
            folder.mkdir()
            (folder / "helper.lua").write_text(f"return {{ alpha = {alpha} }}\n", "utf-8")
        link = tmp_path / "link"
        _link(link, first)
        shared(main="obj.draw()\n", roots=(link,))
        _run(_preview((link,)), USES_HELPER, KIND)
        snapshot = pickle.loads(pickle.dumps(take_snapshot([KIND])))
        _unlink(link)
        _link(link, second)
        assert _run(_drawing(snapshot), USES_HELPER, KIND) == pytest.approx(0.5)

    def test_the_search_setting_is_taken_at_the_start(
        self, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、書き出しを始めた後に「全部を読んで探す」を入れた時、同じプロセスの書き出し
        だけが、始めには読まなかった汎用プラグインを初期化する"""
        monkeypatch.setattr(native, "enabled", lambda: True)
        monkeypatch.setattr(plugin, "_scan_all", False)
        asked: list[object] = []

        def search(name: str, **kwargs: object) -> None:
            asked.append(kwargs.get("all_plugins"))

        monkeypatch.setattr(plugin, "script_module", search)
        shared(main="obj.draw()\n")
        snapshot = take_snapshot([KIND])
        plugin.set_scan_all(True)
        _run(_drawing(snapshot), 'local m = obj.module("未知")\nobj.alpha = 0.5\n', KIND)
        assert asked == [False]


def _link(link: Path, target: Path) -> None:
    """フォルダのリンクを作る Windows は権限の要らないジャンクションで作る"""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return
    link.symlink_to(target, target_is_directory=True)


def _unlink(link: Path) -> None:
    if sys.platform == "win32":
        link.rmdir()
        return
    link.unlink()


def test_only_scripts_drawn_in_the_range_are_compared() -> None:
    """壊れると、書き出す範囲の外や、シーンの置いた区間の外にしか無い台本まで比べ、描かない
    台本の書き換えで書き出しを断る"""
    from dataclasses import replace
    from fractions import Fraction

    from sashimono.core.model import Clip, Effect, Project, ProjectSettings
    from sashimono.core.model.project import Scene
    from sashimono.core.model.timeline import Track, TrackKind
    from sashimono.core.timebase import FrameRate
    from sashimono.engine.package.plan import drawn_script_kinds

    def kind(name: str) -> str:
        return f"aviutl:{name}.anm2:0"

    def clip(name: str, start: int) -> Clip:
        effect = Effect(kind=kind(name), params={})
        return Clip(timeline_start=start, duration=30, effects=(effect,))

    def timeline_of(project: Project, *clips: Clip) -> Any:
        tracks = tuple(
            Track(kind=TrackKind.MIXED, name=f"レイヤー {index}", clips=(each,))
            for index, each in enumerate(clips)
        )
        return replace(project.timeline, tracks=tracks)

    project = Project.create(ProjectSettings(frame_rate=FrameRate(30)))
    # シーンの 0〜30 と 60〜90 に台本 置いたクリップは頭を 2 秒（60 コマ）進めて 30 コマだけ見せる
    scene = Scene(name="場面", timeline=timeline_of(project, clip("前半", 0), clip("後半", 60)))
    placed = Clip(timeline_start=0, duration=30, scene_id=scene.id, source_in=Fraction(2))
    main = timeline_of(project, placed, clip("範囲の外", 100), clip("範囲の中", 10))
    project = replace(project, timeline=main, scenes=(scene,))
    # 描き始める前に比べるのは、範囲に重なる本編のクリップの台本だけ シーンの中は描く側が
    # 走らせる所で見る（置いた区間から数えると、倍速で飛ばすコマの台本まで数える）
    assert drawn_script_kinds(project, (0, 30)) == (kind("範囲の中"),)
    # 範囲を渡さなければ時刻では絞らない（写しに入れる台本）
    assert set(drawn_script_kinds(project)) == {
        kind("前半"),
        kind("後半"),
        kind("範囲の外"),
        kind("範囲の中"),
    }


class TestNinthReview:
    """描く側で比べる・読み直しの後・探した結果の分け方・読み込み済みの DLL（9 回目）"""

    def test_a_script_drawn_only_for_the_transition_is_refused(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、範囲の外の台本を切り替えの前の場面のために描き直す時、プレビューの後に
        書き換わった台本で書き出す（範囲で数えた台本だけを比べるため）"""
        from dataclasses import replace

        from sashimono.core.model import (
            Clip,
            Effect,
            GeneratedSource,
            Project,
            ProjectSettings,
            Track,
            TrackKind,
        )
        from sashimono.core.timebase import FrameRate
        from sashimono.effects.sources import TRANSITION
        from sashimono.engine.gpu import GLContextError, OffscreenGLContext
        from sashimono.engine.package.plan import drawn_script_kinds
        from sashimono.engine.render import FrameRenderer

        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        snapshot_module.note_run(KIND, entry)
        script_catalog().add_text(KIND, "obj.alpha = 0.5\nobj.draw()\n")

        def fill(color: tuple[float, ...]) -> GeneratedSource:
            return GeneratedSource(kind="shape", params={"shape": "background", "color": color})

        effect = Effect(kind=KIND, params={})
        scenes = Track(
            TrackKind.VIDEO,
            "V1",
            (
                Clip(timeline_start=0, duration=15, source=fill((1, 0, 0, 1)), effects=(effect,)),
                Clip(timeline_start=15, duration=15, source=fill((0, 0, 1, 1))),
            ),
        )
        change = Clip(timeline_start=10, duration=10, source=TRANSITION.create(style="fade"))
        base = Project.create(ProjectSettings(width=32, height=18, frame_rate=FrameRate(30)))
        tracks = (scenes, Track(TrackKind.VIDEO, "V2", (change,)))
        project = base.with_timeline(replace(base.timeline, tracks=tracks))
        snapshot = take_snapshot(drawn_script_kinds(project))
        # 範囲の 15〜20 に重なるクリップは X を持たない 描き始める前には断らない
        assert not snapshot.differs_from_preview(drawn_script_kinds(project, (15, 20)))
        try:
            context = OffscreenGLContext()
        except GLContextError as exc:
            pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
        renderer = FrameRenderer(project, context=context, scripts=snapshot)
        try:
            renderer.render(17)
        finally:
            renderer.close()
            context.release()
        # 前の場面を 14 コマ目で描き直すので X を走らせる そこで断る
        assert snapshot.differed == KIND
        assert snapshot.stopped()

    def test_a_reload_is_not_the_same_as_seeing_the_new_picture(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、台本を読み直しただけで前の記録が消え、新しい絵を一度もプレビューで見ずに
        書き出せる 同じ物なら通し、プレビューで描き直せば通す"""
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        snapshot_module.note_run(KIND, entry)
        snapshot_module.forget_runs()
        assert not take_snapshot([KIND]).differs_from_preview()
        changed = script_catalog().add_text(KIND, "obj.alpha = 0.5\nobj.draw()\n")
        snapshot_module.forget_runs()
        assert take_snapshot([KIND]).differs_from_preview()
        snapshot_module.note_run(KIND, changed, snapshot_module.run_epoch())
        assert not take_snapshot([KIND]).differs_from_preview()

    def test_a_previewed_script_that_was_removed_is_refused(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、プレビューで描いた台本が一覧から消えても比べずに通し、走らない台本の代わりの
        絵で書き出す"""
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        snapshot_module.note_run(KIND, entry)
        shared(other="obj.draw()\n")
        snapshot_module.forget_runs()
        assert take_snapshot([KIND]).differs_from_preview()

    def test_the_plugin_search_is_kept_apart_by_its_setting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、全部を読んで探した結果を、全部を読まない設定の写しの書き出しが返し、
        同じ写しの子（自分では全部を読まない）と違う物で描く"""
        root = tmp_path / "Plugin"
        root.mkdir()
        (root / "ほか.aux2").write_bytes(b"MZ")
        found: Any = SimpleNamespace(path=root / "ほか.aux2", names=())
        monkeypatch.setattr(plugin, "enabled", lambda: True)
        monkeypatch.setattr(native, "supported", lambda: True)
        monkeypatch.setattr(plugin, "default_plugin_roots", lambda: (root,))
        monkeypatch.setattr(plugin, "_load", lambda _path: {"未知": found})
        plugin.forget()
        try:
            assert plugin.script_module("未知", all_plugins=True) is found
            assert plugin.script_module("未知", all_plugins=False) is None
        finally:
            plugin.forget()

    def test_problems_are_told_when_reading_at_a_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、写しに記録したプラグインを場所で読む時に、使えなかった登録の理由が記録に
        残らない 同じ器へは重ねない"""
        root = tmp_path / "Plugin"
        root.mkdir()
        library = root / "板.aux2"
        library.write_bytes(b"MZ")
        found: Any = SimpleNamespace(path=library, names=())

        def load(path: Path) -> dict[str, object]:
            plugin._problems[path.resolve()] = ["名前の無い登録は使わない"]
            return {"板": found}

        monkeypatch.setattr(plugin, "enabled", lambda: True)
        monkeypatch.setattr(plugin, "default_plugin_roots", lambda: (root,))
        monkeypatch.setattr(plugin, "_load", load)
        monkeypatch.setattr(plugin, "_problems", {})
        report = CompatibilityReport()
        assert plugin.script_module_at(library, "板", report=report) is found
        assert plugin.script_module_at(library, "板", report=report) is found
        assert report.missing["名前の無い登録は使わない"] == 1
        other = CompatibilityReport()
        plugin.script_module_at(library, "板", report=other)
        assert other.missing["名前の無い登録は使わない"] == 1

    def test_a_loaded_dll_that_differs_from_the_file_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、読み込んだ後に差し替えた DLL を、今のファイルが写しと同じなので通し、
        このプロセスに残る前の中身で描く（新しく読む子とは違う絵になる）"""
        library = tmp_path / "板.mod2"
        library.write_bytes(b"MZ new")
        copied = snapshot_module.read_module(library, native=True)
        snapshot = ScriptSnapshot({}, files={str(library): copied})
        monkeypatch.setattr(native, "_loaded_digests", {library.resolve(): "前の中身"})
        assert not snapshot.check_native(library)
        assert snapshot.refused is not None and "読み込み済み" in snapshot.refused
        plugged = ScriptSnapshot({}, plugins={"板": (str(library), copied.digest)})
        assert not plugged.check_plugin("板")
        assert plugged.refused is not None and "読み込み済み" in plugged.refused
        # 読み込んだ時と同じ中身なら通す
        monkeypatch.setattr(native, "_loaded_digests", {library.resolve(): copied.digest})
        assert ScriptSnapshot({}, files={str(library): copied}).check_native(library)

    def test_a_dll_swapped_between_the_check_and_the_load_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、読む前の照らしの後、読み込むまでの間に差し替えた DLL を読み込み、写しと違う
        中身で描く（読み込んだ時の要約は覚えるのに、写しと比べ直さない）"""
        library = tmp_path / "板.mod2"
        library.write_bytes(b"MZ copied")
        copied = snapshot_module.read_module(library, native=True)
        snapshot = ScriptSnapshot({}, files={str(library): copied})
        loaded: dict[Path, str] = {}
        monkeypatch.setattr(native, "_loaded_digests", loaded)
        monkeypatch.setattr(native, "enabled", lambda: True)

        def load(path: Path) -> SimpleNamespace:
            # 照らした後に差し替わり、読み込んだのは別の中身だった
            loaded[Path(path).resolve()] = "差し替えた中身"
            return SimpleNamespace(path=path, names=())

        monkeypatch.setattr(native, "load", load)
        monkeypatch.setattr(runtime_module, "_PINNED_RUNTIMES", [])
        runtime = LuaScriptRuntime(report=CompatibilityReport())
        runtime._snapshot = snapshot
        assert runtime._native_module(library, "板") is None
        assert snapshot.refused is not None and "読み込み済み" in snapshot.refused

    @pytest.mark.skipif(sys.platform != "win32", reason="DLL を読み込むのは Windows だけ")
    def test_the_dll_cannot_be_rewritten_while_it_is_loaded(self, tmp_path: Path) -> None:
        """壊れると、要約を作ってから読み込むまでの間に別のプロセスが DLL を書き換えられ、
        覚えた要約と読み込んだ中身が違う"""
        library = tmp_path / "板.mod2"
        library.write_bytes(b"MZ held")
        with native.held_for_load(library.resolve()) as digest:
            with pytest.raises(PermissionError):
                library.write_bytes(b"MZ swapped")
            with pytest.raises(PermissionError):
                library.replace(tmp_path / "退けた.mod2")
            # 読み込む側（読むだけの共有）は開ける
            assert library.read_bytes() == b"MZ held"
        assert digest == hashlib.sha256(b"MZ held").hexdigest()
        # 読み込み終えたら放す
        library.write_bytes(b"MZ swapped")


def test_a_scene_reached_deep_first_is_walked_again_from_a_shallow_place() -> None:
    """壊れると、同じシーンへ先に深い所から着いて中のシーンを数えずに終えた後、浅い所から
    着いても数え直さず、描く側が浅い所から描く台本を写しに入れない"""
    from dataclasses import replace

    from sashimono.core.model import Clip, Effect, Project, ProjectSettings
    from sashimono.core.model.project import Scene
    from sashimono.core.model.timeline import Track, TrackKind
    from sashimono.core.projection import MAX_SCENE_DEPTH
    from sashimono.core.timebase import FrameRate
    from sashimono.engine.package.plan import drawn_script_kinds

    project = Project.create(ProjectSettings(frame_rate=FrameRate(30)))

    def timeline_of(*clips: Clip) -> Any:
        tracks = tuple(
            Track(kind=TrackKind.MIXED, name=f"レイヤー {index}", clips=(each,))
            for index, each in enumerate(clips)
        )
        return replace(project.timeline, tracks=tracks)

    def placing(scene: Scene) -> Clip:
        return Clip(timeline_start=0, duration=30, scene_id=scene.id)

    effect = Effect(kind="aviutl:奥.anm2:0", params={})
    inner = Scene(
        name="奥", timeline=timeline_of(Clip(timeline_start=0, duration=30, effects=(effect,)))
    )
    middle = Scene(name="中", timeline=timeline_of(placing(inner)))
    chain = [middle]
    # 本編 → 1 → … → 中 が深さの上限ちょうどになるよう、間にシーンを挟む
    for index in range(MAX_SCENE_DEPTH - 1):
        chain.append(Scene(name=f"間 {index}", timeline=timeline_of(placing(chain[-1]))))
    main = timeline_of(placing(chain[-1]), placing(middle))
    project = replace(project, timeline=main, scenes=(inner, *chain))
    assert drawn_script_kinds(project) == ("aviutl:奥.anm2:0",)


class TestEleventhReview:
    """探すフォルダの要約と、単独の代用符号（f1e6c8c3 へのレビュー）"""

    def test_the_folder_searched_for_modules_is_in_the_digest(
        self, shared: Callable[..., ScriptCatalog], tmp_path: Path
    ) -> None:
        """壊れると、同じ名前と本文の台本が別の置き場から選ばれた時に違いを見逃し、プレビューと
        違うフォルダの共通処理で書き出す 本体の台本は探さないのでフォルダを見ない"""
        from dataclasses import replace

        from sashimono.compat.aviutl.snapshot import entry_digest

        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        moved = replace(entry, folder=tmp_path / "別の置き場")
        assert entry_digest(moved) != entry_digest(replace(entry, folder=tmp_path / "置き場"))
        builtin = replace(entry, builtin=True)
        assert entry_digest(replace(builtin, folder=tmp_path / "a")) == entry_digest(
            replace(builtin, folder=tmp_path / "b")
        )

    def test_a_lone_surrogate_in_text_lua_does_not_stop_the_export(self) -> None:
        """壊れると、単独の代用符号を含む字幕に埋め込んだ Lua があるだけで、書き出しの始めが
        例外で落ちる 違う符号は違う名前になる"""
        from sashimono.compat.aviutl.snapshot import embedded_kind

        first = embedded_kind('\ud800<?mes("a")?>')
        second = embedded_kind('\ud801<?mes("a")?>')
        assert first.startswith("aviutl-text:") and first != second
        state = ObjectState(image=blank_image(1, 1))
        LuaScriptRuntime(report=CompatibilityReport()).expand_text('\ud800<?mes("a")?>', state)


class TestTenthReview:
    """前の写し方・読み込み済みの要約・埋め込みの Lua・範囲の目安・記録の残し方（10 回目）"""

    def test_an_old_script_keeps_the_old_fill(self) -> None:
        """壊れると、前からある台本の obj.effect("単色化") が AviUtl2 の効き方と省略値（明るさを
        保つ）で塗られ、保存済みの作品が台本を変えずに淡い色へ変わる"""
        from sashimono.compat.aviutl.mapping import script_filter_effects

        (old,) = script_filter_effects("単色化", {"color": 0xFF0000})
        assert old.params.get("keep_luma") is False
        assert old.params.get("manner", "native") == "native"
        (kept,) = script_filter_effects("単色化", {"color": 0xFF0000, "輝度を保持する": 1})
        assert kept.params.get("keep_luma") is True
        assert kept.params.get("manner", "native") == "native"
        (builtin,) = script_filter_effects("単色化", {"color": 0xFF0000}, builtin=True)
        assert builtin.params.get("keep_luma") is True
        assert builtin.params.get("manner") == "aviutl"

    def test_only_a_builtin_script_asks_for_the_aviutl_manner(self) -> None:
        """壊れると、本体の台本の単色化 も前の写し方になり、本体のシーンチェンジが AviUtl2 と
        違う色で塗る（前からある台本は前の写し方のまま）"""
        body = 'obj.effect("単色化", "color", 0xff0000)\nobj.effect("単色化", "color", 0x00ff00)\n'
        for builtin in (False, True):
            state = ObjectState(image=blank_image(4, 4))
            runtime = LuaScriptRuntime(report=CompatibilityReport())
            assert not runtime.run(body, state, builtin=builtin).failed
            assert {request.builtin for request in state.effects} == {builtin}
            # 重ねた 単色化 を後の物だけにするのも本体の台本だけ
            assert len(state.effects) == (1 if builtin else 2)

    def test_the_preview_records_the_loaded_dll(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、差し替えた後に別の描画係が読み込み済みの DLL を使った時、前の中身で描いた
        結果に新しいファイルの要約を記録し、書き出しの始めに違いを見逃す"""
        library = tmp_path / "dll.mod2"
        library.write_bytes(b"MZ the new library")
        monkeypatch.setattr(native, "enabled", lambda: True)
        monkeypatch.setattr(native, "load", lambda path: SimpleNamespace(path=path, names=()))
        monkeypatch.setattr(native, "_loaded_digests", {library.resolve(): "読み込んだ時の中身"})
        monkeypatch.setattr(runtime_module, "_PINNED_RUNTIMES", [])
        monkeypatch.setattr(ctypes.pythonapi, "Py_IncRef", lambda _obj: None)
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = 'local m = obj.module("dll")\nobj.alpha = m and 0.5 or 0.1\n'
        assert _run(_preview((tmp_path,)), body, KIND) == pytest.approx(0.5)
        digest, is_native = snapshot_module._runs[KIND].files[str(library.resolve())]
        assert (digest, is_native) == ("読み込んだ時の中身", True)
        assert take_snapshot([KIND]).differs_from_preview()

    def test_a_module_read_from_text_lua_is_taken(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、テキストに埋め込んだ Lua が読んだモジュールを記録も写しもせず、プレビューの
        後に書き換えたモジュールで字幕を書き出す Lua を使わない作品には何も足さない"""
        from dataclasses import replace

        from sashimono.compat.aviutl.snapshot import embedded_kind
        from sashimono.core.model import Clip, GeneratedSource, Project
        from sashimono.core.model.timeline import Track, TrackKind
        from sashimono.engine.package.plan import drawn_script_kinds

        helper = tmp_path / "helper.lua"
        helper.write_text('return { text = "旧" }\n', "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        text = '<?mes(require("helper").text)?>'
        kind = embedded_kind(text)
        state = ObjectState(image=blank_image(1, 1))
        assert _preview((tmp_path,)).expand_text(text, state) == "旧"
        assert str(helper.resolve()) in snapshot_module._runs[kind].files

        def project_with(words: str) -> Project:
            source = GeneratedSource(kind="text", params={"text": words})
            clip = Clip(timeline_start=0, duration=10, source=source)
            base = Project.create()
            tracks = (Track(kind=TrackKind.VIDEO, clips=(clip,)),)
            return base.with_timeline(replace(base.timeline, tracks=tracks))

        assert drawn_script_kinds(project_with(text)) == (kind,)
        assert drawn_script_kinds(project_with("Lua の無い字幕")) == ()
        snapshot = take_snapshot(drawn_script_kinds(project_with(text)))
        assert not snapshot.differs_from_preview()
        assert _drawing(snapshot).expand_text(text, ObjectState(image=blank_image(1, 1))) == "旧"
        helper.write_text('return { text = "新" }\n', "utf-8")
        assert take_snapshot([kind]).differs_from_preview()

    def test_a_module_read_from_field_lua_is_taken(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、作品の欄の Lua が require で読んだモジュールを記録も写しもせず、書き出しの
        途中で書き換えたモジュールで、確かめた絵と違う動画を黙って書く（PR #649 の Codex P2）"""
        from dataclasses import replace

        from sashimono.compat.aviutl.snapshot import field_lua_kind
        from sashimono.core.model import Project
        from sashimono.core.model.timeline import Track, TrackKind
        from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE
        from sashimono.engine.package.plan import drawn_script_kinds

        helper = tmp_path / "helper.lua"
        helper.write_text("return { alpha = 0.25 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = 'obj.alpha = require("helper").alpha\n'
        kind = field_lua_kind(body)
        field = Effect(kind=SCRIPT_CONTROL_KIND, params={SCRIPT_SOURCE: body})

        def alpha(catalog: ScriptCatalog | ScriptSnapshot) -> float:
            stage = ScriptStage(catalog, screen=(8, 8))
            try:
                (draw,) = stage.run(
                    Clip(timeline_start=0, duration=10),
                    (field,),
                    blank_image(4, 4),
                    frame=0,
                    fps=30.0,
                )
            finally:
                stage.close()
            return float(draw.alpha)

        assert alpha(script_catalog()) == pytest.approx(0.25)
        assert str(helper.resolve()) in snapshot_module._runs[kind].files
        clip = Clip(timeline_start=0, duration=10, effects=(field,))
        base = Project.create()
        project = base.with_timeline(
            replace(base.timeline, tracks=(Track(kind=TrackKind.VIDEO, clips=(clip,)),))
        )
        assert kind in drawn_script_kinds(project)
        snapshot = take_snapshot(drawn_script_kinds(project))
        assert not snapshot.differs_from_preview()
        # 書き出しの途中で書き換えても、写しを取った時の中身で描く
        helper.write_text("return { alpha = 0.75 }\n", "utf-8")
        assert alpha(snapshot) == pytest.approx(0.25)
        # 書き換えた後に写しを取り直すと、プレビューと違うので断る
        assert take_snapshot([kind]).differs_from_preview()

    def test_field_lua_keeps_reading_the_snapshot_on_later_frames(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、欄の Lua のランタイムが走り終えて写しを外した後、同じ描く係の次のコマから
        今のファイルのモジュールを読み、書き出しの途中の書き換えが絵に混ざる
        （#666 の CodeRabbit）"""
        from sashimono.compat.aviutl.snapshot import field_lua_kind
        from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE

        helper = tmp_path / "helper.lua"
        helper.write_text("return { alpha = 0.25 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = 'obj.alpha = require("helper").alpha\n'
        field = Effect(kind=SCRIPT_CONTROL_KIND, params={SCRIPT_SOURCE: body})
        preview = ScriptStage(script_catalog(), screen=(8, 8))
        try:
            preview.run(
                Clip(timeline_start=0, duration=10), (field,), blank_image(4, 4), frame=0, fps=30.0
            )
        finally:
            preview.close()
        snapshot = take_snapshot([field_lua_kind(body)])
        assert not snapshot.differs_from_preview()
        helper.write_text("return { alpha = 0.75 }\n", "utf-8")
        stage = ScriptStage(snapshot, screen=(8, 8))
        try:
            seen = [
                float(
                    stage.run(
                        Clip(timeline_start=0, duration=10),
                        (field,),
                        blank_image(4, 4),
                        frame=frame,
                        fps=30.0,
                    )[0].alpha
                )
                for frame in range(3)
            ]
        finally:
            stage.close()
        assert seen == pytest.approx([0.25, 0.25, 0.25])

    @pytest.mark.parametrize("held", [True, False])
    def test_a_held_field_lua_does_not_stop_the_export(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog], held: bool
    ) -> None:
        """壊れると、作品が止めていて描く側が走らせない欄の Lua まで書き出しの前の照らしに数え、
        読むモジュールの書き換えだけで書き出しを断る 止めたままでは描き直しても記録を新しく
        できない（#666 の CodeRabbit） 止めていない欄は今までどおり断る"""
        from dataclasses import replace

        from sashimono.compat.aviutl.catalog import field_lua_allowed, set_field_lua_allowed
        from sashimono.core.model import Project
        from sashimono.core.model.timeline import Track, TrackKind
        from sashimono.effects.script_control import SCRIPT_CONTROL_KIND, SCRIPT_SOURCE
        from sashimono.engine.encode.exporter import ExportError, export_snapshot

        helper = tmp_path / "helper.lua"
        helper.write_text("return { alpha = 0.25 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        body = 'obj.alpha = require("helper").alpha\n'
        field = Effect(kind=SCRIPT_CONTROL_KIND, params={SCRIPT_SOURCE: body})
        # 前に許してプレビューで走らせた
        stage = ScriptStage(script_catalog(), screen=(8, 8))
        try:
            stage.run(
                Clip(timeline_start=0, duration=10), (field,), blank_image(4, 4), frame=0, fps=30.0
            )
        finally:
            stage.close()
        helper.write_text("return { alpha = 0.75 }\n", "utf-8")
        clip = Clip(timeline_start=0, duration=10, effects=(field,))
        base = Project.create()
        project = replace(
            base.with_timeline(
                replace(base.timeline, tracks=(Track(kind=TrackKind.VIDEO, clips=(clip,)),))
            ),
            field_lua_held=held,
        )
        before = field_lua_allowed()
        set_field_lua_allowed(False)
        try:
            if held:
                export_snapshot(project)
            else:
                with pytest.raises(ExportError):
                    export_snapshot(project)
        finally:
            set_field_lua_allowed(before)

    def test_a_fill_manner_that_is_not_a_word_is_saved(self) -> None:
        """壊れると、効き方の欄が文字でない（アニメーションの値・数の並び）作品を保存し直す時に
        hash できずに落ち、前は保存できた作品が保存できない"""
        from dataclasses import replace

        from sashimono.core.io.serialize import FORMAT_VERSION, project_to_dict
        from sashimono.core.model import AnimatedValue, Clip, Effect, ParamValue, Project
        from sashimono.core.model.timeline import Track, TrackKind

        manners: tuple[ParamValue, ...] = (AnimatedValue(0.0), (1.0, 2.0))
        for manner in manners:
            effect = Effect(kind="fill", params={"manner": manner})
            clip = Clip(timeline_start=0, duration=10, effects=(effect,))
            base = Project.create()
            tracks = (Track(kind=TrackKind.VIDEO, clips=(clip,)),)
            project = base.with_timeline(replace(base.timeline, tracks=tracks))
            assert project_to_dict(project)["version"] == FORMAT_VERSION == 10

    def test_the_range_check_leaves_scenes_and_groups_to_the_drawing(self) -> None:
        """壊れると、倍速のシーンで飛ばすコマだけにある台本や、当てる相手の無い所のグループ制御の
        台本まで描き始める前に比べ、描かない台本の書き換えで書き出しを断る"""
        from dataclasses import replace
        from fractions import Fraction

        from sashimono.core.model import Clip, Effect, GeneratedSource, Project
        from sashimono.core.model.project import Scene
        from sashimono.core.model.timeline import GROUP_KIND, Track, TrackKind

        def kind(name: str) -> str:
            return f"aviutl:{name}.anm2:0"

        def clip(name: str, start: int, duration: int, **fields: Any) -> Clip:
            effect = Effect(kind=kind(name), params={})
            return Clip(timeline_start=start, duration=duration, effects=(effect,), **fields)

        base = Project.create()

        def timeline_of(*clips: Clip) -> Any:
            tracks = tuple(
                Track(kind=TrackKind.VIDEO, name=f"レイヤー {index}", clips=(each,))
                for index, each in enumerate(clips)
            )
            return replace(base.timeline, tracks=tracks)

        from sashimono.engine.package.plan import drawn_script_kinds

        scene = Scene(name="倍速", timeline=timeline_of(clip("飛ばす", 1, 1)))
        placed = Clip(timeline_start=0, duration=2, scene_id=scene.id, speed=Fraction(2))
        group = clip("グループ", 0, 30, source=GeneratedSource(kind=GROUP_KIND, params={}))
        project = replace(
            base, timeline=timeline_of(placed, group, clip("本編", 10, 10)), scenes=(scene,)
        )
        assert drawn_script_kinds(project, (0, 2)) == ()
        assert drawn_script_kinds(project, (15, 30)) == (kind("本編"),)
        # 写しに入れる数え方（範囲なし）は、シーンの中もグループの台本も数える
        assert set(drawn_script_kinds(project)) == {kind("飛ばす"), kind("グループ"), kind("本編")}

    def test_a_plugin_chosen_by_the_full_search_is_checked_at_the_start(
        self, shared: Callable[..., ScriptCatalog], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、全部を読んで探すのを切った後の書き出しが、前のプレビューで全部を読んで選んだ
        プラグインを写しへ引き継いで初期化する"""
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        monkeypatch.setattr(plugin, "_scan_all", False)
        snapshot_module.note_plugin(KIND, "未知", "C:/Plugin/ほか.aux2", "要約")
        snapshot_module.note_run(KIND, entry)
        snapshot = take_snapshot([KIND])
        assert snapshot.plugin("未知") == (True, None)
        assert snapshot.differs_from_preview()

    def test_a_second_reload_keeps_the_last_finished_record(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、読み直しを続けた時、描きかけの新しい記録で前に描き終えた記録を上書きし、
        利用者が最後に確かめた物と比べずに書き出す"""
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        snapshot_module.note_run(KIND, entry)
        snapshot_module.forget_runs()
        key: snapshot_module.LookupKey = ("", "helper", (".lua",))
        snapshot_module.note_lookup(KIND, key, None, snapshot_module.run_epoch())
        snapshot_module.forget_runs()
        script_catalog().add_text(KIND, "obj.alpha = 0.5\nobj.draw()\n")
        assert take_snapshot([KIND]).differs_from_preview()

    def test_the_fallback_drawn_for_a_removed_script_can_be_exported(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、前に描けた台本が無くなった後、代わりの描き方をプレビューで確かめ直しても
        記録する道が無く、いつまでも書き出せない 台本が戻れば違う物として断る"""
        from sashimono.core.model import Clip, Effect
        from sashimono.engine.render.scripts import ScriptStage

        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        snapshot_module.note_run(KIND, entry)
        shared(other="obj.draw()\n")
        snapshot_module.forget_runs()
        assert take_snapshot([KIND]).differs_from_preview()
        stage = ScriptStage(script_catalog(), screen=(8, 8))
        try:
            stage.run(
                Clip(timeline_start=0, duration=10),
                (Effect(kind=KIND, params={}),),
                blank_image(4, 4),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        assert not take_snapshot([KIND]).differs_from_preview()
        script_catalog().add_text(KIND, "obj.draw()\n")
        assert take_snapshot([KIND]).differs_from_preview()


#: 頭にピクセルシェーダを持ち、obj.pixelshader で描く利用者の台本
SHADED = """--[[pixelshader@paint:
Texture2D before : register(t0);
float4 paint(float4 pos : SV_Position) : SV_Target {
    return before[int2(pos.xy)];
}
]]
obj.pixelshader("paint","object",{"object"},{},"copy")
"""


#: 1 コマ目（frame 0）だけ登録したシェーダを呼び、ほかのコマは登録の無い名前を呼ぶ台本
#: 名前の無いシェーダは代わりの描き方（飛ばす）になる（PR #646 の CodeRabbit の指摘の例）
BY_FRAME = SHADED.replace(
    'obj.pixelshader("paint","object",{"object"},{},"copy")\n',
    "if obj.frame == 0 then\n"
    '  obj.pixelshader("paint","object",{"object"},{},"copy")\n'
    "else\n"
    '  obj.pixelshader("missing","object",{"object"},{},"copy")\n'
    "end\n",
)


#: 長さ 10 のクリップでだけ登録したシェーダを呼び、ほかの長さでは登録の無い名前を呼ぶ台本
BY_LENGTH = BY_FRAME.replace("if obj.frame == 0 then", "if obj.totalframe == 10 then")


def _gpu(*args: object) -> np.ndarray:
    """GPU の代わり 出力先の大きさの不透明な赤を返す"""
    size = args[2]
    assert isinstance(size, tuple)
    image = np.zeros((int(size[1]), int(size[0]), 4), dtype=np.float32)
    image[..., 0] = 1.0
    image[..., 3] = 1.0
    return image


class TestTheGpuSeenInThePreview:
    """プレビューで描いた時の GPU の描き方を、書き出しと比べる（PR #646 の CodeRabbit の講評）"""

    CLIP = Clip(timeline_start=0, duration=10)
    EFFECT = Effect(kind=KIND, params={})

    def _draw(
        self,
        catalog: ScriptCatalog | ScriptSnapshot,
        *,
        frame: int = 0,
        run_shader: Callable[..., np.ndarray] | None = None,
        clip: Clip | None = None,
    ) -> None:
        stage = ScriptStage(catalog, screen=(8, 8), run_shader=run_shader)
        try:
            stage.run(clip or self.CLIP, (self.EFFECT,), blank_image(4, 4), frame=frame, fps=30.0)
        finally:
            stage.close()

    def _preview_once(self, **options: Any) -> None:
        self._draw(script_catalog(), **options)

    def test_changing_the_gpu_setting_after_the_preview_is_refused(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、利用者の台本の GPU の設定を変えた直後に、プレビューで確かめた代わりの
        描き方の絵ではなく GPU で描いた絵（台本は同じ）を書き出す"""
        shared(main=SHADED)
        catalog_module.set_user_shader_setting(False)
        self._preview_once()
        assert not take_snapshot([KIND]).differs_from_preview()
        catalog_module.set_user_shader_setting(True)
        assert take_snapshot([KIND]).differs_from_preview()
        # 新しい設定でプレビューを描き直せば通す
        self._preview_once()
        assert not take_snapshot([KIND]).differs_from_preview()

    def test_a_script_without_shaders_is_not_refused_by_the_setting(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、シェーダも DLL も使わない台本まで GPU や DLL の設定を変えるたびに断り、
        描き直すまで書き出せない"""
        shared(main="obj.draw()\n")
        catalog_module.set_user_shader_setting(False)
        saved = native.enabled()
        native.set_enabled(False)
        try:
            self._preview_once()
            catalog_module.set_user_shader_setting(True)
            native.set_enabled(True)
            assert not take_snapshot([KIND]).differs_from_preview()
        finally:
            native.set_enabled(saved)

    def test_a_partly_refused_run_is_told_from_a_fully_refused_one(self) -> None:
        """壊れると、走った物の絵が残る一部だけ飛ばした描き方（赤）と、全部飛ばした描き方（黒）が
        同じ ``fallback`` に見え、プレビューは赤で書き出しは黒の映像を確かめた物として書き上げる"""
        source = SHADED + 'obj.pixelshader("missing","object",{"object"},{},"copy")\n'
        runtime = LuaScriptRuntime(report=CompatibilityReport(), run_shader=_gpu)
        partly = runtime.run(source, ObjectState(image=blank_image(4, 4)))
        fully = runtime.run(source, ObjectState(image=blank_image(4, 4)), allow_shaders=False)
        assert partly.shader_outcome == ("gpu", "fallback")
        assert fully.shader_outcome == ("fallback", "fallback")
        # シーンチェンジを真ん中で入れ替える形へ戻すのは、どちらも 1 つでも飛ばした時のまま
        assert partly.shader_refused and fully.shader_refused

    def test_a_lua_error_still_carries_the_shader_outcome(self) -> None:
        """壊れると、プレビューは GPU で描いて通り、書き出しはシェーダを飛ばした後の assert で
        止まった時に、描き方を比べずに代わりの描き方で書き上げる"""
        source = SHADED + 'error("止まる")\n'
        runtime = LuaScriptRuntime(report=CompatibilityReport(), run_shader=_gpu)
        ran = runtime.run(source, ObjectState(image=blank_image(4, 4)))
        refused = runtime.run(source, ObjectState(image=blank_image(4, 4)), allow_shaders=False)
        assert ran.failed and ran.shader_outcome == ("gpu",)
        assert refused.failed and refused.shader_outcome == ("fallback",)

    def test_only_the_same_condition_is_compared(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、コマでシェーダを呼び分ける台本で、別のコマのプレビューの描き方と比べて、
        台本も設定も変えていない作品の書き出しを断る"""
        shared(main=BY_FRAME)
        catalog_module.set_user_shader_setting(True)
        # 2 コマ目（登録の無い名前 代わりの描き方）だけをプレビューで描く
        self._preview_once(frame=1, run_shader=_gpu)
        snapshot = take_snapshot([KIND])
        assert not snapshot.differs_from_preview()
        child = pickle.loads(pickle.dumps(snapshot))
        # 1 コマ目はプレビューで描いていない GPU で描いても比べない
        self._draw(child, frame=0, run_shader=_gpu)
        self._draw(child, frame=1, run_shader=_gpu)
        assert child.differed is None

    def test_a_different_outcome_under_the_same_condition_is_refused(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、許しは同じでも、プレビューは GPU で描き書き出しは代わりの描き方（GPU で
        走らせる係が無い など）になった映像を、確かめた物として書き上げる"""
        shared(main=BY_FRAME)
        catalog_module.set_user_shader_setting(True)
        self._preview_once(frame=0, run_shader=_gpu)
        snapshot = take_snapshot([KIND])
        assert not snapshot.differs_from_preview()
        # 子へ渡した写しでも比べる 同じ条件で同じ描き方なら通す
        child = pickle.loads(pickle.dumps(snapshot))
        self._draw(child, frame=0, run_shader=_gpu)
        assert child.differed is None
        # 同じ条件で GPU で走らせる係が無く、代わりの描き方になった
        self._draw(child, frame=0)
        assert child.differed == KIND

    def test_changing_the_dll_setting_after_the_preview_is_refused(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、DLL のモジュールを読まない設定で確かめたプレビューの後に読む設定へ変えた時、
        確かめていない DLL の絵を書き出す（読まない時は読んだ DLL の記録が残らない）"""
        shared(main='local m = obj.module("どこにも無い")\nobj.draw()\n')
        saved = native.enabled()
        native.set_enabled(False)
        try:
            self._preview_once()
            assert not take_snapshot([KIND]).differs_from_preview()
            native.set_enabled(True)
            assert take_snapshot([KIND]).differs_from_preview()
            # 新しい設定でプレビューを描き直せば通す
            self._preview_once()
            assert not take_snapshot([KIND]).differs_from_preview()
        finally:
            native.set_enabled(saved)

    def test_a_trimmed_clip_is_not_compared_with_its_old_length(
        self, shared: Callable[..., ScriptCatalog]
    ) -> None:
        """壊れると、台本が ``obj.totalframe`` でシェーダを呼び分ける時、プレビューの後にクリップを
        詰めただけで、同じコマを違う描き方と見て、変えていない作品の書き出しを断る"""
        shared(main=BY_LENGTH)
        catalog_module.set_user_shader_setting(True)
        self._preview_once(frame=0, run_shader=_gpu)
        child = pickle.loads(pickle.dumps(take_snapshot([KIND])))
        # 同じクリップ（同じ id）を長さ 5 に詰めた 長さ 10 で見た描き方とは比べない
        trimmed = dataclasses.replace(self.CLIP, duration=5)
        self._draw(child, frame=0, run_shader=_gpu, clip=trimmed)
        assert child.differed is None
        # 同じ長さで描き方が変われば今まで通り断る
        self._draw(child, frame=0)
        assert child.differed == KIND


class TestRefusedScriptsAreNotRun:
    """書き出しで断る台本は描く側が走らせない（PR #646 の CodeRabbit の講評）"""

    def test_a_stale_script_is_not_run_while_exporting(
        self, shared: Callable[..., ScriptCatalog], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、書き出す範囲の外から間接に描く道（切り替えの前の場面・残像）で、断ると
        決まった台本を走らせ、確かめていない設定の DLL を初期化する（書き出しは後で断っても、
        初期化の副作用は戻らない）"""
        catalog = shared(main="obj.draw()\n")
        entry = catalog.get(KIND)
        assert entry is not None
        snapshot_module.note_run(KIND, entry)
        script_catalog().add_text(KIND, "obj.alpha = 0.5\nobj.draw()\n")
        snapshot = take_snapshot([KIND])
        assert snapshot.differs_from_preview()
        ran: list[str] = []
        real_run = LuaScriptRuntime.run

        def watching(self: LuaScriptRuntime, *args: Any, **options: Any) -> Any:
            ran.append(str(options.get("kind")))
            return real_run(self, *args, **options)

        monkeypatch.setattr(LuaScriptRuntime, "run", watching)
        stage = ScriptStage(snapshot, screen=(8, 8))
        try:
            stage.run(
                Clip(timeline_start=0, duration=10),
                (Effect(kind=KIND, params={}),),
                blank_image(4, 4),
                frame=0,
                fps=30.0,
            )
        finally:
            stage.close()
        assert snapshot.differed == KIND
        assert KIND not in ran


class TestADllThatCannotBeLoadedWhileExporting:
    """書き出しで読めなかった DLL のモジュール（PR #646 の CodeRabbit の講評）"""

    def _load(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        snapshot: ScriptSnapshot,
        *,
        kind: str = "台本",
        loads: bool = False,
    ) -> Any:
        path = tmp_path / "部品.mod2"
        path.write_bytes(b"MZ" + b"\0" * 64)

        class Loaded:
            names: tuple[str, ...] = ()

        def load(_path: Path) -> Any:
            if loads:
                return Loaded()
            raise native.NativeModuleError("読めない")

        monkeypatch.setattr(native, "load", load)
        monkeypatch.setattr(native, "loaded_digest", lambda _path: None)
        monkeypatch.setattr(native, "enabled", lambda: True)
        runtime = LuaScriptRuntime(report=CompatibilityReport())
        runtime.use_snapshot(snapshot)
        runtime._kind = kind
        try:
            return runtime._native_module(path, "部品")
        finally:
            runtime.use_snapshot(None)

    def test_a_dll_loaded_in_the_preview_but_not_while_exporting_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、プレビューで読めた DLL が書き出しで読めない時に値なしで描き続け、代わりの
        描き方で描ける台本はプレビューと違う絵を完成品として渡す"""
        snapshot = ScriptSnapshot({}, native_modules=True)
        snapshot.loadable = {"台本": frozenset({str(tmp_path / "部品.mod2")})}
        assert self._load(tmp_path, monkeypatch, snapshot) is None
        assert snapshot.refused is not None and "部品.mod2" in snapshot.refused

    def test_a_dll_the_preview_never_tried_falls_back_while_exporting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、プレビューせずに書き出す（CLI など）時に DLL を読めないだけで書き出しを断り、
        Windows 専用の DLL を読めない macOS と Linux で、前は代わりの描き方で書き出せた作品が
        書き出せない（PR #646 の講評）"""
        snapshot = ScriptSnapshot({}, native_modules=True)
        assert self._load(tmp_path, monkeypatch, snapshot) is None
        assert snapshot.refused is None

    def test_a_dll_that_failed_in_the_preview_too_is_not_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、プレビューでも読めなかった（確かめた絵も値なしだった）DLL の台本まで、書き
        出すたびに断る"""
        path = tmp_path / "部品.mod2"
        snapshot = ScriptSnapshot({}, native_modules=True)
        snapshot.unloadable = {"台本": frozenset({str(path)})}
        assert self._load(tmp_path, monkeypatch, snapshot) is None
        assert snapshot.refused is None

    def test_a_dll_that_failed_only_for_another_script_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、別の台本がプレビューで読めなかっただけの DLL を、プレビューで読めていた
        この台本が書き出しで読めなくても通し、値なしの違う絵を完成品として渡す（PR #646 の
        787abf7f への CodeRabbit の指摘）"""
        path = tmp_path / "部品.mod2"
        snapshot = ScriptSnapshot({}, native_modules=True)
        snapshot.unloadable = {"別の台本": frozenset({str(path)})}
        snapshot.loadable = {"台本": frozenset({str(path)})}
        assert self._load(tmp_path, monkeypatch, snapshot, kind="台本") is None
        assert snapshot.refused is not None and "部品.mod2" in snapshot.refused

    def test_a_dll_that_failed_in_the_preview_but_loads_while_exporting_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、プレビューで読めずに値なしで描いた台本が、書き出しでは DLL の値で描き、
        確かめた絵と違う物を完成品として渡す（PR #646 の 787abf7f への CodeRabbit の指摘）"""
        path = tmp_path / "部品.mod2"
        snapshot = ScriptSnapshot({}, native_modules=True)
        snapshot.unloadable = {"台本": frozenset({str(path)})}
        assert self._load(tmp_path, monkeypatch, snapshot, loads=True) is None
        assert snapshot.refused is not None and "部品.mod2" in snapshot.refused

    def test_a_dll_that_loads_in_both_is_not_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、プレビューでも書き出しでも読めた DLL の台本まで断り、書き出せない"""
        snapshot = ScriptSnapshot({}, native_modules=True)
        assert self._load(tmp_path, monkeypatch, snapshot, loads=True) is not None
        assert snapshot.refused is None

    def _through_cache(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        unloadable: dict[str, frozenset[str]],
        *,
        loads: bool,
        loadable: dict[str, frozenset[str]] | None = None,
    ) -> tuple[ScriptSnapshot, Any, Any]:
        """台本 A が先に ``obj.module`` で読み（控えに残る）、続く台本 B が控えから受け取る"""
        path = tmp_path / "部品.mod2"
        path.write_bytes(b"MZ" + b"\0" * 64)

        class Loaded:
            names: tuple[str, ...] = ()

        def load(_path: Path) -> Any:
            if loads:
                return Loaded()
            raise native.NativeModuleError("読めない")

        monkeypatch.setattr(native, "load", load)
        monkeypatch.setattr(native, "loaded_digest", lambda _path: None)
        monkeypatch.setattr(native, "enabled", lambda: True)
        snapshot = ScriptSnapshot({}, native_modules=True)
        snapshot.unloadable = unloadable
        snapshot.loadable = loadable or {}
        runtime = LuaScriptRuntime(report=CompatibilityReport())
        runtime.use_snapshot(snapshot)
        runtime._folder = tmp_path
        try:
            runtime._kind = "台本A"
            first = runtime.load_script_module("部品")
            runtime._kind = "台本B"
            second = runtime.load_script_module("部品")
        finally:
            runtime.use_snapshot(None)
        return snapshot, first, second

    def test_a_failure_kept_for_one_script_is_not_handed_to_another(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、プレビューで読めなかった台本 A が控えた値なしを、プレビューで読めた台本 B
        へも返し、B は書き出しだけ値なしの違う絵を完成品として渡す（PR #646 の 25f0c8f5 への
        CodeRabbit の指摘）"""
        dll = frozenset({str((tmp_path / "部品.mod2").resolve())})
        snapshot, first, second = self._through_cache(
            tmp_path, monkeypatch, {"台本A": dll}, loads=False, loadable={"台本B": dll}
        )
        assert first is None and second is None
        assert snapshot.refused is not None and "部品.mod2" in snapshot.refused

    def test_a_failure_kept_for_one_script_falls_back_for_one_the_preview_never_ran(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、プレビューで描いていない台本 B が控えから読めなかった DLL を受け取るだけで
        書き出しを断り、DLL を読めない OS で代わりの描き方の書き出しが止まる（PR #646 の講評）"""
        failed = {"台本A": frozenset({str((tmp_path / "部品.mod2").resolve())})}
        snapshot, first, second = self._through_cache(tmp_path, monkeypatch, failed, loads=False)
        assert first is None and second is None
        assert snapshot.refused is None

    def test_a_table_kept_for_one_script_is_not_handed_to_one_that_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、台本 A が書き出しで読めた表を、プレビューで読めずに値なしで描いた台本 B へ
        返し、B は確かめていない DLL の値で描く（PR #646 の 25f0c8f5 への CodeRabbit の指摘）"""
        failed = {"台本B": frozenset({str((tmp_path / "部品.mod2").resolve())})}
        snapshot, first, second = self._through_cache(tmp_path, monkeypatch, failed, loads=True)
        assert first is not None and second is None
        assert snapshot.refused is not None and "部品.mod2" in snapshot.refused

    def test_scripts_that_agree_with_their_previews_share_the_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、どちらの台本もプレビューと同じに読めた（読めなかった）DLL の控えを使い回す
        だけで書き出しを断る"""
        resolved = str((tmp_path / "部品.mod2").resolve())
        snapshot, first, second = self._through_cache(tmp_path, monkeypatch, {}, loads=True)
        assert first is not None and second is first and snapshot.refused is None
        both = {"台本A": frozenset({resolved}), "台本B": frozenset({resolved})}
        snapshot, first, second = self._through_cache(tmp_path, monkeypatch, both, loads=False)
        assert first is None and second is None and snapshot.refused is None

    def test_failures_are_kept_for_each_script(self) -> None:
        """壊れると、プレビューで読めなかった DLL を台本を分けずにまとめ、別の台本の失敗で
        この台本の書き出しの失敗を通す"""
        failed = snapshot_module._Run(unloadable={"部品.mod2"})
        loaded = snapshot_module._Run(loadable={"部品.mod2"})
        snapshot = ScriptSnapshot(
            {}, preview={"台本A": failed, "台本B": loaded, "台本C": snapshot_module._Run()}
        )
        dll = Path("部品.mod2")
        assert snapshot.load_agrees("台本A", dll, loaded=False)
        assert not snapshot.load_agrees("台本A", dll, loaded=True)
        assert not snapshot.load_agrees("台本B", dll, loaded=False)
        assert snapshot.load_agrees("台本B", dll, loaded=True)
        # プレビューで読もうとしていない台本は、読めても読めなくても比べる相手が無い
        assert snapshot.load_agrees("台本C", dll, loaded=False)
        assert snapshot.load_agrees("台本C", dll, loaded=True)
        copied = pickle.loads(pickle.dumps(snapshot))
        assert copied.unloadable == snapshot.unloadable
        assert copied.loadable == snapshot.loadable


#: 中で DLL を読み、読めたかで値を変える Lua のモジュール（PR #646 の CodeRabbit の講評の例）
_CHOOSES_BY_DLL = 'local m = obj.module("部品")\nreturn { alpha = m and 0.5 or 0.9 }\n'

#: Lua のモジュールを読む 2 つの道 ``require`` と Lua の本文の ``.mod2``
_LUA_ROUTES = (
    pytest.param("helper.lua", 'local h = require("helper")\nobj.alpha = h.alpha\n', id="require"),
    pytest.param(
        "helper.mod2", 'local h = obj.module("helper")\nobj.alpha = h.alpha\n', id="lua_mod2"
    ),
)


class TestADllInsideACachedLuaModule:
    """控えた Lua のモジュールが中で読んだ DLL の成否も、使い回す台本のプレビューと照らす
    （PR #646 の CodeRabbit の講評）"""

    def _two_scripts(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        source: str,
        unloadable: dict[str, frozenset[str]],
        loadable: dict[str, frozenset[str]] | None = None,
    ) -> tuple[ScriptSnapshot, float, float | None]:
        """台本 A が先にモジュールを読み（控えに残る）、続く台本 B が控えから受け取る

        B が控えを受け取れずに走り切れなければ、B の値は ``None``
        """
        (tmp_path / name).write_text(_CHOOSES_BY_DLL, "utf-8")
        (tmp_path / "部品.mod2").write_bytes(b"MZ" + b"\0" * 64)

        def load(_path: Path) -> Any:
            raise native.NativeModuleError("読めない")

        monkeypatch.setattr(native, "load", load)
        monkeypatch.setattr(native, "loaded_digest", lambda _path: None)
        monkeypatch.setattr(native, "enabled", lambda: True)
        snapshot = ScriptSnapshot({}, native_modules=True)
        snapshot.unloadable = unloadable
        snapshot.loadable = loadable or {}
        runtime = LuaScriptRuntime(report=CompatibilityReport())
        runtime.use_snapshot(snapshot)
        try:
            first = _run(runtime, source, "台本A", folder=tmp_path)
            state = ObjectState(image=blank_image(4, 4))
            result = runtime.run(source, state, folder=tmp_path, kind="台本B")
            second = None if result.failed else state.alpha
        finally:
            runtime.use_snapshot(None)
        return snapshot, first, second

    @pytest.mark.parametrize(("name", "source"), _LUA_ROUTES)
    def test_a_module_kept_for_one_script_is_not_handed_to_one_that_loaded_the_dll(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str
    ) -> None:
        """壊れると、プレビューで DLL を読めなかった台本 A が控えたモジュールの値（0.9）を、
        プレビューでは DLL を読めて 0.5 で描いた台本 B へも返し、B は確かめていない絵を書き出す"""
        dll = frozenset({str((tmp_path / "部品.mod2").resolve())})
        snapshot, first, second = self._two_scripts(
            tmp_path, monkeypatch, name, source, {"台本A": dll}, {"台本B": dll}
        )
        assert first == pytest.approx(0.9) and second is None
        assert snapshot.refused is not None and "部品.mod2" in snapshot.refused

    @pytest.mark.parametrize(("name", "source"), _LUA_ROUTES)
    def test_a_module_kept_for_one_script_falls_back_for_one_the_preview_never_ran(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str
    ) -> None:
        """壊れると、プレビューで描いていない台本 B が、DLL を読めずに控えたモジュールを受け取る
        だけで書き出しを断り、DLL を読めない OS で書き出しが止まる（PR #646 の講評）"""
        dll = frozenset({str((tmp_path / "部品.mod2").resolve())})
        snapshot, first, second = self._two_scripts(
            tmp_path, monkeypatch, name, source, {"台本A": dll}
        )
        assert first == pytest.approx(0.9) and second == pytest.approx(0.9)
        assert snapshot.refused is None

    @pytest.mark.parametrize(("name", "source"), _LUA_ROUTES)
    def test_scripts_that_agree_on_the_dll_share_the_module(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, source: str
    ) -> None:
        """壊れると、どちらの台本もプレビューで DLL を読めなかったのに、控えたモジュールを
        使い回すだけで書き出しを断る"""
        dll = str((tmp_path / "部品.mod2").resolve())
        failed = frozenset({dll})
        snapshot, first, second = self._two_scripts(
            tmp_path, monkeypatch, name, source, {"台本A": failed, "台本B": failed}
        )
        assert first == pytest.approx(0.9) and second == pytest.approx(0.9)
        assert snapshot.refused is None


class TestAModuleSwappedForALinkAfterTheSnapshot:
    """写しを取った後にモジュールのファイルをリンクへ替えても、写した本文で描く（PR #646 の
    CodeRabbit の講評）"""

    @pytest.mark.parametrize(("name", "source"), _LUA_ROUTES)
    def test_the_copied_body_is_used(
        self, tmp_path: Path, shared: Callable[..., ScriptCatalog], name: str, source: str
    ) -> None:
        """壊れると、探した場所を解き直してリンクの先を写しに無い別のファイルとして読み、写した
        本文（0.5）の代わりに替えた後の本文（1.0）で描く"""
        helper = tmp_path / name
        helper.write_text("return { alpha = 0.5 }\n", "utf-8")
        other = tmp_path / ("other" + helper.suffix)
        other.write_text("return { alpha = 1.0 }\n", "utf-8")
        shared(main="obj.draw()\n", roots=(tmp_path,))
        assert _run(_preview((tmp_path,)), source, KIND) == pytest.approx(0.5)
        snapshot = pickle.loads(pickle.dumps(take_snapshot([KIND])))
        helper.unlink()
        try:
            helper.symlink_to(other)
        except OSError as exc:
            pytest.skip(f"ファイルのリンクを作れない: {exc}")
        assert _run(_drawing(snapshot), source, KIND) == pytest.approx(0.5)
