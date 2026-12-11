"""TypeScript の SDK が求める Node.js の下限が、置き場ごとに食い違っていないか（#586）

下限は脆弱性の修正版に合わせて上げる 上げるときに package.json だけを直すと、
lock・README・CI が古いまま残り、修正前の版で試したまま緑になる
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SDK = ROOT / "sdk" / "typescript"
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _floor() -> str:
    engines = json.loads((SDK / "package.json").read_text(encoding="utf-8"))["engines"]["node"]
    match = re.fullmatch(r">=(\d+\.\d+\.\d+)", engines)
    # 「26 以上」のような粗い書き方だと、同じ系列の修正前の版も通ってしまう
    assert match, f"engines.node は >=x.y.z の形で修正版を指す: {engines}"
    return match.group(1)


def test_the_lock_has_the_same_floor() -> None:
    # npm ci は lock の engines で確かめるので、package.json と違うと古い下限で入る
    lock = json.loads((SDK / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["packages"][""]["engines"]["node"] == f">={_floor()}"


def test_the_readme_names_the_floor() -> None:
    # 使う人が読むのは README の表 数字が古いと、修正前の版で足りると思わせる
    readme = (SDK / "README.md").read_text(encoding="utf-8")
    assert f"| 対応する Node.js | {_floor()} 以上" in readme


def test_ci_refuses_a_node_below_the_floor() -> None:
    # check-latest が無いとランナーに前から入っている古い版を使い、--engine-strict が無いと
    # 下限より古くても警告だけで通る どちらが欠けても、修正前の版で試したことに気付かない
    ci = CI.read_text(encoding="utf-8")
    major = _floor().split(".")[0]
    assert f'node-version: "{major}"' in ci
    assert "check-latest: true" in ci
    assert "npm ci --engine-strict" in ci
    # pwsh だと npm ci が断っても次の行へ進むので、止める段で止まらない
    sdk_step = ci.split("npm ci --engine-strict")[0].rsplit("- name:", 1)[1]
    assert "shell: bash" in sdk_step


# 5 系だけを指す書き方 ^5.x・^5.0.0・~5.9・5.x・>=5.0.0 <6.0.0 など
# 書き方が変わっただけで「広がった」と取ると、まだ 6 を受けないのに ignore を外せと言ってしまう
_ONLY_5 = re.compile(
    r"\s*(?:[\^~]?5(?:\.(?:\d+|x|\*)){0,2}|>=\s*5(?:\.(?:\d+|x|\*)){0,2}\s+<\s*6(?:\.0){0,2})\s*"
)


def _sdk_typescript_hold(dependabot: str) -> tuple[str, ...] | None:
    # npm の sdk/typescript の節の ignore にある typescript の項目の versions を返す
    # 項目が無ければ None ファイルのどこかに名前があるだけでは、別の節や allow に置いたり
    # versions を消したりしても通ってしまう
    sections = re.split(r"^\s*- package-ecosystem:", dependabot, flags=re.MULTILINE)
    npm = [s for s in sections if s.startswith(" npm") and 'directory: "/sdk/typescript"' in s]
    assert len(npm) == 1, "dependabot.yml に npm の sdk/typescript の節が 1 つだけある"
    # ignore: の塊だけを読む 塊は ignore: の行と、それより深い行か同じ深さの「- 」で始まる行
    # 空行とコメントだけの行は YAML では塊を切らないので読み飛ばす 止まると後ろの項目を見落とす
    # allow: などの同じ名前の項目を拾うと、止めていないのに止めていると取り違える
    block = re.search(
        r"^(?P<indent>[ ]*)ignore:[ ]*(?:#.*)?\n"
        r"(?P<body>(?:(?:(?P=indent)[ ]+\S|(?P=indent)- ).*\n?|[ ]*(?:#.*)?\n)*)",
        npm[0],
        flags=re.MULTILINE,
    )
    if block is None:
        return None
    # 項目ごとに読む 並び・行末のコメント・引用符の違いで読み落とすと、外し忘れを見逃す
    # 項目は「- dependency-name:」の行と、それより深く字下げされた続きの行
    item = re.search(
        r"^(?P<indent>[ ]*)- dependency-name:\s*[\"']?typescript[\"']?\s*(?:#.*)?\n"
        r"(?P<rest>(?:(?P=indent)[ ]+\S.*\n?|[ ]*(?:#.*)?\n)*)",
        block.group("body"),
        flags=re.MULTILINE,
    )
    if item is None:
        return None
    versions = re.search(r"^\s*versions:\s*\[([^\]]*)\]", item.group("rest"), flags=re.MULTILINE)
    # 名前だけで versions が無い項目は全部の版を止める 空で返し、6 以上だけでないと落とす
    if versions is None:
        return ()
    # 引用符を外して揃える 名前の側と同じく、単引用符と二重引用符のどちらでも読む
    return tuple(v.strip().strip("\"'") for v in versions.group(1).split(",") if v.strip())


def test_typescript_is_held_only_while_the_generator_needs_it() -> None:
    # Dependabot に TypeScript の 6 以上を出させていないのは、openapi-typescript の peer が 5 系
    # だけだから（#628） peer が広がったら外す 外し忘れると新しい TypeScript が届かないまま残る
    lock = json.loads((SDK / "package-lock.json").read_text(encoding="utf-8"))
    peer = lock["packages"]["node_modules/openapi-typescript"]["peerDependencies"]["typescript"]
    held = _sdk_typescript_hold((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    if all(_ONLY_5.fullmatch(part) for part in peer.split("||")):
        # 6.0.0 から上をすべて止める 狭いと、受け付けない版の PR が来て npm ci で落ちる
        assert held == (">=6.0.0",), f"6 以上を止めていない（今の versions: {held}）"
    else:
        assert held is None, (
            f"openapi-typescript の peer が {peer} に変わった 6 以上を受けるなら"
            " dependabot.yml の typescript の ignore を外して上げる"
            " 受けないなら、この試験の _ONLY_5 に書き方を足す（#628）"
        )


_NPM_HEAD = """version: 2
updates:
  - package-ecosystem: npm
    directory: "/sdk/typescript"
