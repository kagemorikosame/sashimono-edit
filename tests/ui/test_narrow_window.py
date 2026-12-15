"""1366x768 と 1280x720 のノート PC の画面で、編集画面が崩れずに使えるか

前は部品の最小の幅の和が 1485 画素（Windows の書体）あり、1366 の画面に窓が収まらなかった
その幅まで狭めると、設定パネルが中身より狭くなって横の巻物に入り、数値欄の「100.00 %」と
エフェクトの見出しの ✕ が画面の外へ隠れた

窓の大きさは、画面いっぱいに広げたときの中身の大きさで頼む 画面の高さからタスクバー
（Windows 11 で 48 画素）と題名の帯（32 画素）を引いた高さ Windows の見た目でも
オフスクリーン（書体の幅が違う）でも同じ試験が通ること
"""

from __future__ import annotations

import gc
import sys
from collections.abc import Iterator

import pytest
import shiboken6
from PySide6.QtCore import QEvent, QRect, QSize, Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDockWidget,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QToolButton,
    QWidget,
)

from sashimono.core.commands import AddEffect, insert_generated
from sashimono.core.model import ClipId, Project
from sashimono.core.timebase import FrameRate
from sashimono.effects.definition import registry
from sashimono.effects.sources import TEXT
from sashimono.ui.flow_layout import ElidedLabel, FlowLayout
from sashimono.ui.inspector import InspectorPanel
from sashimono.ui.inspector.panel import _Section
from sashimono.ui.main_window import DEFAULT_SIZE, MainWindow, initial_size
from sashimono.ui.theme import style_sheet
from sashimono.ui.transport import TransportBar

#: タスクバーと、画面いっぱいに広げた窓の題名の帯（画素）
TASKBAR, TITLE = 48, 32

#: 画面いっぱいに広げた窓の中身の大きさ
SCREENS = {
    "1366x768": QSize(1366, 768 - TASKBAR - TITLE),
    "1280x720": QSize(1280, 720 - TASKBAR - TITLE),
}

#: 1 行の文字の左右に Qt の入力欄が空ける余白（QLineEdit の決まり 1 画素の枠と 1 画素の余白）
LINE_EDIT_MARGIN = 4


def _settle() -> None:
    for _ in range(6):
        QApplication.processEvents()


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[MainWindow]:
    """テキストにグローとぼかしを積んで選んだ編集画面 本番と同じスタイルシートを当てる

    スタイルシートはボタンの余白を変えるので、当てずに測ると本番より狭く出る
    当てる前に前の試験が捨てた窓を片付け、外す前にこの窓を壊す 捨てた編集画面に
    スタイルシートが当たったまま後のごみ集めで壊れると、GPU の無い CI でプロセスごと落ちる
    （#149 tests/ui/test_issue27_polish.py と同じ作法）
    """
    gc.collect()
    saved = qt_application.styleSheet()
    qt_application.setStyleSheet(style_sheet())
    created = MainWindow(Project.create(), confirm_unsaved=False)
    created.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    created.reset_layout()
    commands = insert_generated(
        created.project, TEXT.create(text="見本のテロップ"), at_frame=0, duration=60
    )
    created.apply_commands(commands, "テキストを追加")
    clip = next(c for t in created.project.timeline.tracks for c in t.clips)
    created.apply_commands(
        [
            AddEffect(clip.id, registry.require("glow").create()),
            AddEffect(clip.id, registry.require("blur").create()),
        ],
        "エフェクトを追加",
    )
    created.select_clip(clip.id)
    created.show()
    _settle()
    try:
        yield created
    finally:
        created.close()
        created.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        if shiboken6.isValid(created):
            shiboken6.delete(created)
        gc.collect()
        qt_application.setStyleSheet(saved)


def _dock(window: MainWindow, name: str) -> QDockWidget:
    dock = window.findChild(QDockWidget, name)
    assert dock is not None
    return dock


