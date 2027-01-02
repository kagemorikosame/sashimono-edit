# 同梱している部品と使用許諾（Third-party notices） Linux の試験版

Sashimono 本体のソースコードは MIT License です（`LICENSE.txt`）

配る tar.gz（`SashimonoEdit-<版>-linux-x64.tar.gz`）には、Sashimono を動かすための他の部品を
一緒に入れてあります その中に GPL の部品（x264・x265）があるため、**tar.gz は全体として
GPL の条件で配ります** Sashimono 本体の MIT は GPL と両立するので、本体のソースは MIT の
ままです 部品ごとの使用許諾はそれぞれの部品に従います

X11・Wayland・OpenGL・GTK・PortAudio・glibc など OS の部品は入れていません
動かす機械の OS の物を読みます

## tar.gz の中の置き場

| 置き場 | 中身 |
|---|---|
| `LICENSE.txt` | Sashimono 本体の使用許諾（MIT） |
| `THIRD_PARTY_NOTICES.txt` | この一覧 |
| `licenses/GPL-2.0.txt` `GPL-3.0.txt` `LGPL-2.1.txt` `LGPL-3.0.txt` | GNU の使用許諾の全文 |
| `licenses/<包みの名前>-<版>/` | Python の包みが自分の dist-info に持っている使用許諾の写し 組み立てのたびに集める |
| `licenses/<部品>-<版>/` | wheel が写しを持っていない部品の写し 上流から取った物をリポジトリに置いてある（下の表） |
| `licenses/Python/LICENSE.txt` | Python 本体の使用許諾 |

## 部品の一覧

使用許諾の欄は、各部品の METADATA や使用許諾ファイルに書かれている表記です

### Python の包み

<!-- python-packages -->

Linux の wheel では、次の包みが分かれています `PySide6`・`PySide6_Addons`・`PySide6_Essentials`・
`shiboken6` の Linux の wheel は使用許諾の写しを持たないので、`licenses/LGPL-3.0.txt` と
`licenses/GPL-3.0.txt` の全文を置いています

| 配布名 | 版 | 使用許諾 | ソース |
|---|---|---|---|
| `PySide6` | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only（Sashimono は LGPL-3.0 で使う） | https://code.qt.io/cgit/pyside/pyside-setup.git/ |

### 包みの中の部品

PyAV の wheel（18.1.0）の部品は、pyav-ffmpeg の `8.1.2-1` が組み立てた物です 版はその
`scripts/pkg.py` から確かめました libxcb・libXau・libdrm は AlmaLinux 8 の物で、版は wheel の中の
`sboms/auditwheel.cdx.json` にあります numpy の wheel の libgfortran と libquadmath も AlmaLinux 8 の
物で、版は AlmaLinux の包みと Build ID を照らして確かめました

1 列目の `` `...` `` はファイルの名前の型です 組み立てのたびに、置き場のファイルが上の行から順に
どれか 1 つへ当たるかを確かめ、当たらない物があれば止まります

