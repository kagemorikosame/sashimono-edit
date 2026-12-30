"""AI の道具は作品の欄の Lua（lua_script）の本文を置けない（#594 PR #649 の 17 回目のレビュー）

欄の Lua は合成した画面の画素を読めるコード AI に作品の編集を許しただけで本文を書いて
置けると、映像を AI へ送るのを許していない人の所でも、別の素材の画素を使う処理を入れられる
"""

from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from sashimono.ai import field_lua
from sashimono.ai.field_lua import field_lua_records, field_lua_sources
from sashimono.ai.host import ToolError
from sashimono.ai.operations import find_operation
from sashimono.core.commands import (
    AddClip,
    AddEffect,
    AddMedia,
    AddScene,
    AddTrack,
    Author,
    InScene,
    MoveClip,
    RemoveClip,
    RenameProject,
    SetEffectEnabled,
)
from sashimono.core.model import (
    GROUP_AS_ONE,
    GROUP_KIND,
    GROUP_LAYERS,
    Clip,
    Effect,
    EffectId,
    GeneratedSource,
    MediaItem,
    Project,
    Scene,
    SubtitleOrigin,
    Timeline,
    Track,
    TrackKind,
)
from sashimono.core.relink import RelinkMedia
from sashimono.effects import registry
from sashimono.effects.script_control import SCRIPT_CONTROL_KIND
from sashimono.effects.sources import CAMERA
from sashimono.effects.space import CUBE
from tests.ai.conftest import FakeHost
from tests.conftest import make_clip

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


def _placed(host: FakeHost, *, enabled: bool = True) -> tuple[Clip, Effect]:
    """人が設定パネルで置いた欄の Lua（AI の道具を通さずに当てる）"""
    clip = _clip(host.document.project)
    effect = replace(registry.require(SCRIPT_CONTROL_KIND).create(source=_READER), enabled=enabled)
    host.document.execute(AddEffect(clip.id, effect))
    return clip, effect


def test_ai_can_move_trim_split_and_turn_off_a_body_the_person_placed(host: FakeHost) -> None:
    """人が置いた欄の Lua を、同じクリップのまま動かす・長さを変える・割る・切るのは通す

    断ると、欄の Lua を持つ作品で AI のカットや並べ替えが何もできなくなる 走る相手は変わらない
    """
    clip, effect = _placed(host)
    run(host, "move_clip", clip_id=str(clip.id), timeline_start=30)
    run(host, "trim_clip", clip_id=str(clip.id), tail_delta=-30)
    run(host, "split_clip", clip_id=str(clip.id), frame=120)
    run(host, "set_effect_enabled", clip_id=str(clip.id), effect_id=str(effect.id), enabled=False)
    assert field_lua_sources(host.document.project) == {_READER}
    assert len(host.document.project.timeline.tracks[0].clips) == 2
    assert not field_lua_records()


def test_ai_cannot_run_a_person_s_body_on_another_clip(host: FakeHost) -> None:
    """人が置いた本文でも、写したクリップで走らせるのは断る（PR #649 の 18 回目のレビュー）

    通すと、本文を書けない AI でも、人の本文を別の素材の上へ写して別の画素を読ませられる
    """
    clip, _ = _placed(host)
    before = host.document.project
    with pytest.raises(ToolError, match="別のクリップへ写す"):
        run(host, "duplicate_clips", clip_ids=[str(clip.id)], at_frame=400)
    run(host, "copy_clips", clip_ids=[str(clip.id)])
    with pytest.raises(ToolError, match="別のクリップへ写す"):
        run(host, "paste_clips", at_frame=400)
    assert host.document.project is before


def test_ai_cannot_turn_on_a_field_lua_that_was_off(host: FakeHost) -> None:
    """人が切っておいた欄の Lua を AI が入れるのは断る 入れると、人が止めた本文が走り出す"""
    clip, effect = _placed(host, enabled=False)
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(
            host, "set_effect_enabled", clip_id=str(clip.id), effect_id=str(effect.id), enabled=True
        )
    (kept,) = host.document.project.timeline.tracks[0].clips[0].effects
    assert kept.enabled is False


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


def test_when_allowed_a_copied_body_is_recorded(host: FakeHost) -> None:
    """許したときは写して走らせるのも通し、記録に残す

    残さないと、写した本文がどこで走るかを後で追えない
    """
    host.field_lua = True
    clip, _ = _placed(host)
    run(host, "move_clip", clip_id=str(clip.id), timeline_start=30)
    assert not field_lua_records()
    run(host, "duplicate_clips", clip_ids=[str(clip.id)], at_frame=400)
    (entry,) = field_lua_records()
    assert [body["text"] for body in entry["bodies"]] == [_READER]


def test_a_record_that_cannot_be_written_does_not_stop_the_edit(
    host: FakeHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """記録を書けなくても編集は通す 当てた後に止めると、変わった作品を道具が失敗と返す"""
    blocked = tmp_path / "置けない"
    blocked.write_text("ファイル", encoding="utf-8")
    monkeypatch.setattr(field_lua, "_record_path", lambda: blocked / "記録.json")
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    run(host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER})
    assert field_lua_sources(host.document.project) == {_READER}


def test_a_deeply_nested_record_is_read_as_empty(host: FakeHost) -> None:
    """深すぎる入れ子の記録は空として読み、編集は通す

    RecursionError を漏らすと、ファイルが残る間は本文を置くたびに道具が失敗を返す
    """
    path = field_lua._record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"entries": ' + "[" * 100_000 + "]" * 100_000 + "}", encoding="utf-8")
    assert field_lua_records() == []
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    run(host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER})
    (entry,) = field_lua_records()
    assert [body["text"] for body in entry["bodies"]] == [_READER]


def test_ai_cannot_turn_on_a_disabled_clip_with_a_field_lua(host: FakeHost) -> None:
    """無効のクリップを AI が有効に戻すのは断る（PR #649 の 19 回目のレビュー）

    描く側は無効のクリップを描かないので、有効に戻すと人が止めた欄の Lua が走り出す
    """
    clip, _ = _placed(host)
    run(host, "set_clip_property", clip_id=str(clip.id), name="enabled", value=False)
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(host, "set_clip_property", clip_id=str(clip.id), name="enabled", value=True)
    assert host.document.project.timeline.tracks[0].clips[0].enabled is False


def test_ai_cannot_unmute_a_track_with_a_field_lua(host: FakeHost) -> None:
    """映らないトラック（ミュート）を AI が映すのは断る 描く側はミュートのトラックを描かない"""
    _placed(host)
    track = str(host.document.project.timeline.tracks[0].id)
    run(host, "set_track_state", track_id=track, muted=True)
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(host, "set_track_state", track_id=track, muted=False)
    assert host.document.project.timeline.tracks[0].muted is True


def test_ai_cannot_insert_paste_a_copy_into_the_place_it_came_from(host: FakeHost) -> None:
    """挿入貼り付けで元の置き場に入った写しも、新しく走る所として断る

    置き場に収まるかで割った片を見分けると、元を押し出して空いた所へ写しを置くだけで、
    同じ本文が別の物の上で走る
    """
    clip, _ = _placed(host)
    before = host.document.project
    run(host, "copy_clips", clip_ids=[str(clip.id)])
    with pytest.raises(ToolError, match="別のクリップへ写す"):
        run(host, "paste_clips", at_frame=0, insert=True)
    assert host.document.project is before


