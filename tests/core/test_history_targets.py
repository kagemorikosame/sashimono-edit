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


def test_step_watchers_see_each_step_and_who_made_it_but_not_undo(project: Project) -> None:
    """コマンドで変えた段は前後と誰の段かを渡し、取り消し・やり直しでは呼ばない 開き直しは人の段

    取り消しでも呼ぶと、人が履歴から戻した AI の物を、守りが人の段の差として人の物に数える
    （PR #649 の 22 回目のレビュー）
    """
    document = Document(project)
    seen: list[tuple[str, str, Author, bool]] = []
    document.watch_steps(
        lambda before, after, by, replaced: seen.append((before.name, after.name, by, replaced))
    )
    document.execute(RenameProject("人"))
    with document.checkpoint("指示", by=Author.AI):
        document.execute(RenameProject("AI"))
    document.undo()
    document.redo()
    document.reset(project.renamed("開いた"))
    assert seen == [
        (project.name, "人", Author.PERSON, False),
        ("人", "AI", Author.AI, False),
        ("AI", "開いた", Author.PERSON, True),
    ]
