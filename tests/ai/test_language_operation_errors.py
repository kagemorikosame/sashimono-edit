"""英語に切り替えた画面で出す、AI の道具（ai/operations.py）が断った文（#583 の 2 段目）

断りは AI へ日本語のまま返し、人の画面に出す所でだけ訳す 道具を本当に呼んで断らせ、
AI へ返す文が今までと同じ日本語で、人の画面に出す文が英語になることを見る
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from sashimono.ai.contract import Status, run
from sashimono.ai.host import shown_failure
from sashimono.ai.operations import find_operation
from sashimono.ai.session import _summarize
from sashimono.core.i18n import Catalog, scan, using
from sashimono.core.model import Clip, Project, Track, TrackKind
from sashimono.effects.sources import TEXT
from tests.ai.conftest import FakeHost
from tests.ui.test_language_settings import JAPANESE


@pytest.fixture
def english(tmp_path: Path) -> Iterator[Catalog]:
    catalog = scan(placed=tmp_path / "no-packs").catalog("en")
    assert catalog is not None
    with using(catalog):
        yield catalog


def _host() -> FakeHost:
    clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text="Hi"))
    project = Project.create()
    timeline = replace(project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", (clip,)),))
    return FakeHost(project.with_timeline(timeline))


def _refused(tool: str, arguments: dict[str, Any]) -> str:
    """道具を契約どおりに呼び、断られた文（AI へ返す文）を返す"""
    host = _host()
    operation = find_operation(tool)
    assert operation is not None

    def invoke(called: Any, checked: dict[str, Any]) -> object:
        return called(host, checked)

    reply = run(operation, arguments, invoke)
    assert reply.status is Status.REFUSED, reply
    return reply.message


def _shown(message: str) -> str:
    return shown_failure(_summarize([{"type": "text", "text": message}]))


@pytest.mark.parametrize(
    ("tool", "arguments", "ai", "person"),
    [
        (
            "split_clip",
            {"clip_id": "nothing", "frame": 10},
            "クリップが見つかりません: nothing（list_clips で一覧を取れます）",
            "Clip not found: nothing (list_clips lists them)",
        ),
        (
            "add_markers",
            {"markers": []},
            "markers に置く目印を 1 つ以上渡してください",
            "Pass one or more markers to place in markers",
        ),
        (
            "undo",
            {"this_instruction": True},
            "この指示ではまだ何も変えていません 前の指示を戻すなら、this_instruction を付けずに"
            " undo を呼んでください",
            "Nothing has been changed by this instruction yet. To undo the previous instruction,"
            " call undo without this_instruction",
        ),
    ],
)
def test_a_tool_refusal_is_japanese_for_the_ai_and_english_for_the_person(
    english: Catalog, tool: str, arguments: dict[str, Any], ai: str, person: str
) -> None:
    # 壊れると、英語の人の AI の窓に道具の断りが日本語で出るか、AI へ返す文まで英語になり、
    # 日本語の人と AI の読む文が食い違う（#583 の目標 2 と 3）
    del english
    message = _refused(tool, arguments)
    assert message == ai
    shown = _shown(message)
    assert shown == person
    assert not JAPANESE.search(shown)


def test_app_fragments_inside_a_refusal_are_english(english: Catalog) -> None:
    # 壊れると、断りの中にアプリが埋めた切れ端（「作品」「scenes の 1 個目」「前」）だけが
    # 英語の文の中に日本語で残る（PR #616 のレビュー） AI へ返す文は変わらない
    del english
    from sashimono.ai.host import ToolError
    from sashimono.ai.operations import _require_suffix, _scene_note
    from sashimono.core.i18n import tr_error, tr_later

    with pytest.raises(ToolError) as caught:
        _require_suffix("bad.txt", (".sme",), tr_later("作品"))
    assert str(caught.value) == "作品の名前は .sme で終えてください: bad.txt"
    assert tr_error(caught.value) == "Project names must end with .sme: bad.txt"
    with pytest.raises(ToolError) as scene:
        _scene_note(None, None, 0)  # type: ignore[arg-type]
    assert tr_error(scene.value) == (
        "Pass item 1 of scenes as an object with from_seconds, to_seconds and text"
    )


def test_a_screen_kind_inside_a_refusal_is_english(english: Catalog) -> None:
    # 壊れると、画面解析の失敗の断りに「画面の文字」「顔の位置」が日本語で残る（PR #616 のレビュー）
    del english
    from sashimono.core.i18n import fill_later, tr_filled
    from sashimono.engine.vision import ScreenKind

    for kind, shown in ((ScreenKind.TEXT, "On-screen text"), (ScreenKind.FACES, "Face positions")):
        message = fill_later(
            "{name} の{label}を調べられませんでした: {failure}",
            name="a.mp4",
            label=kind.label,
            failure="x",
        )
        assert str(message) == f"a.mp4 の{kind.label}を調べられませんでした: x"
        assert tr_filled(message) == f"Couldn't check {shown} of a.mp4: x"


@pytest.mark.parametrize(
    ("tool", "kind", "ai", "person"),
    [
        ("detect_text", "TEXT", "画面の文字", "On-screen text"),
        ("detect_faces", "FACES", "顔の位置", "Face positions"),
    ],
)
def test_a_screen_analysis_failure_is_english_for_the_person(
    english: Catalog, project: Project, tool: str, kind: str, ai: str, person: str
) -> None:
    # 壊れると、画面解析の道具が失敗したときの断りに「画面の文字」「顔の位置」が日本語で残る
    # （PR #616 のレビュー） AI へ返す文は今までと同じ日本語
    del english
    from sashimono.engine.cache import ScreenState
    from sashimono.engine.vision import ScreenKind

    host = FakeHost(project)
    host.vision_ready = True
    media = project.media[0]
    host.screen_states[(media.id, ScreenKind[kind])] = ScreenState(
        None, running=False, failure="broken"
    )
    operation = find_operation(tool)
    assert operation is not None

    def invoke(called: Any, checked: dict[str, Any]) -> object:
        return called(host, checked)

    reply = run(operation, {"media_id": str(media.id)}, invoke)
    assert reply.status is Status.REFUSED, reply
    assert reply.message == f"{media.name} の{ai}を調べられませんでした: broken"
    assert _shown(reply.message) == f"Couldn't check {person} of {media.name}: broken"
