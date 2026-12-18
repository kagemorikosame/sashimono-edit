"""AI の道具の区分と、取り消せない操作の守り（#350 #341）

道具は次の 3 つのどれかに入る（:attr:`~sashimono.ai.operations.Operation.safety`）
2026-10-14 に利用者が決めたこと（#298 #350 のコメント）をそのまま形にしてある

- 読むだけ 何も変えない 確かめずに通す アプリ自身の設定・ショートカット・画面配置・
  更新・ヘルプは、AI にはこれだけを出す（変えるのは人だけ）
- 取り消せる編集 プロジェクトを ``Command`` で変える 「元に戻す」1 回で戻るので、
  確かめは今までどおり「変更を自動で承認」で省ける
- 取り消せない操作 上書き保存・書き出し・ファイルを開く・素材の削除・外へ送る操作など
  「元に戻す」では戻らないので、「変更を自動で承認」を入れていても**毎回**確かめる
  確かめでは、何をどこへするかを出す（:class:`Consent`）

区分の値（``read_only`` など）は、操作の台帳（#347）にもそのまま載せられる文字にしてある

書ける場所も決まっている（:func:`writable_path`） 今の作品（``.sme``）のフォルダと、
書き出しの窓で前に選んだフォルダだけ それ以外は人がファイルの窓で選ぶ 元の素材は
その中にあっても書かない（#341 元の素材を壊さない）
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from sashimono import native
from sashimono.ai.host import EditorHost, ToolError
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.io.atomic import Expected
from sashimono.core.io.folder_pin import FolderSwappedError, pin_folder

__all__ = [
    "Consent",
    "Safety",
    "check_readable",
    "check_writable",
    "openable_project",
    "pin_holds_the_folder",
    "pinned",
    "pinned_place",
    "readable_output",
    "refuse_where_the_folder_cannot_be_held",
    "writable_path",
    "write_roots",
]


class Safety(StrEnum):
    """道具の区分 確かめの要否がこれで決まる"""

    READ_ONLY = "read_only"
    UNDOABLE = "undoable"
    IRREVERSIBLE = "irreversible"

    @property
    def label(self) -> str:
        """画面と台帳に出す名前"""
        if self is Safety.READ_ONLY:
            return "読むだけ"
        if self is Safety.UNDOABLE:
            return "取り消せる編集"
        return "取り消せない操作"


@dataclass(frozen=True, slots=True)
class Consent:
    """取り消せない操作の前に人へ見せる中身

    道具の名前と引数だけでは、どのファイルが消えるのか・どこへ書くのかが読めない
    押す前に、何を（``action``）どこへ（``target``）するかを言葉で出す

    許した後、実行の直前にもう 1 度作り、丸ごと同じでなければ書かずに断る（#327）
    比べるのは、箱に見せた文と、その文の元になった書く先の身元（:attr:`basis`）
    文は人が読める粗さ（更新時刻は秒まで）なので、同じ秒の中で同じ大きさに書き換えられると
    文だけでは変わって見えない 元の身元（ナノ秒の時刻と番号）まで比べて捕まえる
    見せた物の元にならない揺れる値（今の時刻など）は入れない 入れると、何も変わって
    いないのに毎回断られる
    """

    #: 何をするか 例「プロジェクトを上書き保存します」
    action: str
    #: どこへ・何に 例 書き込むファイルの場所
    target: str
    #: 添える注意 例「同じ名前のファイルがあり、中身を置き換えます」
    detail: str = ""
    #: 箱には出さない ``detail`` の元になった書く先の身元
    #: （:class:`~sashimono.core.io.atomic.Expected`） 比べるときだけ使う 文に出した大きさと
    #: 時刻を、細かいまま照らすため
    basis: Expected | None = None
    #: 箱にだけ出し、AI へ返す文には載せない本人の文（ナレーションの台本 #335）
    #: ``detail`` は許した後に中身が変わったときの断りの文（AI へ返る）に入るので、宣言の外の
    #: 物を入れない 台本のように人が見て判断したい本人の文はここに入れる 照らし合わせには入る
    private: str = ""

    def text(self) -> str:
        """確かめの窓に出す文"""
        lines = [self.action, f"対象: {self.target}"]
        if self.detail:
            lines.append(self.detail)
        if self.private:
            lines.append(self.private)
        return "\n".join(lines)


def write_roots(project_path: Path | None, export_folder: Path | None) -> tuple[Path, ...]:
    """AI が書いてよいフォルダ 作品のフォルダと、書き出しの窓で前に選んだフォルダ

    保存していない作品にはフォルダが無い そのときは書き出しのフォルダだけになる
    """
    roots: list[Path] = []
    if project_path is not None:
        roots.append(project_path.parent)
    if export_folder is not None:
        roots.append(export_folder)
    return tuple(roots)


def writable_path(host: EditorHost, raw: object) -> Path:
    """AI が書こうとしている場所を確かめ、解決した場所を返す 書けなければ断る

    取り消せない道具は、確かめの窓を出す前（:class:`Consent` を作るとき）と、実際に
    書く直前の 2 度ここを通す 窓が出ている間に、フォルダがリンクへ差し替えられても
    書く直前に気付けるように
    """
    project = host.document.project
    return check_writable(
        raw,
        project_path=host.project_path,
        export_folder=host.export_folder,
        protected=(media.path for media in project.media),
    )


@contextlib.contextmanager
def pinned_place(host: EditorHost, approved: str) -> Iterator[Path]:
    """人が許した書く先（``approved`` :attr:`Consent.target`）を確かめ直し、書き終えるまで
    そのフォルダを差し替えさせない

    中で書く 確かめ（:func:`writable_path`）だけでは、確かめてから書くまでの間にフォルダを
    リンクへ差し替えられる隙間が残る（#354 の報告） フォルダを開いたまま持ち
    （:func:`~sashimono.core.io.folder_pin.pin_folder`）、持った後にもう 1 度確かめ、
    書き終えたら差し替えられていないかを照らす

    書く先は許した最終の名前をそのまま運ぶ AI が渡した元の入力から解き直すと、許した後に
    途中のリンクの先を替えられたとき、同じ許したフォルダの中の別の名前（許していない名前）へ
    書きうる（PR #638 の CodeRabbit の指摘） 許した名前を確かめ直して解いた先が、許した名前と
    違えば断る
    """

    def check() -> Path:
        path = writable_path(host, approved)
        if _key(path) != _key(Path(approved)):
            raise ToolError(
                fill_later(
                    "書く場所が許した後に変わりました: {approved} → {path}",
                    approved=approved,
                    path=path,
                )
            )
        return path

    with pinned(check) as path:
        yield path


@contextlib.contextmanager
def pinned(check: Callable[[], Path]) -> Iterator[Path]:
    """:func:`pinned_place` の中身 ``check`` は書ける場所を確かめて返す関数

    書き出しの終わり（編集画面のスレッドの外）からも、確かめた時の値で呼べるように分けてある
    """
    refuse_where_the_folder_cannot_be_held()
    path = check()
    try:
        with pin_folder(path.parent) as folder:
            # 持った後にもう 1 度確かめる 確かめてから持つまでの間に差し替えられていたら、
            # 解決した先が変わるか、持ったフォルダの本当の場所が食い違う
            again = check()
            if _key(again) != _key(path):
                raise ToolError(
                    fill_later(
                        "書く場所が確かめた後に変わりました: {path} → {again}",
                        path=path,
                        again=again,
                    )
                )
            folder.verify()
            yield path
            folder.verify()
    except FolderSwappedError as exc:
        raise ToolError(
            fill_later("書く場所のフォルダが差し替えられたので断りました: {exc}", exc=exc)
        ) from exc


def refuse_where_the_folder_cannot_be_held() -> None:
    """書き終えるまで書く先のフォルダを押さえられない所では、AI の書く道具を断る（#327 #610）

    押さえ方は OS ごとに違う（:mod:`sashimono.core.io.folder_pin`） Windows はフォルダと上の
    フォルダの改名を止め、Linux と macOS は開いたフォルダを基準に書く どちらも効かない所
    （置き換えない改名を持たない古い Linux のカーネル・手段を持たない OS）では、書いている間に
    リンクへ差し替えられると許した範囲の外へ書きうるので、守りを弱めずに断る（本人の決め
    2026-12-16） 確かめの箱を出す前（書く道具の確かめの中身を作る所）と書く直前
    （:func:`pinned`）の両方で断る :func:`writable_path` は場所の決まりだけを見る（試験や、
    書かない確かめからも使えるように）
    """
    if pin_holds_the_folder():
        return
    if native.safe_io_hold_problem() == "kernel":
        reason = tr_later(
            "この Linux のカーネルは、置き換えずに名前を付け替える仕組み（renameat2 3.15 以降）を"
            "持たないので、書き終えるまで書く先のフォルダを押さえられません AI はファイルを"
            "書きません 保存や書き出しは、人が画面から行ってください"
        )
    else:
        reason = tr_later(
            "この OS では、書き終えるまで書く先のフォルダを差し替えさせない守りが効かないので、"
            "AI はファイルを書きません 保存や書き出しは、人が画面から行ってください"
        )
    raise ToolError(reason)


def pin_holds_the_folder() -> bool:
    """書き終えるまで書く先のフォルダを押さえられるか（Windows・Linux・macOS #610）

    試験が押さえられない所の道を通せるよう、関数にしてある
    """
    return native.safe_io_hold_problem() is None


def check_writable(
    raw: object,
    *,
    project_path: Path | None,
    export_folder: Path | None,
    protected: Iterable[Path] = (),
) -> Path:
    """:func:`writable_path` の中身 ホストを持たない試験からも呼べるように分けてある

    断る理由の文面はそのまま AI へ返る 書ける場所を添えて、人に選んでもらう道を示す
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(tr_later("path（書く場所）を文字で渡してください"))
    _refuse_null(raw)
    roots = write_roots(project_path, export_folder)
    if not roots:
        raise ToolError(
            tr_later(
                "AI が書ける場所がありません 作品を一度保存するか、書き出しの窓で書き出し先を"
                "選んでもらうと、そのフォルダへ書けます それ以外の場所は人がファイルの窓で選びます"
            )
        )
    candidate = Path(raw.strip())
    if any(":" in part for part in candidate.parts[1 if candidate.anchor else 0 :]):
        # NTFS の代替データストリーム（名前:流れ） 見た目のファイルは変わらないまま、
        # 書ける場所の中のフォルダやファイルへ別の中身を足せてしまう
        raise ToolError(fill_later("名前に「:」を含む場所には書けません: {raw}", raw=raw))
    if ".." in candidate.parts:
        # 解決すれば中へ戻る道でも断る 意図の読めない道を通すと、確かめの窓に出した
        # 場所と、AI が思っている場所が食い違う
        raise ToolError(
            fill_later(
                "「..」を含む場所には書けません 書く場所をそのまま渡してください: {raw}", raw=raw
            )
        )
    if not candidate.is_absolute():
        if project_path is None:
            raise ToolError(
                tr_later(
                    "作品をまだ保存していないので、相対の場所は使えません "
                    "絶対の場所を渡してください"
                )
            )
        candidate = project_path.parent / candidate
    # リンク（シンボリックリンク・ジャンクション）を辿った先で判定する 辿らずに見ると、
    # 作品のフォルダの中に置いたリンクを通って、外のファイルを上書きできてしまう
    resolved = _resolve(candidate)
    # 根の側も同じく解決の失敗を ToolError にする 根（書き出しのフォルダ）がリンクの輪だと、
    # 渡した場所が正しくても素の RuntimeError が漏れる（#563 の CodeRabbit の指摘）
    allowed = [_resolve(root) for root in roots]
    if not any(_inside(resolved, root) for root in allowed):
        places = " / ".join(str(root) for root in allowed)
        raise ToolError(
            fill_later(
                "{resolved} は AI が書ける場所の外です 書けるのは {places} の中だけです "
                "ほかの場所へは、人がファイルの窓で選んで保存してもらってください",
                resolved=resolved,
                places=places,
            )
        )
    for original in protected:
        if _same(resolved, _resolved_or_as_is(original)) or _same_file(resolved, original):
            # 元の素材は作品の外の物 上書きすると、取り消しても戻らない（#341）
            raise ToolError(
                fill_later("元の素材のファイルには書けません: {resolved}", resolved=resolved)
            )
    if _is_dir(resolved):
        raise ToolError(
            fill_later(
                "フォルダではなくファイルの場所を渡してください: {resolved}", resolved=resolved
            )
        )
    if not _is_dir(resolved.parent):
        # フォルダは作らない 作れるようにすると、書ける場所の中へ AI が好きな形の
        # フォルダを増やせる 人が知らない置き場が残る
        raise ToolError(fill_later("フォルダがありません: {parent}", parent=resolved.parent))
    return resolved


