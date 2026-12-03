r"""HTTP の API（#507）の仕様書を TypeScript の SDK の置き場へ書き出す

    .venv\Scripts\python.exe tools\http_api_openapi.py          書き出す
    .venv\Scripts\python.exe tools\http_api_openapi.py --check  食い違えば 1 で終わる

仕様書は FastAPI が作る物が正（:func:`sashimono.http_api.app.openapi_document`）
``sdk/typescript/openapi.json`` はその写しで、TypeScript の型（``src/schema.ts``）の元
操作の引数を変えたら、これで書き出してから ``npm run generate`` で型を作り直す
写しが古いままだと、TypeScript の型は通るのに受け口が断る要求を SDK が組む
（``tests/http_api/test_openapi.py`` と SDK の Vitest の契約試験が見張る）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

#: 書き出す先 SDK はここから型を作る
TARGET = ROOT / "sdk" / "typescript" / "openapi.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="書かずに、写しが今の仕様書と同じかを見る"
    )
    options = parser.parse_args(argv)

    from sashimono.http_api.app import openapi_text

    text = openapi_text()
    if options.check:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != text:
            print(
                f"{TARGET} が今の仕様書と違います tools\\http_api_openapi.py で書き出し、"
                "sdk\\typescript で npm run generate を走らせてください",
                file=sys.stderr,
            )
            return 1
        print("仕様書の写しは最新です")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text, encoding="utf-8", newline="\n")
    print(f"書き出しました: {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
