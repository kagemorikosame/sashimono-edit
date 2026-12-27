"""HTTP の API の受け口の守りと、状態の番号（#507 :mod:`sashimono.http_api.app`）

受け口は FastAPI の試験の相手（``TestClient``）で立てる ポートは開かない 本物のポートを開く試験は
``test_server.py``
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from typing import Any

import anyio
import pytest
from fastapi.testclient import TestClient

from sashimono.ai.contract import ImageResult, Operation
from sashimono.ai.host import ToolError
from sashimono.ai.remote import _CALLER, Caller
from sashimono.http_api import app as app_module
from sashimono.http_api import signing
from sashimono.http_api.app import create_app
from sashimono.http_api.service import ApiService
from tests.waiting import GUARD_SECONDS, wait_until

PORT = 47999
TOKEN = "secret-token-for-tests"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
#: 呼ぶ側の乱数（SDK は毎回作る 試験は決まった値）
CLIENT_NONCE = "client-nonce-for-tests-0001"

Invoke = Callable[[Operation, dict[str, Any]], object]


def _echo(operation: Operation, arguments: dict[str, Any], /) -> object:
    return {"name": operation.name, "arguments": arguments}


def _client(
    invoke: Invoke = _echo,
    *,
    host: str = "127.0.0.1",
    wait_seconds: float = 1.0,
    base_url: str = f"http://127.0.0.1:{PORT}",
) -> TestClient:
    service = ApiService(invoke)
    app = create_app(service, token=TOKEN, port=PORT, wait_seconds=lambda: wait_seconds)
    return TestClient(app, base_url=base_url, client=(host, 50000))


@pytest.fixture
def client() -> Iterator[TestClient]:
    with _client() as test_client:
        yield test_client


# --- 守り ---


def test_requests_without_the_token_are_refused(client: TestClient) -> None:
    """合言葉を見ないと、同じ PC の別のユーザーやプログラムが作品を読める"""
    response = client.get("/v1/info")
    assert response.status_code == 401
    assert response.json()["status"] == "unauthorized"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "value",
    ["Bearer wrong", f"Basic {TOKEN}", TOKEN, f"Bearer {TOKEN}x", "Bearer "],
)
def test_requests_with_a_wrong_token_are_refused(client: TestClient, value: str) -> None:
    """合言葉の頭だけ・別の方式で通すと、推し量った値で読まれる"""
    assert client.get("/v1/info", headers={"Authorization": value}).status_code == 401


def test_the_token_cannot_be_empty() -> None:
    """空の合言葉で開くと、誰でも呼べる受け口になる"""
    with pytest.raises(ValueError, match="合言葉"):
        create_app(ApiService(_echo), token="", port=PORT, wait_seconds=lambda: 1.0)


def test_requests_from_outside_this_pc_are_refused() -> None:
    """受け口の結び先を誤って広げても、127.0.0.1 以外の相手は二重目の守りで断る"""
    with _client(host="192.168.1.20") as outside:
        response = outside.get("/v1/info", headers=AUTH)
    assert response.status_code == 403
    assert response.json()["status"] == "forbidden"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://evil.example:47999",
        f"http://127.0.0.1:{PORT + 1}",
        "http://localhost.evil.example:47999",
    ],
)
def test_requests_with_a_foreign_host_are_refused(base_url: str) -> None:
    """Host を見ないと、よその名前を 127.0.0.1 へ向ける手口（DNS の付け替え）で、
    外のページがブラウザ越しに呼べる
    """
    with _client(base_url=base_url) as foreign:
        assert foreign.get("/v1/info", headers=AUTH).status_code == 403


def test_localhost_is_accepted_as_a_host() -> None:
    """127.0.0.1 と同じ物を指す名前で呼ぶ道具もある 断ると繋がらない訳が分からない"""
    with _client(base_url=f"http://localhost:{PORT}") as local:
        assert local.get("/v1/info", headers=AUTH).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://example.com"},
        {"Origin": "null"},
        {"Origin": f"http://127.0.0.1:{PORT}"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_browser_pages_are_refused(client: TestClient, headers: dict[str, str]) -> None:
    """ブラウザのページから投げさせると、合言葉を知ったページ（貼り間違いなど）が作品を変えられる"""
    response = client.post(
        "/v1/operations/add_text", headers={**AUTH, **headers}, json={"text": "x"}
    )
    assert response.status_code == 403


def test_the_guard_runs_before_the_body_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """守りの前に本文を読むと、合言葉の無い相手にも大きな本文を読まされる"""
    read: list[str] = []
    real = app_module._read_json

    async def marked(request: Any) -> object:
        read.append(request.url.path)
        return await real(request)

    monkeypatch.setattr(app_module, "_read_json", marked)
    with _client() as test_client:
        refused = test_client.post("/v1/operations/add_text", json={"text": "x"})
        allowed = test_client.post("/v1/operations/add_text", headers=AUTH, json={"text": "x"})
    assert refused.status_code == 401
    assert allowed.status_code == 200
    # 本文を読んだのは合言葉の合った 1 回だけ（印が効いていることも、通った方で確かめる）
    assert read == ["/v1/operations/add_text"]


# --- 本文 ---


def test_a_body_that_is_not_json_is_refused(client: TestClient) -> None:
    """フォームの本文を JSON として読むと、ブラウザのフォームから送れる形を受けてしまう"""
    response = client.post(
        "/v1/operations/add_text",
        headers={**AUTH, "Content-Type": "text/plain"},
        content=b'{"text": "x"}',
    )
    assert response.status_code == 415


def test_broken_json_is_invalid(client: TestClient) -> None:
    """壊れた JSON を空の引数として通すと、頼んだ値が効かないまま動く"""
    response = client.post(
        "/v1/operations/add_text",
        headers={**AUTH, "Content-Type": "application/json"},
        content=b'{"text": ',
    )
    assert response.status_code == 422
    assert response.json()["status"] == "invalid"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/operations/add_text", b'{"text": "x", "duration": ' + b"9" * 5000 + b"}"),
        ("/v1/jobs", b'{"operation": "add_text", "arguments": {"duration": ' + b"9" * 5000 + b"}}"),
    ],
)
def test_huge_integers_are_invalid_not_a_crash(client: TestClient, path: str, body: bytes) -> None:
    """桁の多すぎる整数（Python が整数へ直す桁の上限を越える物）で素の 500 を返すと、
    呼ぶ側は何を直せばよいか分からない その場で待つ呼び出しもジョブも同じ断りにする
    """
    response = client.post(path, headers={**AUTH, "Content-Type": "application/json"}, content=body)
    assert response.status_code == 422
    assert response.json()["status"] == "invalid"


def test_an_empty_body_means_no_arguments(client: TestClient) -> None:
    """引数の無い操作に {} を書かせると、curl などの手打ちで毎回つまずく"""
    response = client.post("/v1/operations/get_project", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["value"] == {"name": "get_project", "arguments": {}}


def test_a_body_over_the_limit_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上限が無いと、外のプログラムが送り続けるだけで記憶を使い切る"""
    monkeypatch.setattr(app_module, "MAX_BODY_BYTES", 16)
    response = client.post(
        "/v1/operations/add_text", headers=AUTH, json={"text": "とても長い本文です" * 4}
    )
    assert response.status_code == 413
    assert response.json()["status"] == "too_large"


