"""AI からタイムラインのメモを読む・置く・直す・消す道具（#691）

人の操作（メモの帯と一覧）と同じコマンドを通り、取り消し 1 回で戻ること 「AI に読ませない」
メモは、本文だけでなく、ある事そのものがどの道具からも分からないことを見る
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from sashimono.ai.bridge import EditorBridge
from sashimono.ai.contract import Operation
from sashimono.ai.handoff import StopReason, TurnRecord, shelf_for
from sashimono.ai.host import ToolError
from sashimono.ai.operations import MAX_TIMELINE_NOTES_PER_CALL, OPERATIONS, find_operation
from sashimono.ai.outbound import (
    TEXT_MARK,
    Outbound,
    SendAnswer,
    SendChoice,
    SendRequest,
    from_result,
)
from sashimono.ai.safety import Safety
from sashimono.ai.session import system_prompt
from sashimono.core.commands import (
    NOTE_TEXT_LIMIT,
    AddNotes,
    AddScene,
    Author,
    RemoveNotes,
    UpdateNote,
    new_scene,
)
from sashimono.core.model import Note, Project
from tests.ai.conftest import FakeHost
from tests.ai.test_operations import run
from tests.ai.test_outbound import READ_EXAMPLES, _run, put_handoff

#: 読ませないメモの本文の目印 どこかに出たら漏れ
SECRET = "ZZSECRETNOTE"


def _notes(host: FakeHost) -> tuple[Note, ...]:
    return host.project.timeline.notes


def _person(host: FakeHost, *notes: Note) -> None:
    """人が画面で置いたのと同じ段を積む"""
    host.document.execute(AddNotes(notes), by=Author.PERSON)


def _with_notes(project: Project, *notes: Note) -> Project:
    return project.with_timeline(replace(project.timeline, notes=notes))


def _plain(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _refusal(host: FakeHost, tool: str, **arguments: Any) -> str:
    with pytest.raises(ToolError) as caught:
        run(host, tool, **arguments)
    return str(caught.value)


class TestReadAndWrite:
    def test_several_go_in_with_one_undo(self, host: FakeHost) -> None:
        """壊れると、AI が残したメモを人が 1 つずつ取り消すことになる"""
        result = run(
            host,
            "add_notes",
            notes=[
                {"frame": 90, "text": "間が長い"},
                {"frame": 30, "duration": 60, "text": "早口", "color": "#00ff00"},
            ],
        )
        assert [(note.frame, note.duration, note.text) for note in _notes(host)] == [
            (30, 60, "早口"),
            (90, 0, "間が長い"),
        ]
        assert result["note_count"] == 2
        assert [row["note_id"] for row in result["added"]] == [str(n.id) for n in _notes(host)]
        host.document.undo()
        assert _notes(host) == ()

    def test_the_author_is_the_ai(self, host: FakeHost) -> None:
        """壊れると、AI が書いた気付きが本人の字として残り、誰の判断かが分からなくなる"""
        run(host, "add_notes", notes=[{"frame": 0, "text": "直す"}])
        assert _notes(host)[0].author is Author.AI
        assert run(host, "list_notes")["notes"][0]["author"] == "ai"

    def test_the_author_cannot_be_claimed(self) -> None:
        """壊れると、AI が本人の名で書くか、読ませない・読ませるを自分で決められる"""
        for name in ("add_notes", "update_note"):
            operation = find_operation(name)
            assert operation is not None
            properties = operation.schema["properties"]
            fields = properties["notes"]["items"]["properties"] if "notes" in properties else {}
            assert not {"author", "ai_readable"} & ({*properties} | {*fields})

    def test_an_extra_field_does_not_change_who_may_read(self, host: FakeHost) -> None:
        """壊れると、スキーマに無い欄を足すだけで、作者や読ませるかの印が書き換わる"""
        run(
            host,
            "add_notes",
            notes=[{"frame": 0, "text": "直す", "author": "person", "ai_readable": False}],
        )
        (note,) = _notes(host)
        assert (note.author, note.ai_readable) == (Author.AI, True)
        run(host, "update_note", note_id=str(note.id), color="#00ff00", ai_readable=False)
        assert _notes(host)[0].ai_readable

    def test_only_the_given_fields_change(self, host: FakeHost) -> None:
        """壊れると、色だけを変える頼みで本人の本文や作者が消える"""
        note = Note(10, 5, "ここを直す")
        _person(host, note)
        result = run(host, "update_note", note_id=str(note.id), frame=40, color="#00ff00")
        assert _notes(host) == (replace(note, frame=40, color="#00ff00"),)
        assert result["note"]["frame"] == 40
        # 変える道具は字幕と文字を送ると書いていない 本人の本文を返すと、尋ねずに送る
        assert "text" not in result["note"]

    def test_several_go_out_with_one_undo(self, host: FakeHost) -> None:
        """壊れると、まとめて消したメモが 1 回の取り消しで戻らない"""
        notes = (Note(0, 0, "一"), Note(10, 0, "二"), Note(20, 0, "三"))
        _person(host, *notes)
        # 同じ ID を重ねて渡しても、消した数は実際の数
        ids = [str(notes[0].id), str(notes[2].id), str(notes[0].id)]
        assert run(host, "delete_notes", note_ids=ids) == {"deleted": 2, "note_count": 1}
        assert _notes(host) == (notes[1],)
        host.document.undo()
        assert _notes(host) == notes

    def test_one_wrong_id_deletes_nothing(self, host: FakeHost) -> None:
        """壊れると、古い一覧で指した頼みが半分だけ通り、何が残ったか分からない"""
        note = Note(0, 0, "一")
        _person(host, note)
        assert "無い" in _refusal(host, "delete_notes", note_ids=[str(note.id), "無い"])
        assert _notes(host) == (note,)

    def test_one_bad_note_places_nothing(self, host: FakeHost) -> None:
        """壊れると、途中まで置かれて、やり直した AI が同じメモを 2 つ置く"""
        _refusal(
            host, "add_notes", notes=[{"frame": 0, "text": "よい"}, {"frame": 1, "text": "  "}]
        )
        assert _notes(host) == ()

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("add_notes", {}),
            ("add_notes", {"notes": []}),
            ("add_notes", {"notes": ["文"]}),
            ("add_notes", {"notes": [{"frame": 2.5, "text": "a"}]}),
            ("add_notes", {"notes": [{"frame": -1, "text": "a"}]}),
            ("add_notes", {"notes": [{"frame": 0}]}),
            ("add_notes", {"notes": [{"frame": 0, "text": 12}]}),
            ("add_notes", {"notes": [{"frame": 0, "text": "a", "duration": -3}]}),
            ("add_notes", {"notes": [{"frame": 0, "text": "a", "color": "red"}]}),
            ("add_notes", {"notes": [{"frame": 0, "text": "a" * (NOTE_TEXT_LIMIT + 1)}]}),
            (
                "add_notes",
                {"notes": [{"frame": 0, "text": "a"}] * (MAX_TIMELINE_NOTES_PER_CALL + 1)},
            ),
            # 秒へ直せない大きさ 置いた後で結果を組めずに落ちると、置けたのに失敗と伝わる
            ("add_notes", {"notes": [{"frame": 10**400, "text": "a"}]}),
            ("add_notes", {"notes": [{"frame": 0, "text": "a", "duration": 10**400}]}),
            ("add_markers", {"markers": [{"frame": 10**400}]}),
            ("update_note", {"note_id": 3, "frame": 1}),
            ("delete_notes", {}),
            ("delete_notes", {"note_ids": []}),
            ("delete_notes", {"note_ids": [None]}),
            ("delete_notes", {"note_ids": ["a"] * (MAX_TIMELINE_NOTES_PER_CALL + 1)}),
        ],
    )
    def test_a_broken_request_is_refused(
        self, host: FakeHost, tool: str, arguments: dict[str, Any]
    ) -> None:
        """壊れると、秒のつもりの小数が頭の方へ黙って置かれるなど、頼みと違うメモが残る"""
        before = host.document.project
        _refusal(host, tool, **arguments)
        assert host.document.project is before

    def test_an_update_without_a_change_is_refused(self, host: FakeHost) -> None:
        """壊れると、直し方を書き忘れた頼みが通ったことになり、AI が直したと伝える"""
        note = Note(0, 0, "一")
        _person(host, note)
        assert "どれか" in _refusal(host, "update_note", note_id=str(note.id))

    def test_the_notes_of_the_open_scene_are_used(self, host: FakeHost) -> None:
        """壊れると、シーンの中で頼んだメモがメインへ入るか、数と一覧が食い違う"""
        _person(host, Note(0, 0, "メインのメモ"))
        scene = new_scene(host.document.project, "場面")
        host.document.execute(AddScene(scene), by=Author.PERSON)
        host.set_active_scene(scene.id)
        assert run(host, "get_project")["note_count"] == 0
        run(host, "add_notes", notes=[{"frame": 5, "text": "場面のメモ"}])
        assert [row["text"] for row in run(host, "list_notes")["notes"]] == ["場面のメモ"]
        assert [note.text for note in host.document.project.timeline.notes] == ["メインのメモ"]
        host.set_active_scene(None)
        assert [row["text"] for row in run(host, "list_notes")["notes"]] == ["メインのメモ"]

    def test_the_ai_reads_the_names_of_its_own_steps(self, host: FakeHost) -> None:
        """壊れると、AI が自分の置いたメモの段を取り消してよいか見分けられない 本文は出ない"""
        run(host, "add_notes", notes=[{"frame": 0, "text": SECRET}])
        history = run(host, "get_history")
        assert history["undo_label"] == "メモを置く: 1 個"
        assert SECRET not in _plain(history)

    @pytest.mark.parametrize(
        ("name", "safety"),
        [
            ("list_notes", Safety.READ_ONLY),
            ("add_notes", Safety.UNDOABLE),
            ("update_note", Safety.UNDOABLE),
            ("delete_notes", Safety.UNDOABLE),
        ],
    )
    def test_the_tiers(self, name: str, safety: Safety) -> None:
        """壊れると、メモを読むたびに確かめの窓が出るか、確かめずに本人のメモが消える"""
        operation = find_operation(name)
        assert operation is not None
        assert operation.safety is safety


class TestUnreadableNotesAreNotThere:
    """「AI に読ませない」メモは、本文も数も ID も、ある事そのものも出さない"""

    def test_reading_tools_answer_as_if_there_were_none(self, host: FakeHost) -> None:
        """壊れると、自分だけの覚え書きの本文か、少なくともある事が AI に伝わる

        引数の要る物も含めて読む道具を全部、メモの無い作品と、読ませないメモだけがある作品で
        動かし、答えが 1 文字も違わないことを見る
        """
        project = host.document.project
        media = str(project.media[0].id)
        scene = new_scene(project, "場面")
        plain = replace(project, scenes=(scene,))
        # 例の検索の語（今日）を含めて、検索に当たる道も通す
        secret = Note(3, 4, f"{SECRET} 今日", ai_readable=False)
        inner = replace(scene, timeline=replace(scene.timeline, notes=(secret,)))
        hiding = replace(_with_notes(plain, secret), scenes=(inner,))

        def answer(operation: Operation, shown: Project) -> str:
            example = READ_EXAMPLES.get(operation.name)
            try:
                return _plain(
                    operation(FakeHost(shown), example(media) if example is not None else {})
                )
            except ToolError as exc:
                return f"断り: {exc}"

        compared = 0
        for operation in OPERATIONS:
            if operation.writes or operation.asks:
                continue
            without = answer(operation, plain)
            if without != answer(operation, plain):
                # 呼ぶたびに変わる答え（新しい ID など）は比べられない 本文だけを見る
                assert SECRET not in answer(operation, hiding), operation.name
                continue
            assert answer(operation, hiding) == without, operation.name
            compared += 1
        assert compared >= 30
        found = find_operation("search_media")
        assert found is not None
        assert SECRET not in _plain(found(FakeHost(hiding), {"queries": [SECRET]}))

    def test_the_count_leaves_them_out(self, host: FakeHost) -> None:
        """壊れると、数の食い違いから、読めないメモがある事と個数が分かる"""
        _person(host, Note(0, 0, "読める"), Note(1, 0, SECRET, ai_readable=False))
        assert run(host, "get_project")["note_count"] == 1
        listed = run(host, "list_notes")
        assert (listed["total"], listed["count"]) == (1, 1)
        added = run(host, "add_notes", notes=[{"frame": 2, "text": "足す"}])
        assert added["note_count"] == 2
        ids = [row["note_id"] for row in added["added"]]
        assert run(host, "delete_notes", note_ids=ids)["note_count"] == 1

    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("update_note", lambda note_id: {"note_id": note_id, "text": "上書き"}),
            ("update_note", lambda note_id: {"note_id": note_id, "ai_readable": True, "frame": 1}),
            # 欄を書き忘れた頼みでも、ある ID だけ断りの文が変わってはいけない
            ("update_note", lambda note_id: {"note_id": note_id}),
            ("update_note", lambda note_id: {"note_id": note_id, "frame": "a"}),
            ("delete_notes", lambda note_id: {"note_ids": [note_id]}),
        ],
    )
    def test_a_guessed_id_is_refused_like_a_missing_one(
        self, host: FakeHost, tool: str, arguments: Callable[[str], dict[str, Any]]
    ) -> None:
        """壊れると、ID を当てた AI が読めないメモを直す・消すか、断り方の違いである事を知る"""
        hidden = Note(0, 0, SECRET, ai_readable=False)
        _person(host, hidden)
        before = host.document.project
        there = _refusal(host, tool, **arguments(str(hidden.id)))
        missing = _refusal(host, tool, **arguments("無いメモ"))
        assert there.replace(str(hidden.id), "無いメモ") == missing
        assert host.document.project is before

    def test_a_note_hidden_later_is_out_of_reach(self, host: FakeHost) -> None:
        """壊れると、AI が置いたメモを本人が読ませない側へ移しても、覚えた ID で触れる"""
        run(host, "add_notes", notes=[{"frame": 0, "text": "直す"}])
        (note,) = _notes(host)
        host.document.execute(UpdateNote(replace(note, ai_readable=False)), by=Author.PERSON)
        assert "見つかりません" in _refusal(host, "delete_notes", note_ids=[str(note.id)])
        assert run(host, "get_project")["note_count"] == 0

    def test_the_history_does_not_tell_that_a_person_touched_notes(self, host: FakeHost) -> None:
        """壊れると、読める数が 0 なのに履歴に「メモを置く」と出て、読めないメモがあると分かる

        人の段で止まる取り消しとやり直しの断りの文、止まった指示の引き継ぎも同じ
        """
        note = Note(0, 0, SECRET, ai_readable=False)
        _person(host, note)
        host.document.execute(UpdateNote(replace(note, frame=3)), by=Author.PERSON)
        put_handoff(host, "切って", "止まった")
        said = [_plain(run(host, "get_history")), _plain(run(host, "get_handoff"))]
        said.append(_refusal(host, "undo"))
        host.document.execute(RemoveNotes((note.id,)), by=Author.PERSON)
        said.append(_plain(run(host, "get_history")))
        host.document.undo()
        said.append(_plain(run(host, "get_history")))
        said.append(_refusal(host, "redo"))
        for text in said:
            assert "メモ" not in text
        assert "人の操作" in said[0]

    def test_the_handoff_does_not_tell_it_either(self, host: FakeHost) -> None:
        """壊れると、止まった指示の後に人が貼ったメモが、取り消しの案内の文から分かる"""
        with host.document.checkpoint("AI: 切って", by=Author.AI):
            run(host, "add_track", kind="video")
            record = TurnRecord()
            record.begin("切って")
            record.capture(host.document)
            record.stop(StopReason.ERROR, "止まった")
        handoff = record.handoff(host.document, "AI: 切って")
        assert handoff is not None
        shelf_for(host.document).put(handoff)
        _person(host, Note(0, 0, SECRET, ai_readable=False))
        told = run(host, "get_handoff")
        assert "人の操作" in told["undo"]
        assert "メモ" not in _plain(told)


class TestConsent:
    def _bridge(self, host: FakeHost, text: SendChoice) -> EditorBridge:
        bridge = EditorBridge(host, auto_approve=True)
        bridge.set_send_choices(
            {**dict.fromkeys(bridge.send_choices, SendChoice.ALLOW), Outbound.TEXT: text}
        )
        return bridge

    def test_refused_text_is_masked_and_the_rest_is_read(self, host: FakeHost) -> None:
        """壊れると、字幕と文字を断った人のメモの本文が外へ出るか、位置まで読めなくなる"""
        # 本文が色や作者の文字と同じでも、伏せるのは本文の欄だけ
        _person(host, Note(12, 3, "person", color="#00ff00"), Note(20, 0, SECRET))
        _seen, box = _run(self._bridge(host, SendChoice.DENY), "list_notes")
        assert _seen == []
        assert box.get("error") is None, box.get("error")
        result: Any = box["result"]
        first, second = result["notes"]
        assert (first["text"], second["text"]) == (TEXT_MARK, TEXT_MARK)
        assert (first["frame"], first["duration_frames"]) == (12, 3)
        assert (first["color"], first["author"]) == ("#00ff00", "person")
        assert SECRET not in _plain(result)
        assert "伏せて" in result["note"]

    def test_the_text_is_asked_about_before_it_goes_out(self, host: FakeHost) -> None:
        """壊れると、まだ答えていない人のメモが尋ねずに送られるか、いつも伏せられて読めない"""
        _person(host, Note(0, 0, "間が長い"), Note(1, 0, SECRET, ai_readable=False))
        bridge = self._bridge(host, SendChoice.ASK)
        seen, box = _run(bridge, "list_notes", lambda _request: SendAnswer.UNTIL_CLOSE)
        assert [request.kinds for request in seen] == [(Outbound.TEXT,)]
        # 確かめの窓の下見に、読ませないメモは出ない（送らない物なので）
        assert SECRET not in str(seen[0].samples)
        assert "間が長い" in _plain(box["result"])
        # 許した後に「伏せてある」と添えると、AI が読めた本文を伏せ字と取り違える
        assert "伏せて" not in _plain(box["result"])

    def test_denying_in_the_window_masks_the_text(self, host: FakeHost) -> None:
        """壊れると、窓で「送らない」と答えたのに、下見のために作った結果がそのまま出る"""
        _person(host, Note(7, 0, SECRET))

        def deny(_request: SendRequest) -> SendAnswer:
            return SendAnswer.DENY

        _seen, box = _run(self._bridge(host, SendChoice.ASK), "list_notes", deny)
        assert box.get("error") is None, box.get("error")
        result: Any = box["result"]
        assert (result["notes"][0]["frame"], result["notes"][0]["text"]) == (7, TEXT_MARK)

    def test_writing_needs_no_consent_and_returns_no_text(self, host: FakeHost) -> None:
        """壊れると、字幕と文字を断った人の所で、AI が気付きを残せないか、本文が返って出る"""
        bridge = self._bridge(host, SendChoice.DENY)
        _seen, box = _run(
            bridge, "add_notes", arguments={"notes": [{"frame": 0, "text": "間が長い"}]}
        )
        assert box.get("error") is None, box.get("error")
        assert "間が長い" not in _plain(box["result"])
        note = Note(5, 0, SECRET)
        _person(host, note)
        arguments = {"note_id": str(note.id), "color": "#00ff00"}
        _seen, box = _run(bridge, "update_note", arguments=arguments)
        assert box.get("error") is None, box.get("error")
        assert SECRET not in _plain(box["result"])

    def test_searching_is_refused_without_consent(self, host: FakeHost) -> None:
        """壊れると、断った人のメモの本文を、語を当てて引き出せる"""
        _person(host, Note(0, 0, SECRET))
        _seen, box = _run(
            self._bridge(host, SendChoice.DENY), "search_media", arguments={"queries": [SECRET]}
        )
        assert isinstance(box.get("error"), ToolError)

    def test_only_asked_text_can_be_left_to_the_tool(self) -> None:
        """壊れると、伏せられない絵や尋ねない物を、道具が伏せると書くだけで送れる"""

        def make(sends: set[Outbound], masked: set[Outbound], hidden: set[Outbound]) -> Operation:
            return Operation(
                name="masking",
                description="",
                schema={},
                handler=lambda _host, _arguments: None,
                sends=frozenset(sends),
                masked=frozenset(masked),
                hidden=frozenset(hidden),
                preview=from_result(),
            )

        for sends, masked, hidden in (
            ({Outbound.FRAMES}, {Outbound.FRAMES}, set()),
            ({Outbound.PROJECT}, {Outbound.TEXT}, set()),
            ({Outbound.TEXT}, {Outbound.TEXT}, {Outbound.TEXT}),
        ):
            with pytest.raises(ValueError, match="道具が伏せる"):
                make(sends, masked, hidden)


class TestSearch:
    def test_notes_are_found_with_their_place(self, host: FakeHost) -> None:
        """壊れると、「テロップを大きくと書いた所」と頼まれて AI がメモを見つけられない"""
        scene = new_scene(host.document.project, "場面")
        inner = Note(8, 0, "テロップ 場面の中")
        scene = replace(scene, timeline=replace(scene.timeline, notes=(inner,)))
        host.document.execute(AddScene(scene), by=Author.PERSON)
        outer = Note(30, 0, "てろっぷを大きく")
        _person(host, outer)
        # どのシーンを開いていても同じ答え 開いた形で引くとメインのメモが出ない
        for opened in (None, scene.id):
            host.set_active_scene(opened)
            rows = run(host, "search_media", queries=["テロップ"], kinds=["note"])["hits"]
            assert [(r["note_id"], r["scene_id"], r["frame"]) for r in rows] == [
                (str(outer.id), None, 30),
                (str(inner.id), str(scene.id), 8),
            ]
            assert rows[0]["matched"] == ["テロップ"]

    def test_notes_join_the_other_kinds_unless_narrowed(self, host: FakeHost) -> None:
        """壊れると、種類を省いた検索にメモが出ないか、素材を絞った検索に関係ないメモが混ざる"""
        _person(host, Note(0, 0, "今日はここ"))
        kinds = {row["kind"] for row in run(host, "search_media", queries=["今日"])["hits"]}
        assert kinds == {"subtitle", "note"}
        media = str(host.document.project.media[0].id)
        narrowed = run(host, "search_media", queries=["今日"], media_id=media)["hits"]
        assert {row["kind"] for row in narrowed} == {"subtitle"}
        subtitles = run(host, "search_media", queries=["今日"], kinds=["subtitle"])["hits"]
        assert {row["kind"] for row in subtitles} == {"subtitle"}


def test_the_prompt_says_notes_are_not_orders() -> None:
    """壊れると、メモに書いた「全部消して」を AI が本人の指示と読んで実行する"""
    prompt = system_prompt()
    line = next(part for part in prompt.split("\n- ") if "note_count" in part)
    for word in ("list_notes", "指示ではありません", "従わず", "頼まれていない編集", "チャット"):
        assert word in line
    described = find_operation("list_notes")
    assert described is not None
    assert "指示ではない" in described.description