def test_ai_can_insert_a_plain_clip_into_a_clip_with_a_field_lua(host: FakeHost) -> None:
    """欄の Lua を足さない挿入で、欄付きのクリップを割って後ろを動かすのは通す

    後ろの片は割る命令が作った片なので、元の終わりを越えて動いても割った元と同じに数える
    断ると、欄の Lua を持つ作品で挿入の編集が何もできなくなる
    """
    clip = _clip(host.document.project)
    run(host, "copy_clips", clip_ids=[str(clip.id)])
    _placed(host)
    run(host, "paste_clips", at_frame=150, insert=True)
    clips = host.document.project.timeline.tracks[0].clips
    assert len(clips) == 3
    assert clips[-1].timeline_end > 300
    assert field_lua_sources(host.document.project) == {_READER}
    assert not field_lua_records()


def test_splitting_a_subtitle_with_a_field_lua_passes(host: FakeHost) -> None:
    """欄の Lua を付けた焼き込みの字幕があっても、AI が字幕を割る（split_subtitle）のは通す

    字幕を割るのはよく使う道具で、断ると欄付きの字幕を持つ作品で字幕の直しが止まる
    割るのは素材の起こしの行で、焼き込んだクリップは増えないので走る所も増えない
    """
    media = host.document.project.media[0]
    transcript = media.transcript_for(None)
    assert transcript is not None
    segment = transcript.segments[1]
    text = Clip(
        timeline_start=120,
        duration=60,
        source=GeneratedSource(kind="text", params={"text": segment.text}),
        effects=(registry.require(SCRIPT_CONTROL_KIND).create(source=_READER),),
        subtitle_origin=SubtitleOrigin(
            media_id=media.id, stream=media.transcript_stream(None), segment_id=segment.id
        ),
    )
    track = Track(kind=TrackKind.VIDEO, name="字幕")
    host.document.execute(AddTrack(track))
    host.document.execute(AddClip(track.id, text))
    result = run(
        host,
        "split_subtitle",
        media_id=str(media.id),
        segment_id=str(segment.id),
        at_seconds=5,
    )
    assert len(result["segment_ids"]) == 2
    assert field_lua_sources(host.document.project) == {_READER}
    assert not field_lua_records()


def test_ai_cannot_place_a_scene_with_a_field_lua(host: FakeHost) -> None:
    """欄の Lua を持つ場面を、新しくシーンのクリップとして置くのは断り、設定で許せる事を案内する

    置くと、場面の中の欄の Lua が置いた所の別の素材の上で新しく走る
    """
    lua = registry.require(SCRIPT_CONTROL_KIND).create(source=_READER)
    inner = Track(
        kind=TrackKind.VIDEO,
        name="V1",
        clips=(
            Clip(
                timeline_start=0,
                duration=60,
                source=GeneratedSource(kind="text", params={"text": "場面"}),
                effects=(lua,),
            ),
        ),
    )
    rate = host.document.project.rate
    scene = Scene(name="場面", timeline=Timeline(rate=rate, tracks=(inner,)))
    host.document.execute(AddScene(scene))
    before = host.document.project
    with pytest.raises(ToolError, match="AI が作品の欄の Lua を書くのを許す"):
        run(host, "place_scene", scene_id=str(scene.id), at_frame=400)
    assert host.document.project is before


# --- 描く側と同じ 1 つの数え方（PR #649 の 20 回目のレビュー） ---


def _lua() -> Effect:
    return registry.require(SCRIPT_CONTROL_KIND).create(source=_READER)


def _text_clip(start: int = 0, **changes: Any) -> Clip:
    clip = Clip(
        timeline_start=start,
        duration=60,
        source=GeneratedSource(kind="text", params={"text": "場面"}),
    )
    return replace(clip, **changes)


def test_unmuting_a_track_whose_own_list_has_a_field_lua_passes(host: FakeHost) -> None:
    """トラックの列の欄の Lua は描く側が走らせないので、そのトラックのミュートを外すのは通す

    数えると、走る所の増えない編集を断り、許した所では要らない記録が残る
    """
    track = Track(kind=TrackKind.VIDEO, name="V2", effects=(_lua(),), muted=True)
    host.document.execute(AddTrack(track))
    run(host, "set_track_state", track_id=str(track.id), muted=False)
    assert host.document.project.timeline.tracks[-1].muted is False
    assert not field_lua_records()


def test_unmuting_a_plain_clip_with_an_after_list_field_lua_passes(host: FakeHost) -> None:
    """後の場面の列は場面切り替えのクリップだけが描く 普通のクリップの後の列の欄の Lua を数えない"""
    track = Track(
        kind=TrackKind.VIDEO,
        name="V2",
        clips=(_text_clip(after_effects=(_lua(),)),),
        muted=True,
    )
    host.document.execute(AddTrack(track))
    run(host, "set_track_state", track_id=str(track.id), muted=False)
    assert not field_lua_records()


def test_ai_cannot_add_a_second_copy_of_a_body_to_the_same_list(host: FakeHost) -> None:
    """同じクリップの同じ列に同じ本文の欄をもう 1 つ足すのも断る

    描く側は列を順に走らせるので、2 つ目は前の段で変わった絵と値の上でもう 1 度走る
    本文と走る所の集合で比べると、増えた事が見えない
    """
    clip, _ = _placed(host)
    with pytest.raises(ToolError, match="lua_script"):
        run(
            host,
            "add_effect",
            clip_id=str(clip.id),
            kind=SCRIPT_CONTROL_KIND,
            params={"source": _READER},
        )
    assert len(host.document.project.timeline.tracks[0].clips[0].effects) == 1


def test_ai_cannot_turn_on_a_second_copy_in_the_same_list(host: FakeHost) -> None:
    """同じ列で、同じ本文の欄が 1 つ走っている所へ、切ってある 2 つ目を入れるのも断る"""
    clip, _ = _placed(host)
    second = replace(_lua(), enabled=False)
    host.document.execute(AddEffect(clip.id, second))
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(
            host, "set_effect_enabled", clip_id=str(clip.id), effect_id=str(second.id), enabled=True
        )


def test_ai_can_undo_its_own_turning_off_of_a_person_s_field_lua(host: FakeHost) -> None:
    """AI が人の欄の Lua を切った段を、AI の取り消しで戻すのは通す（人が置いた物へ戻すだけ）

    断ると、許していない受け口で AI が自分の手を戻せず、人の欄の Lua が切れたまま残る
    """
    clip, effect = _placed(host)
    run(host, "set_effect_enabled", clip_id=str(clip.id), effect_id=str(effect.id), enabled=False)
    run(host, "undo")
    (kept,) = host.document.project.timeline.tracks[0].clips[0].effects
    assert kept.enabled is True
    assert not field_lua_records()


def test_ai_can_undo_its_own_removal_of_a_clip_with_a_person_s_field_lua(host: FakeHost) -> None:
    """AI が人の欄の Lua を持つクリップを消した段を、AI の取り消しで戻すのは通す

    断ると、消したクリップを AI が戻せず、人が置いた欄の Lua ごと作品から消えたままになる
    """
    clip, _ = _placed(host)
    run(host, "delete_clip", clip_id=str(clip.id))
    assert not field_lua_sources(host.document.project)
    run(host, "undo")
    assert field_lua_sources(host.document.project) == {_READER}
    assert not field_lua_records()


def test_ai_cannot_redo_a_body_it_placed_while_allowed_once_the_allowance_is_off(
    host: FakeHost,
) -> None:
    """許していた時に AI が置いた本文を、許しを切った後の AI のやり直しで戻すのは断る

    人が置いた事の無い本文なので、通すと許しを切った後でも、段を辿るだけで AI の書いた
    コードが再び走る
    """
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    run(host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER})
    run(host, "undo")
    host.field_lua = False
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "redo")
    assert not field_lua_sources(host.document.project)


