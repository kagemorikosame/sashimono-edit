"""字幕の編集コマンドと、タイムラインへの焼き込み

字幕は素材（:class:`~sashimono.core.model.MediaItem`）に属するので、ここの操作は
どれもタイムラインを触らない 1 か所直せば、その素材を使っているすべての箇所に
同時に反映される 素材を 3 回置いていても、直すのは 1 回で済む

例外は :func:`burn_subtitles` で、これだけはタイムラインへテキストを並べる
書き出し先が字幕に対応していない場合や、装飾を凝りたい場合の逃げ道
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import NamedTuple

from sashimono.core.commands.base import Command
from sashimono.core.commands.edit import AddClip, AddTrack
from sashimono.core.commands.fixed import with_fixed_items
from sashimono.core.commands.layers import new_layer, places_mixed
from sashimono.core.i18n import tr_later
from sashimono.core.model import (
    Clip,
    GeneratedSource,
    MediaId,
    Project,
    SegmentId,
    SubtitleOrigin,
    Track,
    TrackKind,
    Transcript,
    TranscriptSegment,
    new_clip_id,
    new_effect_id,
)
from sashimono.core.projection import ProjectedSubtitle, project_timeline

__all__ = [
    "MergeWithNext",
    "RemoveSegment",
    "RenameSpeaker",
    "RetimeSegments",
    "SetSegmentSpeaker",
    "SetSegmentText",
    "SplitSegment",
    "SubtitleLook",
    "SubtitleTemplate",
    "Voice",
    "burn_defaults",
    "burn_subtitles",
    "subtitle_voices",
    "subtitle_wrap_width",
    "voice_label",
]

#: 焼き込むテキストオブジェクトで、本文を入れるパラメータ名
TEXT_PARAM = "text"

#: 焼き込むテキストの既定の見た目（1080p のとき） 大きさ・画面の中央からの縦位置
#: （上が正）・縁取りの太さ 画面の下から 160px に、縁取りを付けて読めるように置く
_BURN_AT_1080 = {"size": 48.0, "pos_y": -380.0, "border_width": 4.0}


def burn_defaults(height: int, wrap_width: float = 0.0) -> dict[str, float]:
    """焼き込むテキストの既定の見た目 画面の高さ ``height`` に合わせて縮める

    画素の値のまま使うと、720p の作品では縦位置 -380 が画面の下端（-360）より下になり、
    焼き込んだ字幕がプレビューにも書き出しにも出ない 1080p の値を高さの比で縮めて、
    どの解像度でも画面の同じ所に同じ大きさで出す

    ``wrap_width`` は折り返しの幅（画面の画素 #249） 0 なら折り返さない 字幕として作る
    クリップだけが画面の幅に合わせた値を渡す（本人の設定 ``Preferences.subtitle_wrap``）
    長い字幕が画面からはみ出して切れるのを、知らない人ほど困るため
    """
    scale = max(1, height) / 1080
    look = {name: value * scale for name, value in _BURN_AT_1080.items()}
    if wrap_width > 0:
        look["wrap_width"] = float(wrap_width)
    return look


def subtitle_wrap_width(width: int, percent: int) -> float:
    """字幕の折り返しの幅 画面の幅 ``width`` の ``percent`` % 0 以下なら折り返さない"""
    return max(0.0, float(width) * percent / 100.0)


@dataclass(frozen=True, slots=True)
class SetSegmentText(Command):
    """字幕 1 枚の本文を書き換える"""

    media_id: MediaId
    segment_id: SegmentId
    text: str
    #: 音声ストリームの番号 ``None`` なら 1 本目（下のコマンドもすべて同じ）
    stream: int | None = None

    @property
    def label(self) -> str:
        return tr_later("字幕を編集")

    def apply(self, project: Project) -> Project:
        transcript, segment = _locate(project, self.media_id, self.segment_id, self.stream)
        updated = transcript.replace_segment(segment.with_text(self.text))
        return _store(project, self.media_id, updated, self.stream)


@dataclass(frozen=True, slots=True)
class SetSegmentSpeaker(Command):
    """字幕の話者を付け替える（#323） 分離が取り違えた行を人と AI が直す

    ``speaker`` が ``None`` なら話者を外す 本文の編集済みの印は変えない（本文は直していない）
    """

    media_id: MediaId
    segment_ids: tuple[SegmentId, ...]
    speaker: str | None
    stream: int | None = None

    @property
    def label(self) -> str:
        return tr_later("話者を変更")

    def apply(self, project: Project) -> Project:
        name = _speaker_value(self.speaker)
        transcript = None
        for segment_id in self.segment_ids:
            # 無い行はここで断る 黙って飛ばすと、直したつもりの行が残る
            transcript, _ = _locate(project, self.media_id, segment_id, self.stream)
        if transcript is None:
            raise ValueError("話者を変える字幕がありません")
        wanted = set(self.segment_ids)
        segments = [replace(s, speaker=name) if s.id in wanted else s for s in transcript.segments]
        return _store(project, self.media_id, _rebuilt(transcript, segments), self.stream)


@dataclass(frozen=True, slots=True)
class RenameSpeaker(Command):
    """話者の名前を付け替える（#323） その素材と音声の、同じ名前の字幕すべて

    分離は「話者 1」のように番号で名前を振る 人の名前に替えると、焼き込みのレイヤーの名前と
    AI の読む字幕にもその名前が出る 替える先が既にある名前なら 2 人を 1 人にまとめる
    （分離が 1 人を 2 人に割ったときの直し方）
    """

    media_id: MediaId
    old: str
    new: str
    stream: int | None = None

    @property
    def label(self) -> str:
        return tr_later("話者の名前を変更")

    def apply(self, project: Project) -> Project:
        name = _speaker_value(self.new)
        if name is None:
            raise ValueError("新しい話者の名前が空です")
        item = project.require_media(self.media_id)
        transcript = item.transcript_for(self.stream)
        if transcript is None:
            raise KeyError(f"素材に字幕が無い: {item.name}")
        if all(s.speaker != self.old for s in transcript.segments):
            raise KeyError(f"その話者の字幕がありません: {self.old}")
        segments = [
            replace(s, speaker=name) if s.speaker == self.old else s for s in transcript.segments
        ]
        return _store(project, self.media_id, _rebuilt(transcript, segments), self.stream)


def _speaker_value(name: str | None) -> str | None:
    """話者の名前をそろえる 前後の空白は落とし、空なら話者なし

    空白だけの名前を残すと、焼き込みのレイヤーが「字幕 」のような見分けの付かない名前になる
    """
    if name is None:
        return None
    return name.strip() or None


@dataclass(frozen=True, slots=True)
class RemoveSegment(Command):
    """字幕 1 枚を消す"""

    media_id: MediaId
    segment_id: SegmentId
    stream: int | None = None

    @property
    def label(self) -> str:
        return tr_later("字幕を削除")

    def apply(self, project: Project) -> Project:
        transcript, segment = _locate(project, self.media_id, self.segment_id, self.stream)
        remaining = [s for s in transcript.segments if s.id != segment.id]
        return _store(project, self.media_id, _rebuilt(transcript, remaining), self.stream)


@dataclass(frozen=True, slots=True)
class SplitSegment(Command):
    """字幕 1 枚を、ソース時刻 ``at`` で 2 枚に割る

    単語タイムスタンプがあればその境界で本文を分ける 無ければ時間の比で分ける
    どちらにしても文の途中で切れることはあるので、割ったあとに手で直せるよう、
    分けた両方に編集済みの印は付けない
    """

    media_id: MediaId
    segment_id: SegmentId
    at: Fraction
    stream: int | None = None

    @property
    def label(self) -> str:
        return tr_later("字幕を分割")

    def apply(self, project: Project) -> Project:
        transcript, segment = _locate(project, self.media_id, self.segment_id, self.stream)
        if not (segment.start < self.at < segment.end):
            raise ValueError(f"分割位置が字幕の内側にない: {self.at}")

        head_text, tail_text = _split_text(segment, self.at)
        head = TranscriptSegment(
            start=segment.start,
            end=self.at,
            text=head_text,
            words=tuple(w for w in segment.words if w.start < self.at),
            speaker=segment.speaker,
            id=segment.id,
        )
        tail = TranscriptSegment(
            start=self.at,
            end=segment.end,
            text=tail_text,
            words=tuple(w for w in segment.words if w.start >= self.at),
            speaker=segment.speaker,
        )
        others = [s for s in transcript.segments if s.id != segment.id]
        return _store(
            project, self.media_id, _rebuilt(transcript, [*others, head, tail]), self.stream
        )


@dataclass(frozen=True, slots=True)
class MergeWithNext(Command):
    """字幕を次の 1 枚と繋げる 認識が細かく割れすぎたときに使う"""

    media_id: MediaId
    segment_id: SegmentId
    stream: int | None = None

    @property
    def label(self) -> str:
        return tr_later("字幕を結合")

    def apply(self, project: Project) -> Project:
        transcript, segment = _locate(project, self.media_id, self.segment_id, self.stream)
        index = transcript.segments.index(segment)
        if index + 1 >= len(transcript.segments):
            raise ValueError("次の字幕が無い")
        following = transcript.segments[index + 1]

        parts = [part for part in (segment.text.strip(), following.text.strip()) if part]
        merged = TranscriptSegment(
            start=segment.start,
            end=following.end,
            # 改行ではなく空白で繋ぐ 折り返しは整形が決めるもので、ここで行を
            # 確定させると、整形を掛け直したときに二重に折り返される
            text=" ".join(parts),
            words=segment.words + following.words,
            speaker=segment.speaker or following.speaker,
            edited=True,
            id=segment.id,
        )
        remaining = [s for s in transcript.segments if s.id not in (segment.id, following.id)]
        return _store(
            project, self.media_id, _rebuilt(transcript, [*remaining, merged]), self.stream
        )


@dataclass(frozen=True, slots=True)
class RetimeSegments(Command):
    """字幕の行の時刻を付け替える（#426 字幕パネルの〔時刻を合わせる…〕）

    ``times`` は ``(行の ID, 頭, 終わり)`` 本文・語の時刻・話者・編集済みの印は変えない
    （時刻を直しただけで本文を直したことにすると、起こし直しで守る行が増える）
    """

    media_id: MediaId
    times: tuple[tuple[SegmentId, Fraction, Fraction], ...]
    stream: int | None = None

    @property
    def label(self) -> str:
        return tr_later("字幕の時刻を合わせる")

    def apply(self, project: Project) -> Project:
        if not self.times:
            raise ValueError("時刻を合わせる字幕がありません")
        item = project.require_media(self.media_id)
        transcript = item.transcript_for(self.stream)
        if transcript is None:
            raise KeyError(f"素材に字幕が無い: {item.name}")
        # 行の ID を 1 度だけ索引にする 行ごとに頭から探すと、全部の行を合わせる命令が行の数の
        # 2 乗で重くなり、長い素材で編集画面が止まる
        known = {s.id for s in transcript.segments}
        for segment_id, start, end in self.times:
            # 無い行はここで断る 黙って飛ばすと、合わせたつもりの行がずれたまま残る
            if segment_id not in known:
                raise KeyError(f"字幕が見つからない: {segment_id}")
            if end < start or start < 0:
                raise ValueError(f"字幕の時刻が逆か負: {start} .. {end}")
        wanted = {segment_id: (start, end) for segment_id, start, end in self.times}
        segments = [
            replace(s, start=wanted[s.id][0], end=wanted[s.id][1]) if s.id in wanted else s
            for s in transcript.segments
        ]
        return _store(project, self.media_id, _rebuilt(transcript, segments), self.stream)


class Voice(NamedTuple):
    """焼き込む字幕の話し手 素材・音声ストリームの番号・話者（#323）

    素材を持たない（シーンの中の）字幕は素材 ``None``・音声 0 にまとめる 話者は字幕に
    付いた名前（:attr:`TranscriptSegment.speaker`） 分離していない字幕は ``None`` で、
    今までどおり素材と音声だけで分かれる マイク 1 本に 2 人が入った素材も、話者を付ければ
    人ごとに別のレイヤーへ入り、同時に話す所で前の字幕が切り詰められなくなる
    """

    media_id: MediaId | None
    stream: int
    speaker: str | None = None


def subtitle_voices(project: Project) -> list[Voice]:
    """タイムラインに字幕が出ている話し手 素材の並び・音声の番号・話者が初めて出た順"""
    voiced = _voiced(project)
    order = {item.id: index for index, item in enumerate(project.media)}
    # 話者は名前の並びではなく初めて出た順 「話者 10」が「話者 2」より前に並ばないように
    appeared: dict[str, int] = {}
    for voice, _ in voiced:
        if voice.speaker is not None:
            appeared.setdefault(voice.speaker, len(appeared))
    found = {voice for voice, _ in voiced}
    return sorted(
        found,
        key=lambda v: (
            order.get(v.media_id, -1) if v.media_id else -1,
            v.stream,
            -1 if v.speaker is None else appeared[v.speaker],
        ),
    )


def voice_label(
    project: Project, voice: Voice, *, with_media: bool = True, with_stream: bool = True
) -> str:
    """話し手の名前 音声が何本もある素材は「音声 N」を、話者が付いていればその名前を添える

    ``with_media`` と ``with_stream`` を偽にすると素材の名前と「音声 N」を省く 焼き込みの
    レイヤーの名前で、同じ素材・同じ音声の話者だけが並ぶときに「字幕 話者 1」と短くする
    何も残らなければ素材の名前
    """
    media = project.find_media(voice.media_id) if voice.media_id is not None else None
    if media is None:
        return " ".join(part for part in ("シーン", voice.speaker) if part)
    known = [s.index for s in media.audio_streams]
    number = known.index(voice.stream) + 1 if voice.stream in known else 1
    voice_part = f"音声 {number}" if len(known) > 1 and with_stream else ""
    parts = (media.name if with_media else "", voice_part, voice.speaker or "")
    return " ".join(part for part in parts if part) or media.name


def _voiced(project: Project) -> list[tuple[Voice, ProjectedSubtitle]]:
    """タイムラインに出る字幕と、その話し手

    話し手は投影した字幕の出どころ（素材と音声）から取る 置いたクリップから素材を
    たどると、置いたシーンの中の字幕はシーンのクリップ（素材を持たない）に当たり、
    シーンの中の別々の話し手が (None, 0) の 1 本にまとまって欠けた（PR #231 の指摘）
    """
    result: list[tuple[Voice, ProjectedSubtitle]] = []
    for subtitle in project_timeline(project):
        speaker = subtitle.segment.speaker
        voice = Voice(None, 0, speaker)
        if subtitle.media_id is not None and project.find_media(subtitle.media_id) is not None:
            voice = Voice(subtitle.media_id, subtitle.stream, speaker)
        result.append((voice, subtitle))
    return result


#: 字幕 1 枚の見た目を作る手（#308） 本文と長さ（フレーム）を受け取り、位置 0 に置く
#: テキストのクリップを返す エイリアス・プリセット・テンプレートの棚の見た目を、着せ替えと同じ
#: 決まり（今の文字と長さを残し、動きを字幕の尺に合わせる）で着せるのに使う 決まりは互換層と
#: プリセットの当て方にあり、コア層からは互換層を読めないので、作る手を外から受け取る
type SubtitleLook = Callable[[str, int], Clip]

#: 焼き込みのひな形 テキストの生成物・写すクリップ・見た目を作る手のどれか
type SubtitleTemplate = GeneratedSource | Clip | SubtitleLook


def burn_subtitles(
    project: Project,
    template: SubtitleTemplate,
    *,
    track_name: str = "字幕",
    text_param: str = TEXT_PARAM,
    voices: Collection[Voice] | None = None,
    segments: Collection[SegmentId] | None = None,
    looks: Mapping[Voice, SubtitleTemplate] | None = None,
) -> list[Command]:
    """いま画面に出る字幕を、テキストオブジェクトとしてタイムラインへ並べる

    投影した結果をそのまま置くので、この時点のカット状態が固定される あとから
    素材を切っても焼き込んだテキストは動かない だから仕上げの最後に使う

    話し手（素材と音声と話者 :class:`Voice`）ごとに別のレイヤー（分ける方式では映像トラック）へ
    入れる 1 本にまとめていたときは、音声 1 と 2 が同時に話している所で前の字幕が
    切り詰められて欠けた 同じ話し手の中で重なる字幕は、前の方を切り詰める
    （1 本のトラックにクリップを重ねられないため）

    ``template`` はテキストの生成物か、ひな形にするテキストのクリップか、見た目を作る手
    （:data:`SubtitleLook`） クリップならフォント・色・位置・縁取り・エフェクトまでそのまま写し、
    本文だけを差し替える ``looks`` は話し手ごとのひな形（#308） 無い話し手は ``template``
    ``voices`` は焼き込む話し手（``None`` なら全部）、``segments`` は焼き込む字幕の ID
    （``None`` なら全部 字幕パネルで選んだ行だけを置くときに渡す）
    コマンドは 1 回の取り消しで全部戻る並び（呼ぶ側がまとめて出す）
    """
    grouped: dict[Voice, list[ProjectedSubtitle]] = {}
    for voice, subtitle in _voiced(project):
        if voices is not None and voice not in voices:
            continue
        if segments is not None and subtitle.segment.id not in segments:
            continue
        if not subtitle.segment.text.strip():
            continue
        grouped.setdefault(voice, []).append(subtitle)
    if not grouped:
        return []

    order = subtitle_voices(project)
    keys = sorted(grouped, key=lambda v: order.index(v) if v in order else len(order))
    same_media = len({voice.media_id for voice in keys}) == 1
    same_stream = len({(voice.media_id, voice.stream) for voice in keys}) == 1
    commands: list[Command] = []
    for voice in keys:
        if len(keys) == 1:
            name = track_name
        else:
            label = voice_label(
                project, voice, with_media=not same_media, with_stream=not same_stream
            )
            name = f"{track_name} {label}"
        if places_mixed(project):
            # 混合の方式ではレイヤーにする 並びの末尾（一番手前）に入るので、動画の上に出る
            # 映像トラックにすると、方式を混合にしたのに字幕だけ別の種類のトラックへ入る
            track = new_layer(project, commands, name=name)
        else:
            track = Track(kind=TrackKind.VIDEO, name=name)
            commands.append(AddTrack(track))
        chosen = looks.get(voice, template) if looks is not None else template
        for start, end, text, segment_id in _laid_out(grouped[voice]):
            clip = _text_clip(chosen, text_param, text, start, end)
            # 出どころの印を付ける 字幕の誤植を直すとき、印のあるクリップだけを一緒に直す
            # （本文の一致で探すと、手で書いた同じ本文のタイトルまで書き換わる）
            origin = SubtitleOrigin(media_id=voice[0], stream=voice[1], segment_id=segment_id)
            commands.append(AddClip(track.id, replace(clip, subtitle_origin=origin)))
    return commands


def _laid_out(subtitles: list[ProjectedSubtitle]) -> list[tuple[int, int, str, SegmentId]]:
    """1 本のトラックへ並べる 重なる字幕は前の方を切り詰める 字幕の行の ID を添える"""
    placed: list[tuple[int, int, str, SegmentId]] = []
    for subtitle in sorted(subtitles, key=lambda s: (s.start_frame, s.end_frame)):
        text = subtitle.segment.text.strip()
        start, end = subtitle.start_frame, subtitle.end_frame
        if placed and start < placed[-1][1]:
            previous_start, _, previous_text, previous_id = placed[-1]
            if start <= previous_start:
                continue
            placed[-1] = (previous_start, start, previous_text, previous_id)
        placed.append((start, end, text, subtitle.segment.id))
    return placed


def _text_clip(
    template: SubtitleTemplate, text_param: str, text: str, start: int, end: int
) -> Clip:
    """字幕 1 枚のテキストのクリップ"""
    if not isinstance(template, (Clip, GeneratedSource)):
        made = template(text, end - start)
        # 位置と長さはここで決める 作る手が長さを取り違えても、字幕の行と同じ所・同じ長さに置く
        # ID も振り直す 同じ手で作った 2 枚が同じ ID を持つと、プロジェクトの検査に断られる
        return replace(
            made,
            id=new_clip_id(),
            timeline_start=start,
            duration=end - start,
            effects=tuple(replace(e, id=new_effect_id()) for e in made.effects),
            after_effects=tuple(replace(e, id=new_effect_id()) for e in made.after_effects),
            link_group=None,
            group_id=None,
        )
    if isinstance(template, Clip) and template.source is not None:
        # ひな形のクリップを写す ID は振り直す（同じ ID が 2 本あるとプロジェクトの検査に
        # 断られ、片方を直したつもりで両方を探し当てる） リンクとグループは外す
        return replace(
            template,
            id=new_clip_id(),
            timeline_start=start,
            duration=end - start,
            source=template.source.with_param(text_param, text),
            effects=tuple(replace(e, id=new_effect_id()) for e in template.effects),
            after_effects=tuple(replace(e, id=new_effect_id()) for e in template.after_effects),
            link_group=None,
            group_id=None,
        )
    source = template.source if isinstance(template, Clip) else template
    assert source is not None
    # 置いたテキストと同じく描画の欄を持たせる 焼き込んだ字幕だけ欄が無いと、
    # 位置を直すのに変形をエフェクトの一覧から探して足すことになる
    return with_fixed_items(
        Clip(
            timeline_start=start,
            duration=end - start,
            source=source.with_param(text_param, text),
        ),
        picture=True,
    )


def _locate(
    project: Project, media_id: MediaId, segment_id: SegmentId, stream: int | None = None
) -> tuple[Transcript, TranscriptSegment]:
    item = project.require_media(media_id)
    transcript = item.transcript_for(stream)
    if transcript is None:
        raise KeyError(f"素材に字幕が無い: {item.name}")
    for segment in transcript.segments:
        if segment.id == segment_id:
            return transcript, segment
    raise KeyError(f"字幕が見つからない: {segment_id}")


def _swap(transcript: Transcript, segment: TranscriptSegment) -> list[TranscriptSegment]:
    return [segment if s.id == segment.id else s for s in transcript.segments]


def _rebuilt(transcript: Transcript, segments: list[TranscriptSegment]) -> Transcript:
    """順序を整えて作り直す

    :class:`Transcript` は開始時刻の昇順を不変条件にしている 時刻を動かす操作で
    並びが崩れるので、呼び出し側が気にせずに済むようここで整える
    """
    ordered = sorted(segments, key=lambda s: (s.start, s.end))
    return Transcript(tuple(ordered), language=transcript.language, model=transcript.model)


def _store(
    project: Project, media_id: MediaId, transcript: Transcript, stream: int | None = None
) -> Project:
    item = project.require_media(media_id)
    return project.replace_media(item.with_transcript(transcript, stream))


def _split_text(segment: TranscriptSegment, at: Fraction) -> tuple[str, str]:
    """本文を分割位置で分ける"""
    text = segment.text.strip()
    if segment.words:
        head = "".join(w.text for w in segment.words if w.start < at).strip()
        tail = "".join(w.text for w in segment.words if w.start >= at).strip()
        if head or tail:
            return head, tail

    if segment.duration <= 0:
        return text, ""
    ratio = (at - segment.start) / segment.duration
    cut = max(0, min(len(text), round(len(text) * float(ratio))))
    return text[:cut].strip(), text[cut:].strip()
