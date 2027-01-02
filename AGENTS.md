# Sashimono Edit — コーディングエージェント向けの指示

Codex など、`AGENTS.md` を読む道具向け **内容は [CLAUDE.md](CLAUDE.md) と同じ** 直すときは両方と
`.cursor/rules/sashimono.mdc` をそろえる（末尾の「Review guidelines」だけは Codex のレビュー向けでここにしか無い）
開発ルールの大本は [docs/development.md](docs/development.md) 作業前に読むこと

## 必ず守ること

1. **Python は `.venv\Scripts\python.exe` を使う**
   素の `python` はランチャースタブで、標準入力から読ませると応答が返らない
   ヒアドキュメントと組み合わせると対話モードで起動し、出力が数 GB まで膨らむ

2. **実装したら `tools\verify.py` を走らせる**
   ```
   .venv\Scripts\python.exe tools\verify.py
   ```
   Rust の部品を組む → rustfmt と clippy → ruff → mypy(strict) → pytest 1 つでも落ちたら終了コードが非 0
   「動くコードを書いた」で止めない リファクタと検証までが 1 つの作業
   Rust の道具（rustup）と maturin は開発の必須 無いと最初の段で入れ方を言って落ちる
   Rust の部品（`native/`）の書き方は [docs/development.md](docs/development.md) の「Rust で部品を書く」

3. **コメントは日本語で「なぜ」を書く** 何をしているかはコードを読めば分かる
   書くのは、そう書いた理由と、そう書かないとどうなるか

4. **文章に句点（まる）を使わない** コメント・docstring・文言・Markdown・コミットメッセージ・PR まで
   文の途中は半角空白で区切る 字幕整形の句点の一覧やテストの入力データはデータなので残す
   リポジトリの中のファイルは `tools\punctuation.py` が検査する（`--fix` で書き換え）
   コミットメッセージと PR の本文は道具では見ないので、書くときに気を付ける

5. **好みが分かれる項目は設定画面から変えられるようにする**
   自動で何かが変わる・速さと品質の釣り合い・見た目・操作の癖は、人によって
   答えが違う 決め打ちにせず `ui/workspace.py` の `Preferences` に足して
   `表示 → 設定…` へ出す 既定は知らない人が困らない側にする
   詳しくは [docs/development.md](docs/development.md) の「好みが分かれる所」

6. **TODO を残さない** やり残しはまず今のブランチで直す 直せない物だけ Issue かロードマップへ

7. **互換層（AviUtl / YMM4）は実物を通すまで完成としない**
   形式の推測で書くと必ず外れる 実際に配布されているファイルを読ませ、
   未対応の記録を**数えて**、多い順に埋める

## 作業の単位

PR はフェーズ単位 `phase/*` ブランチを切って `main` へ PR を出す
`main` へ直接 push しない PR には `tools/verify.py` の結果（テスト件数）を書く
作業中やレビューで出た懸念点は、別の Issue や PR に分けず、できるだけ今のブランチで直す
切り出すのは今のブランチで直せない物（実物のアプリの起動や利用者の判断が要る・外のライブラリの中など）だけ
AI のレビューは CodeRabbit で直して承認を取ってから、最後に `@codex review` を 1 回頼む
Codex の P0・P1 を直したときだけ頼み直す P2 は直して返信し、そのスレッドを締める（使う量を抑えるため）
Dependabot の PR は CodeRabbit が審査しない（ボットに席が付かない）ので、人が確かめてマージする
CI がすべて通る・変わったのが版の数字（とロック）だけ・大きな版上げなら部品の変更点に使い方が変わる所が無い
大きな版上げのときだけ `@codex review` を 1 回頼む

## Issue の作り方

Issue は白紙から `gh issue create` で作らず、`docs/issue-templates/` の雛形を埋めて `tools\new_issue.py` で作る
（新機能 `feature`・不具合 `bug`・調査と親 `investigation`）
```
.venv\Scripts\python.exe tools\new_issue.py draft bug .work\issue.md
.venv\Scripts\python.exe tools\new_issue.py create bug --title "題" --area 編集の土台 --size 小 --milestone 0.2.6 --body-file .work\issue.md
```
必須の節・句点・ラベル（種類・分野・大きさ・状態）・マイルストーン・ロードマップへの「未着手」での登録を一度に確かめる
分野と大きさは省けない（当たる分野が無ければ `--area なし`） 「大」は親と子に分ける（子は `--parent <番号>`）
`.github/ISSUE_TEMPLATE/` に雛形を置かない（使う人が Discussions を通らずに Issue を作れてしまう）
詳しくは [docs/development.md](docs/development.md) の「Issue の書き方」

## Wiki のページ

Wiki にページや節を足すときは、日本語と英語の両方を同じ時に用意する 英語版のあるページは両方を一緒に直す
Wiki に足す Issue には、終わりの条件に「日本語と英語の両方がある」を入れる
詳しくは [docs/development.md](docs/development.md) の「Wiki のページは日本語と英語の両方を用意する」

## 覚えておくと早いこと

- 版の出どころは `src/sashimono/__init__.py` の `__version__` 1 か所だけ
- Y 軸は上が正（テキスト・影・変形・マスク・線の点すべて）
  例外は `brush_fill` の模様の座標と `particles` の放つ位置の 2 つだけ
  どちらも YMM4 の値をそのまま持つためで、表示名に「下が正」と書く
- コア層（`src/sashimono/core/`）は PySide6 を import しない
- 変更は必ず `Command` 経由 モデルを直接書き換えない
- 配布物（他人が作った素材）はリポジトリに入れない

## Review guidelines

Codex の PR レビュー（`@codex review`）向け この節だけは `AGENTS.md` にしか置かない
Codex は `AGENTS.md` を 32KiB までしか読まないので、短く保つ

- レビューのコメントは日本語で書く 文章に句点（まる）を使わず、文の区切りは半角空白
- 指摘には重さ（P0〜P2）を付ける
- 重い問題を中心に見る 正しさの誤り・データの消失（保存や `.sme` の読み書き）・落ちる・固まる・安全
- 書き方や細かい好み、テストや文書の言い回しは CodeRabbit が見ているので指摘しない
- 次の決まりに反する物は指摘する
  - コア層（`src/sashimono/core/`）が PySide6 を import している
  - モデルを `Command` を通さず直接書き換えている
  - Y 軸を下が正で扱っている（例外は `brush_fill` の模様と `particles` の放つ位置だけ）
  - 互換層（AviUtl / YMM4）で未対応の物を `CompatibilityReport` に記録せず捨てている
- 懸念は、この PR の中で直す前提で直し方と一緒に指摘する 別の PR や Issue に分けるよう
  勧めない（外のライブラリの中や、実物のアプリの起動が要る物だけは理由を添えてよい）
