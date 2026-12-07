"""字幕の本文と区切りと時刻を直す操作（#503 で operations から切り出した 1 つ目の分野）

どれも素材に付いた字幕（:class:`~sashimono.core.model.Transcript`）を変える取り消せる編集で、
字幕パネルの右クリックと〔時刻を合わせる…〕と同じコマンドを通る 字幕を読む・起こす・置く
（焼き込み）・書き出す操作は、それぞれが頼る補助（区切って返す・解析の待ち・見た目の棚）が
まだ :mod:`sashimono.ai.operations` にあるので、ここへは移していない

名前・説明・スキーマ・安全の印は operations にあった時と 1 文字も変えていない
（``tests/ai/operation_catalog.json``）
"""

from __future__ import annotations

from dataclasses import replace
from fractions import Fraction
from typing import Any

from sashimono.ai.contract import Operation
from sashimono.ai.host import EditorHost, ToolError
from sashimono.ai.ops.common import (
    STRUCTURE,
    WITH_TEXT,
    audio_stream,
    boolean,
    flag_argument,
    integer,
    no_explicit_null,
    project_of,
    require_media,
    schema,
    string,
    string_items,
    whole_number,
    whole_within,
)
from sashimono.ai.ops.common import (
    number as number_schema,
)
from sashimono.ai.outbound import from_arguments
from sashimono.core.commands import (
    Command,
    MergeWithNext,
    ParamPath,
    RemoveSegment,
    SetParam,
    SetSegmentText,
    SetTranscript,
    SplitSegment,
)
from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.model import MediaId, MediaItem, SegmentId, TranscriptSegment
from sashimono.core.projection import source_seconds_at
from sashimono.core.subtitle_timing import (
    BURNED_NOTE,
    OFFSET_MS_RANGE,
    SubtitleTiming,
    burned_copies,
)

__all__ = [
    "CLEAN_SUBTITLES",
    "DELETE_SUBTITLE",
    "MAX_RETIMED_ROWS",
    "MERGE_SUBTITLES",
    "OPERATIONS",
    "REPLACE_SUBTITLE_TEXT",
    "RETIME_SUBTITLES",
    "SET_SUBTITLE_TEXT",
    "SPLIT_SUBTITLE",
    "segment_target",
    "transcript_of",
]

#: :func:`_retime_subtitles` が返す行の数の上限 何百行も返すと会話の費用だけが増える
MAX_RETIMED_ROWS = 20


#: 誤植の組の形 断りの文に埋める 波括弧を訳す文に直に書くと、書式の埋め込みと読まれて訳せない
_PAIR_SHAPE = fill_later(
    '{{"from": {label}, "to": {more}}}', label=tr_later("誤"), more=tr_later("正")
)


def _audio() -> dict[str, Any]:
    """音声の番号の引数 字幕は音声ごとに別なので、どの操作も同じ説明で受ける

    操作ごとに新しい辞書を作る 1 つを使い回すと、受け口がスキーマに手を入れたとき
    （OpenAPI へ書き出す道具が説明を足すなど）に、ほかの操作の引数まで変わる
    """
    return integer(
        "音声の番号（1 から タイムラインの「音声 N」と同じ） 省くと 1 本目 字幕は音声ごとに別"
    )


# --- 本文 ---


def _set_subtitle_text(host: EditorHost, arguments: dict[str, Any]) -> object:
    project = project_of(host)
    media = require_media(project, str(arguments.get("media_id", "")))
    segment_id = str(arguments.get("segment_id", ""))
    text = str(arguments.get("text", ""))
    stream = audio_stream(media, arguments)
    host.apply_commands(
        [SetSegmentText(media.id, SegmentId(segment_id), text, stream=stream)],
        tr_later("字幕を編集"),
    )
    return {"segment_id": segment_id, "text": text}


