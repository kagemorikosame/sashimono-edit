// 本物の受け口との往復 アプリの代わりに tools/http_api_fixture.py（画面を出さない作品と本物の
// ブリッジ）を子として起こし、SDK から叩く
// Python は SASHIMONO_PYTHON か、上のフォルダの .venv\Scripts\python.exe を使う CI では
// 見つからなければ落とす（飛ばすと、往復が壊れても CI が通る）

import { type ChildProcessWithoutNullStreams, spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { SashimonoApiError, SashimonoClient } from "../src/index.ts";

const here = dirname(fileURLToPath(import.meta.url));
const repository = resolve(here, "..", "..", "..");

function findPython(): string | undefined {
  const given = process.env["SASHIMONO_PYTHON"];
  if (given) {
    return given;
  }
  // worktree の中でも、元のリポジトリの .venv を見つけられるよう上へ辿る
  let folder = repository;
  for (;;) {
    const candidate = join(folder, ".venv", "Scripts", "python.exe");
    if (existsSync(candidate)) {
      return candidate;
    }
    const parent = dirname(folder);
    if (parent === folder) {
      return undefined;
    }
    folder = parent;
  }
}

const python = findPython();
if (python === undefined && process.env["CI"]) {
  throw new Error("往復の試験に使う Python が見つかりません SASHIMONO_PYTHON を渡してください");
}

interface Started {
  port: number;
  token: string;
}

let child: ChildProcessWithoutNullStreams | undefined;
let started: Started;
let api: SashimonoClient;

async function startFixture(executable: string): Promise<Started> {
  const process_ = spawn(executable, [join(repository, "tools", "http_api_fixture.py")], {
    cwd: repository,
    env: { ...process.env, PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" },
    windowsHide: true,
  });
  child = process_;
  let errors = "";
  process_.stderr.setEncoding("utf-8");
  process_.stderr.on("data", (chunk: string) => {
    errors += chunk;
  });
  const lines = createInterface({ input: process_.stdout });
  const first = await new Promise<string>((resolveLine, reject) => {
    lines.once("line", resolveLine);
    process_.once("exit", (code) => reject(new Error(`受け口の子が ${code} で終わりました\n${errors}`)));
  });
  const parsed = JSON.parse(first) as Partial<Started> & { error?: string };
  if (parsed.port === undefined || parsed.token === undefined) {
    throw new Error(`受け口を開けませんでした: ${parsed.error ?? first}\n${errors}`);
  }
  return { port: parsed.port, token: parsed.token };
}

async function raw(path: string, init: RequestInit = {}): Promise<Response> {
  return fetch(`http://127.0.0.1:${started.port}${path}`, init);
}

describe.skipIf(python === undefined)("Python の受け口との往復", () => {
  beforeAll(async () => {
    started = await startFixture(python as string);
    api = new SashimonoClient({ port: started.port, token: started.token, clientName: "vitest の往復" });
  }, 120_000);

  afterAll(async () => {
    // 合図で止まった子は exitCode が null のまま signalCode が付く 両方を見ないと、もう来ない
    // exit を待ち続けて後始末が時間切れになる（#609 の CI の Linux で起きた）
    if (child !== undefined && child.exitCode === null && child.signalCode === null) {
      const exited = new Promise((done) => child?.once("exit", done));
      // 標準入力を閉じると子は受け口を閉じて終わる 終わらなければ止める
      child.stdin.end();
      const timer = setTimeout(() => child?.kill(), 10_000);
      await exited;
      clearTimeout(timer);
    }
  });

  it("契約の版が合う", async () => {
    // 版の頭が合わないと、SDK は何も呼ばずに断る
    const info = await api.checkVersion();
    expect(info.app).toBe("Sashimono Edit");
  });

  it("受け口の仕様書は SDK の写しと同じ", async () => {
    // アプリの操作を変えたのに写し（openapi.json）と型を作り直さないと、型が通る要求を受け口が断る
    const response = await raw("/v1/openapi.json", {
      headers: { Authorization: `Bearer ${started.token}` },
    });
    expect(response.status).toBe(200);
    const live = await response.json();
    const committed = JSON.parse(await readFile(join(here, "..", "openapi.json"), "utf-8"));
    expect(live).toEqual(committed);
  });

  it("一覧は仕様書の操作と同じ", async () => {
    // 一覧と仕様書がずれると、一覧で見つけた操作が型に無い（か逆）
    const operations = await api.listOperations();
    const names = operations.map((operation) => operation.name);
    expect(names).toContain("get_project");
    expect(names).toContain("add_text");
    expect(names).not.toContain("save_project");
  });

  it("読み取りと編集が往復する", async () => {
    // 編集がブリッジを通らないと、許可・取り消しの段・出し所の名前が付かない
    const project = await api.call("get_project", {});
    expect(project.status).toBe("ok");
    expect(project.value).toMatchObject({ name: expect.any(String) });

    const before = (await api.call("list_clips", {})).value as { clips: { clip_id: string }[] };
    const added = await api.call("add_text", { text: "往復の試験", at_frame: 0, duration: 30 });
    expect(added.status).toBe("ok");
    const after = (await api.call("list_clips", {})).value as { clips: { clip_id: string }[] };
    const known = new Set(before.clips.map((clip) => clip.clip_id));
    const placed = after.clips.filter((clip) => !known.has(clip.clip_id));
    expect(placed).toHaveLength(1);
    const clip = await api.call("get_clip", { clip_id: placed[0]?.clip_id ?? "" });
    expect(JSON.stringify(clip.value)).toContain("往復の試験");
  });

  it("ジョブで頼んで終わりを待てる", async () => {
    // ジョブの番号を返したまま動かないと、呼ぶ側は待ち続ける
    const job = await api.submitJob("add_text", { text: "ジョブの試験", at_frame: 40, duration: 20 });
    expect(job.operation).toBe("add_text");
    const done = await api.waitForJob(job.id, { intervalMs: 50, timeoutMs: 60_000 });
    expect(done.state).toBe("succeeded");
    expect(done.result?.status).toBe("ok");
  });

  it("引数の形の誤りは invalid で断る", async () => {
    // 綴り違いの引数を黙って通すと、頼んだ値が効かないまま「動いた」と返る
    const error = await api
      .call("add_text", { text: "x", colour: "red" } as never)
      .then(() => undefined, (caught: unknown) => caught);
    expect(error).toBeInstanceOf(SashimonoApiError);
    expect((error as SashimonoApiError).status).toBe(422);
    expect((error as SashimonoApiError).code).toBe("invalid");
  });

  it("出していない操作は知らない名前と同じに断る", async () => {
    // 保存や取り消しが HTTP から呼べると、本人の知らない間に取り消せない変更が入る
    const response = await raw("/v1/operations/save_project", {
      method: "POST",
      headers: { Authorization: `Bearer ${started.token}`, "Content-Type": "application/json" },
      body: "{}",
    });
    expect(response.status).toBe(404);
    expect(await response.json()).toMatchObject({ status: "unknown" });
  });

  it("合言葉が無い・違う要求は断る", async () => {
    // 同じ PC の別のプログラムが、合言葉を知らずに作品を読めないように
    expect((await raw("/v1/info")).status).toBe(401);
    const wrong = await raw("/v1/info", { headers: { Authorization: "Bearer wrong-token" } });
    expect(wrong.status).toBe(401);
  });

  it("ブラウザのページからの要求は断る", async () => {
    // 外のページが合言葉を知っていても（貼り間違いなど）、ブラウザからは投げさせない
    const response = await raw("/v1/info", {
      headers: { Authorization: `Bearer ${started.token}`, Origin: "https://example.com" },
    });
    expect(response.status).toBe(403);
  });
});
