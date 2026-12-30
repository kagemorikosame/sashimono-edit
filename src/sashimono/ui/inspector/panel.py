"""オブジェクト設定パネル

選んだクリップの中身とエフェクトを、パラメータ定義から自動で組み立てて見せる
エフェクトを増やしてもここに手を入れる必要は無い

自分ではプロジェクトを書き換えない 操作はすべてコマンドとして外へ出す
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QIcon,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from sashimono.compat.aviutl import is_script_effect
from sashimono.compat.looks import (
    apply_preset_commands,
    capture_preset,
    effects_for_clip,
    picture_and_sound,
    preset_commands_for,
)
from sashimono.core.commands import (
    AddEffect,
    AddStroke,
    AdoptLegacyStroke,
    ClearKeyframes,
    Command,
    MoveEffect,
    MoveStroke,
    ParamPath,
    ParamTarget,
    RemoveEffect,
    RemoveKeyframe,
    RemoveStroke,
    SetClipProperty,
    SetEffectEnabled,
    SetKeyframe,
    SetParam,
    SetStrokeEnabled,
)
from sashimono.core.commands.fit import fit_commands, placed_small, small_note
from sashimono.core.commands.fixed import (
    FADE_EFFECT_KIND,
    FLIP_EFFECT_KIND,
    TRANSFORM_EFFECT_KIND,
    VOLUME_EFFECT_KIND,
    fixed_effect,
    takes_picture_items,
)
from sashimono.core.commands.preset import (
    PresetOptions,
)
from sashimono.core.i18n import fill_later, tr, tr_filled, tr_later
from sashimono.core.io import Preset, PresetStore
from sashimono.core.io.aliases import Alias, AliasStore
from sashimono.core.io.library import PRESET, Library, LibraryKind
from sashimono.core.model import (
    LEGACY_BORDER_COLOR,
    LEGACY_BORDER_WIDTH,
    MAX_STROKES,
    AnimatedValue,
    Clip,
    ClipId,
    Effect,
    EffectId,
    GeneratedSource,
    ParamValue,
    Project,
    Stroke,
    StrokeId,
    Track,
    legacy_in_use,
    legacy_stroke,
)
from sashimono.effects import (
    CheckSpec,
    FileSpec,
    FontSpec,
    FontStyleSpec,
    GradientSpec,
    GridSpec,
    ParameterSpec,
    TextSpec,
    TrackSpec,
    registry,
)
from sashimono.effects.blending import BLEND_MODES
from sashimono.effects.sources import SourceDefinition, Unlock, source_registry
from sashimono.effects.strokes import (
    STROKE,
    STROKE_EFFECT_NOTE,
    next_stroke,
    stroke_effect_definitions,
    takes_stroke_effect,
)
from sashimono.effects.unlock import unlock_commands
from sashimono.engine.gpu import BlendMode
from sashimono.engine.sources import missing_glyphs
from sashimono.ui import library_dialog, library_save
from sashimono.ui.flow_layout import ElidedLabel
from sashimono.ui.inspector.alias import IdSwap
from sashimono.ui.inspector.gradient import GradientEditor
from sashimono.ui.inspector.header import (
    ClipHeader,
    ClipIdentity,
    MediaDefaultsBar,
    defaults_target,
    identify_clip,
)
from sashimono.ui.inspector.widgets import (
    FontStyleEditor,
    ParameterEditor,
    TextEditor,
    TrackEditor,
    create_editor,
)
from sashimono.ui.inspector.widgets import shown as shown_label
from sashimono.ui.preview_handles import ALIGNMENTS
from sashimono.ui.theme import Colors, theme_signals, themed_style
from sashimono.ui.wheel_guard import WheelGuard

# 当てる入口と写し方は compat/looks.py へ移した（AI の道具も使う #328） 画面の試験が
# ここから読むので、ここからも出す
__all__ = [
    "InspectorPanel",
    "KeyframeControls",
    "apply_preset_commands",
    "capture_preset",
    "picture_and_sound",
]

#: 合成方法の表示名
#: 値は日本語のまま持つ（AviUtl の名前と同じ） 出す所で tr を通す
BLEND_LABELS = {
    BlendMode.NORMAL: tr_later("通常"),
    BlendMode.ADD: tr_later("加算"),
    BlendMode.MULTIPLY: tr_later("乗算"),
    BlendMode.SCREEN: tr_later("スクリーン"),
    BlendMode.SUBTRACT: tr_later("減算"),
    BlendMode.OVERLAY: tr_later("オーバーレイ"),
    BlendMode.LIGHTEN: tr_later("比較(明)"),
    BlendMode.DARKEN: tr_later("比較(暗)"),
    **{mode: label for mode, label in BLEND_MODES if mode in BlendMode.EXTENDED},
}


#: 〔プリセット…〕のメニューで「保存」の項目に持たせる印 一覧の項目はプリセットそのものを持つ
_SAVE_PRESET = "save_preset"
#: 同じく「一覧で整理・見本で選ぶ」の項目の印（#276 #277）
_MANAGE_PRESETS = "manage_presets"

#: 配置のテンプレートのボタンの印 :data:`ALIGNMENTS` と同じ並び（左上から右下へ）
_ALIGN_MARKS = ("↖", "↑", "↗", "←", "●", "→", "↙", "↓", "↘")


def _same_effect(
    primary: Clip, other: Clip, effect_id: EffectId, *, after: bool = False
) -> Effect | None:
    """主のクリップのエフェクトに当たる、相手側のエフェクト 同じ種類の同じ順番で探す

    場面切り替えは前の場面と後の場面で別の列を持つので、同じ列の中で探す
    """
    mine = primary.after_effects if after else primary.effects
    theirs = other.after_effects if after else other.effects
    found = next((e for e in mine if e.id == effect_id), None)
    if found is None:
        return None
    if found.fixed:
        # 描画・音声の欄どうしで当てる 何個目かで数えると、相手が同じ種類のふつうの
        # エフェクトを欄より前に持つとき、欄ではなくそちらの値が変わる
        return next((e for e in theirs if e.fixed and e.kind == found.kind), None)
    # 同じ種類が何個目かを数える 種類の一覧から探すと、2 個目以降でも 0 番目が出る
    index = sum(1 for e in mine[: mine.index(found)] if e.kind == found.kind)
    same = [e for e in theirs if e.kind == found.kind]
    return same[index] if index < len(same) else None


def _moved_path(path: ParamPath, primary: Clip, other: Clip) -> ParamPath | None:
    if path.stroke_id is not None:
        # 縁取りの層は主のクリップだけに当てる 層の数も並びもクリップごとに違い、何番目で
        # 相手を探すと、違う太さの層の値まで同じにしてしまう
        return None
    if path.target is ParamTarget.CLIP:
        return replace(path, clip_id=other.id)
    if path.target is ParamTarget.SOURCE:
        if primary.source is None or other.source is None:
            return None
        if primary.source.kind != other.source.kind:
            return None
        if path.name not in other.source.params:
            return None
        return replace(path, clip_id=other.id)
    if path.effect_id is None:
        return None
    twin = _same_effect(primary, other, path.effect_id, after=path.after)
    if twin is None or path.name not in twin.params:
        return None
    return replace(path, clip_id=other.id, effect_id=twin.id)


def _for_clip(command: Command, primary: Clip, other: Clip) -> Command | None:
    """主のクリップ向けのコマンドを、ほかのクリップ向けに作り直す 当てられなければ ``None``"""
    if isinstance(command, SetClipProperty):
        return replace(command, clip_id=other.id)
    if isinstance(command, SetParam | SetKeyframe | RemoveKeyframe | ClearKeyframes):
        path = _moved_path(command.path, primary, other)
        return None if path is None else replace(command, path=path)
    if isinstance(command, SetEffectEnabled):
        if command.stroke_id is not None:
            return None
        # 描画・音声の組の切り替えは選んだ全部へ 主だけ切り替わると、一緒に値を変えた
        # ほかのクリップと欄の効き方が食い違う
        twin = _same_effect(primary, other, command.effect_id, after=command.after)
        return None if twin is None else replace(command, clip_id=other.id, effect_id=twin.id)
    # エフェクトの追加や並べ替えは、主のクリップだけに当てる（増やすと元へ戻しにくい）
    return None


class InspectorPanel(QWidget):
    """選択中のクリップの設定"""

    #: 編集操作 引数はコマンドの一覧と、履歴に出す操作名
    #: 名前は object で渡す str で宣言すると Qt が文字だけに写し、fill_later の形（Filled）が落ちて
    #: 英語の画面の〔元に戻す〕に日本語が出る
    commands_requested = Signal(list, object)
    #: 直前の操作の続き（文字の欄で続けて打った分） 直前の段がまだ一番上に残っていれば、
    #: 同じ段へまとめてよい 1 文字ごとに段を積むと、打った言葉を戻すのに文字の数だけ取り消す
    #: 名前は object で渡す str で宣言すると Qt が文字だけに写し、fill_later の形（Filled）が落ちて
    #: 英語の画面の〔元に戻す〕に日本語が出る
    commands_continued = Signal(list, object)
    #: ドラッグ中の途中経過 履歴に残さずプレビューだけ更新する
    preview_requested = Signal(object)
    #: グラフエディタで開くパラメータが選ばれた
    curve_selected = Signal(object)
    #: キーフレームを打った・消した・前後へ飛んだ値 グラフエディタに同じ値を出す
    #: （開いていなければ開かない 押すたびに窓が開くと、打つだけの人の邪魔になる）
    param_focused = Signal(object)
    #: 再生位置を動かしたい（◀ ▶ で前後のキーへ） 引数はタイムラインのフレーム
    seek_requested = Signal(int)
    #: 触ったエフェクト（値を変えた・組を押した） プレビューが部分フィルタの範囲の枠を
    #: どのエフェクトについて出すかを決めるのに使う
    effect_focused = Signal(str)
    #: 配置のテンプレート（左上・中央など）が押された 引数は :data:`ALIGNMENTS` の名前
    #: 大きさは描く側の枠で決まるので、枠を持つプレビューが X・Y を決める
    align_requested = Signal(str)
    #: 〔この設定を素材の既定にする〕（#556） 引数はクリップの ID 覚えるのは窓の側
    #: （右クリックと同じ口 本人の設定を見て作品の外にも覚える）
    media_defaults_requested = Signal(str)
    #: 〔素材の既定を消す〕（#556） 引数は素材の ID
    media_defaults_cleared = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        #: 窓から渡された本当のプロジェクトと選択
        self._real_project: Project | None = None
        self._real_selection: tuple[ClipId, ...] = ()
        #: 欄を作ったときの主のクリップ（:mod:`~sashimono.ui.inspector.alias` の「元」）
        self._built: Clip | None = None
        #: 元と今の主のクリップの ID の入れ替え 構成が同じクリップへ選び替えたとき、欄を
        #: 作り直さずに向け直す（#431） 欄から出る命令と在りかはこれを通して今の ID へ戻す
        self._swap = IdSwap()
        #: 欄が見るプロジェクトと選択 :attr:`_swap` を当てた物で、今の主のクリップが元の ID を
        #: 名乗る 欄を組み立てる所と値を読む所はこちらだけを見る
        self._project: Project | None = None
        self._clip_id: ClipId | None = None
        self._selection: tuple[ClipId, ...] = ()
        #: スライダーを押している最中に来た選び替え 離したときに当てる
        self._pending_selection: tuple[ClipId, ...] | None = None
        self._presets = PresetStore()
        #: 自作のエイリアスの置き場 一覧の窓（#276）でプリセットと並べて整理するのに使う
        self._aliases = AliasStore()
        #: プリセットの当て方（設定 :attr:`Preferences.preset_options`）
        self._preset_options = PresetOptions()
        self._frame = 0
        #: パラメータごとの入力欄 プロジェクトが変わったときに値を入れ直す
        self._editors: dict[tuple[str, str], ParameterEditor] = {}
        #: パラメータごとのキーフレームの ◀ ◆ ▶ 再生位置が動くたびに見た目を直す
        self._key_controls: dict[tuple[str, str], KeyframeControls] = {}
        #: 前の版のファイルで、クリップがまだ持っていない描画・音声の欄 既定の値で見せ、
        #: 触ったときに :class:`AddEffect` で足してから値を入れる（1 回の取り消しで戻る）
        #: 開いただけで足すと、見ただけのクリップまで変更が入り、保存を促される
        self._virtual: dict[EffectId, tuple[ClipId, Effect]] = {}
        #: 層を持たないテキストの縁を見せる仮の縁取りの層と、そのクリップ 触ったときに
        #: :class:`AdoptLegacyStroke` で本物の層へ移してから値を入れる
        #: （:attr:`_virtual` と同じ考え）
        self._virtual_strokes: dict[StrokeId, ClipId] = {}
        #: ダブルクリックで初期値へ戻すか（設定 :attr:`Preferences.double_click_reset`）
        self._double_click_reset = True
        #: 今出している欄の構成の指紋（:meth:`_layout_key`） 同じなら作り直さずに値だけ
        #: 入れ直す 作り直すと、打っている欄が消えてフォーカスが外れる（Issue #251）
        self._shown_layout: object = None
        #: 今出している欄を作ったときの選択（:meth:`_selection_key`） 選び替えでは
        #: :attr:`_selection` が作り直しより先に変わるので、作り直す前の選択はこちらで覚える
        self._shown_selection: _SelectionKey = (None, frozenset())
        #: 今の欄の値を入れたときの :meth:`_values_key` 同じなら編集が来ても入れ直さない
        self._shown_values: tuple[Clip | None, ClipIdentity | None] = (None, None)
        #: フォーカスを持てる部品を、何の値の物かで引く 作り直した後に同じ欄へ戻すため
        #: 入力欄（:attr:`_editors`）のほか、合成モードやクリップの入り切りも入る
        self._focus_owners: dict[tuple[str, str], QWidget] = {}
        #: 値だけ入れ直すときに、入力欄以外（合成モード・組の有効の切り替えなど）を
        #: 今のクリップに合わせる手
        self._refreshers: list[Callable[[Clip], None]] = []
        #: スライダーを押している最中に更新が来た 構成が変わるなら作り直しを、変わらない
        #: なら押している欄への値の入れ直しを、離すまで待っている
        self._update_pending = False
        #: 選び替えで外した、組んである欄（新しい順 #442 A） 同じ構成のクリップを選び直したら
        #: 組み直さずにこれを出して向け直す 何も選ばない所を挟んだり、映像と文字を行き来
        #: したりするたびに組み直すと、1 回 16〜23ms かかっていた
        self._parked: list[_Parked] = []

        #: 何のクリップの設定を見ているか（種類・名前・トラック）
        self._title = ClipHeader(self)
        #: 見出しの下の素材の既定の入口（#556） 欄の組み直しとは別に出し入れする
        #: 既定を覚えても消してもクリップは変わらず、欄の値の入れ直し（:meth:`_values_key`）が
        #: 起きないので、組み直しの側に載せると「既定あり」が古いまま残る
        self._defaults = MediaDefaultsBar(self)
        self._defaults.remember_requested.connect(self.media_defaults_requested)
        self._defaults.clear_requested.connect(self.media_defaults_cleared)

        #: 送りに入れる台 作り直しても残す（入れ替えると送りの位置が頭へ戻る）
        self._body = QWidget(self)
        self._holder = QVBoxLayout(self._body)
        self._holder.setContentsMargins(0, 0, 0, 0)
        #: 欄を並べる中身 作り直すたびに新しい物と入れ替える（:meth:`_rebuild`）
        self._content, self._body_layout = _new_content()
        self._body_layout.addStretch(1)
        self._holder.addWidget(self._content)

        scroll = QScrollArea(self)
        scroll.setWidget(self._body)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # 横には巻物にしない 横に巻けると、パネルを狭めたときに中身が右へはみ出し、
        # 見出しの ✕ と数値欄の単位が隠れたまま気付かれない 中身が入る幅を
        # パネルの最小の幅にする（:meth:`_fit_width`）
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll = scroll
        #: 焦点の無い欄へのホイールを送りへ回す（設定 :attr:`Preferences.wheel_unfocused`）
        self._wheel_guard = WheelGuard(scroll, self)

        self._add_button = QPushButton(tr("エフェクトを追加…"), self)
        self._add_button.clicked.connect(self._show_effect_menu)
        self._add_button.setEnabled(False)

        self._preset_button = QPushButton(tr("プリセット…"), self)
        self._preset_button.clicked.connect(self._show_preset_menu)
        self._preset_button.setEnabled(False)
        self._preset_button.setToolTip(
            tr(
                "選んでいるクリップの見た目を保存し、ほかのクリップへ当てる\n"
                "クリップごと置き直すのはエイリアス（タイムラインの右クリックの追加）"
            )
        )

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(0)
        buttons.addWidget(self._add_button, 1)
        buttons.addWidget(self._preset_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._title)
        layout.addWidget(self._defaults)
        layout.addWidget(scroll, 1)
        layout.addLayout(buttons)

    # --- 外から差し替えるもの ---

    def set_project(self, project: Project) -> None:
        """新しいプロジェクトを見る 編集のたびに呼ばれる

        欄の構成が同じなら、作り直さずに値だけ入れ直す 入力欄の値を 1 文字確定する
        たびにここへ来るので、作り直すと打っている欄が消え、2 文字目からはウィンドウ本体
        （S の分割・スペースの再生）へ届いていた（Issue #251）
        """
        self._real_project = project
        self._show_project()
        self._show_media_defaults()

    def _point_at_current(self) -> None:
        """今の主のクリップへ欄を向け直す入れ替えを決め、欄が見るプロジェクトと選択を作る

        構成の違うクリップへ向け直せるかはここでは決めない 入れ替えた後の構成の指紋
        （:meth:`_layout_key`）が欄を作ったときと同じかで決め、違えば作り直す
        """
        real = self._real_project
        primary = self._real_selection[0] if self._real_selection else None
        swap: IdSwap | None = IdSwap()
        if real is not None and primary is not None and self._built is not None:
            located = real.timeline.locate_clip(primary)
            if located is not None:
                swap = IdSwap.between(self._built, located[1])
        self._swap = swap or IdSwap()
        self._project = self._swap.project(real) if real is not None else None
        self._selection = self._swap.apply(self._real_selection)
        self._clip_id = self._selection[0] if self._selection else None

    def _show_project(self) -> None:
        self._point_at_current()
        busy = self._busy()
        if self._layout_key() == self._shown_layout:
            if not self._update_pending and self._shown_values == self._values_key():
                # 出しているクリップに関係しない編集（別のクリップを動かした・素材を足した）
                # 欄の値は前のままでよい 入れ直すと、選んだクリップのエフェクトが多いほど
                # 関係ない編集 1 回が重くなっていた（#431 15 個で 1 回 50 ms ほど）
                # 押している欄の入れ直しを待っている間は飛ばさない 飛ばすと、押している間に
                # 外から変わった値が、離した後も欄に出ない
                return
            self._refresh_values()
            # 押している欄は値の入れ直しを飛ばした（つまみが跳ねる） 離したときにもう 1 度
            # 入れ直す 待たないと、押している間に取り消しや AI が値を変え、動かさずに
            # 離した（確定が出ない）とき、モデルは外の値なのに欄は押す前の値のまま残る
            self._update_pending = busy
            return
        if busy:
            # スライダーを押している最中 作り直すと掴んでいた部品が消えてドラッグが切れる
            # 離したとき（:meth:`_after_interaction`）に作り直す
            self._update_pending = True
            return
        self._rebuild()

    def _busy(self) -> bool:
        return any(
            isinstance(owner, ParameterEditor) and owner.is_busy()
            for owner in self._focus_owners.values()
        )

    def _after_interaction(self) -> None:
        """押している最中の操作が終わった 待っていた作り直しか値の入れ直しを済ませる

        離した知らせはスライダーが離したことを受け取る前に来ることがある その場では
        まだ押している扱いなので、受け取り終えた後（次の巡り）に確かめる
        """
        if self._update_pending:
            QTimer.singleShot(0, self, self._settle)

    def _settle(self) -> None:
        if not self._update_pending or self._busy():
            return
        pending, self._pending_selection = self._pending_selection, None
        if pending is not None:
            self._update_pending = False
            self.set_selection(pending)
            return
        self._show_project()

    def set_clip(self, clip_id: ClipId | None) -> None:
        self.set_selection((clip_id,) if clip_id is not None else ())

    def set_selection(self, clip_ids: tuple[ClipId, ...]) -> None:
        """選んでいるクリップ 先頭が主のクリップで、設定パネルはそれを出す

        何本も選んでいれば、触った設定を選んだ全部へ当てる（同じ設定を持つものだけ）
        """
        self._select(tuple(clip_ids))
        self._show_media_defaults()

    def _show_media_defaults(self) -> None:
        """素材の既定の入口（#556）を、今の主のクリップに合わせる

        本当のプロジェクトと選択を見る（欄の向け直しの入れ替えを通さない） 窓へ渡す ID は
        本当の物でないと、別のクリップの置き方を覚える スライダーを押している間に来た
        選び替えは、欄と同じく離すまで待つ 入口だけ先に向け直すと、欄と入口が別のクリップを指す
        """
        project = self._real_project
        primary = self._real_selection[0] if self._real_selection else None
        found = defaults_target(project, primary) if project is not None and primary else None
        if found is None:
            self._defaults.show_target(None, None)
        else:
            self._defaults.show_target(found[0].id, found[1])

    @property
    def defaults_bar(self) -> MediaDefaultsBar:
        """見出しの下の素材の既定の入口（#556）"""
        return self._defaults

    def _select(self, clip_ids: tuple[ClipId, ...]) -> None:
        self._pending_selection = None
        if clip_ids == self._real_selection:
            return
        primary = clip_ids[0] if clip_ids else None
        same_primary = self._real_selection[:1] == clip_ids[:1]
        if not same_primary and not self._busy():
            self._commit_typing()
        if not same_primary and self._busy():
            # スライダーを押している最中 作り直すと掴んでいた部品が消えてドラッグが切れ、
            # 向け直すと掴んだまま別のクリップの値を動かす 離したとき（:meth:`_after_interaction`）
            # に当てる
            self._pending_selection = clip_ids
            self._update_pending = True
            return
        self._real_selection = clip_ids
        self._point_at_current()
        if primary is not None and self._layout_key() == self._shown_layout:
            # 同じ構成の欄がもう出ている（主が同じか、構成が同じクリップへの選び替え）
            self._retarget_others()
            return
        # フォーカスのある欄は、取っておく前に覚える 取っておくと欄が隠れてフォーカスが外れ、
        # 組み直しの側（:meth:`_rebuild`）では戻す先を見失う 打っている最中に AI が構成の
        # 違うクリップを選ぶと、共通の欄（名前など）へ打ち続けられなくなる
        place = self._focused_place()
        if place is not None and primary is not None:
            place = replace(place, key=self._carried_key(place.key, primary))
        if primary is not None and self._unpark():
            if place is not None:
                self._restore_focus(place)
            return
        # 今の欄は捨てずに取っておく 空いた所を押して選びを外し、また同じ種類のクリップを
        # 選ぶと、外したときと選んだときで 2 回組み直していた（#442 A）
        self._park()
        self._rebuild()
        if place is not None:
            self._restore_focus(place)

    def _park(self) -> None:
        """出している欄を外して取っておく 代わりに空の中身を出す

        取っておくのは :data:`PARKED_PANELS` 個まで 古い物から捨てる 組んだ欄は部品を
        たくさん抱えるので、構成の数だけ溜めるとメモリと、隠れた部品の後片付けが増える
        """
        if self._shown_layout is None or self._built is None:
            return
        self._parked.insert(
            0,
            _Parked(
                content=self._content,
                body_layout=self._body_layout,
                built=self._built,
                layout=self._shown_layout,
                editors=self._editors,
                key_controls=self._key_controls,
                virtual=self._virtual,
                virtual_strokes=self._virtual_strokes,
                focus_owners=self._focus_owners,
                refreshers=self._refreshers,
            ),
        )
        for dropped in self._parked[PARKED_PANELS:]:
            dropped.content.setParent(None)
            dropped.content.deleteLater()
        del self._parked[PARKED_PANELS:]
        # 新しい入れ物にする 取っておいた欄の表は、出し直すときにそのまま戻す
        # （:meth:`_rebuild` は今の表を空にするので、同じ物を渡したままにすると消える）
        self._editors = {}
        self._key_controls = {}
        self._virtual = {}
        self._virtual_strokes = {}
        self._focus_owners = {}
        self._refreshers = []
        empty, layout = _new_content()
        layout.addStretch(1)
        self._swap_content(empty, layout, keep_old=True)
        self._built = None
        self._shown_layout = None

    def _unpark(self) -> bool:
        """取っておいた欄のうち、今の主のクリップと同じ構成の物があれば出す 出したら真

        構成は、取っておいた欄を組んだクリップを元にした入れ替え（:attr:`_swap`）を当てて
        比べる 欄を向け直すとき（:meth:`_retarget_others`）と同じ比べ方
        """
        current = self._built
        found: _Parked | None = None
        for entry in self._parked:
            self._built = entry.built
            self._point_at_current()
            if self._layout_key() == entry.layout:
                found = entry
                break
        self._built = current
        self._point_at_current()
        if found is None:
            return False
        self._parked.remove(found)
        self._park()
        self._swap_content(found.content, found.body_layout, keep_old=False)
        self._editors = found.editors
        self._key_controls = found.key_controls
        self._virtual = found.virtual
        self._virtual_strokes = found.virtual_strokes
        self._focus_owners = found.focus_owners
        self._refreshers = found.refreshers
        self._built = found.built
        self._point_at_current()
        self._shown_layout = found.layout
        self._shown_selection = self._selection_key()
        # 前に出していたときの打ち続けは区切る 続けると、1 回の取り消しで別のクリップの
        # 編集まで戻る（:meth:`_retarget_others` と同じ）
        for owner in self._focus_owners.values():
            if isinstance(owner, TextEditor):
                owner.forget_typing()
        self._add_button.setEnabled(True)
        self._preset_button.setEnabled(True)
        # 値は全部入れ直す 取っておいた間に別のクリップの値のまま残っている
        self._refresh_values()
        self._fit_width()
        return True

    def _swap_content(self, content: QWidget, layout: QVBoxLayout, *, keep_old: bool) -> None:
        """台の中身を ``content`` に替える ``keep_old`` なら前の中身を隠して取っておく

        替える間は描き直しを止める（#442 A の 3） 止めないと、外した直後の空の台と、
        入れた直後の幅の合わない中身が 1 度ずつ描かれる
        """
        old = self._content
        self._body.setUpdatesEnabled(False)
        try:
            self._holder.replaceWidget(old, content)
            self._content, self._body_layout = content, layout
            content.show()
            old.hide()
            if not keep_old:
                old.setParent(None)
                old.deleteLater()
        finally:
            self._body.setUpdatesEnabled(True)

    def _commit_typing(self) -> None:
        """打ちかけて確定していない欄（数の欄・ファイルの欄）を、今の選びのうちに確定する

        選びを変えてから確定させると、欄を離れたときの確定が新しい選びへ当たる（向け直した
        欄では新しいクリップの値になる） 確定した命令はここで窓へ届き、今の選びのまま当たる
        """
        focus = self.window().focusWidget()
        if focus is None or not self._body.isAncestorOf(focus):
            return
        if isinstance(focus, QAbstractSpinBox):
            # 打った数字は離れるか Enter で確定する（打つたびには確定しない）
            focus.interpretText()
        elif isinstance(focus, QLineEdit) and focus.isModified():
            # 2 度確定しないよう、確定した印を先に付ける（離れたときの確定は直したときだけ）
            focus.setModified(False)
            focus.editingFinished.emit()

    def _retarget_others(self) -> None:
        """出ている欄のまま、選びだけが変わった 値を入れ直す

        欄は作り直さない 主のクリップが同じなら出す欄も値も変わらず、当てるほかのクリップは
        触ったときに :attr:`_selection` から探す（:meth:`_others_in_selection`） 構成が同じ
        別のクリップなら、:attr:`_swap` で欄をそちらへ向け直してある 選ぶたびに作り直すと、
        テキストだけのクリップでも 1 回 50 ms、エフェクトが 15 個で 200 ms ほどかかっていた
        （#429 #431）

        打ち続けは区切る 前の相手へ当てた段へ次の 1 文字をまとめると、1 回の取り消しで
        別の相手の編集まで戻る（:meth:`_restore_focus` と同じ理由）
        """
        moved = self._shown_selection[0] != self._selection_key()[0]
        self._shown_selection = self._selection_key()
        for owner in self._focus_owners.values():
            if not isinstance(owner, TextEditor):
                continue
            if moved:
                owner.forget_typing()
            else:
                owner.continue_typing(None)
        if moved:
            self._refresh_values()
            return
        # 主のクリップが同じなら値は変わらない 見出しの本数だけ直す 値まで入れ直すと、
        # 数の欄に打ちかけて確定していない数字が、AI が選びを足しただけで消える
        clip = self._clip()
        if clip is not None:
            self._show_identity(clip)

    def _selection_key(self) -> _SelectionKey:
        """今の選択を比べる形 主のクリップと、まとめて当てるほかのクリップの集まり

        本当の ID で持つ 欄を向け直している間は欄の側の ID が同じでも、当たる先は違う
        """
        primary = self._real_selection[0] if self._real_selection else None
        others = frozenset(c for c in self._real_selection if c != primary)
        return primary, others

    def set_double_click_reset(self, enabled: bool) -> None:
        """名前（数はスライダーも）のダブルクリックで初期値へ戻すか 設定から

        切ったら本当に戻さない 行の説明（補足）からも消すので、作り直す
        """
        if enabled == self._double_click_reset:
            return
        self._double_click_reset = enabled
        self._rebuild()

    def set_wheel_unfocused(self, enabled: bool) -> None:
        """焦点の無い欄でもホイールで値を変えるか 設定から 欄は作り直さずに効く"""
        self._wheel_guard.enabled = not enabled

    def _if_resettable(self, reset: Callable[[], None]) -> Callable[[], None] | None:
        """ダブルクリックで戻す手 設定で切ってあれば ``None``（行に付けない）"""
        return reset if self._double_click_reset else None

    def set_frame(self, frame: int) -> None:
        """再生位置 キーフレームの打点とアニメーション中の表示値に使う"""
        if frame == self._frame:
            return
        self._frame = frame
        self._refresh_animated()

    # --- 組み立て ---

    def _clip(self) -> Clip | None:
        located = self._located()
        return located[1] if located is not None else None

    def _real_located(self) -> tuple[Track, Clip] | None:
        """本当のプロジェクトの主のクリップ 保存する見た目はこちらから取る（ID を入れ替えない）"""
        if self._real_project is None or not self._real_selection:
            return None
        return self._real_project.timeline.locate_clip(self._real_selection[0])

    def _located(self) -> tuple[Track, Clip] | None:
        if self._project is None or self._clip_id is None:
            return None
        return self._project.timeline.locate_clip(self._clip_id)

    def _picture_and_sound(self, track: Track, clip: Clip) -> tuple[bool, bool]:
        """絵を描くクリップか・音を鳴らすクリップか

        混合トラックはクリップが絵と音の両方を持てるので、トラックの種類ではなく
        draws_picture と plays_sound で決める
        """
        return picture_and_sound(self._project, track, clip)

    def _layout_key(self) -> object:
        """欄の構成を決める物を並べた指紋 値は入れない

        ここに無い物が変わっても作り直さないので、:meth:`_rebuild` で行や組を出すか
        決める条件を足したら、ここにも足す 足し忘れると、出るはずの行が出ないまま残る
        作り直す道は残してあるので、迷ったら入れる（多く入れても作り直しが増えるだけ）
        """
        located = self._located()
        if located is None:
            return None
        track, clip = located
        picture, sound = self._picture_and_sound(track, clip)
        source: tuple[str, frozenset[str], frozenset[tuple[str, str]], str] | None = None
        if clip.source is not None:
            definition = source_registry.get(clip.source.kind)
            unused = (
                definition.unused_names(clip.source.params)
                if definition is not None
                else frozenset()
            )
            # 灰色にする欄と理由も構成に入れる 組み方やスタイルを変えたときに欄を作り直さないと、
            # 折り返しの幅や太字が灰色のまま（または使えないのに触れるまま）残る
            # 理由まで入れるのは、同じ欄の理由だけが変わったときに添え書きを古いまま残さないため
            locked = (
                frozenset(definition.locked_reasons(clip.source.params).items())
                if definition is not None
                else frozenset()
            )
            absent = missing_glyphs(clip.source)
            # 書体に無い字の添え書き（#494） 字か書体を変えたら出し直す
            missing = _absent_note(clip.source, absent) if absent else ""
            source = (clip.source.kind, unused, locked, missing)
        # 小さく入った知らせ（#494） 拡大率や解像度を変えたら出し直す
        small = None if self._project is None else placed_small(self._project, clip)
        return (
            clip.id,
            None if small is None else small_note(small),
            picture,
            sound,
            source,
            clip.media_id,
            clip.is_filter,
            clip.is_group,
            clip.is_camera,
            takes_picture_items(clip),
            self._is_movie(clip),
            self._native_capable(clip),
            clip.hold_at,
            self._start_maximum(clip),
            # 欄に出す項目（#364 模様の種類やバーを触ったかで変わる）も入れる 入れないと、
            # 単色の模様から線形へ替えてもバーが出ない
            tuple(_effect_layout(effect) for effect in clip.effects),
            tuple(_effect_layout(effect) for effect in clip.after_effects),
            self._double_click_reset,
            self._stroke_layout(clip),
        )

    @staticmethod
    def _stroke_layout(clip: Clip) -> object:
        """縁取りの層の組の構成 層の並びと、層ごとのエフェクトの並び

        仮の層（層を持たない字の縁）は ID が作り直しのたびに変わるので、ID ではなく
        「前からの縁がある」ことだけを入れる 入り切りは作り直さずに入れ直す（refresher）
        """
        source = clip.source
        if source is None or source.kind != "text":
            return None
        if not source.strokes:
            return ("legacy", legacy_in_use(source.params))
        # 層ごとに出す欄（塗りの種類で変わる #312）も入れる 入れないと、単色からグラデーションへ
        # 替えてもバーが出ない
        return tuple(
            (
                stroke.id,
                tuple(_effect_layout(effect) for effect in stroke.effects),
                STROKE.unused_names(stroke.params),
            )
            for stroke in source.strokes
        )

    def _values_key(self) -> tuple[Clip | None, ClipIdentity | None]:
        """欄に出す値を決める物 主のクリップ（作り替えで変わるので同じ物かで比べる）と見出し

        欄の値も入れ直す手（:attr:`_refreshers`）も主のクリップだけから決まる 見出しは
        トラックの名前や素材の名前も読むので、出す中身ごと比べる
        """
        real = self._real_project
        primary = self._real_selection[0] if self._real_selection else None
        located = real.timeline.locate_clip(primary) if real is not None and primary else None
        if real is None or located is None:
            return None, None
        return located[1], identify_clip(real, located[1].id)

    def _refresh_values(self) -> None:
        """作り直さずに、出ている欄へ今の値を入れ直す 欄は信号を出さずに受け取る

        押している最中の欄は飛ばす ドラッグ中のスライダーへ値を入れると、つまみが
        掴んだ所から跳ねる
        """
        self._shown_values = self._values_key()
        clip = self._clip()
        if clip is None:
            return
        self._show_identity(clip)
        for (owner, name), editor in self._editors.items():
            if editor.is_busy():
                continue
            pending = self._virtual.get(EffectId(owner))
            if pending is not None:
                editor.set_value(pending[1].params.get(name))
                continue
            editor.set_value(self._lookup(clip, owner, name))
        for refresh in self._refreshers:
            refresh(clip)
        self._refresh_animated()

    def _rebuild(self) -> None:
        """中身を作り直す

        構成が変わったとき（クリップの切り替え・エフェクトの増減や並べ替え）だけ
        :meth:`set_project` から来る 変わった所を差分で追うと取りこぼしが出るので、
        組み直す 選択中の 1 クリップぶんなら十分に速い

        フォーカスのあった欄は、作り直した後も同じ値の欄へ戻す（カーソルの位置も）
        戻さないと、構成の変わる 1 文字（タイマーの書式の 1 文字目など）で打てなくなる
        """
        focus = self._focused_place()
        self._update_pending = False
        # 今の主のクリップを元にして組む 入れ替えは無し
        primary = self._real_selection[0] if self._real_selection else None
        real = self._real_project
        located = real.timeline.locate_clip(primary) if real is not None and primary else None
        self._built = located[1] if located is not None else None
        self._point_at_current()
        self._editors.clear()
        self._key_controls.clear()
        self._virtual.clear()
        self._virtual_strokes.clear()
        self._focus_owners.clear()
        self._refreshers.clear()
        # 新しい欄は、まだ画面に出ていない別の中身へ組んでから 1 度で差し替える（#431）
        # 出ている台へ 1 つずつ足すと、足すたびに Qt が見た目（スタイルシート）を当て直し、
        # 選び直し 1 回の半分ほどがここに消えていた 古い中身は見張り（WheelGuard）の探し先
        # からも外れるので、新しく作った欄だけを探せばよい
        old = self._content
        self._content, self._body_layout = _new_content()
        self._build()
        self._wheel_guard.watch(self._content)
        # 差し替えより先に覚える 古い台を外すとフォーカスが外れ、欄の確定（ファイルの欄の
        # 打ち終わり）から編集が来ることがある そこで前の構成と比べると、もう 1 度作り直す
        self._shown_layout = self._layout_key()
        self._shown_selection = self._selection_key()
        self._shown_values = self._values_key()
        # 台は入れ替えず中身だけを入れ替える 台ごと入れ替えると送りの位置が頭へ戻り、
        # 下の方のエフェクトを足した・触ったときに触っていた所が見えなくなる
        # 替える間は描き直しを止める（#442 A の 3）
        self._body.setUpdatesEnabled(False)
        try:
            self._holder.replaceWidget(old, self._content)
            # すぐに出す 待つと、出す前の（隠れた）欄では中身の幅が測れない
            self._content.show()
            # すぐには消さない 欄の知らせ（選び替えなど）の途中から作り直しに来ることがあり、
            # 知らせを出している部品をその場で消すと、戻った先で消えた部品を触って落ちる
            # 台から外しておく 残すと、消えるまでの間は古い欄も台の子として探される
            old.hide()
            old.setParent(None)
            old.deleteLater()
        finally:
            self._body.setUpdatesEnabled(True)
        # 中身の幅は画面に出して見た目が当たってから測る 出す前は字の大きさが違う
        self._fit_width()
        if focus is not None:
            self._restore_focus(focus)

    def _focused_place(self) -> _FocusPlace | None:
        """フォーカスのある欄（何の値の欄か・中のどの部品か・カーソル）

        アプリ全体のフォーカス（``QApplication.focusWidget``）ではなく窓の中のフォーカスを見る
        窓が活性でない間（ほかのアプリを前に出している間に AI や素材の解析で更新が来た）は
        アプリ全体のフォーカスが無く、戻す欄を見失う 窓の中のフォーカスなら、戻ったときに
        受ける欄が分かり、:meth:`_restore_focus` の ``setFocus`` もその欄を窓の中で指し直す
        """
        focus = self.window().focusWidget()
        if focus is None or not self._body.isAncestorOf(focus):
            return None
        for key, owner in self._focus_owners.items():
            if owner is not focus and not owner.isAncestorOf(focus):
                continue
            kind = type(focus)
            index = -1 if owner is focus else owner.findChildren(kind).index(focus)
            cursor: tuple[int, int] | None = None
            if isinstance(focus, QPlainTextEdit):
                text_cursor = focus.textCursor()
                cursor = (text_cursor.anchor(), text_cursor.position())
            elif isinstance(focus, QLineEdit):
                position = focus.cursorPosition()
                cursor = (position, position)
            typing = owner.typing_since if isinstance(owner, TextEditor) else None
            # 鍵は本当の ID で覚える 向け直している欄は元のクリップの ID を持っていて、
            # 今のクリップで作り直した欄の鍵と合わない
            return _FocusPlace(
                self._real_key(key), kind, index, cursor, typing, self._shown_selection
            )
        return None

    def _carried_key(self, key: tuple[str, str], primary: ClipId) -> tuple[str, str]:
        """選び替えた先のクリップで、同じ働きのエフェクトの欄の鍵

        エフェクトの数が違うクリップへ選び替えると、入れ替えの組（:class:`IdSwap`）が
        作れず、鍵は欄を組んだクリップのエフェクトの ID のまま残る 種類と、同じ種類の中の
        何番目かで選び替えた先のエフェクトへ対応付ける そうしないと、エフェクトの文字の欄へ
        打っている最中に別のクリップが選ばれたとき、同じ種類の欄があってもフォーカスを見失う
        """
        owner, name = key
        real = self._real_project
        built = self._built
        located = real.timeline.locate_clip(primary) if real is not None else None
        if built is None or located is None:
            return key
        after = located[1]
        for mine, theirs in (
            (built.effects, after.effects),
            (built.after_effects, after.after_effects),
        ):
            if any(effect.id == owner for effect in theirs):
                return key
            found = next((effect for effect in mine if effect.id == owner), None)
            if found is None:
                continue
            nth = [effect.id for effect in mine if effect.kind == found.kind].index(found.id)
            same = [effect.id for effect in theirs if effect.kind == found.kind]
            return (str(same[nth]), name) if nth < len(same) else key
        return key

    def _real_key(self, key: tuple[str, str]) -> tuple[str, str]:
        """欄の鍵（:func:`_editor_key`）の持ち主を、今のクリップの ID へ戻す"""
        owner, name = key
        if owner.startswith(_STROKE_OWNER):
            return f"{_STROKE_OWNER}{self._swap.apply(owner[len(_STROKE_OWNER) :])}", name
        return self._swap.apply(owner), name

    def _restore_focus(self, place: _FocusPlace) -> None:
        """作り直した後、同じ値の欄の同じ部品へフォーカスを戻す 欄が消えていれば戻さない"""
        # 覚えた鍵は本当の ID 取っておいた欄を出し直したときは、欄が組んだクリップの ID で
        # 引くので、入れ替えの組で戻す（組は両向きなので同じ :meth:`_real_key` で戻る）
        # 戻さないと、エフェクトの文字の欄へ打っていたときにフォーカスを見失う
        owner = self._focus_owners.get(self._real_key(place.key))
        if owner is None:
            return
        target: QWidget | None = owner
        if place.index >= 0:
            found = owner.findChildren(place.kind)
            target = found[place.index] if place.index < len(found) else None
        if target is None:
            return
        target.setFocus(Qt.FocusReason.OtherFocusReason)
        if isinstance(owner, TextEditor):
            # 打ち続けを引き継ぐのは同じ選択のままの作り直しだけ フォーカスを変えずに選びが
            # 変わった（AI の select_clip など）ときに引き継ぐと、次の 1 文字が前の選択への段へ
            # まとめられ、1 回の取り消しで別のクリップの編集まで戻る 主のクリップが同じでも、
            # まとめて当てるほかのクリップが変われば（(A, B) から (A, C)）当たる先が違う
            same = place.selection == self._selection_key()
            owner.continue_typing(place.typing if same else None)
        if place.cursor is None:
            return
        anchor, position = place.cursor
        if isinstance(target, QPlainTextEdit):
            length = len(target.toPlainText())
            cursor = target.textCursor()
            cursor.setPosition(min(anchor, length))
            cursor.setPosition(min(position, length), QTextCursor.MoveMode.KeepAnchor)
            target.setTextCursor(cursor)
        elif isinstance(target, QLineEdit):
            target.setCursorPosition(min(position, len(target.text())))

    def _build(self) -> None:
        """今のクリップの欄を組み立てる 空にした後の :meth:`_rebuild` から呼ぶ"""
        located = self._located()
        if located is None:
            self._title.show_identity(None)
            self._add_button.setEnabled(False)
            self._preset_button.setEnabled(False)
            self._body_layout.addStretch(1)
            return
        track, clip = located

        self._add_button.setEnabled(True)
        self._preset_button.setEnabled(True)
        self._show_identity(clip)

        # YMM4 のアイテムの並び 描画 → 中身 → 動画・音声 → 足したエフェクト
        # 絵を描かないクリップ（音声トラック）には描画の組を出さない（出すと、動かしても
        # 何も変わらない合成方法や不透明度が並ぶ） 音を鳴らさないクリップ（映像トラック）には
        # 音量を出さない（リンクした音は音声トラックのクリップの側にある）
        picture, sound = self._picture_and_sound(track, clip)
        shown: set[EffectId] = set()
        # 場面切り替えは下の絵をそのまま入れ替えて描き、不透明度・合成モード・クリッピングを
        # 読まない（描画の欄も持たない） 出すと、動かしても何も変わらない欄が並ぶ
        transition = clip.source is not None and clip.source.kind == "transition"
        if picture and not transition:
            self._body_layout.addWidget(self._build_picture_group(clip, shown))
        if clip.source is not None:
            section = self._build_source_section(clip)
            if section is not None:
                self._body_layout.addWidget(section)
            if clip.source.kind == "text":
                self._build_strokes(clip)
        if picture and self._is_movie(clip):
            self._body_layout.addWidget(self._build_movie_group(clip, shown, sound=sound))
        elif sound:
            self._body_layout.addWidget(self._build_sound_group(clip, shown))

        heading = tr("映像エフェクト") if picture else tr("音声エフェクト")
        if picture and sound:
            heading = tr("映像・音声エフェクト")
        self._body_layout.addWidget(_heading(heading))
        for index, effect in enumerate(clip.effects):
            if effect.id in shown:
                continue
            self._body_layout.addWidget(self._build_effect_section(clip, effect, index))
        # 場面切り替えは、前の場面（上のエフェクト）と後の場面で別に積む
        if clip.source is not None and clip.source.kind == "transition":
            for index, effect in enumerate(clip.after_effects):
                self._body_layout.addWidget(
                    self._build_effect_section(clip, effect, index, after=True)
                )

        self._body_layout.addStretch(1)
        self._refresh_animated()

    def _sections(self) -> list[_Section]:
        """今出している組 作り直しで外した組（消えるのを待っている物）は入れない"""
        found: list[_Section] = []
        for index in range(self._body_layout.count()):
            item = self._body_layout.itemAt(index)
            widget = item.widget() if item is not None else None
            if isinstance(widget, _Section):
                found.append(widget)
        return found

    def _fit_width(self) -> None:
        """数値欄の幅をそろえ、中身が欠けずに入る幅をパネルの最小の幅にする

        最小の幅を中身から決めないと、窓を狭めたときに設定パネルが中身より狭くなり、
        数値欄の「100.00 %」や見出しの ✕ が欠けた（1366 の画面）
        """
        numbers = [editor for section in self._sections() for editor in section.numbers()]
        widest = max((editor.number_width() for editor in numbers), default=0)
        for editor in numbers:
            editor.set_number_width(widest)
        bar = self._scroll.verticalScrollBar().sizeHint().width()
        frame = 2 * self._scroll.frameWidth()
        self._scroll.setMinimumWidth(self._body.minimumSizeHint().width() + bar + frame)

    def _show_identity(self, clip: Clip) -> None:
        identity = identify_clip(self._project, clip.id) if self._project is not None else None
        others = sum(1 for clip_id in self._selection if clip_id != clip.id)
        self._title.show_identity(identity, others=others)

    @property
    def header(self) -> ClipHeader:
        """上の見出し（何のクリップの設定か）"""
        return self._title

    def _describe(self, clip: Clip) -> str:
        if clip.source is not None:
            definition = source_registry.get(clip.source.kind)
            return (
                _shown(definition.label, definition.kind)
                if definition is not None
                else clip.source.kind
            )
        if self._project is not None and clip.media_id is not None:
            media = self._project.find_media(clip.media_id)
            if media is not None:
                return media.name
        return tr("クリップ")

    def _blend_editor(self, parent: QWidget, clip: Clip) -> QComboBox:
        blend = QComboBox(parent)
        for mode in BlendMode.ALL:
            blend.addItem(tr(BLEND_LABELS.get(mode, mode)), mode)
        blend.setCurrentIndex(max(0, blend.findData(clip.blend_mode)))
        blend.currentIndexChanged.connect(
            lambda index: self._emit(
                SetClipProperty(clip.id, "blend_mode", str(blend.itemData(index)))
            )
        )

        def refresh(current: Clip) -> None:
            # 入れ直しで選び替えの知らせを出すと、取り消しのたびに同じ値の段が積まれる
            blocked = blend.blockSignals(True)
            blend.setCurrentIndex(max(0, blend.findData(current.blend_mode)))
            blend.blockSignals(blocked)

        self._refreshers.append(refresh)
        self._focus_owners[("clip", "blend_mode")] = blend
        return blend

    # --- 最初から持つ欄（YMM4 の描画・動画・音声の組） ---

    def _fixed_of(self, clip: Clip, kind: str) -> Effect:
        """クリップが持つ ``kind`` の欄 前の版のファイルで持っていなければ、既定の値の仮の物

        仮の物は触ったときに初めてクリップへ足す（:meth:`_send`）
        """
        found = next((e for e in clip.effects if e.fixed and e.kind == kind), None)
        if found is not None:
            return found
        virtual = fixed_effect(kind)
        self._virtual[virtual.id] = (clip.id, virtual)
        return virtual

    def _effect_row(
        self, section: _Section, clip: Clip, effect: Effect, name: str, label: str
    ) -> None:
        """欄のエフェクトの項目を 1 行 表示名は YMM4 の欄の名前にする"""
        definition = registry.get(effect.kind)
        spec = definition.spec(name) if definition is not None else None
        if spec is None:  # pragma: no cover - 固定の項目の定義は必ずある
            return
        path = ParamPath.of_effect(clip.id, effect.id, name)
        self._param_row(section, tr(label), spec, path, effect.params.get(name))

    def _param_row(
        self,
        section: _Section,
        label: str,
        spec: ParameterSpec,
        path: ParamPath,
        value: ParamValue | None,
        locked: str | None = None,
        *,
        note: bool = True,
        translate: bool = True,
    ) -> None:
        """パラメータ 1 つの行 名前（ダブルクリックで初期値）・入力欄・キーフレームの ◀ ◆ ▶

        ``locked`` は今の設定では効かない理由 欄を灰色にして、理由を吹き出しと欄の下に出す
        触れるままにすると、動かしても絵が変わらず壊れたように見える
        ``note`` が偽なら欄の下の添え書きは出さない（続く欄が同じ理由で、そちらに出すとき）
        ``label`` は出す名前（訳した後） ``translate`` は欄の中の選択肢と単位、初期値へ戻す
        取り消しの名前を訳すか（:func:`_translated`）
        """
        editor = self._make_editor(spec, path, value, translate=translate)
        controls = self._keyframe_controls(spec, path, value)
        if locked is not None:
            editor.setEnabled(False)
            editor.setToolTip(tr_filled(locked))
            if controls is not None:
                controls.setEnabled(False)
        section.add_row(
            label, editor, controls, reset=self._resetter(spec, path, translate=translate)
        )
        if locked is not None and note:
            section.add_note(tr_filled(locked))

    def _fixed_header(self, section: _Section, clip: Clip, effects: Sequence[Effect]) -> None:
        """組の見出しに、欄をまとめて切る切り替えと鍵の印を出す

        欄は外せないが無効にはできる（P1 の決まり） 1 つずつの切り替えを並べると、
        YMM4 の組の中に無い項目が増えて並びが崩れる
        """
        enabled = all(effect.enabled for effect in effects)
        toggle = QToolButton()
        toggle.setObjectName("fixed_toggle")
        toggle.setCheckable(True)
        toggle.setChecked(enabled)
        toggle.setText(tr("有効") if enabled else tr("無効"))
        toggle.setToolTip(tr("この組の欄を掛けるかどうか 無効にすると既定の置き方・鳴り方に戻る"))
        toggle.setAutoRaise(True)
        toggle.toggled.connect(
            lambda state: self._send(
                [
                    command
                    for effect in effects
                    for base in (SetEffectEnabled(clip.id, effect.id, bool(state)),)
                    for command in (base, *self._also_for_others(base))
                ],
                tr_later("欄を有効化") if state else tr_later("欄を無効化"),
            )
        )
        section.add_header_widget(toggle)
        section.add_header_widget(_lock_label())

        def refresh(current: Clip) -> None:
            # まだクリップに無い欄（前の版のファイル）は、作ったときの物の入り切りを見る
            states = [
                next((e.enabled for e in current.effects if e.id == effect.id), effect.enabled)
                for effect in effects
            ]
            _show_toggle(toggle, all(states))

        self._refreshers.append(refresh)

    def _build_picture_group(self, clip: Clip, shown: set[EffectId]) -> QWidget:
        """描画の組 YMM4 の並び（X・Y・不透明度・拡大率・回転角・合成モード・左右反転・
        クリッピング）のうち、今あるものだけを出す"""
        section = _Section(tr("描画"))
        placed = takes_picture_items(clip)
        transform = flip = None
        if placed:
            flip = self._fixed_of(clip, FLIP_EFFECT_KIND)
            transform = self._fixed_of(clip, TRANSFORM_EFFECT_KIND)
            shown.update((flip.id, transform.id))
            self._fixed_header(section, clip, (flip, transform))
            self._effect_row(section, clip, transform, "pos_x", "X")
            self._effect_row(section, clip, transform, "pos_y", "Y")

        opacity_spec = TrackSpec("opacity", "不透明度", 0, 1, 1, step=0.01)
        opacity_path = ParamPath.of_clip(clip.id, "opacity")
        self._param_row(section, tr("不透明度"), opacity_spec, opacity_path, clip.opacity)
        if transform is not None:
            self._effect_row(section, clip, transform, "scale", tr_later("拡大率"))
            self._effect_row(section, clip, transform, "rotation", tr_later("回転角"))
            section.add_row(tr("揃える"), self._alignment_grid(section))
        # フィルタは下の絵を置き換えるだけで、合成方法も切り抜きも使わない 出しておくと、
        # 選んでも何も変わらない欄を触らせることになる グループ制御とカメラ制御も自分の絵を持たない
        if not (clip.is_filter or clip.controls_others):
            section.add_row(
                tr("合成モード"),
                self._blend_editor(section, clip),
                reset=self._if_resettable(
                    lambda: self._reset_clip(
                        clip, "blend_mode", BlendMode.NORMAL, tr_later("合成モード")
                    )
                ),
            )
        if flip is not None:
            self._effect_row(section, clip, flip, "horizontal", tr_later("左右反転"))
        if not (clip.is_filter or clip.controls_others):
            self._clip_check(
                section,
                clip,
                "clip_to_below",
                tr_later("クリッピング"),
                clip.clip_to_below,
                resettable=True,
            )
        if not (clip.is_filter or clip.is_camera or clip.is_transition):
            # グループ制御そのものにも出す（入れ子の内側を外せる） フィルタ・カメラ制御・
            # 場面切り替えはもともとグループ制御に動かされない
            self._clip_check(
                section,
                clip,
                "group_target",
                tr_later("グループの対象"),
                clip.group_target,
                tooltip=tr(
                    "外すと、グループ制御の位置・拡大・回転・不透明度・エフェクトを受けません"
                    "（対象レイヤー数には数えます） 「1 枚の絵として扱う」グループ制御と"
                    "カメラ制御には、外しても入ります"
                ),
                resettable=True,
                default=True,
            )
        if self._native_capable(clip):
            # 前の版で置いた物は画面に収めて描いている 見た目を変えずに開くため、勝手には
            # 切り替えない 本人が素材の画素の大きさ（YMM4 の拡大率 100%）へ揃えたいときの道
            # 表示名は短くする 見出しの列は 96 画素で、長いと頭が切れる
            self._clip_check(
                section,
                clip,
                "native_size",
                tr_later("画素で置く"),
                clip.native_size,
                tooltip=tr("拡大率 100% を素材の画素の大きさにします 外すと画面に収めます"),
            )
            self._small_note(section, clip)
        return section

    def _small_note(self, section: _Section, clip: Clip) -> None:
        """小さく入った動画の添え書きと、画面に合わせるボタン（#494）

        置き方の欄だけでは、外すと画面いっぱいになることに気付かない
        """
        share = None if self._project is None else placed_small(self._project, clip)
        if share is None:
            return
        button = QPushButton(tr("画面に合わせる"))
        button.setObjectName("fit_to_screen")
        button.setToolTip(
            tr(
                "画素で置くのをやめ、拡大率を 100% に戻して画面に収めます（取り消しで戻せます）\n"
                "素材の細部は増えないので、拡大した分だけ甘く見えます"
            )
        )

        def fit() -> None:
            # 押した時のクリップで作る 欄は値が動いても作り直さないので、作った時の物は古い
            located = self._located()
            if located is not None:
                self._send(fit_commands(located[1]), tr_later("画面に合わせる"))

        button.clicked.connect(fit)
        section.add_note(tr_filled(small_note(share)), button)

    def _alignment_grid(self, parent: QWidget) -> QWidget:
        """配置のテンプレート 画面の 9 か所（四隅・辺の中央・中央）へ見えている範囲ごと寄せる

        X・Y の数を打たなくても、上の中央や右下へ置ける（利用者の要望） 端に付けるので、
        絵の大きさが変わっても押し直せば同じ所へ揃う
        """
        grid = QWidget(parent)
        grid.setStyleSheet("border: none;")
        layout = QGridLayout(grid)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        for index, (name, label, _across, _down) in enumerate(ALIGNMENTS):
            button = QToolButton(grid)
            button.setObjectName(f"align_{name}")
            button.setText(_ALIGN_MARKS[index])
            button.setToolTip(
                tr("{label}へ揃える（見えている範囲の端を画面の端へ付ける）", label=tr(label))
            )
            button.setFixedSize(22, 22)
            button.clicked.connect(lambda _checked=False, n=name: self.align_requested.emit(n))
            layout.addWidget(button, index // 3, index % 3)
        layout.setColumnStretch(3, 1)
        return grid

    def _clip_check(
        self,
        section: _Section,
        clip: Clip,
        name: str,
        label: str,
        value: bool,
        *,
        tooltip: str = "",
        resettable: bool = False,
        default: bool = False,
    ) -> None:
        """クリップ自身の入り切り ``resettable`` なら名前のダブルクリックで ``default`` へ戻す

        「画素で置く」は戻せる項目にしない 置いたときの値（入）と前の版の値（切）が
        違い、どちらが初期値かが決まらない
        """
        editor = create_editor(CheckSpec(name, label, default))
        editor.setObjectName(f"clip_{name}")
        editor.setToolTip(tooltip)
        editor.set_value(value)
        editor.value_changed.connect(
            lambda state: self._emit(SetClipProperty(clip.id, name, bool(state)))
        )
        reset = (lambda: self._reset_clip(clip, name, default, label)) if resettable else None
        section.add_row(tr(label), editor, reset=self._if_resettable(reset) if reset else None)
        self._refreshers.append(lambda current: editor.set_value(bool(getattr(current, name))))
        self._focus_owners[("clip", name)] = editor

    def _native_capable(self, clip: Clip) -> bool:
        """素材の画素の大きさで置けるクリップか（素材の絵を描くもの）"""
        if clip.media_id is None or clip.source is not None or self._project is None:
            return False
        media = self._project.find_media(clip.media_id)
        return media is not None and media.has_video

    def _is_movie(self, clip: Clip) -> bool:
        """動画の組を出すクリップか 静止画には再生の速さも位置も無い"""
        if clip.media_id is None or clip.source is not None or self._project is None:
            return False
        media = self._project.find_media(clip.media_id)
        return media is not None and media.has_video and not media.is_still

    def _build_movie_group(self, clip: Clip, shown: set[EffectId], *, sound: bool) -> QWidget:
        """動画の組 YMM4 の並び（音量・パン・再生速度・再生開始位置）

        音量とパンは ``sound``（混合トラックで音も鳴らすクリップ）のときだけ出す 分ける方式の
        映像のクリップは鳴らないので、出すと動かしても音が変わらない
        """
        section = _Section(tr("動画"))
        fade: Effect | None = None
        if sound:
            volume = self._fixed_of(clip, VOLUME_EFFECT_KIND)
            fade = self._fixed_of(clip, FADE_EFFECT_KIND)
            shown.update((volume.id, fade.id))
            self._fixed_header(section, clip, (volume, fade))
            self._effect_row(section, clip, volume, "volume", tr_later("音量"))
            self._effect_row(section, clip, volume, "pan", tr_later("パン"))
        self._playback_rows(section, clip)
        if fade is not None:
            self._effect_row(section, clip, fade, "fade_in", tr_later("フェードイン"))
            self._effect_row(section, clip, fade, "fade_out", tr_later("フェードアウト"))
        if clip.hold_at is not None:
            # 止めた絵は読み込み（YMM4 の素材より長い動画・再生速度 0）で付く 見えないままだと、
            # 絵が動かない理由がどこにも出ず、素材の不具合と取り違える 外す道も置く
            held = QLabel(
                tr("素材の {seconds:.3f} 秒の絵で止める", seconds=float(clip.hold_at)), section
            )
            held.setStyleSheet("border: none;")
            release = QPushButton(tr("解除"), section)
            release.clicked.connect(lambda: self._emit(SetClipProperty(clip.id, "hold_at", None)))
            section.add_row(tr("絵を止める"), held, release)
        return section

    def _build_sound_group(self, clip: Clip, shown: set[EffectId]) -> QWidget:
        """音声の組 YMM4 の並び（音量・パン・再生速度・再生開始位置・フェードイン・
        フェードアウト）"""
        section = _Section(tr("音声"))
        volume = self._fixed_of(clip, VOLUME_EFFECT_KIND)
        fade = self._fixed_of(clip, FADE_EFFECT_KIND)
        shown.update((volume.id, fade.id))
        self._fixed_header(section, clip, (volume, fade))
        self._effect_row(section, clip, volume, "volume", tr_later("音量"))
        self._effect_row(section, clip, volume, "pan", tr_later("パン"))
        if clip.media_id is not None and clip.source is None:
            self._playback_rows(section, clip)
        self._effect_row(section, clip, fade, "fade_in", tr_later("フェードイン"))
        self._effect_row(section, clip, fade, "fade_out", tr_later("フェードアウト"))
        return section

    def _playback_rows(self, section: _Section, clip: Clip) -> None:
        """再生速度（%）と再生開始位置（秒） どちらもクリップ自身の値

        リンクした相手（同じ素材の絵と音）にも同じ値を入れる 片方だけ変えると、絵と音が
        ずれていく
        """
        speed_spec = TrackSpec("speed", "再生速度", 1, 1000, 100, step=1, unit="%")
        speed = create_editor(speed_spec)
        speed.setObjectName("clip_speed")
        speed.set_value(AnimatedValue(float(clip.speed * 100)))
        speed.value_changed.connect(
            lambda value: self._set_linked(
                clip, "speed", _fraction(value, 100), tr_later("再生速度を変更")
            )
        )
        speed.reset_requested.connect(lambda: self._reset_linked(clip, "speed", Fraction(1)))
        section.add_row(
            tr("再生速度"),
            speed,
            reset=self._if_resettable(lambda: self._reset_linked(clip, "speed", Fraction(1))),
        )

        start_spec = TrackSpec(
            "source_in",
            "再生開始位置",
            0,
            self._start_maximum(clip),
            0,
            step=0.01,
            unit="秒",
        )
        start = create_editor(start_spec)
        start.setObjectName("clip_source_in")
        start.set_value(AnimatedValue(float(clip.source_in)))
        start.value_changed.connect(
            lambda value: self._set_linked(
                clip, "source_in", _fraction(value, 1), tr_later("再生開始位置を変更")
            )
        )
        start.reset_requested.connect(lambda: self._reset_linked(clip, "source_in", Fraction(0)))
        section.add_row(
            tr("再生開始位置"),
            start,
            reset=self._if_resettable(lambda: self._reset_linked(clip, "source_in", Fraction(0))),
        )
        self._focus_owners[("clip", "speed")] = speed
        self._focus_owners[("clip", "source_in")] = start

        def refresh(current: Clip) -> None:
            # 押している最中の欄は飛ばす（:meth:`_refresh_values` と同じ理由）
            if not speed.is_busy():
                speed.set_value(AnimatedValue(float(current.speed * 100)))
            if not start.is_busy():
                start.set_value(AnimatedValue(float(current.source_in)))

        self._refreshers.append(refresh)
        for editor in (speed, start):
            editor.interaction_finished.connect(self._after_interaction)

    def _start_maximum(self, clip: Clip) -> float:
        """再生開始位置の欄の上限 素材の長さ 分からない素材は 10 時間まで
        （スライダーが整数で持てる範囲） 今の値がそれより後ろなら今の値まで広げる"""
        media = self._project.find_media(clip.media_id) if self._project and clip.media_id else None
        length = float(media.duration) if media is not None and media.duration > 0 else 36000.0
        return max(length, float(clip.source_in))

    def _reset_linked(self, clip: Clip, name: str, value: Fraction) -> None:
        """再生速度・再生開始位置を初期値へ戻す 相手にも入れる（:meth:`_set_linked`）"""
        current = self._clip() if self._clip_id == clip.id else None
        if not self._double_click_reset or getattr(current or clip, name) == value:
            return
        label = tr_later("再生速度") if name == "speed" else tr_later("再生開始位置")
        self._set_linked(clip, name, value, fill_later("{label}を初期値に戻す", label=label))

    def _set_linked(self, clip: Clip, name: str, value: Fraction, label: str) -> None:
        """クリップ自身の値を、選んだほかのクリップとリンクした相手にも入れる"""
        if name == "speed" and value <= 0:
            return
        base = SetClipProperty(clip.id, name, value)
        commands: list[Command] = [base, *self._also_for_others(base)]
        touched = {c.clip_id for c in commands if isinstance(c, SetClipProperty)}
        for partner in self._link_partners(touched):
            commands.append(SetClipProperty(partner, name, value))
        self._send(commands, label)

    def _link_partners(self, clip_ids: set[ClipId]) -> list[ClipId]:
        if self._project is None:
            return []
        groups = {
            clip.link_group
            for track in self._project.timeline.tracks
            for clip in track.clips
            if clip.id in clip_ids and clip.link_group is not None
        }
        return [
            clip.id
            for track in self._project.timeline.tracks
            for clip in track.clips
            if clip.link_group in groups and clip.id not in clip_ids
        ]

    def _build_source_section(self, clip: Clip) -> QWidget | None:
        assert clip.source is not None
        definition = source_registry.get(clip.source.kind)
        if definition is None:
            return None

        translate = _translated(definition.kind)
        section = _Section(_shown(definition.label, definition.kind))
        if clip.is_group:
            # 自分では描かないので、何を動かすのかをここで言う
            section.add_note(
                tr(
                    "手前に描くレイヤー（混合の方式では番号の大きい側）の対象レイヤー数ぶんの、"
                    "同じ時間にある物を"
                    " 1 つずつ、上の描画の X・Y・拡大率・回転角・不透明度で動かし、"
                    "下に積んだエフェクトを掛けます 位置と拡大と回転は画面の中央（X・Y の所）を"
                    "中心に掛かります 「1 枚の絵として扱う」を入れると、重ねて 1 枚にしてから"
                    "掛けます（重なった半透明の物どうしが透けません）"
                )
            )
        if clip.is_camera:
            # 自分では描かないので、何を撮るのかと、どこで置き方を決めるのかをここで言う
            section.add_note(
                tr(
                    "手前に描くレイヤー（混合の方式では番号の大きい側）の対象レイヤー数ぶんの物を"
                    " 1 枚ずつ板にして 3D に置き、このカメラから撮った絵にまとめます"
                    " 板の位置・奥行き・回転は、それぞれの物の描画の X・Y・Z と回転で決まります"
                    " 前後は奥行きで決まり、下に積んだエフェクトはまとめた絵に掛かります"
                )
            )
        if clip.is_filter:
            # 設定の項目を持たないので、何もしない箱に見える 何に効くのかをここで言う
            section.add_note(
                tr(
                    "このトラックより下を重ねた絵に、下に積んだエフェクトを掛けます"
                    " 不透明度は掛ける前と後の混ぜ具合です"
                    " 部分モザイク・ぼかしと部分フィルタの範囲は、画面の中央から数えます"
                    "（右と上が正）"
                )
            )
        absent = missing_glyphs(clip.source)
        if absent:
            section.add_note(_absent_note(clip.source, absent))
        unused = definition.unused_names(clip.source.params)
        if clip.source.kind == "text":
            # 縁取りの太さと色は、縁取りの層の組（:meth:`_build_strokes`）で見せる 層を持たない字の
            # 縁も仮の層として同じ所に出す 2 か所に出すと、どちらを動かせばよいか分からない
            unused = unused | {LEGACY_BORDER_WIDTH, LEGACY_BORDER_COLOR}
        locked = definition.locked_reasons(clip.source.params)
        shown = definition.display_order(
            _styles_under_fonts([s for s in definition.parameters if s.name not in unused])
        )
        # 切り替えのボタンを出した欄の名前 同じ切り替えで解ける欄が後に出たら、ボタンを
        # 繰り返さずにそちらを指す（2 つ出すと別々の操作に見える）
        buttons: dict[Unlock, str] = {}
        for index, spec in enumerate(shown):
            path = ParamPath.of_source(clip.id, spec.name)
            value = clip.source.params.get(spec.name)
            if clip.is_group:
                self._group_row(section, spec, path, value)
                continue
            reason = locked.get(spec.name)
            # 続く欄（太字と斜体）が同じ理由なら、添え書きは最後の 1 つの下にだけ出す
            # 1 行ずつ出すと、同じ文が 2 度並ぶ
            following = shown[index + 1].name if index + 1 < len(shown) else None
            note = reason is not None and locked.get(following or "") != reason
            unlock = definition.unlock_for(reason) if reason is not None else None
            self._param_row(
                section,
                shown_label(spec.label, translate),
                spec,
                path,
                value,
                reason,
                note=note and unlock is None,
                translate=translate,
            )
            editor = self._editors[_editor_key(path)]
            if unlock is not None and reason is not None:
                if isinstance(editor, FontStyleEditor):
                    editor.set_unavailable(
                        tr("（{cause}では選べません）", cause=tr_filled(unlock.cause))
                    )
                if note:
                    # 案内に埋める欄の名前は、行に出した名前（訳した後）と合わせる
                    self._unlock_note(
                        section,
                        definition,
                        reason,
                        unlock,
                        shown_label(spec.label, translate),
                        buttons,
                    )
            family = definition.spec(spec.font) if isinstance(spec, FontStyleSpec) else None
            if isinstance(family, FontSpec) and isinstance(editor, FontStyleEditor):
                self._follow_family(editor, family, clip)
        return section

    def _unlock_note(
        self,
        section: _Section,
        definition: SourceDefinition,
        reason: str,
        unlock: Unlock,
        label: str,
        buttons: dict[Unlock, str],
    ) -> None:
        """灰色の欄の理由に、使えるようにする切り替えのボタンを添える（#301）

        理由の文だけだと、原因の欄（組み方）が遠くにあって結び付けられず、不具合だと
        受け取られた その場で 1 回押せば使えるようにする
        """
        first = buttons.get(unlock)
        if first is not None:
            section.add_note(
                tr(
                    "{reason} 切り替えのボタンは「{first}」の欄の下にあります",
                    reason=tr_filled(reason),
                    first=first,
                )
            )
            return
        buttons[unlock] = label
        button = QPushButton(tr_filled(unlock.button))
        button.setObjectName("unlock_button")
        button.setToolTip(tr_filled(unlock.detail))
        button.clicked.connect(lambda: self._apply_unlock(definition, unlock))
        section.add_note(tr_filled(reason), button)

    def _apply_unlock(self, definition: SourceDefinition, unlock: Unlock) -> None:
        """選んでいるクリップのうち、同じ切り替えで灰色が解ける物すべてを切り替える

        1 回の取り消しで全部が戻るよう、まとめて出す クリップごとに値を作るのは、
        組み方と一緒に変える横の基準が、それぞれの行揃えで決まるため 主のクリップの値を
        写すと、行揃えの違うクリップの字が跳ぶ

        相手は選んだ物すべて 値のまとめ当て（:meth:`_others_in_selection`）と違い、同じ
        グループの仲間も外さない 外すと、2 本を選んでからグループ化した字幕で主の 1 本だけが
        標準になり、もう 1 本は灰色のまま残る（押したのに半分しか切り替わらない）
        グループの仲間として引き込まれただけの物は、選んだ物（``_selection``）に入らない
        """
        primary = self._clip()
        if primary is None or self._project is None:
            return
        targets = [primary]
        for clip_id in self._selection:
            located = self._project.timeline.locate_clip(clip_id)
            if clip_id != primary.id and located is not None:
                targets.append(located[1])
        # どれを切り替えるか・入れる値は AI の道具（#349）と同じ所で決める
        commands, switched = unlock_commands(targets, definition, unlock)
        if not commands:
            return
        label = (
            unlock.button
            if switched == 1
            else fill_later("{label}（{count} 本）", label=unlock.button, count=switched)
        )
        self._send(commands, label)

    def _follow_family(self, editor: FontStyleEditor, family: FontSpec, clip: Clip) -> None:
        """スタイルの欄の一覧を、今のフォントのファミリに合わせ続ける

        フォントを替えても欄の構成は変わらない（作り直さない）ので、値を入れ直す道で
        ファミリも渡す 渡さないと、前のファミリのスタイルが並んだまま残る
        """

        def refresh(current: Clip) -> None:
            if current.source is not None:
                editor.set_family(family.coerce(current.source.params.get(family.name)))

        refresh(clip)
        self._refreshers.append(refresh)

    def _group_row(
        self, section: _Section, spec: ParameterSpec, path: ParamPath, value: ParamValue | None
    ) -> None:
        """グループ制御の行 名前の列（96 画素）に長い名前を置くと頭しか見えないので短くし、
        入り切りは欄の中に言葉を添える 前は「1 枚の絵として扱う」の名前が切れて四角だけが並び、
        設定パネルにあるのに見つけられなかった（利用者の報告）"""
        editor = self._make_editor(spec, path, value)
        editor.setToolTip(tr_filled(spec.label))
        if isinstance(spec, CheckSpec):
            box = editor.findChild(QCheckBox)
            if box is not None:
                box.setText(tr_filled(spec.label))
            section.add_row(tr("重ね方"), editor, reset=self._resetter(spec, path))
            return
        section.add_row(tr("対象レイヤー数"), editor, reset=self._resetter(spec, path))

    def _build_effect_section(
        self,
        clip: Clip,
        effect: Effect,
        index: int,
        *,
        after: bool = False,
        stroke: Stroke | None = None,
        stroke_number: int = 0,
    ) -> QWidget:
        """足したエフェクトの組 ``stroke`` なら縁取りの層に掛けたエフェクト（#273）"""
        definition = registry.get(effect.kind)
        translate = definition is None or _translated(definition.kind)
        label = (
            _shown(definition.label, definition.kind)
            if definition is not None
            else tr("{kind}（未知）", kind=effect.kind)
        )
        # 付け足しを文字で足さない 足した側が訳されずに日本語で残る
        if after:
            label = tr("{label}（後の場面）", label=label)
        if stroke is not None:
            label = tr("{label}（縁取り {number}）", label=label, number=stroke_number)
        if stroke is not None:
            stack = stroke.effects
        else:
            stack = clip.after_effects if after else clip.effects
        stroke_id = stroke.id if stroke is not None else None
        # 隣が固定の項目なら、その向きへは動かせない（命令がまたぐ動きを断る）
        section = _Section(
            label,
            effect=effect,
            clip_id=clip.id,
            index=index,
            up_movable=index > 0 and not stack[index - 1].fixed,
            down_movable=index < len(stack) - 1 and not stack[index + 1].fixed,
            after=after,
            stroke_id=stroke_id,
        )
        section.action_requested.connect(self._emit)
        section.pressed.connect(lambda: self.effect_focused.emit(self._swap.apply(str(effect.id))))

        def refresh(current: Clip) -> None:
            if stroke_id is not None:
                held = current.source.find_stroke(stroke_id) if current.source else None
                mine = held.effects if held is not None else ()
            else:
                mine = current.after_effects if after else current.effects
            found = next((e for e in mine if e.id == effect.id), None)
            if found is not None:
                section.show_enabled(found.enabled)

        self._refreshers.append(refresh)

        if definition is None:
            # 定義の無いエフェクトは触らせない 値の意味が分からないまま
            # 書き換えると、対応する版で開いたときに壊れて見える
            section.add_note(tr("このエフェクトの定義が見つかりません 設定は保持されます"))
            return section
        if stroke is not None and not takes_stroke_effect(effect.kind):
            # 手で書いたファイルなどで、層に掛けられないエフェクトが入っている 描く所は
            # 掛けずに飛ばすので、そのことを言う 黙っていると、値を動かしても絵が変わらない
            section.add_note(
                tr("このエフェクトは縁取りの層には掛かりません {note}", note=tr(STROKE_EFFECT_NOTE))
            )

        unused = definition.unused_names(effect.params)
        for spec in definition.parameters:
            if spec.name in unused:
                continue
            if stroke_id is not None:
                path = ParamPath.of_stroke_effect(clip.id, stroke_id, effect.id, spec.name)
            else:
                path = ParamPath.of_effect(clip.id, effect.id, spec.name, after=after)
            self._param_row(
                section,
                shown_label(spec.label, translate),
                spec,
                path,
                _effect_value(effect, spec.name),
                translate=translate,
            )
            editor = self._editors[_editor_key(path)]
            if isinstance(spec, GradientSpec) and isinstance(editor, GradientEditor):
                self._follow_mixing(editor, spec, effect.id, stroke_id)
        return section

    def _follow_mixing(
        self,
        editor: GradientEditor,
        spec: GradientSpec,
        effect_id: EffectId,
        stroke_id: StrokeId | None,
    ) -> None:
        """バーの見本を、エフェクトで選んだ色の混ぜ方（#364）で描かせ、選び替えにも付いていく

        作り直さずに入れ直す（:meth:`_refresh_values`） 混ぜ方を替えても見本が前の混ぜ方のままだと、
        見本で決めた色の出方が画面の絵と食い違う
        """

        def refresh(current: Clip) -> None:
            if stroke_id is not None:
                held = current.source.find_stroke(stroke_id) if current.source else None
                stack = held.effects if held is not None else ()
            else:
                stack = (*current.effects, *current.after_effects)
            found = next((e for e in stack if e.id == effect_id), None)
            if found is not None:
                editor.set_smooth(spec.smooth_in(found.params))

        clip = self._clip()
        if clip is not None:
            refresh(clip)
        self._refreshers.append(refresh)

    # --- 縁取りの層（#272 #273） ---

    def _shown_strokes(self, clip: Clip) -> list[Stroke]:
        """設定パネルに出す縁取りの層 層を持たない字で前からの縁があれば、それを仮の層で見せる

        仮の層は触ったときに初めて本物の層へ移す（:meth:`_send`） 開いただけで移すと、
        見ただけのクリップまで変更が入り、保存を促される
        """
        source = clip.source
        if source is None or source.kind != "text":
            return []
        if source.strokes or not legacy_in_use(source.params):
            return list(source.strokes)
        virtual = legacy_stroke(source.params)
        self._virtual_strokes[virtual.id] = clip.id
        return [virtual]

    def _build_strokes(self, clip: Clip) -> None:
        """縁取りの層の組と、層に掛けたエフェクトの組と、層を足すボタンを並べる"""
        strokes = self._shown_strokes(clip)
        for index, stroke in enumerate(strokes):
            self._body_layout.addWidget(self._build_stroke_section(clip, stroke, index, strokes))
            for position, effect in enumerate(stroke.effects):
                self._body_layout.addWidget(
                    self._build_effect_section(
                        clip, effect, position, stroke=stroke, stroke_number=index + 1
                    )
                )
        add = QPushButton(tr("＋ 縁取りを追加"), self._content)
        add.setObjectName("add_stroke")
        full = len(strokes) >= MAX_STROKES
        add.setEnabled(not full)
        add.setToolTip(
            tr("縁取りは {count} つまでです", count=MAX_STROKES)
            if full
            else tr(
                "今の縁の外側に縁取りを足します 上の層ほど手前に描き、太さは字の輪郭から数えます"
            )
        )
        add.clicked.connect(lambda: self._add_stroke(clip.id))
        self._body_layout.addWidget(add)

    def _add_stroke(self, clip_id: ClipId) -> None:
        clip = self._clip()
        if clip is None or clip.id != clip_id or clip.source is None:
            return
        self._emit(AddStroke(clip.id, next_stroke(clip.source)), tr_later("縁取りを追加"))

    def _build_stroke_section(
        self, clip: Clip, stroke: Stroke, index: int, strokes: Sequence[Stroke]
    ) -> QWidget:
        """縁取りの層 1 つの組 見出しに入り切り・並べ替え・エフェクト・外すを並べる"""
        section = _Section(tr("縁取り {number}", number=index + 1))
        section.setToolTip(
            tr(
                "上の層ほど手前に描きます 太さは字の輪郭から数えます"
                " 外側の層は字の下に、中央と内側の層は字の上に描きます"
            )
        )
        toggle = QToolButton()
        toggle.setCheckable(True)
        toggle.setAutoRaise(True)
        toggle.setToolTip(tr("この縁取りを描くかどうか 消さずに隠して見比べる"))
        _show_toggle(toggle, stroke.enabled)
        toggle.toggled.connect(
            lambda state: self._emit(SetStrokeEnabled(clip.id, stroke.id, bool(state)))
        )
        section.add_header_widget(toggle)
        for text, target, enabled, tip in (
            ("▲", index - 1, index > 0, tr("上へ（手前に描く）")),
            ("▼", index + 1, index < len(strokes) - 1, tr("下へ（奥に描く）")),
        ):
            move = QToolButton()
            move.setText(text)
            move.setAutoRaise(True)
            move.setToolTip(tip)
            move.setEnabled(enabled)
            move.clicked.connect(
                lambda _=False, to=target: self._emit(MoveStroke(clip.id, stroke.id, to))
            )
            section.add_header_widget(move)
        effects = QToolButton()
        effects.setText(tr("効果"))
        effects.setAutoRaise(True)
        effects.setToolTip(tr("この縁取りだけにエフェクトを掛ける（ぼかし・グロー・色など）"))
        effects.clicked.connect(lambda: self._show_stroke_effect_menu(clip.id, stroke.id, effects))
        section.add_header_widget(effects)
        remove = QToolButton()
        remove.setText("✕")
        remove.setAutoRaise(True)
        remove.setToolTip(tr("この縁取りを外す 掛けたエフェクトも一緒に外れる"))
        remove.clicked.connect(lambda: self._emit(RemoveStroke(clip.id, stroke.id)))
        section.add_header_widget(remove)

        def refresh(current: Clip) -> None:
            held = current.source.find_stroke(stroke.id) if current.source else None
            _show_toggle(toggle, held.enabled if held is not None else stroke.enabled)

        self._refreshers.append(refresh)
        # 単色の層はグラデーションの欄を、グラデーションの層は色の欄を出さない（#312）
        unused = STROKE.unused_names(stroke.params)
        for spec in STROKE.display_order([s for s in STROKE.parameters if s.name not in unused]):
            path = ParamPath.of_stroke(clip.id, stroke.id, spec.name)
            self._param_row(
                section, tr_filled(spec.label), spec, path, stroke.params.get(spec.name)
            )
        return section

    def stroke_effect_menu(self, clip_id: ClipId, stroke_id: StrokeId) -> QMenu:
        """縁取りの層に掛けられるエフェクトのメニュー 掛けられない物があることも書いておく"""
        menu = QMenu(self)
        submenus: dict[str, QMenu] = {}
        for definition in stroke_effect_definitions():
            submenu = submenus.get(definition.category)
            if submenu is None:
                submenu = menu.addMenu(tr(definition.category))
                submenus[definition.category] = submenu
            action = submenu.addAction(_shown(definition.label, definition.kind))
            action.setData((str(clip_id), str(stroke_id), definition.kind))
        menu.addSeparator()
        note = menu.addAction(tr("時間で動く物や、下の絵・位置を使う物は掛けられません"))
        note.setEnabled(False)
        note.setToolTip(tr(STROKE_EFFECT_NOTE))
        return menu

    def _show_stroke_effect_menu(
        self, clip_id: ClipId, stroke_id: StrokeId, anchor: QWidget
    ) -> None:
        menu = self.stroke_effect_menu(clip_id, stroke_id)
        chosen = menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))
        # 押すたびに作るメニュー 選んだ項目はこの後で読むので、その場ではなく後で捨てる
        menu.deleteLater()
        if chosen is None or chosen.data() is None:
            return
        self._add_stroke_effect(chosen)

    def _add_stroke_effect(self, chosen: QAction) -> None:
        clip_id, stroke_id, kind = chosen.data()
        definition = registry.require(str(kind))
        self._emit(
            AddEffect(ClipId(clip_id), definition.create(), stroke_id=StrokeId(stroke_id)),
            fill_later("{label}を縁取りに追加", label=definition.label)
            if _translated(definition.kind)
            else fill_later("{name}を縁取りに追加", name=definition.label),
        )

    def _stroke_value(self, clip: Clip, stroke_id: StrokeId, name: str) -> ParamValue | None:
        """縁取りの層の項目の今の値 仮の層（:meth:`_shown_strokes`）は前からの縁の値"""
        if clip.source is None:
            return None
        held = clip.source.find_stroke(stroke_id)
        if held is not None:
            return held.params.get(name)
        if stroke_id in self._virtual_strokes:
            return legacy_stroke(clip.source.params).params.get(name)
        return None

    def _make_editor(
        self,
        spec: ParameterSpec,
        path: ParamPath,
        value: ParamValue | None,
        *,
        translate: bool = True,
    ) -> ParameterEditor:
        editor = create_editor(spec, translate=translate)
        editor.set_value(value)
        editor.value_changed.connect(lambda new: self._on_value_changed(path, new))
        editor.value_continued.connect(
            lambda new: self._on_value_changed(path, new, continued=True)
        )
        editor.value_previewed.connect(lambda new: self._on_value_previewed(path, new))
        editor.reset_requested.connect(lambda: self._reset(spec, path, translate=translate))
        editor.interaction_finished.connect(self._after_interaction)
        self._editors[_editor_key(path)] = editor
        self._focus_owners[_editor_key(path)] = editor
        return editor

    def _keyframe_controls(
        self, spec: ParameterSpec, path: ParamPath, value: ParamValue | None
    ) -> KeyframeControls | None:
        """キーフレームの ◀ ◆ ▶ 時間で動かせる値（数のスライダー）にだけ付く

        ◆ は再生位置にキーを打つ・そこにあるキーを消す ◀ ▶ は前後のキーへ再生位置を
        動かす（利用者の決定） キーの値は隣の入力欄で直す（再生位置のキーの値が変わる）
        """
        if not isinstance(spec, TrackSpec):
            return None
        base = spec.coerce(value)
        controls = KeyframeControls(path)
        controls.toggled.connect(lambda: self._toggle_keyframe(path, base))
        controls.stepped.connect(lambda direction: self._step_to_key(path, direction))
        controls.menu_requested.connect(lambda: self._keyframe_menu(path, base))
        self._key_controls[_editor_key(path)] = controls
        return controls

    # --- 操作 ---

    def _local_frame(self, clip: Clip) -> int | None:
        """再生位置をクリップの頭から数えたフレーム（キーフレームの持ち方） 外なら ``None``

        キーフレームはクリップの頭から数える 再生位置（タイムラインのフレーム）のまま
        打つと、頭が 0 より後ろのクリップでは、打った所と違う（多くはクリップの外の）
        時刻に点が入り、曲線にもタイムラインにも出ないまま値だけが変わる
        """
        local = self._frame - clip.timeline_start
        return local if 0 <= local < clip.duration else None

    def _key_frame(self, clip: Clip) -> int:
        """値を直したときにキーを入れるフレーム 再生位置がクリップの外なら近い端"""
        return min(max(self._frame - clip.timeline_start, 0), max(clip.duration - 1, 0))

    def _animated_of(self, path: ParamPath, base: AnimatedValue) -> AnimatedValue:
        """今の値 まだクリップに無い欄（:attr:`_virtual`）は作ったときの値 ``base`` を使う"""
        current = self._current_value(path)
        return current if isinstance(current, AnimatedValue) else base

    def _on_value_changed(
        self, path: ParamPath, value: ParamValue, *, continued: bool = False
    ) -> None:
        """入力欄の値が確定した ``continued`` なら直前の確定の続き（続けて打った文字）"""
        if path.effect_id is not None:
            self.effect_focused.emit(self._swap.apply(str(path.effect_id)))
        current = self._current_value(path)
        animating = isinstance(current, AnimatedValue) and current.is_animated
        clip = self._clip()
        if animating and isinstance(value, AnimatedValue) and clip is not None:
            # アニメーション中の値を触ったら、再生位置のキーフレームの値を変える（無ければ打つ）
            # 静的値で上書きすると、打ったキーフレームが黙って消える
            self._emit(SetKeyframe(path, self._key_frame(clip), value.static), continued=continued)
            return
        self._emit(SetParam(path, value), continued=continued)

    def _on_value_previewed(self, path: ParamPath, value: ParamValue) -> None:
        if path.effect_id is not None:
            self.effect_focused.emit(self._swap.apply(str(path.effect_id)))
        pending = self._virtual.get(path.effect_id) if path.effect_id is not None else None
        if pending is not None:
            # まだ無い欄は、値を入れた欄を足した絵で見せる 値だけ変えようとすると、
            # 欄が見つからずにドラッグ中の絵が動かない
            clip_id, effect = pending
            self._preview(AddEffect(clip_id, effect.with_param(path.name, value)))
            return
        owner = self._virtual_strokes.get(path.stroke_id) if path.stroke_id is not None else None
        if owner is not None and path.stroke_id is not None:
            self._preview(
                _Together((AdoptLegacyStroke(owner, path.stroke_id), SetParam(path, value)))
            )
            return
        self._preview(SetParam(path, value))

    def _preview(self, command: Command) -> None:
        """ドラッグ中の途中経過を出す 欄の ID を今のクリップの ID へ戻してから渡す"""
        self.preview_requested.emit(self._swap.apply(command))

    def _current_value(self, path: ParamPath) -> ParamValue | None:
        from sashimono.core.commands import resolve_param

        if self._project is None:
            return None
        if path.stroke_id is not None and path.stroke_id in self._virtual_strokes:
            # まだ層へ移していない前からの縁 値は前からの項目から読む 読まないと、動く太さに
            # 値を入れたとき打ったキーが消え、初期値へ戻す操作も「もう初期値」と見誤る
            clip = self._clip()
            if clip is None:
                return None
            return self._lookup(clip, _editor_key(path)[0], path.name)
        return resolve_param(self._project, path)

    def _toggle_keyframe(self, path: ParamPath, base: AnimatedValue) -> None:
        """再生位置にキーがあれば消し、無ければ今の値で打つ

        選んだほかのクリップには当てない（主の 1 本だけ） まとめて当てると、ほかの
        クリップのキーの値が主のクリップの値に書き換わる
        """
        clip = self._clip()
        local = self._local_frame(clip) if clip is not None else None
        if local is None:
            return
        animated = self._animated_of(path, base)
        if any(k.frame == local for k in animated.keyframes):
            command: Command = RemoveKeyframe(path, local)
            label = tr_later("キーフレームを削除")
        else:
            command = SetKeyframe(path, local, animated.at(local))
            label = tr_later("キーフレームを打つ")
        # 出す前に今のクリップの在りかにしておく 出した命令で欄を作り直すと入れ替えが
        # 消え、後から戻すと元のクリップの在りかをグラフエディタへ渡す
        focused = self._swap.apply(path)
        self._send([command], label)
        self.param_focused.emit(focused)

    def _step_to_key(self, path: ParamPath, direction: int) -> None:
        """前（``-1``）か次（``1``）のキーへ再生位置を動かす クリップの外のキーは見ない"""
        clip = self._clip()
        current = self._current_value(path)
        if clip is None or not isinstance(current, AnimatedValue):
            return
        local = self._frame - clip.timeline_start
        frames = [k.frame for k in current.keyframes if 0 <= k.frame < clip.duration]
        if direction < 0:
            target = max((f for f in frames if f < local), default=None)
        else:
            target = min((f for f in frames if f > local), default=None)
        if target is None:
            return
        self.seek_requested.emit(clip.timeline_start + target)
        self.param_focused.emit(self._swap.apply(path))

    def _keyframe_menu(self, path: ParamPath, base: AnimatedValue) -> None:
        animated = self._animated_of(path, base)
        clip = self._clip()
        menu = QMenu(self)
        curve = menu.addAction(tr("グラフエディタで開く"))
        clear = menu.addAction(tr("アニメーションを解除"))
        clear.setEnabled(animated.is_animated)

        chosen = menu.exec(self.cursor().pos())
        # 右クリックのたびに作るメニュー 捨てないと設定パネルの子として残り続ける
        menu.deleteLater()
        if chosen is curve:
            self.curve_selected.emit(self._swap.apply(path))
        elif chosen is clear and clip is not None:
            # 解除した後に残す値は再生位置の値 キーはクリップの頭から数えるので、
            # 再生位置もクリップの頭から数えて渡す
            self._emit(ClearKeyframes(path, self._key_frame(clip)))

    # --- 初期値へ戻す ---

    def _resetter(
        self, spec: ParameterSpec, path: ParamPath, *, translate: bool = True
    ) -> Callable[[], None] | None:
        """名前のダブルクリックで初期値へ戻す手 戻せない項目（文字・ファイル・格子）は ``None``

        文字やファイルの場所は、戻すと打った中身や選んだ素材が消える ダブルクリックは
        うっかり起きやすいので、打ち直しの利かない物には付けない
        """
        # グラデーションも戻さない 止まりを並べ直した手間が、うっかりのダブルクリックで消える
        if isinstance(spec, TextSpec | FileSpec | GridSpec | GradientSpec):
            return None
        return self._if_resettable(lambda: self._reset(spec, path, translate=translate))

    def _reset(self, spec: ParameterSpec, path: ParamPath, *, translate: bool = True) -> None:
        """パラメータを初期値へ戻す（取り消せる）

        キーフレームのある数の値は、再生位置のキーの値だけを初期値にする（そこにキーが
        無ければ初期値のキーを打つ） ほかのキーは残す（利用者の決定） アニメーションごと
        消すと、1 か所を戻したいだけでも打ったキーが全部消える
        """
        if not self._double_click_reset:
            return
        current = self._current_value(path)
        clip = self._clip()
        # AviUtl のスクリプトの項目の名前は {name} で埋めて訳さない（:func:`_translated`）
        label = (
            fill_later("{label}を初期値に戻す", label=spec.label)
            if translate
            else fill_later("{name}を初期値に戻す", name=spec.label)
        )
        if (
            isinstance(spec, TrackSpec)
            and isinstance(current, AnimatedValue)
            and current.is_animated
            and clip is not None
        ):
            frame = self._key_frame(clip)
            here = next((k for k in current.keyframes if k.frame == frame), None)
            if here is not None and here.value == spec.default:
                return
            self._emit(SetKeyframe(path, frame, spec.default), label)
            return
        default = spec.default_value()
        pending = path.effect_id is not None and path.effect_id in self._virtual
        if (current is None and pending) or spec.coerce(current) == default:
            # もう初期値（まだクリップに無い欄は初期値のまま） 同じ値を入れると、戻しても
            # 何も変わらない取り消しの段が積まれる
            return
        self._emit(SetParam(path, default), label)

    def _reset_clip(self, clip: Clip, name: str, value: object, label: str) -> None:
        """クリップ自身の値（合成モード・クリッピング）を初期値へ戻す

        今の値はプロジェクトから引き直す 行を作ったときのクリップで比べると、作った後に
        変えた値を「もう初期値」と見誤ることがある
        """
        current = self._clip() if self._clip_id == clip.id else None
        if not self._double_click_reset or getattr(current or clip, name) == value:
            return
        self._emit(
            SetClipProperty(clip.id, name, value), fill_later("{label}を初期値に戻す", label=label)
        )

    def _show_effect_menu(self) -> None:
        menu = self.effect_menu()
        if menu is None:
            return
        chosen = menu.exec(self._add_button.mapToGlobal(self._add_button.rect().bottomLeft()))
        # 押すたびに作るメニュー 選んだ項目はこの後で読むので、その場ではなく後で捨てる
        menu.deleteLater()
        if chosen is None:
            return
        self._add_chosen_effect(chosen)

    def effect_menu(self) -> QMenu | None:
        """〔＋ エフェクト〕のメニュー 選んでいるクリップに効く物だけを並べる

        音だけのクリップに映像のエフェクト、絵だけのクリップに音のエフェクトを並べると、
        積めても何も起きない（タイムラインの右クリックと同じ決まり :func:`effects_for_clip`）
        """
        located = self._located()
        if located is None or self._project is None:
            return None
        track, clip = located
        definitions = effects_for_clip(self._project, track, clip)

        menu = QMenu(self)
        # 場面切り替えは、前の場面と後の場面で積む先が違う
        transition = clip.source is not None and clip.source.kind == "transition"
        roots: dict[bool, QMenu] = {False: menu}
        if transition:
            roots = {False: menu.addMenu(tr("前の場面へ")), True: menu.addMenu(tr("後の場面へ"))}
        submenus: dict[tuple[bool, str], QMenu] = {}
        for after, root in roots.items():
            for definition in definitions:
                submenu = submenus.get((after, definition.category))
                if submenu is None:
                    submenu = root.addMenu(tr(definition.category))
                    submenus[(after, definition.category)] = submenu
                action = submenu.addAction(_shown(definition.label, definition.kind))
                action.setData((definition.kind, after))
        return menu

    def _add_chosen_effect(self, chosen: QAction) -> None:
        clip = self._clip()
        if clip is None:
            return
        kind, after = chosen.data()
        definition = registry.require(str(kind))
        # 後ろに付ける文字を埋めずに文ごと分ける 埋めると、出す所で訳すときに付けた側が日本語で残る
        # AviUtl のスクリプトの名前は {name} で埋め、取り消しの名前の中でも訳さない
        if not _translated(definition.kind):
            label = (
                fill_later("{name}を追加（後の場面）", name=definition.label)
                if after
                else fill_later("{name}を追加", name=definition.label)
            )
        elif after:
            label = fill_later("{label}を追加（後の場面）", label=definition.label)
        else:
            label = fill_later("{label}を追加", label=definition.label)
        self._emit(AddEffect(clip.id, definition.create(), after=bool(after)), label)

    def set_preset_options(self, options: PresetOptions) -> None:
        """プリセットの当て方（文字・位置を当てるか、エフェクトを残すか） 設定から"""
        self._preset_options = options

    def set_preset_store(self, store: PresetStore) -> None:
        """プリセットの置き場を差し替える 試験と、置き場を選べるようにするときのため"""
        self._presets = store

    def set_alias_store(self, store: AliasStore) -> None:
        """一覧の窓で並べるエイリアスの置き場を差し替える 試験のため"""
        self._aliases = store

    def _show_preset_menu(self) -> None:
        menu = self.preset_menu()
        if menu is None:
            return
        chosen = menu.exec(self._preset_button.mapToGlobal(self._preset_button.rect().bottomLeft()))
        # 押すたびに作るメニュー 選んだ項目はこの後で読むので、その場ではなく後で捨てる
        menu.deleteLater()
        if chosen is not None:
            self.run_preset_action(chosen)

    def preset_menu(self) -> QMenu | None:
        """〔プリセット…〕のメニュー 保存と、保存したプリセットの一覧

        項目に持たせるのはプリセットそのもの 名前だけを持たせると、別の分類に同じ名前が
        あるときに、選んだのとは違う方が当たった（#275） 一覧の管理（#276）や見本の絵
        （#277）を足すときも、項目から引くのはここで持たせた物だけにする
        """
        clip = self._clip()
        located = self._located()
        if clip is None or located is None:
            return None

        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        save = menu.addAction(tr("この見た目を保存…"))
        save.setData(_SAVE_PRESET)
        if capture_preset("", self._project, *located).has_look:
            save.setToolTip(
                tr("文字の見た目・足したエフェクト・描画と音声の欄・不透明度・合成モードを保存する")
            )
        else:
            # 押せない理由を出す 灰色の項目だけでは、何をすれば押せるのか分からない
            save.setText(tr("この見た目を保存…（保存できる設定がありません）"))
            save.setEnabled(False)
            save.setToolTip(tr("足したエフェクトも、描画・音声の欄も、テキストや図形の中身も無い"))
        manage = menu.addAction(tr("管理…（見本で選ぶ・名前や分類を変える・消す）"))
        manage.setData(_MANAGE_PRESETS)
        manage.setToolTip(tr("保存したプリセットを見本の絵つきの一覧で整理し、選んで当てる"))
        menu.addSeparator()

        presets = self._presets.all()
        if not presets:
            placeholder = menu.addAction(tr("（保存されたプリセットはありません）"))
            placeholder.setEnabled(False)
        else:
            submenus: dict[str, QMenu] = {}
            for preset in presets:
                submenu = submenus.get(preset.category)
                if submenu is None:
                    submenu = menu.addMenu(preset.category)
                    submenu.setToolTipsVisible(True)
                    submenus[preset.category] = submenu
                action = submenu.addAction(preset.name)
                action.setData(preset)
                if preset.span is None:
                    action.setToolTip(tr("前の版で保存したプリセット 足したエフェクトだけを足す"))

        menu.addSeparator()
        # エイリアスとの住み分けと、当て方の置き場を書いておく 当てて文字が変わらないのを
        # 不具合と思われないように、変え方まで添える
        hint = menu.addAction(tr("いまのクリップに見た目を当てる（文字・位置の当て方は 設定 で）"))
        hint.setEnabled(False)
        hint.setToolTip(
            tr(
                "クリップごと置き直すのはエイリアス（右クリックの追加）\n"
                "文字や位置も当てるか、足してあるエフェクトを残すかは 表示 → 設定… で変える"
            )
        )
        return menu

    def run_preset_action(self, chosen: QAction) -> None:
        """:meth:`preset_menu` で選んだ項目を行う"""
        data = chosen.data()
        if data == _SAVE_PRESET:
            located = self._real_located()
            if located is not None:
                self._save_preset(*located)
        elif data == _MANAGE_PRESETS:
            self._manage_presets()
        elif isinstance(data, Preset):
            self._apply_preset(data)

    def _manage_presets(self) -> None:
        """一覧の窓を開く 〔当てる〕で選んだ物を、メニューで選んだときと同じ入口で当てる

        当てるのは :meth:`_apply_preset`（中は :func:`apply_preset_commands`） 一覧から当てても
        メニューから当てても、保存元の側・当てる先の側・中身の既定値の決まりは同じになる
        """
        library = Library(presets=self._presets, aliases=self._aliases)
        chosen = library_dialog.open_library(
            self, library, kind=PRESET, pick=PRESET, capture=self.capture_look
        )
        if chosen is not None and isinstance(chosen.item, Preset):
            self._apply_preset(chosen.item)

    def _save_preset(self, track: Track, clip: Clip) -> None:
        """保存の窓（名前・分類・上書きの指定・前後の見本 #276 の追記）で決めて保存する

        前は名前だけを尋ね、同じ名前があると後から上書きを尋ね、上書きすると前の内容は戻せ
        なかった 上書きは窓の中で指定させ、前の内容はごみ箱へ移す
        """
        project = self._real_project
        assert project is not None

        def make(name: str, category: str) -> Preset:
            return replace(capture_preset(name, project, track, clip), category=category)

        library_save.save_look(
            self,
            Library(presets=self._presets, aliases=self._aliases),
            PRESET,
            make=make,
            suggestion=self._describe(clip),
        )

    def capture_look(self, kind: LibraryKind, name: str, category: str) -> Preset | Alias | None:
        """いまのクリップの見た目を保存する形にする 一覧の窓の〔いまのクリップで上書き〕が使う"""
        located = self._real_located()
        if located is None or self._real_project is None:
            return None
        return library_save.capture_look(self._real_project, *located, kind, name, category)

    def _apply_preset(self, preset: Preset) -> None:
        """選んでいるクリップすべてへ当てる 1 回の取り消しで全部戻る

        主の 1 本だけに当てると、何本も選んで当てたつもりが残りは前の見た目のまま残る
        当てる先は :attr:`_selection`（タイムラインの ``edit_targets``） グループの仲間として
        引き込まれただけの物は入らないので、値の欄と同じく自分で選んだ物にだけ当たる
        """
        # 当てる先も読むプロジェクトも本当の物 入れ替えた物から作ると、命令の中の新しい
        # クリップやエフェクトまで辿って戻すことになる
        if self._real_project is None:
            return
        targets = self._real_selection
        # 当てる入口はこのモジュールの名前から引く 試験が差し替えて、一覧から当てても
        # 同じ入口を通るかを見る（AI の道具 apply_preset も同じ preset_commands_for を通る）
        commands, changed = preset_commands_for(
            self._real_project,
            targets,
            preset,
            options=self._preset_options,
            make=apply_preset_commands,
        )
        touched = len(changed)
        if not commands:
            QMessageBox.information(
                self,
                tr("プリセット"),
                tr(
                    "「{name}」を当てても変わる所がなかった"
                    "（中身の種類が違うか、もう同じ見た目になっている）",
                    name=preset.name,
                ),
            )
            return
        label = fill_later("プリセット: {name}", name=preset.name)
        if touched > 1:
            label = fill_later("{label}（{count} 本）", label=label, count=touched)
        self.commands_requested.emit(commands, label)

    def _emit(self, command: Command, label: str | None = None, *, continued: bool = False) -> None:
        commands = [command, *self._also_for_others(command)]
        text = label or command.label
        if len(commands) > 1:
            text = fill_later("{label}（{count} 本）", label=text, count=len(commands))
        self._send(commands, text, continued=continued)

    def _send(self, commands: list[Command], label: str, *, continued: bool = False) -> None:
        """コマンドをまとめて出す（1 回の取り消しで戻る）

        まだクリップに無い欄（:attr:`_virtual`）を指すものがあれば、その前に欄を足す
        足すのと値を入れるのを別々に出すと、取り消しが 2 段になり、1 回戻しただけでは
        既定の値の欄が残る

        ``continued`` なら :attr:`commands_continued` で出し、直前の段へまとめさせる
        """
        materialized: list[Command] = []
        added: set[EffectId] = set()
        adopted: set[StrokeId] = set()
        for command in commands:
            target = _effect_of(command)
            pending = self._virtual.get(target) if target is not None else None
            if pending is not None and target not in added:
                clip_id, effect = pending
                materialized.append(AddEffect(clip_id, effect))
                added.add(effect.id)
            stroke = _stroke_of_command(command)
            owner = self._virtual_strokes.get(stroke) if stroke is not None else None
            if owner is not None and stroke is not None and stroke not in adopted:
                # 仮の縁取りの層を触った 前からの縁を同じ ID の層へ移してから当てる
                materialized.append(AdoptLegacyStroke(owner, stroke))
                adopted.add(stroke)
            materialized.append(command)
        # 欄の ID は欄を作ったクリップの物 向け直していれば今のクリップの ID へ戻す
        materialized = [self._swap.apply(command) for command in materialized]
        if continued:
            self.commands_continued.emit(materialized, label)
            return
        self.commands_requested.emit(materialized, label)

    def _also_for_others(self, command: Command) -> list[Command]:
        """同じ設定を、選んでいるほかのクリップにも当てるコマンド

        エフェクトのパラメータは「同じ種類の何番目か」で相手を探す 相手が持って
        いなければ飛ばす（無いものを作ると、選んだだけで中身が増える）
        """
        primary = self._clip()
        if primary is None or self._project is None:
            return []
        others = self._others_in_selection(primary)
        if not others:
            return []
        target = _effect_of(command)
        pending = self._virtual.get(target) if target is not None else None
        if pending is not None:
            # 主のクリップの欄がまだ無い（前の版のファイル）ときは、仮の欄を持たせた形で
            # 相手を探す 探さないと、相手が実在の欄を持っていても値が当たらない
            # 相手に欄が無ければ作らない（ほかのエフェクトと同じく飛ばす）
            primary = replace(primary, effects=(*primary.effects, pending[1]))
        extra: list[Command] = []
        for other in others:
            copied = _for_clip(command, primary, other)
            if copied is not None:
                extra.append(copied)
        return extra

    def _others_in_selection(self, primary: Clip) -> list[Clip]:
        """選んでいるほかのクリップのうち、同じ設定を当てる相手"""
        if self._project is None:
            return []
        others: list[Clip] = []
        for clip_id in self._selection:
            if clip_id == primary.id:
                continue
            located = self._project.timeline.locate_clip(clip_id)
            if located is None:
                continue
            if primary.group_id is not None and located[1].group_id == primary.group_id:
                # 同じグループの仲間には当てない（AviUtl のグループ化と同じ 束ねるのは選ぶ・
                # 動かす所だけ） 選び方では見分けきれない 2 本を選んでからグループ化すると、
                # どちらも自分で選んだ物のまま残り、1 本を押し直しても選びが変わらない
                # そのせいで利用者の手元では拡大率が連動し続けた
                continue
            others.append(located[1])
        return others

    def _refresh_animated(self) -> None:
        """キーフレームで決まる値を、今のフレームの値に更新する"""
        clip = self._clip()
        if clip is None:
            return

        local = self._frame - clip.timeline_start
        for (owner, name), editor in self._editors.items():
            if not isinstance(editor, TrackEditor) or editor.is_busy():
                # ドラッグ中に再生位置が動いても、掴んだつまみを跳ねさせない
                continue
            value = self._lookup(clip, owner, name)
            if isinstance(value, AnimatedValue) and value.is_animated:
                editor.set_animated_value(value.at(local))
        inside = 0 <= local < clip.duration
        for (owner, name), controls in self._key_controls.items():
            value = self._lookup(clip, owner, name)
            frames = (
                [k.frame for k in value.keyframes if 0 <= k.frame < clip.duration]
                if isinstance(value, AnimatedValue)
                else []
            )
            controls.show_state(frames, local, inside=inside)

    def _lookup(self, clip: Clip, owner: str, name: str) -> ParamValue | None:
        if owner == "clip":
            return getattr(clip, name, None)
        if owner == "source":
            return clip.source.params.get(name) if clip.source is not None else None
        if owner.startswith(_STROKE_OWNER):
            return self._stroke_value(clip, StrokeId(owner[len(_STROKE_OWNER) :]), name)
        # 場面切り替えは前の場面と後の場面の 2 列を持つ どちらに積んだものも拾う
        # 縁取りの層に掛けたエフェクトも同じ鍵（エフェクトの ID）で引く
        held = clip.source.strokes if clip.source is not None else ()
        both = (
            *clip.effects,
            *clip.after_effects,
            *(effect for stroke in held for effect in stroke.effects),
        )
        effect = next((e for e in both if e.id == owner), None)
        return _effect_value(effect, name) if effect is not None else None