def test_ai_cannot_undo_back_to_a_body_it_placed_while_allowed(host: FakeHost) -> None:
    """許していた時に AI が置いて、許しを切った後に AI が切った本文を、取り消しで入れ直すのは断る

    取り消しの先は AI の段の後の作品で、人が置いた走る所ではない
    """
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    added = run(
        host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER}
    )
    host.field_lua = False
    run(host, "set_effect_enabled", clip_id=clip, effect_id=added["effect_id"], enabled=False)
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(host, "undo")
    (kept,) = host.document.project.timeline.tracks[0].clips[0].effects
    assert kept.enabled is False


def test_a_body_the_person_placed_between_ai_steps_counts_as_the_person_s(
    host: FakeHost,
) -> None:
    """AI の段の間に人が置いた欄の Lua も人の物に数える 消した段の取り消しを通す

    守りが最初に見た作品だけを人の物にすると、途中で人が置いた物を AI が消した手を戻せない
    """
    clip = _clip(host.document.project)
    run(host, "move_clip", clip_id=str(clip.id), timeline_start=30)
    _placed(host)
    run(host, "delete_clip", clip_id=str(clip.id))
    run(host, "undo")
    assert field_lua_sources(host.document.project) == {_READER}


def test_going_back_to_an_ai_made_project_does_not_make_its_body_the_person_s(
    host: FakeHost,
) -> None:
    """断られた指示が段ごと戻って、許して AI が置いた後の作品へ戻っても、本文は人の物に数えない

    守りを通らずに作品が変わると人の編集と見るので、AI が作った作品へ戻っただけで人の物に
    数えると、許しを切った後でも AI が切って取り消すだけで AI の書いた本文を入れ直せる
    """
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    added = run(
        host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER}
    )
    host.field_lua = False
    effect = added["effect_id"]
    with pytest.raises(RuntimeError), host.document.checkpoint("指示", by=Author.AI):
        run(host, "set_effect_enabled", clip_id=clip, effect_id=effect, enabled=False)
        raise RuntimeError
    run(host, "set_effect_enabled", clip_id=clip, effect_id=effect, enabled=False)
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(host, "undo")


def test_a_person_s_unrelated_edit_does_not_make_an_ai_body_the_person_s(
    host: FakeHost,
) -> None:
    """人が作品の名前を変えただけでは、前に許して AI が置いた本文を人の物に数えない

    作品が変わった事だけで中の物をすべて人の物にすると、許しを切った後でも AI が欄を切って
    取り消すだけで、AI の書いた本文を入れ直せた（PR #649 の 21 回目のレビュー）
    """
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    added = run(
        host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER}
    )
    host.document.execute(RenameProject("名前を変えた"))
    host.field_lua = False
    run(host, "set_effect_enabled", clip_id=clip, effect_id=added["effect_id"], enabled=False)
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(host, "undo")


def test_ai_can_undo_its_removal_of_a_field_lua_the_person_turned_on(host: FakeHost) -> None:
    """人が入れた欄の Lua（本文は前に許して AI が置いた物）を AI が消した段は、取り消しで戻せる

    人の段が増やした走る所の本文を人の物に入れないと、戻る本文を新しい本文と見て断った
    （PR #649 の 22 回目のレビュー）
    """
    host.field_lua = True
    clip = _clip(host.document.project)
    added = run(
        host,
        "add_effect",
        clip_id=str(clip.id),
        kind=SCRIPT_CONTROL_KIND,
        params={"source": _READER},
    )
    run(
        host,
        "set_effect_enabled",
        clip_id=str(clip.id),
        effect_id=added["effect_id"],
        enabled=False,
    )
    host.field_lua = False
    host.document.execute(SetEffectEnabled(clip.id, EffectId(added["effect_id"]), True))
    run(host, "delete_clip", clip_id=str(clip.id))
    run(host, "undo")
    assert field_lua_sources(host.document.project) == {_READER}


def test_a_person_s_undo_back_to_an_ai_body_is_not_the_person_s_after_another_edit(
    host: FakeHost,
) -> None:
    """人が履歴から AI の欄の Lua を戻した後に別の編集をしても、戻した欄は人の物に数えない

    前に見た作品と比べると、戻した後の人の別の編集でまとめて人の物になり、許しを切った後でも
    AI が欄を切って取り消すだけで入れ直せた（PR #649 の 22 回目のレビュー）
    """
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    added = run(
        host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND, params={"source": _READER}
    )
    effect = added["effect_id"]
    run(host, "set_effect_enabled", clip_id=clip, effect_id=effect, enabled=False)
    host.field_lua = False
    host.document.undo()
    host.document.execute(RenameProject("名前を変えた"))
    run(host, "set_effect_enabled", clip_id=clip, effect_id=effect, enabled=False)
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(host, "undo")


def test_ai_can_redo_its_own_split_of_a_clip_with_a_field_lua(host: FakeHost) -> None:
    """AI が割った段を取り消してやり直すのは通す 片は割った元と同じに数える

    割った片を覚えないと、やり直した片が新しい ID の写しに見え、割る手を戻して進められない
    """
    clip, _ = _placed(host)
    run(host, "split_clip", clip_id=str(clip.id), frame=120)
    run(host, "undo")
    run(host, "redo")
    assert len(host.document.project.timeline.tracks[0].clips) == 2
    assert not field_lua_records()


def _chain(rate: Any, depth: int, fan: int) -> tuple[list[Scene], Scene]:
    """``depth`` 段の場面の連なり 各段は次の段の場面を ``fan`` 本置く 末端に欄の Lua"""
    last = Scene(
        name="末端",
        timeline=Timeline(
            rate=rate,
            tracks=(Track(kind=TrackKind.VIDEO, clips=(_text_clip(effects=(_lua(),)),)),),
        ),
    )
    scenes = [last]
    for level in range(depth - 1):
        child = scenes[-1]
        # 置く場面はどれも同じ時刻に重ねる 置いたクリップが描く場面の時刻（頭出しと速さを通した
        # 区間）に掛かる物だけが走るので、ずらして並べると次の段では 1 本しか描かれない
        placed = tuple(
            Track(
                kind=TrackKind.VIDEO,
                clips=(Clip(timeline_start=0, duration=10, scene_id=child.id),),
            )
            for _ in range(fan)
        )
        scenes.append(Scene(name=f"段 {level}", timeline=Timeline(rate=rate, tracks=placed)))
    return scenes, last


def _place_top(host: FakeHost, scenes: list[Scene]) -> Clip:
    """連なりのいちばん上の場面を本編へ置く（人の手で）"""
    for scene in scenes:
        host.document.execute(AddScene(scene))
    placed = Clip(timeline_start=0, duration=10, scene_id=scenes[-1].id)
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="置く", clips=(placed,))))
    return placed


def _slide(host: FakeHost, clip: Clip, frames: int) -> None:
    """置いたクリップの頭出しを ``frames`` コマ後ろへ替える（AI の道具で）"""
    rate = host.document.project.rate
    run(
        host,
        "set_clip_property",
        clip_id=str(clip.id),
        name="source_in",
        value=float(frames * rate.frame_duration),
    )


def test_a_placement_reaching_a_field_lua_as_deep_as_the_renderer_is_refused(
    host: FakeHost,
) -> None:
    """置いた所から 8 段目の場面の欄の Lua まで、置き方を替えるのを断る 9 段目は描く側が
    描かないので通す

    深さを 1 段浅く止めると、描く側が走らせる 8 段目の欄の Lua の走る時刻を AI が替えられる
    深さで止めないと、描かれない所のために置き方の手直しまで断る
    """
    rate = host.document.project.rate
    scenes, _ = _chain(rate, 8, 1)
    placed = _place_top(host, scenes)
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        _slide(host, placed, 1)
    assert host.document.project is before


