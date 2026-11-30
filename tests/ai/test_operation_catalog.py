"""操作の一覧の写し（#503）

操作を分野ごとのモジュールへ切り出しても、AI と外の受け口（MCP・CLI・HTTP #559 #505 #507）に
見える物は 1 つも変えない 名前・説明・引数のスキーマ・安全の印・外へ送る物を JSON に写して
持ち、今の一覧と突き合わせる

写しを持たずに「数が同じ」だけを見ると、切り出しで説明の 1 語や ``writes`` の 1 つが落ちても
気付けない ``writes`` が落ちると確かめの窓を出さずに作品を変え、``sends`` が落ちると同意を
取らずに外へ送る

わざと変えたときは、次で写しを書き直してから差分を読んで確かめる

```
$env:SASHIMONO_WRITE_OPERATION_CATALOG = "1"
.venv\\Scripts\\python.exe -m pytest tests/ai/test_operation_catalog.py
Remove-Item Env:SASHIMONO_WRITE_OPERATION_CATALOG
```
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from sashimono.ai.operations import OPERATIONS, Operation

#: 写しの置き場 差分が読めるよう、名前の順を変えずに 1 操作ずつ並べる
CATALOG = Path(__file__).with_name("operation_catalog.json")


def record(operation: Operation) -> dict[str, Any]:
    """1 操作の外から見える物 中身の関数（handler）の場所は切り出しで変わるので写さない

    確かめの口（consent・approved・asks_first・下見の reader）は有無だけを写す 関数の
    場所は変わってよいが、無くなると確かめの窓を出さずに動く
    """
    preview = operation.preview
    return {
        "name": operation.name,
        "description": operation.description,
        "schema": operation.schema,
        "safety": str(operation.safety),
        "writes": operation.writes,
        "asks": operation.asks,
        "irreversible": operation.irreversible,
        "edits": operation.edits,
        "frames_elsewhere": operation.frames_elsewhere,
        "labels": operation.labels,
        "sends": sorted(str(kind) for kind in operation.sends),
        "hidden": sorted(str(kind) for kind in operation.hidden),
        "name_keys": sorted(operation.name_keys),
        "consent": operation.consent is not None,
        "approved": operation.approved is not None,
        "asks_first": operation.asks_first is not None,
        "preview": None
        if preview is None
        else {
            "source": str(preview.source),
            "text_keys": sorted(preview.text_keys),
            "reader": preview.reader is not None,
        },
    }


def current() -> list[dict[str, Any]]:
    return [record(operation) for operation in OPERATIONS]


def _text(records: list[dict[str, Any]]) -> str:
    return json.dumps(records, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def _write(text: str) -> None:
    """仮のファイルへ書いてから置き換える

    並べて走らせたほかの試験に書きかけの写しを見せない"""
    partial = CATALOG.with_name(f"{CATALOG.name}.{os.getpid()}.tmp")
    partial.write_text(text, encoding="utf-8", newline="\n")
    partial.replace(CATALOG)


class TestCatalog:
    def test_the_operations_match_the_recorded_catalog(self) -> None:
        """切り出しで操作の名前・説明・スキーマ・安全の印が変わると、AI と外の受け口が
        前と同じ呼び方で呼べなくなるか、確かめの窓や送る前の同意を通らずに動く"""
        records = current()
        if os.environ.get("SASHIMONO_WRITE_OPERATION_CATALOG"):
            _write(_text(records))
        recorded = json.loads(CATALOG.read_text(encoding="utf-8"))
        assert [entry["name"] for entry in records] == [entry["name"] for entry in recorded], (
            "操作の名前か並びが写しと違います"
        )
        for now, before in zip(records, recorded, strict=True):
            assert now == before, f"{now['name']} が写しと違います"

    def test_the_catalog_is_written_in_a_stable_form(self) -> None:
        # 書き方が揺れると、中身が同じでも書き直すたびに差分が出て、本当の変化が埋もれる
        # 1 度だけ読む 書き直しを並べて走らせたとき、2 度読むと別の版どうしを比べてしまう
        text = CATALOG.read_text(encoding="utf-8")
        assert text == _text(json.loads(text))
