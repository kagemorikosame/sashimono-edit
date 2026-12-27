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
- 利用者の台本のシェーダを走らせるか・DLL を読むかの設定（プレビューで台本がその設定で
  描いた事も覚えて比べる :func:`note_native`）

プレビューで見た物と書き出す物が違うこと（プレビューの後に台本を書き換えた）は、写しを取る時に
1 度だけ、写しとプレビューで走らせた時の要約（:func:`note_run` などで覚えた物）を台本ごとに
比べて決める（:attr:`ScriptSnapshot.stale`） 違う台本を描く側が走らせようとしたら書き出しを
断る（:meth:`ScriptSnapshot.note_drawn`） どのコマでどの台本を描くかは描く側だけが決める
（切り替えの前の場面・残像・シーンの時刻） 書き出しの側で数え直すと、数え方のずれで漏れるか、
描かない台本の書き換えで断る 書き出す範囲で描くと分かっている台本が違えば、描き始める前に断る
（:meth:`ScriptSnapshot.differs_from_preview`）
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sashimono.compat.aviutl.catalog import (
    ScriptEntry,
    field_lua_allowed,
    script_catalog,
    user_shader_setting,
)
from sashimono.compat.aviutl.report import is_elsewhen
from sashimono.compat.limits import FILE_LIMIT, read_limited

__all__ = [
    "EMBEDDED_PREFIX",
    "FIELD_LUA_PREFIX",
    "LookupKey",
    "ModuleFile",
    "ScriptSnapshot",
    "ShaderCondition",
    "SkippedDll",
    "embedded_kind",
    "entry_digest",
    "field_lua_kind",
    "file_digest",
    "forget_runs",
    "is_probing",
    "note_file",
    "note_lookup",
    "note_missing",
    "note_native",
    "note_plugin",
    "note_probe_skipped_dll",
    "note_run",
    "note_seen",
    "note_unloadable",
    "probing",
    "take_snapshot",
]

#: モジュールを探した鍵（台本のフォルダ, 名前, 探した拡張子の並び） フォルダは文字で持つ
LookupKey = tuple[str, str, tuple[str, ...]]

#: ``obj.pixelshader`` の描き方を比べる描く条件（クリップ, 効果, クリップの長さ, コマ,
#: シーンチェンジの進み具合, 効果の値の要約） 同じ条件のプレビューと書き出しだけを比べる
#: 台本の種類だけで比べると、
#: コマや値でシェーダを呼び分ける台本は、別のコマのプレビューの描き方と比べて、変えていない
#: 作品の書き出しを断る（PR #646 の CodeRabbit の指摘）
ShaderCondition = tuple[str, str, int, int, float | None, str]

#: 台本 1 本ごとに覚える描く条件の数の上限 毎コマ覚えるので、長い作品を流すと際限なく溜まる
#: 超えたら古い条件から捨てる（捨てた条件は比べる相手が無いので比べない）
_SHADER_CONDITIONS = 4096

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
    """台本 1 本の要約 本文・見出し・本体の物か・信じるか・共通処理を探すフォルダを混ぜる
    どれが変わっても絵が変わりうる

    探すフォルダ（描く側が渡す物 本体の台本は探さない）を混ぜないと、同じ名前と本文の台本が
    別の置き場から選ばれた時に違いを見逃し、プレビューと違うフォルダの共通処理で書き出す
    単独の代用符号は ``surrogatepass`` で写す（:func:`embedded_kind` と同じ）
    """
    folder = "" if entry.builtin or entry.folder is None else str(entry.folder)
    text = "\0".join(
        (entry.source, repr(entry.header), str(entry.builtin), str(entry.trusted), folder)
    )
    return bytes_digest(text.encode("utf-8", "surrogatepass"))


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


#: テキストに埋め込んだ Lua の種類の名前の頭 本文ごとに 1 つ（:func:`embedded_kind`）
EMBEDDED_PREFIX = "aviutl-text:"
#: 作品の欄に書いた Lua（スクリプト制御）の種類の名前の頭 本文ごとに 1 つ（:func:`field_lua_kind`）
FIELD_LUA_PREFIX = "aviutl-field:"
#: 一覧に無い台本を、代わりの描き方で描いた印（:attr:`_Run.entry`）
_MISSING = "-"