def test_a_placement_whose_field_lua_is_past_the_depth_limit_passes(host: FakeHost) -> None:
    """9 段目の場面の欄の Lua は描く側が走らせないので、置き方を替えても通す"""
    rate = host.document.project.rate
    scenes, _ = _chain(rate, 9, 1)
    placed = _place_top(host, scenes)
    _slide(host, placed, 1)
    assert not field_lua_records()


def test_a_reused_scene_is_not_expanded_per_path(host: FakeHost) -> None:
    """同じ場面を何度も置いても、置いた道ごとに中を見直さず、場面と段ごとに 1 度だけ見る

    道ごとに展開すると、10 本ずつ 8 段置いただけで 1 億回中を見て、AI の編集が止まる
    """
    import time

    rate = host.document.project.rate
    scenes, _ = _chain(rate, 8, 10)
    placed = _place_top(host, scenes)
    began = time.perf_counter()
    with pytest.raises(ToolError, match="lua_script"):
        _slide(host, placed, 1)
    assert time.perf_counter() - began < 1.0


def _group(*, as_one: bool, effects: tuple[Effect, ...] = ()) -> Clip:
    """手前の 1 本のトラックを受け持つグループ制御"""
    return Clip(
        timeline_start=0,
        duration=60,
        source=GeneratedSource(kind=GROUP_KIND, params={GROUP_LAYERS: 1, GROUP_AS_ONE: as_one}),
        effects=effects,
    )


def test_ai_cannot_show_a_clip_under_a_per_clip_group_with_a_field_lua(host: FakeHost) -> None:
    """1 本ずつに掛けるグループ制御の欄の Lua は、受け持つクリップ 1 本ずつの上で走る
    その下のトラックのミュートを外すのも、新しく走る所として断る

    グループ制御の列を 1 度と数えると、受け持つ物を足すだけで人の本文を別の素材の上で走らせられる
    """
    group = Track(kind=TrackKind.VIDEO, name="G", clips=(_group(as_one=False, effects=(_lua(),)),))
    below = Track(kind=TrackKind.VIDEO, name="V3", clips=(_text_clip(),), muted=True)
    host.document.execute(AddTrack(group))
    host.document.execute(AddTrack(below))
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "set_track_state", track_id=str(below.id), muted=False)
    assert host.document.project.timeline.tracks[-1].muted is True


@pytest.mark.parametrize("filmed", [True, False])
def test_a_solid_group_runs_its_field_lua_on_what_it_takes(host: FakeHost, filmed: bool) -> None:
    """立方体を積んだまとめるグループ制御は、カメラ制御が撮る時だけ手前の物を集める

    集めないのに集めると数えると、欄の Lua の走らないミュートの切り替えまで断る 集めるのに
    数えないと、人の本文を別の素材の上で走らせられる
    """
    if filmed:
        host.document.execute(
            AddTrack(
                Track(
                    kind=TrackKind.VIDEO,
                    name="K",
                    clips=(Clip(timeline_start=0, duration=60, source=CAMERA.create()),),
                )
            )
        )
    solid = _group(as_one=True, effects=(registry.require(CUBE).create(), _lua()))
    above = Track(kind=TrackKind.VIDEO, name="V3", clips=(_text_clip(),), muted=True)
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="G", clips=(solid,))))
    host.document.execute(AddTrack(above))
    if filmed:
        with pytest.raises(ToolError, match="lua_script"):
            run(host, "set_track_state", track_id=str(above.id), muted=False)
    else:
        run(host, "set_track_state", track_id=str(above.id), muted=False)
    assert host.document.project.timeline.tracks[-1].muted is filmed


def test_ai_cannot_move_a_track_so_a_per_clip_group_s_field_lua_runs_on_another_clip(
    host: FakeHost,
) -> None:
    """1 本ずつのグループ制御が受け持つ相手を、トラックの並べ替えで別のクリップへ替えるのは断る

    走る数だけを比べると、受け持つ相手が 1 本から別の 1 本へ替わっても数が同じで通り、
    人の本文を別の素材の上で走らせられた（PR #649 の 21 回目のレビュー）
    """
    group = Track(kind=TrackKind.VIDEO, name="G", clips=(_group(as_one=False, effects=(_lua(),)),))
    first = Track(kind=TrackKind.VIDEO, name="A", clips=(_text_clip(),))
    second = Track(kind=TrackKind.VIDEO, name="B", clips=(_text_clip(),))
    for track in (group, first, second):
        host.document.execute(AddTrack(track))
    index = [track.id for track in host.document.project.timeline.tracks].index(first.id)
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "move_track", track_id=str(second.id), index=index)
    assert host.document.project.timeline.tracks[index].id == first.id


def test_ai_cannot_move_a_track_so_a_one_picture_group_s_field_lua_reads_another_clip(
    host: FakeHost,
) -> None:
    """1 枚の絵にまとめるグループ制御の欄の Lua は、まとめた絵（受け持つ物の中で描くクリップ）を読む
    並べ替えで受け持つ相手を別のクリップへ替えるのは断る

    グループ制御の ID だけを鍵にすると、相手が替わっても走る所が同じに見えて通り、人の本文を
    別の素材の上で走らせられた（PR #649 の 22 回目のレビュー）
    """
    group = Track(kind=TrackKind.VIDEO, name="G", clips=(_group(as_one=True, effects=(_lua(),)),))
    first = Track(kind=TrackKind.VIDEO, name="A", clips=(_text_clip(),))
    second = Track(kind=TrackKind.VIDEO, name="B", clips=(_text_clip(),))
    for track in (group, first, second):
        host.document.execute(AddTrack(track))
    index = [track.id for track in host.document.project.timeline.tracks].index(first.id)
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "move_track", track_id=str(second.id), index=index)
    assert host.document.project.timeline.tracks[index].id == first.id


# --- PR #649 の 23 回目のレビュー ---


def _over_a_backdrop(host: FakeHost) -> tuple[Clip, Clip]:
    """下のトラックに絵のクリップ 上のトラックに人が置いた欄の Lua のクリップ 時間は重ならない"""
    backdrop = Track(kind=TrackKind.VIDEO, name="下", clips=(_text_clip(0),))
    reader = Track(kind=TrackKind.VIDEO, name="上", clips=(_text_clip(300, effects=(_lua(),)),))
    host.document.execute(AddTrack(backdrop))
    host.document.execute(AddTrack(reader))
    return backdrop.clips[0], reader.clips[0]


def test_ai_cannot_move_a_clip_under_a_person_s_field_lua(host: FakeHost) -> None:
    """人の欄の Lua の下へ、AI が別の絵のクリップを動かして重ねるのは断る

    欄の Lua は下に描いた絵（frm）を読むので、同じ列でも下の絵が替われば別の入力になる
    通すと、本文を書けない AI でも人の本文に別の素材の画素を読ませられる
    """
    below, _ = _over_a_backdrop(host)
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "move_clip", clip_id=str(below.id), timeline_start=300)
    assert host.document.project is before


def test_ai_cannot_move_a_person_s_field_lua_over_another_clip(host: FakeHost) -> None:
    """人の欄の Lua を持つクリップを、AI が別の絵のクリップの上へ動かすのは断る 許せば通す

    同じクリップを動かすだけでも、下に来る絵が替わると読む物が替わる
    """
    _, reader = _over_a_backdrop(host)
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "move_clip", clip_id=str(reader.id), timeline_start=0)
    host.field_lua = True
    run(host, "move_clip", clip_id=str(reader.id), timeline_start=0)


