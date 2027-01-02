"""Linux の配布版（tar.gz の試験版 #688）が起動の頭で直す、環境変数の 2 か所

どちらも配布版の Linux だけで効く 開発の環境と Windows では何もしない
ここは Qt も重い部品も読まない（:mod:`sashimono.app` が何より先に呼ぶ）
"""

from __future__ import annotations

import os
import sys
from collections.abc import MutableMapping, Sequence
from pathlib import Path

__all__ = ["CERTIFICATE_FILES", "prepare_environment"]

#: OS の証明書の束 上から順に、ある物を使う（Debian・Ubuntu Fedora・RHEL openSUSE Arch・Alpine）
CERTIFICATE_FILES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
    "/etc/ssl/cert.pem",
)


def prepare_environment(
    environ: MutableMapping[str, str] | None = None,
    *,
    active: bool | None = None,
    certificates: Sequence[str] = CERTIFICATE_FILES,
) -> None:
    """配布版の Linux なら、子へ渡す部品の道と HTTPS の証明書の場所を直す

    - ``LD_LIBRARY_PATH`` 起動部（PyInstaller）は自分の部品を読むために、これを ``_internal`` へ
      向けてから本体を起こす そのまま子へ渡すと、ブラウザを開く ``xdg-open`` やファイルを開く
      アプリが、OS の物ではなくこちらの Qt を読んで落ちる この時点で本体の読み込みは
      済んでいる（探す道はプロセスの起動時に読まれる）ので、起動の前の値へ戻す
    - ``SSL_CERT_FILE`` 積んだ Python の OpenSSL は証明書の束を ``/etc/ssl/cert.pem`` に探す
      Debian・Ubuntu・Fedora にその名前は無く、フォルダ（``/etc/ssl/certs``）の方も OS に
      よって形が違い、更新の確認が「証明書を確かめられない」で止まりうる 使う人が決めて
      いればそれに従う
    """
    environ = os.environ if environ is None else environ
    if active is None:
        active = sys.platform.startswith("linux") and bool(getattr(sys, "frozen", False))
    if not active:
        return
    original = environ.pop("LD_LIBRARY_PATH_ORIG", None)
    if original:
        environ["LD_LIBRARY_PATH"] = original
    else:
        environ.pop("LD_LIBRARY_PATH", None)
    if not environ.get("SSL_CERT_FILE") and not environ.get("SSL_CERT_DIR"):
        found = next((name for name in certificates if Path(name).is_file()), None)
        if found is not None:
            environ["SSL_CERT_FILE"] = found
