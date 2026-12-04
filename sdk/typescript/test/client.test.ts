// クライアントの試験 受け口の代わりに差し替えた fetch で、断り・切断・時間切れ・取り消し・
// 版の食い違い・形の違う答えを作る 本物の受け口との往復は roundtrip.test.ts

import { describe, expect, it, vi } from "vitest";

import {
  SashimonoApiError,
  SashimonoClient,
  nonceProof,
  requestSignature,
  responseSignature,
} from "../src/index.ts";

type Handler = (url: string, init: RequestInit) => Response | Promise<Response>;

interface Seen {
  url: string;
  init: RequestInit;
}

const TOKEN = "secret-token";

let nonceCount = 0;

/** 本物の受け口と同じく、署名の乱数（/v1/nonce）を毎回違う値で出す */
function proved(url: string, token = TOKEN): Response | undefined {
  const asked = new URL(url);
  if (asked.pathname !== "/v1/nonce") {
    return undefined;
  }
  nonceCount += 1;
  const nonce = `nonce-for-tests-${String(nonceCount).padStart(8, "0")}`;
  const clientNonce = asked.searchParams.get("client_nonce") ?? "";
  return json({ nonce, proof: nonceProof(token, clientNonce, nonce, asked.host) });
}

/** 本物の受け口と同じく、答えに乱数と本文の署名を付ける */
async function signed(response: Response, init: RequestInit, token = TOKEN): Promise<Response> {
  const nonce = (init.headers as Record<string, string> | undefined)?.["X-Sashimono-Nonce"];
  if (nonce === undefined) {
    return response;
  }
  const body = new Uint8Array(await response.arrayBuffer());
  const headers = new Headers(response.headers);
  headers.set("X-Sashimono-Response-Signature", responseSignature(token, nonce, response.status, body));
  return new Response(body, { status: response.status, headers });
}

function client(
  handler: Handler,
  seen: Seen[] = [],
  // null は待つ長さを渡さない（SDK の既定に任せる） undefined だと引数の既定が効いてしまう
  timeoutMs: number | null = 5_000,
): SashimonoClient {
  const fake = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
    const url = String(input);
    // 本物の fetch と同じく、取り消された合図で呼ばれたら答えずに断る
    if (init.signal?.aborted) {
      throw init.signal.reason;
    }
    const proof = proved(url);
    if (proof !== undefined) {
      return proof;
    }
    seen.push({ url, init });
    return signed(await handler(url, init), init);
  };
  return new SashimonoClient({
    token: TOKEN,
    port: 50000,
    clientName: "試験",
    fetch: fake as typeof fetch,
    ...(timeoutMs === null ? {} : { timeoutMs }),
  });
}

