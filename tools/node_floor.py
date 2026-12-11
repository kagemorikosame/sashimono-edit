r"""TypeScript の SDK が求める Node.js の下限を、同じ系列の最新の脆弱性の修正版へ上げる（#586）

    .venv\Scripts\python.exe tools\node_floor.py check     # 今の下限と、上げる先があるかを出す
    .venv\Scripts\python.exe tools\node_floor.py update    # 上げる先があれば 3 か所を書き換える
    .venv\Scripts\python.exe tools\node_floor.py local     # 手元の Node.js が下限に届くか

下限は ``sdk/typescript/package.json`` の ``engines.node`` lock の同じ欄、
SDK の README の「対応する Node.js」の 3 か所に書く Dependabot は部品の版は上げるが
``engines`` は上げないので、修正版が出ても下限は古いまま残り、修正前の版で使い続ける人と
CI を止められない 週に 1 度の GitHub Actions（``.github/workflows/node-floor.yml``）が
``update`` を走らせ、書き換えがあれば PR を出す

上げるのは同じ大きな版（26 なら 26.x.y）の中だけ 次の LTS（28 など）へ移るかは
使う機能と CI の都合で人が決めるので、ここでは選ばない
版の一覧は Node.js の公式（nodejs.org/dist/index.json）の ``security`` の印で見る
標準の部品だけで書くのは、CI で Python の依存を入れずに走らせるため
"""

from __future__ import annotations

import argparse
import http.client
import io
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
INDEX_URL = "https://nodejs.org/dist/index.json"
#: SDK の中で下限を書く場所（ROOT からの相対）
PACKAGE = Path("sdk/typescript/package.json")
LOCK = Path("sdk/typescript/package-lock.json")
README = Path("sdk/typescript/README.md")
#: README の表の行の頭 数字の後ろの文は書き換えない
README_ROW = "| 対応する Node.js | {version} 以上"

Version = tuple[int, int, int]


@dataclass(frozen=True)
class Release:
    version: Version
    date: str

    @property
    def text(self) -> str:
        return ".".join(map(str, self.version))


def parse_version(text: str) -> Version:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if not match:
        raise ValueError(f"x.y.z の形の版ではない: {text}")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def current_floor(root: Path) -> Version:
    engines = json.loads((root / PACKAGE).read_text(encoding="utf-8"))["engines"]["node"]
    if not engines.startswith(">="):
        # 「26 以上」のような粗い書き方は同じ系列の修正前の版も通すので、ここでは扱わない
        raise ValueError(f"engines.node は >=x.y.z の形で書く: {engines}")
    return parse_version(engines.removeprefix(">="))


def security_releases(index: list[dict[str, Any]], major: int) -> list[Release]:
    """同じ大きな版の、脆弱性の修正の印が付いた版を古い順に返す"""
    found = []
    marked = 0
    for entry in index:
        if isinstance(entry.get("security"), bool):
            marked += 1
        try:
            version = parse_version(str(entry.get("version", "")))
        except ValueError:
            # 夜間版などの形の違う物は、下限の候補にしない
            continue
        if version[0] == major and entry.get("security") is True:
            found.append(Release(version, str(entry.get("date", ""))))
    if index and marked == 0:
        # 一覧の形が変わって印の欄が無くなると、どの版も修正版に見えず「上げる先は無い」で
        # 黙って終わり続ける 形が違うときは落として、週に 1 度の実行の失敗で知らせる
        raise ValueError("版の一覧に security の欄が 1 つも無い（一覧の形が変わった）")
    return sorted(found, key=lambda release: release.version)


def newer_fixes(index: list[dict[str, Any]], floor: Version) -> list[Release]:
    """今の下限より新しい修正版 空なら上げる先は無い"""
    return [release for release in security_releases(index, floor[0]) if release.version > floor]


def _replaced(path: Path, old: str, new: str) -> tuple[bytes, bytes]:
    """書き換える前と後の中身 書くのは 3 つとも作れてから"""
    before = path.read_bytes()
    text = before.decode("utf-8")
    if text.count(old) != 1:
        # 2 か所以上や 0 か所だと、どれが下限か分からない 黙って書くと別の部品の欄を変える
        raise ValueError(f"{path} に {old!r} がちょうど 1 つでない（{text.count(old)} 個）")
    return before, text.replace(old, new).encode("utf-8")


def write_floor(root: Path, old: Version, new: Version) -> None:
    """3 か所を、全部書けたときだけ書き換えた状態にする

    途中で落ちて package.json だけが上がると、次に走らせたときは package.json の下限を
    今の下限として読み、「上げる先は無い」で終わる README と lock は古いまま直らない
    そこで先に 3 つとも置き換えを作って確かめ、書く途中で落ちたら書いた物を元へ戻す
    戻すのにも失敗したら、どれが半端かを例外に書く
    """
    before = ".".join(map(str, old))
    after = ".".join(map(str, new))
    engines = (f'"node": ">={before}"', f'"node": ">={after}"')
    readme = (README_ROW.format(version=before), README_ROW.format(version=after))
    plan = {
        root / PACKAGE: _replaced(root / PACKAGE, *engines),
        root / LOCK: _replaced(root / LOCK, *engines),
        root / README: _replaced(root / README, *readme),
    }
    lock = json.loads(plan[root / LOCK][1].decode("utf-8"))
    if lock["packages"][""]["engines"]["node"] != f">={after}":
        # 置き換えた欄が npm の読む欄（lock の頭の engines）でなかった
        raise ValueError("lock の頭の engines を書き換えられない")
    written: list[Path] = []
    try:
        for path, (_, content) in plan.items():
            _write_whole(path, content)
            written.append(path)
    except OSError as error:
        broken: list[str] = []
        for path in written:
            try:
                _write_whole(path, plan[path][0])
            except OSError:
                broken.append(str(path))
        if broken:
            # 戻せなかった物を黙ると、半端な下限のまま次の回が「上げる先は無い」で終わる
            raise OSError(f"書き換えに失敗し、元へ戻せなかった: {'、'.join(broken)}") from error
        raise