def _effect_layout(effect: Effect) -> tuple[object, ...]:
    """エフェクトの組の構成（作り直しの指紋 :meth:`InspectorPanel._layout_key`）"""
    definition = registry.get(effect.kind)
    unused = definition.unused_names(effect.params) if definition is not None else frozenset()
    return (effect.id, effect.kind, effect.fixed, unused)


def _effect_value(effect: Effect, name: str) -> ParamValue | None:
    """エフェクトの項目の、欄に出す値

    色の止まりの並びが空（前からの色の項目で塗る #364）なら、前からの項目を並べた物を出す
    空のまま出すと、バーが既定の白から黒を見せ、触っただけで前からの色が置き換わる
    """
    definition = registry.get(effect.kind)
    spec = definition.spec(name) if definition is not None else None
    if isinstance(spec, GradientSpec):
        return spec.shown(effect.params)
    return effect.params.get(name)


def _effect_of(command: Command) -> EffectId | None:
    """コマンドが指すエフェクト（値を変える・点を打つ・切り替える物）"""
    if isinstance(command, SetParam | SetKeyframe | RemoveKeyframe | ClearKeyframes):
        return command.path.effect_id
    if isinstance(command, SetEffectEnabled):
        return command.effect_id
    return None


def _stroke_of_command(command: Command) -> StrokeId | None:
    """コマンドが指す縁取りの層（層の値・層のエフェクト・層の入り切りや並べ替え）"""
    if isinstance(command, SetParam | SetKeyframe | RemoveKeyframe | ClearKeyframes):
        return command.path.stroke_id
    if isinstance(
        command,
        AddEffect
        | RemoveEffect
        | MoveEffect
        | SetEffectEnabled
        | SetStrokeEnabled
        | MoveStroke
        | RemoveStroke,
    ):
        return command.stroke_id
    return None


