"""編集操作の共通の契約（#503）

アプリの中の MCP と、これから作る外の受け口（標準入出力の MCP #559・CLI #505・HTTP #507）が、
同じ登録・検証・実行・承認の道を通ることを見る 受け口ごとに道が分かれると、ある受け口だけ
確かめの窓を通らずに作品を変えたり、出していないはずの操作を名前で呼べたりする
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from typing import Any

import pytest

# jsonschema は型の情報を持たない 型だけのために types-jsonschema を dev に足すより、使うのが
# check_schema 1 つなので、ここだけ型を見ない
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from openapi_spec_validator import validate

from sashimono.ai.bridge import Approval, EditorBridge
from sashimono.ai.contract import (
    ArgumentError,
    Gate,
    Operation,
    Registry,
    Reply,
    Status,
    allowing,
    check_arguments,
    read_only,
    run,
    spec_of,
)
from sashimono.ai.host import EditorHost, ToolError
from sashimono.ai.operations import OPERATIONS, QUIET_READS, REGISTRY, find_operation
from sashimono.ai.ops import subtitles
from sashimono.ai.ops.common import STRUCTURE, schema, string
from sashimono.ai.outbound import ASKED, Outbound, SendChoice
from sashimono.ai.safety import Safety
from tests.ai.conftest import FakeHost, allow_sending
from tests.waiting import wait_until


def _operation(name: str) -> Operation:
    found = find_operation(name)
    assert found is not None
    return found


def _echo(name: str = "echo", *, required: list[str] | None = None) -> Operation:
    """引数をそのまま返す読み取りの操作 契約の形だけを見るための物"""

    def handler(host: EditorHost, arguments: dict[str, Any]) -> object:
        del host
        return dict(arguments)

    return Operation(
        name=name,
        description="引数を返す",
        schema=schema({"text": string("返す文")}, required),
        handler=handler,
        sends=STRUCTURE,
    )


def _never(operation: Operation, arguments: dict[str, Any]) -> object:
    raise AssertionError(f"{operation.name} は動かないはず（{arguments}）")


class TestRegistry:
    def test_the_app_registry_holds_every_operation_in_order(self) -> None:
        """登録と一覧が食い違うと、AI に見せた道具が外の受け口からは呼べない（または逆）"""
        assert [operation.name for operation in REGISTRY] == [
            operation.name for operation in OPERATIONS
        ]
        assert all(REGISTRY.find(operation.name) is operation for operation in OPERATIONS)

    def test_a_repeated_name_is_refused_when_registering(self) -> None:
        # 通すと、同じ名前の 2 つ目へはどの受け口からも届かず、頼んだのと別の操作が走る
        with pytest.raises(ValueError, match="重なって"):
            Registry([_echo(), _echo()])

    def test_an_unknown_name_is_refused_without_running_anything(self) -> None:
        # 壊れると、知らない名前で受け口が落ちるか、何かを動かしてしまう
        reply = Registry([_echo()]).call("missing", {}, _never)
        assert reply.status is Status.UNKNOWN
        assert "missing" in reply.message

    def test_a_hidden_operation_reads_like_an_unknown_name(self) -> None:
        """読み取りだけを出す受け口（#559）で、変える操作を名前を知っていれば呼べてしまう
        断りの文が違うと、出していない操作の名前を外から探り当てられる"""
        registry = Registry([_echo("shown"), _echo("hidden")])

        def exposed(operation: Operation) -> bool:
            return operation.name == "shown"

        hidden = registry.call("hidden", {}, _never, exposed)
        missing = registry.call("nothing", {}, _never, exposed)
        assert hidden.status is missing.status is Status.UNKNOWN
        assert hidden.message.replace("hidden", "") == missing.message.replace("nothing", "")
        assert [spec.name for spec in registry.specs(exposed)] == ["shown"]


class TestCheckArguments:
    def test_arguments_that_are_not_an_object_are_refused(self) -> None:
        # 通すと、配列や文字を辞書と思って読む handler が、分からない例外で落ちる
        with pytest.raises(ArgumentError, match="JSON の object"):
            check_arguments(_echo(), ["text"])
        with pytest.raises(ArgumentError, match="null"):
            check_arguments(_echo(), None)

    def test_a_missing_required_argument_is_named(self) -> None:
        # 名前を書かないと、受け口の呼び手（AI や CLI の人）が何を足せばよいか分からない
        with pytest.raises(ArgumentError, match="足りない引数があります: text"):
            check_arguments(_echo(required=["text"]), {})

    def test_an_unknown_argument_is_refused_with_the_known_ones(self) -> None:
        """綴りを違えた引数を黙って捨てると、頼んだ絞り込みが効かずに広い相手へ効く
        （media_ids と書いて全部の素材の字幕が置き換わる）"""
        with pytest.raises(ArgumentError) as caught:
            check_arguments(_operation("replace_subtitle_text"), {"pairs": [], "media_ids": "m"})
        assert "media_ids" in str(caught.value)
        assert "使える引数: pairs, media_id, audio" in str(caught.value)

    def test_values_are_left_to_the_operation(self) -> None:
        """型まで契約で見ると、同じ誤りに受け口ごとに違う文が返り、操作が書いた直し方
        （true か false で渡す など）が AI に届かない"""
        arguments = {"media_id": 1, "fit_voice": "false"}
        checked = check_arguments(_operation("retime_subtitles"), arguments)
        assert checked == arguments
        # 写しを返す 受け口が持つ辞書を操作が書き換えると、記録や再送で別の引数になる
        assert checked is not arguments

    def test_a_refusal_is_still_a_tool_error(self) -> None:
        # 前からの受け口（アプリの中の MCP）は ToolError を断りとして返す 別の例外にすると、
        # 引数の誤りで会話そのものが落ちる
        assert issubclass(ArgumentError, ToolError)


class TestRun:
    def test_a_result_comes_back_as_ok(self, host: FakeHost) -> None:
        # 壊れると、受け口が結果と断りを見分けられず、成功を失敗として AI に返す
        def direct(operation: Operation, arguments: dict[str, Any]) -> object:
            return operation(host, arguments)

        reply = run(_echo(), {"text": "や"}, direct)
        assert reply == Reply(Status.OK, value={"text": "や"})
        assert reply.ok

    @pytest.mark.parametrize(
        "error", [ToolError("断る"), ValueError("断る"), KeyError("断る")], ids=repr
    )
    def test_refusals_become_refused(self, error: Exception) -> None:
        """編集のコマンドが弾いた ValueError と KeyError も断りにする 前からの MCP の受け口と
        同じ 落とすと、引数の値の誤り 1 つで外の受け口のプロセスが止まる"""

        def refuse(operation: Operation, arguments: dict[str, Any]) -> object:
            raise error

        reply = run(_echo(), {}, refuse)
        assert reply.status is Status.REFUSED
        assert "断る" in reply.message

    def test_other_errors_are_not_hidden(self) -> None:
        # 包むと、作りの誤りが「断られた」に見え、受け口ごとに握りつぶされて直されない
        def broken(operation: Operation, arguments: dict[str, Any]) -> object:
            raise RuntimeError("作りの誤り")

        with pytest.raises(RuntimeError):
            run(_echo(), {}, broken)

    def test_invalid_arguments_never_reach_the_bridge(self) -> None:
        # 届くと、形の合わない引数で確かめの窓が出て、人が許した後に断るだけになる
        reply = run(_echo(required=["text"]), {}, _never)
        assert reply.status is Status.INVALID


class TestSpecs:
    @pytest.mark.parametrize(
        ("name", "gate"),
        [
            ("get_project", Gate.NONE),
            ("split_clip", Gate.UNDOABLE),
            ("ungroup_clips", Gate.ASK_FIRST),
            ("save_project", Gate.EVERY_TIME),
            ("ask_user", Gate.QUESTION),
        ],
    )
    def test_the_gate_follows_the_safety_marks(self, name: str, gate: Gate) -> None:
        """受け口が確かめの種類を読み違えると、取り消せない保存を「自動で承認」で省ける物と
        見せ、待っている間の案内（窓が出ている・答えを待っている）を誤る"""
        assert spec_of(_operation(name)).gate is gate

    def test_the_spec_shows_the_schema_as_it_is(self) -> None:
        # 書き換えて見せると、AI が読む引数と外の受け口が受ける引数が食い違う
        operation = _operation("set_subtitle_text")
        spec = spec_of(operation)
        assert spec.input_schema is operation.schema
        assert spec.as_json() == {
            "name": "set_subtitle_text",
            "description": operation.description,
            "input_schema": operation.schema,
            "safety": "undoable",
            "gate": "undoable",
            "asks_to_send": ["text"],
        }

    def test_the_spec_carries_no_way_to_run(self) -> None:
        # 持たせると、受け口の層で handler を直に呼べて、承認と取り消しの段を飛ばせる
        spec = spec_of(_operation("split_clip"))
        assert not any(callable(getattr(spec, name)) for name in spec.__slots__)


class TestReadOnlyExposure:
    def test_read_only_leaves_out_writing_and_asking(self) -> None:
        """区分で絞る所が変える操作を通すと、確かめの窓の出ない外から作品を変えられる
        質問の道具が混ざると、答えの来ない問いで待ち続ける"""
        shown = {spec.name for spec in REGISTRY.specs(read_only)}
        expected = {
            operation.name
            for operation in OPERATIONS
            if not operation.writes and not operation.asks
        }
        assert shown == expected
        assert "ask_user" not in shown
        assert not any(spec.writes for spec in REGISTRY.specs(read_only))
        assert all(spec.safety is Safety.READ_ONLY for spec in REGISTRY.specs(read_only))

    def test_a_writing_operation_cannot_be_called_by_name(self) -> None:
        # 名前を知っていれば呼べると、一覧に出さないだけの見せかけの守りになる
        reply = REGISTRY.call("set_subtitle_text", {}, _never, allowing(QUIET_READS))
        assert reply.status is Status.UNKNOWN

    def test_reads_that_change_shared_state_are_not_shown(self) -> None:
        """copy_clips は区分が読み取りでも、人と分け合うコピーの置き場を書き換える 外から
        呼べると、人が次に Ctrl+V したとき自分のコピーではなく外の AI のクリップが貼られる
        選択と再生ヘッドを動かす道具も同じく、人の見ている画面を外から変えてしまう"""
        exposed = allowing(QUIET_READS)
        shown = {spec.name for spec in REGISTRY.specs(exposed)}
        assert "get_project" in shown
        for name in ("copy_clips", "select_clips", "seek", "detect_scenes", "ask_user"):
            assert name not in shown
            assert REGISTRY.call(name, {}, _never, exposed).status is Status.UNKNOWN

    def test_every_quiet_read_is_a_registered_read(self) -> None:
        # 綴りを違えると、出したつもりの道具が出ない 変える道具に変わったら黙って出さない
        for name in QUIET_READS:
            operation = REGISTRY.find(name)
            assert operation is not None, name
            assert read_only(operation), name

    @pytest.mark.parametrize("name", sorted(QUIET_READS))
    def test_a_quiet_read_changes_nothing(self, host: FakeHost, name: str) -> None:
        """出してよいと挙げた道具が作品・選択・再生ヘッド・コピーの置き場のどれかを変えると、
        外から読んだだけで人の編集画面が変わる"""
        clip = host.document.project.timeline.tracks[0].clips[0].id
        host.select_clip(clip)
        before = (
            host.document.project,
            host.document.undo_label,
            host.playhead,
            host.selected_clips,
            host.clipboard,
            host.active_scene,
        )
        _operation(name)(host, {})
        after = (
            host.document.project,
            host.document.undo_label,
            host.playhead,
            host.selected_clips,
            host.clipboard,
            host.active_scene,
        )
        assert after == before


class TestSubtitleModule:
    def test_every_subtitle_operation_is_registered_once(self) -> None:
        # 抜けると、切り出した操作が AI からも外からも呼べなくなる 2 度入ると登録で落ちる
        names = [operation.name for operation in OPERATIONS]
        for operation in subtitles.OPERATIONS:
            assert names.count(operation.name) == 1
            assert REGISTRY.find(operation.name) is operation

    def test_the_subtitle_operations_are_undoable_edits(self) -> None:
        """字幕を直す操作が読み取りに見えると、確かめの窓を出さずに字幕を書き換え、
        外の受け口の読み取りの一覧（#559）にも出てしまう"""
        for operation in subtitles.OPERATIONS:
            assert operation.safety is Safety.UNDOABLE
            assert spec_of(operation).gate is Gate.UNDOABLE

    def test_the_schemas_do_not_share_a_dictionary(self) -> None:
        # 使い回すと、受け口が 1 つの操作のスキーマに説明を足しただけで、ほかの操作も変わる
        audios = [
            operation.schema["properties"]["audio"]
            for operation in subtitles.OPERATIONS
            if "audio" in operation.schema["properties"]
        ]
        assert len({id(entry) for entry in audios}) == len(audios)


