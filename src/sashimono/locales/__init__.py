"""本体に入れた言語の表（#570）

``<言語>/*.json`` の形で置く 1 つの言語を画面のまとまりごとの複数のファイル（``settings.json``
``menu.json`` など）に分けてよい 読むときに合わせる（:func:`sashimono.core.i18n.read_pack`）
分けておくのは、画面のまとまりごとに同時に訳を足す人が、同じファイルを奪い合わないため

パッケージの中に置くのは、配る zip を組むときに ``--collect-data`` でまとめて積むため
アプリのフォルダの外に置くと、配布版で見失う
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

__all__ = ["path_to_locales"]


def path_to_locales() -> Path:
    """表の置き場の実際の場所"""
    with resources.as_file(resources.files(__name__)) as found:
        return Path(found)