# --- 状態の番号 ---


def test_results_and_refusals_map_to_status_codes() -> None:
    """断りが 200 で返ると、呼ぶ側は動いたと取り違える
    形の誤りと断りが同じ番号だと直し方が分からない
    """

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        raise ToolError("本人が許可しませんでした")

    with _client(invoke) as test_client:
        refused = test_client.post("/v1/operations/add_text", headers=AUTH, json={"text": "x"})
        invalid = test_client.post("/v1/operations/add_text", headers=AUTH, json={"txt": "x"})
        missing = test_client.post("/v1/operations/add_text", headers=AUTH, json={})
        unknown = test_client.post("/v1/operations/save_project", headers=AUTH, json={})
        nothing = test_client.get("/v1/nothing", headers=AUTH)
    assert (refused.status_code, refused.json()["status"]) == (409, "refused")
    assert "許可しませんでした" in refused.json()["message"]
    assert (invalid.status_code, invalid.json()["status"]) == (422, "invalid")
    assert (missing.status_code, missing.json()["status"]) == (422, "invalid")
    assert (unknown.status_code, unknown.json()["status"]) == (404, "unknown")
    assert (nothing.status_code, nothing.json()["status"]) == (404, "not_found")


def test_image_results_come_back_as_base64() -> None:
    """絵の結果を JSON にできずに落ちると、画面を見る操作が HTTP から使えない"""

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        return ImageResult(b"\x89PNG", "画面")

    with _client(invoke) as test_client:
        response = test_client.post("/v1/operations/get_screen", headers=AUTH, json={})
    assert response.status_code == 200
    assert response.json()["image"]["data_base64"] == "iVBORw=="


