"""ZIP の中身を読むときに ``zipfile`` が投げうる、ファイルの側の事情による失敗

YMM4 のテンプレート（``.ymmt``）と持ち出し用パッケージ（``.smex``）の 2 か所が ZIP を読む
受ける物の一覧を所ごとに持つと、片方だけ足し忘れたときに、壊れたファイル 1 つで
棚の走査や展開の窓が素の例外で落ちる（#515 で持ち出し用パッケージに足りなかった）
"""

from __future__ import annotations

import importlib
import lzma
import zipfile
import zlib

__all__ = ["ARCHIVE_ERRORS"]


def _zstd_errors() -> tuple[type[Exception], ...]:
    """Zstandard の展開の失敗 Python 3.14 から ZIP の中身に使える

    3.14 より前には無いので名前で引く 3.12 や 3.13 では、Zstandard の中身は
    ``zipfile`` が「対応していない圧縮方式」（``NotImplementedError``）として断る
    """
    try:
        module = importlib.import_module("compression.zstd")
    except ImportError:
        return ()
    error = getattr(module, "ZstdError", None)
    return (error,) if isinstance(error, type) and issubclass(error, Exception) else ()


#: ZIP の中身を取り出すときに ``zipfile`` が投げうる物のうち、``OSError`` でない物
#: どれもファイルの側の事情で、受ける側で「読めない」に変えないと素の例外が漏れる
#: （``zipfile`` の実装を読んで拾い、#515 で細工した ZIP を読ませて確かめた）
#:
#: * ``BadZipFile`` — 目録や見出しが壊れている・CRC が合わない
#: * ``RuntimeError`` — 暗号化されていてパスワードが要る・展開に要るモジュールが無い
#: * ``NotImplementedError`` — 対応していない圧縮方式・強い暗号化・ZIP の版が新しすぎる
#: * ``EOFError`` — 中身が途中で切れている
#: * ``ValueError`` — UTF-8 の印の付いた名前が UTF-8 として読めない（開くとき） 手元の写し
#:   （``BytesIO``）から読むなら、壊れた見出しの場所で負の場所へ移ろうとしたときも来る
#:   （ファイルからなら ``OSError``） どちらも #515 で壊した ZIP を読ませて見つけた
#: * ``zlib.error`` ``lzma.LZMAError`` と Zstandard の失敗 — 圧縮された中身が壊れている
#:   （bz2 の失敗は ``OSError`` で来る）
#:
#: ``NotImplementedError`` は ``RuntimeError`` の仲間だが、分けて書いておく
#: 暗号化と未知の圧縮方式のどちらを受けるつもりかが、並びから読めるように
ARCHIVE_ERRORS: tuple[type[Exception], ...] = (
    zipfile.BadZipFile,
    RuntimeError,
    NotImplementedError,
    EOFError,
    ValueError,
    zlib.error,
    lzma.LZMAError,
    *_zstd_errors(),
)
