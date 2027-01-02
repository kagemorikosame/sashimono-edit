"""Rust で書いた部品（拡張モジュール :mod:`sashimono.native._ext`）の薄い包み（#607）

crate は ``native/`` にあり、``tools/build_native.py`` が組んでここへ ``_ext`` を置く
拡張は呼んだ時に初めて読む（このモジュールを import しただけでは読まない） 起動の頭で
読むと、Rust の部品を使わない作業（設定の画面・プロジェクトを開くだけ）まで読み込みを待つ

呼ぶ側は ``_ext`` を直に import せず、ここの関数を使う 組まれていないときに、何をすれば
直るかを言う例外（:class:`ExtensionMissingError`）に変えるため 型は ``_ext.pyi`` に書く
（mypy は拡張の中を読めない） 関数を足したら、写しの名前と引数の名前を試験が照らす
（``tests/test_native_build.py``）

配列は numpy の物を C の並びのまま渡す Rust の側は GIL を放して計算するので、渡した配列を
呼んでいる間に別のスレッドから書き換えない
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

    from sashimono.native._ext import ObjModel

__all__ = [
    "MESH_STRIDE",
    "ExtensionMissingError",
    "cpu_has_avx512",
    "limiter_limit",
    "limiter_reduction",
    "memory_parse_status",
    "memory_usage",
    "mesh3d_cube",
    "mesh3d_parse_mtl",
    "mesh3d_parse_obj",
    "mesh3d_patch",
    "mesh3d_props",
    "mesh3d_sphere",
    "safe_io_access_like_new",
    "safe_io_close_folder",
    "safe_io_create",
    "safe_io_create_private",
    "safe_io_current_owners",
    "safe_io_default_access",
    "safe_io_delete_if_unheld",
    "safe_io_discard",
    "safe_io_folder_identity",
    "safe_io_folder_is",
    "safe_io_folder_real_path",
    "safe_io_has_acl",
    "safe_io_hold_problem",
    "safe_io_inherited_mode",
    "safe_io_lends_files",
    "safe_io_list",
    "safe_io_lock_abandon",
    "safe_io_lock_create",
    "safe_io_lock_held",
    "safe_io_lock_release",
    "safe_io_look_inside",
    "safe_io_narrow_shelter",
    "safe_io_open_folder",
    "safe_io_open_read",
    "safe_io_place_inherited",
    "safe_io_read_access",
    "safe_io_readable_by_others",
    "safe_io_remove_empty_folder",
    "safe_io_remove_shelter",
    "safe_io_remove_verified",
    "safe_io_rename",
    "safe_io_set_read_only",
    "safe_io_set_stat",
    "safe_io_stat",
    "safe_io_sync_folder",
    "safe_io_unlink",
]

#: 拡張のモジュール名 :func:`_loading` は ModuleNotFoundError の ``name`` がこれと同じときだけ
#: 言い換える 拡張が読む別のモジュールが無いときまで「組まれていない」と言うと、直す所を取り違える
EXTENSION = "sashimono.native._ext"


class ExtensionMissingError(ImportError):
    """拡張が組まれていない（開発の環境）か、配る zip に積み忘れた"""


@contextmanager
def _loading() -> Iterator[None]:
    try:
        yield
    except ModuleNotFoundError as exc:
        if exc.name != EXTENSION:
            raise
        raise ExtensionMissingError(
            "Rust の部品（sashimono.native._ext）が無い 開発の環境なら "
            ".venv\\Scripts\\python.exe tools\\build_native.py で組む 配った zip で出たときは"
            "組み立ての誤りなので報告してほしい",
            name=EXTENSION,
        ) from exc


def limiter_limit(
    samples: np.ndarray, out: np.ndarray, ceiling: float, decay: float, keep: int
) -> bool:
    """リミッター（:func:`sashimono.effects.limiter.limit`）の本体 越えた山が無ければ偽

    ``samples`` と ``out`` は同じ形（標本, チャンネル）の float32 で、C の並びで連続している
    ``decay`` は 1 標本で戻る割合 ``keep`` より前は ``out`` に 0 を書く
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.limiter_limit(samples, out, ceiling, decay, keep)