def _replace_subtitle_text(host: EditorHost, arguments: dict[str, Any]) -> object:
    """字幕の本文の「誤 → 正」をまとめて置き換える 字幕と、字幕から置いたテキストの両方

    字幕から置いたテキスト（焼き込み）は、出どころの印（:class:`SubtitleOrigin`）が直した
    字幕の行を指すクリップだけ 字幕だけを直すと、焼き込んだ文字に誤植が残る 本文の一致で
    探すと、手で書いたタイトルがたまたま同じ本文だと書き換えてしまう 印の無い前の版の
    焼き込みは直さず、数を返事に添える 1 回の取り消しで全部戻る
    """
    pairs_raw = arguments.get("pairs") or []
    if not isinstance(pairs_raw, list) or not pairs_raw:
        raise ToolError(fill_later("pairs に [{pair}, …] を渡してください", pair=_PAIR_SHAPE))
    pairs: list[tuple[str, str]] = []
    for index, entry in enumerate(pairs_raw):
        if not isinstance(entry, dict) or not isinstance(entry.get("from"), str):
            raise ToolError(
                fill_later("pairs の各組は {pair} です（from は文字で渡します）", pair=_PAIR_SHAPE)
            )
        if not entry["from"]:
            raise ToolError(
                fill_later("pairs の各組は {pair} です（from は空にできません）", pair=_PAIR_SHAPE)
            )
        replacement = entry.get("to", "")
        if not isinstance(replacement, str):
            # null を空の文字と読むと、誤植の言葉を字幕から黙って消す 消したいときは
            # to を省くか空の文字を渡してもらう
            raise ToolError(
                fill_later(
                    "pairs の {value} 組目の to は文字で渡してください（{type_name} "
                    "が来ました 消すなら空の文字）",
                    value=index + 1,
                    type_name=type(replacement).__name__,
                )
            )
        pairs.append((entry["from"], replacement))

    project = project_of(host)
    targets: list[tuple[MediaItem, int]] = []
    if arguments.get("media_id"):
        media = require_media(project, str(arguments["media_id"]))
        streams = (
            [media.transcript_stream(audio_stream(media, arguments))]
            if arguments.get("audio") is not None
            else [index for index, _ in media.transcripts]
        )
        targets = [(media, stream) for stream in streams]
    else:
        targets = [(item, index) for item in project.media for index, _ in item.transcripts]

    counts = [0] * len(pairs)

    def fixed(text: str, *, counted: bool = True) -> str:
        for number, (before, after) in enumerate(pairs):
            found = text.count(before)
            if found:
                if counted:
                    counts[number] += found
                text = text.replace(before, after)
        return text

    commands: list[Command] = []
    # 直した字幕の行 ID から、その字幕の素材と音声へ
    renamed: dict[SegmentId, tuple[MediaId, int]] = {}
    old_texts: set[str] = set()
    for media, stream in targets:
        transcript = media.transcript_for(stream)
        if transcript is None:
            continue
        segments = []
        changed = False
        for segment in transcript.segments:
            text = fixed(segment.text)
            if text != segment.text:
                renamed[segment.id] = (media.id, stream)
                old_texts.add(segment.text.strip())
                segment = segment.with_text(text)
                changed = True
            segments.append(segment)
        if changed:
            updated = replace(transcript, segments=tuple(segments))
            commands.append(SetTranscript(media.id, updated, stream=stream))
    # 焼き込んだテキスト 印が直した字幕の行を指すクリップの本文へ、同じ置き換えを掛ける
    # 焼き込んだ後に手で足した言葉も残る（字幕の新しい本文で丸ごと上書きしない）
    burned = 0
    unmarked = 0
    for track in project.timeline.tracks:
        for clip in track.clips:
            if clip.source is None or clip.source.kind != "text":
                continue
            text = str(clip.source.params.get("text", ""))
            origin = clip.subtitle_origin
            if origin is None:
                # 印の無い前の版の焼き込みかもしれない 手で書いた物と見分けられないので直さない
                if text.strip() in old_texts:
                    unmarked += 1
                continue
            owner = renamed.get(origin.segment_id)
            if owner is None:
                continue
            if origin.media_id is not None and owner != (origin.media_id, origin.stream):
                continue
            new_text = fixed(text, counted=False)
            if new_text != text:
                commands.append(SetParam(ParamPath.of_source(clip.id, "text"), new_text))
                burned += 1
    if commands:
        host.apply_commands(commands, tr_later("字幕の誤植を直す"))
    return {
        "replaced": sum(counts),
        "per_pair": [
            {"from": before, "to": after, "count": count}
            for (before, after), count in zip(pairs, counts, strict=True)
        ],
        "unmatched": [
            before for (before, _), count in zip(pairs, counts, strict=True) if not count
        ],
        "burned_text_clips": burned,
        # 本文は直した字幕と同じだが、出どころの印が無いので直さなかったテキスト
        # 印を付ける前の版で焼き込んだ物か、手で書いた物 要るなら set_param で直す
        "unmarked_text_clips": unmarked,
    }


