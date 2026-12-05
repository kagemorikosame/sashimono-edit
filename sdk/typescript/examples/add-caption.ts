// 見本 起動中の Sashimono Edit の作品を読み、再生ヘッドの位置にテキストを 1 つ置く
//
//   $env:SASHIMONO_TOKEN = "<設定画面の合言葉>"
//   node examples/add-caption.ts "こんにちは"
//
// Node.js 26 以上は .ts をそのまま動かす 型を消すだけで確かめない（npm run typecheck で確かめる）
//
// 先にアプリの 表示 → 設定… で「HTTP の API を受け付ける」を入れておく 置く前にアプリの画面に
// 許可の窓が出る 窓を省くのは HTTP だけの設定「HTTP の API の変更を自動で承認する」
// 外の AI の「外の AI の変更を自動で承認する」とは別の設定で、そちらだけを入れても窓は出る

import { SashimonoApiError, SashimonoClient } from "../src/index.ts";

async function main(): Promise<number> {
  const token = process.env["SASHIMONO_TOKEN"];
  if (!token) {
    console.error("SASHIMONO_TOKEN に設定画面の合言葉を入れてください");
    return 2;
  }
  const port = Number(process.env["SASHIMONO_PORT"] ?? "47823");
  const text = process.argv[2] ?? "Sashimono Edit から";
  const api = new SashimonoClient({ token, port, clientName: "add-caption の見本" });
  try {
    const info = await api.checkVersion();
    console.log(`${info.app} ${info.version}（契約 ${info.api_version}）に繋ぎました`);
    const project = await api.call("get_project", {});
    console.log("作品:", JSON.stringify(project.value));
    // 許可の窓に本人が答えるまで待つので、ジョブで頼んで終わりを待つ
    const job = await api.submitJob("add_text", { text, duration: 90 });
    // 待つ前に番号を出す 待つ途中で切れても、ジョブはアプリで走り続けるので、番号があれば
    // 後から様子を読める（getJob）・取り消せる（cancelJob）
    console.log(`ジョブ ${job.id} を頼みました アプリの画面の許可の窓に答えてください`);
    let done;
    try {
      done = await api.waitForJob(job.id, { timeoutMs: 120_000 });
    } catch (error) {
      console.error(
        `ジョブ ${job.id} の終わりを確かめられませんでした 置けたかはまだ分かりません` +
          " この番号で getJob を呼べば様子を読め、cancelJob で取り消せます",
      );
      throw error;
    }
    if (done.state === "succeeded") {
      console.log("置きました:", JSON.stringify(done.result?.value));
      return 0;
    }
    console.error(`置けませんでした（${done.state}）: ${done.error?.message ?? ""}`);
    return 1;
  } catch (error) {
    if (error instanceof SashimonoApiError) {
      console.error(`${error.kind}: ${error.message}`);
      return 1;
    }
    throw error;
  }
}

process.exitCode = await main();