def readable_output(host: EditorHost, raw: object) -> Path:
    """AI が調べたい書き出した動画の場所を確かめ、解決した場所を返す 読めなければ断る（#337）

    読むだけでも、場所は書ける所（作品のフォルダと、書き出しの窓で前に選んだフォルダ）に
    限る 書き出した物はそこにある どこでも読めるようにすると、作品と関係の無い動画の
    中身（長さや音の大きさ）まで AI へ渡ることになる
    """
    return check_readable(raw, project_path=host.project_path, export_folder=host.export_folder)


def check_readable(raw: object, *, project_path: Path | None, export_folder: Path | None) -> Path:
    """:func:`readable_output` の中身 ホストを持たない試験からも呼べるように分けてある"""
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(tr_later("path（調べる動画の場所）を文字で渡してください"))
    _refuse_null(raw)
    roots = write_roots(project_path, export_folder)
    if not roots:
        raise ToolError(
            tr_later(
                "調べられる場所がありません 書き出した動画を調べられるのは、作品のフォルダと"
                "書き出しの窓で選んだフォルダの中だけです path を省くと今のタイムラインを調べます"
            )
        )
    candidate = Path(raw.strip())
    if any(":" in part for part in candidate.parts[1 if candidate.anchor else 0 :]):
        raise ToolError(fill_later("名前に「:」を含む場所は読めません: {raw}", raw=raw))
    if ".." in candidate.parts:
        raise ToolError(
            fill_later("「..」を含む場所は読めません 場所をそのまま渡してください: {raw}", raw=raw)
        )
    if not candidate.is_absolute():
        if project_path is None:
            raise ToolError(
                tr_later(
                    "作品をまだ保存していないので、相対の場所は使えません "
                    "絶対の場所を渡してください"
                )
            )
        candidate = project_path.parent / candidate
    resolved = _resolve(candidate)
    # 根の側も同じく解決の失敗を ToolError にする 根（書き出しのフォルダ）がリンクの輪だと、
    # 渡した場所が正しくても素の RuntimeError が漏れる（#563 の CodeRabbit の指摘）
    allowed = [_resolve(root) for root in roots]
    if not any(_inside(resolved, root) for root in allowed):
        places = " / ".join(str(root) for root in allowed)
        raise ToolError(
            fill_later(
                "{resolved} は調べられる場所の外です 調べられるのは {places} の中だけです",
                resolved=resolved,
                places=places,
            )
        )
    if not _is_file(resolved):
        raise ToolError(fill_later("ファイルがありません: {resolved}", resolved=resolved))
    return resolved