def _laid_out(widget: QWidget) -> list[QWidget]:
    """``widget`` の置き方（入れ子の置き方も）が並べている、見えている部品"""
    found: list[QWidget] = []

    def walk(layout: QLayout) -> None:
        for index in range(layout.count()):
            item = layout.itemAt(index)
            if item is None:
                continue
            child = item.widget()
            if child is not None and child.isVisible() and not child.geometry().isEmpty():
                found.append(child)
            inner = item.layout()
            if inner is not None:
                walk(inner)

    layout = widget.layout()
    if layout is not None:
        walk(layout)
    return found


def _overlaps(root: QWidget) -> list[str]:
    """置き方が並べた部品どうしで重なっている組 縮めすぎると Qt は部品を重ねて置く"""
    found: list[str] = []
    for parent in [root, *root.findChildren(QWidget)]:
        if not parent.isVisible():
            continue
        children = _laid_out(parent)
        for index, first in enumerate(children):
            for second in children[index + 1 :]:
                if first.geometry().intersects(second.geometry()):
                    found.append(
                        f"{type(first).__name__}{first.geometry().getRect()} と "
                        f"{type(second).__name__}{second.geometry().getRect()}"
                    )
    return found


def _squeezed(root: QWidget) -> list[str]:
    """最小の幅より狭く置かれた操作の部品 文字や印が欠けて見える

    幅を決め打ちにした部品（再生の印のボタン・◀ ◆ ▶）は、置き方に縮められたのではないので
    数えない 数値欄の中身は :func:`_cut_numbers` が文字の幅で見る
    """
    kinds = (QAbstractButton, QAbstractSpinBox, QComboBox)
    return [
        f"{type(widget).__name__} {getattr(widget, 'text', lambda: '')()!r} "
        f"{widget.width()} < {widget.minimumSizeHint().width()}"
        for widget in root.findChildren(QWidget)
        if isinstance(widget, kinds)
        and widget.isVisible()
        and widget.minimumWidth() != widget.maximumWidth()
        and widget.width() < widget.minimumSizeHint().width()
    ]


def _cut_numbers(panel: InspectorPanel) -> list[str]:
    """数値欄のうち、出ている数字と単位が欄に入り切らない物"""
    cut = []
    for spin in panel.findChildren(QAbstractSpinBox):
        edit = spin.lineEdit()
        if not spin.isVisible() or edit is None:
            continue
        need = edit.fontMetrics().horizontalAdvance(edit.text())
        room = edit.contentsRect().width() - LINE_EDIT_MARGIN
        if need > room:
            cut.append(f"{edit.text()!r} {need} > {room}")
    return cut


def _hidden_removes(panel: InspectorPanel) -> list[str]:
    """見出しの ✕ のうち、設定パネルの見える範囲から横にはみ出す物"""
    scroll = panel.findChild(QScrollArea)
    assert scroll is not None
    viewport = scroll.viewport()
    hidden = []
    removes = [b for b in panel.findChildren(QToolButton) if b.text() == "✕" and b.isVisible()]
    assert removes, "エフェクトの見出しに ✕ が無い"
    for button in removes:
        rect = QRect(button.mapTo(viewport, button.rect().topLeft()), button.size())
        if rect.left() < 0 or rect.right() >= viewport.width():
            hidden.append(f"✕ {rect.getRect()} 見える幅 {viewport.width()}")
    return hidden


def _check_panels(window: MainWindow) -> None:
    """見えているパネルが中身より狭くなく、部品が重ならず、値と ✕ が欠けない"""
    panels = [window.centralWidget()] + [
        dock.widget()
        for dock in window.findChildren(QDockWidget)
        if dock.isVisible() and not dock.visibleRegion().isEmpty()
    ]
    for panel in panels:
        assert panel is not None
        hint = panel.minimumSizeHint()
        assert panel.width() >= hint.width(), (type(panel).__name__, panel.width(), hint)
        assert _overlaps(panel) == [], type(panel).__name__
        assert _squeezed(panel) == [], type(panel).__name__
    inspector = window.findChild(InspectorPanel)
    assert inspector is not None
    scroll = inspector.findChild(QScrollArea)
    assert scroll is not None
    assert scroll.horizontalScrollBar().maximum() == 0, "設定パネルが横の巻物に入った"
    assert _cut_numbers(inspector) == []
    assert _hidden_removes(inspector) == []


