r"""CLI の中身（#505）

引数を操作の共通の契約（:mod:`sashimono.ai.contract`）へ渡し、答えを JSON と終了コードに直す

コマンド（作品は ``.sme``）

- ``new 作品.sme`` 空の作品を作る（``--width`` ``--height`` ``--fps``）
- ``info 作品.sme`` 作品の設定・素材・トラックを返す
- ``import 作品.sme ファイル...`` 素材を読み込んでタイムラインの末尾へ置く（``--pool-only``）
- ``run 作品.sme 操作の名前 --args JSON`` 操作を 1 つ動かす（``--args-file`` でファイルから）
- ``save 作品.sme -o 書く先.sme`` 名前を付けて保存する
- ``ops`` 操作の一覧（``--name`` で 1 つの引数のスキーマ）

書くコマンドは、書く先が既にあれば ``--overwrite`` が無い限り断る 上書きしても前の作品は
同じフォルダに ``名前.before-<時刻>.sme`` として残す ``-o`` を省けば読んだ作品へ書く
``--dry-run`` は操作を動かして答えを返すが、何も書かない

結果は標準出力へ JSON の object を 1 つ（UTF-8）出す ``--json-out`` を渡せばファイルにも書く
（窓の exe は端末へ出せないことがあるため）

終了コードは :class:`Exit` 受け口は契約の :class:`~sashimono.ai.contract.Reply` だけを見て直す
受け口ごとに断りの文を作り直すと、同じ断りに受け口ごとに違う文が返り、直し方が読み取れない
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from fractions import Fraction
from pathlib import Path
from typing import Any, NoReturn

from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QGuiApplication

from sashimono.ai.contract import (
    Continue,
    ImageResult,
    Operation,
    Reply,
    Status,
    read_only,
)
from sashimono.ai.host import ToolError
from sashimono.ai.operations import REGISTRY, Pending
from sashimono.cli.host import HeadlessHost, blank_project
from sashimono.core.commands import Author
from sashimono.core.i18n import fill_later
from sashimono.core.io.atomic import (
    KEPT_GENERATIONS,
    Expected,
    TargetChangedError,
    describe_waiting,
    expect_now,
    write_atomic,
)
from sashimono.core.io.bounded import read_bounded
from sashimono.core.io.folder_pin import folder_of, place_text
from sashimono.core.io.locks import HeldLock, hold_new, others_holding
from sashimono.core.io.pre_upgrade import (
    PlacedCopy,
    keep_pre_upgrade_of_approved,
    withdraw_copies,
)
from sashimono.core.io.recovery import project_presence_dir, restore_unplaced, unplaced
from sashimono.core.io.serialize import (
    LEGACY_SUFFIXES,
    SUFFIX,
    ProjectFileError,
    json_text,
    load_project,
    project_version,
    resolve_link,
    save_project,
)
from sashimono.core.relink import missing_media
from sashimono.engine.cache.store import CacheStore
from sashimono.ui.workspace import Preferences

__all__ = [
    "IO_ERROR",
    "Context",
    "Exit",
    "HeadlessInvoke",
    "Outcome",
    "build_parser",
    "execute",
    "gui_application",
    "main",
    "refusal_for",
    "render",
]


class Exit(IntEnum):
    """終了コード 1 は使わない（Python が拾われなかった例外で終わるときの番号 不具合と見分ける）"""

    #: 動いた（書くコマンドは書き終えた）
    OK = 0
    #: 引数の誤り（コマンドの引数・JSON・操作の引数のスキーマ） 何も動いていない
    INVALID = 2
    #: 断った（操作が断った・承認の要る操作・上書き・別の窓で開いている） 何も書いていない
    REFUSED = 3
    #: 知らない操作の名前 何も動いていない
    UNKNOWN = 4
    #: 入出力の失敗（作品を読めない・壊れている・書けない） 元の作品はそのまま
    IO = 5


#: 入出力の失敗の ``status`` 契約の :class:`Status` には無い（CLI が作品を読み書きする所の失敗）
IO_ERROR = "io_error"

_EXIT_OF: dict[str, Exit] = {
    Status.OK: Exit.OK,
    Status.REFUSED: Exit.REFUSED,
    Status.INVALID: Exit.INVALID,
    Status.UNKNOWN: Exit.UNKNOWN,
    IO_ERROR: Exit.IO,
}

#: 画面が無いと動かせない取り消せない操作のうち、CLI の別の道があるもの 断りの文で案内する
_IRREVERSIBLE_HINTS = {
    "save_project": "保存は -o（--output）か save コマンドで行います",
    "save_project_as": "保存は -o（--output）か save コマンドで行います",
    "new_project": "新しい作品は new コマンドで作ります",
    "open_project": "作品はコマンドの引数で渡します",
    "export_video": "動画の書き出しは CLI ではまだできません",
}


def refusal_for(operation: Operation, permitted: frozenset[str] = frozenset()) -> str | None:
    """CLI では人に確かめられないので断る操作なら、その文 動かしてよければ ``None``

    #502 の決め「GUI を使わない場合は承認できない操作を既定で断る」 CLI は打った人の
    コマンドそのものを、取り消せる編集の許可として扱う（画面の「許可」を押したのと同じ）
    取り消せない操作・人に尋ねる操作・アプリの外へ出す操作は、確かめの窓が無いので断る
    ``permitted`` はコマンドが自分で許可を持つ操作（``new`` の new_project） コマンドの名前で
    何をするかが決まっているので、打ったことが確かめの代わりになる
    """
    name = operation.name
    if operation.asks:
        return f"{name}: 人に尋ねる操作は CLI では使えません（答える人がいません）"
    if operation.irreversible and name not in permitted:
        hint = _IRREVERSIBLE_HINTS.get(name, "画面で行ってください")
        return f"{name}: 取り消せない操作は、画面が無く確かめられないので CLI では断ります {hint}"
    if operation.asks_first is not None:
        return (
            f"{name}: 動かす前に人へ尋ねる操作は、尋ねる窓が無いので CLI では断ります"
            " 画面で行ってください"
        )
    if operation.frames_elsewhere:
        return f"{name}: アプリの外へ絵を出す操作は CLI では断ります"
    return None


def finish(result: object) -> object:
    """続き（:class:`Continue`）と待ち（:class:`Pending`）を終わりまで辿る

    画面のブリッジは描き直しのために手を返すが、CLI には返す相手がいないので続けて呼ぶ
    待ちは上限の秒まで待ってから ``then`` を呼ぶ（待ちきれなければ ``then`` が断りを返す）
    """
    while True:
        if isinstance(result, Continue):
            result = result.step()
        elif isinstance(result, Pending):
            result.wait(max(0.0, result.seconds))
            result = result.then()
        else:
            return result


class HeadlessInvoke:
    """契約の :class:`~sashimono.ai.contract.Invoke` の CLI の版

    画面のブリッジ（:class:`~sashimono.ai.bridge.EditorBridge`）は使わない ブリッジが持つのは
    AI の会話の決まり（外へ送る前の同意 #342・使う量の上限 #344・計画の区切り #340・直しの
    回数 #339）と画面のスレッドへの受け渡しで、どれも CLI には相手がいない 結果は打った人の
    標準出力へ返り、Anthropic へは送らない 確かめの要否は :func:`refusal_for` が決める
    """

    def __init__(self, host: HeadlessHost, *, permitted: frozenset[str] = frozenset()) -> None:
        self._host = host
        self._permitted = permitted

    def __call__(self, operation: Operation, arguments: dict[str, Any], /) -> object:
        refusal = refusal_for(operation, self._permitted)
        if refusal is not None:
            raise ToolError(refusal)
        if not operation.irreversible:
            # 道具が物の中に書く作者（メモ #691）も、履歴と同じく打った人にする
            with self._host.document.labelled("", by=Author.PERSON):
                outcome = operation.start(self._host, arguments)
            return finish(outcome)
        # 許しを持つ取り消せない操作 画面と同じく、何をどこへするか（consent）を先に作って
        # 書けない場所ならそこで断らせる 本体には作った中身を渡す（#327 の照らし合わせ）
        describe = operation.consent
        if describe is None:
            raise ToolError(fill_later("{name}: 確かめの中身を作れません", name=operation.name))
        consent = describe(self._host, arguments)
        if operation.approved is not None:
            return finish(operation.approved(self._host, arguments, consent))
        return finish(operation.start(self._host, arguments))


# --- 結果 ---


@dataclass(slots=True)
class Outcome:
    """1 回のコマンドの結果 :meth:`as_json` を標準出力へ出す"""

    status: str
    command: str
    value: object = None
    message: str = ""
    operation: str | None = None
    project: dict[str, object] | None = None
    dry_run: bool = False

    @property
    def exit(self) -> Exit:
        return _EXIT_OF[self.status]

    def as_json(self) -> dict[str, object]:
        data: dict[str, object] = {"status": self.status, "command": self.command}
        if self.operation is not None:
            data["operation"] = self.operation
        data["value"] = self.value
        data["message"] = self.message
        if self.project is not None:
            data["project"] = self.project
        data["dry_run"] = self.dry_run
        return data


class UsageError(Exception):
    """コマンドの引数の誤り 何も動かしていない"""


class InputError(Exception):
    """作品を読めない・書けない 元の作品は無傷のまま"""


class RefusalError(Exception):
    """CLI が書く前に断った（上書き・別の窓で開いている・書く先が変わった）"""


def _jsonable(value: object) -> object:
    """操作の結果に混ざる JSON にできない値 画面の AI の道具も同じ値を文字で送っている"""
    if isinstance(value, ImageResult):
        # 絵を描く操作は CLI では断るので、ここへ来るのは描かずに返す道具だけ 中身は出さない
        return {"image": "png", "bytes": len(value.png), "caption": value.caption}
    if isinstance(value, Path | Fraction):
        return str(value)
    if isinstance(value, set | frozenset | tuple):
        return list(value)
    raise TypeError(f"JSON にできない値: {type(value).__name__}")


def render(outcome: Outcome) -> str:
    return json_text(outcome.as_json(), indent=2, default=_jsonable) + "\n"


@dataclass(frozen=True, slots=True)
class ResultFile:
    """``--json-out`` の書き先 コマンドを動かす前に、作品と重ならないことと上書きを確かめた物"""

    path: Path
    #: 前からある物を置き換えてよいか（``--json-overwrite``） 偽なら新しい名前にだけ書く
    replace: bool


def _plan_result(options: argparse.Namespace) -> ResultFile | None:
    """``--json-out`` を確かめる 見る所で起きた入出力の失敗は 5 で返し、コマンドは動かさない

    拾わないと、権限の無いフォルダを渡しただけで終了コード 1（不具合）で落ちる
    （PR #565 の CodeRabbit の指摘）
    """
    try:
        return _plan_result_checked(options)
    except (UsageError, RefusalError):
        raise
    except OSError as exc:
        raise InputError(f"結果の書き先を確かめられません: {options.json_out} ({exc})") from exc


def _plan_result_checked(options: argparse.Namespace) -> ResultFile | None:
    """``--json-out`` を動かす前に確かめる 作品と同じ場所・前からあるファイルは断る

    確かめずに最後に書くと、``--json-out 作品.sme info 作品.sme`` で作品が結果の JSON に
    置き換わる 上書きの断りも控えも通らない（PR #565 の Codex と CodeRabbit の指摘）
    """
    raw = options.json_out
    if raw is None:
        return None
    path = Path(raw).absolute()
    if path.suffix.lower() in (SUFFIX, *LEGACY_SUFFIXES):
        raise UsageError(f"結果の JSON を作品の名前（{path.suffix}）では書きません: {path}")
    projects = [getattr(options, key, None) for key in ("project", "path", "output")]
    if any(entry is not None and _same_place(path, Path(entry)) for entry in projects):
        raise UsageError(f"結果の JSON を作品と同じ場所へは書きません: {path}")
    if path.is_dir():
        raise UsageError(f"結果の書き先がフォルダです: {path}")
    exists = expect_now(path).identity is not None
    if exists and not options.json_overwrite:
        raise RefusalError(
            f"結果の書き先がもうあるので書きません: {path}"
            " 置き換えるなら --json-overwrite を付けます"
        )
    return ResultFile(path, replace=exists)


def _same_place(first: Path, second: Path) -> bool:
    """同じ場所か 大文字と小文字・相対の書き方・リンクの違いで別物と見ない"""
    try:
        return os.path.normcase(resolve_link(first)) == os.path.normcase(resolve_link(second))
    except OSError:
        return os.path.normcase(first.absolute()) == os.path.normcase(second.absolute())


def _emit(outcome: Outcome, result: ResultFile | None) -> Exit:
    text = render(outcome)
    stream = sys.stdout
    # 窓の exe を端末から起こすと標準出力が無い（None） そのときは --json-out だけが届く
    if stream is not None:
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            # 端末の文字コード（日本語の Windows は cp932）に任せない 読む側が UTF-8 で読めるように
            stream.flush()
            buffer.write(text.encode("utf-8"))
            buffer.flush()
        else:
            stream.write(text)
            stream.flush()
    if result is not None:
        try:
            # 置き換えを許していなければ、確かめた後に現れた同じ名前も潰さない（新しく付ける）
            expect = None if result.replace else Expected(None)
            write_atomic(result.path, text, expect=expect)
        except OSError as exc:
            if sys.stderr is not None:
                print(f"結果を書けませんでした: {result.path} ({exc})", file=sys.stderr)
            return Exit.IO
    return outcome.exit


# --- 書く先 ---


@dataclass(slots=True)
class _Target:
    """書く先 書くかどうかを決める前に、上書きと錠を確かめた物"""

    path: Path
    #: 確かめたときの身元 書く所で照らし、その間に変わっていれば書かずに断る
    expect: Expected
    lock: HeldLock | None = None
    written: bool = False
    kept: Path | None = None
    #: 書いたときの片付けの様子（片付けられずに残る前の作品 :func:`describe_waiting`）
    tidied: Expected | None = None
    #: 置けたが、名前をフォルダごと書き切れなかった理由 無ければ空
    unsynced: str = ""
    #: 書いたときに置いた（または使い回した）前の版で開ける写し 無ければ ``None``
    copy: Path | None = None


def _plan_target(raw: Path, *, overwrite: bool, dry_run: bool) -> _Target:
    """書く先を確かめる 見る所で起きた入出力の失敗（権限の無いフォルダなど）は 5 で返す

    拾わないと、作品に何も書いていないのに終了コード 1（不具合）で落ちる
    """
    try:
        return _plan_target_checked(raw, overwrite=overwrite, dry_run=dry_run)
    except (UsageError, RefusalError, InputError):
        raise
    except OSError as exc:
        raise InputError(f"書く先を確かめられません: {raw} ({exc})") from exc


def _plan_target_checked(raw: Path, *, overwrite: bool, dry_run: bool) -> _Target:
    path = Path(raw).absolute()
    if path.suffix.lower() != SUFFIX:
        raise UsageError(f"作品は {SUFFIX} の名前で書きます: {path}")
    if path.is_dir():
        raise UsageError(f"書く先がフォルダです: {path}")
    # 書く先が前の保存の途中で止まって空なら、先に戻す 戻さずに書くと、新しい作品として
    # 書いてしまい、退けた前の作品が名前の無いまま残る 試し（--dry-run）は名前を変えず、
    # 戻したときと同じに、前の作品がある物として上書きかを決める
    if dry_run:
        if unplaced(path) is not None and not overwrite:
            raise RefusalError(
                f"書く先に、前の保存の途中で退けた作品が残っています: {path}"
                " 上書きするなら --overwrite を付けます（試しなので名前は戻していません）"
            )
    else:
        restore_unplaced(path)
    # 身元を先に覚え、その身元で上書きかを決める 有るかを見てから覚えると、その間に置かれた
    # 作品を許していない上書きで退ける（PR #565 の CodeRabbit の指摘） リンクは辿らずに
    # 見るので、行き先の無いリンクも「有る」として --overwrite が要る（書くとリンクごと替わる）
    expect = expect_now(path)
    if expect.identity is not None and not overwrite:
        raise RefusalError(
            f"書く先がもうあるので上書きしません: {path}"
            " 上書きするなら --overwrite を付けます（前の作品は同じフォルダに残します）"
        )
    folder = project_presence_dir(path)
    if others_holding(folder):
        # 画面の〔名前を付けて保存〕は尋ねるが、CLI は尋ねられない 両方で保存すると
        # 後から保存した方だけが残るので、閉じてもらうか別の名前にしてもらう
        raise RefusalError(
            f"{path.name} は Sashimono の窓で開いています 窓を閉じるか、-o で別の名前にします"
        )
    # 覚えた後に別の物が書けば、書く所で照らして断る
    target = _Target(path, expect)
    if not dry_run:
        try:
            target.lock = hold_new(folder)
        except OSError as exc:
            raise InputError(f"作品の錠を置けません: {folder} ({exc})") from exc
        # 錠を取った後にもう一度、相手の錠を見る 見てから取るまでの間に、同じ作品へ書く別の
        # CLI や窓が錠を取っていれば、どちらも先の見る所を通り抜けて同じ作品を書く 取った後に
        # 見れば、取り終えた両方が互いの錠を見るので、少なくとも片方は断る（PR #646 の
        # CodeRabbit の指摘）
        # 見る所で断っても、見られずに例外になっても、自分の錠を放してから上げる ここで上げると
        # 呼ぶ側は錠を受け取らず（_holding へ渡らない）、錠は自分では消えないので、同じプロセスの
        # 次の実行が残った自分の錠で断られる 正常に戻る時だけ、放すのを _holding へ任せる
        try:
            others = others_holding(folder, mine=target.lock.path)
        except BaseException:
            target.lock.release()
            target.lock = None
            raise
        if others:
            target.lock.release()
            target.lock = None
            raise RefusalError(
                f"{path.name} は Sashimono の窓かほかの CLI が開いています"
                " 閉じるのを待つか、-o で別の名前にします"
            )
    return target


def _copy_now(copy: Path | None) -> Path | None:
    """前の版で開ける写し ``copy`` が今あればその場所 無ければ ``None``（フォルダの手から見る）"""
    if copy is None:
        return None
    try:
        with folder_of(copy.parent) as folder:
            folder.stat(copy.name)
    except OSError:
        return None
    return copy


def _copy_left(copy: Path | None) -> str:
    """本体の保存が断られた時に、前の版で開ける写しの場所を添える文 無ければ空

    写しは片付けずに残し、場所を知らせる（画面と AI の保存と同じ PR #638 の CodeRabbit の指摘）
    黙ると、断られるたびに人の知らない写しが隣に増えたように見え、どれが前の版で開ける物かも
    分からない 知らせるのは今ある物だけ（書く先のフォルダの手から見る）
    """
    found = _copy_now(copy)
    return "" if found is None else f" 前の版で開ける写しは {found} にある"


def _left_in_shelter(left: list[Path]) -> str:
    """写しを取り消す間に名前が替わり、替わった物を元の名前へ戻せずに残した場所を添える文"""
    places = "、".join(place_text(path) for path in left)
    return (
        f" 前の版で開ける写しを取り消す間に名前が別の物へ替わり、元の名前へ戻せなかった物を"
        f" {places} に残した"
    )


def _not_the_copy(copy: Path) -> str:
    """写しを取り消す間に、写しの名前へ別の物が置かれていた時に添える文

    名前だけを書く（画面と同じ） 取り消す間に親のフォルダを改名されると、覚えた道は古い道になり、
    無い場所を書く（#667 の 9 回目の講評）
    """
    return (
        f" 前の版で開ける写しの名前 {copy.name} には取り消す間に別の物が置かれたので、写しではない"
    )


def _leftovers(found: list[Path]) -> str:
    """前に照らして消す途中で落ちて残った物の場所を添える文 無ければ空"""
    if not found:
        return ""
    places = "、".join(place_text(path) for path in found)
    return f" 前に取り消す途中で残った物が {places} にある"


def _write(host: HeadlessHost, target: _Target) -> None:
    """画面の保存と同じ書き方（書いてから名前を付ける）で書く 前の作品は横に残す"""
    # 許した時のフォルダの身元も渡す 身元だけで作り直すと、読んだ後に親の行き先を替えられた時、
    # 前の版で開ける写しを許していないフォルダへ置く（#652 の CodeRabbit の講評）
    expect = Expected(target.expect.identity, keep=KEPT_GENERATIONS, folder=target.expect.folder)
    # この保存で新しく作った写し 本体の確かめで断ったら取り消す
    made: list[PlacedCopy] = []
    # 書く版より古い形式の作品を上書きするときは、前の版で開ける写しを本体を置く前に取る
    # （画面と AI の保存と同じ） 取れなければ書かない 書いた後に取って失敗を黙ると、前の版へ
    # 戻した人が開ける写しの無いまま上書きを済ませる 書く版で比べるので、11 の作品に風景を
    # 足して 12 で書くときも取る（#595）
    try:
        copy = keep_pre_upgrade_of_approved(
            target.path, expect, writing=project_version(host.document.project), made=made
        )
    except TargetChangedError as exc:
        raise RefusalError(f"読んだ後に書く先が変わったので書きませんでした: {exc}") from exc
    except OSError as exc:
        raise InputError(
            f"前の版で開ける写しを作れないので上書きしませんでした: {target.path} ({exc})"
            " -o で別の名前に書けます"
        ) from exc
    try:
        save_project(host.document.project, target.path, expect=expect)
    except TargetChangedError as exc:
        # 本体の確かめで断った 新しく作った写しは取り消す 残すと、許した後に替わった書く先や
        # フォルダの隣に前の版の中身が残る（#652 の CodeRabbit の講評 前は写しを作らずに断って
        # いた） 使い回した写しと、消せなかった写しは残し、今ある物の場所を知らせる
        # 取り消す間に名前が替わって戻せなかった物は、残した場所を知らせ、元の名前の物を写しと
        # して案内しない（#667 の CodeRabbit の指摘）
        # 前に落ちて残った物は今回の写しと分けて知らせる 混ぜると、今回の写しを消せずに元の
        # 名前へ残した時も写しの案内が消える（2 回目の講評）
        # 取り消した写しの名前と、照らすと写しと違う物があった名前は、そこに今ある物を写しとして
        # 案内しない 名前があるかだけで案内すると、替わった別の物を写しと言う（3 回目の講評）
        left: list[Path] = []
        leftovers: list[Path] = []
        occupied: list[Path] = []
        failures: list[tuple[Path, str]] = []
        gone = withdraw_copies(made, left, leftovers, occupied, failures)
        if left:
            note = _left_in_shelter(left)
        elif copy is not None and copy in occupied:
            note = _not_the_copy(copy)
        elif copy is not None and copy in gone:
            note = ""
        else:
            note = _copy_left(copy)
        # 取り消せなかった写しも名前だけを書く（画面と同じ 親の改名で古い道を書かない）
        note += "".join(f" 写し {path.name} を取り消せなかった（{why}）" for path, why in failures)
        note += _leftovers(leftovers)
        raise RefusalError(f"読んだ後に書く先が変わったので書きませんでした: {exc}{note}") from exc
    except OSError as exc:
        raise InputError(f"保存できませんでした: {target.path} ({exc}){_copy_left(copy)}") from exc
    target.tidied = expect
    target.copy = copy
    # 置けたがフォルダを書き切れなかった 置き換えは済んでいるので成功として返し、知らせに書く
    # 失敗にすると、同じ指示をやり直した時に、もう編集した作品を読んで同じ編集を重ねる
    # （#666 の CodeRabbit）
    if expect.unsynced:
        target.unsynced = str(expect.unsynced[0])
    if expect.kept:
        target.kept = expect.kept[-1]
    target.written = True
    host.mark_saved(target.path)


@contextlib.contextmanager
def _holding(target: _Target | None) -> Iterator[None]:
    try:
        yield
    finally:
        if target is not None and target.lock is not None:
            target.lock.release()


def _project_note(
    source: Path | None, target: _Target | None, *, changed: bool
) -> dict[str, object]:
    """書いた所の知らせ ``changed`` はコマンドが作品を変えたか（書いた後も真のまま）"""
    return {
        "input": str(source) if source is not None else None,
        "output": str(target.path) if target is not None else None,
        "written": bool(target is not None and target.written),
        "kept": str(target.kept) if target is not None and target.kept is not None else None,
        # 片付けられずに世代の数を超えて残る前の作品 黙ると、保存のたびに溜まり続ける
        "kept_waiting": (
            describe_waiting(target.tidied) if target is not None and target.tidied else ""
        ),
        # 前の版で開ける写しの場所 `.sme.bak` に別の中身があれば `pre-upgrade-<時刻>-<連番>` の
        # 名前へ置くので、知らせないと人は古い `.bak` を今回の写しと取り違える（#652 の
        # CodeRabbit の指摘） 知らせるのは今ある物だけ
        "pre_upgrade_copy": (
            str(found) if target is not None and (found := _copy_now(target.copy)) else None
        ),
        "changed": changed,
        # 置いたが、名前を書き切れたかを確かめられなかった（電源断で名前ごと消えうる） 書いた
        # 作品は置いてあるので、同じ指示をやり直さずに、置き場の様子を確かめてもらう
        "unsynced": target.unsynced if target is not None else "",
    }


# --- コマンド ---


@dataclass(slots=True)
class Context:
    """コマンドが共に使う物 試験は一時の控えの置き場を渡す"""

    preferences: Preferences = field(default_factory=Preferences)
    cache: CacheStore | None = None

    def host(
        self, path: Path, *, dry_run: bool = False, allow_field_lua: bool = False
    ) -> HeadlessHost:
        """作品を読む ``dry_run`` なら、退けた作品を戻さずにそちらから読む（名前を変えない）

        ``allow_field_lua`` は ``--allow-field-lua``（欄の Lua の本文を置くのを許す #594）
        """
        source = Path(path).absolute()
        # 前の保存（画面か CLI）が途中で止まって元の名前が空なら、退けた名前から戻してから読む
        # 戻さないと入出力の失敗（5）になり、作品が消えたように見える（PR #565）
        try:
            if dry_run:
                read_from = unplaced(source) or source
            else:
                restore_unplaced(source)
                read_from = source
        except OSError as exc:
            raise InputError(f"作品を確かめられません: {source} ({exc})") from exc
        try:
            project = load_project(read_from, relative_first=self.preferences.media_relative_first)
        except ProjectFileError as exc:
            raise InputError(str(exc)) from exc
        return HeadlessHost(
            project,
            path=source,
            preferences=self.preferences,
            cache=self.cache,
            allow_field_lua=allow_field_lua,
        )


def _never_invoked(operation: Operation, arguments: dict[str, Any], /) -> object:
    """知らない名前の呼び出しにだけ渡す口 契約は知らない名前では口を呼ばない"""
    del arguments
    raise AssertionError(f"知らない名前のはずの操作が呼ばれました: {operation.name}")


def _from_reply(reply: Reply, command: str, operation: str | None = None) -> Outcome:
    return Outcome(
        str(reply.status), command, value=reply.value, message=reply.message, operation=operation
    )


def _edit(
    options: argparse.Namespace,
    context: Context,
    command: str,
    name: str,
    arguments: object,
) -> Outcome:
    """作品を読み、操作を 1 つ動かし、変わっていれば書く ``import`` と ``run`` が通る所"""
    operation = REGISTRY.find(name)
    if operation is None:
        # 知らない名前は作品を読む前に返す 文は契約が作る（受け口ごとに文を変えない）
        return _from_reply(REGISTRY.call(name, arguments, _never_invoked), command, name)
    refusal = refusal_for(operation)
    if refusal is not None:
        # 断ると決まった操作のために作品を読んだり上書きを確かめたりしない
        return Outcome(str(Status.REFUSED), command, message=refusal, operation=name)
    source = Path(options.project).absolute()
    output = Path(options.output) if options.output is not None else source
    # 書きうる操作だけ、動かす前に上書きと錠を確かめる 動かした後に断ると、長い解析が無駄になる
    target = (
        _plan_target(output, overwrite=options.overwrite, dry_run=options.dry_run)
        if operation.writes
        else None
    )
    with _holding(target):
        host = context.host(
            source,
            dry_run=options.dry_run,
            allow_field_lua=getattr(options, "allow_field_lua", False),
        )
        reply = REGISTRY.call(name, arguments, HeadlessInvoke(host))
        outcome = _from_reply(reply, command, name)
        changed = host.is_modified
        if reply.ok and target is not None and changed and not options.dry_run:
            _write(host, target)
        outcome.project = _project_note(source, target, changed=changed)
    outcome.dry_run = options.dry_run
    return outcome


def _new(options: argparse.Namespace, context: Context) -> Outcome:
    arguments: dict[str, object] = {}
    if options.width is not None or options.height is not None:
        # 片方だけは操作が断る（width と height は一緒に） 渡されたまま渡して同じ文で断らせる
        if options.width is not None:
            arguments["width"] = options.width
        if options.height is not None:
            arguments["height"] = options.height
    if options.fps is not None:
        arguments["frame_rate"] = options.fps
    target = _plan_target(Path(options.path), overwrite=options.overwrite, dry_run=options.dry_run)
    with _holding(target):
        host = HeadlessHost(
            blank_project(context.preferences), preferences=context.preferences, cache=context.cache
        )
        reply = REGISTRY.call(
            "new_project", arguments, HeadlessInvoke(host, permitted=frozenset({"new_project"}))
        )
        outcome = _from_reply(reply, "new")
        if reply.ok:
            value = dict(reply.value) if isinstance(reply.value, dict) else {}
            # AI の指示の決まり（この指示の中では編集しない）の知らせは CLI には当たらない
            value.pop("note", None)
            outcome.value = value
            if not options.dry_run:
                # 作ったばかりで「変えた」印は無いが、作ること自体が頼まれた書き込み
                _write(host, target)
        outcome.project = _project_note(None, target, changed=reply.ok)
    outcome.dry_run = options.dry_run
    return outcome


def _info(options: argparse.Namespace, context: Context) -> Outcome:
    source = Path(options.project).absolute()
    host = context.host(source)
    invoke = HeadlessInvoke(host)
    value: dict[str, object] = {}
    # 画面の AI が読むのと同じ読み取りの操作を通す CLI だけの読み方を作ると、AI と CLI で
    # 同じ作品の答えが食い違う
    for key, name in (
        ("project", "get_project"),
        ("media", "list_media"),
        ("tracks", "list_tracks"),
    ):
        reply = REGISTRY.call(name, {}, invoke, exposed=read_only)
        if not reply.ok:
            return _from_reply(reply, "info", name)
        value[key] = reply.value
    value["missing_media"] = [str(media.id) for media in missing_media(host.document.project)]
    outcome = Outcome(str(Status.OK), "info", value=value)
    outcome.project = _project_note(source, None, changed=False)
    return outcome


def _import(options: argparse.Namespace, context: Context) -> Outcome:
    # 場所は今いるフォルダから数えて決める 作品のフォルダから数えると、打った人の思う物と違う
    paths = [str(Path(entry).absolute()) for entry in options.files]
    arguments: dict[str, object] = {"paths": paths}
    if options.pool_only:
        arguments["pool_only"] = True
    return _edit(options, context, "import", "import_media", arguments)


#: 操作の引数のファイルの大きさの上限 操作の引数は数 KB に収まる 上限が無いと、取り違えた
#: 大きなファイル（動画など）をまるごと読んでから JSON でないと断ることになる
ARGUMENTS_SIZE_LIMIT = 1 << 20


def _read_arguments(path: Path) -> str:
    """``--args-file`` を読む 上限を超えた物と UTF-8 でない物は引数の誤りとして断る"""
    try:
        with path.open("rb") as reader:
            raw = read_bounded(reader, ARGUMENTS_SIZE_LIMIT)
    except OSError as exc:
        raise InputError(f"引数のファイルを読めません: {path} ({exc})") from exc
    if len(raw) > ARGUMENTS_SIZE_LIMIT:
        raise UsageError(
            f"引数のファイルが大きすぎます（{ARGUMENTS_SIZE_LIMIT >> 10} KB まで）: {path}"
        )
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UsageError(f"引数のファイルは UTF-8 で書きます: {path}") from exc


def _run(options: argparse.Namespace, context: Context) -> Outcome:
    if options.args is not None and options.args_file is not None:
        raise UsageError("--args と --args-file はどちらか 1 つだけ渡します")
    text = options.args
    if options.args_file is not None:
        text = _read_arguments(Path(options.args_file))
    try:
        arguments = json.loads(text) if text is not None else {}
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError のほか、4300 桁を超える数（ValueError）と深すぎる入れ子（RecursionError）
        # も来る（#515） 拾わないと、引数の誤りが終了コード 1（不具合）に見える
        raise UsageError(f"--args は JSON の object で渡します: {type(exc).__name__}") from exc
    # object でない物も契約に渡す 契約が「名前と値の組で渡してください」と同じ文で断る
    return _edit(options, context, "run", options.operation, arguments)


def _save(options: argparse.Namespace, context: Context) -> Outcome:
    source = Path(options.project).absolute()
    target = _plan_target(
        Path(options.output), overwrite=options.overwrite, dry_run=options.dry_run
    )
    with _holding(target):
        host = context.host(source, dry_run=options.dry_run)
        if not options.dry_run:
            _write(host, target)
        outcome = Outcome(str(Status.OK), "save", value={"path": str(target.path)})
        outcome.project = _project_note(source, target, changed=False)
    outcome.dry_run = options.dry_run
    return outcome


def _ops(options: argparse.Namespace, context: Context) -> Outcome:
    del context
    rows: list[dict[str, object]] = []
    for spec in REGISTRY.specs():
        if options.name is not None and spec.name != options.name:
            continue
        operation = REGISTRY.find(spec.name)
        refused = operation is not None and refusal_for(operation) is not None
        row = spec.as_json()
        if options.name is None:
            # 一覧ではスキーマを省く 157 本分を並べると読めない 1 本を見るときだけ出す
            row.pop("input_schema", None)
        row["cli"] = "refused" if refused else "allowed"
        rows.append(row)
    if options.name is not None and not rows:
        return Outcome(
            str(Status.UNKNOWN), "ops", message=f"そんな操作はありません: {options.name}"
        )
    return Outcome(str(Status.OK), "ops", value=rows)


# --- 引数 ---


class _Parser(argparse.ArgumentParser):
    """誤りを JSON の結果で返すため、終わらせずに投げる（argparse は文を出して 2 で終わる）"""

    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def _add_write_options(parser: argparse.ArgumentParser, *, output: bool) -> None:
    if output:
        parser.add_argument(
            "-o", "--output", type=Path, help="書く先の .sme（省けば読んだ作品へ書く）"
        )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="書く先がもうあれば上書きする（前の作品は同じフォルダに残す）",
    )
    parser.add_argument("--dry-run", action="store_true", help="動かして答えを返すが、何も書かない")


def _add_field_lua_option(parser: argparse.ArgumentParser) -> None:
    # 既定で止め、付けたときだけ通す 人が打つ事も多いが、引数の JSON や読み込む .aup2 に
    # 紛れた本文は打った人にも見えにくい 画面の設定と分けるのは、CLI は 1 回ごとに決めるため
    parser.add_argument(
        "--allow-field-lua",
        action="store_true",
        help=(
            "作品の欄の Lua（lua_script）の本文を置く・書き換えるのを許す（置いた本文は記録に残す）"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="sashimono-cli",
        description="画面を出さずに Sashimono Edit の作品を作り、編集する 結果は JSON で出す",
    )
    parser.add_argument("--json-out", type=Path, help="結果の JSON をこのファイルにも書く")
    parser.add_argument(
        "--json-overwrite",
        action="store_true",
        help="--json-out の書き先がもうあれば置き換える（作品の場所へは書かない）",
    )
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    new = commands.add_parser("new", help="空の作品を作る")
    new.add_argument("path", type=Path, help="作る .sme")
    new.add_argument("--width", type=int, help="横の画素（--height と一緒に）")
    new.add_argument("--height", type=int, help="縦の画素（--width と一緒に）")
    new.add_argument("--fps", help="フレームレート（30・29.97・30000/1001 など）")
    _add_write_options(new, output=False)
    new.set_defaults(handler=_new)

    info = commands.add_parser("info", help="作品の設定・素材・トラックを返す")
    info.add_argument("project", type=Path)
    info.set_defaults(handler=_info)

    imported = commands.add_parser("import", help="素材を読み込んでタイムラインの末尾へ置く")
    imported.add_argument("project", type=Path)
    imported.add_argument("files", type=Path, nargs="+", help="読み込むファイル")
    imported.add_argument("--pool-only", action="store_true", help="素材一覧へ入れるだけで置かない")
    _add_write_options(imported, output=True)
    _add_field_lua_option(imported)
    imported.set_defaults(handler=_import)

    run = commands.add_parser("run", help="操作を 1 つ動かす（ops で一覧）")
    run.add_argument("project", type=Path)
    run.add_argument("operation", help="操作の名前（jet_cut など）")
    run.add_argument("--args", help='操作の引数の JSON（{"media_id": "..."} など）')
    run.add_argument("--args-file", type=Path, help="操作の引数の JSON を書いたファイル")
    _add_write_options(run, output=True)
    _add_field_lua_option(run)
    run.set_defaults(handler=_run)

    save = commands.add_parser("save", help="名前を付けて保存する")
    save.add_argument("project", type=Path)
    save.add_argument("-o", "--output", type=Path, required=True, help="書く先の .sme")
    save.add_argument("--overwrite", action="store_true", help="書く先がもうあれば上書きする")
    save.add_argument("--dry-run", action="store_true", help="確かめるだけで書かない")
    save.set_defaults(handler=_save)

    ops = commands.add_parser("ops", help="操作の一覧")
    ops.add_argument("--name", help="1 つの操作の引数のスキーマを見る")
    ops.set_defaults(handler=_ops)
    return parser


#: コマンドの名前 引数を読めなかったときも、結果の ``command`` に書けるように
COMMANDS = ("new", "info", "import", "run", "save", "ops")


def _command_of(argv: Sequence[str]) -> str:
    return next((entry for entry in argv if entry in COMMANDS), "")


def execute(
    argv: Sequence[str], context: Context | None = None
) -> tuple[Outcome, ResultFile | None]:
    """引数を読んでコマンドを 1 つ動かす 出すのは呼んだ側（試験は出さずに結果を見る）"""
    context = context if context is not None else Context()
    try:
        options = build_parser().parse_args(list(argv))
    except UsageError as exc:
        return Outcome(str(Status.INVALID), _command_of(argv), message=str(exc)), None
    handler: Callable[[argparse.Namespace, Context], Outcome] = options.handler
    command: str = options.command
    dry_run = bool(getattr(options, "dry_run", False))
    operation: str | None = getattr(options, "operation", None)
    result: ResultFile | None = None
    try:
        # 結果の書き先はコマンドを動かす前に確かめる 動かした後に断ると、作品は書いたのに結果が
        # どこにも残らない 断ったときは結果の書き先へは書かない（標準出力にだけ出す）
        result = _plan_result(options)
        if command != "ops":
            gui_application()
        outcome = handler(options, context)
    except UsageError as exc:
        outcome = Outcome(str(Status.INVALID), command, message=str(exc))
    except RefusalError as exc:
        outcome = Outcome(str(Status.REFUSED), command, message=str(exc))
    except InputError as exc:
        outcome = Outcome(IO_ERROR, command, message=str(exc))
    else:
        return outcome, result
    outcome.operation = operation
    outcome.dry_run = dry_run
    return outcome, result


@functools.cache
def gui_application() -> QCoreApplication:
    """文字を測る操作のために Qt の GUI の土台（:class:`QGuiApplication`）を 1 つ作って持つ

    字幕やテロップの幅を測る所（``engine/glyphs.py`` の ``QFontMetricsF`` ``QRawFont``）は、
    土台が無いと例外ではなくプロセスごと落ちる（0xC0000409 で終わり、結果の JSON も出ない）
    窓は出さない 土台の種類は画面と同じ（Windows の物）にする ``offscreen`` にすると字の
    数え方が画面と違いうる 持ち続けるのは、捨てると測る途中で土台が消えるため
    既にある（試験・画面の中から呼ぶ）ならそれを使う
    画面の無い Linux（サーバー・CI）だけは ``offscreen`` にする（:func:`_needs_offscreen`）
    """
    existing = QCoreApplication.instance()
    if existing is not None:
        return existing
    arguments = ["sashimono-cli"]
    if _needs_offscreen():
        arguments += ["-platform", "offscreen"]
    return QGuiApplication(arguments)


def _needs_offscreen() -> bool:
    """画面の土台をつなげない Linux か

    Linux の Qt の既定（xcb）は X の画面へつなげないと、例外ではなくプロセスごと止まる
    画面の無いサーバーや CI で CLI と HTTP の API の受け口が 1 つも動かなかった（#609）
    使う人が土台を決めている（``QT_QPA_PLATFORM``）ときはそれに従う
    """
    if not sys.platform.startswith("linux") or os.environ.get("QT_QPA_PLATFORM"):
        return False
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def main(argv: Sequence[str] | None = None) -> int:
    """CLI を 1 回走らせる 不具合の例外は包まずに上げる（終了コード 1 と標準エラーの跡）

    包むと、落ちるべき不具合が「断られた」に見える（契約の :func:`~sashimono.ai.contract.run`
    と同じ決まり）
    """
    outcome, result = execute(sys.argv[1:] if argv is None else argv)
    return int(_emit(outcome, result))
