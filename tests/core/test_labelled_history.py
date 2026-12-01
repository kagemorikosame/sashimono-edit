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


def test_discarding_undo_leaves_no_redo(project: Project) -> None:
    """断った手を戻すときにやり直しへ積むと、Ctrl+Y で断った物が戻り、本人が前に戻した物の
    やり直しも段を閉じる所で消える（PR #566 の Codex の指摘）
    """
    document = Document(project)
    document.execute(RenameProject("本人"), by=Author.PERSON)
    document.undo()
    assert document.redo_label == RENAMED
    with document.checkpoint("外", by=Author.EXTERNAL):
        document.execute(RenameProject("断る"))
        with document.discarding():
            document.undo()
        # 段の中が空に戻れば、段の外のやり直し（本人が戻した物）が見える
        assert document.redo_label == RENAMED
    document.redo()
    assert document.project.name == "本人"


def test_discarding_drops_the_redo_that_depends_on_it(project: Project) -> None:
    """捨てた手の後の形を持つ段の中のやり直しを残すと、やり直した所で捨てた手も一緒に戻る
    （PR #566 の CodeRabbit の指摘）
    """
    document = Document(project)
    with document.checkpoint("外", by=Author.EXTERNAL):
        document.execute(RenameProject("A"))
        document.execute(RenameProject("B"))
        document.undo()
        assert document.redo_label == RENAMED
        with document.discarding():
            document.undo()
        assert not document.can_redo
        assert document.project.name == project.name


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