def _shown_texts(widget: QWidget) -> list[str]:
    return [label.text() for label in widget.findChildren(QLabel) if label.isVisible()]


def _regions_overlap(window: MainWindow) -> list[str]:
    """パネルどうし（とプレビューの列）が重なっている組"""
    central = window.centralWidget()
    assert central is not None
    areas = [("プレビュー", central.geometry())] + [
        (dock.objectName(), dock.geometry())
        for dock in window.findChildren(QDockWidget)
        if dock.isVisible() and not dock.visibleRegion().isEmpty()
    ]
    return [
        f"{first} と {second}"
        for index, (first, a) in enumerate(areas)
        for second, b in areas[index + 1 :]
        if a.intersects(b)
    ]


@pytest.mark.parametrize("screen", sorted(SCREENS))
def test_the_editor_fits_a_small_laptop_screen(window: MainWindow, screen: str) -> None:
    """窓の最小の幅が画面に収まり、頼んだ大きさのまま崩れない

    最小の幅が画面より広いと、窓は画面からはみ出し、右の設定パネルが画面の外へ出る
    """
    size = SCREENS[screen]
    assert window.minimumSizeHint().width() <= size.width()
    assert window.minimumSizeHint().height() <= size.height()
    window.resize(size)
    _settle()
    assert window.size() == size
    assert _regions_overlap(window) == []
    _check_panels(window)


#: 書体の違いで窓の最小の高さが伸びる分の余裕（画素） GitHub Actions の Windows では手元より
#: 84 画素高く出て（562 → 646）、1280x720 の画面の中身（640）を超えた
FONT_HEADROOM = 100


def test_the_minimum_height_leaves_room_for_taller_fonts(window: MainWindow) -> None:
    """窓の最小の高さは、1280x720 の画面の中身より、書体の違いの分だけ余裕を持って低い

    手元でぎりぎり収まるだけだと、行の高さが高い書体の機械（CI・別の既定の書体）で窓が
    画面から下へはみ出し、ステータスバーとタイムラインの下が見えなくなる 高さを決めて
    いたのは、タイムラインの最小（160）と AI のパネルの会話・入力の欄の最小（Qt の既定）
    """
    assert window.minimumSizeHint().height() <= SCREENS["1280x720"].height() - FONT_HEADROOM


@pytest.fixture
def ai_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """AI の部品が入っていないことにする CI の機械と同じ 窓を作る前に当てる

    入っていない間は AI パネルの導入の欄が開いたままで、窓の最小の高さに足される
    手元の開発の環境は入っているので、当てないと CI でしか落ちない
    """
    from sashimono.ai import AI_PACK
    from sashimono.ai.environment import REQUIRED_PACKAGES
    from sashimono.runtime import PackageStatus, PackStatus
    from sashimono.ui.setup import SetupSection

    status = PackStatus(pack=AI_PACK, packages=(PackageStatus(REQUIRED_PACKAGES[0], None),))
    monkeypatch.setattr(SetupSection, "status", property(lambda _self: status))


def test_the_minimum_height_leaves_room_without_the_ai_parts(
    ai_missing: None, window: MainWindow
) -> None:
    """AI の部品が入っていなくても、窓の最小の高さが書体の余白を残す

    導入の欄を枠と見出しで囲んだとき（#250）に、説明の行とボタンの全部が最小の高さへ
    足され、CI（部品の無い機械）で 556 画素になった 欄は巻物に入れて縮むようにした
    """
    del ai_missing
    assert window.minimumSizeHint().height() <= SCREENS["1280x720"].height() - FONT_HEADROOM
    narrowest = QSize(window.minimumSizeHint().width(), SCREENS["1280x720"].height())
    window.resize(narrowest)
    _dock(window, "chat").raise_()
    _settle()
    assert _regions_overlap(window) == []
    _check_panels(window)