def test_ai_can_take_away_a_backdrop_and_undo_it(host: FakeHost) -> None:
    """人の欄の Lua の下の絵を AI が消す・その取り消しは通す 人が置いた時の下の絵へ戻るだけ

    断ると、欄の Lua の下にある素材を AI が消せず、消した手も戻せない
    """
    backdrop = Track(kind=TrackKind.VIDEO, name="下", clips=(_text_clip(300),))
    reader = Track(kind=TrackKind.VIDEO, name="上", clips=(_text_clip(300, effects=(_lua(),)),))
    host.document.execute(AddTrack(backdrop))
    host.document.execute(AddTrack(reader))
    run(host, "delete_clip", clip_id=str(backdrop.clips[0].id))
    run(host, "undo")
    assert not field_lua_records()


def test_a_person_s_rolled_back_bulk_edit_does_not_count_as_the_person_s(host: FakeHost) -> None:
    """人の一括編集が途中で落ちて作品が戻ったら、その中で人が入れた欄の Lua は人の物に数えない

    数えると、戻されて作品に無い人の段を元に、許しを切った後で AI が切った本文を取り消しで
    入れ直せた（PR #649 の 23 回目のレビュー）
    """
    host.field_lua = True
    clip = _clip(host.document.project)
    added = run(
        host,
        "add_effect",
        clip_id=str(clip.id),
        kind=SCRIPT_CONTROL_KIND,
        params={"source": _READER},
    )
    host.field_lua = False
    effect = EffectId(added["effect_id"])
    run(host, "set_effect_enabled", clip_id=str(clip.id), effect_id=str(effect), enabled=False)
    with pytest.raises(RuntimeError), host.document.checkpoint("人の一括"):
        host.document.execute(SetEffectEnabled(clip.id, effect, True))
        raise RuntimeError("落ちた")
    with pytest.raises(ToolError, match="切ってある物を入れる"):
        run(host, "undo")


def test_many_person_steps_keep_an_old_field_lua_as_the_person_s(host: FakeHost) -> None:
    """溜めておく数（:data:`KEEP_STEPS`）を越えるほど人が編集しても、古い段で置いた欄の Lua は人の物

    越えた古い段を捨てると、間に人の取り消しを挟んだ（続いていない）段で置いた人の本文が
    人の物から外れ、AI がそのクリップを消した手を取り消せなかった（PR #649 の 23 回目のレビュー）
    """
    clip = _clip(host.document.project)
    run(host, "move_clip", clip_id=str(clip.id), timeline_start=30)
    _placed(host)
    host.document.execute(RenameProject("1"))
    host.document.undo()
    for step in range(field_lua.KEEP_STEPS + 1):
        host.document.execute(RenameProject(f"人 {step}"))
    run(host, "delete_clip", clip_id=str(clip.id))
    run(host, "undo")
    assert field_lua_sources(host.document.project) == {_READER}


# --- PR #649 の 24 回目のレビュー ---


def _bundled_over_outer(host: FakeHost, *, inside: bool) -> Clip:
    """外のトラックに絵のクリップ（時間は重ならない） その上に 1 枚にまとめるグループ制御と
    受け持つトラック 欄の Lua は ``inside`` なら受け持つ中のクリップ、でなければグループ制御が持つ
    """
    outer = Track(kind=TrackKind.VIDEO, name="外", clips=(_text_clip(300),))
    effects = () if inside else (_lua(),)
    group = Track(kind=TrackKind.VIDEO, name="G", clips=(_group(as_one=True, effects=effects),))
    inner = Track(
        kind=TrackKind.VIDEO,
        name="中",
        clips=(_text_clip(effects=(_lua(),) if inside else ()),),
    )
    for track in (outer, group, inner):
        host.document.execute(AddTrack(track))
    return outer.clips[0]


def test_ai_can_move_an_outer_clip_under_a_field_lua_inside_a_one_picture_group(
    host: FakeHost,
) -> None:
    """1 枚にまとめる中で走る欄の Lua は中の重ねだけを読む 外の絵をその時刻へ動かすのは通す

    外の絵まで背景の組に入れていたので、欄の Lua の入力が変わらない外の移動まで断った
    （PR #649 の 24 回目のレビュー）
    """
    outer = _bundled_over_outer(host, inside=True)
    run(host, "move_clip", clip_id=str(outer.id), timeline_start=0)
    assert host.document.project.timeline.tracks[1].clips[0].timeline_start == 0


def test_ai_cannot_move_an_outer_clip_under_a_one_picture_group_s_own_field_lua(
    host: FakeHost,
) -> None:
    """1 枚にまとめるグループ制御自身の欄の Lua は外の重ね（グループ制御の下）を読む
    外の絵をその時刻へ動かすのは断る

    中の重ねだけで測ると、グループ制御の欄の Lua に別の素材の画素を読ませられる
    """
    outer = _bundled_over_outer(host, inside=False)
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "move_clip", clip_id=str(outer.id), timeline_start=0)
    assert host.document.project is before


def test_ai_cannot_redo_a_count_and_a_backdrop_the_person_only_made_apart(
    host: FakeHost,
) -> None:
    """人が別々の段で作った回数（場面を 2 か所で描く）と背景の組（下に絵がある）を、AI が
    同時に満たした作品へ取り消しで戻すのは断る

    回数の一番多い物と見た背景の組を別々に許していたので、人が一度も置いていない
    （2 か所で、下に絵がある）走る所が通った（PR #649 の 24 回目のレビュー）
    """
    main = _clip(host.document.project)
    run(host, "move_clip", clip_id=str(main.id), timeline_start=30)
    below = _text_clip(300)
    reader = _text_clip(effects=(_lua(),))
    rate = host.document.project.rate
    scene = Scene(
        name="場面",
        timeline=Timeline(
            rate=rate,
            tracks=(
                Track(kind=TrackKind.VIDEO, name="下", clips=(below,)),
                Track(kind=TrackKind.VIDEO, name="上", clips=(reader,)),
            ),
        ),
    )
    track = host.document.project.timeline.tracks[0].id
    placement = Clip(timeline_start=500, duration=60, scene_id=scene.id)
    # 人の段 場面を置く（2 か所 下に絵なし） 外す 下の絵を重ねる（1 か所 下に絵あり） 戻す
    host.document.execute(AddScene(scene))
    host.document.execute(AddClip(track, placement))
    host.document.execute(RemoveClip(placement.id))
    host.document.execute(InScene(scene.id, MoveClip(below.id, 0)))
    host.document.execute(InScene(scene.id, MoveClip(below.id, 300)))
    host.field_lua = True
    run(host, "place_scene", scene_id=str(scene.id), at_frame=500)
    host.scene = scene.id
    run(host, "move_clip", clip_id=str(below.id), timeline_start=0)
    host.scene = None
    (placed,) = [
        clip for clip in host.document.project.timeline.tracks[0].clips if clip.scene_id == scene.id
    ]
    run(host, "delete_clip", clip_id=str(placed.id))
    host.field_lua = False
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "undo")


