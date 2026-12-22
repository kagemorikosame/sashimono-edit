"""書き出しが描く台本の写し（#593）

書き出しは描き終えるまで時間がかかる その間に台本・共通処理（モジュール）・設定が変わっても、
書き出しの絵が前と後の物で混ざらないよう、始めに **写し** を 1 つ取り、描く間はそれだけを見る
同じプロセスの書き出しも、別のプロセスの子も同じ写しで描く（子へは写しそのものを渡し、子は
名前を探し直さない）

写しに入れる物

- 作品が実際に描く台本（:func:`~sashimono.engine.package.plan.drawn_script_kinds`）の
  :class:`~sashimono.compat.aviutl.catalog.ScriptEntry`（本文と見出し）
- 台本が ``require`` と ``obj.module`` で探したモジュールの場所（探した名前ごと）と、
  Lua のモジュールの本文（実行に使ったのと同じバイト列）
- DLL（``.mod2`` の DLL と汎用プラグイン）は写せないので、場所と中身の要約だけ
  読む前に今のファイルと比べ、違えば読まずに書き出しを断る（:attr:`ScriptSnapshot.refused`）
- 利用者の台本のシェーダを走らせるか・DLL を読むかの設定

プレビューで見た物と書き出す物が違うこと（プレビューの後に台本を書き換えた）は、書き出しの
始めに 1 度だけ、写しとプレビューで走らせた時の要約（:func:`note_run` などで覚えた物）を比べて
知らせる（:func:`take_snapshot`）
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sashimono.compat.aviutl.catalog import ScriptEntry, script_catalog, user_shader_setting
from sashimono.compat.limits import FILE_LIMIT, read_limited

__all__ = [
    "LookupKey",
    "ModuleFile",
    "ScriptSnapshot",
    "entry_digest",
    "file_digest",
    "forget_runs",
    "note_file",
    "note_lookup",
    "note_plugin",
    "note_run",
    "take_snapshot",
]

#: モジュールを探した鍵（台本のフォルダ, 名前, 探した拡張子の並び） フォルダは文字で持つ
LookupKey = tuple[str, str, tuple[str, ...]]

#: 要約を作るときに 1 度に読む大きさ 大きい DLL も、手元に置くのはこれだけ
_CHUNK = 1 << 20


def file_digest(path: Path) -> str:
    """ファイルの中身の sha256 読めなければ空の文字

    1 MiB ずつ読んで流し込む 大きさの上限は掛けない（上限を超えた物を空の文字にすると、
    後で中身が変わっても同じ空の文字どうしで一致してしまう） 手元に置くのは 1 MiB だけ
    """
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as reader:
            while chunk := reader.read(_CHUNK):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def bytes_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entry_digest(entry: ScriptEntry) -> str:
    """台本 1 本の要約 本文・見出し・本体の物か・信じるかを混ぜる どれが変わっても絵が変わりうる"""
    text = "\0".join((entry.source, repr(entry.header), str(entry.builtin), str(entry.trusted)))
    return bytes_digest(text.encode("utf-8"))


@dataclass(frozen=True, slots=True)
class ModuleFile:
    """写しに入れたモジュールのファイル 1 つ"""

    path: str
    #: 中身の sha256（:func:`file_digest`） 読めなければ空の文字
    digest: str
    #: Lua の本文のバイト列 DLL・上限を超えた物・読めない物は ``None``
    data: bytes | None
    #: DLL（コンパイル済みの Lua を含む :func:`~sashimono.compat.aviutl.runtime._is_native`）か
    native: bool


def read_module(path: Path, *, native: bool) -> ModuleFile:
    """モジュールのファイルを写す Lua の本文は上限（64 MiB）までしか読まない

    上限を超えた Lua のモジュールは今までどおり読まずに記録する（写しにも入れない）
    要約は大きさに関わらず 1 MiB ずつ読んで作る
    """
    if native:
        return ModuleFile(str(path), file_digest(path), None, native=True)
    try:
        data = read_limited(path, FILE_LIMIT)
    except OSError:
        return ModuleFile(str(path), file_digest(path), None, native=False)
    return ModuleFile(str(path), bytes_digest(data), data, native=False)


@dataclass(slots=True)
class _Run:
    """プレビューで台本 1 本を走らせた時に見た物"""

    entry: str = ""
    #: 要約を作った本文 同じ物なら毎コマ作り直さない
    source: ScriptEntry | None = None
    lookups: dict[LookupKey, str | None] = field(default_factory=dict)
    #: 場所 → （要約, DLL か）
    files: dict[str, tuple[str, bool]] = field(default_factory=dict)
    #: モジュールの名前 → （汎用プラグインの場所, 要約） 出すプラグインが無ければ ``None``
    plugins: dict[str, tuple[str, str] | None] = field(default_factory=dict)


#: 台本の種類ごとに、プレビュー（写しを持たずに走らせた所）で見た物
#: 共有の一覧を読み直すと捨てる（:func:`forget_runs`）
_runs: dict[str, _Run] = {}
_RUNS_LOCK = threading.Lock()


def _run_of(kind: str) -> _Run:
    return _runs.setdefault(kind, _Run())


#: プレビューの記録の世代 共有の一覧を読み直して記録を捨てるたびに増える（:func:`forget_runs`）
_epoch = 0


def run_epoch() -> int:
    """今の記録の世代 描く側は一覧を取る**前**に取り、記録するときに添える

    一覧を読み直した後に終わった古いプレビューが、古い一覧の本文や、それが読んだモジュールで
    記録を作り直さないため 一覧より先に取れば、古い一覧には必ず古い世代が付く
    """
    return _epoch


def _current(epoch: int | None) -> bool:
    """``epoch`` が今の世代か ``_RUNS_LOCK`` の中で呼ぶ

    ``None`` は世代を見ない（世代を持たない呼び手）
    """
    return epoch is None or epoch == _epoch


def note_run(kind: str, entry: ScriptEntry, epoch: int | None = None) -> None:
    """台本 ``kind`` を ``entry`` の本文で走らせた ``epoch`` は一覧を取った時の世代"""
    if not kind:
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        run = _run_of(kind)
        if run.source is not entry:
            run.source = entry
            run.entry = entry_digest(entry)


def note_lookup(kind: str, key: LookupKey, path: Path | None, epoch: int | None = None) -> None:
    """台本 ``kind`` がモジュールを ``key`` で探し、``path`` を選んだ（無ければ ``None``）"""
    if not kind:
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _run_of(kind).lookups[key] = str(path) if path is not None else None


def note_file(
    kind: str, path: Path, digest: str, *, native: bool, epoch: int | None = None
) -> None:
    """台本 ``kind`` が、中身が ``digest`` の ``path`` のモジュールを使った"""
    if not kind:
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _run_of(kind).files[str(path)] = (digest, native)


def note_plugin(
    kind: str, name: str, path: str | None, digest: str, epoch: int | None = None
) -> None:
    """台本 ``kind`` が、汎用プラグイン ``path`` の出すモジュール ``name`` を使った

    ``path`` が ``None`` は、その名前を出すプラグインが無かった（ファイルを探す道へ進んだ）
    """
    if not kind:
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _run_of(kind).plugins[name] = (path, digest) if path is not None else None


def forget_runs() -> None:
    """覚えたプレビューの記録を捨てる 共有の一覧を読み直した時に呼ぶ

    捨てないと、書き換えたモジュールを読み直した後も、前の中身と比べて断り続ける
    """
    global _epoch
    with _RUNS_LOCK:
        _runs.clear()
        _epoch += 1


class ScriptSnapshot:
    """書き出しが描く台本の写し（モジュールの頭の説明を参照）

    探した名前とファイルは、写しに無い物を初めて使った時にも 1 度だけ探して写しへ入れ、
    それからは同じ物を使う（プレビューで走らせていない台本も、書き出しの中では揃う）
    別のプロセスへ渡すので、錠は渡さず向こうで作り直す
    """

    def __init__(
        self,
        entries: Mapping[str, ScriptEntry],
        *,
        roots: tuple[Path, ...] = (),
        user_shaders: bool = False,
        native_modules: bool = True,
        all_plugins: bool = False,
        lookups: Mapping[LookupKey, str | None] | None = None,
        files: Mapping[str, ModuleFile] | None = None,
        plugins: Mapping[str, tuple[str, str] | None] | None = None,
        preview: Mapping[str, _Run] | None = None,
    ) -> None:
        self._entries = dict(entries)
        #: 写しを取った時に、一覧と同じ錠の中で写したプレビューの記録
        #: （:meth:`differs_from_preview`）
        #: 子へは渡さない（子は比べない）
        self._preview: dict[str, _Run] = dict(preview or {})
        #: モジュールを探すフォルダ（台本の置き場）
        self.roots = roots
        #: 利用者の台本の ``obj.pixelshader`` を走らせるか
        self.user_shaders = user_shaders
        #: DLL のモジュールと汎用プラグインを読むか
        self.native_modules = native_modules
        #: 写しに無い名前を探す時に、汎用プラグインを全部読んで探すか（写しを取った時の設定）
        #: 書き出しの途中で設定を変えても、同じプロセスと子で探す範囲が同じになる
        self.all_plugins = all_plugins
        self._lookups: dict[LookupKey, str | None] = dict(lookups or {})
        self._files: dict[str, ModuleFile] = dict(files or {})
        self._plugins: dict[str, tuple[str, str] | None] = dict(plugins or {})
        #: 読む前に比べた DLL が写しと違った理由 立ったら書き出しは書き上げずに断る
        self.refused: str | None = None
        #: 読む前に比べて同じだった DLL の場所 毎コマ読み直して比べない
        self._checked: set[str] = set()
        self._lock = threading.Lock()

    def __getstate__(self) -> dict[str, Any]:
        state = {name: value for name, value in vars(self).items() if name != "_lock"}
        state["_preview"] = {}
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        vars(self).update(state)
        self._lock = threading.Lock()

    # --- 台本 ---

    def entries(self) -> Mapping[str, ScriptEntry]:
        return self._entries

    def get(self, identifier: str) -> ScriptEntry | None:
        return self._entries.get(identifier)

    # --- モジュール ---

    def lookup(self, key: LookupKey, find: Callable[[], Path | None]) -> Path | None:
        """``key`` で探したモジュールの場所 写しに無ければ ``find`` で 1 度だけ探して入れる"""
        with self._lock:
            if key in self._lookups:
                found = self._lookups[key]
                return Path(found) if found is not None else None
        path = find()
        with self._lock:
            # 並んで探した所が先に入れていれば、そちらに揃える
            chosen = self._lookups.setdefault(key, str(path) if path is not None else None)
        return Path(chosen) if chosen is not None else None

    def module(self, path: Path, probe: Callable[[], bool]) -> ModuleFile:
        """``path`` のモジュールの写し 写しに無ければ 1 度だけ読んで入れる

        Lua か DLL かは写しの :attr:`ModuleFile.native` で決める 写しにある物は今のファイルの
        頭を見ない（写しの後に別の形式へ書き換えられても、写した本文で描くか、DLL なら比べて断る）
        写しに無い物だけ ``probe`` で今のファイルの形式を見る
        """
        name = str(path)
        with self._lock:
            known = self._files.get(name)
        if known is not None:
            return known
        copied = read_module(path, native=probe())
        with self._lock:
            return self._files.setdefault(name, copied)

    def _same_file(self, path: str, digest: str) -> bool:
        """``path`` の今の中身が ``digest`` か 1 度同じと分かった物は読み直さない"""
        with self._lock:
            if path in self._checked:
                return True
        if not digest or file_digest(Path(path)) != digest:
            return False
        with self._lock:
            self._checked.add(path)
        return True

    def check_native(self, path: Path) -> bool:
        """DLL を読む前に、今のファイルが写しと同じか 違えば :attr:`refused` を立てる"""
        copied = self.module(path, lambda: True)
        if self._same_file(str(path), copied.digest):
            return True
        self.refuse(f"{path.name} が書き出しの始めから書き換わった")
        return False

    def plugin(self, name: str) -> tuple[bool, tuple[str, str] | None]:
        """モジュール ``name`` を出す汎用プラグインの記録

        （写しにあるか, （場所, 要約） か ``None``）を返す

        ``None`` は「出すプラグインは無かった」 写しにある名前は名前で探し直さず、記録した場所の
        DLL だけを読む（探すと、後から置かれた別のプラグインまで初期化する）
        """
        with self._lock:
            return name in self._plugins, self._plugins.get(name)

    def check_plugin(self, name: str) -> bool:
        """写しに記録した汎用プラグイン ``name`` の DLL が今も同じか

        違えば :attr:`refused` を立てる
        """
        with self._lock:
            known = self._plugins.get(name)
        if known is None:
            return False
        if self._same_file(*known):
            return True
        self.refuse(f"汎用プラグイン {Path(known[0]).name} が書き出しの始めから書き換わった")
        return False

    def keep_plugin(self, name: str, path: Path | None) -> bool:
        """モジュール ``name`` を出す汎用プラグインが ``path`` だった（無ければ ``None``）

        写しに無ければ入れる（今のファイルの要約で） あれば同じ物か見て、違えば断る
        （子が写しと別のプラグインを選んだ時も断る）
        """
        with self._lock:
            seen = name in self._plugins
            known = self._plugins.get(name)
        if not seen:
            # 毎コマ DLL を読んで要約を作らない 初めての時だけ作る
            found = (str(path), file_digest(path)) if path is not None else None
            with self._lock:
                known = self._plugins.setdefault(name, found)
        if known is None and path is None:
            return True
        if (
            known is not None
            and path is not None
            and known[0] == str(path)
            and self._same_file(*known)
        ):
            return True
        self.refuse(f"モジュール {name} を出す汎用プラグインが書き出しの始めと違う")
        return False

    def refuse(self, reason: str) -> None:
        with self._lock:
            if self.refused is None:
                self.refused = reason

    # --- 比べる ---

    def differs_from_preview(self) -> bool:
        """プレビューで走らせた時に見た物と、この写しが違うか

        走らせていない台本とモジュールは比べない（比べる相手が無い） 書き出しの始めに 1 度だけ
        """
        # 記録は写しを取った時に一覧と同じ錠の中で写した物 今の記録を読むと、その間に一覧の
        # 読み直しで記録が消えたとき、比べずに通してしまう
        for kind, run in self._preview.items():
            if run.entry and run.entry != entry_digest(self._entries[kind]):
                return True
            for key, path in run.lookups.items():
                if self._lookups.get(key, path) != path:
                    return True
            for name, (digest, _native) in run.files.items():
                copied = self._files.get(name)
                if copied is not None and copied.digest != digest:
                    return True
            for name, known in run.plugins.items():
                if self._plugins.get(name, known) != known:
                    return True
        return False


def _copy_run(run: _Run) -> _Run:
    """記録 1 つの値の写し 中の辞書も写す（プレビューが書き足す辞書を、錠の外で読まない）"""
    return _Run(
        entry=run.entry,
        lookups=dict(run.lookups),
        files=dict(run.files),
        plugins=dict(run.plugins),
    )


def take_snapshot(kinds: Iterable[str], compared: Iterable[str] | None = None) -> ScriptSnapshot:
    """``kinds`` の台本の写しを今の一覧と設定から取る

    プレビューで走らせた台本は、その時に探したモジュールの場所を引き継ぎ、ファイルを今読んで
    写す（プレビューと同じ物を選ぶ 子も名前を探し直さない） DLL は要約だけ
    一覧とプレビューの記録は、一覧を入れ替える錠（:data:`~sashimono.compat.aviutl.catalog._PUBLISH_LOCK`）
    の中で一緒に写す 別々に読むと、間に読み直しが入ったとき、新しい一覧を前の記録と比べるか、
    記録が消えて比べずに通す
    ``compared`` はプレビューの記録と比べる台本（書き出しの範囲で描く物） 省けば ``kinds`` と同じ
    写しに入れる台本（``kinds``）は範囲で絞らない 絞り過ぎると、描くのに写しに無い台本が出る
    """
    from sashimono.compat.aviutl import native, plugin
    from sashimono.compat.aviutl.catalog import _PUBLISH_LOCK

    with _PUBLISH_LOCK:
        catalog = script_catalog()
        current = catalog.entries()
        entries = {kind: current[kind] for kind in dict.fromkeys(kinds) if kind in current}
        checked = entries if compared is None else set(compared) & set(entries)
        with _RUNS_LOCK:
            preview = {kind: _copy_run(_runs[kind]) for kind in checked if kind in _runs}
    lookups: dict[LookupKey, str | None] = {}
    sources: dict[str, bool] = {}
    used_plugins: dict[str, str | None] = {}
    for run in preview.values():
        lookups.update(run.lookups)
        for name, (_digest, is_native) in run.files.items():
            sources[name] = is_native
        for name, used in run.plugins.items():
            used_plugins[name] = used[0] if used is not None else None
    files = {name: read_module(Path(name), native=is_native) for name, is_native in sources.items()}
    plugins = {
        name: (path, file_digest(Path(path))) if path is not None else None
        for name, path in used_plugins.items()
    }
    return ScriptSnapshot(
        entries,
        roots=catalog.roots,
        user_shaders=user_shader_setting(),
        native_modules=native.enabled(),
        all_plugins=plugin.scan_all(),
        lookups=lookups,
        files=files,
        plugins=plugins,
        preview=preview,
    )
