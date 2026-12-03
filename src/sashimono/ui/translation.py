"""Qt 標準の文言（確認のボタン・入力欄の右クリック・色やファイルの窓）を画面の言語にする

Sashimono の画面の文言は :mod:`sashimono.core.i18n` の表から引くが、Qt が自分で出す文言
（``QMessageBox`` の Save / Discard / Cancel、``QDialogButtonBox`` の Cancel、
``QInputDialog`` や ``QColorDialog`` の部品、入力欄の右クリックの Undo / Copy など）は
Qt の翻訳を読ませないと英語のまま出る（Issue #27） 表示の言語（#577）を変えたら、
Qt の翻訳もその言語（``qtbase_<言語>``）へそろえる 日本語の画面に英語の Cancel が混ざらず、
英語の画面に日本語の「キャンセル」も混ざらない

翻訳は PySide6 の wheel に ``translations/qtbase_<言語>.qm`` として入っている 配布版では
PyInstaller の PySide6 の差し込みが、使う Qt の部品に付く翻訳（QtCore なら qtbase）を
``_internal/PySide6/translations`` へ積む 積まれなかったときは自己診断
（:mod:`sashimono.selfcheck`）の「Qt の日本語訳」と「言語の表」が落ちるので、
zip を確かめる段で気付ける
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QCoreApplication, QLibraryInfo, QTranslator

from sashimono.core.i18n import SOURCE_LANGUAGE

__all__ = [
    "QT_TRANSLATION",
    "find_qt_translation",
    "install_qt_translation",
    "qt_translation_names",
    "translation_folders",
]

#: 日本語の画面で読む翻訳の名前 ``qt_ja`` は ``qtbase_ja`` などを束ねるだけの目録で、配布版には
#: 積まれない（PyInstaller は部品ごとの翻訳しか拾わない）ので、中身の方を直に読む
QT_TRANSLATION = "qtbase_ja"

#: 入れた翻訳と、その言語 Python 側の参照が切れると翻訳が壊され、文言が英語へ戻る
_installed: list[tuple[str, QTranslator]] = []


def qt_translation_names(language: str) -> list[str]:
    """``language``（``en`` ``pt-BR`` など）で読む翻訳の名前 探す順

    Qt の翻訳の名前は ``qtbase_pt_BR`` のように下線でつなぐ 地域まで合う物が無ければ、
    言語だけの物（``qtbase_pt``）を読む
    """
    parts = language.split("-")
    names = [f"qtbase_{'_'.join(parts[:count])}" for count in range(len(parts), 0, -1)]
    return list(dict.fromkeys(names))


def translation_folders() -> list[Path]:
    """翻訳を探す場所 見つかりやすい順

    1 つ目は Qt 自身が知っている場所 開発環境ではこれで見つかる
    配布版では Qt の置き場の数え方が exe の場所を基にするため外れることがあるので、
    PySide6 の包みの隣（PyInstaller が積む場所）も見る
    """
    import PySide6

    folders = [Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath))]
    package = Path(PySide6.__file__).resolve().parent / "translations"
    if package not in folders:
        folders.append(package)
    return folders


def find_qt_translation(language: str) -> Path | None:
    """``language`` の Qt の翻訳のファイル 見つからなければ ``None``

    入れはしない（自己診断が、今の言語の訳を外さずに積み忘れを見るのに使う）
    """
    for name in qt_translation_names(language):
        for folder in translation_folders():
            path = folder / f"{name}.qm"
            if path.is_file():
                return path
    return None


def install_qt_translation(
    application: QCoreApplication, language: str = SOURCE_LANGUAGE
) -> Path | None:
    """``language`` の Qt 標準の文言の訳を読む 読めた翻訳の場所、見つからなければ ``None``

    見つからなくても起動は止めない 英語の文言が混ざるだけで、使えなくはならない
    同じ言語で 2 回呼んでも重ねて入れない 別の言語で呼んだら、前の訳を外してから入れる
    （外さないと、先に入れた訳が勝って言語が変わらない）
    """
    if _installed:
        installed_language, translator = _installed[0]
        if installed_language == language:
            return _loaded_folder(translator)
        application.removeTranslator(translator)
        _installed.clear()
    path = find_qt_translation(language)
    if path is None:
        return None
    translator = QTranslator(application)
    if not translator.load(path.stem, str(path.parent)):
        return None
    application.installTranslator(translator)
    _installed.append((language, translator))
    return path.parent


def _loaded_folder(translator: QTranslator) -> Path | None:
    name = translator.filePath()
    return Path(name).parent if name else None