def test_odd_bytes_in_results_do_not_break_the_reply() -> None:
    """効果の値の読めないバイトで答えを書く所が落ちると、その作品は HTTP から読めない"""

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        return {"text": "a\udcffb"}

    with _client(invoke) as test_client:
        response = test_client.post("/v1/operations/get_project", headers=AUTH, json={})
    assert response.status_code == 200
    assert response.json()["value"]["text"] == "a\udcffb"


def test_the_client_name_is_decoded_for_the_window() -> None:
    """見出しは ASCII しか運べない 戻さないと、許可の窓に %E3… の名乗りが出る"""
    seen: list[Caller | None] = []

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        seen.append(_CALLER.get())
        return None

    with _client(invoke) as test_client:
        test_client.post(
            "/v1/operations/get_project",
            headers={**AUTH, "X-Sashimono-Client": "%E8%87%AA%E4%BD%9C%E3%81%AE%E9%81%93%E5%85%B7"},
            json={},
        )
    (caller,) = seen
    assert caller is not None
    assert caller.name == "HTTP 自作の道具"


def test_a_stuck_call_times_out_and_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """UI スレッドが詰まって答えが出ないと、呼ぶ側は待ち続ける 切った後に編集が入らないよう
    切れた合図も立てる
    """
    monkeypatch.setattr(app_module, "TIMEOUT_GRACE_SECONDS", 0.0)
    release = threading.Event()
    entered = threading.Event()
    seen: list[Caller | None] = []

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        seen.append(_CALLER.get())
        entered.set()
        release.wait(GUARD_SECONDS)
        return None

    # 前の試験の残したスレッドは数えない（この試験の受け口のスレッドだけを待つ）
    earlier = set(_anyio_workers())
    try:
        with _client(invoke, wait_seconds=0.2) as test_client:
            response = test_client.post("/v1/operations/add_text", headers=AUTH, json={"text": "x"})
        # 呼び出しは別のスレッドで動くので、遅い機械では 504 を返した後に始まる（CI の 3.12 で
        # 起きた） 時間切れまでにスレッドが拾わなかった呼び出しは、anyio が動かさずに捨てる
        # （CI の Windows 3.14 で始まるのを待ち続けて落ちた） 受け口を閉じると anyio の
        # スレッドは手元の 1 つを片付けて終わるので、始まったかスレッドが終わったかを待つ
        wait_until(
            lambda: entered.is_set() or not set(_anyio_workers()) - earlier,
            "呼び出しが始まるか捨てられる",
        )
    finally:
        release.set()
    assert response.status_code == 504
    assert response.json()["status"] == "timeout"
    if entered.is_set():
        # 始まった呼び出しは、切れた合図が先に立っているのを見る
        (caller,) = seen
        assert caller is not None and caller.gone.is_set()
    else:
        assert seen == []


def _anyio_workers() -> list[threading.Thread]:
    """anyio が呼び出しを動かすスレッドのうち、まだ動いている物"""
    return [
        thread
        for thread in threading.enumerate()
        if thread.name == "AnyIO worker thread" and thread.is_alive()
    ]