"""


@pytest.mark.parametrize(
    ("ignore", "held"),
    [
        (
            '    ignore:\n      - dependency-name: "typescript"\n        versions: [">=6.0.0"]\n',
            (">=6.0.0",),
        ),
        # 行末のコメント・先に別の依存・引用符の違いでも読める
        (
            "    ignore:\n      - dependency-name: vitest\n        versions: ['>=9']\n"
            "      - dependency-name: 'typescript'  # 理由\n"
            "        versions: ['>=6.0.0']  # 外す条件\n",
            (">=6.0.0",),
        ),
        # 項目を ignore: と同じ深さに書いても読める
        (
            '    ignore:\n    - dependency-name: "typescript"\n      versions: [">=6.0.0"]\n',
            (">=6.0.0",),
        ),
        # versions が無いと全部の版を止める 6 以上だけではないので空として返す
        ('    ignore:\n      - dependency-name: "typescript"\n', ()),
        (
            '    ignore:\n      - dependency-name: "typescript-eslint"\n'
            '        versions: [">=9"]\n',
            None,
        ),
        # allow: の同じ名前は止めていない ignore: より前にあっても、後ろの ignore: を読む
        (
            '    allow:\n      - dependency-name: "typescript"\n'
            '    ignore:\n      - dependency-name: "typescript"\n        versions: [">=6.0.0"]\n',
            (">=6.0.0",),
        ),
        ('    allow:\n      - dependency-name: "typescript"\n', None),
        # 空行とコメントだけの行が挟まっても、塊と項目を最後まで読む
        (
            "    ignore:\n\n      # 生成の道具の都合\n      - dependency-name: vitest\n\n"
            '      - dependency-name: "typescript"\n\n        versions: [">=6.0.0"]\n',
            (">=6.0.0",),
        ),
        ("", None),
    ],
)
def test_the_hold_reading(ignore: str, held: tuple[str, ...] | None) -> None:
    # 書き方の違いで止めているのを読み落とすと、peer が広がっても外し忘れに気付かない
    # 別の節（github-actions）に同じ名前があっても、npm の節のものとは取らない
    other = (
        '  - package-ecosystem: github-actions\n    directory: "/"\n'
        '    ignore:\n      - dependency-name: "typescript"\n        versions: [">=1"]\n'
    )
    assert _sdk_typescript_hold(_NPM_HEAD + ignore + other) == held


@pytest.mark.parametrize(
    ("peer", "only_5"),
    [
        ("^5.x", True),
        ("^5.0.0", True),
        ("~5.9", True),
        ("5.x", True),
        (">=5.0.0 <6.0.0", True),
        ("^5.x || ^6.x", False),
        (">=5", False),
        ("^7.0.0", False),
    ],
)
def test_the_peer_reading(peer: str, only_5: bool) -> None:
    # 書き方の違いで外し時を取り違えないか
    assert all(_ONLY_5.fullmatch(part) for part in peer.split("||")) is only_5


def test_the_floor_and_the_parts_are_kept_up_to_date() -> None:
    # 下限は node-floor.yml が、部品は Dependabot が上げる どちらかが外れると、修正版が出ても
    # 誰も気付かないまま古い版が残る
    workflow = (ROOT / ".github" / "workflows" / "node-floor.yml").read_text(encoding="utf-8")
    assert "tools/node_floor.py update" in workflow
    assert "schedule:" in workflow
    # GITHUB_TOKEN の PR では CI が走らず、main の保護が求める検査が付かないまま止まる
    assert "gh workflow run ci.yml" in workflow
    dependabot = (ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'directory: "/sdk/typescript"' in dependabot
    coderabbit = (ROOT / ".coderabbit.yaml").read_text(encoding="utf-8")
    assert '"github-actions[bot]"' in coderabbit
