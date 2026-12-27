"""保存した見た目と棚の配布物を、クリップへ当てる・タイムラインへ置く手順（#328）

当てる・置く物は 4 つ

* プリセット（設定パネルの〔プリセット…〕） いまあるクリップに見た目を当てる
* 自作のエイリアス（タイムラインの〔追加〕→〔エイリアス〕） クリップを置き直す
* テンプレートの棚（AviUtl のエイリアス・YMM4 のアイテムテンプレート） 置くか、テキストに着せる
* AviUtl のオブジェクトのファイル（``.exo`` ``.exa`` 互換の〔オブジェクトを読み込む…〕）と、
  同じ入口から読む AviUtl2 のプロジェクト（``.aup2`` #460）

画面の操作と AI の道具の両方がここを通る 画面の側（Qt）に書くと、Qt を知らない作りの
AI の道具からは使えず、同じ決まりを 2 か所に書くと、片方だけ直したときに頼み方で当たり方や
置き方が変わる 決まりそのもの（どの値を当てるか・どこへ置くか）は今までどおり
:mod:`sashimono.core.commands.preset` と :mod:`sashimono.compat.catalog` にあり、ここは
エフェクトの定義や素材の開き方のような、コア層が自分では読めない知識を渡す所
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import pairwise
from pathlib import Path, PureWindowsPath

from sashimono.compat.aviutl.aup2 import (
    AUP2_SUFFIX,
    Aup2Project,
    Aup2Scene,
    aviutl2_folders,
    installed_aviutl2,
    load_aup2,
    resolve_variables,
)
from sashimono.compat.aviutl.catalog import KIND_LABELS
from sashimono.compat.aviutl.custom_object import custom_object_script
from sashimono.compat.aviutl.exo import ExoFile, ExoObject, load_exo
from sashimono.compat.aviutl.mapping import map_exo, media_paths, model_paths
from sashimono.compat.aviutl.motion import bake_budget, retimed_line
from sashimono.compat.aviutl.report import CompatibilityReport, global_report
from sashimono.compat.catalog import MediaPlan, Probe, gather_media, place

# 同じファイルの見分け方は棚の素材の段取りと 1 つにする 別に書くと、大文字と小文字の違いを
# 片方だけ同じと見なし、読み込み方で素材が増えたり増えなかったりする
from sashimono.compat.catalog import _same_file as same_file
from sashimono.compat.mapped import MappedObject
from sashimono.core.commands import AddClip, AddMedia, Command
from sashimono.core.commands.insert import DEFAULT_GENERATED_FRAMES
from sashimono.core.commands.preset import (
    PICTURE_SIDE,
    SOUND_SIDE,
    PresetOptions,
    preset_commands,
)
from sashimono.core.commands.scene import AddScene, InScene, new_scene
from sashimono.core.i18n import tr_later
from sashimono.core.io.presets import Preset
from sashimono.core.model import (
    Clip,
    ClipId,
    MediaId,
    MediaItem,
    ParamValue,
    Project,
    Scene,
    SceneId,
    Track,
    TrackId,
    TrackKind,
    draws_picture,
    plays_sound,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.sources import source_registry

__all__ = [
    "ExoMedia",
    "PresetMaker",
    "TemplatePlacement",
    "apply_preset_commands",
    "aup2_commands",
    "aviutl_file_commands",
    "aviutl_file_media",
    "capture_preset",
    "clip_roles",
    "effect_side",
    "effects_for",
    "effects_for_clip",
    "exo_commands",
    "exo_media",
    "picture_and_sound",
    "preset_commands_for",
    "restyle_refusal",
    "template_placement",
]

#: カスタムオブジェクト（中身を作るスクリプト）の分類 エフェクトの一覧には出さない
#: クリップに掛けると、今の絵を捨てて別の物を描くので、掛けたつもりの絵が消える
_CUSTOM_OBJECT = KIND_LABELS["obj"]


# --- エフェクトが効く先 ---


def effects_for(kind: TrackKind) -> tuple[EffectDefinition, ...]:
    """そのトラックの種類のクリップへ掛けられるエフェクト

    音のエフェクトは音声トラックのクリップだけ、映像のエフェクトは映像トラックのクリップだけ
    逆に掛けると、積めても何も起きない
    """
    audio = kind is TrackKind.AUDIO
    return _effects(picture=not audio, sound=audio)


def _effects(*, picture: bool, sound: bool) -> tuple[EffectDefinition, ...]:
    return tuple(
        definition
        for definition in registry.all()
        if (sound if definition.audio_process is not None else picture)
        and definition.category != _CUSTOM_OBJECT
    )


def clip_roles(project: Project, track: Track, clip: Clip) -> tuple[bool, bool]:
    """クリップへ掛けて効くのは（絵のエフェクト, 音のエフェクト）か

    映像・音声のトラックは種類で決まる（今までどおり） レイヤー（混合）は 1 本のクリップが
    絵も音も持てるので、描く・鳴らすかで決める 種類だけで見ると、レイヤーの音付き動画や
    BGM に音のエフェクトを掛けられず、BGM には効かない絵のエフェクトが並ぶ
    """
    if track.kind is TrackKind.MIXED:
        return project.draws_picture(track, clip), project.plays_sound(track, clip)
    audio = track.kind is TrackKind.AUDIO
    return not audio, audio


def effects_for_clip(project: Project, track: Track, clip: Clip) -> tuple[EffectDefinition, ...]:
    """``clip`` へ掛けられるエフェクト（:func:`clip_roles`）"""
    picture, sound = clip_roles(project, track, clip)
    return _effects(picture=picture, sound=sound)


# --- プリセット ---


def picture_and_sound(project: Project | None, track: Track, clip: Clip) -> tuple[bool, bool]:
    """絵を描くクリップか・音を鳴らすクリップか（設定パネルが描画と音声の組を出すか）

    混合トラックはクリップが絵と音の両方を持てるので、トラックの種類ではなく
    draws_picture と plays_sound で決める
    """
    media = (
        project.find_media(clip.media_id)
        if project is not None and clip.media_id is not None
        else None
    )
    picture = draws_picture(track, clip, media)
    sound = clip.media_id is not None and clip.source is None and plays_sound(track, clip, media)
    return picture, sound


def capture_preset(name: str, project: Project | None, track: Track, clip: Clip) -> Preset:
    """画面から保存するときのプリセット

    不透明度などを持つかは描くかで決め、どちらの側のエフェクトを持つかは〔＋ エフェクト〕と
    同じ :func:`clip_roles` で決める 設定パネルが音声の欄を出すか（素材の音だけ）で決めると、
    混合のトラックに置いたシーンのように欄は無いのに音のエフェクトを持つクリップの音の側が
    「持っていない」扱いになり、当てた先の音のエフェクトと重なる
    """
    picture, _ = picture_and_sound(project, track, clip)
    _, sound_effects = _effect_roles(project, track, clip)
    return Preset.capture(name, clip, picture=picture, sound=sound_effects)


def apply_preset_commands(
    project: Project, track: Track, clip: Clip, preset: Preset, *, options: PresetOptions
) -> list[Command]:
    """``preset`` を ``clip`` へ当てるコマンド（設定パネルの〔プリセット…〕と AI の道具）

    コア層が自分では読めない知識（エフェクトの定義・中身の既定の値・カスタムオブジェクトの
    見分け）をここで渡す 試験も同じ入口を通し、画面と同じ当て方を確かめる
    """
    picture, sound = picture_and_sound(project, track, clip)
    effect_picture, effect_sound = _effect_roles(project, track, clip)
    allowed = frozenset(d.kind for d in effects_for_clip(project, track, clip))

    def accepts(kind: str) -> bool:
        # 定義の無い種類（別の機械で作った・スクリプトを外した AviUtl のエフェクト）は、
        # 絵の側が効く先なら足す 設定パネルは未知のエフェクトを残して見せ、側も絵として
        # 扱う（:func:`effect_side`） 一覧に無いからと捨てると、プリセットの見た目が黙って欠ける
        # 音だけの先には今までどおり足さない
        if kind in allowed:
            return True
        return effect_picture and registry.get(kind) is None

    return preset_commands(
        preset,
        clip,
        picture=picture,
        sound=sound,
        # どちらの側のエフェクトを入れ替えるかは、欄を出すかではなく掛けられるかで決める
        # （:func:`capture_preset` と同じ理由）
        effect_sides=(effect_picture, effect_sound),
        options=options,
        # 音だけのクリップに映像のエフェクトを足さない（〔＋ エフェクト〕と同じ決まり）
        accepts=accepts,
        # カスタムオブジェクトの本体（最初のエフェクトのスクリプト）は中身として扱う
        # 見た目の入れ替えで消すと、何も描かないクリップが残る
        body_of=custom_object_script,
        side_of=effect_side,
        defaults_of=_source_defaults,
    )


#: 1 本のクリップへ当てるコマンドを作る手 :func:`apply_preset_commands` と同じ形
PresetMaker = Callable[..., list[Command]]


def preset_commands_for(
    project: Project,
    clip_ids: Sequence[ClipId],
    preset: Preset,
    *,
    options: PresetOptions,
    make: PresetMaker = apply_preset_commands,
) -> tuple[list[Command], tuple[ClipId, ...]]:
    """何本かのクリップへ当てるコマンドと、変わる所のあったクリップ 1 回の取り消しで全部戻す

    主の 1 本だけに当てると、何本も選んで当てたつもりが残りは前の見た目のまま残る
    見つからない ID と変わる所の無いクリップは飛ばす ``make`` は画面の試験が当てる入口を
    差し替えて、一覧から当てても同じ入口を通るかを見るのに使う
    """
    commands: list[Command] = []
    touched: list[ClipId] = []
    for clip_id in dict.fromkeys(clip_ids):
        located = project.timeline.locate_clip(clip_id)
        if located is None:
            continue
        made = make(project, *located, preset, options=options)
        if made:
            commands.extend(made)
            touched.append(clip_id)
    return commands, tuple(touched)


def _effect_roles(project: Project | None, track: Track, clip: Clip) -> tuple[bool, bool]:
    """絵のエフェクトと音のエフェクトが効くか（〔＋ エフェクト〕と同じ :func:`clip_roles`）"""
    if project is None:
        return picture_and_sound(project, track, clip)
    return clip_roles(project, track, clip)


def effect_side(kind: str) -> str:
    """エフェクトが絵と音のどちらに掛かるか 〔＋ エフェクト〕の分け方（音を処理するか）と同じ

    手元に無い種類（読めないスクリプトなど）は絵とする 音のエフェクトはどれも本体の物で、
    手元に無いことが無い
    """
    definition = registry.get(kind)
    if definition is not None and definition.audio_process is not None:
        return SOUND_SIDE
    return PICTURE_SIDE


def _source_defaults(kind: str) -> dict[str, ParamValue] | None:
    """中身の種類の既定の値 プリセットの中身を当てるときの土台 知らない種類は ``None``"""
    definition = source_registry.get(kind)
    return definition.default_params() if definition is not None else None


# --- テンプレートの棚 ---


@dataclass(frozen=True, slots=True)
class TemplatePlacement:
    """棚の配布物を置く段取り 素材の登録と配置を 1 回の取り消しにまとめて出す"""

    #: 素材の登録（先）と配置 分けて出すと、戻したときに使われていない素材だけが一覧に残る
    commands: tuple[Command, ...]
    plan: MediaPlan
    #: 一番上に置いたクリップ トラックやシーンを足すコマンドは数えない（画像 1 つでも
    #: 「2 個を置いた」と出さないため）
    placed: tuple[ClipId, ...]


def template_placement(
    objects: list[MappedObject],
    project: Project,
    frame: int,
    probe: Probe,
    *,
    near: Path | None = None,
    track_id: TrackId | None = None,
) -> TemplatePlacement:
    """棚の配布物を ``frame`` へ置く段取り 置ける物が無ければ ``commands`` は空

    画像・音声のアイテムは素材として登録してからクリップに結ぶ 結ばないと、置いたクリップは
    描かれず鳴らない（素材の無いクリップになる） ``near`` は配布物の置き場 書かれた素材の
    場所に無ければ、同じ名前をそこで探す

    ``track_id`` は右クリックしたトラック 置く物が 1 つでそこが空いていればそこへ、そうで
    なければ棚の窓から置くときと同じく元のレイヤーの並びで置く 何個もの物を 1 本のトラックへ
    置くと、重なった所で断られる
    """
    plan = gather_media(objects, project, probe, near=near)
    pictures = [item for item in objects if item.has_picture]
    target = None
    if track_id is not None and len(pictures) == 1 and not pictures[0].children:
        track = project.timeline.find_track(track_id)
        clip = pictures[0].clip
        end = frame + (clip.duration if pictures[0].has_span else DEFAULT_GENERATED_FRAMES)
        free = track is not None and not any(c.overlaps(frame, end) for c in track.clips)
        # レイヤー（混合トラック）も受ける 映像トラックに限ると、混合の方式では
        # 右クリックしたレイヤーを無視して元のレイヤー番号の所へ入る
        placeable = (TrackKind.VIDEO, TrackKind.MIXED)
        if free and track is not None and track.kind in placeable and not track.locked:
            target = track_id
    commands = place(objects, project, at_frame=frame, track_id=target, media=plan.media)
    if not commands:
        return TemplatePlacement((), plan, ())
    placed = tuple(c.clip.id for c in commands if isinstance(c, AddClip))
    return TemplatePlacement((*plan.commands, *commands), plan, placed)


def restyle_refusal(objects: list[MappedObject], clip: Clip) -> str:
    """棚の 1 本を ``clip`` に着せても何も変わらない（着せ替えが空を返した）理由

    理由を 1 つの文で済ませると、効果だけのテンプレートで効果を 1 つも読めなかった物
    （AviUtl1 の ``.anm`` のエイリアスでスクリプトが置き場に無い など）まで「テキストの
    クリップにしか適用できません」と出て、テキストを選び直しても直らない
    """
    if not any(item.has_picture for item in objects):
        return tr_later(
            "効果だけのテンプレートで、読めた効果がありません"
            "（AviUtl のスクリプトが置き場に無いなど 互換性レポートに出ます）"
        )
    if clip.source is None or clip.source.kind != "text":
        return tr_later("テキストのクリップにしか適用できません")
    return tr_later("文字を持たないテンプレートなので着せられません（置くことはできます）")


# --- AviUtl のオブジェクトのファイル ---


@dataclass(frozen=True, slots=True)
class ExoMedia:
    """``.exo`` が参照している素材を読んだ結果 登録はまだしていない

    登録をクリップの配置と同じ 1 回の取り消しで行うため、ここではコマンドを作るだけにする
    先に登録すると、配置を断られたときに使われない素材と、その解析・控えの重い処理だけが残る
    （テンプレートの棚の :func:`~sashimono.compat.catalog.gather_media` と同じ作り）
    """

    #: 書かれていたパス → 結ぶ素材の id（:func:`map_exo` がそのまま受ける形）
    ids: dict[str, MediaId]
    #: 見つからないか開けなかったパス
    missing: tuple[str, ...]
    #: 素材一覧へ入れるコマンド
    commands: tuple[Command, ...]
    #: 入ったあとに解析と控えを頼む素材
    items: tuple[MediaItem, ...]


def _exo_candidates(raw: str, source: Path) -> list[Path]:
    """``.exo`` に書かれた素材の場所を探す順

    相対の場所はまず ``.exo`` のフォルダを基準に読む（``素材\\絵.png`` は隣の ``素材`` の中）
    作業中のフォルダを先に見ると、アプリをどこから起動したかで結ぶ素材が変わり、名前だけで
    探すと隣のフォルダを失って同じ名前の別の絵を結ぶ 書かれた場所は Windows の形なので
    ``PureWindowsPath`` で分ける（Windows 以外では ``\\`` を区切りと見ないため）
    最後に今までどおり、書かれた場所そのものと、``.exo`` の隣の同じ名前を見る
    """
    written = PureWindowsPath(raw)
    candidates: list[Path] = []
    if not written.drive and not written.root:
        candidates.append(source.parent.joinpath(*written.parts))
    candidates += [Path(raw), source.parent / written.name]
    return candidates


def exo_media(exo: ExoFile, source: Path, probe: Probe, project: Project) -> ExoMedia:
    """``.exo`` が参照している素材を読む 一覧へ入れるのは呼んだ側

    相対パスは ``.exo`` のある場所からも探す AviUtl のファイルは素材と一緒に配られることがある
    同じファイルは 1 つの素材にする 作品にすでにあればそれに結び、開き直さない（棚の
    :func:`~sashimono.compat.catalog.gather_media` と同じ） 結ばないと、同じ ``.exo`` を読む
    たびに同じ画像が別の素材として一覧に増え、解析と控えも重ねて走る
    """
    ids: dict[str, MediaId] = {}
    missing: list[str] = []
    items: list[MediaItem] = []
    known = {same_file(item.path): item for item in project.media}
    for raw in media_paths(exo):
        path = next((c for c in _exo_candidates(raw, source) if c.exists()), None)
        if path is None:
            missing.append(raw)
            continue
        key = same_file(path)
        held = known.get(key)
        if held is not None:
            ids[raw] = held.id
            continue
        media = probe(path)
        if media is None:
            missing.append(raw)
            continue
        known[key] = media
        items.append(media)
        ids[raw] = media.id
    return ExoMedia(
        ids=ids,
        missing=tuple(missing),
        commands=tuple(AddMedia(media) for media in items),
        items=tuple(items),
    )


#: 見つからなかったモデルファイルの記録 書いたパスのまま置くので、後から付け替えられる
MISSING_MODEL = "見つからないモデルファイル（書かれたパスのまま置いた）"


def model_files(exo: ExoFile, source: Path, log: CompatibilityReport) -> dict[str, str]:
    """モデルファイルが書いたパスを、素材と同じ順（:func:`_exo_candidates`）で読み込み元のフォルダから
    解く 見つかった物だけ解いたパスへの対応に入れ、見つからない物は記録して書いたパスのまま残す

    相対のままだと描く側が作業中のフォルダから開き、隣の ``models`` に置いたモデルが見えない
    見つからない物を黙って置くと、モデルが出ない訳を追えない（#654 の CodeRabbit）
    """
    found: dict[str, str] = {}
    for raw in model_paths(exo):
        path = next((c for c in _exo_candidates(raw, source) if c.is_file()), None)
        if path is None:
            log.note_missing(MISSING_MODEL)
            continue
        found[raw] = str(path.absolute())
    return found


def exo_commands(
    exo: ExoFile, source: Path, project: Project, probe: Probe
) -> tuple[ExoMedia, list[Command]]:
    """``.exo`` を置くコマンド（素材の登録を頭に足した物）と、読んだ素材 置ける物が無ければ空"""
    found = exo_media(exo, source, probe, project)
    files = model_files(exo, source, global_report)
    commands = map_exo(exo, project, media=found.ids, items=found.items, files=files)
    if not commands:
        return found, []
    return found, [*found.commands, *commands]


def aup2_commands(
    document: Aup2Project,
    source: Path,
    project: Project,
    probe: Probe,
    *,
    report: CompatibilityReport | None = None,
) -> tuple[ExoMedia, list[Command]]:
    """AviUtl2 のプロジェクトを今の作品へ置くコマンドと、読んだ素材 置ける物が無ければ空

    ルートのシーンはメインのタイムラインへ ``.exo`` と同じ置き方で置く（元のレイヤーの並びの
    まま頭から） ほかのシーンは中身を持つか ``シーン`` オブジェクトに引かれている物だけを
    こちらのシーンにして中へ置き、``シーン`` オブジェクトはそのシーンのクリップにする
    素材の登録・シーンの追加・配置は 1 回の取り消しで戻るよう、1 つの列にまとめて返す

    場所の変数（``%Figure%`` など）は AviUtl2 の設定の置き場で解く（:func:`resolve_variables`）
    フレームレートが作品と違うシーンは、秒が同じになるようにフレームを数え直す AviUtl2 は
    シーンごとにレートを持てるが、こちらのシーンは作品のレートに揃える決まり
    """
    log = report if report is not None else global_report
    resolved = resolve_variables(document, aviutl2_folders(install=installed_aviutl2()), log)
    for scene in resolved.scenes:
        if not scene.is_root and scene.objects and _other_size(scene, project):
            # こちらのシーンは作品の大きさで描く 違う大きさのシーンは枠の取り方が変わる
            # （PR #590 の Sourcery の指摘） 黙って描くと寄りや余白の違いに気付けない
            log.note_missing("AviUtl2 のシーンの大きさが作品と違う（作品の大きさで描く）")
    scenes = tuple(_retimed(scene, project.rate, log) for scene in resolved.scenes)
    everything = ExoFile(
        objects=tuple(obj for scene in scenes for obj in scene.objects), generation=2
    )
    found = exo_media(everything, source, probe, project)
    files = model_files(everything, source, log)

    referenced = {
        obj.content.integer("シーン", 0)
        for scene in scenes
        for obj in scene.objects
        if obj.content is not None and obj.content.name == "シーン"
    }
    made: dict[int, SceneId] = {}
    added: list[Command] = []
    inner: list[tuple[Aup2Scene, Scene]] = []
    for scene in scenes:
        if scene.is_root or not (scene.objects or scene.number in referenced):
            continue
        created = new_scene(project, scene.name.strip() or f"シーン{scene.number}")
        made[scene.number] = created.id
        added.append(AddScene(created))
        inner.append((scene, created))

    # 全部のシーンで焼くキーフレームを 1 つの枠に収める シーンごとの枠では、シーンが多いと
    # 合わせた量が保存の上限を越えうる（PR #647 の CodeRabbit の指摘）
    with bake_budget():
        placed = _placed_scenes(inner, scenes, project, found, made, log, files)
    if not any(isinstance(_inner_command(command), AddClip) for command in placed):
        return found, []
    return found, [*found.commands, *added, *placed]


def _placed_scenes(
    inner: list[tuple[Aup2Scene, Scene]],
    scenes: tuple[Aup2Scene, ...],
    project: Project,
    found: ExoMedia,
    made: dict[int, SceneId],
    log: CompatibilityReport,
    files: dict[str, str],
) -> list[Command]:
    """シーンの中とルートのシーンを置くコマンド :func:`aup2_commands` から"""
    placed: list[Command] = []
    for scene, created in inner:
        # シーンの中のコマンドは中のタイムラインを相手に作る 素材と設定は作品のまま
        view = replace(project, timeline=created.timeline)
        commands = map_exo(
            scene.as_exo(),
            view,
            media=found.ids,
            items=found.items,
            report=log,
            scenes=made,
            layer_settings=scene.layers,
            files=files,
        )
        placed += [InScene(created.id, command) for command in commands]
    root = next((scene for scene in scenes if scene.is_root), None)
    if root is not None:
        placed += map_exo(
            root.as_exo(),
            project,
            media=found.ids,
            items=found.items,
            report=log,
            scenes=made,
            layer_settings=root.layers,
            files=files,
        )
    return placed


def _inner_command(command: Command) -> Command:
    return command.command if isinstance(command, InScene) else command


#: 書いた文がそのまま字幕になる項目（AviUtl2 は ``テキスト`` AviUtl1 は ``text``） 文が
#: ``-300,300,反復移動,0|15`` のように動きの行と同じ形でも、レートの換算で書き換えると字幕が
#: 変わる（PR #590 の CodeRabbit の指摘） ほかの項目は数のトラックバーか、動きの行の形に
#: ならない名前（ファイルの場所・フォント）なので、動きの行として読めた物だけを換算する
_FREE_TEXT_KEYS = frozenset({"テキスト", "text"})


def _retimed(scene: Aup2Scene, rate: FrameRate, log: CompatibilityReport) -> Aup2Scene:
    """シーンのフレームを作品のレートで数え直す 同じレートならそのまま返す"""
    numerator = _whole(scene.settings.get("video.rate"), 0)
    denominator = _whole(scene.settings.get("video.scale"), 1)
    if numerator <= 0 or denominator <= 0:
        if scene.objects:
            log.note_missing("AviUtl2 のシーンのフレームレートが読めない（作品のレートで置いた）")
        return scene
    ratio = rate.fps / Fraction(numerator, denominator)
    if ratio == 1:
        return scene

    def frame(value: int) -> int:
        return round(value * ratio)

    def moved(obj: ExoObject) -> ExoObject | None:
        # 終わりは含む側なので、次のフレームの頭を数え直してから 1 引く こうすると長さが
        # 秒で揃い、隣り合っていたオブジェクトの間に隙間も重なりもできない
        start = frame(obj.start)
        end = frame(obj.end + 1) - 1
        if end < start:
            # 1 フレームに満たなくなった物 1 フレームへ広げると隣のオブジェクトと重なり、
            # 置くときに断られて読み込みごと失敗する（PR #590 の CodeRabbit の指摘）
            log.note_missing(
                "AviUtl2 のオブジェクトがレートの換算で 1 フレームに満たない（置かない）"
            )
            return None
        points = _spread((start, *(frame(point) for point in obj.points[1:-1]), end))
        if any(later <= earlier for earlier, later in pairwise(points)):
            # 中間点の数より区間のフレームが少ない ずらしても入らない 写す側は重なった点を
            # 断って先頭の値で止める
            log.note_missing(
                "AviUtl2 の中間点がレートの換算で入りきらない（動きを先頭の値で止める）"
            )
        entries = tuple(
            replace(
                entry,
                params={
                    key: raw if key in _FREE_TEXT_KEYS else retimed_line(raw, float(ratio))
                    for key, raw in entry.params.items()
                },
            )
            for entry in obj.entries
        )
        return replace(obj, start=start, end=end, points=points, entries=entries)

    kept = tuple(item for item in (moved(obj) for obj in scene.objects) if item is not None)
    return replace(scene, objects=kept)


def _other_size(scene: Aup2Scene, project: Project) -> bool:
    width = _whole(scene.settings.get("video.width"), project.settings.width)
    height = _whole(scene.settings.get("video.height"), project.settings.height)
    return (width, height) != (project.settings.width, project.settings.height)


def _spread(points: tuple[int, ...]) -> tuple[int, ...]:
    """同じフレームへ丸められた中間点を、前後へ 1 フレームずつずらして離す 頭と終わりは動かさない

    トラックバーの値は中間点の数だけ並ぶので、点を詰めると値と食い違う 点を落とさずに並びを
    保ってずらせば、どの値も残る（PR #590 の CodeRabbit の指摘 60fps の ``frame=0,1,59`` を 30fps に
    すると中間点が頭と重なる） 時刻の違いはふつう 1 フレームだが、いくつもの点が同じフレームへ
    丸まったときは、後ろの点ほど大きくずれる（``0,0,0,1,29`` は ``0,1,2,3,29``）
    値をすべて残す方を、点の時刻の近さより先にする
    """
    moved = list(points)
    for index in range(1, len(moved) - 1):
        moved[index] = max(moved[index], moved[index - 1] + 1)
    for index in range(len(moved) - 2, 0, -1):
        moved[index] = min(moved[index], moved[index + 1] - 1)
    return tuple(moved)


def _whole(value: str | None, default: int) -> int:
    try:
        return int(float(value)) if value is not None else default
    except (ValueError, OverflowError):
        return default


def aviutl_file_commands(
    source: Path, project: Project, probe: Probe
) -> tuple[ExoMedia, list[Command], int]:
    """AviUtl のファイルを読み、置くコマンドと読んだ素材とオブジェクトの数を返す

    〔互換〕→〔オブジェクトを読み込む…〕と AI の道具 ``import_objects`` の入口 拡張子で
    .aup2（プロジェクト）と .exo の仲間（オブジェクトのファイル）を分ける 中身で見分けずに
    拡張子で分けるのは、AviUtl2 のエイリアス（.object）も ``[Object]`` の節を持つ INI で、
    中身の頭だけでは取り違えるため 読めなければ ``ExoParseError``
    """
    if source.suffix.lower() == AUP2_SUFFIX:
        document = load_aup2(source)
        found, commands = aup2_commands(document, source, project, probe)
        return found, commands, document.object_count
    exo = load_exo(source)
    found, commands = exo_commands(exo, source, project, probe)
    return found, commands, len(exo.objects)


def aviutl_file_media(source: Path) -> tuple[str, ...]:
    """AviUtl のファイルが指す素材の場所 読み込む前に範囲を確かめる所（外の AI の道具）が使う

    .aup2 は全部のシーンの物を、場所の変数を解いてから返す 置くとき（:func:`aup2_commands`）と
    同じ解き方にしないと、確かめた場所と開く場所が食い違う 読めなければ ``ExoParseError``
    """
    if source.suffix.lower() == AUP2_SUFFIX:
        folders = aviutl2_folders(install=installed_aviutl2())
        resolved = resolve_variables(load_aup2(source), folders)
        objects = tuple(obj for scene in resolved.scenes for obj in scene.objects)
        return media_paths(ExoFile(objects=objects, generation=2))
    return media_paths(load_exo(source))