def test_a_disconnected_caller_is_marked_gone() -> None:
    """相手が切れても合図を立てないと、許可の窓が残り、許すと頼んだ相手の居ない所で作品が変わる"""
    caller = Caller(name="HTTP")
    finished = threading.Event()

    class Disconnected:
        """本文を読み終えた後に、相手が切れた知らせだけが届く要求"""

        async def receive(self) -> dict[str, str]:
            return {"type": "http.disconnect"}

    def work() -> Any:
        # 本物のブリッジと同じく、切れた合図を見て断る
        caller.gone.wait(GUARD_SECONDS)
        finished.set()
        return "断りました"

    async def run() -> object:
        return await app_module._wait_reply(Disconnected(), caller, work, GUARD_SECONDS)  # type: ignore[arg-type]

    answer = anyio.run(run)
    assert caller.gone.is_set()
    assert finished.is_set()
    assert answer == "断りました"


# --- ジョブ ---


def test_jobs_can_be_submitted_read_and_cancelled() -> None:
    """ジョブの番号を返しても読めない・取り消せないと、許可を待つ編集を頼んだ側が止められない
    取り消しが走っているジョブへ届かないと、頼んだ側が諦めた後に許可の窓が残り、許すと作品が変わる
    """
    started = threading.Event()

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        # 本物のブリッジと同じく、許可の窓を待つ間に切れた合図を見て、作品を変えずに断る
        caller = _CALLER.get()
        assert caller is not None
        started.set()
        caller.gone.wait(GUARD_SECONDS)
        raise ToolError("取り消されたので動かしていません")

    with _client(invoke) as test_client:
        submitted = test_client.post(
            "/v1/jobs", headers=AUTH, json={"operation": "add_text", "arguments": {"text": "x"}}
        )
        assert submitted.status_code == 202
        job_id = submitted.json()["id"]
        assert started.wait(GUARD_SECONDS)
        read = test_client.get(f"/v1/jobs/{job_id}", headers=AUTH)
        assert read.status_code == 200
        assert (read.json()["operation"], read.json()["state"]) == ("add_text", "running")
        cancelled = test_client.delete(f"/v1/jobs/{job_id}", headers=AUTH)
        assert cancelled.status_code == 200
        assert cancelled.json()["cancel_requested"] is True
        wait_until(
            lambda: (
                test_client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()["state"] != "running"
            ),
            "取り消したジョブが終わらない",
        )
        final = test_client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()
        assert (final["state"], final["cancel_requested"]) == ("cancelled", True)
        assert final["result"] is None and final["error"]["status"] == "refused"
        assert test_client.get("/v1/jobs/nothing", headers=AUTH).status_code == 404


def test_bad_job_requests_are_refused(client: TestClient) -> None:
    """形の違う頼みや知らない操作でジョブを始めると、番号だけ返って何も起きない"""
    shapeless = client.post("/v1/jobs", headers=AUTH, json={"arguments": {}})
    assert (shapeless.status_code, shapeless.json()["status"]) == (422, "invalid")
    unknown = client.post("/v1/jobs", headers=AUTH, json={"operation": "save_project"})
    assert (unknown.status_code, unknown.json()["status"]) == (404, "unknown")


def test_busy_jobs_answer_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """走っているジョブが多すぎるときに 500 で返すと、少し待てば通ることが呼ぶ側に分からない"""
    monkeypatch.setattr("sashimono.http_api.service.MAX_RUNNING_JOBS", 0)
    with _client() as test_client:
        response = test_client.post("/v1/jobs", headers=AUTH, json={"operation": "get_project"})
    assert (response.status_code, response.json()["status"]) == (429, "busy")


def test_the_document_and_docs_need_the_token_and_docs_are_off(client: TestClient) -> None:
    """仕様書を合言葉無しで返すと、受け口があることと呼べる操作を誰にでも教える 説明の画面は
    外の置き場から台本を読むので出さない
    """
    assert client.get("/v1/openapi.json").status_code == 401
    assert client.get("/v1/openapi.json", headers=AUTH).status_code == 200
    assert client.get("/docs", headers=AUTH).status_code == 404
    assert client.get("/redoc", headers=AUTH).status_code == 404


def test_deeply_nested_bodies_are_invalid_not_a_crash(client: TestClient) -> None:
    """読む所が再帰の上限で落ちて素の 500 と跡を返すと、呼ぶ側は直し方が分からない"""
    response = client.post(
        "/v1/operations/add_text",
        headers={**AUTH, "Content-Type": "application/json"},
        content=b"[" * 100_000 + b"]" * 100_000,
    )
    assert response.status_code == 422
    assert response.json()["status"] == "invalid"