def _clean_subtitles(host: EditorHost, arguments: dict[str, Any]) -> object:
    from sashimono.asr.cleanup import CleanupOptions, clean_transcript

    project = project_of(host)
    media = require_media(project, str(arguments.get("media_id", "")))
    stream = audio_stream(media, arguments)
    transcript = media.transcript_for(stream)
    if transcript is None:
        raise ToolError(fill_later("{name} にはまだ字幕がありません", name=media.name))

    options = CleanupOptions(
        # 整数で確かめる int() で読むと、配列・辞書・null が素の TypeError で漏れ、2.7 は
        # 黙って 2 になる（#515 の壊れた引数の試験で見つけた）
        max_line_chars=whole_number(arguments, "max_line_chars", 20),
        max_lines=whole_number(arguments, "max_lines", 2),
        punctuation=str(arguments.get("punctuation", "keep")),
    )
    cleaned = clean_transcript(transcript, options)
    changed = sum(
        1
        for before, after in zip(transcript.segments, cleaned.segments, strict=False)
        if before.text != after.text
    )
    host.apply_commands([SetTranscript(media.id, cleaned, stream=stream)], tr_later("字幕を整形"))
    return {"changed": changed, "remaining": len(cleaned)}


# --- 分割・結合・削除（字幕パネルの右クリックと同じ #349） ---


def segment_target(
    host: EditorHost, arguments: dict[str, Any]
) -> tuple[MediaItem, SegmentId, int | None]:
    """引数の素材・字幕・音声 字幕が無ければ断る 断る文に素材の名前を書かない

    名前と場所を送らないと決めた人の所でも、断りの文で素材の名前が出ないように
    """
    media = require_media(project_of(host), str(arguments.get("media_id", "")))
    stream = audio_stream(media, arguments)
    transcript = media.transcript_for(stream)
    segment_id = str(arguments.get("segment_id") or "")
    if transcript is None:
        raise ToolError(
            tr_later("この素材のこの音声には字幕がありません（get_subtitles で確かめる）")
        )
    if not any(str(segment.id) == segment_id for segment in transcript.segments):
        raise ToolError(
            fill_later(
                "字幕が見つかりません: {segment_id}（get_subtitles で ID が分かる）",
                segment_id=segment_id,
            )
        )
    return media, SegmentId(segment_id), stream


def transcript_of(
    host: EditorHost, media_id: MediaId, stream: int | None
) -> tuple[TranscriptSegment, ...]:
    media = project_of(host).find_media(media_id)
    transcript = media.transcript_for(stream) if media is not None else None
    return transcript.segments if transcript is not None else ()