def _call_on_ai_thread(
    bridge: EditorBridge,
    name: str,
    arguments: object,
    reply: Callable[[Approval], bool] | None = None,
) -> tuple[Reply, list[Approval]]:
    """外の受け口のつもりで、AI のスレッドから名前で呼ぶ このスレッドは画面のスレッドの役"""
    done = threading.Event()
    box: dict[str, Reply] = {}
    errors: list[BaseException] = []
    seen: list[Approval] = []

    def call() -> None:
        try:
            box["reply"] = REGISTRY.call(name, arguments, bridge.invoke)
        except BaseException as exc:
            # 契約が包まない例外（作りの誤り）は試験の本体で投げ直す 捨てると box が空のまま
            # KeyError で落ち、どの道具のどんな例外かが記録に残らない
            errors.append(exc)
        finally:
            done.set()

    def step() -> None:
        bridge.pump()
        approval = bridge.take_approval()
        if approval is not None:
            seen.append(approval)
            if reply is not None and reply(approval):
                approval.allow()
            else:
                approval.deny()

    threading.Thread(target=call, daemon=True).start()
    wait_until(done.is_set, f"{name} の呼び出し", step=step)
    bridge.pump()
    if errors:
        raise errors[0]
    return box["reply"], seen


def _first_text(host: FakeHost) -> str:
    transcript = host.document.project.media[0].transcript
    assert transcript is not None
    return transcript.segments[0].text


