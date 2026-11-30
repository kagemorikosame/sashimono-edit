"""段の名前に出し所を付ける（#560 外の AI の編集 :meth:`Document.labelled`）

外の AI から行った編集は、取り消しの名前の頭に、どの接続から来たかを付ける 道具が付ける
名前は道具が決めるので、段を開いた後に名前を替え、段の中の小さな段にも同じ頭を付ける
"""

from __future__ import annotations

from sashimono.core.commands import Author, Document, RenameProject
from sashimono.core.model import Project

#: 名前を変えるコマンドの段の名前
RENAMED = RenameProject("x").label
PREFIX = "〔外の AI codex〕"


def test_steps_inside_get_the_prefix_once(project: Project) -> None:
    """段の中の小さな段に頭が付かないと、道具の途中で画面が読む取り消しのメニューに
    出し所が出ない 2 度付けると「〔外の AI〕〔外の AI〕…」と読めなくなる
    """
    document = Document(project)
    with document.labelled(PREFIX), document.checkpoint("編集", by=Author.AI):
        document.execute(RenameProject("1"))
        assert document.undo_label == PREFIX + RENAMED
        assert document.rename_checkpoint(PREFIX + RENAMED)
    assert document.history_labels == (PREFIX + RENAMED,)
    # 外では頭を付けない
    document.execute(RenameProject("2"))
    assert document.history_labels[-1] == RENAMED


def test_renaming_needs_an_open_outer_step(project: Project) -> None:
    """段を開いていない時やまとめの途中で名前を替えると、関係の無い段の名前が変わる"""
    document = Document(project)
    assert document.rename_checkpoint("x") is False
    with document.checkpoint("外", by=Author.AI):
        with document.checkpoint("中", by=Author.AI):
            assert document.rename_checkpoint("x") is False
        document.execute(RenameProject("1"))
        assert document.rename_checkpoint("替えた")
    assert document.history_labels == ("替えた",)