def limiter_reduction(wanted: np.ndarray, out: np.ndarray, decay: float) -> None:
    """絞る量を均す（:func:`sashimono.effects.limiter.reduction`） どちらも float64 の 1 次元"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.limiter_reduction(wanted, out, decay)


def raster_image(
    buffer: np.ndarray, picture: np.ndarray, left: int, top: int, alpha: float
) -> None:
    """絵を等倍で ``(left, top)`` から「通常」で重ねる

    :func:`sashimono.compat.aviutl.raster.draw_image` の「通常」の中身
    どちらも（高さ, 幅, 4）の uint8 で、C の並びで連続している ``buffer`` はその場で書き換える
    """
    with _loading():
        import sashimono.native._ext as _ext
    _ext.raster_image(buffer, picture, left, top, alpha)


def raster_triangle(
    buffer: np.ndarray,
    points: tuple[tuple[float, float], ...],
    alpha: float,
    *,
    texture: np.ndarray | None = None,
    uvs: tuple[tuple[float, float], ...] | None = None,
    colors: tuple[tuple[float, float, float, float], ...] | None = None,
) -> None:
    """仮想バッファへ三角形を「通常」で重ねる（:func:`sashimono.compat.aviutl.raster.draw_triangle`）

    ``buffer`` と ``texture`` は（高さ, 幅, 4）の uint8 で、C の並びで連続している
    ``buffer`` はその場で書き換える
    """
    with _loading():
        import sashimono.native._ext as _ext
    _ext.raster_triangle(buffer, points, alpha, texture=texture, uvs=uvs, colors=colors)


def cpu_has_avx512() -> bool:
    """この機械の CPU（と OS）で AVX-512 の命令を使えるか"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.cpu_has_avx512()


def memory_usage() -> tuple[int, int] | None:
    """このプロセスの（載っている分, 自分だけの分）のバイト 測れなければ ``None``

    値の意味は :mod:`sashimono.memory_usage` に書いた 3 つの OS で同じ意味にそろえてある
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.memory_usage()


def memory_parse_status(text: str) -> tuple[int, int] | None:
    """Linux の ``/proc/self/status`` の文から :func:`memory_usage` と同じ 2 つを読む（試験の口）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.memory_parse_status(text)


# --- カメラ制御で撮る立体の形（native/src/mesh3d.rs #592） ---
#
# どれも頂点を並べた ``(頂点, 12)`` の float32 を返す 並びは位置 xyz・面の向き xyz・絵の位置 uv・
# 色 rgba 空間は ``engine/camera3d.py`` と同じ Y 下向き 配列はここで numpy に作らせる
# （Rust の側で作ると tracemalloc に映らない）

#: 1 つの頂点の数の個数
MESH_STRIDE = 12


def _vertices(count: int) -> np.ndarray:
    import numpy as np

    return np.empty((count, MESH_STRIDE), dtype=np.float32)


def mesh3d_cube(size: float) -> np.ndarray:
    """1 辺 ``2 × size`` の立方体（立方体(カメラ制御)）"""
    with _loading():
        import sashimono.native._ext as _ext
    out = _vertices(36)
    _ext.mesh3d_cube(size, out)
    return out


def mesh3d_sphere(radius: float, segments: int, rings: int) -> np.ndarray:
    """半径 ``radius`` の球（球体(カメラ制御)） 分け目は経度 ``segments``・緯度 ``rings``"""
    with _loading():
        import sashimono.native._ext as _ext
    out = _vertices(segments * rings * 6)
    _ext.mesh3d_sphere(radius, segments, rings, out)
    return out


def mesh3d_patch(
    corners: tuple[
        tuple[float, float, float],
        tuple[float, float, float],
        tuple[float, float, float],
        tuple[float, float, float],
    ],
    divisions: int,
) -> np.ndarray:
    """四隅（左上・右上・右下・左下）を双線形で結ぶ面（簡易変形）"""
    with _loading():
        import sashimono.native._ext as _ext
    out = _vertices(divisions * divisions * 6)
    _ext.mesh3d_patch(corners, divisions, out)
    return out


def mesh3d_props(
    count: int,
    range_: float,
    size: float,
    spin: float,
    seconds: float,
    shape: int,
    color: tuple[float, float, float, float],
    random_color: bool,
    seed: int,
) -> np.ndarray:
    """ランダム小物配置 ``shape`` は形の番号（``engine/shapes3d.py`` の PROP_SHAPES の順）"""
    with _loading():
        import sashimono.native._ext as _ext
    out = _vertices(count * _ext.mesh3d_prop_vertices(shape))
    _ext.mesh3d_props(count, range_, size, spin, seconds, shape, color, random_color, seed, out)
    return out