def _subtitle_arguments(host: FakeHost, text: str) -> dict[str, Any]:
    media = host.document.project.media[0]
    assert media.transcript is not None
    return {
        "media_id": str(media.id),
        "segment_id": str(media.transcript.segments[0].id),
        "text": text,
    }


class TestThroughTheBridge:
    def test_an_edit_by_name_goes_through_approval_and_undo(self, host: FakeHost) -> None:
        """外の受け口から呼んだ編集が確かめの窓を通らないと、人の知らない間に字幕が変わる
        取り消しの段に載らないと、Ctrl+Z で戻せない"""
        bridge = allow_sending(EditorBridge(host))
        before = _first_text(host)
        reply, seen = _call_on_ai_thread(
            bridge, "set_subtitle_text", _subtitle_arguments(host, "直した"), lambda _a: True
        )
        assert reply.status is Status.OK, reply.message
        assert [approval.tool for approval in seen] == ["set_subtitle_text"]
        assert _first_text(host) == "直した"
        host.undo()
        assert _first_text(host) == before

    def test_a_denied_edit_changes_nothing(self, host: FakeHost) -> None:
        # 壊れると、人が断ったのに外の受け口から呼んだ編集だけが通る
        bridge = allow_sending(EditorBridge(host))
        before = _first_text(host)
        reply, seen = _call_on_ai_thread(
            bridge, "set_subtitle_text", _subtitle_arguments(host, "勝手に"), lambda _a: False
        )
        assert reply.status is Status.REFUSED
        assert len(seen) == 1
        assert _first_text(host) == before

    def test_malformed_arguments_are_refused_before_asking(self, host: FakeHost) -> None:
        # 窓を出してから断ると、人が許したのに何も起きない
        bridge = allow_sending(EditorBridge(host))
        before = _first_text(host)
        arguments = _subtitle_arguments(host, "直した") | {"segment": "綴り違い"}
        reply, seen = _call_on_ai_thread(bridge, "set_subtitle_text", arguments, lambda _a: True)
        assert reply.status is Status.INVALID
        assert seen == []
        assert _first_text(host) == before

    def test_sending_is_still_asked_for_outside_callers(self, host: FakeHost) -> None:
        """字幕の本文を送らないと決めた人の所で、外の受け口から呼べば本文を送れてしまうと、
        送る前の同意（#342）が受け口によって抜ける"""
        bridge = EditorBridge(host, auto_approve=True)
        bridge.set_send_choices(
            dict.fromkeys(ASKED, SendChoice.ALLOW) | {Outbound.TEXT: SendChoice.DENY}
        )
        before = _first_text(host)
        reply, _seen = _call_on_ai_thread(
            bridge, "set_subtitle_text", _subtitle_arguments(host, "送る"), lambda _a: True
        )
        assert reply.status is Status.REFUSED
        assert _first_text(host) == before