| 部品 | 版 | 置き場 | 使用許諾 | 写し | 写しの取得元 |
|---|---|---|---|---|---|
| ICU（`libicu*.so*`） | 73.2 | `_internal/PySide6/Qt/` | Unicode-3.0（ICU 73 までの表記は Unicode-DFS-2016 ほか） | `icu-73.2/LICENSE` | https://raw.githubusercontent.com/unicode-org/icu/release-73-2/icu4c/LICENSE |
| Qt 6（`libQt6*.so*` `lib*.so`） | 6.11.2 | `_internal/PySide6/Qt/` | LGPL-3.0（PySide6 の表記に従う） | `LGPL-3.0.txt` `GPL-3.0.txt` | GNU の全文 |
| FFmpeg（`libavcodec-*.so*` `libavdevice-*.so*` `libavfilter-*.so*` `libavformat-*.so*` `libavutil-*.so*` `libswresample-*.so*` `libswscale-*.so*`） | 8.1.2 | `_internal/av.libs/` | 組み込みの表記は「LGPL version 3 or later」（`--enable-version3`） | `ffmpeg-8.1.2/LICENSE.md` | https://raw.githubusercontent.com/FFmpeg/FFmpeg/n8.1.2/LICENSE.md |
| x264（`libx264-*.so*`） | コミット b35605ace3ddf7c1a5d67a2eb553f034aef41d55 | `_internal/av.libs/` | GPL-2.0-or-later | `x264-b35605ac/COPYING` | https://code.videolan.org/videolan/x264/-/raw/b35605ace3ddf7c1a5d67a2eb553f034aef41d55/COPYING |
| x265（`libx265-*.so*`） | 4.2 | `_internal/av.libs/` | GPL-2.0-or-later | `x265-4.2/COPYING` | https://bitbucket.org/multicoreware/x265_git/raw/4.2/COPYING |
| dav1d（`libdav1d-*.so*`） | 1.5.3 | `_internal/av.libs/` | BSD-2-Clause | `dav1d-1.5.3/COPYING` | https://code.videolan.org/videolan/dav1d/-/raw/1.5.3/COPYING |
| LAME（`libmp3lame-*.so*`） | 3.100 | `_internal/av.libs/` | LGPL（COPYING は GNU Library GPL 2） | `lame-3.100/COPYING` `lame-3.100/LICENSE` | https://sourceforge.net/p/lame/svn/HEAD/tree/tags/RELEASE__3_100/lame/ |
| opencore-amr（`libopencore-amr*.so*`） | 0.1.6 | `_internal/av.libs/` | Apache-2.0 | `opencore-amr-0.1.6/LICENSE` | https://sourceforge.net/p/opencore-amr/code/ci/v0.1.6/tree/LICENSE |
| Opus（`libopus-*.so*`） | 1.6.1 | `_internal/av.libs/` | BSD-3-Clause | `opus-1.6.1/COPYING` | https://raw.githubusercontent.com/xiph/opus/v1.6.1/COPYING |
| SVT-AV1（`libSvtAv1Enc-*.so*`） | 4.1.0 | `_internal/av.libs/` | BSD-3-Clause-Clear と AOM Patent License 1.0 | `SVT-AV1-4.1.0/LICENSE.md` `SVT-AV1-4.1.0/PATENTS.md` | https://gitlab.com/AOMediaCodec/SVT-AV1/-/raw/v4.1.0/LICENSE.md |
| libvpx（`libvpx-*.so*`） | 1.16.0 | `_internal/av.libs/` | BSD-3-Clause と特許の許諾 | `libvpx-1.16.0/LICENSE` `libvpx-1.16.0/PATENTS` | https://raw.githubusercontent.com/webmproject/libvpx/v1.16.0/LICENSE |
| libwebp（`libwebp-*.so*` `libwebpmux-*.so*` `libsharpyuv-*.so*`） | 1.6.0 | `_internal/av.libs/` | BSD-3-Clause と特許の許諾 | `libwebp-1.6.0/COPYING` `libwebp-1.6.0/PATENTS` | https://raw.githubusercontent.com/webmproject/libwebp/v1.6.0/COPYING |
| libvpl（`libvpl-*.so*`） | 2.16.0 | `_internal/av.libs/` | MIT | `libvpl-2.16.0/LICENSE` | https://raw.githubusercontent.com/intel/libvpl/v2.16.0/LICENSE |
| alsa-lib（`libasound-*.so*`） | 1.2.14 | `_internal/av.libs/` | LGPL-2.1-or-later | `alsa-lib-1.2.14/COPYING` | https://www.alsa-project.org/files/pub/lib/alsa-lib-1.2.14.tar.bz2 |
| GnuTLS（`libgnutls-*.so*`） | 3.8.13 | `_internal/av.libs/` | LGPL-2.1-or-later | `gnutls-3.8.13/COPYING` `gnutls-3.8.13/COPYING.LESSERv2` | https://www.gnupg.org/ftp/gcrypt/gnutls/v3.8/gnutls-3.8.13.tar.xz |
| Nettle（`libnettle-*.so*` `libhogweed-*.so*`） | 3.10.2 | `_internal/av.libs/` | LGPL-3.0-or-later OR GPL-2.0-or-later | `nettle-3.10.2/README` `nettle-3.10.2/COPYINGv2` `nettle-3.10.2/COPYINGv3` `nettle-3.10.2/COPYING.LESSERv3` | https://ftp.gnu.org/gnu/nettle/nettle-3.10.2.tar.gz |
| GMP（`libgmp-*.so*`） | 6.3.0 | `_internal/av.libs/` | LGPL-3.0-or-later OR GPL-2.0-or-later | `gmp-6.3.0/README` `gmp-6.3.0/COPYINGv2` `gmp-6.3.0/COPYINGv3` `gmp-6.3.0/COPYING.LESSERv3` | https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.xz |
| libunistring（`libunistring-*.so*`） | 1.4.2 | `_internal/av.libs/` | LGPL-3.0-or-later OR GPL-2.0-or-later | `libunistring-1.4.2/README` `libunistring-1.4.2/COPYING` `libunistring-1.4.2/COPYING.LIB` | https://ftp.gnu.org/gnu/libunistring/libunistring-1.4.2.tar.gz |
| libxcb（`libxcb-*.so*`） | 1.13.1 | `_internal/av.libs/` | MIT（libxcb の COPYING の X11 形式） | `libxcb-1.13.1/COPYING` | https://xcb.freedesktop.org/dist/libxcb-1.13.1.tar.bz2 |
| libXau（`libXau-*.so*`） | 1.0.9 | `_internal/av.libs/` | MIT（libXau の COPYING の X11 形式） | `libXau-1.0.9/COPYING` | https://www.x.org/releases/individual/lib/libXau-1.0.9.tar.bz2 |
| libdrm（`libdrm-*.so*`） | 2.4.115 | `_internal/av.libs/` | MIT | `libdrm-2.4.115/LICENSE` | https://dri.freedesktop.org/libdrm/libdrm-2.4.115.tar.xz（ソースの頭の表記を集めた物） |
| OpenBLAS（`libscipy_openblas64_-*.so*`） | numpy に同梱の版 | `_internal/numpy.libs/` | BSD-3-Clause | numpy の `LICENSE.txt` | numpy の dist-info |
| libgfortran（`libgfortran-*.so*`） | 8.5.0（AlmaLinux の 8.5.0-28.el8_10.alma.1） | `_internal/numpy.libs/` | GPL-3.0-or-later WITH GCC-exception-3.1 | `gcc-8.5.0/COPYING.RUNTIME` `GPL-3.0.txt` | https://raw.githubusercontent.com/gcc-mirror/gcc/releases/gcc-8.5.0/COPYING.RUNTIME |
| libquadmath（`libquadmath-*.so*`） | 8.5.0（AlmaLinux の 8.5.0-28.el8_10.alma.1） | `_internal/numpy.libs/` | LGPL-2.1-or-later | `gcc-8.5.0/COPYING.LIB` | https://raw.githubusercontent.com/gcc-mirror/gcc/releases/gcc-8.5.0/libquadmath/COPYING.LIB |
| LuaJIT 2.0（`luajit20.*.so`） | コミット e4c7d8b38040518d42599eef8ddb5e67aa967a9c（lupa 2.8 が取り込んだ物） | `_internal/lupa/` | MIT | `LuaJIT-2.0-e4c7d8b3/COPYRIGHT` | https://raw.githubusercontent.com/LuaJIT/LuaJIT/e4c7d8b38040518d42599eef8ddb5e67aa967a9c/COPYRIGHT |
| LuaJIT 2.1（`luajit21.*.so`） | コミット 18b087cd2cd4ddc4a79782bf155383a689d5093d（lupa 2.8 が取り込んだ物） | `_internal/lupa/` | MIT | `LuaJIT-2.1-18b087cd/COPYRIGHT` | https://raw.githubusercontent.com/LuaJIT/LuaJIT/18b087cd2cd4ddc4a79782bf155383a689d5093d/COPYRIGHT |
| Lua 5.1〜5.5（`lua5*.so`） | lupa 2.8 に同梱の版 | `_internal/lupa/` | MIT | lupa の `LICENSE.txt` | lupa の dist-info |