def mesh3d_parse_obj(data: bytes) -> ObjModel:
    """OBJ の中身を読む 番号が範囲の外・三角形が多すぎる物は ValueError"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.mesh3d_parse_obj(data)


def mesh3d_parse_mtl(data: bytes) -> list[tuple[str, tuple[float, ...], str | None]]:
    """MTL の中身を読む（材質の名前・拡散の色 rgba・拡散の絵のファイル名）"""
    with _loading():
        import sashimono.native._ext as _ext
    return [(name, tuple(color), texture) for name, color, texture in _ext.mesh3d_parse_mtl(data)]


# --- ファイルを確実に書き換える所の守り（native/src/safe_io.rs #610） ---
#
# 呼ぶ側は ``core/io/folder_pin.py``（フォルダの手）と ``core/io/locks.py``（錠） OS ごとの手段の
# 違いは Rust の側で分けてあり、ここから先は OS で分かれない 手（handle）は Windows のハンドルか
# 記述子の番号 押さえない Windows の手は、属性を読むだけの権利で開いた身元用のハンドル


def safe_io_open_folder(path: str, hold: bool) -> int:
    """フォルダを開いて手を返す ``hold`` が真なら、書き終えるまで別の所へ書かせない形で持つ"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_open_folder(path, hold)


def safe_io_close_folder(handle: int) -> None:
    """:func:`safe_io_open_folder` の手を閉じる"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_close_folder(handle)


def safe_io_folder_identity(handle: int) -> tuple[int, int]:
    """持っているフォルダの身元（装置・番号）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_folder_identity(handle)


def safe_io_sync_folder(handle: int) -> None:
    """持っているフォルダの中の名前の付け替えを書き切る（Windows は何もしない）"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_sync_folder(handle)


def safe_io_folder_is(handle: int, path: str) -> bool:
    """持っているフォルダと ``path`` に今ある物が同じか 無ければ ``FileNotFoundError``"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_folder_is(handle, path)


def safe_io_folder_real_path(handle: int) -> str | None:
    """持っているフォルダの本当の場所（Windows） 照らす要の無い OS では ``None``"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_folder_real_path(handle)


def safe_io_create(
    handle: int,
    folder: str,
    name: str,
    mode: int = 0o666,
    access: bytes | None = None,
    keep: bool = False,
) -> int:
    """フォルダの中に ``name`` を新しく作り、書くための記述子を返す あれば ``FileExistsError``

    ``mode`` は作るときの権限（Linux と macOS だけ umask が引かれる） ``access`` は Windows で
    作る時から持たせるアクセス制御（:func:`safe_io_read_access` で読んだ物） ``keep`` は、置き
    終えるまで名前で開き直さずに済むよう、読み戻す・許しを当て直す・付け替える権利も取る
    （Windows だけ その記述子を :func:`safe_io_place_inherited` の ``made`` へ渡す #689）
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_create(handle, folder, name, mode, access, keep)


def safe_io_set_read_only(descriptor: int) -> None:
    """:func:`safe_io_create` で作った記述子へ読むだけの印を付ける（Windows だけ）"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_set_read_only(descriptor)


def safe_io_discard(descriptor: int) -> None:
    """:func:`safe_io_create` の ``keep`` で作った記述子の物を消す（Windows だけ）

    手をすべて閉じると消える 名前で開けない物も、作った時の手なら消せる（#689）
    """
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_discard(descriptor)


def safe_io_set_stat(descriptor: int, mode: int, accessed_ns: int, written_ns: int) -> None:
    """:func:`safe_io_create` で作った記述子へ権限と時刻を合わせる（Windows は時刻だけ）"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_set_stat(descriptor, mode, accessed_ns, written_ns)


def safe_io_read_access(descriptor: int) -> bytes | None:
    """開いたファイル（記述子）のアクセス制御（持ち主と DACL）を読む Windows だけ
    ほかの OS は ``None``"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_read_access(descriptor)


def safe_io_create_private(handle: int, folder: str, name: str, shelter: str) -> int:
    """置き場から受け継ぐ ACL を持たない、持ち主だけの仮のファイル ``name`` を作る（Linux と macOS）

    置き場の中の自分だけのフォルダ ``shelter`` で作り、その ACL を外してから中に作って移す
    Windows は断る（作る時に元のアクセス制御を持たせる :func:`safe_io_create`）
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_create_private(handle, folder, name, shelter)