def embedded_kind(text: str) -> str:
    """テキストに埋め込んだ Lua の、プレビューの記録と写しの種類の名前

    埋め込みの Lua は一覧の台本ではないので、本文の要約で名前を付ける 名前が無いと、それが
    読んだモジュールを記録も写しもせず、プレビューの後に書き換えたモジュールで書き出す
    単独の代用符号は ``surrogatepass`` で写す（作品の保存と同じ） そのまま UTF-8 にすると
    例外で書き出しの始めごと落ちる 別々のバイト列に写すので、名前は重ならない
    """
    data = text.encode("utf-8", "surrogatepass")
    return EMBEDDED_PREFIX + hashlib.sha256(data).hexdigest()


def field_lua_kind(text: str) -> str:
    """作品の欄に書いた Lua の、プレビューの記録と写しの種類の名前

    埋め込みの Lua（:func:`embedded_kind`）と同じく本文の要約で名前を付ける 名前が無いと、
    欄の Lua が ``require`` で読んだモジュールを記録も写しもせず、書き出しの途中で
    書き換えたモジュールで、確かめた絵と違う動画を黙って書く（PR #649 の Codex P2）
    頭を埋め込みと分けるのは、同じ本文でも走らせ方（``obj`` の渡し方）が違うため
    """
    data = text.encode("utf-8", "surrogatepass")
    return FIELD_LUA_PREFIX + hashlib.sha256(data).hexdigest()


@dataclass(slots=True)
class _Run:
    """プレビューで台本 1 本を走らせた時に見た物"""

    #: 走らせた本文の要約 一覧に無くて代わりの描き方で描いたら :data:`_MISSING`
    entry: str = ""
    #: その世代で描き終えたか 描き終えていない記録は、読み直す前の記録の代わりにしない
    done: bool = False
    #: 要約を作った本文 同じ物なら毎コマ作り直さない
    source: ScriptEntry | None = None
    lookups: dict[LookupKey, str | None] = field(default_factory=dict)
    #: 場所 → （要約, DLL か）
    files: dict[str, tuple[str, bool]] = field(default_factory=dict)
    #: モジュールの名前 → （汎用プラグインの場所, 要約） 出すプラグインが無ければ ``None``
    plugins: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    #: ``obj.pixelshader`` を走らせてよかったか（本体の台本か、利用者の台本で設定が入か）
    #: シェーダを呼んだ時だけ覚える 呼ばない台本は設定を変えても絵が変わらない
    allowed: bool | None = None
    #: その許しで見た描き方の並び 描く条件ごと（:data:`ShaderCondition`）
    #: :attr:`~sashimono.compat.aviutl.runtime.ScriptResult.shader_outcome`
    shaders: dict[ShaderCondition, tuple[str, ...]] = field(default_factory=dict)
    #: DLL のモジュールを読む設定 台本がその設定を見た時だけ覚える（:func:`note_native`）
    native: bool | None = None
    #: プレビューで読み込めなかった DLL のモジュールの場所（:func:`note_unloadable`）
    unloadable: set[str] = field(default_factory=set)
    #: プレビューで読み込めた DLL のモジュールの場所 読めなかった物と分けて持つ どちらにも無い
    #: 物は「プレビューで読もうとしていない」 分けないと、プレビューせずに書き出す（CLI など）時に
    #: 読めないだけで「確かめた絵と違う」として書き出しを止める Windows 専用の DLL を読めない
    #: macOS と Linux で、前は代わりの描き方で書き出せた台本が書き出せなくなる（PR #646 の講評）
    loadable: set[str] = field(default_factory=set)


#: 台本の種類ごとに、プレビュー（写しを持たずに走らせた所）で見た物
#: 共有の一覧を読み直すと捨てる（:func:`forget_runs`）
_runs: dict[str, _Run] = {}
_RUNS_LOCK = threading.Lock()


def _run_of(kind: str) -> _Run:
    return _runs.setdefault(kind, _Run())


#: 診断の描き直しの中なら、そこで読まずにおいた DLL のモジュールの名前を集める器（:func:`probing`）
#: 名前は読まずにおいた順に持つ 重なりは辞書の鍵で見る（一覧を先頭から見ると、汎用プラグインを全部
#: 探す設定で 2 万の名前を引く台本が、名前の比べだけで 2 億回になる PR #649 の 35 回目）
_PROBING: ContextVar[SkippedDll | None] = ContextVar("script_probing", default=None)


