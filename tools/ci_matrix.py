"""CI（.github/workflows/ci.yml）で、どの OS と Python をどう分けて走らせるかを決める（#687）

    .venv\\Scripts\\python.exe tools\\ci_matrix.py --event push

GitHub の matrix の形の JSON を出す ci.yml の中に式で書くと、組の数と走らせる台数がずれても
試験で見張れず、どこでも走らない試験があるのに CI が緑になる ここに置けば、組を合わせて全部に
なることを tests/test_ci_matrix.py が見る

依存を入れる前に走らせるので、標準の部品だけで書く
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence

#: 3.12 は pyproject が宣言している下限 ここで確かめないと宣言が嘘になる
#: 3.14 は実際に開発と配布に使う版
PYTHONS = ("3.12", "3.14")

#: main への push と手動で、macOS で回す Python 夜は :data:`PYTHONS` の全部を回す
#: 2 つとも push で回すと、同じ時に走れる台数の限られた macOS が倍要り、待ち時間が延びる
#: macOS の 3.12 だけの壊れ方は次の朝に分かればよい（本人の決定 2027-01-02）
#: push でも回すなら、ここを ``PYTHONS`` にする
MACOS_DAYTIME_PYTHONS = ("3.14",)

#: OS ごとに、試験を何台に分けるか（tests/parts.py） macOS は描く試験を CPU で描くので、1 台では
#: 2 時間を越える 1 組 30 分ほどになる数にしてある
PARTS = {"windows": 1, "ubuntu": 1, "macos": 4}

#: 実行機の名前 macOS は 15 に留める（#678） 26 の Apple silicon では、Qt 6.12 が GPU の無い機械の
#: OpenGL を壊れていると見て窓の GL（QOpenGLWidget）を断る 実行機に GPU は無いので、26 では
#: プレビューの試験が GL を使えないまま走る
RUNNERS = {"windows": "windows-latest", "ubuntu": "ubuntu-latest", "macos": "macos-15"}

#: 手動で Python を選ばない時の値 main への push と同じ組み合わせにする
AS_PUSH = "push"

Leg = dict[str, str | int]


def _name(system: str, python: str, part: int, count: int) -> str:
    """検査の名前

    Windows だけは ``verify (3.12)`` の形のまま変えない main の保護が必須の検査をこの名前で
    見ているので、変えると main へマージできなくなる ほかの OS は必須に含めない
    """
    if system == "windows":
        return f"verify ({python})"
    where = python if count == 1 else f"{python} {part}/{count}"
    return f"verify-{system} ({where})"


def _pythons(system: str, event: str, python: str) -> tuple[str, ...]:
    if python == "both":
        return PYTHONS
    if python != AS_PUSH:
        return (python,)
    return MACOS_DAYTIME_PYTHONS if system == "macos" and event != "schedule" else PYTHONS


def legs(
    event: str, *, system: str = "all", python: str = AS_PUSH, repeat: bool = False
) -> list[Leg]:
    """走らせる物の一覧 ``system`` と ``python`` と ``repeat`` は手動の実行の入力"""
    if system != "all":
        systems: tuple[str, ...] = (system,)
    elif event == "pull_request":
        # macOS の実行機は重いので、PR では走らせない（本人の決定 2026-12-16）
        systems = ("windows", "ubuntu")
    else:
        systems = tuple(PARTS)
    found: list[Leg] = []
    for one in systems:
        # 頼まれた試験だけを繰り返す回は分けない 名前も変える 同じ名前にすると、数本の試験が
        # 通っただけで必須の検査が緑になり、全部を通していない物を main へ入れられる
        count = 1 if repeat else PARTS[one]
        for version in _pythons(one, event, python):
            for part in range(1, count + 1):
                name = _name(one, version, part, count)
                found.append(
                    {
                        "name": f"repeat-{one} ({version})" if repeat else name,
                        "os": one,
                        "runner": RUNNERS[one],
                        "python": version,
                        "part": part,
                        "split": "" if count == 1 else f"{part}/{count}",
                        # ワークフローの段はこれで選ぶ 入力の字をそれぞれで見ると、空白だけを
                        # 書いた時に、ここは検証・あちらは繰り返しと読み、何も確かめずに落ちる
                        "repeat": repeat,
                    }
                )
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--event", required=True, help="GitHub の出来事の名前")
    # push や夜では手動の入力が空で渡るので、空は既定と同じに読む
    parser.add_argument("--os", default="", choices=["", "all", *PARTS])
    parser.add_argument("--python", default="", choices=["", AS_PUSH, "both", *PYTHONS])
    parser.add_argument("--tests", default="", help="繰り返す試験 空なら検証の全部")
    given = parser.parse_args(argv)
    chosen = legs(
        given.event,
        system=given.os or "all",
        python=given.python or AS_PUSH,
        repeat=bool(given.tests.strip()),
    )
    print(json.dumps({"include": chosen}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
