"""スクリプトのフォルダを走査して、使える形に並べる

AviUtl はスクリプトを拡張子で区別する

===========  ==========================================================
``.anm``     アニメーション効果 オブジェクトの動きを作る 一番多い
``.obj``     カスタムオブジェクト 中身そのものを作る
``.scn``     シーンチェンジ
``.cam``     カメラ効果
``.tra``     トラックバー変化（移動方法）
===========  ==========================================================

AviUtl2 世代では末尾に ``2`` が付く（``.anm2`` など） 読み方は同じなので、
拡張子から種類だけを取り出して同じように扱う

見つけたスクリプトは :class:`~sashimono.effects.EffectDefinition` として
エフェクトの一覧へ登録する **そうすると設定 UI もプリセットもキーフレームも
自前のエフェクトとまったく同じ経路に乗る** これが制御文字を
``ParameterSpec`` へ写しておいた狙い
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from sashimono.compat.aviutl.control import ScriptHeader, ScriptSection, split_scripts
from sashimono.compat.aviutl.encoding import read_text
from sashimono.compat.aviutl.report import CompatibilityReport, global_report
from sashimono.core import userdirs
from sashimono.core.i18n import tr_later
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.runtime import app_dir

__all__ = [
    "KIND_LABELS",
    "PORTABLE_SCRIPTS_DIR",
    "SCRIPT_SUFFIXES",
    "ScriptCatalog",
    "ScriptEntry",
    "builtin_script_folder",
    "builtin_script_setting",
    "default_script_roots",
    "field_lua_allowed",
    "is_aviutl2_install",
    "script_catalog",
    "set_builtin_script_setting",
    "set_field_lua_allowed",
    "set_script_catalog",
    "set_user_shader_setting",
    "user_shader_setting",
]

#: 配った zip で、``Sashimono.exe`` の隣に置くスクリプト置き場の名前
#: パッケージを作る側（tools/build_package.py）も同じ名前で空のフォルダを作る
PORTABLE_SCRIPTS_DIR = "scripts"

#: 読み込む拡張子と、その種類
SCRIPT_SUFFIXES: dict[str, str] = {
    ".anm": "anm",
    ".obj": "obj",
    ".scn": "scn",
    ".cam": "cam",
    ".tra": "tra",
    ".anm2": "anm",
    ".obj2": "obj",
    ".scn2": "scn",
    ".cam2": "cam",
    ".tra2": "tra",
}

#: 値は分類の名前として照らす（:mod:`sashimono.compat.looks`）ので日本語のまま持ち、出す所で訳す
KIND_LABELS: dict[str, str] = {
    "anm": tr_later("アニメーション効果"),
    "obj": tr_later("カスタムオブジェクト"),
    "scn": tr_later("シーンチェンジ"),
    "cam": tr_later("カメラ効果"),
    "tra": tr_later("トラックバー変化"),
}

#: エフェクト種別の接頭辞 プロジェクトファイルにそのまま出るので変えない
PREFIX = "aviutl:"


@dataclass(frozen=True, slots=True)
class ScriptEntry:
    """使えるスクリプト 1 つ"""

    #: エフェクト種別 ``aviutl:フォルダ/ファイル.anm:名前``
    identifier: str
    kind: str
    name: str
    path: Path
    source: str
    header: ScriptHeader
    #: スクリプトが置かれている実際のフォルダ 共通処理（.mod2）を探すのに使う
    folder: Path | None = None
    #: AviUtl2 本体の隣の ``script.*2`` から読んだ物か（#593） 本体の物は .aup2 に
    #: ``発光(シーンチェンジ)`` のように名前だけで書かれ、ファイル名を添えない
    builtin: bool = False
    #: .aup2 から名前だけで引けるか 本体の物と、本体の物を利用者が同じ所へ置いて差し替えた物
    #: 差し替えた物は本体の物ではない（:attr:`builtin` は偽）が、.aup2 には名前だけで書かれる
    by_name: bool = False
    #: 本体の印（:func:`is_aviutl2_install`）を確かめたフォルダから読んだ本体の台本か
    #: ``obj.pixelshader`` を利用者の設定によらず走らせるのはこれだけ 場所を関連付けや
    #: 環境変数から見つけただけでは信じない（別のアプリのフォルダかもしれない）
    trusted: bool = False

    @property
    def label(self) -> str:
        return self.name or self.path.stem

    @property
    def category(self) -> str:
        return KIND_LABELS.get(self.kind, "AviUtl")

    def definition(self) -> EffectDefinition:
        """エフェクトの定義として見せる

        ``fragment_shader`` は持たない GPU のシェーダではなく Lua で動くので、
        描画側（:mod:`sashimono.engine.render`）が種別を見て振り分ける
        """
        return EffectDefinition(
            kind=self.identifier,
            label=self.label,
            category=self.category,
            parameters=self.header.parameters,
        )


def default_script_roots() -> tuple[Path, ...]:
    """既定で見に行くフォルダ

    アプリ自身のフォルダに加えて、AviUtl2 が入っていればその ``Script`` も見る
    すでに持っている資産を、わざわざコピーしなくても使えるようにするため

    配った zip では **``Sashimono.exe`` の隣の ``scripts``** も読む 同梱の見本の置き場で、
    前の版の案内どおりそこへ置いている人もいる ただし新しい版の zip を手で展開し直して
    フォルダごと入れ替えると中身が消えるので、置き場として案内するのは ``%APPDATA%`` の側
    （〔互換〕→〔スクリプトフォルダを開く〕が開く Issue #138） 自動更新は新しい版へ写し、
    起動したときに ``%APPDATA%`` の側へ移す（:mod:`sashimono.update.portable` Issue #244）

    **並びを変えない** 同じ名前は後に読んだ方が勝つ exe の隣をいちばん先（いちばん負ける）に
    置いているので、そこから ``%APPDATA%`` へ移しても、どれが使われるかは変わらない
    """
    roots: list[Path] = []
    beside = app_dir()
    if beside is not None:
        roots.append(beside / PORTABLE_SCRIPTS_DIR)
    # APPDATA の有無で分けない 置き場は userdirs が XDG まで見て決めるので、ここで
    # APPDATA だけを条件にすると、引き継ぎで写した先とここで探す先が食い違う
    roots.append(userdirs.config_root() / "scripts")

    program_data = os.environ.get("PROGRAMDATA")
    if program_data:
        roots.append(Path(program_data) / "aviutl2" / "Script")
    return tuple(roots)


#: 本体の台本の置き場の設定（#593） 設定画面（``Preferences``）が起動したときと変えたときに
#: :func:`set_builtin_script_setting` で入れる 空の置き場は関連付けと ``AVIUTL2_EXE`` から探す
_builtin_folder = ""
_builtin_enabled = True
#: 利用者の台本の ``obj.pixelshader`` を GPU で走らせるか 既定は切
#: （:func:`set_user_shader_setting`）
_user_shaders = False
#: AI が作品の欄の Lua を書くのを許しているか（:func:`set_field_lua_allowed`） 既定は切
_field_lua_allowed = False
#: 共有の一覧の中身と登録簿の定義をまとめて入れ替える錠
#: 別々に入れ替えると、描く側が新しい本文に古い設定欄の定義を合わせて描きうる
_PUBLISH_LOCK = threading.RLock()


def set_user_shader_setting(enabled: bool) -> None:
    """利用者の台本の ``obj.pixelshader`` を GPU で走らせるか

    GPU に描かせた処理は描画と同じ流れで終わるまで待ち、Lua の命令数の上限でも止められない
    本体の台本（中身を知っている物）は走らせ、利用者が置いた台本は設定で入れたときだけ
    走らせる 切っている間は理由を添えて数え、シェーダの所を飛ばして描く
    """
    global _user_shaders
    _user_shaders = enabled


def user_shader_setting() -> bool:
    """利用者の台本の ``obj.pixelshader`` を走らせるか 書き出しの子へ写すのに使う"""
    return _user_shaders


def set_field_lua_allowed(allowed: bool) -> None:
    """AI が作品の欄の Lua を書くのを許しているか（設定の ``ai_field_lua``）

    許していれば、AI が開いた作品（:attr:`~sashimono.core.model.Project.field_lua_held`）の
    欄の Lua も走らせる 止めるかは作品が持ち、許す設定は作品の値より上で効く 窓ごとに別の
    プロセスなので、プロセスの値で持つ（書き出しの子へは親が写す）
    """
    global _field_lua_allowed
    _field_lua_allowed = allowed


def field_lua_allowed() -> bool:
    """AI が作品の欄の Lua を書くのを許しているか 書き出しの子へ写すのに使う"""
    return _field_lua_allowed


def set_builtin_script_setting(folder: str, *, enabled: bool) -> None:
    """本体の台本を読むかと、本体のフォルダ（空は自動で探す）を決める

    コア層は設定画面の ``Preferences`` を知らないので、画面の側から値だけを入れてもらう
    書き出しの子は別のプロセスなので、親が値を写して渡す（``export_job.AviUtlRuntime``）
    """
    global _builtin_folder, _builtin_enabled
    _builtin_folder = folder
    _builtin_enabled = enabled


def builtin_script_setting() -> tuple[str, bool]:
    """いまの設定（本体のフォルダ, 読むか） 書き出しの子へ写すのに使う"""
    return _builtin_folder, _builtin_enabled


def builtin_script_folder() -> Path | None:
    """本体の台本（``script.scn2`` など）を読むフォルダ 読まないか見つからなければ ``None``

    設定で選んだフォルダが先 空なら .aup2 の読み込みと同じく ``AVIUTL2_EXE`` と関連付けから
    探す（:func:`~sashimono.compat.aviutl.aup2.installed_aviutl2`） Linux と macOS には
    関連付けが無いので、Windows から本体のフォルダを写して設定で選んでもらう 本体の exe が
    無くても台本があれば読めるよう、exe の有無は見ない
    """
    if not _builtin_enabled:
        return None
    if _builtin_folder:
        chosen = Path(_builtin_folder)
        return chosen if chosen.is_dir() else None
    # aup2 は mapping を通じてこの一覧を引くので、頭で読むと輪になる
    from sashimono.compat.aviutl.aup2 import installed_aviutl2

    return installed_aviutl2()


#: AviUtl2 の本体に添えてある説明の頭に必ずある文字 v2.1.6a で確かめた
_INSTALL_NOTE_MARK = b"AviUtl ExEdit2"


def is_aviutl2_install(folder: Path) -> bool:
    """``folder`` が AviUtl2 本体のフォルダと確かめられるか

    本体の exe（``aviutl2.exe`` 頭が ``MZ``）と、本体に添えた説明（``aviutl2.txt`` の頭に
    ``AviUtl ExEdit2``）の両方を見る 本体の exe に版の情報は入っていない（v2.1.6a で確かめた）
    関連付けや ``AVIUTL2_EXE`` が別のアプリを指していても、その隣の台本を本体の物として
    信じて GPU で走らせない
    """
    try:
        with (folder / "aviutl2.exe").open("rb") as exe:
            if exe.read(2) != b"MZ":
                return False
        with (folder / "aviutl2.txt").open("rb") as note:
            return _INSTALL_NOTE_MARK in note.read(1024)
    except OSError:
        return False


def _builtin_files(folder: Path) -> list[Path]:
    """本体の隣の ``script.*2`` 本体の物は 1 段目にしか無いので下のフォルダは見ない

    本体のフォルダには ``data`` や ``Plugin`` が入りうる 下まで探すと、利用者が置いた物を
    本体の物として名前だけで引いてしまう
    """
    return sorted(
        path
        for path in folder.glob("script.*")
        if path.is_file()
        and path.suffix.lower().endswith("2")
        and path.suffix.lower() in SCRIPT_SUFFIXES
    )


def _publish(before: Mapping[str, ScriptEntry], after: Mapping[str, ScriptEntry]) -> None:
    """``after`` の定義を登録簿へ入れ、``before`` にあって ``after`` に無い物を外す

    定義を作れずに外した台本の古い定義が残ると、画面や AI が使える効果として見せるのに、
    描く側には走らせる本文が無い :data:`_PUBLISH_LOCK` の中で呼ぶ
    """
    for entry in after.values():
        registry.register(entry.definition(), replace=True)
    for gone in set(before) - set(after):
        registry.unregister(gone)


class ScriptCatalog:
    """スクリプトを探して覚えておく"""

    def __init__(
        self,
        roots: tuple[Path, ...] | None = None,
        *,
        report: CompatibilityReport | None = None,
        builtin: Path | None = None,
    ) -> None:
        """``roots`` を省くと既定の置き場と、設定で決めた本体の台本（:func:`builtin_script_folder`）

        ``roots`` を渡したときは本体の台本を読まない（渡せば読む） 試験と道具が、手元の
        AviUtl2 の有無で中身を変えないため
        """
        if roots is None:
            roots = default_script_roots()
            builtin = builtin if builtin is not None else builtin_script_folder()
        self.roots = roots
        #: 本体の台本を読むフォルダ 読まなければ ``None``
        self.builtin = builtin
        self._report = report if report is not None else global_report
        self._entries: dict[str, ScriptEntry] = {}

    def scan(self) -> tuple[ScriptEntry, ...]:
        """フォルダを走査して一覧を作り直す

        読めないファイルがあっても止まらない 1 つのスクリプトのせいで
        他の数百本が使えなくなる方が困る
        """
        # 新しい一覧を別に作ってから入れ替える 今の一覧を空にして詰め直すと、並んで走る
        # 描画（プレビューの裏の描画係）が、走査の間だけ前にも後にもある台本を見失う
        entries: dict[str, ScriptEntry] = {}
        if self.builtin is not None:
            # 本体の印が無いフォルダの台本も名前で引けるようにはするが、信じない
            # （利用者の台本と同じく、設定で入れたときだけシェーダを走らせる）
            trusted = is_aviutl2_install(self.builtin)
            # 本体の物をいちばん先に読む 同じ識別子は後に読んだ利用者の物が勝つ
            for path in _builtin_files(self.builtin):
                for entry in self._read(self.builtin, path):
                    entries[entry.identifier] = replace(
                        entry, builtin=True, by_name=True, trusted=trusted
                    )
        for root in self.roots:
            if not root.exists():
                continue
            for path in sorted(_script_files(root)):
                for entry in self._read(root, path):
                    replaced = entries.get(entry.identifier)
                    # 本体の物を差し替えた物は、本体の物と同じく名前だけで引けるままにする
                    # 外すと .aup2 の読み込みで見つからず、真ん中で入れ替える
                    by_name = replaced is not None and replaced.by_name
                    entries[entry.identifier] = replace(entry, by_name=by_name)
        entries = self._usable(entries)
        if self is _catalog:
            # 描く側が引く共有の一覧は、定義の登録・中身の入れ替え・プレビューの記録を捨てるのを
            # 1 つの錠の中で済ませる 書き出しの写しも同じ錠の中で一覧と記録を写すので、新しい
            # 一覧を前の記録と比べることも、記録が消えた所で比べずに通すことも無い
            # 道具や試験が作る別の一覧は登録簿へ入れない（呼ぶ側が決める）
            from sashimono.compat.aviutl.snapshot import forget_runs

            with _PUBLISH_LOCK:
                _publish(self._entries, entries)
                self._entries = entries
                forget_runs()
        else:
            self._entries = entries
        return self.all()

    def _usable(self, entries: dict[str, ScriptEntry]) -> dict[str, ScriptEntry]:
        """定義を作れる台本だけを残す 作れない物（同じ名前の欄を 2 つ書いた物など）は記録する

        1 本のせいで止めると、台本を使わない作品の書き出しまで毎回止まる（走査で読めない
        ファイルを飛ばすのと同じ）
        """
        kept: dict[str, ScriptEntry] = {}
        for key, entry in entries.items():
            try:
                entry.definition()
            except ValueError as exc:
                # 確かめて記録するだけ 共有の登録簿は変えない（独立に走査した一覧が、共有の
                # 一覧の有効な定義を消さない） 外すのは公開する所（:func:`_publish`）
                self._report.note_failure(
                    f"{entry.path.name}@{entry.label}", f"設定欄を作れない: {exc}"
                )
                continue
            kept[key] = entry
        return kept

    def entries(self) -> Mapping[str, ScriptEntry]:
        """いま公開している一覧 入れ替えるときは丸ごと差し替えるので、取った物は変わらない

        描く側はコマの頭で 1 つ取り、そのコマの中では同じ物を引く 途中で読み直されても、
        前と後の台本が 1 つのコマに混ざらない
        """
        return self._entries

    def register_all(self) -> int:
        """一覧をエフェクトの登録簿へ入れる 戻り値は登録した数

        すでにある同名の定義は差し替える スクリプトは編集されうるもので、
        走査し直したときに古い設定欄が残る方が困る
        定義を作れない台本（同じ名前の欄を 2 つ書いた物など）は記録して一覧から外し、次へ進む
        1 本のせいで止めると、台本を使わない作品の書き出しまで毎回止まる（走査で読めない
        ファイルを飛ばすのと同じ）
        """
        with _PUBLISH_LOCK:
            kept = self._usable(self._entries)
            _publish(self._entries, kept)
            self._entries = kept
            return len(kept)

    def rescan_builtin(self, folder: Path | None) -> int:
        """本体の台本の置き場を ``folder`` に替えて読み直す

        戻り値は新しく名前だけで引けるようになった台本の数 本体の物と、本体の物を利用者が
        差し替えた物の両方を数える 差し替えた物だけを持つ人（利用者の置き場に本体の
        ``script.scn2`` を丸ごと置いた人）も、本体を選んだ後は .aup2 の読み直しで描き方が変わる
        読まなくなった本体の台本は登録簿からも外す 残すと、画面や AI が使える効果として
        見せるのに、描く側には走らせる本文が無い 利用者の台本は残す（読み直しで差し替わる）
        """
        named = {key for key, entry in self._entries.items() if entry.by_name}
        before = {key for key, entry in self._entries.items() if entry.builtin}
        self.builtin = folder
        self.scan()
        self.register_all()
        for gone in before - set(self._entries):
            registry.unregister(gone)
        return len({key for key, entry in self._entries.items() if entry.by_name} - named)

    def all(self) -> tuple[ScriptEntry, ...]:
        return tuple(sorted(self._entries.values(), key=lambda e: (e.kind, e.label)))

    def of_kind(self, kind: str) -> tuple[ScriptEntry, ...]:
        return tuple(entry for entry in self.all() if entry.kind == kind)

    def get(self, identifier: str) -> ScriptEntry | None:
        return self._entries.get(identifier)

    def add_text(self, identifier: str, text: str, *, kind: str = "anm") -> ScriptEntry:
        """ファイルを介さずに 1 本足す 試験と、貼り付けからの取り込み用"""
        section = split_scripts(text)[0]
        entry = ScriptEntry(
            identifier=identifier,
            kind=kind,
            name=section.header.name or identifier,
            path=Path(identifier),
            source=section.source,
            header=section.header,
        )
        # 丸ごと差し替える 取った一覧（:meth:`entries`）を描いている所を変えない
        self._entries = {**self._entries, identifier: entry}
        return entry

    def _read(self, root: Path, path: Path) -> Iterator[ScriptEntry]:
        kind = SCRIPT_SUFFIXES.get(path.suffix.lower())
        if kind is None:
            return
        try:
            text, _ = read_text(path)
        except OSError as exc:
            self._report.note_failure(path.name, f"開けない: {exc}")
            return

        relative = _relative(root, path)

        def broken(title: str, exc: ValueError) -> None:
            # 制御文字から設定欄を作れない節（範囲の崩れた値など）だけを飛ばす
            # ファイルごと飛ばすと、同じファイルの読めていた節まで使えなくなる
            where = f"{path.name}@{title}" if title else path.name
            self._report.note_failure(where, f"制御文字を読めない: {exc}")

        sections = split_scripts(text, on_error=broken)
        for index, section in enumerate(sections):
            yield _entry(relative, kind, index, section, path.parent)


def _entry(
    relative: str, kind: str, index: int, section: ScriptSection, folder: Path | None = None
) -> ScriptEntry:
    name = section.header.name
    identifier = f"{PREFIX}{relative}:{name or index}"
    for line in section.header.unknown:
        global_report.note_control(line)
    return ScriptEntry(
        identifier=identifier,
        kind=kind,
        name=name,
        path=Path(relative),
        source=section.source,
        header=section.header,
        folder=folder,
    )


def _relative(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:  # pragma: no cover - 走査の結果なので通常は起きない
        return path.name


def _script_files(root: Path) -> Iterator[Path]:
    for suffix in SCRIPT_SUFFIXES:
        yield from root.rglob(f"*{suffix}")


#: アプリ全体で 1 つ 描画側も UI も同じ一覧を見る
_catalog: ScriptCatalog | None = None


def script_catalog() -> ScriptCatalog:
    """共有のスクリプト一覧 初めて呼ばれたときに走査する"""
    global _catalog
    if _catalog is None:
        # 読み終えてから入れる 先に入れると、途中で落ちたときに読みかけの一覧が残り、
        # 次に引いた所がそれを使う
        created = ScriptCatalog()
        created.scan()
        with _PUBLISH_LOCK:
            # 並んで初めて引いた所が先に入れていれば、そちらを使う
            if _catalog is None:
                created.register_all()
                _catalog = created
    return _catalog


def set_script_catalog(catalog: ScriptCatalog) -> None:
    """一覧を差し替える 試験と、フォルダを変えたときに使う"""
    from sashimono.compat.aviutl.snapshot import forget_runs

    global _catalog
    # 定義を入れてから一覧を差し替える（:data:`_PUBLISH_LOCK`） 前の一覧にあって新しい一覧に
    # 無い定義も外す 残すと、走らせる本文の無い効果を使える物として見せる
    with _PUBLISH_LOCK:
        before = _catalog.entries() if _catalog is not None else {}
        catalog.register_all()
        for gone in set(before) - set(catalog.entries()):
            registry.unregister(gone)
        _catalog = catalog
        # プレビューで見た物は前の一覧の物 新しい一覧と比べて書き出しを断らない
        # 一覧と同じ錠の中で捨てる（scan と同じ理由）
        forget_runs()