# --- OpenAPI へ書き出せるか（#507 FastAPI の仕様書に載せる） ---

#: OpenAPI 3.0 の Schema Object と 3.1（JSON Schema 2020-12）の両方で同じ意味になる語
#: これより外の語（type の配列・null・const・$ref・prefixItems など）は 3.0 と 3.1 で書き方が違い、
#: FastAPI の版や TypeScript の型を作る道具によって読み方が割れる 使うなら書き出し方を決めてから
#: 語の意味はそろうが、値の決まりは 3.0 の方が狭い（空の required を認めない） 3.0 へ出すときは
#: 書き出す所で空の required を省く（docs/development.md） ここで見るのは 3.1 へそのまま出せること
PORTABLE_KEYWORDS = frozenset(
    {
        "type",
        "description",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "minItems",
        "maxItems",
        "maxLength",
        "minLength",
        "minimum",
        "maximum",
    }
)
JSON_TYPES = frozenset({"object", "array", "string", "integer", "number", "boolean"})


def _schema_objects(node: object, path: str) -> list[tuple[str, dict[str, Any]]]:
    """スキーマの中の Schema Object を全部 properties の名前は語として数えない"""
    if not isinstance(node, dict):
        return []
    found = [(path, node)]
    for key, value in node.get("properties", {}).items():
        found += _schema_objects(value, f"{path}.{key}")
    if isinstance(node.get("items"), dict):
        found += _schema_objects(node["items"], f"{path}[]")
    if isinstance(node.get("additionalProperties"), dict):
        found += _schema_objects(node["additionalProperties"], f"{path}{{}}")
    return found