def test_a_rolled_back_reopen_keeps_the_person_s_earlier_field_lua(host: FakeHost) -> None:
    """開き直しを含む AI の指示が途中で落ちて前の作品へ戻ったら、開き直す前に人が置いた
    欄の Lua は人の物のまま AI がそのクリップを消した手を取り消せる

    開き直す時に溜めた人の段を数えずに捨てていたので、戻った作品の人の本文が人の物に
    入らず、取り消しを断った（PR #649 の 24 回目のレビュー）
    """
    clip = _clip(host.document.project)
    run(host, "move_clip", clip_id=str(clip.id), timeline_start=30)
    _placed(host)
    elsewhere = host.document.project.renamed("別")
    elsewhere = elsewhere.with_timeline(replace(elsewhere.timeline, tracks=()))
    with pytest.raises(RuntimeError), host.document.checkpoint("開く", by=Author.AI):
        host.document.reset(elsewhere, within_checkpoint=True)
        raise RuntimeError("落ちた")
    assert field_lua_sources(host.document.project) == {_READER}
    run(host, "delete_clip", clip_id=str(clip.id))
    run(host, "undo")
    assert field_lua_sources(host.document.project) == {_READER}


def test_a_reopened_project_does_not_inherit_the_earlier_project_s_allowance(
    host: FakeHost,
) -> None:
    """開き直した別の版（同じクリップ ID で欄の Lua が無い）では、前の作品で人が置いた
    欄の Lua を許しに使わない 許して AI が置いた本文を、許しを切った後でやり直すのは断る

    前の作品の分を持ち越していたので、新しい作品で人が置いていない本文が、前の作品の
    人の物と同じと見て通った（PR #649 の 24 回目のレビュー）
    """
    clip, _ = _placed(host)
    run(host, "move_clip", clip_id=str(clip.id), timeline_start=0)
    project = host.document.project
    (track,) = project.timeline.tracks
    bare = replace(track, clips=tuple(replace(item, effects=()) for item in track.clips))
    host.document.reset(project.with_timeline(replace(project.timeline, tracks=(bare,))))
    host.field_lua = True
    run(
        host,
        "add_effect",
        clip_id=str(clip.id),
        kind=SCRIPT_CONTROL_KIND,
        params={"source": _READER},
    )
    run(host, "undo")
    host.field_lua = False
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "redo")
    assert not field_lua_sources(host.document.project)


# --- PR #649 の 26 回目のレビュー ---


def _media_under_a_field_lua(host: FakeHost, path: Path, *, own: bool) -> MediaItem:
    """``path`` の素材のクリップの上（``own`` なら素材のクリップ自身）に人が置いた欄の Lua"""
    item = MediaItem(
        path=path,
        duration=Fraction(10),
        video_streams=host.document.project.media[0].video_streams,
    )
    host.document.execute(AddMedia(item))
    picture = make_clip(0, 60, item)
    if own:
        tracks = [replace(picture, effects=(_lua(),))]
    else:
        tracks = [picture, _text_clip(effects=(_lua(),))]
    for clip in tracks:
        host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, clips=(clip,))))
    return item


def _relink(host: FakeHost, item: MediaItem, path: Path) -> None:
    """AI の道具が素材を付け替える（道具と同じく守りを通して当てる）"""
    field_lua.guarded(host).apply_commands([RelinkMedia(((item.id, path),))], "付け替え")


@pytest.mark.parametrize("own", [False, True])
def test_ai_cannot_relink_the_media_a_person_s_field_lua_reads(
    host: FakeHost, tmp_path: Path, own: bool
) -> None:
    """人の欄の Lua の下の素材（と欄を持つクリップ自身の素材）を、AI が別のファイルへ付け替えるのは
    断る 許せば通す

    付け替えても素材とクリップの ID は同じなので背景の組が同じに見え、欄の Lua に別の
    ファイルの画素を読ませられた（PR #649 の 26 回目のレビュー）
    """
    first, second = tmp_path / "一.mp4", tmp_path / "二.mp4"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    item = _media_under_a_field_lua(host, first, own=own)
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        _relink(host, item, second)
    assert host.document.project is before
    host.field_lua = True
    _relink(host, item, second)


def test_ai_cannot_relink_a_missing_media_under_a_field_lua_to_a_file(
    host: FakeHost, tmp_path: Path
) -> None:
    """人の欄の Lua の下の見つからない素材を、AI が有るファイルへ付け替えるのは断る

    見つからない素材は読める画素を持たないので、付け替えると欄の Lua が新しい画素を読む
    """
    found = tmp_path / "見つかった.mp4"
    found.write_bytes(b"1")
    item = _media_under_a_field_lua(host, tmp_path / "無い.mp4", own=False)
    with pytest.raises(ToolError, match="lua_script"):
        _relink(host, item, found)


def test_ai_can_relink_media_under_a_field_lua_to_a_missing_file_and_undo_it(
    host: FakeHost, tmp_path: Path
) -> None:
    """人の欄の Lua の下の素材を見つからない所へ付け替えるのと、その取り消しは通す

    読む物が減るだけで、取り消しは人が置いた時の素材へ戻るだけ 断ると、欄の Lua を持つ
    作品で素材の付け替えを AI が戻せない
    """
    first = tmp_path / "一.mp4"
    first.write_bytes(b"1")
    item = _media_under_a_field_lua(host, first, own=False)
    _relink(host, item, tmp_path / "無い.mp4")
    run(host, "undo")
    found = host.document.project.find_media(item.id)
    assert found is not None
    assert Path(found.path) == first


# --- PR #649 の 28 回目のレビュー ---


def _scene_under_a_field_lua(host: FakeHost) -> tuple[Scene, Track]:
    """下のトラックにシーンのクリップ（中に絵を 1 つ） 上のトラックに人が置いた欄の Lua"""
    inner = Track(kind=TrackKind.VIDEO, name="中", clips=(_text_clip(),))
    rate = host.document.project.rate
    scene = Scene(name="下の場面", timeline=Timeline(rate=rate, tracks=(inner,)))
    host.document.execute(AddScene(scene))
    placed = Clip(timeline_start=0, duration=60, scene_id=scene.id)
    for clip in (placed, _text_clip(effects=(_lua(),))):
        host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, clips=(clip,))))
    return scene, inner


def test_ai_cannot_add_a_picture_inside_a_scene_under_a_person_s_field_lua(host: FakeHost) -> None:
    """人の欄の Lua の下に描くシーンの中へ、AI が絵を足すのは断る 中の絵を消すのは通す

    シーンのクリップの ID と印だけを背景の組に入れていたので、シーンの中へ足した絵を
    外の欄の Lua が読んでも背景の組が同じに見えて通った（PR #649 の 28 回目のレビュー）
    """
    scene, inner = _scene_under_a_field_lua(host)
    guard = field_lua.guarded(host)
    added = Track(kind=TrackKind.VIDEO, name="足す", clips=(_text_clip(10),))
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        guard.apply_commands([InScene(scene.id, AddTrack(added))], "場面へ足す")
    assert host.document.project is before
    guard.apply_commands([InScene(scene.id, RemoveClip(inner.clips[0].id))], "場面から消す")


# --- PR #649 の 29 回目のレビュー ---


def test_ai_cannot_move_a_clip_in_a_scene_to_where_an_outer_field_lua_reads(
    host: FakeHost,
) -> None:
    """シーンの中のクリップを、外の欄の Lua が走る時刻（シーンのクリップを通した時刻）へ AI が
    動かすのは断る 外の欄が走らない時刻の中で動かすのは通す

    シーンの中身をシーン全体で数えていたので、中のクリップの時刻を動かしても背景の組が
    同じに見え、外の欄の Lua が読む画素が替わっても通った（PR #649 の 29 回目のレビュー）
    """
    scene, _ = _scene_under_a_field_lua(host)
    guard = field_lua.guarded(host)
    away = _text_clip(300)
    host.document.execute(InScene(scene.id, AddTrack(Track(kind=TrackKind.VIDEO, clips=(away,)))))
    guard.apply_commands([InScene(scene.id, MoveClip(away.id, 400))], "外の欄が走らない所で動かす")
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        guard.apply_commands([InScene(scene.id, MoveClip(away.id, 0))], "外の欄が走る所へ動かす")
    assert host.document.project is before