def test_the_info_tells_how_long_the_app_waits() -> None:
    """待つ長さを知らせないと、SDK は自分の既定で先に切り、本人が答えている最中に窓が畳まれる"""
    with _client(wait_seconds=600.0) as test_client:
        body = test_client.get("/v1/info", headers=AUTH).json()
    assert body["wait_seconds"] == 600.0
    assert body["grace_seconds"] == app_module.TIMEOUT_GRACE_SECONDS


def _signed(
    client: TestClient,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    token: str = TOKEN,
    nonce: str | None = None,
    sign_path: str | None = None,
    sign_body: bytes | None = None,
    sign_host: str = f"127.0.0.1:{PORT}",
) -> Any:
    """SDK と同じく、受け口の乱数と要求の中身に署名して送る 合言葉は送らない"""
    if nonce is None:
        nonce = client.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}").json()["nonce"]
    assert nonce is not None
    value = signing.signature(
        token, nonce, method, sign_host, sign_path or path, body if sign_body is None else sign_body
    )
    headers = {"X-Sashimono-Nonce": nonce, "X-Sashimono-Signature": value}
    if body:
        headers["Content-Type"] = "application/json"
    return client.request(method, path, headers=headers, content=body)


def test_a_signed_request_passes_without_the_token(client: TestClient) -> None:
    """合言葉を送る形だけだと、アプリが閉じている間に同じポートを取った別のプログラムへ合言葉が渡る
    署名なら合言葉は線に乗らない
    """
    body = b'{"text": "x"}'
    response = _signed(client, "POST", "/v1/operations/add_text", body)
    assert response.status_code == 200, response.json()
    assert response.json()["value"] == {"name": "add_text", "arguments": {"text": "x"}}
    assert _signed(client, "GET", "/v1/info").status_code == 200


def test_answers_to_signed_requests_carry_a_signature(client: TestClient) -> None:
    """答えに署名が無いと、前のポートを取った偽の受け口の答えを SDK が本物の答えとして使う"""
    nonce = client.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}").json()["nonce"]
    response = _signed(client, "GET", "/v1/info", nonce=nonce)
    given = response.headers["x-sashimono-response-signature"]
    assert given == signing.response_signature(TOKEN, nonce, 200, response.content)
    # 断りの答えにも付ける（偽の断りと見分けられる）
    refused = _signed(client, "POST", "/v1/operations/save_project", b"{}")
    assert refused.status_code == 404
    assert "x-sashimono-response-signature" in refused.headers


def test_a_request_relayed_from_an_old_port_is_refused() -> None:
    """アプリが同じ合言葉で別のポートへ移った後、前のポートを取った物が本物の乱数を SDK へ渡し、
    署名した要求を本物へ中継すると通ってしまう 署名を繋ぐ先（Host）に結び付けて断る
    """
    old_port = PORT - 1
    with _client() as moved:
        nonce = moved.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}").json()["nonce"]
        # SDK は前のポートへ繋いだので、署名は前のポートに結ばれている
        value = signing.signature(TOKEN, nonce, "GET", f"127.0.0.1:{old_port}", "/v1/info", b"")
        headers = {"X-Sashimono-Nonce": nonce, "X-Sashimono-Signature": value}
        # Host をそのまま中継すると、Host の守りで断る
        as_is = moved.get("/v1/info", headers={**headers, "Host": f"127.0.0.1:{old_port}"})
        assert as_is.status_code == 403
        # Host を本物のポートへ書き換えて中継すると、署名が合わない
        nonce = moved.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}").json()["nonce"]
        value = signing.signature(TOKEN, nonce, "GET", f"127.0.0.1:{old_port}", "/v1/info", b"")
        rewritten = moved.get(
            "/v1/info", headers={"X-Sashimono-Nonce": nonce, "X-Sashimono-Signature": value}
        )
        assert rewritten.status_code == 401


