"""AI の道具は作品の欄の Lua（lua_script）の本文を置けない（#594 PR #649 の 17 回目のレビュー）

欄の Lua は合成した画面の画素を読めるコード AI に作品の編集を許しただけで本文を書いて
置けると、映像を AI へ送るのを許していない人の所でも、別の素材の画素を使う処理を入れられる
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sashimono.ai.field_lua import field_lua_records, field_lua_sources, record_field_lua
from sashimono.ai.host import ToolError
from sashimono.ai.operations import find_operation
from sashimono.core.commands import AddEffect
from sashimono.core.model import Clip, Project
from sashimono.effects import registry
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND
from tests.ai.conftest import FakeHost

#: 画面の画素を読む欄の Lua
_READER = 'local c = obj.getpixel(0, 0, "frm")\nobj.ox = c'


def run(host: FakeHost, tool: str, /, **arguments: Any) -> Any:
    operation = find_operation(tool)
    assert operation is not None
    return operation(host, arguments)


def _clip(project: Project) -> Clip:
    return project.timeline.tracks[0].clips[0]


def test_ai_cannot_add_a_field_lua_with_a_body(host: FakeHost) -> None:
    """add_effect で本文付きの欄の Lua を置こうとすると断り、作品は変えない

    断らないと、映像を送らない人の所でも AI が画面の画素を読むコードを作品に入れられた
    """
    clip = str(_clip(host.document.project).id)
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER})
    assert not field_lua_sources(host.document.project)


def test_ai_cannot_write_a_body_into_an_empty_field_lua(host: FakeHost) -> None:
    """空の欄の Lua は置けるが、set_param で本文を書き込むのは断る 置き方で漏らさない"""
    clip = str(_clip(host.document.project).id)
    added = run(host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND)
    with pytest.raises(ToolError, match="lua_script"):
        run(
            host,
            "set_param",
            clip_id=clip,
            effect_id=added["effect_id"],
            name="source",
            value=_READER,
        )
    assert not field_lua_sources(host.document.project)


def test_ai_can_copy_a_body_the_person_placed(host: FakeHost) -> None:
    """人が置いた本文の欄の Lua は、AI がクリップごと写しても切り替えてもよい

    人が書いた本文まで断ると、欄の Lua を持つ作品で AI の編集が何もできなくなる
    """
    project = host.document.project
    clip = _clip(project)
    effect = registry.require(SCRIPT_CONTROL_KIND).create(source=_READER)
    host.document.execute(AddEffect(clip.id, effect))
    run(host, "duplicate_clips", clip_ids=[str(clip.id)], at_frame=400)
    run(host, "set_effect_enabled", clip_id=str(clip.id), effect_id=str(effect.id), enabled=False)
    assert field_lua_sources(host.document.project) == {_READER}


def test_the_refusal_tells_how_to_allow_it(host: FakeHost) -> None:
    """断りの文に設定の項目の名前を書く 書かないと、AI に Lua を書かせたい人が許し方を探せない"""
    clip = str(_clip(host.document.project).id)
    with pytest.raises(ToolError, match="AI が作品の欄の Lua を書くのを許す"):
        run(host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER})
    assert not field_lua_records()


def test_when_allowed_the_ai_places_a_body_and_it_is_recorded(host: FakeHost) -> None:
    """設定で許した受け口では置ける 置いた本文と書き換えた本文は記録に残る

    置けないと AI に Lua を任せたい人が使えず、記録が無いと誰が本文を書いたかを後で追えない
    """
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    added = run(
        host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER}
    )
    rewritten = _READER + "\nobj.oy = 1"
    run(
        host,
        "set_param",
        clip_id=clip,
        effect_id=added["effect_id"],
        name="source",
        value=rewritten,
    )
    assert field_lua_sources(host.document.project) == {rewritten}
    records = field_lua_records()
    assert [[body["text"] for body in entry["bodies"]] for entry in records] == [
        [_READER],
        [rewritten],
    ]
    assert all(entry["at"] and entry["label"] for entry in records)


def test_copying_a_body_is_not_recorded(host: FakeHost) -> None:
    """許したときも、作品に既にある本文を写すだけなら記録に足さない 足すと記録が写しで埋まる"""
    host.field_lua = True
    clip = _clip(host.document.project)
    host.document.execute(
        AddEffect(clip.id, registry.require(SCRIPT_CONTROL_KIND).create(source=_READER))
    )
    run(host, "duplicate_clips", clip_ids=[str(clip.id)], at_frame=400)
    assert not field_lua_records()


def test_a_record_that_cannot_be_written_does_not_stop_the_edit(
    host: FakeHost, tmp_path: Path
) -> None:
    """記録を書けなくても編集は通す 当てた後に止めると、変わった作品を道具が失敗と返す"""
    blocked = tmp_path / "置けない"
    blocked.write_text("ファイル", encoding="utf-8")
    assert record_field_lua("ラベル", [_READER], path=blocked / "記録.json") is False