def _split_subtitle(host: EditorHost, arguments: dict[str, Any]) -> object:
    """字幕 1 枚を 2 枚に割る 位置は素材の秒（``at_seconds``）か、省けば再生ヘッド"""
    media, segment_id, stream = segment_target(host, arguments)
    if arguments.get("at_seconds") is not None:
        try:
            at = Fraction(str(float(arguments["at_seconds"])))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ToolError(tr_later("at_seconds は素材の中の秒の数です")) from exc
    else:
        found = source_seconds_at(project_of(host), media, stream, host.playhead)
        if found is None:
            raise ToolError(
                tr_later(
                    "再生ヘッドがこの素材のこの音声の上にありません（at_seconds で素材の秒を渡す）"
                )
            )
        at = found
    before = {s.id for s in transcript_of(host, media.id, stream)}
    try:
        host.apply_commands(
            [SplitSegment(media.id, segment_id, at, stream=stream)], tr_later("字幕を分割")
        )
    except ToolError as exc:
        raise ToolError(
            fill_later("{exc}（source_start_seconds と長さの内側の秒を渡す）", exc=exc)
        ) from exc
    added = [str(s.id) for s in transcript_of(host, media.id, stream) if s.id not in before]
    return {"segment_ids": [str(segment_id), *added], "at_seconds": round(float(at), 3)}


def _merge_subtitles(host: EditorHost, arguments: dict[str, Any]) -> object:
    """字幕を次の 1 枚と繋げる（〔次と結合〕） 繋いだ字幕は前の字幕の ID を引き継ぐ"""
    media, segment_id, stream = segment_target(host, arguments)
    before = {str(s.id) for s in transcript_of(host, media.id, stream)}
    host.apply_commands(
        [MergeWithNext(media.id, segment_id, stream=stream)], tr_later("字幕を結合")
    )
    after = {str(s.id) for s in transcript_of(host, media.id, stream)}
    return {"segment_id": str(segment_id), "merged": sorted(before - after)}


def _delete_subtitle(host: EditorHost, arguments: dict[str, Any]) -> object:
    """字幕 1 枚を消す（字幕パネルの〔削除〕） 素材に付いた字幕なので、どの置き場所からも消える"""
    media, segment_id, stream = segment_target(host, arguments)
    host.apply_commands(
        [RemoveSegment(media.id, segment_id, stream=stream)], tr_later("字幕を削除")
    )
    return {"deleted": str(segment_id)}


# --- 時刻を声に合わせる（#426） ---


def _retime_subtitles(host: EditorHost, arguments: dict[str, Any]) -> object:
    """字幕の行の時刻を声に合わせ、ずらす（字幕パネルの〔時刻を合わせる…〕 #426）

    文言・語の時刻・話者は変えない 寄せるのに解析済みの波形を使い、無ければ断る（寄せずに
    ずらすだけで返すと、声に合わせたつもりの字幕がずれたまま残る）
    """
    from sashimono.engine.audio.voice_edges import loudness_of_waveform, retime_command

    media = require_media(project_of(host), str(arguments.get("media_id", "")))
    stream = audio_stream(media, arguments)
    transcript = media.transcript_for(stream)
    if transcript is None or not transcript.segments:
        raise ToolError(
            tr_later("この素材のこの音声には字幕がありません（get_subtitles で確かめる）")
        )
    timing = SubtitleTiming(
        fit_to_voice=flag_argument(arguments, "fit_voice", True),
        start_offset_ms=whole_within(arguments, "start_offset_ms", 0, OFFSET_MS_RANGE),
        end_offset_ms=whole_within(arguments, "end_offset_ms", 0, OFFSET_MS_RANGE),
    )
    no_explicit_null(arguments, "segment_ids")
    raw = arguments.get("segment_ids")
    if raw is not None and not isinstance(raw, list):
        raise ToolError(
            tr_later("segment_ids は字幕の ID（get_subtitles の segment_id）の配列で渡してください")
        )
    # 空の配列は「選んだ行が無い」 全部の行と読むと、頼まれていない行まで動く
    only = {SegmentId(s) for s in string_items(raw, "segment_ids")} if raw is not None else None
    if only is not None:
        known = {s.id for s in transcript.segments}
        missing = sorted(str(s) for s in only - known)
        if missing:
            raise ToolError(
                fill_later(
                    "字幕が見つかりません: {names}（get_subtitles で ID が分かる）",
                    names=", ".join(missing),
                )
            )
    loudness = None
    if timing.fit_to_voice:
        waveform = host.waveform(media, stream)
        if waveform is None:
            raise ToolError(
                tr_later("この音声の波形の解析がまだ終わっていません 少し待ってください")
            )
        loudness = loudness_of_waveform(waveform)
    command = retime_command(media.id, transcript, timing, loudness, stream=stream, only=only)
    if command is None:
        return {"moved": 0, "segments": []}
    host.apply_commands(
        [command], fill_later("字幕の時刻を合わせる: {count} 行", count=len(command.times))
    )
    before = {s.id: s for s in transcript.segments}
    burned = burned_copies(
        project_of(host), media.id, media.transcript_stream(stream), [t[0] for t in command.times]
    )
    notes = {"burned_unchanged": burned, "note": BURNED_NOTE.format(count=burned)} if burned else {}
    return {
        **notes,
        "moved": len(command.times),
        # 返事の上限に収める 動いた量は先頭の数行で分かる
        "segments": [
            {
                "segment_id": str(segment_id),
                "start_delta_seconds": round(float(start - before[segment_id].start), 3),
                "end_delta_seconds": round(float(end - before[segment_id].end), 3),
            }
            for segment_id, start, end in command.times[:MAX_RETIMED_ROWS]
        ],
    }


