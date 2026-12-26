"""モデルのファイルを開いてよいかの決まり（#654 の CodeRabbit の講評）

OBJ と、それが指す MTL と絵を開く所は :func:`shapes3d.authorize_model_file` 1 つを通す
編集の側（外の AI が置く時）と描く側と持ち出し用パッケージが、同じ決まりで開く物を決める
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

from sashimono.core.model_scope import ModelScope, scope_now, set_scope_source
from sashimono.engine import shapes3d
from sashimono.engine.encode.export_job import AviUtlRuntime

_TRIANGLE = "v 0 0 0\nv 1 0 0\nv 0 1 0\n"


def _colours(model: shapes3d.Model) -> set[tuple[float, ...]]:
    return {tuple(round(float(c), 2) for c in row[8:11]) for row in model.vertices}


def test_a_library_next_to_the_obj_folder_is_never_opened(tmp_path: Path) -> None:
    """OBJ のフォルダの外の MTL は、本人が置いたモデルでも開かない 外を指す OBJ を渡されると、
    アプリの権限で別の場所や共有のフォルダを開く（読む範囲を外す道は作らない）
    """
    (tmp_path / "models").mkdir()
    (tmp_path / "外.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = tmp_path / "models" / "形.obj"
    obj.write_text(f"mtllib ../外.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    model = shapes3d.load_model(obj, False)
    assert model is not None
    assert [place.name for place in model.refused] == ["外.mtl"]
    assert (1.0, 0.0, 0.0) not in _colours(model)


@pytest.mark.skipif(
    sys.platform == "win32", reason="大文字と小文字を区別するフォルダを作れる所だけ"
)
def test_a_sibling_folder_that_differs_only_in_case_is_outside(tmp_path: Path) -> None:
    """大文字と小文字をそろえて比べると、区別するフォルダの中の ``Models`` と ``models`` を同じと
    見て、兄弟のフォルダの MTL を OBJ のフォルダの中と見誤る（#654 の CodeRabbit）
    """
    upper, lower = tmp_path / "Models", tmp_path / "models"
    upper.mkdir()
    try:
        lower.mkdir()
    except FileExistsError:
        pytest.skip("大文字と小文字を区別しないフォルダ")
    (lower / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = upper / "形.obj"
    obj.write_text(f"mtllib ../models/a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    model = shapes3d.load_model(obj, False)
    assert model is not None
    assert [place.name for place in model.refused] == ["a.mtl"]


def test_the_folder_is_compared_by_identity_not_by_case() -> None:
    """名前の比べ方に頼らず、フォルダの身元（装置と番号）で比べる 区別するフォルダで別の物を同じと
    扱わない形 ``normcase`` でそろえると Windows では ``Models`` と ``models`` が同じになる
    """
    found = Path.cwd().stat()

    class Other:
        st_dev = found.st_dev
        st_ino = found.st_ino + 1

    assert shapes3d._under(Path.cwd() / "a.mtl", found)
    assert not shapes3d._under(Path.cwd() / "a.mtl", Other())  # type: ignore[arg-type]


def test_a_special_file_is_not_read_forever(tmp_path: Path) -> None:
    """大きさを見てから丸ごと読むと、大きさを 0 と言う特別なファイル（``/dev/zero`` や名前付きの
    管）で読み終わらず、画面ごと止まる（#654 の CodeRabbit） 開いた物が普通のファイルかを確かめて
    から読む 管は書く人が来るまで開くのも止まるので、止まったかを別のスレッドで見る
    """
    obj = tmp_path / "形.obj"
    if sys.platform == "win32":
        pytest.skip("名前付きの管を作れる所だけ")
    else:
        os.mkfifo(obj)
    found: dict[str, object] = {}

    def load() -> None:
        found["model"] = shapes3d.load_model(obj, False)

    worker = threading.Thread(target=load, daemon=True)
    worker.start()
    worker.join(5.0)
    stuck = worker.is_alive()
    if stuck:
        # 止まった読み手を、書き手として開いて閉じることで終わらせる（試験の後に残さない）
        with obj.open("wb"):
            pass
        worker.join(5.0)
    assert not stuck
    assert found["model"] is None
    assert shapes3d.model_dependencies(obj, ModelScope(project_folder=str(tmp_path))) == ()


def test_the_obj_itself_is_checked_before_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外の AI の範囲の外の OBJ は、中の MTL を調べるためにも読まない 先に読むと、断る編集でも
    範囲の外のファイルを開く（#654 の CodeRabbit の講評）
    """
    inside, outside = tmp_path / "作品", tmp_path / "外"
    inside.mkdir()
    outside.mkdir()
    obj = outside / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}f 1 2 3\n", encoding="utf-8")
    read: list[Path] = []
    plain = shapes3d._read_limited

    def watched(path: Path) -> bytes | None:
        read.append(path)
        return plain(path)

    monkeypatch.setattr(shapes3d, "_read_limited", watched)
    scope = ModelScope(project_folder=str(inside))
    assert shapes3d.model_dependencies(obj, scope) == ()
    assert shapes3d.load_model(obj, False, scope=scope) is None
    assert read == []


