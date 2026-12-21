"""AviUtl2 本体のシーンチェンジ（``script.scn2``）を手元の本体から読んで走らせる（#593）

本体の台本は配らない 試験は台本の形（``@名前(シーンチェンジ)`` と ``--track0:`` の見出し、
``--[[pixelshader@名前:`` の HLSL）を中で作って確かめる 本物を読む試験は、手元に本体が
あるときだけ走る（:class:`TestRealInstall`）
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np
import pytest

from sashimono.compat.aviutl import catalog as catalog_module
from sashimono.compat.aviutl.aup2 import installed_aviutl2, parse_aup2
from sashimono.compat.aviutl.catalog import (
    ScriptCatalog,
    ScriptEntry,
    builtin_script_folder,
    is_aviutl2_install,
    script_catalog,
    script_digests,
    script_generation,
    set_builtin_script_setting,
    set_script_catalog,
    set_user_shader_setting,
    user_shader_setting,
)
from sashimono.compat.aviutl.control import lua_value, parse_control
from sashimono.compat.aviutl.hlsl import HlslError, shader_blocks, translate_pixel_shader
from sashimono.compat.aviutl.mapping import _number_text, map_object, script_filter_effects
from sashimono.compat.aviutl.objapi import FRAMEBUFFER, MAX_BAKES, MAX_BUFFERS, ObjApi, ObjectState
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.compat.aviutl.runtime import LuaScriptRuntime, ScriptResult, blank_image
from sashimono.core.model import AnimatedValue, Clip, Effect, GeneratedSource
from sashimono.core.timebase import FrameRate
from sashimono.effects.definition import registry
from sashimono.effects.spec import ColorSpec
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.glutil import VERTEX_SHADER, Program
from sashimono.engine.render.scripts import scene_change_progress

RATE = FrameRate(30)
HEAD = "[project]\nversion=2001601\n[scene.0]\nvideo.width=64\nvideo.height=36\nvideo.rate=30\n"

#: 本体の台本の形をまねた物 中身は試験のために書いた
BUILTIN = """@倒れる(シーンチェンジ)
--track0:勢い,0,8,2
--check0:手前に倒す,0
--color@col:色,nil
obj.setoption("dst","frm")
obj.draw()
@塗る(シーンチェンジ)
--[[pixelshader@paint:
Texture2D before : register(t0);
cbuffer constant0 : register(b0) {
    float level;
    float2 shift;
};
float4 paint(float4 pos : SV_Position) : SV_Target {
    float4 color = before[int2(pos.xy)];
    return float4(color.rgb * level, 1.0f);
}
]]
obj.pixelshader("paint","framebuffer",{"object"},{0.5},"draw")
"""

#: 下のフォルダに置いた物 本体の物として読まない
NESTED = "@下の物(シーンチェンジ)\nobj.draw()\n"


@pytest.fixture
def gl() -> Iterator[OffscreenGLContext]:
    """移した GLSL を実際に通すための GL"""
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    with context:
        yield context
    context.release()


def _mark_install(folder: Path) -> None:
    """本体の印（:func:`is_aviutl2_install`）を置く 中身は試験のために書いた"""
    (folder / "aviutl2.exe").write_bytes(b"MZ" + bytes(62))
    (folder / "aviutl2.txt").write_text("AviUtl ExEdit2 version 0\n", encoding="utf-8")


@pytest.fixture
def install(tmp_path: Path) -> Iterator[Path]:
    """本体のフォルダをまねた所 試験の後で設定と一覧を元へ戻す"""
    folder = tmp_path / "aviutl2"
    folder.mkdir()
    _mark_install(folder)
    (folder / "script.scn2").write_text(BUILTIN, encoding="utf-8")
    (folder / "data").mkdir()
    (folder / "data" / "script.scn2").write_text(NESTED, encoding="utf-8")
    saved_setting = catalog_module.builtin_script_setting()
    saved_catalog = catalog_module._catalog
    yield folder
    set_builtin_script_setting(saved_setting[0], enabled=saved_setting[1])
    catalog_module._catalog = saved_catalog
    if saved_catalog is not None:
        saved_catalog.register_all()


class TestSetting:
    def test_a_chosen_folder_comes_first(self, install: Path) -> None:
        # 関連付けの無い機械（Linux と macOS）は、選んだフォルダから読む
        set_builtin_script_setting(str(install), enabled=True)
        assert builtin_script_folder() == install

    def test_switched_off_reads_nothing(self, install: Path) -> None:
        # 切ったら本体があっても読まない 選んだフォルダも見ない
        set_builtin_script_setting(str(install), enabled=False)
        assert builtin_script_folder() is None

    def test_a_folder_that_is_gone_is_not_found(self, install: Path) -> None:
        # 無くなったフォルダを指したまま読もうとして落ちない 見つからない扱いにする
        set_builtin_script_setting(str(install / "無い"), enabled=True)
        assert builtin_script_folder() is None


class TestCatalog:
    def test_the_builtin_scripts_are_marked(self, install: Path) -> None:
        # 本体の物は .aup2 に名前だけで書かれる 印が無いと名前だけで引けない
        catalog = ScriptCatalog(roots=(), builtin=install)
        catalog.scan()
        labels = {entry.label: entry.builtin for entry in catalog.of_kind("scn")}
        assert labels == {"倒れる(シーンチェンジ)": True, "塗る(シーンチェンジ)": True}

    def test_explicit_roots_do_not_read_the_install(self, install: Path) -> None:
        # 試験と道具が渡す置き場は、手元の本体の有無で中身を変えない
        set_builtin_script_setting(str(install), enabled=True)
        catalog = ScriptCatalog(roots=())
        catalog.scan()
        assert catalog.of_kind("scn") == ()

    def test_a_user_script_of_the_same_name_wins(self, install: Path, tmp_path: Path) -> None:
        # 利用者が本体の物を直して置いたなら、そちらを使う
        root = tmp_path / "scripts"
        root.mkdir()
        (root / "script.scn2").write_text("@倒れる(シーンチェンジ)\nobj.draw()\n", "utf-8")
        catalog = ScriptCatalog(roots=(root,), builtin=install)
        catalog.scan()
        (found,) = [e for e in catalog.of_kind("scn") if e.label == "倒れる(シーンチェンジ)"]
        assert not found.builtin


class TestRescan:
    def test_switching_off_takes_the_builtin_out_of_the_registry(self, install: Path) -> None:
        # 読まなくなった本体の台本が登録簿に残ると、画面や AI は使える効果として見せるのに、
        # 描く側には走らせる本文が無い
        catalog = ScriptCatalog(roots=())
        assert catalog.rescan_builtin(install) == 2
        kinds = [entry.identifier for entry in catalog.of_kind("scn")]
        assert all(registry.get(kind) is not None for kind in kinds)
        assert catalog.rescan_builtin(None) == 0
        assert all(registry.get(kind) is None for kind in kinds)

    def test_a_user_replacement_counts_as_newly_named(self, install: Path, tmp_path: Path) -> None:
        # 利用者の置き場に本体の script.scn2 を丸ごと置いた人も、本体を選ぶと名前で引けるように
        # なる 数えないと読み直しを促さず、読み込み済みの切り替えが真ん中のまま残る
        root = tmp_path / "scripts"
        root.mkdir()
        (root / "script.scn2").write_text(BUILTIN, "utf-8")
        catalog = ScriptCatalog(roots=(root,))
        assert catalog.rescan_builtin(None) == 0
        assert catalog.rescan_builtin(install) == 2
        assert all(not entry.builtin for entry in catalog.of_kind("scn"))

    def test_a_scan_swaps_the_whole_list(self, install: Path) -> None:
        # 一覧を空にして詰め直すと、並んで走る描画が走査の間だけ台本を見失う
        catalog = ScriptCatalog(roots=(), builtin=install)
        catalog.scan()
        held = catalog._entries
        seen: list[int] = []
        original = catalog._read

        def read(root: Path, path: Path) -> Iterator[ScriptEntry]:
            seen.append(len(held))
            return original(root, path)

        catalog._read = read  # type: ignore[method-assign]
        catalog.scan()
        assert seen and all(count == 2 for count in seen)
        assert catalog._entries is not held

    def test_the_shared_list_counts_its_changes(self, install: Path) -> None:
        # 同じプロセスの書き出しは、この数が変わったら途中で台本が入れ替わったと分かる
        catalog = ScriptCatalog(roots=(), builtin=install)
        set_script_catalog(catalog)
        before = script_generation()
        catalog.scan()
        assert script_generation() > before
        other = ScriptCatalog(roots=(), builtin=install)
        settled = script_generation()
        other.scan()
        assert script_generation() == settled


def _recording(seen: list[dict[str, object]]) -> Callable[..., ScriptResult]:
    """台本を走らせる代わりに、渡された名前付きの値を覚える"""

    def run(source: str, state: ObjectState, **kwargs: object) -> ScriptResult:
        del source
        seen.append(kwargs)
        return ScriptResult(draws=(), state=state)

    return run


class TestBuiltinTrust:
    def test_the_builtin_folder_is_not_searched_for_modules(self, install: Path) -> None:
        # 本体の隣は利用者の置き場ではない 共通処理（DLL のことがある）を探す所にすると、
        # 本体を自動で見つけただけで信じる所が広がる
        from sashimono.engine.render.scripts import ScriptStage

        catalog = ScriptCatalog(roots=(), builtin=install)
        catalog.scan()
        stage = ScriptStage(catalog, screen=(64, 64))
        seen: list[dict[str, object]] = []
        stage._runtime.run = _recording(seen)  # type: ignore[method-assign]
        (entry,) = [e for e in catalog.of_kind("scn") if e.label == "倒れる(シーンチェンジ)"]
        clip = Clip(timeline_start=0, duration=30, source=GeneratedSource(kind="shape"))
        try:
            stage.run_scene_change(
                clip,
                (Effect(kind=entry.identifier, params={}),),
                blank_image(64, 64),
                blank_image(64, 64),
                frame=0,
                fps=30.0,
                progress=0.5,
            )
        finally:
            stage.close()
        assert seen and seen[0]["folder"] is None
        assert seen[0]["allow_shaders"] is True

    def test_user_shaders_are_off_by_default(self, install: Path, tmp_path: Path) -> None:
        # 利用者の台本の GPU は既定で走らせない 重いシェーダは描き終わるまで止められない
        from sashimono.engine.render.scripts import ScriptStage

        root = tmp_path / "scripts"
        root.mkdir()
        (root / "塗る.scn2").write_text("obj.draw()\n", "utf-8")
        catalog = ScriptCatalog(roots=(root,))
        catalog.scan()
        stage = ScriptStage(catalog, screen=(64, 64))
        seen: list[dict[str, object]] = []
        stage._runtime.run = _recording(seen)  # type: ignore[method-assign]
        (entry,) = catalog.of_kind("scn")
        clip = Clip(timeline_start=0, duration=30, source=GeneratedSource(kind="shape"))
        saved = user_shader_setting()
        try:
            for enabled in (False, True):
                set_user_shader_setting(enabled)
                stage.run_scene_change(
                    clip,
                    (Effect(kind=entry.identifier, params={}),),
                    blank_image(64, 64),
                    blank_image(64, 64),
                    frame=0,
                    fps=30.0,
                    progress=0.5,
                )
        finally:
            set_user_shader_setting(saved)
            stage.close()
        assert [call["allow_shaders"] for call in seen] == [False, True]
        assert seen[0]["folder"] == root

    def test_a_refused_shader_is_counted(self) -> None:
        # 走らせない設定のときは、なぜ飛ばしたかが互換性レポートで分かる
        report = CompatibilityReport()
        runtime = LuaScriptRuntime(report=report, run_shader=lambda *args: blank_image(4, 4))
        runtime.run(
            BUILTIN.split("@塗る(シーンチェンジ)\n")[1],
            ObjectState(image=blank_image(4, 4), framebuffer=lambda: blank_image(4, 4)),
            allow_shaders=False,
        )
        assert report.missing.get("obj.pixelshader（利用者の台本のシェーダを走らせない設定）") == 1


class TestInstallMarks:
    """場所を見つけるのと、本体の台本として信じるのを分ける

    関連付けや ``AVIUTL2_EXE`` が別のアプリを指していても、その隣の ``script.*2`` を本体の
    物として信じると、利用者の台本のシェーダを切っていても GPU で走らせる
    """

    def test_a_folder_with_the_marks_is_trusted(self, install: Path) -> None:
        # 壊れると、本物の本体の台本まで信じず、図形ワイプ などが設定を入れるまで素通しになる
        catalog = ScriptCatalog(roots=(), builtin=install)
        catalog.scan()
        assert is_aviutl2_install(install)
        assert all(entry.trusted for entry in catalog.of_kind("scn"))

    @pytest.mark.parametrize("missing", ["aviutl2.exe", "aviutl2.txt"])
    def test_a_folder_without_the_marks_is_found_but_not_trusted(
        self, install: Path, missing: str
    ) -> None:
        # 壊れると、印の無いフォルダの台本を本体の物として GPU で走らせるか、名前で引けなくなる
        (install / missing).unlink()
        catalog = ScriptCatalog(roots=(), builtin=install)
        catalog.scan()
        entries = catalog.of_kind("scn")
        # 名前で引けるまま（.aup2 は読める）で、信じないだけ
        assert entries and all(entry.by_name and not entry.trusted for entry in entries)
        assert not is_aviutl2_install(install)

    def test_another_app_beside_the_scripts_is_not_trusted(self, install: Path) -> None:
        # 名前だけ同じ別の物（exe でない・説明が違う）は信じない
        (install / "aviutl2.txt").write_text("別のアプリ\n", encoding="utf-8")
        assert not is_aviutl2_install(install)
        _mark_install(install)
        (install / "aviutl2.exe").write_bytes(b"#!/bin/sh\n")
        assert not is_aviutl2_install(install)

    def test_untrusted_builtin_scripts_follow_the_user_setting(self, install: Path) -> None:
        # 壊れると、関連付けが別のアプリを指しただけで、切った利用者のシェーダの設定を越えて走る
        from sashimono.engine.render.scripts import ScriptStage

        (install / "aviutl2.txt").unlink()
        catalog = ScriptCatalog(roots=(), builtin=install)
        catalog.scan()
        stage = ScriptStage(catalog, screen=(64, 64))
        seen: list[dict[str, object]] = []
        stage._runtime.run = _recording(seen)  # type: ignore[method-assign]
        (entry,) = [e for e in catalog.of_kind("scn") if e.label == "塗る(シーンチェンジ)"]
        clip = Clip(timeline_start=0, duration=30, source=GeneratedSource(kind="shape"))
        saved = user_shader_setting()
        try:
            for enabled in (False, True):
                set_user_shader_setting(enabled)
                stage.run_scene_change(
                    clip,
                    (Effect(kind=entry.identifier, params={}),),
                    blank_image(64, 64),
                    blank_image(64, 64),
                    frame=0,
                    fps=30.0,
                    progress=0.5,
                )
        finally:
            set_user_shader_setting(saved)
            stage.close()
        assert [call["allow_shaders"] for call in seen] == [False, True]
        # 共通処理を探さないのは見つけた本体のフォルダのまま
        assert seen[0]["folder"] is None


class TestRegister:
    def test_a_script_with_a_repeated_field_is_left_out(self, tmp_path: Path) -> None:
        # 同じ名前の欄を 2 つ書いた台本 1 本で登録ごと落ちると、台本を使わない作品の
        # 書き出しまで毎回止まる 記録して外し、ほかの台本は使えるままにする
        root = tmp_path / "scripts"
        root.mkdir()
        (root / "良い.anm2").write_text("--track0:量,0,10,1\nobj.draw()\n", "utf-8")
        (root / "悪い.anm2").write_text(
            "--track0:量,0,10,1\n--track0:量,0,10,1\nobj.draw()\n", "utf-8"
        )
        report = CompatibilityReport()
        catalog = ScriptCatalog(roots=(root,), report=report)
        catalog.scan()
        try:
            assert catalog.register_all() == 1
            assert [entry.path.name for entry in catalog.all()] == ["良い.anm2"]
            assert [name for name in report.failures if name.startswith("悪い.anm2")]
            bad = f"{catalog_module.PREFIX}悪い.anm2:0"
            assert registry.get(bad) is None
        finally:
            for entry in catalog.all():
                registry.unregister(entry.identifier)

    def test_a_failed_first_read_leaves_no_half_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 読みかけの一覧を共有の一覧に残すと、次に引いた所が一部の台本だけで描く
        def broken(self: ScriptCatalog) -> int:
            raise RuntimeError("登録できない")

        monkeypatch.setattr(catalog_module, "_catalog", None)
        monkeypatch.setattr(ScriptCatalog, "register_all", broken)
        with pytest.raises(RuntimeError):
            script_catalog()
        assert catalog_module._catalog is None


class TestModules:
    """``require`` で読むモジュールも、台本と同じく書き換わったかを比べる"""

    @pytest.fixture(autouse=True)
    def _forget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """覚えたモジュールをほかの試験へ持ち越さない"""
        monkeypatch.setattr(catalog_module, "_module_reads", {})

    def test_a_module_read_is_kept_for_the_script(self, tmp_path: Path) -> None:
        # 壊れると、モジュールだけを書き換えても要約が同じで、子が別の値で描いても気付かない
        (tmp_path / "helper.lua").write_text("return { alpha = 0.5 }\n", "utf-8")
        runtime = LuaScriptRuntime(report=CompatibilityReport())
        runtime.set_roots((tmp_path,))
        kind = "aviutl:モジュールを読む.anm2:0"
        result = runtime.run(
            'local h = require("helper")\nobj.alpha = h.alpha\n',
            ObjectState(image=blank_image(4, 4)),
            folder=tmp_path,
            kind=kind,
        )
        assert not result.failed, result.message
        ((path, digest),) = catalog_module.module_digests([kind])
        assert Path(path) == (tmp_path / "helper.lua").resolve() and digest
        used = catalog_module.UsedScripts(scripts=((kind, "x"),), modules=((path, digest),))
        assert not catalog_module.changed_modules(used.modules)
        (tmp_path / "helper.lua").write_text("return { alpha = 1.0 }\n", "utf-8")
        assert catalog_module.changed_modules(used.modules) == (path,)

    def test_rescanning_forgets_the_modules(self, install: Path) -> None:
        # 読み直した後も前に読んだ中身を覚えていると、書き換えたモジュールを読み直しても
        # 書き出しが断り続ける
        catalog_module.note_module_read("aviutl:覚えた.anm2:0", install / "m.lua", "x")
        shared = ScriptCatalog(roots=(), builtin=install)
        set_script_catalog(shared)
        shared.scan()
        assert catalog_module.module_digests(["aviutl:覚えた.anm2:0"]) == ()


class TestPublish:
    def test_a_shared_rescan_registers_before_it_is_seen(self, install: Path) -> None:
        # 壊れると、一覧と数を入れ替えた後で定義を入れるので、その間に描くと新しい本文に
        # 古い設定欄で描く 共有の一覧の走査は定義まで入れてから見せる
        shared = ScriptCatalog(roots=(), builtin=install)
        set_script_catalog(shared)
        for entry in shared.all():
            registry.unregister(entry.identifier)
        shared.scan()
        assert all(registry.get(entry.identifier) is not None for entry in shared.all())

    def test_the_fields_come_from_the_body_that_runs(self) -> None:
        # 壊れると、登録簿の定義が本文より遅れて入れ替わった間に、欄の既定値を読めない
        from sashimono.engine.render.scripts import ScriptStage

        kind = "aviutl:欄.anm2:0"
        catalog = ScriptCatalog(roots=())
        catalog.add_text(kind, "--track0:量,0,10,7\nobj.alpha = obj.track0 / 10\n")
        registry.unregister(kind)
        stage = ScriptStage(catalog, screen=(64, 64))
        clip = Clip(timeline_start=0, duration=30, source=GeneratedSource(kind="shape"))
        image = blank_image(4, 4)
        image[..., 3] = 255
        try:
            draws = stage.run(clip, (Effect(kind=kind, params={}),), image, frame=0, fps=30.0)
        finally:
            stage.close()
        assert [round(call.alpha, 3) for call in draws] == [0.7]


class TestDigests:
    def test_the_same_scripts_give_the_same_digest(self, install: Path) -> None:
        # 読み直すたびに要約が変わると、書き出しの子が毎回断る
        first = ScriptCatalog(roots=(), builtin=install)
        first.scan()
        set_script_catalog(first)
        kinds = [entry.identifier for entry in first.all()] + ["aviutl:無い.anm2:0"]
        before = script_digests(kinds)
        second = ScriptCatalog(roots=(), builtin=install)
        second.scan()
        set_script_catalog(second)
        assert script_digests(kinds) == before
        assert before[-1] == ("aviutl:無い.anm2:0", "")
        assert all(value for _, value in before[:-1])

    def test_a_changed_body_or_trust_changes_the_digest(self, install: Path) -> None:
        # 本文が書き換わる・本体の印が外れる（シェーダを走らせるかが変わる）と絵が変わりうる
        first = ScriptCatalog(roots=(), builtin=install)
        first.scan()
        set_script_catalog(first)
        kinds = [entry.identifier for entry in first.all()]
        before = script_digests(kinds)
        (install / "aviutl2.txt").unlink()
        untrusted = ScriptCatalog(roots=(), builtin=install)
        untrusted.scan()
        set_script_catalog(untrusted)
        assert script_digests(kinds) != before
        _mark_install(install)
        (install / "script.scn2").write_text(BUILTIN.replace("0.5", "0.25"), "utf-8")
        edited = ScriptCatalog(roots=(), builtin=install)
        edited.scan()
        set_script_catalog(edited)
        changed = dict(script_digests(kinds))
        assert [kind for kind, value in before if changed[kind] != value] == [
            kind for kind in kinds if kind.endswith(":塗る(シーンチェンジ)")
        ]


class TestMapping:
    def _mapped(self, install: Path, body: str) -> tuple[object, CompatibilityReport]:
        catalog = ScriptCatalog(roots=(), builtin=install)
        catalog.scan()
        set_script_catalog(catalog)
        report = CompatibilityReport()
        text = HEAD + "[0]\nlayer=1\nframe=0,29\n[0.0]\n" + body
        mapped = map_object(parse_aup2(text).root.objects[0], RATE, report=report)
        return mapped, report

    def test_a_builtin_scene_change_is_found_by_name(self, install: Path) -> None:
        # .aup2 は ``@ファイル名`` を添えずに名前だけを書く 引けないと真ん中で入れ替わる
        mapped, report = self._mapped(install, "effect.name=倒れる(シーンチェンジ)\n勢い=5.0\n")
        assert mapped is not None
        (effect,) = mapped.clip.effects  # type: ignore[attr-defined]
        assert effect.kind.endswith(":倒れる(シーンチェンジ)")
        assert float(effect.params["track0"].at(0)) == 5.0
        assert not report.missing

    def test_a_user_replacement_is_found_by_name(self, install: Path, tmp_path: Path) -> None:
        # 利用者が本体の物を同じ所へ置いて直すと、本体の印が外れて名前で引けず、
        # 直した物を使わずに真ん中で入れ替えていた
        root = tmp_path / "scripts"
        root.mkdir()
        (root / "script.scn2").write_text("@倒れる(シーンチェンジ)\nobj.draw()\n", "utf-8")
        catalog = ScriptCatalog(roots=(root,), builtin=install)
        catalog.scan()
        set_script_catalog(catalog)
        report = CompatibilityReport()
        text = HEAD + "[0]\nlayer=1\nframe=0,29\n[0.0]\neffect.name=倒れる(シーンチェンジ)\n"
        mapped = map_object(parse_aup2(text).root.objects[0], RATE, report=report)
        assert mapped is not None
        (effect,) = mapped.clip.effects
        (entry,) = [e for e in catalog.of_kind("scn") if e.identifier == effect.kind]
        assert not entry.builtin and entry.source.strip() == "obj.draw()"
        assert not report.missing

    def test_values_are_read_by_label(self, install: Path) -> None:
        # AviUtl2 は台本の項目を見出しの名前で保存する ``track0`` の名前で探すと既定へ落ちる
        mapped, report = self._mapped(
            install, "effect.name=倒れる(シーンチェンジ)\n勢い=7.0\n手前に倒す=1\n色=\n"
        )
        assert mapped is not None
        (effect,) = mapped.clip.effects  # type: ignore[attr-defined]
        assert float(effect.params["track0"].at(0)) == 7.0
        assert effect.params["check0"] in (True, 1)
        assert not report.missing


class TestValues:
    def test_a_tiny_number_is_not_written_with_an_exponent(self) -> None:
        # ``5e-15`` は値の読み方が数として読めず、既定の値へ落ちる
        text = _number_text(5e-15)
        assert "e" not in text.lower()
        # 既定の approx は 1e-12 の差まで許し、0 を返しても通ってしまう
        assert float(text) == pytest.approx(5e-15, rel=1e-6, abs=0.0)

    def test_an_empty_colour_is_nil(self) -> None:
        # ``--color@col:色,nil`` の空は「色を付けない」 白として渡すと台本が白へ塗る
        header = parse_control(BUILTIN.split("@塗る")[0])
        colour = header.spec("col")
        assert isinstance(colour, ColorSpec)
        assert colour.is_unset(colour.default)
        assert lua_value(colour, colour.default) is None

    def test_monochrome_keeps_luma_the_aviutl_way(self) -> None:
        # 本体の 図形で隠す は色だけを渡す 輝度を保持する が既定で入り、明るさのそろえ方も
        # AviUtl2 の物にする 切れていると原色に、そろえ方が違うと淡い色になる
        (effect,) = script_filter_effects("単色化", {"color": 0xCE9500})
        assert effect.params["keep_luma"] is True
        assert effect.params["manner"] == "aviutl"

    def test_a_later_monochrome_hides_the_earlier(self) -> None:
        # AviUtl2 は 輝度を保持する 単色化 を続けて置くと後の色だけで塗る（黒→赤→灰色が黒の
        # まま） 順に掛けると赤で上がった明るさが残り、灰色の階調で最大 27 ずれた
        text = (
            HEAD + "[0]\nlayer=1\nframe=0,29\n[0.0]\neffect.name=図形\n"
            "[0.1]\neffect.name=単色化\n強さ=100.0\n色=ff0000\n輝度を保持する=1\n"
            "[0.2]\neffect.name=単色化\n強さ=100.0\n色=808080\n輝度を保持する=1\n"
        )
        report = CompatibilityReport()
        mapped = map_object(parse_aup2(text).root.objects[0], RATE, report=report)
        assert mapped is not None
        fills = [e for e in mapped.clip.effects if e.kind == "fill"]
        assert len(fills) == 1
        colour = fills[0].params["color"]
        assert isinstance(colour, tuple)
        assert colour[:3] == pytest.approx((128 / 255,) * 3, abs=1e-3)

    def test_a_weaker_monochrome_is_not_hidden(self) -> None:
        # 強さを下げた物は前の色が混ざるので、どちらも残す
        text = (
            HEAD + "[0]\nlayer=1\nframe=0,29\n[0.0]\neffect.name=図形\n"
            "[0.1]\neffect.name=単色化\n強さ=100.0\n色=ff0000\n輝度を保持する=1\n"
            "[0.2]\neffect.name=単色化\n強さ=50.0\n色=808080\n輝度を保持する=1\n"
        )
        mapped = map_object(parse_aup2(text).root.objects[0], RATE, report=CompatibilityReport())
        assert mapped is not None
        fills = [e for e in mapped.clip.effects if e.kind == "fill"]
        assert len(fills) == 2

    def test_the_progress_reaches_one_on_the_last_frame(self) -> None:
        # ``コマ / 長さ`` では最後のコマでも 1 に届かず、半分で切り替える台本が 1 コマ遅れる
        assert scene_change_progress(0, 40) == 0.0
        assert scene_change_progress(39, 40) == 1.0
        assert scene_change_progress(0, 1) == 1.0


class TestObjApi:
    def test_the_framebuffer_is_loaded_opaque(self) -> None:
        # 本体の 発光 はフレームバッファを読んで光らせる 読めないと後半も前の場面のまま
        screen = blank_image(8, 6)
        screen[..., 2] = 200
        screen[..., 3] = 100
        state = ObjectState(image=blank_image(4, 4), framebuffer=lambda: screen)
        report = CompatibilityReport()
        ObjApi(state, report=report).lua_load("framebuffer", 2, 1, 4, 3)
        assert state.image.shape == (3, 4, 4)
        assert int(state.image[0, 0, 2]) == 200 and int(state.image[0, 0, 3]) == 255
        assert not report.missing

    def test_a_table_of_flat_quads_is_drawn(self) -> None:
        # 本体の 砕け散る は四隅の数を並べた表を表にまとめて渡す 読まないと破片が出ない
        runtime = LuaScriptRuntime()
        state = ObjectState(image=blank_image(4, 4))
        quad = "-10,-10,0, 10,-10,0, 10,10,0, -10,10,0, 0,0, 4,0, 4,4, 0,4"
        result = runtime.run(f"obj.drawpoly({{{{{quad}}}, {{{quad}}}}})", state)
        assert not result.failed
        assert [call.quad is not None for call in result.draws] == [True, True]

    def test_rotation_turns_the_corners(self) -> None:
        # 本体の 図形ワイプ は図形の四隅を ``rotation`` で回す 無いと台本が頭で落ちる
        runtime = LuaScriptRuntime()
        state = ObjectState(image=blank_image(4, 4))
        result = runtime.run(
            "local a,b,c,d,e,f,g,h = rotation(1,0, 0,1, -1,0, 0,-1, 2, 90)\nobj.ox = a obj.oy = b",
            state,
        )
        assert not result.failed
        assert state.ox == pytest.approx(0.0, abs=1e-9)
        assert state.oy == pytest.approx(2.0)

    def test_a_pixel_shader_without_a_gpu_is_counted(self) -> None:
        # GPU を持たない道具では走らせず、走らなかったことを数える
        state = ObjectState(image=blank_image(4, 4))
        report = CompatibilityReport()
        api = ObjApi(state, report=report, shaders=shader_blocks(BUILTIN))
        api.lua_pixelshader("paint", "framebuffer", None)
        assert report.missing == {"obj.pixelshader（GPU で走らせる係が無い）": 1}

    def test_a_pixel_shader_draws_to_the_framebuffer(self) -> None:
        # フレームバッファへ描いた物は画面いっぱいの描画として積む
        state = ObjectState(image=blank_image(4, 4), screen_w=8, screen_h=6)
        report = CompatibilityReport()
        seen: list[tuple[int, int]] = []

        def run(
            shader: object, images: list[object], size: tuple[int, int], numbers: object
        ) -> np.ndarray:
            del shader, images, numbers
            seen.append(size)
            return blank_image(*size)

        api = ObjApi(state, report=report, run_shader=run, shaders=shader_blocks(BUILTIN))
        api.lua_pixelshader("paint", "framebuffer", None, None, "draw")
        assert seen == [(8, 6)]
        assert len(state.draws) == 1 and state.draws[0].image.shape == (6, 8, 4)
        assert not report.missing
        assert FRAMEBUFFER == "frm"


def _shader_api(state: ObjectState, report: CompatibilityReport) -> ObjApi:
    """GPU の代わりに出力先の大きさの空の絵を返す係で ``obj.pixelshader`` を走らせる"""

    def run(
        shader: object, images: list[object], size: tuple[int, int], numbers: object
    ) -> np.ndarray:
        del shader, images, numbers
        return blank_image(*size)

    return ObjApi(state, report=report, run_shader=run, shaders=shader_blocks(BUILTIN))


class TestShaderOutputs:
    def test_new_buffers_are_capped(self) -> None:
        # 台本が毎回違う名前へ描くと、画面 1 枚ぶんの絵が上限なく溜まってメモリを使い切る
        state = ObjectState(image=blank_image(4, 4), screen_w=8, screen_h=6)
        state.framebuffer = lambda: blank_image(8, 6)
        report = CompatibilityReport()
        api = _shader_api(state, report)
        for index in range(MAX_BUFFERS + 8):
            api.lua_pixelshader("paint", f"cache:{index}", "framebuffer")
        assert len(state.buffers) <= MAX_BUFFERS
        assert report.missing["obj.pixelshader（バッファの数が上限を超えた）"] == 8

    def test_effects_on_the_target_are_not_dropped(self) -> None:
        # 重ねる先に積んだぼかしを掛けずに重ねて捨てると、ぼかしが黙って消える
        # 掛けられない（GPU が無い）ときは効果を残し、重ねずに数える
        state = ObjectState(image=blank_image(4, 4), screen_w=8, screen_h=6)
        state.framebuffer = lambda: blank_image(8, 6)
        report = CompatibilityReport()
        api = _shader_api(state, report)
        api.lua_effect("ぼかし", "範囲", 5)
        assert len(state.effects) == 1
        api.lua_pixelshader("paint", "object", "framebuffer", None, "mask")
        assert len(state.effects) == 1
        assert report.missing["obj.pixelshader（重ねる先の効果を先に掛けられない）"] == 1


class TestShaderFailures:
    """描くはずの物を描けなかった ``obj.pixelshader`` は、走らせない設定と同じく印を立てる

    印が立たないと、シーンチェンジはわざと何も描かない台本と見分けられず、区間の頭から
    後の場面になる（切り替え方どおりに描き直さない）
    """

    def test_a_missing_shader_is_marked(self) -> None:
        # 壊れると、定義の無いシェーダで描く台本が区間の頭から後の場面になる
        api = _shader_api(ObjectState(image=blank_image(4, 4)), CompatibilityReport())
        api.lua_pixelshader("無い", "object", None)
        assert api.shader_refused

    def test_hlsl_that_cannot_be_moved_is_marked(self) -> None:
        # 壊れると、移せない HLSL で描く台本が区間の頭から後の場面になる
        state = ObjectState(image=blank_image(4, 4))
        report = CompatibilityReport()

        def run(*args: object) -> np.ndarray:
            return blank_image(4, 4)

        broken = {"p": "float4 p(float4 q : SV_Position) : SV_Target { for (;;) {} }"}
        api = ObjApi(state, report=report, run_shader=run, shaders=broken)
        api.lua_pixelshader("p", "object", None)
        assert api.shader_refused
        assert [line for line in report.missing if "HLSL を移せない" in line]

    def test_glsl_that_does_not_compile_is_marked(self) -> None:
        # 壊れると、GLSL が通らない台本が区間の頭から後の場面になる
        state = ObjectState(image=blank_image(4, 4))
        state.framebuffer = lambda: blank_image(4, 4)
        report = CompatibilityReport()

        def run(*args: object) -> np.ndarray:
            raise RuntimeError("通らない")

        api = ObjApi(state, report=report, run_shader=run, shaders=shader_blocks(BUILTIN))
        api.lua_pixelshader("paint", "framebuffer", None, None, "draw")
        assert api.shader_refused
        assert report.missing["obj.pixelshader（GLSL が通らない: RuntimeError）"] == 1

    def test_a_drawn_shader_is_not_marked(self) -> None:
        # 描けた物まで印を立てると、シェーダで描く本体の台本がどれも素通しになる
        state = ObjectState(image=blank_image(4, 4), screen_w=8, screen_h=6)
        api = _shader_api(state, CompatibilityReport())
        api.lua_pixelshader("paint", "framebuffer", None, None, "draw")
        assert not api.shader_refused


class TestShaderSettle:
    """``obj.pixelshader`` の資源と出力先に積んだ効果を先に掛けてから描く"""

    @staticmethod
    def _api(
        state: ObjectState, sizes: list[tuple[int, int]], *, bake: bool = True
    ) -> tuple[ObjApi, CompatibilityReport]:
        def run(
            shader: object, images: list[object], size: tuple[int, int], numbers: object
        ) -> np.ndarray:
            del shader, images, numbers
            sizes.append(size)
            return blank_image(*size)

        def grow(image: np.ndarray, effects: tuple[object, ...]) -> np.ndarray:
            # ぼかしと同じく周りを 2 画素ずつ広げる
            del effects
            return np.pad(image, ((2, 2), (2, 2), (0, 0)))

        report = CompatibilityReport()
        api = ObjApi(
            state,
            report=report,
            run_shader=run,
            shaders=shader_blocks(BUILTIN),
            apply_effects=grow if bake else None,
        )
        return api, report

    def test_the_target_size_is_taken_after_its_effects(self) -> None:
        # 壊れると、広がる前の大きさで描き、重ねるときに形が合わず下の絵を捨てる
        state = ObjectState(image=blank_image(4, 4), screen_w=8, screen_h=6)
        state.framebuffer = lambda: blank_image(8, 6)
        sizes: list[tuple[int, int]] = []
        api, report = self._api(state, sizes)
        api.lua_effect("ぼかし", "範囲", 4)
        api.lua_pixelshader("paint", "object", "framebuffer", None, "mask")
        assert sizes == [(8, 8)]
        assert state.image.shape[:2] == (8, 8)
        assert not api.shader_refused, report.missing

    def test_a_resource_whose_effects_cannot_be_applied_is_refused(self) -> None:
        # 壊れると、ぼかす前の絵をシェーダへ渡し、入れる所でぼかしを捨てる 印も立たない
        state = ObjectState(image=blank_image(4, 4), screen_w=8, screen_h=6)
        sizes: list[tuple[int, int]] = []
        api, report = self._api(state, sizes)
        api._bakes = MAX_BAKES
        api.lua_effect("ぼかし", "範囲", 4)
        api.lua_pixelshader("paint", "object", "object", None, "copy")
        assert sizes == []
        assert api.shader_refused
        assert len(state.effects) == 1
        assert report.missing['obj.pixelshader（資源 "object" を読めない）'] == 1

    def test_a_buffer_whose_effects_cannot_be_applied_is_refused(self) -> None:
        # 名前付きのバッファも同じ 持ち運んだぼかしを掛けずに渡さない
        state = ObjectState(image=blank_image(4, 4), screen_w=8, screen_h=6)
        sizes: list[tuple[int, int]] = []
        api, _report = self._api(state, sizes, bake=False)
        api.lua_effect("ぼかし", "範囲", 4)
        api.lua_copybuffer("cache:a", "obj")
        assert state.buffer_effects.get("cache:a")
        api.lua_pixelshader("paint", "framebuffer", "cache:a", None, "draw")
        assert sizes == []
        assert api.shader_refused


class TestEmbeddedText:
    def test_text_lua_does_not_reach_the_gpu(self) -> None:
        # テキスト欄の Lua は作品の文字の中に書ける 開いただけの作品が GPU を使えると、
        # 重いシェーダ 1 つでプレビューと書き出しが止まりうる
        called: list[object] = []

        def run(*args: object) -> np.ndarray:
            called.append(args)
            return blank_image(4, 4)

        report = CompatibilityReport()
        runtime = LuaScriptRuntime(report=report, run_shader=run)
        text = (
            "<?--[[pixelshader@p:\n"
            "float4 p(float4 q : SV_Position) : SV_Target { return q; }\n"
            ']]\nobj.pixelshader("p","object",{})?>'
        )
        runtime.expand_text(text, ObjectState(image=blank_image(4, 4)))
        assert called == []


class TestHlsl:
    def test_the_block_is_found_by_name(self) -> None:
        # 壊れると obj.pixelshader が登録名を引けず、図形ワイプ が素通しになる
        assert list(shader_blocks(BUILTIN)) == ["paint"]

    def test_textures_constants_and_entry_are_moved(self) -> None:
        # 壊れると移した GLSL が通らないか、資源と定数が別の値を読んで絵が崩れる
        shader = translate_pixel_shader(shader_blocks(BUILTIN)["paint"], "paint")
        assert shader.textures == ("before",)
        # float の後の float2 は同じ 16 バイトの組に入る（1 と 2 番）
        assert shader.constants == 3
        assert "shift = vec2(u_constants[1], u_constants[2]);" in shader.source
        assert "_fetch(before, ivec2(ivec2(pos.xy)))" in shader.source
        assert "1.0f" not in shader.source

    def test_a_vector_does_not_cross_a_register(self) -> None:
        # 壊れると HLSL の詰め方とずれ、後ろの定数がすべて 1 つずつずれた値になる
        hlsl = (
            "cbuffer c : register(b0) { float3 a; float2 b; };\n"
            "float4 main(float4 pos : SV_Position) : SV_Target { return float4(a, b.x); }\n"
        )
        shader = translate_pixel_shader(hlsl, "main")
        assert "b = vec2(u_constants[4], u_constants[5]);" in shader.source

    def test_an_entry_named_main_compiles(self, gl: object) -> None:
        # 入口を HLSL の名前のまま残すと、登録名 main の物が GLSL の void main() と重なって通らない
        del gl
        hlsl = "float4 main(float4 pos : SV_Position) : SV_Target { return float4(1, 0, 0, 1); }\n"
        Program(VERTEX_SHADER, translate_pixel_shader(hlsl, "main").source).release()

    def test_a_constant_named_like_a_component_compiles(self, gl: object) -> None:
        # 定数を #define で置くと、a という定数が c.a の成分の読みまで書き換えて通らない
        del gl
        hlsl = (
            "Texture2D t : register(t0);\n"
            "cbuffer c : register(b0) { float a; };\n"
            "float4 main(float4 pos : SV_Position) : SV_Target { return t[int2(pos.xy)] * a; }\n"
        )
        Program(VERTEX_SHADER, translate_pixel_shader(hlsl, "main").source).release()

    def test_a_glsl_keyword_used_as_a_name_is_renamed(self) -> None:
        # 壊れると本体の 図形ワイプ（引数の名前が input）の GLSL が通らず素通しになる
        hlsl = "float4 main(float4 input : SV_Position) : SV_Target { return input; }\n"
        assert "input_" in translate_pixel_shader(hlsl, "main").source

    def test_unsupported_shapes_are_refused(self) -> None:
        # 壊れると移せない HLSL を黙って崩れた GLSL にし、理由が互換性レポートに残らない
        hlsl = "float4x4 m;\nfloat4 main(float4 pos : SV_Position) : SV_Target { return pos; }\n"
        with pytest.raises(HlslError, match="行列"):
            translate_pixel_shader(hlsl, "main")
        loop = (
            "float4 main(float4 pos : SV_Position) : SV_Target {\n"
            "    float4 c = 0; for (int i = 0; i < 9; i++) { c += 0.1; } return c; }\n"
        )
        # 繰り返しは GPU が回し切るまで戻らず、Lua の命令数の上限でも止められない
        with pytest.raises(HlslError, match="繰り返し"):
            translate_pixel_shader(loop, "main")
        with pytest.raises(HlslError, match="入口"):
            translate_pixel_shader("float4 other() : SV_Target { return 0; }", "main")


#: 本体の 10 本 AviUtl2 v2.1.6a の script.scn2 に入っている物
BUILTIN_NAMES = (
    "発光",
    "レンズブラー",
    "ドア",
    "起き上がる",
    "リール回転",
    "図形ワイプ",
    "図形で隠す",
    "図形で隠す(放射)",
    "砕け散る",
    "ページめくり",
)


@pytest.mark.skipif(installed_aviutl2() is None, reason="手元に AviUtl2 本体が無い")
class TestRealInstall:
    """手元の本体の台本を読む 台本は配らないので、本体がある機械でだけ走る"""

    def test_the_ten_are_read(self) -> None:
        # 壊れると本体の物が一覧に入らず、10 本とも真ん中で入れ替わるだけになる
        folder = installed_aviutl2()
        assert folder is not None
        catalog = ScriptCatalog(roots=(), builtin=folder)
        catalog.scan()
        labels = {entry.label for entry in catalog.of_kind("scn")}
        assert {f"{name}(シーンチェンジ)" for name in BUILTIN_NAMES} <= labels

    @pytest.mark.parametrize("name", BUILTIN_NAMES)
    def test_each_runs_without_failing(self, name: str) -> None:
        # GPU の要る物（obj.pixelshader と効果の焼き込み）は数えるだけで、Lua は最後まで走る
        folder = installed_aviutl2()
        assert folder is not None
        catalog = ScriptCatalog(roots=(), builtin=folder)
        catalog.scan()
        (entry,) = [e for e in catalog.of_kind("scn") if e.label == f"{name}(シーンチェンジ)"]
        screen = blank_image(64, 36)
        screen[..., 3] = 255
        for progress in (0.0, 0.5, 1.0):
            state = ObjectState(
                image=screen.copy(),
                screen_w=64,
                screen_h=36,
                framebuffer=lambda: screen,
                scenechange=progress,
            )
            # 描く側（``_apply_params``）と同じく、見出しの既定を ``obj`` へ置く
            for spec in entry.definition().parameters:
                raw = spec.default_value()
                value = raw.at(0) if isinstance(raw, AnimatedValue) else raw
                state.values[spec.name] = lua_value(spec, value)
                if spec.name.startswith("track") and spec.name[5:].isdigit():
                    state.track[int(spec.name[5:])] = float(value)  # type: ignore[arg-type]
            result = LuaScriptRuntime(report=CompatibilityReport()).run(
                entry.source, state, header=entry.header, script=entry.label
            )
            assert not result.failed, (name, progress)