def openable_project(host: EditorHost, raw: object) -> Path:
    """AI が開く作品（``.sme`` #349）の場所を確かめ、解決した場所を返す 開けなければ断る

    開けるのは書ける所と同じ 2 つのフォルダ（作品のフォルダと、書き出しの窓で前に選んだ
    フォルダ）の中だけ（2026-10-20 利用者の決定） どこでも開けると、本人が AI に見せる
    つもりの無い作品の中身（字幕・素材の名前）まで読み込んで外へ送る
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError(tr_later("path（開く作品の場所）を文字で渡してください"))
    _refuse_null(raw)
    roots = write_roots(host.project_path, host.export_folder)
    if not roots:
        raise ToolError(
            tr_later(
                "開ける場所がありません AI が開けるのは、作品のフォルダと書き出しの窓で選んだ"
                "フォルダの中の作品だけです ほかの作品は人が〔開く…〕の窓で開いてください"
            )
        )
    candidate = Path(raw.strip())
    if any(":" in part for part in candidate.parts[1 if candidate.anchor else 0 :]):
        raise ToolError(fill_later("名前に「:」を含む場所は開けません: {raw}", raw=raw))
    if ".." in candidate.parts:
        raise ToolError(
            fill_later("「..」を含む場所は開けません 場所をそのまま渡してください: {raw}", raw=raw)
        )
    if not candidate.is_absolute():
        if host.project_path is None:
            raise ToolError(
                tr_later(
                    "作品をまだ保存していないので、相対の場所は使えません "
                    "絶対の場所を渡してください"
                )
            )
        candidate = host.project_path.parent / candidate
    resolved = _resolve(candidate)
    # 根の側も同じく解決の失敗を ToolError にする 根（書き出しのフォルダ）がリンクの輪だと、
    # 渡した場所が正しくても素の RuntimeError が漏れる（#563 の CodeRabbit の指摘）
    allowed = [_resolve(root) for root in roots]
    if not any(_inside(resolved, root) for root in allowed):
        places = " / ".join(str(root) for root in allowed)
        raise ToolError(
            fill_later(
                "{resolved} は開ける場所の外です 開けるのは {places} の中だけです "
                "ほかの作品は人が〔開く…〕の窓で開いてください",
                resolved=resolved,
                places=places,
            )
        )
    if not _is_file(resolved):
        raise ToolError(fill_later("ファイルがありません: {resolved}", resolved=resolved))
    return resolved


def _refuse_null(raw: str) -> None:
    """NUL の文字を含む場所を断る

    Windows の場所は NUL で終わる Python は版によって、解決で ValueError を出すか、NUL を
    含んだまま返す 含んだまま通すと、確かめを抜けた後の書く所で素の例外になる（#515）
    """
    if "\x00" in raw:
        raise ToolError(tr_later("場所に NUL の文字は使えません 場所をそのまま渡してください"))


def _resolve(candidate: Path) -> Path:
    """リンクを辿った場所 解決できない場所（長すぎるなど）は ToolError で断る

    解決の失敗は版と OS によって OSError か ValueError で来る リンクが輪になっていると、
    Python 3.12 は RuntimeError を出す（#563 の CodeRabbit と Sourcery の指摘） 素のまま漏らすと、
    AI の渡した変な文字 1 つで、断りの文面が AI へ返らない（#515）
    """
    try:
        return candidate.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ToolError(
            fill_later("場所として読めません: {candidate} ({exc})", candidate=candidate, exc=exc)
        ) from exc


def _resolved_or_as_is(path: Path) -> Path:
    """元の素材の場所を解決する 解決できなければそのまま（比べはファイルの ID でも行う）"""
    try:
        return path.resolve()
    except (OSError, ValueError, RuntimeError):
        return path


def _is_dir(path: Path) -> bool:
    """フォルダか 見られない場所（長すぎる名前など）は ToolError で断る

    Linux の Python 3.12 は、解決が通った長すぎる名前でも ``is_dir`` が ENAMETOOLONG を出す
    （#563 の CodeRabbit の指摘） 素のまま漏らすと、断りの文面が AI へ返らない
    """
    try:
        return path.is_dir()
    except (OSError, ValueError) as exc:
        raise ToolError(
            fill_later("場所として読めません: {path} ({exc})", path=path, exc=exc)
        ) from exc


def _is_file(path: Path) -> bool:
    """ファイルか 見られない場所は :func:`_is_dir` と同じく ToolError で断る"""
    try:
        return path.is_file()
    except (OSError, ValueError) as exc:
        raise ToolError(
            fill_later("場所として読めません: {path} ({exc})", path=path, exc=exc)
        ) from exc


def _key(path: Path) -> str:
    """比べ方 Windows では大文字小文字と区切りの違いで別の場所と見なさない"""
    return os.path.normcase(str(path))


def _inside(path: Path, root: Path) -> bool:
    """``root`` の中か 文字の頭だけで比べない（「作品」と「作品2」を同じと見なさない）"""
    path_key, root_key = _key(path), _key(root)
    try:
        common = os.path.commonpath([path_key, root_key])
    except ValueError:
        # ドライブが違う
        return False
    return common == root_key and path_key != root_key


def _same(left: Path, right: Path) -> bool:
    return _key(left) == _key(right)


def _same_file(path: Path, original: Path) -> bool:
    """中身が同じファイルか（ファイルの ID で比べる）

    場所の文字だけで比べると、元の素材へのハードリンクを別のファイルと見なし、
    書くと元の素材の中身を上書きする リンクは :meth:`Path.resolve` でも辿れない
    どちらかがまだ無い（新しく作るファイル・オフラインの素材）なら、同じではない
    """
    try:
        return path.samefile(original)
    except OSError:
        return False
    # Windows の長さの上限を超える場所は ValueError で来る（#515） 同じではないと見なして
    # 通すと、確かめを抜けた後の書く所で素の例外になるので、読めない場所として断る
    # （#563 の Sourcery の指摘）
    except ValueError as exc:
        raise ToolError(
            fill_later("場所として読めません: {path} ({exc})", path=path, exc=exc)
        ) from exc