@dataclass
class SkippedDll:
    """診断の描き直しで読まずにおいた DLL のモジュールの名前（:func:`probing`）

    描いているコマの物と、残像などで別の時刻を描いた間の物に分ける
    （:func:`~sashimono.compat.aviutl.report.drawing_elsewhen` PR #649 の 36 回目）
    """

    now: dict[str, None] = field(default_factory=dict)
    aside: dict[str, None] = field(default_factory=dict)


@contextmanager
def probing() -> Iterator[SkippedDll]:
    """この中で描く物は、プレビューの記録（書き出しの照らしの基準）に何も書かない

    AI へ返す欄の Lua の記録を取る 1 枚の描き直し（PR #649 の 33 回目）が使う 描き直しは
    人が見た絵ではない 台本を読み直した後、人が新しい絵を見る前に描き直すと、そこで走らせた
    本文・読んだモジュール・DLL の成否・シェーダの描き方が今の記録になり、後の
    :func:`take_snapshot` がそれを人の見た物として比べ、書き出しで違いを見逃す
    描き直しは呼んだスレッドで走るので、スレッドごとの値で足りる

    描き直しの中では DLL のモジュールと汎用プラグインも読まない（PR #649 の 34 回目） 読んだ
    ランタイムは Windows では手放せず（:meth:`LuaScriptRuntime.pinned`）、描き直しは手の空いた
    物を使い回さないので、AI が診断を読むたびに 1 つずつ溜まる 読まずにおいたモジュールの名前は
    返す器へ集め、呼ぶ側が「DLL の部分は描き直しで走らせていない」と記録に残す
    """
    skipped = SkippedDll()
    token = _PROBING.set(skipped)
    try:
        yield skipped
    finally:
        _PROBING.reset(token)


def is_probing() -> bool:
    """いま診断の描き直しの中か（:func:`probing`）"""
    return _PROBING.get() is not None


def note_probe_skipped_dll(name: str) -> None:
    """診断の描き直しで、DLL のモジュール ``name`` を読まずにおいた 描き直しの外では何もしない"""
    skipped = _PROBING.get()
    if skipped is not None:
        # 残像などで別の時刻を描く間に読まずにおいた名前は、再生ヘッドのコマの物と分ける
        (skipped.aside if is_elsewhen() else skipped.now).setdefault(name, None)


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


def note_run(
    kind: str,
    entry: ScriptEntry,
    epoch: int | None = None,
    *,
    shader: tuple[str, ...] | None = None,
    condition: ShaderCondition | None = None,
    allowed: bool = True,
) -> None:
    """台本 ``kind`` を ``entry`` の本文で走らせた ``epoch`` は一覧を取った時の世代

    ``shader`` は ``obj.pixelshader`` の描き方の並び（呼ばなければ ``None``）で、``condition``
    はその描く条件 ``allowed`` はその時の GPU の許し 覚えないと、利用者の台本の GPU の設定を
    変えた直後に、確かめたプレビュー（GPU で描いた絵や代わりの描き方の絵）と違う映像を書き出す
    （PR #646 の CodeRabbit の講評）
    """
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        # 今の世代で描いたので、読み直す前の記録ではなく今の記録と比べる
        _stale_runs.pop(kind, None)
        run = _run_of(kind)
        run.done = True
        if run.source is not entry:
            run.source = entry
            run.entry = entry_digest(entry)
            run.allowed = None
            run.shaders = {}
        if shader is not None:
            # 許しが変わったら前の許しで見た描き方は捨てる 今の許しで見た絵だけを確かめた事にする
            if run.allowed != allowed:
                run.allowed = allowed
                run.shaders = {}
            if condition is not None:
                # 同じ条件は最後に見た描き方にし、並びの後ろへ回す（古い物から捨てるため）
                run.shaders.pop(condition, None)
                run.shaders[condition] = shader
                while len(run.shaders) > _SHADER_CONDITIONS:
                    del run.shaders[next(iter(run.shaders))]


def note_seen(kind: str, epoch: int | None = None) -> None:
    """一覧の台本ではない Lua（テキストに埋め込んだ物 :func:`embedded_kind`）を描き終えた"""
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _stale_runs.pop(kind, None)
        _run_of(kind).done = True


