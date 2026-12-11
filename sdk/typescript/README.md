# sashimono-edit（TypeScript の SDK）

Sashimono Edit の HTTP の API（#507 127.0.0.1 だけで受ける）を TypeScript から型付きで呼ぶ
使い方は [docs/http-api.md](../../docs/http-api.md)

## 作り

| ファイル | 中身 |
|---|---|
| `openapi.json` | アプリの仕様書の写し（FastAPI が作る物が正 `tools\http_api_openapi.py` が書く） |
| `src/schema.ts` | 仕様書から作った型（`npm run generate` openapi-typescript 手で直さない） |
| `src/client.ts` | クライアント 答えの形は型を信じずに確かめる |
| `test/contract.test.ts` | 契約試験 仕様書と型が食い違えば落ちる |
| `test/client.test.ts` | 断り・切断・時間切れ・取り消し・版の食い違い・形の違う答え |
| `test/roundtrip.test.ts` | Python の受け口（`tools/http_api_fixture.py`）を子として起こして往復する |
| `examples/add-caption.ts` | 見本 |

アプリの操作の引数を変えたら

```powershell
..\..\.venv\Scripts\python.exe ..\..\tools\http_api_openapi.py
npm run generate
npm run typecheck
npm test
```

往復の試験は `SASHIMONO_PYTHON` の Python か、上のフォルダの `.venv\Scripts\python.exe` を使う
CI（環境変数 `CI` がある）では見つからなければ落とす

## 公開の案（まだ公開しない）

`package.json` は `"private": true` にしてあり、`npm publish` は断られる 公開するときに決めること

| 項目 | 案 | 理由 |
|---|---|---|
| 配布名 | `sashimono-edit`（2026-12-03 に npm で空いていることを確かめた） | 組織の名前空間（`@sashimono-edit/sdk`）は npm の組織を作る手間が要る 後から組織へ移すと名前が変わる |
| 使用許諾 | MIT | 本体のソースと同じ SDK は配る zip（GPL）を含まず、呼ぶ側のプログラムに GPL を求めない |
| 対応する Node.js | 26.15.0 以上（`engines`） | 今の推奨の版（LTS）にそろえた 下限は 26 系の最新の脆弱性の修正版で、修正前の版で使い続ける人を残さない（2026-12-09 の修正版 26.15.0 は HTTP/2 と TLS の検証の穴を含む 17 件の CVE を直した） 新しい修正版が出ると、週に 1 度の `node-floor.yml` が下限を上げる PR を出す CI は 26 の最新で試し、下限より古いと `npm ci --engine-strict` で落とす npm は既定では `engines` を警告するだけで入れてしまうので、使う側で古い版を断るには `npm config set engine-strict true` にする（SDK は動かすときに版を確かめない） 古い系列は試していないので下限にしない 使う機能（`fetch`・`AbortSignal.any`・`AbortSignal.timeout`・.ts をそのまま動かす）はどれも 26 にある |
| 版 | SDK は `0.x` で始め、契約の頭の数（`api_version` の `1`）と合う版を README の表に書く | 契約の頭の数が変わったら SDK の頭の数も上げる |
| 載せる物 | `dist`（`npm run build`）・`openapi.json`・README | 型の元の仕様書も載せ、版ごとの違いを読めるようにする |
