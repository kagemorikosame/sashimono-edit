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
3. 「HTTP の API の合言葉」の〔コピー〕で合言葉をコピーし、呼ぶプログラムに渡す 漏れたと思ったら〔作り直す〕→ OK
   作り直すと前の合言葉では呼べなくなる
4. 編集は許可の窓で本人が許したときだけ行う 窓を出さずに通したいときは「HTTP の API の変更を自動で承認する」
   を入れる（外の AI の「自動で承認する」とは別 既定は切） 窓に答える時間を延ばしたいときは
   「外の AI の頼みを待つ長さ」を変える（HTTP も同じ長さを待つ）
5. 受け付けている間は、編集画面の下の状態の表示に「HTTP の API 受付中（127.0.0.1:<ポート>）」と出る

許可の窓と取り消しの名前には「外の AI HTTP <名乗り>」と出る 名乗りは呼ぶプログラムが
`X-Sashimono-Client` の見出しで送る物（相手が好きに書けるので、確かな見分けにはならない）

## 2. 呼び方（HTTP）

`http://127.0.0.1:47823` へ送る（「HTTP の API のポート」を変えたらその番号へ 下の例の 47823 も同じ） 本文は `application/json` 引数の無い操作は本文を省いてよい
`/v1/nonce` 以外の要求は、合言葉を知っていることを次のどちらかで示す（下の「合言葉の示し方」）

- 署名（TypeScript の SDK はこちら 合言葉は送らない）
- `Authorization: Bearer <合言葉>`（手で打つとき アプリが閉じている間に同じポートを別のプログラムが
  取っていると、そのプログラムに合言葉が渡る）

| 道 | すること |
|---|---|
| `GET /v1/nonce?client_nonce=<乱数>` | 署名に使う使い捨ての乱数と、合言葉を知っている証し 合言葉は要らない（下の「合言葉の示し方」） |
| `GET /v1/info` | アプリの名前と版、契約の版（`api_version`）、待つ長さ（`wait_seconds` `grace_seconds`） |
| `GET /v1/operations` | 呼べる操作の一覧（名前・説明・引数の JSON Schema・確かめの種類） |
| `POST /v1/operations/<操作>` | 1 つ呼び、答えが出るまで待つ 本文は引数 |
| `POST /v1/jobs` | `{"operation": "<操作>", "arguments": {...}}` でジョブを始める すぐ番号が返る（202） |
| `GET /v1/jobs/<番号>` | ジョブの様子（`running` `succeeded` `failed` `cancelled`）と結果 |
| `DELETE /v1/jobs/<番号>` | ジョブの取り消しを頼む |
| `GET /v1/openapi.json` | 仕様書（OpenAPI 3.1） |

PowerShell から署名して呼ぶ例（合言葉は線に乗らない）

```powershell
$token = "<設定画面の合言葉>"
$base = "http://127.0.0.1:47823"
$path = "/v1/operations/get_project"
$body = "{}"
$hmac = [System.Security.Cryptography.HMACSHA256]::new([Text.Encoding]::UTF8.GetBytes($token))
function Get-Hex([byte[]]$bytes) { -join ($bytes | ForEach-Object { $_.ToString("x2") }) }
$mine = [Guid]::NewGuid().ToString("N")
$issued = Invoke-RestMethod -Uri "$base/v1/nonce?client_nonce=$mine"
$nonce = $issued.nonce
$proof = Get-Hex $hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes("sashimono-http-api-nonce-v1`n$mine`n$nonce`n127.0.0.1:47823"))
if ($issued.proof -ne $proof) { throw "乱数を出したのは Sashimono Edit ではありません 本文は送っていません" }
$sha = [System.Security.Cryptography.SHA256]::Create()
$digest = Get-Hex $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($body))
$message = "sashimono-http-api-request-v1`n$nonce`nPOST`n127.0.0.1:47823`n$path`n$digest"
$signature = Get-Hex $hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($message))
$answer = Invoke-WebRequest -UseBasicParsing -Uri "$base$path" -Method Post -ContentType "application/json" `
  -Body $body -Headers @{ "X-Sashimono-Nonce" = $nonce; "X-Sashimono-Signature" = $signature }
# 答えを使う前に答えの署名を確かめる（生の本文のバイトと状態の番号で） 合わなければ偽の受け口の答え
$raw = $answer.RawContentStream.ToArray()
$expected = Get-Hex $hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes(
  "sashimono-http-api-response-v1`n$nonce`n$([int]$answer.StatusCode)`n$(Get-Hex $sha.ComputeHash($raw))"))
