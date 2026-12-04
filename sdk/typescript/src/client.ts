// Sashimono Edit の HTTP の API（#507）を呼ぶ型付きのクライアント
//
// 型は src/schema.ts（openapi.json から openapi-typescript で作った物）から引く 手で書き直すと、
// アプリの操作の引数が変わったときに型だけ古いまま通る
// 受け取った本文は型を信じずに形を確かめる（実行時の不正データ） 古い版のアプリや、同じポートで
// 別のプログラムが答えたときに、型の上では正しい値として扱うと誤った値で先へ進む

import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";

import type { components, operations } from "./schema.ts";

export type ApiInfo = components["schemas"]["ApiInfo"];
export type OperationInfo = components["schemas"]["OperationInfo"];
export type OperationResult = components["schemas"]["OperationResult"];
export type ErrorBody = components["schemas"]["ErrorBody"];
export type ErrorStatus = ErrorBody["status"];
export type Job = components["schemas"]["JobBody"];
export type JobState = Job["state"];

/** 受け口そのものの道（操作ではない物） 操作の名前の一覧から外す */
type ServiceOperation =
  | "api_info"
  | "issue_nonce"
  | "list_operations"
  | "submit_job"
  | "get_job"
  | "cancel_job";

/** 呼べる操作の名前 アプリの契約の操作の名前と同じ */
export type OperationName = Exclude<keyof operations, ServiceOperation>;

/** 操作の引数の型 契約の JSON Schema から作った物 */
export type OperationArgs<N extends OperationName> = operations[N] extends {
  requestBody: { content: { "application/json": infer Body } };
}
  ? Body
  : never;

/** この SDK が話せる契約の版の頭の数 アプリの ``API_VERSION`` の頭と合わなければ呼ばない */
export const SUPPORTED_API_MAJOR = 1;

/** 既定のポート アプリの設定の既定と同じ */
export const DEFAULT_PORT = 47823;

export type ErrorKind =
  /** 受け口が断った（``code`` に断りの種類 ``status`` に状態の番号） */
  | "http"
  /** 繋がらない・途中で切れた（アプリが起動していない・設定が切・ポートが違う） */
  | "network"
  /** 待つ長さを過ぎた */
  | "timeout"
  /** 呼んだ側が取り消した */
  | "aborted"
  /** 答えの形が契約と違う（別のプログラムが答えた・版が合わない） */
  | "invalid_response"
  /** アプリの契約の版がこの SDK と合わない */
  | "version"
  /** 答えの署名が合わない（合言葉を知らない物が答えた アプリが移った後の前のポートなど） */
  | "untrusted";

export class SashimonoApiError extends Error {
  override readonly name = "SashimonoApiError";
  readonly kind: ErrorKind;
  /** 状態の番号（``http`` のときだけ） */
  readonly status: number | undefined;
  /** 受け口の断りの種類（``http`` のときだけ） */
  readonly code: ErrorStatus | undefined;

  constructor(
    kind: ErrorKind,
    message: string,
    options: { status?: number; code?: ErrorStatus; cause?: unknown } = {},
  ) {
    super(message, options.cause === undefined ? undefined : { cause: options.cause });
    this.kind = kind;
    this.status = options.status;
    this.code = options.code;
  }
}

export interface ClientOptions {
  /** 設定画面の「HTTP の API」の合言葉 */
  token: string;
  /** 受け口のポート 省けば既定（47823） */
  port?: number;
  /** ``http://127.0.0.1:<ポート>`` の代わりに使う所 試験用 */
  baseUrl?: string;
  /** 許可の窓と取り消しの名前に出る名乗り（「外の AI HTTP <名乗り>」） */
  clientName?: string;
  /**
   * 1 回の呼び出しを待つ長さ（ミリ秒） 0 で切らない
   * 省くと、操作の呼び出し（call）はアプリの「外の AI の頼みを待つ長さ」に余りを足した長さ
   * （/v1/info で読む）、ほかの道は 30 秒 本人が許可の窓に答えている最中に SDK が切ると、
   * 切れた合図で窓が畳まれ、答えが無駄になる
   */
  timeoutMs?: number;
  /** 差し替える fetch 試験用 */
  fetch?: typeof fetch;
}