### Python 本体に組み込んだ部品

Python は python-build-standalone（https://github.com/astral-sh/python-build-standalone）の `20261215` の
3.14.11 です 次の部品は Python の中に組み込まれていて（静的リンク）、別のファイルとしては現れません
版は `20261215` の `pythonbuild/downloads.json` の物で、走らせて分かる物は組み立てのたびに照らします

| 組み込んだ部品 | 版 | 使用許諾 | 写し |
|---|---|---|---|
| OpenSSL | 3.5.10 | Apache-2.0 | `python-build-standalone-20261215/LICENSE.openssl-3.txt` |
| SQLite | 3.55.0 | パブリックドメイン | `python-build-standalone-20261215/LICENSE.sqlite.txt` |
| zlib | 1.4 | Zlib | `python-build-standalone-20261215/LICENSE.zlib.txt` |
| Expat | 2.11.0 | MIT | `python-build-standalone-20261215/LICENSE.expat.txt` |
| bzip2 | 1.0.8 | bzip2-1.0.6 | `python-build-standalone-20261215/LICENSE.bzip2.txt` |
| XZ Utils（liblzma） | 5.8.5 | 0BSD | `python-build-standalone-20261215/LICENSE.liblzma.txt` |
| Zstandard | 1.6.0 | BSD-3-Clause | `python-build-standalone-20261215/LICENSE.zstd.txt` |
| libffi | 3.8.3 | MIT | `python-build-standalone-20261215/LICENSE.libffi.txt` |
| mpdecimal | 4.0.0 | BSD-2-Clause | `python-build-standalone-20261215/LICENSE.mpdecimal.txt` |
| libuuid | 1.0.3 | BSD-3-Clause | `python-build-standalone-20261215/LICENSE.libuuid.txt` |

