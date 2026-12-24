"""取り消し・やり直しの先を、戻す前に見る（:attr:`Document.undo_target`）

PR #649 の 20 回目のレビュー

AI が欄の Lua を新しく走らせないかを、戻す前に確かめるのに使う 戻した先と食い違うと、
確かめた物と別の作品が画面に出る
"""

from __future__ import annotations

from contextlib import nullcontext

import pytest

from sashimono.core.commands import Author, Document, RenameProject
from sashimono.core.model import Project


def _named(document: Document) -> str:
    return document.project.name


@pytest.mark.parametrize("inside", [False, True])
def test_the_targets_match_what_undo_and_redo_land_on(project: Project, inside: bool) -> None:
    """段の外でも、開いた段の中でも、先に見た作品と取り消し・やり直しの後の作品が同じ

    食い違うと、守りが許した作品と別の作品へ戻り、欄の Lua が確かめずに走る
    """
    document = Document(project)
    document.execute(RenameProject("1"), by=Author.AI)
    with document.checkpoint("指示", by=Author.AI) if inside else nullcontext():
        document.execute(RenameProject("2"), by=Author.AI)
        target = document.undo_target
        assert target is not None
        document.undo()
        assert document.project is target
        ahead = document.redo_target
        assert ahead is not None
        document.redo()
        assert document.project is ahead
        assert _named(document) == "2"


def test_nothing_to_undo_has_no_target(project: Project) -> None:
    """戻す物が無いのに先を返すと、守りが無い段を確かめて断る"""
    document = Document(project)
    assert document.undo_target is None
    assert document.redo_target is None