const INFO = {
  app: "Sashimono Edit",
  version: "0.2.9",
  api_version: "1.0",
  wait_seconds: 600,
  grace_seconds: 15,
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

async function caught(promise: Promise<unknown>): Promise<SashimonoApiError> {
  try {
    await promise;
  } catch (error) {
    expect(error).toBeInstanceOf(SashimonoApiError);
    return error as SashimonoApiError;
  }
  throw new Error("断られるはずが通りました");
}

/** 取り消されるまで答えない fetch（受け口が許可の窓を待っている形） */
const hanging: Handler = (_url, init) =>
  new Promise<Response>((_resolve, reject) => {
    // 本物の fetch と同じく、もう取り消された合図なら待たずに断る
    if (init.signal?.aborted) {
      reject(init.signal.reason);
      return;
    }
    init.signal?.addEventListener("abort", () => reject(init.signal?.reason), { once: true });
  });

describe("要求の組み方", () => {
  it("署名と名乗りと JSON の本文を送る", async () => {
    // 署名が無いと 401、名乗りを送らないと許可の窓に誰の頼みかが出ない
    const seen: Seen[] = [];
    const api = client(() => json({ status: "ok", value: { id: "c1" }, image: null }), seen);
    const result = await api.call("add_text", { text: "こんにちは", duration: 30 });
    expect(result.value).toEqual({ id: "c1" });
    const sent = seen[0];
    expect(sent?.url).toBe("http://127.0.0.1:50000/v1/operations/add_text");
    expect(sent?.init.method).toBe("POST");
    const headers = sent?.init.headers as Record<string, string>;
    expect(headers["X-Sashimono-Signature"]).toMatch(/^[0-9a-f]{64}$/);
    expect(decodeURIComponent(headers["X-Sashimono-Client"] ?? "")).toBe("試験");
    expect(headers["X-Sashimono-Client"]).toMatch(/^[!-~]+$/);
    expect(headers["Content-Type"]).toBe("application/json");
    expect(JSON.parse(String(sent?.init.body))).toEqual({ text: "こんにちは", duration: 30 });
  });

  it("空の合言葉では作らない", () => {
    // 空のまま送ると全部の要求が 401 になり、何が悪いのかが呼ぶまで分からない
    expect(() => new SashimonoClient({ token: "" })).toThrow(SashimonoApiError);
  });
});

describe("断り", () => {
  it.each([
    [401, "unauthorized"],
    [403, "forbidden"],
    [404, "unknown"],
    [409, "refused"],
    [422, "invalid"],
    [504, "timeout"],
  ] as const)("状態 %i の断りは種類と文を持つ", async (status, code) => {
    // 断りの種類が取れないと、呼ぶ側は合言葉の誤りと本人が許さなかったのを見分けられない
    const api = client(() => json({ status: code, message: "直し方の文" }, status));
    const error = await caught(api.call("get_project", {}));
    expect(error.kind).toBe("http");
    expect(error.status).toBe(status);
    expect(error.code).toBe(code);
    expect(error.message).toBe("直し方の文");
  });
});

describe("実行時の不正データ", () => {
  it.each([
    ["JSON でない", () => new Response("<html>別のサーバ</html>", { status: 200 })],
    ["結果の形が違う", () => json({ ok: true })],
    ["状態が ok でない", () => json({ status: "done", value: 1 })],
    ["絵の欄が壊れている", () => json({ status: "ok", value: null, image: { data_base64: 1 } })],
    ["断りの形が違う", () => json({ detail: "Not Found" }, 404)],
  ])("%s 答えは invalid_response で断る", async (_name, make) => {
    // 型を信じて受け取ると、同じポートで答えた別のプログラムの値を結果として先へ渡す
    const api = client(make);
    const error = await caught(api.call("get_project", {}));
    expect(error.kind).toBe("invalid_response");
  });

  it.each([
    ["結果", { result: { status: "ok", value: 1, image: null }, error: null }],
    ["断り", { result: null, error: { status: "refused", message: "x" } }],
  ])("走っているジョブに%sが入っていたら断る", async (_name, filled) => {
    // 走っている間は結果も断りも空（契約） 入っている答えを受けると、呼ぶ側は終わっていない
    // ジョブの結果を使ってよいかを取り違える
    const api = client(() => json({ id: "j", operation: "x", state: "running", cancel_requested: false, ...filled }));
    const error = await caught(api.getJob("j"));
    expect(error.kind).toBe("invalid_response");
  });

  it.each([
    ["説明が無い", { description: undefined }],
    ["確かめの種類が知らない値", { safety: "maybe" }],
    ["許可の窓の種類が無い", { gate: undefined }],
    ["送る物が配列でない", { asks_to_send: "subtitles" }],
  ])("操作の一覧の要素で%sなら断る", async (_name, change) => {
    // 名前と引数の形だけを見て返すと、確かめの種類が欠けた答えを読み、許可の窓が出るかを取り違える
    const good = {
      name: "add_text",
      description: "テキストを置く",
      input_schema: { type: "object" },
      safety: "undoable",
      gate: "undoable",
      asks_to_send: [],
    };
    const api = client(() => json([good, { ...good, ...change }]));
    const error = await caught(api.listOperations());
    expect(error.kind).toBe("invalid_response");
    // 契約どおりの要素だけなら通る
    const fine = client(() => json([good]));
    await expect(fine.listOperations()).resolves.toEqual([good]);
  });

  it.each([
    ["null", "null"],
    ["配列", "[1, 2]"],
    ["数", "7"],
  ])("乱数の答えが%sなら形の違う答えとして断る", async (_name, body) => {
    // 欄を取り出す所で TypeError を投げると、呼ぶ側は SashimonoApiError で見分けられない
    const fake = async (): Promise<Response> =>
      new Response(body, { status: 200, headers: { "Content-Type": "application/json" } });
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: fake as typeof fetch });
    const error = await caught(api.info());
    expect(error.kind).toBe("invalid_response");
  });

  it("ジョブの様子が知らない値なら断る", async () => {
    // 知らない様子を running でないと見ると、終わっていないジョブを終わったと扱う
    const api = client(() =>
      json({ id: "j", operation: "x", state: "paused", cancel_requested: false, result: null, error: null }),
    );
    const error = await caught(api.getJob("j"));
    expect(error.kind).toBe("invalid_response");
  });
});

