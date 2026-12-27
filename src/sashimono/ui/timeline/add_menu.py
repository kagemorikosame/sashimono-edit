"""タイムラインの右クリックと「＋ トラック追加」から、物を足すメニュー（Issue #27）

右クリックした所（フレームとトラック）へ置く 再生ヘッドの位置へ置くと、置きたい所まで
再生ヘッドを動かしてからメニューを開き直すことになる

メニューは作るだけで、足すのはビュー（:class:`~sashimono.ui.timeline.view.TimelineView`）の
信号を通す ビューと同じく、ここでもプロジェクトを直接書き換えない

外から持ってくる一覧（AviUtl のスクリプト・テンプレートの棚・保存したエイリアス）は
:class:`AddSources` にまとめて差し替えられるようにする 試験で本人の AviUtl2 の置き場を
読みに行かないため それぞれサブメニューを開いたときに初めて読む 右クリックのたびに
何百本ものスクリプトやテンプレートを読むと、メニューが出るまで待たされる
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QWidget

from sashimono.compat.aviutl import is_script_effect
from sashimono.compat.aviutl.catalog import ScriptEntry, script_catalog
from sashimono.compat.aviutl.custom_object import (
    CUSTOM_OBJECT_LABEL,
    custom_object_clip,
    custom_object_script,
    script_label,
)
from sashimono.compat.catalog import (
    TemplateEntry,
    default_template_roots,
    template_catalog,
)

# エフェクトが効く先の決まりは compat/looks.py に置く AI の道具（プリセットを当てる #328）も
# 同じ決まりを使うので、Qt を知らない所に 1 つだけ持つ 画面の側はここから出し直す
from sashimono.compat.looks import clip_roles, effects_for, effects_for_clip
from sashimono.core.commands import (
    AddEffect,
    Command,
    RemoveTrack,
    insert_clip,
    insert_filter,
    insert_generated,
    insert_scene,
)
from sashimono.core.commands.insert import DEFAULT_GENERATED_FRAMES, is_effect_track, new_track
from sashimono.core.commands.layers import places_mixed
from sashimono.core.i18n import fill_later, tr, tr_later
from sashimono.core.io.aliases import Alias, AliasStore, alias_refusal
from sashimono.core.io.library import ALIAS, Library, LibraryEntry, LibraryKind
from sashimono.core.io.presets import Preset, PresetStore
from sashimono.core.model import (
    Clip,
    ClipId,
    GeneratedSource,
    Project,
    SceneId,
    Track,
    TrackId,
    TrackKind,
)
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.scenery import SCENERY
from sashimono.effects.sources import (
    CAMERA,
    GROUP,
    MODEL,
    PROPS,
    SHAPE,
    TEXT,
    TRANSITION,
    source_registry,
)
from sashimono.ui import library_dialog, library_save
from sashimono.ui.library_save import SaveChoice

if TYPE_CHECKING:
    from sashimono.ui.timeline.view import TimelineView

__all__ = [
    "LAYER_ADD_TEXT",
    "LAYER_CHOICES",
    "TRACK_CHOICES",
    "AddSources",
    "TimelineAddMenus",
    "clip_roles",
    "effects_for",
    "effects_for_clip",
]

#: 「＋ トラック追加」の選択肢（表示、種類、エフェクトトラックか）
TRACK_CHOICES: tuple[tuple[str, TrackKind, bool], ...] = (
    (tr_later("映像トラック"), TrackKind.VIDEO, False),
    (tr_later("音声トラック"), TrackKind.AUDIO, False),
    (tr_later("エフェクトトラック（フィルタ用）"), TrackKind.VIDEO, True),
)

#: 混合の方式（:attr:`~sashimono.core.model.LayerMode.MIXED`）での選択肢 映像と音声を
#: 分けて足せると、方式を混合にしたのに分けたトラックが増えていく
#: エフェクト用のレイヤーも出さない（利用者の要望 分けない方式では普通のレイヤーに何でも
#: 置く） フィルタは普通のレイヤーへ置け、置き先も普通のレイヤーから選ばれる
LAYER_CHOICES: tuple[tuple[str, TrackKind, bool], ...] = (
    (tr_later("レイヤー"), TrackKind.MIXED, False),
)

#: 混合の方式の右クリックで、レイヤーを 1 本足す項目 出す所で tr を通す
LAYER_ADD_TEXT = tr_later("レイヤーを追加")


def _custom_objects() -> Sequence[ScriptEntry]:
    return script_catalog().of_kind("obj")


def _shelf_templates() -> Sequence[TemplateEntry]:
    """テンプレートの棚 まだ一度も読んでいなければ、既定の置き場を読む

    読んであれば読み直さない 棚のダイアログの〔読み直す〕と同じ一覧を見せる
    """
    catalog = template_catalog()
    if not catalog.all():
        catalog.scan(default_template_roots())
    return catalog.all()


@dataclass
class AddSources:
    """〔追加〕に並べる物の出どころ 試験では置き場の無い物へ差し替える"""

    #: カスタムオブジェクトとして置けるスクリプト（``.obj`` ``.obj2``）
    custom_objects: Callable[[], Sequence[ScriptEntry]] = _custom_objects
    #: テンプレートの棚（AviUtl のエイリアス・YMM4 のアイテムテンプレート）
    templates: Callable[[], Sequence[TemplateEntry]] = _shelf_templates
    #: 自分で保存したエイリアス
    aliases: AliasStore = field(default_factory=AliasStore)
    #: 保存の窓（名前・分類・上書きの指定・前後の見本 #276 の追記）を開いて決めた物を返す
    #: やめたら ``None`` 試験では窓を開かない物へ差し替える
    ask_save: Callable[..., SaveChoice | None] = library_save.ask_save
    #: 保存したプリセット 一覧の窓（#276）でエイリアスと並べて整理するのに使う
    presets: PresetStore = field(default_factory=PresetStore)
    #: 一覧の窓を開いて、〔置く〕で選ばれた物を返す 試験では窓を開かない物へ差し替える
    open_library: Callable[..., LibraryEntry | None] = library_dialog.open_library


class TimelineAddMenus:
    """ビューの右クリックメニューへ、足す項目を差し込む係"""

    def __init__(self, view: TimelineView) -> None:
        self._view = view

    @property
    def _project(self) -> Project:
        return self._view.project

    # --- メニュー ---

    def track_add_menu(self, parent: QWidget | None = None, *, title: str = "") -> QMenu:
        """映像・音声・エフェクトのどれを足すかを選ぶメニュー 混合の方式ではレイヤーだけ"""
        menu = QMenu(title, parent)
        choices = LAYER_CHOICES if places_mixed(self._project) else TRACK_CHOICES
        for label, kind, effect in choices:
            _action(menu, tr(label), functools.partial(self.add_track, kind, effect=effect))
        return menu

    def add_empty_items(self, menu: QMenu, frame: int, track: Track | None) -> None:
        """空いた所の右クリック 〔追加〕のサブメニューを足す"""
        track_id = track.id if track is not None else None
        if track is not None and is_effect_track(track):
            # フィルタを置くために足した映像トラック 一番使う物をサブメニューの外へ出す
            # レイヤーは名前が FX でも出さない（混合の方式では名前で振る舞いを変えない）
            _action(
                menu, tr("フィルタを置く"), functools.partial(self.place_filter, frame, track_id)
            )
            menu.addSeparator()
        add = menu.addMenu(tr("追加"))
        _action(
            add,
            tr("テキスト"),
            functools.partial(self.place_source, TEXT.create(), "テキストを追加", frame, track_id),
        )
        _action(
            add,
            tr("図形"),
            functools.partial(self.place_source, SHAPE.create(), "図形を追加", frame, track_id),
        )
        _action(
            add,
            tr("場面切り替え"),
            functools.partial(
                self.place_source, TRANSITION.create(), "場面切り替えを追加", frame, track_id
            ),
        )
        _action(add, tr("フィルタ"), functools.partial(self.place_filter, frame, track_id))
        _action(
            add,
            tr("グループ制御"),
            functools.partial(
                self.place_source, GROUP.create(), "グループ制御を追加", frame, track_id
            ),
        )
        _action(
            add,
            tr("カメラ制御"),
            functools.partial(
                self.place_source, CAMERA.create(), "カメラ制御を追加", frame, track_id
            ),
        )
        _action(
            add,
            tr("ランダム小物配置"),
            functools.partial(
                self.place_source, PROPS.create(), "ランダム小物配置を追加", frame, track_id
            ),
        )
        _action(
            add,
            tr("モデルファイル"),
            functools.partial(
                self.place_source, MODEL.create(), "モデルファイルを追加", frame, track_id
            ),
        )
        # 雪・雨・雲などの風景の生成物（#595） 1 段にまとめ、よく使う物の並びを長くしない
        scenery = add.addMenu(tr("風景"))
        for definition in SCENERY:
            _action(
                scenery,
                tr(definition.label),
                functools.partial(
                    self.place_source, definition.create(), "風景を追加", frame, track_id
                ),
            )
        add.addSeparator()
        custom = add.addMenu(tr("カスタムオブジェクト"))
        _lazily(custom, functools.partial(self._fill_custom_objects, custom, frame, track_id))
        aliases = add.addMenu(tr("エイリアス"))
        _lazily(aliases, functools.partial(self._fill_aliases, aliases, frame, track_id))
        scenes = add.addMenu(tr("シーン"))
        self._fill_scenes(scenes, frame, track_id)

    def add_clip_items(self, menu: QMenu, track: Track, clip: Clip) -> None:
        """クリップの上の右クリック エフェクトを掛けるのと、エイリアスとして保存"""
        effects = menu.addMenu(tr("エフェクトを追加"))
        self._fill_effects(effects, effects_for_clip(self._project, track, clip))
        save = _action(
            menu, tr("エイリアスとして保存…"), functools.partial(self.save_alias, clip.id)
        )
        reason = alias_refusal(clip)
        save.setEnabled(reason is None)
        if reason is not None:
            save.setToolTip(tr(reason))
        menu.setToolTipsVisible(True)

    def add_track_items(self, menu: QMenu, track: Track | None) -> None:
        """トラックを足す・消す トラックの外（最後のトラックの下）でも足せる

        混合の方式では種類を選ぶサブメニューを出さず、レイヤーを足す項目を直に置く
        選べるのがレイヤー 1 つだけのサブメニューは、開く手間が増えるだけ（利用者の要望）
        """
        menu.addSeparator()
        if places_mixed(self._project):
            _action(menu, tr(LAYER_ADD_TEXT), functools.partial(self.add_track, TrackKind.MIXED))
        else:
            menu.addMenu(self.track_add_menu(menu, title=tr("トラックを追加")))
        if track is None:
            return
        name = track.name or tr("トラック")
        remove = _action(
            menu,
            tr("トラックを削除（{name}）", name=name),
            functools.partial(self.remove_track, track.id),
        )
        # クリップごと消すと、見えていない所のクリップまで黙って消える 空のときだけにする
        remove.setEnabled(not track.clips)

    def _fill_effects(self, menu: QMenu, definitions: tuple[EffectDefinition, ...]) -> None:
        if not definitions:
            _placeholder(menu, tr("（掛けられるエフェクトがありません）"))
            return
        submenus: dict[str, QMenu] = {}
        for definition in definitions:
            submenu = submenus.get(definition.category)
            if submenu is None:
                # 分類と名前は日本語のまま持つ（AI に渡す一覧・保存する値と同じ） 出す所でだけ訳す
                submenu = menu.addMenu(
                    tr(definition.category) if definition.category else tr("その他")
                )
                submenus[definition.category] = submenu
            # AviUtl のスクリプトの名前は作者の書いたまま出す 本体の名前とたまたま同じ日本語
            # （「ぼかし」など）でも訳すと、本体の同じ名前のエフェクトと見分けが付かない
            shown = definition.label if is_script_effect(definition.kind) else tr(definition.label)
            _action(submenu, shown, functools.partial(self.add_effect, definition.kind))

    def _fill_custom_objects(self, menu: QMenu, frame: int, track_id: TrackId | None) -> None:
        entries = self._view.add_sources.custom_objects()
        if not entries:
            _placeholder(menu, tr("（読み込めたカスタムオブジェクトがありません）"))
            return
        for entry in entries:
            _action(
                menu,
                entry.label,
                functools.partial(self.place_custom_object, entry, frame, track_id),
            )

    def _fill_aliases(self, menu: QMenu, frame: int, track_id: TrackId | None) -> None:
        sources = self._view.add_sources
        saved = sources.aliases.all()
        _action(
            menu,
            tr("管理…（見本で選ぶ・名前や分類を変える・消す）"),
            functools.partial(self.manage_aliases, frame, track_id),
        )
        mine = menu.addMenu(tr("保存したもの"))
        if saved:
            # 分類が 1 つだけなら段を作らない（前と同じ並び） 開く手間が増えるだけになる
            categories = {alias.category for alias in saved}
            groups: dict[str, QMenu] = {}
            for alias in saved:
                target = mine
                if len(categories) > 1:
                    target = groups.get(alias.category) or mine.addMenu(alias.category)
                    groups[alias.category] = target
                _action(
                    target, alias.name, functools.partial(self.place_alias, alias, frame, track_id)
                )
        else:
            _placeholder(
                mine, tr("（まだありません 右クリックの〔エイリアスとして保存…〕で作れます）")
            )

        shelf = sources.templates()
        if not shelf:
            return
        menu.addSeparator()
        folders: dict[str, QMenu] = {}
        for entry in shelf:
            folder = folders.get(entry.folder)
            if folder is None:
                folder = menu.addMenu(entry.folder or tr("テンプレート"))
                folders[entry.folder] = folder
            action = _action(
                folder,
                entry.label,
                functools.partial(self._view.template_requested.emit, entry, frame, track_id or ""),
            )
            if entry.error:
                # 読めない物も並べる 消すと、置いたはずのファイルが無い理由が分からない
                action.setEnabled(False)
                action.setToolTip(entry.error)
                folder.setToolTipsVisible(True)

    def _fill_scenes(self, menu: QMenu, frame: int, track_id: TrackId | None) -> None:
        # 開いているシーン自身は置けない（入れ子が自分へ戻る）
        scenes = [s for s in self._project.scenes if s.id != self._view.open_scene]
        if not scenes:
            _placeholder(menu, tr("（置けるシーンがありません）"))
            return
        for scene in scenes:
            _action(
                menu,
                scene.name or tr("無題のシーン"),
                functools.partial(self.place_scene, scene.id, frame, track_id),
            )

    # --- 操作 ---

    def add_track(self, kind: TrackKind, *, effect: bool = False) -> None:
        command = new_track(self._project, kind, effect=effect)
        self._view.request([command], command.label)

    def remove_track(self, track_id: TrackId) -> None:
        track = self._project.timeline.find_track(track_id)
        if track is None:
            return
        if track.clips:
            self._view.status_message.emit(
                tr("クリップのあるトラックは消せません（先に空にしてください）")
            )
            return
        command = RemoveTrack(track_id)
        self._view.request(
            [command], fill_later("トラックを削除: {name}", name=track.name or track.kind.value)
        )

    def place_source(
        self, source: GeneratedSource, label: str, frame: int, track_id: TrackId | None
    ) -> None:
        self._view.place(
            insert_generated(self._project, source, at_frame=frame, track_id=track_id), label
        )

    def place_filter(self, frame: int, track_id: TrackId | None) -> None:
        """フィルタを置く エフェクトは積まない（何を掛けたいかは設定パネルで選ぶ）"""
        self._view.place(
            insert_filter(self._project, at_frame=frame, track_id=track_id),
            tr_later("フィルタを追加"),
        )

    def place_custom_object(self, entry: ScriptEntry, frame: int, track_id: TrackId | None) -> None:
        """カスタムオブジェクトを置く 空のテキストにスクリプトを 1 つ積んだクリップ

        形と見分け方は :mod:`sashimono.compat.aviutl.custom_object` の 1 か所
        ``.exa`` の読み込みも同じ形で置く
        """
        definition = registry.get(entry.identifier) or entry.definition()
        clip = custom_object_clip(definition.create(), duration=DEFAULT_GENERATED_FRAMES)
        self._view.place(
            insert_clip(self._project, clip, at_frame=frame, track_id=track_id),
            # スクリプトの名前は配布物の名前なので訳さない 本体のエフェクトと同じ名前（ぼかし）でも
            # 訳の表に当てると、別の物の名前（Blur）が出る
            fill_later("{name}を追加", name=entry.label),
        )

    def place_alias(self, alias: Alias, frame: int, track_id: TrackId | None) -> None:
        self._view.place(
            insert_clip(self._project, alias.instantiate(), at_frame=frame, track_id=track_id),
            fill_later("エイリアスを置く: {name}", name=alias.name),
        )

    def manage_aliases(self, frame: int, track_id: TrackId | None) -> None:
        """一覧の窓を開く 〔置く〕で選んだ物を、右クリックした所へ置く（メニューと同じ）"""
        sources = self._view.add_sources
        library = Library(presets=sources.presets, aliases=sources.aliases)
        chosen = sources.open_library(
            self._view, library, kind=ALIAS, pick=ALIAS, capture=self.capture_selected
        )
        if chosen is not None and isinstance(chosen.item, Alias):
            self.place_alias(chosen.item, frame, track_id)

    def place_scene(self, scene_id: SceneId, frame: int, track_id: TrackId | None) -> None:
        scene = self._project.find_scene(scene_id)
        if scene is None:
            return
        self._view.place(
            insert_scene(self._project, scene_id, at_frame=frame, track_id=track_id),
            fill_later("シーンを置く: {name}", name=scene.name),
        )

    def add_effect(self, kind: str) -> None:
        """選んでいるクリップへエフェクトを掛ける 何本選んでいても取り消しは 1 回

        そのエフェクトが効くクリップ（:func:`clip_roles`）にだけ掛ける 映像と音声を
        一緒に選んでいるときに、音声のクリップへ映像のエフェクトを積んでも何も起きず、
        設定パネルに効かない項目が増えるだけになる
        """
        definition = registry.get(kind)
        if definition is None:
            return
        audio = definition.audio_process is not None
        project = self._project
        targets: list[ClipId] = []
        for clip_id in self._view.selected_clips:
            located = project.timeline.locate_clip(clip_id)
            if located is None:
                continue
            picture, sound = clip_roles(project, *located)
            if sound if audio else picture:
                targets.append(clip_id)
        commands: list[Command] = [AddEffect(c, definition.create()) for c in targets]
        # 本数を後ろに足さず文ごと分ける 足すと、出す所で訳すときに足した側が日本語で残る
        # スクリプトの名前は {name} で埋め、取り消しの名前の中でも訳さない
        if is_script_effect(definition.kind):
            label = (
                fill_later("{name}を追加（{count} 本）", name=definition.label, count=len(commands))
                if len(commands) > 1
                else fill_later("{name}を追加", name=definition.label)
            )
        else:
            label = (
                fill_later(
                    "{label}を追加（{count} 本）", label=definition.label, count=len(commands)
                )
                if len(commands) > 1
                else fill_later("{label}を追加", label=definition.label)
            )
        self._view.request(commands, label)

    def save_alias(self, clip_id: ClipId) -> bool:
        """クリップの中身を名前を付けて保存する 置いた位置は持たない"""
        located = self._project.timeline.locate_clip(clip_id)
        if located is None:
            return False
        clip = located[1]
        reason = alias_refusal(clip)
        if reason is not None:
            self._view.status_message.emit(tr(reason))
            return False
        sources = self._view.add_sources
        # 名前・分類・上書きの指定は保存の窓で決める（#276 の追記） 既定の名前はテキストの頭から
        # 作るので、同じ文言の別の見た目を続けて保存すると重なりやすい 重なれば窓の中で警告し、
        # 上書きの印を入れるまで保存させない 上書きした前の内容はごみ箱へ移る
        saved = library_save.save_look(
            self._view,
            Library(presets=sources.presets, aliases=sources.aliases),
            ALIAS,
            make=lambda name, category: Alias.of(name, clip, category=category),
            suggestion=_suggested_name(clip),
            ask=sources.ask_save,
            tell=self._view.status_message.emit,
        )
        if saved is None:
            return False
        self._view.status_message.emit(tr("エイリアス「{name}」を保存した", name=saved.name))
        return True

    def capture_selected(
        self, kind: LibraryKind, name: str, category: str
    ) -> Preset | Alias | None:
        """選んでいる主のクリップの見た目（一覧の窓の〔いまのクリップで上書き〕）

        主は最後に選んだ 1 本（設定パネルに出ている物） 最初の 1 本を使うと、何本も選んで
        いるときに見えていないクリップで上書きする
        """
        primary = self._view.selected_clip
        located = self._project.timeline.locate_clip(primary) if primary is not None else None
        if located is None:
            return None
        return library_save.capture_look(self._project, *located, kind, name, category)


def _suggested_name(clip: Clip) -> str:
    """名前の既定 テキストなら中身の頭 並んだときに見分けが付く"""
    source = clip.source
    if source is None:
        # 保存の窓に出す名前の候補 本人が直してから保存するので、画面の言語に合わせる
        return tr("エイリアス")
    script = custom_object_script(clip)
    if script is not None:
        return f"{tr(CUSTOM_OBJECT_LABEL)} {script_label(script.kind)}"
    definition = source_registry.get(source.kind)
    label = tr(definition.label) if definition is not None else source.kind
    text = source.params.get("text")
    if isinstance(text, str) and text.strip():
        return f"{label} {text.strip().splitlines()[0][:16]}"
    return label


def _lazily(menu: QMenu, fill: Callable[[], None]) -> None:
    """開いたときに一度だけ中身を作る 開くまで置き場を読まない"""

    def populate() -> None:
        if menu.isEmpty():
            fill()

    menu.aboutToShow.connect(populate)


def _placeholder(menu: QMenu, text: str) -> None:
    menu.addAction(text).setEnabled(False)


def _action(menu: QMenu, text: str, slot: Callable[[], object]) -> QAction:
    """メニューに項目を足す ``triggered`` の引数（押されたかどうか）は捨てる"""
    action = menu.addAction(text)
    action.triggered.connect(lambda _checked=False: slot())
    return action
