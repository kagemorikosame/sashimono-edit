"""外の AI に使わせてよい場所（#520 #654）

外の AI（MCP・HTTP）が渡した場所と、外の AI が置いたモデルファイルの中身（MTL と絵）を
開いてよいかを、編集の側（:mod:`sashimono.ai.remote`）と描く側
（:mod:`sashimono.engine.shapes3d`）が同じ決まりで決めるための物 PySide6 は import しない

決まり 作品のフォルダ（保存した作品の .sme の隣）の中は使える 外は、素材ライブラリに登録した
フォルダのうち、いちばん深い登録の分類が AI に使わせる物の中だけ 登録は入れ子にできるので、
AI に使わせる分類のフォルダの中に、使わせない分類で登録したフォルダがあれば、その中は使わせない
（AI の道具の印で選ぶ道 ``find_for_ai`` と同じ決まり PR #566 の CodeRabbit の指摘）

描く側は作品の場所と素材ライブラリを知らないので、画面（とコマンドライン）が今の値を返す物を
:func:`set_scope_source` で置く 書き出しの子のプロセスへは親が値を写して渡す
（:class:`~sashimono.engine.encode.export_job.AviUtlRuntime`）
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

__all__ = ["ModelScope", "inside", "scope_now", "set_scope_source"]


def inside(path: Path, root: Path) -> bool:
    """``path`` が ``root`` の中か どちらも解いた（``resolve``）場所で渡す

    区切りごとの名前を大文字と小文字まで同じかで比べる 解いた場所はファイルシステムの本当の
    書き方になるので、大文字と小文字だけ違う書き方の同じフォルダはそろう 大文字と小文字を
    区別するフォルダ（Windows のフォルダごとの設定）の中の ``Foo`` と ``foo`` は別の場所として
    見分ける ``normcase`` でそろえると、別のフォルダを中と見誤る（PR #566 の CodeRabbit の指摘）
    """
    child, parent = path.parts, root.parts
    return len(child) >= len(parent) and tuple(child[: len(parent)]) == tuple(parent)


def _resolved(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class ModelScope:
    """外の AI に使わせてよい場所の写し 値だけを持つ（プロセスをまたいで渡せる）

    ``project_folder`` は作品のフォルダ（保存していなければ ``None``）
    ``folders`` は素材ライブラリの登録（場所, 分類） ``ai_categories`` は AI に使わせる分類
    """

    project_folder: str | None = None
    folders: tuple[tuple[str, str], ...] = ()
    ai_categories: tuple[str, ...] = ()

    @classmethod
    def of(
        cls,
        project_path: Path | None,
        folders: Iterable[tuple[str, str]],
        ai_categories: Iterable[str],
    ) -> ModelScope:
        """作品の場所（.sme）と登録と分類から作る"""
        return cls(
            project_folder=str(project_path.parent) if project_path is not None else None,
            folders=tuple(folders),
            ai_categories=tuple(ai_categories),
        )

    def allows(self, resolved: Path) -> bool:
        """解いた場所 ``resolved`` を外の AI が使ってよいか"""
        if self.project_folder is not None:
            folder = _resolved(Path(self.project_folder))
            if folder is not None and inside(resolved, folder):
                return True
        deepest: tuple[int, str] | None = None
        for registered, category in self.folders:
            root = _resolved(Path(registered))
            if root is None or not inside(resolved, root):
                continue
            depth = len(root.parts)
            if deepest is None or depth > deepest[0]:
                deepest = (depth, category)
        return deepest is not None and deepest[1] in self.ai_categories

    def written_allows(self, path: Path) -> bool:
        """``path`` が、解く前の書き方のままで範囲の中に見えるか（0 の文字・``..``・相対は外）

        解く（``resolve``）と、比べる前に名前の場所へ問い合わせる 範囲を取り消した後の共有の
        フォルダ（UNC）なら、外の機械へつなぐ（#654 の CodeRabbit の講評） 書き方で外と分かる物は
        ここで断り、残った物を解いて :meth:`allows` で決める ここは問い合わせを省くための粗い
        ふるいなので、作品のフォルダか AI に使わせる分類の登録の下に見えれば通す（入れ子の
        使わせない登録は :meth:`allows` が断る） 大文字と小文字は OS の決まり（``normcase``）で
        そろえる 厳しく比べると、書き方だけ違う範囲の中の物まで断る
        """
        if "\x00" in str(path) or not path.is_absolute() or ".." in path.parts:
            return False
        roots = [self.project_folder] if self.project_folder is not None else []
        roots += [place for place, category in self.folders if category in self.ai_categories]
        written = tuple(os.path.normcase(part) for part in path.parts)
        for root in roots:
            # 登録は書いたままの形と解いた形の両方で比べる 外の AI が渡す場所は解いた形のことが多い
            for form in (Path(root), _resolved(Path(root))):
                if form is None:
                    continue
                parts = tuple(os.path.normcase(part) for part in form.parts)
                if len(written) >= len(parts) and written[: len(parts)] == parts:
                    return True
        return False


#: 描く側が使う、今の範囲を返す物 置かれていなければ何も使わせない（外の AI の物は描かない）
_source: Callable[[], ModelScope] | None = None
_lock = threading.Lock()


def set_scope_source(source: Callable[[], ModelScope] | None) -> None:
    """描く側が使う、今の範囲を返す物を置く ``None`` で外す（何も使わせない）"""
    global _source
    with _lock:
        _source = source


def scope_now() -> ModelScope:
    """描く側が使う今の範囲 置かれていなければ空（作品のフォルダも登録も無い 何も使わせない）

    空にするのは、範囲を知らないまま描くと、外の AI が置いたモデルの MTL や絵を、本人が AI に
    使わせていないフォルダからでも開くため 開けない物は灰色と白で描く
    """
    with _lock:
        source = _source
    return source() if source is not None else ModelScope()