def _write_whole(path: Path, content: bytes) -> None:
    """隣の一時ファイルに書き切ってから入れ替える

    そのまま書くと、切り詰めた後で落ちたときにファイルが壊れたまま残る Path.replace は
    同じフォルダの中なら一度に入れ替わるので、ファイルは前か後のどちらかの中身になる
    """
    temporary = path.with_name(path.name + ".node-floor.tmp")
    try:
        temporary.write_bytes(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def check_local(root: Path) -> int:
    """手元の Node.js が下限に届いているか（tools/verify.py の 1 段）

    CI は npm ci --engine-strict で落とすが、手元の verify.py にも同じ検査が無いと、
    修正前の Node.js で SDK を試したまま「すべて通過」と出る
    見るのは SDK の部品を入れた木（node_modules がある）だけ CI では verify.py を
    Node.js を入れる前に走らせ、ランナーに前から入っている別の系列の版がここで引っかかる
    """
    if not (root / PACKAGE).parent.joinpath("node_modules").is_dir():
        print("SDK の部品が入っていないので飛ばす（npm ci の後に確かめる）")
        return 0
    floor = current_floor(root)
    node = shutil.which("node")
    if node is None:
        print("SDK の部品は入っているのに node が見つからない")
        return 1
    output = subprocess.run(
        [node, "--version"], capture_output=True, text=True, check=False, timeout=60
    ).stdout
    version = parse_version(output)
    print(f"手元の Node.js {'.'.join(map(str, version))} 下限 {'.'.join(map(str, floor))}")
    if version < floor:
        print("下限より古い Node.js で SDK を試している 修正版へ上げてから npm ci し直す")
        return 1
    return 0


def pull_request_body(old: Version, fixes: list[Release]) -> str:
    """出す PR の本文 句点を使わない決まりに合わせる"""
    newest = fixes[-1]
    lines = [
        "## 何を変えたか",
        "",
        f"TypeScript の SDK が求める Node.js の下限を {'.'.join(map(str, old))} から"
        f" {newest.text} へ上げた（package.json の engines・lock・SDK の README）",
        "",
        "## なぜ",
        "",
        "下限より新しい脆弱性の修正版が出たため 修正前の版で使い続ける人と CI を残さない",
        "",
        "| 版 | 日付 | 告知 |",
        "|---|---|---|",
    ]
    for release in fixes:
        lines.append(
            f"| {release.text} | {release.date} |"
            f" https://nodejs.org/en/blog/release/v{release.text} |"
        )
    lines += [
        "",
        "## 確かめること",
        "",
        "- CI の「SDK の型検査と Vitest」が通る（`npm ci --engine-strict` で新しい下限を確かめる）",
        "- 告知の直った CVE に、SDK の使い方に関わる物があれば README の訳に足す",
        "",
        "週に 1 度の `.github/workflows/node-floor.yml` が"
        " `tools/node_floor.py update` で作った PR",
        "ボットの PR なので CodeRabbit は審査しない"
        " 確かめ方は docs/development.md の「Dependabot の PR」",
    ]
    return "\n".join(lines) + "\n"


#: 版の一覧を取り直すまでに待つ秒 一時的な不調で週に 1 度の確かめを 1 回分落とさないため
RETRY_SECONDS = (10.0, 30.0)


def _fetch(source: str) -> Any:
    request = urllib.request.Request(source, headers={"User-Agent": "sashimono-node-floor"})
    for wait in (*RETRY_SECONDS, None):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.load(response)
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            # urllib の失敗（時間切れ・接続の失敗・5xx）は OSError の仲間 本文が途中で切れると
            # IncompleteRead（HTTPException の仲間）か、長さの無い応答なら JSON の読み損ねになる
            # 取り直しても駄目なら上げ直し、実行の失敗として知らせる
            if wait is None:
                raise
            time.sleep(wait)
    raise AssertionError("ここには来ない")


def load_index(source: str) -> list[dict[str, Any]]:
    if source.startswith("https://"):
        data = _fetch(source)
    else:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("版の一覧が配列でない")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["check", "update", "local"])
    parser.add_argument("--index", default=INDEX_URL, help="版の一覧の URL かファイル（試験用）")
    parser.add_argument("--root", type=Path, default=ROOT, help="書き換えるリポジトリの頭")
    parser.add_argument("--github-output", type=Path, help="GitHub Actions の出力のファイル")
    parser.add_argument("--body", type=Path, help="PR の本文を書くファイル")
    args = parser.parse_args(argv)
    if args.command == "local":
        return check_local(args.root)

    floor = current_floor(args.root)
    fixes = newer_fixes(load_index(args.index), floor)
    print(f"今の下限 {'.'.join(map(str, floor))}")
    if not fixes:
        print("上げる先は無い（同じ系列で、より新しい脆弱性の修正版が無い）")
        return 0
    newest = fixes[-1]
    print(f"上げる先 {newest.text}（{newest.date}）")
    if args.command == "check":
        return 0

    write_floor(args.root, floor, newest.version)
    print("package.json・lock・README を書き換えた")
    if args.body:
        args.body.write_bytes(pull_request_body(floor, fixes).encode("utf-8"))
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write(f"version={newest.text}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