describe("版の食い違い", () => {
  it("契約の頭の数が違うアプリは呼ぶ前に断る", async () => {
    // 古い（新しい）アプリへ型の上では正しい要求を送ると、欄の意味が違って断られるか誤って動く
    const api = client(() => json({ ...INFO, version: "9.0.0", api_version: "2.0" }));
    const error = await caught(api.checkVersion());
    expect(error.kind).toBe("version");
  });

  it("同じ頭の数なら後ろの数が違っても通す", async () => {
    // 足しただけの版（1.1）まで断ると、アプリを上げるたびに SDK も上げ直させる
    const api = client(() => json({ ...INFO, api_version: "1.7" }));
    await expect(api.checkVersion()).resolves.toMatchObject({ api_version: "1.7" });
  });
});

describe("切断・時間切れ・取り消し", () => {
  it("繋がらないときは network", async () => {
    // アプリが起動していない・設定が切のときに、何を確かめればよいかを文で伝える
    const api = client(() => {
      throw new TypeError("fetch failed");
    });
    const error = await caught(api.info());
    expect(error.kind).toBe("network");
    expect(error.message).toContain("HTTP の API を受け付ける");
  });

  it("本文を読む途中で切れたら network", async () => {
    // 答えの途中で切れた物を空の結果として扱うと、動いたかどうかを取り違える
    // fetch 自体は答えを返し、SDK が本文を読む所で初めて切れる形にする（フェイクの中で本文を
    // 読むと fetch の失敗になり、本文を読む所の扱いを確かめられない）
    const fake = async (input: string | URL | Request): Promise<Response> => {
      const url = String(input);
      const proof = proved(url);
      if (proof !== undefined) {
        return proof;
      }
      const broken = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.error(new TypeError("terminated"));
        },
      });
      return new Response(broken, { status: 200 });
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, timeoutMs: 5_000, fetch: fake as typeof fetch });
    const error = await caught(api.info());
    expect(error.kind).toBe("network");
  });

  it("同時に繋げる数の上限で断られたら、待てば通ると分かる busy で返す", async () => {
    // 受け口の手前が返す 503 は JSON でも署名付きでもない 形の違う答えとして返すと、
    // 少し待って頼み直せば通ることが呼ぶ側に伝わらない
    // client() は答えに署名を付けるので使わない 乱数には正しい証しを返し、本文の要求には本物と
    // 同じく署名の無い平文の 503 を返す（署名の無い 503 を untrusted で断る誤りもここで分かる）
    const fake = async (input: string | URL | Request): Promise<Response> =>
      proved(String(input)) ?? new Response("Service Unavailable", { status: 503 });
    const api = new SashimonoClient({ token: TOKEN, port: 50000, timeoutMs: 5_000, fetch: fake as typeof fetch });
    const error = await caught(api.info());
    expect(error.kind).toBe("http");
    expect(error.status).toBe(503);
    expect(error.code).toBe("busy");
  });

  it("乱数を取る所で 503 でも busy で返す", async () => {
    // 乱数の道も同じ上限を通る ここだけ「乱数を受け取れない」と返すと、版の違いと取り違える
    const fake = async (): Promise<Response> => new Response("Service Unavailable", { status: 503 });
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: fake as typeof fetch });
    const error = await caught(api.info());
    expect(error.code).toBe("busy");
  });

  it("待つ長さを過ぎたら timeout", async () => {
    // 許可の窓に誰も答えないまま、呼ぶ側が止まり続けないように
    const api = client(hanging, [], 20);
    const error = await caught(api.call("get_project", {}));
    expect(error.kind).toBe("timeout");
  });

  it("呼ぶ側が取り消したら aborted", async () => {
    // 取り消しを timeout と混ぜると、呼ぶ側の止め方が分からない
    const api = client(hanging);
    const controller = new AbortController();
    const pending = api.call("get_project", {}, { signal: controller.signal });
    controller.abort();
    const error = await caught(pending);
    expect(error.kind).toBe("aborted");
  });

  it("ジョブを待つのは終わるまで 取り消しも様子で分かる", async () => {
    // 待つのをやめる前に終わった様子を読まないと、取り消しが間に合ったかが分からない
    let reads = 0;
    const api = client((url, init) => {
      if (init.method === "DELETE") {
        return json({ id: "j", operation: "add_text", state: "running", cancel_requested: true, result: null, error: null });
      }
      reads += 1;
      if (reads < 3) {
        return json({ id: "j", operation: "add_text", state: "running", cancel_requested: true, result: null, error: null });
      }
      expect(url).toContain("/v1/jobs/j");
      return json({
        id: "j",
        operation: "add_text",
        state: "cancelled",
        cancel_requested: true,
        result: null,
        error: { status: "refused", message: "取り消されました" },
      });
    });
    const cancelled = await api.cancelJob("j");
    expect(cancelled.cancel_requested).toBe(true);
    const job = await api.waitForJob("j", { intervalMs: 1 });
    expect(job.state).toBe("cancelled");
    expect(job.error?.status).toBe("refused");
    expect(reads).toBe(3);
  });

  it("ジョブの様子を読む答えが止まっても、待つ長さで切る", async () => {
    // 残りの時間を様子を読む要求に渡さないと、答えが止まったときに締め切りを過ぎても既定の
    // 30 秒まで待ち、timeoutMs を短くした呼ぶ側が止まり続ける
    const api = client(hanging);
    const started = Date.now();
    const error = await caught(api.waitForJob("j", { intervalMs: 1, timeoutMs: 50 }));
    expect(error.kind).toBe("timeout");
    expect(Date.now() - started).toBeLessThan(2_000);
  });

  it("締め切りの後に届いた完了は成功として返さない", async () => {
    // 100 ミリ秒遅れて届いた完了を、上限 5 ミリ秒の待ちで成功として返すと、呼ぶ側の締め切りと食い違う
    const api = client(
      () =>
        new Promise<Response>((resolve) =>
          setTimeout(
            () =>
              resolve(
                json({
                  id: "j",
                  operation: "add_text",
                  state: "succeeded",
                  cancel_requested: false,
                  result: { status: "ok", value: null, image: null },
                  error: null,
                }),
              ),
            100,
          ),
        ),
    );
    const error = await caught(api.waitForJob("j", { intervalMs: 1, timeoutMs: 5 }));
    expect(error.kind).toBe("timeout");
  });

  it("ジョブを待つ長さを過ぎたら timeout", async () => {
    // 終わらないジョブを待ち続けると、呼ぶ側の道具が止まったまま戻らない
    const api = client(() =>
      json({ id: "j", operation: "add_text", state: "running", cancel_requested: false, result: null, error: null }),
    );
    const error = await caught(api.waitForJob("j", { intervalMs: 5, timeoutMs: 20 }));
    expect(error.kind).toBe("timeout");
  });

  it("間隔が締め切りより長くても、締め切りの前に最後の様子を読む", async () => {
    // 次の間隔が締め切りを越えた所で諦めると、締め切りの前に終えたジョブを時間切れと返し、
    // 呼ぶ側は終わった編集を頼み直す
    // 時計は試験の時計（performance.now() と setTimeout を同じに進める） 本物の時計だと、CI が
    // 止まってタイマーが遅れたときに読み取りの回数が変わり、正しい SDK でも落ちる
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
    try {
      let reads = 0;
      const api = client(() => {
        reads += 1;
        return json({
          id: "j",
          operation: "add_text",
          state: reads < 2 ? "running" : "succeeded",
          cancel_requested: false,
          result: reads < 2 ? null : { status: "ok", value: null, image: null },
          error: null,
        });
      });
      const outcome = api.waitForJob("j", { intervalMs: 60_000, timeoutMs: 1_000 });
      // 1 回目（走っている）の後は、締め切りの 100 ミリ秒前まで待ってから最後を読む
      await vi.advanceTimersByTimeAsync(899);
      expect(reads).toBe(1);
      await vi.advanceTimersByTimeAsync(1);
      const job = await outcome;
      expect(job.state).toBe("succeeded");
      expect(reads).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("最後の様子でも走っていれば、締め切りまで待ってから timeout 3 回目は読まない", async () => {
    // 締め切りの前に時間切れと返すと、呼ぶ側の決めた長さより早く諦める 最後の 1 回の後も読み
    // 続けると、間隔を詰めた読み取りを締め切りまで何度も繰り返す
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
    try {
      let reads = 0;
      const api = client(() => {
        reads += 1;
        return json({ id: "j", operation: "add_text", state: "running", cancel_requested: false, result: null, error: null });
      });
      let settled = false;
      const outcome = api.waitForJob("j", { intervalMs: 60_000, timeoutMs: 1_000 }).then(
        () => {
          settled = true;
          return undefined;
        },
        (error: unknown) => {
          settled = true;
          return error;
        },
      );
      await vi.advanceTimersByTimeAsync(900);
      expect(reads).toBe(2);
      await vi.advanceTimersByTimeAsync(99);
      expect(settled).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      const error = await outcome;
      expect(error).toBeInstanceOf(SashimonoApiError);
      expect((error as SashimonoApiError).kind).toBe("timeout");
      // 最後に読んだ様子の後で終えたかもしれない 「終わらなかった」と言い切ると、呼ぶ側は終えた
      // 編集を頼み直す 確かめられなかったことと、同じ番号で読み直す道を伝える
      const message = (error as SashimonoApiError).message;
      expect(message).toContain("確かめられませんでした");
      expect(message).toContain('getJob("j")');
      expect(message).not.toContain("終わりませんでした");
      expect(reads).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("ジョブの締め切りの前に乱数の取得が切れたら、ジョブの時間切れとは言わない", async () => {
    // 乱数の 30 秒切れを「ジョブの終わりを確かめられませんでした」と返すと、様子を 1 度も
    // 読めていないのに、ジョブが遅いと取り違えて取り消しや頼み直しを選ぶ
    const timeout = vi
      .spyOn(AbortSignal, "timeout")
      .mockImplementation((ms: number) =>
        ms === 30_000
          ? AbortSignal.abort(new DOMException("乱数が切れた", "TimeoutError"))
          : new AbortController().signal,
      );
    try {
      const api = client(() => json({ id: "j", operation: "x", state: "running", cancel_requested: false, result: null, error: null }));
      const error = await caught(api.waitForJob("j", { timeoutMs: 120_000 }));
      expect(error.kind).toBe("timeout");
      expect(error.message).toContain("署名の乱数");
      expect(error.message).not.toContain("確かめられませんでした");
    } finally {
      timeout.mockRestore();
    }
  });
});

describe("転送", () => {
  it("乱数の要求も本文の要求も転送に付いて行かない", async () => {
    // 付いて行くと、署名した要求と本文（字幕などの引数）を転送先の知らない所へ送り直す
    const redirects: (RequestRedirect | undefined)[] = [];
    const fake = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
      redirects.push(init.redirect);
      const proof = proved(String(input));
      if (proof !== undefined) {
        return proof;
      }
      return signed(json(INFO), init);
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: fake as typeof fetch });
    await api.info();
    expect(redirects).toEqual(["error", "error"]);
  });
});

describe("合言葉の示し方", () => {
  it("合言葉そのものは送らず、乱数と要求の中身の署名を送る", async () => {
    // 合言葉を送ると、アプリが閉じた後に同じポートを取った別のプログラムへ渡る（確かめてから
    // 送るまでの間に入れ替わっても渡る） 署名なら渡るのはその 1 回の要求の署名だけ
    const seen: Seen[] = [];
    const api = client(() => json({ status: "ok", value: null, image: null }), seen);
    await api.call("add_text", { text: "署名" });
    const sent = seen[0];
    const headers = (sent?.init.headers ?? {}) as Record<string, string>;
    const everything = JSON.stringify(seen.map((item) => [item.url, item.init.headers, item.init.body]));
    expect(everything).not.toContain(TOKEN);
    expect(headers["Authorization"]).toBeUndefined();
    const nonce = headers["X-Sashimono-Nonce"] ?? "";
    expect(nonce).toMatch(/^nonce-for-tests-/);
    expect(headers["X-Sashimono-Signature"]).toBe(
      requestSignature(
        TOKEN,
        nonce,
        "POST",
        "127.0.0.1:50000",
        "/v1/operations/add_text",
        String(sent?.init.body),
      ),
    );
  });

  it("前のポートを取った物が本物の乱数で中継しても、本物では通らず答えも使わない", async () => {
    // アプリが同じ合言葉で別のポート（50001）へ移り、SDK が前のポート（50000）へ繋いだ形
    // 前のポートを取った物は本物から乱数を取って SDK に渡し、署名した要求を本物へ中継する
    // 本物へ届けるには Host を 50001 に書き換えるしかなく、署名は 50000 に結んであるので合わない
    const relayed: { host: string; signature: string; nonce: string; body: string }[] = [];
    const relay = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
      const url = String(input);
      const asked = new URL(url);
      if (asked.pathname === "/v1/nonce") {
        // 本物（50001）へ乱数を頼み直して返す 本物は受けた Host（50001）で証しを作る
        const clientNonce = asked.searchParams.get("client_nonce") ?? "";
        const nonce = "real-nonce-from-the-app-0001";
        return json({ nonce, proof: nonceProof(TOKEN, clientNonce, nonce, "127.0.0.1:50001") });
      }
      const headers = init.headers as Record<string, string>;
      relayed.push({
        host: new URL(url).host,
        signature: headers["X-Sashimono-Signature"] ?? "",
        nonce: headers["X-Sashimono-Nonce"] ?? "",
        body: String(init.body ?? ""),
      });
      // 中継した物は合言葉を知らないので、答えの署名を作れない（本物の答えをそのまま返しても、
      // 本物は署名で断る 断りの答えを結果として使うことは無い）
      return json(INFO);
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: relay as typeof fetch });
    const error = await caught(api.info());
    expect(error.kind).toBe("untrusted");
    // 本物の証しは本物が受けた Host（50001）に結ばれ、SDK が繋いだ先（50000）と合わない
    // 証しが合わないので、署名した要求そのものを送らない（中継する物は何も受け取らない）
    expect(relayed).toEqual([]);
    // 仮に送っていても、本物（50001）が比べる署名とは違う（繋ぐ先を署名に入れているため）
    const asIfSent = requestSignature(TOKEN, "n", "GET", "127.0.0.1:50000", "/v1/info", "");
    expect(asIfSent).not.toBe(requestSignature(TOKEN, "n", "GET", "127.0.0.1:50001", "/v1/info", ""));
  });

  it("偽の受け口が形の合う乱数を返しても本文を送らない", async () => {
    // 乱数を確かめずに本文を送ると、前にポートを取った物が submitJob の引数（字幕など）を読める
    const sent: { url: string; body: string }[] = [];
    const fake = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
      const url = String(input);
      sent.push({ url, body: String(init.body ?? "") });
      if (new URL(url).pathname === "/v1/nonce") {
        return json({ nonce: "looks-like-a-real-nonce-01", proof: "0".repeat(64) });
      }
      return json({ status: "ok", value: null, image: null });
    };
    const api = new SashimonoClient({
      token: TOKEN,
      port: 50000,
      timeoutMs: 5_000,
      fetch: fake as typeof fetch,
    });
    const error = await caught(api.submitJob("add_text", { text: "秘密の字幕" }));
    expect(error.kind).toBe("untrusted");
    expect(sent).toHaveLength(1);
    expect(JSON.stringify(sent)).not.toContain("秘密の字幕");
  });

  it("確かめの後に送り先が入れ替わったら、その答えは使わない", async () => {
    // 乱数は本物が出した（証しが合う）が、本文を送る直前にアプリが閉じて別の物がポートを取った形
    // 本文はその物に見えうる（確かめから送るまでのごく短い間だけ） 答えは署名で見分けて使わない
    const fake = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
      const url = String(input);
      const nonce = proved(url);
      if (nonce !== undefined) {
        return nonce;
      }
      return signed(json({ status: "ok", value: { forged: true }, image: null }), init, "other-token");
    };
    const api = new SashimonoClient({
      token: TOKEN,
      port: 50000,
      timeoutMs: 5_000,
      fetch: fake as typeof fetch,
    });
    const error = await caught(api.call("get_project", {}));
    expect(error.kind).toBe("untrusted");
  });

  it("合言葉の違う受け口の答えは使わない", async () => {
    // 合言葉を作り直す前の受け口や、別の合言葉で動く物の答えを、本物の答えとして使わない
    const other = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
      const url = String(input);
      const nonce = proved(url);
      if (nonce !== undefined) {
        return nonce;
      }
      return signed(json(INFO), init, "other-token");
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: other as typeof fetch });
    const error = await caught(api.info());
    expect(error.kind).toBe("untrusted");
  });

  it("要求のたびに新しい乱数で署名する", async () => {
    // 乱数を使い回すと、受け口は 2 度目を断る（使い回された署名を通さないため）
    const seen: Seen[] = [];
    const api = client(() => json(INFO), seen);
    await api.info();
    await api.info();
    const nonces = seen.map((item) => (item.init.headers as Record<string, string>)["X-Sashimono-Nonce"]);
    expect(new Set(nonces).size).toBe(2);
  });

  it("乱数を出さない相手には何も送らない", async () => {
    // 署名の乱数を出さないのは Sashimono Edit ではない 中身の要求を送らずに断る
    const sent: string[] = [];
    const fake = async (input: string | URL | Request): Promise<Response> => {
      sent.push(String(input));
      return json({ detail: "別のサーバ" });
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: fake as typeof fetch });
    const error = await caught(api.info());
    expect(error.kind).toBe("invalid_response");
    expect(sent).toHaveLength(1);
    expect(new URL(sent[0] ?? "").pathname).toBe("/v1/nonce");
  });

  it("並べた呼び出しの片方を取り消しても、もう片方は通る", async () => {
    // 乱数を分け合うと、取り消していない呼び出しまで巻き込んで失敗させる
    const api = client((url) =>
      url.endsWith("/v1/info") ? json(INFO) : json({ status: "ok", value: null, image: null }),
    );
    const controller = new AbortController();
    const first = api.call("get_project", {}, { signal: controller.signal });
    const second = api.call("list_tracks", {});
    controller.abort();
    const [cancelled, kept] = await Promise.allSettled([first, second]);
    expect(cancelled.status).toBe("rejected");
    expect(kept.status).toBe("fulfilled");
  });
});

