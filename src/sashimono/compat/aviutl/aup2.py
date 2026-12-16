"""AviUtl2 のプロジェクト（``.aup2``）を読む

``.exo`` と同じ INI に似た文字の形で、オブジェクトの節（``[0]`` ``[0.1]``）の書き方は
AviUtl2 のエイリアス（``.object``）と同じ 違いは次の 4 つで、どれも AviUtl2 v2.1.6a に
保存させた物で確かめた（#460 ``tools/aup2_probes.py``）

- ``[project]`` は版と自分の場所、``[scene.N]`` はシーンごとの大きさ・フレームレート・音のレート
- オブジェクトの持ち主のシーンは見出しの ``scene=N`` で決まる 書いていなければルート（0）
  ``[scene.1]`` の後ろへ書いただけのオブジェクトは、AviUtl2 もルートへ置いた
- レイヤーは 0 始まり（``.exo`` と ``.exa`` は 1 始まり） ここで 1 始まりへ揃えて返す
- ``[layer.N]`` はレイヤーの設定（``layer=`` の番号・``name`` ``lock`` ``hide``） 番号の N は
  通し番号で、どのレイヤーかは ``layer=`` が決める

素材の場所は AviUtl2 の場所の変数（``%Figure%\\a.svg`` など）で書けるので、ここで解く
（:func:`resolve_variables`） 解き方は AviUtl2 に保存させて確かめた AviUtl2 は読むときに
変数を解き、保存では丸ごとの道で書き直す 名前は大文字と小文字を区別し、知らない名前は
そのまま残した

ここでも**解釈しない** 値は文字列のまま持ち、内部のモデルへの写しは ``.exo`` と同じ
:mod:`sashimono.compat.aviutl.mapping` が行う
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from sashimono.compat.aviutl.encoding import read_text
from sashimono.compat.aviutl.exo import (
    LAYER_LIMIT,
    ExoEntry,
    ExoFile,
    ExoObject,
    ExoParseError,
    build_objects,
    section_number,
)
from sashimono.compat.aviutl.report import CompatibilityReport

__all__ = [
    "AUP2_SUFFIX",
    "VARIABLE_FOLDERS",
    "Aup2Layer",
    "Aup2Project",
    "Aup2Scene",
    "aviutl2_folders",
    "installed_aviutl2",
    "load_aup2",
    "parse_aup2",
    "resolve_variables",
]

AUP2_SUFFIX = ".aup2"

#: ``%AppData%`` の下のフォルダを指す場所の変数 名前とフォルダの名前は同じ
#: AviUtl2 v2.1.6a の本体の文字列にあった名前を 1 つずつ書いたプロジェクトを保存させ、
#: どれも ``<設定の置き場>\\<名前>`` に解かれたのを確かめた ``%AppInstall%`` は本体の
#: フォルダ、``%AppData%`` は設定の置き場そのもの
VARIABLE_FOLDERS = (
    "Default",
    "Preset",
    "Alias",
    "Font",
    "Transition",
    "Figure",
    "Plugin",
    "Script",
    "Language",
    "Log",
    "Backup",
)

#: 場所の変数の形 名前は英字だけ（本体の物はどれもそう） ``%`` を含む普通のファイル名を
#: 変数と読み違えないよう、値の頭に来た物だけを見る
_VARIABLE = re.compile(r"^%([A-Za-z]+)%")

#: 節の名前 ``[scene.0]`` と ``[layer.0]``
_NAMED_SECTION = re.compile(r"^(scene|layer)\.([0-9]+)$")


@dataclass(frozen=True, slots=True)
class Aup2Layer:
    """レイヤーの設定 番号は 1 始まり（オブジェクトの :attr:`ExoObject.layer` と同じ）"""

    layer: int
    scene: int = 0
    name: str = ""
    hidden: bool = False
    locked: bool = False


@dataclass(frozen=True, slots=True)
class Aup2Scene:
    """1 つのシーン ルートは 0"""

    number: int
    name: str = ""
    settings: dict[str, str] = field(default_factory=dict)
    objects: tuple[ExoObject, ...] = ()
    layers: tuple[Aup2Layer, ...] = ()

    @property
    def is_root(self) -> bool:
        return self.number == 0

    def hidden_layers(self) -> frozenset[int]:
        return frozenset(item.layer for item in self.layers if item.hidden)

    def as_exo(self) -> ExoFile:
        """``.exo`` の読み込みと同じ道へ渡す形 大きさとレートは ``.exo`` の名前で持つ"""
        settings = {
            "width": self.settings.get("video.width", "1920"),
            "height": self.settings.get("video.height", "1080"),
            "rate": self.settings.get("video.rate", "30"),
            "scale": self.settings.get("video.scale", "1"),
            "audio_rate": self.settings.get("audio.rate", "44100"),
        }
        return ExoFile(settings=settings, objects=self.objects, encoding="utf-8", generation=2)


@dataclass(frozen=True, slots=True)
class Aup2Project:
    """読み込んだ ``.aup2`` 全体"""

    settings: dict[str, str] = field(default_factory=dict)
    scenes: tuple[Aup2Scene, ...] = ()

    @property
    def version(self) -> str:
        return self.settings.get("version", "")

    @property
    def root(self) -> Aup2Scene:
        """ルートのシーン 書いていないファイルでも空のルートを返す"""
        return next((s for s in self.scenes if s.is_root), Aup2Scene(number=0, name="Root"))

    def scene(self, number: int) -> Aup2Scene | None:
        return next((s for s in self.scenes if s.number == number), None)

    @property
    def object_count(self) -> int:
        return sum(len(scene.objects) for scene in self.scenes)


def parse_aup2(text: str) -> Aup2Project:
    """本文を読む 場所の変数はまだ解かない（:func:`resolve_variables`）"""
    project: dict[str, str] = {}
    scene_settings: dict[int, dict[str, str]] = {}
    layer_settings: list[dict[str, str]] = []
    # オブジェクトの節 キーは ``(オブジェクト番号, 要素番号 or None)`` （.exo の読み手と同じ）
    sections: dict[tuple[int, int | None], dict[str, str]] = {}
    order: list[tuple[int, int | None]] = []
    current: dict[str, str] | None = None
    seen_project = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = _open_section(
                line[1:-1].strip(), project, scene_settings, layer_settings, sections, order
            )
            seen_project = seen_project or line == "[project]"
            continue
        if current is None:
            # 節の外の行 AviUtl2 は書かない 読み捨てる
            continue
        name, separator, value = line.partition("=")
        if separator:
            current[name.strip()] = value.strip()

    if not seen_project:
        # [project] の無い物は .exo かエイリアス ここで読むと世代や区間を取り違える
        raise ExoParseError("AviUtl2 のプロジェクト（[project] の節）ではない")

    objects = build_objects(sections, order, generation=2)
    owners = {index: _as_int(sections.get((index, None), {}).get("scene"), 0) for index, _ in order}
    numbers = sorted({0, *scene_settings, *owners.values()})
    layers = [_layer(values) for values in layer_settings]
    scenes = tuple(
        Aup2Scene(
            number=number,
            name=scene_settings.get(number, {}).get("name", ""),
            settings=scene_settings.get(number, {}),
            # レイヤーは 0 始まりで書かれている こちらの読み手（.exo と同じ）は 1 始まりで扱う
            objects=tuple(
                replace(obj, layer=obj.layer + 1)
                for obj in objects
                if owners.get(obj.index, 0) == number
            ),
            layers=tuple(layer for layer in layers if layer.scene == number),
        )
        for number in numbers
    )
    return Aup2Project(settings=project, scenes=scenes)


def load_aup2(path: Path) -> Aup2Project:
    """ファイルを読む 大きすぎるファイルは ``OSError`` で断る（:mod:`sashimono.compat.limits`）"""
    target = Path(path)
    try:
        text, _ = read_text(target)
    except OSError as exc:
        raise ExoParseError(f"開けない: {target} ({exc})") from exc
    try:
        return parse_aup2(text)
    except ExoParseError as exc:
        raise ExoParseError(f"{target.name}: {exc}") from exc


#: AviUtl2 の本体の場所を教える環境変数 道具（tools/aviutl2_export.py）と同じ名前
ENVIRONMENT_KEY = "AVIUTL2_EXE"


def installed_aviutl2(environ: Mapping[str, str] | None = None) -> Path | None:
    """AviUtl2 の本体のフォルダ 分からなければ ``None``

    環境変数 ``AVIUTL2_EXE`` → ``.aup2`` の関連付けの順に見る 本体の隣に ``data`` を置いた
    使い方では設定の置き場が本体の隣になり、本体の場所が分からないと ``%Figure%`` を
    ``%PROGRAMDATA%`` の側へ解いてしまう（PR #590 の Sourcery の指摘） AviUtl2 は zip を
    好きな所へ展開して使うので、決まった置き場を当て推量では探さない
    """
    env = os.environ if environ is None else environ
    named = env.get(ENVIRONMENT_KEY)
    if named:
        named_exe = Path(named)
        return named_exe.parent if named_exe.is_file() else None
    associated = _associated_exe()
    return associated.parent if associated is not None and associated.is_file() else None


def _associated_exe() -> Path | None:
    """``.aup2`` を開く命令から exe を取り出す 関連付けが無ければ ``None``

    Windows だけ（#612 で Windows だけのままにすると決めた） AviUtl2 は Windows でしか動かず、
    ほかの OS には入っている本体も関連付けも無く、レジストリの代わりを OS ごとに探しても
    見つかる物が無い ほかの OS では ``AVIUTL2_EXE`` を見るだけにする 本体の場所が分からなくても
    ``.aup2`` は読める（解けない場所の変数は :func:`resolve_variables` が残して数える）
    """
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, AUP2_SUFFIX) as key:
            kind = str(winreg.QueryValue(key, None))
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{kind}\shell\open\command") as key:
            command = str(winreg.QueryValue(key, None)).strip()
    except OSError:
        return None
    # ``"J:\…viutl2.exe" "%1"`` の頭 引用符が無ければ最初の空白まで
    if command.startswith('"'):
        end = command.find('"', 1)
        head = command[1:end] if end > 0 else ""
    else:
        head = command.split(" ", 1)[0]
    return Path(head) if head.lower().endswith(".exe") else None


def aviutl2_folders(
    environ: Mapping[str, str] | None = None, install: Path | None = None
) -> dict[str, Path]:
    """場所の変数の名前と、解いた先のフォルダ

    設定の置き場は AviUtl2 の決まり（``aviutl2.txt``）のとおり、本体の隣に ``data`` が
    あればそこ、無ければ ``%PROGRAMDATA%\\aviutl2`` 本体の場所はこちらからは分からないので、
    渡されたときだけ ``AppInstall`` を足す 解けない変数は残して数える（:func:`resolve_variables`）
    """
    env = os.environ if environ is None else environ
    folders: dict[str, Path] = {}
    data: Path | None = None
    if install is not None:
        folders["AppInstall"] = install
        if (install / "data").is_dir():
            data = install / "data"
    if data is None:
        program_data = env.get("PROGRAMDATA")
        data = Path(program_data) / "aviutl2" if program_data else None
    if data is not None:
        folders["AppData"] = data
        folders.update({name: data / name for name in VARIABLE_FOLDERS})
    return folders


def resolve_variables(
    project: Aup2Project,
    folders: Mapping[str, Path],
    report: CompatibilityReport | None = None,
) -> Aup2Project:
    """値の頭の場所の変数を解いた写しを返す

    AviUtl2 は ``%Figure%`` を ``<設定の置き場>\\Figure``（終わりに区切りの無い形）に置き換え、
    後ろの文字を区切りを補わずにそのままつなぐ v2.1.6a に ``%AppInstall%inst.png`` を保存させると
    ``<本体のフォルダ>inst.png``（本体のフォルダの隣の名前）になった（#460） 区切りを補うと、
    AviUtl2 が開く物と別のファイルを指す 素材の欄
    （``ファイル``）に限らず、パターン画像や図形の種類の SVG にも書けるので、値を選ばずに見る
    解けない名前（本体の場所が分からないときの ``%AppInstall%`` や、本体に無い名前）は
    そのまま残し、名前ごとに数える 黙って落とすと、素材が見つからない理由を追えない
    """

    def resolve(value: str) -> str:
        match = _VARIABLE.match(value)
        if match is None:
            return value
        folder = folders.get(match.group(1))
        if folder is None:
            if report is not None:
                report.note_missing(f"AviUtl2 の場所の変数: %{match.group(1)}%")
            return value
        return str(folder) + value[match.end() :]

    def entry(item: ExoEntry) -> ExoEntry:
        params = {key: resolve(value) for key, value in item.params.items()}
        return item if params == item.params else replace(item, params=params)

    scenes = tuple(
        replace(
            scene,
            objects=tuple(
                replace(obj, entries=tuple(entry(item) for item in obj.entries))
                for obj in scene.objects
            ),
        )
        for scene in project.scenes
    )
    return replace(project, scenes=scenes)


def _open_section(
    name: str,
    project: dict[str, str],
    scene_settings: dict[int, dict[str, str]],
    layer_settings: list[dict[str, str]],
    sections: dict[tuple[int, int | None], dict[str, str]],
    order: list[tuple[int, int | None]],
) -> dict[str, str] | None:
    """節の頭 行を書き込む先を返す 知らない節は ``None`` （中身を読み捨てる）"""
    if name == "project":
        return project
    named = _NAMED_SECTION.match(name)
    if named is not None:
        number = section_number(named.group(2))
        if number is None:
            # 桁の多すぎる番号 int へ渡すと ValueError が読み込みの外へ漏れる
            return None
        if named.group(1) == "scene":
            return scene_settings.setdefault(number, {})
        values: dict[str, str] = {}
        layer_settings.append(values)
        return values
    head, separator, tail = name.partition(".")
    index = section_number(head)
    part = section_number(tail) if separator else None
    if index is None or (separator and part is None):
        return None
    key = (index, part)
    if key not in sections:
        sections[key] = {}
        order.append(key)
    return sections[key]


def _layer(values: dict[str, str]) -> Aup2Layer:
    layer = _as_int(values.get("layer"), 0) + 1
    if layer > LAYER_LIMIT:
        # オブジェクトの番号と同じ上限（exo.LAYER_LIMIT） 置く側がこの番号のトラックを探す
        raise ExoParseError(f"レイヤーの番号 {layer} が大きすぎる（{LAYER_LIMIT} まで）")
    return Aup2Layer(
        layer=layer,
        scene=_as_int(values.get("scene"), 0),
        name=values.get("name", ""),
        hidden=values.get("hide", "0").strip() not in ("", "0"),
        locked=values.get("lock", "0").strip() not in ("", "0"),
    )


def _as_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(float(value))
    # 桁の大きい値で読み込みごと落ちないように（exo.py の _as_int と同じ #515）
    except (ValueError, OverflowError):
        return default
