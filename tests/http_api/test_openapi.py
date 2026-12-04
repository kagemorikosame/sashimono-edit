"""HTTP の API の仕様書（#507 FastAPI が作る物を正にする）

TypeScript の SDK の型は ``sdk/typescript/openapi.json`` から作る ここはその写しが今の仕様書と
同じか、仕様書が OpenAPI 3.1 として正しいか、操作の引数が契約のスキーマのままかを見る
"""

from __future__ import annotations

import copy
import inspect
import json
import re
from pathlib import Path
from typing import Any

from openapi_spec_validator import validate

from sashimono.ai import bridge
from sashimono.ai.operations import REGISTRY
from sashimono.ai.remote import EXPOSED
from sashimono.http_api.app import HTTP_DESCRIPTION_CHANGES, openapi_document, openapi_text
from sashimono.http_api.service import API_VERSION

ROOT = Path(__file__).resolve().parents[2]
#: SDK が型を作る元の写し（tools/http_api_openapi.py が書く）
TARGET = ROOT / "sdk" / "typescript" / "openapi.json"
#: 受け口そのものの道（操作ではない物）の operationId
SERVICE_IDS = {"api_info", "issue_nonce", "list_operations", "submit_job", "get_job", "cancel_job"}


def _document() -> dict[str, Any]:
    return openapi_document()


def test_the_sdk_copy_matches_the_live_document() -> None:
    """写しが古いと、TypeScript の型が通る要求を受け口が断る（消した引数・足した必須）
    操作を変えたら tools\\http_api_openapi.py で書き出し、sdk\\typescript で npm run generate
    """
    assert TARGET.read_text(encoding="utf-8") == openapi_text(_document())


def test_the_document_is_valid_openapi_3_1() -> None:
    """仕様書として読めないと、型を作る道具がどこかで黙って型を落とす"""
    document = _document()
    assert document["openapi"].startswith("3.1.")
    assert document["info"]["version"] == API_VERSION
    validate(document)


def test_every_exposed_operation_has_its_own_typed_path() -> None:
    """出した操作の道が欠けると HTTP から呼べず、
    出していない操作の道があると保存や取り消しまで呼べる
    """
    document = _document()
    exposed = {spec.name for spec in REGISTRY.specs(EXPOSED)}
    paths = {
        path.removeprefix("/v1/operations/")
        for path in document["paths"]
        if path.startswith("/v1/operations/")
    }
    assert paths == exposed
    assert "save_project" not in paths and "undo" not in paths


def test_request_bodies_are_the_contract_schemas_unchanged() -> None:
    """pydantic の型へ書き直すと、AI の道具と HTTP の引数が食い違う 仕様書を組む所がスキーマを
    書き換えると、AI に見せる道具のスキーマまで変わる
    """
    before = {spec.name: copy.deepcopy(spec.input_schema) for spec in REGISTRY.specs(EXPOSED)}
    document = _document()
    for name, schema in before.items():
        operation = document["paths"][f"/v1/operations/{name}"]["post"]
        body = operation["requestBody"]["content"]["application/json"]["schema"]
        assert body == schema, name
        assert operation["operationId"] == name
    after = {spec.name: spec.input_schema for spec in REGISTRY.specs(EXPOSED)}
    assert after == before


def test_operation_ids_are_unique_and_do_not_shadow_operations() -> None:
    """operationId が重なると、型を作る道具が片方のメソッドを黙って上書きする"""
    document = _document()
    ids = [
        operation["operationId"]
        for item in document["paths"].values()
        for operation in item.values()
    ]
    assert len(ids) == len(set(ids))
    assert set(ids) >= SERVICE_IDS
    assert not SERVICE_IDS & {operation.name for operation in REGISTRY}


def test_the_document_says_how_to_send_the_token() -> None:
    """合言葉の書き方が仕様書に無いと、型を作った道具や人が送り方を推し量るしかない"""
    document = _document()
    assert document["security"] == [{"signature": []}, {"bearer": []}]
    schemes = document["components"]["securitySchemes"]
    assert schemes["signature"]["name"] == "X-Sashimono-Signature"
    assert schemes["bearer"]["scheme"] == "bearer"
    assert "JobRequest" in document["components"]["schemas"]


def test_the_copy_is_plain_utf8_json() -> None:
    """日本語を \\u の形で書くと、差分を人が読めず、引数の説明の変わり目を見落とす"""
    text = TARGET.read_text(encoding="utf-8")
    assert "\\u3" not in text
    json.loads(text)


def test_the_http_descriptions_name_only_operations_http_can_call() -> None:
    """HTTP から呼べない操作（preview_frame・search_library など）へ案内すると、SDK の使い手が
    無い操作を探す 契約の説明に新しく呼べない操作の名前が入ったら、ここで落ちるので
    app.HTTP_DESCRIPTION_CHANGES で HTTP の説明だけを言い換える
    言い換えの元の文が契約から消えたら、言い換えが黙って効かなくなるので知らせる
    """
    document = _document()
    exposed = {spec.name for spec in REGISTRY.specs(EXPOSED)}
    hidden = {operation.name for operation in REGISTRY} - exposed
    named: dict[str, set[str]] = {}
    for name in exposed:
        description = document["paths"][f"/v1/operations/{name}"]["post"]["description"]
        words = set(re.findall(r"[A-Za-z0-9_]+", description))
        if words & hidden:
            named[name] = words & hidden
    assert named == {}
    for name, changes in HTTP_DESCRIPTION_CHANGES.items():
        spec = REGISTRY.find(name)
        assert spec is not None, name
        described = document["paths"][f"/v1/operations/{name}"]["post"]["description"]
        for before, after in changes:
            assert before in spec.description, (name, before)
            assert after in described, (name, after)


def test_the_shared_descriptions_are_unchanged() -> None:
    """HTTP 向けの言い換えが契約の説明まで書き換えると、外の AI（MCP）に見せる説明も変わる"""
    _document()
    for name, changes in HTTP_DESCRIPTION_CHANGES.items():
        spec = REGISTRY.find(name)
        assert spec is not None
        for before, _after in changes:
            assert before in spec.description, (name, before)


def test_the_effect_params_accept_any_keys() -> None:
    """params に任意の項目を許すと書かないと、仕様書から作る TypeScript の型が空の辞書になり、
    SDK から add_effect の初期値を 1 つも渡せない
    """
    document = _document()
    body = document["paths"]["/v1/operations/add_effect"]["post"]["requestBody"]
    params = body["content"]["application/json"]["schema"]["properties"]["params"]
    assert params["additionalProperties"] is True


def test_the_refusal_says_when_the_project_may_still_change() -> None:
    """編集を始めた後に待ち切れなかった断り（409）でも作品は変わりうる 仕様書に書かないと、
    呼ぶ側は作品が変わっていないと見て同じ編集を頼み直し、2 回入る
    書いた言い回しがブリッジの断りの文から消えたら、手掛かりが合わなくなるのでここで知らせる
    """
    document = _document()
    phrase = "頼んだ操作は動き始めていて"
    for name in {spec.name for spec in REGISTRY.specs(EXPOSED)}:
        responses = document["paths"][f"/v1/operations/{name}"]["post"]["responses"]
        assert phrase in responses["409"]["description"], name
    assert phrase in inspect.getsource(bridge)
