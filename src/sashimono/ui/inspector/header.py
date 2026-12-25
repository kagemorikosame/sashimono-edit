"""オブジェクト設定の上に出す「いま何の設定を見ているか」

名前だけでは、映像と音声がリンクした素材でどちらの設定を見ているのかが分からず、
音量を変えたつもりが映像の側を開いていた、が起きた（Issue #27）
種類（映像・音声・画像・テキスト・フィルタ・シーンなど）を色の帯と言葉で出し、
クリップの名前と置いてあるトラックを添える 帯の色はタイムラインのクリップの色と
同じにして、タイムラインのどのクリップを開いているのかを色でも結び付ける
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from sashimono.compat.aviutl import is_script_effect
from sashimono.compat.aviutl.custom_object import (
    CUSTOM_OBJECT_LABEL,
    custom_object_script,
    script_label,
)
from sashimono.core.i18n import tr, tr_filled
from sashimono.core.model import (
    Clip,
    ClipId,
    GeneratedSource,
    MediaItem,
    Project,
    Track,
    TrackKind,
)
from sashimono.effects import registry
from sashimono.effects.sources import source_registry
from sashimono.ui.flow_layout import FlowLayout
from sashimono.ui.theme import Colors, themed_style

__all__ = ["ClipHeader", "ClipIdentity", "MediaDefaultsBar", "defaults_target", "identify_clip"]

#: 生成オブジェクトの中身を名前として添えるときの長さ 長い文を全部出すと 1 行に収まらない
_TEXT_PREVIEW = 16


@dataclass(frozen=True, slots=True)
class ClipIdentity:
    """設定パネルが見ているクリップが何か"""

    #: 種類の言葉（映像・音声・画像・テキスト・フィルタ・シーンなど）
    kind: str
    #: クリップの名前 リンクした素材では「の絵」「の音」まで付ける
    name: str
    #: 置いてあるトラックの名前
    track: str
    #: 帯の色 タイムラインのクリップの枠と同じ
    color: QColor

    @property
    def title(self) -> str:
        return tr("{kind}（{name}）", kind=self.kind, name=self.name) if self.name else self.kind

    def summary(self) -> str:
        """1 行にまとめた形 読み上げと試験が使う"""
        return f"{self.title} / {self.track}"


def identify_clip(project: Project, clip_id: ClipId) -> ClipIdentity | None:
    """クリップの種類・名前・トラックを調べる 見つからなければ ``None``"""
    located = project.timeline.locate_clip(clip_id)
    if located is None:
        return None
    track, clip = located
    kind, name = _kind_and_name(project, track, clip)
    return ClipIdentity(kind, name, _track_name(project, track), _band_color(project, track, clip))


def _kind_and_name(project: Project, track: Track, clip: Clip) -> tuple[str, str]:
    if clip.scene_id is not None:
        scene = project.find_scene(clip.scene_id)
        return tr("シーン"), scene.name if scene is not None else ""
    if clip.source is not None:
        return _generated(clip, clip.source)
    media = project.find_media(clip.media_id) if clip.media_id is not None else None
    if track.kind is TrackKind.MIXED:
        return _on_layer(project, track, clip, media)
    if media is None:
        return (tr("映像") if track.kind is TrackKind.VIDEO else tr("音声")), ""
    if track.kind is TrackKind.AUDIO:
        # 映像の方と結ばれていれば、同じ素材の音だと言う 素材の名前だけでは、
        # 映像のクリップの設定と見分けが付かない
        linked = _linked_to(project, clip, TrackKind.VIDEO)
        return tr("音声"), tr("{name} の音", name=media.name) if linked else media.name
    if media.is_still:
        return tr("画像"), media.name
    linked = _linked_to(project, clip, TrackKind.AUDIO)
    return tr("映像"), tr("{name} の絵", name=media.name) if linked else media.name


def _on_layer(
    project: Project, track: Track, clip: Clip, media: MediaItem | None
) -> tuple[str, str]:
    """レイヤー（混合）に置いた素材のクリップ 描く・鳴らすかで言葉を選ぶ

    トラックの種類では決まらない 音だけの素材を「映像」と出すと、音量を探して描画の欄を
    開くことになる 音付きの動画は 1 本で絵も音も持つので「音付き」と添える
    """
    name = media.name if media is not None else ""
    picture = project.draws_picture(track, clip)
    sound = project.plays_sound(track, clip)
    if picture and media is not None and media.is_still:
        return tr("画像"), name
    if picture:
        return (tr("映像（音付き）") if sound else tr("映像")), name
    return tr("音声"), name


def _generated(clip: Clip, source: GeneratedSource) -> tuple[str, str]:
    script = custom_object_script(clip)
    if script is not None:
        # 土台は空のテキスト 「テキスト」と出すと、下に並ぶ書体の欄を触ればよいと読める
        return tr(CUSTOM_OBJECT_LABEL), script_label(script.kind)
    # 種類の名前は日本語のまま持つ（AI に渡す一覧と同じ値） 出す所でだけ訳す
    definition = source_registry.get(source.kind)
    kind = _named(definition.label, source.kind) if definition is not None else source.kind
    if clip.is_filter:
        # フィルタは中身がエフェクトだけ 何を掛けているかが名前の代わりになる
        labels = [_effect_label(effect.kind) for effect in clip.effects]
        return kind, tr("、").join(labels) if labels else tr("エフェクトなし")
    text = source.params.get("text")
    if isinstance(text, str) and text.strip():
        return kind, text.strip().splitlines()[0][:_TEXT_PREVIEW]
    return kind, ""


def _effect_label(kind: str) -> str:
    definition = registry.get(kind)
    return _named(definition.label, kind) if definition is not None else kind


def _named(label: str, kind: str) -> str:
    """本体の名前は訳し、AviUtl のスクリプトの名前は書かれたまま出す

    スクリプトの名前がたまたま本体の名前と同じ日本語（「ぼかし」など）でも訳さない
    訳すと作者の付けた名前で探せず、本体の同じ名前のエフェクトと見分けが付かない
    """
    return label if is_script_effect(kind) else tr_filled(label)


def _linked_to(project: Project, clip: Clip, kind: TrackKind) -> bool:
    """同じリンクで結ばれたクリップが、``kind`` のトラックにあるか"""
    if clip.link_group is None:
        return False
    return any(
        other.link_group == clip.link_group and other.id != clip.id
        for track in project.timeline.tracks
        if track.kind is kind
        for other in track.clips
    )


def _track_name(project: Project, track: Track) -> str:
    """トラックの名前 名前の無いトラックは種類と上からの番号で呼ぶ"""
    if track.name:
        return track.name
    same = [t for t in project.timeline.tracks if t.kind is track.kind]
    number = next((i for i, t in enumerate(same, start=1) if t is track), 0)
    if track.kind is TrackKind.MIXED:
        # タイムラインの並び（レイヤー 1 が上）と同じ番号で呼ぶ
        return tr("レイヤー {number}", number=number)
    if track.kind is TrackKind.VIDEO:
        return tr("映像トラック {number}", number=number)
    return tr("音声トラック {number}", number=number)


def _band_color(project: Project, track: Track, clip: Clip) -> QColor:
    """タイムラインのクリップの枠と同じ色 レイヤーは描く・鳴らすかで選ぶ（painter と同じ）"""
    if clip.is_filter or clip.controls_others:
        return Colors.FILTER_CLIP_BORDER
    if track.kind is TrackKind.MIXED:
        sound_only = not project.draws_picture(track, clip) and project.plays_sound(track, clip)
        return Colors.AUDIO_CLIP_BORDER if sound_only else Colors.VIDEO_CLIP_BORDER
    if track.kind is TrackKind.AUDIO:
        return Colors.AUDIO_CLIP_BORDER
    return Colors.VIDEO_CLIP_BORDER


class ClipHeader(QWidget):
    """色の帯と、種類・名前・トラック"""

    #: 帯の太さ（ピクセル） 細すぎると色が見分けられない
    BAND_WIDTH = 5

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._identity: ClipIdentity | None = None
        self._band = QFrame(self)
        self._band.setFixedWidth(self.BAND_WIDTH)
        self._title = QLabel(self)
        themed_style(self._title, lambda: f"color: {Colors.CLIP_LABEL.name()}; font-weight: bold;")
        self._detail = QLabel(self)
        themed_style(self._detail, lambda: f"color: {Colors.TEXT_MUTED.name()};")
        for label in (self._title, self._detail):
            # 長い名前で横に伸びてパネルの幅を押し広げない 収まらない分は切れて見える
            label.setMinimumWidth(1)
            # 名前は本人が付けた文字 ``<b>`` などを含むと、既定の AutoText では装飾として
            # 読まれ、名前がそのまま出ない
            label.setTextFormat(Qt.TextFormat.PlainText)

        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(1)
        text.addWidget(self._title)
        text.addWidget(self._detail)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(8)
        layout.addWidget(self._band)
        layout.addLayout(text, 1)
        self.show_identity(None)

    @property
    def identity(self) -> ClipIdentity | None:
        return self._identity

    def title_text(self) -> str:
        return self._title.text()

    def detail_text(self) -> str:
        return self._detail.text()

    def show_identity(self, identity: ClipIdentity | None, *, others: int = 0) -> None:
        """見ているクリップを出す ``None`` なら選んでいないことを出す

        ``others`` は一緒に選んでいるほかのクリップの本数 同じ設定の値はそちらにも当たるので、
        知らずに何本もまとめて変えないよう添える
        """
        self._identity = identity
        if identity is None:
            themed_style(self._band, lambda: "background: transparent;")
            self._title.setText(tr("クリップを選んでください"))
            themed_style(self._title, lambda: f"color: {Colors.TEXT_MUTED.name()};")
            self._detail.hide()
            self.setAccessibleName(tr("クリップを選んでいない"))
            # 前のクリップの名前が補足に残ると、選んでいないのに何かを開いているように見える
            self.setToolTip("")
            return
        # 帯の色は Colors の QColor そのもの（写しではない） テーマを切り替えると中身が
        # 書き換わるので、作り直すたびに読めば新しいテーマの色になる
        band = identity.color
        themed_style(self._band, lambda: f"background-color: {band.name()};")
        themed_style(self._title, lambda: f"color: {Colors.CLIP_LABEL.name()}; font-weight: bold;")
        self._title.setText(identity.title)
        detail = tr("トラック {track}", track=identity.track)
        if others:
            # 「当てる」と言い切らない 当たるのは同じ設定を持つクリップの値だけで、
            # エフェクトの追加や並べ替えは主のクリップにしか入らない（``_for_clip``）
            detail = tr(
                "トラック {track}  ほか {count} 本も選択中（同じ設定の値だけ一緒に変わる）",
                track=identity.track,
                count=others,
            )
        self._detail.setText(detail)
        self._detail.show()
        self.setAccessibleName(identity.summary())
        self.setToolTip(identity.summary())


def defaults_target(project: Project, clip_id: ClipId) -> tuple[Clip, MediaItem] | None:
    """素材の既定（#524）を覚えられるクリップと、その素材 素材を置いたクリップでなければ ``None``

    テキスト・図形・フィルタ・シーンは素材を持たず、覚える先が無い（右クリックと同じ決まり）
    """
    located = project.timeline.locate_clip(clip_id)
    if located is None:
        return None
    clip = located[1]
    if clip.media_id is None or clip.scene_id is not None or clip.source is not None:
        return None
    media = project.find_media(clip.media_id)
    return None if media is None else (clip, media)


class MediaDefaultsBar(QWidget):
    """見出しの下の〔この設定を素材の既定にする〕〔素材の既定を消す〕と「既定あり」（#556）

    値を整えるのは設定パネルなのに、既定にする入口がタイムラインの右クリックにしか無く、
    設定パネルで音量を決めた人が入口を探して迷った 覚える中身は右クリックと同じ窓の口を通す
    （ここは押されたことを知らせるだけ） 素材を持たないクリップでは隠す
    """

    #: 〔この設定を素材の既定にする〕 引数はクリップの ID
    remember_requested = Signal(str)
    #: 〔素材の既定を消す〕 引数は素材の ID
    clear_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._clip_id: ClipId | None = None
        self._media: MediaItem | None = None
        self._remember = QPushButton(tr("この設定を素材の既定にする"), self)
        self._remember.setToolTip(
            tr(
                "このクリップの位置・大きさ・音量・頭のずれを素材に覚え、次にこの素材を置くときの"
                "初めの値にする（タイムラインの右クリックと同じ） 取り消しで戻る"
            )
        )
        self._remember.clicked.connect(self._on_remember)
        self._clear = QPushButton(tr("素材の既定を消す"), self)
        # 補足は変えない 灰色の訳も同じ文に入れる（押せない訳が分からないと壊れていると思われる）
        # 素材ごとに文を変えると、AI の台帳（ai/ledger.py）が画面の操作を文で見分けられない
        self._clear.setToolTip(
            tr(
                "この素材の置き方の既定を消す（素材一覧の右クリックと同じ） 取り消しで戻る"
                " まだ覚えていない素材では押せない"
            )
        )
        self._clear.clicked.connect(self._on_clear)
        self._mark = QLabel(tr("既定あり"), self)
        themed_style(self._mark, lambda: f"color: {Colors.ACCENT.name()}; font-weight: bold;")
        self._mark.setToolTip(tr("この素材は置き方の既定を覚えている 置くたびにその値で置く"))

        # 折り返す 2 つのボタンを横 1 列に並べると、その幅が設定パネルの最小の幅になり、
        # 狭い画面で窓が収まらない（:mod:`sashimono.ui.flow_layout`）
        layout = FlowLayout(self)
        # 左は見出しの文字（帯の右）にそろえる 帯の下から始めると、どのクリップの話か読みにくい
        left = 8 + ClipHeader.BAND_WIDTH + 8
        layout.setContentsMargins(left, 0, 8, 6)
        layout.addWidget(self._mark)
        layout.addWidget(self._remember)
        layout.addWidget(self._clear)
        self.show_target(None, None)

    @property
    def remember_button(self) -> QPushButton:
        return self._remember

    @property
    def clear_button(self) -> QPushButton:
        return self._clear

    def has_mark(self) -> bool:
        """「既定あり」を出しているか（隠した部品の isVisible は親が隠れていても偽になるため）"""
        return not self._mark.isHidden()

    def show_target(self, clip_id: ClipId | None, media: MediaItem | None) -> None:
        """``clip_id`` のクリップと素材 ``media`` の入口を出す どちらかが ``None`` なら隠す"""
        self._clip_id = clip_id
        self._media = media
        # 隠すときも印とボタンを戻す 前の素材の「既定あり」が残ると、入口が無いのに
        # has_mark が真になる
        remembered = media is not None and media.defaults is not None
        self._mark.setVisible(remembered)
        self._clear.setEnabled(remembered)
        if clip_id is None or media is None:
            self.hide()
            return
        self.show()

    def _on_remember(self) -> None:
        if self._clip_id is not None:
            self.remember_requested.emit(str(self._clip_id))

    def _on_clear(self) -> None:
        if self._media is not None and self._media.defaults is not None:
            self.clear_requested.emit(str(self._media.id))
