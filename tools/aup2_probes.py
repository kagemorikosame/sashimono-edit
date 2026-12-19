r"""AviUtl2 本体に入っている物を 1 つずつ置いた .aup2 を AviUtl2 に作らせ、Sashimono で読んで数える

    .venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 menus --aviutl2 <aviutl2.exe>
    .venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 build
    .venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 save --aviutl2 <aviutl2.exe>
    .venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 count

.aup2 の読み込み（#460）を実物で確かめるための道具 互換層は実物を通すまで完成としない
（CLAUDE.md の 7） 配布されている .aup2 は手に入りにくいので、**AviUtl2 自身に書かせる**

1. ``menus`` AviUtl2 を起こし、〔メディアオブジェクトを追加〕〔フィルタオブジェクトを追加〕
   〔フィルタ効果を追加〕の一覧を読む（``menus.json``） フィルタ効果の一覧は選んでいる物で
   変わるので、図形・音声ファイル・カメラ制御を選んだ 3 回を読む
2. ``build`` 一覧のうち本体に入っている物を 1 つずつ置いた ``probes.aup2`` を書く 項目は名前
   だけを書く 値は AviUtl2 が保存するときに既定の値で埋める（v2.1.6a で確かめた）
3. ``save`` ``probes.aup2`` を写した ``saved.aup2`` を AviUtl2 に開かせ、〔プロジェクトを保存〕で
   書き直させる こうして出来た物は AviUtl2 が書いた実物
4. ``count`` ``saved.aup2`` を Sashimono の読み込みに通し、写せない所を回数の多い順に出す
   AviUtl2 が捨てた物（``probes.aup2`` に書いて ``saved.aup2`` に無い名前）も出す

本体に入っている物かどうかは、本体（``aviutl2.exe``）の中の文字列と、本体の隣のスクリプト
（``script.*2`` の ``@名前``）にある名前かで決める 一覧には利用者が足したスクリプトや
エイリアスやプラグインの物も並ぶが、それは本体の物ではない

**動かしている間は AviUtl2 の窓が前に出る** 本人に断ってから走らせる 設定のファイルは
``aviutl2_export.py`` と同じく控えを取り、閉じたあとに戻して確かめる
作業フォルダは既定で ``.work/aup2`` AviUtl2 が書いた物はリポジトリに入れない
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aviutl2_export import (  # noqa: E402
    EXE_NAME,
    RESTORE_FAILED,
    SavedSetting,
    data_folder,
    digest,
    find_aviutl2,
    restore_settings,
    save_settings,
)
from ymm4_export import run_script, ymm4_running  # noqa: E402

from sashimono.compat.aviutl.aup2 import (  # noqa: E402
    Aup2Project,
    aviutl2_folders,
    installed_aviutl2,
    load_aup2,
    resolve_variables,
)
from sashimono.compat.aviutl.catalog import (  # noqa: E402
    ScriptCatalog,
    set_builtin_script_setting,
    set_script_catalog,
)
from sashimono.compat.aviutl.mapping import map_object  # noqa: E402
from sashimono.compat.aviutl.report import CompatibilityReport  # noqa: E402
from sashimono.core.timebase import FrameRate  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCRIPT = Path(__file__).with_name("aviutl2_project.ps1")
DEFAULT_WORK = ROOT / ".work" / "aup2"
#: 1 回の起動を見切るまでの秒 起動・一覧の読み・閉じる待ちの分
RUN_SECONDS = 600
#: 見本のプロジェクトの大きさ 小さくして保存と読みを軽くする
WIDTH, HEIGHT, FPS = 640, 360, 30
#: 1 つの見本の長さ（フレーム）
LENGTH = 30

#: フィルタ効果の一覧を読むときに選んでおく中身 一覧は選んでいる物の種類で変わる
#: （図形には映像の効果、音声ファイルには音の効果、カメラ制御には光源など）
FOCUS_CONTENTS = ("図形", "音声ファイル", "カメラ制御")

#: 一覧の分類のうち、中身ではなく効果として並ぶ物 置くときは図形に積む
#: ``オフスクリーン描画`` は分類を持たずに一覧の頭に並ぶ
_FILTER_KINDS = ("filter", "filter_object")

#: 本体の効果の名前のうち、本体の文字列にそのままは無い物 本体の隣のスクリプトから読む
_SCRIPT_GLOB = "script.*2"


@dataclass(frozen=True)
class Probe:
    """見本 1 つ ``entries`` は節の並び（中身・効果…）で、名前だけを書く"""

    label: str
    entries: tuple[tuple[str, dict[str, str]], ...]
    #: 持ち主のシーン 0 はルート
    scene: int = 0


def parse_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--work", type=Path, default=DEFAULT_WORK, help="作業フォルダ")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("menus", "save"):
        command = sub.add_parser(name)
        command.add_argument("--aviutl2", type=Path, default=None, help="aviutl2.exe の場所")
    build = sub.add_parser("build")
    build.add_argument("--aviutl2", type=Path, default=None, help="本体の名前を読む aviutl2.exe")
    count = sub.add_parser("count")
    count.add_argument("--top", type=int, default=80, help="多い順に何件まで出すか")
    count.add_argument(
        "--project", type=Path, default=None, help="数える .aup2（既定は作業フォルダの saved.aup2）"
    )
    count.add_argument(
        "--aviutl2",
        type=Path,
        default=None,
        help="場所の変数を解く aviutl2.exe（既定は AVIUTL2_EXE と .aup2 の関連付け）",
    )
    return parser.parse_args(argv)


# --- 一覧を読む ----------------------------------------------------------------------------


def parse_menu_dump(text: str) -> dict[str, list[tuple[str, str]]]:
    """ps1 の書いた一覧を ``{一覧の名前: [(分類, 名前), …]}`` へ

    入れ子はタブの数で書かれている 子を持つ行は分類で、子を持たない行が置ける物
    分類を持たずに並ぶ物（``テキスト`` など）は分類を空にする
    """
    lists: dict[str, list[tuple[str, str]]] = {}
    current: list[tuple[str, str]] | None = None
    lines = [line.rstrip("\r\n") for line in text.lstrip("\ufeff").splitlines()]
    for index, line in enumerate(lines):
        if line.startswith("### "):
            current = lists.setdefault(line[4:].strip(), [])
            continue
        if current is None or not line.strip():
            continue
        depth = len(line) - len(line.lstrip("\t"))
        following = lines[index + 1] if index + 1 < len(lines) else ""
        has_children = (
            not following.startswith("### ")
            and len(following) - len(following.lstrip("\t")) > depth
        )
        if has_children:
            continue
        category = ""
        for back in range(index - 1, -1, -1):
            previous = lines[back]
            if previous.startswith("### "):
                break
            if len(previous) - len(previous.lstrip("\t")) < depth:
                category = previous.strip()
                break
        current.append((category, line.strip()))
    return lists


def focus_project(content: str, target: Path) -> None:
    """一覧を読むための小さなプロジェクト ``content`` を選んだ（``focus=1``）状態で開く"""
    lines = [
        *_header(target),
        "[0]",
        "layer=0",
        "focus=1",
        f"frame=0,{LENGTH - 1}",
        "[0.0]",
        f"effect.name={content}",
    ]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- 本体の物か ----------------------------------------------------------------------------


def builtin_names(exe: Path) -> set[str]:
    """本体に入っている名前 本体の中の UTF-16 の文字列と、隣の ``script.*2`` の ``@名前``"""
    data = exe.read_bytes()
    names: set[str] = set()
    # 文字列は UTF-16LE で、終わりの 0 で区切られている 偶数と奇数のどちらの番地から始まるかは
    # 決まっていないので、両方の並びで読んで 0 で割る 正規表現で 1 つずつ切り出すと、前の
    # 一致の終わりから読み始めるので並びがずれ、ドロップシャドウ のような本体の名前を取りこぼした
    for start in (0, 1):
        text = data[start : len(data) - (len(data) - start) % 2].decode("utf-16-le", "replace")
        names.update(part for part in text.split("\x00") if part)
    for script in sorted(exe.parent.glob(_SCRIPT_GLOB)):
        text = script.read_text(encoding="utf-8", errors="replace")
        names.update(line[1:].strip() for line in text.splitlines() if line.startswith("@"))
    return names


# --- 見本を並べる --------------------------------------------------------------------------


def probes_from(menus: dict[str, object], builtin: set[str]) -> tuple[list[Probe], list[str]]:
    """一覧から見本を作る 本体に無い物は外した名前として返す"""
    probes: list[Probe] = []
    skipped: list[str] = []
    seen: set[str] = set()

    def wanted(name: str) -> bool:
        if name in seen:
            return False
        seen.add(name)
        if name not in builtin:
            skipped.append(name)
            return False
        return True

    media = menus.get("media", [])
    assert isinstance(media, list)
    for _category, name in media:
        if wanted(name):
            probes.append(Probe(f"中身 {name}", ((name, {}),)))
    filters = menus.get("filters", {})
    assert isinstance(filters, dict)
    for content, listed in filters.items():
        for _category, name in listed:
            if wanted(name):
                probes.append(Probe(f"効果 {name}（{content}）", ((content, {}), (name, {}))))
    objects = menus.get("filter_object", [])
    assert isinstance(objects, list)
    for _category, name in objects:
        if wanted(name):
            probes.append(Probe(f"フィルタオブジェクト {name}", ((name, {}),)))
    return probes, skipped


def movement_probes(names: Iterable[str]) -> list[Probe]:
    """トラックバーの移動方法 1 つずつ 図形の X に掛ける"""
    return [
        Probe(
            f"移動方法 {name}",
            (("図形", {}), ("標準描画", {"X": f"0.00,100.00,{name},0"})),
        )
        for name in names
    ]


def scene_probes() -> list[Probe]:
    """シーンの見本 シーン 1 に中身を 1 つ置き、ルートのシーンのオブジェクトから引く"""
    return [
        Probe("シーン 1 の中身", (("テキスト", {"テキスト": "シーン"}),), scene=1),
        Probe("シーンを引く", (("シーン", {"シーン": "1"}),)),
    ]


def write_probes(probes: Sequence[Probe], target: Path) -> None:
    """見本を 1 つ 1 レイヤーに並べたプロジェクトを書く"""
    lines = [*_header(target)]
    scenes = sorted({probe.scene for probe in probes} - {0})
    for number in scenes:
        lines += _scene(number, f"シーン{number}")
    layers: Counter[int] = Counter()
    for index, probe in enumerate(probes):
        layer = layers[probe.scene]
        layers[probe.scene] += 1
        lines += [f"[{index}]", f"layer={layer}"]
        if probe.scene:
            lines.append(f"scene={probe.scene}")
        lines.append(f"frame=0,{LENGTH - 1}")
        for part, (name, params) in enumerate(probe.entries):
            lines += [f"[{index}.{part}]", f"effect.name={name}"]
            lines += [f"{key}={value}" for key, value in params.items()]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _header(target: Path) -> list[str]:
    return [
        "[project]",
        "version=2010601",
        f"file={target}",
        "display.scene=0",
        "preview.scene=0",
        *_scene(0, "Root"),
    ]


def _scene(number: int, name: str) -> list[str]:
    return [
        f"[scene.{number}]",
        f"scene={number}",
        f"name={name}",
        f"video.width={WIDTH}",
        f"video.height={HEIGHT}",
        f"video.rate={FPS}",
        "video.scale=1",
        "audio.rate=44100",
    ]


# --- AviUtl2 を動かす ----------------------------------------------------------------------


#: 同じ機械で 2 つ走らせないための錠 置き場は一時のフォルダ（AviUtl2 の設定の置き場には
#: 何も足さない）
LOCK = Path(tempfile.gettempdir()) / "sashimono-aup2-probes.lock"


def run_aviutl2(aviutl2: Path, project: Path, mode: str, out: Path | None = None) -> int:
    """ps1 を 1 回走らせる 設定の控えを取り、閉じたあとに戻して確かめる

    控えを取ってから戻すまでを錠で囲む 前の回の AviUtl2 が閉じてから設定を戻すまでの間に
    次の回が控えを取ると、AviUtl2 が書き直した設定を控えにして戻し、本人の設定が元へ
    戻らない（PR #590 の Sourcery の指摘）
    """
    try:
        handle = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        print(f"ほかの回が走っています 終わってから走らせてください（錠 {LOCK}）")
        print("走っている回が無いのに出るときは、前の回が途中で止まった残りです 消してください")
        return 1
    try:
        os.close(handle)
        return _run_locked(aviutl2, project, mode, out)
    finally:
        LOCK.unlink(missing_ok=True)


def _run_locked(aviutl2: Path, project: Path, mode: str, out: Path | None) -> int:
    if ymm4_running(EXE_NAME):
        print(f"{EXE_NAME} が開いています 作業中の物を壊さないように止めました")
        return 1
    folder = data_folder(aviutl2, os.environ)
    if folder is None or not folder.is_dir():
        print("AviUtl2 の設定の置き場が分からないので、閉じたあとに設定を戻せません 止めました")
        return 1
    kept_folder = project.parent / "settings-backup"
    if kept_folder.exists():
        # 前の回が戻せずに残した控え 上書きすると、本人の元の設定の唯一の写しが消える
        # （PR #590 の CodeRabbit の指摘） 本人が戻して消すまで走らない 戻す先は今回の
        # AviUtl2 からではなく、控えに書いた控えを取った先から引く
        print(f"前の回が戻せなかった設定の控えが {kept_folder} に残っています")
        for line in restore_steps(kept_folder):
            print(line)
        return 1
    saved = save_settings(folder)
    for item in saved:
        print(f"設定の控え {item.path.name} {digest(item.content)}")
    # 控えはディスクにも置く 戻せずに終わったとき、手元に中身が無いと元へ戻す手が無い
    # （PR #590 の CodeRabbit の指摘） 戻せたら消す
    kept = keep_settings(saved, kept_folder)
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SCRIPT),
        "-Aviutl2",
        str(aviutl2),
        "-Project",
        str(project),
        "-Mode",
        mode,
    ]
    if out is not None:
        command += ["-Out", str(out)]
    code, expired = run_script(command, RUN_SECONDS)
    if expired or ymm4_running(EXE_NAME):
        print("!!! AviUtl2 が閉じていないので、設定を戻していません")
        for line in restore_steps(kept):
            print(f"!!! {line}")
        return RESTORE_FAILED
    problems = restore_settings(saved)
    if problems:
        for problem in problems:
            print(f"!!! {problem}")
        for line in restore_steps(kept):
            print(f"!!! {line}")
        return RESTORE_FAILED
    shutil.rmtree(kept, ignore_errors=True)
    print("設定を戻しました")
    return code


#: 控えのフォルダに書く、控えを取った設定の置き場 本体を別の所から起こした次の回が、
#: 別の置き場へ戻すよう案内しないため
RESTORE_TO = "restore-to.txt"
#: 起動前に無かったファイルの印の終わり
ABSENT = ".absent"


def keep_settings(saved: Sequence[SavedSetting], folder: Path) -> Path:
    """設定の控えをフォルダへ書く 起動前に無かったファイルは ``<名前>.absent`` で印を残す

    控えを取った置き場も ``restore-to.txt`` に書く（PR #590 の CodeRabbit の指摘）
    """
    folder.mkdir(parents=True, exist_ok=True)
    # 丸ごとの道で書く 相対のままだと、別のフォルダから走らせた回の案内が別の所を指す
    places = {item.path.parent.resolve() for item in saved}
    (folder / RESTORE_TO).write_text("\n".join(str(place) for place in places), encoding="utf-8")
    for item in saved:
        if item.content is None:
            (folder / f"{item.path.name}{ABSENT}").write_bytes(b"")
        else:
            (folder / item.path.name).write_bytes(item.content)
    return folder


def restore_steps(folder: Path) -> list[str]:
    """残った控えから設定を戻す手順 戻す先は控えに書いた置き場で、分からなければそう言う"""
    record = folder / RESTORE_TO
    target = record.read_text(encoding="utf-8").strip() if record.is_file() else ""
    if not target or not Path(target).is_absolute():
        # 書かれていない・相対で書かれた記録は、今の作業中のフォルダ次第で別の所を指す
        return [
            f"控えを取った置き場が {folder} に書かれていません",
            "今回の AviUtl2 の置き場とは限らない どこの控えかを確かめてから戻してください",
        ]
    copied = sorted(
        path.name
        for path in folder.iterdir()
        if path.name != RESTORE_TO and not path.name.endswith(ABSENT)
    )
    removed = sorted(
        path.name.removesuffix(ABSENT) for path in folder.iterdir() if path.name.endswith(ABSENT)
    )
    steps = [f"AviUtl2 を閉じてから、次のとおり {target} へ戻してください"]
    steps += [f"  写す {folder / name} → {target}" for name in copied]
    steps += [f"  消す {target}\\{name}（起動前には無かった物）" for name in removed]
    steps.append(f"戻ったことを確かめてから {folder} を消してください")
    return steps


def _aviutl2(explicit: Path | None) -> Path | None:
    found, looked = find_aviutl2(explicit, os.environ)
    if found is None:
        print("AviUtl2（aviutl2.exe）が見つかりません 探した所")
        for place in looked:
            print(f"  {place}")
    return found


def command_menus(work: Path, explicit: Path | None) -> int:
    aviutl2 = _aviutl2(explicit)
    if aviutl2 is None:
        return 1
    work.mkdir(parents=True, exist_ok=True)
    result: dict[str, object] = {"filters": {}}
    for content in FOCUS_CONTENTS:
        project = work / "focus.aup2"
        dump = work / "menu.txt"
        focus_project(content, project)
        dump.unlink(missing_ok=True)
        code = run_aviutl2(aviutl2, project, "Menus", dump)
        if code != 0 or not dump.is_file():
            print(f"{content} を選んだ一覧を読めませんでした")
            return code or 1
        lists = parse_menu_dump(dump.read_text(encoding="utf-8"))
        # メディアオブジェクトとフィルタオブジェクトの一覧は選んでいる物で変わらない
        result.setdefault("media", lists.get("media", []))
        result.setdefault("filter_object", lists.get("filter_object", []))
        filters = result["filters"]
        assert isinstance(filters, dict)
        filters[content] = lists.get("filter", [])
        print(f"{content} を選んだフィルタ効果 {len(filters[content])} 個")
    (work / "menus.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"一覧を書きました {work / 'menus.json'}")
    return 0


def command_build(work: Path, explicit: Path | None) -> int:
    menus_file = work / "menus.json"
    if not menus_file.is_file():
        print(f"{menus_file} がありません 先に menus を走らせてください")
        return 1
    aviutl2 = _aviutl2(explicit)
    if aviutl2 is None:
        return 1
    menus = json.loads(menus_file.read_text(encoding="utf-8"))
    builtin = builtin_names(aviutl2)
    probes, skipped = probes_from(menus, builtin)
    movements = sorted(name for name in movement_names(aviutl2) if name in builtin)
    probes += movement_probes(movements)
    probes += scene_probes()
    target = work / "probes.aup2"
    write_probes(probes, target)
    (work / "probes.json").write_text(
        json.dumps(
            {"probes": [probe.label for probe in probes], "skipped": skipped},
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    print(f"{len(probes)} 個の見本を並べました {target}")
    print(f"本体に無いので外した物 {len(skipped)} 個: {'、'.join(skipped)}")
    return 0


def movement_names(aviutl2: Path) -> list[str]:
    """移動方法の名前 本体の隣の ``script.tra2`` と、本体に入っている物

    本体に入っている物は一覧を外から読めない（オブジェクト設定の窓の中） AviUtl2 の設定
    （``aviutl2.ini``）は使ったことのある移動方法ごとに ``[Movement.名前]`` の節を書くので、
    そこからも拾い、本体の名前にあるかで絞る（:func:`command_build`）
    """
    names: set[str] = set()
    tra = aviutl2.parent / "script.tra2"
    if tra.is_file():
        text = tra.read_text(encoding="utf-8", errors="replace")
        names.update(line[1:].strip() for line in text.splitlines() if line.startswith("@"))
    folder = data_folder(aviutl2, os.environ)
    ini = folder / "aviutl2.ini" if folder is not None else None
    if ini is not None and ini.is_file():
        text = ini.read_text(encoding="utf-8", errors="replace")
        names.update(re.findall(r"^\[Movement\.(.+)\]\s*$", text, flags=re.MULTILINE))
    return sorted(names)


def command_save(work: Path, explicit: Path | None) -> int:
    source = work / "probes.aup2"
    if not source.is_file():
        print(f"{source} がありません 先に build を走らせてください")
        return 1
    aviutl2 = _aviutl2(explicit)
    if aviutl2 is None:
        return 1
    target = work / "saved.aup2"
    shutil.copyfile(source, target)
    code = run_aviutl2(aviutl2, target, "Save")
    if code == 0:
        print(f"AviUtl2 が保存しました {target}")
    return code


# --- 数える --------------------------------------------------------------------------------


def entry_names(path: Path) -> Counter[str]:
    """ファイルに書かれた ``effect.name`` の数 AviUtl2 が捨てた物を見つけるのに使う"""
    text = path.read_text(encoding="utf-8", errors="replace")
    return Counter(re.findall(r"^effect\.name=(.*)$", text, flags=re.MULTILINE))


def count_project(path: Path, top: int, install: Path | None = None) -> int:
    """読み込みと同じ解き方で数える 本体の場所は読み込み（:func:`installed_aviutl2`）と同じ順で探す

    本体の隣に data を置く使い方で本体を渡さないと、場所の変数を別の置き場へ解き、ある画像を
    「見つからない」と数える（PR #590 の CodeRabbit の指摘）
    """
    project = load_aup2(path)
    report = CompatibilityReport()
    if install is not None:
        # 本体のシーンチェンジ（script.scn2）も渡した本体から読む 読み込みと同じく、
        # 渡さなければ AVIUTL2_EXE と関連付けから探す（#593）
        set_builtin_script_setting(str(install), enabled=True)
        catalog = ScriptCatalog()
        catalog.scan()
        set_script_catalog(catalog)
    folders = aviutl2_folders(install=install or installed_aviutl2())
    project = resolve_variables(project, folders, report)
    note_unbound_scenes(project, report)
    objects = 0
    for scene in project.scenes:
        rate = FrameRate(int(scene.settings.get("video.rate", "30") or 30))
        for obj in scene.objects:
            objects += 1
            try:
                map_object(obj, rate, report=report)
            except Exception as exc:  # 1 つが落ちても残りを数える 落ちた物は数えて出す
                report.note_missing(f"写す途中で落ちた: {type(exc).__name__}: {exc}")
    print(f"{path.name}: シーン {len(project.scenes)} 個 オブジェクト {objects} 個")
    total = sum(report.missing.values())
    print(f"写せない所 {len(report.missing)} 種 {total} 回")
    for line, times in report.missing.most_common(top):
        print(f"  {times:4d}  {line}")
    return 0


def note_unbound_scenes(project: Aup2Project, report: CompatibilityReport) -> None:
    """映すシーンの無い ``シーン`` オブジェクトを数える 読み込み（``aup2_commands``）と同じ決まり

    読み込みは中身があるか引かれているルート以外のシーンだけを作り、作れなかった番号を引く物を
    置かずに数える ``map_object`` だけを通すと、ここを数え落とす（PR #590 の CodeRabbit の指摘）
    """
    present = {scene.number for scene in project.scenes if not scene.is_root}
    for scene in project.scenes:
        for obj in scene.objects:
            content = obj.content
            if (
                content is not None
                and content.name == "シーン"
                and content.integer("シーン", 0) not in present
            ):
                report.note_missing("未対応の中身: シーン")


def command_count(work: Path, project: Path | None, top: int, install: Path | None = None) -> int:
    target = project or work / "saved.aup2"
    if not target.is_file():
        print(f"{target} がありません 先に save を走らせてください")
        return 1
    source = work / "probes.aup2"
    if project is None and source.is_file():
        dropped = entry_names(source) - entry_names(target)
        if dropped:
            print(f"AviUtl2 が保存で落とした物 {sum(dropped.values())} 個")
            for name, times in dropped.most_common():
                print(f"  {times:4d}  {name}")
    return count_project(target, top, install.parent if install is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    work: Path = arguments.work.resolve()
    if arguments.command in ("menus", "save") and sys.platform != "win32":
        print("AviUtl2 は Windows でしか動かないので、この副命令も Windows 専用です")
        return 1
    if arguments.command == "menus":
        return command_menus(work, arguments.aviutl2)
    if arguments.command == "build":
        return command_build(work, arguments.aviutl2)
    if arguments.command == "save":
        return command_save(work, arguments.aviutl2)
    return command_count(work, arguments.project, arguments.top, arguments.aviutl2)


if __name__ == "__main__":
    sys.exit(main())
