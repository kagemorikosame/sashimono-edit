"""外から渡る壊れた引数で、操作が素の例外を漏らさず、断ったときは作品を変えないこと（#515）

0.2.8 から外の AI（MCP）と CLI が、契約の口（:meth:`Registry.call`）で操作を名前で呼ぶ
引数は外の呼び手が組むので、型違い・巨大な文字や配列・入れ子・NaN・知らない欄・null のどれでも
来うる 答えは :class:`Reply` の 4 つの status のどれかで、素の例外が漏れると、受け口のプロセスが
止まるか、理由の分からない失敗が呼び手に返る 断ったのに作品が変わっていると、取り消しの段に
載らない変更が残る

流すのは、外へ出す読み取り（:data:`QUIET_READS`）と、取り消せる編集のうち字幕の 7 操作
承認と取り消しの段（ブリッジ）は通さず、操作を直に動かす 引数の扱いは操作の中にあり、
ブリッジは引数を見ないので、ここで漏れなければブリッジ越しでも漏れない
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sashimono.ai.contract import Operation, Reply, Status, allowing
from sashimono.ai.operations import QUIET_READS, REGISTRY
from sashimono.ai.ops import subtitles
from sashimono.core.model import MediaItem, Transcript
from tests.ai.conftest import FakeHost, make_loaded

_SUBTITLE_EDITS = tuple(sorted(operation.name for operation in subtitles.OPERATIONS))
_NAMES = tuple(sorted(QUIET_READS)) + _SUBTITLE_EDITS

#: 引数の値 JSON で来うる物を、壊れ方の偏りを付けて作る
_SCALARS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-(2**70), 2**70),
    st.sampled_from([0, -1, 1, 2**31, -(2**63), 10**30]),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=12),
    st.sampled_from(["", " ", "-1", "1/0", "NaN", "Infinity", "\x00", "\ud800", "x" * 100_000]),
)
_VALUES = st.recursive(
    _SCALARS,
    lambda inner: st.one_of(
        st.lists(inner, max_size=4),
        st.dictionaries(st.text(max_size=6), inner, max_size=4),
        # 巨大な配列 1 つ 要素ごとに重い処理をすると、1 回の呼び出しで固まる
        st.just(list(range(20_000))),
    ),
    max_leaves=10,
)


def _valid(host: FakeHost) -> dict[str, Any]:
    """字幕の操作が受ける、正しい形の値の見本 これを壊して渡す（壊さない欄は奥の段まで届く）"""
    media = host.document.project.media[0]
    assert media.transcript is not None
    segments = media.transcript.segments
    return {
        "media_id": str(media.id),
        "segment_id": str(segments[0].id),
        "segment_ids": [str(segment.id) for segment in segments[:2]],
        "text": "直した",
        "at_seconds": 1.0,
        "replacements": [{"from": "a", "to": "b"}],
    }


def _direct(host: FakeHost) -> Any:
    def invoke(operation: Operation, arguments: dict[str, Any]) -> object:
        return operation(host, arguments)

    return invoke


def _state(host: FakeHost) -> tuple[object, ...]:
    return (
        host.document.project,
        host.document.undo_label,
        host.playhead,
        host.selected_clips,
        host.clipboard,
        host.active_scene,
    )


@settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(data=st.data(), name=st.sampled_from(_NAMES))
def test_broken_arguments_come_back_as_replies(
    video_media: MediaItem, transcript: Transcript, data: st.DataObject, name: str
) -> None:
    """外の呼び手の壊れた引数 1 つで素の例外が漏れると、受け口のプロセスが止まるか、理由の
    分からない失敗が返る 断ったのに作品が変わると、取り消しの段に載らない変更が残る
    """
    host = FakeHost(make_loaded(video_media, transcript))
    operation = REGISTRY.find(name)
    assert operation is not None
    known = list(operation.schema.get("properties", {}))
    arguments: object
    shape = data.draw(st.sampled_from(["壊した見本", "任意の辞書", "辞書でない物"]))
    if shape == "壊した見本":
        sample = {key: value for key, value in _valid(host).items() if key in known}
        broken = data.draw(st.sampled_from([*known, "知らない欄"])) if known else "知らない欄"
        sample[broken] = data.draw(_VALUES)
        arguments = sample
    elif shape == "任意の辞書":
        keys = st.sampled_from(known) | st.text(max_size=6) if known else st.text(max_size=6)
        arguments = data.draw(st.dictionaries(keys, _VALUES, max_size=5))
    else:
        arguments = data.draw(_VALUES.filter(lambda value: not isinstance(value, dict)))
    exposed = allowing(QUIET_READS) if name in QUIET_READS else None
    before = _state(host)
    reply = REGISTRY.call(name, arguments, _direct(host), exposed)
    assert isinstance(reply, Reply)
    assert reply.status in set(Status)
    if not reply.ok:
        assert reply.message, "断りの文が空だと、呼び手は直し方を読み取れない"
        assert _state(host) == before, f"{name} が断ったのに作品か画面の状態が変わった"
    if name in QUIET_READS:
        # 読み取りは通っても断っても何も変えない
        assert _state(host) == before, f"{name} が読み取りなのに状態を変えた"


@pytest.mark.parametrize(
    ("name", "key", "value"),
    [
        pytest.param("clean_subtitles", "max_line_chars", [1, 2], id="1 行の字数に配列"),
        pytest.param("clean_subtitles", "max_lines", "2", id="行の数に文字"),
        pytest.param("clean_subtitles", "max_lines", 2.5, id="行の数に小数"),
        pytest.param("get_subtitles", "audio", {"a": 1}, id="音声の番号に辞書"),
    ],
)
def test_found_holes_are_refusals(
    video_media: MediaItem, transcript: Transcript, name: str, key: str, value: object
) -> None:
    """#515 の試験で見つけた漏れ どれも int() で読んでいて、配列・辞書・null は素の TypeError で
    漏れていた 小数は黙って切り捨てられ、頼んだのと違う行の数で整えていた null は省いたときと
    同じ既定に読む（ほかの整数の引数と同じ :func:`whole_number` の決まり）
    """
    host = FakeHost(make_loaded(video_media, transcript))
    arguments = {"media_id": _valid(host)["media_id"], key: value}
    exposed = allowing(QUIET_READS) if name in QUIET_READS else None
    before = _state(host)
    reply = REGISTRY.call(name, arguments, _direct(host), exposed)
    assert reply.status is Status.REFUSED
    assert key in reply.message
    assert _state(host) == before


def test_every_subtitle_edit_is_covered() -> None:
    """字幕の操作を足したのに一覧に入らないと、その操作だけ壊れた引数を試さないまま外へ出る"""
    assert len(_SUBTITLE_EDITS) == 7
    assert all(REGISTRY.find(name) is not None for name in _NAMES)