if ($answer.Headers["X-Sashimono-Response-Signature"] -ne $expected) { throw "答えの署名が合いません 合言葉を知らない物が答えています" }
[Text.Encoding]::UTF8.GetString($raw) | ConvertFrom-Json
```

Windows PowerShell 5.1 の `Invoke-WebRequest` は、断りの答え（4xx 5xx）を例外にする 断りは結果として使わない
答えの確かめまで済ませたいときは、TypeScript の SDK（下の 3）を使う SDK は本文を送る前に乱数の証しを必ず確かめ、
成功の答え（2xx）は答えの署名が合うときだけ使う 断りの答えは扱いが違う（下の 3 の「断りの答えの署名」）

答えの形

| 状態の番号 | `status` | 意味 |
|---|---|---|
| 200 | `ok` | 動いた `value` に結果（絵なら `image` に base64 の PNG） |
| 401 | `unauthorized` | 合言葉が無いか違う |
| 403 | `forbidden` | 127.0.0.1 以外・Host が違う・ブラウザのページ（`Origin` か、`none` 以外の `Sec-Fetch-Site` がある） |
| 404 | `unknown` `not_found` | 知らない操作（出していない操作も同じ）・知らないジョブ |
| 408 | `timeout` | 本文が 30 秒で届き終わらない |
| 409 | `refused` | 操作が断った（本人が許さなかった・待つ長さを過ぎた・作品と合わない） 文が「編集画面が応答しません（重い処理の最中かもしれません）」などのときは作品は変わっていない 文に「頼んだ操作は動き始めていて」とあるときは、画面が編集を始めた後に待ち切れなかった形で、後で作品が変わりうる 待ち切れなかった形（504）と、呼ぶ側が先に切った形（下）も作品が変わりうるので、頼み直す前に作品を読み直す |
| 413 | `too_large` | 本文が大きすぎる（4 MiB まで） |
| 415 | `unsupported_media_type` | 本文が JSON でない |
| 422 | `invalid` | 引数の形がスキーマに合わない・JSON として読めない |
| 429 | `busy` | 走っているジョブが多すぎる（8 つまで） 終わるのを待って頼み直す |
| 503 | （本文は JSON でない） | 同時に繋げる数の上限で受け付けなかった 動かしていないので、少し待って頼み直す（SDK は `http` の `busy`） |
| 504 | `timeout` | 待つ長さを過ぎても答えが出ない すでに操作を始めていた場合は作品が変わることがあるので、頼み直す前に作品を読み直す |

断ったときの本文は `{"status": "...", "message": "..."}` `message` は直し方を書いた文で、そのまま人に見せてよい

- その場で待つ呼び出しは、許可の窓に本人が答えるまで要求を開けておく（「外の AI の頼みを待つ長さ」まで）
  呼ぶ側が先に切ると、アプリは切れた知らせを受けた所で許可の窓を畳み、まだ始めていない編集は断る
  ただし、知らせを受け取る前にアプリの画面が編集を始めていたら、その編集は残る（取り消し 1 回で戻る）
  答えは届かないので、頼み直す前に作品を読み直す（同じ編集を 2 回入れない）
- ジョブは許可を待つ編集向け 取り消し（`DELETE`）は、アプリの画面で動き始めた編集は止められない
  終わった様子が `cancelled` なら作品は変わっていない `succeeded` なら間に合わなかった
- 終えたジョブは 10 分か 64 個まで残る その後は 404
- 同時に繋げるのは 32 まで（越えた分は 503） 要求の見出しを 10 秒で送り終えない接続は切る（繋いだ直後も、
  同じ接続で前の答えを受けた後の次の要求も）
- 設定を切る・合言葉を作り直す・ポートを変える・アプリを閉じると、待っている呼び出しは 409 の断りで返る

### 合言葉の示し方

アプリが起動していない間は、別のプログラムが同じポートを取れる そこへ合言葉を送ると、そのプログラムに
合言葉が渡る 先に相手を確かめても、確かめてから送るまでの間にアプリが閉じて入れ替わりうる
そこで合言葉そのものは送らずに、要求ごとに署名する

1. 自分の乱数（英数字と `-` `_` の 16〜128 文字）を付けて `GET /v1/nonce?client_nonce=<乱数>` を頼み、受け口が
   出した乱数（1 度使うか 60 秒経つと使えない）と証し（`proof`）を受け取る 証しは
   `sashimono-http-api-nonce-v1`・自分の乱数・受け口の乱数・繋ぐ先を改行でつないで合言葉で HMAC-SHA256 した
   16 進 合わなければ本文を送らない（形の合う乱数を返すだけの偽の受け口へ、字幕などの引数を渡さない）
2. `sashimono-http-api-request-v1`・乱数・メソッド（大文字）・繋ぐ先（`Host` の見出し 例 `127.0.0.1:47823`
   小文字）・道（問いの部分を含む 送ったままの形）・本文の SHA-256 の 16 進（本文が無ければ空のバイト列の物）を
   改行（`\n`）でつなぐ
3. それを合言葉を鍵にして HMAC-SHA256 し、16 進を `X-Sashimono-Signature` に、乱数を `X-Sashimono-Nonce` に入れて送る
4. 答えには `X-Sashimono-Response-Signature` が付く `sashimono-http-api-response-v1`・乱数・状態の番号・
   答えの本文の SHA-256 を同じくつないで HMAC した値で、合ってから答えを使う（偽の受け口の答えを使わない）

別のプログラムに渡るのはその 1 回の要求の署名だけ 乱数は本物の受け口が出して 1 度で消し、署名は繋ぐ先・
本文・道に結んであるので、ほかの要求には使えない アプリが同じ合言葉で別のポートへ移った後に、前のポートを
取った物が本物から乱数を取って渡し、署名した要求を本物へ中継しても、本物へ届けるには `Host` を書き換える
しかなく、署名が合わずに断られる（書き換えなければ `Host` の守りで断られる） 中継した物は合言葉を知らない
ので答えの署名を作れず、呼ぶ側は偽の答えを使わない ただし、その 1 回の要求の中身（引数）は中継した物に見える
`Authorization: Bearer` も受けるが、上の危うさがあるので、アプリが起動していることを確かめながら手で打つ
ときだけに使う

残る隙間と、TLS を使わない訳

- 証しを確かめてから本文を送るまでのごく短い間（ミリ秒）に、アプリが閉じて別のプログラムがポートを取ると、
  その 1 回の本文はそのプログラムに見えうる 合言葉は渡らず、答えは署名で見分けて使わない
- 受け口と呼ぶ側の間を TLS（公開鍵を固定した物）にすれば塞げるが、使っていない 自己署名の証明書の作りと
  固定・配る zip・PowerShell の例が重くなる割に、相手は同じ PC で先にポートを取った物に限られるため

## 3. TypeScript の SDK

置き場は `sdk/typescript/` まだ npm へは公開していない（公開の案は [SDK の README](../sdk/typescript/README.md) の「公開の案」）

```ts
import { SashimonoClient } from "sashimono-edit";

