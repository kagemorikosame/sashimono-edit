"""設定の「AviUtl2 本体のフォルダ」の欄（#593）"""

from __future__ import annotations

from sashimono.ui.preferences_dialog import AviUtl2FolderField


def test_a_chosen_folder_keeps_its_spaces() -> None:
    # Linux と macOS では末尾に空白を持つフォルダも選べる 削ると別の場所を指し、
    # 選んだ本体の台本が見つからない
    field = AviUtl2FolderField("/home/user/AviUtl2 ")
    assert field.folder() == "/home/user/AviUtl2 "
    field.line.clear()
    assert field.folder() == ""
    field.deleteLater()