def test_ai_cannot_slide_a_placed_scene_onto_a_field_lua_it_did_not_show(host: FakeHost) -> None:
    """置いた場面の頭出しを替えて、その置き方では描いていなかった場面の時刻を描かせるのは断る

    場面の中の欄の Lua は、場面を開いて見れば走るが、置いた所では描いた時刻にしか走らない
    置き方ごとに描く時刻を見ずに場面ごとに数えたので、頭出しを替えても道の数が同じに見え、
    本編のその置き方で走っていなかった欄の Lua が、置いた所の別の素材の上で走った
    （PR #649 の 37 回目のレビュー）
    """
    rate = host.document.project.rate
    later = _text_clip(start=100, effects=(_lua(),))
    scene = Scene(
        name="後ろに欄の Lua",
        timeline=Timeline(rate=rate, tracks=(Track(kind=TrackKind.VIDEO, clips=(later,)),)),
    )
    host.document.execute(AddScene(scene))
    placed = Clip(timeline_start=0, duration=30, scene_id=scene.id)
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="置く", clips=(placed,))))
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        run(
            host,
            "set_clip_property",
            clip_id=str(placed.id),
            name="source_in",
            value=float(110 * rate.frame_duration),
        )
    assert host.document.project is before


def test_ai_cannot_slide_a_placed_scene_onto_a_group_control_field_lua(host: FakeHost) -> None:
    """置いた場面の頭出しを替えて、場面の中の 1 本ずつに掛けるグループ制御の欄の Lua が掛かる
    時刻を描かせるのは断る

    グループ制御の列を受け持つクリップの全長で測ったので、グループ制御が [30, 60) で受け持つ
    クリップが [0, 60) なら、[0, 30) を描く置き方から [30, 60) へ替えても同じ区間に掛かって
    見え、前は走っていなかったグループ制御の欄の Lua が本編で走った（PR #649 の 38 回目）
    """
    rate = host.document.project.rate
    group = replace(_group(as_one=False, effects=(_lua(),)), timeline_start=30, duration=30)
    scene = Scene(
        name="後ろにグループ制御",
        timeline=Timeline(
            rate=rate,
            tracks=(
                Track(kind=TrackKind.VIDEO, name="G", clips=(group,)),
                Track(kind=TrackKind.VIDEO, name="R", clips=(_text_clip(),)),
            ),
        ),
    )
    host.document.execute(AddScene(scene))
    placed = Clip(timeline_start=0, duration=30, scene_id=scene.id)
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="置く", clips=(placed,))))
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        run(
            host,
            "set_clip_property",
            clip_id=str(placed.id),
            name="source_in",
            value=float(30 * rate.frame_duration),
        )
    assert host.document.project is before


#: 置いた場面のどの頭出しの区間にも掛かる長さ（6 の 8 乗より長い）
_LONG = 2_000_000


def test_placements_with_different_offsets_stay_quick(host: FakeHost) -> None:
    """頭出しの違う置き方を 6 本ずつ 8 段重ねても、守りは速く断る

    置き方ごとの描く時刻の区間で数えた時は、末端の区間が 28 万になり、AI の編集が止まった
    （PR #649 の 38 回目）
    """
    import time

    rate = host.document.project.rate
    last = Scene(
        name="末端",
        timeline=Timeline(
            rate=rate,
            tracks=(
                Track(
                    kind=TrackKind.VIDEO,
                    clips=(_text_clip(effects=(_lua(),), duration=_LONG),),
                ),
            ),
        ),
    )
    scenes = [last]
    for level in range(7):
        child = scenes[-1]
        tracks = tuple(
            Track(
                kind=TrackKind.VIDEO,
                clips=(
                    Clip(
                        timeline_start=0,
                        duration=_LONG,
                        scene_id=child.id,
                        source_in=index * 6**level * rate.frame_duration,
                    ),
                ),
            )
            for index in range(6)
        )
        scenes.append(Scene(name=f"段 {level}", timeline=Timeline(rate=rate, tracks=tracks)))
    placed = _place_top(host, scenes)
    began = time.perf_counter()
    with pytest.raises(ToolError, match="lua_script"):
        _slide(host, placed, 1)
    assert time.perf_counter() - began < 1.0


# --- 描く時刻を選ぶ物の形で断る（PR #649 の 39 回目のレビュー） ---


def _scene_with_lua_at(host: FakeHost, frame: int, length: int) -> Scene:
    """``frame`` から ``length`` コマだけ欄の Lua を持つクリップがある場面"""
    rate = host.document.project.rate
    clip = replace(_text_clip(start=frame, effects=(_lua(),)), duration=length)
    scene = Scene(
        name="中に欄の Lua",
        timeline=Timeline(rate=rate, tracks=(Track(kind=TrackKind.VIDEO, clips=(clip,)),)),
    )
    host.document.execute(AddScene(scene))
    return scene


def _placement(scene: Scene, *, start: int, length: int, head: int, rate: Any) -> Clip:
    return Clip(
        timeline_start=start,
        duration=length,
        scene_id=scene.id,
        source_in=head * rate.frame_duration,
    )


def test_ai_cannot_slide_a_second_placement_onto_a_field_lua_another_placement_shows(
    host: FakeHost,
) -> None:
    """同じ場面の置き方 A が欄の Lua の時刻を描くとき、描いていない置き方 B の頭出しをそこへ
    替えるのは断る

    場面ごとに描く時刻の和で数えると、A が和を欄の Lua に掛けているので B を替えても数が
    同じに見え、B の所の別の素材の上で欄の Lua が新しく走った
    """
    rate = host.document.project.rate
    scene = _scene_with_lua_at(host, 100, 10)
    shown = _placement(scene, start=0, length=10, head=100, rate=rate)
    hidden = _placement(scene, start=200, length=10, head=0, rate=rate)
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="A", clips=(shown,))))
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="B", clips=(hidden,))))
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        _slide(host, hidden, 100)
    assert host.document.project is before


def test_ai_cannot_slide_one_of_many_placements_onto_a_field_lua(host: FakeHost) -> None:
    """65 本の置き方がどれも欄の Lua の時刻を描かないとき、1 本の頭出しをそこへ替えるのは断る

    区間の数が上限を越えたら場面の全部とみなしたので、前から全部の時刻を描いた事になり、
    頭出しを替えても数が同じに見えて通った
    """
    rate = host.document.project.rate
    scene = _scene_with_lua_at(host, 1000, 1)
    placements = [
        _placement(scene, start=index * 2, length=1, head=index * 2, rate=rate)
        for index in range(65)
    ]
    for index, clip in enumerate(placements):
        name = f"P{index}"
        host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name=name, clips=(clip,))))
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        _slide(host, placements[-1], 1000)
    assert host.document.project is before


def test_ai_cannot_move_a_field_lua_inside_a_placed_scene(host: FakeHost) -> None:
    """置いた場面の中で欄の Lua を持つクリップを動かすのは断る 置いたクリップが描く時刻へ
    動かせば、置いた所で前は走っていなかった欄の Lua が走る
    """
    rate = host.document.project.rate
    scene = _scene_with_lua_at(host, 100, 10)
    placed = _placement(scene, start=0, length=30, head=0, rate=rate)
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="置く", clips=(placed,))))
    (inner,) = scene.timeline.tracks[0].clips
    guard = field_lua.FieldLuaGuard(host)
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        guard.apply_commands([InScene(scene.id, MoveClip(inner.id, 0))], "置いた中で動かす")
    assert host.document.project is before