def test_a_question_does_not_crush_the_input(window: MainWindow) -> None:
    """AI の質問の箱（#296）を出しても、1280x720 の画面で入力欄と会話の欄が潰れない

    選択肢を上限の 4 つにし、名前と説明も上限の長さにする 箱をそのまま足すと、説明の
    折り返しで 10 行を超え、窓の最小の高さが画面を超えるか、入力欄が 1 行より低くなって
    答えを書けなくなる 箱は巻物にして 3 行まで縮む
    """
    from sashimono.ai.bridge import Question
    from sashimono.ai.operations import (
        CHOICES_RANGE,
        DESCRIPTION_LIMIT,
        LABEL_LIMIT,
        QUESTION_LIMIT,
        question_spec,
    )
    from sashimono.ui.chat import ChatPanel

    chat = window.findChild(ChatPanel)
    assert chat is not None
    spec = question_spec(
        {
            "question": "問" * QUESTION_LIMIT,
            "choices": [
                {
                    "label": f"{n}" + "名" * (LABEL_LIMIT - 1),
                    "description": "説" * DESCRIPTION_LIMIT,
                }
                for n in range(CHOICES_RANGE[1])
            ],
            "multiple": True,
        }
    )
    chat._show_question(Question(spec))
    _settle()
    assert window.minimumSizeHint().height() <= SCREENS["1280x720"].height() - FONT_HEADROOM
    narrowest = QSize(window.minimumSizeHint().width(), SCREENS["1280x720"].height())
    window.resize(narrowest)
    _dock(window, "chat").raise_()
    _settle()
    assert window.width() == narrowest.width()
    assert chat._question_box.isVisible()
    for area in (chat._input, chat._view, chat._question_box):
        assert area.height() >= area.minimumHeight(), type(area).__name__
    # 入力欄は少なくとも 1 行が見える 潰れると、選択肢に無い答えを書けない
    assert chat._input.height() >= chat._input.fontMetrics().lineSpacing()
    assert _regions_overlap(window) == []
    _check_panels(window)


@pytest.mark.parametrize("logged_in", [True, False])
@pytest.mark.parametrize("boxes", [False, True])
def test_the_wrapped_model_row_counts_in_the_minimum(
    qt_application: QApplication, monkeypatch: pytest.MonkeyPatch, logged_in: bool, boxes: bool
) -> None:
    """AI のパネルを最小の高さまで縮めても、折り返した部品の下が重ならない

    並び（FlowLayout）と文を折り返す箱は、狭いと行が増えるのに、最小の高さは 1 行で
    数えていた パネルが最小まで縮められると、増えた行の分だけ下の部品が重なって
    読めなくなる（質問の箱を足して最小の高さが窓を決めるようになり、表に出た）
    ログインの案内は Claude のログインが済んでいない機械（CI）でだけ出る 機械に任せると
    手元では見えず CI でだけ重なったので、ログインの有無と承認・部品の更新の箱を決めて並べる
    """
    from sashimono.ai import AI_PACK
    from sashimono.ai.bridge import Approval
    from sashimono.ai.session import OutdatedClaudeCode
    from sashimono.runtime import PackageStatus, PackStatus
    from sashimono.ui.chat import ChatPanel
    from sashimono.ui.chat import panel as panel_module
    from sashimono.ui.setup import SetupSection
    from tests.ai.conftest import FakeHost

    del qt_application
    status = PackStatus(pack=AI_PACK, packages=(PackageStatus("claude-agent-sdk", "0.2.158"),))
    monkeypatch.setattr(SetupSection, "status", property(lambda _self: status))
    monkeypatch.setattr(panel_module, "credentials_found", lambda: logged_in)
    panel = ChatPanel(FakeHost(Project.create()))
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    try:
        assert panel._login_box.isHidden() is logged_in
        if boxes:
            summary = "クリップを分割\n" + "clip_id=0123456789abcdef, frame=30 " * 3
            panel._bridge._approvals.put(Approval(tool="split_clip", summary=summary, arguments={}))
            panel._poll()
            panel._show_outdated(OutdatedClaudeCode("2.1.259", "2.1.280"))
            assert not panel._approval_box.isHidden()
            assert not panel._update_box.isHidden()
        panel.show()
        # 並びが 1 行に収まらない幅 モデルの組と深さの組が別の行へ落ちる
        width = panel.minimumSizeHint().width()
        panel.resize(width, 800)
        _settle()
        assert panel._choices.height() > panel._choices.minimumSizeHint().height()
        panel.resize(width, panel.minimumSizeHint().height())
        _settle()
        assert panel.height() == panel.minimumSizeHint().height()
        assert _overlaps(panel) == []
    finally:
        panel.close_session()
        panel.close()
        panel.deleteLater()