def note_missing(kind: str, epoch: int | None = None) -> None:
    """台本 ``kind`` が一覧に無く、代わりの描き方（走らせない）で描いた

    代わりの描き方もプレビューで確かめた事として覚える 覚えないと、消えた台本の前の記録と
    比べ続け、代わりの絵を確かめ直しても書き出せない 後で台本が戻れば違う物として断る
    """
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _stale_runs.pop(kind, None)
        run = _run_of(kind)
        run.done = True
        run.source = None
        run.entry = _MISSING


def note_native(kind: str, enabled: bool, epoch: int | None = None) -> None:
    """台本 ``kind`` が、DLL のモジュールを読む設定 ``enabled`` を見て描いた

    読むか読まないかで、同じ台本・同じモジュールの置き場でも絵が変わる 読まない時は読んだ DLL の
    記録が残らないので、設定そのものを覚えて書き出しの始めに比べる（PR #646 の CodeRabbit の講評）
    """
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _run_of(kind).native = enabled


def note_unloadable(kind: str, path: str, *, failed: bool, epoch: int | None = None) -> None:
    """台本 ``kind`` が DLL のモジュール ``path`` を読み込もうとし、読めなかった（``failed``）か
    読めた

    書き出しで読めたかがプレビューと同じ台本だけ通す（:meth:`ScriptSnapshot.load_agrees`）
    """
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        run = _run_of(kind)
        if failed:
            run.unloadable.add(path)
            run.loadable.discard(path)
        else:
            run.unloadable.discard(path)
            run.loadable.add(path)


def note_lookup(kind: str, key: LookupKey, path: Path | None, epoch: int | None = None) -> None:
    """台本 ``kind`` がモジュールを ``key`` で探し、``path`` を選んだ（無ければ ``None``）"""
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _run_of(kind).lookups[key] = str(path) if path is not None else None


def note_file(
    kind: str, path: Path, digest: str, *, native: bool, epoch: int | None = None
) -> None:
    """台本 ``kind`` が、中身が ``digest`` の ``path`` のモジュールを使った"""
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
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
    # 診断の描き直しは人が見た絵ではないので覚えない（:func:`probing`）
    if not kind or is_probing():
        return
    with _RUNS_LOCK:
        if not _current(epoch):
            return
        _run_of(kind).plugins[name] = (path, digest) if path is not None else None


#: 共有の一覧を読み直す前のプレビューの記録 読み直した後にまだプレビューで描いていない台本の物
#: 読み直しは新しい絵を見たことにはならない 捨てると、利用者が前の絵しか見ていない台本を
#: 比べずに書き出す 新しい世代で描いたら外す（:func:`note_run`） それまでは利用者が最後に見た
#: 物として比べる 同じなら通し、違えばプレビューで描き直すまで断る
_stale_runs: dict[str, _Run] = {}


