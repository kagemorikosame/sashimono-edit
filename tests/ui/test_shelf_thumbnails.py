"""テンプレートの棚の一覧の見本（#277 利用者の決定で棚にも出す）

プリセット・エイリアスと同じ見本の係（作り置き・見えている物から・GPU の無い機械の扱い）を
使い回す 鍵は配布物の中身の指紋 読めない配布物は失敗の印を出し、読めなかった事実を
覚えて開くたびに読み直さない
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QTreeWidgetItem

from sashimono.compat.catalog import TemplateCatalog, TemplateEntry
from sashimono.ui.library_thumbnails import THUMBNAILS_SIMPLE, LookThumbnails
from sashimono.ui.library_view import LibraryOptions
from sashimono.ui.preferences_dialog import PreferencesDialog
from sashimono.ui.shelf_looks import shelf_look
from sashimono.ui.template_dialog import TemplateDialog
from sashimono.ui.workspace import Preferences, PreferenceStore
from tests.compat.test_ymm4 import template as ymm4_template
from tests.compat.test_ymm4 import text_item, write_ymmt


def _alias(text: str) -> str:
    return "\n".join(
        [
            "[Object]",
            "frame=0,89",
            "[Object.0]",
            "effect.name=テキスト",
            "サイズ=80",
            f"テキスト={text}",
            "",
        ]
    )


def _shelf(root: Path, count: int = 1) -> Path:
    """AviUtl のエイリアス ``count`` 本と、YMM4 の 1 本入りと、壊れた YMM4 を置いた棚"""
    (root / "字幕").mkdir(parents=True)
    for number in range(count):
        (root / "字幕" / f"見出し{number:03}.object").write_text(_alias(f"見出し{number}"), "utf-8")
    write_ymmt(root / "束.ymmt", ymm4_template("テロップ", text_item()))
    (root / "壊れ.ymmt").write_bytes(b"not a zip")
    return root


def _wait(condition: Callable[[], bool], seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)


def _entry(root: Path, name: str) -> TemplateEntry:
    catalog = TemplateCatalog()
    catalog.scan((root,))
    found = catalog.find(name)
    assert found is not None
    return found


def _nodes(dialog: TemplateDialog) -> dict[str, QTreeWidgetItem]:
    return {node.text(0): node for node in dialog._leaves()}


@pytest.fixture
def thumbnails(tmp_path: Path) -> Iterator[LookThumbnails]:
    created = LookThumbnails(tmp_path / "cache", mode=THUMBNAILS_SIMPLE)
    yield created
    created.release()


def _dialog(root: Path, thumbnails: LookThumbnails, *, shelf: bool = True) -> TemplateDialog:
    options = LibraryOptions(thumbnails=thumbnails.mode, shelf=shelf)
    dialog = TemplateDialog(
        TemplateCatalog(), roots=(root,), thumbnails=thumbnails, options=options
    )
    dialog.show()
    QApplication.processEvents()
    return dialog


class TestFingerprint:
    def test_the_key_follows_the_content_not_the_place_or_time(self, tmp_path: Path) -> None:
        # 置き場や時刻で鍵が変わると、写しただけで数百本を描き直して棚が重くなる
        # 中身で鍵が変わらないと、型を直した後も古い見本が出る
        root = _shelf(tmp_path / "棚")
        first = shelf_look(_entry(root, "見出し000"))
        # 別の置き場へ写しただけ・時刻だけ変わっただけでは描き直さない
        copied = tmp_path / "写し"
        shutil.copytree(root, copied)
        path = copied / "字幕" / "見出し000.object"
        os.utime(path, (1_000_000_000, 1_000_000_000))
        assert shelf_look(_entry(copied, "見出し000")).fingerprint == first.fingerprint
        # 中身が変われば描き直す
        path.write_text(_alias("別の文字"), "utf-8")
        assert shelf_look(_entry(copied, "見出し000")).fingerprint != first.fingerprint

    def test_templates_in_one_ymm4_file_are_told_apart(self, tmp_path: Path) -> None:
        # 1 つの YMM4 のファイルに入った型が同じ鍵になると、
        # どの型にも同じ見本の絵が出て選び分けられない
        write_ymmt(
            tmp_path / "束.ymmt",
            ymm4_template("一", text_item()),
            ymm4_template("二", text_item()),
        )
        assert shelf_look(_entry(tmp_path, "一")).fingerprint != (
            shelf_look(_entry(tmp_path, "二")).fingerprint
        )


class TestShelf:
    def test_visible_templates_get_a_picture(
        self, tmp_path: Path, thumbnails: LookThumbnails
    ) -> None:
        # 見えている型に絵が付かないと、名前だけで中身を思い出して 1 本ずつ当てて確かめることになる
        root = _shelf(tmp_path / "棚")
        dialog = _dialog(root, thumbnails)
        try:
            look = shelf_look(_entry(root, "見出し000"))
            _wait(lambda: thumbnails.cached(look) is not None)
            found = thumbnails.cached(look)
            assert found is not None and found.image is not None
            ymm4 = shelf_look(_entry(root, "テロップ"))
            _wait(lambda: thumbnails.cached(ymm4) is not None)
            assert thumbnails.cached(ymm4) is not None
            # 今の大きな下絵も残る
            assert dialog._preview is not None
        finally:
            dialog.reject()
            shiboken6.delete(dialog)

    def test_an_unreadable_one_is_marked_and_not_read_again(
        self, tmp_path: Path, thumbnails: LookThumbnails
    ) -> None:
        # 読めない型を覚えないと、開くたびに同じ壊れたファイルを読み直して棚がもたつく
        root = _shelf(tmp_path / "棚")
        broken = shelf_look(_entry(root, "壊れ"))
        key = thumbnails.request(broken)
        assert key is not None
        _wait(lambda: thumbnails.thumbnail(key) is not None)
        found = thumbnails.thumbnail(key)
        assert found is not None and found.failed and found.image is None
        assert found.error

        # 次に開いたとき（新しい係）は、読み直さずに失敗の印を出す
        again = LookThumbnails(tmp_path / "cache", mode=THUMBNAILS_SIMPLE)
        try:
            remembered = again.cached(broken)
            assert remembered is not None and remembered.failed
            assert again._worker is None
        finally:
            again.release()

    def test_the_failure_mark_is_shown_in_the_list(
        self, tmp_path: Path, thumbnails: LookThumbnails
    ) -> None:
        # 一覧に印が出ないと、絵が出ない型が読み込み中なのか壊れているのか分からない
        root = _shelf(tmp_path / "棚")
        dialog = _dialog(root, thumbnails)
        try:
            node = next(n for name, n in _nodes(dialog).items() if name.startswith("壊れ"))
            look = shelf_look(_entry(root, "壊れ"))
            _wait(lambda: thumbnails.cached(look) is not None and bool(node.toolTip(0)))
            QApplication.processEvents()
            assert node.toolTip(0)
        finally:
            dialog.reject()
            shiboken6.delete(dialog)

    def test_only_visible_ones_are_drawn(self, tmp_path: Path, thumbnails: LookThumbnails) -> None:
        # 棚は数百本ある 全部を頼むと、開いてからしばらく描き続けて重くなる
        root = _shelf(tmp_path / "棚", count=200)
        started = time.perf_counter()
        dialog = _dialog(root, thumbnails)
        opened = time.perf_counter() - started
        try:
            # 頼むのは窓が出てから少し後（VISIBLE_DELAY_MS） その間を待つ
            def asked_nodes() -> list[QTreeWidgetItem]:
                role = Qt.ItemDataRole.UserRole + 1
                return [n for n in dialog._leaves() if n.data(0, role) is not None]

            _wait(lambda: bool(asked_nodes()), seconds=10)
            QApplication.processEvents()
            asked = asked_nodes()
            assert 0 < len(asked) < 100
            # 開く速さに見本が響かない（手元で 0.3 秒ほど 遅い CI でも窓が出る目安）
            assert opened < 10
        finally:
            dialog.reject()
            shiboken6.delete(dialog)

    def test_turning_it_off_draws_nothing(self, tmp_path: Path, thumbnails: LookThumbnails) -> None:
        # 切っても描くと、見本を要らないとした人の棚で重さと置き場の書き込みが残る
        root = _shelf(tmp_path / "棚")
        dialog = _dialog(root, thumbnails, shelf=False)
        try:
            QApplication.processEvents()
            assert thumbnails._worker is None
            assert all(node.icon(0).isNull() for node in dialog._leaves())
            assert not (tmp_path / "cache").exists()
        finally:
            dialog.reject()
            shiboken6.delete(dialog)


class TestPreference:
    def test_it_is_on_by_default_and_comes_back(self, tmp_path: Path) -> None:
        # 既定で切れていると知らない人が見本に気付かず、保存されないと切った人が開くたびに描かれる
        assert Preferences().library_options.shelf
        store = PreferenceStore(tmp_path / "preferences.json")
        store.save(Preferences(shelf_thumbnails=False))
        assert store.load().library_options.shelf is False

    def test_the_dialog_offers_it(self) -> None:
        # 設定の画面に欄が無いか値を返さないと、棚の見本を切る手段が無くなる
        dialog = PreferencesDialog(Preferences())
        try:
            assert dialog._shelf_thumbnails.isChecked()
            dialog._shelf_thumbnails.setChecked(False)
            assert dialog.preferences().shelf_thumbnails is False
        finally:
            shiboken6.delete(dialog)

    @pytest.mark.parametrize("light", [True, False])
    def test_the_light_rain_setting_reaches_the_shelf(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, light: bool
    ) -> None:
        # 渡さないと、タイムラインで雨を軽くしていても、棚の雨の見本は書き出しと同じ重さで描く
        from sashimono.effects.scenery import PREVIEW_RAIN_PASSES
        from sashimono.ui import library_thumbnails

        made: list[int | None] = []

        class Worker:
            def __init__(self, *, gpu: bool, rain_passes: int | None = None) -> None:
                made.append(rain_passes)
                self.drawn = self.gpu_failed = self

            def connect(self, _slot: object) -> None:
                pass

            disconnect = connect

            def start(self) -> None:
                pass

            def stop(self) -> None:
                pass

            def deleteLater(self) -> None:  # noqa: N802 - Qt の名前に合わせる
                pass

        monkeypatch.setattr(library_thumbnails, "LookWorker", Worker)
        options = Preferences(light_rain_preview=light).library_options
        assert options.light_rain is light
        thumbs = LookThumbnails(tmp_path / "cache", light_rain=options.light_rain)
        thumbs._ensure_worker()
        thumbs.release()
        assert made == [PREVIEW_RAIN_PASSES if light else None]

    def test_pictures_with_light_rain_are_kept_apart(self, tmp_path: Path) -> None:
        # 鍵が同じだと、設定を切った後も軽く描いた雨の見本が置き場から出続ける
        from sashimono.core.io.presets import Preset
        from sashimono.effects.scenery import RAIN

        item = Preset(name="雨", source=RAIN.create())
        light = LookThumbnails(tmp_path / "cache", light_rain=True)
        full = LookThumbnails(tmp_path / "cache", light_rain=False)
        assert light.key_for(item) != full.key_for(item)

    def test_changing_the_setting_does_not_wait_for_the_picture_being_drawn(
        self, tmp_path: Path
    ) -> None:
        # 待つと、重い雨の見本を描いている間に設定を決めた人が、描き終わるまで画面で待たされる
        # 描いている 1 枚は止めておき、設定を変える呼び出しがその前に戻るかを見る
        import threading

        from sashimono.core.io.presets import Preset
        from sashimono.effects.sources import TEXT
        from tests.waiting import wait_until

        thumbs = LookThumbnails(tmp_path / "cache", mode=THUMBNAILS_SIMPLE)
        started = threading.Event()
        release = threading.Event()
        try:
            # 頼む前に止める線をつなぐ 頼んでからつなぐと、つなぐ前に描き終えて止まらない
            worker = thumbs._ensure_worker()

            def hold(_key: str, _result: object) -> None:
                started.set()
                # 止めるのは 15 秒まで 待つ作りでも試験がそこで戻り、かかった時間で落ちる
                release.wait(15.0)

            worker.drawn.connect(hold, Qt.ConnectionType.DirectConnection)
            thumbs.request(Preset(name="字", source=TEXT.create(text="字")))
            wait_until(started.is_set, "描きかけの 1 枚")
            began = time.monotonic()
            thumbs.set_light_rain(False)
            assert time.monotonic() - began < 5.0
            assert not release.is_set()
        finally:
            release.set()
            thumbs.release()
        assert not thumbs._retired

    def test_the_next_worker_waits_for_the_one_let_go(self, tmp_path: Path) -> None:
        # 前の係が走り終える前に次の係を立てると、設定を変えるたびに GPU の描く係が増える
        # 前の係が描いている間に頼んだ物は、前の係が走り終えてから次の係が描く
        import threading

        from sashimono.core.io.presets import Preset
        from sashimono.effects.sources import TEXT
        from tests.waiting import wait_until

        thumbs = LookThumbnails(tmp_path / "cache", mode=THUMBNAILS_SIMPLE)
        started = threading.Event()
        release = threading.Event()
        try:
            worker = thumbs._ensure_worker()

            def hold(_key: str, _result: object) -> None:
                started.set()
                release.wait(15.0)

            worker.drawn.connect(hold, Qt.ConnectionType.DirectConnection)
            thumbs.request(Preset(name="一", source=TEXT.create(text="一")))
            wait_until(started.is_set, "描きかけの 1 枚")
            thumbs.set_light_rain(False)
            key = thumbs.request(Preset(name="二", source=TEXT.create(text="二")))
            assert key is not None
            assert thumbs._worker is None
            release.set()
            # 前の係の終わりの知らせは画面のスレッドで受けるので、待つ間も画面の仕事を拾う
            wait_until(
                lambda: thumbs.thumbnail(key) is not None,
                "次の係の見本",
                step=QApplication.processEvents,
            )
            assert not thumbs._retired
        finally:
            release.set()
            thumbs.release()


#: 見本を描いて係を手放し、ごみ集めを回して終わる台本 引数は置き場と、棚の置き場（省略可）
_EXIT_SCRIPT = """
import gc
import sys
import time
from pathlib import Path
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
from sashimono.compat.catalog import TemplateCatalog
from sashimono.core.io import Preset
from sashimono.core.model import Effect
from sashimono.effects.sources import TEXT
from sashimono.ui.library_thumbnails import LookThumbnails
from sashimono.ui.shelf_looks import shelf_look
thumbs = LookThumbnails(Path(sys.argv[1]), mode="full")
items = [
    Preset(name=str(n), source=TEXT.create(text=str(n)), effects=(Effect(kind="glow"),))
    for n in range(5)
]
if len(sys.argv) > 2:
    items += [shelf_look(e) for e in TemplateCatalog().scan((Path(sys.argv[2]),))]