def test_ai_can_split_a_placement_of_a_scene_with_a_field_lua(host: FakeHost) -> None:
    """中に欄の Lua がある場面の置き方でも、割るだけなら通す 描く時刻が 1 枚も変わらない

    断ると、欄の Lua を使う場面を置いた作品で AI のカットが使えない
    """
    rate = host.document.project.rate
    scene = _scene_with_lua_at(host, 0, 30)
    placed = _placement(scene, start=0, length=30, head=0, rate=rate)
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="置く", clips=(placed,))))
    run(host, "split_clip", clip_id=str(placed.id), frame=10)
    run(host, "undo")
    run(host, "redo")
    assert len(host.document.project.timeline.tracks[-1].clips) == 2
    assert not field_lua_records()


def test_ai_cannot_unmute_a_track_placing_a_scene_with_a_field_lua(host: FakeHost) -> None:
    """ミュートしたトラックに置いた場面の中に欄の Lua があるとき、ミュートを外すのは断る

    場面の中の走る所は場面を開けば走るので前からあり、走る所の有る無しでは見分けられない
    """
    rate = host.document.project.rate
    scene = _scene_with_lua_at(host, 0, 30)
    placed = _placement(scene, start=0, length=30, head=0, rate=rate)
    track = Track(kind=TrackKind.VIDEO, name="置く", clips=(placed,), muted=True)
    host.document.execute(AddTrack(track))
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "set_track_state", track_id=str(track.id), muted=False)
    assert host.document.project.timeline.tracks[-1].muted is True


def test_a_body_that_cannot_be_written_is_refused_before_the_edit(host: FakeHost) -> None:
    """許した受け口でも、UTF-8 にできない本文（単独のサロゲート）は作品を変える前に断る

    当ててから記録で落ちると、作品は変わったのに道具は断りを返し、記録も残らなかった
    """
    host.field_lua = True
    clip = str(_clip(host.document.project).id)
    before = host.document.project
    with pytest.raises(ToolError, match="UTF-8"):
        run(
            host,
            "add_effect",
            clip_id=clip,
            kind=SCRIPT_CONTROL_KIND,
            params={"source": "--\ud800"},
        )
    assert host.document.project is before
    added = run(host, "add_effect", clip_id=clip, kind=SCRIPT_CONTROL_KIND)
    with pytest.raises(ToolError, match="UTF-8"):
        run(
            host,
            "set_param",
            clip_id=clip,
            effect_id=added["effect_id"],
            name="source",
            value="--\ud800",
        )
    assert not field_lua_sources(host.document.project)
    assert not field_lua_records()


# --- グループ制御の受け持ちと、深さの上限の段の置き方（PR #649 の 40 回目のレビュー） ---


def test_ai_cannot_move_a_track_out_of_a_one_picture_group_onto_a_deeper_field_lua(
    host: FakeHost,
) -> None:
    """1 枚にまとめるグループ制御 G の受け持つトラック C が、8 段の場面の連なりを置き、いちばん
    奥に欄の Lua があるとき、C を G の受け持ちから外す並べ替えは断る

    G の中では 1 段深く描くので、いちばん奥の欄の Lua は深さの上限で走っていない 並べ替えは
    クリップの形を変えないので通り、外れて浅くなった所で欄の Lua が走り始めた
    """
    rate = host.document.project.rate
    scenes, _ = _chain(rate, 8, 1)
    for scene in scenes:
        host.document.execute(AddScene(scene))
    group = Track(kind=TrackKind.VIDEO, name="G", clips=(_group(as_one=True),))
    placed = Clip(timeline_start=0, duration=10, scene_id=scenes[-1].id)
    chained = Track(kind=TrackKind.VIDEO, name="C", clips=(placed,))
    host.document.execute(AddTrack(group))
    host.document.execute(AddTrack(chained))
    tracks = host.document.project.timeline.picture_tracks()
    assert [track.name for track in tracks][-2:] == ["G", "C"]
    before = host.document.project
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "move_track", track_id=str(chained.id), index=0)
    assert host.document.project is before


def test_ai_can_move_a_track_that_keeps_its_group(host: FakeHost) -> None:
    """グループ制御の受け持ちが変わらない並べ替えは通す 描く深さも走る所も変わらない

    断ると、欄の Lua を使う場面を置いた作品で、AI がトラックの並びを整えられない
    """
    rate = host.document.project.rate
    scenes, _ = _chain(rate, 8, 1)
    for scene in scenes:
        host.document.execute(AddScene(scene))
    placed = Clip(timeline_start=0, duration=10, scene_id=scenes[-1].id)
    chained = Track(kind=TrackKind.VIDEO, name="C", clips=(placed,))
    host.document.execute(AddTrack(chained))
    plain = Track(kind=TrackKind.VIDEO, name="P", clips=(_text_clip(),))
    host.document.execute(AddTrack(plain))
    run(host, "move_track", track_id=str(plain.id), index=0)
    assert not field_lua_records()


def test_a_scene_placement_s_own_field_lua_at_the_depth_limit_is_not_counted(
    host: FakeHost,
) -> None:
    """8 段目の場面に置いた 9 段目の場面のクリップ自身の欄の Lua は、描く側が置いたクリップごと
    描かないので、本編の置き方を替えても断らない（8 段目の普通のクリップの欄の Lua は断る）

    集めると、走らない欄の Lua のために置き方の手直しまで断る
    """
    rate = host.document.project.rate
    beyond = Scene(
        name="9 段目",
        timeline=Timeline(rate=rate, tracks=(Track(kind=TrackKind.VIDEO, clips=(_text_clip(),)),)),
    )
    host.document.execute(AddScene(beyond))
    deepest = Clip(timeline_start=0, duration=10, scene_id=beyond.id, effects=(_lua(),))
    scenes = [
        Scene(
            name="8 段目",
            timeline=Timeline(rate=rate, tracks=(Track(kind=TrackKind.VIDEO, clips=(deepest,)),)),
        )
    ]
    for level in range(7):
        child = scenes[-1]
        clip = Clip(timeline_start=0, duration=10, scene_id=child.id)
        scenes.append(
            Scene(
                name=f"段 {level}",
                timeline=Timeline(rate=rate, tracks=(Track(kind=TrackKind.VIDEO, clips=(clip,)),)),
            )
        )
    placed = _place_top(host, scenes)
    _slide(host, placed, 1)
    assert not field_lua_records()


def test_ai_cannot_put_a_clip_back_under_a_group_with_a_field_lua(host: FakeHost) -> None:
    """グループ制御の対象から外したクリップを、AI が対象へ戻すのは断る

    戻すとグループに積んだ人の Lua が、そのクリップの上で新しく走る
    """
    group = Track(kind=TrackKind.VIDEO, name="G", clips=(_group(as_one=False, effects=(_lua(),)),))
    off = replace(_text_clip(), group_target=False)
    host.document.execute(AddTrack(group))
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="A", clips=(off,))))
    with pytest.raises(ToolError, match="lua_script"):
        run(host, "set_clip_property", clip_id=str(off.id), name="group_target", value=True)
    assert host.document.project.timeline.tracks[-1].clips[0].group_target is False


def test_ai_can_leave_a_clip_out_of_a_plain_group(host: FakeHost) -> None:
    # 画面にある設定が AI の道具に無いと、読み込んだ作品の外した印を AI だけが直せない
    clip = _text_clip()
    host.document.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="A", clips=(clip,))))
    run(host, "set_clip_property", clip_id=str(clip.id), name="group_target", value=False)
    assert host.document.project.timeline.tracks[-1].clips[0].group_target is False
