"""試験が使う通り道の名前（#611）

本人が起こしているアプリの受け口とぶつからないよう、試験ごとに別の名前を作る

Unix はソケットの道筋の長さに上限がある（Linux 108 バイト macOS 104 バイト 終わりの NUL を
含む） 利用者の置き場（``XDG_RUNTIME_DIR`` や macOS の一時の置き場）の下に作ると、置き場の
道筋が長い機械で上限を越えて開けない また受け口は ``<名前>.lock`` の錠を残すので、試験ごとに
名前を変えると錠が溜まり続ける そこで試験だけの短い置き場（今のユーザーだけの権限）を
``/tmp`` に作り、試験のプロセスが終わるときに置き場ごと消す
"""

from __future__ import annotations

import atexit
import shutil
import sys
import tempfile
import uuid

from sashimono.external import pipe

_folder: str | None = None


def _test_folder() -> str:
    global _folder
    if _folder is None:
        # mkdtemp は今のユーザーだけの権限（0700）で作る 受け口が置き場に求める権限と同じ
        _folder = tempfile.mkdtemp(prefix="sme-", dir="/tmp")
        atexit.register(shutil.rmtree, _folder, ignore_errors=True)
    return _folder


def fresh_endpoint(prefix: str = "test") -> str:
    """試験 1 つ分の受け口の名前"""
    tag = f"{prefix}-{uuid.uuid4().hex[:12]}"
    if sys.platform == "win32":
        return pipe.pipe_name(tag)
    return f"{_test_folder()}/{tag}.sock"