@pytest.mark.parametrize("name", ["subtitles", "chat", "media", "inspector"])
def test_every_panel_works_at_the_narrowest_window(window: MainWindow, name: str) -> None:
    """窓をいちばん狭くしても、どのパネルを前に出しても部品が重ならず欠けない

    字幕と AI のパネルは、メディアと設定パネルに重ねたタブの裏にある 前に出したときに
    ボタンの列が折り返さずにはみ出すと、パネルの幅が足りていても押せない所ができる
    """
    narrowest = QSize(window.minimumSizeHint().width(), SCREENS["1280x720"].height())
    window.resize(narrowest)
    _dock(window, name).raise_()
    _settle()
    assert window.width() == narrowest.width()
    assert _regions_overlap(window) == []
    _check_panels(window)


def test_the_transport_hides_labels_before_cutting_them(qt_application: QApplication) -> None:
    """プレビューの下の帯を狭めると、全体の長さと「再生品質」の名前を丸ごと隠す

    縮めて残すと時刻の数字が途中で欠ける 再生の操作・今の位置・画質の欄は隠さない
    帯は置き方の無い入れ物に入れて、幅を直に決める（窓の置き方に戻されないように）
    """
    del qt_application
    holder = QWidget()
    holder.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    bar = TransportBar(FrameRate(30), holder)
    bar.set_duration(30 * 60 * 61)
    holder.resize(2000, 100)
    holder.show()
    everything = sorted(["00:00:00:00", "/", "01:01:00:00", "再生品質"])
    try:
        bar.resize(1500, bar.sizeHint().height())
        _settle()
        assert sorted(_shown_texts(bar)) == everything
        full = bar.sizeHint().width()

        bar.resize(bar.minimumSizeHint().width(), bar.height())
        _settle()
        assert _shown_texts(bar) == ["00:00:00:00"]
        assert _squeezed(bar) == []
        assert _overlaps(bar) == []

        # ちょうど全部が入る幅まで戻せば全部出す 隠したまま戻らないと、狭めた後は
        # 窓を広げても全体の長さが出ない
        bar.resize(full, bar.height())
        _settle()
        assert sorted(_shown_texts(bar)) == everything
        assert _overlaps(bar) == []
    finally:
        holder.close()
        shiboken6.delete(holder)