@pytest.mark.parametrize("value", ["\u3042".encode(), b"\xff" * 64, b"caf\xe9"])
def test_a_signature_that_is_not_ascii_is_refused_not_a_crash(
    client: TestClient, value: bytes
) -> None:
    """ASCII でない署名で素の 500 を返すと、合言葉の誤り（401）と受け口の故障を見分けられない"""
    nonce = client.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}").json()["nonce"]
    # mypy 2.5.0 は文字と bytes の混ざった辞書を bytes | Any の辞書と読み、受け口の型と合わない
    # 型を付けた変数で受ける（ASCII でない bytes を渡すのが試験の中身）
    headers: dict[str, Any] = {"X-Sashimono-Nonce": nonce, "X-Sashimono-Signature": value}
    response = client.get("/v1/info", headers=headers)
    assert response.status_code == 401
    assert response.json()["status"] == "unauthorized"


def test_a_nonce_works_only_once(client: TestClient) -> None:
    """乱数を使い回せると、1 度見た署名を何度でも送り直せる"""
    nonce = client.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}").json()["nonce"]
    assert _signed(client, "GET", "/v1/info", nonce=nonce).status_code == 200
    again = _signed(client, "GET", "/v1/info", nonce=nonce)
    assert again.status_code == 401
    # 受け口が出していない乱数も通さない（別のプログラムが集めた署名を持ち込めない）
    assert _signed(client, "GET", "/v1/info", nonce="made-up-nonce-0000000000").status_code == 401


@pytest.mark.parametrize(
    "change",
    [
        {"sign_body": b'{"text": "y"}'},
        {"sign_path": "/v1/operations/delete_clip"},
        {"token": "other-token"},
    ],
)
def test_a_signature_for_other_contents_is_refused(
    client: TestClient, change: dict[str, Any]
) -> None:
    """署名が中身に結び付いていないと、見た署名で別の操作や別の本文を通せる"""
    response = _signed(client, "POST", "/v1/operations/add_text", b'{"text": "x"}', **change)
    assert response.status_code == 401


def test_the_nonce_needs_no_token_but_keeps_the_other_guards(client: TestClient) -> None:
    """乱数に合言葉を求めると、署名の前に合言葉を渡すことになる ほかの守りまで外すと、ブラウザの
    ページから乱数を集められる
    """
    first = client.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}")
    second = client.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}")
    assert first.status_code == second.status_code == 200
    assert first.json()["nonce"] != second.json()["nonce"]
    assert (
        client.get(
            f"/v1/nonce?client_nonce={CLIENT_NONCE}", headers={"Origin": "https://x.example"}
        ).status_code
        == 403
    )


def test_the_nonce_comes_with_a_proof_of_the_token(client: TestClient) -> None:
    """乱数に証しが無いと、前にポートを取った偽の受け口が形の合う乱数を返すだけで、SDK が本文
    （字幕などの引数）を送ってしまう 証しは呼ぶ側の乱数と Host に結ぶので使い回せない
    """
    body = client.get(f"/v1/nonce?client_nonce={CLIENT_NONCE}").json()
    expected = signing.nonce_proof(TOKEN, CLIENT_NONCE, body["nonce"], f"127.0.0.1:{PORT}")
    assert body["proof"] == expected
    assert body["proof"] != signing.nonce_proof(
        "other-token", CLIENT_NONCE, body["nonce"], f"127.0.0.1:{PORT}"
    )
    # 形の違いも欠けも同じ断りの形（ErrorBody）で返す 欠けだけ FastAPI の既定の形にすると、
    # SDK と仕様書が断りの形を 2 つ持つことになり、片方を読み損ねる
    for asked in ("/v1/nonce?client_nonce=short", "/v1/nonce"):
        refused = client.get(asked)
        assert refused.status_code == 422
        assert refused.json()["status"] == "invalid"
        assert isinstance(refused.json()["message"], str)


def test_old_nonces_expire_and_the_book_stays_small() -> None:
    """乱数を期限なく覚えると、取り続けるだけで記憶を使い切り、古い署名も通る"""
    now = [0.0]
    book = signing.NonceBook(clock=lambda: now[0])
    old = book.issue()
    now[0] = signing.NONCE_SECONDS + 1
    assert book.consume(old) is False
    kept = [book.issue() for _ in range(signing.MAX_NONCES + 5)]
    assert book.consume(kept[0]) is False
    assert book.consume(kept[-1]) is True