@dataclass(frozen=True, slots=True)
class _Together(Command):
    """いくつかの命令を順に当てる プレビューへ 1 つの命令として渡すため

    仮の縁取りの層のつまみを動かしている間は、層へ移す命令と値を入れる命令の組を見せる
    値を入れる命令だけだと層が見つからず、ドラッグ中の絵が動かない
    """

    commands: tuple[Command, ...]

    @property
    def label(self) -> str:
        return self.commands[-1].label if self.commands else ""

    def apply(self, project: Project) -> Project:
        for command in self.commands:
            project = command.apply(project)
        return project


def _fraction(value: ParamValue, scale: int) -> Fraction:
    """数の入力欄の値を、クリップが持つ分数へ ``scale`` で割る（% を倍率へ）

    小数のまま渡すと保存の所で分数に直せない（SetClipProperty が断る） 入力欄の
    刻みより細かい桁は意味が無いので丸める
    """
    number = value.static if isinstance(value, AnimatedValue) else 0.0
    return Fraction(number).limit_denominator(1_000_000) / scale


#: 選び替えで外した欄を、いくつまで取っておくか（#442 A の 2） 映像・文字・音のように
#: よく行き来する構成が 3 つほど入る数 増やすと隠れた部品が増え、窓を閉じるまで残る
PARKED_PANELS = 3