### Rust の部品

`_internal/sashimono/native/_ext.abi3.so` は、リポジトリの `native/`（Sashimono 本体の一部 MIT）を Rust で組んだ
拡張モジュールです 組むときに次の crate と Rust の標準ライブラリを 1 つのファイルへ組み込みます（静的リンク）

<!-- rust-crates -->

## ソースの入手先

**GPL と LGPL の部品の対応するソースは、版ごとのソースの GitHub Release に添付します**
（https://github.com/kagemorikosame/sashimono-edit/releases の `sources-<版>` の Release） Windows の
zip の分と同じ Release で、どれも `sources-manifest.json` に取得元・版・sha256 があります

| 部品 | 版 | 取得元 |
|---|---|---|
| FFmpeg・pyav-ffmpeg（組み立ての手順と差分）・x264・x265・LAME | 上の表の版 | Windows の zip と同じ物 |
| Qt（qtbase・qtsvg・qtimageformats・qttranslations・qtwayland）と PySide6 / shiboken6 | 6.11.2 | https://download.qt.io/official_releases/ |
| alsa-lib | 1.2.14 | https://www.alsa-project.org/files/pub/lib/alsa-lib-1.2.14.tar.bz2 |
| GnuTLS（組み込みの libtasn1 を含む） | 3.8.13 | https://www.gnupg.org/ftp/gcrypt/gnutls/v3.8/gnutls-3.8.13.tar.xz |
| Nettle | 3.10.2 | https://ftp.gnu.org/gnu/nettle/nettle-3.10.2.tar.gz |
| GMP | 6.3.0 | https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.xz |
| libunistring | 1.4.2 | https://ftp.gnu.org/gnu/libunistring/libunistring-1.4.2.tar.gz |
| libgfortran・libquadmath（GCC AlmaLinux の差分を含むソースの包み） | 8.5.0-28.el8_10.alma.1 | https://repo.almalinux.org/vault/8/BaseOS/Source/Packages/gcc-8.5.0-28.el8_10.alma.1.src.rpm |
| Rust の crate（上の Rust の表の crate すべて） | 表の版 | https://static.crates.io/crates/ |

Sashimono 本体のソースは https://github.com/kagemorikosame/sashimono-edit にあります

## Qt を差し替える

Qt は LGPL-3.0 で使っています tar.gz は 1 つの実行ファイルへまとめる形ではなく、フォルダの形で
組み立てているので、Qt の部品（`_internal/PySide6/Qt/lib/libQt6*.so.6`）と PySide6 の部品は別の
ファイルのまま置かれています 使う人は、互換のある版の Qt や PySide6 に差し替えて動かせます
