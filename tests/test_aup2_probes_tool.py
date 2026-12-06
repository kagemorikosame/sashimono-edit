"""``tools/aup2_probes.py`` の一覧の読み方・見本の並べ方・数え方（#460）

AviUtl2 は起動しない ps1 が書く一覧の形と、書いたプロジェクトを Sashimono で読み直した物だけを見る
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from sashimono.compat.aviutl.aup2 import load_aup2

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "aviutl2_project.ps1"


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("aup2_probes", ROOT / "tools" / "aup2_probes.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


#: ps1 が書く一覧の形 入れ子はタブ 子を持つ行は分類
DUMP = (
    "\ufeff### media\nテキスト\n図形\nカスタムオブジェクト\n\t集中線\n\t誰かの部品\n"
    "### filter\nぼかし\n\tぼかし\n\tレンズブラー\nオフスクリーン描画\n### filter_object\n"
)


def test_the_dump_keeps_leaves_with_their_category(tool: ModuleType) -> None:
    # 分類を置ける物として読むと、AviUtl2 に無い名前の見本を並べてしまう
    lists = tool.parse_menu_dump(DUMP)
    assert lists["media"] == [
        ("", "テキスト"),
        ("", "図形"),
        ("カスタムオブジェクト", "集中線"),
        ("カスタムオブジェクト", "誰かの部品"),
    ]
    assert lists["filter"] == [
        ("ぼかし", "ぼかし"),
        ("ぼかし", "レンズブラー"),
        ("", "オフスクリーン描画"),
    ]
    assert lists["filter_object"] == []


def test_only_builtin_names_become_probes(tool: ModuleType) -> None:
    # 利用者が足したスクリプトやエイリアスは本体の物ではない 混ぜると本体の穴の数が狂う
    menus = {
        "media": [("", "テキスト"), ("カスタムオブジェクト", "誰かの部品")],
        "filters": {"図形": [("ぼかし", "ぼかし")]},
        "filter_object": [("ぼかし", "ぼかし")],
    }
    probes, skipped = tool.probes_from(menus, {"テキスト", "ぼかし"})
    assert [probe.entries for probe in probes] == [
        (("テキスト", {}),),
        (("図形", {}), ("ぼかし", {})),
    ]
    assert skipped == ["誰かの部品"]


def test_builtin_names_are_read_at_either_alignment(tool: ModuleType, tmp_path: Path) -> None:
    # 本体の文字列は偶数と奇数のどちらの番地からも始まる 片方だけ読むと本体の名前を取りこぼす
    exe = tmp_path / "aviutl2.exe"
    exe.write_bytes(
        b"\x00"
        + "ぼかし".encode("utf-16-le")
        + b"\x00\x00"
        + "縁取り".encode("utf-16-le")
        + b"\x00\x00"
    )
    (tmp_path / "script.anm2").write_text("@震える\n--track0:x,0,1,0\n", encoding="utf-8")
    names = tool.builtin_names(exe)
    assert {"ぼかし", "縁取り", "震える"} <= names


def test_written_probes_keep_their_scene(tool: ModuleType, tmp_path: Path) -> None:
    # 持ち主のシーンを scene= で書かないと、AviUtl2 はルートへ置く
    target = tmp_path / "probes.aup2"
    probes = [*tool.scene_probes(), *tool.movement_probes(["直線移動"])]
    tool.write_probes(probes, target)
    document = load_aup2(target)
    child = document.scene(1)
    assert child is not None
    assert len(child.objects) == 1
    assert len(document.root.objects) == 2
    moved = document.root.objects[1].entries[1]
    assert moved.params["X"] == "0.00,100.00,直線移動,0"


def test_dropped_names_are_found(tool: ModuleType, tmp_path: Path) -> None:
    # AviUtl2 は知らない名前のオブジェクトを保存で捨てた 数えないと捨てられた物に気付けない
    written = tmp_path / "probes.aup2"
    saved = tmp_path / "saved.aup2"
    written.write_text("effect.name=ぼかし\neffect.name=無い物\n", encoding="utf-8")
    saved.write_text("effect.name=ぼかし\n", encoding="utf-8")
    assert tool.entry_names(written) - tool.entry_names(saved) == {"無い物": 1}


def test_settings_are_kept_on_disk(tool: ModuleType, tmp_path: Path) -> None:
    # 戻せずに終わったとき、控えが手元に無いと本人の設定を元へ戻せない
    # （PR #590 の CodeRabbit の指摘）
    from aviutl2_export import SavedSetting

    saved = [
        SavedSetting(tmp_path / "aviutl2.ini", b"[a]\n"),
        SavedSetting(tmp_path / "explorer.ini", None),
    ]
    folder = tool.keep_settings(saved, tmp_path / "控え")
    assert (folder / "aviutl2.ini").read_bytes() == b"[a]\n"
    assert (folder / "explorer.ini.absent").exists()
    # 戻す手順は控えを取った置き場へ写し、起動前に無かった物を消す（PR #590 の CodeRabbit の指摘）
    steps = "\n".join(tool.restore_steps(folder))
    assert f"写す {folder / 'aviutl2.ini'} → {tmp_path}" in steps
    assert "explorer.ini（起動前には無かった物）" in steps
    assert "restore-to" not in steps


def test_the_place_is_recorded_whole(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 相対で書くと、別のフォルダから走らせた回の案内が別の所を指す（PR #590 の CodeRabbit の指摘）
    from aviutl2_export import SavedSetting

    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)
    folder = tool.keep_settings(
        [SavedSetting(Path("data") / "aviutl2.ini", b"x")], tmp_path / "控え"
    )
    monkeypatch.chdir(tmp_path / "控え")
    steps = "\n".join(tool.restore_steps(folder))
    assert f"→ {tmp_path / 'data'}" in steps
    (folder / "restore-to.txt").write_text("data", encoding="utf-8")
    assert "書かれていません" in tool.restore_steps(folder)[0]


def test_steps_do_not_guess_the_place_without_a_record(tool: ModuleType, tmp_path: Path) -> None:
    # 控えを取った置き場が分からないのに今回の置き場へ戻すよう案内すると、別の設定を上書きする
    folder = tmp_path / "控え"
    folder.mkdir()
    (folder / "aviutl2.ini").write_bytes(b"x")
    assert "書かれていません" in tool.restore_steps(folder)[0]


def test_a_left_backup_stops_the_next_run(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 前の回が戻せずに残した控えを次の回が上書きすると、本人の元の設定の写しが消える
    # （PR #590 の CodeRabbit の指摘）
    data = tmp_path / "data"
    data.mkdir()
    (data / "aviutl2.ini").write_bytes(
        b"AviUtl2 \xe3\x81\x8c\xe6\x9b\xb8\xe3\x81\x8d\xe7\x9b\xb4\xe3\x81\x97\xe3\x81\x9f"
    )
    left = tmp_path / "work" / "settings-backup"
    left.mkdir(parents=True)
    (left / "aviutl2.ini").write_bytes(b"original")
    monkeypatch.setattr(tool, "ymm4_running", lambda _name: False)
    monkeypatch.setattr(tool, "data_folder", lambda _exe, _env: data)
    ran: list[object] = []

    def fake_script(*args: object) -> tuple[int, bool]:
        ran.append(args)
        return 0, False

    monkeypatch.setattr(tool, "run_script", fake_script)
    code = tool._run_locked(Path("a.exe"), tmp_path / "work" / "p.aup2", "Save", None)
    assert code == 1
    assert ran == []
    assert (left / "aviutl2.ini").read_bytes() == b"original"


def test_a_scene_object_without_its_scene_is_counted(tool: ModuleType) -> None:
    # 読み込みは映すシーンの無い シーン オブジェクトを置かずに数える 数える道具も同じに数える
    from sashimono.compat.aviutl.aup2 import parse_aup2
    from sashimono.compat.aviutl.report import CompatibilityReport

    text = (
        "[project]\nversion=2010601\n[scene.0]\nscene=0\nname=Root\n"
        "[scene.1]\nscene=1\nname=子\n"
        "[0]\nlayer=0\nframe=0,9\n[0.0]\neffect.name=シーン\nシーン=99\n"
        "[1]\nlayer=1\nframe=0,9\n[1.0]\neffect.name=シーン\nシーン=1\n"
    )
    report = CompatibilityReport()
    tool.note_unbound_scenes(parse_aup2(text), report)
    assert report.missing["未対応の中身: シーン"] == 1


def test_the_script_is_utf8_with_a_bom() -> None:
    # BOM が無いと Windows PowerShell 5.1 は Shift_JIS として読み、メニューの名前が全部化ける
    assert SCRIPT.read_bytes().startswith(b"\xef\xbb\xbf")


def test_a_second_run_is_refused_while_one_holds_the_lock(
    tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 控えを取ってから戻すまでを錠で囲まないと、2 つの回が互いの控えを書き戻して、
    # 本人の AviUtl2 の設定が AviUtl2 の書き直した物のまま残る（PR #590 の Sourcery の指摘）
    lock = tmp_path / "錠"
    lock.write_bytes(b"")
    monkeypatch.setattr(tool, "LOCK", lock)
    called: list[object] = []

    def fake_run(*args: object) -> int:
        called.append(args)
        return 0

    monkeypatch.setattr(tool, "_run_locked", fake_run)
    assert tool.run_aviutl2(Path("a.exe"), Path("a.aup2"), "Save") == 1
    assert called == []
    assert lock.exists()
    lock.unlink()
    assert tool.run_aviutl2(Path("a.exe"), Path("a.aup2"), "Save") == 0
    assert len(called) == 1
    assert not lock.exists()