@dataclass(slots=True)
class _Parked:
    """選び替えで外して取っておいた欄 出し直すときに表ごと戻す"""

    content: QWidget
    body_layout: QVBoxLayout
    #: 欄を組んだクリップ 出し直すときの入れ替え（:attr:`InspectorPanel._swap`）の元
    built: Clip
    #: 組んだときの構成の指紋（:meth:`InspectorPanel._layout_key`）
    layout: object
    editors: dict[tuple[str, str], ParameterEditor]
    key_controls: dict[tuple[str, str], KeyframeControls]
    virtual: dict[EffectId, tuple[ClipId, Effect]]
    virtual_strokes: dict[StrokeId, ClipId]
    focus_owners: dict[tuple[str, str], QWidget]
    refreshers: list[Callable[[Clip], None]]


def _new_content() -> tuple[QWidget, QVBoxLayout]:
    """欄を並べる中身 台へ入れるまで画面には出ない"""
    body = QWidget()
    layout = QVBoxLayout(body)
    layout.setContentsMargins(8, 4, 8, 8)
    layout.setSpacing(10)
    return body, layout


def _translated(kind: str) -> bool:
    """``kind`` のエフェクトの名前と項目の名前を言語の表で訳すか

    AviUtl のスクリプトは作者が付けた名前をそのまま出す 本体の名前とたまたま同じ日本語
    （「ぼかし」など）でも訳すと、作者の書いた名前で探せなくなり、同じ名前の本体の
    エフェクトとも見分けが付かなくなる
    """
    return not is_script_effect(kind)