def _check_openapi_31(document: dict[str, Any]) -> None:
    """OpenAPI 3.1 の文書として要る物がそろっているかを見る

    全体は仕様書の検査の道具（openapi-spec-validator dev の依存）で 3.1 として確かめる
    無い環境で飛ばさない 飛ばすと、仕様書として読めない文書でも試験が通り、気付けない
    その前に、ここで組む形が外しうる所を自分でも見る（道具の文より何が違うかが読みやすい）
    """
    assert re.fullmatch(r"3\.1\.\d+", document["openapi"])
    info = document["info"]
    assert isinstance(info.get("title"), str) and info["title"]
    assert isinstance(info.get("version"), str) and info["version"]
    ids = []
    for path, item in document["paths"].items():
        assert path.startswith("/"), path
        for method, operation in item.items():
            assert method in {"get", "put", "post", "delete", "patch"}, path
            ids.append(operation["operationId"])
            schema = operation["requestBody"]["content"]["application/json"]["schema"]
            assert isinstance(schema, dict), path
    # operationId は文書の中で 1 つずつ 重なると型を作る道具がメソッドを上書きする
    assert len(set(ids)) == len(ids)
    validate(document)


class TestOpenApi:
    def test_every_schema_uses_only_portable_keywords(self) -> None:
        """OpenAPI 3.0 と 3.1 で意味の違う語が混ざると、FastAPI の仕様書と TypeScript の型
        （#507）で引数の読み方が食い違い、型の付いた呼び手が通る引数を断られる"""
        for operation in OPERATIONS:
            for path, node in _schema_objects(operation.schema, operation.name):
                assert set(node) <= PORTABLE_KEYWORDS, f"{path}: {set(node) - PORTABLE_KEYWORDS}"
                if "type" in node:
                    assert node["type"] in JSON_TYPES, path

    def test_every_top_level_schema_is_a_closed_object(self) -> None:
        """要求の本文（requestBody）は object で、知らない引数を断る形にそろえる 開いた
        object が混ざると、HTTP の受け口だけ綴り違いの引数を黙って通す"""
        for operation in OPERATIONS:
            top = operation.schema
            assert top["type"] == "object", operation.name
            assert top.get("additionalProperties") is False, operation.name
            assert set(top.get("required", ())) <= set(top["properties"]), operation.name

    def test_names_can_be_operation_ids(self) -> None:
        # operationId は TypeScript の型付きの呼び口のメソッドの名前になる 記号や大文字が
        # 混ざると、作られる名前が道具ごとに変わり、呼び手のコードが版ごとに壊れる
        for operation in OPERATIONS:
            assert re.fullmatch(r"[a-z][a-z0-9_]*", operation.name), operation.name

    def test_every_schema_is_valid_json_schema(self) -> None:
        # OpenAPI 3.1 の Schema Object は JSON Schema 2020-12 そのもの 通らない物があると、
        # FastAPI が仕様書を作る所か、要求を確かめる所で落ちる
        for operation in OPERATIONS:
            Draft202012Validator.check_schema(operation.schema)

    def test_a_document_can_be_built_from_the_specs(self) -> None:
        """仕様書の 1 本は操作 1 つ スキーマをそのまま本文に入れて組めることを見る
        組むたびにスキーマを書き換える作りにすると、AI の道具と HTTP の引数が食い違う"""
        document: dict[str, Any] = {
            "openapi": "3.1.0",
            "info": {"title": "Sashimono Edit", "version": "0"},
            "paths": {},
        }
        for spec in REGISTRY.specs():
            body = {"content": {"application/json": {"schema": spec.input_schema}}}
            document["paths"][f"/operations/{spec.name}"] = {
                "post": {
                    "operationId": spec.name,
                    "description": spec.description,
                    "requestBody": {"required": True, "content": body["content"]},
                    "x-sashimono-gate": str(spec.gate),
                }
            }
        # 操作が抜けると、HTTP から呼べない操作が黙って生まれる
        assert len(document["paths"]) == len(OPERATIONS)
        _check_openapi_31(document)