# --- 操作 ---

SET_SUBTITLE_TEXT = Operation(
    name="set_subtitle_text",
    description="字幕 1 枚の本文を書き換える 素材に紐付くので全出現箇所に反映される",
    schema=schema(
        {
            "media_id": string("素材"),
            "segment_id": string("字幕"),
            "text": string("新しい本文"),
            "audio": _audio(),
        },
        ["media_id", "segment_id", "text"],
    ),
    handler=_set_subtitle_text,
    sends=WITH_TEXT,
    preview=from_arguments(),
    writes=True,
)

REPLACE_SUBTITLE_TEXT = Operation(
    name="replace_subtitle_text",
    description=(
        "字幕の本文の「誤 → 正」をまとめて置き換える 字幕と、字幕から置いたテキスト"
        "（焼き込み）の両方を直し、1 回の取り消しで戻る 置き換えた数と、当たらなかった組を返す"
        " 焼き込みは字幕から置いた印のあるテキストだけを直す 印の無い前の版の焼き込みは"
        "直さず unmarked_text_clips に数える"
    ),
    schema=schema(
        {
            "pairs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"from": {"type": "string"}, "to": {"type": "string"}},
                    "required": ["from", "to"],
                },
                "description": "置き換える組 [{from: 誤, to: 正}, …] 前から順に当てる",
            },
            "media_id": string("絞り込む素材（省けば全部）"),
            "audio": integer("絞り込む音声の番号（1 から media_id と一緒に）"),
        },
        ["pairs"],
    ),
    handler=_replace_subtitle_text,
    sends=WITH_TEXT,
    preview=from_arguments("from", "to"),
    writes=True,
)

CLEAN_SUBTITLES = Operation(
    name="clean_subtitles",
    description="フィラー語を落とし、改行位置を整える",
    schema=schema(
        {
            "media_id": string("素材"),
            "max_line_chars": integer("1 行の文字数（0 で折り返さない）"),
            "max_lines": integer("行数の上限"),
            "punctuation": string("keep / space / strip"),
            "audio": _audio(),
        },
        ["media_id"],
    ),
    handler=_clean_subtitles,
    sends=STRUCTURE,
    writes=True,
)