def _shown(label: str, kind: str) -> str:
    """エフェクトか素材の名前を出す形にする（:func:`_translated`）"""
    return shown_label(label, _translated(kind))


def _heading(text: str) -> QLabel:
    """足したエフェクトの一覧の見出し（YMM4 の「映像エフェクト」「音声エフェクト」）"""
    label = QLabel(text)
    label.setObjectName("effects_heading")
    themed_style(label, lambda: f"color: {Colors.TEXT_MUTED.name()}; font-weight: bold;")
    return label


class _LockLabel(QLabel):
    """鍵の印 印は文字の色で描いた絵なので、テーマが変わったら描き直す

    描き直さないと、暗いテーマの白に近い鍵が明るい地の上で見えなくなる
    """

    def __init__(self) -> None:
        super().__init__()
        self.redraw()
        theme_signals().changed.connect(self.redraw)

    def redraw(self) -> None:
        self.setPixmap(lock_pixmap(self.devicePixelRatioF()))


def _lock_label() -> QLabel:
    lock = _LockLabel()
    lock.setObjectName("fixed_lock")
    lock.setAccessibleName(tr("固定の項目"))
    lock.setToolTip(
        tr(
            "クリップが最初から持つ項目です 外すことと並べ替えはできません"
            " 無効にはできます 重ねて掛けたいときは同じエフェクトを追加してください"
        )
    )
    lock.setStyleSheet("border: none;")
    return lock