def forget_runs() -> None:
    """覚えたプレビューの記録を、読み直す前の物（:data:`_stale_runs`）へ移す

    共有の一覧を読み直した時に呼ぶ 今の記録のまま書き足すと、読み直した後のプレビューが
    もう読まないモジュールの記録が残り続け、プレビューで描き直しても断り続ける
    """
    global _epoch
    with _RUNS_LOCK:
        # 描き終えた記録だけを移す 描きかけの記録（本文をまだ覚えていない物）で、前に描き終えた
        # 記録を上書きすると、利用者が最後に確かめた物を失い、次の書き出しが違いを見逃す
        _stale_runs.update({kind: run for kind, run in _runs.items() if run.done})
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
        field_lua_allowed: bool = False,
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
        #: AI が作品の欄の Lua を書くのを許しているか（写しを取った時の設定 書き出しの途中で
        #: 人が許しても、1 本の書き出しの中で走る所と走らない所が混ざらない）
        self.field_lua_allowed = field_lua_allowed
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
        #: プレビューで見た物と違う台本（写しを取った時に 1 度だけ決める） 子へも渡す
        #: （子の描く側が走らせようとした時に断る）
        self.stale: frozenset[str] = frozenset(self._stale_kinds())
        #: プレビューで見た ``obj.pixelshader`` の描き方の並び 台本と描く条件ごと 子へも渡す
        #: （子の描く側が同じ条件で違う描き方になった時に断る :meth:`note_shader`）
        self.shader_outcomes: dict[str, dict[ShaderCondition, tuple[str, ...]]] = {
            kind: dict(run.shaders) for kind, run in self._preview.items() if run.shaders
        }
        #: プレビューで読み込めなかった DLL のモジュールの場所 台本ごと 子へも渡す
        #: （:meth:`load_agrees`） 台本を分けないと、別の台本がプレビューで読めなかった
        #: だけの DLL を、この台本が書き出しで読めなくても通す（PR #646 の 787abf7f への講評）
        self.unloadable: dict[str, frozenset[str]] = {
            kind: frozenset(run.unloadable) for kind, run in self._preview.items() if run.unloadable
        }
        #: プレビューで読み込めた DLL のモジュールの場所 台本ごと 子へも渡す（:meth:`load_agrees`）
        self.loadable: dict[str, frozenset[str]] = {
            kind: frozenset(run.loadable) for kind, run in self._preview.items() if run.loadable
        }
        #: 描く側が走らせようとした、プレビューと違う台本 立ったら書き出しは書き上げずに断る
        self.differed: str | None = None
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

    def _loaded_differs(self, path: str, digest: str) -> bool:
        """``path`` の DLL をこのプロセスへ前に読み込み、その中身が ``digest`` と違うか

        読み込んだ DLL は放さないので、ファイルを差し替えても走るのは前の中身 今のファイルが
        写しと同じでも、前の中身で描くと、新しく読む子とは違う絵になる 違えば断る（立ち上げ
        直すか、別のプロセスで書き出せば今のファイルを読む）
        """
        from sashimono.compat.aviutl import native

        loaded = native.loaded_digest(Path(path))
        return loaded is not None and loaded != digest

    def _refuse_stale_load(self, path: str) -> None:
        self.refuse(
            f"読み込み済みの {Path(path).name} が今のファイルと違う（読み込んだ後に差し替えた）"
            " アプリを起動し直してから書き出してください"
        )

    def check_native(self, path: Path) -> bool:
        """DLL を読む前に、今のファイルが写しと同じか 違えば :attr:`refused` を立てる

        前に読み込んだ DLL を使い回す時は、読み込んだ時の中身も写しと比べる
        """
        copied = self.module(path, lambda: True)
        if not self._same_file(str(path), copied.digest):
            self.refuse(f"{path.name} が書き出しの始めから書き換わった")
            return False
        if self._loaded_differs(str(path), copied.digest):
            self._refuse_stale_load(str(path))
            return False
        return True

    def load_agrees(self, kind: str, path: Path, *, loaded: bool) -> bool:
        """台本 ``kind`` が書き出しで DLL のモジュール ``path`` を読めたか（``loaded``）が、
        プレビューと食い違わないか

        呼ぶ側は偽なら書き出しを断る 読めなかった時は値なしで描き、読めた時は DLL の値で描くので、
        どちらへ食い違ってもプレビューと違う絵になる
        プレビューで読もうとしていない時（プレビューせずに書き出す CLI・プレビューで描いていない
        台本）は食い違いと見ない 比べる確かめた絵が無く、書き出しで読めなかった事はその場で
        確かめたので、前と同じく値なしの代わりの描き方で続ける 断ると、Windows 専用の DLL を
        読めない macOS と Linux で、その台本を含む作品を書き出せない（PR #646 の講評）
        """
        name = str(path)
        if name in self.unloadable.get(kind, frozenset()):
            return not loaded
        if name in self.loadable.get(kind, frozenset()):
            return loaded
        return True

    def check_loaded(self, path: Path) -> bool:
        """読み込んだ DLL ``path`` の中身が写しと同じか 違えば :attr:`refused` を立てる

        読む前の照らし（:meth:`check_native`）の後に読み込んだ物も見る 読み込む間は実体を
        留めて要約を作る（``native.held_for_load``）ので、要約は読み込んだ中身の物
        """
        copied = self.module(path, lambda: True)
        if self._loaded_differs(str(path), copied.digest):
            self._refuse_stale_load(str(path))
            return False
        return True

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
        if not self._same_file(*known):
            self.refuse(f"汎用プラグイン {Path(known[0]).name} が書き出しの始めから書き換わった")
            return False
        if self._loaded_differs(*known):
            self._refuse_stale_load(known[0])
            return False
        return True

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
            if self._loaded_differs(*known):
                self._refuse_stale_load(known[0])
                return False
            return True
        self.refuse(f"モジュール {name} を出す汎用プラグインが書き出しの始めと違う")
        return False

    def refuse(self, reason: str) -> None:
        with self._lock:
            if self.refused is None:
                self.refused = reason

    def stopped(self) -> bool:
        """書き出しを書き上げずに断ることが決まったか（DLL が違う・プレビューと違う台本を描く）"""
        with self._lock:
            return self.refused is not None or self.differed is not None

    # --- 比べる ---

    def _stale_kinds(self) -> list[str]:
        """プレビューで走らせた時に見た物と、この写しが違う台本

        走らせていない台本とモジュールは比べない（比べる相手が無い） プレビューで走らせたのに
        一覧から消えた台本も違う物に数える（描く側は走らせずに失敗として描く）
        """
        # 記録は写しを取った時に一覧と同じ錠の中で写した物 今の記録を読むと、その間に一覧の
        # 読み直しで記録が消えたとき、比べずに通してしまう
        return [kind for kind, run in self._preview.items() if self._differs(kind, run)]

    def _differs(self, kind: str, run: _Run) -> bool:
        entry = self._entries.get(kind)
        if run.entry == _MISSING:
            # 代わりの描き方を確かめた 台本が戻っていれば違う物
            return entry is not None
        if entry is None:
            # 一覧の台本が消えた テキストに埋め込んだ Lua（本文を持たない）は読んだ物だけ比べる
            if run.entry:
                return True
        elif run.entry and run.entry != entry_digest(entry):
            return True
        # プレビューの後に GPU の許しが変わった（利用者の台本の設定を変えた） 書き出しは新しい
        # 許しで描くので、プレビューの絵と違う描き方になる
        if (
            run.allowed is not None
            and entry is not None
            and run.allowed != (entry.trusted or self.user_shaders)
        ):
            return True
        # プレビューの後に DLL のモジュールを読む設定が変わった 読まない設定で確かめた絵の後に
        # 読む設定で書き出すと、確かめていない DLL の絵になる（逆は読む所で断る）
        if run.native is not None and run.native != self.native_modules:
            return True
        for key, path in run.lookups.items():
            if self._lookups.get(key, path) != path:
                return True
        for name, (digest, _native) in run.files.items():
            copied = self._files.get(name)
            if copied is not None and copied.digest != digest:
                return True
        return any(self._plugins.get(name, known) != known for name, known in run.plugins.items())

    def differs_from_preview(self, kinds: Iterable[str] | None = None) -> bool:
        """``kinds`` の台本（省けば写しの全部）に、プレビューで見た物と違う物があるか

        書き出す範囲で描くと分かっている台本を渡し、描き始める前に断るのに使う 渡した物の外でも
        描く側が走らせれば断る（:meth:`note_drawn`）
        """
        if kinds is None:
            return bool(self.stale)
        return not self.stale.isdisjoint(kinds)

    def note_shader(
        self, kind: str, condition: ShaderCondition, outcome: tuple[str, ...] | None
    ) -> None:
        """描く側が台本 ``kind`` の ``obj.pixelshader`` を、描く条件 ``condition`` で ``outcome``
        の描き方の並びで描いた

        同じ条件のプレビューで見た並びと違えば書き出しを断る 許しが同じでも、GPU で走らせる係が
        無い・シェーダが通らないなどで、プレビューは GPU で描き書き出しは代わりの描き方になりうる
        別の条件のプレビュー（別のコマ・別の値）とは比べない 台本はコマや値でシェーダを呼び分け
        られるので、比べると変えていない作品を断る プレビューで描いていない条件と、呼ばなかった
        描画（``None``）は比べない
        """
        if outcome is None:
            return
        seen = self.shader_outcomes.get(kind, {}).get(condition)
        if seen is None or seen == outcome:
            return
        with self._lock:
            if self.differed is None:
                self.differed = kind

    def note_drawn(self, kind: str) -> bool:
        """描く側が台本 ``kind`` を走らせようとした プレビューと違う台本なら書き出しを断る

        どのコマで何を描くか（切り替えの前の場面・残像・シーンの時刻）は描く側だけが知る
        描く側が実際に走らせる所で見れば、数え方のずれで漏れず、描かない台本で断らない
        断る台本なら真を返す 描く側はそれを走らせない（DLL の初期化などの副作用を起こさない）
        """
        if kind not in self.stale:
            return False
        with self._lock:
            if self.differed is None:
                self.differed = kind
        return True