def test_an_outside_ai_model_keeps_to_the_deepest_registration(tmp_path: Path) -> None:
    """外の AI が置いたモデルは、AI に使わせる分類の登録の中でも、使わせない分類で登録した子の
    フォルダの MTL と絵を開かない（編集の側のいちばん深い登録の決まりと同じ） 描く時も同じ関数で
    断る（置いた時の記録だけで済ませない）
    """
    shared = tmp_path / "共有"
    private = shared / "非公開"
    private.mkdir(parents=True)
    (private / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = shared / "形.obj"
    obj.write_text(f"mtllib 非公開/a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    scope = ModelScope(
        folders=((str(shared), "効果音"), (str(private), "動画")), ai_categories=("効果音",)
    )
    model = shapes3d.load_model(obj, False, scope=scope)
    assert model is not None
    assert (1.0, 0.0, 0.0) not in _colours(model)
    assert shapes3d.model_dependencies(obj, scope) == model.refused
    # 本人が置いた物（範囲を渡さない）は OBJ のフォルダの下なので読む
    own = shapes3d.load_model(obj, False)
    assert own is not None and (1.0, 0.0, 0.0) in _colours(own)


def test_the_renderer_store_uses_the_current_scope_for_outside_models(tmp_path: Path) -> None:
    """描く側は、外の AI の印の付いたモデルを、画面が渡した今の範囲で開く 範囲を知らなければ
    何も使わせない（空の範囲）
    """
    (tmp_path / "a.mtl").write_text("newmtl red\nKd 1 0 0\n", encoding="utf-8")
    obj = tmp_path / "形.obj"
    obj.write_text(f"mtllib a.mtl\n{_TRIANGLE}usemtl red\nf 1 2 3\n", encoding="utf-8")
    store = shapes3d.ModelStore()
    set_scope_source(None)
    try:
        assert store.get(obj, False, outside=True) is None
        set_scope_source(lambda: ModelScope(project_folder=str(tmp_path)))
        model = store.get(obj, False, outside=True)
        assert model is not None and (1.0, 0.0, 0.0) in _colours(model)
    finally:
        set_scope_source(None)


def test_the_export_child_gets_the_scope(tmp_path: Path) -> None:
    """書き出しの子は画面を持たない 範囲を渡さないと、プレビューで色の付いた外の AI のモデルが
    書き出しでだけ灰色になる
    """
    scope = ModelScope(project_folder=str(tmp_path), ai_categories=("効果音",))
    set_scope_source(lambda: scope)
    try:
        runtime = AviUtlRuntime.capture()
        set_scope_source(None)
        assert scope_now() == ModelScope()
        runtime.apply()
        assert scope_now() == scope
    finally:
        set_scope_source(None)


def test_a_packaged_model_rewrites_only_the_files_it_keeps() -> None:
    """パッケージへ収める OBJ と MTL は、収めた名前へ付け替え、注釈と収めない場所を落とす"""
    obj = "# C:/Users/秘密\nmtllib a.mtl\nmtllib ../外.mtl\nv 0 0 0 # 点\n".encode()
    assert shapes3d.rewritten_obj(obj, {"a.mtl": "0002.mtl"}) == b"mtllib 0002.mtl\nv 0 0 0\n"
    mtl = "newmtl a\nKd 1 0 0\nmap_Kd -s 1 1 1 tex/a.png\nmap_Bump C:/Users/秘密/b.png\n".encode()
    assert shapes3d.rewritten_mtl(mtl, {"tex/a.png": "0003.png"}) == (
        b"newmtl a\nKd 1 0 0\nmap_Kd 0003.png\n"
    )