#: 鍵の印を見せる大きさ（論理画素） 見出しの ▲ ▼ ✕ の文字と同じくらい
LOCK_SIZE = 14

#: 描く細かさ :func:`sashimono.ui.transport.transport_icon` と同じく、大きめに描いて
#: 縮めて見せる 画面の拡大率で引き伸ばしても角がぼけない
_LOCK_SCALE = 4


def lock_pixmap(device_pixel_ratio: float = 1.0) -> QPixmap:
    """固定の項目の鍵の印

    文字（絵文字の鍵）で出すと、Windows ではカラーの絵文字の書体で描かれ、ほかの
    ボタンと揃わない（再生ボタンの ``⏸`` が青い四角になったのと同じ Issue #27）
    書体に頼らず、見出しのボタンの文字と同じ色で自前で描く 16 × 16 の枠で描く
    """
    pixmap = QPixmap(16 * _LOCK_SCALE, 16 * _LOCK_SCALE)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(_LOCK_SCALE, _LOCK_SCALE)

    # つる 本体に隠れる所まで伸ばし、付け根に隙間が見えないようにする
    shackle = QPainterPath()
    shackle.moveTo(5, 9)
    shackle.lineTo(5, 6)
    shackle.arcTo(QRectF(5, 2.5, 6, 7), 180, -180)
    shackle.lineTo(11, 9)
    pen = QPen(Colors.TEXT, 1.8)
    pen.setCapStyle(Qt.PenCapStyle.FlatCap)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(shackle)

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(Colors.TEXT)
    painter.drawRoundedRect(QRectF(3, 7.5, 10, 7), 1.2, 1.2)
    # 鍵穴は抜いて見せる 塗りつぶしの四角だけだと、鍵ではなく箱に見える
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    painter.drawEllipse(QPointF(8, 10.5), 1.2, 1.2)
    painter.drawRect(QRectF(7.5, 10.5, 1, 2.2))
    painter.end()

    icon = QIcon()
    icon.addPixmap(pixmap)
    return icon.pixmap(QSize(LOCK_SIZE, LOCK_SIZE), device_pixel_ratio)