keys = [thumbs.request(item) for item in items]
deadline = time.monotonic() + 300
while any(thumbs.thumbnail(k) is None for k in keys) and time.monotonic() < deadline:
    app.processEvents()
    time.sleep(0.01)
thumbs.release()
gc.collect()
print("ok", all(thumbs.thumbnail(k) is not None for k in keys), flush=True)
"""

#: 手元の AviUtl2 のエイリアス（配布物 リポジトリには入れない）
_REAL_ALIASES = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "aviutl2" / "Alias"


@pytest.mark.usefixtures("gpu")
@pytest.mark.parametrize(
    "shelf",
    [
        pytest.param(None, id="プリセットだけ"),
        pytest.param(
            _REAL_ALIASES,
            id="手元の AviUtl2 のエイリアス",
            marks=pytest.mark.skipif(
                not _REAL_ALIASES.is_dir(), reason="AviUtl2 のエイリアスが置かれていない"
            ),
        ),
    ],
)
def test_the_process_ends_cleanly_after_drawing(tmp_path: Path, shelf: Path | None) -> None:
    # 配布物の DLL のモジュールを読んだ Lua を、描画係と一緒に手放すと、ごみ集めの中で
    # アクセス違反で落ちた（AviUtl2 のエイリアスを続けて描いた後）
    script = tmp_path / "exit.py"
    script.write_text(_EXIT_SCRIPT, encoding="utf-8")
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))
    arguments = [sys.executable, str(script), str(tmp_path / "cache")]
    if shelf is not None:
        arguments.append(str(shelf))
    result = subprocess.run(
        arguments,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        timeout=600,
        check=False,
    )
    assert result.stdout.strip() == "ok True", result.stderr[-2000:]
    assert result.returncode == 0


class TestAtomicPictures:
    """見本の絵と読めなかった印も、書き手ごとの仮の名前で書いてから置き換える（#310 の決まり）"""

    def test_pictures_and_marks_use_a_name_per_writer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 書き手ごとの名前でないと、2 つの係が同じ仮の名前へ書いて壊れた絵が棚に出る
        import re

        from sashimono.core.io import atomic

        names: list[str] = []
        real = atomic._replace

        def spy(temporary: Path, path: Path) -> None:
            names.append(temporary.name)
            real(temporary, path)

        monkeypatch.setattr(atomic, "_replace", spy)
        root = _shelf(tmp_path / "棚")
        service = LookThumbnails(tmp_path / "cache", mode=THUMBNAILS_SIMPLE)
        try:
            good = shelf_look(_entry(root, "見出し000"))
            broken = shelf_look(_entry(root, "壊れ"))
            keys = [service.request(good), service.request(broken)]
            _wait(lambda: all(service.thumbnail(k) is not None for k in keys if k))
        finally:
            service.release()
        assert any(re.fullmatch(r".+\.png\.[0-9a-f]{8}\.writing", n) for n in names)
        assert any(re.fullmatch(r".+\.failed\.[0-9a-f]{8}\.writing", n) for n in names)
        assert not list((tmp_path / "cache").rglob("*.writing*"))

    def test_a_failed_write_keeps_the_old_picture(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 置き換えに失敗して前の絵まで消えると、棚の見本が空になり描き直すまで戻らない
        from PySide6.QtGui import QImage

        from sashimono.core.io import atomic
        from sashimono.ui.library_thumbnails import THUMBNAIL_SIZE

        service = LookThumbnails(tmp_path / "cache", mode=THUMBNAILS_SIMPLE)
        try:
            path = service._path("ab" * 16)
            path.parent.mkdir(parents=True)
            path.write_bytes(b"old picture")

            def refuse(_temporary: Path, _path: Path) -> None:
                raise OSError("試験で置き換えを断る")

            monkeypatch.setattr(atomic, "_replace", refuse)
            image = QImage(THUMBNAIL_SIZE, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            service._save("ab" * 16, image, empty=False)
            assert path.read_bytes() == b"old picture"
            assert not list(path.parent.glob("*.writing*"))
        finally:
            service.release()