describe("待つ長さ", () => {
  it("操作の呼び出しはアプリの待つ長さを先に読んで、それに余りを足して待つ", async () => {
    // SDK が既定の短い長さで先に切ると、本人が許可の窓に答えている最中に窓が畳まれる
    // （待つ長さ 600 秒の人） 呼ぶたびに待つ長さを読み直す（本人が途中で延ばしても効く）
    const seen: Seen[] = [];
    let waitSeconds = 600;
    const api = client(
      (url) =>
        url.endsWith("/v1/info")
          ? json({ ...INFO, wait_seconds: waitSeconds })
          : json({ status: "ok", value: null, image: null }),
      seen,
      null,
    );
    const timeout = vi.spyOn(AbortSignal, "timeout");
    try {
      await api.call("get_project", {});
      // 本人が設定で待つ長さを延ばした
      waitSeconds = 900;
      await api.call("list_tracks", {});
      // 乱数と /v1/info の待ちは既定の短い長さ（30 秒以下）なので除き、操作の要求の分だけを見る
      // 1 回ずつ、その時のアプリの待つ長さ + 受け口の余り（15 秒）+ SDK の余り（10 秒）を使う
      const long = timeout.mock.calls.map(([ms]) => ms).filter((ms) => ms > 30_000);
      expect(long).toHaveLength(2);
      expect(long[0]).toBeGreaterThan(615_000);
      expect(long[0]).toBeLessThanOrEqual(625_000);
      expect(long[1]).toBeGreaterThan(915_000);
      expect(long[1]).toBeLessThanOrEqual(925_000);
    } finally {
      timeout.mockRestore();
    }
    expect(seen.map((item) => new URL(item.url).pathname)).toEqual([
      "/v1/info",
      "/v1/operations/get_project",
      "/v1/info",
      "/v1/operations/list_tracks",
    ]);
  });

  it("既定の長さの call は、乱数を取る時間で許可の窓に答える時間を削らない", async () => {
    // アプリは本文を読んだ後に待ち始める 乱数を取る時間まで同じ長さに数えると、その分だけ SDK が
    // 先に切り、本人が許可の窓に答えている最中に窓が畳まれる
    const fake = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
      const url = String(input);
      const proof = proved(url);
      if (proof !== undefined) {
        await new Promise((resolve) => setTimeout(resolve, 150));
        return proof;
      }
      const response = url.endsWith("/v1/info") ? json(INFO) : json({ status: "ok", value: null, image: null });
      return signed(response, init);
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: fake as typeof fetch });
    // performance.now() と乱数の遅れ（setTimeout）を同じ試験の時計で進める 本物の時計だと、乱数の
    // 後に締め切りを決めてから残りを読むまでに CI が止まると 624998 のようにずれ、正しい SDK でも落ちる
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
    const timeout = vi.spyOn(AbortSignal, "timeout");
    try {
      const pending = api.call("get_project", {});
      // 乱数 2 回分（/v1/info の前と本文の前）それぞれ 150 ミリ秒かかる
      await vi.advanceTimersByTimeAsync(300);
      await pending;
      const calls = timeout.mock.calls.map(([ms]) => ms);
      // 乱数・/v1/info・乱数・本文 本文の待ちは乱数の後から数えるので、600 + 15 + 10 秒を丸ごと持つ
      // 乱数の 150 ミリ秒を引く誤りなら 624850 になる
      expect(calls).toHaveLength(4);
      expect(calls[2]).toBe(30_000);
      expect(calls[3]).toBe(625_000);
    } finally {
      timeout.mockRestore();
      vi.useRealTimers();
    }
  });

  it("乱数を取る時間も呼び出しの待つ長さに数える", async () => {
    // 乱数と本文の要求を別々に数えると、乱数に手間取った分だけ、呼ぶ側の決めた長さを越えて待つ
    const fake = async (input: string | URL | Request, init: RequestInit = {}): Promise<Response> => {
      const url = String(input);
      const proof = proved(url);
      if (proof !== undefined) {
        await new Promise((resolve) => setTimeout(resolve, 150));
        return proof;
      }
      return signed(json(INFO), init);
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: fake as typeof fetch });
    const timeout = vi.spyOn(AbortSignal, "timeout");
    try {
      await api.info({ timeoutMs: 1_000 });
      const [nonceMs, requestMs] = timeout.mock.calls.map(([ms]) => ms);
      expect(nonceMs).toBe(1_000);
      // 本文の要求に渡すのは残り（乱数に使った 150 ミリ秒ほどを引いた分）
      expect(requestMs).toBeLessThanOrEqual(1_000 - 100);
      expect(requestMs).toBeGreaterThan(0);
    } finally {
      timeout.mockRestore();
    }
  });

  it("乱数を取る間に待つ長さを使い切ったら、本文を送らずに timeout", async () => {
    // 使い切った後に送ると、受け口は動き始めるのに SDK はすぐ切って答えを捨てる
    const sent: string[] = [];
    const fake = async (input: string | URL | Request): Promise<Response> => {
      const url = String(input);
      sent.push(new URL(url).pathname);
      const proof = proved(url);
      if (proof !== undefined) {
        // 乱数の要求に渡した合図は無視して、待つ長さを過ぎてから答える
        await new Promise((resolve) => setTimeout(resolve, 80));
        return proof;
      }
      return json({ status: "ok", value: null, image: null });
    };
    const api = new SashimonoClient({ token: TOKEN, port: 50000, fetch: fake as typeof fetch });
    const error = await caught(api.call("get_project", {}, { timeoutMs: 30 }));
    expect(error.kind).toBe("timeout");
    expect(sent).toEqual(["/v1/nonce"]);
  });

  it("待つ長さ 0 は切らない（乱数だけは既定の短い長さで切る）", async () => {
    // 0 を「すぐ切る」と読むと、長く待ちたい呼ぶ側の要求が必ず時間切れになる
    const api = client(() => json(INFO), [], 0);
    const timeout = vi.spyOn(AbortSignal, "timeout");
    try {
      await api.info();
      expect(timeout.mock.calls.map(([ms]) => ms)).toEqual([30_000]);
    } finally {
      timeout.mockRestore();
    }
  });

  it("受け口の版の答えに待つ長さが無ければ形の違う答えとして断る", async () => {
    // 待つ長さを読めないまま既定で切ると、上の窓の畳み方が起きる
    const api = client(() => json({ app: "Sashimono Edit", version: "0.2.9", api_version: "1.0" }));
    const error = await caught(api.info());
    expect(error.kind).toBe("invalid_response");
  });
});