def safe_io_remove_empty_folder(
    handle: int, folder: str, name: str, expected: tuple[int, int]
) -> bool:
    """``folder`` の中の空のフォルダ ``name`` を、身元が ``expected`` の時だけ消す 消せたら真"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_remove_empty_folder(handle, folder, name, expected)


def safe_io_remove_shelter(
    handle: int, folder: str, shelter: str, expected: tuple[int, int]
) -> None:
    """落ちた書き手が残した仮のフォルダ ``shelter`` を中ごと消す（Linux と macOS）

    身元（装置と番号）が ``expected``（並べた時に見た物）でなければ消さずに断る（``OSError``）
    見た後に同じ名前へ置かれた別の実体を消さない
    """
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_remove_shelter(handle, folder, shelter, expected)


def safe_io_narrow_shelter(
    handle: int, folder: str, shelter: str, device: int, inode: int, mode: int
) -> None:
    """前に見た身元の仮のフォルダ ``shelter`` の権限を ``mode`` にする（Linux と macOS）

    見た後に名前をリンクや別のフォルダへ替えられたら、替えた先を変えずに断る（``OSError``）
    見てから当てるまでの間の差し替えを、試験で決まった順に作るために出す
    """
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_narrow_shelter(handle, folder, shelter, device, inode, mode)


def safe_io_has_acl(descriptor: int) -> bool:
    """開いたファイルが権限の数字の外の許し（macOS と Linux の ACL）を持つか Windows は偽"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_has_acl(descriptor)


def safe_io_lends_files(folder: str) -> bool:
    """フォルダが中に作るファイルへ受け継がせる許しを持つか（Windows だけ ほかの OS は偽）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_lends_files(folder)


def safe_io_default_access() -> bytes | None:
    """今の利用者のトークンの既定の DACL（ACL のバイト列 Windows だけ ほかの OS は None）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_default_access()


def safe_io_current_owners() -> list[bytes]:
    """今の利用者が新しく作る物の持ち主になりうる SID（Windows だけ ほかの OS は空）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_current_owners()


def safe_io_rename(
    handle: int, folder: str, source: str, target: str, replace: bool
) -> tuple[tuple[int, int], tuple[int, int, int, int]] | None:
    """フォルダの中で名前を付け替える ``replace`` が偽なら、先があれば ``FileExistsError``

    Windows は、動かした物の ``((前の装置, 番号), (後の装置, 番号, 大きさ, 作った時刻 ns))`` を
    返す（FAT は改名で番号が変わる #663） 分からない時と Linux・macOS は ``None``
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_rename(handle, folder, source, target, replace)


def safe_io_place_inherited(
    handle: int,
    folder: str,
    source: str,
    target: str,
    expected: tuple[int, int],
    mode: int | None = None,
    stop_before_placing: bool = False,
    made: int | None = None,
) -> tuple[bool, int | None, bool]:
    """一時の物 ``source`` に棚が受け継がせる許しを当て直してから、置き換えずに ``target`` へ置く
    （当て直したか, 当てた権限の数字, 持ち主だけで置いたか）を返す

    Windows はいつも DACL を受け継ぎ直す（数字は無い） Linux と macOS は棚の既定の ACL（macOS は
    継承の印の付いた項目）があれば当て、権限の数字 ``mode``（省けば今の数字）を棚の決まりで
    通してから付けて置く 無ければ当てずに置き、置いた後に数字を付ける 棚の既定の ACL を読めない
    Linux では持ち主だけで置く 開いた物の身元（装置と番号）が ``expected`` でなければ断る 先があれば
    ``FileExistsError`` 許しを当てられなければ移さずに消して ``OSError`` ``stop_before_placing`` は
    試験が、当てた後で移す前に止まった時を作るための物（消さずに ``OSError``） ``made`` は作った時の
    記述子（Windows だけ :func:`safe_io_create` の ``keep``） 渡せば名前で開き直さずにその手で行う
    閉じるのは呼ぶ側
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_place_inherited(
        handle, folder, source, target, expected, mode, stop_before_placing, made
    )


def safe_io_inherited_mode(handle: int, folder: str, mode: int) -> int:
    """権限の数字 ``mode`` の物を棚 ``handle`` に今新しく置くと付く数字

    Linux の棚の既定の ACL にマスクがあれば、グループの分はそのマスクとの重なり 棚の既定の ACL を
    読めなければ持ち主だけ 受け継がせる許しの無い棚とほかの OS は ``mode`` のまま
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_inherited_mode(handle, folder, mode)