export interface CallOptions {
  signal?: AbortSignal;
  /** この呼び出しだけの待つ長さ（ミリ秒） */
  timeoutMs?: number;
}

export interface WaitOptions extends CallOptions {
  /** 様子を読む間隔（ミリ秒） 既定 500 */
  intervalMs?: number;
}

// 契約の種類を 1 つ残らず並べる satisfies で、契約に種類が足されたのに書き足し忘れると型検査で落ちる
// （足し忘れると、新しい断りの種類が「形の違う答え」に化ける）
const ERROR_STATUS_NAMES = {
  refused: true,
  invalid: true,
  unknown: true,
  unauthorized: true,
  forbidden: true,
  not_found: true,
  too_large: true,
  unsupported_media_type: true,
  busy: true,
  timeout: true,
} as const satisfies Record<ErrorStatus, true>;
const JOB_STATE_NAMES = {
  running: true,
  succeeded: true,
  failed: true,
  cancelled: true,
} as const satisfies Record<JobState, true>;
const ERROR_STATUSES: ReadonlySet<string> = new Set(Object.keys(ERROR_STATUS_NAMES));
const JOB_STATES: ReadonlySet<string> = new Set(Object.keys(JOB_STATE_NAMES));

/** 操作の呼び出し以外の道を待つ既定の長さ（ミリ秒） */
const SHORT_TIMEOUT_MS = 30_000;
/** waitForJob の最後の様子を読み始める、締め切りの前の長さ（ミリ秒） 同じ PC の中の往復の分 */
const LAST_POLL_LEAD_MS = 100;
/** アプリの待つ長さに足す SDK の余り（秒） 受け口の答えが届き終える分 */
const CALL_MARGIN_SECONDS = 10;
/** 署名に混ぜる名前（受け口の ``signing.SIGNATURE_CONTEXT`` ``RESPONSE_CONTEXT`` と同じ） */
const SIGNATURE_CONTEXT = "sashimono-http-api-request-v1";
const RESPONSE_CONTEXT = "sashimono-http-api-response-v1";
const NONCE_CONTEXT = "sashimono-http-api-nonce-v1";

function sha256(body: string | Uint8Array): string {
  return createHash("sha256").update(body).digest("hex");
}

function hmacOf(token: string, parts: string[]): string {
  return createHmac("sha256", token).update(parts.join("\n"), "utf-8").digest("hex");
}

/**
 * 1 つの要求の署名 受け口（``sashimono.http_api.signing.signature``）と同じ式
 * 乱数・メソッド・繋ぐ先（Host の見出し 小文字）・道（問いの部分を含む 送ったままの形）・
 * 本文の SHA-256 を改行でつなぎ、合言葉で HMAC する 繋ぐ先を入れるので、別のポートへ中継しても通らない
 */
export function requestSignature(
  token: string,
  nonce: string,
  method: string,
  host: string,
  target: string,
  body: string,
): string {
  const digest = sha256(Buffer.from(body, "utf-8"));
  return hmacOf(token, [SIGNATURE_CONTEXT, nonce, method.toUpperCase(), host.toLowerCase(), target, digest]);
}

/** 乱数を出すときの、合言葉を知っている証し 受け口（``signing.nonce_proof``）と同じ式 */
export function nonceProof(token: string, clientNonce: string, nonce: string, host: string): string {
  return hmacOf(token, [NONCE_CONTEXT, clientNonce, nonce, host.toLowerCase()]);
}

