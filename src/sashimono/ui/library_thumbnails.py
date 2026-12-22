"""プリセットとエイリアスの見本の絵を覚えて配る係（#277）

作り置きと後から埋める

* **作り置き** 描いた絵はキャッシュの置き場（``looks``）へ PNG で置く 鍵は中身の指紋
  （:func:`~sashimono.core.io.library.look_fingerprint`）と描き方と本体の版 名前や分類を
  変えても作り直さず、中身が変われば鍵が変わって作り直す 本体を上げたら描き方が
  変わっているかもしれないので、版も鍵に入れる
* **後から埋める** 一覧を開いたときは、覚えている絵だけを出してすぐ開く 足りない物は
  見えている物だけを走り係（:class:`~sashimono.engine.render.look_preview.LookWorker`）へ
  頼み、描けたものから :attr:`LookThumbnails.ready` で知らせる

壊れた絵は掴まない 読めない・大きさの違う PNG は消して描き直す
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from collections import OrderedDict
from pathlib import Path

import numpy as np
from PySide6.QtCore import QBuffer, QIODevice, QObject, QSize, Qt, Signal
from PySide6.QtGui import QImage

from sashimono import __version__
from sashimono.core.io.aliases import Alias
from sashimono.core.io.atomic import write_atomic, write_atomic_bytes
from sashimono.core.io.library import look_fingerprint
from sashimono.core.io.presets import Preset
from sashimono.effects.scenery import PREVIEW_RAIN_PASSES
from sashimono.engine.cache.store import default_cache_root
from sashimono.engine.render.look_preview import (
    LookFailure,
    LookPicture,
    LookWorker,
    SampleSource,
)

__all__ = [
    "THUMBNAILS_FULL",
    "THUMBNAILS_OFF",
    "THUMBNAILS_SIMPLE",
    "THUMBNAIL_MODES",
    "THUMBNAIL_SIZE",
    "LookThumbnails",
    "Thumbnail",
]

#: 見本の描き方 :attr:`~sashimono.ui.workspace.Preferences.library_thumbnails` の値
#: エフェクトも描く（GPU）
THUMBNAILS_FULL = "full"
#: 文字と図形だけ（CPU） エフェクトは出ない
THUMBNAILS_SIMPLE = "simple"
#: 出さない（名前だけの一覧）
THUMBNAILS_OFF = "off"
THUMBNAIL_MODES = (THUMBNAILS_FULL, THUMBNAILS_SIMPLE, THUMBNAILS_OFF)

#: 置いておく絵の大きさ（画素） 一覧では 128x72 で見せ、画面の倍率 2 でもぼやけない
THUMBNAIL_SIZE = QSize(256, 144)
#: 置き場の名前空間
NAMESPACE = "looks"
#: 絵の置き方の版 置き方（大きさ・切り出し・地）を変えたら上げる 上げないと前の絵が残る
_FORMAT = 1
#: 置き場に残す枚数の上限 超えたら古く使った物から消す 消した物のプリセットの絵が
#: 残り続けて置き場が膨らむのを止める 1 枚 30KB ほどなので上限でも 60MB ほど
_DISK_LIMIT = 2000
#: 上限を超えたときに残す枚数 1 枚超えるたびに 1 枚ずつ消すと、毎回置き場を数え直す
_DISK_KEEP = 1500
#: 覚えておく絵の数 1 枚 147KB（256x144 の RGBA） 300 枚で 44MB
_MEMORY_LIMIT = 300
#: 見えた物がなかったことを PNG に書いておく印
_EMPTY_KEY = "sashimono-empty"

#: 読めなかった配布物の印のファイル 中身は理由 同じ中身のまま開くたびに読み直さない
_FAILED_SUFFIX = ".failed"

Item = Preset | Alias | SampleSource


class Thumbnail:
    """配る 1 枚 ``image`` は ``None`` なら描けなかった（``error`` に理由）

    ``failed`` は中身が変わるまで何度やっても描けない物（読めない配布物） 見る側は失敗の
    印の絵を出す
    """

    __slots__ = ("empty", "error", "failed", "image", "simple")

    def __init__(
        self,
        image: QImage | None,
        *,
        simple: bool = False,
        empty: bool = False,
        error: str = "",
        failed: bool = False,
    ) -> None:
        self.image = image
        self.simple = simple
        self.empty = empty
        self.error = error
        self.failed = failed


class LookThumbnails(QObject):
    """見本の絵の置き場と走り係をまとめる 一覧の窓が閉じたら :meth:`release` で走り係を止める"""

    #: 鍵の絵ができた（描けなかったときも知らせる 待ちの印を外すため）
    ready = Signal(str)

    def __init__(
        self,
        root: Path | None = None,
        *,
        mode: str = THUMBNAILS_FULL,
        light_rain: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._root = root
        self._mode = mode
        #: 雨を軽く描く（タイムラインと同じ設定「プレビューでは雨を軽く描く」）
        self._light_rain = light_rain
        self._memory: OrderedDict[str, Thumbnail] = OrderedDict()
        #: 頼んで描いている途中の鍵と、頼んだときに簡易の描き方だったか
        self._pending: dict[str, bool] = {}
        self._worker: LookWorker | None = None
        #: GPU のコンテキストを作れなかった このプロセスの間は簡易の描き方にする
        self._gpu_unavailable = False
        self._pruned = False
        #: 止めの合図を入れたが、まだ描きかけの 1 枚を描いている走り係
        #: 走っている QThread を捨てると落ちるので、走り終えるまで持っておく
        self._retired: set[LookWorker] = set()
        #: 手放した走り係が走り終えるまで預かる頼み（鍵, 描く物）
        #: 待たずに次の走り係を立てると、設定を変えるたびに GPU のコンテキストと描画係が
        #: 1 組ずつ増え、同じ棚が描く係を幾つも抱える 走っている係は 1 つに保つ
        self._queued: list[tuple[str, Item]] = []

    # --- 外から ---

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode == self._mode:
            return
        # 描き方が変わると鍵も変わる 走り係も作り直す（GPU を使うかが変わる）
        self._retire_worker()
        self._mode = mode

    @property
    def light_rain(self) -> bool:
        return self._light_rain

    def set_light_rain(self, light: bool) -> None:
        if light == self._light_rain:
            return
        # 描く回数の上限は走り係の描画係が持つ 作り直さないと前の重さのまま描く
        # 描きかけの 1 枚は待たない 重い雨の見本だと、設定を決めた後に画面が止まる
        self._retire_worker()
        self._light_rain = light

    @property
    def simple(self) -> bool:
        """エフェクトを描かない描き方か 一覧の窓が「エフェクトは出ていない」と書くのに使う"""
        return self._mode == THUMBNAILS_SIMPLE or self._gpu_unavailable

    @property
    def enabled(self) -> bool:
        return self._mode != THUMBNAILS_OFF

    def key_for(self, item: Item) -> str:
        drawing = "cpu" if self.simple else "gpu"
        if not self.simple and self._light_rain:
            # 軽く描いた雨の絵を、設定を切った後（書き出しと同じ雨）の見本に使い回さない
            drawing = "gpu-light-rain"
        fingerprint = item.fingerprint if isinstance(item, SampleSource) else look_fingerprint(item)
        text = f"{_FORMAT}|{__version__}|{drawing}|{fingerprint}"
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

    def cached(self, item: Item) -> Thumbnail | None:
        """覚えている絵 無ければ ``None``（描かない 描くのは :meth:`request`）"""
        if not self.enabled:
            return None
        key = self.key_for(item)
        found = self._memory.get(key)
        if found is not None:
            self._memory.move_to_end(key)
            return found
        loaded = self._load(key)
        if loaded is not None:
            self._remember(key, loaded)
        return loaded

    def thumbnail(self, key: str) -> Thumbnail | None:
        """:attr:`ready` で知らせた鍵の絵 描き方が途中で変わっても、頼んだ鍵で引ける"""
        return self._memory.get(key)

    def request(self, item: Item) -> str | None:
        """描くよう頼む 覚えている・頼んである物は頼まない 頼んだ鍵を返す"""
        if not self.enabled:
            return None
        key = self.key_for(item)
        if key in self._pending or self.cached(item) is not None:
            return key
        self._pending[key] = self.simple
        if self._retired:
            self._queued.append((key, item))
            return key
        self._ensure_worker().submit(key, item)
        return key

    def release(self) -> None:
        """走り係を止める 頼んだまま描いていない物は捨てる（次に開いたときに頼み直す）

        一覧の窓を閉じても止めない コンテキストと描画係を作り直すと、開くたびに
        0.7 秒ほど待つことになる 止めるのは描き方を変えたときとアプリを閉じるとき
        """
        worker = self._worker
        self._worker = None
        self._pending.clear()
        self._queued.clear()
        if worker is not None:
            worker.drawn.disconnect(self._on_drawn)
            worker.gpu_failed.disconnect(self._on_gpu_failed)
            worker.stop()
            worker.deleteLater()
        # 設定を変えて止めた走り係も、閉じるときは走り終えるのを待つ 待たずにプロセスを
        # 閉じると、スレッドごと壊れて落ちる
        for retired in list(self._retired):
            retired.wait()
            self._forget_retired(retired)

    def _retire_worker(self) -> None:
        """走り係に止めの合図だけ入れて手放す 描きかけの 1 枚が終わるのを待たない

        描きかけの物は鍵が前の描き方の物なので、届いても使わない（知らせの線を先に切る）
        """
        worker = self._worker
        self._worker = None
        self._pending.clear()
        # 預かっていた頼みの鍵は前の描き方の物 次に見えたときに今の鍵で頼み直される
        self._queued.clear()
        if worker is None:
            return
        worker.drawn.disconnect(self._on_drawn)
        worker.gpu_failed.disconnect(self._on_gpu_failed)
        self._retired.add(worker)
        # 走り係のスレッドから知らされるので、この係のいる画面のスレッドへ回して受ける
        worker.finished.connect(self._on_retired_finished, Qt.ConnectionType.QueuedConnection)
        worker.stop(wait=False)

    def _on_retired_finished(self) -> None:
        worker = self.sender()
        if isinstance(worker, LookWorker):
            # finished は run を抜ける所で出る スレッドが閉じ切るまでの短い間だけ待つ
            worker.wait()
            self._forget_retired(worker)
            if not self._retired and self._queued:
                # 前の係が走り終えたので、預かった頼みを次の係へ渡す
                queued, self._queued = self._queued, []
                successor = self._ensure_worker()
                for key, item in queued:
                    if key in self._pending:
                        successor.submit(key, item)

    def _forget_retired(self, worker: LookWorker) -> None:
        if worker not in self._retired:
            return
        self._retired.discard(worker)
        worker.release_context()
        worker.deleteLater()

    # --- 中の手順 ---

    def _ensure_worker(self) -> LookWorker:
        if self._worker is not None:
            return self._worker
        worker: LookWorker | None = None
        if not self.simple:
            from sashimono.engine.gpu import GLContextError

            try:
                worker = LookWorker(
                    gpu=True, rain_passes=PREVIEW_RAIN_PASSES if self._light_rain else None
                )
            except GLContextError:
                # サーフェスも作れない機械 簡易の描き方に切り替え、一覧の窓はその旨を書く
                self._gpu_unavailable = True
        if worker is None:
            worker = LookWorker(gpu=False)
        worker.drawn.connect(self._on_drawn)
        worker.gpu_failed.connect(self._on_gpu_failed)
        worker.start()
        self._worker = worker
        return worker

    def _on_gpu_failed(self, _reason: str) -> None:
        # 以後の鍵は簡易の描き方の物になる 走り係も簡易の描き方で描き続ける
        self._gpu_unavailable = True

    def _on_drawn(self, key: str, result: object) -> None:
        if key not in self._pending:
            # 止めた後に届いた物 頼み直したときに描き直すので捨てる
            return
        asked_simple = self._pending.pop(key)
        if isinstance(result, LookPicture):
            thumbnail = Thumbnail(
                _to_thumbnail(result.image), simple=result.simple, empty=result.empty
            )
            # 覚えるのを先にする 置き場に書けなくても、この起動の間は見本が出る
            self._remember(key, thumbnail)
            assert thumbnail.image is not None
            if result.simple == asked_simple:
                # GPU で頼んだのに簡易で描いた物（GPU が使えなかった）は置き場へ書かない
                # 書くと、GPU の使える機械へ移ったときに、エフェクトの無い絵を掴み続ける
                self._save(key, thumbnail.image, empty=result.empty)
        elif isinstance(result, LookFailure):
            self._remember(key, Thumbnail(None, error=result.reason, failed=result.lasting))
            if result.lasting:
                # 読めない配布物は、中身が変わるまで読み直さない（鍵は中身の指紋）
                # 覚えないと、棚を開くたびに何百もの壊れたファイルを読み直す
                self._save_failure(key, result.reason)
        self.ready.emit(key)

    def _save_failure(self, key: str, reason: str) -> None:
        path = self._path(key).with_suffix(_FAILED_SUFFIX)
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, reason)

    def _remember(self, key: str, thumbnail: Thumbnail) -> None:
        self._memory[key] = thumbnail
        self._memory.move_to_end(key)
        while len(self._memory) > _MEMORY_LIMIT:
            self._memory.popitem(last=False)

    def _path(self, key: str) -> Path:
        root = self._root if self._root is not None else default_cache_root()
        return root / NAMESPACE / key[:2] / f"{key}.png"

    def _load(self, key: str) -> Thumbnail | None:
        path = self._path(key)
        if not path.is_file():
            failure = path.with_suffix(_FAILED_SUFFIX)
            try:
                reason = failure.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            return Thumbnail(None, error=reason, failed=True)
        image = QImage(str(path))
        if image.isNull() or image.size() != THUMBNAIL_SIZE:
            # 壊れた絵（書きかけ・別の版の大きさ）は掴まずに描き直す
            path.unlink(missing_ok=True)
            return None
        # 使った時刻を付け直す 上限を超えて消すときに、よく使う物を残す
        with contextlib.suppress(OSError):
            os.utime(path)
        # 鍵は描き方ごとに違うので、いまの描き方の鍵で見つかった物はいまの描き方で描いた物
        return Thumbnail(image, simple=self.simple, empty=image.text(_EMPTY_KEY) == "1")

    def _save(self, key: str, image: QImage, *, empty: bool) -> None:
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if empty:
                image.setText(_EMPTY_KEY, "1")
            # 絵は手元で PNG のバイト列にしてから、書き手ごとの仮の名前で書いて置き換える
            # （#310 の決まり） 決まった名前の仮のファイルだと、2 つの窓が同じ絵を同時に描いた
            # ときに相手の書きかけを上書きし、壊れた絵を置く
            data = _png_bytes(image)
            if data is None:
                return
            write_atomic_bytes(path, data)
        except OSError:
            # 置き場に書けなくても見本は出す（次に開いたときに描き直すだけ）
            return
        self._prune(path.parent.parent)

    def _prune(self, folder: Path) -> None:
        """置き場が上限を超えたら、古く使った物から消す 1 回の起動で 1 度だけ数える"""
        if self._pruned:
            return
        self._pruned = True
        try:
            # 失敗の印も数える 棚から消えた配布物の印が残り続けないように
            files = [path for path in folder.rglob("*") if path.is_file()]
            if len(files) <= _DISK_LIMIT:
                return
            files.sort(key=lambda path: path.stat().st_mtime)
            for path in files[: len(files) - _DISK_KEEP]:
                path.unlink(missing_ok=True)
        except OSError:
            return


def _png_bytes(image: QImage) -> bytes | None:
    """``image`` を PNG のバイト列にする 書けなければ ``None``"""
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    # 形式は文字で渡す 型の定義はバイト列だが、PySide6 はバイト列だと引数の形が違うと断る
    if not image.save(buffer, "PNG"):  # type: ignore[call-overload]
        return None
    return bytes(buffer.data().data())


def _to_thumbnail(image: np.ndarray) -> QImage:
    """描いた RGBA を置いておく大きさの画像へ 切り出しは 16:9 なので縦横の割合は変わらない"""
    height, width = image.shape[:2]
    data = np.ascontiguousarray(image)
    source = QImage(data.data, width, height, width * 4, QImage.Format.Format_RGBA8888)
    # 縮める前に事前乗算へ直す ストレートのまま混ぜると、透明な所の色（黒）が縁へにじみ、
    # 明るい地で文字の周りに黒い輪が出る
    premultiplied = source.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    return premultiplied.scaled(
        THUMBNAIL_SIZE,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    ).copy()