def safe_io_readable_by_others(descriptor: int) -> bool:
    """開いたファイル ``descriptor`` を持ち主のほかに読める人がいるか

    Linux は ACL の効く読む権利（マスクとの重なり）も見る ほかの Unix は権限の数字
    Windows はいつも真
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_readable_by_others(descriptor)


def safe_io_access_like_new(handle: int, descriptor: int, asked: int) -> bool:
    """開いたファイル ``descriptor`` の許しが、棚 ``handle`` に今新しく置くなら付く物と同じか

    ``asked`` は新しく置くなら求める権限の数字（棚で絞る前）

    Linux と macOS の名前付きの項目を比べる Windows はいつも真（DACL は別に比べる）
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_access_like_new(handle, descriptor, asked)


def safe_io_unlink(handle: int, folder: str, name: str) -> None:
    """フォルダの中の名前を消す"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_unlink(handle, folder, name)


def safe_io_remove_verified(
    handle: int,
    folder: str,
    name: str,
    expected: tuple[int, int, int, int],
    between: Callable[[str], object] | None = None,
) -> tuple[bool, str | None]:
    """フォルダの中の普通のファイル ``name`` を、印（``NameStatus.mark``）が ``expected`` の
    時だけ消す

    返すのは（消したか, 仮のフォルダに残した場所） 照らした後に替わった物を元の名前へ戻せない
    時（Linux と macOS）だけ、残した場所（フォルダの中の道筋）を返す ``between`` は試験が照らした
    後に名前を替える競りを作る口
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_remove_verified(handle, folder, name, expected, between)


def safe_io_stat(handle: int, folder: str, name: str) -> tuple[int, int, int, int, bool, bool, int]:
    """フォルダの中の名前の身元 リンクは辿らない

    ``(装置, 番号, 大きさ, 更新時刻 ns, 普通のファイルか, リンクか, 触った時刻 ns)``
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_stat(handle, folder, name)


def safe_io_list(handle: int, folder: str) -> list[str]:
    """開いたフォルダの中の名前を並べる 並べられなければ ``OSError``"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_list(handle, folder)


def safe_io_look_inside(handle: int, folder: str, name: str) -> tuple[bool, str | None]:
    """持っているフォルダの中のフォルダ ``name`` を、その手から開いて見る

    返すのは（中に物があるか, 今の場所 分からなければ None）
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_look_inside(handle, folder, name)


def safe_io_open_read(handle: int, folder: str, name: str) -> int:
    """開いたフォルダの中の名前を読むために開き、記述子を返す リンクは辿らない"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_open_read(handle, folder, name)


def safe_io_delete_if_unheld(
    handle: int, folder: str, name: str, expected: tuple[int, int, int, int]
) -> bool:
    """誰も開いていないときだけ消す 消せたら真 確かめられなければ消さずに偽

    ``expected`` は並べたときに見た身元（装置・番号・大きさ・更新時刻） 開いた物が違えば消さない
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_delete_if_unheld(handle, folder, name, expected)


def safe_io_lock_create(path: str) -> int | None:
    """錠を新しく作って持つ 持った手を返す 既にあれば ``None``"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_lock_create(path)


def safe_io_lock_held(path: str) -> bool:
    """錠を誰かが持っているか 持ち主が終わっていれば片付けて偽"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_lock_held(path)


def safe_io_lock_release(path: str, handle: int) -> None:
    """持っている錠を放して片付ける 名前がもう自分の錠でなければ消さない"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_lock_release(path, handle)


def safe_io_lock_abandon(handle: int) -> None:
    """錠を片付けずに放す（プロセスが落ちたのと同じ形）"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.safe_io_lock_abandon(handle)


def safe_io_hold_problem() -> str | None:
    """書き終えるまで別の所へ書かせない守りが効かない理由 効くなら ``None``

    ``"kernel"`` は Linux のカーネルが置き換えない改名を持たない ``"os"`` は手段を持たない OS
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.safe_io_hold_problem()