class _Section(QFrame):
    """1 つの見出しと、その下のパラメータ行"""

    action_requested = Signal(object)
    #: 組の地（見出しや行の間）が押された どのエフェクトを見ているかを知らせるため
    pressed = Signal()

    def __init__(
        self,
        title: str,
        *,
        effect: Effect | None = None,
        clip_id: ClipId | None = None,
        index: int = 0,
        up_movable: bool = False,
        down_movable: bool = False,
        after: bool = False,
        stroke_id: StrokeId | None = None,
    ) -> None:
        super().__init__()
        #: 見出しの言葉 組の並び（描画 → 中身 → 動画・音声 → エフェクト）を試験で見る
        self.heading = title
        #: 縁取りの層に掛けたエフェクトの組なら、その層（入り切り・並べ替え・外すの命令に渡す）
        self._stroke_id = stroke_id
        self.setFrameShape(QFrame.Shape.StyledPanel)
        themed_style(
            self,
            lambda: (
                f"QFrame {{ background-color: {Colors.PANEL.name()};"
                f" border: 1px solid {Colors.BORDER.name()}; border-radius: 4px; }}"
            ),
        )

        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(8, 6, 8, 8)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(6)
        self._grid.setColumnStretch(1, 1)
        self._row = 0

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        # 長い名前（配布スクリプトなど）は「…」で省く そのまま出すと名前の幅が設定パネルの
        # 最小の幅になり、窓が画面からはみ出す
        label = ElidedLabel(title)
        themed_style(
            label, lambda: f"color: {Colors.TEXT.name()}; font-weight: bold; border: none;"
        )
        header.addWidget(label)
        header.addStretch(1)
        self._header = header

        self._after = after
        self._enabled_toggle: QToolButton | None = None
        if effect is not None and clip_id is not None:
            self._enabled_toggle = self._toggle(effect, clip_id)
            header.addWidget(self._enabled_toggle)
            if effect.fixed:
                # 外すことも並べ替えることもできない 押せないボタンを並べるより、
                # 鍵の印で「最初からある欄」だと示す方が、押せない理由まで伝わる
                header.addWidget(_lock_label())
            else:
                header.addWidget(self._move(effect, clip_id, index - 1, "▲", up_movable))
                header.addWidget(self._move(effect, clip_id, index + 1, "▼", down_movable))
                header.addWidget(self._remove(effect, clip_id))

        container = QWidget(self)
        container.setStyleSheet("border: none;")
        container.setLayout(header)
        self._grid.addWidget(container, 0, 0, 1, 3)
        self._row = 1

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt の命名規約
        self.pressed.emit()
        super().mousePressEvent(event)

    def add_row(
        self,
        label: str,
        editor: QWidget,
        extra: QWidget | None = None,
        *,
        reset: Callable[[], None] | None = None,
    ) -> None:
        """1 行足す ``reset`` を渡すと、名前のダブルクリックで初期値へ戻す"""
        text = _RowLabel(label, reset)
        themed_style(text, lambda: f"color: {Colors.TEXT_MUTED.name()}; border: none;")
        text.setFixedWidth(96)
        text.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self._grid.addWidget(text, self._row, 0)
        self._grid.addWidget(editor, self._row, 1)
        if extra is not None:
            self._grid.addWidget(extra, self._row, 2)
        self._row += 1

    def numbers(self) -> list[TrackEditor]:
        """組の中の数値とスライダーの欄 幅をそろえるため"""
        return self.findChildren(TrackEditor)

    def add_note(self, message: str, button: QPushButton | None = None) -> None:
        """欄の下の添え書き ``button`` は文の下に左寄せで並べる（理由を読んでから押す順）"""
        note = QLabel(message)
        note.setWordWrap(True)
        themed_style(note, lambda: f"color: {Colors.TEXT_MUTED.name()}; border: none;")
        self._grid.addWidget(note, self._row, 0, 1, 3)
        self._row += 1
        if button is not None:
            self._grid.addWidget(button, self._row, 0, 1, 3, Qt.AlignmentFlag.AlignLeft)
            self._row += 1

    def _toggle(self, effect: Effect, clip_id: ClipId) -> QToolButton:
        button = QToolButton()
        button.setCheckable(True)
        button.setChecked(effect.enabled)
        button.setText(tr("有効") if effect.enabled else tr("無効"))
        button.setToolTip(tr("掛ける前と後を見比べる"))
        button.setAutoRaise(True)
        button.toggled.connect(
            lambda state: self.action_requested.emit(
                SetEffectEnabled(
                    clip_id, effect.id, bool(state), after=self._after, stroke_id=self._stroke_id
                )
            )
        )
        return button

    def show_enabled(self, enabled: bool) -> None:
        """有効の切り替えを今の値に合わせる（知らせは出さない） 作り直さない更新で使う"""
        if self._enabled_toggle is not None:
            _show_toggle(self._enabled_toggle, enabled)

    def _move(
        self, effect: Effect, clip_id: ClipId, index: int, text: str, enabled: bool
    ) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setToolTip(tr("順番を変える 掛ける順で結果が変わる"))
        button.setAutoRaise(True)
        button.setEnabled(enabled)
        button.clicked.connect(
            lambda: self.action_requested.emit(
                MoveEffect(clip_id, effect.id, index, after=self._after, stroke_id=self._stroke_id)
            )
        )
        return button

    def add_header_widget(self, widget: QWidget) -> None:
        """見出しの右端へ部品を足す（描画・音声の組の切り替えと鍵の印）"""
        self._header.addWidget(widget)

    def _remove(self, effect: Effect, clip_id: ClipId) -> QToolButton:
        button = QToolButton()
        button.setText("✕")
        button.setToolTip(tr("このエフェクトを外す"))
        button.setAutoRaise(True)
        button.clicked.connect(
            lambda: self.action_requested.emit(
                RemoveEffect(clip_id, effect.id, after=self._after, stroke_id=self._stroke_id)
            )
        )
        return button


