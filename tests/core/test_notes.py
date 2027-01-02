"""タイムラインのメモの土台（#690） 置く・直す・消す・編集に付いていく・保存"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from sashimono.core.chapters import chapters_of
from sashimono.core.commands import (
    NOTE_TEXT_LIMIT,
    AddClip,
    AddNotes,
    AddScene,
    AddTrack,
    Author,
    Command,
    Document,
    InScene,
    InsertGap,
    RemoveClip,
    RemoveNotes,
    RippleCut,
    UpdateNote,
    new_scene,
)
from sashimono.core.commands.project_format import SetFrameRate
from sashimono.core.io import (
    AVIUTL2_FORMAT_VERSION,
    FORMAT_VERSION,
    NOTES_FORMAT_VERSION,
    load_project,
    project_from_dict,
    project_to_dict,
    project_version,
    save_project,
)
from sashimono.core.io.serialize import PRE_UPGRADE_SUFFIX, keep_pre_upgrade_copy
from sashimono.core.model import (
    Clip,
    Effect,
    Marker,
    Note,
    Project,
    StyleGuide,
    Track,
    TrackId,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects.sources import TEXT

SECRET = "ZZだれにも見せない覚え"


def _project(*notes: Note, clips: tuple[tuple[int, int], ...] = ((0, 100), (100, 200))) -> Project:
    placed = tuple(Clip(timeline_start=s, duration=d, source=TEXT.create()) for s, d in clips)
    project = Project.create()
    return project.with_timeline(
        replace(
            project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", placed),), notes=tuple(notes)
        )
    )


def _spans(project: Project) -> list[tuple[int, int, str]]:
    return [(note.frame, note.duration, note.text) for note in project.timeline.notes]


class TestCommands:
    @pytest.mark.parametrize(
        "make",
        [
            lambda note: AddNotes((Note(50, 0, "新しい"), Note(60, 5, "もう 1 つ"))),
            lambda note: UpdateNote(
                replace(note, frame=70, duration=9, text="直した", color="#ffffff")
            ),
            lambda note: UpdateNote(replace(note, ai_readable=False)),
            lambda note: RemoveNotes((note.id,)),
        ],
    )
    def test_one_undo_brings_everything_back(self, make: object) -> None:
        """壊れると、置く・直す・消すを取り消しても、メモが元の位置や文に戻らない"""
        note = Note(10, 20, "元")
        document = Document(_project(note))
        before = document.project
        assert callable(make)
        document.execute(make(note))
        assert document.project.timeline.notes != before.timeline.notes
        document.undo()
        assert document.project == before

    def test_notes_are_kept_in_the_order_of_time(self) -> None:
        """壊れると、一覧が時刻の順に並ばず、帯の字が次のメモの上に重なる"""
        project = AddNotes((Note(90, 0, "後"), Note(5, 0, "前"))).apply(_project(Note(40, 0, "中")))
        assert [text for _, _, text in _spans(project)] == ["前", "中", "後"]

    def test_several_lines_are_kept(self) -> None:
        """壊れると、複数行で書いた覚え書きの改行が消えるか、Windows の改行が混ざる"""
        project = AddNotes((Note(0, 0, "  1 行目\r\n2 行目\n"),)).apply(_project())
        assert project.timeline.notes[0].text == "1 行目\n2 行目"

    @pytest.mark.parametrize(
        ("note", "reason"),
        [
            (Note(-1, 0, "文"), "位置"),
            (Note(0, -1, "文"), "長さ"),
            (Note(0, 0, " \n "), "空"),
            (Note(0, 0, "あ" * (NOTE_TEXT_LIMIT + 1)), "長すぎ"),
            (Note(0, 0, SECRET, color="red"), "#RRGGBB"),
        ],
    )
    def test_a_bad_note_is_refused_without_repeating_its_text(
        self, note: Note, reason: str
    ) -> None:
        """壊れると、見えないメモや作品の前に出るメモが置ける 断りに本文が入ると AI へ漏れる"""
        with pytest.raises(ValueError, match=reason) as caught:
            AddNotes((note,)).apply(_project())
        assert SECRET not in str(caught.value)

    def test_a_note_with_a_broken_colour_can_still_be_edited(self) -> None:
        """壊れると、手で書いた作品の色の読めないメモを、直すことも動かすこともできない"""
        note = Note(0, 0, "文", color="あお")
        project = UpdateNote(replace(note, frame=9)).apply(_project(note))
        assert project.timeline.notes[0].frame == 9

    def test_unknown_or_repeated_ids_are_refused(self) -> None:
        """壊れると、消えたメモを直したつもりで何も起きず、同じ ID のメモが 2 つできる"""
        note = Note(0, 0, "文")
        for command in (UpdateNote(Note(0, 0, "別")), RemoveNotes((Note(0).id,)), RemoveNotes(())):
            with pytest.raises(ValueError):
                command.apply(_project(note))
        with pytest.raises(ValueError):
            AddNotes((note,)).apply(_project(note))

    def test_labels_never_carry_the_text(self) -> None:
        """壊れると、取り消しの名前を読む AI の道具（get_history）から本文が外へ出る"""
        note = Note(0, 0, SECRET)
        commands: list[Command] = [AddNotes((note,)), UpdateNote(note), RemoveNotes((note.id,))]
        assert all(SECRET not in command.label for command in commands)

    def test_notes_in_a_scene_stay_in_the_scene(self) -> None:
        """壊れると、シーンを開いて置いたメモがメインに出るか、どこにも出ない"""
        project = _project()
        scene = new_scene(project, "場面")
        project = AddScene(scene).apply(project)
        project = InScene(scene.id, AddNotes((Note(3, 0, "中"),))).apply(project)
        assert project.timeline.notes == ()
        assert [note.text for note in project.scenes[0].timeline.notes] == ["中"]


class TestFollowingEdits:
    """残った長さに縮める・全部が消えたらメモも消す（利用者の決定）"""

    def test_removing_what_is_not_the_programme_leaves_the_notes(self) -> None:
        """壊れると、テロップを 1 つ詰めて消しただけで、動いていない映像に貼ったメモがずれる

        番組の時間が抜ける時に付いていくことは test_ripple_layers.py で目印と並べて見る
        """
        project = _project(Note(110, 20, "中"), Note(310, 0, "後ろ"))
        clip = project.timeline.tracks[0].clips[1]
        after = RemoveClip(clip.id, ripple=True, layers=True).apply(project)
        assert after.timeline.notes == project.timeline.notes

    def test_cutting_many_places(self) -> None:
        """壊れると、ジェットカットと無音カットの後に、メモが話した所からずれていく"""
        project = _project(
            Note(5, 0, "切る前"),
            Note(10, 0, "切る頭"),
            Note(0, 100, "全体"),
            Note(12, 5, "全部消える"),
            Note(20, 0, "切る終わり"),
            Note(45, 10, "頭が消える"),
            Note(200, 7, "ずっと後ろ"),
        )
        after = RippleCut(((10, 20), (40, 50))).apply(project)
        assert sorted(_spans(after)) == sorted(
            [
                (5, 0, "切る前"),
                (0, 80, "全体"),
                (10, 0, "切る終わり"),
                (30, 5, "頭が消える"),
                (180, 7, "ずっと後ろ"),
            ]
        )

    def test_cutting_is_undone_in_one_step(self) -> None:
        """壊れると、カットを取り消しても、縮んだメモや消えたメモが戻らない"""
        document = Document(_project(Note(5, 50, "縮む"), Note(12, 3, "消える")))
        before = document.project
        document.execute(RippleCut(((10, 20),)))
        assert len(document.project.timeline.notes) == 1
        document.undo()
        assert document.project == before

    def test_insert_paste(self) -> None:
        """壊れると、挿入貼り付けの後、後ろのメモが貼った物の上を指す"""
        project = _project(Note(40, 20, "またぐ"), Note(50, 0, "ちょうど"), Note(10, 40, "手前"))
        after = InsertGap(50, 30).apply(project)
        assert sorted(_spans(after)) == sorted(
            [(40, 50, "またぐ"), (80, 0, "ちょうど"), (10, 40, "手前")]
        )

    def test_a_gap_on_one_track_leaves_the_notes(self) -> None:
        """壊れると、1 本のトラックだけをずらした時に、ほかの中身に貼ったメモまで動く"""
        project = _project(Note(60, 0, "点"))
        track: TrackId = project.timeline.tracks[0].id
        assert _spans(InsertGap(50, 30, (track,)).apply(project)) == [(60, 0, "点")]

    def test_changing_the_frame_rate_keeps_the_time(self) -> None:
        """壊れると、フレームレートを変えた作品のメモが、別の時刻へずれるか長さを失う"""
        project = Project.create()
        rate = project.rate
        assert rate.fps == 30
        project = project.with_timeline(
            replace(project.timeline, notes=(Note(30, 60, "範囲"), Note(60, 1, "短い範囲")))
        )
        after = SetFrameRate(FrameRate(10)).apply(project)
        assert _spans(after) == [(10, 20, "範囲"), (20, 1, "短い範囲")]


class TestSaving:
    def test_reopening_gives_the_same_notes(self, tmp_path: Path) -> None:
        """壊れると、保存して開き直したメモの文・色・印・作者のどれかが変わる"""
        notes = (
            Note(3, 0, "1 行目\n2 行目 <b>"),
            Note(5, 9, "範囲", "#abcdef", ai_readable=False, author=Author.EXTERNAL),
        )
        project = _project(*notes)
        scene = new_scene(project, "場面")
        scene = replace(scene, timeline=replace(scene.timeline, notes=(Note(1, 0, "中"),)))
        project = AddScene(scene).apply(project)
        path = tmp_path / "作品.sme"
        save_project(project, path)
        opened = load_project(path)
        assert opened.timeline.notes == notes
        assert opened.scenes[0].timeline.notes == scene.timeline.notes

    def test_only_a_project_with_notes_moves_to_the_new_version(self) -> None:
        """壊れると、0.2.10 がメモを黙って捨てて開き保存し直した時に全部消える 逆に、メモの無い
        作品まで上げると、前の版で開けなくなる"""
        plain = _project()
        assert project_version(plain) == FORMAT_VERSION
        assert "notes" not in json.dumps(project_to_dict(plain)["timeline"])
        assert project_version(_project(Note(0, 0, "文"))) == NOTES_FORMAT_VERSION == 13
        scene = new_scene(plain, "場面")
        inside = replace(scene, timeline=replace(scene.timeline, notes=(Note(1, 0, "中"),)))
        assert project_version(AddScene(inside).apply(plain)) == NOTES_FORMAT_VERSION
        # 編集の方針にも notes という欄がある メモと取り違えない
        guided = replace(plain, style_guide=StyleGuide(notes="方針の覚え"))
        assert project_version(guided) == FORMAT_VERSION

    def test_the_aviutl_additions_stay_at_twelve_without_notes(self) -> None:
        """壊れると、AviUtl2 の効果だけを使う作品が、開けるはずの 0.2.10 で開けなくなる"""
        project = _project()
        track = project.timeline.tracks[0]
        clip = replace(
            track.clips[0],
            effects=(Effect("fill", params={"keep_luma": True, "manner": "aviutl"}),),
        )
        used = project.with_timeline(replace(project.timeline, tracks=(track.with_clips((clip,)),)))
        assert project_version(used) == AVIUTL2_FORMAT_VERSION == 12
        noted = AddNotes((Note(0, 0, "文"),)).apply(used)
        assert project_version(noted) == NOTES_FORMAT_VERSION

    def test_the_copy_for_older_versions_is_kept(self, tmp_path: Path) -> None:
        """壊れると、前の版で保存した作品にメモを足して上書きした人が、前の版へ戻れない"""
        path = tmp_path / "作品.sme"
        save_project(_project(), path)
        text = path.read_text(encoding="utf-8")
        assert json.loads(text)["version"] == FORMAT_VERSION
        noted = _project(Note(0, 0, "文"))
        copy = keep_pre_upgrade_copy(path, writing=project_version(noted))
        assert copy == tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        assert copy.read_text(encoding="utf-8") == text

    def test_an_old_project_opens_without_notes(self) -> None:
        """壊れると、メモの無い前の版の作品が開けない"""
        written = project_to_dict(_project())
        assert "notes" not in written["timeline"]
        assert project_from_dict(written).timeline.notes == ()

    def test_repeated_ids_and_unknown_authors_still_open(self) -> None:
        """壊れると、手で写して増やしたメモの 1 つを消した時に、写した物まで全部消える"""
        written = project_to_dict(_project(Note(0, 0, "文")))
        entry = written["timeline"]["notes"][0]
        written["timeline"]["notes"] = [entry, {**entry, "author": "未来の何か"}]
        notes = project_from_dict(written).timeline.notes
        assert notes[0].id != notes[1].id
        assert notes[1].author is Author.PERSON


def test_notes_are_not_chapters_and_do_not_lengthen_the_project() -> None:
    """壊れると、自分だけの覚え書きが動画の目次に載るか、メモの分だけ動画が長くなる"""
    plain = _project()
    marked = plain.with_timeline(
        replace(plain.timeline, markers=(Marker(0, "本編"), Marker(150, "後半")))
    )
    noted = marked.with_timeline(
        replace(marked.timeline, notes=(Note(20, 5, "覚え"), Note(9999, 0, "先")))
    )
    assert chapters_of(noted.timeline) == chapters_of(marked.timeline)
    assert noted.duration == marked.duration


def test_adding_tracks_and_clips_keeps_the_notes() -> None:
    """壊れると、トラックとクリップを足す命令がメモを落とし、置いた途端に覚え書きが消える"""
    project = _project(Note(0, 0, "文"))
    track = Track(TrackKind.VIDEO, "V2")
    project = AddTrack(track).apply(project)
    project = AddClip(track.id, Clip(timeline_start=0, duration=9, source=TEXT.create())).apply(
        project
    )
    assert _spans(project) == [(0, 0, "文")]
