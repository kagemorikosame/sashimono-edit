"""保存していない作業の退避と、保存したファイルの世代バックアップ

2 つは守るものが違う

- **退避** 保存していない変更 落ちたときに、次の起動で拾い直す
- **バックアップ** 上書き保存で消える前の中身 「さっきの保存で壊した」を戻す

どちらもプロジェクトの隣ではなく ``%LOCALAPPDATA%\\Sashimono`` に置く 隣に置くと、
プロジェクトを同期フォルダ（OneDrive など）に置いている人のところで、数十秒おきの
退避がそのまま同期されて回線と相手のフォルダを埋める 本人が設定で別の置き場を選べるが
（``ui/backup_settings.py``）、ここは置き場を引数で受け取るだけで、選び方は知らない

Qt を使わない 退避の判断はテストで直接確かめたいので、ここは素の Python で書く
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO, NamedTuple

from sashimono import native
from sashimono.core import userdirs
from sashimono.core.io.atomic import (
    SHELTER_SUFFIX,
    STALE_WRITING_SECONDS,
    WRITING_SUFFIX,
    CopiedOut,
    _inherited_only,
    _owner_of,
    extended_acl,
    find_aside,
    held_for_update,
    placed_mode,
    restore_aside,
    write_atomic,
)
from sashimono.core.io.folder_pin import (
    Folder,
    FolderSwappedError,
    LeftInShelterError,
    NameStatus,
    Placed,
    folder_of,
)
from sashimono.core.io.locks import HeldLock, is_held, others_holding, try_hold
from sashimono.core.io.serialize import LEGACY_SUFFIXES, SUFFIX, save_project
from sashimono.core.model import Project

_log = logging.getLogger(__name__)

__all__ = [
    "BACKUP_GENERATIONS",
    "BackupShelf",
    "MadeBackup",
    "RecoveryEntry",
    "RecoverySession",
    "TrimItem",
    "UnavailableRecovery",
    "backup_before_save",
    "backup_folder",
    "backup_with_shelf",
    "backups_over",
    "default_state_root",
    "discard",
    "discard_items",
    "find_orphans",
    "find_orphans_in",
    "folder_problem",
    "forget_empty_roots",
    "latest_backup_folder",
    "mark_offered",
    "plan_prune",
    "plan_trim",
    "project_presence_dir",
    "remember_root",
    "remembered_roots",
    "restore_unplaced",
    "state_usage",
    "tidy_orphans",
    "trim_backups",
    "trim_state",
    "unplaced",
]

#: 1 つのプロジェクトについて残すバックアップの数
#: 保存は頻繁に押すものなので、少ないとすぐ押し流される 1 本は数百 KB 程度
BACKUP_GENERATIONS = 20


def default_state_root() -> Path:
    """退避とバックアップを置く既定の場所

    キャッシュ（``cache``）と同じ ``%LOCALAPPDATA%\\Sashimono`` の下だが、別のフォルダに
    分ける キャッシュは消してよいものとして案内するので、同じ所にあると一緒に消される
    """
    return userdirs.state_root()


@dataclass(frozen=True, slots=True)
class RecoveryEntry:
    """前回のどこかの起動が残していった退避 1 件

    メモ（``.json``）が無いときは ``name`` が「無題」、``saved_at`` がファイルの
    更新時刻になる 最初の退避の途中で落ちると、中身だけ書けてメモが無い
    """

    session: str
    path: Path
    #: 退避する前に開いていたファイル 1 度も保存していなければ ``None``
    source: Path | None
    name: str
    saved_at: datetime
    #: 起動したときに復元を 1 度でも勧めたか（:func:`mark_offered`） 勧めていない退避は、
    #: 日数や容量で片付けない 本人が一度も見ていない作業を黙って消すことになる
    offered: bool = False
    #: 初めて勧めた時刻 勧めていなければ ``None`` 日数の片付けはここからも数える
    offered_at: datetime | None = None
    #: 退避した作品が欄の Lua を止めていたか（:attr:`Project.field_lua_held` PR #649 の
    #: 42 回目のレビュー） 本文には書かない値なのでメモに添える メモが無い・読めない・前の版の
    #: メモなら止める側に倒す 走らせる側に倒すと、AI が開いて止めた作品を、落ちた後の復元で
    #: 許していない欄の Lua ごと走らせる
    field_lua_held: bool = True


class RecoverySession:
    """この起動の退避先

    起動ごとに別の名前を使う 同時に 2 つ開いたときに、互いの退避を上書きしない

    生きているかどうかは、開いたままにしている錠のファイルで見分ける Windows では
    開いているファイルを消せないので、「消せたら持ち主はもういない」と判断できる
    プロセス番号で見る方法は使わない 番号は使い回されるうえ、Windows の
    ``os.kill`` は存在の確認ではなく強制終了になる
    """

    def __init__(self, root: Path | None = None) -> None:
        self._folder = (root if root is not None else default_state_root()) / "recovery"
        self._folder.mkdir(parents=True, exist_ok=True)
        self.session = uuid.uuid4().hex
        # 名前は起動ごとに違うので、取れないのは何かが壊れているときだけ
        lock = try_hold(self._lock_path(self._folder, self.session))
        if lock is None:
            raise RuntimeError(f"退避の錠を作れない: {self._folder}")
        self._lock: HeldLock | None = lock

    @property
    def path(self) -> Path:
        return self._folder / f"{self.session}{SUFFIX}"

    def save(self, project: Project, source: Path | None) -> None:
        """いまの状態を退避する 書き込み中に落ちても前回の退避は残る"""
        # 素材の相対の場所（#447）は書かない 退避のフォルダから数えた場所は作品の場所と関係が無い
        save_project(project, self.path, relative=False)
        meta = {
            "source": str(source) if source is not None else None,
            "name": project.name,
            # 秒で丸めると、同じ秒に落ちた 2 つの窓の退避で新旧の順が決まらない
            # 前の版が書いた秒単位のメモも fromisoformat でそのまま読める
            "saved_at": datetime.now().isoformat(timespec="microseconds"),
            # 本文に書かない値（:attr:`RecoveryEntry.field_lua_held`）
            "field_lua_held": project.field_lua_held,
            # 組にする本文の要約（:func:`_body_digest`） 本文を先に確定してからメモを書くので、
            # その間に落ちると、新しい本文と前のメモが残る 要約で組を確かめないと、止めた作品の
            # 本文に前の「止めない」メモが付き、許す設定が切でも欄の Lua が走る（PR #649 の
            # 44 回目のレビュー）
            "body": _body_digest(self.path),
        }
        write_atomic(self._meta_path(self._folder, self.session), json.dumps(meta))

    def clear(self) -> None:
        """退避を消す 保存した直後など、守るものが無くなったときに呼ぶ"""
        for path in (self.path, self._meta_path(self._folder, self.session)):
            path.unlink(missing_ok=True)

    def close(self) -> None:
        """正常に終わる 退避も錠も残さない

        退避を消せなくても（置き場のドライブを抜いた など）錠は手放す 手放さないと、
        この起動が終わるまで錠のファイルを開いたままになる
        """
        try:
            self.clear()
        finally:
            if self._lock is not None:
                self._lock.release()
                self._lock = None

    @staticmethod
    def _lock_path(folder: Path, session: str) -> Path:
        return folder / f"{session}.lock"

    @staticmethod
    def _meta_path(folder: Path, session: str) -> Path:
        return folder / f"{session}.json"


class UnavailableRecovery(RecoverySession):
    """どの置き場にも退避を書けないときの代わり 退避は書かず、書こうとすると理由を上げる

    既定の置き場まで書けないとき（権限・ドライブ）に起動や設定の反映を止めると、本人は
    作業そのものができない 編集は続けさせ、退避のたびに書けないことを知らせる
    """

    def __init__(self, reason: str) -> None:
        # 置き場も錠も作らない（作れないから使っている）
        self._folder = Path("unavailable") / "recovery"
        self.session = ""
        self._lock = None
        self.reason = reason

    def save(self, project: Project, source: Path | None) -> None:
        del project, source
        raise OSError(f"退避の置き場が使えない: {self.reason}")

    def clear(self) -> None:
        """書いていないので消す物も無い"""

    def close(self) -> None:
        """書いていないので片付ける物も無い"""


def find_orphans(root: Path | None = None) -> list[RecoveryEntry]:
    """持ち主が終わっているのに残っている退避 新しい順

    正常に終わった起動は退避を消していくので、ここに出てくるのは落ちたか
    強制終了されたものだけ 読めない退避は黙って飛ばす（消しはしない）
    """
    folder = (root if root is not None else default_state_root()) / "recovery"
    if not folder.is_dir():
        return []
    _clear_stale_writing(folder)

    # メモと中身のどちらか一方しか無いものも拾う 中身から先に書くので、最初の
    # 退避の途中で落ちると中身だけが残る メモだけを数えるとそれを見落とす
    # 旧い拡張子の退避も拾う 改名前の版で落ちた退避は、置き場を引き継いだあと
    # 旧い拡張子のまま残っている 拾わないと、その作業は復元を勧められずに埋もれる
    # Sashimono が付けた名前の形（起動ごとの番号）に合う物だけを退避として扱う 本人が
    # 同じ名前のフォルダに置いた物（「重要.json」など）を退避のメモと取り違えると、
    # 対になる中身が無いとして消してしまう
    sessions = {
        session
        for session in (
            {path.stem for path in folder.glob("*.json")}
            | {
                path.name.removesuffix(suffix)
                for suffix in (SUFFIX, *LEGACY_SUFFIXES)
                for path in folder.glob(f"*{suffix}")
            }
        )
        if _SESSION_NAME.fullmatch(session)
    }
    found: list[RecoveryEntry] = []
    for session in sessions:
        if _is_alive(folder, session):
            continue
        meta_path = folder / f"{session}.json"
        project_path = _saved_project(folder, session)
        if project_path is None:
            # 中身の無いメモと印 消せなくても検索は止めない（次の検索でまた消しに行く）
            # 1 つずつ包む まとめて包むと、メモを消せないときに印を消しに進まず、印だけが残る
            with contextlib.suppress(OSError):
                meta_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                _offered_path(folder, session).unlink(missing_ok=True)
            continue
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                saved_at = datetime.fromisoformat(str(meta["saved_at"]))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        else:
            meta = {}
            saved_at = datetime.fromtimestamp(project_path.stat().st_mtime)
        source = meta.get("source")
        held = meta.get("field_lua_held")
        name = meta.get("name")
        if meta and not _pairs_with(meta, project_path):
            # 本文とメモが組でない（メモの確定の前に落ちた・前の版のメモ） 欄の Lua は止める側に倒す
            held = True
            if isinstance(meta.get("body"), str):
                # 要約があって合わない時は、名前と保存先も採らない 採ると、A から B へ差し替えて
                # 戻した直後に落ちた時、A の本文に B の保存先が付き、復元で B の錠を取って、次の
                # 保存で A の中身を B へ上書きする（#666 の CodeRabbit） 保存先の無い作品として
                # 開けば、保存の時に人が選ぶ 要約の無いメモ（0.2.9 以前）は採る 0.2.9 には
                # 欄の Lua も差し替えの取り消しも無く、このずれは起きない 採らないと、版を上げた
                # 人の復元だけが名無しに落ちる
                source = None
                name = None
        found.append(
            RecoveryEntry(
                session=session,
                path=project_path,
                source=Path(source) if isinstance(source, str) else None,
                name=str(name or "無題"),
                saved_at=saved_at,
                offered=(offered_at := _offered_at(folder, session)) is not None,
                offered_at=offered_at,
                field_lua_held=held if isinstance(held, bool) else True,
            )
        )
    return sorted(found, key=lambda entry: entry.saved_at, reverse=True)


def _body_digest(path: Path) -> str:
    """退避の本文の要約 メモと本文が同じ回に書いた組かを見る（:func:`_pairs_with`）

    少しずつ読んで要約へ渡す 丸ごと読むと、保存の上限に近い退避では候補を並べるだけで作品の
    大きさのメモリを使う（#666 の CodeRabbit）
    """
    with path.open("rb") as reader:
        return _digest_from(reader).hex()


def _pairs_with(meta: dict[str, object], body: Path) -> bool:
    """メモ ``meta`` が本文 ``body`` と同じ回に書いた組か 読めない・要約の無いメモは組でない

    番号でなく本文の要約で結ぶ 番号は本文に書かないので、本文だけが新しくなった時に見分けられない
    """
    digest = meta.get("body")
    if not isinstance(digest, str):
        return False
    try:
        return _body_digest(body) == digest
    except OSError:
        return False


def _clear_stale_writing(folder: Path) -> None:
    """終わった起動が退避を書く途中で落ちて残した書きかけを片付ける 片付けられなくても止めない

    最初の退避の途中で落ちると、中身もメモも無く書きかけだけが残る その起動は復元の
    候補に出ない（:func:`discard` を通らない）ので、ここで消さないと容量に数えられたまま残る
    生きている起動の物は消さない その窓が今まさに書いている 古さも見るのは二重の守り
    錠が効かない置き場（回線の先の共有フォルダ など）で生死を取り違えても、書いている最中の
    物は更新時刻が新しいので消さない 古さの決まりは :func:`write_atomic` と同じ
    """
    limit = time.time() - STALE_WRITING_SECONDS
    try:
        leftovers = list(folder.glob(f"*{WRITING_SUFFIX}"))
    except OSError:
        return
    for path in leftovers:
        session = path.name.split(".", 1)[0]
        if not _SESSION_NAME.fullmatch(session) or _is_alive(folder, session):
            continue
        with contextlib.suppress(OSError):
            if path.is_file() and path.stat().st_mtime < limit:
                path.unlink(missing_ok=True)


def find_orphans_in(roots: list[Path]) -> list[RecoveryEntry]:
    """いくつかの置き場の退避をまとめて 新しい順 同じ置き場を 2 度数えない

    置き場を設定で変えた人のところでは、退避は選んだ置き場と既定の置き場の両方にありうる
    選んだ置き場へ書けずに既定へ戻した起動が落ちると、退避は既定の側に残る
    片方しか見ないと、その作業は復元を勧められずに埋もれる
    """
    seen: set[str] = set()
    found: list[RecoveryEntry] = []
    for root in roots:
        key = os.path.normcase(str(Path(root).resolve()))
        if key in seen:
            continue
        seen.add(key)
        found.extend(find_orphans(root))
    return sorted(found, key=lambda entry: entry.saved_at, reverse=True)


#: 退避を書いたことのある置き場を覚えるファイル（既定の置き場の中） 名前は 1 か所で持つ
_PLACES = "places.json"

#: 覚えた置き場の一覧を書き換える間に持つ錠
_PLACES_LOCK = "places.lock"

#: 覚えておく置き場の数 置き場を何度も変える人でも、ファイルが際限なく伸びない
_PLACES_KEPT = 20


def remember_root(root: Path, registry: Path | None = None) -> None:
    """退避を書く置き場を覚える 次の起動の復元はここに挙げた置き場もすべて探す

    設定の置き場だけを探すと、置き場を A から B へ変えた後に A へ書いた退避（B へ書けずに
    A へ戻した、別の窓が A のまま動いていた など）が、落ちた後に見つからない
    覚えるのは既定の置き場の中 既定の置き場は設定で動かないので、どの設定でも同じ所を読める

    読んでから書き戻すまでを、プロセスの間の錠（:func:`_places_held`）で守る 守らないと、
    違う設定の窓が同時に覚えたとき、後から書いた方が先に覚えた置き場を消す 錠を取れない・
    書けないときは ``OSError`` を上げる（呼ぶ側が次の機会にもう 1 度覚える）
    """
    with _places_held(registry):
        places = remembered_roots(registry)
        key = _root_key(root)
        places = [Path(root), *(place for place in places if _root_key(place) != key)]
        _write_places(places[:_PLACES_KEPT], registry)


def remembered_roots(registry: Path | None = None) -> list[Path]:
    """覚えている置き場 新しく使った順 読めなければ空（復元の検索を止めない）"""
    path = (registry if registry is not None else default_state_root()) / _PLACES
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [Path(item) for item in data if isinstance(item, str) and Path(item).is_absolute()]


def forget_empty_roots(keep: list[Path], registry: Path | None = None) -> None:
    """覚えている置き場のうち、退避も控えも 1 つも無い所を忘れる ``keep`` は残す

    動いている窓の錠も退避の置き場にあるので、錠が残っている置き場は忘れない
    （その窓が後で落ちたときに、探す所から外れないように） 控えだけが残る置き場も忘れない
    置き場を変えても前の控えは移さないので、忘れると〔バックアップのフォルダを開く〕から
    その控えへたどれない
    """
    kept = {_root_key(root) for root in keep}
    # 読んでから書き戻すまでを錠で守る 守らないと、その間にほかの窓が覚えた置き場を消す
    with _places_held(registry):
        places = remembered_roots(registry)
        remaining = [
            place
            for place in places
            if _root_key(place) in kept or _has_files(place / "recovery") or _has_backups(place)
        ]
        if len(remaining) != len(places):
            _write_places(remaining, registry)


#: 覚えた置き場の一覧の錠を待つ長さ（秒） 書き戻しは一瞬で終わるので、これだけ待っても
#: 取れないのは持ち主が止まっているとき 起動や設定の反映を長く止めない
_PLACES_WAIT = 2.0


@contextlib.contextmanager
def _places_held(registry: Path | None) -> Iterator[None]:
    """覚えた置き場の一覧（``places.json``）を、プロセスの間で 1 人ずつ書き換える

    待っても取れなければ ``TimeoutError``（``OSError``） 錠の決まりは :func:`held_for_update`
    """
    base = registry if registry is not None else default_state_root()
    base.mkdir(parents=True, exist_ok=True)
    with held_for_update(base / _PLACES_LOCK, _PLACES_WAIT):
        yield


def _has_backups(root: Path) -> bool:
    """Sashimono の控えが 1 本でも残っているか 置き場が見えない・一覧を読めないときも残す側

    「空」と「読めない」を分ける 一覧を読めない（権限・回線の一時的な失敗）のを空と見なすと、
    控えの残る置き場を覚えた置き場から外し、読めるようになった後も〔バックアップのフォルダを
    開く〕が探さない ``Path.exists`` は読めないときに偽を返すので使わない
    """
    try:
        folders = [
            folder
            for folder in (root / "backups").iterdir()
            if folder.is_dir() and _BACKUP_FOLDER_NAME.fullmatch(folder.name)
        ]
    except FileNotFoundError:
        # backups が無い ドライブごと見えないときは忘れない（挿し直せば戻る）
        return not Path(root.anchor).exists()
    except OSError:
        return True
    for folder in folders:
        try:
            if any(_is_generation(path) for path in folder.iterdir()):
                return True
        except OSError:
            return True
    return False


def _root_key(root: Path) -> str:
    return os.path.normcase(str(Path(root).resolve()))


def _has_files(folder: Path) -> bool:
    try:
        return any(path.is_file() for path in folder.iterdir())
    except FileNotFoundError:
        # フォルダが無い ドライブごと見えない（抜いた・回線が切れた）ときは忘れない
        # 挿し直せば退避が戻ってくる ドライブはあるのにフォルダが無いなら、何も残っていない
        return not Path(folder.anchor).exists()
    except OSError:
        # 読めないだけでは忘れない
        return True


def _write_places(places: list[Path], registry: Path | None) -> None:
    base = registry if registry is not None else default_state_root()
    base.mkdir(parents=True, exist_ok=True)
    write_atomic(base / _PLACES, json.dumps([str(place) for place in places], ensure_ascii=False))


def folder_problem(root: Path) -> str | None:
    """退避とバックアップの置き場として書けるか 書けなければその理由 書ければ ``None``

    フォルダがあるかどうかではなく、実際に 1 つ書いて消して確かめる 読み取り専用の
    フォルダ・抜いたドライブ・切れたネットワークの置き場は、あるように見えても書けない
    書けない所を選んだまま気付かないと、退避が黙って止まる
    """
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / f".sashimono-write-test-{uuid.uuid4().hex}"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        return str(exc) or type(exc).__name__
    return None


def discard(entry: RecoveryEntry) -> None:
    """退避を捨てる 復元し終えたときと、要らないと言われたときに呼ぶ

    中身を先に消す 中身を消せなければ ``OSError`` を上げ、何も消していない
    中身を消せた後のメモ・錠・印は消せなくても上げない（中身の無いメモは次の検索で片付く）
    途中で上げると、中身は消えたのに「消せなかった」と伝わる
    """
    _remove_files(_session_files(entry))


def _remove_files(paths: tuple[Path, ...]) -> None:
    """先頭（中身）を消し、残りは消せる分だけ消す 中身を消せなければ ``OSError``"""
    head, *rest = paths
    head.unlink(missing_ok=True)
    for path in rest:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _session_files(entry: RecoveryEntry) -> tuple[Path, ...]:
    """その退避に属するファイル 中身・メモ・錠・勧めた印・落ちたときの書きかけ

    書きかけ（``<起動の番号>.sme.<印>.writing`` など）も含める 起動ごとに名前が違うので、
    次の退避で上書きされることも、:func:`write_atomic` の片付けで拾われることも無い
    ここで消さないと、容量（:func:`state_usage`）には数えるのに、どの片付けでも消えずに残る
    """
    folder = entry.path.parent
    try:
        leftovers = tuple(sorted(folder.glob(f"{entry.session}.*{WRITING_SUFFIX}")))
    except OSError:
        leftovers = ()
    return (
        entry.path,
        folder / f"{entry.session}.json",
        folder / f"{entry.session}.lock",
        _offered_path(folder, entry.session),
        *leftovers,
    )


def _offered_path(folder: Path, session: str) -> Path:
    return folder / f"{session}.offered"


def _offered_at(folder: Path, session: str) -> datetime | None:
    """初めて勧めた時刻（印を作った時刻） 印が無ければ ``None``"""
    try:
        return datetime.fromtimestamp(_offered_path(folder, session).stat().st_mtime)
    except OSError:
        return None


def mark_offered(entry: RecoveryEntry) -> None:
    """起動したときに復元を勧めた印を付ける 日数と容量の片付けは、印の付いた退避だけを見る

    メモ（``.json``）に書き足さず別のファイルにするのは、メモが無い退避（最初の退避の
    途中で落ちた物）にも印を付けるため

    印が既にあれば触らない 印の更新時刻が「初めて勧めた時刻」で、日数の片付けはそこから
    数える 勧めるたびに付け直すと、いつまでも片付かない（逆に古い退避を初めて見せた直後に
    片付けないための時刻でもある）
    """
    with (
        contextlib.suppress(FileExistsError),
        _offered_path(entry.path.parent, entry.session).open("xb"),
    ):
        pass


def tidy_orphans(
    roots: list[Path],
    days: int,
    now: datetime | None = None,
    *,
    failed: list[RecoveryEntry] | None = None,
) -> list[RecoveryEntry]:
    """復元を勧めたのに残っている退避のうち、``days`` 日より前の物を片付ける 片付けた物を返す

    ``days`` が 0 なら何もしない（既定 前からの動き） 勧めていない退避は古くても残す
    長く起動しなかった人のところで、一度も見ていない落ちた作業が消えないように

    1 件消せなくても止めずに続ける 消せなかった物は ``failed`` へ足す 途中で上げると、
    それまでに消した物が知らされない
    """
    if days <= 0:
        return []
    limit = (now if now is not None else datetime.now()) - timedelta(days=days)
    tidied: list[RecoveryEntry] = []
    for entry in find_orphans_in(roots):
        # 退避した時刻と初めて勧めた時刻の遅い方から数える 退避した時刻だけで数えると、
        # 長く起動しなかった人が初めて見た古い退避に〔あとで決める〕を選んでも、
        # その直後の片付けで消える（「次の起動でまた出る」が守られない）
        if entry.offered_at is not None and max(entry.saved_at, entry.offered_at) <= limit:
            try:
                discard(entry)
            except OSError:
                if failed is not None:
                    failed.append(entry)
                continue
            tidied.append(entry)
    return tidied


def _is_alive(folder: Path, session: str) -> bool:
    return is_held(folder / f"{session}.lock")


def _saved_project(folder: Path, session: str) -> Path | None:
    """その起動の退避の中身 新しい拡張子を先に見る 無ければ ``None``"""
    for suffix in (SUFFIX, *LEGACY_SUFFIXES):
        path = folder / f"{session}{suffix}"
        if path.is_file():
            return path
    return None


def restore_unplaced(path: Path, root: Path | None = None) -> Path | None:
    """保存の途中で止まって元の名前が空になった作品を、退けた名前から戻す（:func:`atomic.restore_aside`）

    別の窓がこの作品を開いている（錠がある）間は戻さない その窓が今まさに保存で退けている
    所へ戻すと、その窓が新しい作品に名前を付けられず保存に失敗する 戻した物の場所を返す
    """
    if others_holding(project_presence_dir(path, root)):
        return None
    return restore_aside(path)


def unplaced(path: Path, root: Path | None = None) -> Path | None:
    """:func:`restore_unplaced` が戻すはずの物 何も変えない（試しの判断に使う）"""
    if others_holding(project_presence_dir(path, root)):
        return None
    return find_aside(path)


def project_presence_dir(target: Path, root: Path | None = None) -> Path:
    """そのプロジェクトを開いている窓が、1 枚ずつ錠を置く場所

    錠を 1 つだけ取り合う形にすると、「それでも開く」を選んだ窓が錠を持てず、
    先の窓が閉じたあとに 3 つ目の窓が警告なしで開けてしまう（PR #13） 窓ごとに
    置けば、まだ開いている窓は必ず数に入る

    プロジェクトの隣には置かない 同期フォルダに置いている人のところで、錠まで
    同期されて別の機械の窓と取り合いになる
    """
    base = (root if root is not None else default_state_root()) / "open"
    return base / _path_digest(target)


def _path_digest(target: Path) -> str:
    """場所の要約 大文字小文字や ``..`` の違いで別物にならないよう正規化してから取る"""
    resolved = os.path.normcase(str(Path(target).resolve()))
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:10]


# --- 世代バックアップ ------------------------------------------------------


def backup_folder(target: Path, root: Path | None = None) -> Path:
    """そのプロジェクトのバックアップを置く場所

    ファイル名だけで分けると、別のフォルダにある同じ名前のプロジェクト
    （「本編.sme」はどこにでもある）が 1 つの棚に混ざる 場所の要約を添える
    """
    base = (root if root is not None else default_state_root()) / "backups"
    digest = _path_digest(target)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(target).stem)[:40] or "project"
    return base / f"{stem}-{digest}"


def _copy_into(origin: Path, held: Folder, name: str, copied: CopiedOut | None) -> int | None:
    """``origin`` を、押さえた棚 ``held`` の中に新しく作る ``name`` へ写して時刻を付け、置く時に
    付ける権限の数字を返す（Windows の使い捨ての写しからは ``None``）

    作るのも書くのも棚の手から 名前で作ると、作る前に棚を差し替えられたとき、差し替えた先へ
    書き、置く所（手の中）で見つからずに失敗し、片付けも差し替えた先で行う（#652 の CodeRabbit
    の指摘） 持ち主だけが読み書きできる権限で作り、権限は置く時に付ける 写す所に作らせると、
    置き場のグループや umask しだいの権限で作られ、書いている間に開いた人が前の中身を読める
    作った記述子のまま時刻まで付ける 閉じて開き直すと、umask が持ち主の読み書きを落とす
    環境（0222 や 0444）で開き直せず、控えが取れない（どちらも PR #640 の CodeRabbit の指摘）

    権限の数字は placed_mode の決まりで決めて返す（持ち主かグループが元と違えば持ち主の分だけ）
    置く所が棚の決まりも通して付ける 画面の保存（``copied`` が無い）も、写した元を開いた手で見た
    身元から同じ決まりで決める 数字の権限を
    写すだけだと、元と違うグループの置き場で、元を読めなかった人が控えなら読める（PR #640 の
    CodeRabbit の指摘） 既定の置き場へ控え直すときも同じ元から決める
    """
    # 作るのはフォルダの許しを受け継がない形（:meth:`Folder.create_unshared`） 受け継ぐと、権限を
    # 付ける前と書いている間に、棚を読める人が前の中身を読める（#653 の承認の講評）
    with (
        held.create_unshared(name, name + SHELTER_SUFFIX) as writer,
        origin.open("rb") as reader,
    ):
        shutil.copyfileobj(reader, writer)
        # 書き切ってから時刻を付ける 閉じる時に残りを書くと、付けた時刻が書いた時刻に戻る
        writer.flush()
        read = os.fstat(reader.fileno())
        times = (read.st_atime_ns, read.st_mtime_ns)
        if sys.platform != "win32":
            number = writer.fileno()
            like = _permission_source(copied, reader, read)
            os.utime(number, ns=times)
            # 閉じる前に持ち主の読み書きを確かめる umask が持ち主の読みを落とす（0444 など）と、
            # 作った一時の物は 0200 のままで、置く所が読むために開き直せない（#654 の CodeRabbit）
            # 持ち主だけなので、置くまで誰にも見せない事は変わらない
            os.fchmod(number, 0o600)
            # 権限は置く所（:meth:`Folder.place_inherited`）が棚の決まりを通して 1 度で付ける ここで
            # 付けると、置くまでの間は棚の決まりを通さない数字の一時の物になり、置く所が読み直した
            # 棚の決まりと別の時点の数字が混ざる（#654 の CodeRabbit の講評） 一時の物は置くまで
            # 持ち主だけ
            return placed_mode(like, os.fstat(number))
        # Windows も作った記述子へ付ける 名前で付けると、Windows の権限を保存する共有では、今の
        # 利用者だけに絞った物を作った本人も開き直せず、控えが取れない（#689）
        native.safe_io_set_stat(writer.fileno(), 0o600, *times)
    # Windows の権限は読むだけの印しか無い 使い捨ての写しから取るとき（``copied``）は付けると
    # 控えを片付けられなくなるので時刻だけ 作品から直に取るときは今までどおり写す 付けるのは置いた後
    # （:meth:`Folder.place_inherited`） ここで付けると、置けなかった一時の物を消せずに残す
    return None if copied is not None else stat.S_IMODE(read.st_mode)


def _permission_source(
    copied: CopiedOut | None, reader: BinaryIO, read: os.stat_result
) -> CopiedOut:
    """控えの権限を決める元 使い捨ての写しからなら写した時の覚え、作品から直になら開いた手で見た物

    新しく置く控え（:func:`_copy_into`）と、使い回す控えの照らし（:func:`_same_as_newest`）で
    同じ物を使う 別々に決めると、使い回す控えが新しく作るなら付かない権限のまま残る
    """
    if copied is not None:
        return copied
    return CopiedOut(b"", read.st_mode, read.st_uid, read.st_gid, extended=extended_acl(reader))


class BackupShelf(NamedTuple):
    """控えを書いた棚と、書いた時に押さえたその棚の手で見た身元（:meth:`Folder.identity`）

    身元は控えを置いた手から取る 置いた後に名前で親を見ると、その間に棚を同じ場所の別の棚へ
    替えられたとき、控えの無い棚の身元を覚え、後の整理がその棚の古い世代を消す（#652 の
    CodeRabbit の講評）
    """

    path: Path
    device: int
    inode: int


class MadeBackup(NamedTuple):
    """書いた（または使い回した）控えと、それを置いた棚"""

    path: Path
    shelf: BackupShelf
    #: 新しく足したか 偽なら棚の一番新しい控えを使い回した 使い回した時は世代の数が増えて
    #: いないので、呼ぶ側は入れ替え（古い 1 本を消す）をしない 入れ替えると、保存が済んだ
    #: だけで世代の総数が減る（#652 の CodeRabbit の講評）
    added: bool
    #: 棚の受け継がせる許しを確かめられず、持ち主だけが読める形で置いた 戻す人が保存した人と
    #: 別の人なら読めないので、呼ぶ側が知らせる（:func:`_tell_private`）
    private: bool = False


def backup_before_save(
    target: Path,
    root: Path | None = None,
    *,
    keep: int = BACKUP_GENERATIONS,
    most: int | None = None,
    failed: list[Path] | None = None,
    source: Path | None = None,
    copied: CopiedOut | None = None,
    reuse: bool = False,
) -> Path | None:
    """上書きする前の中身を控え、控えの場所を返す 棚も要るなら :func:`backup_with_shelf`"""
    made = backup_with_shelf(
        target,
        root,
        keep=keep,
        most=most,
        failed=failed,
        source=source,
        copied=copied,
        reuse=reuse,
    )
    return None if made is None else made.path


#: 世代の控えの中身を写す関数（:func:`backup_with_shelf` の ``take``） 押さえた棚と名前を渡すと
#: 棚の手からそこへ写し、``None`` ならどこにも書かずに照らす どちらも写した覚えを返す
Take = Callable[[tuple[Folder, str] | None], CopiedOut]


def backup_with_shelf(
    target: Path,
    root: Path | None = None,
    *,
    keep: int = BACKUP_GENERATIONS,
    most: int | None = None,
    failed: list[Path] | None = None,
    source: Path | None = None,
    copied: CopiedOut | None = None,
    reuse: bool = False,
    others: Sequence[Path] = (),
    take: Take | None = None,
) -> MadeBackup | None:
    """上書きする前の中身を控える ``target`` がまだ無ければ何もしない

    ``take`` を渡すと、中身はそれに書かせる 押さえた棚と名前を渡すと棚の手からそこへ元を写し、
    ``None`` を渡すとどこにも書かずに照らして、写した覚えを返す関数（画面の手の保存は許した身元と
    照らしながら写す :func:`~sashimono.core.io.pre_upgrade.snapshot_of`） 決まりは 3 つ

    - 書く所は押さえた棚の中の一時の名前（``.copying`` 世代に数えない）で、棚の手を基準に書く
      使い捨ての所（OS の一時のフォルダ）を通さない 通すと、一時の所を作れないだけで控えが
      取れない（#650 の承認の講評） 名前で書くと、押さえた後に棚の場所を差し替えられた時に、
      照らしも片付けもしない別のフォルダへ作品を書き残す（#653 の CodeRabbit）
    - 一時の物は最後まで持ち主だけ（0600） 元の権限は写した覚えで受け取り、照らし終えて置く
      時に 1 度だけ付ける（:func:`_place_taken`） 途中で止まって残った物も 0600 のまま 棚の許し
      （Windows の DACL・macOS の継承の ACL・Linux の既定の ACL）も受け継がない形で作る
      （:meth:`~sashimono.core.io.folder_pin.Folder.create_unshared` #653 の承認の講評）
    - 使い回すかは、一時の物を作る前に、照らした要約で比べる 新しく作れない棚でも同じ中身の
      控えを使い回せる（#653 の CodeRabbit）

    ``source`` を渡すと、中身はそこから取る（控えの棚は ``target`` で決める） AI の保存は
    置き換えた後に、人が許した前のファイル（残した物）から控える（#327）
    ``source`` が使い捨ての写し（:func:`~sashimono.core.io.atomic.copy_out_of_folder`）なら、
    写したときの覚えを ``copied`` に渡す 権限は写しの物（持ち主の読み書きを足した物）ではなく、
    元の作品の物（:func:`~sashimono.core.io.atomic.placed_mode`）を付ける（#639）

    古いものから消して ``keep`` 本に保つ 名前に時刻を入れてあるので、並べれば
    そのまま古い順になる 消すのは新しい控えを書き終えてから

    ``most`` を渡すと、1 回で消すのはその本数まで 画面からの保存は 1 を渡す
    世代の入れ替え（1 本作って 1 本消す）は決まりとして消してよいが、それより多く
    消すのは、本人に見せて確かめた時（:func:`plan_prune`）だけにするため 置き場を
    変えた先や別の窓の設定のせいで ``keep`` を超えていても、保存のたびに黙ってまとめて消さない

    ``reuse`` を真にすると、棚の一番新しい控えが元と同じ中身なら、新しく書かずにそれを返す
    画面の普通の保存は控えを本体を置く前に取り、入れ替えは置けた後に回す（古い戻り先を守る）
    ので、断られ続けると同じ中身の控えが積もり、世代数も容量の上限も効かない（#652 の
    CodeRabbit の講評） 断られた保存の後の元は、その時に取った控えと同じ中身のまま
    ``others`` はほかの置き場（:func:`latest_backup_folder` が見る置き場） そのどれかの棚に、
    使い回す控えと同じか新しい名前の控えがあれば使い回さずに新しく書く 使い回した控えは名前の
    時刻が進まないので、〔バックアップのフォルダを開く〕が直前の保存の控えの無い棚を開く
    （#652 の CodeRabbit の指摘） 同じ棚で断られ続けるときは、その棚の控えが一番新しいまま
    なので使い回し、積もらない

    棚は 1 度開いた手（:func:`folder_of`）で押さえ、使い回す控えを探す・控えを置く・世代を
    整理するのも、返す棚の身元（:class:`BackupShelf`）も、その手から取る
    """
    target = Path(target)
    origin = Path(source) if source is not None else target
    if take is None and not origin.is_file():
        return None
    folder = backup_folder(target, root)
    existed = folder.is_dir()
    folder.mkdir(parents=True, exist_ok=True)
    identity: tuple[int, int] | None = None
    try:
        # Windows では棚と上のフォルダの改名を断る手で開く（:func:`folder_of` の ``steady``）
        # 改名を止めない手は名前で作る・消すので、途中で差し替えた先を相手にする
        with folder_of(folder, steady=True) as held:
            identity = held.identity()
            shelf = BackupShelf(folder, *identity)
            _clear_stale_copies(held)
            if take is not None:
                if reuse:
                    # 写しの覚えは使い回す控えの持ち主だけかの判定にも使う 新しく置く時と同じ
                    # 元の数字（:func:`placed_mode`）で見ないと、元も控えも持ち主だけの時に、
                    # 戻す人が読めなくなったと誤って知らせ、読める古い世代も残す（#654 の
                    # CodeRabbit）
                    taken_once = take(None)
                    same = _same_digest_as_newest(held, taken_once)
                    if same is not None and not _newer_elsewhere(target, identity, same, others):
                        held.verify()
                        private = _reused_private(held, folder / same, taken_once)
                        return MadeBackup(folder / same, shelf, added=False, private=private)
                temporary, taken = _take_into(held, take)
                made, private = _place_taken(held, folder, temporary, taken)
                held.verify()
                trim_backups(
                    target,
                    root,
                    keep=keep,
                    most=most,
                    failed=failed,
                    shelf=shelf,
                    private=private,
                )
                return MadeBackup(made, shelf, added=True, private=private)
            same = _same_as_newest(held, origin, copied) if reuse else None
            if same is not None and not _newer_elsewhere(target, identity, same, others):
                # 返す前に、棚がまだその場所にあるかを照らす Linux と macOS では開いた棚を改名
                # されても手で読み書きできるので、照らさないと控えの無い場所を控えとして返し、
                # 画面は既定の置き場へ控え直さない（#652 の CodeRabbit の指摘） 違えば
                # FolderSwappedError（OSError）で下の失敗の道へ渡す
                held.verify()
                private = _reused_private(held, folder / same, _source_of(origin, copied))
                return MadeBackup(folder / same, shelf, added=False, private=private)
            made, private = _write_backup(held, folder, origin, copied)
            held.verify()
            trim_backups(
                target, root, keep=keep, most=most, failed=failed, shelf=shelf, private=private
            )
    except OSError:
        # 今この場で作った棚が空のまま残ると、〔バックアップのフォルダを開く〕が中身の無い方を
        # 開き、呼ぶ側が既定の置き場へ控え直した正しい物へたどり着けない 消すのは開いた手で
        # 見た身元のままの空の棚だけ 名前で消すと、差し替えた先の空のフォルダを消す（#652 の
        # CodeRabbit の指摘） 前からある棚には触らない Windows は押さえた手を閉じてから消す
        if not existed and identity is not None:
            _remove_new_shelf(folder, identity)
        raise
    return MadeBackup(made, shelf, added=True, private=private)


def _remove_new_shelf(folder: Path, identity: tuple[int, int]) -> None:
    """今作った空の棚 ``folder`` を、身元が ``identity`` のままなら消す 消せなくても止めない"""
    with contextlib.suppress(OSError), folder_of(folder.parent) as parent:
        parent.remove_empty(folder.name, identity)


def _newer_elsewhere(
    target: Path, identity: tuple[int, int], name: str, roots: Sequence[Path]
) -> bool:
    """``roots`` のどれかの棚（身元が ``identity`` の棚は除く）に、``name`` と同じか新しい名前の
    控えがあるか

    :func:`latest_backup_folder` と同じく名前で比べる 同じ名前なら置き場の並びで決まるので、
    使い回すと別の棚を開きうる 同じ棚かは身元（開いた手の装置と番号）で見る 場所の文字で
    比べると、既定の置き場が選んだ置き場へのリンクの時に同じ棚を別の棚と見て、使い回す控え
    そのものを新しい物と取り違え、断られた保存のたびに控えが積もる（#652 の CodeRabbit の指摘）
    """
    for root in roots:
        found = _shelf_generations(backup_folder(target, root))
        if found is None or found[0] == identity:
            continue
        usable = found[1]
        if usable and usable[-1] >= name:
            return True
    return False


def _shelf_generations(folder: Path) -> tuple[tuple[int, int], list[str]] | None:
    """棚 ``folder`` の身元と、戻すのに使える控えの名前（古い順） 棚が無い・開けなければ ``None``

    使い回すかを決める所（:func:`_newer_elsewhere`）と〔バックアップのフォルダを開く〕
    （:func:`latest_backup_folder`）が同じ決まり（:func:`_held_generations` リンクを外して普通の
    ファイルだけ）で拾う 別々の決まりだと、開く方だけがリンクを控えと数え、使い回した控えの
    ある棚ではなくリンクの残る棚を開く（#652 の CodeRabbit の講評）
    """
    try:
        with folder_of(folder) as held:
            return held.identity(), _held_generations(held)
    except OSError:
        return None


def _take_into(held: Folder, take: Take) -> tuple[str, CopiedOut]:
    """押さえた棚 ``held`` の一時の名前へ、棚の手から ``take`` に元を写させる 一時の名前と写した
    覚えを返す

    写した物は持ち主だけのまま 失敗したら今この場で作った物だけを片付ける（写す側も片付ける
    ので、ここでは残っていた時だけ）
    """
    stamp = f"{_next_stamp():%Y%m%d-%H%M%S-%f}"
    temporary = f".{stamp}-{uuid.uuid4().hex[:8]}{_COPYING}"
    try:
        copied = take((held, temporary))
    except OSError:
        with contextlib.suppress(OSError):
            held.unlink(temporary)
        raise
    return temporary, copied


def _place_taken(
    held: Folder, folder: Path, temporary: str, copied: CopiedOut
) -> tuple[Path, bool]:
    """写し終えた一時の控え ``temporary`` を照らし、最後の名前へ置いて権限を付ける 置いた場所と、
    持ち主だけで置いたか（:attr:`MadeBackup.private`）を返す

    棚の手から開き直し、普通のファイルで写した覚えと同じ中身かを照らす 名前の決め方は
    :func:`_write_backup` と同じ（一時の名前の頭の時刻に連番を足す） 失敗したら一時の物を片付ける

    Linux と macOS は、照らした手を開いたまま最後の名前へ置き、置いた後にその手で元の作品の決まりの
    権限（:func:`~sashimono.core.io.atomic.placed_mode`）を 1 度だけ付ける 一時の物（``.copying``）
    は最後まで持ち主だけ 権限を付けてから置くと、その間に落ちた時に広い権限の一時の物が残る
    （#653 の CodeRabbit） 置いてから付ける前に落ちると、置いた控えが持ち主だけのまま残る（狭い側
    次の保存は権限が違うので使い回さずに新しく作る） 名前で付けると、その間に替えられた別の物に付く

    Windows は権限の数字を付けない 保存する人に作る・置く許しだけがあり中身を読む許しの無い棚では
    読み戻せないので、写した時の大きさと更新時刻で照らして置く（#653 の CodeRabbit） 押さえた棚は
    改名を断る手なので、照らした後に別の物へ替えられない 置いた後に棚の許しを受け継ぎ直す
    （:func:`_place_exclusive`）
    """
    try:
        if sys.platform == "win32":
            seen = _check_taken(held, folder, temporary, copied)
            return _place_named(held, folder, temporary, seen)[0], False
        with held.open_read(temporary) as reader:
            opened = os.fstat(reader.fileno())
            if not stat.S_ISREG(opened.st_mode) or _digest_from(reader) != copied.digest:
                raise OSError(f"控えに写した物が写した中身と合わない: {folder / temporary}")
            # 最後の権限は置く所（:meth:`Folder.place_inherited`）が棚の決まりを通して 1 度で決めて
            # 当てる ここで後から付け直すと、その間に棚の既定の ACL が狭まった時に古い広い数字で
            # 上書きし、棚を読めずに持ち主だけにした判断も崩す（#654 の CodeRabbit の講評）
            wanted = placed_mode(copied, opened)
            seen = (opened.st_dev, opened.st_ino)
            placed, result = _place_named(held, folder, temporary, seen, wanted)
            return placed, _tell_private(placed, result)
    except OSError:
        with contextlib.suppress(OSError):
            held.unlink(temporary)
        raise


def _check_taken(held: Folder, folder: Path, temporary: str, copied: CopiedOut) -> tuple[int, int]:
    """Windows で、写し終えた一時の控えが写した物かを照らす 照らした物の身元（装置と番号）を返す
    違えば ``OSError``

    読めれば中身で照らす この棚の手で作った物は作った時の手で読むので、いつも中身で照らせる（#689）
    その手を持たず、読む許しも無い物だけは、棚の手で見た大きさと更新時刻を、写した時の物と
    比べる（リンクでない普通のファイルだけ） 置く所（:func:`_place_exclusive`）は、返した身元の
    物だけを置く
    """
    try:
        with held.open_read(temporary) as reader:
            opened = os.fstat(reader.fileno())
            if stat.S_ISREG(opened.st_mode) and _digest_from(reader) == copied.digest:
                return (opened.st_dev, opened.st_ino)
            raise OSError(f"控えに写した物が写した中身と合わない: {folder / temporary}")
    except PermissionError:
        found = held.stat(temporary)
        if (
            found.regular
            and not found.link
            and copied.size is not None
            and found.size == copied.size
            and found.mtime_ns == copied.written_ns
        ):
            return (found.device, found.inode)
        raise OSError(
            f"控えに写した物が写した大きさと時刻に合わない: {folder / temporary}"
        ) from None


def _place_named(
    held: Folder, folder: Path, temporary: str, seen: tuple[int, int], mode: int | None = None
) -> tuple[Path, Placed]:
    """照らした一時の控え ``temporary``（身元 ``seen``）を、空いている最後の名前へ排他で置く
    置いた場所と置いた結果を返す ``mode`` は :func:`_place_exclusive` へ渡す
    """
    stamp = temporary[1:23]
    number = 0
    while True:
        candidate = f"{stamp}-{number:03d}{SUFFIX}"
        result = _place_exclusive(held, temporary, candidate, seen, mode)
        if result is not None:
            return folder / candidate, result
        number += 1


def _source_of(origin: Path, copied: CopiedOut | None) -> CopiedOut | None:
    """控えの元の権限の覚え（使い捨ての写しからなら写した時の覚え） 見られなければ ``None``

    使い回す控えの照らし（:func:`_permission_source`）と同じ物を作る
    """
    if copied is not None:
        return copied
    try:
        with origin.open("rb") as source:
            return _permission_source(None, source, os.fstat(source.fileno()))
    except OSError:
        return None


def _reused_private(held: Folder, reused: Path, origin: CopiedOut | None) -> bool:
    """使い回す控えが、元の作品を読めた人がいたのに持ち主のほかに誰も読めない物か 置いた時
    （:meth:`Folder.place_inherited` の ``private``）と同じ決まりで見て、同じく知らせる

    知らせないと、同じ中身で保存し直した時だけ戻す人が読めない事を案内しない（#654 の
    CodeRabbit） ``origin`` は元の権限の覚え 新しく置く時と同じく、控えの持ち主とグループに
    合わせた数字（:func:`placed_mode`）で読めた人がいたかを見る 元の数字のまま見ると、新しく
    置く時には持ち主だけになる元（ACL を持つ・持ち主の違う物）で食い違う 分からない時は読めた
    人がいたと見る（黙るより知らせる側に倒す）
    """
    try:
        with held.open_read(reused.name) as reader:
            if origin is not None:
                asked = placed_mode(origin, os.fstat(reader.fileno()))
                if asked & 0o044 == 0:
                    return False
            private = not native.safe_io_readable_by_others(reader.fileno())
    except OSError:
        return False
    if private:
        _warn_private(reused)
    return private


def _warn_private(placed: Path) -> None:
    """持ち主だけで置いた（使い回した）控えを記録に警告として残す（:func:`_tell_private`）"""
    _log.warning(
        "控えは保存した人だけが読める形になった（棚の許しと元の作品の権限の重なり）"
        " 戻す人が別の人なら読めない 共有の読む許しがある古い控えは消していない: %s",
        placed,
    )


def _tell_private(placed: Path, result: Placed) -> bool:
    """元の作品を読めた人がいたのに、控えを持ち主のほかに誰も読めないなら記録に警告を残して真

    控えの許しは棚の決まり（既定の ACL・読めない時は持ち主だけ）と元の作品の権限の重なりで、
    広げない側に倒す その結果、戻す人が保存した人と別の人なら新しい控えを読めない事がある 置けた
    事は戻せる事を意味しないので、黙らずに知らせる（#654 の CodeRabbit の講評） 画面は保存の
    知らせにも添え、その保存では読める古い世代を片付けない
    """
    if result.private:
        _warn_private(placed)
    return result.private


def _same_digest_as_newest(held: Folder, copied: CopiedOut) -> str | None:
    """押さえた棚 ``held`` の一番新しい控えが、照らした要約 ``copied`` と同じ中身で、新しく作る
    なら付く権限のままならその名前 違えば ``None``（:func:`_same_as_newest` の、元を読み終えた形）
    """
    try:
        generations = _held_generations(held)
        if not generations:
            return None
        newest = generations[-1]
        with held.open_read(newest) as reader:
            opened = os.fstat(reader.fileno())
            if not stat.S_ISREG(opened.st_mode) or _is_reparse_point(opened):
                return None
            if copied.size is not None and opened.st_size != copied.size:
                return None
            asked = placed_mode(_permission_source(copied, reader, opened), opened)
            if not _same_permissions(held, opened, copied, reader, opened):
                return None
            if _digest_from(reader) != copied.digest:
                return None
            return newest if _access_like_new(held, reader, asked) else None
    except OSError:
        return None


def _write_backup(
    held: Folder, folder: Path, origin: Path, copied: CopiedOut | None
) -> tuple[Path, bool]:
    """元 ``origin`` を、押さえた棚 ``held`` へ新しい控えとして置く 置いた場所と、持ち主だけで
    置いたか（:attr:`MadeBackup.private`）を返す
    """
    # 時刻が同じなら連番を足す Windows の Python 3.12 は時刻の刻みが約 15ms と粗く、
    # 続けて保存すると同じ名前になって前の控えを上書きしていた（CI で 3.12 だけ落ちた）
    # 連番は時刻の後ろに付けるので、名前で並べれば古い順のまま
    #
    # 一時の名前（``.copying`` 世代に数えない）へ写し終えて大きさを確かめてから、最後の
    # 名前へ置く 最後の名前で先に作って写すと、途中でプロセスや電源が落ちたときに、名前の
    # 新しい空や途中までの控えが残り、世代数を詰めるときに古い正常な控えの方が消える
    # 最後の名前へは排他で置く（:func:`_place_exclusive`） 「空いているか見てから置く」の
    # 2 段だと、2 つの窓が同時に保存したときに同じ名前を選んで上書きしうる
    # 作る・写す・確かめる・置く・片付けるのどれも棚の手から行う（:func:`_copy_into`）
    stamp = f"{_next_stamp():%Y%m%d-%H%M%S-%f}"
    temporary = f".{stamp}-{uuid.uuid4().hex[:8]}{_COPYING}"
    try:
        expected = origin.stat().st_size
        wanted = _copy_into(origin, held, temporary, copied)
        found = held.stat(temporary)
        if found.size != expected:
            raise OSError(f"控えの大きさが元と合わない: {folder / temporary}")
        number = 0
        while True:
            candidate = f"{stamp}-{number:03d}{SUFFIX}"
            seen = (found.device, found.inode)
            result = _place_exclusive(held, temporary, candidate, seen, wanted)
            if result is not None:
                break
            number += 1
    except OSError:
        # 途中まで写した一時の控えを片付けてから上げる 消すのは今この場で作った物だけ
        # （前からある控えには触らない）
        with contextlib.suppress(OSError):
            held.unlink(temporary)
        raise
    placed = folder / candidate
    return placed, _tell_private(placed, result)


def _held_generations(held: Folder) -> list[str]:
    """押さえた棚 ``held`` の、戻すのに使える控えの名前 古い順（:func:`_held_entries`）"""
    return [name for name, _found in _held_entries(held)]


def _held_entries(held: Folder) -> list[tuple[str, NameStatus]]:
    """押さえた棚 ``held`` の、戻すのに使える控えの名前と身元（大きさを含む） 古い順

    名前を並べるのも身元を見るのも押さえた手から行う 名前で並べると、照らした後に棚を替え
    られたとき、照らしていない棚の控えを数えて消す（#652 の CodeRabbit の講評）
    数えるのは中身のある普通のファイルだけ リンクは数えない（辿った先の別の物を控えと見ない）
    使い回す・入れ替える・〔バックアップのフォルダを開く〕・容量の上限と世代数の整理が、
    すべてこの決まりで拾う 容量の数えだけが名前で辿ると、リンクの先の大きさを控えと数えて
    上限を超えたと見、本物の古い控えを消す（#652 の CodeRabbit の指摘）
    並べられなければ ``OSError``
    """
    usable: list[tuple[str, NameStatus]] = []
    for name in sorted(held.names()):
        if not _is_generation(Path(name)):
            continue
        try:
            found = held.stat(name)
        except OSError:
            continue
        if found.regular and not found.link and found.size > 0:
            usable.append((name, found))
    return usable


class _Counted(NamedTuple):
    """容量と世代数の整理で数えた物 1 つ 消す前に同じ物かを照らすため、数えた時の身元を持つ"""

    path: Path
    size: int
    #: 数えた時のファイルの印（:meth:`NameStatus.mark` フォルダの手で見た物）
    mark: tuple[int, int, int, int]
    #: 数えた時の、入っているフォルダの身元（:meth:`Folder.identity`）
    folder: tuple[int, int]


def _shelf_entries(folder: Path, *, copying: bool = False) -> list[_Counted]:
    """棚 ``folder`` の戻すのに使える控え 古い順 棚が無い・開けなければ空

    容量の上限と世代数の整理（:func:`plan_trim` :func:`plan_prune` :func:`state_usage`）が使う
    拾う決まりは :func:`_held_entries`（使い回しや入れ替えと同じ） 消す所（:func:`discard_items`）が
    同じ棚の同じ物かを照らせるよう、棚とファイルの身元も返す
    ``copying`` なら、写している途中の一時の控え（``.copying``）も足す 容量には数えるが、
    消す候補には挙げない（書いている最中の物を消さない） これもリンクは数えない
    """
    try:
        with folder_of(folder) as held:
            place = held.identity()
            found = [
                _Counted(folder / name, entry.size, entry.mark(), place)
                for name, entry in _held_entries(held)
            ]
            if copying:
                for name in sorted(held.names()):
                    if not name.endswith(_COPYING):
                        continue
                    try:
                        entry = held.stat(name)
                    except OSError:
                        continue
                    if entry.regular and not entry.link:
                        found.append(_Counted(folder / name, entry.size, entry.mark(), place))
            return found
    except OSError:
        return []


def _recovery_entries(base: Path) -> dict[str, _Counted]:
    """置き場 ``base`` の退避のフォルダにある、退避の形の名前の普通のファイル 名前ごと

    控えの棚と同じく、フォルダを開いた手で並べて身元を見る（リンクは数えない） 開けなければ空
    """
    folder = base / "recovery"
    found: dict[str, _Counted] = {}
    try:
        with folder_of(folder) as held:
            place = held.identity()
            for name in held.names():
                if not _SESSION_NAME.fullmatch(name.split(".", 1)[0]):
                    continue
                try:
                    entry = held.stat(name)
                except OSError:
                    continue
                if entry.regular and not entry.link:
                    found[name] = _Counted(folder / name, entry.size, entry.mark(), place)
    except OSError:
        return {}
    return found


def _same_as_newest(held: Folder, origin: Path, copied: CopiedOut | None = None) -> str | None:
    """押さえた棚 ``held`` の一番新しい控えが ``origin`` と同じ中身で、新しく作るなら付く権限の
    ままならその名前 違えば ``None``

    権限も照らす 中身だけで使い回すと、作品の共有を狭めた後の保存で、前の広い権限の控えが
    グループに読めるまま残り、広げた後の保存では共同作業者の読めない控えを引き継ぐ（#652 の
    CodeRabbit の講評） 新しく作る控えの決まり（:func:`_permission_source` と
    :func:`~sashimono.core.io.atomic.placed_mode` 持ち主は保存する人）と同じ物かを見る
    Windows は時刻と読むだけの印だけを写し、アクセス制御はどちらも棚から受け継ぐので、読むだけの
    印を照らす
    """
    try:
        generations = _held_generations(held)
        if not generations:
            return None
        newest = generations[-1]
        # 使い回すのは、押さえた棚の中のリンクでない普通のファイルの控えだけ 名前で比べると、一番
        # 新しい控えの名前を同じ中身の別の物へのリンクに替えられた時、控えの無いまま控えたと見て
        # 古い控えを刈る（PR #646 の 787abf7f への CodeRabbit の指摘） 開くのもリンクを辿らない
        # 手（:meth:`Folder.open_read`）から 見てから開くまでにリンクへ替えられても、開いた物が
        # 普通のファイルでなければ使い回さない
        with held.open_read(newest) as reader, origin.open("rb") as source:
            opened = os.fstat(reader.fileno())
            if not stat.S_ISREG(opened.st_mode) or _is_reparse_point(opened):
                return None
            read = os.fstat(source.fileno())
            if opened.st_size != read.st_size:
                return None
            if not _same_permissions(held, opened, copied, source, read):
                return None
            if _digest_from(reader) != _digest_from(source):
                return None
            # 棚の受け継がせる許しも新しく置くなら付く物と同じか 前の作り方の控え（許しを受け
            # 継がない物）を使い回すと、戻す人が読めないまま残る（#654 の CodeRabbit の講評）
            # 共有では試しに置いて比べる（:func:`_like_a_trial`）ので、中身が同じ時だけ見る
            asked = placed_mode(_permission_source(copied, source, read), opened)
            return newest if _access_like_new(held, reader, asked) else None
    except OSError:
        return None


def _same_permissions(
    shelf: Folder,
    kept: os.stat_result,
    copied: CopiedOut | None,
    source: BinaryIO,
    read: os.stat_result,
) -> bool:
    """控え ``kept`` の権限が、元から今新しく作るなら付く物と同じか
    （:func:`_same_as_newest`）
    """
    if sys.platform == "win32":
        # 持ち主と許しは棚と合わせて見る（:func:`_access_like_new`）
        # 使い捨ての写しから取る時（``copied``）は印を付けない（:func:`_copy_into`）
        if copied is not None:
            return (kept.st_mode & stat.S_IWRITE) != 0
        return (kept.st_mode & stat.S_IWRITE) == (read.st_mode & stat.S_IWRITE)
    if kept.st_uid != os.geteuid():
        return False
    wanted = shelf.inherited_mode(placed_mode(_permission_source(copied, source, read), kept))
    return stat.S_IMODE(kept.st_mode) == wanted


def _like_a_trial(held: Folder, access: bytes) -> bool:
    """持ち主が今の利用者の SID と違う控えの許し ``access`` が、棚 ``held`` に今新しく置く物と
    同じか（Windows）

    共有では、置いた物の持ち主が共有の側の利用者の SID になり、この PC の SID と合わない 共有が
    合成して返す許しは、受け継いだ印も付かない この PC の SID と印で見ると自分の控えを別の人の
    物と見て、本体の保存が断られるたびに同じ中身の控えが増える（#695 の CodeRabbit） 空の一時の
    物を同じ作り方で置いて、持ち主と許しをそのまま比べる

    共有が繋いだ人をみな 1 人の利用者にまとめる（Samba の ``force user`` など）と、別の人の控えも
    同じに見える その共有では自分が今置く物も同じ持ち主と同じ許しになり、読める人も書き換えられる
    人も変わらないので、中身が同じなら使い回してよい NTFS では試しに置いた物の持ち主は今の利用者
    なので、別の人の控えは今までどおり使い回さない（#653）

    置けない・読めない時は、使い回さない側に倒す 名前は一時の控えの形なので、途中で落ちて残っても
    世代に数えず、後の保存が片付ける（:func:`_clear_stale_copies`）
    """
    stamp = f".{_next_stamp():%Y%m%d-%H%M%S-%f}"
    made, trial = (f"{stamp}-{uuid.uuid4().hex[:8]}{_COPYING}" for _ in range(2))
    try:
        with held.create_unshared(made, made + SHELTER_SUFFIX) as writer:
            opened = os.fstat(writer.fileno())
        held.place_inherited(made, trial, (opened.st_dev, opened.st_ino))
        with held.open_read(trial) as reader:
            fresh = native.safe_io_read_access(reader.fileno())
    except OSError:
        return False
    finally:
        for name in (made, trial):
            with contextlib.suppress(OSError):
                held.unlink(name)
    return fresh is not None and _owner_and_entries(fresh) == _owner_and_entries(access)


def _owner_and_entries(descriptor: bytes) -> tuple[bytes, int, tuple[bytes, ...]] | object:
    """自己相対のセキュリティ記述子（Windows）の、持ち主・受け継がない印・DACL の項目 読み取れない
    形なら、ほかのどれとも等しくない物（使い回さない側に倒す）
    """
    owner = _owner_of(descriptor)
    if owner is None:
        return object()
    control = int.from_bytes(descriptor[2:4], "little")
    offset = int.from_bytes(descriptor[16:20], "little")
    items = _acl_items(descriptor, offset) if control & 0x4 and offset else None
    if items is None:
        return object()
    return owner, control & 0x1000, tuple(items)


def _access_like_new(held: Folder, reader: BinaryIO, asked: int) -> bool:
    """押さえた棚 ``held`` の控え ``reader`` の許しが、棚に今新しく置くなら付く物と同じか

    ``asked`` は新しく置くなら求める数字（棚で絞る前 :func:`placed_mode`） 名前付きの項目は
    この数字と重ねて置くので、比べる側も同じ数字で組む

    Windows の新しい控えは、照らし終えるまで今の利用者だけの DACL で作り、置いた後に棚の許しを
    受け継ぎ直す（:func:`_place_exclusive`） 棚が中のファイルへ受け継がせる許しを持てば、置いた
    控えは受け継いだ許しだけを持つ（:func:`~sashimono.core.io.atomic._inherited_only`） 持たなければ
    作った人のトークンの既定の DACL を明示で持つ どちらも、今の棚ならそう置く形の物だけ使い回す
    前の作り方の控え（保護された今の利用者だけの DACL）や明示の許しを足した控えを使い回すと、戻す
    人が読めない控えや、元を読めない人が読める控えが残り続ける 既定の DACL で置いた控えまで断ると、
    受け継がせる許しの無い棚で、同じ中身の保存をやり直すたびに控えが増える（#654 の CodeRabbit）
    持ち主が別の人の控えは使い回さない 使い回すと、戻す人が読めない控えが残り続ける 共有では
    自分の控えも持ち主の SID が違うので、その時だけ試しに置いて比べる（:func:`_like_a_trial`）
    アクセス制御を持たない所（FAT など）は、新しく作っても持たないので使い回してよい
    ほかの OS は名前付きの許しを比べる（:meth:`Folder.access_like_new`）
    """
    if sys.platform != "win32":
        return held.access_like_new(reader, asked)
    try:
        access = native.safe_io_read_access(reader.fileno())
        if access is None:
            return True
        if _owner_of(access) not in native.safe_io_current_owners():
            return _like_a_trial(held, access)
        if native.safe_io_lends_files(str(held.path)):
            return _inherited_only(access)
        default = native.safe_io_default_access()
    except OSError:
        return False
    if default is None:
        return False
    found = _raw_entries(access)
    wanted = _acl_items(default, 0)
    if found is None or wanted is None:
        return False
    return [_file_rights(item) for item in found] == [_file_rights(item) for item in wanted]


#: 汎用の権利（GENERIC_READ・WRITE・EXECUTE・ALL）と、ファイルに当てた時に替わる権利
#: トークンの既定の DACL は汎用の権利で書かれ、ファイルに付くとファイルの権利に替わるので、
#: 替えてから比べないと既定の DACL で置いた控えと合わない
_GENERIC_RIGHTS = (
    (0x80000000, 0x00120089),
    (0x40000000, 0x00120116),
    (0x20000000, 0x001200A0),
    (0x10000000, 0x001F01FF),
)


def _file_rights(item: bytes) -> bytes:
    """許しの項目 ``item`` の汎用の権利をファイルの権利に替えた物（許しの種類が持つ権利の欄は
    頭の 4 バイトの後の 4 バイト）
    """
    if len(item) < 8:
        return item
    rights = int.from_bytes(item[4:8], "little")
    for generic, specific in _GENERIC_RIGHTS:
        if rights & generic:
            rights = (rights & ~generic) | specific
    return item[:4] + rights.to_bytes(4, "little") + item[8:]


def _raw_entries(descriptor: bytes) -> list[bytes] | None:
    """自己相対のセキュリティ記述子（Windows）の DACL の項目を、印も含めてそのまま並べる

    受け継がない印（``SE_DACL_PROTECTED``）の付いた物と、DACL の無い物は ``None`` 既定の DACL で
    置いた控えは受け継ぐ側の形（保護しない）で置く（:func:`~sashimono.native.safe_io_place_inherited`）
    """
    if len(descriptor) < 20:
        return None
    control = int.from_bytes(descriptor[2:4], "little")
    offset = int.from_bytes(descriptor[16:20], "little")
    if not control & 0x4 or control & 0x1000 or offset == 0:
        return None
    return _acl_items(descriptor, offset)


def _acl_items(data: bytes, offset: int) -> list[bytes] | None:
    """``data`` の ``offset`` から始まる ACL の項目 形が崩れていれば ``None``"""
    if offset + 8 > len(data):
        return None
    count = int.from_bytes(data[offset + 4 : offset + 6], "little")
    position = offset + 8
    items: list[bytes] = []
    for _ in range(count):
        if position + 4 > len(data):
            return None
        length = int.from_bytes(data[position + 2 : position + 4], "little")
        if length < 4 or position + length > len(data):
            return None
        items.append(data[position : position + length])
        position += length
    return items


def _is_reparse_point(found: os.stat_result) -> bool:
    """Windows のリンク（リパースポイント）そのものを開いた物か ほかの OS は常に偽"""
    attributes = getattr(found, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _digest_from(reader: BinaryIO) -> bytes:
    seen = hashlib.sha256()
    while chunk := reader.read(1 << 20):
        seen.update(chunk)
    return seen.digest()


def trim_backups(
    target: Path,
    root: Path | None = None,
    *,
    keep: int = BACKUP_GENERATIONS,
    most: int | None = None,
    failed: list[Path] | None = None,
    shelf: Path | BackupShelf | None = None,
    private: bool = False,
) -> None:
    """``target`` の控えを古いものから消して ``keep`` 本に保つ（:func:`backup_before_save` の後半）

    ``private`` は今回の控えを持ち主だけで置いた時（:attr:`MadeBackup.private`） その時は
    持ち主だけの控え（グループとほかの人の分が無い物）だけを数えて ``keep`` 本に保ち、読める古い
    控えは消さない 戻す人が新しい控えを読めるかを確かめる前に、戻す人が読める最後の世代を
    消すと、知らせを見て棚を直しても戻せない（#654 の CodeRabbit の講評） 持ち主だけの控えが
    溜まり続けないよう、同じ数を別に数える

    ``most`` と ``failed`` も :func:`backup_before_save` と同じ 画面の普通の保存は、控えを
    ``most=0``（消さない）で本体を置く前に取り、置けた後にこれで入れ替える 置く前に入れ替えると、
    本体の保存が断られたときに過去の戻り先だけを失い、置いた後に控えを取ると、置いた直後に
    止まったときに直前の版が控えに残らない（#652 の CodeRabbit の講評 #650 と同じ形）
    ``shelf`` を渡すと、``target`` から決め直さずにその棚を入れ替える 控えを書いた時の棚
    （書いた控えの親）を渡す 書く先がリンクだと、控えはリンクの行き先から決めた棚へ入るが、
    本体の保存はリンクをファイルに置き換えるので、置けた後に決め直すと別の棚を入れ替え、今回
    足した棚は詰まらず、足していない棚の古い控えを消す（#652 の CodeRabbit の指摘）
    :class:`BackupShelf` を渡すと、棚が書いた時の身元のままかを照らし、違えば（同じ場所の別の
    棚へ替わった・無くなった）何も消さない 照らさないと、控えを書いてから本体を置くまでの間に
    棚を替えられたとき、今回の控えが無い棚の古い世代を消す（#652 の CodeRabbit の講評）
    照らすのも並べるのも消すのも、1 度開いた棚の手から行う 照らした後に名前で並べて消すと、
    その間に棚を替えられたとき、照らしていない棚の世代を消す（#652 の CodeRabbit の講評）
    消すのは並べた時に見た物（印）だけ 名前で消すと、並べた後に同じ名前へ替えられた別の物
    （人の物や新しい控え）を消す
    （#662 :meth:`~sashimono.core.io.folder_pin.Folder.remove_verified`）
    替わっていた物は消さずに ``failed`` へ足す（世代が詰まっていない事を呼ぶ側が知らせる）
    """
    if isinstance(shelf, BackupShelf):
        folder = shelf.path
    else:
        folder = shelf if shelf is not None else backup_folder(Path(target), root)
    with contextlib.ExitStack() as stack:
        try:
            held = stack.enter_context(folder_of(folder, steady=True))
            if isinstance(shelf, BackupShelf) and held.identity() != (shelf.device, shelf.inode):
                return
            # 旧い拡張子の控えも世代に数える 数えないと、改名前の控えはいつまでも消えずに残り、
            # 20 本に保つ約束が崩れる 名前は時刻から始まるので、拡張子が混ざっても古い順に並ぶ
            # 中身の無い控え（壊れて残った物）は数えない（:func:`_held_entries`）
            # 消す時に同じ物かを照らすため、並べた時の印も持つ
            generations = _held_entries(held)
            # 前に照らして消す途中で落ちて残った物は、消せなかった物として場所を知らせる（#667）
            stranded = held.find_leftovers()
            if failed is not None:
                failed.extend(stranded)
            if private:
                generations = [entry for entry in generations if _owner_only(held, entry[0])]
        except OSError:
            # 棚が無い・開けない・並べられない 消す物は分からないので何もしない
            return
        doomed = generations[: max(0, len(generations) - keep)]
        if most is not None:
            doomed = doomed[:most]
        for old, found in doomed:
            # 入れ替えで古い 1 本を消せなくても、新しい控えは書けている 上げると保存の知らせが
            # 「バックアップは作れなかった」になり、作れた控えが無いことにされる
            # 消せなかった物は ``failed`` へ足し、呼ぶ側が保存の知らせに添える（黙らない）
            # 元の名前へ戻せずに仮のフォルダへ残した物は、残した場所を知らせる
            try:
                removed = held.remove_verified(old, found.mark())
            except FileNotFoundError:
                continue
            except LeftInShelterError as exc:
                if failed is not None:
                    failed.append(Path(exc.filename))
                continue
            except OSError:
                removed = False
            if not removed and failed is not None:
                failed.append(folder / old)


def _owner_only(held: Folder, name: str) -> bool:
    """押さえた棚の控え ``name`` が持ち主だけの物か 確かめられなければ偽（消す方へ数えない）

    効く読む権利で見る（:func:`sashimono.native.safe_io_readable_by_others`） 権限の数字だけで
    見ると、Linux の ACL で持ち主のグループの項目が --- の控えは、数字のグループの分（マスク）が
    r-- のまま読める物と数え、持ち主だけの世代の数に入らない
    """
    try:
        with held.open_read(name) as reader:
            return not native.safe_io_readable_by_others(reader.fileno())
    except OSError:
        return False


def _place_exclusive(
    held: Folder, temporary: str, final: str, seen: tuple[int, int], mode: int | None = None
) -> Placed | None:
    """押さえた棚 ``held`` の中で、写し終えた一時の控え（照らした身元 ``seen``）を最後の名前へ置く
    置いた結果を返す 既にあれば置かずに ``None``

    置き換えない改名で置く（OS ごとの手段は Rust の拡張が選ぶ :func:`folder_of`）
    ``rename`` は Windows 以外では黙って上書きするので使わない 置くのは身元を取った手の中
    名前で開き直すと、その間に棚を替えられたとき、覚えた身元と違う棚へ置く

    照らし終えるまで受け継がない形で作った一時の物（:meth:`Folder.create_unshared`）に、置く前に
    棚の受け継がせる許しを当て直す（:meth:`Folder.place_inherited` Windows の DACL Linux の
    既定の ACL macOS の継承の印の付いた項目） 当てないと、保存した人と違う人が戻す共有の棚で、
    新しい控えを戻す人が読めない（#654 の CodeRabbit） ``mode`` は Linux と macOS で付ける権限の
    数字（省けば今の数字） 最後の数字は置く所が棚の決まりを通して当てる
    """
    try:
        return held.place_inherited(temporary, final, seen, mode)
    except FileExistsError:
        return None


#: 写している途中の控えを、落ちた残りと見なすまでの時間（秒） ほかの窓が今まさに写している
#: 物を消さないよう、十分に古い物だけを片付ける
_STALE_COPY_SECONDS = 60 * 60


#: 一時の控えを作る自分だけのフォルダの名前（:func:`_take_into` の一時の名前に接尾辞を足した物）
_SHELTER_NAME = re.compile(r"\.\d{8}-\d{6}-\d{6}-[0-9a-f]{8}\.copying\.private")


def _clear_stale_copies(held: Folder) -> None:
    """前に写している途中で落ちて残った一時の控えを片付ける 片付けられなくても止めない

    一時の名前の物は世代に数えないので、残っても戻す控えを押し流しはしないが、置き場を食う
    古さは名前の頭の時刻（写し始めた時刻）で見る 更新時刻は元のファイルから写す（``copystat``）
    ので、ほかの窓が今まさに写している物まで古く見える 並べるのも消すのも押さえた棚の手から
    """
    limit = datetime.now() - timedelta(seconds=_STALE_COPY_SECONDS)
    stale: list[str] = []
    try:
        for name in held.names():
            if not name.startswith("."):
                continue
            if name.endswith(SHELTER_SUFFIX):
                # 自分だけのフォルダは中ごと消すので、名前全体がアプリの付ける形（時刻・区切り・
                # 16 進 8 桁の印・接尾辞）の時だけ 頭と尻だけで見ると、同じ人が置いた
                # ``.20200101-000000-000000-メモ.copying.private`` の中の物まで消す（#654 の
                # CodeRabbit）
                if _SHELTER_NAME.fullmatch(name) is None:
                    continue
            elif not name.endswith(_COPYING):
                continue
            try:
                started = datetime.strptime(name[1:23], "%Y%m%d-%H%M%S-%f")
            except ValueError:
                continue
            if started < limit:
                stale.append(name)
    except OSError:
        return
    for name in stale:
        with contextlib.suppress(OSError):
            if not name.endswith(SHELTER_SUFFIX):
                held.unlink(name)
                continue
            # 一時の控えを作る途中で落ちた自分だけのフォルダ（Linux と macOS 中は空か一時の物
            # 1 つ :meth:`Folder.create_unshared`） 普通のフォルダの時だけ中ごと消す
            found = held.stat(name)
            if not found.regular and not found.link:
                held.remove_shelter(name, found)


#: この起動で最後に控えへ付けた時刻 :func:`_next_stamp` が次の時刻をこれより後にする
_last_stamp: datetime | None = None
_stamp_lock = threading.Lock()


def _next_stamp() -> datetime:
    """控えの名前に付ける時刻 この起動の中では必ず前の控えより後になる

    Windows の時計の刻みは約 15ms と粗く、選んだ置き場へ書けずに既定の置き場へ控え直すと、
    2 つの置き場の控えが同じ時刻の名前になる 同じ時刻だと、どちらが後で作った（正しい）
    控えか名前から分からない 前と同じか前より前なら 1 マイクロ秒だけ進める

    作った順を名前で持つのは、ほかの手掛かりが当てにならないため 更新時刻は元のファイルから
    写す（``copystat``）ので作った時刻ではなく、作成時刻（ctime）も同じ粗い時計で付く
    フォルダの中の連番は置き場ごとに数えるので、置き場をまたいでは比べられない
    """
    global _last_stamp
    with _stamp_lock:
        now = datetime.now()
        if _last_stamp is not None and now <= _last_stamp:
            now = _last_stamp + timedelta(microseconds=1)
        _last_stamp = now
        return now


def latest_backup_folder(target: Path, roots: list[Path]) -> Path | None:
    """そのプロジェクトの控えがある置き場のうち、いちばん新しい控えのある方のフォルダ

    フォルダがあるかでは決めない 中身の無い控え（途中で書けなかった物）しか無いフォルダを
    開くと、別の置き場にある正しい控えへたどり着けない 使える控えが無ければ ``None``

    新しさは控えの名前（時刻と連番）で比べる 名前の時刻は :func:`_next_stamp` で、同じ起動の
    中なら後で作った方が必ず後になる 別々の起動が同じ時刻に控えた（ほとんど起きない）ときは
    ``roots`` の先にある置き場（設定の置き場）を開く
    """
    best: tuple[str, Path] | None = None
    for root in roots:
        folder = backup_folder(target, root)
        found = _shelf_generations(folder)
        if found is None or not found[1]:
            continue
        name = found[1][-1]
        if best is None or name > best[0]:
            best = (name, folder)
    return best[1] if best is not None else None


#: Sashimono が付ける控えの名前の形（時刻と連番） 旧い版は連番を付けていなかった
#: 形に合わない物は控えとして数えず、消さない 置き場に本人の物が紛れていても触らないため
_GENERATION_NAME = re.compile(r"\d{8}-\d{6}-\d{6}(-\d{3})?")

#: Sashimono が付けるプロジェクトごとの控えのフォルダの名前の形（名前の頭と場所の要約）
_BACKUP_FOLDER_NAME = re.compile(r".+-[0-9a-f]{10}")

#: 退避の名前の形（起動ごとの番号 ``uuid4().hex``）
_SESSION_NAME = re.compile(r"[0-9a-f]{32}")

#: 写している途中の控えの名前の後ろ 世代に数えない
_COPYING = ".copying"


def _is_generation(path: Path) -> bool:
    for suffix in (SUFFIX, *LEGACY_SUFFIXES):
        if path.name.endswith(suffix):
            return _GENERATION_NAME.fullmatch(path.name.removesuffix(suffix)) is not None
    return False


def _backup_folders(root: Path | None) -> list[Path]:
    base = (root if root is not None else default_state_root()) / "backups"
    try:
        return [
            folder
            for folder in base.iterdir()
            if folder.is_dir() and _BACKUP_FOLDER_NAME.fullmatch(folder.name)
        ]
    except OSError:
        return []


def _backup_label(folder: Path) -> str:
    return f"バックアップ {folder.name.rsplit('-', 1)[0]}"


def plan_prune(keep: int, root: Path | None = None) -> list[TrimItem]:
    """世代数を ``keep`` に詰めるために消す控え（全部のプロジェクト） 古い順 消しはしない

    確かめで見せた物をそのまま消す（:func:`discard_items`） 見せた数と消える数を一致させる
    詰めた後の保存は、1 本作って 1 本消す入れ替えだけになる
    """
    items: list[TrimItem] = []
    for folder in _backup_folders(root):
        # 中身の無い控え（壊れて残った物）とリンクは数えない（:func:`_held_entries`）
        # 中身の無い物を数えると、世代数を減らしたときに名前の新しい壊れた控えを残し、古い
        # 正常な控えを消す 壊れた控えは消しもしない（本人が中を見て判断できるように残す）
        generations = _shelf_entries(folder)
        label = _backup_label(folder)
        items.extend(
            _trim_item(label, (found,)) for found in generations[: max(0, len(generations) - keep)]
        )
    return sorted(items, key=lambda item: item.stamp)


def backups_over(keep: int, root: Path | None = None) -> int:
    """世代数を ``keep`` に詰めると消える控えの数（全部のプロジェクトの合計 :func:`plan_prune`）"""
    return len(plan_prune(keep, root))


def discard_items(
    items: Iterable[TrimItem],
    *,
    failed: list[TrimItem] | None = None,
    left: list[Path] | None = None,
) -> list[TrimItem]:
    """確かめた物を消す 消せた物を返す 消せなかった物（置き場が書けない）は飛ばして続け、
    ``failed`` へ足す 途中で上げると、それまでに消した物が知らされない

    照らした後に替わった物を元の名前へ戻せずに仮のフォルダへ残した時は、先頭（中身）でも
    付いているファイルでも、残した場所を ``left`` へ足す（:func:`_remove_counted`） 呼ぶ側が
    知らせる 黙ると、元の名前から消えた物の場所が記録にしか残らない（#667 の CodeRabbit の指摘）

    同じファイルが 2 つの一覧（世代数と容量）に入っていても 1 度だけ数える
    """
    done: list[TrimItem] = []
    seen: set[str] = set()
    # 同じフォルダの物は、片付けのたびに同じ残りを見つける 1 度だけ知らせる
    stranded: list[Path] = []
    # 残った仮のフォルダを探すのは 1 回の片付けで棚ごとに 1 度 項目ごとに探すと、同じ棚の
    # 一覧を項目の数だけ並べ直し、片付けが項目の数の 2 乗で重くなる（#667 の 2 回目の講評）
    swept: set[tuple[int, int]] = set()
    for item in items:
        keys = [_root_key(path) for path in item.paths]
        if all(key in seen for key in keys):
            continue
        seen.update(keys)
        try:
            if item.folder is None:
                _remove_files(item.paths)
            else:
                _remove_counted(item, stranded, swept)
        except OSError as exc:
            if isinstance(exc, LeftInShelterError):
                stranded.append(Path(exc.filename))
            if failed is not None:
                failed.append(item)
            continue
        done.append(item)
    if left is not None:
        left.extend(dict.fromkeys(stranded))
    return done


def _remove_counted(
    item: TrimItem, stranded: list[Path], swept: set[tuple[int, int]] | None = None
) -> None:
    """数えた時の身元を持つ ``item`` を、数えた時のフォルダの手から消す

    フォルダを開いて数えた時と同じ身元かを照らし、違えば何も消さずに ``OSError``（消せなかった
    物として知らせる） ファイルも 1 つずつ数えた時の身元と照らし、違う物は消さない 名前で
    消すと、計画の後に置き場やその中のフォルダを切り替えられた時、切り替えた先の同じ名前の
    控えを消す 切り替えた先の一覧なら一番新しい物として残す控えでも消す（#652 の CodeRabbit の
    講評 世代の入れ替え :func:`trim_backups` と同じ形） 先頭（中身）は消せなければ ``OSError``
    ほかは消せる分だけ消す（:func:`_remove_files` と同じ）
    Windows は消し終えるまでフォルダと上のフォルダの改名を断る手で開く
    照らすのと消すのは 1 つの手で行う 照らしてから名前で消すと、その間に同じ名前へ替えられた
    別の物を消す（#662 :meth:`~sashimono.core.io.folder_pin.Folder.remove_verified`）
    先頭の後のファイルで、替わった物を元の名前へ戻せずに仮のフォルダへ残した時は、その場所を
    ``stranded`` へ足す（先頭なら :class:`LeftInShelterError` のまま上げる 場所は ``filename``）
    前に照らして消す途中で落ちて残った仮のフォルダ（:meth:`Folder.find_leftovers`）の場所も
    消す前に足す（先頭で上げても失わない） ``swept`` に身元がある棚は探し終えたので探さない
    探した棚の身元をそこへ足す（:func:`discard_items` が 1 回の片付けで持ち回る）
    """
    parent = item.paths[0].parent
    with folder_of(parent, steady=True) as held:
        if held.identity() != item.folder:
            raise FolderSwappedError(f"数えた後にフォルダが替わったので消しません: {parent}")
        # 前に照らして消す途中で落ちて残った物があれば、その場所も知らせる（#667）
        if swept is None or item.folder not in swept:
            stranded.extend(held.find_leftovers())
            if swept is not None and item.folder is not None:
                swept.add(item.folder)
        for index, (path, mark) in enumerate(zip(item.paths, item.marks, strict=True)):
            try:
                removed = held.remove_verified(path.name, mark)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if index == 0:
                    raise
                if isinstance(exc, LeftInShelterError):
                    stranded.append(Path(exc.filename))
                continue
            if not removed and index == 0:
                raise OSError(f"数えた後に別の物へ替わったので消しません: {path}")


def _trim_item(label: str, counted: Sequence[_Counted], stamp: float | None = None) -> TrimItem:
    """数えた物（同じフォルダの物）から片付ける物 1 つを作る 身元も消す所まで持たせる"""
    head = counted[0]
    return TrimItem(
        label,
        tuple(found.path for found in counted),
        sum(found.size for found in counted),
        _backup_stamp(head.path) if stamp is None else stamp,
        folder=head.folder,
        marks=tuple(found.mark for found in counted),
    )


# --- 容量の上限 -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TrimItem:
    """容量の上限で片付ける物 1 つ（バックアップ 1 本か、落ちた作業の退避 1 件）"""

    #: 何が消えるのかを本人へ見せる名前
    label: str
    paths: tuple[Path, ...]
    size: int
    #: 古い順に並べる時刻
    stamp: float
    #: 数えた時の、``paths`` が入っているフォルダの身元 ``None`` なら名前で消す
    #: 渡すと消す所（:func:`discard_items`）がフォルダと各ファイル（``marks``）の身元を照らす
    folder: tuple[int, int] | None = None
    #: 数えた時の ``paths`` の各ファイルの印（:meth:`NameStatus.mark`）
    marks: tuple[tuple[int, int, int, int], ...] = ()


def state_usage(root: Path | None = None) -> int:
    """置き場の退避とバックアップが使っている大きさ（バイト）"""
    base = root if root is not None else default_state_root()
    return sum(found.size for found in _owned_files(base))


def plan_trim(
    limit: int,
    root: Path | None = None,
    *,
    already: Iterable[Path] = (),
    spare: Iterable[Path] = (),
) -> list[TrimItem]:
    """容量を ``limit`` バイトに収めるために片付ける物 古い順 収まっていれば空 消しはしない

    ``already`` は同じ確かめで先に消すと決めた物（世代数で詰める控え） その分は使っている
    大きさから引き、候補からも外す 引かないと、世代数で空く分を知らずに余計に挙げる

    消さない物
    - 動いている起動の退避（開いている作業の今の退避）
    - 復元をまだ勧めていない落ちた作業の退避（本人が一度も見ていない）
    - 各プロジェクトのいちばん新しいバックアップ（最後の保存の前の中身 これが無いと
      「さっきの保存で壊した」を戻せない）

    消さない物だけで上限を超えるときは、消せる物を全部挙げて止める 上限を守るために
    大事な物まで消すと、上限を入れた意味が逆になる
    """
    base = root if root is not None else default_state_root()
    gone = {_root_key(path) for path in already}
    # 使っている大きさと消す候補は、同じ 1 回の数えから取る（どちらもリンクを数えない）
    owned = _owned_files(base)
    freed = sum(found.size for found in owned if _root_key(found.path) in gone)
    excess = sum(found.size for found in owned) - freed - limit
    if excess <= 0:
        return []
    candidates: list[TrimItem] = []
    for folder in _backup_folders(base):
        # このプロジェクトのいちばん新しい控えは数から外す 世代数で消える物を除いた後の物
        remaining = [found for found in _shelf_entries(folder) if _root_key(found.path) not in gone]
        label = _backup_label(folder)
        candidates.extend(_trim_item(label, (found,)) for found in remaining[:-1])
    # この起動で初めて勧めた退避（``spare`` 中身の場所）は外す 〔あとで決める〕を選んだ
    # 直後に容量で消すと、「次の起動でまた出る」が守られない
    spared = {_root_key(path) for path in spare}
    sessions = _recovery_entries(base)
    for entry in find_orphans(base):
        if not entry.offered or _root_key(entry.path) in spared:
            continue
        # 退避のファイルも数えた手で見た身元を持たせる（控えと同じ） 退避のフォルダの外の物
        # （数えていない物）は挙げない 退避の名前は起動ごとに違うので、名前で引けば同じ退避の物
        counted = [sessions[path.name] for path in _session_files(entry) if path.name in sessions]
        if not counted:
            continue
        candidates.append(
            _trim_item(f"落ちた作業 {entry.name}", counted, entry.saved_at.timestamp())
        )
    chosen: list[TrimItem] = []
    for item in sorted(candidates, key=lambda item: item.stamp):
        if excess <= 0:
            break
        chosen.append(item)
        excess -= item.size
    return chosen


def trim_state(
    limit: int,
    root: Path | None = None,
    *,
    allowed: Iterable[Path] | None = None,
    failed: list[TrimItem] | None = None,
    spare: Iterable[Path] = (),
    left: list[Path] | None = None,
) -> list[TrimItem]:
    """容量を ``limit`` バイトに収めるよう古い物から片付ける 片付けた物を返す

    ``spare`` はこの起動で初めて勧めた退避の場所（:func:`plan_trim`）

    何を消すかの決まりは :func:`plan_trim` ``allowed`` を渡すと、その中にある物だけを消す
    本人に見せて確かめた一覧を渡す 確かめた後に置き場の中身が変わっても（退避を移した、
    など）、確かめに出していない物は消さない 消せなかった物は飛ばして ``failed`` へ足す
    仮のフォルダに残した物の場所は ``left`` へ足す（:func:`discard_items`）
    """
    items = plan_trim(limit, root, spare=spare)
    if allowed is not None:
        approved = {_root_key(path) for path in allowed}
        items = [item for item in items if all(_root_key(path) in approved for path in item.paths)]
    return discard_items(items, failed=failed, left=left)


def _owned_files(base: Path) -> list[_Counted]:
    """置き場の中で Sashimono が書いた形の物（退避と控え） 容量はこれだけを数える

    本人の物が紛れていても数えない 数えると、その分だけ Sashimono の控えを余計に消す
    リンクも数えない 退避も控えも、消す候補と同じ決まり（フォルダの手で見た普通のファイル
    :func:`_recovery_entries` :func:`_shelf_entries`）で拾う
    """
    owned: list[_Counted] = list(_recovery_entries(base).values())
    for folder in _backup_folders(base):
        owned.extend(_shelf_entries(folder, copying=True))
    return owned


def _backup_stamp(path: Path) -> float:
    """控えを作った時刻 名前の頭から読む

    ファイルの更新時刻は使わない 控えは元の更新時刻を写す（``copystat``）ので、
    「前に保存した時刻」になり、控えを作った順と食い違う
    """
    try:
        return datetime.strptime(path.name[:22], "%Y%m%d-%H%M%S-%f").timestamp()
    except ValueError:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0
