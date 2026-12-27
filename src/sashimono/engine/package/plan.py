"""作品が素材のどこを使い、どのファイルを指すかを数える（#423）

持ち出し用のパッケージに何を入れるかを決める 作品は書き換えない（読むだけ）
パスの付け替え（:func:`map_paths`）も新しい作品を返すだけで、元の作品はそのまま
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

from sashimono.compat.aviutl.catalog import PREFIX as SCRIPT_PREFIX
from sashimono.compat.aviutl.embedded import has_embedded
from sashimono.compat.aviutl.snapshot import embedded_kind
from sashimono.core.i18n import tr_later
from sashimono.core.model import (
    Clip,
    Effect,
    GeneratedSource,
    MediaId,
    MediaItem,
    ParamValue,
    Project,
    Stroke,
    Timeline,
    Track,
)
from sashimono.core.packed import read_windows
from sashimono.core.projection import MAX_SCENE_DEPTH
from sashimono.effects import registry
from sashimono.effects.sources import MODEL_KIND, source_registry
from sashimono.effects.spec import FileSpec, FontSpec
from sashimono.effects.strokes import STROKE
from sashimono.engine.audio.mixer import history_seconds
from sashimono.engine.decode.probe import STILL_SUFFIXES
from sashimono.engine.package.remux import (
    EDITING_CODECS,
    REENCODE_CRF,
    REENCODE_LEAST_PSNR,
    Span,
    reencodable,
    spans_union,
)

__all__ = [
    "EDITING_NAMES",
    "REENCODE_NOTE",
    "REENCODE_NOTE_TEMPLATE",
    "Usage",
    "drawn_script_kinds",
    "editing_media",
    "file_fields",
    "file_paths",
    "folder_kinds",
    "fonts_used",
    "map_model_files",
    "map_paths",
    "media_spans",
    "model_files_used",
    "scripts_used",
    "unknown_kinds",
    "usage",
]


@dataclass(frozen=True, slots=True)
class Usage:
    """作品が外に頼る物の一覧"""

    #: 素材ごとの使う区間 ``None`` はまるごと入れる素材（静止画・範囲を決められない物）
    spans: dict[MediaId, list[Span] | None]
    #: 設定（画像合成・模様・音声波形）が指すファイル 作品に書いてあるままの文字
    files: tuple[str, ...]
    #: テキストが使う書体の名前 パッケージには入れない（配布の許諾が書体ごとに違う）
    fonts: tuple[str, ...]
    #: 使っている AviUtl のスクリプトのファイル（スクリプトの置き場から数えた場所）
    #: 他人の配布物なので入れない（再配布の許諾の問題）
    scripts: tuple[str, ...]


def _timelines(project: Project) -> Iterator[Timeline]:
    """作品の時間軸すべて（本編と場面）"""
    yield project.timeline
    for scene in project.scenes:
        yield scene.timeline


def _clips(project: Project) -> Iterator[tuple[Timeline, Track, Clip]]:
    """作品のクリップすべてと、その時間軸とトラック"""
    for timeline in _timelines(project):
        for track in timeline.tracks:
            for clip in track.clips:
                yield timeline, track, clip


def _all_effects(project: Project) -> Iterator[Effect]:
    """作品の中のエフェクトすべて トラック・クリップ・後の場面・縁取りの層に掛けた物まで"""
    for timeline in _timelines(project):
        for track in timeline.tracks:
            yield from track.effects
            for clip in track.clips:
                yield from clip.effects
                yield from clip.after_effects
                if clip.source is not None:
                    for stroke in clip.source.strokes:
                        yield from stroke.effects


def _sources(project: Project) -> Iterator[GeneratedSource]:
    """作品の生成物（テキスト・図形など）すべて"""
    for _timeline, _track, clip in _clips(project):
        if clip.source is not None:
            yield clip.source


def _specs_of(kind: str, *, source: bool) -> tuple[object, ...] | None:
    """種類の欄の定義 読み込んでいない種類なら ``None``"""
    definition = source_registry.get(kind) if source else registry.get(kind)
    return definition.parameters if definition is not None else None


def _file_names(specs: Iterable[object] | None) -> set[str]:
    """ファイルを指す欄（フォルダを指す欄は除く）の名前 定義が分からなければ空

    読み込んでいないスクリプトの欄はどれがファイルか分からない 推して文字を場所と読むと、
    文に見えて実は場所だった値、またはその逆を取り違えるので、触らない（一覧で知らせる）
    """
    if specs is None:
        return set()
    return {spec.name for spec in specs if isinstance(spec, FileSpec) and not spec.directory}


def media_spans(project: Project, margin: Fraction) -> dict[MediaId, list[Span] | None]:
    """素材ごとの使う区間（秒 素材の原点から） 前後に ``margin`` 秒の余裕を足す

    静止画はどこを使っても同じなので ``None``（まるごと） 使っていない素材は入らない
    前の音を読むエフェクト（リバーブ・ディレイ）を掛けたクリップは、頭より前もその長さだけ入れる
    入れないと別の PC で響きの頭が欠ける 絵を止める時刻（``hold_at``）より後ろは読まない
    """
    by_id = {item.id: item for item in project.media}
    found: dict[MediaId, list[Span] | None] = {}
    for timeline, track, clip in _clips(project):
        if clip.media_id is None or clip.media_id not in by_id:
            continue
        item = by_id[clip.media_id]
        if _is_still(item):
            found[item.id] = None
            continue
        # 止めるのは絵だけで、音は source_in から長さの分を読み続ける（AudioMixer） 絵の読む所と
        # 音の読む所を別々に入れる（#449 の Codex の指摘） 数え方は開いた先で範囲の外を断る確かめ
        # （#445）と 1 つにする ずれると、入れていない所を読む編集が断られずに通る
        windows = read_windows(
            clip,
            timeline,
            sounds=project.plays_sound(track, clip),
            draws=project.draws_picture(track, clip),
            history=history_seconds,
            sample_rate=project.settings.sample_rate,
        )
        if item.id in found and found[item.id] is None:
            continue
        spans = found.setdefault(item.id, [])
        assert spans is not None
        for start, end in windows:
            start = max(Fraction(0), start - margin)
            end = end + margin
            if item.duration > 0:
                end = min(end, item.duration)
            spans.append(Span(start, max(start, end)))
    return {
        key: (spans_union(spans) if spans is not None else None) for key, spans in found.items()
    }


#: 編集用の大きな形式の呼び名（窓と知らせに出す） 無い物は符号の名前のまま出す
EDITING_NAMES = {
    "prores": "ProRes",
    "dnxhd": "DNxHD・DNxHR",
    "rawvideo": "無圧縮",
    "v210": "無圧縮 10bit",
    "v410": "無圧縮 10bit 4:4:4",
    "cfhd": "CineForm",
    "huffyuv": "HuffYUV",
    "ffvhuff": "HuffYUV",
    "utvideo": "Ut Video",
    "magicyuv": "MagicYUV",
}


#: 符号にし直すと何が変わるか（窓と AI の確かめの箱に出す #446）
#: 大きさと差は、ffmpeg で作った 1080p の試験の素材（3 秒）で測った値（PR に記す）
#: 窓は埋める前の形を ``tr`` に通して訳す 埋めた後の文は言語の表の鍵にならない
REENCODE_NOTE_TEMPLATE = tr_later(
    "映像だけを H.264（CRF {crf}）にし直します 色の深さと色差の間引き（10bit 4:2:2 など）"
    "と時刻は元のまま、音は元のまま入れます\n"
    "画質は元と完全には同じになりません 元との差は PSNR 50〜55 dB ほど（目では見分けにくい程度）"
    "で、{psnr:.0f} dB に届かない素材と、小さくならない素材は元のまま入れます\n"
    "大きさの目安は ProRes 422 HQ・DNxHR HQ で元の 1.5〜4 割、無圧縮で数 % です"
    "（絵の細かさで大きく変わります） 符号にし直す分、書き出しに時間が掛かります"
)
REENCODE_NOTE = REENCODE_NOTE_TEMPLATE.format(crf=REENCODE_CRF, psnr=REENCODE_LEAST_PSNR)


def editing_media(project: Project) -> tuple[str, ...]:
    """使っている素材のうち編集用の大きな形式の物（``名前（ProRes）`` の形 #446）

    素材の情報（取り込んだときに読んだ符号の名前）で見る 書き出しの窓を開くたびに
    素材を開き直すと、数十本の素材で窓が出るまで待たされる
    """
    used = media_spans(project, Fraction(0))
    found: list[str] = []
    for item in project.media:
        if item.id not in used:
            continue
        # し直せない素材は並べない 並べると、選んでも元のまま入って「小さくなる」と読んだ人の
        # 見込みが外れる 編集用の映像が 2 本ある素材は、片方がし直せない形（透明を持つ
        # ProRes 4444・RGB・12bit 以上）でも、し直す側（reencode_media）が 2 本と数えて断る
        streams = [stream for stream in item.video_streams if stream.codec in EDITING_CODECS]
        if len(streams) == 1 and reencodable(streams[0].pixel_format):
            codec = streams[0].codec
            found.append(f"{item.name}（{EDITING_NAMES.get(codec, codec)}）")
    return tuple(found)


def _is_still(item: MediaItem) -> bool:
    """どこを読んでも同じ絵の素材（静止画） 道を持たない物も、範囲を決められないので含める"""
    if Path(item.path).suffix.lower() in STILL_SUFFIXES:
        return True
    return not item.video_streams and not item.audio_streams


def file_paths(project: Project) -> tuple[str, ...]:
    """設定が指すファイル（書いてあるままの文字 重なりを除いて出てきた順）"""
    seen: dict[str, None] = {}

    def note(value: str) -> str:
        """見つけた物を覚え、値はそのまま返す"""
        if value:
            seen.setdefault(value, None)
        return value

    map_paths(project, lambda item: item.path, note)
    return tuple(seen)


def model_files_used(project: Project) -> dict[str, frozenset[bool]]:
    """モデルファイルのクリップが指す OBJ（書いてあるままの文字） -> 指すクリップの由来の集まり
    （外の AI が置いた物なら真 利用者本人の物なら偽）

    持ち出し用パッケージは、OBJ が読む MTL と絵もモデルの一部として収める（#654 の CodeRabbit の
    講評） 欄からは OBJ しか見えないので、どの値がモデルかをここで拾う 同じ OBJ を本人の物と
    外の AI の物の両方が指す時は、由来ごとに描く時と同じ範囲で収める どちらか 1 つにまとめると、
    本人の物が狭い範囲で材質を失うか、外の AI の物が広い範囲の材質を持ち出す（#654 の CodeRabbit
    の講評）
    """
    found: dict[str, frozenset[bool]] = {}
    for _timeline, _track, clip in _clips(project):
        source = clip.source
        if source is not None and source.kind == MODEL_KIND:
            value = source.params.get("file")
            if isinstance(value, str) and value:
                outside = source.params.get("outside_ai") is True
                found[value] = found.get(value, frozenset()) | {outside}
    return found


def map_model_files(project: Project, change: Callable[[str, bool], str]) -> Project:
    """モデルファイルのクリップの OBJ の欄を ``change(値, 外の AI の物か)`` で付け替えた作品

    同じ OBJ でも、パッケージでは由来（本人か外の AI か）ごとに別の収め物を指させる
    :func:`map_paths` は欄の値しか渡さないので、由来はここで見る
    """

    def clip_of(clip: Clip) -> Clip:
        source = clip.source
        if source is None or source.kind != MODEL_KIND:
            return clip
        value = source.params.get("file")
        if not isinstance(value, str) or not value:
            return clip
        changed = change(value, source.params.get("outside_ai") is True)
        if changed == value:
            return clip
        return replace(clip, source=replace(source, params={**source.params, "file": changed}))

    def timeline_of(timeline: Timeline) -> Timeline:
        return replace(
            timeline,
            tracks=tuple(
                replace(track, clips=tuple(clip_of(clip) for clip in track.clips))
                for track in timeline.tracks
            ),
        )

    return replace(
        project,
        timeline=timeline_of(project.timeline),
        scenes=tuple(
            replace(scene, timeline=timeline_of(scene.timeline)) for scene in project.scenes
        ),
    )


def fonts_used(project: Project) -> tuple[str, ...]:
    """テキストとエフェクトの書体の欄が指す書体の名前（重なりを除いて出てきた順）"""
    seen: dict[str, None] = {}
    for source in _sources(project):
        _note_fonts(source.params, _specs_of(source.kind, source=True), seen)
    for effect in _all_effects(project):
        _note_fonts(effect.params, _specs_of(effect.kind, source=False), seen)
    return tuple(seen)


def _note_fonts(
    params: dict[str, ParamValue], specs: tuple[object, ...] | None, seen: dict[str, None]
) -> None:
    """書体の欄の値を ``seen`` へ足す"""
    if specs is None:
        return
    for spec in specs:
        if isinstance(spec, FontSpec):
            value = params.get(spec.name, spec.default)
            if isinstance(value, str) and value:
                seen.setdefault(value, None)


def drawn_script_kinds(
    project: Project, frame_range: tuple[int, int] | None = None
) -> tuple[str, ...]:
    """書き出しが実際に描く AviUtl のスクリプトの種類の名前（重なりを除いて出てきた順）

    本編から、置いたシーンのクリップをたどって数える 切った効果・切ったクリップ・映らない
    トラック（ミュート・ソロの外・音声）・絵を描かないクリップ・トラック全体の効果・どこにも
    置いていないシーンは描かないので数えない 書き出しの写し
    （:mod:`sashimono.compat.aviutl.snapshot`）に入れる台本で、数え過ぎると描かない台本の
    書き換えで書き出しを断る テキストに埋め込んだ Lua も、本文ごとの種類
    （:func:`~sashimono.compat.aviutl.snapshot.embedded_kind`）で数える（使うモジュールを写すため）

    ``frame_range`` を渡すと、描き始める前に断るための目安として、その範囲（本編のコマ
    ``[頭, 尻)``）に重なる本編のクリップが自分で走らせる台本だけを数える シーンの中と
    グループ制御の効果は数えず、描く側が走らせる所で見る
    （:meth:`~sashimono.compat.aviutl.snapshot.ScriptSnapshot.note_drawn`） 置いた区間から数えると、
    倍速で飛ばすコマや、グループの当てる相手の無い所の台本まで数え、描かない台本で断る
    """
    seen: dict[str, None] = {}
    #: たどったシーン → たどった深さ 深い所で先にたどると、上限で中のシーンを数えずに終える
    #: 後から浅い所でたどり直さないと、描く側が浅い所から描くシーンの台本を数え落とす
    visited: dict[object, int] = {}

    def note(kind: str) -> None:
        if kind.startswith(SCRIPT_PREFIX):
            seen.setdefault(kind, None)

    def walk(timeline: Timeline, depth: int, span: tuple[int, int] | None) -> None:
        # 描く側（renderer の重ね）と同じく、映るトラック（ミュート・ソロ・音声のトラックを除く）
        # の、絵を描くクリップだけを数える トラック全体の効果（Track.effects）は今の描く側が
        # 読まないので数えない 読むようにしたときは、ここも合わせて数える
        # （engine/render/invalidate.py の _visual_track に書いた）
        for track in timeline.active_picture_tracks():
            for clip in track.clips:
                if not clip.enabled or not project.draws_picture(track, clip):
                    continue
                if span is not None and (clip.is_group or not clip.overlaps(*span)):
                    continue
                for effect in (*clip.effects, *clip.after_effects):
                    if effect.enabled:
                        note(effect.kind)
                if clip.source is not None:
                    note(clip.source.kind)
                    text = clip.source.params.get("text") if clip.source.kind == "text" else None
                    if isinstance(text, str) and has_embedded(text):
                        seen.setdefault(embedded_kind(text), None)
                    for stroke in clip.source.strokes:
                        if not stroke.enabled:
                            continue
                        for effect in stroke.effects:
                            if effect.enabled:
                                note(effect.kind)
                if span is not None or clip.scene_id is None or depth >= MAX_SCENE_DEPTH:
                    continue
                scene = project.find_scene(clip.scene_id)
                if scene is None or visited.get(clip.scene_id, MAX_SCENE_DEPTH + 1) <= depth + 1:
                    continue
                visited[clip.scene_id] = depth + 1
                walk(scene.timeline, depth + 1, None)

    walk(project.timeline, 0, frame_range)
    return tuple(seen)


def drawn_outside_models(
    project: Project, frame_range: tuple[int, int] | None = None
) -> tuple[str, ...]:
    """書き出す範囲（本編のコマ ``[頭, 尻)`` 省けば作品の全体）で描く、外の AI が置いたモデルの
    欄の値（書いてあるままの文字 重なりを除いて出てきた順）

    書き出しの子へ渡すモデルの写し（:attr:`~sashimono.engine.encode.export_job.AviUtlRuntime.models`）
    に入れる物 数え方は :func:`drawn_script_kinds` と同じく、映るトラックの、切っていない絵を描く
    クリップだけ 本編は範囲に重なるクリップだけを見て、そこに置いたシーンは中まで（深さの上限まで）
    たどる 作品の全体（:func:`model_files_used`）から数えると、使わないシーンや範囲の外のクリップの
    大きな絵まで書き出しの前に読んで持つ（#654 の CodeRabbit）
    """
    seen: dict[str, None] = {}
    visited: dict[object, int] = {}

    def walk(timeline: Timeline, depth: int, span: tuple[int, int] | None) -> None:
        for track in timeline.active_picture_tracks():
            for clip in track.clips:
                if not clip.enabled or not project.draws_picture(track, clip):
                    continue
                if span is not None and not clip.overlaps(*span):
                    continue
                source = clip.source
                if source is not None and source.kind == MODEL_KIND:
                    value = source.params.get("file")
                    if isinstance(value, str) and value and source.params.get("outside_ai") is True:
                        seen.setdefault(value, None)
                if clip.scene_id is None or depth >= MAX_SCENE_DEPTH:
                    continue
                scene = project.find_scene(clip.scene_id)
                if scene is None or visited.get(clip.scene_id, MAX_SCENE_DEPTH + 1) <= depth + 1:
                    continue
                visited[clip.scene_id] = depth + 1
                walk(scene.timeline, depth + 1, None)

    walk(project.timeline, 0, frame_range)
    return tuple(seen)


def scripts_used(project: Project) -> tuple[str, ...]:
    """使っている AviUtl のスクリプトのファイル（重なりを除いて出てきた順）

    種類の名前は ``aviutl:<置き場から数えた場所>:<名前>`` 同じファイルの中の別の効果は
    1 つに数える（入れる・入れないはファイルごとに決まるため）
    """
    seen: dict[str, None] = {}
    kinds = [effect.kind for effect in _all_effects(project)]
    kinds += [source.kind for source in _sources(project)]
    for kind in kinds:
        if kind.startswith(SCRIPT_PREFIX):
            place = kind[len(SCRIPT_PREFIX) :].rpartition(":")[0] or kind[len(SCRIPT_PREFIX) :]
            seen.setdefault(place, None)
    return tuple(seen)


def usage(project: Project, margin: Fraction, *, whole: bool = False) -> Usage:
    """作品が外に頼る物をまとめて数える ``whole`` なら素材はどれもまるごと"""
    spans = media_spans(project, margin)
    if whole:
        spans = dict.fromkeys(spans)
    return Usage(
        spans=spans,
        files=file_paths(project),
        fonts=fonts_used(project),
        scripts=scripts_used(project),
    )


#: 文字を付け替える関数
Change = Callable[[str], str]
#: 欄の在りか（:func:`file_fields` の札）と文字を受け取って付け替える関数
Keyed = Callable[[str, str], str]


def _map_params(
    params: dict[str, ParamValue],
    specs: tuple[object, ...] | None,
    owner: str,
    files: Keyed,
    unknown: Keyed | None,
) -> dict[str, ParamValue]:
    """欄の値を付け替える ファイルの欄は ``files`` で、定義の分からない種類の欄は ``unknown`` で

    定義の分からない種類（読み込んでいないスクリプト）はどの欄がファイルか分からないので、
    ``unknown`` を渡したときだけ文字の欄を全部渡す（何を変えるかは関数が決める） 関数には
    欄の在りか（``owner/欄の名前``）も渡す 書き出したときに記したファイルの欄だけを開く側で
    付け替えられるようにするため
    """
    if specs is None:
        if unknown is None:
            return params
        names, change = {name for name, value in params.items() if isinstance(value, str)}, unknown
    else:
        names, change = _file_names(specs), files
    if not names:
        return params
    changed = dict(params)
    for name in names:
        value = params.get(name)
        if isinstance(value, str) and value:
            changed[name] = change(f"{owner}/{name}", value)
    return changed if changed != params else params


def _map_effect(effect: Effect, files: Keyed, unknown: Keyed | None) -> Effect:
    """エフェクトの欄を付け替える"""
    params = _map_params(
        effect.params,
        _specs_of(effect.kind, source=False),
        f"effect:{effect.kind}:{effect.id}",
        files,
        unknown,
    )
    return effect if params is effect.params else replace(effect, params=params)


def _map_stroke(stroke: Stroke, files: Keyed, unknown: Keyed | None) -> Stroke:
    """縁取りの層と、そこに掛けたエフェクトの欄を付け替える"""
    params = _map_params(
        stroke.params, STROKE.parameters, f"stroke:{STROKE.kind}:{stroke.id}", files, unknown
    )
    effects = tuple(_map_effect(effect, files, unknown) for effect in stroke.effects)
    return replace(stroke, params=params, effects=effects)


def _map_clip(clip: Clip, files: Keyed, unknown: Keyed | None) -> Clip:
    """クリップの生成物とエフェクトの欄を付け替える"""
    source = clip.source
    if source is not None:
        source = replace(
            source,
            params=_map_params(
                source.params,
                _specs_of(source.kind, source=True),
                f"source:{source.kind}:{clip.id}",
                files,
                unknown,
            ),
            strokes=tuple(_map_stroke(stroke, files, unknown) for stroke in source.strokes),
        )
    return replace(
        clip,
        source=source,
        effects=tuple(_map_effect(effect, files, unknown) for effect in clip.effects),
        after_effects=tuple(_map_effect(effect, files, unknown) for effect in clip.after_effects),
    )


def _map_timeline(timeline: Timeline, files: Keyed, unknown: Keyed | None) -> Timeline:
    """時間軸のトラックとクリップの欄を付け替える"""
    tracks = tuple(
        replace(
            track,
            effects=tuple(_map_effect(effect, files, unknown) for effect in track.effects),
            clips=tuple(_map_clip(clip, files, unknown) for clip in track.clips),
        )
        for track in timeline.tracks
    )
    return replace(timeline, tracks=tracks)


def map_paths(
    project: Project,
    media: Callable[[MediaItem], Path],
    files: Change,
    *,
    unknown: Keyed | None = None,
) -> Project:
    """素材の場所と、設定が指すファイルの場所を付け替えた作品を返す

    パッケージへ入れるときは中の相対の場所へ、開くときは展開した先の場所へ付け替える
    設定の欄は定義の型（:class:`FileSpec`）で見分ける（名前で決めると、スクリプトの
    好きな名前のファイルの欄を取りこぼす） 定義の分からない種類の欄は ``unknown`` を渡した
    ときだけ、欄の在りかと文字を渡して付け替える（開く PC に無いスクリプトの欄のため）
    """

    def keyed(_where: str, value: str) -> str:
        """欄の在りかを使わない呼び手の関数へつなぐ"""
        return files(value)

    return replace(
        project,
        media=tuple(replace(item, path=media(item)) for item in project.media),
        timeline=_map_timeline(project.timeline, keyed, unknown),
        scenes=tuple(
            replace(scene, timeline=_map_timeline(scene.timeline, keyed, unknown))
            for scene in project.scenes
        ),
    )


def file_fields(project: Project) -> tuple[str, ...]:
    """ファイルを指す欄の在りか（``effect:<種類>:<id>/欄`` など 値の入っている物だけ）

    種類も札に入れる 別の作品から貼った物などで id が重なっても、種類が違えば別の欄として扱う

    パッケージの目録に記す 開く PC にスクリプトが無いと、どの欄がファイルかを定義から
    読めない 記しておけば、その欄だけを展開した先へ付け替え、ほかの文字（``/字幕`` のような
    場所に見える文）は書き換えない（#449 の CodeRabbit の指摘）
    """
    seen: dict[str, None] = {}

    def note(where: str, value: str) -> str:
        """見つけた物を覚え、値はそのまま返す"""
        seen.setdefault(where, None)
        return value

    replace(
        project,
        timeline=_map_timeline(project.timeline, note, None),
        scenes=tuple(
            replace(scene, timeline=_map_timeline(scene.timeline, note, None))
            for scene in project.scenes
        ),
    )
    return tuple(seen)


def folder_kinds(project: Project) -> tuple[str, ...]:
    """フォルダを指す欄に値の入ったエフェクトと生成物の種類 重なりを除いて出てきた順

    フォルダはまだパッケージに入れられない 欄の値（元の PC の場所 ユーザー名が入る）が
    そのまま人へ渡るので、書き出しを断る（#449 の CodeRabbit の指摘）
    """
    seen: dict[str, None] = {}

    def check(kind: str, params: dict[str, ParamValue], specs: tuple[object, ...] | None) -> None:
        """フォルダの欄に値があれば、その種類を覚える"""
        for spec in specs or ():
            if isinstance(spec, FileSpec) and spec.directory:
                value = params.get(spec.name)
                if isinstance(value, str) and value:
                    seen.setdefault(kind, None)

    for effect in _all_effects(project):
        check(effect.kind, effect.params, _specs_of(effect.kind, source=False))
    for source in _sources(project):
        check(source.kind, source.params, _specs_of(source.kind, source=True))
        for stroke in source.strokes:
            check("stroke", stroke.params, STROKE.parameters)
    return tuple(seen)


def unknown_kinds(project: Project) -> tuple[str, ...]:
    """定義の分からない（読み込んでいない）エフェクトと生成物の種類 重なりを除いて出てきた順

    どの欄がファイルを指すか分からないので、パッケージにはできない 欄に元の PC の場所が
    残ったまま人へ渡り、指すファイルも入らない
    """
    seen: dict[str, None] = {}
    for effect in _all_effects(project):
        if registry.get(effect.kind) is None:
            seen.setdefault(effect.kind, None)
    for source in _sources(project):
        if source_registry.get(source.kind) is None:
            seen.setdefault(source.kind, None)
    return tuple(seen)