SPLIT_SUBTITLE = Operation(
    name="split_subtitle",
    description=(
        "字幕 1 枚を 2 枚に割る（字幕パネルの〔再生ヘッドで分割〕） 位置は素材の中の秒"
        "（get_subtitles の source_start_seconds と同じ数え方） 省くと再生ヘッドの所"
        " 本文は言葉の時刻があればその境目、無ければ長さの比で分ける 返す segment_ids は前と後"
    ),
    schema=schema(
        {
            "media_id": string("素材"),
            "segment_id": string("字幕（get_subtitles の segment_id）"),
            "audio": _audio(),
            "at_seconds": number_schema("割る所（素材の中の秒）"),
        },
        ["media_id", "segment_id"],
    ),
    handler=_split_subtitle,
    sends=STRUCTURE,
    writes=True,
)

MERGE_SUBTITLES = Operation(
    name="merge_subtitles",
    description=(
        "字幕を次の 1 枚と繋げる（字幕パネルの〔次と結合〕） 本文は空白で繋ぐ"
        " 繋いだ字幕は前の ID のまま 返す merged が消えた次の字幕"
    ),
    schema=schema(
        {
            "media_id": string("素材"),
            "segment_id": string("字幕（get_subtitles の segment_id）"),
            "audio": _audio(),
        },
        ["media_id", "segment_id"],
    ),
    handler=_merge_subtitles,
    sends=STRUCTURE,
    writes=True,
)

DELETE_SUBTITLE = Operation(
    name="delete_subtitle",
    description=(
        "字幕 1 枚を消す（字幕パネルの〔削除〕） 素材に付いた字幕なので、その素材を置いた"
        "どの所からも消える 焼き込んだテキストは消えない 取り消し 1 回で戻る"
    ),
    schema=schema(
        {
            "media_id": string("素材"),
            "segment_id": string("字幕（get_subtitles の segment_id）"),
            "audio": _audio(),
        },
        ["media_id", "segment_id"],
    ),
    handler=_delete_subtitle,
    sends=STRUCTURE,
    writes=True,
)

RETIME_SUBTITLES = Operation(
    name="retime_subtitles",
    description=(
        "字幕の行の頭と終わりを声に合わせ、好みの分だけずらす（字幕パネルの〔時刻を合わせる…〕）"
        " 文言・語の時刻・話者は変えない 字幕が声より早く出る・遅く消えるときに使う"
        " 寄せるのは前後 0.5 秒の声の出だしと終わりまで ずらす量は今の時刻から数える"
        "（2 回当てると 2 回ずれる） 次の行の頭は越えない 取り消し 1 回で戻る"
        " 返す segments は動いた行の頭と終わりの差（秒 先頭の 20 行まで）"
        " 焼き込んだテキストは付いてこない（burned_unchanged に数を返す 焼き込み直す）"
    ),
    schema=schema(
        {
            "media_id": string("素材"),
            "audio": _audio(),
            "fit_voice": boolean("声の出だしと終わりへ寄せる（既定 true 波形の解析が要る）"),
            "start_offset_ms": integer("頭をずらすミリ秒 負は早く出す（-1000〜2000 既定 0）"),
            "end_offset_ms": integer("終わりをずらすミリ秒 正は遅く消す（-1000〜2000 既定 0）"),
            "segment_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "合わせる字幕の ID（get_subtitles の segment_id） 省けば全部",
            },
        },
        ["media_id"],
    ),
    handler=_retime_subtitles,
    sends=STRUCTURE,
    writes=True,
)

#: この分野の操作 並びは operations の一覧で AI に見せる順とは別（そちらは前の並びを保つ）
OPERATIONS: tuple[Operation, ...] = (
    SET_SUBTITLE_TEXT,
    REPLACE_SUBTITLE_TEXT,
    CLEAN_SUBTITLES,
    SPLIT_SUBTITLE,
    MERGE_SUBTITLES,
    DELETE_SUBTITLE,
    RETIME_SUBTITLES,
)