def _show_toggle(button: QAbstractButton, enabled: bool) -> None:
    """有効・無効の切り替えを、知らせを出さずに今の値へ合わせる 知らせを出すと、
    取り消しで値を戻すたびに切り替えのコマンドが出て、戻した段の上に新しい段が積まれる"""
    blocked = button.blockSignals(True)
    button.setChecked(enabled)
    button.blockSignals(blocked)
    button.setText(tr("有効") if enabled else tr("無効"))


#: 選択を比べる形 主のクリップと、まとめて当てるほかのクリップの集まり（選んだ順は問わない）
_SelectionKey = tuple[ClipId | None, frozenset[ClipId]]


@dataclass(frozen=True)
class _FocusPlace:
    """作り直す前にフォーカスのあった所 :meth:`InspectorPanel._restore_focus` で戻す"""

    #: 何の値の欄か（:func:`_editor_key` と同じ形）
    key: tuple[str, str]
    #: 欄の中でフォーカスを持っていた部品の型と、欄の中の同じ型の何番目か（欄そのものなら -1）
    kind: type[QWidget]
    index: int
    #: 文字の欄のカーソル（選んだ範囲の起点, カーソル） 文字の欄でなければ ``None``
    cursor: tuple[int, int] | None
    #: 打ち続けの始まり（:attr:`TextEditor.typing_since`） 取り消しの段を分けないため
    typing: float | None
    #: 欄を出したときの選択（:meth:`InspectorPanel._selection_key`） 違う選択の欄へは
    #: 打ち続けを引き継がない
    selection: _SelectionKey


#: 縁取りの層の項目の欄の持ち主の頭（後ろに層の ID が付く）
_STROKE_OWNER = "stroke:"


def _editor_key(path: ParamPath) -> tuple[str, str]:
    """入力欄と ◀ ◆ ▶ を引く鍵（エフェクトの ID か持ち主の種類, 名前）

    縁取りの層の項目は層ごとに持ち主を分ける 中身の項目と同じ鍵にすると、2 つの層の
    太さの欄が 1 つの鍵を取り合い、片方の欄に値が入らない
    """
    if path.stroke_id is not None and path.effect_id is None:
        return f"{_STROKE_OWNER}{path.stroke_id}", path.name
    return str(path.effect_id or path.target.value), path.name


def _styles_under_fonts(specs: Sequence[ParameterSpec]) -> list[ParameterSpec]:
    """スタイルの欄を、選ぶ元のフォントの欄のすぐ下へ動かした並び

    定義ではスタイルを末尾に置いている（足した項目で既存の並びを動かさないため）
    そのまま並べると、フォントの欄から 20 行ほど離れた底に出て、見つけられない
    フォントの欄が無い（隠れている）ときは定義の位置のまま
    """
    names = {spec.name for spec in specs}
    moved = [s for s in specs if isinstance(s, FontStyleSpec) and s.font in names]
    ordered: list[ParameterSpec] = []
    for spec in specs:
        if spec in moved:
            continue
        ordered.append(spec)
        ordered.extend(s for s in moved if s.font == spec.name)
    return ordered


class _RowLabel(QLabel):
    """行の名前 ダブルクリックで初期値へ戻す（戻せる項目だけ）

    戻すのを名前のダブルクリックにしたのは、入力欄のダブルクリックがすでに別の意味を
    持つから（数値欄は数字を選んで打ち直す・色は 1 回目の押下で色の窓が開く）
    数のスライダーは入力欄の側でもダブルクリックで戻す（:class:`TrackEditor`）
    """

    def __init__(self, text: str, reset: Callable[[], None] | None) -> None:
        super().__init__(text)
        self._reset = reset
        # 名前の列は狭く、長い名前は頭しか見えない 補足で全部を読めるようにする
        self.setToolTip(
            tr("{label}（ダブルクリックで初期値に戻す）", label=text) if reset is not None else text
        )

    @property
    def resettable(self) -> bool:
        return self._reset is not None

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt の命名規約
        if self._reset is not None and event.button() == Qt.MouseButton.LeftButton:
            self._reset()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


#: キーフレームの ◀ ◆ ▶ のボタン 1 つの幅（画素） 3 つ並べて設定パネルの幅
#: （320 画素）に数値欄とスライダーが収まる幅
_KEY_BUTTON_WIDTH = 20


class KeyframeControls(QWidget):
    """1 つの値のキーフレームの操作 ◀（前のキーへ）◆（打つ・消す）▶（次のキーへ）

    ◆ は再生位置にキーがあれば塗りつぶし（押すと消す）、無ければ白抜き（押すと打つ）
    その値にキーが 1 つでもあればアクセント色、無ければ薄い色 右クリックで
    グラフエディタで開く・アニメーションを解除
    自分ではプロジェクトを変えない 押されたことを知らせるだけ
    """

    #: ◆ が押された
    toggled = Signal()
    #: ◀（``-1``）か ▶（``1``）が押された
    stepped = Signal(int)
    #: ◆ の右クリック
    menu_requested = Signal()

    def __init__(self, path: ParamPath) -> None:
        super().__init__()
        self.path = path
        self.setObjectName("keyframe_controls")
        self.setStyleSheet("border: none;")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.previous = self._button("◀", tr("前のキーへ再生位置を動かす"))
        self.toggle = self._button("◇", "")
        self.next = self._button("▶", tr("次のキーへ再生位置を動かす"))
        self.previous.clicked.connect(lambda: self.stepped.emit(-1))
        self.next.clicked.connect(lambda: self.stepped.emit(1))
        self.toggle.clicked.connect(self.toggled.emit)
        self.toggle.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.toggle.customContextMenuRequested.connect(lambda _: self.menu_requested.emit())
        for button in (self.previous, self.toggle, self.next):
            layout.addWidget(button)
        self.show_state((), 0, inside=True)

    def _button(self, text: str, tip: str) -> QToolButton:
        button = QToolButton(self)
        button.setText(text)
        button.setToolTip(tip)
        button.setAutoRaise(True)
        button.setFixedWidth(_KEY_BUTTON_WIDTH)
        return button

    def show_state(self, frames: Sequence[int], local: int, *, inside: bool) -> None:
        """キーの位置（クリップの頭から数えたフレーム）と再生位置 ``local`` で見た目を決める

        ``inside`` が偽（再生位置がクリップの外）なら ◆ を押せなくする 外に打った
        キーは描く所が無く、曲線にもタイムラインにも出ない
        """
        here = local in frames
        self.toggle.setText("◆" if here else "◇")
        colour = Colors.ACCENT if frames else Colors.TEXT_MUTED
        themed_style(self.toggle, lambda: _key_style(colour))
        self.toggle.setEnabled(inside)
        if not inside:
            tip = tr("再生位置がクリップの外なので打てません")
        elif here:
            tip = tr("再生位置のキーを消す（右クリックでグラフエディタ・解除）")
        elif frames:
            tip = tr("再生位置にキーを打つ（右クリックでグラフエディタ・解除）")
        else:
            tip = tr("再生位置にキーを打つ 打つとこの値が時間で動くようになる")
        self.toggle.setToolTip(tip)
        for button in (self.previous, self.next):
            themed_style(button, lambda: _key_style(Colors.TEXT))
        self.previous.setEnabled(any(f < local for f in frames))
        self.next.setEnabled(any(f > local for f in frames))


def _key_style(colour: QColor) -> str:
    """◀ ◆ ▶ の見た目 押せないときは枠の色まで薄くする

    色を決め打ちにすると、押せないボタンも押せるボタンと同じ色で描かれ、飛べるキーが
    無いことが見えない 全体のスタイルの左右 10 画素の余白も外す（20 画素の幅に字が入らない）
    """
    return (
        f"QToolButton {{ color: {colour.name()}; padding: 0px; border: none; }}"
        f" QToolButton:disabled {{ color: {Colors.BORDER.name()}; }}"
    )


#: 添え書きに並べる、書体に無い字の数 読めない書体を選ぶと本文の全部が並ぶ
_ABSENT_SHOWN = 12


def _absent_note(source: GeneratedSource, absent: str) -> str:
    """書体に無い字の添え書き（#494）"""
    shown = absent[:_ABSENT_SHOWN] + ("…" if len(absent) > _ABSENT_SHOWN else "")
    if source.params.get("layout") == "aviutl" or source.params.get("match_fallback", False):
        return tr("この書体に無い字「{glyphs}」は、代わりの書体で出ます", glyphs=shown)
    return tr(
        "この書体に無い字「{glyphs}」は、代わりの書体で出ます"
        " 細く浮くときは「無い字の太さをそろえる」を入れてください",
        glyphs=shown,
    )