def _last_seen(kind: str) -> _Run | None:
    """台本 ``kind`` を利用者が最後に見た時の記録 ``_RUNS_LOCK`` の中で呼ぶ

    今の世代で描き終えた記録があればそれ、無ければ読み直す前の記録
    """
    run = _runs.get(kind)
    if (run is None or not run.done) and kind in _stale_runs:
        return _stale_runs[kind]
    return run


def _copy_run(run: _Run) -> _Run:
    """記録 1 つの値の写し 中の辞書も写す（プレビューが書き足す辞書を、錠の外で読まない）"""
    return _Run(
        entry=run.entry,
        done=run.done,
        lookups=dict(run.lookups),
        files=dict(run.files),
        plugins=dict(run.plugins),
        allowed=run.allowed,
        shaders=dict(run.shaders),
        native=run.native,
        unloadable=set(run.unloadable),
        loadable=set(run.loadable),
    )


def take_snapshot(kinds: Iterable[str]) -> ScriptSnapshot:
    """``kinds`` の台本の写しを今の一覧と設定から取る

    プレビューで走らせた台本は、その時に探したモジュールの場所を引き継ぎ、ファイルを今読んで
    写す（プレビューと同じ物を選ぶ 子も名前を探し直さない） DLL は要約だけ
    一覧とプレビューの記録は、一覧を入れ替える錠（:data:`~sashimono.compat.aviutl.catalog._PUBLISH_LOCK`）
    の中で一緒に写す 別々に読むと、間に読み直しが入ったとき、新しい一覧を前の記録と比べるか、
    記録が消えて比べずに通す
    一覧を読み直した後にまだプレビューで描いていない台本は、読み直す前の記録（:data:`_stale_runs`）
    と比べる 読み直しは新しい絵を見たことにならない（同じ物なら通す）
    """
    from sashimono.compat.aviutl import native, plugin
    from sashimono.compat.aviutl.catalog import _PUBLISH_LOCK

    with _PUBLISH_LOCK:
        catalog = script_catalog()
        current = catalog.entries()
        wanted = list(dict.fromkeys(kinds))
        entries = {kind: current[kind] for kind in wanted if kind in current}
        with _RUNS_LOCK:
            seen = {kind: run for kind in wanted if (run := _last_seen(kind)) is not None}
            preview = {kind: _copy_run(run) for kind, run in seen.items()}
            fresh = {kind for kind, run in seen.items() if _runs.get(kind) is run}
    lookups: dict[LookupKey, str | None] = {}
    sources: dict[str, bool] = {}
    used_plugins: dict[str, str | None] = {}
    # 読み直す前の記録を先に、今の記録を後に入れる 同じ名前を両方で探していたら、今の方を使う
    for _kind, run in sorted(preview.items(), key=lambda item: item[0] in fresh):
        lookups.update(run.lookups)
        for name, (_digest, is_native) in run.files.items():
            sources[name] = is_native
        for name, used in run.plugins.items():
            used_plugins[name] = used[0] if used is not None else None
    files = {name: read_module(Path(name), native=is_native) for name, is_native in sources.items()}
    every = plugin.scan_all()
    # 前のプレビューで選んだプラグインも、写しを取る時の探す設定で選べる物だけを引き継ぐ 選べない
    # 物は「出すプラグインは無い」とする（プレビューと違うので、その台本を描けば断る）
    plugins = {
        name: (path, file_digest(Path(path)))
        if path is not None and plugin.permits(name, Path(path), all_plugins=every)
        else None
        for name, path in used_plugins.items()
    }
    return ScriptSnapshot(
        entries,
        roots=catalog.roots,
        user_shaders=user_shader_setting(),
        field_lua_allowed=field_lua_allowed(),
        native_modules=native.enabled(),
        all_plugins=every,
        lookups=lookups,
        files=files,
        plugins=plugins,
        preview=preview,
    )