const api = new SashimonoClient({ token: process.env.SASHIMONO_TOKEN!, clientName: "自作の道具" });
await api.checkVersion();                       // 契約の版が合わなければ version の誤りを投げる
const project = await api.call("get_project", {});
const job = await api.submitJob("add_text", { text: "こんにちは", duration: 90 });
const done = await api.waitForJob(job.id, { timeoutMs: 120_000 });
```

- 合言葉は送らず、要求ごとに署名する（上の「合言葉の示し方」）
- 操作の名前と引数は型が付く（`api.call("add_text", { text: 1 })` は型検査で落ちる） 型は仕様書から作った物
- 誤りは `SashimonoApiError` の `kind` で見分ける `http`（受け口が断った `code` に断りの種類）・`network`
  （アプリが起動していない・設定が切・ポートが違う）・`timeout`・`aborted`（`signal` で取り消した）・
  `invalid_response`（答えの形が契約と違う 署名の乱数を出さない相手も）・`version`・`untrusted`（証しか答えの署名が合わない）
  同時に繋げる数の上限で断られたとき（503）は `http` で `code` が `busy` 少し待って頼み直す
- 断りの答えの署名 成功の答えは署名が無いか合わなければ `untrusted` で断るが、断りの答え（4xx 5xx）は署名が
  無くても `http` の断りとして返す（受け口の守りや uvicorn は署名を付ける前に断るため） 署名の無い断りは、
  送り元が本物の Sashimono Edit かを確かめていない 断りなので結果として使うことは無いが、409 の文で頼み直すかを
  決めるときなどに文の中身を当てにするなら、作品を読み直して（`get_project` などの成功の答えで）確かめる
  署名が付いていて合わない断りは `untrusted` になる
- `call` は既定で、アプリの待つ長さ（`/v1/info` の `wait_seconds` + `grace_seconds`）に 10 秒足して待つ
  本人が許可の窓に答えている最中に SDK が切ると、切れた合図で窓が畳まれるため 待つ長さは呼ぶたびに読み直す
  （本人が設定で延ばしても効く） 本文の待ちは乱数を取った後から数える（アプリは本文を読んだ後に待ち始めるので、
  乱数を取る時間で許可の窓に答える時間を削らない） ほかの道は 30 秒 `timeoutMs` を渡したときは、乱数と本文で
  その長さ 1 つを分け合う
- 転送（3xx）には付いて行かない 署名した要求と本文を、転送先の知らない所へ送り直さないため
- `submitJob` の後は、待つ前にジョブの番号を控える `waitForJob` が途中で切れても、ジョブはアプリで
  走り続ける 番号で `getJob` を呼べば様子を読め、`cancelJob` で取り消せる
- 見本は `sdk/typescript/examples/add-caption.ts`

```powershell
cd sdk\typescript
npm ci
$env:SASHIMONO_TOKEN = "<設定画面の合言葉>"
node examples/add-caption.ts "こんにちは"
```

## 4. 繋がらないとき

| 出た物 | 直し方 |
|---|---|
| `network`（繋がりません） | アプリが起動しているか、「HTTP の API を受け付ける」を入れて OK を押したか、ポートが合っているか |
| 状態の表示に「ポート … を開けませんでした」 | ほかのプログラムがそのポートを使っている 設定でポートを変える |
| 401 | 合言葉を写し直す（作り直した後は前の合言葉では呼べない） |
| 403 | `http://127.0.0.1:<ポート>` か `http://localhost:<ポート>` で呼ぶ ブラウザのページからは呼べない |
| 409「〜待っても返事がありませんでした」 | アプリの許可の窓に答える 時間が足りなければ「外の AI の頼みを待つ長さ」を延ばすか、ジョブで頼む |