/** 答えの署名 受け口（``signing.response_signature``）と同じ式 */
export function responseSignature(
  token: string,
  nonce: string,
  status: number,
  body: Uint8Array,
): string {
  return hmacOf(token, [RESPONSE_CONTEXT, nonce, String(status), sha256(body)]);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function invalid(what: string, value: unknown): SashimonoApiError {
  const shown = JSON.stringify(value)?.slice(0, 200) ?? String(value);
  return new SashimonoApiError("invalid_response", `${what}の形が契約と違います: ${shown}`);
}

function asErrorBody(value: unknown): ErrorBody | undefined {
  if (
    isRecord(value) &&
    typeof value["status"] === "string" &&
    ERROR_STATUSES.has(value["status"]) &&
    typeof value["message"] === "string"
  ) {
    return { status: value["status"] as ErrorStatus, message: value["message"] };
  }
  return undefined;
}

function asResult(value: unknown): OperationResult {
  if (!isRecord(value) || value["status"] !== "ok") {
    throw invalid("操作の結果", value);
  }
  const image = value["image"] ?? null;
  if (image !== null) {
    if (
      !isRecord(image) ||
      image["mime_type"] !== "image/png" ||
      typeof image["data_base64"] !== "string" ||
      typeof image["caption"] !== "string"
    ) {
      throw invalid("絵の結果", image);
    }
  }
  return {
    status: "ok",
    value: value["value"] ?? null,
    image: image as NonNullable<OperationResult["image"]> | null,
  };
}

function asInfo(value: unknown): ApiInfo {
  if (
    isRecord(value) &&
    typeof value["app"] === "string" &&
    typeof value["version"] === "string" &&
    typeof value["api_version"] === "string" &&
    typeof value["wait_seconds"] === "number" &&
    typeof value["grace_seconds"] === "number"
  ) {
    return {
      app: value["app"],
      version: value["version"],
      api_version: value["api_version"],
      wait_seconds: value["wait_seconds"],
      grace_seconds: value["grace_seconds"],
    };
  }
  throw invalid("受け口の版", value);
}

// 操作の確かめの種類 契約に種類が足されたのに書き足し忘れると型検査で落ちる（上と同じ）
const SAFETY_NAMES = {
  read_only: true,
  undoable: true,
  irreversible: true,
} as const satisfies Record<OperationInfo["safety"], true>;
const GATE_NAMES = {
  none: true,
  undoable: true,
  ask_first: true,
  every_time: true,
  question: true,
} as const satisfies Record<OperationInfo["gate"], true>;
const SAFETIES: ReadonlySet<string> = new Set(Object.keys(SAFETY_NAMES));
const GATES: ReadonlySet<string> = new Set(Object.keys(GATE_NAMES));

function asOperations(value: unknown): OperationInfo[] {
  if (!Array.isArray(value)) {
    throw invalid("操作の一覧", value);
  }
  // 欄を 1 つずつ確かめる 名前と引数の形だけを見て返すと、確かめの種類（safety gate）が欠けた
  // 答えを呼ぶ側が読み、許可の窓が出るかを取り違える
  return value.map((item: unknown): OperationInfo => {
    if (
      !isRecord(item) ||
      typeof item["name"] !== "string" ||
      typeof item["description"] !== "string" ||
      !isRecord(item["input_schema"]) ||
      typeof item["safety"] !== "string" ||
      !SAFETIES.has(item["safety"]) ||
      typeof item["gate"] !== "string" ||
      !GATES.has(item["gate"]) ||
      !Array.isArray(item["asks_to_send"]) ||
      !item["asks_to_send"].every((kind: unknown) => typeof kind === "string")
    ) {
      throw invalid("操作", item);
    }
    return {
      name: item["name"],
      description: item["description"],
      input_schema: item["input_schema"],
      safety: item["safety"] as OperationInfo["safety"],
      gate: item["gate"] as OperationInfo["gate"],
      asks_to_send: item["asks_to_send"] as string[],
    };
  });
}

function asJob(value: unknown): Job {
  if (
    !isRecord(value) ||
    typeof value["id"] !== "string" ||
    typeof value["operation"] !== "string" ||
    typeof value["state"] !== "string" ||
    !JOB_STATES.has(value["state"]) ||
    typeof value["cancel_requested"] !== "boolean"
  ) {
    throw invalid("ジョブ", value);
  }
  if (value["state"] === "running" && (value["result"] != null || value["error"] != null)) {
    // 走っている間は結果も断りも空（契約） 片方でも入っていれば、終わったのか走っているのかが
    // 決まらない答え 受け取ると、呼ぶ側が結果を使ってよいかを取り違える
    throw invalid("走っているジョブ", value);
  }
  const result = value["result"] == null ? null : asResult(value["result"]);
  const rawError = value["error"] ?? null;
  const error = rawError === null ? null : asErrorBody(rawError);
  if (error === undefined) {
    throw invalid("ジョブの断り", rawError);
  }
  return {
    id: value["id"],
    operation: value["operation"],
    state: value["state"] as JobState,
    cancel_requested: value["cancel_requested"],
    result,
    error,
  };
}

/** ``api_version`` の頭の数 読めなければ ``undefined`` */
export function majorOf(version: string): number | undefined {
  const head = /^(\d+)\./.exec(version);
  return head?.[1] === undefined ? undefined : Number(head[1]);
}

export class SashimonoClient {
  readonly baseUrl: string;
  readonly #token: string;
  readonly #clientName: string | undefined;
  readonly #timeoutMs: number | undefined;
  readonly #fetch: typeof fetch;

  constructor(options: ClientOptions) {
    if (!options.token) {
      // 空の合言葉で送ると必ず 401 になる 早く分かるようにここで止める
      throw new SashimonoApiError("http", "合言葉（token）を渡してください", { status: 401 });
    }
    this.baseUrl = (options.baseUrl ?? `http://127.0.0.1:${options.port ?? DEFAULT_PORT}`).replace(
      /\/+$/,
      "",
    );
    this.#token = options.token;
    this.#clientName = options.clientName;
    this.#timeoutMs = options.timeoutMs;
    this.#fetch = options.fetch ?? globalThis.fetch.bind(globalThis);
  }

  /** 受け口の名前と版 */
  async info(options: CallOptions = {}): Promise<ApiInfo> {
    return asInfo(await this.#request("GET", "/v1/info", undefined, options));
  }

  /**
   * 契約の版がこの SDK と合うかを確かめる 合わなければ ``version`` の誤りを投げる
   * 頭の数が違うアプリへ型の上では正しい要求を送ると、名前や欄の意味が違って断られるか、
   * 違う意味で動く
   */
  async checkVersion(options: CallOptions = {}): Promise<ApiInfo> {
    const info = await this.info(options);
    const major = majorOf(info.api_version);
    if (major !== SUPPORTED_API_MAJOR) {
      throw new SashimonoApiError(
        "version",
        `アプリの契約の版 ${info.api_version}（${info.app} ${info.version}）はこの SDK` +
          `（${SUPPORTED_API_MAJOR}.x）と合いません SDK かアプリを合う版にしてください`,
      );
    }
    return info;
  }

  /** 呼べる操作の一覧 */
  async listOperations(options: CallOptions = {}): Promise<OperationInfo[]> {
    return asOperations(await this.#request("GET", "/v1/operations", undefined, options));
  }

  /**
   * 操作を 1 つ呼び、答えが出るまで待つ 編集は本人がアプリの画面で許すまで待つ
   * （アプリの設定「外の AI の頼みを待つ長さ」まで） 断られたら ``http`` の誤りを投げる
   */
  async call<N extends OperationName>(
    name: N,
    args: OperationArgs<N>,
    options: CallOptions = {},
  ): Promise<OperationResult> {
    if (options.timeoutMs === undefined && this.#timeoutMs === undefined) {
      // 待つ長さはアプリの設定で決まるので、呼ぶたびに読み直す（本人の答えを待つ途中で切らない）
      // 前に読んだ値を使い続けると、本人が設定で待つ長さを延ばした後も古い短い長さで切り、
      // 許可の窓が畳まれる 読むのは同じ PC の中の短い往復 1 回
      // 長さはこの呼び出しが読んだ答えから出す（クライアントに覚えさせない） 覚えさせると、並べた
      // 呼び出しの片方が後から届いた古い長さで上書きし、もう片方まで短い長さで切る
      const info = await this.info(options.signal ? { signal: options.signal } : {});
      const seconds = info.wait_seconds + info.grace_seconds + CALL_MARGIN_SECONDS;
      // 本文の待ちは乱数を取った後から数える アプリは本文を読んだ後に待ち始めるので、乱数を取る
      // 時間まで同じ長さに数えると、その分だけ許可の窓に答える時間を SDK が先に切る
      return asResult(
        await this.#request(
          "POST",
          `/v1/operations/${encodeURIComponent(name)}`,
          args,
          { ...options, timeoutMs: seconds * 1000 },
          true,
        ),
      );
    }
    return asResult(
      await this.#request("POST", `/v1/operations/${encodeURIComponent(name)}`, args, options),
    );
  }

  /** 操作をジョブとして始める すぐ番号が返る 様子は ``getJob`` か ``waitForJob`` で読む */
  async submitJob<N extends OperationName>(
    name: N,
    args: OperationArgs<N>,
    options: CallOptions = {},
  ): Promise<Job> {
    return asJob(
      await this.#request("POST", "/v1/jobs", { operation: name, arguments: args }, options),
    );
  }

  async getJob(id: string, options: CallOptions = {}): Promise<Job> {
    return asJob(await this.#request("GET", `/v1/jobs/${encodeURIComponent(id)}`, undefined, options));
  }

  /**
   * ジョブの取り消しを頼む アプリの画面で動き始めた編集は止められない
   * 終わった様子が ``cancelled`` なら作品は変わっていない ``succeeded`` なら間に合わなかった
   */
  async cancelJob(id: string, options: CallOptions = {}): Promise<Job> {
    return asJob(
      await this.#request("DELETE", `/v1/jobs/${encodeURIComponent(id)}`, undefined, options),
    );
  }

  /** ジョブが終わるまで待つ ``signal`` で待つのをやめてもジョブは取り消さない（``cancelJob``） */
  async waitForJob(id: string, options: WaitOptions = {}): Promise<Job> {
    const interval = options.intervalMs ?? 500;
    // timeoutMs を省くか 0 なら、全体の締め切りは置かない（様子を読む 1 回ずつは既定の長さで切る）
    const limit = options.timeoutMs ?? 0;
    // 時刻は performance.now()（戻らない時計）で測る Date.now() は PC の時計合わせで飛び、
    // 締め切りが急に来たり延びたりする
    const deadline = limit > 0 ? performance.now() + limit : undefined;
    // 最後に読んだ様子が走っていても、その後で締め切りまでに終えたかもしれない 「終わらなかった」と
    // 言い切ると、呼ぶ側は終えた編集を頼み直し、2 回入る 確かめられなかったことだけを伝え、
    // 頼み直す前に同じ番号で様子を読むよう案内する
    const expired = (): SashimonoApiError =>
      new SashimonoApiError(
        "timeout",
        `ジョブ ${id} が終わったことを ${limit} ミリ秒のうちに確かめられませんでした` +
          ` 終わっているかもしれないので、頼み直す前に getJob("${id}") で様子を読んでください`,
      );
    let lastPoll = false;
    for (;;) {
      // 残りの時間を様子を読む要求にも渡す 渡さないと、答えが止まったときに締め切りを過ぎても
      // 要求の既定の長さ（30 秒）まで待ち続ける
      const remaining = deadline === undefined ? undefined : deadline - performance.now();
      if (remaining !== undefined && remaining <= 0) {
        throw expired();
      }
      let job: Job;
      try {
        job = await this.getJob(id, {
          ...(options.signal ? { signal: options.signal } : {}),
          ...(remaining === undefined ? {} : { timeoutMs: remaining }),
        });
      } catch (error) {
        // ジョブ全体の締め切りに着いたときだけ「終わったことを確かめられませんでした」に直す 締め切りの前に 1 回の
        // 読み取り（乱数の 30 秒など）が切れただけなら、その訳のまま返す 直すと、様子を 1 度も
        // 読めていないのに、ジョブが遅いと取り違える（1 ミリ秒の余りはタイマーの丸めの分）
        if (
          error instanceof SashimonoApiError &&
          error.kind === "timeout" &&
          deadline !== undefined &&
          performance.now() >= deadline - 1
        ) {
          throw expired();
        }
        throw error;
      }
      // 締め切りの後に届いた様子は使わない 締め切りで諦めると決めた呼ぶ側に、後から成功を返すと
      // 呼ぶ側の時計と食い違う
      if (deadline !== undefined && performance.now() > deadline) {
        throw expired();
      }
      if (job.state !== "running") {
        return job;
      }
      if (deadline !== undefined) {
        const left = deadline - performance.now();
        if (lastPoll || left <= 0) {
          // 最後の様子も走っていた 締め切りまでは待ってから時間切れにする（締め切りの前に
          // 時間切れと返すと、呼ぶ側の決めた長さより早く諦めたことになる）
          await sleep(Math.max(0, left), options.signal);
          throw expired();
        }
        if (interval >= left) {
          // 次の間隔が締め切りを越えるときも、そこで諦めずに締め切りの間際に 1 度だけ様子を読む
          // 諦めると、締め切りの前に終えたジョブを時間切れと返す 読み始めは締め切りの
          // LAST_POLL_LEAD_MS 前（残りが短ければ残りの半分）で、その分を読み取りの往復に充てる
          // （締め切りの後に届いた様子は上で使わない）
          lastPoll = true;
          await sleep(left - Math.min(LAST_POLL_LEAD_MS, left / 2), options.signal);
          continue;
        }
      }
      await sleep(interval, options.signal);
    }
  }

  async #request(
    method: "GET" | "POST" | "DELETE",
    path: string,
    body: unknown,
    options: CallOptions,
    /** 真なら ``timeoutMs`` は本文の要求だけの長さ（乱数は既定の短い長さで別に切る） */
    afterNonce = false,
  ): Promise<unknown> {
    // 合言葉そのものは送らず、受け口が出した使い捨ての乱数と要求の中身に署名して送る
    // 合言葉を送ると、アプリが閉じた後に同じポートを取った別のプログラムへ渡りうる（確かめてから
    // 送るまでの間にも入れ替わりうる） 署名なら渡るのはこの 1 回の要求の署名だけで、乱数は本物の
    // 受け口が 1 度で消すので使い回せない 乱数は呼び出しごとに、呼び出しの取り消しの合図で取る
    // 本文を送る前に、乱数を出した相手が合言葉を知っているかを確かめる（合わなければ本文を送らない）
    // 確かめた直後に 1 回だけ送る 確かめと送るの間に入れ替わりうるのは、アプリが閉じて別の物が
    // ポートを取るまでのごく短い間だけで、そのときは答えの署名で断る
    // 乱数を取る要求と本文の要求は、この呼び出しの待つ長さ 1 つを分け合う（締め切りは始めに 1 度だけ
    // 決める） 別々に数えると、乱数に手間取った分だけ呼ぶ側の決めた長さを越えて待つ
    // 0 は切らない（乱数だけは既定の短い長さで切る 乱数を出さない相手に止まり続けない）
    // afterNonce（call の既定の長さ）だけは、本文の締め切りを乱数を取った後に決める
    const timeoutMs = options.timeoutMs ?? this.#timeoutMs ?? SHORT_TIMEOUT_MS;
    let deadline = timeoutMs > 0 && !afterNonce ? performance.now() + timeoutMs : undefined;
    const timedOut = (): SashimonoApiError =>
      new SashimonoApiError("timeout", `${timeoutMs} ミリ秒待っても答えがありませんでした`);
    const nonce = await fetchNonce(
      this.#fetch,
      this.baseUrl,
      this.#token,
      options.signal,
      timeoutMs > 0 && !afterNonce
        ? Math.min(SHORT_TIMEOUT_MS, Math.ceil(timeoutMs))
        : SHORT_TIMEOUT_MS,
    );
    if (afterNonce && timeoutMs > 0) {
      deadline = performance.now() + timeoutMs;
    }
    const payload = body === undefined ? "" : JSON.stringify(body);
    const signals: AbortSignal[] = [];
    if (options.signal) {
      signals.push(options.signal);
    }
    let timeout: AbortSignal | undefined;
    if (deadline !== undefined) {
      const remaining = deadline - performance.now();
      if (remaining <= 0) {
        // 乱数を取る間に使い切った 送ってから切ると、受け口は動き始めるのに答えを捨てることになる
        throw timedOut();
      }
      // AbortSignal.timeout は整数のミリ秒しか受けない
      timeout = AbortSignal.timeout(Math.ceil(remaining));
      signals.push(timeout);
    }
    const headers: Record<string, string> = {
      "X-Sashimono-Nonce": nonce,
      "X-Sashimono-Signature": requestSignature(
        this.#token,
        nonce,
        method,
        new URL(this.baseUrl).host,
        path,
        payload,
      ),
    };
    if (this.#clientName) {
      // 見出しは ASCII しか運べない 日本語の名乗りをそのまま入れると fetch が送る前に落ちる
      headers["X-Sashimono-Client"] = encodeURIComponent(this.#clientName);
    }
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    let response: Response;
    try {
      response = await this.#fetch(`${this.baseUrl}${path}`, {
        method,
        headers,
        // 行き先を変えさせない 受け口は転送を返さないので、転送は別の物の答え 付いて行くと、
        // 署名した要求（と本文）を転送先の知らない所へ送り直す
        redirect: "error",
        ...(body === undefined ? {} : { body: payload }),
        ...(signals.length > 0 ? { signal: AbortSignal.any(signals) } : {}),
      });
    } catch (cause) {
      throw failure(cause, options.signal, timeout, timeoutMs);
    }
    let bytes: Uint8Array;
    try {
      bytes = new Uint8Array(await response.arrayBuffer());
    } catch (cause) {
      throw failure(cause, options.signal, timeout, timeoutMs);
    }
    // 答えの署名を確かめてから使う 偽の受け口（アプリが移った後の前のポートを取った物など）が
    // 作った答えを結果として使わない 断りの答えは受け口の守りが署名の前に返すこともあるので、
    // 署名が無いことだけは許す（断りなので、偽でも結果として使われない）
    const given = response.headers.get("x-sashimono-response-signature");
    if (given !== null || response.ok) {
      const expected = responseSignature(this.#token, nonce, response.status, bytes);
      if (given === null || given.toLowerCase() !== expected) {
        throw new SashimonoApiError(
          "untrusted",
          `${this.baseUrl} の答えの署名が合いません 合言葉を知らない物が答えています` +
            " アプリが起動していて、ポートと合言葉が合っているかを確かめてください",
          { status: response.status },
        );
      }
    }
    if (response.status === 503) {
      // 同時に繋げる数の上限で、受け口の手前（uvicorn）が断った 本文は JSON でも署名付きでもない
      // ので、読む前に見分ける 読んでから断ると「形の違う答え」になり、待てば通ることが伝わらない
      throw overloaded(response.status);
    }
    const text = new TextDecoder("utf-8").decode(bytes);
    let parsed: unknown;
    try {
      parsed = text === "" ? undefined : JSON.parse(text);
    } catch (cause) {
      throw new SashimonoApiError(
        "invalid_response",
        `答えを JSON として読めません（状態 ${response.status}）: ${text.slice(0, 200)}`,
        { status: response.status, cause },
      );
    }
    if (!response.ok) {
      const error = asErrorBody(parsed);
      if (error === undefined) {
        throw new SashimonoApiError(
          "invalid_response",
          `断りの形が契約と違います（状態 ${response.status}）: ${text.slice(0, 200)}`,
          { status: response.status },
        );
      }
      throw new SashimonoApiError("http", error.message, {
        status: response.status,
        code: error.status,
      });
    }
    return parsed;
  }
}

/** 署名に使う使い捨ての乱数を受け口から取る（``GET /v1/nonce`` 合言葉は要らない） */
async function fetchNonce(
  fetcher: typeof fetch,
  baseUrl: string,
  token: string,
  signal: AbortSignal | undefined,
  timeoutMs: number,
): Promise<string> {
  const clientNonce = randomBytes(24).toString("base64url");
  const timeout = AbortSignal.timeout(timeoutMs);
  let response: Response;
  let text: string;
  try {
    response = await fetcher(`${baseUrl}/v1/nonce?client_nonce=${clientNonce}`, {
      method: "GET",
      // 本文の要求と同じく転送に付いて行かない（転送先の物の乱数で署名を作らない）
      redirect: "error",
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    });
    text = await response.text();
  } catch (cause) {
    // 時間切れの文に「署名の乱数」と書く 本文の要求の時間切れと分かれていないと、ジョブを
    // 待つ呼ぶ側が、乱数を取れなかったのかジョブが遅いのかを見分けられない
    throw failure(cause, signal, timeout, timeoutMs, "署名の乱数の答え");
  }
  if (response.status === 503) {
    throw overloaded(response.status);
  }
  // 形を信じずに受ける null や配列や数が返ったときに、欄を取り出す所で TypeError を投げず、
  // 「乱数を受け取れない」として断る
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    parsed = undefined;
  }
  const nonce = isRecord(parsed) ? parsed["nonce"] : undefined;
  const proof = isRecord(parsed) ? parsed["proof"] : undefined;
  if (!response.ok || typeof nonce !== "string" || !/^[A-Za-z0-9_-]{16,128}$/.test(nonce)) {
    throw new SashimonoApiError(
      "invalid_response",
      `${baseUrl} から署名の乱数を受け取れません（状態 ${response.status}） Sashimono Edit が` +
        "答えていないか、版が合いません",
      { status: response.status },
    );
  }
  const expected = Buffer.from(nonceProof(token, clientNonce, nonce, new URL(baseUrl).host), "utf-8");
  const given = Buffer.from(typeof proof === "string" ? proof.toLowerCase() : "", "utf-8");
  if (given.length !== expected.length || !timingSafeEqual(given, expected)) {
    throw new SashimonoApiError(
      "untrusted",
      `${baseUrl} で乱数を出した相手は合言葉を知りません 本文は送っていません` +
        " アプリが起動していて、ポートと合言葉が合っているかを確かめてください",
      { status: response.status },
    );
  }
  return nonce;
}

function overloaded(status: number): SashimonoApiError {
  return new SashimonoApiError(
    "http",
    "Sashimono Edit が混んでいて（同時に繋げる数の上限）、この要求を受け付けませんでした" +
      " 動かしていないので、少し待ってから頼み直してください",
    { status, code: "busy" },
  );
}

function failure(
  cause: unknown,
  signal: AbortSignal | undefined,
  timeout: AbortSignal | undefined,
  timeoutMs: number,
  what = "答え",
): SashimonoApiError {
  if (signal?.aborted) {
    return new SashimonoApiError("aborted", "取り消しました", { cause });
  }
  if (timeout?.aborted) {
    return new SashimonoApiError("timeout", `${timeoutMs} ミリ秒待っても${what}がありませんでした`, {
      cause,
    });
  }
  return new SashimonoApiError(
    "network",
    "Sashimono Edit に繋がりません アプリが起動していて、設定「HTTP の API を受け付ける」が入っているか、" +
      "ポートが合っているかを確かめてください",
    { cause },
  );
}

function sleep(ms: number, signal: AbortSignal | undefined): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new SashimonoApiError("aborted", "取り消しました", { cause: signal.reason }));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = (): void => {
      clearTimeout(timer);
      reject(new SashimonoApiError("aborted", "取り消しました", { cause: signal?.reason }));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}