def test_the_transport_minimum_matches_its_layout_with_labels_hidden(
    qt_application: QApplication,
) -> None:
    """帯が返す最小の幅は、隠せる物を隠したときの置き方の最小の幅とちょうど同じ

    少なく返すと、その幅まで縮められたときに隠し切っても入らず、部品や時刻が欠ける
    多く返すと、窓の最小の幅が要らない分だけ広がる 横の箱は隣どうしの間にだけ間隔を
    入れるが、隠せる物はどれも先頭ではないので、隠すと 1 つにつき間隔も 1 つ消える
    """
    del qt_application
    holder = QWidget()
    holder.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    bar = TransportBar(FrameRate(30), holder)
    holder.resize(2000, 100)
    holder.show()
    try:
        bar.resize(1500, bar.sizeHint().height())
        _settle()
        assert all(w.isVisible() for group in bar._optional for w in group)
        claimed = bar.minimumSizeHint().width()
        for group in bar._optional:
            for widget in group:
                widget.hide()
        layout = bar.layout()
        assert layout is not None
        layout.invalidate()
        assert claimed == layout.totalMinimumSize().width()
    finally:
        holder.close()
        shiboken6.delete(holder)


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="macOS の釦は焦点の縁の分だけ枠が外へ広く、枠どうしが重なって並ぶのが OS の決まり",
)
def test_a_flow_never_gets_narrower_than_its_widest_item(qt_application: QApplication) -> None:
    """折り返す置き方を持つ部品は、いちばん広い部品の最小の幅より狭くならない

    狭くなると、その部品は最小の幅のまま置かれて親の外へはみ出す（切ると文字が欠ける）
    置き方が最小の幅を返し、親の最小の幅になることで防いでいる
    """
    del qt_application
    panel = QWidget()
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    wide = QPushButton("とても長い名前のボタンでも欠けずに入ること", panel)
    flow = FlowLayout(panel)
    for widget in (QPushButton("短い", panel), wide, QPushButton("ふつう", panel)):
        flow.addWidget(widget)
    try:
        panel.show()
        panel.resize(10, 400)
        _settle()
        assert panel.minimumSizeHint().width() >= wide.minimumSizeHint().width()
        assert panel.width() >= wide.minimumSizeHint().width()
        assert panel.rect().contains(wide.geometry())
        assert _overlaps(panel) == []
    finally:
        panel.close()
        shiboken6.delete(panel)


def test_a_long_effect_name_does_not_widen_the_panel(qt_application: QApplication) -> None:
    """配布スクリプトの長い名前でも、設定パネルの最小の幅は変わらず、名前の方を「…」で省く

    名前をそのまま出すと、その幅がパネルの最小の幅になり、長い名前のスクリプトを選んだ
    だけで窓が画面からはみ出す 省いた名前は指せば全部を読める
    """
    del qt_application
    effect = registry.require("blur").create()
    long_name = "とても長い名前の配布スクリプトのアニメーション効果 改訂版" * 3
    longer = _Section(long_name * 2, effect=effect, clip_id=ClipId("clip"), index=0)
    long = _Section(long_name, effect=effect, clip_id=ClipId("clip"), index=0)
    holder = QWidget()
    holder.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    try:
        long.setParent(holder)
        holder.resize(2000, 200)
        holder.show()
        # 名前の長さが倍になっても、最小の幅は変わらない
        assert long.minimumSizeHint().width() == longer.minimumSizeHint().width()
        long.resize(long.minimumSizeHint().width(), long.sizeHint().height())
        _settle()
        title = next(label for label in long.findChildren(ElidedLabel))
        assert title.text().endswith("…")
        assert title.toolTip() == long_name
        remove = next(b for b in long.findChildren(QToolButton) if b.text() == "✕")
        assert long.rect().contains(
            QRect(remove.mapTo(long, remove.rect().topLeft()), remove.size())
        )
        assert _overlaps(long) == []
    finally:
        holder.close()
        shiboken6.delete(holder)
        shiboken6.delete(longer)


@pytest.mark.parametrize(
    ("available", "expected"),
    [
        (QSize(1920, 1032), DEFAULT_SIZE),
        (QSize(1366, 720), QSize(1350, 680)),
        (QSize(1280, 672), QSize(1264, 632)),
    ],
)
def test_the_first_window_fits_the_screen(available: QSize, expected: QSize) -> None:
    """初めて開いた窓が画面からはみ出さない 前は画面の広さによらず 1440x900 で開いた"""
    assert initial_size(available) == expected
