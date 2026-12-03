# HTTP の API と TypeScript の SDK

Wiki の手順書「HTTP の API から操作する」の下書き（#507） 版を出すときに Wiki へ写す

AI 以外のプログラム（自作の道具・Node.js や TypeScript・ほかの言語）から、同じ PC で起動中の
Sashimono Edit の作品を読み、取り消せる編集を行える 呼べる操作は外の AI（[外の AI から操作する](external-ai.md)）と
同じで、編集は本人がアプリの画面で許したときだけ行う

## できること・できないこと

| できる | できない |
|---|---|
| 開いている作品を読む（保存していない編集も含む） | 保存・書き出し・ファイルを開くなど〔元に戻す〕で戻らない操作 |
| 取り消せる編集（テキストを置く・クリップを動かす・字幕を直すなど） 〔元に戻す〕1 回で戻る | 元に戻す・やり直す（本人が画面で行う） |
| 許可を待つ編集をジョブとして頼み、様子を読む・取り消す | 別の PC からの呼び出し（127.0.0.1 だけで受ける） ブラウザのページからの呼び出し |

## 1. アプリの側を入れる

1. `表示 → 設定…` を開き、外の AI の節の下にある「HTTP の API を受け付ける」を入れる（既定は切 切のときはポートを開かない）
2. 「HTTP の API のポート」は既定の 47823 のままでよい ほかのプログラムが使っていて開けないときだけ変える
3. 「HTTP の API の合言葉」の〔写す〕で合言葉を写し、呼ぶプログラムに渡す 漏れたと思ったら〔作り直す〕→ OK
   作り直すと前の合言葉では呼べなくなる
4. 編集の許可は外の AI と同じ設定に従う 窓を出さずに通したいときは「外の AI の変更を自動で承認する」、
   窓に答える時間を延ばしたいときは「外の AI の頼みを待つ長さ」を変える

許可の窓と取り消しの名前には「外の AI HTTP <名乗り>」と出る 名乗りは呼ぶプログラムが
`X-Sashimono-Client` の見出しで送る物（相手が好きに書けるので、確かな見分けにはならない）

## 2. 呼び方（HTTP）

すべての要求に `Authorization: Bearer <合言葉>` を付け、`http://127.0.0.1:47823` へ送る
本文は `application/json` 引数の無い操作は本文を省いてよい

| 道 | すること |
|---|---|
| `GET /v1/info` | アプリの名前と版、契約の版（`api_version`） |
| `GET /v1/operations` | 呼べる操作の一覧（名前・説明・引数の JSON Schema・確かめの種類） |
| `POST /v1/operations/<操作>` | 1 つ呼び、答えが出るまで待つ 本文は引数 |
| `POST /v1/jobs` | `{"operation": "<操作>", "arguments": {...}}` でジョブを始める すぐ番号が返る（202） |
| `GET /v1/jobs/<番号>` | ジョブの様子（`running` `succeeded` `failed` `cancelled`）と結果 |
| `DELETE /v1/jobs/<番号>` | ジョブの取り消しを頼む |
| `GET /v1/openapi.json` | 仕様書（OpenAPI 3.1） |

```powershell
$token = "<設定画面の合言葉>"
Invoke-RestMethod -Uri http://127.0.0.1:47823/v1/operations/get_project -Method Post `
  -Headers @{ Authorization = "Bearer $token" }
```

答えの形

| 状態の番号 | `status` | 意味 |
|---|---|---|
| 200 | `ok` | 動いた `value` に結果（絵なら `image` に base64 の PNG） |
| 401 | `unauthorized` | 合言葉が無いか違う |
| 403 | `forbidden` | 127.0.0.1 以外・Host が違う・ブラウザのページ（`Origin` か `Sec-Fetch-Site` がある） |
| 404 | `unknown` `not_found` | 知らない操作（出していない操作も同じ）・知らないジョブ |
| 409 | `refused` | 操作が断った（本人が許さなかった・待つ長さを過ぎた・作品と合わない） 作品は変わっていない |
| 413 | `too_large` | 本文が大きすぎる |
| 415 | `unsupported_media_type` | 本文が JSON でない |
| 422 | `invalid` | 引数の形がスキーマに合わない・JSON として読めない |
| 429 | `busy` | 走っているジョブが多すぎる（8 つまで） 終わるのを待って頼み直す |
| 504 | `timeout` | 待つ長さを過ぎても答えが出ない 頼んだ操作が後で動くかもしれないので、作品を読み直す |

断ったときの本文は `{"status": "...", "message": "..."}` `message` は直し方を書いた文で、そのまま人に見せてよい

- その場で待つ呼び出しは、許可の窓に本人が答えるまで要求を開けておく（「外の AI の頼みを待つ長さ」まで）
  呼ぶ側が先に切ると、アプリは切れたと見て許可の窓を畳み、作品を変えない
- ジョブは許可を待つ編集向け 取り消し（`DELETE`）は、アプリの画面で動き始めた編集は止められない
  終わった様子が `cancelled` なら作品は変わっていない `succeeded` なら間に合わなかった
- 終えたジョブは 10 分か 64 個まで残る その後は 404

## 3. TypeScript の SDK

置き場は `sdk/typescript/` まだ npm へは公開していない（下の「公開の案」）

```ts
import { SashimonoClient } from "sashimono-edit";

const api = new SashimonoClient({ token: process.env.SASHIMONO_TOKEN!, clientName: "自作の道具" });
await api.checkVersion();                       // 契約の版が合わなければ version の誤りを投げる
const project = await api.call("get_project", {});
const job = await api.submitJob("add_text", { text: "こんにちは", duration: 90 });
const done = await api.waitForJob(job.id, { timeoutMs: 120_000 });
```

- 操作の名前と引数は型が付く（`api.call("add_text", { text: 1 })` は型検査で落ちる） 型は仕様書から作った物
- 誤りは `SashimonoApiError` の `kind` で見分ける `http`（受け口が断った `code` に断りの種類）・`network`
  （アプリが起動していない・設定が切・ポートが違う）・`timeout`・`aborted`（`signal` で取り消した）・
  `invalid_response`（答えの形が契約と違う 同じポートで別のプログラムが答えたなど）・`version`
- 見本は `sdk/typescript/examples/add-caption.ts`

```powershell
cd sdk\typescript
npm ci
$env:SASHIMONO_TOKEN = "<設定画面の合言葉>"
node --experimental-strip-types examples/add-caption.ts "こんにちは"
```

## 4. 繋がらないとき

| 出た物 | 直し方 |
|---|---|
| `network`（繋がりません） | アプリが起動しているか、「HTTP の API を受け付ける」を入れて OK を押したか、ポートが合っているか |
| 状態の表示に「ポート … を開けませんでした」 | ほかのプログラムがそのポートを使っている 設定でポートを変える |
| 401 | 合言葉を写し直す（作り直した後は前の合言葉では呼べない） |
| 403 | `http://127.0.0.1:<ポート>` か `http://localhost:<ポート>` で呼ぶ ブラウザのページからは呼べない |
| 409「〜待っても返事がありませんでした」 | アプリの許可の窓に答える 時間が足りなければ「外の AI の頼みを待つ長さ」を延ばすか、ジョブで頼む |
