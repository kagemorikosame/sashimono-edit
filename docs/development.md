# 開発ルール

Sashimono の開発で守ることをここにまとめる **このファイルが大本**で、
`CLAUDE.md` / `AGENTS.md` / `.cursor/rules/` はここを指しているだけ
ルールを変えるときはここを直す

---

## 1. 環境

### Python は必ず仮想環境のものを使う

```
.venv\Scripts\python.exe
```

**素の `python` を使わない** 開発機の `python` は PEP 514 のランチャースタブで、
標準入力からスクリプトを読ませると**応答が返らなくなる** ヒアドキュメントと
組み合わせると対話モードで起動し、出力ファイルが数 GB まで膨らんだことがある

### 導入

```
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Rust の道具も入れる（**開発の必須** #607 本人の決定 2026-12-16） https://rustup.rs の rustup-init で
rustup を入れる Windows は Visual Studio Build Tools の「C++ によるデスクトップ開発」も要る（配る zip の
起動部を組むのと同じ物） 組む Rust の版は `native/rust-toolchain.toml` で留めてあり、初めて組むときに
rustup が入れる maturin は上の `.[dev]` で入る 無いと `tools/verify.py` の最初の段が入れ方を言って落ちる

字幕起こし（`asr`）と AI 連携（`ai`）は**既定では入れない** 合計 2 GB を超えるので、
ソフト内の導入ボタンから必要になった時点で入れる 画面の解析（onnxruntime と winrt の包み
#324）も同じく、`表示 → 設定…` の〔画面の解析の部品…〕から入れる

---

## 2. 実装したら必ず検証する

```
.venv\Scripts\python.exe tools\verify.py
```

Rust の部品を組む → rustfmt と clippy と使用許諾の一覧 → ruff（書式・規約）→ mypy（strict）→ pytest → 句点 →
試験の書き添えをまとめて走らせる **1 つでも落ちたら終了コードが非 0** CI もこれと同じものを走らせるので、
手元で通れば CI でも通る Rust の部品は crate が変わったときだけ組み直す（下の「Rust で部品を書く」）

CI だけは pytest を 4 つのプロセスに分けて並べて走らせる（pytest-xdist）
`verify.py` は環境変数 `SASHIMONO_TEST_WORKERS` に数（または `auto`）が入っていれば
並列に、無いか `0` なら直列にする 手元の既定は直列で、試すときだけ立てる

```
$env:SASHIMONO_TEST_WORKERS = "4"; .venv\Scripts\python.exe tools\verify.py
```

並べると、同じワーカーで先に走った試験の状態に頼る試験や、時間を測る試験が
CPU の取り合いで落ちることがある 同じワーカーにまとめたい試験には
`@pytest.mark.xdist_group("名前")` を付ける（`--dist loadgroup` で効く）
遅いテストの上位 30 本は、毎回 pytest の出力の最後（`slowest 30 durations`）に出る

試験の窓は画面へ出さない（`tests/offscreen_windows.py` の `OffScreenWindows` conftest が
掛ける） 出すと、走らせるたびに編集画面が数百回出ては消え、本人の作業の前へ割り込む
窓は Qt の上では表示中のまま（大きさ・前面化・GL の描画も今まで通り）で、Windows の画面に
映らないだけ CI も同じ形で走る `QT_QPA_PLATFORM=offscreen` は使わない Windows の
オフスクリーンでは OpenGL を作れず、GPU の試験がまとめて飛ばされる 実際に画面へ出して
確かめたいときだけ、次で戻す

```
$env:SASHIMONO_TEST_SHOW_WINDOWS = "1"; .venv\Scripts\python.exe tools\verify.py
```

- 試験が子として Python を起こし、子が自分で `QApplication` を作って窓を出すときは、子の
  台本でも `tests.offscreen_windows.hide_windows(application)` を掛ける 子には conftest が
  届かない（`tests/ui/test_window_teardown.py`）
- `QTest.qWaitForWindowExposed` で待たない OS が窓を映さないので知らせが来ず、毎回 5 秒で
  切れる 描かせたいときは `grab()` を使う 画面へ出す指定のときだけ待つなら
  `windows_on_screen()` で分ける

### CI の OS（#609）

CI（`.github/workflows/ci.yml`）は同じ `tools/verify.py` を 3 つの OS で走らせる 配るのは Windows だけだが、
コードには Windows 以外の分かれ道（`core/io`・`memory_usage.py` など）があり、試験で通さないと誤りに気づけない

| OS | 走らせる時 | 検査の名前 |
|---|---|---|
| Windows | PR・main への push・夜・手動 | `verify (3.12)`・`verify (3.14)`（main の必須の検査） |
| Linux（ubuntu） | PR・main への push・夜・手動 | `verify-ubuntu (3.12)`・`verify-ubuntu (3.14)` |
| macOS | main への push・夜・手動（PR では走らせない 実行機が重いため） | `verify-macos (3.12)`・`verify-macos (3.14)` |

- 必須の検査の名前は Windows の 2 本のまま変えない ブランチ保護が名前で見ているので、変えると main へマージできなくなる
- OS は matrix の 1 か所にまとめてある 全部の OS に効かせたい段（Rust の拡張を組む #607 など）は 1 か所に書けばよい
- PR で macOS を確かめたいときは、そのブランチで手動で回す（`gh workflow run ci.yml --ref <ブランチ>`）
- Linux は xvfb の仮の画面の上で走らせ、PySide6 の X の部品と PortAudio を apt で入れる GL は Mesa のソフトウェアの描き手（llvmpipe）
- Linux と macOS の ffmpeg は配布元の物（apt と Homebrew）で、版は決めていない 版を決めた静的ビルドは Windows の物だけ
- 3.14 の列は main と夜に `tools/bench_history.py run --repeat 1 --no-compare --fail-on-broken` も走らせ、速さの測りが落ちずに記録を書けるかを見る 速さは比べない 落ちた回か測れなかった回があれば 3 で終わる 数分かかるので `tools/verify.py` には入れない

ほかの OS で合わない試験は、黙って通さず理由をつけて飛ばす 飛ばす理由の決まった物は `tests/platform_skips.py` と
`tests/media_fixtures.py` に置いてある

- Windows の書体（Yu Gothic UI）が無い（`require_font`） Linux で日本語の名前の字の並びが揃わない（`require_ui_glyphs`）
- GL がソフトウェアの描き手（`require_hardware_gl`） 縁の塗りと値の丸めが GPU と違う 描くのが遅く待つ上限を越える
- 外の ffmpeg が決めた版と大きな版で違う（`require_pinned_ffmpeg`） 作る素材の時刻の書き方が変わる
- macOS の Qt の決まり（選択の欄のホイール・メニューのショートカットの描き方・知らせの窓）
- Windows でしか作らない物（配る zip・Visual C++ の部品・AviUtl のプラグイン）と、作り替える予定の守り（#610 #612）

飛ばすのは OS や機械の違いで合わない物だけにする コードの側の誤り（OS で数学の部品の丸めが違って結果が変わる など）は直す

共有する fixture は根の `tests/conftest.py` に置き、下のフォルダの `conftest.py` には置かない
pytest 9.1.1 は `pytest tests/core/a.py tests/b.py tests/core/c.py` のように、別のフォルダを挟んで
同じフォルダへ戻ると下の conftest の fixture を見失い、中身の正しい試験が「fixture が無い」で落ちる
見張りは `tests/test_conftest_fixtures.py`（#515）

個別に走らせたいとき:

```
.venv\Scripts\python.exe -m ruff format src tests tools
.venv\Scripts\python.exe -m ruff check --fix src tests tools
.venv\Scripts\python.exe -m mypy src tests tools
.venv\Scripts\python.exe -m pytest -q
```

**AI（Claude Code / Codex / Cursor）に実装させた場合も同じ** 実装 → リファクタ →
`tools/verify.py` まで含めて 1 つの作業とする 「動くコードを書いた」で止めない

時間変換とファイルの錠は、対象のコードや試験を変えた PR と週 1 回の CI で mutation
testing も走る 条件式や境界値を機械的に変えても試験が落ちなければ、試験の検出力が
下がったとして CI を落とす 手元で確かめるときは次を使う

```
.venv\Scripts\python.exe -m pip install -e ".[dev,mutation]"
$env:PYTHONUTF8 = "1"
.venv\Scripts\python.exe -m pytest tests/core/test_timebase.py tests/test_locks.py --hypothesis-seed=0 --gremlins
.venv\Scripts\python.exe tools/check_mutation.py
```

---

## 3. 書き方

### コメントは「なぜ」を書く

日本語で書く **何をしているかはコードを読めば分かる** 書くのは、そう書いた理由と、
そう書かないとどうなるか

```python
# 秒は必ず分数で持つ 浮動小数にすると保存と読み込みを繰り返すだけで値が動く
```

将来の自分と他人が「これは消してよいのか」を判断できるようにするのが目的

### 文章に句点（まる）を使わない

コメント・docstring・画面や例外に出す文言・Markdown・設定ファイルのコメント・
コミットメッセージ・PR の本文、どれも句点で文を終えない

- 行の終わりや閉じ括弧の前では、何も付けずに終える
- 1 行に 2 つの文を続けるときは、半角空白で区切る
- 読点（、）はこれまでどおり使う

```python
# 秒は必ず分数で持つ 浮動小数にすると保存と読み込みを繰り返すだけで値が動く
```

**データとしての句点は例外** 字幕整形が句点として扱う文字の一覧や正規表現、
テストの入力データ（起こし結果の字幕文など）は、中身そのものなので残す
ここを消すと字幕の改行位置や句読点の処理が壊れる

リポジトリの中のファイルは `tools\punctuation.py` が見分けて検査する
（`tools\verify.py` と CI に入っているので、落ちたら気付ける）
コミットメッセージと PR の本文は道具では見ないので、書くときに気を付ける
うっかり書いてしまったら次で直せる

```
.venv\Scripts\python.exe tools\punctuation.py --fix
```

### テストは失敗の仕方を書く

`assert` が通ることではなく、**壊れたときに何が起きるか**をテスト名とコメントに残す

```python
def test_the_animation_uses_the_whole_length(self) -> None:
    # 並び順をフレーム番号だと思うと、300 フレームの動きが 2 フレームで終わる
```

書き添えは試験 1 本ごとに、次の 3 か所のどれかに置く（#363）

- 試験の関数の docstring
- `def` の直前（飾りがあればその上）に空行を挟まずに続くコメント
- 本体の頭 最初の文より前にあるコメント

**試験の名前だけでは認めない** 名前が利用者の困りごとを言っているかは機械では
見分けられず、認めると「通ること」を言い換えただけの名前も通ってしまう
クラスの docstring も 1 本ごとの書き添えの代わりにしない（クラスの中で試験ごとに
壊れ方が違う） 書くのは何が壊れると利用者に何が起きるかで、`assert` の言い換えは書かない

pytest は試験のファイルの名前の表から集めるので、次の物もそのファイルの試験になる
書き添えは、どれも `def` が書いてある所に置く

- `Test` で始まるクラスが基底クラスから受け継ぐ試験（基底は同じファイルの mixin・読み込んだ
  別のファイルのクラス・パッケージで公開し直した物・`shared.Checks` の形・付け替えた名前のどれでも）
- 別のファイルから読み込んだ `test_*` の関数と `Test*` のクラス（`import *` も）
- 名前に関係なく `unittest.TestCase` を受け継ぐクラス
- 試験のファイルは `test_*.py` と `*_test.py`
- クラスの本体もモジュールの直下と同じに読む（`if`・`try`・`with` の中の `def`、`test_b = _check`
  のような付け替え、本体の中の `import`、入れ子のクラス）

pytest と同じく、集めない物には書き添えを求めない

- `__test__ = False` のクラス（基底から受け継いだ値も）・関数（`test_x.__test__ = False`）・モジュール
  値を呼び出しなどで決めていて分からないときは、数える側に倒す
- `import *` は、`__all__` を文字の並びで直に書いてあればそれで絞る 式で作った `__all__` や、
  ほかの所で 1 度でも書き換えた `__all__`（`+=`・`extend`・`append`・添字への代入・呼び出しへ
  渡すなど）は読み解かず、下線で始まらない名前を全部数える

迷ったら多めに数える側へ倒す 数を減らす側（試験を外す・名前で絞る・上書きと見なす）に
読み解くのは、書かれ方が 1 通りに決まるときだけ 読み違えると書き添えの無い試験を見逃すが、
多めに数えて困るのは要らない書き添えを 1 行求めるだけ

- `__all__` と `__test__` は、ファイル（クラスなら本体）の中で出てくるのが直下の 1 つの代入
  だけのときに読む `if TYPE_CHECKING:`・`try`・`for`・`while`・`with` の中、2 度目の代入、
  `setattr` などがあれば読まない
- `if`・`try` などの中で結ぶ名前は、どの枝が走るかが決まらないので、指しうる物を全部数える
  （`if` と `else` で別の基底を選ぶ形も、両方の基底の試験を数える）
- 子のクラスが基底の試験を上書きしたと見なすのは、本体の直下で結んだ名前だけ `if` の中で
  上書きしても、`del` で消しても、基底の試験も数える
- 中を読めない基底（リポジトリの外の型・呼び出しの結果・見つからない名前）は候補から落とさない
  `__test__` を書いていない物として扱い、`unittest.TestCase` を受け継ぎうる物として扱う
  組み込みの型（`object`・`Exception` など）だけは `unittest` でないと分かっているので数えない

呼び出しで作った試験（`test_x = make_test()`）は、どの `def` に書き添えを求めればよいかが
決まらないので辿らない 作るときは、作る関数の中の `def` に書き添える

`tools\test_notes.py` が `tests/` の試験のファイルを見て、抜けている試験を並べる
上の受け継いだ試験や読み込んだ試験も、名前を辿って書いてある所で見る
`tools\verify.py` と CI に入っているので、書き添えの無い試験を足すと落ちる
`--count` でファイルごとの数を多い順に出す

見るのは `tests/` の全部（他人の配布物の `tests/fixtures/` だけは外す） 前からある試験の
抜け（2026-10-17 に 1451 本・207 ファイル）は #363 で 3 本の PR に分けて埋め終えた

書き添えを書くときは、試験がその壊れ方で本当に落ちるかも見る 入力が既定値と同じ・形だけを
見ている・同じ物を渡し直しているなどで落ちないなら、書き添えだけでは塞げないので試験も
強める（#363 では src を壊して落ちることを確かめてから戻した）

### 待つ試験は秒で区切らず、終わりの知らせを待つ

CI の機械は回ごとに速さが違う 「60 秒で終わるはず」と区切った試験は、遅い機械に当たると
中身が正しくても落ちる（#405 #406）

- 裏の仕事（検査・測り・書き出し）は、終わりの知らせを待つ 道具に `wait_seconds` を渡して
  待たせるのではなく、`tests/ui/ai_tool_calls.py` の `call_after_check` で待たずに始めさせ、
  検査の終わりを待ってから同じ引数で呼び直す 書き出しのように呼び直せない物は
  終わりの知らせ（`export_waiter`）を待って様子を読む 待つ秒そのものを確かめる試験だけが
  `wait_seconds` を渡す
- 上限は止まったまま終わらない崩れを見つけるためだけに置き、長く取る（`tests/waiting.py` の
  `GUARD_SECONDS` と `wait_until`） 速い機械では終われば戻るので、長くしても待ちは増えない
  上限に当たったら全部のスレッドの居場所を書き残す（`dump_threads`） どこで止まったかが
  分からないと、次に直せない
- 待つ関数（`Pending` の `wait`）は、渡された秒を必ず守る 鍵を上限なしで取ると、裏の係が
  鍵を持ったまま重い仕事をする間、ブリッジの待つ上限も中断も効かない（#405
  `CheckJob.waiter`） 複数を待つときは残りの秒を順に渡す
- 外のプロセス（PowerShell など）は立ち上げが重い 1 回の命令のたびに立ち上げず、
  試験のファイルで 1 本を使い回す（`tests/test_aviutl_compare_tool.py` の `_PowerShell`）
- 直したら、遅い機械を真似て（CPU を埋める・走り係に待ちを足す）前の形が落ちて
  直した形が通ることを確かめる

### TODO を残さない

`TODO` / `FIXME` をコードに書かない やり残しはまず今のブランチで直す
（下の「懸念点は同じブランチで直す」） 今のブランチで直せない物だけを
[[実装ロードマップ]]（Obsidian）か GitHub の Issue に出す コード内の TODO は
誰も見ないまま残る

### 型は strict で通す

`mypy --strict` が通らないものは入れない `type: ignore` を書くときは、理由を
同じ行か直前のコメントに残す

---

## 4. 設計の約束

### コア層は GUI に依存しない

`src/sashimono/core/` は PySide6 を import しない CLI からもテストからも AI からも
同じ API で動くことが、AI 連携とテスト容易性の前提になっている

### 画面の文言は言語の表から引く（#570 #577 #578）

画面に出る文言は `sashimono.core.i18n` の `tr` に通す 鍵は日本語の元の文そのもので、
言語の表に無ければ日本語のまま出る コアにも置いてあるので、コア層・CLI からも同じ書き方で使う
言語は起動の頭で 1 度だけ決め、変えたら再起動する（開いている窓を訳し直す作りは重く漏れやすい）

```python
from sashimono.core.i18n import tr, tr_later

#: モジュールの頭の定数は印だけ（tr_later はそのまま返す）
FILLS = ((FILL_BLACK, tr_later("黒（既定）")), (FILL_CHECKER, tr_later("市松模様")))


def build(self) -> None:
    self.setWindowTitle(tr("設定"))
    for value, text in FILLS:
        box.addItem(tr(text), value)  # 出す所で tr を通す
    label.setText(tr("{count} 本のクリップ", count=len(clips)))
```

- **埋め込みは名前で渡す** `tr(f"{n} 本")` と書かない（埋めた後の文は表に無く、必ず日本語で出る）
  `{}` や `{0}`、`{a.b}` は使わない 書式の指定（`{seconds:g}` `{size:.1f}`）は書いてよい
  値を渡したときだけ埋める 渡さないときは波括弧も文字のまま出るので、`{{ }}` と書かない
- **複数形は持たない** 日本語に無いので、元の文は 1 つ 英語の訳は `{count} clip(s)` や
  `Clips: {count}` のように数に寄らない形にする
- **モジュールの頭で `tr` を呼ばない** 言語を決める前に読まれたモジュールの文言が日本語で固まる
  頭の定数は `tr_later` で印を付け、出す所で `tr(定数)` を通す 埋めて作る定数は、
  埋める前の形を `tr_later` で持つ（`preferences_dialog.py` の `AUTO_QUALITY_TEMPLATE`）
- 文を細切れにしない 英語では語順が変わる `tr("A") + name + tr("B")` ではなく
  `tr("A{name}B", name=name)` にする 区切りの `・` `、` も `tr("・")` で英語の `, ` にできる
- **訳さない物** 互換層で配布物の名前と照らす名前（AviUtl・YMM4 の効果や項目の名前）・
  AI へ送る指示文と道具の説明・ログ・設定ファイルや台帳に書く値 表示名と値が同じ文字の所は、
  値はそのまま持ち、出す所でだけ `tr` を通す
- 言語の名前（設定の選択肢の「日本語」など）は訳さない 読めない言語を選んだ人が戻れなくなる
- **値は日本語のまま持ち、出す所で訳す物**（取り消しの名前・AI へも返す断りの理由・素材の
  HDR の呼び名・エフェクトの名前と分類など） 作る所で印を付け、出す所で `tr_filled` を通す
  埋め込みの無い物は `tr_later("クリップを分割")`、埋めて作る物は
  `fill_later("{count} 本を移動", count=n)`（埋めた日本語を返し、埋める前の形を覚える）
  `fill_later` が返すのは形と値を運ぶ `Filled`（`str` の派生） `tr_filled` はその形の訳へ
  値を埋める 埋めた値のうち `{label}` の名前の物はさらに訳す（「{label}を追加」に
  エフェクトの名前を埋める所など） 本人が付けた名前（AviUtl のスクリプト名も）は `{name}` で埋め、訳さない
  名前をつなぐ所は `{more}`（「{label}、{more}」）、頭を付ける所は `{head}`（外の AI の編集の
  「〔外の AI 名乗り〕」を付ける `fill_later("{head}{label}", ...)` #583）で埋め、どちらも訳す
  名前どうしを文字でつながない（`prefix + label`） 形が落ちて、両方とも日本語のまま出る
  エフェクトの項目の名前・選択肢・単位（`TrackSpec("radius", tr_later("範囲"), ...)`）も同じで、
  値は AviUtl・YMM4 と照らす日本語のまま持ち、設定パネルが出す所で訳す（#583） AviUtl の
  スクリプトのエフェクトは、名前も項目も作者の書いたまま出す 本体の名前とたまたま同じ
  日本語でも訳さない（`ui/inspector/panel.py` の `_translated` と `create_editor(translate=)`）
  Qt の Signal で名前を渡すときは `Signal(list, object)` にする `str` で宣言すると文字だけに写されて形が落ちる
  例外の理由は `tr_error(exc)` で出す（`str(exc)` も形を落とす）
  AI の道具の断り（`raise ToolError(...)`）も同じく印を付けて日本語のまま投げる AI へは日本語で返し、
  人の画面に出す所でだけ訳す 包み直すときは `ToolError(reason_of(exc))` にする（`str(exc)` は形を落とす）
  AI の窓へは Claude Code から文字だけで届くので、`contract.run` が断りの形を控え、
  窓が `shown_failure` で照らして訳す（#583） 波括弧を文に直に書かない（埋め込みと読まれて訳せない）
  文字から形を逆に照らすのは、別のプロセスから文字だけで届く文（書き出しの失敗など）だけ
  モジュールの頭で `fill_later("…")`（値を渡さない形）で形を覚えさせ、投げる所で `.format` で埋める
  付け足しの文字（「（詰める）」など）を後ろに足して作らない 足した側が訳されずに残るので、
  文ごと分けて印を付ける

本体の言語の表は `src/sashimono/locales/<言語>/*.json` 1 つの言語を画面のまとまりごとの
ファイル（`settings.json` `menu.json` `timeline.json` など）に分けて置き、読むときに合わせる
同時に別の画面を移す人が同じファイルを奪い合わないよう、まとまりごとに自分のファイルへ足す
同じ文言が 2 つのファイルにあるときは、訳が同じなら構わない 違えば名前が先のファイルの訳を使い、
道具（`tools\i18n.py check`）が食い違いとして落とす 形式は [言語パックの作り方](language-packs.md)

```
.venv\Scripts\python.exe tools\i18n.py check --list
.venv\Scripts\python.exe tools\i18n.py template en --missing --files "ui/timeline*" --out .work\t.json
```

`check` は `verify.py` と CI にも入っている（段の名前は「言語の表」） `tr` に通した文言に、本体の
どの言語も訳を持つかを数え、抜け・古い訳・食い違い・書き方の誤りがあれば落とす 数えるのは
`tr` に通した文言だけなので、まだ移していない画面では落ちない CI の要約にも数を残す
`template --missing` は訳の無い文言だけを雛形に書くので、訳を埋めてまとまりのファイルへ写す
英語の画面に日本語が残っていないかは、`tests/ui/test_language_settings.py` のように
窓の部品の文字を全部集めて見る

置いた言語パックは `%APPDATA%\Sashimono\languages`（`core/i18n.py` の `pack_root`） 本体の同じ言語より
先に引き、無い文言は本体の表で埋める Qt が自分で出す文言（確認のボタンなど）は `ui/translation.py` が
同じ言語の `qtbase_<言語>` を読む 配る zip には `--collect-data sashimono.locales` で表を積み、
自己診断の「言語の表」が表と Qt の訳を確かめる

### 変更は必ずコマンド経由

UI の操作も AI の操作も同じ `Command` を発行し、同じ Undo スタックに載る
モデルを直接書き換えない

### AI の道具の区分と確かめ（#350 #341）

AI の道具（`ai/operations.py`）はどれも次の 3 つのどれかに入る（`Operation.safety`
`ai/safety.py`） 2026-10-14 に利用者が決めたこと（#298 #350 のコメント）をそのまま形にした

| 区分 | 値 | 確かめ | 例 |
|---|---|---|---|
| 読むだけ | `read_only` | 無し | 一覧・プレビュー・`get_app_settings` |
| 取り消せる編集 | `undoable` | 「変更を自動で承認」で省ける | 分割・削除・字幕の直し |
| 取り消せない操作 | `irreversible` | 自動で承認でも**毎回**出す | 上書き保存・書き出し・ファイルを開く・外へ送る |

- 取り消せない道具は `irreversible=True` と `consent`（何をどこへするかを返す関数）を持つ
  `consent` は確かめの窓を出す前に編集画面のスレッドで呼ばれ、書けない場所ならそこで断る
  窓には「取り消せない操作です」と、何を・どこへが出て、「以降は確認しない」は出ない
- ファイルへ書く道具は、書く場所を `writable_path` に通す 確かめの前（`consent`）と書く直前の
  2 度通す 書けるのは今の作品（`.sme`）のフォルダと、書き出しの窓で前に選んだフォルダ
  （`Preferences.export_folder`）の中だけ リンクを辿った先で判定し、`..` と `:` を含む場所、
  無いフォルダ、元の素材のファイル（ハードリンクもファイルの ID で見分ける）は断る
  それ以外の場所は人がファイルの窓で選ぶ
- 書く直前の確かめから実際に書くまでの間に、場所を差し替えられないようにする（#327）
  書くのは `pinned_place`（`ai/safety.py`）の中だけ 書く先のフォルダを開いたまま持ち
  （`core/io/folder_pin.py` 中身は Rust の `native/src/safe_io.rs` #610）、持った後にもう 1 度
  確かめ、書き終えたら差し替えられていないかを照らす Windows では持っている間はそのフォルダも
  上のフォルダも名前を変えられず消せない Linux と macOS では改名を止められないので、持った
  フォルダの記述子を基準に作る・名前を付ける・消す（`folder_of` が `write_atomic` などへ持った手を
  渡す） 差し替えられても書くのは持ったフォルダの中だけで、差し替えた先へは書かない
  持つときは根から 1 段ずつリンクを辿らずに開く（名前で開くと、開く間だけリンクへ差し替えられて
  外のフォルダを持ち、照らす間だけ戻されると気付けない）
  仮のファイルは必ず新しく作る（先に置かれた名前の中身へは書かない リンクも辿らない）
  書く所はどれも `core/io/atomic.py` を通す 名前で直に開いたり時刻を合わせたりすると、Linux と
  macOS では持った手を通らずに差し替えた先へ届く（写しの時刻と権限は `copy_atomic` の `keep_stat` が
  開いた仮のファイルの記述子へ合わせる） 書いた側が「保存済み」と進む前は `verify_pinned` で照らす
  抜けるときの照らしだけだと、断った保存に保存済みの印が付き、未保存の確かめが出ない
- 許した後、書いて名前を付けるまでに書く先が変わったら置かない（`core/io/atomic.py` の `Expected`
  `expect_now`） 許したときに無かった名前は置き換えない付け方で付ける あった名前は、まず置き換え
  ない改名で自分だけが知る名前（`.replaced`）へ退け、退けた物の身元を照らしてから、新しいファイルを
  置き換えない付け方で付ける 照らしと付け方の間に別のアプリが割り込んでも、その物を潰さない
  違えば退けた物を元の名前へ戻し、戻せなければその名前を知らせて残す（黙って消さない）
  置き換えられたときも退けた物は消さず、同じフォルダに `<名前>.before-<時刻>-<3 桁の連番><元の後ろ>`
  で残し（連番は桁をそろえ、空いた番号を使い直さない 名前の順を作った順と一致させる）、
  場所を AI と人に知らせる（消す共有を許して開いたまま書いている別のアプリの更新を失わない）
  同じ書く先の物はバックアップの世代数（`Preferences.backup_generations`）まで、1 回に 1 本ずつ
  古い物から片付ける 片付けは誰も開いていない物だけ（Windows は共有を許さない開き方で開けた物
  Linux は書き込みのリースを取り、自分だけが知る名前へ移してからリースが破られていないかを見る
  破られていれば元の名前へ戻す リースは待つ間に期限で外れうるので、移す前に消さない）
  開いている人を確かめられない OS（macOS）では消さない 消せずに世代の数を超えた物は
  `Expected.waiting` に入れ、AI と人に知らせる（`describe_waiting` 黙って溜めない）
  退けてから付け終えるまでのどこで失敗しても、
  前のファイルを元の名前へ戻し、戻せなければ残した場所を断りの文に入れる
  AI の保存の控え（.bak と世代）は、置き換えた後に残した前の作品から取る 取る前にフォルダを照らし、
  中身は押さえた手から開いて写す（`copy_out_of_folder` 名前で読むと差し替えた先の物を控えにする）
  書き終えて成功を返す前には、押さえていない書き込みでもフォルダがまだその場所にあるかを照らす
  （`Folder.verify` 移されると、書いた物は移した先に入る） 片付けの候補も開いた手から並べる
  照らす基準は人が許した確かめの中身の身元（`Consent.basis`） 書く処理は `Operation.approved` で
  それを受け取り、採り直さない 書き出しの数分の描画の間も同じ 確かめの箱
  には書く先の大きさと更新時刻（秒まで）も出し、`Consent.basis` に文の元の身元（ナノ秒の時刻と
  番号）を見せずに持つ 実行の前にそれも比べるので、箱が出ている間に同じ秒・同じ大きさで
  書き換えられても断る
- 守りは Windows・Linux・macOS で効く（`safety.pin_holds_the_folder` #610） 置き換えない改名は
  Windows が `MoveFileExW`（置き換えの印なし）、Linux が `renameat2` の `RENAME_NOREPLACE`、macOS が
  `renameatx_np` の `RENAME_EXCL` 印を扱えないファイルシステムでは、ハードリンクを張ってから元の
  名前を外す（先があれば張れないので置き換えない） 押さえられない所（`renameat2` を持たない 3.15
  より古い Linux のカーネル・手段を持たない OS）では、守りを弱めずに AI のファイルを書く道具を断り、
  理由を言う（本人の決め 2026-12-16）
- AI の道具のコードはファイルを書かない 書く道具（上書き保存 `save_project`・名前を付けて保存
  `save_project_as`・書き出し `export_video`・字幕の書き出し `export_subtitles`・静止画の保存
  `save_snapshot`）も、画面の〔保存〕・書き出しの窓・字幕の〔書き出し…〕・〔静止画を保存…〕と
  同じ処理をホスト（`write_project` `start_export` `write_subtitles` `write_snapshot`）に頼む
  字幕のファイルも書いてから置き換える（`save_subtitles`） 書き出しの設定は画面の窓と同じ
  `engine/encode/choices.py` で作る 道具を数える見張りは `tests/ai/test_source_safety.py`
  消せるのはプロジェクトの中の物だけで、どれも取り消し 1 回で戻る クリップ（と縁取りの層・目印）
  のほか、画面と同じ道具（#349）でクリップの中のエフェクトとキーフレーム・字幕の 1 枚・空のトラック・
  置いていないシーン・使っていない素材の素材一覧の行を消せる 入れ物（トラック・シーン・素材）は
  中身があれば道具が断り、素材のファイルは消さない 変える道具・消す命令を足したら、そこの一覧へも足す
- 書き出しは長いので裏で進める（`ui/ai_export.py`） まずアプリのキャッシュの仮のファイルへ書き、
  終わったら書き出し先のフォルダを持って確かめ直し、新しい仮のファイルへ写して名前を付け替え、
  名前の先が自分の書いた物かを照らす 進み具合は `export_status`、止めるのは `cancel_export` と
  ステータスバーの〔中止〕 AI が終わりを待つときは、場面の検出（#321）と同じく道具が `Pending`
  を返し、ブリッジ（AI のスレッド）が `export_waiter` で待つ 道具の中で待つと編集画面が固まる
  待つ仕組みを道具ごとに作らない 中断のボタンは待つのをやめるだけで、
  人が許した書き出しは止めない
- 中断したとき裏の仕事を止めるかは、`Pending.stop` を渡すかで決める（#335） 中断すると `then` は
  呼ばれないので、道具だけが使う仕事は止める口を渡し、ブリッジが中断の後に呼ぶ 渡すのは
  ナレーションの声（`generate_narration` 残りの文をエンジンへ頼まない 書く前なので書きかけは残らない）
  と声の一覧（`list_voices`）だけ 場面の解析・画面の解析・音と仕上がりの検査（`detect_scenes` など
  `check_output` `normalize_loudness` 音の道具 `reframe` の待ち）は本人のキャッシュや検査の係へ頼んだ
  仕事で、結果を次に呼んだ道具や画面が使うので止めない 書き出しは人が許した仕事なので止めない
  （止めるのは `cancel_export` と〔中止〕）
- AI の書き出し先は、人が窓で選んだ場所として覚えない（`Preferences.export_folder` を変えない）
  覚えると、AI が自分で書ける場所を増やせる
- アプリ自身の設定（好み・ショートカット・画面配置・更新・ヘルプ）は、AI は読むだけ
  `EditorHost` に変える口を足さない（試験が落ちる 足してよいのは作品の保存と書き出しの口
  `write_project` `start_export` `export_status` `export_waiter` `cancel_export` `write_subtitles`
  `write_snapshot` と、#349 の作品を扱う口（コピーの置き場 `set_clipboard`・開く `open_project_file`・
  新規 `start_new_project`・スクリプトの読み直し `reload_scripts`・配置の命令 `alignment_commands`・
  OS のクリップボードへ写す `copy_snapshot_image` `copy_text`）と、ナレーション（#335）の作品の
  フォルダの narration を用意して WAV を書く口 `make_narration_folder` `write_narration` と、静止画を
  素材にする（#525）作品のフォルダの stills を用意する口 `make_still_folder` だけ
  場面の説明を覚える `remember_scene_notes` #326 は素材の解析と同じ控えに書くだけで、アプリの
  設定は変えない 持ち出し用パッケージ（#423）の書き出しと展開の口 `start_package_export`
  `start_package_open` `package_status` `package_waiter` も足してよい（書くのは許した書き出し先と
  アプリ自身の展開の置き場だけで、展開するフォルダの設定は変えない） `tests/ai/test_safety.py` がこの一覧と照らす）
- 区分の値は操作の台帳（#347）にそのまま載せられる文字にしてある

### AI の道具が外へ送る物と同意（#342）

AI の道具の結果は、そのまま Claude Code を通して Anthropic へ渡る 道具はどれも、結果に
何が入りうるかを `Operation.sends`（`ai/outbound.py` の `Outbound`）で宣言する 既定は無く、
書き忘れると道具を作る所（読み込んだ時点）で落ちる 新しい道具を足すときは、結果とエラーの文を
読んで宣言する（`tests/ai/test_outbound.py` が読むだけの道具を全部動かし、変える道具は `WRITE_EXAMPLES` の引数で全部動かして、結果とエラーの文を突き合わせる 変える道具を足したら例も足す 同じ試験が、目印（ZZSECRET）の名前を持つ作品を「そのまま・消した後・名前を変えた後」の形にして全部の道具を動かし、名前と場所を断った人の結果のどこにも目印が出ないことを見張る）

| 物 | 値 | 同意 |
|---|---|---|
| 指示と答え | `conversation` | 要らない（AI に頼む以上いつも送る） |
| 編集の構成 | `project` | 要らない |
| アプリの設定 | `app_settings` | 要らない（互換性レポートの記録 #352 と、保存したプリセットとエイリアスとテンプレートの棚の名前を含む 字幕の見た目を選ぶ `place_subtitles` が断りの文に並べ、`list_looks` が一覧で返し、当てる・置く道具（#328）が結果と断りの文に載せる 棚のフォルダの名前は本人の置き場の名前なので `files`） |
| 素材の名前と場所 | `files` | 尋ねる 断ると伏せ字（〔素材 m_…〕）にして送る 伏せる名前は `file_secrets` に集め、今の作品・履歴に残った作品（`Document.past_projects`）・作品の名前を入れ、見た名前はアプリを閉じるまで覚える 文書が一度でも持った素材と作品の名前（`Document.seen_media`）と、アプリが作品の外で覚えている名前（`EditorHost.remembered_names` 字幕起こしの知らせ・前に開いた作品の場所・設定の置き場）も入れる 作品の外に名前を覚える所を足したらこの口から返す（`tests/ui/test_remembered_names.py`） 作品や素材の名前そのものを返す欄（`Operation.name_keys` `get_project` の `name` など）は長さに関係なく値ごと伏せ、1 文字の名前は文の中では前後が語の続きでない所だけで伏せる 文書が覚えるのは素材の ID・名前・場所だけ（`SeenMedia`） 履歴と取り消しの名前は「動き: 対象」の対象を形で伏せ、`path`・`folder` などの名前の項目（設定の中のフォルダ）は値ごと伏せる |
| 字幕と文字 | `text` | 尋ねる（目印の名前と編集の方針の文 #330 #343、画面の中から読み取った文字 #324 も本人の文としてここに数える AI が絵を見て覚えた場面の説明 #326 もここ） 断ると道具を動かさない 取り消し・やり直しと履歴（`undo`・`redo`・`get_history`）と止まった指示の引き継ぎ（`get_handoff` #346）と値を変える道具（`set_param`・`add_keyframe`）とクリップの値を読む道具（`get_clip` #352）と計画を読む道具（`get_plan` #340）だけは尋ねずに動かし、許すまでは結果の中の文字を伏せ字にする（`Operation.hidden` 取り消しは 2026-10-15 利用者の決定） |
| 映像の絵 | `frames` | 尋ねる 断ると道具を動かさない |

- 尋ねる 3 つは `Preferences.ai_send_frames` などに `ask`（既定）・`allow`・`deny` で持ち、
  `表示 → 設定…` の「AI へ送る物」に出す 尋ねる窓の「送る（次からは尋ねない）」は `allow` を覚え、
  「アプリを閉じるまで送る」と「送らない」は設定に書かない 設定を変えると窓の答えを忘れ、
  `ask` へ戻せば次にまた尋ねる
- 同意は「変更を自動で承認」でも省かない（外へ送るのは取り消せない 2026-10-14 の利用者の決定）
- 素材の名前と場所は、宣言していない道具の結果も、許すまでは伏せる 絵は伏せられないので、
  `frames` を宣言せずに絵を返した道具は断る
- 絵を返す道具を足すとき（#320 の見渡しの絵・範囲のプレビューなど）は `frames` を宣言する
- 外へ送る物を変えたら、同じ PR で [docs/code-signing-policy.md](code-signing-policy.md) の
  個人情報の扱いの表を直す

### 送る物の下見と、送った物の記録（#425）

尋ねる窓には、種類ごとの件数（行数と文字数・絵の枚数・名前の数）と頭の数行をいつも出し、
「詳細を見る」で行の全部（上限 `SAMPLE_LINES`）と絵の縮小を開く 名前と場所は「元 → 伏せた後」を
並べる 伏せた後の形は送るときと同じ `redact` で作る

- 下見の作り方は道具ごとに `Operation.preview` で宣言する 尋ねる物（`asked_kinds`）を `sends` に
  書いた道具は省けない（書き忘れると読み込んだ時点で落ちる）
  - `from_result(…)` 読み取りだけの道具 確かめる前に先に動かし、結果を保留して、その結果から
    下見を作る 送ると答えたら保留した結果をそのまま返す（下見と送る物が食い違わない） 断ったら
    捨てる 名前と場所だけを断ったときは、保留した物を捨てて伏せ字の道で動かし直す
    （伏せずに作った結果を返さないため） 先に描いた絵は、送ると答えたときに使う量の絵に数える
  - `from_arguments(…)` 作品を変える道具と、クリップボードへ写す道具（`copy_snapshot`・
    `copy_subtitle_text`） 先に動かすと断っても変わった物が戻らないので、引数から下見を作る
    作品を変える道具に `from_result` を書くと道具を作れない（`writes`・`asks`・`frames_elsewhere`）
    引数に送る物が無い道具は `reader` で先に読んでよい（`copy_subtitle_text` は写す本文を読んで窓に出し、
    写すのは答えた後） 読み取りでも動かすと状態が進む道具（`check_output` は検査の直しの回数と区切り
    #339 が進む）は `from_arguments` にする
  - 引数の欄の名前（`text`・`label` など）を渡すと、その欄の文字だけを字幕と文字に数える ID や
    秒まで数えると、送る文の量が読めない
    クリップの値のように欄の名前が決まっていない本文は、型の付いた欄（`masked_value`）が伏せずに
    通した値に印（`SentText`）を付け、結果の中で印の付いた文字だけを数える 値の一致で探すと、
    値と同じ欄の名前まで数え、区切って返した後ろのページは抜ける 文字を切る所（区切って返す・
    切り詰める・名前を伏せる）は `sent_piece` で印を付け直す
- 結果が重い道具（何コマも描く・長い字幕）も全部を作って下見にする AI へ返すのは絵 1 枚と
  1 回の結果なので、先頭だけを作ると下見と送る物が食い違う 窓に出すのは上限までの行で、数は全部を数える 行そのものは切らず、見出しにだけ切って出す
- 呼び出しごとに尋ねるか（`Preferences.ai_send_ask_each_call` 既定は種類ごとにアプリを閉じるまで
  1 回）は設定で選ぶ 呼び出しごとのときは「アプリを閉じるまで送る」の代わりに「今回は送る」を出し、
  許しはその呼び出しの間だけ持つ（`ai/bridge.py` の `_CALL` 呼び出しの文脈に立て、`call` が画面の
  スレッドの仕事へ持ち込む 道具は並んで呼ばれるので、ブリッジに 1 つだけ持つと別の道具に漏れる）
- 道具の結果を AI へ返すたびに、日時・道具・種類・件数を `ai_sends.json`（設定の置き場）に残す
  数えるのは引数から下見を作る道具でも、実際に返した結果
  （`ai/send_log.py` 中身は残さない 90 日まで 2000 件まで 古い物は書くときと見るときにファイルから落とす） 記録を残すかは
  `Preferences.ai_send_log`（既定は残す） 種類ごとの最後に送った物の中身はアプリを閉じるまでだけ持ち、
  `表示 → 設定…` の「送った物を見る…」で記録と一緒に見せる 記録はそこで消せる
- 窓の約束は前と同じ 既定のボタンは「送らない」 ✕ と Esc は送らず、答えも覚えない

### 会話が Claude Code に渡す設定と、失敗の知らせ（#412）

通しの確かめで、編集の中身より前に会話が止まる・直せない・送る物の約束から外れる問題が出た
`AgentSession.option_values` が決める物は次の理由で渡す どれも同梱の Claude Code の実物で確かめた

- `env` の `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` Claude Code の自動メモを止める `setting_sources` を
  空にしても起動した場所に紐付くメモは文脈に入り、同意の表（#342）の外で渡っていた `--bare` でも
  止まるが、OAuth のログインを読まなくなるので使わない
- `extra_args` の `no-session-persistence` 会話の全文と、Claude Code が取っておく絵のファイルを
  ホームの下に残さない アプリは会話を再開しないので好みの分かれる所ではなく、設定には出さない
  前の版が残した記録（`~/.claude/projects`）は消さない 本人の物なので、消すかは本人が決める
  この引数を渡しても、Claude Code は約 5 万文字か 25000 トークンを超えた道具の結果をファイルへ逃がす
  （実物で確かめた）ので、`ai/server.py` の `MAX_RESULT_CHARS` で先に断って絞らせ、
  `MAX_MCP_OUTPUT_TOKENS` はその上限に当たらない値にする 長く返す道具を足すときは offset と limit を持たせる
- `cwd` は `conversation_folder()` の空のフォルダ 渡さないと起動した場所を受け継ぐ
  `CLAUDE_CONFIG_DIR` が相対だと場所ごとに指す先が変わるので、`claude_environment()` が絶対の場所に
  直して会話とログインの窓へ渡す
  Claude Code は自分で環境の欄（作業場所の場所・OS など）とアカウントのメールを文脈に足す（実物で
  確かめた 止める設定は見つけていない） 作業場所の場所にはユーザー名が入るので、個人情報の扱いの表に書いた
- `max_buffer_size` は `ai/server.py` の `MAX_MESSAGE_BYTES` Claude Code は道具の結果と
  `tool_use_result` に同じ絵を書くので、1 通に絵が 2 回入る 上限は絵の長い辺の上限（`MAX_SHEET_EDGE`）
  から数える 絵の上限を上げたら一緒に増える

上のどれも Claude Code の版に頼るので、SDK の下限は確かめた版（0.2.174 2.1.310）に置く 下限を下げない

失敗の知らせはこう扱う

- `model` が `<synthetic>` の `AssistantMessage` は Claude Code が作った言葉で、AI の言葉として流さない
  失敗の印（`error`）があれば持っておき、結果の失敗の文と 1 つにして `ERROR` で出す 流すと 1 つの失敗が
  会話の欄・エラー・引き継ぎの「AI の最後の言葉」に 3 回並ぶ
- ログインの失敗は `error` の `authentication_failed` か文面で見分け、`detail` に `LOGIN_DETAIL` を
  付ける 画面は置き場の有無（`credentials_found`）に関わらず〔ログイン…〕を AI が応えるまで出し、
  〔続きを頼む〕は〔ログイン…〕を押すまで隠し、計画の〔続ける〕も押せなくする 環境変数に鍵があれば、/login では直らないので変数の名前を言う（値は読まない）
  無ければ、Claude Code の文が切れたと言うときと保存したログインで使っている人のときだけ「切れた」と書く
  （置き場の有無を見る 中身は読まない） 箱には同じ文を出す
- 指示の途中の例外と、ログインの失敗の後は Claude Code を畳み（`AgentSession._finished`）、次の指示で
  起動し直す 1 通があふれると SDK の読み取りが止まり、同じ会話へ送っても返事が来ないまま「完了」と出る
  ログインは、動き続ける Claude Code が別の窓の入れ直しを読むか確かめられないため 文脈は引き継ぎで渡る
  畳んでいる間に送られた指示は、会話のスレッドが起動し直して渡す 画面は `TURN_DONE` で受け付けているので
  `CLOSED` を出すと捨てることになる 終わると決める所と指示を積む所は `_sending` で並べる
  起動の失敗の `CLOSED` を画面が拾う前に送られた指示は走らせない 画面がそれを始まらなかった指示として残す
- 分かっている失敗の印は日本語の説明を前に付け、元の英語の文は問い合わせのために括弧で残す

### 操作の共通の契約と、分野ごとのモジュール（#503）

AI の道具はアプリの中の MCP のほかに、外の受け口（標準入出力の MCP と名前付きパイプ #559・
CLI #505・HTTP の API #507）からも呼ぶ どの受け口も同じ操作を同じ道で呼べるよう、契約を
`src/sashimono/ai/contract.py` の 1 か所に置く 契約は受け口の形（MCP のツール・CLI の引数・
HTTP の要求）に寄せず、操作の名前・引数の JSON Schema・結果・承認の要否だけを持つ
（2026-11-30 本人の決定）

1 回の呼び出しは次の順に進む 受け口が書くのは 1 と 5 だけ

| 段 | 受け持つ所 | すること |
|---|---|---|
| 1 読む | 受け口 | 要求を操作の名前と引数の辞書に直す |
| 2 登録 | `Registry`（`operations.REGISTRY`） | 名前から `Operation` を引く 受け口が出す操作は `exposed` で絞る（#559 は `contract.allowing(operations.QUIET_READS)` 区分が読み取りでも選択やコピーの置き場を変える道具があるので、変えないと確かめた名前に絞る） 出していない操作は名前を知っていても知らない名前と同じ文で断る |
| 3 検証 | `check_arguments` | 引数が object か・`required` があるか・知らない引数が無いかをスキーマで見る 値の型と範囲は操作の handler が直し方を書いて断る |
| 4 実行と承認 | `EditorBridge.invoke`（`Invoke` の形で渡す） | 確かめの窓・送る前の同意（#342）・取り消しの段・編集画面のスレッドの順番 受け口に同じ処理を書かない |
| 5 返す | 受け口 | `Reply`（`status` `value` `message`）を自分の形へ直す |

- 受け口が見せる一覧は `Registry.specs()` の `OperationSpec`（名前・説明・`input_schema`・
  `safety`・`gate`・`asks_to_send`） 中身の関数は持たせない 持たせると受け口の層で handler を
  直に呼べて、承認と取り消しの段を飛ばせる
- `gate` は確かめの種類（`none`・`undoable`・`ask_first`・`every_time`・`question`） 確かめを
  出すのはブリッジで、受け口は待つ間の見せ方を決めるのに使う
- `Reply.status` の直し方の目安 `ok` は MCP の結果・CLI の終了コード 0・HTTP の 200
  `refused` は MCP の `is_error`・CLI の非 0・HTTP の 409 か 422（受け口の Issue で決める）
  `invalid` は HTTP の 422 `unknown` は HTTP の 404 どれも `message` をそのまま返す
- 契約が包むのは `ToolError` と、編集のコマンドが弾いた `ValueError` `KeyError` だけ ほかの
  例外は作りの誤りなので上げる
- アプリの中の MCP（`ai/server.py`）も `contract.run` を通す 受け口ごとに道を分けると、
  引数の確かめや断りの文が食い違う

操作は分野ごとに `src/sashimono/ai/ops/` へ切り出す（1 つ目は字幕の本文と区切りと時刻
`ops/subtitles.py`） 引数の読み方・スキーマの組み方・外へ送る物の組は `ops/common.py` で
分け合う 一度に全部を移さない（#502 の決め） 移すときに守ること

- 操作の名前・説明・スキーマ・安全の印・外へ送る物を変えない `tests/ai/operation_catalog.json`
  に 157 個の写しがあり、`tests/ai/test_operation_catalog.py` が突き合わせる わざと変えたときは
  試験の頭に書いた手順で写しを書き直し、差分を読む
- AI に見せる順は `operations.OPERATIONS` の並びのまま 移した操作はそのモジュールの定数を
  前と同じ位置に置く
- 道具のソースを読む見張り（ファイルを書かない・消す命令を数える・真偽を `bool()` で読まない）は
  `ops/` の下も読む 分野を足しても並べ直さずに済むよう、フォルダから集める

`Operation.schema` は OpenAPI 3.1 の Schema Object としてそのまま使える（#507 で確かめた）
FastAPI が作る仕様書は 3.1 なので、そのまま入れてよい

- 使っている語は `type` `description` `properties` `required` `additionalProperties` `items`
  `enum` `minItems` `maxItems` `maxLength` だけ `type` の配列・`null`・`const`・`$ref` は
  使っていない（`tests/ai/test_contract.py` が見張る）
- 3.0 へはそのままでは出せない 引数の無い操作（`get_project` など `schema({})`）は `required: []`
  を持ち、3.0 の土台の JSON Schema は空の `required` を認めない 3.0 で出すときは、書き出す所で
  空の `required` を省いた写しを作る（AI の道具のスキーマは変えない）
- どの操作も引数の頂は `additionalProperties: false` の object で、JSON Schema 2020-12 として正しい
- 名前は `[a-z][a-z0-9_]*` なので、そのまま `operationId` と TypeScript のメソッドの名前にできる
- 型を書いていない欄が 2 つある（`set_param` と `set_clip_property` の `value` 数・文字・真偽・
  色などを受ける） 仕様書では何でも受ける欄になり、TypeScript では `unknown` になる
- FastAPI で出すときは、pydantic の型を書き直さず、この JSON Schema を要求の本文の仕様に
  入れる（書き直すと AI の道具と HTTP の引数が食い違う）

### 画面を出さない CLI（#505）

`src/sashimono/cli/` に閉じる アプリの入口（`app.py`）が持つのは `--cli` を見て渡す数行だけで、
ほかの受け口（#559 の `--mcp`）と入口の引数がぶつからないようにしてある

```
.venv\Scripts\python.exe -m sashimono.cli info 作品.sme
Sashimono-cli.exe run 作品.sme jet_cut --args-file 引数.json --overwrite
```

| コマンド | すること |
|---|---|
| `new 作品.sme` | 空の作品を作る（`--width` `--height` `--fps`） 中身は `new_project` の操作 |
| `info 作品.sme` | `get_project` `list_media` `list_tracks` の答えと、見つからない素材の ID |
| `import 作品.sme ファイル...` | `import_media`（`--pool-only`） |
| `run 作品.sme 操作 --args JSON` | 操作を 1 つ（`--args-file` でファイルから） |
| `save 作品.sme -o 先.sme` | 名前を付けて保存 |
| `ops` | 操作の一覧と CLI で断るか（`--name` で 1 つのスキーマ） |

結果は標準出力へ JSON の object を 1 つ（UTF-8 端末の cp932 に任せない） `--json-out` でファイルにも
書く 形は `status` `command` `operation` `value` `message` `project`（`input` `output` `written`
`kept` `changed`） `dry_run`

| 終了コード | `status` | 意味 |
|---|---|---|
| 0 | `ok` | 動いた（書くコマンドは書き終えた） |
| 1 | なし | 拾われなかった例外（作りの誤り 標準エラーに跡） 契約と同じく包まない |
| 2 | `invalid` | 引数の誤り（コマンドの引数・JSON・スキーマ） |
| 3 | `refused` | 断った（操作が断った・確かめの要る操作・上書き・画面で開いている・書く先が変わった） |
| 4 | `unknown` | 知らない操作の名前 |
| 5 | `io_error` | 作品を読めない・壊れている・書けない |

決めたこと

- 書く先が既にあれば `--overwrite` が無い限り断る `-o` を省けば読んだ作品へ書くので、その場で
  直すにも `--overwrite` が要る 上書きしても前の作品は同じフォルダに `名前.before-<時刻>.sme` で
  残す（AI の保存と同じ `Expected` の照らし合わせ #327） 読んでから書くまでに別のアプリが書いた
  ら書かずに断る 画面で開いている作品（錠 `project_presence_dir`）にも書かない
- `--dry-run` は操作を動かして答えを返すが書かない 上書きの断りは本番と同じに返す（試しと本番で
  答えが違うと、試しで通ったコマンドが本番で断られる）
- 打ったコマンドを取り消せる編集の許可として扱う 取り消せない操作・人に尋ねる操作（`ask_user`
  `ungroup_clips` の問い）・アプリの外へ絵を出す操作は、確かめる窓が無いので既定で断る（#502 の決め
  `cli.commands.refusal_for`） 保存と新規は `-o` と `new` が代わりの道 動画の書き出しは #506
- 画面のブリッジは通さない ブリッジが持つのは AI の会話の決まり（送る前の同意 #342・量の上限 #344・
  計画の区切り #340・直しの回数 #339）と画面のスレッドへの受け渡しで、CLI には相手がいない 結果は
  打った人の標準出力へ返り Anthropic へは送らない
- 送る前の同意（#342）は CLI では取らない アプリ自身は何も外へ送らず、手元の標準出力とファイルに
  書くだけ 外の AI などが結果を読むのは、使う人が自分で選んだ道具の働き（#559 も同じ考え
  通信の表は `docs/code-signing-policy.md`）
- 本人の設定・保存したプリセット・登録したフォルダ・素材の既定の覚え（#524）は読まない 値は設定画面の
  既定（`Preferences()`）と同じ式で読む 読むと同じコマンドが機械ごとに違う結果になる 画面の既定と
  食い違わないことは `tests/cli/test_cli_gui.py` が見張る
- 波形はその場で読み、画面と同じ控え（`engine/cache`）を使う 画面の裏の解析（場面・絵・検査・
  字幕起こし）と描く窓口は持たず、呼ばれたら「CLI では使えません」で断る（偽の値を返すと
  「少し待ってください」と答え、待っても終わらない）

Qt への頼り方

- コア（`core/` のモデル・コマンド・保存）は Qt を読まずに作成・保存・読み込みができる（試験で見張る）
- 操作の一覧（`ai/operations.py`）を読むと QtCore と QtGui を読む（`engine/checks/job.py` の
  `QThread`・`engine/render` など） 既定の設定を読む所（`ui/workspace.py`）は QtWidgets を読む
  どれも部品を読むだけで、窓は作らない
- 字の幅を測る所（`engine/glyphs.py` の `QFontMetricsF` `QRawFont`）は、`QGuiApplication` が無いと
  例外ではなくプロセスごと落ちる（0xC0000409） CLI は操作を動かす前に `QGuiApplication` を 1 つ
  作る（`gui_application` 種類は画面と同じ Windows の物 窓は出さない）
配る zip での呼び方

- **端末からは `Sashimono-cli.exe` を使う**（`Sashimono-cli.exe info 作品.sme`） 窓のアプリの
  `Sashimono.exe` は、端末から打つと端末が終わりを待たず、標準出力も届かない（PyInstaller の
  `--windowed`） `Sashimono-cli.exe` はコンソールのアプリで、PowerShell の `& exe` でも cmd の
  素の呼び出しでも終わりを待ち、JSON と終了コードがそのまま届く
- `Sashimono-cli.exe` は標準の部品だけの小さな中継役（`src/sashimono/cli/relay.py`） 隣の
  `Sashimono.exe --cli <引数>` を起こして標準入出力を渡し、同じ終了コードで終わる Ctrl+C は子へ
  届かない（子は端末に付いていない）ので、中継役が受けて子を止め 130 で終わる 本体を起こせなければ 1
- 組み立ては同じ spec の中の 2 つ目の Analysis と EXE で、COLLECT（`_internal`）は 1 組
  （`tools/build_package.py` の `with_cli_executable`） exe は自分の中に書庫（PYZ）を抱えるので、
  本体と同じ組み立てで作ると本体の書庫をまるごと抱えて zip が 15 MB 増えた 中継役は 2 MB ほど
  中継役は sashimono を読まない（読むと書庫が膨らむ 試験が見張る）
- `Sashimono.exe --cli` は中継役の行き先で、パイプや `Start-Process -Wait -RedirectStandardOutput`
  で直に呼ぶ外の道具もそのまま使える 窓の exe を直に使うときは `--json-out` でファイルにも書かせると確実
- 自動更新はインストール先から動いている物をすべて待ってからフォルダを入れ替えるので、端末用の exe も
  そのまま待たれる 配る zip の確かめ（`build_package.py` の `cli_failures`）と clean-machine
  （`check_clean_machine.ps1`）が、端末用の exe がコンソールのアプリで、作品を作って読み、上書きを
  断ることを見る

### 外の AI から起動中のアプリを読む（#559）

外の AI（Claude Code・Codex）が `Sashimono.exe --mcp`（開発では `.venv\Scripts\python.exe -m sashimono --mcp`）を
標準入出力の MCP サーバとして起こす 子は編集画面を出さず、要求を 1 つずつ通り道（Windows は名前付きパイプ
Linux と macOS は Unix ドメインソケット #611）で起動中のアプリへ中継する 保存していない作品はアプリのメモリにしか無いので、ファイルを読む形では届かない
#504 の 1 段目で、出すのは作品を読むだけの 12 個（`contract.allowing(operations.QUIET_READS)` 一覧と
名前での呼び出しの両方をこれで絞る） 区分が読み取りでも人と分け合う置き場（コピー・選択・再生位置・計画）を
変える `copy_clips`・`select_clips`・`seek` などと、人に尋ねる `ask_user` は出さない 取り消せる編集と許可の窓は
2 段目（#560 下の節） 接続の許可と一覧は #561（下の節）

| 層 | 置き場 | すること |
|---|---|---|
| MCP の JSON-RPC | `external/mcp.py` | `initialize`・`ping`・`tools/list`・`tools/call` と知らせ 1 行 1 通 |
| 中継 | `external/relay.py` | MCP の要求をパイプの 1 通に直す 一覧も結果もアプリが返した物をそのまま渡す |
| 1 往復 | `external/pipe.py` | 長さ付きの JSON の 1 往復 受け口の席・世代・切れの見張り |
| 通り道 | `native/src/ipc/`（Rust 包みは `native/ipc.py`） | 作る・繋ぐ・読み書き・相手の確かめ 守り（下）は全部ここ |
| アプリの受け口 | `ai/remote.py` | `REGISTRY.call(name, args, bridge.invoke, remote.EXPOSED)` を呼び、`Reply` を MCP の結果へ直す |
| 画面 | `ui/chat/panel.py` | 外の AI 用のブリッジを見張りの時計で動かし、設定で受け口を開け閉めする |

- `sashimono.external` は Qt も `sashimono.ai` も読まない（`tests/external/test_relay.py` が見張る）
  `--mcp` の子は道具を使うたびに起こされうるので、編集画面の部品を読むと 1 回ごとに 1 秒以上待たせる
  `claude_agent_sdk` と `mcp` の包みにも頼らない どちらも配る zip に入っていない
- 1 通の上限は `external/limits.py` の `MAX_MESSAGE_BYTES`（アプリの中の MCP の `server.MAX_MESSAGE_BYTES`
  と同じ物） 標準入出力の 1 行もパイプの 1 通もこれで断る 上限を越えた行は行の終わりまで読み捨てる
- 通り道を使えるのは Windows・Linux・macOS だけ（`pipe.supported()` と Rust の `#[cfg]` の両方で絞る） ほかの Unix（FreeBSD など）は
  守りを試していないので、受け口も繋ぎも「この OS では使えません」で断る
- 通り道は Rust の拡張（#611）に 1 つにまとめ、OS ごとの違いは Rust の `#[cfg]` で書き分ける Python の側に
  OS の分かれ道は無い 守りは 3 つの OS で同じにそろえる（壊れると、別のユーザーやプログラムに作品を読まれる・書かれる）

  | 守り | Windows | Linux・macOS |
  |---|---|---|
  | 名前 | `\\.\pipe\SashimonoEdit-mcp-<ユーザーの SID>`（名前付きパイプは PC の全部のユーザーで 1 つの並び） | 今のユーザーだけの置き場の `mcp.sock`（置き場は下） |
  | 今のユーザーだけが開ける | DACL は今のユーザーの SID だけ（`D:P(A;;GA;;;<SID>)` 既定の DACL は Everyone に読み取りを許す SYSTEM と管理者も書かない） | 置き場は 0700 ソケットは 0600 使う前に置き場の持ち主が今のユーザーで、組とほかの権限が無いことを確かめる（受ける側も繋ぐ側も） |
  | 横取りを断る | 最初の 1 本を `FILE_FLAG_FIRST_PIPE_INSTANCE` で作る 繋ぐ途中で相手が消えたら、次の 1 本を作ってから失敗した物を閉じる（名前の無い時を作らない） | ソケットの隣の錠（`mcp.sock.lock` の `flock`）を取れた 1 つだけが受ける 錠は持ち主が終われば OS が外す 錠を取れたのに残っているソケットは落ちたアプリの残りなので消して作り直す（ソケットでない物は消さない） 閉じるときは自分が作ったソケット（機械と番号が同じ物）だけ消す |
  | 相手の持ち主を確かめる | `--mcp` の側が繋いだパイプのサーバのプロセスのユーザー（SID）を見る パイプの持ち主では見ない（管理者として動かしたアプリは持ち主が Administrators の組になる） `SECURITY_IDENTIFICATION` で相手に権限を借りさせない | `--mcp` の側は相手のユーザー（Linux は `SO_PEERCRED` macOS は `getpeereid`）を見る アプリの側も、繋いできた相手が今のユーザーでなければ何も読まずに閉じる（DACL と同じく root や別のユーザーを断る） |
  | 別の PC を断る | `PIPE_REJECT_REMOTE_CLIENTS` | Unix ドメインソケットはその PC の中だけ |

- Unix の置き場（本人の決め 今のユーザーだけが入れる所を OS ごとに選ぶ） Linux は `XDG_RUNTIME_DIR`（ログインの間だけある
  今のユーザーの置き場 systemd が 0700 で作る）の下の `sashimono-edit` 無い・持ち主が違う・ほかに開いているときは
  `/tmp/sashimono-edit-<uid>` を 0700 で作る（tmux と同じ形 先に別のユーザーが作っていたら使わずに断る） macOS は
  `confstr(_CS_DARWIN_USER_TEMP_DIR)` の今のユーザーだけの一時の置き場（`/var/folders/…/T/`）の下の `sashimono-edit`
  環境変数の `TMPDIR` は書き換えられるので読まない
- `--mcp` の側は既定の置き場から先に、選びうる置き場を順に試す（`ipc_endpoints`） アプリに `XDG_RUNTIME_DIR` が
  あり、外の AI が起こした子に無いと、それぞれが別の置き場を選ぶ 順は既定の置き場 → systemd の決まった置き場
  （`/run/user/<uid>/sashimono-edit` 今のユーザーだけの物のときだけ 子に環境変数が無くても届く）→ `/tmp` の置き場
  どの置き場も繋ぐ時に持ち主と権限を確かめる
- OS の置き場の下で `mcp.sock` の名前が上限を越える・文字にならないときは、アプリも子も `/tmp` の置き場を選ぶ
  候補を並べるときも使えない置き場は飛ばす（値の誤りで残りを試さずに止まらない）
- Unix ドメインソケットの名前は、置き場を含めた道筋の全体で、終わりの NUL を除いて 103 バイト（macOS）・107 バイト
  （Linux）まで 試験は `tests/ipc_names.py` の `fresh_endpoint()` で `/tmp` の短い試験だけの置き場に作り、試験の
  プロセスが終わるときに置き場ごと消す（受け口の錠のファイルを残さない）
- Windows の名前付きパイプでは、止めた後も繋がったままの接続が名前を持ち続けるので開き直せない Unix は開き直せて
  しまうので、どちらも Python の側で「前の接続が残っている間は開き直さない」とそろえる
- 受ける前に相手が閉じきった接続（送ってすぐ切った外の AI）は OS で扱いが違う macOS は `SO_NOSIGPIPE` の印を
  `EINVAL` で断るので、印を付けられない接続として渡さずに捨てる（頼みは動かない） Linux と Windows は渡し、答えを
  作る間の見張りが切れを拾う どちらでも、切れた相手の頼みを見張り無しで動かすことは無い 試験で「答えを作る間に
  切れたら気付く」を見るときは、答えを作り始めた後に切る（送ってすぐ切ると macOS では答えを作る所まで来ない #611）
- 答えを作り始めるのは、見張りの読みを OS に登録し終えた後（Windows は読みを出し終えた後 Linux は epoll macOS は
  kqueue に足し終えた後） poll は待つ呼び出しの中で初めて登録するので、見てから待ち始めるまでの間に切れた相手を
  見張りが拾う前に答えを作りうる 登録した後に待たずに見て、読めた（切れていた）ら答えを作らない
  （`_answer_watching` は見張りが始まった後に切れた合図を見て、立っていれば `answer_with` を呼ばない）
  同じ合図が 2 つ渡っても登録は 1 度にする（epoll は同じ fd を 2 度足すと `EEXIST` で断る）
- 止める（`PipeServer.stop`）と、答えを作っている接続の切れた合図をその場で全部立てる 見張りが止めの合図で
  読みを終えて立てるのを待つと、その間に外の AI の編集が始まりうる 見張りの読みも、読めないまま止めの合図が
  立っていれば started を立てずに止まる（Windows・Unix とも）
- `--mcp` の側は、満員のまま空かなかった置き場も飛ばして次を試す 全部だめなら満員の案内（別の問いに答えています）を
  一番に返す
- Win32 の関数は Rust の中で自分で宣言する（windows-sys の crate を足すと、組み込む crate と使用許諾の写しが増える）
  Unix は pyo3 がすでに組み込んでいる `libc` を使う
- アプリが起動していない・設定が切・別のユーザーの受け口なら、`initialize` を誤りで返して子は終わる
  会話の途中でアプリが居なくなったら、道具の結果（`isError`）に訳を書いて返す
- 外の AI のブリッジはアプリの中の AI のブリッジと分ける 同じ物だと、アプリの中の会話を畳んだときの中断が
  外の呼び出しにも効き続ける 送ってよいかの答え（アプリを閉じるまで）も分ける 送る先が別の AI なので、
  Claude へ送ると答えた物を黙って別の AI へ送らない 設定の「AI へ送る物」と送った物の記録は同じ物を使う
- 区切りで止めた計画（#340）は作品ごとなので、外の AI のブリッジにも効く（止めている間は計画の道具の
  ほかを断る）
- 知らない名前・出していない操作は JSON-RPC の `-32602`（文は契約の「そんな操作はありません」） 引数の形の誤りと
  操作の断りは道具の結果の `isError` にする（AI が文を読んで呼び直せるように）

外の AI の設定の文は、設定画面の「Claude Code に繋ぐ」「Codex に繋ぐ」が今の起動の場所から組む
（`external/setup_text.py` 下の #561 の節） 手順書は `docs/external-ai.md` 先にアプリの `表示 → 設定…` で
「外の AI からの接続を受け付ける」を入れておく 既定は切で、切のままだと `initialize` で断られて子が終わる
`--mcp` は外の AI が標準入出力をパイプで繋いで起こす物で、端末から手で打つ物ではない（配る exe は窓の
アプリとして組むので、入出力を渡さずに起こすと訳を出して 2 で終わる）
### 外の AI から取り消せる編集を行う（#560）

#504 の 2 段目 外の AI に取り消せる編集を出し、アプリの画面で本人が許したときだけ `Command` 経由で行う
作りは `ai/remote.py` の `ExternalBridge`（`EditorBridge` を受け継ぐ外の AI 用のブリッジ）

出す物は `remote.exposed` が決める（一覧と名前での呼び出しの両方）

- 読み取りは 1 段目の 12 個（`QUIET_READS`）のまま
- 編集は印（`writes` が有り、`irreversible`・`asks`・`asks_first` が無い `remote.undoable_edit`）と名前の
  一覧 `remote.EDITS` の両方に当たる物だけ 印だけで出すと、コピーの置き場を書き換える物や、許した呼び出しの
  後に裏で作品を変える物まで出る 印では取り消せる編集でも出さない物は `remote.HELD_BACK` に訳を書く
  道具を足したら `EDITS` か `HELD_BACK` のどちらかに入れる（入れないと `tests/ai/test_remote_edits.py` が落ちる）
- 出さない物と訳（`HELD_BACK`）

| 操作 | 出さない訳 |
|---|---|
| `undo` `redo` | 人の履歴を辿る 外の AI の編集だけでなく本人とアプリの中の AI の編集も戻す 本人が画面で戻す |
| `cancel_export` | 本人が始めた書き出しを止める 作品は変えず取り消しでも戻らない |
| `cut_clips` `paste_clips` | 人と分け合うコピーの置き場を書き換える・読む（`copy_clips` を出さないのと同じ） |
| `transcribe` `separate_speakers` | 裏で始め、字幕と話者は呼び出しの後に入る 許した呼び出しの外で作品が変わり、出し所も付かない |
| `reframe` `normalize_loudness` | 解析を待つ（`Pending`） 外の AI が時間切れで諦めた後に作品が変わる |

- 印で外れる物 取り消せない操作（保存・書き出し・開く・新規・ナレーションなど お金のかかる送信を含む）・
  質問（`ask_user`）・動かす前に問う `ungroup_clips`（問いはアプリの中の会話の欄にしか出ない）・計画
  （`set_plan` などは区分が読み取りで `QUIET_READS` に無い）
- 編集の後に置いた物を選ぶ・開いたシーンを替える（`add_scene` の `open`）は画面の操作と同じなので、本人が許した
  編集の一部として出す 読み取りの道具が黙って選択を変えるのとは違う

1 回の呼び出しの流れ

1. `--mcp` の子は `initialize` の `clientInfo`（名前と版）と自分のプロセスの番号を、道具の呼び出しごとに
   `client` としてアプリへ渡す アプリは名乗りの制御の文字と括弧を落として使う（相手が好きに書けるので、
   窓と取り消しの名前の出し所を偽れないように 見せる所では必ず「外の AI」と添える）
2. パイプの受け口は、1 通を読んだ後に 1 バイトの読みを出して相手が切れるのを見張る（`pipe.connection_closed`）
   受け口を止めた（設定を切った・アプリを閉じる）ときも切れたと見る
3. 待つ長さは 1 回の呼び出しで 1 つ（設定「外の AI の頼みを待つ長さ」 `Preferences.ai_external_wait_seconds`
   既定 45 秒） 送ってよいかの窓・許可の窓・アプリの中の AI の作業の終わりを待つ分を合わせてこの長さに収める
   窓ごとに伸ばすと、2 つの窓で外の AI の時間切れを越える
4. 編集なら、アプリの中の AI が指示に応えている間は待つ（`remote.EditOrder` 見張りの時計が当てる 断ると外の AI が
   何度も頼み直す） 待ち切れなければ作品を変えずに断る 読み取りは待たない
5. 送る前の同意（#342）は 1 段目と同じ 窓の文は外の AI 向けに書き分ける（下）
6. 許可は設定「外の AI の変更を自動で承認する」（`Preferences.ai_external_auto_approve` 既定は切）が入なら省く
   アプリの中の AI の〔変更を自動で承認〕とは別の値 「以降は確認しない」「この指示の間は許可」は無い
7. 動かす直前に画面のスレッドで確かめる 相手が切れていない・受けた時と同じ作品（`Document.generation`）・
   段を開いていない（アプリの中の AI の指示かドラッグの途中なら断る その段に混ざるため）・渡された場所が範囲の中
8. 1 つの段に包み（印は `Author.EXTERNAL` 編集画面の口が開く AI の段も `Document.labelled` の `by` で同じ印に
   そろえる）、道具が付けた名前の頭に出し所を付けて積む（`Document.rename_checkpoint`
   「〔外の AI codex-mcp-client〕テキストを追加: …」） 取り消し 1 回で戻る 「動き: 対象」の形は崩さない
   アプリの中の AI の `undo` `redo` は、人の段と同じく外の AI の段の手前で止め、その訳を返す（飛ばして奥を戻すと
   履歴は 1 本なので外の編集も消える） 引き継ぎ（#346）も「外の AI の変更」と書き分ける 履歴は作品のファイルに
   書かないので、印を足しても保存の形式は変わらず、古い版で開いても壊れない
   （履歴を送るときに「: 」の後を伏せるため） 段の中で断ったら、本人の〔元に戻す〕と同じ口で戻してから断る
   （文書だけ戻すと画面が前の形のまま残る）

外の AI の時間切れ（#559 から受け持った 1 つ目）

- 決めたこと 待ちを外の AI の時間切れより短くする MCP の進み具合の知らせ（`notifications/progress`）で待たせる
  形は取らない 知らせで待ちを伸ばすかは受け手しだいで（仕様は「してよい」）、Codex が伸ばすかを確かめられないため
- 既定の 45 秒は Codex の道具の待ち（既定約 60 秒）に収まる 長くしたい人は設定で 90 秒〜10 分を選び、外の AI の
  側の待ちも伸ばす（Codex なら `config.toml` の `tool_timeout_sec`） 設定のツールチップにも書いた
- 時間切れ・切れた・断ったときは作品を変えない 窓は残りの秒を出し、畳まれたら自分で閉じる（押しても届かない
  ボタンを残さない）
- 外の AI が先に諦めて `notifications/cancelled` を送ったら、子はその id のパイプの読みを止めて接続を閉じる
  （`pipe.Cancel` 子のパイプは重ねた入出力で開く） アプリはそれを相手が切れたと見て、送ってよいかの窓・許可の窓・
  アプリの中の AI の終わりを待つ所を畳み、作品を変えずに終える 窓は自分で閉じる 取り消した要求には答えない
  設定で外の AI より長く待つようにしても、諦めた後に許した編集は入らない 標準入力の終わりでは取り消さない
  （要求を流し込んで閉じる使い方がある 外の AI が終われば子も終わり、パイプが閉じる）
  呼び出しのスレッドが合図を作る前に届いた取り消しも覚えておき、作る所で立てる（`PipeBackend._early`）
  読む側は呼び出しを走らせてすぐ次の行を読むので、この順は実際に起きる（PR #566 の Codex の指摘）
- 締め切りの後に押された許しと送ると答えた物は、待っている側が畳む前でも通さない（`Approval.allow`
  `SendRequest.reply` と窓の押した所の両方で見る） 相手が切れた後に押された物も同じく通さない（`gone`）
  窓が締め切りを先に見て閉じるときは、時間切れの訳を付けてから閉じる（本人が閉じたと残さない）
- アプリの中の AI を待ち終えた所の作品と履歴を覚え、動かす直前に比べる 許可を待つ間に別の編集や取り消しが
  入っていれば断る 差し替えの回数（`generation`）は段を積んでも変わらないので、それだけでは見分けられない
- 切れたかを見張る合図を作れない頼みは、答えを作る前に断る 見張れないまま答えると、切れても気付けない
- 画面のスレッドが動かし始めた仕事も、待つのは 1 回分の上限まで 待ち切れなければ、作品が変わりうると書いて返す
- アプリの中の AI が応えているかは、指示を受け付けた所と見張りの時計の頭で当てる 時計の終わりで当てると、
  受け付けた直後の外の編集が待たずに動く

窓の文面（#559 から受け持った 2 つ目）

- 許可は AI のパネルの箱ではなく別の窓（`ui/chat/external_approval.py` モーダル） パネルを畳んだ人にも見える
  頭に「外の AI（名乗り 版 プロセス 番号）が、作品を変えようとしています」と、アプリの中の Claude ではないこと、
  〔元に戻す〕で戻せることを書く 作品の名前と引数も出す 既定のボタンは「許可しない」
- 窓に出す引数の値は、改行と制御の文字（向きを変える文字も）を `\n` `‮` の形にする（`remote.visible_text`）
  外の AI が値に改行を入れて偽の行を作れないように 許可の窓と送ってよいかの窓の欄は平文（`PlainText`）で出す
  名乗りや値のタグを Qt が HTML として読むと、見た目で文面を偽れる
- アプリを最小化しても窓は閉じず、頼みも断らない 外の AI の画面や資料を見るために最小化することが多く、
  そのたびに断ると頼み直しを強いる 待ちは締め切りで必ず終わる
- 送ってよいかの窓（`SendRequest.source`）は、問いを「外の AI（…）へ、次の物を送ってよいですか？」にし、送り先は
  アプリの中の Claude ではなく本人が繋いだ外の AI とその会社で、扱いはその会社の規約によると書く
  アプリの中の AI の文面（Anthropic）は変えない

範囲の外の場所

- 場所を受け取る引数（`remote.PATH_ARGUMENTS` `import_media` の `paths`・`relink_media` と `import_objects` の
  `path`）は、動かす前に `remote.outside_reason` で見る 使えるのは作品のフォルダ（保存した .sme の隣）と、
  エクスプローラーに登録したフォルダのうち AI に使わせる分類の物（#520）だけ リンクと `..` を解いてから比べ、
  ドライブの後ろの `:`（代わりの流れ）は断る 外の AI が選べる場所をアプリが代わりに開くと、外の AI が自分では
  読めない（本人が絞った）ファイルをアプリを通して読める 動かしてから断ると、開いた後で、無いかどうかも答える
- 登録フォルダは入れ子にできるので、いちばん深い登録の分類で決める（AI に使わせる分類のフォルダの中に、使わせない
  分類で登録したフォルダがあれば、その中は使わせない 印で選ぶ道 `find_for_ai` と同じ決まり） 作品のフォルダは
  登録に関わらず使える
- 相対の場所は断り、確かめて解いた絶対の場所を道具へ渡す（`remote.checked_place`） 道具は渡された文字を
  アプリのカレントディレクトリから開くので、作品のフォルダから解いて確かめても、開くのは範囲の外のファイルに
  なりうる（PR #566 の Codex の指摘） 作品が新しく指すファイルの相対の場所も同じく断る
- 中に別のファイルの場所を持つ物（AviUtl のオブジェクト `import_objects`）は、中の素材の場所も読む前に範囲で見る
  （`remote._check_inner_places`） 外なら在るかも調べずに操作ごと断る 道具が中の場所を自分の順（作業中の
  フォルダ・名前だけ）で解いて開く道もあるので、外の編集の道具には素材を開く口（`probe`）を見張るホスト
  （`remote._GuardedHost`）を渡し、開く直前に開く場所そのもので見る 外なら素材を 1 つ落として続けずに操作ごと
  断る（落として続けると、外の AI は範囲の外の場所を何度でも試せる） テンプレート（`.ymmt`）は棚から id で
  選ぶので、外の AI が場所を渡す道は無い
- 作品が新しく指すファイルは、当てる前に見る 見張るホストの `apply_commands` が、道具の命令を試しに当てた作品で
  範囲を確かめ、外なら編集画面の口へ渡さない 当ててから見るのでは遅い 編集画面は当てた所で作品をプレビューの
  先読みへ渡し、先読みがエフェクトの画像の欄（画像合成の `image_file` など）を読み始め、戻しても止められない
  （PR #566 の Codex の指摘） 動かした後の確かめは、口を通らない変更のための残りの守りとして残す
- 外からの `relink_media` は、残りの見つからない素材を自動で探さない（`search_others` を偽にする） 探す候補は
  付け替え先のフォルダから作った場所で、道具は開く口を通さずに直に開くので、範囲の外の候補を開く前に止められない
  残りは 1 つずつ場所を渡してもらえば、それぞれ範囲で確かめて付け替えられる
- 段の中で断って戻した手は捨てる（`Document.discarding`） やり直しに積むと、本人が Ctrl+Y を押すだけで断った
  編集が確かめを通らずに戻り、本人が前に戻した物のやり直しも消える
- 画面のスレッドへ積んだ仕事を待つ側が時間切れで断ったら、その仕事は後で拾われても動かない（`_Work.abandon`）
  動かすと、断ったと返した外の編集が後から作品に入る 画面がちょうど動かし始めていたら、終わりをもう 1 回分の
  上限まで待って結果を返す 待ち切れなければ、頼んだ操作は動き始めていて後で作品が変わるかもしれないと書いて返す
- アプリの中の AI を待つ所は、締め切りを手が空いたかより先に見て、空いた後にももう 1 度見る 締め切りの後に
  空いた頼みを通すと、自動で承認のときは窓も出ずに、外の AI が諦めた後に作品が変わる
- 待ち終えた所の開いているシーンも覚え、動かす直前に切り替わっていれば断る（許した所と別のシーンへ入らない）
  場所の確かめの後、道具を動かす直前にも切れたかを見る 見張りが読みを出し終えてから答えを作る（送ってすぐ
  切った相手を拾う前に、自動で承認の編集が動かないように）
- 動かした後に、作品が新しく指すファイル（素材と、エフェクトの画像などの欄 `package.plan.file_paths`）も同じ
  範囲で見る 引数を見るだけでは、値の欄（`set_param` の `value` など）から入る場所をすり抜ける 本人が保存した棚から
  置く物（`remote.SHELF_EDITS`）は見ない 棚の物は本人が入れた物で、外の AI が選んだ場所ではない

### 外の AI の接続の許しと、繋がっている間の表示（#561）

#504 の 3 段目 作りは `ai/remote_clients.py` の `ClientBook`（Qt を読まない帳面） 設定は
`Preferences.ai_external_clients`（「次からも」と許した名乗りと初めて繋いだ時刻の組）

接続の見分け方

- パイプの 1 通は 1 往復で閉じるので、それだけでは外の AI が居るのか分からない `--mcp` の子は `initialize` で
  `hello`（名乗りと子のプロセスの番号）を送り、アプリから札（`session` 16 バイトの乱数）を受け取る 子はその札で
  1 本のパイプ（`attach`）を開けたままにし、道具を呼ぶたびに札を渡す アプリは `attach` が閉じたら接続が終わったと見る
- アプリが `attach` に答える（返す）のは、許しを取り消した・設定を切った・アプリを閉じたとき 子は札を捨て、次の
  道具の呼び出しで名乗り直して 1 度だけ呼び直す（断りの種類 `session`） 子は終わらない 外の AI を起動し直さずに、
  アプリを開き直せば続けられる（#559 の約束のまま）
- 札の無い・知らない札の道具の呼び出しは断る 一覧（`tools/list`）は札が無くても返す 道具の名前と説明だけで、
  外の AI は起動の頭で読む
- 接続は 8 つまで（`MAX_SESSIONS`） 開けたままの 1 本がパイプの受け口を埋めないよう、受け口の数（`pipe.MAX_CLIENTS`）は
  16 にした `attach` が来ないまま 60 秒残った接続は捨てる

許しを尋ねる時（決めたこと）

- `initialize` ではなく、その接続が初めて道具を呼んだときに尋ねる Codex の起動の待ち（`startup_timeout_sec`）は既定
  10 秒で、窓に答える前に切れる 道具の待ち（既定 60 秒）なら答えられる 尋ねる窓で待った分は、送ってよいかと許可の窓
  を待つ分と同じ 1 つの長さ（「外の AI の頼みを待つ長さ」）に数える（`Caller.started`）
- 許し方は「この接続の間だけ」と「次からも」の 2 つ（Issue の決めること） 断ったらその接続からはもう尋ねない（窓が
  出続けないように） 窓を閉じた・時間切れは断ったのと分け、次の呼び出しでもう 1 度尋ねる
- 「次からも」は名乗りで覚える 名乗りは相手が好きに書けるので確かな見分けにならない 窓（`IDENTITY_NOTE`）・設定画面の
  一覧のツールチップ・状態の表示のツールチップ・手順書に書いた 覚えるのは本人が窓で答えたときだけ
- 取り消し（設定画面の一覧で〔取り消す〕→ OK）は、その名乗りで繋がっている接続も切る（「この接続の間だけ」の物も
  名乗りでしか見分けられないので切る） 次の接続はもう 1 度尋ねる 断る一覧は持たない（断ったら次は尋ねるだけ）
- 切った接続の、通した後に動いている呼び出しも止める（PR #568 の Codex P1 と CodeRabbit の指摘） `admit` が通した
  呼び出しの「相手が切れた」合図（`Caller.gone`）を帳面が覚え（`Session.calls`）、接続を切ったらそれも立てる
  ブリッジはその合図で、アプリの中の AI を待つ所・許可の窓・動かす直前のどれでも作品を変えずに断る 読み終えた
  後に切ったときも、受け口は作品の中身を返さない（`CUT_REFUSAL`） 答えを作った後・送る前に切ったときは、
  パイプの受け口が書き込みを始める直前（符号化の後）にもう 1 度この合図を見て、中身の代わりに断り（`closed`）を
  送る 書いている途中で切ったら残りを書かない 書き始めた分は戻せないので、残る窓は最初の書き込みの間だけ
  （`Session.calls` は弱い参照で、答えを送り終えて合図を手放すまで残る PR #568 の 2 回目と 3 回目の指摘）
  ほかの接続の呼び出しは止めない
- `--mcp` の子の名乗り直しは 1 つずつ（`PipeBackend._reconnect`） 並べて呼んだ道具が古い札で断られたら、
  先に名乗り直した札を分け合う それぞれ名乗り直すと、後の名乗り直しが先の 1 本を閉じ、先の呼び出しまで切る
- 答えた直後に切られた接続の許しは覚えない 並べて呼んだ呼び出しは 1 つの問いの答えを分け合い、問いを
  作り直さない 覚える名乗りは設定が読む数（`EXTERNAL_CLIENTS_LIMIT` 64）まで 越えた「次からも」は
  この接続の間だけ許して知らせる
- 設定の窓の OK は、窓を開いた時の一覧から〔取り消す〕で外した名乗りだけを、OK の時の設定から外す
  （`PreferencesDialog.kept_external_clients`） 窓を開いている間に「次からも」と許した名乗りを消さない
- 設定「外の AI からの接続を受け付ける」を切ると、受け口を閉じ（開けたままの 1 本も切れる）、帳面の接続と待っている
  問いを畳む

状態の表示は `ChatPanel.external_indicator`（主の窓のステータスバーの右 パネルを畳んでいても見える）
「外の AI と接続中（名乗り）」 3 つ目からは「ほか N つ」 ツールチップに名乗り・版・プロセスの番号・繋いだ時刻・許し方

MCP の道具の印（`remote.tool_annotations`）

- 読み取りは `readOnlyHint` 真・`destructiveHint` 偽・`idempotentHint` 真 編集は `readOnlyHint` 偽 どれも
  `openWorldHint` 偽（触るのは起動中のアプリの作品だけ）
- `destructiveHint` は、足すだけの編集（`remote.ADDITIVE_EDITS` 道具の説明を 1 つずつ読んで決めた）だけ偽
  `add_keyframe` は同じフレームの点を打ち直すと前の点を置き換えるので入れない（PR #568） ほかは
  取り消せても前からある物を動かす・消す・書き換えるので真 `idempotentHint` は値を決める編集
  （`remote.IDEMPOTENT_EDITS`）だけ真
- Codex 0.162.0 の `codex exec`（承認の方式 never）で確かめた（2026-11-30） 読み取りと `add_text` は Codex の側で
  確かめずに通り、`delete_clip` は「MCP tool call requires approval, but approval policy is never」で断られた
  `default_tools_approval_mode = "approve"` を足すと `delete_clip` も通った アプリの許可の窓は Codex の設定と関係なく出る
  （このときは試すために「外の AI の変更を自動で承認する」を入れた） 手順書には、省いてもアプリの窓が守ることを書いた上で
  省く書き方を載せ、設定画面の文には注釈の行として添える（既定では省かない）

設定の文（`external/setup_text.py`）

- 起動のコマンドは `mcp_command()` 配る版は `[Sashimono.exe, --mcp]` 開発の環境は `[python, -m, sashimono, --mcp]`
- Claude Code は `claude mcp add --scope user sashimono '--' '<exe>' --mcp`（PowerShell に貼る形） `--` を包むのは、
  npm で入れた Claude Code の入口が PowerShell の台本（`claude.ps1`）で、PowerShell は台本へ渡す素の `--` を
  落とすため 場所は単一引用符で包み、中の `'` は 2 つ重ねる 二重引用符だと `$` で始まる所が展開され、包まないと
  `;` で文が切れる（PR #568 の指摘 PowerShell 5.1 で exe と台本の両方へそのまま届くことを確かめた）
  中の ‘ ’ ‚ ‛ も PowerShell は単一引用符と読むので重ねる 重ねる書き方は PowerShell だけの物で、
  コマンドプロンプトと Git Bash では違う文字が届くので、案内は PowerShell に限る（PR #568 の 2 回目の指摘）
- Codex は `[mcp_servers.sashimono]` の節 場所は TOML の文字どおりの形（`'…'`）で `\` を書き直さない
  `'` か TOML が許さない制御の文字（U+007F など）を含む場所だけ逃がした形（`"…"` `\u007F`）にする
  すでに節があるなら足さずに置き換えるよう、節の頭の注釈と設定画面と手順書に書いた（同じ節が 2 つあると
  TOML として読めない）
  `tool_timeout_sec` は待つ長さ + 15 秒（60 秒より短くしない）
- 実機の確かめでは、設定画面と同じ関数で作った節を TOML として読み、`codex exec -c` の上書きにして渡した
  （本人の `config.toml` は書き換えない） PowerShell 5.1 は台本へ渡す引数の中の二重引用符も落とすので、`-c` の値も
  文字どおりの形で渡す worktree から試したので、子の `PYTHONPATH` だけ足した（本人の環境では要らない）

### HTTP の API と TypeScript の SDK（#507）

AI 以外のプログラムから同じ PC の中で操作できるよう、FastAPI で HTTP の受け口を作った（本人の決定 2026-11-30）
使い方は `docs/http-api.md` SDK は `sdk/typescript/`

| 層 | 置き場 | すること |
|---|---|---|
| 呼び出しとジョブの帳面 | `http_api/service.py`（FastAPI を読まない） | `remote.call_as` で契約の名前のまま呼ぶ ジョブの番号・様子・取り消し・上限 |
| 受け口 | `http_api/app.py`（FastAPI） | 守り・本文を読む・`Reply` を状態の番号へ直す 編集の処理は書かない |
| 開け閉め | `http_api/server.py` | uvicorn を UI スレッドと別のスレッドで動かす ポートを先に結んでから渡す |
| 画面 | `ui/chat/panel.py` | 設定で開け閉めする ブリッジは HTTP 用に分けた `ExternalBridge`（`_http_bridge`） |

- 出す操作・取り消し・送る前の同意・待つ長さは、名前付きパイプの外の AI と同じ（`remote.EXPOSED` と
  `ExternalBridge` の作り） ブリッジの物は分ける（`_http_bridge`） 同じ物だと、外の AI の接続を切った
  ときの中断で HTTP の待っている呼び出しとジョブまで断られる 自動の承認も別の設定
  （`Preferences.http_api_auto_approve` 既定は切） 外の AI に任せた人が HTTP を入れただけで、合言葉を
  持つどのプログラムも窓無しで編集できるようにしない 許可と送ってよいかの窓は外の AI と同じ窓で出す
  受け付けている間は状態の表示に「HTTP の API 受付中」（`ChatPanel.http_indicator`） 出し所の名乗りは
  「HTTP <`X-Sashimono-Client` の値>」で、窓と取り消しの名前に「外の AI HTTP …」と出る 見出しは ASCII しか
  運べないので、SDK は名乗りを URL の形で逃がし、受け口が戻す
- 接続の許し（#561 の `ClientBook`）は通さない 合言葉を写して渡したことが許しに当たる 1 往復ごとに切れる
  HTTP には「繋がっている間」が無く、窓で尋ねる区切りが無い
- 守りは要求ごとに、相手が 127.0.0.1 か → Host が `127.0.0.1:<ポート>` か `localhost:<ポート>` か → `Origin` と
  `Sec-Fetch-Site` が無いか、の順 ここまでで外れたら本文を読まずに断る その後の合言葉の確かめは示し方で順が違う
  - `Authorization: Bearer`（`X-Sashimono-Nonce` が無い要求） 合言葉を `hmac.compare_digest` で比べ、
    違えば本文を読まずに断る
  - 署名（`X-Sashimono-Nonce` がある要求） 署名は本文のハッシュを含むので、本文を読まないと比べられない
    本文を読む前に断るのは、乱数と署名の見出しが 1 つずつでない・乱数が出していない物か古い物、のとき
    （乱数は読む前に消す） それを通った物だけ本文を上限と締め切りの中で読み、署名を比べて違えば断る
    署名はバイトのまま比べる（ASCII でない値で `compare_digest` が型の誤りを投げ、500 にならないように）
  本文は `application/json` だけ（ブラウザのフォームが送れる種類を読まない） 大きさは 4 MiB まで、30 秒で
  届き終わらなければ 408 入れ子が深すぎて読めない本文（`RecursionError`）と、桁の多すぎる整数
  （Python が整数へ直す桁の上限 `ValueError`）は 422
  問いの部分の誤り（`client_nonce` の欠け）も FastAPI の既定の形（`detail`）にせず `ErrorBody` の 422 で返す
- 合言葉の示し方は署名（`http_api/signing.py` SDK はこちら）と `Authorization: Bearer`（手で打つ道具のため）
  乱数は呼ぶ側の乱数を付けて頼み（`/v1/nonce?client_nonce=` 合言葉を求めない 1〜3 の守りは通す 60 秒
  4096 個まで）、受け口は呼ぶ側の乱数・受け口の乱数・`Host` を合言葉で HMAC した証し（`signing.nonce_proof`）を
  付けて返す SDK は証しが合ってから本文を送る（形の合う乱数を返すだけの偽の受け口へ引数を渡さない PR #581 の
  3 回目の指摘） 署名は、受け口が出した使い捨ての乱数と、
  メソッド・繋ぐ先（`Host`）・道・本文の SHA-256 を合言葉で HMAC-SHA256 した値を `X-Sashimono-Nonce`
  `X-Sashimono-Signature` で送る 受け口は乱数を消してから本文を読み（本文の上限と締め切りは同じ）、受けた
  `Host`（自分のポートと照らして通した物）で署名を比べ、読んだ本文を中へ渡し直す 答えにも乱数・状態の番号・
  本文の SHA-256 の署名（`X-Sashimono-Response-Signature`）を付け、SDK は合ってから使う 合言葉は線に乗らない
  初めは「相手を確かめてから合言葉を送る」形にしたが、確かめてから送るまでの間に入れ替わると渡る（PR #581 の
  CodeRabbit の指摘）ので、署名に替えた 繋ぐ先を入れたのは、アプリが同じ合言葉で別のポートへ移った後に、
  前のポートを取った物が本物の乱数で中継する手口を断るため（同じ指摘の 2 回目） 答えの署名は、偽の受け口の
  答えを使わないため Bearer の危うさも手順書に書いた
  残る隙間は、証しを確かめてから本文を送るまでのごく短い間にアプリが閉じてポートが替わった場合で、その 1 回の
  本文は見えうる（答えは署名で使わない） TLS（公開鍵の固定）は入れない 自己署名の証明書の作りと固定・
  配る zip・PowerShell の例が重くなる割に、相手は同じ PC で先にポートを取った物に限られる（親の決定 手順書に書いた）
- 切れた知らせと編集の始まりは競う 知らせが先に処理されれば断り、編集が先に始まれば 1 つの段に
  〔外の AI HTTP …〕の名前で入り取り消し 1 回で戻る（両方の道を `tests/http_api/test_server.py` が見る）
  相手はいつでも切れるので、後の道は無くせない
- 同時に受ける数は 32（`limit_concurrency` 越えた分は 503） 要求の見出しを 10 秒で送り終えない接続は切る
  （`server._guarded_protocol` uvicorn は見出しを期限なく待つ） 時計は要求ごとに、繋いだときと前の答えを
  返し終えたときに掛け、見出しが揃ったら外す 繋いだときだけだと、1 つ目を通した接続で 2 つ目の見出しを
  途中で止めた相手を切れない（uvicorn の keep-alive の時計は次のバイトが届いた所で外れる PR #581 の指摘）
  SDK は 503 を JSON として読む前に見分け、`http` の `busy`（待てば通る）として返す
- ポートは `socket` で 127.0.0.1 へ結んでから uvicorn へ渡す（`SO_EXCLUSIVEADDRUSE` を付ける） uvicorn に結ばせる
  と、塞がったポートで作業のスレッドの中で `sys.exit` して黙って終わり、ほかのプログラムが同じポートへ重ねて結べる
  渡した後も uvicorn が起動の途中で落ちることはある（`should_exit` は偽のままスレッドだけ終わる） 作業の
  スレッドは終わり方によらずソケットを閉じ（`server._serve`）、終わったスレッドは開いていると見ない
  （`HttpAccess._live`） 見ないと、同じ設定を当て直しても見張りの時計が回っても開き直さない
- 閉じるとき（設定を切る・合言葉かポートを変える・アプリを閉じる）は、待っている呼び出しとジョブの切れた合図を
  先に立て、uvicorn には `should_exit` を立てるだけで終わりを UI スレッドで待たない 待つと、ブリッジの仕事を
  拾う者がいなくなり、待っている呼び出しが待つ長さいっぱいまで止まる ブリッジの `call` は画面の順番を待つ間も
  0.2 秒ごとに切れた合図を見て断るので、uvicorn は 2 秒（`CLOSE_GRACE_SECONDS`）待つ間にその断り（409）を
  返し終える 素の誤り（500）にしない 閉じ終えていない間に開き直す頼みは `waiting_to_open` で覚え、見張りの
  時計が 1 秒おきに開き直す（`RemoteAccess` と同じ） 閉じ終えていないだけなら訳は出さない（合言葉の作り直しの
  たびに「開けませんでした」と出さない） 開けなかった訳は変わったときだけ出す
- その場で待つ呼び出しは、作業のスレッドで動かしながら相手が切れた知らせ（`http.disconnect`）を待ち受け、
  届いたその場で切れた合図を立てる（間を置いて調べると、その間に UI スレッドが編集を始めうる PR #581）
  待つ長さ + 15 秒を過ぎたら 504 を返し、合図も立てる（UI スレッドが詰まったときだけ当たる）
- ジョブは 1 つずつスレッドを持つ 走っているのは 8 つまで（越えたら 429） 終えた物は 10 分か 64 個まで残す
  番号は推し量れない乱数 取り消しは切れた合図を立てるだけで、動き始めた編集は止めない 終わりの様子で
  間に合ったか（`cancelled`）間に合わなかったか（`succeeded`）を返す
- FastAPI・uvicorn は受け口を開くときに初めて読む 切（既定）の人の起動を重くしない
- 結果は `json_text` で書く（読めないバイトを持つ文字を逃がす） 素の JSON の返し方は効果の値で落ちる
- 説明の画面（`/docs`）は出さない CDN から台本を読むので、手元で閉じた受け口にならない

仕様書と型

- 仕様書は FastAPI が作る物が正（`app.openapi_document`） 操作の本文の仕様は契約のスキーマの写しをそのまま
  入れる（上の #503 の節） 契約の版は `service.API_VERSION`（`info.version`） 足すだけなら後ろ、名前を変える・
  欄を消す・意味を変えるなら頭の数を上げる SDK は頭の数が違うアプリを呼ぶ前に断る（`checkVersion`）
- SDK の `call` は、アプリの待つ長さ（`/v1/info` の `wait_seconds` + `grace_seconds`）に 10 秒足して待つ
  既定の短い長さで切ると、待つ長さを延ばした人が許可の窓に答えている最中に切れ、窓が畳まれる
- SDK の中の import は `.ts` の名前で書き、`rewriteRelativeImportExtensions` で組むときに `.js` へ直す
  `.js` の名前だと、Node.js がそのまま動かす見本（`node examples/add-caption.ts`）が `ERR_MODULE_NOT_FOUND` で落ちる
- 写しは `sdk/typescript/openapi.json`（`tools\http_api_openapi.py` が書く `--check` で見るだけ） 型は
  `npm run generate`（openapi-typescript）で `src/schema.ts` へ作る 写しが古いと `tests/http_api/test_openapi.py`
  が、型が古いと Vitest の契約試験が、起動した受け口と写しが違うと往復の試験が落ちる
- openapi-typescript は TypeScript の JS の口を使うので、TypeScript は 5 系に留める（7 系は口が無い）

試すこと

- Python は `tests/http_api/` 守り（合言葉が無い・違う・127.0.0.1 以外・Host・Origin）・切のときポートが開いて
  いない・塞がったポート・合言葉の作り直し・状態の番号・本物のブリッジを通した許可と断りとジョブの取り消し
- TypeScript は `sdk/typescript` で `npm run typecheck` と `npm test`（Vitest） 往復の試験は
  `tools/http_api_fixture.py`（画面を出さない作品と本物の `ExternalBridge` 自動で承認）を子として起こして叩く
  CI は 3.14 の列で、依存を配る版で入れた Python を `SASHIMONO_PYTHON` で渡す

配る zip

- FastAPI・uvicorn・pydantic とその下の部品は zip に入る 後から入れる AI 連携（mcp）も pydantic・starlette・
  uvicorn・anyio を使うので、`SHARED_WITH_ADD_ONS` で下の部品まで積む（本体が読む分だけだと、mcp が読む部品が
  欠ける） uvicorn は受け口の作りを文字の名前で読むので、これで辿れない分も積む
- anyio を丸ごと積むと pytest の差し込み（`anyio.pytest_plugin`）から pytest と pygments が、uvicorn からは
  python-dotenv が辿られて積まれ、一覧に無い包みとして組み立てが止まった（2026-12-04 手元の組み立て）
  `EXCLUDED_MODULES` で外した
- 増え方の見積もり（2026-12-04 手元の .venv の包みのフォルダを数えた）は展開して約 10 MB（多くは
  pydantic_core の拡張 5.5 MB）、zip で約 3 MB 使用許諾はどれも MIT・BSD・Apache で、ソースの
  添付（`collect_sources.py`）は要らない 一覧（`THIRD_PARTY_NOTICES.md`）に 15 の包みを足した

### AI の道具と操作の台帳

画面で人ができる操作は、AI アシスタントも全部できるようにする（#298） 抜けは場当たりで
埋めず、**操作の台帳**（`src/sashimono/ai/ledger.py` の `LEDGER`）から数えて埋める
台帳の 1 行は画面の操作 1 つ（メニューバー・右クリック・設定パネル・素材一覧・字幕パネル・
シーンの帯・再生の操作のボタン）で、次のどれかを書く

| 状態 | 書く物 |
|---|---|
| `same`（AI でできる） | 同じ結果になる道具の名前（`ai/operations.py` の `Operation.name`） |
| `partial`（一部だけできる） | 道具の名前と、足りない所 足す先の Issue |
| `missing`（まだできない） | 足す先の Issue（#298 の子 #319〜#352） |
| `read_only`（AI は読むだけ 決定） | アプリ自身の操作（設定・更新・画面配置・ショートカット・ヘルプ） 2026-10-14 に利用者が決めた（#350） 値を読む道具ができたらその名前 |
| `hidden`（出さない候補） | 出さない理由の案 上の決定に当たらず、利用者がまだ決めていない物 #350 で決める |

試験が 2 方向から見張る

- `tests/ui/test_operation_ledger.py` は本物の `MainWindow` を組み、メニューと右クリックと
  ボタンを取り出して台帳と突き合わせる 画面に操作を足して台帳に行が無いと落ち、台帳に
  あって画面から消えた行があっても落ちる 新しい場面でしか出ない項目を足したときは、
  その試験の `scan_screen` に場面を足す
- 場面でしか出ないボタン（AviUtl2 の組み方のテキストの〔組み方を「標準」にする〕など）を
  取り漏らさないよう、パネルのモジュールでボタンを作る所をソースから全部拾い、どれか 1 つの
  場面で出たかを確かめる 出なかった所があれば、その行の番号を出して落ちる 灰色の欄の
  切り替え（`Unlock`）は定義から全部引いて、台帳に行があるかを見る
- `tests/ai/test_operation_ledger.py` は道具の側から見る 台帳に書いた道具の名前が
  `ai/operations.py` に無いと落ち、`ai/operations.py` の道具が台帳のどの行にも
  `AI_ONLY`（画面のメニュー・ボタンに当たらない読み取りやドラッグの道具）にも無いと落ちる
- 行は上の区分（読むだけ・取り消せる・取り消せない）も持つ（`Entry.safety` 省くと
  `read_only` の行は読むだけ、ほかは取り消せる編集） 表示や再生位置だけを変える操作は
  読むだけ、保存・書き出し・ファイルを開く操作は取り消せないと行に書く 行の道具の
  `Operation.safety` が行の区分と違うと落ちる 取り消せない操作を取り消せる道具で受けると、
  「変更を自動で承認」で確かめが省かれるため 読むだけの行は `get_app_settings` で読む
- 行の道具が外へ送る物（`Operation.sends` #342）も見る 読むだけと決めたアプリ自身の操作を
  受ける道具は、アプリの設定を送ると書き、作品の絵と文は送らない 台帳と `AI_ONLY` に出る
  道具はどれも送る物を書く（`tests/ai/test_operation_ledger.py`）

- 読むだけの行（`read_only`）は、人が画面で見る値が `get_app_settings` の結果のどこにあるかを
  `Entry.reads`（`preferences.timeline_snap` のように点でつなぐ）に書く 書かないと
  `tests/ai/test_operation_ledger.py` が落ち、書いた在りかが本物の窓の設定の写しに無いと
  `tests/ui/test_screen_reading.py` が落ちる 設定の名前を変えたら行も直す

**道具を足す PR は、台帳にも行を足す** 道具が当たる画面の操作の行を `missing` から
`same` か `partial` へ書き換え、当たる操作が無ければ `AI_ONLY` に訳を書く 1 行 1 操作なので、
並行して道具を足す PR どうしがぶつかるのは、同じ操作の行を書き換えたときだけ
数は `ledger.counts()` で出せる

### 画面と同じ道具（#349）

台帳の「まだできない」「一部だけできる」の #349 の行（着手のとき 56）を、本格的な編集に要る物から
全部埋めた どれも画面の同じ操作と同じ命令を通る

- コピー・切り取り・貼り付け（`copy_clips` `cut_clips` `paste_clips`）の置き場は、人の Ctrl+C・Ctrl+X と
  同じタイムラインの 1 つ（`EditorHost.clipboard` `set_clipboard`） AI だけの置き場を持つと、人のコピーを
  AI が貼れず、AI の切り取りを人が貼り戻せない 間に人がコピーすると中身が変わるので、貼った道具は貼った
  クリップを返す 写しと貼りを 1 回で済ます `duplicate_clips` も残す コピーは作品を変えないので読むだけ
  挿入貼り付けの押し出し方は本人の設定（`Preferences.insert_paste`）を `insert_paste_all_tracks` で読む
- 消す道具は画面と同じ所で断る 中身のあるトラック（`remove_track`）・どこかに置いたシーン
  （`remove_scene` 確かめは作品全体で行う 開いている別のシーンの中で確かめるとメインに置いた物を
  数え落とす）・使っている素材（`remove_media` 断る文に素材の名前を書かない）
- 場面切り替えの後の場面のエフェクトは `after` で指す（`add_effect` `set_param` `add_keyframe` と
  エフェクトの外し・並べ替え・入り切り） 場面切り替え以外で受けると断る `list_clips` は場面切り替えに
  だけ `after_effects` を出す
- キーフレームの位置はクリップの頭から数える 位置を省いたときは再生ヘッドからクリップの頭を引く
  （前の `add_keyframe` はタイムラインのフレームのまま渡していて、頭が 0 でないクリップで別の所に付いた）
  打つ `add_keyframe` だけは、再生ヘッドがクリップの外なら近い端へ寄せる（#352） 消す・固める道具は
  寄せない 外を指したのに端のキーを消さないため
- 字幕の分割の時刻は、字幕パネルと同じ `core/projection.py` の `source_seconds_at` で決める
- 開く・新規（`open_project` `new_project`）は取り消せない操作で、毎回確かめる（2026-10-20 利用者の決定）
  保存していない変更があれば断り、`save_project` か人の窓を案内する（`UNSAVED_REFUSAL`） 開けるのは
  作品のフォルダと書き出しの窓で前に選んだフォルダの中の `.sme` だけ（`safety.openable_project`）
  画面の〔開く…〕〔新規〕と同じ差し替え（`MainWindow._adopt_opened` `_adopt_new`）を通し、別の窓で
  開いている作品は尋ねずに断る AI の指示の段は開いたまま差し替え（`Document.reset` の
  `within_checkpoint`）、その指示の残りの AI の編集は断る（`replaced_in_checkpoint`） 指示の取り消しの段が
  前の作品を指すため 人の編集は止めない
- AI が素材一覧から外した素材も、〔プールから外す〕と同じく解析とプロキシを捨てる（`_forget_media`）
- 置き方の方式の切り替え（`switch_layer_mode`）はメインとすべてのシーンに掛かるので、シーンを開いて
  いれば断る（開いたまま当てるとシーンの中へ包まれ、メインが前の方式に残る）
- 配置のテンプレート（`align_clip`）は画面と同じくプレビューが今のコマで描いた枠から命令を作る
  （`EditorHost.alignment_commands`） 標準の組み方（`use_standard_layout`）は設定パネルのボタンと同じ
  `effects/unlock.py` の `unlock_commands` で値を作る
- OS のクリップボードへ写す道具（`copy_snapshot` `copy_subtitle_text`）は読むだけ（2026-10-20 利用者の決定）
  作品は変えないが絵と文字がアプリの外へ出るので、送る物を映像の絵・字幕と文字と書き、送る前の同意
  （#342）に乗せる 描き方と写す口は画面の〔静止画をコピー〕〔文字をコピー〕と同じ
  （`MainWindow._copy_snapshot` `system_clipboard.copy_text`）

### 人が画面で見ている物を AI も読む（#352）

画面で人が見て分かることは、AI も道具で読めるようにする（読み取りの同等性） 変える道具の
同等性（#349）と対になる 読む道具はどれも読むだけ（`read_only`）で、確かめは出さない

| 人が見る物 | 読む道具 |
|---|---|
| タイムラインで選んだクリップ・再生ヘッド・素材一覧の選択・字幕パネルの素材と選んだ行 | `get_selection` |
| 書き出し範囲（ワークエリア） | `get_project` の `work_area` |
| 見えている範囲・拡大の度合い・再生しているか・グラフエディタが出している値・書き出し（人の窓と AI の物）と仕上がりの検査の進み具合 | `get_screen` |
| 設定パネルの欄の値（触っていない欄は既定の値）・キーフレームと補間・グラフエディタの曲線 | `get_clip`（`samples` で点の間の形も引く） |
| 互換性レポート | `get_compat_report` |
| 設定の値・更新の様子・画面配置・ショートカット・ヘルプ | `get_app_settings` |
| トラックの音量と定位（波形の大きさに出る） | `list_tracks` |

- 表示の状態は `EditorHost.view_state`（`ViewState`）、互換性レポートは `EditorHost.compat_report`
  （`CompatReport`）で窓から受け取る どちらも読むだけの口で、表示を変える・記録を消す口は置かない
  `ViewState` は ID と数だけを持ち、名前と場所を持たせない（持たせると伏せる表を通す口が要る）
- 外へ送る物 `get_screen` は編集の構成だけ（書き出し先の場所は返さない 場所は `export_status`）
  `get_clip` はテキストの本文（字幕と文字）と、画像を読むエフェクトのファイルの場所（名前と場所）を
  返しうる 本文は値を変える道具と同じく、送らないと決めた人には断らずに伏せる（`hidden`）
  `get_compat_report` は本人のアプリの記録なのでアプリの設定と、置き場と失敗の文の場所（名前と場所）
- 欄の値は、結果を組む所で欄の型を見て伏せる（#391 の Codex の指摘） 文字列を表に集めて後から
  照らす伏せ方では、別の名前の文字の欄・1 文字の値・「模様.png」のような相対の名前が漏れた
  送らない設定なら、型の表で当たる欄の値をそのまま印（〔伏せ字〕〔ファイルの場所〕）へ置き換える
  長さや名前の形には頼らない 表は `ai/outbound.py` の `FIELD_SENDS` が 1 か所の決まりで、
  `tests/ai/test_screen_reading.py` も同じ表を持って、値の形（1 文字・空白・相対の名前・場所）ごとに
  伏せられること、許せばそのまま出ることを見る 型を足したら 3 か所をそろえる

  | 欄の型 | 送るのに要る許し |
  |---|---|
  | `TextSpec`（文字 名前は問わない） | 字幕と文字 |
  | `FileSpec`（ファイルとフォルダ） | 名前と場所 |
  | 定義の分からない種類の文字の値（読み込んでいないスクリプト・定義に無い欄） | 字幕と文字・名前と場所の両方 |
  | ほか（数・色・選択・書体など） | 要らない（編集の構成） |

  欄の型は表の決まりそのものなので、場所を持つ欄を `TextSpec` で定義すると場所が字幕と文字として
  送られる（音声波形の `audio_path` がそうだった） `tests/ai/test_screen_reading.py` が組み込みの
  全種類の欄を名前・表示名・既定値で見て、場所に見えるのに文字の欄の物があれば落ちる

  欄の型の無い文字も、結果を組む所で値ごと伏せる 互換性レポートの記録の文（未実装の記録・
  制御文字の行・失敗の文）は作品の中の名前や本人の文や場所を持ちうるので、定義の分からない欄と
  同じく両方を許したときだけ送り、種類と回数は残す ただし AviUtl の決まった名前（`obj.getpixeldata`
  `obj.zoom への代入` など）とちょうど一致する記録は、利用者の文字が入る余地が無いのでそのまま送る
  どの API が足りないかを AI が読めることが互換性レポートの役目のため 決まった名前の一覧は
  `compat/aviutl/report.py` の `AVIUTL_OBJ_NAMES` と `KNOWN_RECORDS` の 1 か所で、固定の文字だけを
  書く 記録を書く所（`note_missing`）は変えず、送るときに一覧と照らす `obj` が受ける名前が一覧から
  欠けると試験が落ちる 仕上がりの検査の字幕のはみ出しの行の文は
  字幕と文字 どちらの道具も字幕と文字を `hidden` で宣言し、送らない人にも断らない
  表で伏せる補い（`hide_text`）は、操作の名前でない結果には表の照らしだけを当てる（「: 」の後や
  括弧の中を伏せると、検査の説明や API の名前まで読めなくなる）

  道具はブリッジが立てた今の許し（`outbound.sending`）を `masked_value` で引く 編集画面の中から
  直に呼んだときは外へ出ないので全部を載せる 表の照らし（`text_secrets` `redact`）は型の無い所
  （字幕・エラーの文・操作の名前）の補いに残す
- `get_clip` の全体の読み方は、点が 8 より多い値は頭の点だけを載せて `keyframe_count` と
  `more_keyframes`（読み直す引数）を添え、縁取りの層は一覧だけを載せる 値 1 つは `name`、層は
  `stroke_id` を渡して読み、点と層のエフェクトは `offset` で区切る 頭に全部を載せると上限で切られ、
  切られた所を後から取る道が無かった 値 1 つの長い文字（本文・線の点）と並びは `value_offset` で
  区切る 場面切り替えの後の場面のエフェクトは行に `after` が付き、`set_param`・`add_keyframe` へ
  そのまま渡せる
- `get_clip` のキーフレームの `frame` はクリップの頭から数える `add_keyframe` の `frame` も同じで、
  省いたときは設定パネルの ◆ と同じく再生ヘッドの所（クリップの外なら近い端）
- 返事は上限（`MAX_RESULT_CHARS`）に収める エフェクトの一覧と互換性レポートの記録は `offset` と
  `limit` で区切り、収まらない前の欄は切って `truncated` を付ける（`_paged_after`）
- 表示を変える操作（拡大・縮小・グラフエディタを出す・値の線を出す）を AI に出すかは #298 の
  決めることのまま 台帳の行は「一部だけ」（読めるが変えられない）で #350 に残す

### コマンドと AI の道具の対応（#351）

台帳は画面の側から数える もう 1 つ、コマンド（`core` の `Command`）の側からも数える
道具をコマンドの一覧から自動で作ることはしない 道具には引数の説明・安全の段（`safety`）・
外へ送る物（`sends`）・確かめ（`consent`）が要り、どれもコマンドの形からは決まらないため
代わりに対応を試験で見張る

- AI の道具が 1 つも通さないコマンドは、`src/sashimono/ai/command_ledger.py` の
  `COMMANDS_WITHOUT_TOOLS` に理由を書く 人の操作だけ（`PERSON_ONLY` 足す先の Issue か
  足さない訳）か、画面も AI も使わない（`NEITHER`）か
- `tests/ai/test_command_coverage.py` が `core` の下のコマンドを全部集め、変える道具を全部
  動かして `Document.execute` に届いたコマンドを数える 道具も理由も無いコマンドがあると落ち、
  道具が通すのに理由が残っていても落ちる 名前を探すだけでは、手順の関数の中で作るコマンド
  （`place_media` `apply_preset` など）を取りこぼすので、動かして数える
- 動かす例は `tests/ai/test_outbound.py` の `WRITE_EXAMPLES` と、その例では断られる道具に
  通る引数を持たせた `test_command_coverage.py` の `EXAMPLES`
- **コマンドを足す PR は、道具を足すか理由を書く** 道具を足して前から理由のあったコマンドを
  通すようになったら、その行を消す

### AI の取り消しとやり直し（#333）

AI の 1 回の指示は、始めから終わりまで 1 つの段（`Document.begin_checkpoint`）を開いたまま進む
（`ui/chat/panel.py`） 閉じると「AI: 〜」の 1 段になり、人は Ctrl+Z 1 回で指示の前へ戻れる

- 段を開いている間の変更は、段の中の小さな段（コマンド 1 つ・道具 1 回のまとめ 1 つ）として
  `Document` が積む（`steps_in_checkpoint`） 段を開いている間の取り消しとやり直しはここから辿り、
  戻し切ったら段の外の 1 段（前の指示なら「AI: 〜」をまとめて）を戻して、段の始まりをそこへ動かす
  段の外の履歴を直に引き抜くと、閉じる所でその取り消しが「変えた」と数えられ、履歴から 1 段が消えていた
- 指示の最後に取り消した小さな段は、閉じた後の人の Ctrl+Y でやり直せる（段の外のやり直しへ移す）
  段の中で何か変えた後は、段の外の古いやり直しは当てない（当てると段の中の変更を飛ばして古い形へ跳ぶ）
  断られて元へ戻ったまとめ操作は「変えた」と数えない
- AI の `undo`・`redo` は人のメニューの〔元に戻す〕〔やり直す〕と同じ口（`EditorHost.undo` `redo`
  `MainWindow.undo` `redo`）を通る 文書を直に辿ると、タイムラインとメニューの名前が前の形のまま残る
- `undo` の `this_instruction` は今の指示で変えた小さな段を全部戻す 何も変えていなければ断る
  （前の指示を戻すつもりの頼みと取り違えない） `get_history` の `this_instruction` に今の指示の手が並ぶ
- 履歴は人と AI で 1 本 段ごとに誰が変えたか（`HistoryEntry.by` `Author.PERSON` / `Author.AI`）を持つ
  AI は人が手で変えた段を戻さない・やり直さない（2026-10-18 利用者の決定） 一番上が人の段なら
  `undo`（`this_instruction` も）と `redo` は断り、何段か頼まれたときは人の段の手前で止めて `stopped`
  に書く 人の Ctrl+Z / Ctrl+Y は今までどおり何でも戻せる `get_history` の `undo_by` `redo_by` で次の段が
  誰の物か読める
- AI の指示の途中に人が変えた物は、指示の「AI: 〜」の段に混ぜず人の段として分ける それまでの AI の
  変更を同じ名前の段として先に積み、人の段の後はまた同じ名前で始め直す（指示が 2 段に割れる 前後の形しか
  持たないので、人の変更を残して指示を戻すにはこう分けるしかない） 断られて何も変わらなかった人の操作では
  割らない
- 段は 1 人の変更だけを持つ 人の段の中で AI の印を書いた変更も同じく分ける まとめ（段の中の段）の中では
  まとめの印が勝つ 分けて段の外へ先に積んだ前半も、その指示の物として覚える（`undo_in_checkpoint`）
  `undo` の `this_instruction` は人の段の上にある前半まで戻し、人の段の下に残ったら `stopped` に書く
- 何も変えなかったコマンド（同じプロジェクトを返した）は段を積まない 積むと人の段に数えられ、AI の取り消しを止める
- 段の中の小さな段も履歴の上限（`history_limit`）まで 越えたら一番古い 2 手を 1 手にまとめる（捨てると
  戻し切った時に段の始まりへ届かない） 段の中で変えずに段の外を辿っただけなら、段の外のやり直しの残りは捨てない
- 印は `Document.execute` `checkpoint` `begin_checkpoint` の `by` で付ける 省くと開いている段の印を継ぐ
  （段の外なら人） 編集画面の人の操作は `Author.PERSON`、AI の道具（`apply_commands`）と AI パネルの
  指示の段は `Author.AI` を書く 書き忘れると、AI の指示の途中の人の変更が AI の段に混ざる
  `tests/ui/test_history_authors.py` がコアの外のソースを読み、`checkpoint` `begin_checkpoint` と、
  まとめの `with` の外の `execute` が `by` を書いているかを見張る（書き忘れると落ちる） アプリが
  自分で当てる変更（字幕起こしの結果など）は人の側に数える

### AI の長い作業の計画・進み具合・中断・再開（#340）

手順が 3 つ以上かかる頼みは、AI が始める前に目標と手順を書き（`set_plan`）、手順に取りかかる時と
終えた時に進み具合を書く（`update_plan_step` `running` `done` `skipped` `failed`） 中身は
`ai/plan.py` の `WorkPlan`、画面は AI のパネルの計画の欄（`ui/chat/plan_box.py`）

- 計画の道具は作品を変えない（`writes` を立てない 区分は読むだけ） 書くたびに許可の確かめが
  出ると、長い作業ほど人が席を外せない 取り消しの段も積まない
- 人の操作は 3 つ 〔区切りで止める〕は今の手順を終えた所で止める（次の `update_plan_step` で
  止めた印を返し、その後はブリッジが計画の道具のほかを、同意も許可も尋ねずに断る
  `EditorBridge.invoke` の頭） すぐ止めるのは今までどおり〔中断〕 〔続ける〕は止めた所から
  続きを頼む指示（`RESUME_PROMPT`）を入力欄と同じ道で送る（取り消しの段も 1 つ開く）
  〔×〕は計画を閉じる 〔続ける〕と〔×〕は AI が応えていない間だけ押せる
- 止まった訳（区切り・中断・使う量の上限 #344・Claude Code の上限・検査の直しの回数の上限 #339・
  接続の切れ・エラー・許されなかった操作・頼まれずに応え終えた）を計画に残し、`get_plan` で返す
  区切りと応え終えたのほかは手順の途中で止まったかもしれないので、続きの AI に作品を確かめてから
  続けさせる（指示の文 `PLAN_RULES`） 計画の欄は訳ごとに次にすることを添える（`plan_box.py` の
  `_STOPPED_HINTS` 訳を足したら添え書きも足す 無いと試験が落ちる） Claude Code の上限は設定の
  「AI の上限」では変わらないので、そこへ案内しない
  新しい指示（〔続ける〕も）を始めると止めは外れるが、止まった訳は前の訳として残し、その指示の間の
  `get_plan` は `previous_stop` で返す（続きの初めに何で止まったかを読んで確かめ方を決める
  Codex #392） 指示が終わると外す 直しの回数も指示ごとに数え直すので、〔続ける〕の指示では
  また上限まで直せる
- ブリッジが確かめる順は、区切りの止め → 量の上限 → 直しの回数の上限 → 送る前の同意 → 確かめの窓
  区切りで止めた人には、どの上限の断りよりも先に止めた訳を返す（広げても区切りで断るだけ）
  計画の道具は作品を変えないので、直しの回数の上限の後も通る（止まった手順の印を書き終えられる）
  直しの回数の上限で止まった計画の訳は、区切りまで来て止めた後でなければ「直しの回数の上限」にする
  「応え終えた」と残すと、設定で回数を増やせば続けられることが欄から読めない
- 計画は開いている作品に付けて、アプリを閉じるまで持つ 作品のファイルにも設定の置き場にも書かない
  別の作品を開くと閉じる（`Document.generation` 前の作品の計画を次の作品で続けると、別の作品の
  クリップを手順どおりに変えかねない） AI が指示の中で開く・新規（#349）で差し替えたときも
  同じく閉じる 道具はホストしか受け取らないので、文書から引く（`plan_for`）
  ホストに口を足さないのは、ホストの口がアプリの設定を変えないことを試験が見張っているため
- 計画を作った人の指示も持ち、`get_plan` で返す 会話を作り直した後（モデルを選び直した・置き方の
  方式や設定を変えた）でも、〔続ける〕で元の頼みから続けられる 〔続ける〕の指示は元の指示として覚えない
- 外へ送る物 書く道具は手順の文を返さないので指示と答え（`conversation`）だけ `get_plan` は AI が
  手順に書き写した素材の名前や字幕の文を返しうるので、名前と場所（断った人には伏せ字）と字幕と文字
  （尋ねずに伏せる 取り消しと同じ扱い 断ると、字幕を送らない人は続きを頼めない）も書く
  計画の目標・指示・手順・一言は AI が書く自由記述で、字幕から写したかを見分けられない 欄の型で
  伏せる仕組み（`FIELD_SENDS` #352）は効かず、字幕の切れ端を引用符なしで写すと表（行の全体）にも
  取り消しの名前の形（「」の中と「: 」の後）にも当たらない（Codex #392） なので字幕と文字を断った
  人には文を欄ごと送らず、決まった印（`PLAN_TEXT_HIDDEN`）にして、番号・進み具合・数・止まった訳
  （アプリが決めた値）だけを返す（`get_plan` は結果を組む所で `sendable_now` を見る） 許していた
  間に作った計画を、断る設定へ変えた後に読んでも同じ 名前と場所だけを断った人には文を返し、素材の
  名前と場所を表で伏せる 計画を書く道具（`set_plan` `update_plan_step`）は書いた文を返さず、
  断りの文にも引数の文を写さない 3 通りの選び方は `tests/ai/test_plan_tools.py` の表で見る
- 計画を区切りで止めた後も、計画の道具のほかに引き継ぎを読む道具（`get_handoff` #346）は通す
  （`WorkPlan.refusal`） 読むだけで作品を変えず、続きを頼む前に前の指示で何が残ったかを知るのに要る
  断ると、止めた後に AI が引き継ぎを確かめられず、済んだ手順と残りを言葉だけで伝えることになる
- 止まった訳は引き継ぎ（#346）と全部の道で一致させる 計画が自分で訳を決めない 区切りの行
  （`ChatPanel._finish_turn`）で引き継ぎの記録を締め（`_settle_record` 人の中断と、段を写して
  直しの回数の上限を読む）、その訳（`StopReason`）を計画へ渡し（`WorkPlan.end_turn(reason=…)`）、
  同じ記録から引き継ぎを作る 訳が重なったときの強さも引き継ぎの順（中断・上限・接続の切れ・
  エラー・許されなかった物）のまま 上限で止めた後も道具を呼び続けてアプリが会話を止めた
  （`_halted`）ときは中断と書かない
  上限の訳だけは次にすることが違うので、計画では使う量の上限・Claude Code の上限・直しの回数の
  上限の 3 つに分ける 直しの回数の上限で手順が残り、引き継ぎに訳が無い（直し切ったが手順が残った）
  ときは、引き継ぎにも上限の訳を書く 手順が残って止まったときは、引き継ぎの残りに「計画の手順が
  n 個残っています」を足す 引き継ぎの訳が無いときだけ、計画は区切りか応え終えたになり、引き継ぎは
  作らない（人が止めた所は計画の欄の〔続ける〕から続けられる） 訳ごとの一致は
  `tests/ui/test_ai_plan.py` の表で見る
- 設定 `Preferences.ai_plan_first`（`表示 → 設定…` の「長い作業は、AI が先に計画を示す」 既定は入）
  切ると計画の決まりと道具を会話に渡さない（質問の設定と同じく、変えたら次の指示から新しい会話）
  切っている間は計画が残っていても〔続ける〕を押せなくし、設定を戻す案内を欄に出す（`PLAN_OFF_TEXT`）
  計画の道具の無い会話へ「計画の続きから」と頼んでも、AI は計画を読めない（Codex #392）
- 上限 手順 1〜30 個・目標 200 字・手順 80 字・一言 120 字 越えたら切らずに断る（`ask_user` と同じ）
  `get_plan` が返す指示は 1000 字まで（30 手順と合わせて道具の返事 1 回に収まる）

### AI が途中で止まったときの引き継ぎ（#346）

AI の指示は例外・人の中断・上限・許されなかった操作・接続の切れのどれかで途中で止まる
どこで止まっても、何をやって・どこで止まったかの要約（`ai/handoff.py` の `Handoff`）を
AI のパネルの会話の欄に「引き継ぎ」として残し、欄の下に〔要約をコピー〕〔続きを頼む〕を出す

- 中身は AI の言葉に頼らない 変えた手は指示の段の中の小さな段（`Document.steps_in_checkpoint`）
  を段を閉じる前に写し、取り消しの段は指示の段の名前（「AI: 〜」）、止まった訳と許されなかった物は
  画面が見た出来事から組む AI の最後の言葉は `ai_words` に分けて置き、AI の言葉だと書く
- 集めるのは `TurnRecord`（パネルが 1 つの指示の間に書く） 止まる道を足すときは `StopReason` に
  足し、止めた所で `TurnRecord.stop` を呼ぶ 残った手順や人へ渡す問題は `TurnRecord.remain` で
  足す 要約の形を所ごとに作らない 区切りの行（`_finish_turn`）を通る道はどれも拾える
- 訳が重なったら強い順（中断・上限・接続の切れ・エラー・許されなかった物）で 1 つに決め、
  ほかの訳の文も止まった訳の文に並べる 許されなかった物は、ほかの訳のときも欄に残す
- 上限は Claude Code の上限（手数・費用）と、アプリの使う量の上限（#344 `UsageMeter.last_stop`）の
  両方 アプリの上限で止めた指示は AI が言葉で締めて終わるので、区切りの行で `last_stop` を見て
  上限の訳を書く 止めた後も道具を呼び続けてアプリが会話を止めた（`ChatPanel._halted`）ときは、
  人の中断と書かない
- 検査の後に直す回数の上限（#339 `ai/fixes.py`）も上限の訳で引き継ぐ AI は言葉で締めて終わるので、
  段を閉じる前に写すとき（`TurnRecord.capture`）に `fix_stop` を見る 止まったとするのは、上限の後の
  検査に直せる問題（auto と ask）が残ったか、上限の後の編集をブリッジが断ったときだけ 最後の回で
  直し切った指示と、上限 0（調べるだけ）で調べた指示は止まったとしない 残った問題は残りに並べる
- 指示の途中で人が変えて段が割れたときも、直しの回ごとに段を区切ったとき（`Document.split_checkpoint`）
  も、先に積んだ前半の段の中の手は段の中から読めなくなる 文書が先に積むときに名前を写して持ち
  （`Document.steps_split_off` 指示の段を開く・閉じるときに空にし、段の中で戻した前半は外す）、
  写すときはそれを前に足す 名前を写す所は文書の 1 か所だけ 人が割った数（`parts_split_by_others`）と
  直しの回で区切った数（`parts_split_for_rounds` = `Handoff.fix_parts`）も文書が数え、案内を分ける
- 要約は文書ごとの棚（`shelf_for`）に最後の 1 つだけ置く AI は `get_handoff` で読む
  道具を通すので外へ送る物の宣言と同意（#342）に乗る 送る物は会話・構成・名前と場所・字幕と文字
  履歴と同じく、字幕と文字を断った人にも動かして伏せる 〔続きを頼む〕は決まった指示を入力欄に
  入れるだけで送らず、要約の中身は写さない 写すと、伏せるはずの名前が指示の文として出る
- 別の作品を開いた後（`Document.generation` が止まった時と違う）は返さない 履歴の中の形で見ると、履歴の上限を
  超えて編集した後に同じ作品でも返さなくなる
- 取り消しの案内（`Handoff.undo_note`）は、作った時ではなく読む時の文書の取り消しの並びで書く
  （人の欄・コピー・`get_handoff` のそれぞれで） 先頭がこの指示の AI の段なら「1 回押すと戻る」と書き、
  人の段や後から積んだ段が先頭なら、先にそれを戻す必要があり、戻すとその変更も消えると書く
  AI が変えた後に人が変え、AI が何も足さずに止まると、先頭は人の段になる
- 指示の中で AI が作品を開き直した（#349 の開く・新規 `Document.replaced_in_checkpoint`）ときは、
  文書が前半の手の名前も空にし、直す回数の上限の訳と残った問題も書かない どれも閉じた作品の物で、
  書くと続きを頼まれた AI が今の作品に無いクリップを直しに行く
- 止まらずに終えた指示は作らない 欄に出すかは `Preferences.ai_handoff`（既定は出す）
  切っても作って棚に置き、AI は読める

### 検査で見つけた問題を AI が直す繰り返し（#339）

`check_output`（#337）で見つけた問題を AI が直し、調べ直す 2026-10-20 に本人が決めた作り

- 直すのは今ある道具のまま 問題ごとの直し方は `ai/fixes.py` の `FIXES`（種類・程度・音割れは混ぜた音か素材か）
  `check_output` が問題の行の `fix`（`action` と `tools` と `how`）と要約の `fixes`（扱いごとの数）に載せる
  - `auto`（直してよい）: 音量の基準・混ぜた音の音割れ・止まった字幕のはみ出し・波形で確かめた言葉の途中の切れ目
  - `ask`（尋ねてから）: 何も置いていない隙間の黒・途中の無音（詰めると後ろの時刻が動く）・波形がまだの切れ目・字幕と音の食い違い
  - `handoff`（人へ渡す）: 素材の音割れ・暗い絵・止まった動画・全体の無音・長さ・シーンの中のクリップの間の切れ目
  - `leave`（直さない）: 程度が low の物（頭と終わりのフェード・動く字幕・静止画）
  「変更を自動で承認」が切れていれば、auto の物も今までどおり 1 回ずつ確かめる
  書き出した動画のファイル（`path`）を調べた結果は、どれも `handoff` にし、`fix_round` は `null` で、
  回数も数えず段も区切らない ファイルが今の作品から書き出した物かは確かめていない（古い書き出しや
  別の作品の動画も、作品のフォルダか書き出しのフォルダにあれば調べられる）ので、直す道具を返すと
  AI が関係の無い今の作品を変える 直すときは `path` を省いてタイムラインを調べ直す
  使えない結果（下の表）も、どれも `handoff` にし、直すのは使えた結果の `fix` に従う 途中までの結果で
  直すと残りの問題を見ないまま直し、古い作品の結果で直すと消えた・動いたクリップを触る
  検査に種類か程度を足したら表にも足す（`tests/ai/test_fix_loop.py` が抜けを見張る 表に無い物は人へ渡す側）
- 回数を数えて止めるのはアプリ AI への説明（`ai/session.py`）は手順を言うだけ
  **数えは検査の頼みごとに控え（`CheckTicket` 頼んだときの `Document.changes_by(Author.AI)`）を取り、
  その頼みの結果を使えたときだけ確定する（`settle_check`）** 確定するときに、前に使えた検査の後に AI の段で
  作品が変わっていれば 1 回と数える（人の段だけで変わった・同じ作品のまま読み直しただけなら数えない）
  頼んだ時点で数えると、使えない道ごとに戻し方を足すことになり、頼みが替わったときに戻し漏れた（#390 の
  レビューで道ごとの戻しを足し続けた） 確定した数えだけを持つので、どの道でも戻す処理が要らない
  数えは指示（`Document.checkpoint_serial`）ごとに数え直す 道ごとの扱いは次のとおり
  （`tests/ai/test_fix_loop.py` の `TestRoundPaths` が同じ表を持つ）

  | 道 | 結果 | 数え |
  |---|---|---|
  | 使えた（頼みが一致・失敗なし・結果あり・終わっている・待つ間に作品が変わっていない） | `fix` のとおり | 確定する |
  | 同じ作品のまま読み直した | `fix` のとおり | 確定するが、同じ変更は 2 回に数えない |
  | 待つ間に作品が変わった（値で見比べる 注意書きと同じ） | どれも `handoff` | 動かさない |
  | 検査が失敗した・結果がまだ無い | 断る | 動かさない |
  | 途中までの結果・止められた | どれも `handoff` | 動かさない |
  | 別の検査に替わった（前の頼みの結果を読もうとした） | 断る | 動かさない（替わった先の結果を使えたら、その時に確定する） |
  | 書き出した動画のファイル（`path`） | どれも `handoff` `fix_round` は `null` | 控えを取らない |
- 上限は `Preferences.ai_fix_rounds`（`表示 → 設定…` の「AI が仕上がりを直す回数」 既定 3 0〜10
  0 は調べるだけ） AI は引数で変えられない 上限に達すると `fix_round` の `closed` が真になり、直す物も
  人へ渡す扱いにし、その指示の残りの取り消せる編集をブリッジが断る 確かめる順は量の上限（#344
  `_keep_within_budget`）の後、送る前の同意と確かめの窓より先（断ると決まった道具のために尋ねない） 作品を変えない
  取り消し・やり直し・書き出しの中止（`undo` `redo` `cancel_export` `ai/fixes.py` の `PASSES_AFTER_LIMIT`）と、
  取り消せない保存と書き出し（`save_project` `save_project_as` `export_video` `export_subtitles`
  `save_snapshot` 持ち出し用パッケージの `export_package` #423）と、取り消せない開く・新規（`open_project`
  `new_project` #349 `open_package` #423）は通す どれも毎回確かめの窓を
  出し、開く・新規の後はその指示の編集を `Document.replaced_in_checkpoint` で断るので、直しの続きにはならない
  取り消せない操作でも作品を変える物（`Operation.edits` ナレーションの `generate_narration` #335 は
  WAV を書いて声と字幕を置く 静止画を素材にする `snapshot_to_media` #525 は PNG を書いて読み込み、
  置く）は、取り消せる編集と同じく断る 同じ指示の中で開く・新規をした後も、
  確かめの窓を出す前に断る（ブリッジの `_refuse_after_reopen` 置く所で断ると書いた WAV だけが残る）
- 色とノイズの自動補正（#336 `auto_color` `reduce_noise`）は作品を変える取り消せる編集なので、
  上限の後は断る側に入れる（`PASSES_AFTER_LIMIT` に足さない） `FIXES` の直し方にも足さない
  `check_output` には色かぶりや雑音を見つける種類が無く、当てる問題が無い 近いのは暗い絵（`black`
  の medium）だが、演出か素材の問題かは人が見て決めると本人が表で決めたので `handoff` のまま
  検査に色や雑音の種類を足すときに、`FIXES` へ `auto_color` `reduce_noise` を載せるかを決める
- 調べるたびに、その検査を確定したときの回が上限の前なら指示の段を区切り（`Document.split_checkpoint`）、ここから先を
  「AI: 検査の直し（n 回目）」の段にする 人は〔元に戻す〕1 回でその回の直しだけを戻せる 区切った前の
  段もその指示の物として数えるので、AI の `undo` の `this_instruction` は指示の全部を戻す
  何も変えなかった回は段を積まない

### AI に見せる画像の量と、長い道具の分け方（#320）

`preview_frame`・`contact_sheet`・`preview_range` は絵を Anthropic へ送る 費用は画素の数で
ほぼ決まる（横 x 縦 / 750 トークンほど）ので、上限を決めてある（`ai/sheet.py`・`ai/operations.py`）

| 道具 | 既定 | 上限 |
|---|---|---|
| `preview_frame` | 横 640 | 横 1280 |
| `contact_sheet` | 12 コマ・升の幅 240（約 730x620 600 トークンほど） | 36 コマ・升の幅 640 |
| `preview_range` | 8 コマ・升の幅 320・4 列（約 1300x400 700 トークンほど） | 16 コマ |

- コマを並べた 1 枚は、長い辺が 1568 画素を超えないよう升を縮める 古い型のモデルはこれより大きい
  絵を縮めて読み、升の下に書いた時刻が潰れる 縮めて升の幅が 120 を切るなら断る
- AI は引数で枚数・升の幅・列を狭められる 既定は費用が膨らまない側
- 外れた引数は端へ寄せずに断る `preview_range` が終わりを越える分は描かず、減らしたことを
  返事に書く 描けるのが 2 コマ未満（動きにならない）なら断る
- 何コマも描く道具は、描く時間で区切って編集画面へ手を返す（`Continue` 1 回 0.1 秒まで）
  返さないと大きい作品で何十コマも描く間、画面が止まり中断も効かない ブリッジは続きを
  別の仕事として積み、`pump` は続きの出た回でタイマーへ返す 用意を待つ道具の `Pending`
  （#321 AI のスレッドで待つ）と同じ `EditorBridge._run` で辿るので、待ってから描く道具も書ける
- `detect_scenes` の `timeline` は `contact_sheet` の `frames` へそのまま渡せる（場面の頭が 1 枚に並ぶ）
- 外へ送ってよいかの同意（#342 D4）は 3 つとも同じ扱い どれも `sends` に絵（`Outbound.FRAMES`）を書いてあり、
  絵を送ると許されるまで描かない（`ai/outbound.py`）
- 1 枚の長い辺の上限は本人の設定（`Preferences.ai_image_edge` 既定 1568 #344） 道具は `EditorHost.image_edge`
  を読む `preview_frame` は縦長の作品では縦を長い辺として縮め、縮めたら説明に書く 絵を返す道具を
  足すときも、この上限に収める

### AI が使う量の上限（#344）

AI の 1 回の指示と 1 日に、使う量の上限を持つ（`ai/budget.py` の `UsageMeter`） 値は本人の設定
（`Preferences.ai_limit_*` `表示 → 設定…` の「AI の上限」） 0 は上限なし

| 数える物 | 数え方 | 既定の上限 |
|---|---|---|
| トークン | API の 1 回ごとの入力 + キャッシュの書き込み + 出力（`AssistantMessage.usage`） | 指示 100 万・1 日 1000 万 |
| 送った絵 | 道具が返した `ImageResult` の枚数 | 指示 30 枚・1 日 300 枚 |
| 時間 | 指示に取りかかってからの秒 | 指示 30 分 |

- キャッシュの読み込みは数えない 値段が入力の 1/10 で、API を呼ぶたびに会話の全部を読み直すので、
  数えると数だけが膨らみ、上限が「長い会話を続けたか」の目安になる
- 1 つの応答は中身の塊ごとに何通かに分かれて同じ `message_id` で届く 欄ごとに大きい方だけを残し、
  2 重に数えない
- 確かめるのはブリッジが道具を動かす前（`EditorBridge._keep_within_budget` 送る前の同意より先）
  絵を返す道具（`sends` に `Outbound.FRAMES`）は、これから送る 1 枚を足して確かめる 絵の上限は
  絵を返す道具だけを止める 文を書いているだけの間は止めない（1 回の応答の長さは API が区切る）
  絵を AI へ返さずアプリの外（OS のクリップボード）へ出す道具（`copy_snapshot` #349）は、同意は
  絵と同じく取るが、`Operation.frames_elsewhere` を立てて絵の数にも絵の上限にも入れない
  （`Operation.returns_frames`）
- 当たったときは `Preferences.ai_limit_action` に従う 既定は止めて尋ねる（パネルの中の箱 〔続ける〕で
  設定の量だけ広げる 1 日の分はその日のうち 返事が無いまま 10 分で止める） 尋ねずに止めるときは、
  止めた訳を会話の欄に書く どちらも AI へは「道具を使わず、したことと残りを伝えて終える」よう返す
  止めた後も道具を呼び続けたら、2 回目で会話ごと止める（`EditorBridge.wants_halt`）
- 1 日の量は設定の置き場の `ai_usage.json` に日ごとに足す（外へは送らない） 2 つの窓が自分の合計を
  書き合わないよう、足す分だけを錠の中で足す 31 日より古い日は消す
- 足すのは指示の終わりだけでなく、上限を確かめるたび（道具の前）・10 秒ごと（`UsageMeter.flush`）・
  窓を閉じたとき（`ChatPanel.close_session` 応えている途中でも） 終わりにだけ足すと、閉じた・落ちた
  指示の量が残らず、起動し直すとその分だけ 1 日の上限を越えて使える
- 1 日の上限は、差を足した後に置き場を読み直した量で確かめる 指示を始めた時の量のままだと、
  同時に指示した 2 つの窓がもう一方の分を見ず、上限の 2 倍まで使える
- 書けなかった差と、指示の外で届いた量は、日ごとの「まだ書いていない分」に持って次に足し直す
  1 日の量には入れ、1 回の指示の量には入れない（入れると、書けない機械では前の指示の量で次の
  指示が止まる） 書けたときだけ「足し終えた」所を進める
- 指示の途中で日が変わったら、ここからの量は今日へ足し、今日の量で確かめる
- 指示の数え直しは画面が指示に取りかかった所（`ChatPanel._begin_turn` → `EditorBridge.begin_turn`）
  指示の外から道具を呼ぶ所（試験・CLI）は上限で止めない
- 使った量は AI のパネルの状態の行の下（応えている間はこの指示、待機中は今日）と、区切りの行に出す

### 音の推移と、動きと音の確かめ（#322 #338）

AI は音を聞けず、静止画しか見られない 音は数の並び（`analyze_audio`）とグラフの絵（`audio_graph`）で渡す

- 推移は完成物の検査（#337）が音を混ぜるついでに 100 ms ごとに覚える（`engine/checks/profile.py`）
  K 特性を掛けた二乗の和は検査のラウドネスと同じ区切りを使い、別に掛け直さない 推移は頼まれた種類に
  関係なく覚える（`checks` で絞った検査の後でも音の道具が使い回せるように）
- 音の道具は、同じ物（同じ作品・範囲・シーンか、同じ書き出したファイル）を音つきで調べた検査が
  あれば頼み直さない 無ければ音の種類だけの検査を頼む（絵を描かないので GPU が要らず速い）
  人が止めた検査と失敗した検査は使い回さない
- 話し声と音楽の見分けは外のモデルを使わない（#298 の方針） 手がかりは字幕（鳴っているクリップの
  字幕だけ）・前後 1 秒を含む 3 秒で平均の半分を下回る区切りの割合（low-energy ratio）・
  大きさの揺れ・大きな所と谷の差（実際の素材で一番よく分かれた 話し声は 25〜50 dB、音楽は
  2〜10 dB）・谷に残る音の平たさ（山があれば BGM、平たければ部屋の雑音）
- しきい値は合成した声（Windows の音声合成）・和音・雑音と、本人が許した実際の素材で決めた
  実際の素材は読むだけで、名前と中身はリポジトリにも PR にも書かない（数だけを書く）
  1 秒ごとの当たり: 話し声だけ 94%、音楽だけ 3 本で 90〜94%、伴奏だけ 2 本で 96〜99%、
  歌だけ・歌と伴奏を混ぜた物は 98〜100% を音楽（歌は音楽として返す） ゲームの録画 4 本
  （字幕起こしの区間を正解にした）は、話している秒の 94% を話し声か BGM の上の話し声と読み、
  話していない秒は 48% しか当たらない（効果音とゲームの中の声が話し声に寄る）
- 歌・ラップ・笑い声・打楽器だけの音楽と、ゲームの音は外れやすい 確からしさ（`confidence`）は
  字幕と合えば high、音の形だけなら medium まで 道具の説明にも同じ限りを書いてある
- 返事は上限（12000 字）に収める 推移は `points` 点（既定 60 上限 200）に束ね、返事の半分を
  越えれば点を減らして断る 区間と無音の一覧は `offset` で続きを辿る（2 時間の作品で確かめた）
- グラフは既定 1200x320（500 トークンほど）、横は 1568 画素まで 色は画面のテーマに合わせない
  （絵の説明の色の名前と合わなくなる） 描くのは編集画面（`EditorHost.draw_sound_graph`
  `ui/ai_sound_graph.py`）で、何を描くかは `ai/sound_graph.py` が決める
- `audio_graph` の `marks` に `preview_range` のコマのフレームを渡すと、番号付きの縦線で揃う
  グラフは絵なので `Outbound.FRAMES` を宣言し、絵を断った人には描かない 数の `analyze_audio` は
  絵を宣言せず、絵を断った人も使える

### 語の境目で切る（#420）

0.2.3 の通しの確かめで、15 秒のハイライトの入りと出の 16 点中 3 点が言葉の途中だった AI は音を
聞けず、音量の測りで見つかったのは 1 点だけ 語の時刻と波形を合わせて見る

- **語は束ねて読む** Whisper の語の時刻は日本語では語にならない 実物の 3 本で語の長さの中央値が
  0.16〜0.18 秒、1 単位は認識の 1 字で（漢字の語もカタカナの語も字ごとに割れる）、語の間に隙間が
  ある所は 1 割ほどだった そのまま語の境目と読むと語の途中を勧める `core/words.py` の `phrases` が、
  字幕の行の切れ目・0.12 秒以上の間・句読点・ひらがなから漢字とカタカナと英数への変わり目・文の
  終わりの形で束ね直す 長さの中央値は 0.6〜0.7 秒で文節に近い 形態素の辞書は入れていない
  ほかの言語の字幕は束ねない（Whisper の語がそのまま語になっている）
- **語の時刻は波形で補う** 語の時刻と音の谷の差は実物で中央値 0.06 秒、9 割が 0.09 秒以内 語の端
  から 0.08 秒より内側（`WORD_MARGIN`）だけを語の途中と読み、切る位置は語の境目の前後 0.1 秒で
  一番静かな所へ寄せる（`engine/audio/word_cuts.py`） 静かは周りの話の大きさより 24 dB 下
  （`QUIET_DB` 実物で語の境目の谷の中央値が -17〜-23 dB、語の中が -7〜-8 dB） 語の中の 2 割ほどは
  これより静かなので、語の中でも切れ目を見逃すことはある 語の境目の 6〜8 割は声が続き、
  `joined` として返す 切れない所ではなく、語尾がつながって聞こえやすい所
- **元の時刻へ戻す** `core/projection.py` の `heard_pieces` がシーンの中と速度変更を素材の秒へ
  戻す 鳴るかはミキサと同じ `sounding` で選ぶ シーンを置いたクリップの窓の端で切れた所も同じ
  フレームは分数で持つ（速度付きのシーンは 1 コマの途中に当たる）
- **`check_output`** `word_cut` は音の入りと出が語の途中で声が続く所（波形が無ければ medium）
  分割しただけのつなぎ目と素材の頭と終わりは数えない 語の途中でも静かなら返さない
  `suggested_head_delta` と `suggested_tail_delta` は `trim_clip` へそのまま渡せる 動かす先はいつも
  語の外で、切り所が語の内側に入ったときは語の端まで出す（`suggested_kind` が `word_edge`） 今の位置
  から遠い向きへ丸める 向きは語を残す側を先に選び、伸ばせる境目が届く範囲に無いときだけ縮める
  シーンは置いたクリップの端の切れ目だけ量を返す シーンの中のクリップの間の
  切れ目は端を動かしても残るので、`inside_scene` を立てて人へ渡す
  `subtitle_words` は字幕の文言の語が残した音に無い所 焼き込んだ字幕は出す文言で見る（行の語は
  残っているので、文言を直したら消える） 起こした字幕で音に 0.5 秒も掛からない行は返さない
  シーンの中の焼き込みも `burned_subtitles` が置いたクリップの窓と速度を通して外の時刻で返す 映る
  トラックと有効なクリップだけを見て、置いていないシーンは見ない シーンの中の文字は開いて直すので、
  `inside_scene` を立てて人へ渡す
  どちらも絵も混ぜた音も使わないので、検査の走り係ではなく `_check_result` で数える
  比べられなかった字幕の行と確かめられなかった切れ目が 1 つでもあれば、その種類は調べたことにしない
  （`skipped_checks` 見つけた問題は返す 切れ目の無い所と切っていない行は見ない） 鳴る音に語の時刻が
  1 つも無ければどちらも未検査にする 字幕の無い音（BGM など）は、語の時刻のある音と混ざるなら数を
  案内に書くだけにし、それだけが鳴っているなら調べたことにせず、起こす案内を返す
  語の途中かは `read_cut` と `WordMap` の 1 か所で決め、`word_boundaries` と `word_cut` が同じ答えを
  使う 語から 0.3 秒より離れた所（語の時刻の無い行の中と字幕の行の外も）は、声が続くと分かるとき
  （話の大きさから -12 dB `VOICED_DB` を越える）と波形がまだのときだけ言えないにする 静かと言い切れる
  （-24 dB）まで求めると、台所の雑音のある素材で無音カットの切れ目の半分が言えないになり、検査全体が
  止まった（通しの確かめで 42 か所中 22 か所） 語のすぐ隣は語の時刻の無い声があっても確かめた側に入る ふつうの語の境目と
  波形では見分けられず、未検査にすると語の境目で切った形まで未検査になる 声が続く所と波形がまだの所は切れ目ごとに数え、1 つでもあれば `word_cut` を未検査にする
  語の間の無音はふつうにあるので、行や音を一律に未検査にはしない
  語が行の一部にしか付かない行の `subtitle_words` は補えない 語の無い文字はどの音とも比べられず、
  行の時刻で分けると、起こし直しで語を足した作品の行の端の差で検査全体が未検査になる
  分割のつなぎ目と読むのはタイムラインの端がちょうど合い、素材の時刻が続く所だけ 等速で許す差は
  ミリ秒の端数まで 速度を掛けた音は長さのコマの丸めの分（1 コマ分の素材の時刻）まで
- **語の時刻が無い作品** `transcribe` の `words_only` が起こし直し、語の時刻だけを今の字幕へ写す
  （`core/words.py` の `attach_words` 文言・話者・編集の印は変えない 語は重なりの一番長い行へ入れ、
  どの行にも重ならない語は捨てる） `word_boundaries` は語の時刻が無くても字幕の行の切れ目と波形で
  答え、`has_words` が false になる `has_words` は語の時刻が届くかだけを表し、音で読めたかは
  `inside_word`（言えなければ null）で別に返す
- **文と音を比べる** `get_subtitles` の `heard` は音の切れ目をまたぐ行だけに付ける（`heard: true` で
  全部の行） 手で書いたテロップは `heard_words` でタイムラインの範囲の語を読む
- **無音カットの一瞬の山** 切る無音 2 つの間に残る音が余白を除いて 0.05 秒（`BLIP_SECONDS`）以下なら
  1 つにまとめる 雑音の 11 ms の山で無音が割れ、余白を足した 0.23 秒の雑音だけの片が残った 相づちの
  声はこれより長い 前は切らなかった間を新しく切らない 好みではなく欠けの直しなので設定には出さない
  `SilenceOptions.min_keep`（無音に挟まれた短い発話を落とす長さ）が 0 でも、この山はまとめる
  `min_keep` は話を消しうる長さまでまとめる物で、呼ぶ側が指定したときだけ効く（画面と AI の道具には
  まだ出していない）

語の時刻を取る時間は素材で大きく変わる 240 秒ほどの切り出しを取る・取らないを 2 回ずつ互い違いに
測った（faster-whisper 1.2.1）

| 組み合わせ | 取らない | 取る | 比 |
|---|---|---|---|
| large-v3 GPU 素材 A | 13.7 秒 | 14.3 秒 | 1.05 |
| large-v3 GPU 素材 B | 17.6 秒 | 34.7 秒 | 1.97 |
| large-v3 GPU 素材 C | 37.5 秒 | 29.1 秒 | 0.78 |
| large-v3 GPU 素材 D | 28.7 秒 | 22.4 秒 | 0.78 |
| small CPU 60 秒 素材 A | 7.6 秒 | 9.1 秒 | 1.20 |
| small CPU 60 秒 素材 B | 11.0 秒 | 12.4 秒 | 1.12 |

速くなる素材があるのは、語の時刻を取ると次の窓の頭が語の終わりに合い、繰り返しの読み直しが減るため
と見ているが、確かめてはいない 2 倍になる素材があるので `Preferences.word_timestamps` に置いて
`表示 → 設定…` へ出した 既定は入り 切ると `check_output` は語の時刻の無い音として調べず、
AI が要るときは `words_only` で足せる

### 字幕の時刻を声に合わせる（#426）

「字幕が声より早く出て遅く消える」の報告を受け、声の位置が分かる音で測った Windows の合成の声
（Haruka）22 文を 0.25〜4 秒の間を空けて並べ、雑音なし・-45 dB・-28 dB の 3 組（66 文）を
faster-whisper 1.2.1 で起こし、行の頭と終わりを一番近い声の出だしと終わりと比べた
（秒 負は声より早い）

| 組み合わせ | 頭 中央値 | 頭 9 割 | 終わり 中央値 | 終わり 9 割 |
|---|---|---|---|---|
| large-v3 文の時刻（0.2.3） | +0.000 | 0.277 | -0.095 | 0.179 |
| large-v3 語の時刻（#420 の既定） | -0.285 | 0.359 | -0.240 | 0.360 |
| large-v3 語の時刻＋声へ寄せる | +0.010 | 0.090 | -0.060 | 0.240 |
| small 文の時刻（0.2.3） | -0.220 | 2.258 | +0.200 | 1.706 |
| small 語の時刻 | -0.110 | 0.862 | -0.130 | 0.788 |
| small 語の時刻＋声へ寄せる | +0.020 | 0.862 | -0.070 | 0.788 |

9 割は差の大きさ（向きを問わない）の 90 パーセンタイル small の文の時刻は頭が早く終わりが遅く、
報告と同じ向き 寄せても残る大きな外れは、認識が別の文と取り違えた行（寄せる幅の外）

- **無音を落とす所の余白は変えない** Issue の案は `speech_pad_ms` を 100〜200 ms・
  `min_silence_duration_ms` を 500〜1000 ms へ縮めることだったが、測ると悪くなった 余白を縮めると
  無音を落とした後の音で前後の文がくっつき、Whisper が 2 文を 1 行にまとめる（行の数が 62 から
  27〜45 へ減った）ので、頭の 9 割が 0.28 秒から 0.54〜1.55 秒へ広がった faster-whisper の既定のまま
- **語の時刻も声とずれる** 合成の声では頭も終わりも 0.1〜0.3 秒早かった #420 の実物の素材では
  語と音の谷の差が 9 割で 0.09 秒以内だったので、合成の声の癖が混ざっている どちらも認識の中からは
  直せないので、認識の後に音の大きさで寄せる（`engine/audio/voice_edges.py`）
- **寄せ方** 10 ms ごとのピークの大きさで、行の頭は周りの話の大きさ（前後 10 秒の 9 割の値）から
  -30 dB を越えた所、終わりは -40 dB を下回った所 終わりを深く取るのは文の終わりの「す」が息だけの
  弱い音だから（-24 では終わりが 0.1 秒早かった） 雑音から 6 dB 上を越えない所は声と読まない
  30 ms より短い山（物音）は声と読まず、0.12 秒以下の谷（息継ぎ）は声の続きと読む 動かすのは前後
  0.5 秒まで 隣の行の元の時刻は越えない（認識が 1 つの話を 2 行に割った所で 2 行が重なるため）
  語の時刻は動かさない（#420 の確かめが波形で別に補う）
- **好みは設定** 寄せるか（`Preferences.subtitle_fit_voice` 既定は入り）と、頭と終わりを別々に
  ずらすミリ秒（`subtitle_start_offset_ms` `subtitle_end_offset_ms` 既定 0 -1000〜2000）
  字幕が少し早く出る方が読みやすい人・声が終わってすぐ消えると読み切れない人がいる 寄せた後に
  ずらす（先にずらすと早めた頭が声へ戻る） ずらしても次の行の頭は越えない 起こしの窓に同じ欄を
  出し、初めの値は設定 語の時刻だけを足す頼み（`words_only`）は行の時刻を使わないので寄せない
- **起こした後にも当てる** 前の版で起こした字幕は起こし直すと人の直しが消えるので、字幕パネルの
  〔時刻を合わせる…〕（全部の行か選んだ行）と AI の `retime_subtitles` で時刻だけを直す 解析済みの
  波形から同じ大きさを作るので、起こした直後と同じ所へ寄る（`RetimeSegments` 取り消し 1 回）
  寄せるのに波形がまだなら断る（ずらすだけで済ますと、合わせたつもりでずれたまま残る）
  ずらす量は今の時刻から数える
- **頭が前の行の終わりに付いた行は行の終わりまで探す（#468）** Whisper は頭の手掛かりが無いと、
  文の頭を前の文の終わりに付けて返す 利用者の作品（マイクだけの音声ストリーム large-v3）では
  739 行のうち 699 行がそうで、文の間の無音（長いと十数秒）が次の行に入り、字幕が声より早く出た
  0.5 秒の寄せは届かず、頭のすぐ後ろに前の文の声が残る所は「声の途中」と読んで動かさなかった
  そこで前の行の終わりとの差が 1 コマ（10 ms）未満の行だけ、頭を行の終わりまで探す 頭より 0.3 秒
  以上前から続く声が頭の後ろに 0.5 秒まで残って間が空くなら、それは前の文の残りとして間の後ろの
  出だしを取る（作品で見た残りは 0.1〜0.5 秒 調べた行は前の行の最後の語「ます」「さん」などだった）
  声が頭の 0.3 秒前より近くから始まるなら、Whisper が頭を少し遅く置いたこの行の最初の語（#426 の
  頭のずれは 9 割が 0.28 秒以内）なので動かさない 0.3 秒の決まりが無いと、作品の「でっこ」の「で」
  や「あ、ちょ」の「あ」を前の文の残りと読み、最初の語を字幕から落とした 残りが 0.5 秒より長いか
  行の終わりまで続くなら、Whisper が 1 つの話を割った所なので動かさない 行の中に声が無ければ
  動かさない（隣の文へ飛ばない） 頭を送ったら、前の行の終わりは新しい頭まで声を追う（前の文の
  残りが字幕の無い所で鳴らないように） 話の大きさは広げた窓でなく頭の近くで読む（後ろの大声で頭の
  小さな声を無音と読まないように） 頭より前から続く声は、声の終わりと同じ深いしきい値（-40 dB）で
  読む（出だしの -30 dB で読むと、前の文の弱い声が 0.5 秒より長く続くのを無音と読んで頭を送り、
  その声に字幕が無くなる） 次の行が重なって返ってきたら、その頭で探すのを止める
  前の行との間を空けて返した行は認識が頭の手掛かりを持っているので、これまで通り 0.5 秒まで
  探す幅は設定に出さない 早く出したい人は頭のずらし（`subtitle_start_offset_ms`）で足せる

  #468 の確かめ（秒 負は声より早い 9 割は差の大きさの 90 パーセンタイル）

  | 組 | 寄せなし 中央値 / 9 割 | 0.2.4 の寄せ | 今の寄せ |
  |---|---|---|---|
  | 合成 雑音なし 文の時刻（12 行） | -0.066 / 0.371 | +0.007 / 0.027 | +0.007 / 0.027 |
  | 合成 -45 dB 文の時刻（21 行） | -0.004 / 0.380 | +0.007 / 0.079 | +0.007 / 0.040 |
  | 合成 -28 dB 文の時刻（9 行） | -0.006 / 1.149 | +0.057 / 1.201 | +0.057 / 0.393 |
  | 合成 雑音なし 語の時刻（12 行） | -0.225 / 0.392 | +0.007 / 0.027 | +0.007 / 0.027 |
  | 合成 -45 dB 語の時刻（22 行） | -0.303 / 0.403 | +0.006 / 0.075 | +0.006 / 0.075 |
  | 合成 -28 dB 語の時刻（8 行） | -0.327 / 0.418 | +0.037 / 0.190 | +0.037 / 0.190 |
  | 作品 0.25 秒の静けさの後の出だしで比べた 459 行 | -0.500 / 5.234 | -0.480 / 5.180 | +0.000 / 2.268 |
  | 作品 残りを 0.12 秒の静けさの後の出だしで比べた 99 行 | -0.170 / 1.612 | +0.000 / 1.612 | +0.000 / 1.400 |
  | 作品 合わせて 558 行 | -0.350 / 4.391 | -0.305 / 4.379 | +0.000 / 2.150 |

  合成の声は #426 と同じ作り（Haruka 22 文 0.25〜4 秒の間 faster-whisper large-v3 一番近い声の
  出だしと比べる） 文は作り直したので行の数は #426 と違う 中央値はどの組も 0.2.4 と同じで、
  0.2.4 より頭が 0.02 秒以上離れた行は 0 行 作品には人の付けた正解が無いので、寄せとは別の素朴な
  出だし（全体の話の大きさから -30 dB を、0.25 秒以上静かな後に 30 ms 越えた所）のうち、元の頭の
  0.5 秒前から行の終わりまでで最初の物を物差しにした 1 秒以上早く出る行は 185 行（寄せなし）・183 行
  （0.2.4）から 101 行へ減った 物差しで 0.2.4 より離れた 26 行は 2 通り 17 行は 0.2.4 が 0.02〜0.18
  秒遅らせた頭を今は動かさない行（頭の 0.3 秒前より近くから声が始まる・頭の前から弱い声が続く）
  残る 9 行は前の行が「あ」
  「あー」だけの短い行や、間に小さな音（-33 dB で 0.12 秒）がある行で、物差しの方が前の行の「あ」や
  その小さな音を拾っている 0.25 秒の静けさが無い行は、寄せが声の続きと読む 0.12 秒の谷の後の
  出だしで比べ直した（99 行） 0.2.4 より離れたのは 11 行で、どれも 0.2.4 が 0.03〜0.12 秒遅らせた
  頭を今は動かさない行 どちらの物差しも無い 181 行は頭が切れ目の無い声の中にある行で、0.2.4 と
  違うのは 35 行 31 行は 0.2.4 が 0.01〜0.06 秒遅らせた頭を今は動かさない行、4 行は前の文の残りの
  後ろの間を越えて 0.44〜2.78 秒送った行（2009.59 秒の行は、前の行の「カメラさん」の「さん」が
  2009.97 秒で終わった後の間だと波形で確かめた） 寄せで動く頭は 301 行から 332 行へ増え、報告の行
  （1791.48 秒）は 1793.1 秒の声の出だしへ寄った 重なりと並びの崩れは 0 行
- 寄せる手間は 1 時間の音・935 行で 0.3 秒ほど（大きさを作るのに 0.11 秒、寄せるのに 0.23 秒） 起こしの時間（large-v3 の GPU で数分）から見て誤差

### AI が字幕を起こすときの既定の方式（#469）

AI の道具 `transcribe` は、モデルを AI が渡した名前のまま使っていた 道具の説明に「モデル名」
としか無く、本人が頼まなくても AI が速さを気にして `small` などを選べたので、同じ素材でも
呼ぶたびに字幕の質が変わった

- **省いたら本人の設定** `model`・`word_timestamps`・`fit_to_voice` を省くと、
  `Preferences.ai_transcribe_model`（既定 `large-v3` `表示 → 設定…` の〔AI が字幕を起こす
  モデル〕）・`word_timestamps`・`subtitle_fit_voice` で起こす 渡した値はその呼び出しだけに効き、
  設定は書き換えない 寄せるかを替えても、頭と終わりをずらす量は本人の設定のまま
- **窓は窓の選択のまま** AI 用のモデルの設定は窓の初めの値に使わない 窓は人がその場で選ぶので、
  AI の既定と結び付けると窓の動きまで変わる
- **頼まれたときだけ変える** 道具の説明と指示の文（`ai/session.py`）に、省いて設定の方式で
  起こすこと・自分の判断で小さいモデルを選ばないことを書く `model` は窓と同じ一覧
  （`asr/backend.py` の `MODELS`）に絞る 知らない名前を通すと、裏で読み込みに失敗するまで
  AI には「始めました」しか返らない
- **返事に方式を書く** 起こしを始めた返事に `model`・`word_timestamps`・`fit_to_voice` と、
  人へ伝える一言 `method`（例 `large-v3（設定の既定）・語の時刻あり（設定）・声へ寄せる（設定）`）
  を入れる AI が後で「どの方式で起こしたか」を推さずに答えられる
- **語の時刻だけを足す頼みとの組み合わせ** `words_only` は語の時刻を取る頼みそのものなので、
  設定で語の時刻を切っていても取る `word_timestamps: false` と一緒なら断る（何も足さない起こしが
  数分走る） 行の時刻を変えないので `fit_to_voice: true` とも一緒に使えない（寄せ直すのは
  `retime_subtitles`）
- 変えなかった物 ビーム幅（5）と計算の精度（`compute_type` は `auto`）は測ってから決める 言語は
  日本語のまま CPU だけの PC でも `large-v3` で起こす GPU で走れるかは起こし始めてから
  分かる（`gpu_fallback_notice`）ので、起こす前の目安の時間は出していない 遅い人は設定で
  `large-v3-turbo` へ下げられる

### 通しの確かめで分かった仕上がりの問題（#414）

0.2.3 の候補で AI に通しの編集をさせて分かった、仕上がりの質の問題を塞いだ 作りの判断が要る所は
既定を知らない人が困らない側にして `表示 → 設定…` に出した

- **リミッター** 音量が基準（-14 LUFS）に 3.8〜6 LU 届かなかった 全部を同じだけ上げる
  `normalize_loudness` は一瞬の山が天井（-1 dBFS）に当たった所で止まる 音のエフェクト「リミッター」
  （`effects/limiter.py` `audio_limiter`）を足し、届かないときは鳴るクリップの最後に積んで山を
  本人の設定の深さ（既定 12 dB `MAX_LIMITER_DB` #494）まで抑えて上げる 先の音を読まない（ミキサは前の音しか読み直さない）ので、
  山の標本で即座に絞って `release` で戻す 戻りは指数なので、対数にして累積の最大で 1 度に求める
  上限を越える標本は 1 つも出ず、塊の切り方に依らず同じ音になる（前の音は戻る速さの 10 倍読む）
  積む位置は音量とフェードの後（`fixed.LAST_KINDS` 前に積むと後の音量で上限を越える）
  上限はトラックの音量と定位の倍率を引いた値（`auto_fix.limiter_ceiling` トラックの音量はクリップの
  エフェクトの後に掛かる） 前に積んだリミッターの上限も同じ倍率を足して、測った山と同じ所で比べる
  その上限は上げる量だけを止め、下げる理由にはしない（`loudness_gain` の `raise_ceiling` 測った山は
  混ぜた音の物で、静かなクリップの低い上限で全体を下げると音量が大きく下がる）
  抑えた後と、前に積んだリミッターを通る音を動かした後は、音量が掛けた量どおりに動かないので、
  `reached` は言い切らず測り直しを頼む 切ってあるリミッターが末尾に無ければ外して末尾へ積み直す
  人の整えたリミッターが積んであれば、測った音がもう抑えた後なので抑えない（重ねると上限を越える）
  1 本でも人の物があれば抑えない 後から足したクリップに引かれると、前のクリップだけが重ねて潰れる
  そろえたときの形のリミッターだけなら外して測り、抑える前の音から数え直す（#494 次の節）
  検査の直し方も、まだ積んでいなければ `normalize_loudness` を勧め（`auto`）、積んだ後は尋ねる
  抑えるかは `Preferences.loudness_limiter`（既定は入り 山の立ち上がりを残したい音楽の作品は切る）
  人の〔音量を基準にそろえる…〕の窓にも同じ選びを出した（初めの値は設定 窓で変えた値はその 1 回だけ）
  積む命令は `ai/auto_fix.py` の `limiter_commands` の 1 か所で、AI と人が同じ物を通る
- **書き出しのビットレート** 12 Mbps 決め打ちの既定は、1〜2 Mbps の素材を 7 倍にした 既定を
  置いた素材に合わせる（`encode/choices.py` の `BitrateChoice` ファイルの大きさを長さで割り、作品の
  大きさと fps の比で直して 1.25 倍 下限 2 Mbps 一番高い素材に合わせる） 上限は
  `Preferences.export_bitrate_mbps`（既定 12） 合わせるかは `export_bitrate_auto`（既定は入り）
  書き出しの窓の初めの値と AI の書き出しの既定が同じ物を通る
- **字幕の時刻の確かめ** `check_output` の `subtitle_timing` は、出ている字幕の行を #426 と同じ寄せ方で
  声へ寄せた時刻（本人の設定のずらしを足す）と比べ、頭か終わりが 0.25 秒以上離れた行を返す
  語ではなく行と波形で見るので、語の時刻が無くても調べる 波形がまだの音の行が 1 つでもあれば
  調べたことにしない 本人が声に合わせないと決めていれば調べない 焼き込んだ文字は元の行とは別に動くので、
  実際に映る範囲を、寄せた時刻をタイムラインへ投影した所と比べる（行だけを直して文字が残ったずれも拾う） 直し方は `retime_subtitles`
  （焼き込んだ字幕と人が直した行は尋ねる 焼き直しが要るか、わざとの時刻かもしれない）
- **言いよどみ** 無音は詰めても「えーと」が残った AI の道具 `cut_fillers` は字幕の語の時刻から
  言いよどみ（`core/fillers.py` 字幕の整形の既定から驚きの「えっ」を外した物）を探し、無音カットと
  同じ命令で詰める 語は束ねて比べる（Whisper の日本語の語は 1 字ほど） 字幕起こしは言いよどみを
  書かないことが多く、書かなかった物は探せない（道具の説明と指示の文にも書いた） 文言は返さない
  （字幕と文字の同意の外で本人の文を渡さない）
- **定点の映像のつなぎ目** 三脚で据えた話し手は、クロスフェードでは人が跳ぶのが重なって見えて
  隠れない 指示の文と `smooth_cuts` の説明に、同じ構図が続く映像は `zoom` を選ぶよう書いた
  （構図が同じかは AI が preview_frame で見て決める 自動で選ぶ作りは、評価で足りないと分かってから）
- **確かめの箱が多い** 1 本の編集で 41〜75 回出た 確かめの箱に〔この指示の間は許可〕を足した
  （`EditorBridge.allow_turn` 指示の始まりと終わりで下ろす） 道具ごとの〔以降は確認しない〕では
  道具の種類の数だけ押すことになる 取り消せない操作・外へ送る物・グループを解く前の問いは出る
  〔変更を自動で承認〕を入れた状態で始めるかは `Preferences.ai_auto_approve`（既定は切）
- **文字認識の部品** AI 連携の導入（`AI_PACK`）の追加分に、画面の解析（`VISION_PACK` 25 MB ほど）を
  入れた 導入の欄の印は既定で入り 入れ終えたら画面の解析の印を付け、顔の検出のモデルも落とす
  （`FeaturePack.extra_pack`） AI が画面の文字を読もうとして部品が無く、人が設定の窓を探した
- 見どころの選び（笑い声の信号が取れず字幕に頼った）は、評価（#345）の「見どころを選ぶ」課題で測る
  （[evaluation.md](evaluation.md)）

### 2 回目の通しの確かめで分かった仕上がりの問題（#494）

59 分・360p の話し声の配信から、AI に切り抜き（約 4 分半）と要約（約 10 分）を作らせて見つけた

- **音量が届かない** -14 LUFS の頼みが -15.4 と -16.6 に止まった 訳は 3 つ
  - 抑える上限の 6 dB が足りない（要ったのは 8.1 と 9.8 dB） 既定を 12 dB にし、
    `Preferences.loudness_depth`（6・9・12）で選べるようにした 抑えるのは届くのに要る量だけ
  - 抑えて下がる分（0.6〜0.8 LU）を見込んでいなかった 音量の検査が 5 ms ごとの大きさと山
    （`engine/checks/loudness.py` の `Dynamics`）を残し、リミッターと同じ式（`effects/limiter.py` の
    `reduction`）で抑えた後の音量を見積もって、掛ける量を二分で決める
    同じ 2 本を本物のミキサで測って -13.95 と -13.95、山は -1.0 dBFS
    見積もりはクリップの頭で絞る量の持ち越しを切る（ミキサがクリップごとに掛けるため）
    抑えた後の音量は増える一方とは限らない（相対ゲート） 上端で届かなければ 1 dB おきに下から見る
    どの点も届かなければ一番よかった点の前後を 0.02 dB まで詰める 離れた山の幅 1 dB 未満の範囲は拾わない
  - 重なって鳴る音（声と BGM など）は、混ぜた音を 1 つのリミッターとして見積もると外す（抑えるのは
    クリップごと） 検査が重ならない組ごとの大きさと山も覚え（`engine/checks/sound_lanes.py`）、
    組の二乗と組どうしの掛け合わせ（相殺の具合）から和を見積もる 見込むだけだと抑えた音どうしの和が
    割れる（BGM で 1.097）ので、和が上限に、届かなければ -0.1 dBFS に収まる所までリミッターの上限も
    下げる（`ai/loudness_plan.py`） 下げた分も深さに数え、それで今より小さくなるなら下げずに知らせる
    下げて置いた値は欄に無い `fitted_ceiling` へ控える 上限がその値のままならそろえた物として掛け直す
    同じ切り抜きに合成の音を重ねた実測: 前は見込まずに -15.05 LUFS
    今は BGM 3 通りと打楽器で -13.94〜-13.96、山 0.89〜0.989、音割れ 0 件、2 回目は何も変わらない
    AAC 192k へ圧縮した後の山は -1.01〜-0.27 dBFS（4 倍で補間） 頭打ちは 0
    組に分けるのは音量をそろえるときに、重なり・定位・音量で止まる所のずれがある形だけ 4 分半で測る時間が 6.3 → 9.4 秒
    見積もりの誤差は実素材で測って 0.1 LU 以内（逆相の重なりだけ 0.16 LU どれも小さめに外す）
    見積もりと深さは、リミッターの見る所（トラックの音量と定位の前の山）と、実際に置ける上限
    （`effects/limiter.py` の `ceiling_before_fader`）で数える 重なり・定位・音量で止まる所がずれる形は
    組に分けて測る（重ならなくても 1 組） リミッターの上限の欄は -20〜+20 dB 0 dB を越える値は、
    音量を下げたトラックで書き出しの止まる所をそろえるために置く（#499 0 dB で止めていたときは -6 dB の
    トラックの声が -17.19 LUFS に止まり、広げて -14.98 次はクリップの音量の欄の上限 400% で止まる）
    欄の範囲で止まり、そこまで抑えて小さくなるなら抑えずに山の手前まで上げる
    音量・定位・重なり・逆相・上限・深さを無作為に組んだ 880 通りを 3 回ずつ掛け直して、返事と実際の音は
    0.4 LU 以内で合う（外れの最大は 0.37 ゲートで量どおりに動かない静かな音）
    測った後の見積もりは 3 時間分で 1.6 秒、重なりがあると 3.6 秒かかる 画面のスレッドでは回さず、
    `ai/loudness_plan.py` の `PlanJob` で裏へ出す（#497） 人の道は終わりを知らせで受け、AI の道は
    `Pending` で AI のスレッドが待つ どちらも当てる直前に、作品が測ったときのままかを確かめ直す
    回している間の画面のスレッドの遅れは最大 3 ms（重い所は numpy が GIL を離す）
    組が 4 を越えるか、人のリミッターがあるか、トラックの音量で上限の範囲を越える物は見込まない
    深さは混ぜた山と組の山の高い方で数える（逆相では組の山が高い） 和の上限は 100 ms に満たない末尾も見る
    抑える量が 0 になった掛け直しでも、前に下げた上限は戻す（外して測った音量と書き出しが食い違う）
  - 2 回目から上がらなかった そろえたときの形のリミッター（末尾に 1 つ・上限と戻る速さが同じ・
    動かない `auto_fix.redoable_limiters`）は切って測り、抑える前の音から数え直す 重ならない
    人が値を変えた物は外さない
- **語切れの見逃し** 文節の端の遊び 0.08 秒が、0.16 秒しかない端の語の半分を覆った 端の語が短ければ
  真ん中（下限 0.06 秒）から内側を語の途中と読む 狭めるのは語を落とす向きだけ（入りは頭、出は終わり）
  文節の全部が 0.16 秒以下なら向かいの端も 0.06 秒に狭める 寄せた先も語の中なら切り所として勧めない
  勧める切り所（`cut_points`）も、声が続く所で語の中に当たれば語の端へ寄せる 寄せないと、勧めた
  とおりに切った所を検査が語切れと返し、AI が直しの輪に入る
  実物で数えた結果: 2 本の切れ目 89 か所から本物の 1 か所だけを返す 勧める切り所のうち語切れと
  読む物は、素材 3 本の 2148 点で 81 → 6
- **書体に無い字** Qt が黙って代わりの書体の標準の太さで描き、太い書体ではその字だけが細く浮いた
  検査の `missing_glyph` と設定パネルの添え書きで知らせる（`engine/glyphs.py`） テキストの
  「無い字の太さをそろえる」（`match_fallback`）で、足りない太さの分だけ代わりの字に縁を足す
  送り幅は変えない 既定は切（保存した作品と、代わりの細い字で測って合わせた互換の見た目を
  変えない） AviUtl2 の組み方には掛けない タイマーは書式の字で調べ、倍速のシーンで飛ばされて
  映らない字は数えない シーンの中の字（はみ出しも）は set_param が届かないので人へ渡す
- **小さく入る動画** 360p が 1080p の作品に 1/3 で入る 画素で置く既定は変えない（YMM4・AviUtl と
  拡大率の意味をそろえる） 縦も横も画面の 9 割に届かない動画は、置いたときのステータスバーと
  設定パネルの〔画面に合わせる〕、AI の `place_media` `import_media` の返事（`small`）で知らせる
  （`core/commands/fit.py`） 合わせるのは画素で置くのをやめる操作 静止画は知らせない
  ステータスバーの知らせは解析の終わりの知らせで上書きしない 失敗の訳と重なれば合わせ方を先に書く
  （編集画面で確かめると、新しい素材では数秒で消え、失敗の長いパスに押されて画面の外へ出ていた）

### Rust で部品を書く（#607）

CPU で重い処理（音の加工・粒や雲のような生成物・ファイルの読み書き・外の AI との通り道）は Rust で
書ける 描画は今の GLSL のまま（案 A 本人の決定 2026-12-16） Rust は PyO3 の拡張モジュール 1 つに
まとめ、Python から関数として呼ぶ 速さの目安は #607 の表（リミッターは numpy の版の 1/10 ほど）

置き場

| 所 | 中身 |
|---|---|
| `native/Cargo.toml` `Cargo.lock` | crate（`sashimono-native`） 依存の版はロックで留める |
| `native/rust-toolchain.toml` | 組む Rust の版 開発機・CI・配る zip で同じ版の標準ライブラリを積む |
| `native/src/lib.rs` | 拡張の入口 機能ごとのモジュールの `register` を呼ぶだけ |
| `native/src/<機能>.rs` | 機能 1 つ（`limiter.rs` `memory.rs` `safe_io.rs` など） 計算は純粋な Rust の関数、Python の口は `#[pyfunction]` |
| `native/src/buffers.rs` | numpy の配列を Rust の切れ端として読み書きする共通の部品 |
| `src/sashimono/native/__init__.py` | Python 側の薄い包み 呼ぶ側はここの関数だけを使う |
| `src/sashimono/native/_ext.pyi` | 拡張の型の写し（mypy strict が読む） |
| `src/sashimono/native/_ext.pyd`（`.so`） | `tools/build_native.py` が組んで置く リポジトリには入れない |

組み方

```
.venv\Scripts\python.exe tools\build_native.py
.venv\Scripts\python.exe tools\build_native.py lint
```

1 行目は変わっていれば組む（verify の最初の段） 2 行目は rustfmt・clippy -D warnings・使用許諾の一覧を見る

- maturin で wheel を組み、中の拡張 1 つだけを `src/sashimono/native/` へ取り出す 本体の包みの組み方
  （hatchling）は変えない 本体を maturin で組むと、版の出どころが `Cargo.toml` と `__init__.py` に分かれる
- `.venv` へ `maturin develop` で入れない worktree は本体の `.venv` を分け合うので、1 つの木で組んだ拡張が
  ほかの木の試験に読まれる `src` の中へ置けば、verify が先に読ませる `src` の物が読まれる
- 組むかは `native/` のファイル（`target` を除く）の sha256 で決め、組んだときの値を `_ext.stamp` に残す
  Rust を直して組まずに pytest だけを走らせると、`tests/test_native_build.py` が古いと言って落ちる
- abi3（Python 3.12 以上で同じ 1 つの拡張）で組む 開発機と CI の Python の版を変えても組み直さずに済む
- Windows は Rust の拡張を開いたまま置き換えられない 組み直すときは、その木で動かしている Sashimono や
  Python を閉じる
- `pip install -e .` を worktree で打たない 分け合う `.venv` の本体の置き場が、その木へ書き換わる

関数の足し方（#610 のファイルの書き換え・#611 の外の AI の通り道・#612 のメモリの測り方も同じ形で足す）

1. `native/src/<機能>.rs` を作る 計算は `#[pyfunction]` から分けた純粋な Rust の関数にし、`register` で
   Python へ出す関数を足す 名前は `<機能>_<動き>`（拡張の中は平たく並ぶので、頭で機能を分ける）
2. `native/src/lib.rs` に `mod <機能>;` と `<機能>::register(module)?;` を足す
3. `_ext.pyi` に型を書き、`src/sashimono/native/__init__.py` に包みの関数を足す 呼ぶ側は包みを使う
   拡張は包みの関数の中で `import sashimono.native._ext as _ext` で読む（呼んだ時に初めて読む）
   名前と引数が写しと食い違うと `tests/test_native_build.py` が落ちる
   クラスを出すとき（#611 の通り道の `IpcListener` など）は、写しにクラスを書く 試験は作るときの引数と
   公開の関数ごとの引数を照らす 拡張が返すだけで作れないクラスには `__init__` を書かない
   OS ごとに中身が違う機能は `native/src/<機能>/mod.rs` に Python の口を置き、`windows.rs` と `unix.rs` に
   同じ形の部品（同じ名前の型と関数）を書いて `#[cfg]` で選ぶ（#611 の `ipc`）
4. 前の Python の版があるなら、比べる間は消さずに `<名前>_numpy` のように残し、同じ入力で同じ値になる
   試験（hypothesis で範囲の端まで）と、`tools/bench_native.py` の項目を足す 速くならなければ移さない

書き方の約束

- 配列は C の並びで連続した物だけを受ける 包みの側で `np.ascontiguousarray` を通し、出力は numpy に
  作らせて（`np.empty`）Rust が書く Rust の側で大きな物を作ると tracemalloc に映らず、メモリの山の
  比べが当てにならない
- 重い計算は GIL を放す（`py.detach`） 放さないと、計算の間は画面の係が Python の行を進められない
  放した後は `buffers::Area` で場所だけを渡す 入力と出力が重なる配列・読み出し専用の配列は断る
- 起動で拡張を読まない（`tests/test_native_build.py` が起動で読むモジュールを読んで確かめる）
- Python の例外へ変えられない失敗（panic）は書かない 範囲の外の値は `PyValueError` で返す
- crate は Windows・Linux・macOS の 3 つで組める物だけを選ぶ（#608 #609 で ほかの OS へ広げる）
  OS ごとに違う所は Rust の `#[cfg(...)]` で書き分け、Python の側に分かれ道を作らない
- `unsafe` には `// SAFETY:` で守っている約束を書く

crate を足す・上げる

- `native/Cargo.lock` を直したら、`THIRD_PARTY_NOTICES.md` の Rust の表（crate・版・使用許諾・積み方）を
  直す 拡張に組み込む crate（通常の依存を辿れる物）は `tools\build_native.py licenses` で使用許諾の写しを
  `licenses/<crate>-<版>/` へ写す 前の版の写しは消す 表と写しが Cargo.lock と合わないと
  `build_native.py lint`（verify の段）と試験が落ちる
- ソースは `tools/collect_sources.py` が Cargo.lock の crate すべて（組み立てだけの物も）を crates.io から
  落とし、Cargo.lock の sha256 と照らしてソースのリリースへ添付する 配る拡張は本体と crate を 1 つに
  組み込んだ物で、組み直すには crate のソースが要る（GPL で配る zip の対応するソース）
- Rust の版を上げるときは `native/rust-toolchain.toml` と、表の「Rust の標準ライブラリ」の行と、
  `licenses/rust-<版>/`（https://github.com/rust-lang/rust の同じタグの `LICENSE-MIT` `LICENSE-APACHE`
  `COPYRIGHT` と、標準ライブラリが取り込んだ部品の表記 `COPYRIGHT-library.html` 最後の物はリポジトリに
  無く、rustup が入れた道具の `share/doc/rust/` にある）を一緒に直す
- 部品の一覧（SBOM）には、拡張に組み込んだ crate が `pkg:cargo/<名前>@<版>` で載る 拡張のファイル
  （`_internal/sashimono/native/_ext.pyd`）のハッシュは本体（一覧の頭）に載る

### パラメータ定義は 1 形式

自前のエフェクトも AviUtl の配布スクリプトも、同じ `ParameterSpec` に載せる
設定 UI の自動生成・プリセット・キーフレームがこれ 1 つで済む **新しい種類の
パラメータを足すときは、AviUtl の制御文字と対応が付くかを先に考える**

### 好みが分かれる所は、設定画面から変えられるようにする

**動きを勝手に決めない** 人によって答えが変わる項目は、決め打ちにせず
設定（`表示 → 設定…`）に出す 実装する前に「これは全員にとって同じ答えか」を
1 度考える

答えが分かれるのは、たとえばこういうもの

- 自動で何かが変わる（大きい素材でプレビューの画質を落とす、など）
  速さを取る人と画質を取る人がいる
- 速さと品質の釣り合い（控えの大きさ、先読みの量）
  機械の速さで答えが変わる
- 見た目の好み（表示する単位、色、並び順）
- 操作の癖（確認を出すか、どこまで自動で進むか）

決め方

1. **既定は、知らない人が困らない側にする** 何も設定しない人が一番多い
   自動で軽くする側を既定にして、嫌な人が切れるようにする
2. 置き場は `ui/workspace.py` の `Preferences`
   プロジェクトではなく**本人と機械**に付く（同じプロジェクトを速い機械で
   開いたら等倍で見たいことがある） プロジェクト設定と混ぜない
3. 壊れた値で起動を止めない 項目ごとに既定へ戻す
4. **測った値があるなら、設定画面にも書く** 「なんとなく軽くなる」ではなく、
   どれを選ぶと何 ms になるのかを見て選べるようにする
5. 切ったら本当に止まることを試験で押さえる 切っても効いたままなら、
   設定がある方が質が悪い

### 画面の色はテーマから取る

画面の色は暗い・明るい・Windows の設定に合わせる、から選べる（`Preferences.theme` 既定は暗い）
切り替えは再起動なしでその場で効く 色をその場で書くと、そこだけ前のテーマのまま残る

- 色は `ui/theme.py` の `Colors` に足し、明るいテーマの値を `_LIGHT` にも書く（片方だけだと試験が落ちる）
- 自前で描く所（タイムライン・グラフ・波形など）は描くたびに `Colors` を読む 切り替えると
  `Colors` の **QColor の中身を書き換える**ので、先に受け取って持っている色も一緒に変わる
  `QColor(Colors.X)` で写してから変えるのはよいが、`Colors.X` そのものを書き換えない
- 部品ごとのスタイルシートに色を書くときは `themed_style(部品, lambda: f"...")` で当てる
  `setStyleSheet(f"...{Colors.X.name()}...")` と書くと、その時の色が文字列に残る
- 色を焼き込んだ絵や HTML（再生ボタンの印、会話の欄、素材一覧の印）は `theme_signals().changed`
  につないで作り直す つなぐのは部品の関数にする（lambda だと部品が消えても外れない）
- 色をその場で書いてよいのは、地がテーマで決まらない所だけ（プレビューの映像の上に重ねる枠、
  色の見本の文字など） `tests/ui/test_light_theme.py` の `_FIXED_COLORS` に理由と一緒に足す
- 足した色は、文字なら地との比 4.5、線や印なら 3 以上にする（同じ試験が WCAG の式で見る）

### 狭い画面でも崩さない

1366x768 と 1280x720 のノート PC で、窓を画面いっぱいに広げて使えること 窓の最小の幅は
パネルの最小の幅の和で決まり、1 つでも広い部品があると窓が画面からはみ出す（β の前は 1367
画素あり、1366 の画面で設定パネルの「100.00 %」と見出しの ✕ が欠けた）

- ボタンを横 1 列に並べない 狭いパネルでは折り返す（`ui/flow_layout.py` の `FlowLayout`）
- 選択肢の長さ（素材・書体の名前）でコンボボックスの最小の幅を決めない（`narrow_combo`）
- 数値欄の幅は決め打ちにせず、範囲の端の値と単位から決める（`TrackEditor.number_width`）
- 設定パネルは横に巻物にしない 中身が欠けずに入る幅をパネルの最小の幅にする
- プレビューの下の帯は、狭いときに全体の長さと「再生品質」の名前を丸ごと隠す（縮めて欠けさせない）
- 初めて開いた窓は画面の使える広さに収める（`main_window.initial_size`）
- 高さも詰める 書体の行の高さで窓の最小の高さは変わる（GitHub Actions の Windows では手元より
  84 画素高く、1280x720 の中身 640 を超えた） タイムラインの最小は目盛りとトラック 1 本ぶん、
  AI のパネルの会話と入力の欄の最小は行の数で決める 試験は 640 より 100 画素低いことを求める

`tests/ui/test_narrow_window.py` が、本番のスタイルシートを当てた窓を 1366x688 と 1280x640
（画面からタスクバー 48 と題名の帯 32 を引いた中身）、それと窓の最小の幅で開き、部品が
重ならないこと・数値と ✕ が欠けないことを見る Windows の見た目とオフスクリーン
（`QT_QPA_PLATFORM=offscreen` 書体の幅が違う）の両方で通す 2026-10-02 に測った窓の最小の
幅と高さは、Windows の見た目で 1001x416、オフスクリーンで 1166x366

### 半透明の重ね合わせはプロジェクトの設定

AviUtl2 と YMM4 は、半透明の絵を sRGB で符号化した値のまま混ぜる（黒の上に 50% の白で 128）
光の量（リニア）で混ぜると 188 になる どちらで混ぜるかは `ProjectSettings.blending` に持ち、
`プロジェクト設定` から `SetBlending` で変える（Issue #65） 作品の見た目そのものなので、
本人の好み（`Preferences`）ではなくプロジェクトに付ける 別の機械で開いても同じ絵にするため

- 新しく作るプロジェクトは sRGB 読み込んだ AviUtl・YMM4 の素材が同じ明るさで出る
- 項目の無いファイル（形式の版 2 まで）はリニアで開く そのころはリニアで描いていたので、
  既定で開くと保存したときより半透明の所が暗くなる
- 設定に従うもの: クリップの重ね合わせ・不透明度（フェードの効果も不透明度を下げるだけなので
  同じ）・合成モードの不透明度の効き方・入れ子のシーン・切り抜き・画面の写し取り・書き出し
- 設定に関係なく sRGB のもの: 合成モードの色の式、YMM4 の場面切り替えのフェード
  （どちらも実物で測って合わせてある）、文字の影と縁（文字の絵を作るときに 8bit の sRGB で混ざる）
- 設定に関係なくリニアのもの: エフェクトの中の計算（ぼかし・グローなど） 合成先のキャンバスを
  エフェクトへ渡すときは、符号化を戻してから渡す（`EffectProcessor.canvas_encoded`）

エフェクトの中までは切り替えていない 後光・やみおちエフェクトは合成の切り替えだけで
YMM4 との差が大きく縮み（83.7 → 66.6、13.2 → 2.6）、中を sRGB にした場合と比べる
書き出しがまだ無いため 推測で変えない

### 版の出どころは 1 か所

`src/sashimono/__init__.py` の `__version__` だけ `pyproject.toml` はここから読む
2 か所に書くと、配った版と中身の版が必ずずれる

### 本人の置き場の名前は 1 か所、旧名は印で囲む

設定・退避・キャッシュ・導入した実行環境の場所は `src/sashimono/core/userdirs.py` から取る
`%APPDATA%` などを各所で直に組み立てない 改名で置き場の名前を変えたときに、
引き継ぎの側と食い違う

改名前の名前（古い拡張子・形式名・置き場）は、読む側と引き継ぐ側にだけ残す
その範囲は「旧名を残す」の印の行で囲む（印の後ろに `: ここから` と `: ここまで`、
ファイルごと残すときは `: このファイル全体` を付ける 書き方は `core/io/serialize.py` を見る
ここに印そのものを書くと、この文書まで一括置換から外れる） 名前を一括で
置き換える道具はこの範囲を飛ばす 囲まずに書くと、一括置換で新しい名前に書き換わり、
改名前に保存した作品が開けなくなる（`tests/test_legacy_names.py` が落ちる）

### ファイルは書いてから置き換える

設定・プリセット・プロジェクトなどを書くときは `core/io/atomic.py` の `write_atomic` を使う
仮のファイルの名前（`<名前>.<印>.writing`）を書き手ごとに分け、失敗したら片付け、落ちて残った
古い物は次に書くときに消す 自分で `<名前>.writing` を作って置き換えると、2 つの窓が同じ
ファイルを同時に書いたときに仮のファイルを取り合い、保存が落ちるか中身が混ざる（#304）
文字ではない物（見本の絵の PNG など）は、手元でバイト列にしてから `write_atomic_bytes` で書く
大きなファイル（書き出した動画）を別の所から写すときは `copy_atomic` 仮のファイルは必ず
新しく作る（同じ名前の物が先にあれば断る） 開いて上書きすると、先に置かれていたのが元の素材への
ハードリンクだったとき、素材の中身を書き換える
作る・名前を付ける・片付けるは、書く先のフォルダの手（`core/io/folder_pin.py` の `folder_of`）を
通す OS ごとの手段（置き換えない改名・誰も開いていない時だけ消す・錠）は Rust の
`native/src/safe_io.rs`（#610）が選び、Python の側は OS で分かれない

読んでから書き戻す所は、2 つの窓が互いの変更を消し合わないかを見る 消し合うなら
`held_for_update` の錠で守り、変えた所だけを重ねる（設定の `PreferenceStore.save`）
消し合ってよいなら、その理由を保存の所のコメントに書く

### 外から入る物の境目（#515）

人から渡る・外の AI（MCP）や CLI が渡す物は、どれも壊れているか細工してあると見なす
境目は次の 4 つ 読む所は、断るときに決まった 1 つの例外だけを投げる（受ける側はそれしか知らない）

| 境目 | 入口 | 断るときの例外 | 試験 |
|---|---|---|---|
| 作品の読み込み | `core/io/serialize.py` の `load_project` | `ProjectFileError` | `tests/core/test_project_file_hostile.py` `test_io_fuzz.py` |
| 持ち出し用パッケージの展開 | `engine/package/archive.py` の `open_package` | `PackageError` | `tests/engine/test_package_hostile.py` |
| 互換の読み込み | `compat/aviutl/exo.py` の `load_exo` と `compat/ymm4/template.py` の `load_template` | `ExoParseError` `Ymm4ParseError` | `tests/compat/test_exo.py` `test_ymm4.py` `test_compat_limits.py` |
| 互換の写す段 | `map_object` `map_template` | 例外を出さない（読めない値は既定へ戻す） | `tests/compat/test_mapping_fuzz.py` |
| プリセット・エイリアス | `PresetStore.load` `AliasStore.load` と `from_dict` | `ProjectFileError` | `tests/core/test_library_fuzz.py` |
| AI の操作の場所 | `ai/safety.py` の `writable_path` `readable_output` `openable_project` | `ToolError` | `tests/ai/test_safety.py` の `TestHostilePlaces` |
| 置いた言語パック | `core/i18n.py` の `read_pack`（`scan` は理由を付けて飛ばし、例外を出さない） | `PackError` | `tests/core/test_i18n.py` |

- JSON を読む所は `ValueError` と `RecursionError` を受ける `JSONDecodeError` だけを受けると、
  UTF-8 でない並び・4300 桁を超える数・深すぎる入れ子が素の例外のまま漏れる
- ZIP を読む所は `core/io/archive_errors.py` の `ARCHIVE_ERRORS` を受ける 圧縮の壊れ・暗号化・
  知らない圧縮方式は `OSError` でも `BadZipFile` でもない形で来る 所ごとに一覧を持たない
- まるごと読む物には大きさの上限を置く 作品は `PROJECT_SIZE_LIMIT`（パッケージの中の作品も同じ値）
  互換の読み込みは `compat/limits.py` の `FILE_LIMIT`（ZIP なら展開した中身 1 つごと） 値は手元の
  実物の配布物の一番大きい物の 50 倍を超えるように取った 超えた物は `OSError` で断り、棚は残りを続ける
- 値を壊して読ませる生成試験の壊し方は `tests/broken_values.py` の `mutate` を使う 値の検査を
  すり抜けた物が出す例外は `serialize.BROKEN_VALUE_ERRORS` にまとめ、作品・プリセット・エイリアスが共に使う
- YMM4 の長さ・レイヤー・フレームを整数へ直すときは `whole` を使う `int(number(...))` と書くと
  `NaN` や `Infinity` で落ちる `number` は壊れた値を記録へ残せるよう、非有限の値をそのまま返す
- 開く・展開するだけで、前からある作品や横のファイルを変えない 展開は新しいフォルダへ書き、
  失敗したら書きかけを消す 試験は前後でフォルダの中身を比べる
- 試験の素材は合成する（配布物は使わない） Hypothesis の例の数は 1 本あたり数十から百数十に抑え、
  CI の 1 ジョブを延ばさない

### Y 軸は上が正

テキストの位置・影のずれ・変形・マスク、すべて**正の値で上へ動く**
過去に変形とマスクだけ逆になっていて、配布エイリアスを描いて初めて気付いた
新しく座標を扱うものを足すときは、向きをテストで固定する

例外は次の 2 つだけで、どちらも**表示名に「下が正」と書く**

| エフェクト | 設定 | なぜ |
| --- | --- | --- |
| `brush_fill` | 模様の中心・ずらし・ノイズの位置と速さ | YMM4 のブラシの値をそのまま持つ |
| `particles` | 放つ位置 Y | YMM4 のパーティクルの値をそのまま持つ |

どちらも「YMM4 の設定をそのまま渡して同じ絵になる」ことを優先している
シェーダの中で画面の向きへ直すので、写す側で反転してはいけない

### 画素の値には印を付ける

プレビューの画質を落とすと（1/2・1/4）、合成そのものが小さくなる 位置・大きさ・ぼかしの強さの
ような**画面の画素で決める値**は、描くときに合成の画素へ縮めないと、プレビューだけ 2 倍・4 倍に
出る（Issue #151 書き出しは等倍なので正しい）

- エフェクトの数の項目は `TrackSpec` の単位が `px`（`px/フレーム` も）なら縮める 単位が違う
  画素の値（`px/秒` の速さなど）は `pixels=True`、単位は `px` でも画面の画素ではない物は
  `pixels=False` を書く 書き忘れは `tests/engine/test_preview_quality.py` が拾う
- シェーダの中に書いた画素の長さは `u_pixel_scale` を掛ける 1 テクセルずつ読む刻みのような
  バッファの細かさの話は掛けない
- テキストと図形は描く座標ごと縮める（`render_source_framed` の `scale`） 文字の中の制御文字の
  大きさのように、設定の欄に無い画素の値も漏れない
- AviUtl スクリプトは画面の画素のまま走らせ、返った位置と大きさを描く直前に縮める
  スクリプトの値はどれが画素かを定義から読めない
- プレビューの外枠とドラッグの換算も同じ割合（`canvas_scale`）を使う
- 縮めると 1 合成画素に満たなくなる物（画面 1 画素ずつの粒、細い縁やベベル）は、切り上げて
  1 合成画素で濃く塗らない 書き出しを縮めた絵では周りと平均されて淡くなる ノイズは覆う画面の
  画素の粒を平均し、縁取りと縁の反射は端数の割合で薄める（#173）

### 拡大した絵の縁と画面の端（#493）

変形は透明な地に置いた絵を地ごと拡大する 補間が地の透明を拾うので、画面いっぱいへ拡大した
素材の外周の 1 画素が 3〜4 割暗かった 今は縁の扱いを置き場所で分ける

- **画面の中に見える縁はなまったまま** YMM4 の拡大 200% の書き出し（`zoom-probe`）も縁が
  2 画素にまたがる（外 0.22・内 0.79 こちらは 0.25・0.75） ここをくっきりさせると互換が崩れ、
  回した縁がぎざつく
- **画面の端に掛かった縁だけ**、外の透明な画素を拾わないよう読む位置を内へ寄せる 端から
  半画素までは少しずつ寄せる（ズームの終わりで跳ばない） 絵の続きがある所は寄せない
  斜めの縁（90 度の倍数でない回転・傾き）には手を入れない
- 縁の場所は画素からだけでは読めない（半端な画素へ置いた絵は半画素ずれ、2 段目の拡大は
  なまった縁を受け取る） `effects/edges.py` が置いた所から数で追う 縁をまっすぐなまま
  動かすエフェクトを足したら `EffectDefinition.moves_edges` を付ける `u_object` は
  互換の都合で変形では動かないので使い回さない
- 変形の後ろに絵を動かす物（もう 1 つの変形・揺れ・ぼかし）があれば、その変形は縁に手を入れない
  硬くした縁が画面の中へ運ばれる 最後の変形がなまった幅ごと端を満たす 後ろにあっても縁を
  画面の端に残す物には `EffectDefinition.screen_before` を付ける（反転・切り抜き 色だけの物は要らない）
- `EffectProcessor.apply` の `screen` に画面の大きさを渡す 結果のバッファの端が画面の端に
  ならない道（焼き込みの作業場・後で回すか四角へ貼る絵）は `OFF_SCREEN` を渡す
- 入れ子のシーン・1 枚扱いのグループ・場面切り替えの場面は、それ自体が画面の大きさの絵として
  中でも補正する（外はもともとそこで切れる） 中でやめると等倍で置いたシーンに暗い外周が戻り、
  縮めて置いても、等倍の絵を入れた入れ子に無い暗い枠が付く
- YMM4 と AviUtl2 が、拡大した縁がちょうど画面の端に重なったときに描く値は測っていない
  （手元の書き出しに当たる見本が無い）

### クリップが最初から持つ欄と、置いたときの大きさ

YMM4 のアイテムと同じく、置いたクリップは 描画（反転 → 配置）と 音声（音量 → フェード）の欄を
印付きのエフェクト（`Effect.fixed`）で持つ 中身と並びは `core/commands/fixed.py` の 1 か所

- 付けるのは置く所すべて（素材の読み込み・テキストや図形・エイリアス・字幕の焼き込み・
  互換の読み込み） 互換の読み込みが写した配置や音量には印を付け、同じ種類を 2 つ並べない
  フィルタと場面切り替えは自分の絵を置かないので描画の欄を持たない
- 欄は列の末尾（YMM4 はエフェクトを掛けた絵を最後に置く） 位置を渡さずに足したエフェクトは
  最初の欄の前に入る（`AddEffect`）
- 既定のままの配置と反転は描かずに飛ばす（`EffectDefinition.idle_when`） 全クリップに付くので、
  通すと全クリップが中間のバッファを通る 実物のテンプレート 500 本の 1636 枚が、欄を付ける前と
  1 画素も変わらないことを確かめた
- 前の版のファイルは開いたときに欄を足さない 設定パネルは既定の値で見せ、触ったときに
  欄を足して値を入れる（1 回の取り消しで戻る）

置いたときの大きさは**素材の画素のまま**（拡大率 100% が素材の画素 YMM4・AviUtl と同じ
YMM4 は画像と動画で書き出して測った 下の「拡大率 100% の大きさを測る」）
クリップの `native_size` で持つ 素材を置いたときと互換の読み込みは真、項目の無いクリップ
（前の版のファイル）は画面に収める 真のときだけ保存に書くので、形式の版は上げていない
（前の版の本体は項目を捨てて開き、画面に収めて描く） 大きさは素材の解像度から出し、控えの
大きさやプレビューの画質に左右されない 設定パネルの描画の組の「画素で置く」で切り替えられる

### 素材の置き方の既定（#524）

クリップの右クリック〔この設定を素材の既定にする〕で、そのクリップとリンクした仲間から
置き方を素材（`MediaItem.defaults`）に覚え、次に置くとき（`core/commands/insert.py` の `_place`）の
初めの値にする 集める・当てる所は `core/commands/media_defaults.py` の 1 か所

- 覚えるのは固定の項目（反転・配置・音量・フェード）と、不透明度・画素で置くか・素材の頭のずれだけ
  ふつうのエフェクトは覚えない（一度だけ掛けたぼかしが、以後置くたびに付いてくる）
- キーフレームはクリップの頭の値で覚える 長さの違うクリップへ写すと動きが途中で切れる
- 音声の欄は音声ストリームごと 置いたクリップへ写すたびにエフェクトの ID を振り直す
- 頭のずれは全体を置くときだけ使い、そのぶん長さを縮める 素材の長さ以上のずれ・範囲だけを入れた
  素材・静止画には使わない
- 置いてあるクリップは変えない（場面ごとに位置を変えた立ち絵が全部同じ位置へ動く）
- 保存の形式の版は上げない 既定があるときだけ書き、前の本体は項目を捨てて開く（絵は変わらない）
  壊れた既定は捨てて作品を開く

作品をまたいで効かせるため、本人の置き場（`core/io/media_memory.py` 設定の置き場の
`media_defaults.json`）にも覚える 素材は中身（大きさと頭と尻の 1 MiB の SHA-256）で見分け、
場所や名前を変えても効く 読み込み（`MainWindow._import_probe`）で写し、作品の中で既に既定を
持つ素材は変えない 設定の「素材の既定をほかの作品でも使う」（`Preferences.media_defaults_global`
既定は入）で切れる 本人の置き場は取り消しの段に載らないので、消すのは素材一覧の
〔素材の既定を消す〕 AI の `set_media_defaults` は作品の中の既定だけを変え、本人の置き場には
触らない（アプリ自身の設定は AI は読むだけ #350）

入口は 3 つ どれも窓の `remember_media_defaults` と `clear_media_defaults` を通り、取り消し 1 回で
戻る・ほかの作品にも効くかは設定に従う、が同じになる

- タイムラインの右クリック〔この設定を素材の既定にする〕
- 素材一覧の右クリック〔素材の既定を消す〕
- 設定パネル（#556）の見出しの下（`ui/inspector/header.py` の `MediaDefaultsBar`） 素材を置いた
  クリップ（動画・画像・音）でだけ出し、既定があれば「既定あり」と〔素材の既定を消す〕を出す
  無ければ消すボタンは灰色 既定を覚えても消してもクリップは変わらないので、入口は欄の組み直しとは
  別に、窓がプロジェクトを渡すたびに素材を見て出し直す ロックしたトラックのクリップでも覚えられる
  （クリップは変えない）

#### 分類ごとの置くときの音量（#555）

設定の「エクスプローラー: 置くときの音量」（`Preferences.explorer_place_volumes` 効果音・BGM・
動画・その他 0〜200% 既定はどれも 100%） 登録したフォルダの中のファイルを読み込んだとき
（`_import_probe` エクスプローラーと AI の取り込みも同じ所を通る）、一番深い登録の分類の音量を
素材の既定の音量として付ける（`core/commands/media_defaults.py` の `volume_defaults`）

- その素材だけの既定（作品の中か本人の置き場）を覚えてあればそちらが勝つ 分類の音量は
  まだ決めていない物の初めの値
- 100% と音を持たない素材には何も付けない 登録の外のファイルも変えない
- 付けるのは読み込むときだけ 設定を変えても、もう読み込んだ素材は変わらない
- 付けた物は素材の既定そのものなので、素材一覧に「既定あり」を出し、〔素材の既定を消す〕で消せる
  （決め） 印を分けると、置くたびに音量が変わる訳が素材一覧から見えなくなる 消すと 100% で
  置くようになるが、本人の置き場には何も書いていないので、ほかの作品では読み込み直すとまた付く
  また付くのは、その素材だけの既定が本人の置き場に無いときだけ ほかの作品で使う設定を切って
  消しても本人の置き場の既定は残り、設定を入れ直して読み込むとそちらが勝つ
- 本人の置き場には書かない 分類の音量を変えたときに、前の音量が中身の見分けで残り続けないため
  〔この設定を素材の既定にする〕を選べば、その素材の既定としてふつうに覚える
- AI の `place_sound` は置いた音量（分類の音量）のまま置き、`volume_percent` を渡したときだけ
  変える `duck_audio` は `base_volume_percent` を省くとクリップの線の一番大きい値を基準に下げるので、
  30% で置いた BGM は 30% から下がる

### プレビューの 1 コマを編集の中で使う（#525）

止め絵には 2 通りあり、メニューの文言で分ける

- 〔このコマで止める〕（タイムラインの右クリック AI の `freeze_frame`） 映像のクリップを再生ヘッドで
  割り、後ろ側を `Clip.hold_at` でそのコマの絵に止める（`core/commands/still.py` の `FreezeFrame`）
  ファイルは作らない 止まるのはそのクリップの絵だけ リンクした音は一緒に割るが止めない
- 〔静止画を素材にする〕〔静止画をタイムラインへ置く〕（編集メニューとプレビューの右クリック AI の
  `snapshot_to_media`） 重ねた絵ごと〔静止画を保存…〕と同じ描き方で PNG にし、作品のフォルダの下の
  `stills` へ書いて読み込む 名前は `<作品名>_<タイムコード>.png`、あれば番号を足して前の物を
  上書きしない 保存していない作品では断る（アプリのキャッシュへ書くと、作品を移したときに素材を
  見失う） 書く・読み込む・置くは 1 段で、取り消しても PNG は残す（ナレーションと同じ #341）
  人のメニューは確かめの窓を出さず、AI は取り消せない操作として毎回確かめる 置く長さは設定の
  「静止画をタイムラインへ置く長さ」（`Preferences.still_seconds` 既定 5 秒）

### 置いたクリップの終わりの絵（#402）

素材を置いたクリップの長さは、コンテナの長さ（音と映像の長い方）をフレームへ切り上げた物
音の方が長い素材や、端数で 1 コマ増えた素材は、絵のクリップが映像の終わりを越える
越えた所はデコーダが何も返さないので、止めないと書き出した動画の終わりが黒くなった
（音が 0.4 秒長い素材で終わりの 0.4 秒、音が少しだけ長い素材で最後の 1 コマ）

- 置くとき（`insert_media` `place_media`）に、映像の終わりを越える絵のクリップへ
  `Clip.hold_at` を付け、越えた所を最後の絵で止める 止める時刻は互換の読み込みと同じ
  `held_at_end` で決める（映像の道の終わりの 1 刻み手前）
- 古い作品（形式 4 まで）の素材は映像の終わりを持たない 素材一覧から置き直す入口（一覧の
  「配置」・タイムラインへのドラッグ・AI の `place_media`）は、置く前に `with_known_video_end` で
  開き直して添える コマンドの中では開かない（取り消しとやり直しのたびに読み直すことになる）
  素材一覧の素材は書き換えない（互換の読み込みの `gather_media` と同じ）
- 映像の長さで切らないのは、音の終わり（話し声や BGM の尻）を黙って欠かさないため
  音のクリップは音の終わりまで残す
- 越えないクリップには付けない 付けると設定パネルに「絵を止める」と解除が出て、
  何を止めているのか分からなくなる
- 書き出しの範囲は `[頭, 終わり)` で、終わりのコマは含まない（クリップの `timeline_end` と
  同じ数え方） 黒いコマは範囲の数え方ではなく、置いたクリップが映像の終わりを越えていたため

### 別のプログラムを起こすときは窓を出さない

配る本体は窓を持たない（コンソールの無い）プログラムで、そこから ffprobe のようなコンソールの
プログラムを起こすと、そのたびに黒い窓が一瞬出る 前は素材の回転を読むのに ffprobe を
起こしていて、読み込み・再生・控え・字幕起こしのたびに窓が出た

- まず PyAV で読めないかを見る 回転は頭の 1 枚を復号した絵の `rotation` で読む
  （`engine/decode/probe.py` の `_display_rotation`）
- どうしても起こすときは `creationflags` に `CREATE_NO_WINDOW` を付ける（`runtime.py` の
  導入と同じ） 窓を見せたい物（Claude Code のログインの `CREATE_NEW_CONSOLE`）だけが例外
- アシスタントの `claude.exe` は Claude Agent SDK が起こし、印を渡す口が無い SDK の transport の
  部品が見ている `anyio` を、`open_process` に `CREATE_NO_WINDOW` を足す包みへ差し替える
  （`ai/console.py` #228） SDK のファイルは書き換えない 自前の transport を渡す口もあるが、
  渡すと SDK が繋ぐ前に整える所（`can_use_tool` の繋ぎ方・会話の再開）を通らなくなる
  SDK の中の作りが変わって差し替え先が無くなれば何もしない（窓は出るが会話はできる）
- 素材を調べた結果（`probe_media`）は場所と中身の印（更新時刻・大きさ・ファイルの番号・状態の
  変わった時刻・頭と尻の 128KB の要約）を鍵に覚える デコーダは作るたびに調べるので、覚えないと
  再生やシークのたびに素材を開いて頭の 1 枚を復号する 更新時刻と大きさだけだと、同じ大きさの
  別の素材で上書きして時刻を戻した物を見分けられない
- 印でも真ん中だけの書き換えは見分けられない（見分けるには全体を読むことになる） 使い回すのは
  読み込んだ後に素材を開き直す所（デコーダ・控え・字幕起こし）と割り切り、素材を読み込む操作
  （読み込み・ドロップ・テンプレートや .exo の素材・AI の読み込み）は `forget_probe` で捨ててから
  調べる 同じ素材を同時に何本ものスレッドから頼まれたら、開くのは 1 回で、ほかは待つ
  捨てると世代が進み、捨てる前に始まった調べは待たず、その結果も覚えない 世代を持つのは
  調べている最中の物がある場所だけで、調べ終われば消す（扱った場所の数だけ増え続けない）
- 回転は映像ストリームごとに読む 頭の 1 枚を待つ間に読むパケットは 256 まで 絵を出さない
  映像でファイルの終わりまで読まないため

### 動画の映像と音声を分けて置く

音声のある動画は、既定では映像と音声を別のトラックへ置く 音声が 1 本でも混合の方式で
2 つのレイヤーに分け、ゲームの録画（ゲームの音とマイクの声）のように音声ストリームが
2 本以上あれば音ごとに別のトラックへ置く（利用者の要望 レイヤー 1 に映像、レイヤー 2
以降に音） 前は 1 本目の音だけを置き、2 本目以降はタイムラインのどこにも無く鳴らなかった

- 混合の方式 置いたレイヤーに絵だけのクリップ（`audio_stream` が `None`）、その次のレイヤー
  から音ごとに音だけのクリップ（`show_picture` が偽）を並べる 次のレイヤーが埋まっていたら
  飛ばして後ろを見て、無ければ一番後ろへ足す（`core/commands/layers.py` の `layer_after`）
  間へ差し込むと、後ろのレイヤーの名前（番号）と並びが食い違う
- 分ける方式 音ごとに空いた音声トラックへ置き、足りなければ作る
- どちらも全部を 1 つのリンクの組にし、音のクリップはどれも固定の音量とフェードを持つ
  置くのは `AddTrack` と `AddClip` の列で、1 回の取り消しで全部戻る
- 波形は音ごとに解析して控える（`MediaAnalyzer` の鍵に音声ストリームの番号を持つ）
  前は素材だけを鍵にしていて、音声 4 本の動画を置くと 4 本の音のレイヤーがどれも 1 本目の
  波形になった どの音を鳴らすかは鳴らす所と描く所で同じ `heard_stream` から取る
  1 本目の控えの鍵は前と同じにして、前に作った控えを作り直さない
- 設定の「動画の映像と音声」（`Preferences.media_split`）で 1 本のクリップにまとめる前の
  置き方に戻せる（音声が 2 本以上あれば 1 本目だけ） 置く入口（ファイルのドロップ・読み込み・
  素材一覧からのドラッグと配置・AI の道具・ドラッグ中の目安）はどれも `insert_media` /
  `place_media` へ `split_audio` で渡す コアの既定は偽（まとめる） 入口が必ず設定を渡す
- 前の版の設定（`multi_audio` 音声が 2 本以上の動画だけの置き方）は読み替える 1 本目だけ
  （`first`）を選んでいた人はまとめる側になる 読まないと、更新しただけで置き方が変わる
- 互換の読み込み（YMM4・AviUtl）は分けない どちらのアイテムも 1 本で絵と音を持つ

### 混合の方式にエフェクトのレイヤーは無い

分ける方式には、フィルタを置くための映像トラック（名前が `FX` と番号 右クリックの頭に
「フィルタを置く」が出る）がある 混合の方式では持たない（利用者の要望 分けない方式では
普通のレイヤーに何でも置く）

- 「＋ トラック追加」は種類を選ぶメニューを出さずにレイヤーを 1 本足す 右クリックも
  サブメニューではなく「レイヤーを追加」を直に置く（利用者の要望 選べるのが 1 つだけの
  メニューは手間が増えるだけ）
- フィルタは普通のレイヤーへ置く 置き先は範囲に絵のある一番手前より手前の空いたレイヤーで、
  無ければ一番手前へ普通の名前（レイヤー N）で足す（`free_layer`）
- 前の版で作った `FX` と番号のレイヤーは普通のレイヤーとして扱う 名前も中身も変えないので、
  分ける方式へ変換すればまたエフェクトトラックになる（`is_effect_track` は映像トラックだけを見る）

### 設定パネルのキーフレームと初期値

- キーフレームはクリップの頭から数えたフレームで持つ 設定パネル・グラフエディタ・
  タイムラインの印のどれも、再生位置からクリップの頭を引いて渡す 前は設定パネルの ◆ が
  再生位置のまま打っていて、頭が 0 より後ろのクリップでは別の時刻に点が入っていた
- 数のスライダーの値の横に ◀ ◆ ▶（利用者の決定） ◆ は再生位置にキーを打つ・消す
  （再生位置がクリップの外なら押せない） ◀ ▶ は前後のキーへ再生位置を動かす キーの値は
  隣の入力欄で直す（再生位置のキーの値が変わり、無ければ打つ） ◆ は主の 1 本だけに当てる
- 初期値へ戻すのは行の名前のダブルクリック（数はスライダーのダブルクリックでも）
  数値欄のダブルクリックは数字を選んで打ち直すため、色のボタンは 1 回目の押下で色の窓が
  開くため、そちらは使わない キーフレームのある値は再生位置のキーだけを初期値にする
  （無ければ初期値のキーを打つ ほかのキーは残す 利用者の決定） 文字・ファイル・格子と
  「画素で置く」は戻さない（うっかり戻すと打った中身が消える・初期値が決まらない）
  ダブルクリックで戻すかは設定（`Preferences.double_click_reset` 既定は入）で切れる
- グラフエディタは選んだクリップに付いていく（キーのある最初の値を出し、上の欄で選び直す）
- クリップを割る（`SplitClips`）・無音をカットする（`RippleCut`）ときは、後ろの部分のキーを
  割った所を頭にして数え直す（`AnimatedValue.split_at`） またぐ区間には形を変えない点を足す
  （前は最後のフレーム、後ろは頭） 範囲の外に出たキーは捨てる 前はキーをそのまま写していて、
  後ろのクリップにも同じ位置付近に同じキーが入った
- スライダーのダブルクリックは、2 回目の押下をスライダーへ通し、動かさずに離したときだけ
  初期値へ戻す 押下を握りつぶすと、クリックの直後に押したまま動かす調整が効かなくなる

### 設定パネルに出す欄

- 今の値で使わない欄は出さない（`SourceDefinition.unused` 隠すだけで値は残す）
  図形は種類ごとに描く所が読む項目だけ（前は四角形にも星空・集中線・音声波形などの欄が
  60 近く並んだ） 場面切り替えは、向きを押し出しとスライド、動かす・手前にする場面を
  スライドと重ねる、イージングを進み具合を使う切り替え方のときだけ出す
- 場面切り替えは下の絵をそのまま入れ替えて描き、不透明度・合成モード・クリッピングを
  読まないので、描画の組を出さない
- 〔＋ エフェクト〕に並べるのは選んだクリップに効く物だけ（タイムラインの右クリックと同じ
  `effects_for_clip`） 音だけのクリップに映像のエフェクト、絵だけのクリップに「音」を並べない

### 設定パネルの選び替えと編集のたびの重さ（#429 #431 #432）

選ぶ・囲む・編集するたびの重さは `tools/bench_inspector.py` が実際の窓（`MainWindow`）で測る
操作のあとに溜まったイベント（消す部品の後片付けと描き直し）を流し終えるまでを 1 回とする

```
.venv\Scripts\python.exe tools\bench_inspector.py
```

- 囲んでいる途中は `TimelineView.selection_changed` を出さない（`set_selection(announce=False)`）
  離したとき（`announce_selection`）に 1 回だけ出す 離す知らせが来なかったとき（押したまま窓を
  切り替えた）のため、フォーカスが外れたときと次の押下でも出す 途中の選択を設定パネルに
  見せる意味は無いので、設定の項目にはしない
- グループの仲間はタイムラインごとに表にして引く（`TimelineView._group_members`） 1 本ずつ
  全クリップを舐めると、囲みで枠に入った本数×全体の掛け算になる
- 設定パネルは、欄の構成の指紋（`_layout_key`）が同じなら作り直さない 主のクリップが同じで
  当てるほかのクリップだけが変わったとき（Ctrl で足す・囲む）は値だけ入れ直す
- 構成が同じ別のクリップへ選び替えたときも作り直さない 欄はクリップ・エフェクト・縁取りの層の
  ID を覚えているので、欄を作ったクリップ（元）と今のクリップの ID を組にして入れ替える
  （`ui/inspector/alias.py` の `IdSwap`） 設定パネルは入れ替えたプロジェクト（今のクリップが
  元の ID を名乗る）を見て、外へ出す物（命令・ドラッグ中の途中経過・グラフエディタへ渡す在りか・
  触ったエフェクトの ID）は同じ入れ替えで今の ID へ戻す **外へ何かを出す口を足したら、必ず
  `self._swap.apply` を通す** 通し忘れると、選んでいないクリップへ値が入る 中を辿れない命令は
  `IdSwap.apply` が止める 見た目を保存する所（プリセット・エイリアス）は本当のプロジェクトから取る
- そのため、値を入れ直す手（`_refreshers` と `_refresh_values`）は欄に出す物を漏れなく
  入れ直していなければならない 入れ直さない物を足すと、選び替えた先で前のクリップの値が残る
  入れ直せない物（欄を出すかどうかを決める物）は `_layout_key` に入れる
- 向け直すときは打ち続けと欄の中の取り消しを捨てる（`TextEditor.forget_typing`） 残すと、
  前のクリップで打った分を戻す操作が今のクリップへの編集になる
- 作り直すときは、まだ画面に出ていない別の台へ組んでから 1 度で差し替える 出ている台へ
  1 つずつ足すと、足すたびに見た目（スタイルシート）を当て直す 中身の幅（`_fit_width`）は
  差し替えた後に測る 前は出す前の欄（まだ隠れている）を測っていて、最小の幅が効いていなかった
- 出しているクリップに関係しない編集（別のクリップを動かした・素材を足した）では値を
  入れ直さない（`_values_key` 主のクリップが同じ物で見出しも同じなら飛ばす）
- `themed_style` は今と同じスタイルシートなら当て直さない Qt は同じ文字列でも計算し直す
- 入力欄のキーの見張り（`TextFieldKeys`）はアプリ全体ではなく、フォーカスを受けた欄に入れる
  （`QApplication.focusChanged`） アプリ全体に入れると、マウスの動きや描き直しまで全部の
  イベントが Python を通る キーの知らせはフォーカスのある部品にしか来ないので取りこぼさない
- メディアプールは素材の一覧（`project.media`）とフレームレートが前と同じ物なら作り直さない

2026-11-06 に手元（Windows 11）で、直す前と後を 2 回ずつ交互に測った（ms 中央値 `--repeat 5`）

| 操作 | 直す前 | 直した後 |
| --- | --- | --- |
| 囲み 200 本・4 トラックの 1 回の動き（最大） | 69〜70（88〜95） | 1.6（2.5） |
| 囲み 2000 本を 2 本ずつ束ねた 1 回の動き（最大） | 93〜96（233〜241） | 3.5（8〜11） |
| 構成の同じクリップの選び直し エフェクト 0 個 | 75 | 3 |
| 同 エフェクト 15 個 | 315〜318 | 6 |
| エフェクト 15 個を選んだまま別のクリップを動かす | 24 | 3 |
| 素材 1000 本の窓でクリップを動かす | 27 | 6 |

構成の違うクリップへの選び替え（初めて選ぶ種類）は作り直すので、テキストだけで 45 ms ほど残る
（囲みを離したときの 1 回もこれ）

### 裏の処理と画面の取り合い（#440 #441 #442 #443）

映像の処理そのものは速い（FFmpeg と GPU が行う） 遅くなる原因の大半は、同じプロセスの
Python のスレッドどうしの GIL の取り合いだった 裏のスレッドが Python を動かしている間、
画面のスレッドは切り替えのたびに最大で切り替えの間隔（Python の既定 5ms）待たされ、
裏の処理の側も画面に足止めされる

#### 測る

`tools/bench_contention.py` が、裏の処理（控え・場面・サムネイル・波形・書き出し）を 1 つずつ
走らせながら、実際の窓（`MainWindow`）で画面の操作（選ぶ・空から選ぶ・種類を替える・再生位置・
拡大縮小・編集）を繰り返し、操作 1 回の時間と裏の処理の速さを、それぞれ単体のときと比べる
素材は ffmpeg で作る 250 コマごとのキーフレームの 1080p60（録画ソフトの既定）

```
.venv\Scripts\python.exe tools\bench_contention.py
.venv\Scripts\python.exe tools\bench_contention.py --busy-thread
.venv\Scripts\python.exe tools\bench_contention.py --busy-thread --switch-interval 0.001
.venv\Scripts\python.exe tools\bench_contention.py --onscreen --prefetch --jobs scenes scenes-process
.venv\Scripts\python.exe tools\bench_decode.py 素材.mp4
.venv\Scripts\python.exe tools\bench_memory.py --onscreen --media 3
```

- `--busy-thread` は Python を回し続けるスレッドを足す 先読みの走り係（共有した GL が要るので、
  画面を出さない測りでは作れない）の代わりの、上限の目安
- `--prefetch` は本物の先読みの走り係を回し続ける（`--onscreen` が要る） `scenes-process` のように
  `-process` の付いた処理は、同じ物を別のプロセスで走らせる
- 書き出しは GL が要るので `--onscreen`（窓が本物の画面に出る）のときだけ測れる
- 文字起こしは部品とモデルが別なので測らない

2026-11-08 の手元（RTX 5060 Ti 1080p60 60 秒 中央値）

| 条件 | スレッドで作る控え | 別のプロセスで作る控え | 選ぶ 1 回 |
| --- | --- | --- | --- |
| 単体 | 19.3 倍速 | 17.7 倍速 | 8.4 ms |
| 画面を操作しながら | 13.5 倍速 | 16.9 倍速 | 9.4〜9.7 ms |
| 同じ + Python の回るスレッド | 0.2 倍速 | 14.4 倍速 | 914 ms |
| 同じ + 切り替え 1ms | 1.4 倍速 | 16.9 倍速 | 149 ms |

#### 実際のプロジェクトで測り直す

1. `表示 → 設定…` の「画面の止まりを記録する」を入れる（環境変数 `SASHIMONO_STALL_WATCH=1`
   でも入る 数を書けばその ms を線にする）
2. いつも通りに使い、カクついたらその時刻を控える
3. 記録は `%LOCALAPPDATA%\Sashimono\diagnostics\stalls.jsonl`（設定の項目のツールチップに
   場所が出る） 1 行が 1 回の止まりで、長さ（`stall_ms`）・その間のごみ集め（`gc`）・止まった
   最中に写した全スレッドの呼び出しの並び（`samples`）が入る
4. 何が画面を止めていたかは `samples` の `MainThread` と、ほかに Python を動かしていたスレッドを
   見る `gc` に世代 2 の長い回があれば、ごみ集めが原因 本体のファイルは
   `sashimono/ui/inspector/panel.py` のように置き場ごと書く（同じ名前のファイルを見分けるため）
   止まりのたびのメモリ（`memory_mb` 載っている分と自分だけの分 Windows では作業セットとコミット）も入る
   測り方は Rust の部品（`native/src/memory.rs` #612）で、3 つの OS で同じ意味の値にそろえてある
   （Linux は `VmRSS` と `RssAnon`+`VmSwap` macOS は `resident_size` と `phys_footprint`
   意味の違いは `sashimono/memory_usage.py` の説明）
5. 数えるのは `tools/stall_report.py`（#455） 渡したファイル（省けばこの機械の記録）を読み、
   原因（ごみ集め・設定パネル・描画・タイムライン・裏のスレッド・その他・並び無し）ごとの
   回数・合計・割合と、その他の場所の多い順、止まりの間に Python を動かしていた裏のスレッド、
   メモリの初めと終わりを出す `--since` で時刻より後だけ、`--min-ms` で短い揺れを外す

```
.venv\Scripts\python.exe tools\stall_report.py 送ってもらった\stalls.jsonl --since 2026-11-10T09:00
```

利用者に頼むときの手順（#455）

1. 確認用の版で「画面の止まりを記録する」を入れる
2. 実プロジェクトで、停止中に動画を複数選ぶ（クリック・Ctrl+クリック・範囲選択・空いた所を
   押して選び直す）を 5 分ほど繰り返す
3. 続けて「ごみ集めの全体回を、手が止まってから回す」も入れて 2 をもう 5 分（始めた時刻を控える）
4. 両方を切って記録を送ってもらう 中身は長さ・ごみ集め・本体の関数の名前・メモリの数だけで、
   素材の名前や本人のフォルダは入らない（外の部品のファイルは名前だけ書く）

#### 作り

- 控えの作成は既定で別のプロセスで行う（`engine/worker.py` の `run_in_process`
  設定 `Preferences.proxy_process`） 子は `multiprocessing` の spawn で起こし、配布版では
  自分の exe が `app.main` の頭の `freeze_support` で子の役へ回る 進み具合・取り消し・失敗は
  管で親の係（`ProxyBuilder`）へ届き、今まで通り `JobBoard` が数える 親が落ちたら子は
  「やめて」の管が閉じたことで気付いてやめる 子を起こせない機械では、以後スレッドで作る
  起きた後に子が落ちた（素材のせいで FFmpeg が落ちた等）ときは失敗として数え、スレッドで
  読み直さない（読み直すとアプリごと落ちる）
- 配る zip の自己診断に「別のプロセスで走らせる」の項目がある 組み立てで `freeze_support` が
  抜けた・Defender が子を止めた、はここで分かる 子を起こすのは自分の exe なので、
  0.1.3 の pip のとき（自分を子として起こし、落とした物を書く流れで消された）と同じ見られ方を
  されないかを、リリースの段 6 の Defender の確かめで見る
- 子に渡すのは名前で import できる関数（`progress` と `should_cancel` を受ける）と pickle できる
  引数だけ `partial` を渡すと、子の仕事は `publish=` も受け取り、途中の値を親へ送れる
  （場面の解析が読み終えた所までの並びを AI へ先に渡すのに使う）
- 素材の解析（`MediaAnalyzer` 設定 `Preferences.analysis_process`）は、長い素材の場面（30 秒以上）
  と波形（5 分以上）だけを別のプロセスで読む（`PROCESS_MIN_SECONDS`） サムネイルはいつも
  スレッド 子の起動そのものは 0.1 秒だが、子の中で解析の部品（numpy・PyAV ほか）を読むのに
  0.8 秒かかるので、短い素材と取り合っても落ちない物は寄せない 起こしたままの子に仕事を
  渡し続ける形は入れていない 寄せるのは長い素材だけで、1 本に 1 回の起動で済むため
- 書き出し（画面の書き出しの窓・AI の書き出し 設定 `Preferences.export_process`）はいつも
  別のプロセスで行う（`engine/encode/export_job.py` の `export_anywhere`） 子は自分で
  `QGuiApplication` と GL を作る 子で GL を作れない（`GL_UNAVAILABLE_MARK`）・子を起こせない
  ときは、そのままスレッドで書き直す 書き出しの途中で子が落ちたときは戻さない
  始まるまでに 2.5 秒前後（GL とエンコーダの用意）かかり、その後の速さはスレッドと同じ
  自己診断の「別のプロセスで書き出す」（合否に混ぜない）で、配る zip の子が GL を作れるかが分かる
- エンコーダが使えるかの確かめ（`engine/encoders.py` の `usable_encoders`）も別のプロセスで行う（#464）
  駆動の壊れた機械では NVENC を開くだけで access violation でプロセスごと落ちたため 候補を
  1 つの子で順に試し、試し始める前に名前を送らせる 子が落ちたらその物を、`PROBE_TIMEOUT_S`
  （15 秒）を過ぎても終わらなければ固まった物を使えない物にして、残りを次の子で試す
  答えは起動中覚え、書き出しの子へは `ProbeMemory` で写す 書き出しの子は daemon で孫を
  起こせないので、使う候補は子を起こす前に親で確かめる 起動して 3 秒後に裏で確かめておく
  （`probe_in_children` 子を起こせなければ何もしない） 書き出しの窓は、答えをまだ覚えていないか確かめが
  走っている間は待たずに「確かめています」と出し、裏で確かめ終えてから並べる（`usable_encoders_now`）
  書き出しの子へ渡す写しは確かめと同じ錠の中で取る（`probe_and_remember`）
  書き出しと控えでは、子を起こせない機械ならこのプロセスで試す（前の作り） 落ちた物があると、書き出しの知らせに
  「再起動で直ることがある」と、表示 → 設定… の〔エンコーダを確かめ直す〕を出す
  4 つの候補を子で試して 0.3 秒 このプロセスで冷えた状態から試すのと同じくらい（2026-11-20 RTX 5060 Ti）
  自己診断の「別のプロセスでエンコーダを確かめる」で、配る zip の子が答えを返せるかが分かる
- 控えを作る順は、タイムラインで使っている素材を再生位置に近い順 → ほかのシーンで使う素材
  → 使っていない素材（`proxy_order`） 係は空くたびに今の順で次の 1 本を選ぶ 使っていない
  素材を「置いたときに作る」設定（`Preferences.proxy_unused`）もある
- 進み具合には残りの本数と、ここまでの速さ（素材の秒数 / 掛かった秒数）から出したおよその
  残り時間を出す 走り始めの 3 秒は見込みを出さない（素材を開く分と符号化器の用意で遅く出る）
- 画面のスレッドの側
  - 設定パネルは選び替えで外した欄を 3 つまで取っておき、同じ構成のクリップを選んだら
    組み直さずに出し直す（`InspectorPanel._park` `_unpark`） 空いた所を押して選び直すと
    外すときと選ぶときの 2 回組み直していた
  - 開いたプロジェクトと画面の部品は `gc.freeze` で自動のごみ集めから外す（開く・起動の後）
  - タイムラインとプレビューを触っている間は先読みを止める（`PreviewWidget.hold_prefetch`
    設定 `Preferences.prefetch_yield`） 手が止まって 300ms で戻る
  - Python のスレッドの切り替えを 1ms にする（設定 `Preferences.responsive_switch`）
  - ごみ集めの全体回（世代 2）を自動で走らせず、手が止まって 1.5 秒で回す設定がある
    （`gc_policy.py` `ui/idle_collect.py` 設定 `Preferences.gc_manual` 既定は切） 操作し続ける
    人のために 120 秒を過ぎたら操作の最中でも回す 実機の止まりの記録で世代 2 が多いと分かった
    ときに入れる（#455）

#### 先読みと重ねたときの裏の処理（#453）

`--onscreen --prefetch` で、本物の先読み（1080p60 を 3 枚重ね 0.5 秒ごとに貯め直す 3 枚は別の素材として
それぞれ読む）を回したまま測った（2026-11-11 RTX 5060 Ti 1080p60 60 秒 単体 → 画面を操作しながら 倍速）

| 裏の処理 | スレッド | 別のプロセス | 寄せたか |
| --- | --- | --- | --- |
| 場面の解析 | 9.7 → 6.8 | 8.9 → 8.9 | 30 秒以上を寄せる |
| サムネイル | 33.0 → 26.9 | 21.2 → 22.3 | 寄せない |
| 波形 | 153.7 → 102.6 | 40.4 → 43.4 | 5 分以上を寄せる |
| 書き出し | 2.5 → 1.1 | 2.7 → 2.2 | いつも寄せる |

Python を回し続けるスレッド（`--busy-thread`）を重ねると、スレッドの物は場面 1.6・サムネイル 2.7・
波形 2.7・書き出し 0.1 倍速まで落ちた 画面を操作しながらの書き出しは、選ぶ操作の最大が
スレッドで 405 ms、別のプロセスで 74 ms だった

#### 映像そのものの速さとメモリ（#454）

ffmpeg で作った素材（1080p60 250 コマごとのキーフレーム 10 分 と 4K30 3 分 どちらも
h264_nvenc）を `tools/bench_decode.py` で読ませた（2026-11-09 Core Ultra 7 265KF RTX 5060 Ti）

| 測った物 | 1080p60 | 4K30 |
| --- | --- | --- |
| 読むだけ CPU | 16.3 倍速 | 8.8 倍速 |
| 読むだけ NVDEC（CPU へ写すまで） | 7.2 倍速 | 4.5 倍速 |
| 読むだけ D3D11VA（同じ） | 5.1 倍速 | 2.8 倍速 |
| 控えの作成（別のプロセス） | 18.5 倍速 | 10.1 倍速 |

- 控えのデコードを GPU に寄せる案は入れない GPU のデコードは、縮めて符号化するために CPU へ
  写す分まで数えると CPU のデコードの半分以下だった
- 使っている範囲だけの控えも入れない 55 分の 1080p60 の控えは 18.5 倍速で 3 分ほどで、
  使っている素材の再生位置に近い物から作る（#441）ので、待つのは最初の数分だけ
- 4K を 2 枚重ねたプレビューは、控え（540p）があれば 1 コマ中央 3.6 ms・95% で 8.7 ms と
  60fps の予算に入る（`tools/bench_proxy.py --layers 2 --prefetch` 控えが無いと中央 17.4 ms）

メモリは `tools/bench_memory.py --onscreen --media 3`（文字 1322 本・エフェクト 4018 個）

| 段 | コミット | 作業セット |
| --- | --- | --- |
| 部品を読んだ | +210 MB | +137 MB |
| 空の編集画面（GL と画面の部品） | +448 MB | +232 MB |
| 1322 本・4018 個を開いた | +418 MB | +278 MB |
| 編集 200 回（履歴は 200 段まで） | +127 MB | +62 MB |
| 1080p60 を 3 本置いた | +384 MB | +347 MB |
| 先読みを 20 秒貯めた（既定 1024 MB） | +1521 MB | +373 MB |

- numpy（OpenBLAS）が論理コアの数だけ作業の領域をコミットしていた（20 本で 618 MB）
  パッケージの頭で `OPENBLAS_NUM_THREADS` を 4 にした（`sashimono.BLAS_THREADS`） 子のプロセスも
  1 本ごとに同じだけ取っていた
- 履歴のプロジェクトの写しそのものは画面を出さない測りでは 1 MB も増えず、増える分は
  描き直しの絵の控え 先読みの量は設定（先読みに使うメモリ）で変えられる

2026-11-08 に手元で、`main` と交互に 2 回ずつ測った（`MainWindow` 文字 300 本と映像 2 本 中央値）

| 操作 | 直す前 | 直した後 |
| --- | --- | --- |
| 何も選んでいない所から映像を選ぶ | 20.4〜20.5 ms | 6.2〜6.3 ms |
| 映像と文字を交互に選ぶ | 46.3〜49.4 ms | 7.0〜7.6 ms |

#### 版ごとに残して比べる（#513）

`tools/bench_history.py` が代表の測り 3 本を決めた条件で走らせ、版ごとの記録を残して同じ機械の
前の版と比べる 重さの出どころが違う物を 1 本ずつ選んだ（`bench_seek.py` デコードとシーク・
`bench_render.py` GPU の合成・`bench_timeline.py` タイムラインの描画） 書き出し・控え・画面との
取り合い（`bench_contention.py`）は 1 回が数分かかり、窓を画面に出す物もあるので入れていない

```
.venv\Scripts\python.exe tools\bench_history.py run
.venv\Scripts\python.exe tools\bench_history.py compare
.venv\Scripts\python.exe tools\bench_history.py compare --base 0.2.6 --target 0.2.7
.venv\Scripts\python.exe tools\bench_history.py show 0.2.7
```

- 3 本はどれも `--json` で同じ形の記録（`tools/bench_results.py` の `sashimono-bench/1`）を書く
  中身は条件・機械（CPU・コアの数・OS・GL を使う測りだけ GPU）・状態（測れた・飛ばした・落ちた）・
  項目ごとの標本と中央値と 95 パーセンタイル 機械の名前や利用者の名前は入れない
- 1 本ずつ別のプロセスで既定 5 回走らせ、回すたびに 3 本の順を巡らせる 1 本を続けて回すと、その間
  だけ重かったときに全部の回が引きずられる 記録は `%LOCALAPPDATA%\Sashimono\bench-history\<版>.json`
  （環境変数 `SASHIMONO_BENCH_HISTORY` で変えられる） 速さは機械で決まるので、リポジトリには入れない
- 比べるのは CPU・コアの数・OS が同じ記録だけ GL を使う測りは GPU も同じときだけ 条件が違う測りと、
  飛ばした回のある測りも比べずに理由を出す
- 項目ごとに回の中央値を並べ、中央から大きく外れた回を異常値として外す（外した値は報告に出す）
  外した後に 3 回以上残り、幅（最大 − 最小）/ 中央が 10% 以下なら安定と見る **退行の判定に使うのは
  両方の版で安定な項目だけ** 遅くなったと言うのは、比が 1 + 余裕（10% か両方の幅の和の大きい方）を
  超えたとき 揺れの大きい項目は「揺れが大きい（判定に使わない）」として並べる
- 落ちた回（終了コード・時間切れ・記録が読めない）は、飛ばした回（ffmpeg や GPU が無い）と分けて
  理由と一緒に出す 合成の測りは予算を超えると終了コード 1 で終わるが、記録が読めれば測れた回と見る
- `run` と `compare` は遅くなった項目があれば終了コード 1 落ちた・揺れが大きいだけでは 0
  比べる相手が無い（記録が無い・機械が違う）ときは `compare` は 2
- 版を出すときは、ほかに動いている物を止めてタグの commit で `run` を回し、前の版と比べる
  遅くなった項目が出たら、止めた中で測り直してから原因を探す 測りの道具はその commit の物を使うので
  （`--json` は 0.2.7 から）、記録は 0.2.7 から始まり、比べられるのは 0.2.8 から

2026-11-24 の手元（Core Ultra 7 265KF RTX 5060 Ti）で 5 回ずつ 2 度測った ほかのエージェントの試験を
並べて走らせている最中に測ったので、値そのものは版の記録に使わない 揺れの扱いを確かめた結果

| 測り | 2 度とも安定 | 揺れが大きい（幅） |
| --- | --- | --- |
| シーク | 1 秒間隔・8 秒間隔・控え 540p（2〜9%） | ─ |
| 合成 | グラデーションのテキスト・大きさの動くテキスト 2 つ（2〜6%） | シーン 1〜3 段（13〜30%）・単色のテキスト・動画 1 本・10 本 × エフェクト 2（どれも 1 度だけ 10% を超えた） |
| タイムライン | スクロール（3〜4%） | 全体を表示・ズーム（7〜25%） |

3 ms に届かない軽い項目は、重さの中では幅が 13〜30% まで広がり、判定から外れる 2 度の間で
安定な項目の比は 0.96〜1.03 倍で、どれも「変わらない」と出た

### テキストの縁取りの層

テキストは縁取りを順に並べた層として持てる（`GeneratedSource.strokes` #272 Photoshop の境界線と同じ考え）
層ごとにエフェクトも持てる（#273） 決まりは `core/model/stroke.py` と `effects/strokes.py` の 2 か所

- 並びの頭が一番上（字の塗りに近い側） 太さは層ごとに字の輪郭から数える（前の層の外からではない）
- 外側の層は字の塗りの下、中央と内側の層は塗りの上に、どちらも並びの後ろ（下の層）から描く
  外側の層を塗りの上にすると、層が 1 つの字の縁の滑らかな所が前と 1 画素ずれる
- 層を持たない字は前からの `border_width` `border_color` を外側・丸い角の 1 層として描く（前と 1 画素も
  変わらない 前の版の作品・エイリアス・プリセット・AviUtl の読み込みはどれもこの形）
  層を持つ字は前からの項目を読まない 層へ移すとき（`AdoptLegacyStroke` と、層の無い字への `AddStroke`）に
  前からの太さを 0 にする 残すと、層を全部消したときに前の縁がまた出てくる
- 層は 8 つまで（`MAX_STROKES`） 層の値とキーフレームは `ParamPath.of_stroke`、層のエフェクトは
  `AddEffect` などの `stroke_id` で指す（値の変更・キーフレーム・初期値へ戻すを層のために別に書かない）
- 保存の形の版は 9 前の版の本体は層を捨てて開き、層へ移した字は縁が消えるので「更新してください」で止める
- 層に掛けられるエフェクトは、層の絵だけで決まり時刻で変わらない物（`STROKE_EFFECT_KINDS`）
  層の絵は字の絵を作るときに 1 度だけ掛けて覚える（`_generated`） 時刻で動く物を許すと止まった字幕で動かず、
  動く物に合わせると毎フレーム作り直しになる 層のエフェクトが無い字は前と同じ 1 枚の道で描く
- 層のエフェクトはレンダラが GPU で掛ける（`ScriptEffectBaker.apply_within`） 層の絵は字の絵と同じ大きさで、
  広がる分（`pixel_reach`）は字の絵の大きさの見積もり（`source_canvas`）に入れてある 画質を落としたプレビューは
  画素で決める設定を合成の画素へ縮めて掛ける 外枠だけを出す所（`object_extent` GL の外）は掛けずに作り、覚えない
- 設定パネルは層ごとの組（縁取り 1, 2, …）と層のエフェクトの組を中身の組のすぐ後ろに出す 層を持たない字の縁は
  仮の層として見せ、触ったときに層へ移す（1 回の取り消しで戻る） 新しい層は今の一番外の縁より 4 画素太く、
  明るさが逆の白か黒（既定の太さのまま末尾へ足すと、今の縁の下に隠れて何も変わらないように見える）
- YMM4 の縁取り（`OutlineEffect`）は前の縁取りを付けた絵の外側に付く テキストに載せられる縁取りが
  2 つ以上なら層にし、層の太さを字の輪郭からの和にする ただし縁取りの前や間に絵を変えるエフェクト（前景の塗り・
  描画を遅らせる印など 中心点は除く）があるときと、印の後ろの縁取りは層にせず、縁取りのエフェクトを並びの位置に
  残す（`layers_keep_order`） 層は字と一緒に描くので、前のエフェクトが縁にも掛かり、印で先に当てる配置より前へ
  縁が動く 2026-10-10 に実物 73 本（テキスト 227 個）を数えると、縁取り 2 つのテキスト 95 個のうち、ぼかした縁取りを
  含む 77 個と、縁取りの前に前景の塗りを置いた 18 個（あおもや式のポップおこ・ポップグラデ）が並びに残り、層になる
  物は無かった 18 個を `ymm4_compare` で描き比べると、差はポップおこ濃緑で 8.21（前の太いほうを字に載せる形）・
  4.48（層にした形）・1.92（並びに残す形）、ポップグラデ濃緑で 5.29・2.46・1.02 だった
- 層 1 つを足すごとに、字の輪郭から縁を作って塗る分（前からの縁 1 つと同じ手間）が増える 2026-10-10 に
  1920x1080 の字幕 20 本で 1 コマを測ると、止まった字幕は層の数に関わらず 25〜29 ms（覚えた絵を重ねるだけ）
  動き続ける字幕は前からの縁 1 つで 473 ms、層 1 つで 476 ms、層 3 つで 1057 ms、層 1 つ + ぼかしで 530 ms
  層の面と層のエフェクトは縁のある所の周りだけで作る（字の絵の全体で作ると、ぼかし付きは 815 ms だった）
  1 層ぶんの内訳（字幕 1 本 字を組むのは全層で 1 回 0.1 ms）は、輪郭を太らせる（`createStroke`）0.5〜0.7 ms と、
  太らせた形を塗る 9 ms（太さ 3）・20 ms（8）・31 ms（12） 塗る手間は太さに比例して増える（丸い角が字の輪郭の
  点ごとに重なり、塗る範囲の重なりが増える） ペンで引いても同じ時間で、形を単純にしてから塗ると塗りは 1 ms に
  なるが単純にするのに 57〜677 ms 掛かる 層を足して増える分は、同じ太さの前からの縁 1 つと同じ
  （縁なし 7.8 ms、前からの縁 6 も層 6 も 22 ms、外 3・6 で 31 ms、外 3・6・9 で 56 ms、内側 3 は切り抜きの面の
  分だけ外側 3 より 4 ms 多い）
- 字の輪郭を集めるパスは `_glyph_outlines` で作る（#415） `addPath` は塗りの決まりを引き継がず、既定の
  OddEvenFill のままだと、輪郭が重なる書体（可変フォントの系統の Noto Sans JP・源ノ角ゴシックなど）で重なった所が
  抜ける 字の白に市松の穴が開いて下の黒い縁が透け、縁がガビガビに見えた
- 線は輪郭ごとに引かれるので、重なった輪郭から太らせると字の中を線が横切る 塗りの決まりでは直らない
  線が見えるとき（内側と中央の層・透ける塗りの下の外側の層・層のエフェクトのある層・半透明の単色の影の縁）は
  `_outer_outline` で輪郭を解いてから太らせる 不透明の単色の下の外側の層は線が隠れるので解かない（字幕の縁は
  ほとんどこれで、絵も手間も前のまま） 解くのは 1 回の描画で字の見た目ごとに 1 度（`_outline_once`）
  解くと曲線が折れ線になり縁の画素が動くので、重なりが見つかったテキストにだけ使う
  重なりの無い書体（Yu Gothic UI・Meiryo）は前の版と 1 画素も変わらない
- 重なりは、輪郭の数が変わるか、全体か輪郭 1 つの長さが解いて縮むかで見つける 全体だけで見ると長い文の中の
  1 字が埋もれる 比べる両方を折れ線にそろえると、重なりの無い字は縮まない（496 書体の 68292 字を測ると、
  縮みは 0.00001% 以下か 0.001% 以上に分かれた）
- 色や変形や書体が違う字は別の層なので、層ごとに描くと字どうしの境に線が残り、半透明の物は重なった所だけ濃く
  なる 影・縁取りの層・塗りはどれも `_painted_once` を 1 度通し、同じ物を塗る字の輪郭が重なって描く順の続いた
  組だけを 1 つの外形にまとめる 何を同じと見るかだけを `_shadow_key` `_ring_key` `_fill_key` が決める 層が 1 つなら
  何も調べず、不透明の物は重ねても絵が変わらないのでまとめない 字幕はほとんどこれで、絵も手間も前のまま
  線は 1 字でも透けるならまとめる（透けない字の線も相手の塗りを透けて見える）
  組は外接の四角で相手を絞って重なった字だけで作る（`_touching`） 離れた字は形を合わせない
- まとめるのは確かに効く組だけにしている 見分ける判定を足すより、迷う組み合わせは層ごとに描く 半透明なら次の
  2 重塗りが残り、どれも前の版からの絵（2026-10-31 に測った）
  - 字が離れていて帯だけが届く所: 1 字ごとに色を変えた 40 画素の字幕 17 字の半透明の縁で 413 画素、100 画素の
    ■ 2 字の太さ 20 の半透明の縁で 1572 画素が濃い
  - 間に別の層を挟む組: 半透明の赤・青・赤の 100 画素の ■ を字間 -75 で重ねて、赤どうしが重なる 1950 画素
    （透明の層や影の無い字を挟むときも同じ） まとめると上下が入れ替わって色が変わる
- 枠で切る決まり（#184）は保つので、枠の中は全体の外形で描き、枠の外は素の字の外形だけを描く 2 つの切る形は
  重ならないので、半透明でも 2 重にならない Qt は四角の切る形を画素へ丸めるので、外の形の穴も同じに丸める
  画質を落としたプレビューでは丸めがずれ、枠の端の 1 行だけ濃さが変わることがある
- AviUtl の組み方は書体でも層を分ける 輪郭の向きは書体で逆のことがあり（Yu Gothic UI と源ノ角ゴシック VF）、
  1 つのパスへ足すと重なりの巻き数が消えて穴になる まとめるときも足さずに `united` で形として合わせる
  標準の組み方の字の置き換え（書体に無い字を別の書体で出す）は Qt の中なので分けられない 字間を負にして字を
  重ねたときだけ起きる
- 負の倍率の字（`<tw-1>`）は読まずに文字のまま出す 裏返した字は輪郭の向きが逆で、ほかの字と重なると
  WindingFill で穴になるので、読めるようにするときは輪郭の向きをそろえる
- 輪郭を解く手間は 2026-10-31 に 1280x720 の 40 画素の字で、20 字 1〜2 ms（字の絵 1 枚 14 ms）、300 字 25〜44 ms
  （同 300〜400 ms） 止まった字幕と位置だけ動く字幕は字の絵を覚えているので、解くのは 1 度か端数ごとに 1 度
  毎コマ解くのは大きさや文字送りが動く字幕だけで、それでも字の絵の 1 割ほどなので、コマをまたいでは覚えない
- 2026-10-31 に同じ作品の字幕 6 コマを、書き出しとレンダラの画質 1・1/2・1/4 で比べた 直す前は字の白の芯の暗い
  画素が書き出し 2058、画質 1 が 2039、1/2 が 483、1/4 が 41 で、直した後はどれも 0 画質 1 と書き出しの芯の
  明るさの差は平均 1.7〜1.9 で、どちらも同じ絵

### テキストの塗りのグラデーション

テキストの塗り・影・縁取りの層の色は、単色か線形・円形のグラデーションで塗れる（#312 Premiere Pro の
テキストの塗りに倣う） 項目の決まりは `effects/fills.py`、描くのは `engine/fills.py`、バーは
`ui/inspector/gradient.py` の 3 か所

- 項目は頭だけ変えた同じ組 字の塗りは `fill_*`、影は `shadow_fill_*`（どちらもテキストの中身の項目）、
  縁取りの層は層の中の `fill_*` 塗りの種類（`*_type`）の既定は単色で、項目の無い前の版の作品は前からの
  色の項目で塗る 単色の道は前と同じ `fillPath` の 1 色のままで、1 画素も変わらない
- 止まりの並びは `GradientSpec` の 1 項目（位置と sRGB の R G B A を 5 つずつ並べた数の並び）
  止まりごとに別の項目にすると、数だけ書き換わった半端な並びが作れる 止まりは 2〜16 個
  （「模様で塗る」の `MAX_STOPS` と同じ数）で、位置の順に並べて持つ（同じ位置の物は書いた順）
- 角度は「グラデーション」エフェクト（AviUtl2 で測った決まり）と同じ 0 で上から下、90 で右から左、
  画面の上で時計回り 長さとずらしは字の枠を角度の向きに測った長さの割合（100% で枠の端から端）
  「長さの基準」を枠の幅にすると、角度に関わらず枠の横の幅の割合（YMM4 のブラシの割合の指定と同じ）
  円形は枠の真ん中から中心をずらし（幅・高さの割合 Y は上が正）、半径 100% で枠の対角の半分
- 色の止まりの間は sRGB の値のまま、色と不透明度を別々に混ぜる（YMM4・AviUtl2・Photoshop と同じ
  Qt の既定の事前乗算で混ぜると、赤から透明な青の真ん中が紫にならず赤のまま薄くなる）
- 基準は字の枠（字の輪郭すべてを囲む四角 AviUtl2 の組み方なら文字の枠も含める エフェクトの入れ物と
  同じ範囲） 制御文字で色を変えた字も含めて 1 つ 影は枠を影と同じだけずらす 縁取りの層も字の枠を
  基準にする（字の塗りと縁の色の並びがそろう） 文字送りの途中も全部を出した字の枠で塗る（出るたびに
  伸び縮みしない） 描く座標の上で筆を置くので、画質を落としたプレビューと書き出しで同じ所に同じ色が出る
- 基準は「グラデーションの基準」（`*_basis`）で 1 行ごと・1 文字ごとにも掛け直せる（既定は字の枠全体）
  字の置き場（送り幅 x 行の高さと、字の輪郭を囲む四角 `_Cell`）を 3 通りの組み方（標準・縦書き・AviUtl2）の
  字を置く所で集め、行と字の間の真ん中で平面を帯に分けて、帯ごとに筆を替えて塗る 描いた輪郭から後で
  切り分けないのは、1 つの字が点や払いの別々の輪郭に分かれていて、どこまでが 1 字か分からないため
  基準の四角は行や字の輪郭を囲む四角（帯ではない） 縦書きは列が行 文字送りの途中は 1 行ごとも行の全部の字の
  四角で塗る 影と縁取りの層も同じ帯と四角を使う（影は影と同じだけずらす） 字の置き場は 1 行ごとか
  1 文字ごとを使うときだけ集める 2026-10-14 に 2 行・30 字の字幕（塗り・影・層 1 つ）を 1920x1080 で描くと、
  字の枠全体 14.6 ms・1 行ごと 15.5 ms・1 文字ごと 30.6 ms（帯ごとに輪郭を塗り直す分）
- 塗るのは塗る所だけ 字の塗りのグラデーションは縁と影を巻き込まない（エフェクトの「グラデーション」
  「模様で塗る」は絵の全体に掛かるので、画像や動画のためにそのまま残す）
- 制御文字（`<#文字色,影・縁色>`）で色を書いた字は、塗りや影・縁の 1 つ目の層がグラデーションでも
  その 1 色で塗る 字ごとに書いた色の方が狙いがはっきりしている
- ぼかした影は、白で描いてぼかした形にグラデーションの色を後から掛ける 形を筆で塗ってからぼかすと、
  外へ広がった所の色が 0 のまま残り、明るい影の縁が黒ずむ
- 文字の影は、単色でもグラデーションでも影の周り（ぼかしが広げる分を足した四角）だけの面でぼかす
  前は画面に収まる字の影を画面 1 枚ぶんの面でぼかしていた 周りの外は 0 なので、ぼかしの累積和は 0 を
  足すだけで途中の値が変わらず、絵は 1 画素も変わらない（影のある字 360 通り 字・ぼかし 0〜40・ずれ・
  画質 1/2・単色とグラデーション・縁取りの層・画面より広い字 を前後で描き比べた）
- 円形の中心が画素の真ん中にちょうど重なると、Qt はその 1 画素を塗らない（オフスクリーンの描き方で
  字の真ん中に透明な点が出た） 中心を 1/97 画素ずらして避ける
- 設定パネルは塗りの種類を色の欄の上に出し、単色なら色の欄、グラデーションならバーと形の欄を出す
  （`SourceDefinition.unused` と `placed_after`） バーはクリックで足す・ドラッグで動かす・下へ
  引き出すか Delete で消す・←→ で動かす・Ctrl+←→ で選ぶ・Insert で足す・Enter で色を選ぶ
  見本は字を塗るのと同じ筆で描く（混ぜ方が食い違わない） 名前のダブルクリックでは戻さない
  （並べた止まりがうっかり消える） 止まりの色・位置・角度のキーフレームは、角度・長さ・ずらし・中心・
  半径（数のスライダー）だけ打てる 止まりの並びは 1 つの値で、キーフレームを持たない
- 保存の形の版は 10 9 までの本体は項目を知らずにグラデーションの字を単色で描くので「更新して
  ください」で止める（9 までのファイルはそのまま読める） プリセットはグラデーションを使う物だけ
  版 3 で書く（使わない物は前と同じ 1 か 2） エイリアスはプロジェクトの版で書く
- 2026-10-14 に 1920x1080 の字幕 1 本を描く時間を測ると、塗りだけ 5.3 ms（単色も同じ）、縁取りの層 1 つ
  6.1 ms（同じ） `tools/bench_render.py` の字幕 20 本（影・縁取りの層つき）は、止まった字幕で単色
  23.5 ms・グラデーション 23.3 ms（覚えた絵を重ねるだけ）、大きさが動いて毎コマ描き直す字幕で単色
  210 ms・グラデーション 211 ms（影を画面 1 枚ぶんでぼかしていた前は 2670 ms・3060 ms）

YMM4 のテキストの頭（どの縁取りよりも前）にある普通の合成の「前景を塗りつぶし」は、テキストの塗りの
グラデーションとして読む（`compat/ymm4/brushes.py` の `text_fill`） 2026-10-14 に実物 73 本
（テキスト 125 個）を数えると、テキストの前景の塗りは 39 個 そのうち線形グラデーションのブラシが
29 個で、頭にあって普通の合成の物が 19 個（ポップおこ 9・ポップグラデ 9・確定演出的な虹色字幕 1）
どれも割合の指定（`Relative`）・端の色（`Clamp`）・角度 90・止まり 2 つで、これを写す

- 止まりの色は字の色の上に重ねた色にする（普通の合成） 色と不透明度が止まりの間で両方変わると、
  重ねた色が直線に並ばないので写さない（ずれが 8 bit の半段より小さい物だけ写す ポップおこ赤の
  1 段だけ色の違う止まりは 0.0007 で写す） ブラシだけの物は止まりの色のまま字の不透明度を掛ける
- 2 つ目の乗算（9 個）とオーバーレイ（1 個）の塗りは字の色との混ぜ方が違うので塗りのエフェクトに残す
  縁取りの後ろの塗り・文字装飾（Style）で縁や影を付けた字・動く値・画素で長さを決める物・繰り返しは
  写さない（YMM4 は文字装飾の縁と影まで塗る）
- 縁取りを層にするかは写す前と同じに決める（塗りが列にあった時と同じく並びの位置に残す）
- `tools/ymm4_compare.py` で書き出しと比べると、差は写す前と同じだった（ポップグラデ濃緑 1.02・
  ポップおこ濃緑 1.92・確定演出的な虹色字幕 30.86 縁の差は 0.01 ずつ小さくなった） 10 色を超える
  金属風の文字は手元の実物に無く、まだ確かめていない

AviUtl2 のテキストのすぐ後ろの「グラデーション」フィルタも、テキストの塗りのグラデーションとして読む
（`compat/aviutl/text_fill.py` 手元のエイリアス `Premiere自作字幕` の 8 本がこの形） 2026-10-15 に
AviUtl2 v2.1.6a に 8 本と探り 9 本（文字揃え・幅・角度・中心・字の大きさを変えた物）を描かせ、
`tools/aviutl_compare.py` で 1 枚ずつ比べて決まりを確かめた

- 中心は文字の枠（AviUtl2 のテキストの絵）の真ん中 中央揃え[下] の字を縦に塗ると枠の真ん中で色が
  切り替わった エフェクトのままだと絵の真ん中（枠の下の端）が中心になり、字が全部開始色になっていた
  （差 8.84 → 写して 0.15）
- 幅は画面の画素（字の大きさ 50 と 100 で帯の幅が同じ） 塗りの「長さの基準」を画素にして写す
- 角度・S 字の混ぜ方（smoothstep）・中心のずらしは「グラデーション」エフェクトと同じだった（幅 800・
  45 度・中心 X 150 の探りの差は 0.02〜0.08） S 字は 16 個の止まりで刻む
- 写すのは 普通の合成・動かない値・開始色と終了色の不透明度が同じ・縁や影の無い字（文字装飾が標準文字）・
  制御文字の無い字・テキストのすぐ後ろ（前に別のフィルタが無い）の物 それ以外はエフェクトのまま
  （AviUtl2 は文字装飾の縁と影、前のフィルタが変えた絵まで塗るので、字の塗りでは表せない）
- 8 本の書き出しとの平均の差は 写す前 1.180・写した後 1.178（どれも中央揃え[下] の横の帯で、
  もともと中心のずれが出ない形） 残る差は縁取りと字の組み方（書体の幅）の物で、グラデーションでは無い

### 図形の塗りとエフェクトの色のバー

図形の塗り・エフェクトの「グラデーション」「模様で塗る」も、テキストと同じ色のバーで止まりを
何個でも並べられる（#364） バー（`ui/inspector/gradient.py`）と止まりの並び（`GradientSpec`）は
テキストの物をそのまま使う

- 図形はテキストと同じ `fill_*` の組を持つ 基準は図形の枠（回す前の幅 x 高さ）だけで、筆を図形と
  一緒に回す（基準の欄は出さない 行も字も無い） 塗りと線（縁）を同じ筆で塗る（単色のときも同じ
  色の項目で塗っている） 線・集中線・移動軌跡・星空・音声波形は専用の道で描くので塗りの欄を出さない
  単色の道は前のまま 1 色で塗り、1 画素も変わらない 1920x1080 で角丸の四角（1200x600 回転と線つき）を
  描くと、単色 6.0 ms・線形 6.2 ms・円形 6.4 ms（2026-10-15）
- エフェクトの 2 つは止まりの並び（`gradient`）を足した 既定は**空の並び**で、空の間は前からの
  項目（開始色と終了色、色の数・色 1・位置 1 …）で描く 作る道（読み込み・〔＋ エフェクト〕・
  `EffectDefinition.create`）はどれも既定で埋めるので、既定を色の入った並びにすると前からの項目が
  無視される バーは空の並びのとき前からの項目を並べて見せ（`GradientSpec.legacy` と `shown`）、
  触った時から並びで塗る 前からの項目は書き換えない
- 設定パネルは前からの項目を隠す（`EffectDefinition.unused`） 「模様で塗る」の単色の模様はバーを
  出さず「色 1」だけを出す（描く所も単色は色 1 で塗る） 前からの位置がキーフレームで動く物は、
  バーに出すと動きが見えず触ると消えるので、使っている色の数ぶんの前からの欄を出してバーを隠す
- 「グラデーション」は色の混ぜ方（`mixing`）を欄で選べる（利用者の決定） 既定は S 字（AviUtl2 の
  2 色の混ぜ方）で、ほかに直線（Premiere Pro・テキストの塗りと同じ） 項目の無い前の版の作品と
  AviUtl2 の読み込みは S 字のまま 決めの欄でキーフレームは打てない どちらも止まりと止まりの間ごとに
  混ぜる（S 字を並び全体で 1 本にすると、バーで 25% に置いた止まりの色が画面では 33% ほどの所に出る）
  止まり 2 つの S 字は前の 2 色の式と同じ絵 並びが空の 2 色にも選んだ混ぜ方が効く バーの見本と
  足す止まりの色も選んだ混ぜ方で混ぜ、選び替えにも付いていく（`GradientSpec.mixing` と `smooth_in`）
  直線を選んだ物は AviUtl2 の字の塗りへ写さない 「模様で塗る」は前と同じく直線で混ぜる（YMM4 と同じ）
- シェーダへは `gradient_count`・`gradient_colors`・`gradient_offsets`（色は sRGB のまま）で渡す 数は
  毎回渡す（渡さないと並びの無いクリップが前に描いたクリップの止まりで塗られる） 数が 2 より少なければ
  前からの uniform のまま前と同じ式で描く
- AviUtl2 のテキストのすぐ後ろの「グラデーション」を字の塗りへ写すのは、並びが空の物だけ
- 保存の形の版は 10 のまま（10 はまだ公開版が書いていない） プリセットは図形の塗りのグラデーションか
  エフェクトの並びを持つ物、「グラデーション」で直線の混ぜ方を選んだ物だけ版 3 で書く（前の版は混ぜ方を
  知らず黙って S 字で当てる） エイリアスは中身の版（プロジェクトの版 10）で書くので、前の版は読まずに断る
- 2026-10-15 に手元の実物（AviUtl2 のエイリアス 37 本と、`Premiere自作字幕` の 8 本を字の塗りへ写さずに
  エフェクトのまま読んだ物、YMM4 のテンプレート 229 本 そのうち「グラデーション」8 本と「模様で塗る」
  53 本）を直す前後で 3〜4 コマずつ 964 枚描き比べ、違う画素は 1 つも無かった

### 動くテキストの絵を使い回す

位置（`pos_x` `pos_y`）だけがキーフレームで動くテキストは、位置を 0 にした字を 1 枚描いて覚え、置く所だけを
動かす（#295 `engine/render/moving_text.py`） 前は位置が変わるたびに字を組み直して塗っていた

- 画素より細かい位置は合成の画素の 1/4 の格子へ丸め、端数（縦横 4 通りずつ）ごとに 1 枚描く 1 本で多くて 16 枚
  描いた字を画素の間で補間してずらすと、端数の位置で輪郭が隣の画素へ分かれて字がにじむ（並べて見ると縁が太って
  見えた） 丸めてずれるのは 1/8 画素まで 1 コマに 0.3 画素ずつ動く字の重心の歩幅は、毎コマ描き直していた前の
  0.26〜0.33 に対して 0.22〜0.53 で、見て分かる揺れにはならない 見た目が変わらないので設定には出さない
- 位置を止めても時間で変わる物（大きさ・文字送り・タイマー・縁取りの層の値のキーフレーム、埋め込んだ Lua）は
  字の形が変わるので、今までどおり毎コマ描き直す 回転と拡大はクリップの変形で GPU が掛けるので、字の絵は変わらない
- 置いた絵は前のコマの絵を使い回し、前に置いた所だけを消す 毎コマ 0 で埋めた絵を作ると、GPU へ送るときに
  OS が画面 1 枚ぶんの頁を割り当て直し、字幕 20 本で 1 コマ 60 ms かかった（使い回すと 25 ms）
- 置いた字は、その位置に止めた字を描き直した物と、縁の丸い角の数画素を除いて同じ 丸い角は Qt が輪郭を太らせる
  計算が座標の桁で揺れる所で、前の描き方でも字を整数の画素だけずらすと変わる（試験は違う画素の塊の大きさで見る）
- 2026-10-12 に 1920x1080 の字幕 20 本（60 コマ）で測ると、1 コマの中央は前からの縁 1 つで 432 ms から 24 ms、
  層 3 つで 1296 ms から 26 ms（止まった字幕は 22〜24 ms） 端数の位置を描き揃えるまでの頭の数コマは前と同じだけ
  かかり、横に流れる字幕（端数 4 通り）の 60 コマの平均は 435 ms から 40 ms、斜めに動く字幕（16 通り）は
  425 ms から 103 ms

### プリセットとエイリアスの住み分け

エイリアスは「クリップを置き直す」物、プリセットは「いまあるクリップに見た目を当てる」物
（#275） プリセットの保存は `Preset.capture`、当て方は `core/commands/preset.py` の 1 か所

- 保存する: テキストや図形の中身・足したエフェクト（場面切り替えの後の場面も）・描画と
  音声の欄の値・不透明度・合成モード・下で切り抜く・保存したクリップの長さ
- 既定で当てない: 文字そのもの（タイマーの書式・音声波形のファイルも）と画面の中の位置
  （X・Y） どちらも当てる先の持ち物・場所の事情 設定の「文字も一緒に」「位置も」で当てる
- 当てない: クリップの長さとタイムラインの位置 代わりにキーフレームを当てる先の長さへ
  伸び縮みさせる（棚の着せ替えと同じ `core/model/fitting.py`）
- 足したエフェクトは既定で入れ替える（設定で「残して足す」） 前の版のプリセット
  （長さを持たない物）は前と同じく足すだけ
- カスタムオブジェクトの本体（空のテキストの最初のエフェクトのスクリプト）は中身として扱う
  エフェクトの形で中身を持つのは今これだけ（場面切り替え・フィルタ・グループ制御は中身を
  生成オブジェクトに持つ）
- 選んでいるクリップすべてへ当て、1 回の取り消しで戻る メニューの項目はプリセットそのものを
  持つ（名前だけだと別の分類の同じ名前が当たる） 同じ名前で保存するときは上書きを確かめる

当て方の道は 5 つ どれも `preset_commands` の中で別々に決める

1. 中身（テキストや図形の設定） 保存したクリップと中身の種類が同じときだけ当てる 土台は
   種類の既定の値で、保存したクリップの値を重ね、文字（タイマー・音声波形のファイルも）と
   位置だけを当てる先から戻す（`defaults_of` 読み込んだテキストの持つ項目は少なく、当てる先を
   土台にすると無い項目が残る 棚の着せ替えの #283 と同じ考え） テキストの縁取りの層も保存した
   クリップの物で置き換え、保存元に層が無ければ消す（ID は振り直す） 層を持つプリセットは
   形式の版 2 で書き、前の版の本体に層を黙って捨てさせない 層の無い物は版 1 のまま書く
2. 足したエフェクト 列（前の場面・後の場面）ごと、側（絵・音 `side_of`）ごとに入れ替える
   入れ替えるのは、保存したクリップと当てる先の両方が持つ側（その側のエフェクトが効くか
   〔＋ エフェクト〕と同じ `clip_roles` で決める 欄を出すかとは別）で、プリセットのその側の列から
   当たる物があるか、その側の列がもともと空のときだけ 後の場面の列は、保存したクリップも
   場面切り替えのときだけ扱う 前の版のプリセットは足すだけ
3. 本体（カスタムオブジェクトのスクリプト `body_of`） 中身として扱う 当てる先の本体は
   残し、プリセットの本体は「文字も一緒に」のときだけ当てて入れ替える
4. 欄の値（描画・音声） 描画の欄は絵を描いて欄を持てる先だけ、音声の欄は音を鳴らす先だけ
   欄の無い前の版のクリップには欄ごと足す
5. 不透明度・合成モード・下で切り抜く 保存するのも当てるのも、そのクリップが読む物だけ
   （`clip_values_for` 設定パネルの描画の組が出す物と同じ） 場面切り替えはどれも読まない
   フィルタは不透明度だけ（掛ける前と後の混ぜ具合） グループ制御も不透明度だけ（受け持つ
   クリップへ掛ける） 絵を描かない音のクリップはどれも読まない 読まない値を保存すると、
   既定のままの値で当てる先を上書きする

当てる先の種類ごとに、保存したクリップの種類が違うときの扱い 保存したクリップの種類は
テキスト・図形・映像・音・音付き映像（レイヤー）・混合のシーン・カスタムオブジェクト・場面切り替え・
フィルタ・グループ制御 どの組み合わせも `tests/ui/test_preset_combinations.py` で 1 つずつ当てて確かめる

| 当てる先 | 中身 | 足したエフェクト | 欄 | 不透明度・合成モード・切り抜き |
| --- | --- | --- | --- | --- |
| テキスト | テキストから保存した物だけ ほかの種類からは当てない | 絵の側 絵を持たない保存元（音）からは触らない | 描画の欄 | 3 つとも 保存元が持つ物だけ（フィルタ・グループ制御からは不透明度だけ、場面切り替え・音からは無し） |
| 図形 | 図形から保存した物だけ | テキストと同じ | 描画の欄 | テキストと同じ |
| 映像（素材の絵） | 持たない | 絵の側 | 描画の欄 | テキストと同じ |
| 音（素材の音） | 持たない | 音の側だけ 音を持たない保存元からは触らない | 音声の欄だけ | 読まないので当てない |
| 音付き映像（レイヤー） | 持たない | 絵の側と音の側をそれぞれ 保存元が持つ側だけ | 描画の欄と音声の欄 | テキストと同じ |
| 混合のシーン（レイヤーに置いたシーン） | 持たない | 絵の側と音の側をそれぞれ 側はエフェクトが効くか（〔＋ エフェクト〕と同じ）で決め、音声の欄を出すかでは決めない | 描画の欄だけ（音声の欄は素材の音にしか出ない） | テキストと同じ |
| カスタムオブジェクト | テキストから保存した物の見た目は当てるが、文字は入れない（本体として読まれなくなる） | 絵の側 本体は残す 保存元もカスタムオブジェクトで「文字も一緒に」なら本体を入れ替える | 描画の欄 | テキストと同じ |
| 場面切り替え | 場面切り替えから保存した物だけ | 前の場面の列は絵の側 後の場面の列は保存元も場面切り替えのときだけ | 持たない | 読まないので当てない |
| フィルタ | 中身の値を持たない | 絵の側（フィルタのエフェクトが見た目そのもの） | 持たない | 不透明度だけ |
| グループ制御 | グループ制御から保存した物だけ 対象レイヤー数は場所の事情なので位置と同じく残す | 絵の側（受け持つクリップへ掛ける物） | 描画の欄（受け持つクリップを動かす） | 不透明度だけ |

どの組み合わせでも、当てて変わる所が無ければ何も積まずに知らせを出す


### プリセットとエイリアスの一覧（整理と見本の絵）

保存したプリセットと自作のエイリアスは、1 つの窓（`ui/library_dialog.py`）で整理して選ぶ（#276 #277）
入口は設定パネルの〔プリセット…〕→〔管理…〕（選んで〔当てる〕）・〔追加〕→〔エイリアス〕→
〔管理…〕（選んで〔置く〕）・〔オブジェクト〕→〔プリセットとエイリアス…〕（整理だけ）
ファイルの扱いはコアの `core/io/library.py` の 1 か所

- 名前の変更・分類の変更・複製・削除・書き出し・読み込み・置き場を開く 形は置き場と同じ
  `.smep` / `.smea` のまま エイリアスの分類はファイルの中の項目（`category` 版は上げない）で、
  置き場はこれまでどおり名前だけで決める プリセットの分類の名前もファイル名と同じ決まりで整える
- 消すと置き場の中の `.trash` へ移り、窓のごみ箱から〔元に戻す〕で戻せる 名前の変更や読み込みの
  上書きで消える方もごみ箱へ移す ごみ箱は時間で勝手に空にしない（本人が空にするまで残す）
  上書きの後で新しい方を書けなかったら（容量不足など）、ごみ箱へ移した前の物を元へ戻す
  戻さないと、失敗の知らせが出たのに使っていた物が一覧とメニューから消える
- プリセットの書き出しは分類の名前の下のフォルダへ書く（`<分類>/<名前>.smep` 置き場と同じ並び）
  分類の違う同じ名前を一緒に書き出しても重ならない 分類はファイルの中にもあるので読み込みで戻る
- 〔当てる〕はメニューから当てるのと同じ入口（設定パネルの `_apply_preset` → `apply_preset_commands`）
  を通す 一覧から当てても、上の当て方の道と組み合わせの決まりは同じになる
- 一覧を出した後で元のファイルが無くなっていたら（ほかの窓が先に変えた）断って読み直す
  書き換わっていたときも同じ（一覧の項目が持つ中身の指紋で照らす）
- 保存は 1 つの窓（`ui/library_save.py`）で名前・分類・上書きの指定・前後の見本を決める
  （設定パネルの〔この見た目を保存…〕と、右クリックの〔エイリアスとして保存…〕） 保存済みの
  一覧から選ぶとその名前で上書きになる 名前が重なると窓の中で警告し、「同じ名前があれば上書き
  する」の印（既定は外れている 設定「保存するとき、同じ名前なら確認せず上書きする」で入れられる）
  を入れるまで〔保存〕を押せない Enter だけでは保存しない 上書きで消える前の内容はごみ箱へ移す
  エイリアスは分類だけが違っても上書きになる（置き場は名前で決まる）ので、警告にそう書く
  窓を出した後でほかの窓が保存し直していたら、保存の時に照らして断る（`Library.save`）
- 一覧の窓の〔いまのクリップで上書き…〕は、選んだ物を名前を打ち直さずに更新する（前の内容は
  ごみ箱へ） いまのクリップが分からない所では出さない
- 上書きして保存した直後は（保存の窓・〔いまのクリップで上書き〕のどちらも）、ステータスバーの
  知らせに〔元に戻す〕を 15 秒出す（利用者の決定 `UNDO_NOTICE_MS`） 押すと上書きの前の内容を
  ごみ箱から今の名前へ戻し、上書きした新しい方をごみ箱へ移す（`Library.undo_overwrite`） 1 度
  押すと消え、もう押せない 保存した後でほかの窓が同じ名前を変えていたら、照らして断り知らせる
  知らせが消えた後も、管理の窓のごみ箱から戻せる
- テンプレートの棚（配布物）は並べない 名前を変えたり消したりすると配布元と食い違う
- 見本の絵は保存した時の画面ではなく、中身を 1920x1080 に置いて描く（`engine/render/look_preview.py`）
  前の版で保存した物にも同じ見本が出て、描き方を直せば見本も直る 絵は真ん中のコマで、見える物の
  周りを 16:9 で切り出す（画面の幅の 1/3 より小さくはしない） 文字を持たないプリセットは見本の文字に当てる
- 描くのは別のスレッド（`LookWorker` 描画係を作る 440ms を画面のスレッドで待たない） 見えている物だけを
  頼み、できた物から埋める 描いた絵はキャッシュの `looks` に PNG で置く 鍵は中身の指紋（名前・分類・ID を
  除く）と描き方と本体の版 置き場は 2000 枚を超えたら古く使った物から 1500 枚まで減らす
- 設定 描き方（エフェクトも描く・文字と図形だけ・出さない 既定はエフェクトも）・地（市松・暗い・明るい
  既定は市松 地は映像の代わりなのでテーマでは変えない）・消すときに確かめるか（既定は入）
  文字と図形だけのとき（GPU の無い機械も）は、窓に「エフェクトは出ていない」と書く
- テンプレートの棚の一覧にも同じ係で見本を出す（設定「テンプレートの棚にも見本の絵を出す」既定は入
  利用者の決定 選んだ 1 本の大きな下絵はこれまでどおり） 鍵は配布物のファイルの中身の指紋（YMM4 は
  何本目かも）で、場所や更新時刻だけでは描き直さない 中身は走り係のスレッドで読んで置く（素材は
  結ばない エフェクトだけの物は見本の文字に着せる） 読めない配布物は赤い × の印を出し、読めなかった
  事実を `looks` に `.failed` で覚えて、中身が変わるまで読み直さない 見本を頼むのは窓が出てから
  40ms 後（`VISIBLE_DELAY_MS` すぐ頼むと走り係が GIL を取り合って窓が出るのが遅れた）
- 配布物の DLL のモジュールを読んだ Lua のランタイムは、プロセスが終わるまで手放さない
  （`compat/aviutl/runtime.py` の `_PINNED_RUNTIMES`） 手放すと Lua の片付けの中でアクセス違反で
  落ちた（描画係を閉じた後のごみ集めでも、プロセスの終わりでも） 棚の見本で見つかったが、書き出しや
  静止画で描画係を閉じるときにも同じことが起きうる
- 手放せないランタイムは使い回す 描画係はスクリプトの係を作るときに借り（`acquire_runtime`）、閉じる
  ときに返す（`release_runtime`） 返すときに描画係の手を放し、スクリプトが足した大域変数と標準の表
  （`string` など）の中身を用意したての形へ戻す 読んだモジュールの表は残す（Lua に片付けさせると
  落ちるため 1 つの描画係の中でもまたいで使っていた） 使い回さないと、閉じた描画係ごと握られて
  1 つ 300MB 近く積み上がった（書き出し 20 回で 5.9GB 棚の見本 10 回で 0.9GB）

### 字幕を置く見た目（#308）

字幕の〔焼き込み〕と〔選んだ行を置く〕の窓で、見た目を見本の絵つきの一覧から選ぶ 一覧はプリセットと
エイリアスの管理の窓と同じ見本の係と枠（`library_view.show_as_grid`）で、タブは「いつもの」（既定の見た目・
選んでいるテキスト）・プリセット・エイリアス・テンプレートの棚 決まりは `compat/subtitle_looks.py` の 1 か所で、
画面の窓（`ui/subtitle/look_picker.py`）と AI の `place_subtitles`（`look_name` `look_kind` `look_category`）が使う
棚の見た目は `look_kind` を `template` にし、`look_name` に `list_looks` の `template_id` を渡す（#328）

- 選んでいるテキストは今まで通りクリップを丸ごと写して本文だけ差し替える 既定の見た目も今まで通り
- エイリアスと棚は、棚の〔選択中のクリップに適用〕（`restyle`）で既定の見た目の字幕に着せる 今の文字と
  長さを残し、動き・縁取りの層（#272 #273）は字幕の尺に合わせる エイリアスの長さは使わない
- プリセットは設定パネルから当てるのと同じ `preset_commands` で、当て方は本人の設定に従う ただし文字は
  「文字も一緒に」でも当てない（当てると字幕がどれも保存した文字になる）
- 文字を持たない物（図形のエイリアス・テキスト以外の中身のプリセット・文字の無い棚の配布物）は灰色にして
  選べない 理由を項目の説明と窓の下に出す 棚は中身を読まないと分からないので、選んだときに読んで決める
- 選んだ見た目が折り返さず、字幕の折り返し（`subtitle_wrap`）が入っていれば、字幕の幅で折り返す AviUtl2 の
  組み方は折り返さない（#301）ので、設定パネルの〔組み方を「標準」にする〕と同じ値で標準の組み方へ替える
  長い字幕が画面の端で切れる（#256）より、字の位置が数画素動く方を取った 折り返しは字を組むときの幅で、
  配置の拡大は後から掛かるので、見た目の配置が拡大する分（拡大率と横の拡大率の、動きの中でいちばん大きい値）
  だけ幅を縮める エフェクトだけの見た目は中身に触らないので、既定の幅をこの決まりで縮め直す
- 2026-10-14 に手元の実物（`C:\ProgramData\aviutl2\Alias` と `tests/fixtures/ymm4` の 266 本）を全部見た目に
  使って数えた 文字を持つ 150 本とエフェクトだけの 44 本のうち 192 本で、文字・長さ・書体・色・大きさ・
  縁取りの層・折り返しが合い、長い字幕が画面の幅に収まった 直す前はドット絵風加工（拡大 120%）と
  拡大縮小して登場（300% から縮む）の 2 本で、拡大した字幕が画面の幅を超えた 残る 2 本はキャラクター用の
  動き（画面中央から歩いて近寄る・カットイン）で、テンプレートの動きのまま字幕が画面の外へ出る 72 本は
  文字を持たない（図形・画面の写し取り・場面切り替え・画像）ので一覧で灰色にする
- 本文は丸ごと差し替える エイリアスの本文の制御文字（`<s>` `<#>` など）は残らない（棚の着せ替えと同じ）
- 話し手ごとに「見た目を選ぶ先」を切り替えて別の見た目にできる 既定は「全員と同じ」 置いた全部が 1 回の
  取り消しで戻る（`burn_subtitles` の `looks`）
- 設定「字幕を置くとき、最後に使った見た目を選んでおく」（既定は切 今まで通り選んでいるテキストがあればそれ）
  覚えるのは全員の見た目だけで、話し手ごとの選択は覚えない（話し手は作品ごとに違う）

### AI が保存した見た目と棚を使う（#328）

AI の道具 `list_looks`（一覧）・`apply_preset`・`place_alias`・`place_template`・`apply_template`・
`import_objects` は、設定パネルの〔プリセット…〕・タイムラインの〔追加〕→〔エイリアス〕・互換の
〔テンプレート…〕と〔オブジェクトを読み込む…〕と同じ手順を通る 手順は `compat/looks.py` の 1 か所
（画面の側に置くと Qt を知らない AI の道具から使えない）で、どれも取り消し 1 回で戻る

- 当て方・着せ方は本人の設定（`Preferences.preset_options` `restyle_keep_wrap`）のまま AI から変えない
- 棚の 1 本は `template_id`（置き場と何本目かの指紋）で指す 名前は分類違いで重なり、ファイルの場所は
  外へ送らない 棚のフォルダの名前は本人の置き場の名前なので「名前と場所」で、断った人には伏せる
- 置き場（プリセットとエイリアス）を書き換える操作（保存・名前と分類の変更・複製・削除・書き出し・
  読み込み）の道具は無い 2026-10-17 に本人が「AI は読むだけ」と決めた 台帳では出さない候補のまま
  理由の文に決定を書いてある
- 棚の配置と ``.exo`` の読み込みは、元のレイヤー n を n 本目のトラックへ置く そこが埋まっている（置く物の
  どれかが同じ時刻のクリップと重なるか、トラックがロックされている）ときは、全部を一番手前の新しい
  トラックへ番号の小さい順に並べる（2026-10-17 本人の決定 `compat/layers.py` の `crowded`） 分ける方式の
  映像トラックも混合の方式のレイヤーも同じ 人の操作（棚の窓・右クリックの棚・〔オブジェクトを読み込む…〕）
  と AI の道具が同じ決まりを通る 前は重なって読み込みごと断られていた
- 2026-10-17 に手元の実物を AI の道具に通して数えた AviUtl2 の配布エイリアス 36 本は置く・着せるが全部
  できた AviUtl1 の `.exa` 67 本は 24 本を置け、効果だけの 43 本のうち 41 本は `.anm` のスクリプトが
  置き場に無く効果を読めない（理由を返して断る） YMM4 の 230 本は 186 本を置け、158 本を着せられた
  （72 本は文字を持たない） `.object` と `.exa` の 103 本は `import_objects` で全部読めた

### 書き出すシーン

書き出しの窓の「書き出す物」でメインかシーンを選ぶ 既定はメイン（開いている物で出る物が
変わると、書き出した物を取り違える） シーンを選ぶと、そのシーンのタイムラインをメインの
所へ差し込んだプロジェクトを書き出す 範囲はシーンのタイムラインで指定した物、出力先の
既定の名前はプロジェクト名とシーンの名前

### 書き出しの形式（#527）

書き出しの窓の「形式」で MP4（既定）・MOV・MKV・WebM と、音声だけの WAV・MP3・M4A・FLAC を選ぶ
形式の表は `engine/encode/formats.py` の 1 か所 窓・AI の `export_video`・書き出しの係が同じ表を引く

- **形式は名前の拡張子で決まる** FFmpeg も拡張子で入れ物を選ぶので、別に形式を持たせると名前と
  食い違う 書き出しの係と AI の書き出しは仮の名前で書くが、拡張子だけは残して渡す
  （`exporter.scratch_beside` `ui/ai_export.py`） 知らない拡張子は `build_settings` と書き出しの係が断る
- **書き出しは仮のファイルに書いてから置き換える**（`engine/encode/exporter.py`） 仮の名前を決める
  `scratch_beside`（書き出し先の隣 拡張子を残す）・仮のファイルへ直に書く `write_export`・付け替える
  `place_export` の 3 つに分け、`export_project` はこれを並べるだけ 書き出し先へ直に書くと、開いた所で
  前のファイルが空になり、中止や失敗で前に書き出した物まで消える `place_export` は付け替える直前にも
  中止を見る（吐き出しの間に押した中止で前のファイルを置き換えない） 別のプロセスの書き出し
  （`export_job.export_anywhere`）は親が `scratch_beside` で仮の名前を決め、子は `write_export` で
  そこへ直に書き、親が `place_export` で付け替える 子の中でもう 1 つ仮のファイルを作ると、子が落ちたか
  猶予を過ぎて止めたときに親の知らない書きかけが残る
- 窓で形式を替えると名前の拡張子も替わり、名前を打ち替えて拡張子を変えると形式が合わせて替わる
  知らない拡張子（`作品.v2`）は付け替えずに後ろへ足す 窓で最後に選んだ形式は
  `Preferences.export_format` に覚える（書き出し先のフォルダと同じく、好みではなく覚えている物なので
  設定画面には出さない）
- WebM の映像は VP9（`libvpx-vp9`）を主にし、AV1（`libsvtav1` `av1_nvenc`）は選べるだけ
  （2026-11-24 利用者の決定） 自動は VP9 だけで、開けなくても AV1 へは落とさない 音声は Opus
  （WebM の入れ物は AAC を受けない） VP9 の既定の選択肢は `encoders.VP9_OPTIONS`
  （cpu-used 4 と行の並列 1080p で 1 コマ 78 ms が 30 ms になり、大きさは 3% 増えるだけ）
- **音声だけの形式は映像を描かない** 描く係も GL も作らず、ミキサだけで 1 秒ずつ混ぜて書く
  （`exporter._export_audio`） 音は映像付きと同じミキサと出力段を通る 鳴る物が無い作品は
  書き出しの係・窓・AI のどこでも断る（無音のファイルを書き上げると、書けたと思って配る）
  別のプロセスの書き出しでも、子は GL を確かめず、映像のエンコーダも確かめない
  60 秒の 1080p30 の作品で、音声だけは 0.3〜1.3 秒（WAV・FLAC・MP3・M4A）、MP4（NVENC）は 10.9 秒
- 音質（MP3・M4A の 128〜320 kbps 既定 192）は窓の中で選ぶ物で、覚えない AI は `audio_kbps` で渡す
  映像の形式の音は今までどおり 192 kbps 可逆の WAV・FLAC にはビットレートを渡さない
  Opus のように作品の標本の速さを受けないエンコーダには 48 kHz で渡す（変換は PyAV の入口）
- AI の書き出しは道具を分けず、`export_video` の形式の 1 つとして扱う（2026-11-24 利用者の決定
  確かめ＝同意の作りを 1 つにする） 音声だけの形式で `codec` `bitrate_mbps` を渡すと断る
  （黙って捨てると効いたと思わせる） 確かめの箱は「音声を書き出します」と形式・音質を出す
- 章（チャプター）は入れ物が受ける mp4・mov・mkv だけ（`CHAPTER_SUFFIXES` 表は `formats.py`）
  ほかの形式では窓の章の欄を押せなくする（値は本人の設定なので残す）
- GIF とプロ用の形式（ProRes・DNxHR）は入れていない（色数と大きさの扱いが別の話になる）

### 持ち出し用パッケージ（#423）

作品（`.sme`）は素材をパスで指すだけなので、素材の無い PC では絵も音も出ない 〔ファイル〕→
〔持ち出し用に書き出す…〕で作品と素材を 1 つのファイル（`.smex` 中身は ZIP）にまとめ、
〔持ち出し用パッケージを開く…〕で作業用のフォルダへ展開して普段の作品として開く
普段の保存・自動の退避・バックアップは今のまま（重くしない） 本体は `engine/package/`

- **品質はそのまま** 素材は再エンコードせず、パケットをそのまま写す（`remux.py`） 既定は使って
  いる範囲だけ（前後に余裕 既定 1 秒） 映像はキーフレームでしか切れないので、範囲の頭の前の
  キーフレームから入れる 前の音を読むエフェクト（リバーブ・ディレイ）を掛けたクリップは、その
  長さだけ頭より前も入れる（`mixer.history_seconds`） 静止画はまるごと
- **時刻（PTS）は元のまま保つ** 作品の中の時刻はどれも素材の原点（`media_origin` 最初の映像の道の頭）
  から数えてあるので、原点が変わらなければ作品を 1 か所も書き換えずに済む 原点を保つため、どの道も
  頭のパケット 1 つ（映像はキーフレーム）を必ず入れる（錨） 錨と使う範囲の間は空きになるが、そこを
  読むクリップは無い 離れた範囲は 1 つのファイルに空きを挟んで入れる（範囲ごとのファイルに分けない
  分けると素材の ID と時刻の付け替えが要る）
- 入れ物は元と同じ種類（mp4・mov・matroska・mpegts） 符号が必ず入るため 時刻を数で持てない入れ物
  （AVI など）・映像と音声の間にほかの道がある素材（落とすと道の番号がずれる）はまるごと入れる
- **写した後に確かめる** 原点・道の並び・回転・色・範囲の頭の絵（画素ごと）を元と比べ、違えば捨てて
  まるごと入れる matroska は時刻を 1ms に丸めるなど、入れ物ごとの癖を推測で信じない
- **付け足しの情報は既定で取り除く**（人へ渡す物なので） 入れ物と道の札（撮った場所・機器の名前）を
  写さず、位置の記録などの後ろの道も落とす 回転（表示の行列）と色の印は道の符号の情報なので残る
  静止画は JPEG の EXIF と PNG の文字の塊を落とし、JPEG の向きだけは向き 1 つの EXIF に作り直して残す
  （`scrub.py`） ほかの形と、範囲を切れずにまるごと入れた物は取り除けないので、終わりの知らせに並べる
- 中の名前は番号だけ（`media/0001.mp4` `files/0001.png`） 元のフォルダ（ユーザー名が入る）を入れない
  設定が指す見つからないファイルは名前だけを残す 目録（`manifest.json`）に物ごとの SHA-256・大きさ・
  入れた範囲・形の版（`version`）と読むのに要る版の下限（`minimum` 自動更新の目録と同じ考え）を書く
- ファイルを指す欄の在りか（`effect:<種類>:<id>/欄` など）を目録の `file_fields` に記す 開く PC に
  スクリプトが無くても、記した欄だけを展開した先（目録に無い物は `missing/`）へ付け替え、ほかの文字は
  触らない 外を指す文字（`//` `\\` で始まる共有のフォルダと、`C:\` `C:/` のようにドライブと根から
  始まる場所）は記していなくても外を指さない場所へ置き換える `C:sample.png` のような根の無い形は
  文と見分けられないので置き換えない 開くときもフォルダの欄に値があれば断る ただし照らせるのは
  開く PC が定義を読み込んでいるスクリプトの欄だけ 読み込んでいないスクリプトはどの欄がフォルダか
  分からないので、上の外を指す文字の置き換えだけが掛かる 目録と作品は大きさに上限を置く
  読み込んでいないスクリプトと、フォルダを指す欄に値のある作品は、どの欄が場所か・フォルダの中身を
  入れられないので書き出しを断る（元の PC の場所が欄に残って人へ渡るため）
- 確かめは映像の道を全部、音の道を素材のチャンネルのまま比べる 解けなかった所がある・比べられない
  チャンネルの数ならまるごと入れる（映像も読めない所があればまるごと） 段階的な JPEG は走査の間の APP と注記、終わりの後ろの別の絵も落とす
- **入れない物** 書体（配る許しが書体ごとに違う）と AviUtl のスクリプト（他人の配布物） 使っている物の
  一覧を目録に書き、書き出した後と、開いた PC に無いときに知らせる 素材の権利は持ち出す人の責任と
  窓と AI の確かめの箱に書く
- 開くときは目録の名前を形で照らし（展開先の外へ書かせない）、空きを見積もって足りなければ書く前に
  断り、全部を SHA-256 で照らしてから仮のフォルダの名前を付け替える 1 つでも違えば消して断る
  展開した作品は素材を展開した先の絶対の場所で指す（相対の場所は `.sme` の形を変えずに済むよう使わない）
- 書き出しも空きを見積もって先に断る 書くのは `fill_atomic`（書き終えるまで前のファイルは無傷）
- 展開する場所は `Preferences.package_folder`（空は `%LOCALAPPDATA%\Sashimono\packages`） 数十 GB に
  なりうるので設定画面で選べる 窓の選び方（範囲・余裕・付け足しの情報）は覚えて次の初めの値にする
- 裏で回す仕事は `ui/package_job.py` の 1 本 人の窓と AI の道具（`export_package` `open_package`
  `package_status`）が同じ物を使う AI の書き出しは書き出し先のフォルダを持ったまま書く（`pinned`）
  AI が開くのは保存していない変更が無いときだけで、展開している間に人が編集したら差し替えない
- 入れた範囲の外へのトリムを断る仕組みと、ProRes などの大きな素材を再エンコードして入れる選択は
  まだ無い（#445 #446） 範囲の外を読むクリップは錨の絵か何も無い所を出す

### マーカーとチャプター（#330）

目印（マーカー）は目盛りの上に旗で出し、目盛りの右クリックと AI の道具（`add_markers` など）が
同じコマンド（`core/commands/markers.py`）を通る 目印は位置で指し、同じ位置に 2 つは置かない
名前の付いた目印 1 つが目次（チャプター）の 1 行（`core/chapters.py`） 名前の無い目印は
覚え書きとして目次に入れない 時刻は書き出す範囲の頭から数える

書き出す動画には、名前の付いた目印をチャプターとして埋める（2026-10-17 利用者の決定 既定は入）
効くのは mp4・mov・mkv だけ（`CHAPTER_SUFFIXES` 形式の表 `engine/encode/formats.py`） 書き出しの窓の「マーカーをチャプターとして
埋める」と `表示 → 設定…` の同じ項目で切れ、窓で替えた値は `Preferences.export_chapters` に残る
AI の書き出し（`export_video` #327）も同じ値を `build_settings` へ渡す（既定を置かず、渡し忘れを型で止める）
チャプターは最初の多重化より前に渡す（後から渡すと mkv の頭の Chapters に入らない）

### 編集の方針（#343）

作品ごとに編集の方針（スタイルガイド `core/model/style.py` の `StyleGuide`）を持つ 使う書体・使う色
（`#rrggbb`）・使ってよい効果（エフェクトの `kind`）は形のある値、字幕の見た目・テンポ・そのほかは文
空の欄は「決めていない」 作品の見た目の決まりなので本人の好み（`Preferences`）ではなく作品に付ける

- 人は ファイル → プロジェクト設定… の「編集の方針」で書く 変えると `SetStyleGuide` が 1 段積まれ、
  取り消し 1 回で戻る 同じ方針の OK は段を積まない
- `表示 → 設定…` の「新しい作品の編集の方針」（`Preferences.new_project_style_guide`）は、新規作成の窓の
  初めの値と、起動した直後の空の作品に入る 開いている作品の方針は変えない
- AI は `get_style_guide` で読み、`check_style_guide` で方針の外の書体・色（字と図形の塗り・縁取りの層
  グラデーションの止まりも）・効果を照らす（`ai/style_check.py` メインとすべてのシーン 描画と音声の欄と
  切ってある効果は数えない 色は各成分 2 までの差を同じ色と見なす） `get_project` の `has_style_guide`
  で有る無しが分かり、AI への説明（`ai/session.py`）が読んで照らすように言う
- AI は方針を変えない 本人が AI に渡す決まりで、AI が自分で緩められると意味が無い 方針を変える道具を
  置かない（`tests/ai/test_style_guide_tools.py` が `ai/operations.py` と `ai/host.py` を読んで見張る）
- 方針の文は本人の文なので、`get_style_guide` は字幕と文字（`text`）を送ると書く `check_style_guide` は
  書体の名前・色・効果の種類とクリップの在りかだけを返す（編集の構成） アプリの設定として同意なしで送る
  `get_app_settings` の好みの写しには、新しい作品の方針の文を載せず有る無しだけを残す
- 保存の形は版 10 の `style_guide`（決めたときだけ書く） 10 はまだ公開版が書いていないので版は上げない
  9 までのファイルは空の方針で開く 色の書き方は読むときに確かめない（目印の色と同じ）
- 上限は書体と色が 30 個（名前 64 文字まで）、効果が 300 個（種類 160 文字まで）、文の欄が 1000 文字
  持てる方針がいちばん長くなる書き方でも、AI の道具の返事 1 回（12000 字）に切らずに収まるように決めた
  （見積もりは `core/model/style.py` 試験は `TestLongGuides`） 効果は窓の一覧（自前だけで 106 種）から
  印を付けて選ぶので、書体と同じ数にすると「1 つだけ使わない」方針が作れない 種類の長さは手元の AviUtl の
  スクリプトで最長 79 字だった 窓は文の欄と効果の印のどちらを変えても確かめ、上限を越えたら OK を押せなくする
  本人の設定から読むときは、上限を越えた分・長すぎる名前・読めない色だけを落とす（`StyleGuide.fitted`
  丸ごと捨てない） AI の道具は効果と食い違いの一覧を切って返し、手で書き換えた長すぎる方針は一番長い所から
  切って `truncated` を付ける（返事が上限を越えて打ち切られることは無い）

### 演出の型と密度（#470 #476）

AI が映像側の演出を見立てて付ける（#470）前に、付いた演出を数で言えるようにした 型の定義と数え方は
`core/direction.py`（Qt もエフェクトの定義も知らない）、AI の道具は `measure_direction`（読むだけ・編集の構成だけを送る）

- 型は寄る・ずらす `zoom`・揺らす `shake`・場面切り替え `transition`・テロップ `telop`・効果音 `sound`・色 `color`・
  テンポ `cut` の 7 つ（`DIRECTION_KINDS`） 型を足すときは一覧と `direction_events` の両方へ足す
- 演出を付ける道具は専用の種類を作らず人と同じ物で表す（#331）ので、数えるときも作品の中の物を読む
  寄る・ずらすは素材とシーンのクリップの固定の配置の拡大率と位置の線で、休みの値（最初の点）から離れてから
  戻るまでを 1 回に数える 点ごとに数えると、寄って戻す 1 回が 3 回に見える テキストや図形の配置の動きは
  登場の動きなので数えない 揺らすはランダム移動の X・Y・Z の幅の線（固定の幅の軸も含め、項目が無ければ定義の既定）
  休みへ戻った点で区切り、最後の点より後もクリップの終わりまで見る クリップの外に残った点は見ない
- 数えない物 切ったクリップとエフェクト・起こしから置いた字幕（`subtitle_origin`）・映像の音・
  10 秒を超える音（BGM）・ナレーションのフォルダ（`narration`）の声・ミュートやソロで出ないトラック
  数えると字幕や BGM で密度が埋まり、外したつもりの演出が残って見える
- 色は呼び手が渡す種類（AI の層はエフェクトの定義の分類が「色」の物）で数え、覆う長さの割合も返す
- シーンのクリップは 1 本の絵として数え、中は辿らない 同じシーンを 2 か所に置くと中を 2 倍に数えるため
  中は `scene_id` を渡して測る
- やりすぎの目安は型ごとの間隔の下限（寄る 8 秒・揺らす 10 秒・場面切り替え 10 秒・テロップ 3 秒・
  効果音 2 秒・カット 1 秒）で、引数 `min_gaps` で上書きできる 強さの好み（控えめ・ふつう・派手）は
  段 3（#478）で設定画面に出すので、ここは測るための線にとどめ、`Preferences` には足していない
- 方針（#343）があれば、方針の外の書体・色・効果の数を `outside_guide` に添える 在りかは `check_style_guide`

### 演出のレシピと強さ（#470 #478）

AI が演出を付けるときの決まりを、指示の文でなく宣言（レシピ）として `core/direction_recipes.py` に持つ
指示の文に書くと、同じ素材・同じ頼みでも付ける数が変わり、数えて試せない

- レシピは「手がかり（`find_highlights` の signals と同じ名前）・付ける物（寄る・揺らす・効果音）・強さごとの
  1 分あたりの上限と強さの値」を持つ 同じ型どうしの間隔は `60 / 1 分あたりの上限` 秒より詰めず、段 1 の
  やりすぎの線（`DirectionKind.min_gap_seconds`）より必ずあける
- ジャンルごとのひとそろい（`RECIPE_SETS`）は最初は実況だけ 数は作品 A〜C（#477）を測った結果から置いた
- 強さ（控えめ・ふつう・派手）とジャンルは `表示 → 設定…` の「演出:」の 2 つ 既定は実況・控えめ
  （2026-11-16 利用者の決定） 頼みの文で言われたときだけ AI が `get_direction_recipes` の引数で変える
- 方針（#343）の使ってよい効果の外を使うレシピは外して `left_out` に返す 効果音は本人が取り込んだ音だけ
  （同梱しない） 出どころはエクスプローラーに登録したフォルダ（#522）か、作品に取り込んだ音
- `plan_direction` は手がかりから付ける物を選ぶ 強い順・同じ強さは早い順に選ぶので、同じ手がかりなら
  毎回同じ計画になる

### 演出の計画を一覧で外して一括で付ける（#470 #479）

演出は数が多く、1 つずつ確かめると人の手間が増える AI がそのまま付けると、外したい 1 つのために全部を取り消す
ことになる 確かめ方は、計画を一覧で見せ、外す物だけ外して一括で付ける（2026-11-16 利用者の決定）

- AI は `find_highlights` の区間を `propose_direction` に渡す レシピで選んだ項目（時刻・何を・強さ・理由）を
  AI のパネルの演出の計画の欄（`ui/chat/direction_box.py`）に印付きで出す 作品は変えない
- 人が印を外して〔付ける〕を押すと、残りを 1 つの取り消しの段（`演出の計画を付ける`）で付ける
  項目ごとに今の作品から命令を組む（先に全部を組むと、同じクリップの 2 つ目の寄りが 1 つ目を消す）
  計画の後でクリップが消えた項目は飛ばし、残りは付ける AI が応えている間は〔付ける〕を押せない
  （AI の 1 回の指示の段に混ざり、計画だけを取り消せなくなる）
- 寄る・揺らすは手がかりを拾ったクリップへ付ける すでに同じ型の動きがある所は計画に入れない（人が手で整えた
  配置を上書きしない #427 #428 と同じく、人が作った物を AI が黙って壊さない）
- 効果音は AI が `sound_media_id` に本人の素材（音だけ・10 秒以下）か、`sound_file_id` に登録したフォルダの音（#522）を渡したときだけ入れ、効果音のトラックへ置く
- 計画は作品ごとに 1 つ、記憶の中だけに持つ 別の作品を開いたら閉じる 付けた後は `get_direction_plan` で
  付けた物を読み、`measure_direction` などで確かめる

### エクスプローラーと、登録したフォルダの効果音と BGM（#520 #521 #522）

AI の通しの確かめ（#414）で効果音と BGM が 1 つも付かなかった AI は本人の素材だけを使う決まりで、
作品に音の素材が無かったため 素材の出どころは、アプリの中のエクスプローラーで利用者が登録した
フォルダにした（2026-11-24 本人の決定） 素材はアプリに同梱せず、ネットからも取らない
権利の確かめは登録する人に任せ、配る物に他人の素材を入れない

- 登録の型と見て回る所はコア（`core/material_library.py`） 画面（`ui/explorer.py`）は薄くする
  登録は `Preferences.explorer_folders` に持ち、エクスプローラーのパネルと `表示 → 設定…` の両方から変える
- 分類はフォルダごとに 1 つ（効果音・BGM・動画・画像・その他） ファイルごとのタグは作らない
  同じフォルダを 2 つの分類で登録させない（AI に使わせない分類へ移したつもりでも、もう片方から選ばれる）
- 見て回るのは `os.scandir` で 1 段ずつ リンクの先のフォルダには入らない 1 つのフォルダから
  拾うのは `SCAN_LIMIT` まで 消えた・移ったフォルダは登録を残して知らせる（外付けのドライブを
  挿し直せば戻る物を勝手に外さない）
- 画面の作りはメディアブラウザーの考え方に合わせた（2026-11-24 本人の要望） 左に登録したフォルダを
  分類ごとに束ねた木（下のフォルダは開いたときに 1 段ずつ読む）、右の上に今いる場所・名前と種類の
  絞り込み・〔一覧〕〔アイコン〕・アイコンの大きさ、中身、右の下に下見のプレーヤー 名前で絞るときと
  分類の根を選んだときだけ下まで探す パネルが狭い（幅 560 未満）と木を上・中身を下へ並べ替え、
  中身は巻物に入れる（素材一覧と重ねた左の列が窓の最小の高さを決めるため `test_narrow_window`）
- 右側の一覧とアイコンの頭には、今のフォルダの下のフォルダを名前の順に並べる（#554 本人の要望）
  どの列で並べ替えてもフォルダは頭のまま ダブルクリックか Enter で中へ入り、左の木の選びも今の枝の
  中で辿って動かす（木の頭から探すと、お気に入りの中で入ったのに登録したフォルダの枝へ移る）
  〔上へ〕（Backspace）は木の親へ戻り、登録したフォルダとお気に入りのフォルダの根では押せない
  場所の表示は段ごとに押せる 分類の根では登録したフォルダ、お気に入りの根では印を付けたフォルダを並べる
  名前で絞っている間はファイルだけ フォルダの行は引けず、〔タイムラインへ〕・下見・読み込むの対象に
  しない（ダブルクリックの好みはファイルの行だけに効く）
- 一覧は列のある表（名前・種類・長さ・大きさ・解像度・フレームレート・更新日・フォルダ） 列の見出しで
  数の順に並べ替える 測っていない値は空で出し、裏のスレッド（2 本）で測って埋める 測った物は AI の
  道具と同じ控えに入る アイコンは動画の頭の 1 コマ・画像・音の波形 裏で作り、`explorer_thumbs`
  （キャッシュの置き場）へ `.npy` で覚える（裏のスレッドで Qt の絵を作らないため）
- 下見のプレーヤー（`engine/audio/library_sound.py` の `PreviewPlayer`）は作品の再生とは別に鳴らし、
  鳴らす前に作品の再生を止める 音と絵は別のスレッドで今の位置から読み、頭から全部は読まない 絵は
  長い辺 960 まで間引いてから画面へ渡す 音は波形と再生位置の線を出し、押した所へ飛ぶ Space は焦点が
  エクスプローラーの中（名前の欄を除く）にあるときだけ下見の再生と停止にする（ショートカットより先に
  受け取る） ダブルクリックは下見で再生（既定）かタイムラインへ置くかを設定で選ぶ
- タイムラインへはファイルの URL を載せて引く（OS のエクスプローラーから落としたのと同じ読み込みを
  通り、取り消し 1 回で戻る） 〔タイムラインへ〕は再生位置へ置く 右クリックの〔素材一覧へ読み込む〕は
  置かずに素材一覧へ入れる（`import_media` の `pool_only`）
- お気に入り（2026-11-24 本人の要望） ファイルとフォルダに印を付け、木の一番上の「お気に入り」の根に
  まとめる 根を選ぶと印を付けたファイル、フォルダは木から中へ辿れる 付け外しは右クリックと一覧の印の列
  アイコン表示は名前の頭に印を出す 覚えるのは本人の側（`Preferences.explorer_favorite_paths` 場所で
  覚える 欄の名前を `_paths` で終えて、AI へ送る設定の写しで名前と場所として伏せる） 消えた・移った物は
  外さずに「（見つかりません）」と出す AI は `search_library` の `favorites_only` で絞れるが、見て回るのは
  AI に使わせる分類のフォルダだけなので、分類の外の物はお気に入りでも出ない
- 前回の場所 最後に開いていたフォルダと選んでいたファイルを覚え、次の起動でそこから開く 消えていれば
  先頭から 好みではなく覚えている物なので設定画面には出さない 選び直しのたびに設定を書かないよう、
  窓を閉じるときに書く
- 画面のスレッドで素材やフォルダを開かない（#549 のレビュー） 中身を読むのは 1 本の裏の仕事（頼みの番号が
  変われば古い結果は捨てる 読み終えるまで前の一覧は触れない）、下見の素材を調べるのも裏 裏の仕事は
  デーモンのスレッドで回す（`ThreadPoolExecutor` は終わるときに走っている仕事を待ち、応答しない登録先で
  アプリが終わらない） 場所を移ると始まっていない仕事は飛ばす 測った値・見本の絵・波形は頼んだときの
  ファイルと組にし、作っている間に差し替わった物は覚えない 裏の仕事の名前にはファイルの版を入れ、
  同じ版の仕事は走っている間に頼み直しても 2 本目を始めない（違う版は受け付ける） 版は印・大きさ・
  更新時刻で、分類は入れない（分類を付け直しただけなら走っている仕事の結果を使う） 今の行に同じファイルの
  別の版があれば、遅れて届いた古い版の測った値は控えにも入れない
- 控え（測った値の JSON・見本の `.npy`）が壊れていても投げずに作り直す 深すぎる入れ子の JSON
  （`RecursionError`）と、途中で切れた・形の合わない `.npy` も同じ
- 測った値の控えは一覧を読む裏の仕事で先に読む 読むのは錠の外で、終わりの保存を待たせない
  `search_library` の終わった仕事は、次の仕事を作るときに外す（違う名前で探すたびに残さない）
- 測れなかったファイルは、記憶の中だけに 10 分覚えて測り直さない（控えのファイルには書かない） 覚えないと、
  読めないファイルが頭に並んだときに AI の 1 回の呼び出しで測る数を同じ物で使い切る 書くと、一時だけ
  応えなかったドライブの物を、挿し直して起動し直しても測り直さない
- 登録したフォルダの中に別に登録したフォルダがあれば、AI が見て回るときはそこを境にする（そのフォルダ自身の
  分類が AI に使わせる物なら、それとして見て回る） 親の分類で子の素材を拾うと、子の分類の決まりが効かない
  ファイルのリンクは実体が登録したフォルダの中で、別の登録の中でないときだけ拾う AI へ送る設定の写しにも、
  AI に使わせない分類の登録したフォルダは載せない
- 下見の再生には「出口を開いている」と「鳴っている」の 2 つの段がある 音のある素材は出口を開き終えてから
  時計を進め、絵もそれまで待つ（開く間に進めると、短い効果音が鳴らずに終わり、絵が巻き戻る） 止めた・飛んだ
  ときは出口に書いた分を捨て（`abort`）、自分で最後まで書いたときだけ鳴らし切る 終わりまで鳴って止まった
  ときだけ次の〔再生〕を頭からにし、終わりの近くへ飛んだ所からは頭へ戻さない 音だけの素材で出口を
  開けなければ止まった形へ戻す 鳴っている間の終わりは音の仕事だけが決め（鳴らし切ったとき）、時計で決めるのは
  音の無い素材と、音を鳴らせなかった動画だけにする（終わりを決める所が 2 つあると、短い音で画面が先に
  〔再生〕へ戻り、止めても止まらない） 最後のブロックを書いた後も、時計が終わりへ着くまでは止める・飛ぶで
  出口の残りを捨てる（出口の鳴らし切りは残りを鳴らし終えるまで返らない） 一時停止の再開は出口へ書いた所より
  先へ進めない（最初の読み込みが遅い短い音で、時計だけが末尾へ進んだ所から再開しない）
- `search_library` はまだ測っていない物を裏のスレッドで測り、測り終えてから答える（`Pending`） 長さで
  絞る頼みは、測っていない物が残る間は続き（`next_offset`）を出さない（後で測れた物が前の行に入るため）
  音を読めずに大きさを測れなかった物は、長さは使うが控えのファイルには書かず、10 分で測り直す
- 木の下のフォルダも裏で読む 前回の場所を開くときは、読み終えるのを待たずに目当ての場所までの項目を
  作って辿り、読み終えたら本当の名前に直す 名前で絞るときは見て回る途中で絞ってから上限を当てる
  親と子を同じ分類で登録したときは、同じファイルを 1 つにまとめて子の物を残す
- ジャンクションも辿らない（Windows では `is_dir(follow_symlinks=False)` がジャンクションにも真を返す）
  リンクの実体は、実体を含む登録のうち一番深い物の分類で決める
- 演出の計画の〔付ける〕は、取り込む効果音をその時の設定でも AI に使ってよいか確かめ、計画の後で同じ
  ファイルを取り込んでいればその素材を使う 計画の後でファイルが差し替わった（大きさか更新時刻が違う）
  ときは、人が同じ場所のファイルを取り込んでいても付けない 版は調べる前と後で取り、違えば計画を断る AI へ送る設定の写しには、AI に使わせる分類の登録の中のお気に入りと前回の場所だけを
  載せる（どの登録の中でもない場所も載せない 登録を外した後に残った場所が外へ出る）
- 見て回って見つけたファイルの印と場所は記憶の中に覚え、AI が印で指したときは、その場所が今も AI に
  使わせる登録の物かだけを確かめて引く（置く道具は画面のスレッドで動くので、見て回り直さない
  覚えていない印は `find_for_ai(..., scan=False)` で見て回らずに断り、`search_library` を呼び直させる）
  置く道具の断りの文に出る、まだ取り込んでいない素材の名前は印に置き換える（伏せる表は作品の素材の
  名前しか知らない）
  場所を含む登録のうち一番深い物で決めるときは、そろえた場所の深さで比べる（`MaterialLibrary.owner_of`）
- 木の登録とお気に入りがあるか・ファイルかフォルダかと、前回の場所があるかも裏で確かめる 確かめる前は前に
  確かめた結果で出し、確かめ終えたら作り直す 見本の絵と波形は今の一覧の分だけ持つ
- AI が使ってよい分類は利用者が選ぶ（`Preferences.explorer_ai_categories` 既定は効果音と BGM だけ）
  選ばれていない分類のフォルダは、名前も AI に見せない `search_library` が分類・名前・長さで探し、
  `file_id`（場所から作った印）を返す 場所そのものを渡させないのは、名前と場所を送らないと決めた
  人の所で AI が伏せ字の場所を読めず、選んだ物を指せなくなるため
- 選ぶ手がかりは名前・フォルダの名前と、測って覚えた長さと頭の 1 分の大きさ（積分ラウドネスと山）
  雰囲気の見積もりはしない（本人の決定） 見て回るのも測るのも裏のスレッドで、1 回の呼び出しで測るのは
  `LIBRARY_MEASURE_PER_CALL` 個まで（1 本ずつ頭の 1 分をデコードするので、何百本もを 1 回で測ると
  答えるまで長く待たせる） 測った物は `explorer_measures.json`（キャッシュの置き場）に覚え、
  大きさか更新時刻が変わったら測り直す 書くのは窓を閉じるとき（道具のコードはファイルを書かない）
- 使う道具は `place_sound`・`place_media` の `library_file_id`（取り込みと置くのが同じ取り消しの段）と、
  `propose_direction` の `sound_file_id`（計画に出すだけでは取り込まない 〔付ける〕で素材へ入れてから
  置く 計画の欄に音の名前を出す） 前に取り込んだ同じファイルはその素材を使う
- BGM は頼まれたときだけ付ける（`Preferences.explorer_ai_bgm` 既定は切） 敷いたら `duck_audio` で
  声と重なる所を下げる 使った素材の名前とフォルダを返事に書く
- 登録が無い・使ってよい分類が無いときは、今までと同じく付けずに理由を返す

### 過去の作品から方針の下書き（#470 #477）

方針（#343）は本人が手で書くしかなく、書かれていない作品では AI が演出の加減を決める材料が無い
本人が仕上げた作品（`.sme`）を測って、方針の窓の欄へ下書きとして入れる 数えるのは `ai/style_draft.py`

- 方針の窓（ファイル → プロジェクト設定… と、`表示 → 設定…` の新しい作品の方針）の〔作品から下書き…〕で
  作品を 1 本選ぶ 読む範囲は本人が選んだ作品ごと 書き出した動画は読まない（測れるのはカットの長さくらいで
  手間に見合わない 2026-11-16 利用者の決定）
- 読むだけで開く（`load_project` 古い形式の写しも作らない 更新時刻も変えない） 本人の仕上げた作品なので
  書き換えると、どれをいつ直したかの手がかりが消える
- 書体・色・効果は、照らし（`ai/style_check.py`）と同じ `clip_styles` `track_styles` で数え、使った物を多い順に
  全部入れる 一部だけを入れると、下書きのまま確定した作品を照らしたときに本人が使った物が「方針の外」と返る
  切ったクリップは数えない（照らしも数えないようにそろえた）
- テンポの欄にはカットの長さ（4 分の 1・中央・4 分の 3）と、型ごとの 1 分あたりの回数（`measure_direction`）を
  書く 字幕の見た目の欄には、いちばん多い字幕の書体・大きさ・字の色・縁取り・掛けた効果を書く（縁取りを
  効果 `border` で付ける作品があり、書かないと「縁取りなし」と読む） 作品に字幕が無ければ
  今の欄を残す そのほかの欄は触らない
- 下書きの文には数と書体・色・効果の種類だけを書き、作品の名前・素材のファイル名・テキストの本文は書かない
  方針は AI へ送る物で、作品の外へ出ていく
- 確定は本人が窓で直して OK を押したとき 今までの方針の窓と同じく `SetStyleGuide` が 1 段積まれ、取り消し
  1 回で戻る キャンセルなら何も変わらない 読めない作品は理由を窓に出し、欄は変えない

### 再生速度とジャンプカットのつなぎ目（#332）

再生速度は `core/commands/speed.py` の `ChangeSpeed` 1 つで変える 長さを保つ変え方は設定パネルの
「再生速度」と同じ、中身を保つ変え方は素材の同じ範囲を流す長さにする（近いフレームへ丸める）
どちらもリンクした相手に同じ値を入れ、ロックした相手・後ろのクリップにぶつかる長さ・素材の時間を
持たないクリップは断る（飛ばすと絵と音がずれる） 中身を保つ変え方では、キーフレームも中身の
同じ時刻へ動かす（2 倍速で頭からのフレームが半分 重なった点は後ろの点を残す） 長さを保つ
変え方では動かさない 人の入口はタイムラインの右クリック〔速度を変える…〕

つなぎ目の処理（`core/seams.py`）は、人が手で付けるのと同じ物を付ける 新しい種類は作らない

- クロスフェードは場面切り替え（クロスフェード）のクリップを、つなぎ目の 1 フレーム前から置く
  場面切り替えは頭より前に始まったクリップを前の場面にし、その終わりの直前の絵で止めて溶かすので、
  真ん中に置くとつなぎ目で急に半分まで溶けた絵が出る 次のつなぎ目の切り替えと重ねない長さにする
- 場面切り替えはフィルタと同じく下のトラックにしか効かないので、置き先はフィルタと同じ決まり
  （範囲の絵より上の空いたトラック `insert_clip`） 下から空きを探すと絵より下へ入って何も起きない
- 寄りは後ろのクリップを 1 本おきに配置の拡大率の欄で拡大する 前後の大きさがもう違う所と、
  拡大率をキーフレームで動かしている所は触らない（掛け直しで拡大が重ならない）
- 音は前のクリップの終わりと後ろのクリップの頭の音量フェードの欄を、頼んだ長さ以上にする
  人が付けた長いフェードは縮めず、キーフレームで動かしている欄は触らない
- 処理する前後のクリップの対は `SeamScope` で絞る フレームだけで探すと、同じフレームで区切れている
  別のトラックの関係の無いクリップまで処理し、そこの短いクリップのせいでクロスフェードごと断られる
  探したつなぎ目と無音カットは同じ素材を飛び飛びにつないだ対だけ、右クリックは選んだクリップと
  リンクした相手の対だけ、AI が位置を名指ししたときは全トラック（`track_id` でそのトラックに絞れる）
- 無音カットと 1 回の取り消しにまとめる時は、詰めた後のクリップの ID が当てるまで決まらないので、
  フレームだけを持つ `SmoothCuts` を `RippleCut` の後ろに積み、当てる時に前後のクリップを探す
- 人の入口はタイムラインの右クリック〔つなぎ目を目立たなくする…〕（選んだクリップの頭と終わりの
  つなぎ目）と、無音カットの窓の「つなぎ目も処理する」（既定は切ったまま） どちらも AI と同じ
  命令を通し、窓で変えた値はその 1 回だけ
- 処理の種類と長さの既定は `Preferences.seam_*`（`表示 → 設定…`） 既定は短いクロスフェードと
  20 ms の音のフェード（寄りは画面の端が欠けるので、知らない人が困らない側にしない）

### 詰めるときの重ねの層（#413）

通しの確かめで、つなぎ目の処理の後に頭を詰めて消すと、消した素材のレイヤーだけが詰まり、場面切り替えの
レイヤーが元の時刻に残った AI はつなぎ目とのずれを直せず、全部を戻すことになった

- 「削除して詰める」（`RemoveClip` `RemoveClips` の `layers`）は、番組の時間が抜けるときだけ別のトラックも
  同じだけ詰める 抜けるのは、消した範囲に同じ種類の中身が別のトラックに残らないとき（`_programme_gap`）
  上に重ねた絵や効果音を 1 つ消しただけなら下の映像が続くので、字幕は動かさない 絵を消したときは絵だけを
  見る 下で BGM が鳴り続けていても番組の切りに変わりはない 残るかは実際に映る・鳴る物で見る（`_on_air`
  `active_picture_tracks` と `sounding` を通す） ミュート・ソロ・無効で出ていない物は数えない
- ソロは削除した時点の状態で効く ソロ中に詰めると、隠れた絵は無い物として字幕も動き、ソロを外すと隠れていた
  トラックだけが元の時刻に残る
- 動かすのは後ろの物すべて（字幕・テロップ・場面切り替え・効果音）と目印と書き出す範囲 消した範囲に
  掛かったテキストと、範囲の中で終わる・始まる音は無音カットと同じように切る 範囲の前後へまたいだ中身が
  あるトラック（BGM）とロックしたトラックと、それらのリンクとグループの仲間は動かさない（`_held_tracks`）
  またいだ曲を切ると音が飛び、続きの曲だけを動かすと前の曲へ重なって削除ごと断られる
- 重なった別々のクリップをまとめて消すときは、時間のつながった塊ごとに 1 回の切りとして見る（`_cuts`）
  1 本ずつ見ると、消す相手の片方が残る絵に数えられて字幕が付いてこず、トラックごとに詰める量もずれる
- 範囲の中に収まる別のトラックの物は一緒に消える 黙って消えないよう、AI の答えの `clips_removed`
  `removed_clips` と、人の状態の行で知らせる（`ripple_casualties` `casualty_notice`） `cut_range` と `jet_cut`
  の答えと、人の無音カットの窓も同じ 焼き込んだ字幕は `subtitles_removed` と `removed_clips` の `subtitle`、
  人の文では頭に出す 字幕の欠けは見る人にそのまま届くので、効果音に紛れさせない 無音カットで頼んだ物に数える
  のは全部が無音のクリップだけ（`cut_targets`） 同じ素材の別の音声のクリップと、話している所を含むのに
  ほかのクリップの無音に巻き込まれたクリップは知らせる
- 何百か所を切る命令は 1 回の走査にする（`_cut_ranges` と `core/jetcut.py` の `_SilenceIndex`） 範囲を 1 つずつ処理すると
  範囲とクリップの数の掛け算になる 映像と音声 300 組・字幕 300 件の作品の 250 か所で、無音カットは 1264 ms から
  42 ms、つなぎ目の処理付きは 2737 ms から 406 ms になった（2026-10-31 合成の作品 手元の機械） 結果が 1 か所ずつ切るのと同じことは
  `tests/core/test_ripple_many.py` が見る 飛び飛びの詰める削除（`_ripple_out`）は切りごとに全体を見るので、
  同じ作品の 150 か所で 279 ms
- 切った所に掛かった場面切り替えは外す（`_cut_clip` 無音カットも同じ） 溶かす相手のつなぎ目が無くなり、
  欠片を残すと 1 コマの溶けが並ぶ 付け直しは `smooth_cuts`
- 本人の設定 `Preferences.ripple_layers`（`表示 → 設定…` 既定は入り）で切れる コアの既定は偽で、
  入口（画面の `TimelineView.delete_selected` と AI の道具）が必ず渡す
- AI には、ロックしていない全部のトラックから同じ範囲を切る `cut_range`（`RippleCut` を通す）もある 書き出す
  範囲は切った分だけ詰めて残す（`keep_area`） 無音カットは飛び飛びに切るので前と同じく外す どの道具も、
  書き出す範囲が変われば `work_area`、目印が消えれば `markers_removed` を答えに出す
  詰める削除の答えの `tracks_moved` `tracks_left` `layers_followed` は `ripple_report` が 1 つの決まりで出す
  番組の時間が抜けた範囲からクリップごとに居るべき位置を決め、消す前と後を比べる 居れば付いてきた、居なければ
  置いていかれた（曲のまたぎのように短くなるはずの物が同じ長さのままなのも置いていかれた）トラック単位で
  判定しないので 1 本が両方に入ることがある 尻が切れて短くなっただけの物はどちらでもない
  `layers_followed` は字幕か重ねの層を見て、置いていかれた物があれば偽、動いた物だけなら真、どちらも無ければ
  `null` 判定を足すときは、この決まりの外に分岐を作らない

### AI の道具の手数を減らす口（#413）

実際の素材で AI に通しの編集をさせて、手数が増えた所と判断を誤らせた所を塞いだ

- `normalize_loudness` は掛ける量が小さいことと基準に合っていることを分ける 山が天井に当たって 1 dB も
  上げられないときに「すでに基準に合っています」と返していた 答えの `reached` と `short_of_target_lu` で
  届いたかを読む `check_output` は、足りないのに山が天井にある音量の問題を `ask` へ回す（`fixes.py` の
  `_AT_CEILING`） `auto` のままだと同じ道具を勧め続け、直す回数を使い切る
- `place_media` の `ranges` は素材の一部を順に並べて置く（`place_media_spans`） 全体を置いて分割を
  繰り返すと 1 か所に何回も呼ぶ
- `transcribe` と `transcription_status` の `wait_seconds` は `Pending` で待つ 待つ関数は字幕パネルの
  `transcription_waiter` で、見張り（`poll_transcription`）が結果を取り込んだ後に知らせを立てる
  `get_subtitles` は起こしの途中なら `transcribing` と案内を返す 空の一覧を「字幕が無い」と読ませない
- リンクした映像と音声は同じ字幕を 2 回出していたので、`project_timeline` が同じ時刻の同じ字幕を 1 つにする
  同じ素材を 2 回置いた物は時刻が違うので残る
- `analyze_audio` の `jet_cut` は無音カットの `threshold_db` の勧める値と切れる見込みを返す
  （`engine/audio/silence.py` の `suggest_silence`） しきい値を 1 dB ずつ上げたときの、切れる秒の増え方の
  最初の山が終わる値で、話の間の環境音を含む 全体で一番増える所を選ぶと、話の谷の増え方が上回る素材で話を切る 探す範囲は鳴っている一番静かな所から話の大きな所（99.5 % 点）の 15 dB 下
  までで、間と話の割合に寄らない 範囲が空なら鳴り続ける曲か部屋の音だけと読んで勧めない 周期的な打楽器は
  音の山では話と分けられないので、音楽が主の素材は `analyze_audio` の見分けで断る 見分けはタイムライン全体を
  調べ終えた結果でだけ読み、途中や範囲を絞った呼び出しでは値を返さない 切れる見込みは
  `detect_silence` と同じピークの細かさで数える 2 時間の素材で 0.4 秒ほど掛かるので、`analyze_audio` は `Pending`
  で AI のスレッドに数えさせ、画面のスレッドでは数えない 答えは波形ごとに覚える（`_SUGGESTED` 画面の波形の絵と
  同じく弱参照で持ち、同じ物かを確かめて引く 解析し直せば別の波形になる） 本物の素材で AI が何度も切って戻して着いた値（-36 dB 54 か所）と同じ値に
  なった 見るのはタイムラインで一番長く鳴っている素材の波形（`jet_cut` が見る物と同じ）で、混ぜた音では
  決めない RMS で見る `silences` の `silence_db` とは数が合わない 素の無音は間の音量を探す数に入れない
- `set_param` の `clip_ids` は同じ値を何本にも渡す 手元で当ててから積むので、1 本でも当てられなければ
  何も変えない

### ナレーションの生成（#335）

2026-10-20 に利用者が決めたとおり、声は本人が入れて起動した VOICEVOX 互換のエンジン（VOICEVOX・
AivisSpeech）に作らせる 部品は同梱しない（配る zip と使用許諾の一覧は変わらない 声のモデルの規約への
同意は、本人がアプリを入れたときに済んでいる） 外の有料のサービスは入れない

- 口は `engine/audio/voicevox.py`（Qt を読まない） `/engine_manifest`（名前と表記の頭）→
  `/speakers`（声の一覧 歌の声は外す）→ `/audio_query` → `/synthesis` の順に呼ぶ AivisSpeech は
  1 回 100 文字までなので、台本は文の切れ目で 100 文字以下の塊に分けて作り、WAV をつなぐ
  （形の違う塊は断る） 1 回に読ませるのは 500 文字まで 長い台本は場面ごとに分けて頼んでもらう
- つなぐのは自分の機械の中だけ（`check_engine_url` ループバックの番地 127.0.0.0/8 と ::1、と localhost への http だけ 127.0.0.1 以外のループバックも機械の外へ出ないので許す）
  `http.client` で直につなぐので、環境変数のプロキシも転送（3xx）も通らない ナレーションの機能が台本の文を
  渡すのはこのエンジンだけで、外へ出る道を作らない（AI への指示に書いた台本は、指示として Claude を通して
  Anthropic へ渡る これは AI アシスタントの送る物 人の窓に書いた台本は窓から AI へ送らない 作った字幕を AI が
  読むときは、ほかの字幕と同じく字幕と文字として同意を取る） エンジンの断りの本文は文を書き返すので、AI へ返す断りの文に載せない
- AI の道具は `list_voices`（読むだけ 声の一覧・表記・既定の声と、頼んだ声か既定の声の規約の文
  `/speaker_info` の `policy`）と `generate_narration`（取り消せない操作 毎回確かめる）
  エンジンとの話は裏のスレッドで進め、AI のスレッドで待つ（`Pending`） 確かめの中身は編集画面の
  スレッドで作るので、そこでエンジンへつながない（Windows では動いていない所へつなぐと断られるまで
  2 秒ほど止まる） 声の名前と表記は `list_voices` で読んだ一覧から出す（先に呼んでいなければ断る）
- WAV は作品のフォルダの `narration\narration_001.wav` から空いた番号へ書く（前に作った声を潰さない
  名前に台本の文を入れない 名前は外へ送る結果に載る） フォルダはホストの `make_narration_folder` が
  決まった名前で 1 つだけ作る（許した後に作る 断られたら何も残さない） 書く場所は `pinned_place` と
  `writable_path`（#350）を通り、書くのはホストの `write_narration`（書いてから名前を付ける）
  保存していない作品は、書く場所が無いので断って保存を案内する
- 書いた WAV を本物の読み方で読み込み、音声トラック（混合の作品では空いたレイヤー）の空いた所へ置き、
  使った声の表記（`Project.credits` 「VOICEVOX:ずんだもん」の形）を足す これを 1 回の
  `apply_commands` にまとめ、取り消し 1 回で戻す 書いた WAV は残す（#341 と同じく消さない）
- 表記は作品に覚える（保存形式の版 10 の `credits` 作ったときだけ書く） 書き出しの窓に表記の行と
  〔表記を写す〕を出し、書き終えた知らせと AI の書き出しの知らせ（ステータスバー・`export_video` の
  答え）にも添える 規約は声ごとに違うので、アプリは中身を判断せず、エンジンが返した文を見せるだけ
- 送る物は `_NARRATION`（編集の構成・名前と場所・アプリの設定） 台本の文は字幕と文字に当たるが、
  結果にもエラーの文にも載せない 渡す先は自分の機械の中のエンジンだけ
- エンジンの場所・既定の声・話す速さ・声の大きさ・AI が声を選んでよいかは `Preferences.narration_*`
  （`表示 → 設定…`） 既定は VOICEVOX を起動しただけでつながる場所と、エンジンの一覧の最初の声
  （声の ID はエンジンごとに違う） 設定の窓の〔声の一覧を読む〕〔規約を見る〕は人が押したときだけ
  つなぐ 読むのは裏のスレッド（`ui/voice_fetch.py`）で、返事を止めたエンジンでも窓は固まらない
  （ナレーションの窓も同じ） 場所を変えたら読んだ一覧と選んだ声を捨てる（声の ID はエンジンごとに違う）
  〔規約を見る〕は声の規約とエンジンの利用規約（目録の `terms_of_service`）の両方を見せる 試験は 127.0.0.1 に立てた偽のエンジン（`tests/fake_voice_engine.py`）で押さえ、偽の
  ホストの既定は誰も待ち受けていない番号へ向ける（開発の機械で本物の VOICEVOX へつながらない）
- 声は文ごとに作ってつなぐ（`split_script` は文をまたいで詰めない） 作った文ごとの長さ（`Spoken.lines`）
  から、台本の文をそのまま字幕にして素材に付ける（素材の中の秒で持つので、置いた後に切っても
  字幕が付いてくる 人が書いた文の印を付け、字幕起こしをやり直しても上書きしない） 付けるかは
  `Preferences.narration_subtitles`（既定は入） AI は設定に従い、人の窓だけがその 1 回だけ変えられる
  文と文の間はエンジンの既定（前後 0.1 秒ずつ）のまま 字幕の行の話者（#323）には読ませた声の名前
  （「ずんだもん」）を付ける 話者を分けた起こしの字幕と同じく `get_subtitles`・`place_subtitles` の
  `speaker` で絞れる
- 頼んでから書くまでに時間が空く（確かめの窓・声を作る待ち・規約の問い合わせ）ので、頼んだときの物で
  照らす 書く前に、作品を開き直していないか（`Document.replaced_in_checkpoint` と `generation`）・開いて
  いるシーンが同じかを見て、違えば何も書かずに断る 規約の窓は、問い合わせた声の ID で持ち主を探す
  （待つ間に声の欄を変えても、名前と規約を食い違わせない）
- 人の入口は〔字幕〕→〔ナレーションを作る…〕（`ui/narration_dialog.py`） 台本と声（エンジンの一覧
  から）・速さ・声の大きさ・字幕を選ぶ 窓の既定は本人の設定で、窓で変えた値はその 1 回だけ
  AI と同じ `narration_plan`・`NarrationJob`・`write_and_place_narration` を通し、人の段
  （`Author.PERSON`）として 1 段で積む 取り消せない操作（WAV を書く）の確かめは、人が窓で〔作る〕を
  押したことで足りる（2026-10-20 利用者の決定） 声を作る間は画面を止めず、タイマーで終わりを見る
  人の窓は「AI に声を選ばせない」設定に掛からない 台帳はメニューの行
  書く所（`write_and_place_narration`）を呼んでよいのは AI の本体と人の窓だけ（`tests/ai/test_source_safety.py`）

### 色と音の雑音の自動補正（#336）

AI の道具 `auto_color` と `reduce_noise` は、人が設定パネルで触るのと同じエフェクト（拡張色調補正
`color_grade` と、音のエフェクト「ノイズ除去」`audio_denoise`）を、人の操作と同じ `AddEffect` と
`SetParam` で積むだけ 新しい種類の補正は作らない どちらも取り消し 1 回で戻り、元の素材は読むだけ
外の機械学習のモデルは使わない（#298 の「決めること」） 測るのは取り込みのときに作ってある物だけで、
素材を読み直さない

- 色はサムネイルのシート（`engine/cache/thumbnails.py` 0.5 秒ごと 高さ 72）から、クリップに映る範囲を
  24 枚まで等間隔に選んで測る（`engine/auto_color.py`） 暗い方・明るい方から 0.5% の明るさを黒と白へ
  広げ（倍率は 1.8 まで 暗い夜の絵を昼にしない 黒が 4% 以下で白が 90% 以上ならもう広げない）、
  真ん中が 0.25〜0.65 の外ならガンマで寄せ、色の薄い所（白・灰色の物）の赤・緑・青の平均をそろえる
  色の薄い所が全体の 20% より少ない絵（色の付いた物で埋まった絵・暗い所の多い絵）は、偏りが映っている
  物の色か色かぶりかを見分けられないので白のつり合いを直さない 合わせる相手（`match_clip_id`）があれば、明るさの幅と
  真ん中・色の平均の比・彩度を相手へ寄せる 相手の頭に拡張色調補正があれば、掛けた後の色に合わせる
- 拡張色調補正はクリップの頭（一番先に掛かる所）に積む 測ったのが素材の色だから 頭にもう拡張色調補正が
  あれば、自動補正の欄（明るさのゲイン・オフセット・ガンマ、彩度のゲイン、赤・緑・青のゲイン）だけを
  置き換え、人が足したほかの欄（リフト・色相など）は残す その欄をキーフレームで動かしていれば断る
- しきい値は本人の手元の実素材（色 5 本・雑音の乗った話し声 3 本・雑音の無い声 2 本・音楽 2 本）で
  決めた 画面の録画は何も変えず、暗い夜の実写は真ん中を 19% から 23% ほど（強さ 70%）に留め、
  雑音の乗った話し声 2 本は静かな所が 6〜7 dB 下がって声は 0.5 dB の中、雑音の無い声と音楽と
  雑音の聞こえない話し声には掛けない 素材の名前と中身はどこにも書かない
- 掛けた後の様子は、シェーダと同じ式を numpy で辿って見積もる（`graded`） シェーダを直したら
  ここも直す（`tests/engine/test_auto_color.py` が GPU の絵と比べる）
- 雑音は波形（256 標本ごとの山）から、21 ms ごとの山の小さい方から 10% を雑音、大きい方から 5% を声と
  見る（`engine/audio/noise.py`） 雑音が -60 dBFS 以下なら聞こえないとして、声との差が 20 dB より
  小さければ静かな所が無い（音楽・雑音に埋もれた声・歌の声だけを抜き出した物）として掛けず、訳を `skipped` に書く `force` で掛ける
  同じクリップにもうノイズ除去があれば値を置き換え、切ってあれば入れ直す（重ねて掛けると声まで削れる）
- ノイズ除去（`effects/denoise.py`）は、周波数ごとに直前 1 秒の最も静かな所の大きさを雑音と見て
  （minimum statistics 均すのは 16 フレーム 85 ms 白い雑音で測った倍率 2.2 で平均へ直す）、雑音に近い
  周波数だけを下げる 下げ方は最小位相のフィルタにして 256 標本ごとに前のフィルタから移す
  **先の音を読まない** ミキサは前の音しか読み直さない（`audio_history`）ので、先の音を読む作り（短時間
  フーリエ変換の重ね足し）だとミキサの区切り（0.34 秒）ごとに先が欠けて段が出る 今の作りはある時刻の
  出力がその時刻までの音だけで決まり、塊の切り方に依らず同じ音になる（試験で 1000 標本と 16384 標本の
  区切りを比べる） クリップの頭は見積もりが育つまで（0.3 秒）下げる量を絞る 鳴り始めの声を雑音と
  見誤るため
- 手間はミキサの区切りの頭で 15 ms ほど（48 kHz ステレオ 予算 21 ms リバーブの 16 ms と同じほど）
  見積もりの 1 秒ぶんは窓の FFT と最小値だけで、下げ方とフィルタは出す塊の分だけ作る
- 強さ（`Preferences.auto_color_strength` 既定 70%）と下げる量（`Preferences.denoise_reduction_db`
  既定 12 dB）は `表示 → 設定…` で選ぶ 色の既定を控えめにしたのは、夕焼けの赤みや夜の暗さのように
  わざとそう撮った絵まで平らにしないため 雑音を大きく下げると声の小さい所まで削れて水の中で話すような
  音になる
- 人の入口はタイムラインの右クリック〔色を自動で整える…〕〔ノイズを自動で減らす…〕（2026-10-20
  利用者の決定） 測って命令を作る所は `ai/auto_fix.py` の 1 か所で、AI の道具と同じ計算を通す 窓の
  既定は本人の設定で、窓で変えた値はその 1 回だけ 人の操作として（`Author.PERSON`）取り消し 1 回で戻る
  素材の絵を描かない・音を鳴らさないクリップとロックしたトラックだけなら灰色
- サムネイルは映像の流れごとに作る（`MediaAnalyzer.filmstrip` の `stream` 波形と同じく 1 本目は
  `None` の鍵） 1 本だけだと、映像が 2 本ある素材の 2 本目を映すクリップの色を 1 本目のカメラの絵で
  測っていた タイムラインの絵の並びも映す流れの物を出す

### 縦動画への作り替え（#334）

AI の道具 `reframe` は、横の作品を縦（9:16 など）の作品に作り替える 横の画面の上に縦の枠を置き、
枠の中だけを縦の画面いっぱいに映す 作り替えは解像度の変更（`SetResolution`）と、配置（固定の項目
`transform`）とテキストの欄の値の線の差し替えだけで表す（専用のエフェクトを作らない 人が設定パネルと
グラフエディタで枠の動きを直せるように） 計算は `core/reframe.py`（Qt を読まない）、素材の置き方と
被写体の並びを知っている側は `engine/reframe.py`、被写体の見積もりは `engine/subject.py`

- 背景（画面の 9 割以上を覆う動画と画像）は、横の画面の点 `p` が縦の画面の `k x (p - 枠の中心)` へ
  行くように、拡大率を `k / 置き方の比` 倍、位置を `k x (位置 - 枠の中心) + (k - 置き方の比) x 支点`
  にする 回転・左右反転・支点（中心 X・Y と絵の端の基準）に関係なく同じ式で書ける 置き方の比は、
  画面に収めて置く古いクリップが縦の画面で小さく収まる分（画素で置くクリップは 1）
- 値の線は 1 次の式でだけ書き換える キーフレームの曲がり方は 0〜1 の割合で持つので形が変わらない
  前からの位置の動き（強調の寄りやパン）と枠の動きが両方動く所は 1 次の式で書けないので、その
  クリップの間は枠を止めて（クリップの間の枠の中心の平均）`held_clips` に返す
- 上に重ねた物（テキスト・図形・小さい画像・シーン）は枠と一緒に切らず、縦の画面の同じ割合の所へ
  置き直す（下の字幕は下のまま） 大きさは画素のまま テキストは縦の画面の幅で折り返し（本人の設定
  「字幕の折り返し」の幅 切っていれば折り返さない 配置の拡大の分だけ幅を縮める AviUtl2 の組み方は
  〔組み方を「標準」にする〕と同じ値で替える）、はみ出す位置なら内側へ寄せる 縦の画面より大きい
  画像は縮めて収める
- 枠は場面ごとに決める 場面は「いちばん手前の背景が替わる所」と「素材の場面の切り替わり
  （#319 の `cuts()`）」で区切る 動かし方は `auto`（被写体の動く幅が枠の 6 割に収まれば止め、
  収まらなければなめらかに追う）・`steady`・`follow`・`center`（追わない 解析を待たない）
  追う線は前後の重み付きの平均でならし（ならす長さは設定）、ずれが枠の幅の 4% に収まる少ない点に
  する 場面の最後の点は次の場面の頭まで止める（切り替わりの間に枠が流れると、前の場面が横へ滑る）
- 作り替えるのはメインとすべてのシーン（解像度は作品で 1 つ） AI はシーンを開いているときは断る
  ロックしたトラックに動かす物があれば何も変えずに断る 全部で取り消し 1 回
- 今の作品を書き換える（2026-10-20 利用者の決定） 横の作品も残すなら、先に別の名前で保存する
  （道具の返事・AI への説明・人の窓でそう伝える）
- 枠の位置の見積もりは配置の回転も数える（シェーダと同じく 支点 + 位置 + 回転(-角度) x 拡大 x
  (絵の点 - 支点)） 傾けた絵の中で枠の角がはみ出さない範囲は傾いた四角になるので、範囲は絵の向きの
  四角（`core.reframe.Area`）で持ち、絵の向きで横と縦を別々に寄せる 軸にそろえた箱で内側から取ると、
  傾けた絵ではほとんど枠を動かせなかった 回しながら動く絵は場面の頭の角度で数える
- 場面の間に背景が寄りやパンで動くときは、各時刻の範囲の重なり（絵の向きの区間の重なり）の真ん中へ
  枠を置く 頭の時刻の中心に残すと、大きくパンする背景で後の時刻に枠が絵の外へ出て黒い帯が出た
  重なりが無ければ、どこに止めても絵の外が映るので作り替えを断る 前からの位置の動きを残して枠を止める
  クリップ（`held_clips`）は、場面ごとの枠の平均を、クリップの全体で枠を置ける範囲（同じ数え方）へ
  寄せる 平均のままだと、場面ごとには収まる枠でもほかの場面の範囲の外になり、その場面で絵の外が映った
  クリップの全体で範囲が無ければ、そのクリップを残さず作品ごと断る（`NoPlaceError`）
- いちばん手前の背景が透けるかもしれない間は、奥に見える背景の範囲も重なりに入れる（奥の背景の枠も
  同じ枠なので、入れないと半透明の手前の絵の向こうに奥の絵の外の黒が透けた） どこが透けるかは描かない
  と分からないので、少しでも透けうる物は透けると数える 不透明度が 1 でない時がある（フェードも）・
  合成の仕方がふつうでない・下のクリップで切り抜く・固定の欄でないエフェクトを積む（マスクなどを
  選り分けない）・素材が透明の欄を持つ（PNG など） 透けない手前の背景の下は数えない（隠れて
  見えない奥の絵のために、手前の被写体へ寄せられなくなるため）
- 範囲を数えるコマは、範囲がいちばん狭まりうる所を漏らさずに数える（`_Tracker.area_frames`）
  被写体と同じ 0.25 秒ごとだけだと、場面の最後のコマやキーフレームの折れ目を数えず、ぎりぎり収まる
  パンでその数コマだけ絵の外が映った 範囲の端は位置と大きさの 1 次の式なので、全部の欄のキーフレームで
  区切った区間ごとに、動く欄が直線だけか、動く欄が 1 つでその補間が両端の値の間から出ない（イージング
  3 種・サイン〜円・バウンス・制御点が 0〜1 のベジェ 曲線は細かく引いて確かめる）なら、区間の両端と
  キーフレームの前後と場面の頭と最後だけを数える 行き過ぎて戻る曲線（バック・エラスティック）、
  外へ出るベジェ、別々の曲線で動く 2 つ以上の欄の区間と、回転が動く間はどのコマも数える 配置が動かな
  ければ頭の 1 コマで足りる 1080p の 10 秒ごとに行き来するなめらかなパンの背景で、作り替えの計算
  （`plan_reframe`）にかかった時間（3 回の最短）

| 場面 | 0.25 秒ごと（直す前） | どのコマも | 今 |
|---|---|---|---|
| 30fps 10 分（1.8 万コマ） | 0.25 秒 | 0.65 秒 | 0.25 秒 |
| 60fps 10 分（3.6 万コマ） | 0.44 秒 | 1.26 秒 | 0.44 秒 |

- グループ制御は、受け持つ物と同じく位置を縦の画面の比で置き直す（拡大はそのまま） グループの配置は
  受け持つクリップの配置の後ろで足されるので、外すと受け持つ物だけが比で移りグループの位置は元の
  画素のまま残ってずれた 背景を位置や回転で動かすグループと、回すグループは 1 次の式で置き直せない
  ので、作品を変える前に断る 動かしていないグループ制御は触らない
- エフェクトの画素で決める値（ぼかしの強さ・影のずれ・揺れの幅など `TrackSpec.in_pixels`）は、
  掛かる所で決める 固定の配置より前のエフェクトは置いた絵の上で掛かり、配置の拡大と一緒に拡がる
  画素で置くクリップは何もしなくても枠の中身と同じに拡がる（直すと二重に太る） 画面に収めて置く
  古いクリップは縦の画面で置いた絵が置き方の比だけ縮むので、同じ比を掛ける（掛けないと拡げ直した
  ときにぼかしや影のずれだけが太る） 固定の配置より後ろのエフェクトは画面の上で掛かるので、背景なら
  枠を拡げる倍率を掛ける 掛けた値が欄の表示の範囲を越えることがある（描く側は範囲で切らない）
  AviUtl のスクリプトは定義から画素の欄を読めないので触らない

被写体は、場面の解析（#319 #321）が全フレームを読むついでに数える（`engine/subject.py`）
配る zip には顔や人の検出のモデルを入れない（#298 の「決めること」 配る zip の大きさと使用許諾）
後から入れる画面の解析の部品（#324）があれば顔の位置も足す（下の「顔の位置を足す」 #407）
同じ読み込みで数えるのは、別に読み直すと 4K の 2 分半で 20〜70 秒かかるため

- 動き（前のフレームとの輝度の差 10 を下限に 64 で 1）と、肌色（YCbCr の Cb 77〜127・Cr 133〜173
  輝度 40 以上）を足した濃さを、0.25 秒ごとに横と縦 32 段の分布にして覚える（控えの版は 4 3 までの
  控えは被写体が無いので読み直す） 肌色の重みは動きの半分 画面の肌色が 25% を超えたら重みを
  下げ始め、45% で数えない（肌色の壁や床は人ではなく地 割合で薄めるだけでは地が画面じゅうに残り、
  実物のベージュの地の前で話す人で枠が人ではなく真ん中に決まっていた）
- 枠の中心は、枠に入る濃さがいちばん多い所を選び、入った分の重心へ寄せる 濃さの平均が 0.002 を
  下回る行（止まった風景）は手がかりに数えず、手がかりの無い場面は絵の真ん中を切り出す（`no_clue`）
- 枠に集まっている度合い（`subject.gathering` 0 は画面じゅうに散った動き 1 は全部が枠の中）を
  手がかりの重みに掛け、0.1 未満の行は数えない 散った動き（ゲームの画面の録画）の偏りを追うと、
  枠が 1 秒に画面の幅ほど跳ねた 人の映る実物でも中央値は 0.13〜0.3 ほどなので、外すのは低い所だけ
- 追うときに枠が動ける速さを 1 秒に枠の幅までに抑える（`MAX_PAN_WINDOWS` 抑えた分は
  遅れて追い付く）
- 枠の中心の選び方で、入る量が同じと見る（差が全体の 2% まで）のは、いちばん多い所から途切れずに
  続く所だけ 離れた 2 つの山（同じ大きさの 2 人）の端から端の真ん中を取ると、誰もいない間を切り
  出していた（#407 で直した）
- 精度の限り（道具の説明と返事に書く） 顔の位置が無いと顔かどうかは見ない 肌色に近い物（木の床・
  ベージュの壁・赤い照明）も人と数える 動く物が 2 つあれば多く動く方へ寄る 焼き込まれた字幕やテロップは出入りの
  瞬間だけ動きに数える 位置の細かさは素材の幅の 1/32 ほど AI には preview_range か contact_sheet で
  確かめ、外れた場面は背景の位置の点を直すように言う

2026-10-21 に本人が許した手元の実物 6 本（名前と置き場所は書かない）の頭の 5 分（壊れていた 1 本は
読めた 3 分半）で確かめた 縦 9:16 の枠を決め、16 コマに枠を描いて、人（アバター）が枠に入って
いるかを目で数えた 文字だけの画面のコマは数えない 枠の動く速さは場面の中だけで数える

| 素材の種類 | 人が枠に入ったコマ（直す前 → 後） | 枠の速さ 平均 / 95% 目（画素/秒 直す前 → 後） |
|---|---|---|
| 人が真ん中で話す（肌色に近い地 640x360） | 8/9 → 9/9 | 0 → 20 / 123（前は動かず真ん中） |
| 台所で手元を撮る（720p） | 10/15 → 13/15 | 69 / 374 → 51 / 374 |
| 教室の撮影（人が多い 320x240） | 11/13 → 11/13 | 36 / 180 → 24 / 158 |
| 配信（アバターが左寄り 1080p） | 8/8 → 8/8 | 0 → 0（止めたまま） |
| 配信（肌色に近い絵を描く画面とアバター 720p） | 0/12 → 0/12 | 26 / 97 → 26 / 96 |
| ゲームの画面の録画（人がいない 720p） | 数えない | 204 / 988 → 138 / 634 |

直す前の速さは、散った動きの外しと速さの抑えだけを切って測った値 人が真ん中で話す物の前は、肌色の
地を数えない直しの前の値（枠が真ん中に止まり、たまたま人が入っていた）

外れたのは、肌色に近い絵を大きく映した配信で、枠が右下の小さなアバターではなく絵に決まった物
（肌色の絵の方が濃く、アバターの動きは小さい 見積もりの限り） 解析にかかった時間は 1 分の素材で
0.1〜1.9 秒（論理 20 コア デコード 4 本 場面の解析と同じ 1 回の読み込み） この外れは #407 で
顔の位置を足して直した（下）

#### 顔の位置を足す（#407）

画面の解析の部品（#324 YuNet）が入っていれば、顔の位置（`detect_faces` と同じ結果 場面ごとに数枚）を
被写体の手がかりに足す（`subject.with_faces`） 部品が無い・本人が切った・顔をまだ調べている素材は、
今までの動きと肌色だけで見積もる（断らない）

- 動きと肌色の並びの各行に、同じ場面で顔の見つかったいちばん近い絵の顔を重ねる 場面をまたいで
  使うと、切り替わりの前の人の位置へ次の場面の枠が引かれる 顔の無い絵が 1 枚だけなら前後の顔の
  ある絵で埋め、2 枚以上続けば（人が去った）その間は動きと肌色だけ（`_FACE_REACH` 10 秒） 実物の
  配信では同じ場面の 10 秒ごとの絵の 4 割で確からしさが下限を下回り、いちばん近い絵だけを見ると
  16 コマのうち 5 コマで枠がアバターから外れた
- 顔の確からしさの下限は 0.7（`MIN_FACE_SCORE`） #324 の実素材でゲームの画面の誤りは 0.5〜0.64
  （593 枚中 11 枚 0.8 以上は 1 枚）、群衆の写真の本物の顔は 0.79〜0.92 だった
- 顔の重みは、混ぜた分布の 2/3（`FACE_SHARE`） 合成の素材（枠の幅いっぱいの肌色の絵と小さな顔）で、
  1/2 以下だと絵と顔が同じだけ枠に入り、枠が絵に決まった 1 にしないのは、顔を調べた絵の間の人の動きを
  動きで追うため 顔のある行の濃さは 0.02 を下限にする（止まって話す人が手がかりの下限を下回らない）
- 顔が複数あるときは、確からしさ x 面積で重みを付ける（手前で話す大きな顔を、客席や貼り紙の小さな
  顔より重く見る） 離れた同じ大きさの 2 人は、どちらか一方を枠に入れる（上の枠の中心の選び方）
  並んだ 2 人は両方が入る所に置く
- イラストのアバターは YuNet が拾うことも拾わないこともある 実物の配信 2 本で、人に近い顔のアバターは
  10 秒ごとの絵の半分ほどで 0.7 以上になり、獣の顔のアバターは 1 枚も拾わなかった 拾わない絵は動きと
  肌色だけで見積もる
- 動きと肌色・顔の位置は、プレビューと書き出しと同じ回した後の向きにそろえる（`SubjectTrack.oriented`）
  場面の解析は回す前の絵（デコーダの出したまま）で数え、控えも回す前のまま持つ 回転の情報を持つ
  素材（スマホの縦撮り）で回さずに使うと、枠の中心が人の所（横の 0.75）ではなく、90 度で 0.48・
  180 度で 0.25・270 度で 0.84 に決まっていた（合成の素材 #334 からの性質）
- 縮めた絵の升は、絵の端まで等間隔に拾う（`subject.sample_grid`） 前は整数の間隔で頭から拾い、
  割り切れない大きさ（回す前の縦撮り 1080x1920 で右の 5%）で右と下が抜けて、被写体が左上に
  数えられていた 場面の控えの版を 5 に上げて読み直す
- 素材の絵を RGBA に直すとき、幅が 16 で割り切れない YUV 420・422 では swscale（libswscale 10.1
  PyAV 19）が右の端の数画素を書かない（手元で幅 180・1170・1284・1366・2340 など） 書かれない所は
  前に使ったメモリのままで、ごみの色か黒の帯になる 縦撮りではその帯が回した後の上か下に出て、顔の
  検出が帯を拾った（tests/engine 全体を 2 本に並べたときだけ 6 回中 6 回落ち、単独では 40 回通った）
  `colorspace.to_rgb_array` で右の端の幅 16 の切れ端だけを直し直して写す（再生・書き出し・画像の
  読み込みも同じ所を通るので、画面録画などの右の端の帯も消える）
- 素材の回転を読めなかった（頭の 1 枚を復号できない）ときは、黙って 0 にせず、開き直して 1 度
  読み直す それでも読めなければ 0 として使い、記録に残して調べた結果を覚えない（次に開くときに
  読み直す） 人の画面には出さない 読めないのは頭の絵を復号できない素材で、再生でも絵が出ないので
  そちらで気付く 上の落ちた試験では、回転はどの回も正しく読めていた（落ちたのは RGBA の端の帯）
- 顔を使ったかは返事と窓で分かるようにする AI の道具は `faces`（used・none・waiting・no_parts・off・
  center・no_video）と使った場面の数 `face_shots`、場面ごとの `faces` 人の窓はステータスバーに同じ文
  （`face_summary`） 顔を使わなかった訳は 3 つに分ける（PR #408 の CodeRabbit の指摘） 本人が切った
  （off 動きと肌色だけで見積もった）・真ん中を切り出した（center 被写体を見積もっていない）・追う背景の
  動画が無い（no_video 同じく見積もっていない） 1 つにまとめると、見積もっていない作り替えでも
  動きと肌色で見積もったと読め、AI が人へ誤って伝える 人の窓は、いま窓で選んだ center と off を
  繰り返さない 調べられなかった訳（失敗の文）は載せず数だけ書く 文に素材の場所が入ることがあり、
  reframe の返事は作品と設定だけを送ると宣言しているため（訳は detect_faces で読む）
- AI の道具は、部品が入っていれば場面の解析と一緒に顔の位置も頼み、`wait_seconds` まで待つ 待ち
  きれなければその素材は動きと肌色だけで作る 人の窓は待たない（頼んでおき、調べ終えてから作り直すと
  顔も使うと知らせる） 部品が無い機械では頼まない（素材ごとに「部品が無い」失敗を積むだけになる）

顔を使うかは本人の設定（`Preferences.reframe_faces` 〔表示 → 設定…〕の「縦動画への作り替え: 顔」
既定は使う） 部品を入れた人は人の映る素材を扱うことが多く、使わないと肌色の絵や壁に枠が寄る 切るのは、
顔を調べる間を待ちたくない人と、手元や品物を映したい人 窓と AI の引数 `faces` でもその 1 回だけ変えられる

上と同じ 6 本・同じ数え方で、顔の位置を足す前（main）と後を比べた（2026-10-23 顔は場面ごとに 4 枚
10 秒ごとに 1 枚は取る 下の時間は 5 分の素材を YuNet で調べた時間 CPU だけ）

| 素材の種類 | 人が枠に入ったコマ（前 → 後） | 枠の速さ 平均 / 95% 目（画素/秒 前 → 後） | 顔のある絵 | 顔を調べた時間 |
|---|---|---|---|---|
| 人が真ん中で話す（640x360） | 9/9 → 8/9 | 20 / 123 → 0 / 0（止めた） | 15/23 | 0.3 秒 |
| 台所で手元を撮る（720p） | 13/15 → 13/15（同じ枠） | 51 / 374 → 52 / 374 | 0/27 | 1.4 秒 |
| 教室の撮影（人が多い 320x240） | 11/13 → 13/13 | 24 / 158 → 19 / 139 | 230/303 | 1.2 秒 |
| 配信（獣の顔のアバターが左寄り 1080p） | 8/8 → 8/8（同じ枠） | 0 → 0 | 0/30 | 3.0 秒 |
| 配信（肌色に近い絵を描く画面とアバター 720p） | 0/12 → 12/12 | 26 / 96 → 0 / 0（止めた） | 14/30 | 2.0 秒 |
| ゲームの画面の録画（人がいない 720p） | 数えない | 138 / 634 → 141 / 634 | 1/253 | 10.2 秒 |

人が真ん中で話す物で 1 コマ減ったのは、顔で枠が真ん中に止まり、大きく左へ身を乗り出した瞬間に頭が
枠の外へ出た物（前は動きを追っていた） 教室の 2 コマは、前は顔の横の手や体に枠が寄っていた

作り替えの計算（`plan_reframe`）の時間は、上の 10 分の場面の表と同じ場面（3 回の最短）で、顔を
足しても増え方は小さい

| 場面 | 顔なし（main） | 顔なし | 顔 60 枚（10 秒ごと） | 顔 600 枚（1 本の上限） |
|---|---|---|---|---|
| 30fps 10 分 | 0.25 秒 | 0.28 秒 | 0.28 秒 | 0.31 秒 |
| 60fps 10 分 | 0.33 秒 | 0.36 秒 | 0.36 秒 | 0.45 秒 |

画面からはみ出す大きさに置いた素材（画素で置いた横の動画を縦の画面に置いた物・4K を 1080p の
作品に置いた物）は、エフェクトを掛けるバッファを画面と絵の両方を含む大きさにして、画面の中心に
重ねて置く（`renderer._draw_spilling`） 前は画面の大きさのバッファへ置いてから配置を掛けていたので、
はみ出した所が切れたまま縮んだり動いたりした（縦に作り替えた横の動画で、枠を寄せた側が黒い帯に
なった 4K を 50% にすると真ん中の 1/4 だけが映った）

はみ出した素材は画面の物とは別のエフェクトの係（`_spill_effects`）で通す 画面の係を毎フレーム大きく
して戻すと、そのたびにバッファを作り直し、1 フレームの描く時間が倍になった 2026-10-20 に手元
（Windows 11 の GPU）で、エフェクトの無い配置だけを掛けた 1 フレームを 85 枚描いた中央値

| 場面 | 直す前 | 係を毎回大きくした | 別の係 |
|---|---|---|---|
| 1080p の動画を縦 1080x1920 に 177.8% | 7.3 ms | 15.1 ms | 6.8 ms |
| 4K の動画を 1080p に 50%（直す前は真ん中しか映らない） | 10.8 ms | 18.5 ms | 11.5 ms |
| 4K の動画を 1080p に 100%（配置が既定で中間のバッファを通らない） | 10.4 ms | 10.3 ms | 10.7 ms |

はみ出し用のバッファの一辺は、GPU の上限と `SPILL_LIMIT`（焼き込みの作業場と同じ 6144）の小さい方まで
超える大きさの素材（一辺 7000 の画像・8K の動画を画素で置いた物）は、前の道（画面の大きさで切ってから
掛ける）で描き、AviUtl の互換の報告に残す エフェクトの係は RGBA16F のバッファを何枚も持ち、一辺 12000 で
1 枚 1GB を超えて GPU のメモリが尽きる バッファの大きさは置いた絵の大きさ（配置の拡大を掛ける前）で
決まるので、拡大率を上げても大きくならない

既定は `Preferences.reframe_*`（`表示 → 設定…` の「縦動画への作り替え」） 大きさ（1080x1920・
1080x1350・1080x1080・720x1280 既定はショート動画の 1080x1920）・枠の動かし方（既定は auto
動き続ける枠は知らない人が見ると酔いやすい）・追うときのならす長さ（既定 1 秒）・顔の位置を使うか
（既定は使う 上の「顔の位置を足す」） 読み込みの速さは
場面の解析のスレッドの数（`Preferences.scene_threads`）がそのまま効く

人の入口はメニューの ファイル →〔縦の作品に作り替える…〕（2026-10-20 利用者の決定 `ui/reframe_dialog.py`）
窓で大きさ・枠の動かし方・追うときのならし方・顔の位置を使うかを選ぶ 既定は本人の設定で、窓で変えた値はその 1 回だけ
AI と同じ `plan_reframe` を通し、人の段（`Author.PERSON`）として取り消し 1 回で戻る 開いているシーンの
中へ包まずに実行する（メインとすべてのシーンを変えるため） 背景の動画の解析が終わっていなければ、
解析を頼んでステータスバーで知らせ、何も変えない（真ん中を切り出すなら待たない）

### 字幕起こしの GPU

pip で入れた CUDA ランタイム（`nvidia-cublas-cu12` など）は DLL を `nvidia/*/bin` に置き、
CTranslate2 はそこを探さない GPU で読む前にその置き場を DLL の探し道と PATH へ足す
（`asr/environment.py` の `register_cuda_libraries`） それでも CUDA のライブラリが読めなければ
CPU で起こし直し、何が読めなかったかと「環境を更新」での入れ方を知らせる（`gpu_fallback_notice`）
CUDA ランタイム無しで入れた後も「GPU を使う」に印を付けて環境を更新すれば足せる
音声が何本もある素材は「起こす音声」で起こす音を選ぶ（`TranscribeOptions.audio_stream`）
字幕は素材と音声ストリームごとに持つ（`MediaItem.transcripts` 保存の形式 8 利用者の要望）
前は素材に 1 つだけで、音声 2 を起こすと音声 1 の字幕が置き換わり、分けて置いた音声 1〜4 の
クリップすべてに同じ字幕が出た 番号を省くと 1 本目（`transcript` は 1 本目の字幕）
形式 7 までのファイルの字幕は 1 本目の音声の物として読む
- 音を鳴らすクリップにはその音の字幕、絵だけのクリップには 1 本目の字幕を出す
  （`projection.subtitle_stream`）
- 字幕の編集の命令（`SetTranscript` `SetSegmentText` など）は `stream` を持つ
- 字幕パネルは見る音を選べ（音声が 1 本なら出さない）、整形・無音カットも見ている音の字幕と
  波形で決める タイムラインで選んだクリップの素材と音に付いていく
- 起こし直しで既に字幕がある音は、窓なら置き換えるかを尋ね、AI の道具なら `replace` が
  真でなければ断る
- 起こしの依頼は順番待ちの列（`TranscriptionService`）に入れて 1 本ずつ走らせる 窓からも
  AI の道具からも同じ列 終わった物はどれも頼んだ素材と音の字幕へ入る `transcription_status`
  は走っている物と待っている物を並べる

字幕の焼き込み（`burn_subtitles`）は話し手（素材と音声）ごとに別のレイヤー（分ける方式では
映像トラック）へ入れる 名前は「字幕 音声 N」（素材が違えば素材の名前も） 1 本にまとめて
いたときは、音声 1 と 2 が同時に話す所で前の字幕が切り詰められて欠けた 窓で焼き込む話し手を
選び（既定は全部）、字幕パネルの〔選んだ行を置く〕と右クリックの「テキストとして置く」は選んだ
行だけ（選んでいなければ再生位置の 1 行）を置く 見た目は、タイムラインで選んでいるテキストの
クリップがあればそれを写し（フォント・色・位置・縁取り・影・エフェクト 本文だけ差し替え
ID は振り直す）、無ければ既定 どちらで置くかを窓に書く AI の道具は `place_subtitles`
どれも 1 回の取り消しで全部戻る

字幕から焼き込んだテキストのクリップは出どころの字幕の行（`Clip.subtitle_origin` 素材・音声・
行の ID）を持つ `replace_subtitle_text` はこの印が直した行を指すクリップだけを一緒に直す
本文の一致で探すと、手で書いたタイトルがたまたま同じ本文だと書き換えた（PR #231） 印は
あるときだけ保存に書くので形式の版は上げていない 印の無い前の版の焼き込みは直さず、返事の
`unmarked_text_clips` に数える 話し手と印は投影した字幕の出どころ（`ProjectedSubtitle.media_id`
と `stream`）から取る 置いたシーンの中の字幕は `clip_id` が外側のシーンのクリップになるので、
そこからたどると素材が分からず、シーンの中の別々の話し手が 1 本にまとまって欠けた（PR #231）
「どのクリップがこの音のクリップか」は `core/projection.py` の `subtitle_voice`（トラックの種類で
変わる聞こえる音を、素材の字幕の番号にそろえた物）1 つで比べる 字幕パネルの一覧の印・時刻・
分割の時刻と、無音カット（`plan_cuts` の `stream`）が使う 音を見ずに最初のクリップを使うと、
リンクを外して音声 2 だけ切り詰めたときに音声 1 の位置で字幕を割り、無音を切った（PR #231）

1 件だけで返事の上限を越える行も上限に収める 字幕の一覧は 2000 字を越える本文の頭だけを
返して `truncated` を付け（軽い形でも segment_id を添える）、全文は `segment_id` を渡して
8000 字ずつ（`text_offset` と `next_text_offset`）読む ほかの一覧も、1 件が長すぎれば長い
文字列と配列から半分ずつ切り詰めて `truncated` を付ける（PR #231） 上限に収まるかは、件数・
続き・案内まで組み上げた返事の長さで確かめる（行だけで見ると外側の分で越えた）

AI の道具の返事は打ち切られない長さに収める 配布版の Claude Code は MCP の道具の返事を
25000 トークン（`MAX_MCP_OUTPUT_TOKENS` の既定）で打ち切ってファイルへ退け、アシスタントには
ファイルを読む道具を渡していないので続きが読めない（字幕 328 行の get_subtitles がそうなった）
一覧の道具（get_subtitles・list_clips・list_media・list_tracks・list_effects）は `offset` と
`limit` で切り、JSON で 12000 字（`MAX_RESULT_CHARS` 日本語 1 文字 1〜2 トークンで上限の半分
ほど）を超えないよう件数を減らし、続きがあれば `next_offset` と書き方を添える 字幕は言葉・
時刻・素材と音声で絞れ、`compact` で行の番号・時刻・本文だけを返す list_effects は `kind` を
渡したときだけパラメータまで返す `replace_subtitle_text` は「誤 → 正」の組をまとめて当て、
字幕と、字幕から置いたテキスト（本文が直す前の字幕 1 枚と同じテキストのクリップ）を 1 回の
取り消しで直し、置き換えた数と当たらなかった組を返す

AI の道具 `transcribe` も `audio`（1 から タイムラインの「音声 N」と同じ番号）で選べる
省くと 1 本目 本数は `list_media` の `audio_count`

テキストも使わない欄を隠す タイマーの書式が空ならタイマーの 4 つ、書式があれば文字、
数え下げを切れば長さ、縦書きなら行揃えと組み方、縁取りの太さが 0 なら縁取りの色、
影のずらしとぼかしが 0 なら影の色（キーフレームで動く値は使う側に数える）

今の設定では効かない欄は隠さずに灰色にし、理由を添える（`SourceDefinition.locked`）
理由を別の設定で解けるなら `unlocks` に切り替え（`Unlock`）を書き、設定パネルは理由の下に
ボタンを出す（#301） 同じ切り替えで解ける欄が 2 つあっても、ボタンは最初の欄の下に 1 つだけで、
後の欄の添え書きはそちらを指す 押すと、選んでいるクリップのうち同じ理由で灰色の物すべてを
まとめて切り替え、1 回の取り消しで戻る 値はクリップごとに作る（AviUtl2 の組み方を標準へ
戻すときの横の基準は、それぞれの行揃えで決まる） 組み方の欄の位置は動かさない 慣れた人が
迷い、灰色の欄から押せるボタンで足りるため

### 話者の分離（#323）

誰が話しているかを字幕 1 枚ずつに付ける（`TranscriptSegment.speaker`） 焼き込み（`burn_subtitles`）と
`place_subtitles` の話し手（`core/commands/subtitle.py` の `Voice`）は「素材・音声・話者」で、話者を
付けた字幕は人ごとに別のレイヤーへ入る マイク 1 本に 2 人が入った素材も、同時に話す所で前の字幕が
切り詰められない 話者の無い字幕は今までどおり素材と音声だけで分かれる 2026-10-20 に本人が決めた

- 部品は sherpa-onnx（Apache-2.0）で、字幕起こしとは別の包み（`asr/speakers.py` の `SPEAKER_PACK`
  wheel は合わせて約 25 MB）にして使う人だけが入れる 入れるのは字幕パネルの〔話者を分ける…〕の窓
  モデルは区間の切り出し（pyannote segmentation-3.0 の int8 1.5 MB MIT）と声の特徴（3D-Speaker の CAM++
  26 MB Apache-2.0）で、登録の要らない Hugging Face の置き場から字幕起こしと同じ置き場へ落とす
  pyannote.audio は重み（gated）に登録と鍵が要るので使わない 音は外へ送らない
- 字幕 1 枚の途中で話し手が替わるときは、重なりのいちばん長い人を付ける（字幕は割らない 枚数と行の ID
  が変わると、人が直した行と焼き込んだ文字の印が外れる） 重なる区間が無い短い字幕は 1 秒以内の一番近い
  区間の人 名前は初めて出た順に「話者 1」「話者 2」（`core/speakers.py`）
- 分けるのは起こしと同じ列（`TranscriptionService`） どちらも機械を丸ごと使うので並べない 結果は
  **分け終えた時の**字幕へ当てる（分けている間の人の直しを消さない） 取り消し 1 回で外れる
- 人数は自動（sherpa-onnx の速いまとめ しきい値 0.5）か、窓と道具で渡す 渡した数より少なく分かれたら
  1 つ増やしてまとめ直す（`separate_with_retries` 速いまとめは小さな塊を落とし、合成の 3 人の声で 3 を
  渡すと 2 人、4 を渡すと 3 人になった）
- 名前の付け替えは右クリックの〔話者の名前を変える…〕（`RenameSpeaker` ほかの話者と同じ名前にすると
  1 人にまとまる） 1 行の付け替えは表の話者の列（`SetSegmentSpeaker`） 列は話者の付いた字幕があるときだけ出す
- 起こし終えたら続けて分けるかは本人の設定（`Preferences.speakers_after_transcribe` 既定は切 部品を
  入れていない人と 1 人で話す動画の人を待たせない） 部品が無ければ知らせて飛ばす
- AI の道具は `separate_speakers`（`replace` が真でなければ話者の付いた字幕を分け直さない）・
  `rename_speaker`・`set_subtitle_speaker` `get_subtitles` は行に `speaker` を返し、`speaker` で絞れる
  様子は `transcription_status` に並ぶ
- sherpa-onnx-core は自前の `onnxruntime.dll` を持ち、字幕起こし（faster-whisper の無音の判定）が連れてくる
  onnxruntime と同じ名前になる 2026-10-20 に Python 3.14 で両方の順（onnxruntime を先・sherpa-onnx を先）に
  読んで分けられることを確かめた 配る zip の確かめ（`--add-on-check` `addon_check.ADD_ON_MODULES`）も
  onnxruntime を先に読んでから sherpa_onnx を読む
- 速さは 2026-10-20 に日本語の合成の 3 人の声（Windows の Ichiro・Haruka・Ayumi）59 秒で測った CPU の
  2 スレッドで 4.3 秒（1 時間で 4〜5 分ほど） 自動の人数で 3 人に分かれ、取り違えは 1 か所 実際の素材での
  当たりは #345 の課題集で数える

### 部分フィルタの範囲をプレビューで動かす

部分モザイク・ぼかしと部分フィルタを積んだクリップを選ぶと、プレビューに範囲の枠（橙の点線）を
出す 2 つ以上積んでいれば、設定パネルで最後に触った物 フィルタのクリップにも出す
（外枠は出さないが、画面全体に掛けて隠したい所だけを選ぶのが一番よく使う形）

- 枠は `engine/render/region_outline.py` が、範囲の値を描く側と同じ道で送って求める
  原点は絵の中央（フィルタは画面の中央）、Y は上が正 範囲より後ろの配置と反転は範囲ごと絵を
  動かすので枠も動かす 部分フィルタの後ろ（固定の欄の手前まで）は範囲を動かさない
- 掴んだ所は、枠の写しの逆で範囲の値の座標へ戻してから値を決める 後ろの配置で拡大・回転
  していても、掴んだ所と動く所が合う 一致は GPU で描いた絵と比べる試験
  （`tests/engine/test_region_outline.py`）が見る
- 中で移動（Shift で片方の向き） 角で幅と高さ（向かいの角は動かない Alt で中心を保つ）
  辺の真ん中で片方だけ 上の丸で回転（Shift で 15 度刻み） 範囲をクリップの枠より先に見る
- 楕円も外接の四角で動かす キーのある値は再生位置のキーを動かす（設定の「キーフレームのある
  値を動かしたとき」に従う 既定は ◆ と同じ再生位置） 離したときに 1 段で取り消せる

### タイムラインの磁石（吸着）

クリップを動かす・端を伸び縮みさせる・素材を置くときに、近くの位置へ吸い付く（`ui/timeline/snap.py`）
吸い付く先は利用者の決定で、ほかのクリップの頭と終わり（どのトラックでも 動かしている物と
リンクした相手は除く）・再生位置・キーフレームのコマと書き出し範囲の端 動かしている物は
頭と終わりのどちらか近い方で吸い付く 吸い付いた所に黄色い縦の線を一瞬（0.6 秒）出す

- 入り切りはタイムラインの上の〔磁石〕（`Preferences.timeline_snap` 既定は入） 文字では
  入と切が見分けにくかったので、印（`resources/magnet*.svg`）を描き分け、入は押し込まれた地と
  アクセント色の縁にする 印は配る版の自己診断（「同梱の絵」）が揃っているかを見る
  吸い付く距離は `表示 → 設定…` の「吸い付く距離」（画面の画素 既定 8）
- 動かしている途中で Shift を押している間は吸い付かない Alt は離したときに窓のメニューへ
  移り、Ctrl は選び足しに使っている Shift を押してから掴むと範囲で選ぶ操作になるので、
  掴んでから押す

#### 再生ヘッドの吸い付き

目盛りで再生ヘッドをドラッグするときも、近くのクリップの頭と終わり・キーフレームのコマ・
書き出し範囲の端へ吸い付く（#278） 再生位置そのものは先に入れない（動かし始めた所から
離れられなくなる）

- 入り切りは〔磁石〕の隣のボタン（`Preferences.playhead_snap` 既定は入 #313） 印は再生ヘッドと
  クリップの端の形（`resources/playhead_snap*.svg`）にして〔磁石〕と見分けられるようにする
  設定画面の「再生ヘッドの吸い付き」は同じ入切で、どちらで変えてももう片方がそろう
- 〔磁石〕とは互いに影響しない 片方を切ったらもう片方まで止まると、押していないボタンが
  効いたように見える
- 入なら何も押さずに吸い付き、掴んだ後に Shift を押している間は外す（クリップの磁石と同じ向き）
  Shift を押してから目盛りを押すと書き出し範囲のドラッグになるので、外すのも掴んでから
  #278 では「Shift を押している間だけ吸い付く」を既定にしていたが、押してから目盛りを押すと
  範囲のドラッグになり、知らない人には吸い付かせ方が分からなかった
- 0.2.1 までの 3 択の値は読み替える 「常に」は入、「吸い付かない」は切、「Shift の間だけ」は既定（入）
- 吸い付く先（クリップの端・キーフレーム・書き出し範囲の端・目印）の入り切りは `表示 → 設定…` に残す
  目印は既定で切 0.2.2 までは目盛りに描かず、見えない所で引っ掛かったように見えたため
  #330 で目盛りに旗を描くようになったが、既定は変えない 変えると、使い慣れた人の再生ヘッドが
  今まで止まらなかった所で止まる

### プレビューの磁石と配置のテンプレート

プレビューで絵の中を掴んで動かすと、画面の端と中央、今のコマに映っているほかの物の端と
中央へ吸い付き、吸い付いた所に黄色い線を引く（`ui/preview_handles.py` の `snap_offset`
利用者の要望） 端は見えている範囲（回した絵は四隅を囲む四角）で比べる 吸い付く先は掴んだ
ときに 1 度だけ集める（動かすたびにほかの物の枠を作ると、テキストの多い画面で遅れる）

- 入り切りはタイムラインの磁石とは別（`Preferences.preview_snap` 既定は入 `表示 → 設定…`）
  距離はタイムラインと同じ「吸い付く距離」（画面の画素）
- Shift を押している間は吸い付かない（タイムラインと同じ） Shift は片方の向きだけに動かす
  決まりでもあるので、押している間は向きをそろえるだけになる

設定パネルの描画の組の「揃える」は 9 つのボタン（四隅・辺の中央・中央）で、見えている範囲の
端を画面の端へ付ける（中央は範囲の中央を画面の中央へ） 大きさはプレビューが描く側と同じ枠
（`outline_of`）から取るので、画素で置いた素材や回した絵でも端が合う 今のコマに映って
いない物は寄せずにステータスバーへ理由を出す キーフレームのある値は、プレビューで動かした
ときと同じ決まりで点を打つ

### プレビューで何も映らない所の地（#456）

何も映らない所は 2 種類あり、どちらも黒で塗っていたので黒い映像と見分けがつかなかった
地は**プレビューにだけ**敷く 書き出しとスナップショット（コピー）は今まで通り黒を敷き、
画素は変わらない（`tests/engine/test_preview_backdrop.py`）

- 画面の中で何も描いていない所 `FrameRenderer.compose(backdrop=...)` に地（`engine/render/backdrop.py`
  の `Backdrop`）を渡す 合成は透明な下地の上で重ね、最後に黒の代わりにその地を敷く
  （乗算などが黒と混ざらない作りはそのまま） 既定の引数は黒なので、地を渡すのはプレビューの道
  （`ui/preview.py` と先読みの `PreviewCache` と走り係）だけ 書き出しとスナップショットは別の
  レンダラで渡さずに描く
  - 選べるのは黒（既定）・市松・暗い地・明るい地 色は見本の絵の地（`ui/library_view.py`）と同じ値
  - 市松の 1 目は合成先の高さの 1/18 プレビューの画質を変えても画面の上で同じ大きさに見える
  - 黒以外のときは、プレビューの左下に「何も無い所は書き出しでは黒」を出す（再生中は描かない）
- 画面の外の余白 `Compositor.margin`（sRGB）で `present` と `show` が塗る 書き出しは余白を
  作らないので出力は変わらない 選べるのは暗い灰色（既定 `#383838`）・黒・テーマに合わせる
  （`Colors.VIEWER_BACKGROUND` を描くたびに読む）
- 先読みの貯めには地が焼き込まれている 地が変わったら、画面の側の貯め（`PreviewCache.set_backdrop`）
  も走り係（`BackgroundPrefetch.set_backdrop` 代を上げてその場で一覧から外す）も全部捨てる
  同じ地を渡し直しただけでは捨てない
- 設定は `Preferences.preview_fill` と `preview_margin`（`表示 → 設定…` の
  「プレビューの何も無い所」「プレビューの画面の外」）
- 透けたまま書き出す形式は今は無い（書き出しは `compose` の既定で必ず黒を敷く） 透けた書き出しを
  足すときは、プレビューの市松が出力の透けた所と一致するよう、この地の作りを見直す

### リンクとグループを解く・割る

置いた動画の映像と音はリンク（`link_group`）で一緒に動き、束ねたクリップはグループ
（`group_id`）で一緒に選ばれる 利用者から見るとどちらも「一緒に動く組」なので、
〔グループ解除〕（`UngroupClips`）はリンクも一緒に外す（利用者の要望 外した後は映像と音を
別々のレイヤーへ動かせる） 2 つを 1 つの仕組みにまとめなかったのは、リンクが「同じ素材の
絵と音」として読み込み・変換・AI の道具からも見られているため

割るとき（`SplitClips`）は、リンクは今までどおり後ろの片割れどうしを新しいリンクにする
グループは一緒に割る組で、渡したクリップと同じ位置をまたぐ仲間も一緒に割る（#427）
割ってできた後ろの片割れは元のグループに残さない 同じ所で割った同じグループの後ろが 2 本以上なら
後ろどうしを 1 つの新しいグループにし、1 本だけならグループから外す（`_back_groups`）
前と、その位置をまたがない仲間（短いクリップ）は元のグループのまま 取り消しは 1 回で全部戻る

- 前は割る命令を出す側が新しいグループを決めて渡していて、渡さない入口では後ろが元のグループに
  残った 画面は 1 本だけがまたぐとき、AI の `split_clip` は 1 本ずつ割るのでいつも、後ろを選ぶと
  前や仲間まで選ばれ、まとめて動いた（利用者の報告） 決まりは `SplitClips` の中に 1 つだけ置き、
  画面の分割と AI は同じ命令を出す 1 本だけを割る `SplitClip` は無くした
- 1 本だけの後ろを「後ろだけの新しいグループ」にしなかったのは、1 本だけのグループは束ねる相手が
  おらず、グループの無い物と見分けが付かないのに、見えない束が残るため
- 挿入貼り付け（`InsertGap`）と範囲を切って詰める（`RippleCut` 無音カット・`cut_range`・詰める削除の
  `_pull_layers`）も同じ決まりで分ける 範囲を切るときは範囲ごとに分けるので、何か所も切った後の
  欠片どうしは 1 つのグループに残らない 挿入は前からの動きのまま、丸ごと後ろへずれる仲間も
  後ろのグループへ入れる
- ロックしたトラックのクリップを含むグループは割らない（`locked_groups` 画面と AI で同じ決まり）

AI はグループを勝手に解かない（#428） 解く道具 `ungroup_clips` は、動かす前に人へ解いてよいかを
尋ねる（`Operation.asks_first` 「変更を自動で承認」でも尋ね、答えを許可の代わりにする） 問いには解くグループとリンクの数とクリップの本数を出し、尋ねる前に対象を決める 許された後は決めた対象のまま、答える間に束が変わっていないかを確かめてから解く（選択中を解く呼び方で、答える間に選び直した物を解かないため） 尋ねるかは
`Preferences.ai_ask_before_ungroup`（`表示 → 設定…` 既定は入）で切れる 指示の文にも「頼まれない限り
解かない 解いたら最後の返事で伝える」を書き、道具の断りの文は解除を勧めない（勧める文があると、
AI はカットで止まったときにそのとおり解いて進んだ） 勧める文が戻らないよう試験が見張る

グループが束ねるのは選ぶ・動かす・消す・割る所だけで、設定パネルの値は押した 1 本だけに当てる
（AviUtl のグループ化と同じ 前は 1 本の拡大率を変えると束ねた全部が一緒に変わった）
仲間として引き込まれただけのクリップはタイムラインが覚えていて（`TimelineView.edit_targets`）、
Ctrl や範囲・囲みで自分で選んだクリップにはこれまでどおりまとめて当てる 束ねた全部の値を
揃えたいときは、囲むか Ctrl で選び足す 全体を一緒に拡大・移動したいときはグループ制御を使う
主のクリップと同じグループの仲間には、選び方に依らず値を当てない（設定パネルの
`_also_for_others`） 2 本を選んでからグループ化すると、どちらも自分で選んだ物のまま残り、
引き込まれた仲間を外すだけでは連動し続けた（利用者の手元） プレビューの枠での移動・伸縮・
回転も掴んだ 1 本だけを動かす（まとめて動かすのはタイムラインの上）

ロックしたレイヤーのクリップを含むグループは、まとめて割る・消す・切り取る・動かす・伸び縮み
させる操作を断り、ステータスバーに理由を出す（利用者の要望 前はロックした仲間だけを残して
ほかだけが割れ・動き、束ねた物の頭や長さが食い違った） 何も選ばずに再生ヘッドで割るときは、
そのグループだけを飛ばしてほかは割る 押して選ぶだけなら断らない

### グループ制御

AviUtl の拡張編集のグループ制御と同じ考えの生成オブジェクト（`GROUP_KIND` 右クリックの
〔追加〕→〔グループ制御〕） 自分では描かず、置いたトラックより手前（並びの後ろ 混合の
方式では番号の大きいレイヤー 分ける方式では画面で上の V）の「対象レイヤー数」本（0 なら
手前のすべて 既定は AviUtl と同じ 1）の、同じ時刻に描くクリップ 1 本ずつへ掛ける

- 配置（位置・拡大・回転）と反転はクリップ自身の配置の後ろへ足す 支点は画面の中央なので、
  グループの位置を中心に拡大・回転され、グループの位置だけずれる 不透明度は掛け合わせる
  足したエフェクトはクリップ 1 本ずつ、クリップ自身のエフェクトの後ろ・配置の前に掛ける
  （`engine/render/groups.py` 描くときだけで、プロジェクトは書き換えない）
- まとめて 1 枚に描いてから掛ける形にしなかった AviUtl のグループ制御はフィルタ効果を
  対象の各オブジェクトに掛ける（1 枚にするのはフィルタオブジェクト） YMM4 の GroupItem も、
  「合成する」を切った物は中身 1 つずつに掛ける（`compat/ymm4/template.py` 手元の配布物
  75 本の中に GroupItem の型名が 132 回出てくる） 1 枚にすると、ぼかしで隣の物とにじみ合い、
  合成モードや切り抜きの相手も変わる
- 「1 枚の絵として扱う」（`GROUP_AS_ONE` 既定は切）を入れると、受け持つトラックのその時刻の
  絵を入れ子のシーンと同じ道で 1 枚に重ねてから、配置・不透明度・エフェクトを掛ける
  （重なった半透明どうしが透けない YMM4 の GroupItem の「合成する」に当たる） 受け持つ
  トラックは外の重ねでは描かない
- 本数は描かないトラックも含めて数える（AviUtl は非表示のレイヤーも番号に数える）
  描かないトラックのグループ制御は効かない 入れ子は近いグループから当てる
- 値はグループ制御の時刻で読んで止めた値にして当てる クリップの時刻で読むと、頭がずれた
  クリップで動きがずれる
- プレビューの外枠はグループで動いた所に出す（点線 掴んで動かすのはクリップ自身の配置）
- タイムラインには受け持ちの範囲を常に出す（`ui/timeline/group_reach.py`） 受け持つトラックの
  グループ制御の時間の幅へ薄い紫を敷き、グループ制御の頭から受け持ちの端まで括弧を引く
  選んでいるグループ制御の物は濃くする 対象レイヤー数 0 なら並びの端まで
- AviUtl の `.exo` の グループ制御 は写さない 手元の配布物 270 本に 1 度も出てこず、項目の
  名前と意味を実物で確かめられないため 読み込むと未対応の記録に「オブジェクト: グループ制御」と
  数える YMM4 の GroupItem は今までどおり中身へ移す

### タイムラインの描画の速さ

目標は「スクロール / ズームが 60fps」（1 回の描画が 16.7ms 以内 判定は 95 パーセンタイル）
`tools/bench_timeline.py` が画面に出さずに画像へ描かせて測る `--media` を付けると、
ffmpeg でその場で作った動画（`testsrc` 1280x720 10 秒）と音（`sine` 440Hz）を指す
クリップを並べ、サムネイルと波形の解析を済ませてから測る 続けて、同じ並びでサムネイルだけ・
波形だけ・どちらも描かないときの速さも出す（判定には入れない 重い所を分けるため）

```
.venv\Scripts\python.exe tools\bench_timeline.py --clips 100
.venv\Scripts\python.exe tools\bench_timeline.py --media --clips 100
```

2026-09-25 に手元（Windows 11）で測った 95 パーセンタイル（ms） 1920x420 に 8 トラック
（映像と音声が 4 本ずつ）、1 本 90 フレーム 同じ機械でも 1〜3ms は揺れ、ほかの重い仕事が
走っていると全体表示の 95% が 30ms を超えた回もあった

| 並べた物 | 全体を表示 | スクロール | ズーム |
| --- | --- | --- | --- |
| テキスト 100 本 | 5.4 | 4.8 | 4.0 |
| テキスト 1 万本 | 4.4 | 5.9 | 18.0 |
| 実素材 100 本（#201 の直し前） | 54.0 | 58.3 | 51.3 |
| 実素材 100 本 | 18.2〜20.9 | 16.1〜16.2 | 16.9〜17.8 |
| 実素材 100 本 サムネイルだけ | 9.5 | 10.0 | 7.5 |
| 実素材 100 本 波形だけ | 17.9 | 15.1 | 14.9 |
| 実素材 100 本 どちらも描かない | 8.9 | 7.0 | 5.1 |

重かったのは波形 見えている列ごとに Python で値を切り詰めて `drawLine` を呼び、束ねる所
（`Waveform.envelope`）も列ごとに回していた 1920 幅に音声トラック 4 本で 7000 列を超える
どちらもまとめて求めるようにして 3 分の 1 になったが、まだ全体表示とズームは予算の縁にいる
残りは列ごとの `QLineF` を作って渡す所（波形だけで 8ms ほど） サムネイルは 1 回 1ms ほど
テキストより中身なしでも重い（8.9 と 5.4）のは、素材の名前の札と値の線を描く分

#205 で波形を線から画像に変えた 1 列 1 本の縦線を numpy でまとめて塗った画像を作り
（線で描いていたときと同じ画素になる）、同じ倍率の間は作った画像を貯めて貼る
（`ui/timeline/painter.py` の `_WaveformImages` 上限 32MB） クリップ全体を 1 枚にするので、
再生ヘッドが動くたびの描き直しとスクロールでは作り直さない 幅が 8192 画素を超える
クリップ（長尺素材を大きく拡大した時）は見えている所だけを作る 倍率を変えた直後の 1 回は
作り直すので、道具は「波形の画像を貯めずに毎回作るとき」も出す また `--media` の
クリップは頭を 1/100 秒ずつずらした 全部が同じ所から始まると画像が 1 枚で済み、実際より
速く出る

同じ機械・同じ日に、直す前と後を交互に測った 95 パーセンタイル（ms 静かな時の 1 回）

| 並べた物 | 全体を表示 | スクロール | ズーム |
| --- | --- | --- | --- |
| 実素材 100 本（#205 の直し前） | 21.1 | 13.5 | 13.3 |
| 実素材 100 本 | 7.6 | 6.9 | 6.3 |
| 実素材 100 本 波形の画像を毎回作る | 13.1 | 11.3 | 11.9 |
| 実素材 100 本 波形だけ（直し前） | 19.0 | 10.7 | 10.0 |
| 実素材 100 本 波形だけ | 6.4 | 4.7 | 4.3 |

波形だけと、どちらも描かない（4.6）の差が波形を描く分 13ms ほどから 2ms ほどになった
ほかの重い仕事が走っている間は、直した後でも全体表示の 95% が 25ms まで跳ねた

波形には音の効果を大まかに映す（`engine/audio/shape.py` 利用者の要望） 鳴らす音を作り直さず、
列ごとの最小・最大へ効き方だけを掛ける 音量調整（キーフレームも）・音量フェード・トラックの
音量は倍率、ディレイはずらした波形を足し、リバーブは残響の長さで減る尾を後ろへ伸ばす
モノラル化・音程・パンは大きさがほぼ変わらないので映さない 効き方は画像を貯める鍵に入れる
（音量を変えたら作り直す） 2026-09-30 に `--media --clips 100` で測った 95% は、全体表示
9〜15ms・スクロール 7〜9ms で、予算の中に収まった キーフレームで動く値は、音量だけでなく
フェード・ディレイ・リバーブも列ごとのコマで解く（頭のコマの値だけで描くと、動かしても波形が
変わらなかった PR #231） ディレイは列ごとの間隔・量・繰り返しで前の列から取り、リバーブは
0.1 秒刻みの長さごとに尾を作って列ごとに選ぶ
見えている範囲だけを作る広いクリップ（`WAVEFORM_IMAGE_MAX_COLUMNS` 超）は、ディレイ・リバーブの
形が届く長さ（`shape_history_frames`）だけ手前も同じ列の幅で取って形を掛け、見える列だけを貼る
手前を取らないと、見える範囲の手前で鳴った音のやまびこや尾がスクロールで消えた（PR #231）
手前の列は `WAVEFORM_HISTORY_MAX_COLUMNS` までに抑える

細い帯（名前を描かない幅）との境を越えるズームは、名前・サムネイル・波形・値の線まで描く
クリップが 1 回で 400 本を超え、95 パーセンタイルが 50ms 近くになった（#260） 測ると、波形の
画像を作り直す所は初めての倍率のときだけ（1 回に 200 枚ほど 12ms 前後）で、同じ倍率へ戻っても
40ms を超えていた 重いのはクリップごとに同じ物を毎回作り直す所で、部品を 1 つずつ描かずに
測った差は、名前 17ms（`drawText` が毎回字を並べ直す）・値の線 14ms・サムネイル 10ms
（配列から画像を作る）・波形 6ms（範囲を分数で数え、効き方の鍵にエフェクトをなめる）だった
Qt が描く分だけなら、400 本で名前 1ms・値の線 2ms ほどしかない

そこで名前まで描くクリップは、トラック 1 本分をまとめて描く（`painter.draw_clips` と
`ValueLineEditor.paint_many`）

- クリップごとに変わらない物（色・名前・グループの色・サムネイルの番号の求め方・波形の範囲と
  効き方・値の線の種類と高さ・ひし形の位置）はクリップごとに貯める
- 名前は並べた結果（`QStaticText`）を、サムネイルは画像を貯める 素材は描くたびに 1 度だけ
  引き表にする（`Project.find_media` を 1 本ずつ呼ばない）
- 同じ段（地・サムネイル・波形・名前の帯・字・グループの線・枠・ひし形・値の線）をまとめて描く
  トラックの中のクリップは重ならず、どの段もクリップの矩形の中だけを塗るので、1 本の中の順を
  守れば 1 本ずつ描いたときと同じ絵になる 切り落とす範囲が要らない段は切り落とさず、隣り合う
  同じ色の地と帯、同じ高さの値の線はまとめて 1 回で描く
- 初めて見る倍率の波形は、描く前にまとめて作る 同じ解析の範囲は `Waveform.envelopes` で
  1 度に束ね、同じ高さの物は横に繋いだ 1 枚に塗ってから切り分ける（1 本ずつ作った物と画素まで同じ）

描く絵は直す前と画素まで同じ（直す前の描き方を試験に残して比べる） 設定の「ズーム中は波形を
伸ばして仮に描き、止まってから描き直す」（`Preferences.stretch_waves` 既定は切）を入れると、
初めての倍率で近い倍率の波形を伸ばして描き、倍率が 0.2 秒変わらなければ作り直す

2026-10-10 に手元で、短いクリップ 2000 本（素材の頭を 1 本ずつ変える）・8 トラック・1920x420 で、
全体表示から境の先まで 1.25 倍ずつ拡大して戻るのを 3 往復、1 段 1 回ずつ描いた 95 パーセンタイル（ms）
直す前と後を交互に 2 回ずつ測った

| | 初めての倍率を含む | 同じ倍率へ戻ったとき |
| --- | --- | --- |
| 直す前 | 40〜56（最悪 69〜74） | 39〜45 |
| 直した後 | 10〜14（最悪 14〜17） | 9〜10 |

最悪の 1 回は、細い帯から境を越えた最初の 1 段（波形を 200 枚作る） 描く分 9〜10ms に、
作る分 5〜6ms が乗る この段は前の倍率が細い帯で伸ばせる波形が無いので、設定で伸ばしても変わらない
伸ばすと、その先の初めての倍率の段で 3〜6ms ずつ軽くなる

### 再生の時計と、画面に出たコマ（#463 #443）

再生中の映像は音の位置からコマを決める（`ui/playback.py` の `_tick` 音を時計にすると、映像が
遅れても音は途切れない） 音の位置（`engine/audio/player.py` の `position_sample`）は、かたまり
（`BLOCK_SAMPLES` 1024 48kHz で約 21 ms）を書くたびにしか進まず、0.2.4 では 60fps の素材で
1 コマ飛ばしが規則的に起きた 手元の MME で記録すると、位置は毎回ちょうど 1024 ずつ 約 20 ms
ごとに進み、60fps のコマの間隔の中央も 20 ms だった

- **かたまりの間は経過で補う** 書き込みが戻った時刻を最近 8 つ（`ANCHOR_WINDOW`）覚え、それぞれ
  から経過で進めた位置の一番先を答える 書き込みが戻るのは鳴らし終えた後で、早まることは無い
  ので、どの見積もりも本当の位置より手前か同じ 一番先が一番近い
- 補った位置は書き込み済みを越えない 最後に書いたかたまりから 2 かたまり（`EXTRAPOLATE_LIMIT`）
  で止める（デバイスが詰まって書けない間に映像だけが先へ走らない） 一度答えた位置より手前は答えない
- 鳴り始める前（書いた量がまだバッファに収まっている間）は補わない 止めた後・鳴らなくなった後・
  鳴り終わりを待つ間（`_drain` が自分で細かく進める）も補わない 位置を変えたら覚えた時刻を捨てる
  書き込みの間が 2 かたまり（`UNDERRUN_BLOCKS`）より空いたら、デバイスが空になったと見て覚えた時刻を
  捨てる（鳴っていなかった間も古い時刻から進めると、詰め直している途中の音より映像が先へ出る）
- 経過は `time.perf_counter` で測る `time.monotonic` は Windows では約 16 ms 刻みで、補う幅と
  同じくらい粗い
- **見回りは画面の切り替わりごとにしか回らない** `QTimer` は 8 ms だが、描く所が画面の
  切り替わりを待つので、再生中は中央 16.5 ms で回る 60fps の素材と 60Hz の画面では、読む時刻が
  コマのどこに来るか（位相）がほとんど動かず、境目の近くにあると数 ms の揺れで「前と同じコマ」と
  「2 コマ先」が交互に出る `FramePhase` が位相を均し、そろっていれば（`PHASE_LOCK`）読む時刻が
  コマの真ん中に来るようにずらしてからコマを決める ずらすのは最大 1.25 コマ 揃っていなければ
  ずらさない（30fps や 24fps を 60Hz で読む・8 ms ごとに読めるとき） 再生中は手前のコマへ戻さない
- 試験は `tests/ui/test_playback_frames.py` 位置が飛び飛びに進む作り物の出口と、画面の切り替わり
  ごとに揺れて読む見回りで、`frame_changed` が 1 コマずつ進むこと・音より先へ出ないこと・
  詰まったときと止めたときと位置を変えたときに戻りすぎないことを見る

#### 画面に出たコマを数える

画面のスレッドの止まりと 1 コマの描画時間が目標に入っていても、画面へ出たコマが足りないことが
ある 描く側の記録では見えないので、画面そのものを撮って数える（`tools/count_shown_frames.py`）

```
.venv\Scripts\python.exe tools\count_shown_frames.py make-source 素材.mp4
.venv\Scripts\python.exe tools\count_shown_frames.py file 素材.mp4 --seconds 20
.venv\Scripts\python.exe tools\count_shown_frames.py reference 素材.mp4 --region X Y W H
.venv\Scripts\python.exe tools\count_shown_frames.py screen --region X Y W H --delay 5
```

- `make-source` で毎コマ絵が変わる 1080p60 の素材（音付き）を作る 利用者の録画は使わない
- `file` は素材を画面を通さずに数える（作った素材なら 60.0） `reference` は同じ素材を ffplay で
  同じ枠に映して同じ撮り方で数える 撮り方そのものが落とす分を含んだ「画面での基準」で、アプリの
  数字はまずこれと比べる `screen` は待ち（`--delay`）の間にアプリで再生を押して撮る
- 撮る枠はプレビューの枠を物理の画素で渡す（拡大率 150% なら Qt の座標の 1.5 倍）
- `reference` を撮っている間は、ffplay の窓が枠にぴったり重なり、ほかの動く絵（別の窓の動画など）が
  枠に入っていないかを目で確かめる 道具は映った fps と止まりで窓が出なかった回を断るが、別の動く絵が
  入った回は数字から見分けられない 違っていたら Ctrl+C で止めて撮り直す
- 撮り方は既定の `ddagrab`（画面が書き換わるたびに 1 枚） `gdigrab` は 60fps の決まった間隔で
  写すので 60Hz の画面と拍がずれ、ffplay でも 48 fps ほどしか数えられない ddagrab が使えない
  環境のためだけに残す
- 出すのは 撮れたコマ・映ったコマ・映った fps・間隔の中央と 95%・0.1 秒を越えた止まり
  `gdigrab` で撮れたコマが秒数 × 60 の 98% に届かない回は「撮る側が追いつかず低め」と出る
  ほかのセッションの試験が CPU を使っている間は低めになりやすい 前後を比べるときは交互に 3 回ずつ撮る

2026-11-09 に手元（RTX 5060 Ti 60Hz MME 拡大率 100%）で、作った 1080p60 の素材を 20 秒再生して
数えた 直す前と後は交互に撮った（ddagrab 映った fps）

| | 1 | 2 | 3 |
| --- | --- | --- | --- |
| 元の素材（画面を通さない） | 60.0 | | |
| ffplay（同じ枠と撮り方） | 56.9 | | |
| 直す前 | 38.9 | 38.0 | 40.2 |
| 直した後 | 49.5 | 47.6 | 48.9 |

アプリの中では、出したコマの 93〜95% が 1 つ前のコマの次として画面へ渡っていた（`frameSwapped` で
数えた 直す前は 52〜54%） この日は何も描かない Qt の OpenGL の窓も 50.4 fps しか映らず、窓が
画面へ出す所で落ちていると見て #471 に分けた

#### 窓が画面へ出す所（#471）

2026-11-10 に同じ手元・同じ素材で撮り直すと、上の日の数字は出なかった 何も描かない窓は前の日と
同じ道具で 57.4〜57.9 fps になり、アプリの中で画面へ渡したコマも 99.9% が 1 つ前の次だった
前の日の低さは手元の状態（ほかのセッションの作業）で、窓の作りではない アプリと ffplay を交互に
3 回ずつ撮った（ddagrab 映った fps 比は同じ回どうしのアプリ ÷ ffplay）

| 重さ | アプリ | ffplay（同じ枠と撮り方） | 比 |
| --- | --- | --- | --- |
| ほかに何も走らせない | 57.2 / 55.8 / 56.9 | 55.2 / 55.5 / 56.9 | 103.6% / 100.5% / 100.0% |
| CPU の 20 本を回し切る | 56.4 / 55.5 | 56.6 / 55.6 | 99.6% / 99.8% |
| GPU を重いシェーダで埋める | 51.5 / 53.0 / 52.8 | 55.2 / 54.0 / 55.8 | 93.3% / 98.1% / 94.6% |
| GPU を埋める（2026-11-11 撮り直し） | 54.8 / 53.5 / 54.4 | 55.3 / 55.9 / 55.5 | 99.1% / 95.7% / 98.0% |

- #471 の終わりの条件（同じ枠と撮り方の ffplay の 95% 以上）は、ほかに何も走らせない手元で見る
  そこでは 3 回とも 100% 以上で、CPU を回し切っても 99.6% 以上 GPU を 4K の重いシェーダで
  埋め切る形は、条件を越えて確かめた厳しい場合
- GPU を埋めたときだけアプリが ffplay を下回る 2026-11-10 は 3 回のうち 2 回（93.3% と 94.6%）が
  95% に届かず、2026-11-11 に同じ形で撮り直すと 3 回とも越えた（中央 98.0%） 2 日の 6 回の
  中央は 96.9% で、回ごとの揺れ（5 ポイントほど）が 95% をまたぐ アプリは素材を GPU へ上げて
  1080p で合成するので、ffplay より GPU の仕事が多く、GPU の取り合いでその分だけ負ける
  下がった回もアプリの中では画面へ渡したコマが 1 つ前の次で、窓の作りを替えても差は出なかった
  （下の試し） GPU を埋め切るほかの仕事と並べて再生する所は、合成の GPU の仕事を減らす話に
  なるので、ここでは追わず利用者の実機の目で見てもらう（下がって見えたら、そのときに動いていた物と一緒に新しい Issue に書いてもらう）
- 窓の作りを替えた試し（何も描かない窓・GPU を埋めた中・10 秒 作りと ffplay の `reference` を
  交互に 3 回ずつ 2026-11-10 撮り直し）

  | 作り | 映った fps | ffplay | 比 | 比の中央 |
  | --- | --- | --- | --- | --- |
  | `QOpenGLWidget` 8 ms のタイマー（今の作り） | 58.5 / 56.9 / 57.9 | 55.8 / 55.5 / 56.2 | 104.8% / 102.5% / 103.0% | 103.0% |
  | `QOpenGLWidget` `frameSwapped` に合わせる | 56.9 / 57.5 / 56.2 | 55.9 / 54.1 / 53.7 | 101.8% / 106.3% / 104.7% | 104.7% |
  | `QOpenGLWindow` 8 ms のタイマー | 56.9 / 58.3 / 57.7 | 54.2 / 53.4 / 54.4 | 105.0% / 109.2% / 106.1% | 106.1% |
  | `QOpenGLWidget` swap interval 0 | 54.5 / 57.8 / 57.0 | 53.8 / 53.6 / 54.6 | 101.3% / 107.8% / 104.4% | 104.4% |
  | `QOpenGLWindow` を `createWindowContainer` で置く | 57.0 / 59.2 / 57.4 | 52.1 / 54.6 / 55.0 | 109.4% / 108.4% / 104.4% | 108.4% |
  | `QRhiWidget` 8 ms のタイマー | 58.7 / 59.0 / 58.7 | 54.8 / 54.1 / 55.9 | 107.1% / 109.1% / 105.0% | 107.1% |

  どの作りも ffplay を上回り、今の作りも 95% を大きく越える 差は 1 回ごとの揺れ（同じ作りで
  最大 6 ポイント）と同じくらいで、はっきり良い物は無い 前の試しでは入れ物に置く形が 1 回
  24.4 fps まで落ちた 窓の作りを替えると、マウスの操作・上に描く枠・裏で読む GL のコンテキストの
  共有まで作り直しになるので、測りで差が出ない以上は替えない アプリが ffplay を下回るのは
  何も描かない窓では起きず、アプリが GPU で合成する仕事の分だけ GPU の取り合いに負ける形
- 映った fps は手元の状態で 1 割ほど動く 前後や版どうしを比べるときは、同じ時間帯に ffplay の
  `reference` も撮って並べ、比べるのは ffplay との比にする

### 前の音を読む音のエフェクト

リバーブ・ディレイ・音程の調整は前の音を読む（`EffectDefinition.audio_history`） ミキサは
クリップの頭から数えた 16384 サンプルの区切り（`HISTORY_WINDOW`）ごとに、要るだけ前から
読んで掛け、掛け終えた区切りを覚えて、再生の塊はそこから切り出す（`engine/audio/mixer.py`
の `_window`） 元の音は前に読んだ所の続きだけを読み足す（`_raw_range`）
前は再生の塊（1024）ごとに前の音を読み直していて、AAC の素材では読み直すたびに解き直しに
なり 1 塊 19ms（予算 21ms）掛かって再生がブチブチ途切れ、読み直した所の音も塊ごとにわずかに
ずれて境目に段差が出た（利用者の手元） 今は平均 1.1ms、区切りの頭の塊で 16ms まで
区切りの位置は頼まれ方に依らないので、再生と書き出しは 1 標本も違わない
値は区切りの頭の値で掛ける（0.34 秒ごと） クリップの終わりより後ろの響きは鳴らさない

読む長さは値から決める ディレイは量を含めて -60 dB より大きいやまびこをすべて数え（波形の
表示と同じ決まり）、最も長い 2000ms・90%・量 100% で 66 回 132 秒 前は 10 秒と 50 回で切って
いて、10 秒を過ぎてもまだ元の 6 割で聞こえるやまびこが途切れた（PR #231） 何本も積んだときの
歯止めは `MAX_HISTORY_SECONDS`（300 秒） 長く読んでも間に合うように、前のエフェクトは後ろの
エフェクトが読む所から先だけに掛け（`_apply_effects` の `needs`）、ディレイは残す所にだけ足し
（`AudioContext.keep_from`）、元の音は同じ中身を 2 つ並べた輪（`_Tape`）へ書き足して全体を
写さない 132 秒の設定で音量調整を前に積んだとき、区切りの頭の塊で 19ms・平均 1.1ms
（予算 21ms） 輪は今持っている分から始めて足りなくなったら倍に広げ（値で決まる長さが上限）、
持つ長さが大きく縮んだら取り直す 最初から最大で取ると、クリップの頭を鳴らすだけで 100 MB を
持った（PR #231） 132 秒ぶんを本当に読む所では 2 つ持つので 100 MB ほど使う 入れ物の合計は
`RAW_BUDGET_BYTES`（256 MB 最も長いやまびこ 2 本ぶん）までで、越えたら最近使っていない物から
捨て、次に要るときに読み直す 値の動くクリップの読み戻しはクリップ全体で最も長い所にそろえる
（区切りごとに伸びると、伸びた区切りで前の音を頭から読み直して 90ms 掛かった）
貯めた区切りと元の音は、クリップが同じ物かに加えて、置いたシーンのクリップなら参照する
シーン（入れ子の先まで）が同じ物かで見分ける 外側のクリップだけで見ると、シーンの中を直しても
前の音を鳴らし続けた（PR #231）

キーフレームで動く値は、既定で区切りの中でもつなぐ（`Preferences.smooth_audio_motion`
`表示 → 設定…` 書き出しにも同じ値を渡す） 区切りの頭の値の音と終わり（次の区切りの頭）の値の
音を作り、区切りの中で少しずつ移す 頭の値だけでは動きが最大 0.34 秒遅れて段になった（PR #231）
値の動く区切りだけ 2 度掛けるが、リバーブは元の音の FFT を使い回し（`AudioContext.shared`）、
残る所だけを輪で畳み込む（overlap-save）ので、音量調整の後ろに積んだ 10 秒の測りで 99% の塊が
予算の中（リバーブの長さ 1.5→5 秒 平均 1.3ms・p99 21ms ディレイ 2000/90 で 19ms 音程で 7ms）
リバーブの長さは 0.1 秒刻みに丸め、響きの雑音は 1 度だけ引いて切り出す（刻みが変わる塊だけ
30ms ほど掛かるのは、つながない設定でも同じ） 切ると区切りの頭の値で掛ける（遅い機械向け）

### 場面の切り替わりを見つける（#319 #321）

AI アシスタントの道具 `detect_scenes` は、素材の場面の切り替わり（カット）の位置を返す
外の機械学習のモデルは使わない（#298 の「決めること」 配る zip と使用許諾に響く） 素材を
PyAV で全フレーム読み、縮めた輝度の前のフレームとの差と、輝度のヒストグラムの差を並べるだけ
（`engine/scenes.py`）

- 点数は前後 0.5 秒の普段の差（中央値）からの跳ね 速いパンのようにずっと差の大きい所を
  切り替わりと見ない ヒストグラムの跳ねは画素の跳ねの 2 倍までしか数えない 暗い所の
  ゆっくりしたフェードはヒストグラムの段だけが跳ねる（手元の実写の終わりで 0.29 になった）
- 感度は覚えた後で掛ける 覚えるのは差の並び（`SceneSignal`）で、`engine/cache` の
  `scenes` に素材の場所・大きさ・更新時刻の鍵で書く 感度を変えて何度聞いても読み直さない
- 手元の 4K 30fps の実写 154 秒（はっきりした切り替わり 20 か所）で、切り替わりの点数は
  0.21〜0.49、そうでない所は 0.09 まで 既定のしきい値は 0.15
- 縮める横幅（32〜256）と間引きでは、拾う所も時間も変わらなかった 時間のほとんどは
  デコードなので、速さはデコードのスレッドの数で決まる（1 本 72 秒・2 本 38 秒・4 本 22 秒・
  すべて 7 秒 論理 20 コア） 設定に出すのはスレッドの数（`Preferences.scene_threads` 既定 2）と、
  読み込んだときに調べるか（`Preferences.scene_analysis` 既定は AI アシスタントが入って
  いるときだけ） 縮める幅と間引きは、選んでも何も変わらないので出さない
- 場面の解析は波形・サムネイルとは別の 1 本のスレッドで順に走る（`MediaAnalyzer`） 同じ
  置き場だと、長い動画を読む間に後の素材のサムネイルが出ない 切ったら走っている物も止める
- AI が頼んだときに終わっていなければ、AI のスレッドで最長 `wait_seconds`（既定 30 上限 120）
  待つ 道具は画面のスレッドで動くので、道具は `Pending` を返し、ブリッジが待ってから
  続きを画面のスレッドで呼ぶ 待ちきれなければ読んだ所までを `complete: false` で返す
  中断のボタンは待つ間も 0.2 秒以内に効く

### 編集の正しさを数える（#345）

無音の検出・場面の検出・字幕起こしの既定値や作りを変えるときは、変える前と後で
`tools/eval_tasks.py run` を回し、人の編集（正解）との一致率が下がっていないかを見る
素材と正解はリポジトリの外に置き、リポジトリには番号と数えた数だけを入れる 使い方と、
本人が正解を直す手順は [evaluation.md](evaluation.md) に書いた

### 素材の意味検索（#326）

「あの場面」を、字幕と場面の説明から探す 2026-10-20 に利用者が決めた既定の案（部品を足さない
2 段）で作ってある ローカルの埋め込み（CLIP・文の埋め込み）は入れない 足りないと評価（#345）で
分かってから `FeaturePack` で足す

- 字幕は作品の素材すべて（タイムラインに置いていない素材・2 本目からの音声も）を、表記のゆれを
  揃えた部分一致で引く（`core/search.py` の `search_media`） 揃え方は NFKC・大文字と小文字・
  カタカナをひらがなへ・空白を落とす 言い換え（「食べた」と「食事」）は引き方では拾わず、AI が
  語を増やして何度か引く（道具は `queries` に語を並べられ、多く当たった物から並べる）
- 索引（SQLite の FTS5 の trigram など）は持たない 字幕は作品の中にあり、5 万行を 3 語で引いても
  手元で 0.1 秒ほど（`tests/core/test_media_search.py` が測る） 索引を持つと、字幕を直すたびに
  作り直す手間と、作品と食い違う控えが増える
- 場面の説明は、頼まれたときだけ AI が作る `media_scene_sheet` が素材の場面（`detect_scenes` の
  切り替わり 長い場面は `max_scene_seconds` 既定 30 秒で等分）ごとの真ん中の絵を 1 枚に並べ、
  AI が見て書いた 1〜2 文を `remember_scene_descriptions` で覚える 絵は素材だけを頭から置いた作品
  （`media_alone`）を AI に見せる絵と同じ描き方で描くので、置いていない素材も見られる
  読み込みのときに裏で作ることはしない（勝手に全部の素材の絵を送らない）
- 説明の置き場は素材の解析と同じ `engine/cache`（`engine/cache/scene_notes.py` 鍵は素材の場所・
  大きさ・更新時刻） 作品の外なので、作品も取り消しの履歴も変わらない 消しても絵を見せ直せば
  作り直せ、同じ素材のファイルなら別の作品でも引ける 素材の名前は書かない（伏せ字の表 #342 から
  漏れない）
- 探す範囲は今の作品の素材だけ 前に開いた作品の素材まで広げると、素材の名前の扱い（#342）が増える
- 道具の区分は 3 つとも読むだけ 説明を覚える道具も作品を変えないので読むだけ（作品に書くように
  変えるなら取り消せる編集にする） 送る物は、検索が字幕と文字（字幕の文と説明の文）、場面の絵が
  絵、覚える道具は覚えた数だけ（編集の構成） どれも素材を ID で返し、名前は返さない
- 人の入口は素材一覧の〔探す…〕 窓の検索の欄で、AI と同じ `search_media` を通す（空白で区切ると
  どれかを含む所） 選んだ行が開いているタイムラインに置いてあればそこへ再生位置を動かし、
  置いていなければ素材一覧でその素材を選ぶ（勝手に置かない 作品が変わるため）
- 返事は道具の結果の上限（12000 字）に収まるよう区切る 当たりは `offset` で続きを読み、
  場面の絵は `offset` で次の場面から並べる

### 盛り上がりを見つける（#325）

AI アシスタントの道具 `find_highlights` は、素材の盛り上がりの区間を笑い声・音量の山・動きの大きい所
の 3 つの手がかりから返す（`engine/highlights.py`） 外の機械学習のモデルは使わない（場面の検出と同じ訳）

- **素材を読み直さない** 音は取り込みで作った波形のピーク（約 5 ms ごとの最小と最大 無音カットと同じ物）、
  動きは場面の解析が覚えたフレーム間の差（`SceneSignal.pixel`）を使い回す 波形がまだなら解析を頼んで
  動きと字幕の笑いの印だけで返し（`complete: false` `unavailable` 字幕に区間があれば笑いは主な手がかりの
  字幕の印で調べ、`unavailable` に入れない）、映像の解析の途中なら場面の検出と同じく `Pending` で待つ
  素材が途中で壊れていて映像を読めた所までしか見られないときも `complete: false`（呼び直しても続きは
  出ないと書き添える） 波形があるときや動きだけを頼んだときに `true` にすると、読めなかった後ろに
  盛り上がりは無いと読ませる
  音だけを頼まれたら映像の解析は頼まない
- 点はどれも 0〜1 で、`HOP_SECONDS`（0.25 秒）ごとに並べ、`1 - (1 - 笑い)(1 - 音量)(1 - 動き)` で合わせる
  足して割ると、動かない画面の大笑いのように 1 つだけ強い所が拾えない 区間は 1 秒より短い切れ目を
  つなぎ、0.5 秒より短い物は返さない
- 区間には、今のタイムラインでその区間が出る範囲（フレーム）を添える 数えるのは、動きを調べた映像を描く
  クリップと、笑い声と音量を調べた音声を鳴らすクリップだけ（鳴らす音声は `heard_stream` で引く 混合トラックの
  `stream_index` は絵の番号） 別のカメラや別の言語のクリップを混ぜると、`preview_range` で見せる所に探した
  盛り上がりが無い 絵を止めた（`hold_at`）クリップの絵の範囲は止めた時刻で切り、音は止めないので切らない
  音のクリップとして数えるのは、区間の `reasons` に笑い声か音量がある時だけ 動きだけの区間まで音で数えると、
  絵を止めた混合トラックのクリップで止まった絵しか出ない所を返す
- 音量の山は、1 秒で均した大きさが、均した大きさの中央値より何 dB 大きいか（4 dB で始まり 12 dB で満点）
  中央値を均す前の刻みで測ると、話の合間の小さい刻みで下がり、山の 8 割が外れになった
- 動きは切り替わり（場面の検出と同じしきい値）のフレームを除いた差の平均を 30 fps にそろえ、
  0.01 か素材の中央値の 1.5 倍の大きい方から数え、そこから 0.02 で満点 ずっと動く素材
  （ゲームの録画）で全部を拾わないため
- 笑い声は、1.5 秒の窓の中の大きさの上下が、1 秒に 3.3〜8 回の間隔 L と 2L の両方で似ていて（自己相関）、
  深く（大きい 1 割と小さい 1 割の差が 8〜16 dB）、普段の大きさに近いか大きい所 2L も見るのは、話し声の
  音節がたまたま 2 つそろった所を拾わないため（作った話し声で 0.87 → 0.5 未満になった） 8 秒より長く
  続くリズムは拍の音楽と見て外し、1 秒に満たない並びは点を半分にする
- 字幕の笑いの印（「（笑）」「(Laughter)」・同じ笑いの音が 3 つ以上続く「ははは」「www」・笑いの音だけでできていて
  は・ひ・ふ・へ・w・草の核が 2 つ以上ある「あはは」「ｗｗ」「草」）が重なる所は 0.9 にし、ふつうの話し声の字幕が
  重なる所は半分に下げる 「笑顔」のように字の中に「笑」があるだけの文と、かな 2 文字の「はは」と、核の無い
  「あああ」や笑いの音以外が混ざる「ああ、はい」のような相づちは見ない（笑いの音の割合で見ていたときは、
  4 字のうち 3 字が笑いの音の相づちを笑いにしていた） 英字の文は「haha」「hehe」「ww」のような ha・he の
  繰り返しと w の並び、それに「lol」「lmao」だけを笑いと見る hi を笑いの音に数えると「Hi, hi!」の挨拶を、
  英字を音に分けて数えると「hew」のような言葉を笑いにする 字幕は読むが、文は結果に入れない（送る物は編集の構成と名前と場所
  名前は調べられなかった理由の文に入る）
- 限り（道具の説明にも出す `LAUGHTER_LIMITS`）: 声の質までは聞き分けないので、1 音ずつ区切る話し方・拍手・
  一定のリズムの音楽や効果音を拾うことがあり、BGM に埋もれた小さな笑いや息だけの笑いは拾わない 音量の山は
  素材の中の比べなので、ずっと大きい素材では山にならない 動きは画面全体の明るさの差なので、フラッシュや
  照明の変化も数え、小さく映った人の動きは拾いにくい 見つけた区間は AI が `preview_range` と字幕で確かめる前提
- しきい値は作った音（笑い 1 秒 3.5〜7.5 回・話し声 12 通り・拍の音楽・叫び `tests/highlight_sound.py`）で
  境目を押さえ、本人の許した実際の素材 5 本（雑談・茶番 2 本と実況・大人数 3 本 各 15 分まで 名前は伏せる）で
  振った 正解は音を聞かずに数で付けた
  - 笑い声: 字幕起こし（faster-whisper large-v3）の区間のうち、文が笑いの印の物 起こしは笑いを書かないことが多く、
    静かな所に「（笑）」を書くこともあるので、正解そのものが少なく粗い
  - 音量の山: K 特性の大きさ（1 秒で均す）が、鳴っている所の中央値より 9 dB 以上大きい所
  - 動き: コーデックの動きベクトルの大きさの平均（30 fps にそろえ横幅で割る）を 1 秒で均し、素材の中央値の
    3 倍以上かつ横幅の 0.5% 以上の所 画面の一部の UI の動きや明るさの変化は正解に入らない
  - 前後 1 秒のずれまで当たりとして数えた結果（区間の数）

    | 手がかり | 正解 | 当たり | 見つけた | 外れ |
    |---|---|---|---|---|
    | 笑い声（音だけ） | 9 | 0（0%） | 1 | 1（100%） |
    | 音量の山 | 54 | 40（74%） | 69 | 29（42%） |
    | 動き | 51 | 36（71%） | 143 | 94（66%） |

  - 笑い声は、正解の所のリズム（2 周期の自己相関の中央値 0〜0.1）がほかの所と変わらず、しきい値を
    振っても分けられなかった 話し声・BGM・ゲームの音と重なった笑いは、大きさの上下だけでは見えない
    字幕の印を主な手がかりにし、音のリズムは重ならない笑いの補いとして残した 音から確かに聞き分けるには
    学んだモデルが要る（足すかは利用者が決める）
  - 動きの外れの多くは、画面全体の明るさの差が大きいのに動きベクトルが小さい所（ゲームの画面の切り替えや
    演出の光） 正解の付け方の限りでもある
- 並行の作業との合わせ: #322（PR #385）の音の推移（100 ms ごとのラウドネスと話し声・音楽の見分け）は
  書き出す音を検査のついでに測る物で、素材ごとには覚えない main に入ったら、音量の山を K 特性の大きさに、
  笑い声の候補から音楽と見分けた所を外すのに使える #334（PR #388）の被写体の分布（`SceneSignal.subject`）が
  入ったら、画面全体の差に代えて被写体の所の動きを見られる

### 画面の中の文字と顔の位置（#324）

AI アシスタントの道具 `detect_text`（画面の中の文字 OCR）と `detect_faces`（顔の位置）は、
素材の絵を手元で調べて、絵ごとの結果をタイムラインのフレームと一緒に返す 2026-10-20 に利用者が
決めた形（#324 の「決めたこと」）

- 文字は Windows の OCR（`Windows.Media.Ocr` を winrt の包みで呼ぶ `engine/vision/ocr.py`）
  顔は YuNet（OpenCV Zoo MIT 約 230 KB）を onnxruntime で動かす（`engine/vision/faces.py`）
  OpenCV は引かず、前後の処理（縮める・32 の倍数へ埋める・3 つの細かさの出力から枠を作る・
  重なりを除く）を numpy で書いた 中身は OpenCV の `face_detect.cpp` と同じ
- 部品は後から入れる（`engine/vision/parts.py` の `VISION_PACK` 「画面の解析」）
  入れるのは `表示 → 設定…` の〔画面の解析の部品…〕の窓 onnxruntime は字幕起こしと同じ
  置き場の同じ包みを使う 版の下限は faster-whisper の範囲（`<2`）と両立する所に置く
- 顔の検出のモデルは PyPI に無いので、導入のボタンで pip の後に落とす（`FeaturePack.files`
  `model_files.py`） 取得元は opencv_zoo のコミットで固定した URL で、sha256 と大きさで照らし、
  合わなければ置かない 置き場は本人の置き場の `models`（`%LOCALAPPDATA%\Sashimono\models`）
  zip にもリポジトリにも入れない（配布物はリポジトリに入れない決まり 使わない人に配らない）
  落とせなかったときは導入の欄が「〔環境を更新〕で落とし直せます」と出し、使える状態に数えない
- **winrt の包みは onnxruntime より後に読む** winrt-runtime は自分の `msvcp140.dll` を持っていて、
  先に読むと後から読む onnxruntime がプロセスごと落ちる（access violation 手元の Python 3.14・
  onnxruntime 1.31・winrt 3.2.1 で確かめた） OCR を作る所（`load_onnxruntime_first`）で先に読み、
  zip の確かめ（`addon_check.ADD_ON_MODULES`）も onnxruntime を先に並べる
- 調べるのは場面ごとに数枚（`engine/vision/sampling.py`） 場面の切り替わり（#319）で区切り、
  場面の頭と終わりの 0.2 秒を外して等分の真ん中を取る 長い場面は 10 秒ごとに 1 枚は取る（`MAX_GAP`
  実素材の 300 秒の話し手の場面が 4 枚で済み、枚の間で顔が動いていた） 1 本の素材で 600 枚まで
  場面が分からない（解析に失敗した・止めた）ときは 2 秒ごとに 1 枚で、その結果は控えに書かず、同じ起動の中でも仮の結果として持つ（次に頼まれたら場面の解析からやり直し、場面が分かれば場面ごとに調べ直す） 止めた仕事は、係も作らず場面の解析も頼まない 途中で壊れた
  素材は読めた所までだけを調べる
- 実素材 2 本で測った（2026-10-21 数字だけを残す 素材の名前と読めた文字は出さない）
  - 話し手の録画（640x360）: 飾りの無いテロップは Windows の OCR で行ごとに読め、RapidOCR との
    文字の並びの一致率は中央値 0.96 話し手の場面で顔は 17 枚中 15 枚で見つかり、顔の無い絵で顔は出なかった
  - ゲームの画面（1280x720）: 飾った題字は Windows の OCR で字の 5% しか読めず、RapidOCR は 56% だった
    Windows の OCR はゲームの模様を 1 枚あたり 1.5 行ほど文字と読んだ（字数も字の種類もばらばらで、
    形では除けない） 顔の検出は 593 枚中 11 枚で 0.5〜0.64 の誤りを出し、0.8 以上は 1 枚だけ
  - 同じゲームの画面の同じ 60 枚を同じ数え方（題字の字を行の字数の半分も含まない行を誤りとする）で
    両方に読ませた（2026-10-21） 題字の外を文字と読んだ行は 1 枚あたり Windows の OCR 1.03 行・
    RapidOCR 0.93 行、そういう行のある絵は 34 枚と 36 枚、その字数は 1 枚あたり 5.8 字と 6.7 字
    RapidOCR は飾った文字を読むが、文字でない物を読む誤りは減らない 設定の説明にもそう書く
    （上の 1.5 行は選び方を変える前の別の 60 枚の数）
  - 1 枚の時間（中央値）は 720p で Windows の OCR 94 ms・顔 95 ms・RapidOCR 1001 ms
- 裏で調べる係は場面の解析とは別の 1 本のスレッド（`engine/cache/screen_analyzer.py`）
  先に部品を作り、使えなければ場面の解析を待たずに理由を失敗として残す 道具はその文を返す
  （部品の無い CI でも、試験は偽の部品で押さえる） 結果は `engine/cache` の `screen` に素材の
  大きさと更新時刻・部品の名前と版・場面ごとの枚数の鍵で JSON に書く 終わりまで調べた物だけ書く
- 位置は作品の座標と同じく、絵の中心が原点で右と上が正（`Box.from_corner` で直す） 字幕を
  画面の文字や顔に重ねずに置くときに、上下を取り違えない
- 顔の確からしさは 0.5 以上を覚え、道具の `min_score`（既定 0.8）で絞る 手元の見本（群衆の
  写真）で本物の顔が 0.79〜0.92 だった OpenCV Zoo の見本の 0.9 では小さな顔の大半を落とす
- 外へ送る物（#342）は、読めた文字を字幕と文字（`text`）に数える 画面に映った本人の文
  （資料・看板）に当たるため 顔の位置は数だけなので尋ねない 絵はどちらも送らない
- 文字を読む方式は設定で選ぶ（`Preferences.ocr_engine` 2026-10-21 利用者の決定） 既定は Windows の
  OCR（速い） 「飾った文字も読む」は RapidOCR（`engine/vision/rapid.py` 版は 3.10.0 に固定、
  OpenCV も固定）で、画面の解析とは別の部品（`RAPIDOCR_PACK` 〔飾った文字の読み取りの部品…〕）
  読み取りのモデル（PP-OCRv6 small）は wheel の中の物を使い、言語の引数は渡さない（渡すと wheel に
  無いモデルを外から落としに行く） 選んだのに入っていなければ、理由と入れ方を返して断る（黙って
  Windows の OCR に落とさない） `detect_text` の結果の `ocr` にどちらで読んだかを書く 方式を変えると
  覚えた文字の結果と失敗を捨てる（控えは方式ごとに別の鍵） RapidOCR を作る所でも onnxruntime を
  winrt より先に読む
- 設定は `Preferences.screen_analysis`（既定は AI が頼んだときだけ 読み込んだときに調べるのは
  部品が入っていれば）と `Preferences.screen_samples`（場面ごとの枚数 既定 4）
  1 枚に掛かるのは 1920x1080 で 0.1 秒・3840x2160 で 0.4 秒ほど（`MEASURED_SCREEN_SAMPLE`）
- 縦への作り替え（#334）の被写体の見積もり（動きと肌色）は、A6 を入れない人の既定として残す
  顔の位置を足すのは #334 の側で、A6 の部品が入っているときだけ（#407 「縦動画への作り替え」の
  「顔の位置を足す」）

---

## 5. 互換層は実物で確かめる


AviUtl / YMM4 の読み込みは、**実際に配布されているファイルを通すまで完成としない**

形式の推測だけで書いた YMM4 の読み手は、実物では 1 本も読めなかった
（`.ymmt` が ZIP だと知らず、素の JSON として開いて落ちた） AviUtl でも同じことが
起きている 資料と現物は食い違う

手順:

1. 実際に配布されているものを手に入れる
2. 片端から通し、記録された未対応を**数える**
3. **回数の多い順に**埋める 全部は埋めない

未対応は握り潰さず `CompatibilityReport` に残す ソフト内の
〔互換〕→〔互換性レポート…〕で一覧できる

**配布物そのものはリポジトリに入れない** 作者ごとに再配布の条件が違う
（例外は `licenses/` の使用許諾の全文と写し 配る zip に一緒に入れなければならない
物で、どれも原文のまま写してよいと書かれている 取得元と版は `THIRD_PARTY_NOTICES.md`、
GNU の全文は FSF の配る物と sha256 が同じことを試験で確かめている）
`tests/fixtures/ymm4` に置けばテストが拾い、無ければ飛ばす

### 混合の方式で読み込む

混合の方式（`layer_mode` が `mixed`）のプロジェクトでは、YMM4 と AviUtl のレイヤー番号を
そのまま混合トラックの並びにする（`compat/layers.py`） どちらもレイヤー 1 が一番奥で、
こちらの混合トラックと向きが同じ 動画アイテムは分けずに 1 本のクリップで絵と音を持ち、
鳴らす音は `AudioTrackIndex` で選ぶ AviUtl の 動画ファイル は音を持たせず、音声ファイル は
絵を隠して置く（AviUtl は同じ動画の音を 音声ファイル として別に書くので、二重に鳴らさない）

実物の配布物を両方の方式で置いて描き比べる試験がある（`tests/compat/test_real_mixed_layers.py`）
2026-09-24 に 500 本（中身を置ける 409 本・4 枚ずつ 1636 枚・音の鳴る物 2 本）を比べ、
1 画素・1 標本も違わなかった 配布物 230 本の `AudioTrackIndex` はどれも 0、AviUtl の
270 本はどれも 1 ファイル 1 オブジェクトで、同じ動画の 動画ファイル と 音声ファイル の組は
無かった 組を 1 本にまとめる所は、組の実物が来てから決める

### 値の意味は本体に描かせて読む

JSON のキーの名前から意味を推し量ると必ず外れる（`InOutZoom` の `Value` は
「縮める量」ではなく「隠れたときの大きさ」だった） 2 つの道具でそれを潰す

- `tools/ymm4_probes.py` … 値を 1 つずつ変えたテンプレートを作る
  （`第 1〜9 弾` を引数で選ぶ: `first` `second` `third` `fourth` `fifth` `sixth` `seventh` `eighth` `ninth`）
- `tools/ymm4_compare.py` … テンプレートを時間差で並べた `.ymmp` を作り（`build`）、
  YMM4 が書き出した動画と Sashimono の絵をフレームごとに比べる（`compare`）

```
.venv\Scripts\python.exe tools\ymm4_probes.py .work\probe5\probes.ymmt fifth
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\probe5 build .work\probe5\probes.ymmt
:: YMM4 で .work\probe5\compare.ymmp を開き、.work\probe5\ymm4.mp4 へ書き出す
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\probe5 compare
```

`compare` は `report.html` と、`ymm4 | Sashimono | 差` を並べた画像を `images/` に書く
差は 480x270 に縮めた平均なので、細い縁の違いは数に出にくい 数字だけでなく絵も見る

細い縁の違いを数に出すため、差の隣に 2 つの列を並べる（#200 一覧と `report.json` と
画面の両方 画面には「縁の差の大きい順」も出す）

| 列 | 測り方 | 読み方 |
| --- | --- | --- |
| 縁 | 縮めない絵の明るさの段差（隣の画素との差）を両方で取り、どちらかで 24 を超えた所とその両脇 1 画素で、段差の食い違いを平均する（1000 画素に満たなければ 1000 で割る） | 圧縮だけの食い違いなら 5 より下（手元の aomoya で 0.02〜4.7） 輪郭がずれたり欠けたりすると 40〜60 |
| 外れ | 3 色のどれかの差が 48 を超えた画素の割合（%） | 縮めた平均が小さくても、ここが 0 でなければどこかがはっきり違う |

上限は今までどおり縮めた平均だけで見る 縁と外れは一覧の列で、上限には混ぜない
（混ぜると、書き出しを変えずに今の上限を超える） `--every` では縁と外れは枠の中の最大

aomoya の 95 本では、縮めた平均が 0.4〜0.5 のキャラの動き（ぽよ登場・震え・お辞儀）が
縁 45〜51 と出た 縮めた平均の上限（3.5〜4.5）では見えていなかった違いで、絵を並べて
直す候補になる

#205 で 1 コマずつ四角の幅・高さ・下端・傾きを画素より細かく読み、YMM4 と比べて直した
（既定の 3 枚で見た縁の差）

| テンプレート | 前 | 後 | ずれていた所 |
| --- | --- | --- | --- |
| ぽよ登場 | 51.0 | 8.9 | 跳ねて登場 周期の頭で潰し、宙で伸ばさず、着いた後に潰さなかった |
| ぽよ登場(デフォルメ向け) | 44.9 | 14.7 | 同じ |
| 跳ねるびっくり登場 | 44.3 | 13.5 | 同じ |
| お辞儀(120F) | 47.2 | 8.7 | 同じに加え、拡大率の ZoomX を読まず、渦巻きの後ろの潰れの支点がずれた |
| 反復ゆらゆら・カクカク反復回転 | 45.0・43.6 | 6.2・6.4 | 中央揃えの InOut が 4 分の 1 周期ずれて始まった |
| 呼吸アニメーション（3 本） | 38.7〜40.4 | 8.1〜35.3 | 同じ（残りは乱数の回転） |

震え・震える(大)・呼吸の残りは YMM4 の乱数を写せず、縁の差は 40〜53 のまま
画面外から跳ねて登場（43.0）は、画面外から登場を左と右の 2 つ重ねた時の YMM4 の動き
（画面の幅 1920 だけずれた所から入る）がこちらの読みと合わない 1 つだけ掛けた探りが
無いと決まりを読めないので残した 跳ねる所の伸び縮みは合っている
跳ねる動きの伸び縮み 1.0 の横幅は YMM4 が 0.5 画素広い（0.8 では合う） 決まりが読めて
いない

#### 縁の差の上限

キャラクターの動きのテンプレートは、縁の差の上限も `tools/ymm4_compare_edge_ceilings.json`
に持つ 縮めた平均は動きが数画素ずれても 0.5 ほどにしかならないので、ずれが戻っても
気付けない 値は既定の 3 枚で測った縁の差に 5 を足したもの 乱数で揺らす物も今の値で
見張る（大きく悪くならないため） 超えたら `compare` は終了コード 1
`--write-ceilings` は、このファイルに書いてあるテンプレートだけを書き換える
測ったすべてを足すと、縁が合わないと分かっている物まで見張りに入る

前の枠の絵が残りうる所は比べない（`shadowed_until`） テンプレートを並べる間の空きは
6 フレームで、残像（`AfterImageEffect`）のようにアイテムが終わった後も YMM4 の絵が残る
ものは、`build` がその後ろを `LINGER`（30 フレーム）だけ広げる 前に作った並びの書き出し
でも比べられるように、`compare` は前のテンプレートのアイテムの終わり（残像ならさらに
30 フレーム後ろ）より前を次の枠から外す 枠のすべてが隠れたテンプレートは数えて出し、
上限を持つ物なら終了コード 1

既定ではテンプレート 1 本につき 3 枚だけを比べる `--every` を付けると枠のフレームを
すべて比べ、1 本ごとに一番大きい差の 1 枚を出す 場面の切れ目のように一瞬だけずれる所は
3 枚では見落とす

YMM4 の書き出しは、最初の 1 枚の時刻が 0 ではなく 1 フレーム後ろから始まる 道具は
動画の頭の時刻を引いてそろえている 自前で書き出しを読むときも同じようにしないと、
YMM4 の絵が 1 枚遅れて並び、動きのある所で差が 8〜24 跳ねる

#### 差の上限

テンプレートごとの差の上限を `tools/ymm4_compare_ceilings.json` に持つ `compare` は
上限を超えたテンプレートを並べて終了コード 1 で終わる 値は aomoya の 95 本（231 枚）を
`.work\ymm4-compare` の書き出しと比べた差に 3 を足したもの 直して差が減ったら
`compare --write-ceilings` で下げる（測った分だけ書き換え、`--only` で外した分は残す）

`.work\ymm4-compare` に `ymm4.mp4` と `manifest.json` があれば、`tests/test_ymm4_compare_tool.py`
も同じ比べ方で上限を見る（1 分ほど掛かる 実物の無い CI では飛ぶ） 一覧と絵は一時フォルダへ
書くので、手元の `report.json` は書き換えない `--output` を付ければ道具でも書く所を分けられる

書き出しに無いフレームは数えて見る 一部のフレームだけ比べたテンプレートがあれば、比べるときも
`--write-ceilings` でも終了コード 1 上限があるのに 1 枚も比べられないテンプレートは、比べる
ときだけ終了コード 1 `--write-ceilings` では前の上限をそのまま残して 0 で終わる
上限のファイルに数でない値（NaN や Infinity）があれば、比べる前に終了コード 1

手元の aomoya の書き出しは、前は 15766 フレームで切れていて、後ろの 18 本（シュバッと演出素材から後）を
一度も比べていなかった（#177） 書き出し直しても同じ所で止まり、道具は書き上がったと言う
YMM4 がシュバッと演出素材の頭で黙って書き出しを止めていた 同じ形（フレームバッファに頭を
ずらした動くリール回転）を合成で作った見本は止まらず、何が止めるのかは分かっていない
`build --last 語` でその語を名前に含むテンプレートを後ろへ回せるようにし、フレームバッファを持つ 8 本を
後ろへ、シュバッと演出素材の 2 本を一番後ろへ回して書き出し直した（2026-09-25 19453 フレームのうち
19328 まで） 止まったのはやはりシュバッと演出素材の頭で、残りの 16 本は全部比べて上限を足した
シュバッと演出素材の 2 本は上限が無く、比べていない

```
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-compare build tests\fixtures\ymm4\aomoya ^
    --exclude 場面切り替え --last レトロなカウントダウン --last モニターの走査線 ^
    --last 周辺カラークリスタルノイズ --last 心臓がドクン --last 時間が止まった --last 画面拡大 ^
    --last 画面揺れ --last シュバッと
```

書き出し直したとき、今の `build` の「枠より長いアイテムを枠で切る」が効き、木製看板テロップの
退場（回転 174 度・Back・Out）が比べる枠の中に入った（前の書き出しでは 385 フレームのアイテムが
枠の 300 からはみ出し、退場は次のテンプレートの枠で起きていた） 退場のイージングが逆向きだったこと、
行き過ぎ（Elastic・Back）を 0〜1 に切り詰めていたこと、登場の回転が中心点を支点にしていなかったことが
分かって直した（下の「6 回目と 7 回目の探り」） 上限は 7.5 から 11.0 へ上げた 登場の 2 フレーム目で
Elastic の曲線の形がまだ少し違う（差 7.7）

後ろの 18 本のうち差が大きく残っているのは、水の中風（27.3 ノイズの模様が横に段になる）と
周辺カラークリスタルノイズ（22.6 下に何も無い所へ除算で重ねた絵を YMM4 は暗く、こちらは明るく出す）
どちらも上限を書いて見張り、直すのは別に回す

#### シュバッと演出素材で止まる訳（#210 の 1 2026-09-25）

止めていたのは、方向で色を抜くエフェクト（`DirectionalColorKeyEffect`）の初めての描画だった
YMM4 4.56.1.1 は、その書き出しで方向で色を抜くを初めて描くのがシュバッと演出素材（フレームバッファに
リール回転・グループの 2 本の帯）の中だと、書き出しを黙って止める

| 並べた物 | 書けたコマ |
|---|---|
| 比べる並びの後ろ 10 本（フレームバッファを持つ 8 本とシュバッと 2 本）を頭へ寄せた物 | 1698 / 1821（シュバッと の 2 コマ目で止まる） |
| 素の四角 30 フレーム → シュバッと → 画面揺れ → シュバッと | 37 / 466（最初のシュバッと で止まる） |
| 同じテンプレートの帯を先に単独で描いてから、帯・グループ・シュバッと全体を順に足した物（8 回目の探り） | 1774 / 1774 |
| 帯を単独で 3 つ置き、19300 フレーム目からシュバッと全体を置いた物 | 19498 / 19498 |
| 比べる並びの後ろ 10 本の頭に、方向で色を抜くだけを残した帯を 6 フレーム置いた物 | 1833 / 1833 |

画面揺れなど前のテンプレートや、書き出しの頭からの時間には関わらなかった 頭にシュバッと演出素材を
置いたプロジェクトは、書き出しの窓（今のフレームの絵を描く）が 30 秒の間に開かなかった（2 度）

`build` は、準備の要るエフェクト（`WARM_UP_EFFECTS`）を持つテンプレートがあれば、そのエフェクトだけを
残したアイテムを 6 フレーム、比べる枠の前に置く 比べる並び 95 本（19495 フレーム）が頭から終わりまで
書けて、シュバッと演出素材の 2 本も比べた（横 15.7・斜め 8.2 上限を足した）
`--last` は使わなくてよくなった（止める物を後ろへ回す道具として残す）

並びが 12 フレーム後ろへずれた書き出しでは、乱数を使うテンプレートの縁の差が変わった
（呼吸アニメーション(8秒) の縁の差が同じコードで 8.1 から 24.5） YMM4 の乱数はタイムラインの
位置で変わる（#216 の 1 の手掛かり） 縁の上限は書き出し直した物で書き直した

#### 9 回目の探り（#216 2026-09-25）

`tools/ymm4_probes.py .work\probe-batch4\probes.ymmt ninth`

| 見たこと | 決まり |
|---|---|
| 640x360 の四角に上と下から直線 2 秒の画面外から登場 残り 0.25 で 270、残り 1/60 で 18 ずれた Y 200 に置いた四角も同じ | 縦も画面の高さだけずらす（前は絵の端が画面の端を越えるだけの 720） 上からは画面の上から、下からは画面の下から入る |

#### 8 回目の探り（#210 #216 2026-09-25）

`tools/ymm4_probes.py .work\probe-batch3\probes.ymmt eighth`

| 見たこと | 決まり |
|---|---|
| 640 の四角に右から直線 2 秒の画面外から登場 真ん中のコマ（残り 0.517）で 992 ずれた 左からも同じ X 300 に置いた四角も 1920 先から | 横は画面の幅だけずらす（前は絵の端が画面の端を越えるだけの 1280） グループに掛けたときは前から同じ絵だった 縦は 9 回目で測った |
| ノイズで歪める（移動量 200・段階 256・大きさ 400）の横の線が、しきい値 0 で -57〜74、30 でどこも下向きの 23〜155、60 でどこも 200 ずれた | 小さい値を 0 に切る写し方は外れていた（ずれがしきい値の所で跳んで、水の中風の縞が横の帯に切れた） 式は分からないので写さず、使っていれば数える |
| 段階 4 でずれが -67・0・66 の 3 つ | -1〜1 を (段階 - 1) / 2 刻みに丸める |
| 除算で重ねた (64,128,192) の四角 下に何も無い所・黒・灰 128（不透明度 100 と 63.5）の上 | こちらの絵と 1〜3 の差で合っていた 周辺カラークリスタルノイズの差（22.6）は除算からではない（フレームバッファの ClearBackground など、まだ測っていない所） |
| 不透明度 50 の四角・色の不透明度 50 の四角・不透明度 50 の四角に掛けたグループの縁 | 縁の濃さはこちらと同じ（元の絵の不透明度に縁は従わない） |
| 太さ 1・2・4 の線の縁 | 太さ 1 の線だけ、YMM4 の縁が少し濃い（147 と 119） |
| 細かい格子（升 12・太さ 1.3・-45 度）の線を横に切った濃さ YMM4 は 11・63・87・91・67・15、こちらは 45・119・119・45 | 線 1 本の濃さの合計は同じ（334 と 328）で、YMM4 は 2 画素ほど広く薄く描く SFっぽい吹き出し(右) の格子の上の縁が暗いのはこのため（縁は周りの一番濃い所で決まる） 描き方の式は突き止めていないので直していない |


手元の書き出し（2026-09-17 の並び）は、枠より長いアイテムを切り詰める前に作ったもので、
木製看板テロップ（385 フレーム）が次の ドット絵風加工 と 雨 の枠へはみ出していた 前の枠の
残りを外すと 雨 の差は 2.3（上限 27.0 は看板の写り込みを測っていた） ドット絵風加工 は
枠のすべてが看板に隠れ、上限 16.5 は看板だけを測った値だったので外した 書き出し直せば
`--write-ceilings` で足せる

**一覧どうしを比べるときは、比べた枚数をそろえる** `--only` で一部だけ比べた一覧の最大を
全体の最大と取り違えると、元から大きかった差を悪化と読む（#168 の 9-18 の一覧は 4 本
12 枚だけで、後光はその時点ですでに 85.6 だった）

### 音を測る

`build` と `compare` は絵しか見ない 音（音量の曲線・定位の向き・再生速度 0 の意味）は
別の 2 つの副命令で測る

```
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-audio audio-build
:: YMM4 で .work\ymm4-audio\audio-probe.ymmp を開き、audio-probe.mp4 へ書き出す
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-audio audio-measure
```

`audio-build` は 440Hz の正弦波（ffmpeg で作る）を条件ごとの枠に並べた `.ymmp` と、
枠の一覧 `audio-probe.json` を書く 枠どうしは無音の間を空けて重ねない
`audio-measure` は書き出した音を枠ごとに左右別で測り、基準の枠（`Volume` 100・
`Pan` 0・`PlaybackRate` 100）に対する比を表にして `audio-report.json` へ書く
音量の表には「振幅比ならこの値・二乗ならこの値・dB 目盛りならこの値」を並べる
どれに近いかは人が読んで決める

`Pan` の値域は -100〜100 とした 実物の音声アイテム 125 個はすべて 0 で実物からは
決められないが、YMM4 本体（4.48.0.3）の IL に `Animation(0, -100, 100)` を作る並びが
18 か所あり、`Animation(0, -1, 1)` は 1 か所も無い もし値域が -1〜1 なら YMM4 が
読み込みで丸めるので、表の `Pan=-100` と `Pan=-50` が同じ値になる そうなっていたら
この判断が外れている

2026-09-23 に YMM4 4.56.1.1 で測った結果（440Hz の正弦波 14 枠 基準の枠との比 最大振幅）

| 項目 | 実測 | 読み |
|---|---|---|
| `Volume` | 0→0.000 / 10→0.100 / 25→0.250 / 50→0.501 / 75→0.751 / 90→0.901 | 振幅比そのまま |
| `Pan` | -100→左 1.00 右 0.00 / -50→左 1.00 右 0.50 / 50→左 0.50 右 1.00 / 100→左 0.00 右 1.00 | 負が左 近い側はそのまま 遠い側だけ直線で下がる |
| `PlaybackRate` | 0→無音・長さ 0 / 50→3.98 秒・220Hz / 200→1.00 秒・880Hz | 0 は鳴らない 速さと一緒に高さも変わる 最大振幅は変わらない |

`Pan=-100` と `Pan=-50` は別の値になったので、上の値域の判断は合っていた
読み込み（`compat/ymm4/template.py` の `_audio_effects` と `_playback_rate`）はこの表で
写し方を決めた `Volume` と `Pan` は `audio_volume` の `volume` と `pan`（同じ作り）へ、
`PlaybackRate` はクリップの `speed` へ `rate / 100` で写す `Length` はタイムライン上の
長さのままで、素材は `Length × rate` だけ進む（50% で 2 秒の素材が 3.98 秒鳴った）
0 は `speed` に置けない（正の数だけ）ので、音量 0 にして鳴らさない
動画アイテムでは `speed` が映像のクリップにも効く 絵の速さは下の「絵の速さを測る」で
確かめ、0 以外は YMM4 と一致した 0 は YMM4 が素材の頭の絵で止めるので、クリップの
`hold_at`（絵を止める素材の時刻）を `source_in` にして止める（#115）
新しい版の書き出しは動く値の `PlaybackRate2` と `PlaybackRateAudioProcessingMode` も持つ
実物はどれも `PlaybackRate` と同じ値・`Resampling` だった どちらが効くのかは、下の
「`PlaybackRate` と `PlaybackRate2` の食い違い」で測った

### 絵の速さを測る

動画アイテムの `PlaybackRate` が絵をどう進めるか（とくに 0 で止まるのか）を測る

```
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-video-rate video-rate-build
:: YMM4 で .work\ymm4-video-rate\video-rate-probe.ymmp を開き、video-rate-probe.mp4 へ書き出す
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-video-rate video-rate-measure
```

`video-rate-build` は ffmpeg の testsrc2 で 4 秒の動画（全フレームが鍵フレーム）を作り、
`PlaybackRate` を 100・50・200・0 にした動画アイテムを 6 秒ずつの枠に並べる
ffmpeg や libx264 が無ければ理由を言って終える
`video-rate-measure` は書き出しの各フレームを素材の全フレームと比べて一番近い物の番号を取り、
枠の頭からの経過フレームに対する傾き（1 で等倍・0.5・2・0 で止まる）を表にする
同じ `.ymmp` を Sashimono でも描いて並べる（`--skip-sashimono` で飛ばせる）

2026-09-23 に YMM4 4.56.1.1 で測った結果（素材 4 秒・枠 6 秒）

Sashimono の列は、止めた絵を写す前（#114 の時点）と、写した後（#115）の 2 つ
#115 の列は、同じ YMM4 の書き出しに対して Sashimono 側だけを描き直して測った

| 枠 | YMM4 | Sashimono（#114） | Sashimono（#115） |
|---|---|---|---|
| `PlaybackRate` 100 | 1.00 倍 頭 0 一致 180 | 1.00 倍 頭 0 一致 120 | 1.00 倍 頭 0 一致 180 |
| `PlaybackRate` 50 | 0.50 倍 頭 0 一致 180 | 0.50 倍 頭 0 一致 180 | 0.50 倍 頭 0 一致 180 |
| `PlaybackRate` 200 | 2.00 倍 頭 0 一致 180 | 2.00 倍 頭 0 一致 60 | 2.00 倍 頭 0 一致 180 |
| `PlaybackRate` 0 | 止まる 頭 0 一致 180 | 1.00 倍 頭 0 一致 120 | 止まる 頭 0 一致 180 |

#115 の後は、4 つの枠の 720 フレームすべてで、YMM4 と Sashimono が素材の同じフレームを出した

0 以外の速さは一致した 0 は YMM4 が素材の頭の絵で止め、そのころの Sashimono は等倍で
動いていた 一致数の違いは速さとは別の話で、素材より枠が長いとき、YMM4 は最後の絵で止めて
出し続け、Sashimono は素材が終わると何も出さなかったことから来る

同じ日に 2 つの止まり方を確かめた

- **素材より長い動画アイテム** 素材 120 フレーム・枠 180 フレームで、0→119 のあと 119 が
  60 回 頭へ戻って繰り返さない（`IsLooped` が立っていないとき）
- **`PlaybackRate` 0** 枠の 180 フレームすべてが素材の 0 フレーム目（`ContentOffset` の位置）

写し方（#115）

- クリップに `hold_at`（絵を止める素材の時刻 秒）を持たせた 絵を取る時刻が
  これを越えたら、ここの絵を出し続ける 描画・並列デコードの先読み・タイムラインの絵の並びは
  同じ `Clip.picture_time` で時刻を決めるので、止めた後の時刻をデコードしに行かない
- 「クリップの中の経過」ではなく素材の中の時刻で持つ 分割・トリム・速さの変更・無音のカットで
  `source_in` と `speed` が変わっても、値を写すだけで同じ絵が出る 分割した後半が止める時刻より
  後から始まれば、後半はずっと止まった絵になる
- 音には効かない 素材の終わりの後は素材が無いので無音、`PlaybackRate` 0 は音量 0 で鳴らさない
- `PlaybackRate` 0 の動画アイテムは `hold_at` を `source_in` にする
- 素材より長い動画アイテムは、置くときに素材を読んで長さが分かってから、
  `Length × PlaybackRate` が素材の残り（映像の終わり − `ContentOffset`）より長ければ、
  `hold_at` を映像の終わりの time_base 1 刻み手前にする デコーダはその時刻を越えない
  最後のフレームを出すので、可変フレームレートでも最後のフレームになる（平均の 1 フレーム
  ぶん引くと、最後の間隔が短い素材で 1 つ前の絵になる）
  映像の終わりは映像の道の長さ（`VideoStreamInfo.end_time` 素材を読むときに取る）で見る
  素材の頭から数えた時刻で、`source_in` やデコーダが読む時刻と同じ数え方（下の「素材の中の
  時刻は頭から数える」） コンテナの長さは、音の方が長い素材では最後の映像フレームより後ろも
  指すので混ぜない 道の長さが分からない素材（前に取り込んだ物）はコンテナの長さで見る
  デコーダが絵を出すのも映像の道の終わりまでにした（道の長さが分からない素材は素材全体の長さ）
  音の方が長い素材は、それまで音だけの区間にも最後の絵が
  出ていたが、いまは何も出さない 最後の絵を出し続けたいクリップは `hold_at` で止める
  長さの分からない素材・静止画・`IsLooped` の物は止めない（繰り返しは互換性レポートに数えて残す）
- 保存形式の版を 4 に上げた 3 までの本体は項目を知らず、止めた絵が動き出すうえ保存し直すと
  消える 3 までのファイルは止めないクリップとして開く

### 素材の中の時刻は頭から数える

分割して書き出した物（`ffmpeg -output_ts_offset`）や放送の録画（MPEG-TS）は、最初の
フレームの PTS が 0 より後ろにある PTS そのままで素材の時刻を数えていたころは、置いた
クリップ（`source_in` 0・長さは素材の長さ）が読む時刻がすべて最初のフレームより前になり、
頭の絵が止まったまま動かず、音はクリップの外にあって鳴らなかった（Issue #123）

- 素材の中の時刻（`source_in`・`hold_at`・`VideoStreamInfo.end_time`・`MediaItem.duration`・
  サムネイルと波形）は、PTS から素材の原点（`engine/decode/probe.py` の `media_origin`）を
  引いて数える クリップの `source_in` は画面でも素材の頭からの位置として扱っている
- 原点は素材 1 本に 1 つ 映像と音声のデコーダが同じ値を引くので、素材の中の映像と音の
  食い違いはそのまま残る
- 原点は最初の映像ストリームの頭（映像が無ければ音声の頭の最小） コンテナの頭（全ストリーム
  の最小）にしないのは、AAC の前置き（プライミング）が映像より 20ms ほど早く始まる素材が
  多いため コンテナの頭を原点にすると、映像のフレームの時刻がすべてその分だけ後ろへずれ、
  フレームの境目の時刻で 1 つ前の絵が出る 前置きは復号すると捨てる区間なので、原点より前
  （負の時刻）へ出してよい 控え（プロキシ）は映像だけを写して PTS をそのまま持つので、
  原点を映像の頭にしておけば元の素材と同じ時刻になる
- 頭が負の素材は原点を 0 にする 前から 0 を原点にして正しく映っていた素材で、引くと動く
- 頭が少しだけ後ろの素材も動く ffmpeg で焼いた MP3 は頭が 0.025 秒（符号化の遅れを
  飛ばした後の最初のサンプル）で、前はクリップの頭に 25ms の無音が入っていた いまは
  頭から鳴るので、前に作ったプロジェクトの MP3 の音は 25ms 早く鳴る MPEG-TS（手元で
  焼いた物は頭が 1.42 秒）は前は頭の絵が止まったままだった
- 素材の長さ（`MediaItem.duration`）は原点から終わりまで 前置きの分を含めると、置いた
  クリップが 1 フレーム長くなり、最後の 1 フレームが何も映らない
- サムネイルのシート（版 3）と波形（版 2）は版を上げた 前の版は頭が 0 より後ろの素材で
  最初の絵ばかり・無音の波形になっていて、上げないとそれが残る 控えは PTS をそのまま
  写しているので作り直さなくてよい
- 保存形式の版を 5 に上げた 版 4 の `end_time` は PTS そのままの値なので、読むときに捨てて
  映像の終わりを覚える前の素材と同じ扱いにする（絵を止める所で素材を開き直す）
  `source_in` と `hold_at` はそのまま読む 頭が 0 の素材は何も変わらない 頭が 0 より後ろの
  素材で、手で素材の中の位置を頭の時刻ぶん後ろへずらして映るようにしていたクリップは、
  5 で開くとその分だけ後ろを読む 見分けるには素材を開く必要があり、コア層では開けない
- 字幕起こし（faster-whisper）はパスを渡すと音声の最初のサンプルを 0 秒として数え、音の頭が
  原点と違う素材（前置きの分など）で起こした字幕がその差だけずれた（#125） 音は Sashimono の
  音声デコーダで原点から 16kHz・モノラルに読み、配列で渡す（`asr/whisper.py` の `_media_audio`）

2026-09-23 に YMM4 4.56.1.1 で `ContentOffset` の数え方を測った 素材は `video-rate-build` と
同じ testsrc2（4 秒・全フレームが鍵フレーム）と、それを `-c copy -output_ts_offset 5` で
頭 5 秒にした物、さらに映像だけ `-itsoffset 0.5` で遅らせて音を足し、頭 5 秒にした物
（音の頭 4.978 秒・映像の頭 5.5 秒）の 3 本 それぞれ `ContentOffset` 0 と 1 秒の動画アイテムを
並べて `tools/ymm4_export.py` で書き出し、`ymm4_compare.py` の突き合わせ（`match_frames`）で
各フレームが素材の何フレーム目かを読んだ

| 素材 | `ContentOffset` 0 | `ContentOffset` 1 秒 |
|---|---|---|
| 頭 0 | 0・1・2… | 30・31・32… |
| 頭 5 秒 | 0・1・2… | 30・31・32… |
| 音が映像より 0.52 秒早い（頭 5 秒） | 0・1・2… | 30・31・32… |

YMM4 は `ContentOffset` を素材の頭から数え、音が映像より早く始まる素材でも映像の頭を 0 に
する（コンテナの頭を原点にしていれば、頭の 15 フレームほどは素材の絵が出ない） Sashimono も
6 枠すべてで同じフレームを出した 音の側（音が早い素材で YMM4 が音をどこに置くか）は測っていない

### `PlaybackRate` と `PlaybackRate2` の食い違い

新しい版の `PlaybackRate2`（動く値）と `PlaybackRateAudioProcessingMode` がどう効くかを
測る（Issue #117） 上の 2 つの探り（`video-rate-build` と `audio-build`）は、前からある枠の
後ろに、2 つをわざと食い違わせた枠を持つ 前からある枠は形も位置も変えていないので、
前の測り結果とそのまま比べられる

`PlaybackRateAudioProcessingMode` の取りうる値は実物に `Resampling` しか無かったので、
YMM4 本体（4.56.1.1）の `YukkuriMovieMaker.dll` のメタデータの表から列挙
`YukkuriMovieMaker.Project.Items.PlaybackRateAudioProcessingMode` を読んだ
`Resampling = 0` と `Sola = 1` の 2 つだけ

`video-rate-measure` は 30 フレームごとに傾きを区切って出し、`PlaybackRate` の値が効いた
ときと `PlaybackRate2` の値が効いたときの予想と並べて、近い方を書く `audio-measure` は
鳴っている長さと中心の周波数で同じように読む（`Sola` の枠は高さを保つかどうか）

2026-09-23 に YMM4 4.56.1.1 で測った結果（書き出しは `tools/ymm4_export.py` で自動）

| 枠 | 絵（30 フレームごとの傾き） | 音（長さ・中心の周波数） | 効いた値 |
|---|---|---|---|
| `PlaybackRate` 100 / `PlaybackRate2` 50 | 1.00・1.00・1.00・1.00 | 2.00 秒・440Hz | `PlaybackRate` |
| `PlaybackRate` 50 / `PlaybackRate2` 100 | 0.50 が 6 区間 | 3.98 秒・220Hz | `PlaybackRate` |
| `PlaybackRate` 100 / `PlaybackRate2` 50→200 | 1.06・1.25・1.41・1.50 | （測っていない） | どちらとも合わない |
| `PlaybackRate` 50 / `Sola` | - | 3.97 秒・440Hz | 高さを保つ |
| `PlaybackRate` 200 / `Sola` | - | 1.00 秒・440Hz | 高さを保つ |

止まった値が食い違うときは、絵も音も `PlaybackRate` が効いた 読み込み
（`compat/ymm4/template.py` の `_playback_rate`）は `PlaybackRate` を読み、食い違いは数えない

`PlaybackRate2` を動かした枠は、`PlaybackRate` の 100 一定とも、`PlaybackRate2` の
50→200 とも合わなかった 頭の値を `PlaybackRate`（100）・終わりの値を `PlaybackRate2` の
最後（200）とした直線なら、各 30 フレームの予想は 1.08・1.25・1.42・(1.58) になり、
はじめの 3 区間が ±0.01 で合う（4 つ目は素材を読み切る所にかかる） **1 つの枠からの読み
なので決め打ちしない** `video-rate-measure` はこの読みも 3 つ目の予想として並べるので、
次に別の値で測るときに合うかを確かめる こちらの `speed` は動かせないので、読み込みは
頭の値（`PlaybackRate`）で置き、動く速さは写せないと互換性レポートに数えて残す

`Sola` は長さだけを速さどおりに変え、高さを保った（WSOLA のような変え方） こちらの
`speed` はミキサーの線形の並べ直しで、高さを保つ変え方を持たない 読み込みは長さを
`speed` で合わせ、高さも変わることを数えて残す（等倍と 0 は高さが変わらないので数えない）
`Resampling` と `Sola` 以外の値は、まだ見ていない変え方として数えて残す

YMM4 が読み込みで断った設定（列挙型の名前の間違いなど）は、ダイアログが別の窓に
隠れて見えないことがある そのときは YMM4 を前に出して Ctrl+C を押すと、
エラーの文面がクリップボードに入る

### 拡大率 100% の大きさを測る

YMM4 が画像と動画を拡大率 100% でどの大きさに置くか（素材の画素のままか、画面に収めるか）を
測る（Issue #159） 画面と同じ 1920x1080 の素材は、どちらの置き方でも同じ絵になって見分けられない

```
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-zoom zoom-build
:: YMM4 で .work\ymm4-zoom\zoom-probe.ymmp を開き、zoom-probe.mp4 へ書き出す
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-zoom zoom-measure
```

`zoom-build` は、青い地の真ん中に縦横半分の赤い印を置いた画像（640x360・3840x2160・
縦長 360x640・1920x1080）と、640x360 の画像から ffmpeg で作った動画を枠に並べる
`zoom-measure` は印が画面に出た大きさを縮めずに画素で測り、2 つの置き方の予想と並べる
地ではなく印を測るのは、3840x2160 の地はどちらの置き方でも画面いっぱいになるため

2026-09-24 に YMM4 4.56.1.1 で測った結果（印の大きさ px 画面からはみ出す分は切れた後）

| 素材 | 拡大率 | YMM4 | 素材の画素なら | 画面に収めるなら | Sashimono |
|---|---|---|---|---|---|
| 画像 1920x1080 | 100 | 960x540 | 960x540 | 960x540 | 960x540 |
| 画像 640x360 | 100 | 320x180 | 320x180 | 960x540 | 320x180 |
| 画像 3840x2160 | 100 | 1920x1080 | 1920x1080 | 960x540 | 1920x1080 |
| 画像 360x640 | 100 | 180x320 | 180x320 | 304x540 | 180x320 |
| 画像 640x360 | 200 | 640x360 | 640x360 | 1920x1080 | 640x360（直す前は 640x720） |
| 動画 640x360 | 100 | 320x180 | 320x180 | 960x540 | 320x180 |

YMM4 は画像も動画も素材の画素の大きさで置き、拡大率はその大きさに掛ける #158 の
`native_size`（100% が素材の画素）はそのままで合っていた

拡大率 200 の枠で、読み込みが縦だけ拡大率を 2 回掛けていたことが分かった 変形の
`scale_y` は `scale` に掛ける縦の比なのに、`_placement` が両方へ拡大率を入れていた
`scale_y` は 100 のままにした 実物のテンプレートの比較（`compare` あおもや式 231 枚）の
差の平均は 5.69 → 5.63 拡大率 80.4 のグループを持つ SFっぽい吹き出しと、拡大率 65 の
図形を持つドッグタグは差が増えた（22.5 → 26.5・10.8 → 12.6） どちらも切り抜きの形が
YMM4 と違い（縦に長く切れる）、正しい大きさにしたことで違う形が大きく出た

### 6 回目と 7 回目の探り（#177・#184・#192・#198）

`tools/ymm4_probes.py` の `sixth`（1920x1080）と `seventh`（1280x720）を YMM4 4.56.1.1 に書き出させて
測った 7 回目は画面の大きさで意味の変わる物（ペンの点）を見るため、`build --size 1280x720` で並べる

```
.venv\Scripts\python.exe tools\ymm4_probes.py .work\probe-batch2\probes.ymmt sixth
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\probe-batch2 build .work\probe-batch2\probes.ymmt
.venv\Scripts\python.exe tools\ymm4_probes.py .work\probe-batch2-720\probes.ymmt seventh
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\probe-batch2-720 build .work\probe-batch2-720\probes.ymmt --size 1280x720
```

| 見たこと | 決まり |
|---|---|
| 文字装飾 `Border` が Arial 100 の H で片側 8（50 で 4、200 で 15.5）、`BorderLight` 4、`SharpBorder` 8、`SharpBorderLight` 4 | 名前は本体の列挙 `Style`（Normal・Shadow・ShadowLight・Border・BorderLight・SharpBorder・SharpBorderLight） 前は AviUtl2 の呼び名から推した名前で引いていて、Border 以外は縁が付かなかった |
| `Shadow` は右と下へ 4、`ShadowLight` は同じずれで濃さが半分 | 影のずれ 0.04 |
| 縁取り（`OutlineEffect`）の Y -20 で縁が 20 上へ、X 30 で 30 右へ グループの縁も同じ | 縁だけをずらす（`border` の `offset_x` `offset_y`） 配布物のグループの縁の Y -1 はこれ |
| `InOutMove` の `Value3` 300 で 300 の四角が 428、-300 で 230 から始まった | 手前へ出す量（奥行き 1000 ほどの遠近） |
| 左上を基準にした 4 文字の H を中心点で回すと、`Origin` は文字の左上、`Center` は字の真ん中を支点にした | 基準位置の左右は文字の塊の端を位置に合わせる（テキストの `anchor`） 前は塊の真ん中を位置に置いていた |
| 反射と押し出しの方位 0・45・90・180・270 | 画面で右から時計回り 90 は下から光る 前からの写し方で差 0.2 以下 |
| リール回転の向き 90 と -90 | 前からの写し方のまま差 0.1 |
| 左が赤・右が青の横のグラデーションを極座標で巻くと、真上の継ぎ目の左が赤、右が青 | 絵の左端が真上で、右へ進むほど反時計回り 前は時計回りで左右が裏返っていた |
| ペンの同じ点を 1920x1080 と 1280x720 で描くと、どちらも画面の左上から同じ画素の所に線が出た | 点は画面の左上からの画素 描くときに画面の大きさを引く（`points_from` が `corner`） |
| 残像を掛けた 30 フレームのアイテムを 60 フレームの枠に置くと、31 フレーム目から何も出ない | アイテムが終わった後に残像は残らない フルバレ○トファイアー再現文字装飾で残って見えたのは、基準位置のずれで字が別の所に出ていたため |
| 回転 90 度の退場を Back の Out と In で | 退場は登場を時間で裏返す（残り r で 1 - ease(r)） 前は進み具合をそのまま曲線へ渡していた |
| 単色化（明るさを保たない #292110）で絵が暗い茶色一色 | 色を塗る（`fill`） 明るさを保つなら明るさをそろえる 前は彩度を抜くだけだった |
| ノイズ（`NoiseEffect` 乱数 不透明度）で白い四角の不透明度の平均が 強さ 50 で 0.75、100 で 0.50、120 で 0.41、150 で 0.25、200 で 0 | 強さ s が 1 まではノイズ n で 1 - s n、1 を越えると (2 - s)(1 - n) しきい値 50 で半分が消える 色を薄める方（`IsAlpha` が偽）は灰 128 が平均 64 |
| 乱数のノイズの粒 大きさ 1000% で隣の画素との相関 0.98、8 画素離れて 0.22 | 升は大きさ 100% で 1 画素 前は勾配ノイズを升の角で引いていて、どこでも 0.5 の一枚だった（ブラシの砂嵐も同じ） |
| 細かい格子（12 画素の升・太さ 1.3・不透明度 75.2）にグループの縁（太さ 4・ぼかし 2.5・不透明度 50.9）を付けると、升の中の明るさが YMM4 は緑 75、こちらは 87 | YMM4 の縁は細い線の周りで薄い ぼかしと不透明度を外しても 124 と 158 で、縁の濃さの作り方が違う 1 つの形からは決められないので写し方は変えていない |

フレームバッファに頭のずらしと動くリール回転を付けた合成の見本（`frame_buffer_offset_reel_keys`）は
書き出しを止めなかった

書き出しの道具は、YMM4 が途中で書き出しを止めても成功と言う（#177） 書き出した動画の長さを
プロジェクトの長さと突き合わせていないため

### エフェクトアイテムの掛かり方を測る

YMM4 のエフェクトアイテム（`EffectItem`）が、下に重ねた絵にどう掛かるかを測る（Issue #143）
今の読み方（フレームバッファと同じ 黒を敷いて上に描く）とフィルタのクリップ（#142 下の絵に
掛けて置き換える 透明は透明のまま）が食い違うのは、下の絵が透明な所と、エフェクトが絵を
縮める・動かすとき

```
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-effectitem effectitem-build
:: YMM4 で .work\ymm4-effectitem\effectitem-probe.ymmp を開き、effectitem-probe.mp4 へ書き出す
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-effectitem effectitem-measure
```

`effectitem-build` は、周りが透明な図形（真ん中の 640x360）と画面いっぱいの絵を下に置き、
実物と同じ形（範囲は画面全体）のエフェクトアイテムで反転・前景の塗りつぶし・拡大率 50・
X 300 を掛けた枠を並べる `effectitem-measure` は同じ枠を 2 つの読み方で描き、YMM4 の
書き出しとの差（480x270 に縮めた 0〜255 の平均）を並べる

2026-09-24 に YMM4 4.56.1.1 で測った結果

| 枠 | 黒を敷く読みとの差 | 置き換える読みとの差 | YMM4 の絵 |
|---|---|---|---|
| 基準 図形 | 0.1 | 0.1 | 周りは黒 |
| 反転 図形の周りが透明 | 0.1 | 226.8 | 周りが白（255,255,255） |
| 反転 不透明度 50 | 2.0 | 114.3 | 周りが灰（129,126,130） |
| 前景を塗りつぶし（#2C7AE0・50%・通常） | 0.8 | 58.5 | 周りまで塗る（22,61,114） |
| 基準 画面いっぱいの絵 | 1.2 | 1.2 | |
| 拡大率 50 | 16.8（直した後 1.2） | 111.4 | 下の絵のまま |
| X 300 | 83.7（直した後 1.2） | 97.8 | 下の絵のまま |

YMM4 は下の絵の透明な所も黒として掛ける 今の読み方（黒を敷いて上に描く）が合うので、
フィルタのクリップへは切り替えない 実物の 30 個（トーン調整Te と時間帯調整Te 範囲は
どれも画面全体・色のエフェクトだけ）がすべてこの道を通ることを `test_real_ymm4.py` で見ている

拡大率 50 と X 300 は、どちらの読み方とも合わなかった YMM4 の書き出しは下の絵のままで、
エフェクトアイテムに積んだ拡大（`ZoomEffect`）と位置（`DrawPositionEffect`）は絵を変えない
（範囲を動かすと見ている 範囲が画面全体なら何も変わらない） 読み込みはこの 2 つを
エフェクトアイテムから外す 回転などほかの変形は測っていないので、そのまま写している

### YMM4 の書き出しを道具に任せる

上の探りの「YMM4 で開いて書き出す」所は、`tools/ymm4_export.py` に任せられる
YMM4 の画面を UI Automation で操作して、開く・〔ファイル(F)〕→〔動画出力〕・〔出力〕・
保存の名前を入れる・書き終わりを待つ・閉じる、までを行う（Issue #116）
各 `*-build` は書き出す命令も並べて出す

```
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-audio audio-build
.venv\Scripts\python.exe tools\ymm4_export.py --project .work\ymm4-audio\audio-probe.ymmp --output .work\ymm4-audio\audio-probe.mp4 --no-compressor
.venv\Scripts\python.exe tools\ymm4_compare.py --work .work\ymm4-audio audio-measure
```

**動かしている間は YMM4 の窓が前に出て、マウスとキーボードを取り合う** 本人の PC で
走らせるときは、必ず本人に断ってからにする 途中でクリックや打鍵が混ざると、別の欄へ
書いたり別の物を押したりする

- YMM4 が既に開いていれば何もせずに終了コード 1 で止まる 作業中のプロジェクトの上から
  別のプロジェクトを開かないため
- YMM4 の場所は `--ymm4` → 環境変数 `YMM4_EXE` → `.ymmp` の関連付け → よく見る置き場
  （`C:\` `D:\` 直下や `Program` の下の `YukkuriMovieMaker_v4` など）の順に探す
  名指しした場所に無ければほかを探さずに止まる 見つからなければ探した所を並べて 1 で止まる
- 書き出しは同じ置き場の一時の名前（`<出力の名前>.sashimono-<16 進 8 桁>.part.mp4`）へ行い、
  書き終えたと確かめてから出力の名前へ置き換える 途中で失敗したらその回の一時の方を消し、
  前の書き出しはそのまま残る 印は毎回変え、既にあるファイルと重ならない名前を選ぶ
  元からあるファイルは道具が作った物か分からないので、始めに何かを消すことはしない
  拡張子を mp4 のままにするのは、保存の窓の種類（mp4）と食い違わせないため
  PowerShell ごと止めたときなどは一時のファイルが残ることがある `.sashimono-` と 8 桁の
  印が入り `.part.mp4` で終わる名前がそれなので、書き終えていない物として消してよい
- 書き終えたのに出力の名前へ置き換えられなかったとき（出力の動画をプレーヤーが開いている
  など）は、書き上がった物を `<出力の名前>.sashimono-<16 進 8 桁>.done.mp4` へ名前を変えて
  残し、場所を知らせる `.done.mp4` は書き上がった物なので、出力の名前へ手で置き換える
  名前で分けたのは、道具の出力を見返さなくても、あとで見つけた人が見分けられるようにするため
- 出力の名前が既にあるフォルダ（名前が `.mp4` で終わる）なら、YMM4 を起こす前に止まる
- 操作して閉じるのは、道具が起動した process の窓だけ 動かしている間に本人が別の YMM4 を
  開いても触らない 起動した process が主の窓を出さずに終わったら、推測でほかの窓を触らずに止まる
- `--no-compressor` は〔音量調整 / 音割れ対策（コンプレッサー）〕を「音量調整しない」
  「圧縮しない」にしてから書き出す 既定の「自動」「最大音量を0dB以下にする」のままだと
  音量の比が潰れるので、**音の探りでは必ず付ける** 終わったら成功でも失敗でも元の値へ
  戻し、書き出しの窓を開き直して戻ったことを確かめる 戻せなかったら `!!!` で囲んで知らせ、
  終了コード 2 で終わる そのときは書き出しの窓で手で戻す
- 書き出しの解像度・fps・範囲は YMM4 の書き出しの窓の今の設定のまま この道具は変えない
  絵の探り（1920x1080・30fps・頭から終わりまで）で違う設定になっていたら、先に手で直す
- 書き終わりは、進み具合の窓が消えたあと、出力の大きさが 5 秒止まり、YMM4 がファイルを
  手放したことで決める 進み具合の窓が消えても書き出しが続いていたことがあった
- 書き終わりのあとに書き出しのコマ数を数え、プロジェクトの長さと比べる（Issue #210）
  YMM4 が途中で書くのを止めても、大きさが止まって手放されるので、上の決め方だけでは
  成功と言っていた 長さは選んでいるタイムラインの最後のアイテムの終わり（`Frame + Length`
  の最大）で、タイムラインの `Length` ではない 手元の実物の書き出し 20 本はどれもアイテムの
  終わりちょうどのコマ数で、`Length` より 6〜30 少なかった 書き出しの fps が違えば時間で揃え、
  要るコマ数は切り上げる 数えるのは復号できたコマで、目次（moov）のコマ数は信じない
  足りなければ `!!!` で囲んで、何コマ書けたか・プロジェクトの何フレーム目（何分何秒）で
  止まったかを出し、終了コード 1 で終わる 開けない動画も同じく失敗にする 途中までの動画と
  開けない動画は
  `<出力の名前>.sashimono-<16 進 8 桁>.short.mp4` へ退ける 出力の名前のまま残すと measure が
  途中で切れた物を測るため 前の書き出しは PowerShell が置き換えた時点で無くなっている
  長さを読めないプロジェクト（アイテムが無いなど）は、YMM4 を起こす前に止まる
- `--timeout`（既定 1800 秒）で書き出しを待つ長さを変えられる

画面の操作は `tools/ymm4_export.ps1`（Windows PowerShell 5.1）が受け持つ UI Automation を
.NET からそのまま呼べるためで、Python で書くと `comtypes` などの依存が増える
このファイルは **BOM 付きの UTF-8** で置く BOM が無いと 5.1 は Shift_JIS として読み、
〔ファイル(F)〕も「名前を付けて保存」も見つからなくなる（試験で見ている） 手で直すときは
型の名前を Add-Type より前に書かないこと、変数名が大文字小文字を区別しないことにも気を付ける

### AviUtl2 の書き出しを道具に任せる

`tools/aviutl_compare.py` の「AviUtl2 で開いて書き出す」所は、`tools/aviutl2_export.py` に
任せられる（Issue #108） AviUtl2 を起動してプロジェクトを開き、〔ファイル〕→〔ファイル出力〕→
〔連番ファイル出力〕で**連番の PNG** を書き出し、閉じるまでを行う `compare` は作業フォルダの
`aviutl` フォルダに PNG があればそれを読む（無ければ今までどおり `aviutl.mp4`）

```
.venv\Scripts\python.exe tools\aviutl_tag_probes.py --work .work\composite-font
.venv\Scripts\python.exe tools\aviutl2_export.py --project .work\composite-font\compare.aup2 --output .work\composite-font\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
.venv\Scripts\python.exe tools\aviutl_compare.py --work .work\composite-font compare
```

**動かしている間は AviUtl2 の窓が前に出る** 本人の PC で走らせるときは、必ず本人に断ってからにする

- PNG にしたのは、動画を通すと鮮やかな色が痩せ、字の端がにじむため 基準線や行の高さの
  1 画素の違いを測れる 書き出しの設定（PNG の透明色・JPEG の品質）は変えない
  透明色ありで書き出した PNG は、比べるときに黒の上へ重ねる
- AviUtl2 のメニューは Win32 の普通のメニューで、UI Automation には出てこない
  メニューの名前をたどって番号を引き、主の窓へ `WM_COMMAND` を送る 番号はプラグインの
  並びで変わるので決め打ちしない 保存の窓は古い形で、名前の欄（1148）へ `WM_SETTEXT` で
  書いて読み返し、〔保存〕を押す 押すのは `PostMessage` 書き出しは押下の中で進むので、
  `SendMessage` だと書き終えるまで返らない
- AviUtl2 か YMM4 が開いていれば何もせずに 1 で止まる 場所は `--aviutl2` → 環境変数
  `AVIUTL2_EXE` → `.aup2` の関連付けの順 当て推量では探さない
- 書き出しは出力の隣の一時のフォルダ（`<出力>.sashimono-<16 進 8 桁>.part`）へ行い、
  プロジェクトの最後のオブジェクトの終わりまでの枚数が揃い、最後の 1 枚が手放されてから
  出力の名前へ変える 出力が空でないフォルダなら書き出す前に断る 失敗したら一時の方を消す
  PowerShell が書き終えたと言っても、入口が一時のフォルダの PNG を数え直し、枚数が違えば
  `書き出しが途中で止まりました <書けた数> / <見込み> 枚` と出して 1 で終わる（Issue #210）
- **AviUtl2 は閉じるときに設定を書き直す**（`aviutl2.ini` の保存の窓の置き場、`history.ini`
  の開いた履歴、`explorer.ini`） 起動する前に中身の控えを取り、閉じたあとに元の中身へ
  戻して読み返す 戻せなかったら `!!!` で知らせて 2 で終わる AviUtl2 が閉じなかったときも
  戻さずに 2 で終わる（開いたまま戻すと、閉じるときにまた書き直される） 置き場は本体の
  隣に `data` があればそこ、無ければ `%PROGRAMDATA%\aviutl2`
- 閉じるときに AviUtl2 が自分で足す自動控え（`Backup\AutoBackup_*.aup2`）は、本人の控えと
  同じ置き場なので消さない 増えた物の名前を出す
- 画面の操作は `tools/aviutl2_export.ps1` が受け持つ YMM4 の物と同じく **BOM 付きの UTF-8**
- 書き出しが 5 分に満たなければ、AviUtl2 の自動控えは増えも減りもしなかった（2026-09-25 3 回）

### AviUtl2 のプロジェクト（.aup2）を AviUtl2 に作らせて数える（#460）

`.aup2` の読み込みは `compat/aviutl/aup2.py` 配布されている `.aup2` は手に入りにくいので、
`tools/aup2_probes.py` で **AviUtl2 自身に書かせた物**を読ませて数える

```
.venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 menus --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
.venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 build --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
.venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 save --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
.venv\Scripts\python.exe tools\aup2_probes.py --work .work\aup2 count
```

**動かしている間は AviUtl2 の窓が前に出る** 本人に断ってから走らせる 設定のファイルは
`aviutl2_export.py` と同じく控えを取って戻す 画面の操作は `tools/aviutl2_project.ps1`（BOM 付きの UTF-8）

- `menus` は〔編集〕の〔現在のフレームにメディアオブジェクトを追加〕〔現在のフレームにフィルタオブジェクトを追加〕
  〔オブジェクトにフィルタ効果を追加〕を `WM_COMMAND` で開かせ、出た右クリックの形のメニュー（`#32768`）から
  `MN_GETHMENU` で一覧を読む フィルタ効果の一覧は選んでいる物（`focus=1`）で変わるので、図形・音声ファイル・
  カメラ制御を選んで 3 回読む
- 本体の物かは、`aviutl2.exe` の中の UTF-16 の文字列（偶数と奇数の両方の番地から読む）と、本体の隣の
  `script.*2` の `@名前` にあるかで決める 利用者が足したスクリプト・エイリアス・プラグインの物は外す
- 項目は名前だけを書く AviUtl2 は保存するときに既定の値で埋め、知らない名前のオブジェクトは捨てた
- 本体の物を写した作業用の AviUtl2（隣に空の `data`）ではメニューが出なかった 本人の AviUtl2 で読む

2026-12-06 に AviUtl2 v2.1.6a で確かめた形

| 見たこと | 決まり |
|---|---|
| オブジェクトの持ち主のシーンは見出しの `scene=N` `[scene.1]` の後ろに書いただけの物はルートへ置かれた | `scene=` で分ける 書いていなければルート |
| レイヤーは 0 始まり `[layer.N]` の N は通し番号で、どのレイヤーかは `layer=` | 1 始まりへ揃える 非表示（`hide=1`）は作ったトラックをミュート |
| `%AppInstall%`（本体のフォルダ）・`%AppData%`（設定の置き場）・その下の `Default` `Preset` `Alias` `Font` `Transition` `Figure` `Plugin` `Script` `Language` `Log` `Backup` の 13 個が解かれ、保存では丸ごとの道に書き直された 大文字小文字を区別し、知らない名前は残った | 値の頭の変数を同じに解く 本体の場所が分からない `%AppInstall%` は残して数える |
| 動画ファイル の置き方は `映像再生`（標準描画 の項目に `音量` `左右`） `音声付き=1` で動画の音も鳴る | 絵の配置と音量を両方読む 音声付きは素材を置いたときと同じく絵と音に分ける |
| 組み込みのシーンチェンジは `シーンチェンジ` の `種類=クロスフェード`、本体のスクリプトの物は `発光(シーンチェンジ)` のように中身の名前そのもの | どちらも場面切り替えへ |
| 標準描画 は中身のすぐ後ろ（`[N.1]`）に書かれ、フィルタはその後ろ | 置き方の欄はどこにあっても配置として読む |

本体の物 156 個（中身 33・フィルタ効果 97・ほかと重ならないフィルタオブジェクト 11・移動方法 13・シーンの見本 2）を
置いた `.aup2` を AviUtl2 は 1 つも捨てずに保存した 読ませると写せない所は 93 種 106 回
多いのは カメラ制御 9（3D のカメラは写し先が無い）・補間移動 3・シーンの中身 2 で、残りはどれも 1 回
本人の `.aup2` 22 本（648 個）では 49 種 359 回が 41 種 62 回になった（映像再生 104・音声付き 104・
色補間 42・変形方法 15・閃光 の合成モード 9 を埋めた）

### 拡大率とクリッピングを AviUtl2 で測る

`tools/aviutl_scale_probes.py` は白い四角と単色の画像に、描画設定の拡大率・縦横比、`拡大率` と
`リサイズ` の X Y、`クリッピング`（中心の位置を変更 も）を掛けた見本を並べ、`measure` で AviUtl2 の
書き出しと Sashimono の白の外形を並べて出す（Issue #167） 測った数は
`tests/compat/test_aviutl_measured.py` が持つ

```
.venv\Scripts\python.exe tools\aviutl_scale_probes.py --work .work\aviutl-scale build
.venv\Scripts\python.exe tools\aviutl2_export.py --project .work\aviutl-scale\compare.aup2 --output .work\aviutl-scale\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
.venv\Scripts\python.exe tools\aviutl_scale_probes.py --work .work\aviutl-scale measure
```

- 拡大率は横と縦に 1 回ずつ掛かる 変形の `scale_y` は `scale` に重ねて掛かる縦の比なので、
  拡大率を両方へ入れていた読み込みは縦にだけ 2 回掛けていた（200 の 200x200 が 400x800）
- 縦横比は正で横を、負で縦を縮める（50 で 100x200、-50 で 200x100）
- `拡大率` と `リサイズ` の X Y は軸ごとの拡大率（拡大率 150・X 200・Y 50 で 600x150） Z は板の
  絵に効かないので 100 のままなら読んだことにする
- `クリッピング` は絵の置かれた範囲の端から数える（#174 の直しが AviUtl2 でも合った） 中心の
  位置を変更 は残りの真ん中を元の中心へ戻す（右 − 左 の半分だけ右、下 − 上 の半分だけ下）
- 16 本すべてが外形の端 1 画素以内で合った `aviutl_compare.py` の `compare` と `preview` も
  素材を登録してから置くようにした 画像の見本がこれまで真っ黒で比べられていた

### フィルタと中身を AviUtl2 で測る（#184・#188・#192・#195）

`tools/aviutl_filter_probes.py` は白い四角・3 色の升・黒地に白い点・Arial の H にフィルタを掛けた見本と、
2 つのレイヤーを使う中身の見本を並べ、`measure` で AviUtl2 の書き出しと Sashimono の絵の外形と升の色を並べる
測った数は `tests/compat/test_measured_filters.py` が持つ

```
.venv\Scripts\python.exe tools\aviutl_filter_probes.py --work .work\aviutl-filters build
.venv\Scripts\python.exe tools\aviutl2_export.py --project .work\aviutl-filters\compare.aup2 --output .work\aviutl-filters\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
.venv\Scripts\python.exe tools\aviutl_filter_probes.py --work .work\aviutl-filters measure
```

2026-09-25 に AviUtl2 v2.1.6a で測った結果

| 見たこと | 決まり |
|---|---|
| 縁取り文字の H（Arial 100）が片側 8（50 で 4、200 で 16）、細 4、太 12、角 4 | `compat/decoration.py` の表をこの数にした（前は 5・3・9・3） 影は右と下へ 5、薄は同じずれで濃さが半分 |
| 設定欄の `文字装飾=縁取り文字（太）`（全角の括弧）は標準文字のまま描かれ、`縁取り文字(太)`（半角）で縁が付いた | 読み込みは両方を同じ名前として読む 配布エイリアスの 8 本は全角で書いてあり、AviUtl2 では縁が付かないはず（試していない） 利用者の判断（#210 の 7）で、配布物の作者の意図に合わせて全角も装飾として読む 配布エイリアスの見た目は AviUtl2 の書き出しと違う |
| `H<th2>H<th>H` の真ん中の字が高さ 114 の枠の上下で切れた | 伸ばした字は文字の枠で切る |
| 斜めクリッピングの角度 0 で下が消え、30・-30・90 は線の向きどおり | 前からの写し方で合っていた |
| 斜めクリッピングの幅 100 で線を真ん中にした 98 の帯だけが残り、-100 で帯だけが消えた | 幅を写す（`crop_slant` の `width`） |
| 色調補正はどれも 100 で元のまま（色相だけ 0） 明るさ 150 で +127、コントラスト 150 で 0.5 を支点に 1.5 倍、輝度 150 で Y を 1.5 倍して増えた分を 3 色へ足す、彩度 50 で Y を支点に色差を半分、色相 90 で YCbCr の色差を 90 度回す | 新しい `color_correct` へ写す エイリアスもスクリプト（`obj.effect`）も同じ 前は値のまま Sashimono の色調補正へ入れて、元のままの 100 が明るさ +100% になっていた AviUtl1 の `ｺﾝﾄﾗｽﾄ`（半角）も読む |
| レンズブラー（範囲 20）の光の強さで黒地の白い点のぼけの明るさが 0 で 33、10 で 64、25 で 123、50 で 178、100 で 190 | 明るい所を強めてからぼかすような効き方で、式は決められなかった 写さずに数えて残す 光の強さ 0 でもこちらのぼけは 2 倍ほど明るく、輪の強さ（YMM4 の読みで 2）を掛けているのが一因 |
| ぼかし（範囲 30）のサイズ固定で、白い四角 300 の端が薄れず 300 のまま | 絵の範囲の外を読まずに端の画素を読み直す（`blur` の `fixed_size`） レンズブラーのサイズ固定も同じ絵だったが、まだ写していない |
| 縁取り（サイズ 10）のぼかし 5 で外の端の画素が 46、20 で 3・40・156 と 3 画素かけて落ちた | ぼかしは太さに対する割合で、外の端を動かさずに内側へなだらかにする |
| フレームバッファ（拡大率 50）は下の白い四角の上に半分の写しを重ね、フレームバッファをクリア で元の四角が消えた | `framebuffer` へ写す クリアは写せないので数える |
| 直前オブジェクトは下のオブジェクトの絵（フィルタを掛けた後）を自分の位置に置いた | 名前は `直前オブジェクト` 新しい生成オブジェクト `previous_object` へ写す 下のクリップから描画の欄（反転・配置）と不透明度・合成方法を外して描き、自分の欄で置く 下の不透明度 50 では写しは不透明のまま、下の加算も写らない（どちらも測った） |

`直前オブジェクト` と `時間制御(オブジェクト)` は AviUtl2 本体に入っている名前 `直前のオブジェクト` と
`時間制御` は一覧の呼び名で、どちらも未対応の中身として数える

#### 3 回目（#188 #195 #210 2026-09-25 `aviutl_filter_probes.py --third`）

| 見たこと | 決まり |
|---|---|
| レンズブラー（範囲 10・サイズ固定）で 7 段の一様な灰の升（0〜255）の真ん中は、光の強さ 0・25・50・100 のどれでも元のまま | 一様な所は変えない |
| 黒地にひとつの白い点（半径 6）を範囲 20 でぼかすと、真ん中の明るさが光の強さ 25 で 131、50 で 183、100 で 194 画面の明るさの合計は 771・1275・1402（点そのものは 113） | 明るい所ほど強めてぼかす 式は突き止めていない（写さずに数える） 光の強さ 0 の見本は、置き方の誤りで別の絵と重なって読めなかった |
| レンズブラーのサイズ固定（#209 で測った） | 範囲の外を読まない（`lens_blur` の `fixed_size`） |
| AviUtl2 が保存し直した見本では、シーンの中身の項目は `再生位置` `再生速度` `シーン` `ループ再生` | 時間制御(オブジェクト) の項目は `位置` `繰り返し` `コマ落ち` `対象レイヤー数`（本体の説明の表 `Default.aul2` と同じ） |
| シーン 1 のつもりで書いたオブジェクトはルートのシーンに置かれた | シーンの節の書き方が違った シーンの読み方はまだ測れていない |
| 時間制御(オブジェクト) の `位置=0.500` の所で AviUtl2 が落ちた（例外の自動控えが残った） | 時間制御はまだ測れていない |
| 直前オブジェクト 下の不透明度 50 | 写しは不透明のまま（#219 の決めた点 1 のとおり） |
| 直前オブジェクト 間に空いたレイヤー | 空いたレイヤーを飛ばして下を写す（決めた点 2 のとおり） |
| 直前オブジェクト 下がフレームバッファ（拡大率 50・Y -250） | 写し取ったときの絵（下の四角）を元の大きさで自分の位置に出す フレームバッファが置いた縮めた写しは入らない |
| フレームバッファを縮めて上へ重ねても、写しの何も無い所が下の四角を隠さない | AviUtl2 のフレームバッファは何も無い所を透明のまま写す（YMM4 は黒） |
| 直前オブジェクト 下にモーションブラーの残像 | 写しにも同じ尾が付く |
| 直前オブジェクト 下が加算・下が上のオブジェクトでクリッピング | 見本の作りでは見分けられなかった（黒の上の加算、クリッピングの相手が重ならない） 4 回目で測り直した |

#### 4 回目（#195 #210 2026-09-25 `aviutl_filter_probes.py --fourth`）

名前の頭で 3 つに分けて書き出した（`--only lb,po` `--only sc` `--only tc`）
時間制御の見本は AviUtl2 を落とすので、今は `--crashing` を付けたときだけ並べる（#225）

| 見たこと | 決まり |
|---|---|
| 灰 128 の下地の上で灰 100 の四角を加算にすると 228 その直前オブジェクトの写しは 100 | 写しは下の合成方法を外す（前からの描き方で合っていた） |
| 小さな青い四角（60）で白い四角（200）を上のオブジェクトでクリッピングすると 60 の白 その写しは 200 の白 | 写しは切る前の絵 切り抜いた相手（青）はどちらにも出ない 前からの描き方で合っていた |
| レンズブラーの範囲 20 で黒地の白い点（半径 6）が、±25 まで広がり、真ん中 ±14 が平らになった | ぼけの形は半径が範囲の平らな円 |
| 真ん中の明るさが光の強さ 0・10・25・50・75・100 で 37・71・131・183・194・194 画面の明るさの合計は 182・369・771・1276・1403・1403（点そのものは 113） | 光の強さは 60 で頭打ち（3 回目に AviUtl2 が保存し直した見本でも 100 が 60.0 になっていた） |
| 明るさ 128 の点は光の強さ 0・50・100 で 15・60・68（合計 72・343・409） 範囲 10 と 40（光の強さ 50）で白い点の真ん中は 225 と 142 | 光の強さ 0 でも点の明るさを 1.3〜1.6 倍に数えてからぼかすような効き方 光の強さを上げると明るい点ほど強め、端が持ち上がる 平均の重みと冪の組み合わせを当てはめても白と灰を 1 つの式で表せず、式は決められなかった 写さずに数える（こちらは光の強さ 0 で 65、灰で 27） |
| シーン 1 の節の並びの番号（`display.order`）を 1 にしても、中身はルートのシーンの頭に置かれ、シーンの見本はどれも何も写らなかった | 3 回目と続けて 2 回うまくいかなかったのでやめた シーンの中身の節の書き方がまだ分からない |
| 時間制御(オブジェクト) を AviUtl2 が保存し直した形の 位置（`0.000,2.000,直線移動,0` と `0.000,1.000,再生範囲,0`）だけで並べても、開いて主の窓を出す前に落ちた（例外の自動控えと `recover.aup2` が残った） | 3 回目の 位置=0.500 のせいではなかった 続けて 2 回落ちたのでやめた |

#### 5 回目（#460 2026-12-06 `aviutl_filter_probes.py --fifth`）

全部入りの .aup2（`tools/aup2_probes.py`）で残った、写したフィルタの項目と移動方法を測った
項目はどれも AviUtl2 が名前だけの効果を保存したときに埋める既定の値で、既定のまま Sashimono と絵が合うかと、
値を変えたときに AviUtl2 で何が変わるかを並べる 移動方法は 1 フレームずつ外形の真ん中を読む（`trace`）
`measure` は見本ごとに縮めずに平均した差（`diff`）も出す

```
.venv\Scripts\python.exe tools\aviutl_filter_probes.py --work .work\aviutl-fifth build --fifth
.venv\Scripts\python.exe tools\aviutl2_export.py --project .work\aviutl-fifth\compare.aup2 --output .work\aviutl-fifth\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
.venv\Scripts\python.exe tools\aviutl_filter_probes.py --work .work\aviutl-fifth measure
```

| 見たこと | 決まり |
|---|---|
| 色調補正の 明るさ 180 を 飽和する 1 と 0 で、彩度 50 を 色空間 YUV と RGB で描かせると、どの組も 1 画素も違わず Sashimono とも差が 0 | 飽和する と 色空間 は読み飛ばす |
| マスク（円）の サイズ 100 で直径 98、200 で 198 の円が残った Sashimono はマスクの項目の名前（`マスクの種類`）を読まず、四角のまま描いていた | サイズ を幅と高さへ、`マスクの種類=円` を楕円へ写す 合わせた後は外形が 1 画素以内 |
| 反復移動（設定値 15）は始めと終わりの間を余弦の形で往復し、15 フレームで端へ着いた 30fps のプロジェクトでも 15 フレームだった | 設定値は片道のフレーム数 1 フレームずつ焼いて写す（0.5 画素以内） |
| 移動量指定は -300 から 1 フレームに 300 ずつ進んだ（30fps でも同じ） | 1 フレームごとに終わりの値ずつ進める |
| ランダム移動（設定値 15）は範囲の中を 15 フレームごとに選び直した点へなめらかに寄った 1 フレームの速さの中央値は 9 | 同じ間隔で選び直す点を余弦の形で結ぶ（乱数は統計で合わせる Sashimono は 8） |
| 曲線の書かれていない時間制御は直線移動と 0.5 画素以内で同じ | 縦棒の後ろ（曲線）が無ければ記録しない |
| 補間移動は値が 2 つでも直線から最大 5 画素ずれ、中間点のある物は 3 次の当てはめでも 11 画素ずれた | 近似のまま記録する |
| 回転 と (回転) の付く移動方法は、X の値が回転のように効いて画面の外まで回った | 決まりを突き止めていない 記録する |
| 色ずれ（赤緑A 角度 90）は赤と緑が左右へずれ、縁が 3 段に透けた Sashimono は赤と青を上下へずらす | 描き方が違う 記録する |
| グロー・発光・ノイズは既定のままでも AviUtl2 の絵と大きく違い（Sashimono はほとんど効かない）、カラーキーは Sashimono だけ絵を全部消し、粒子化と極座標変換も形が違った | 項目より前に効果そのものの写し方を測り直す（子の Issue） |

### AviUtl 側も同じやり方で確かめる

- `tools/aviutl_count.py` … 手元のエイリアスを全部通して、写せない所を回数つきで数える
  見に行くのは `%PROGRAMDATA%\aviutl2\Alias` と `tests/fixtures/aviutl`
  拡張子ごと（`.exa` は AviUtl1、`.object` は AviUtl2）にも分けて出す 開けても何も
  置かないファイルは「何も置かない」の列に数える（AviUtl1 の `.exa` は以前どれもここに
  落ちていたのに、読めなかった数は 0 本と出ていた） エイリアスが呼ぶスクリプトは、
  いつもの置き場に加えて探す場所の中からも探す

```
.venv\Scripts\python.exe tools\aviutl_count.py
```

トラックバーの「移動方法」の書き方は、AviUtl2 に実際に作らせたエイリアスから読んだ
作り方は `tests/fixtures/aviutl/README.md` に書いてある 要点は
**オブジェクト設定でトラックバーの名前をクリックすると移動方法の一覧が出る**こと
（値の欄ではなく名前 値の左右の `-` と `◆` は増減のボタン）

### 乱数ものは画素ではなく統計で合わせる

集中線・パーティクル・ノイズ・星空・グリッチのように**乱数を使う効果**は、
本体と 1 画素まで同じ絵には**ならない** 本体の乱数の作り方（どの種から、どの
混ぜ方で）は公開されておらず、推測で書けば必ず外れる ここは合わせにいかない

#### 何をもって「合った」と見なすか

星空（Issue #45）で取ったやり方をそのまま基準にする 実物に描かせた動画から
**数えられる量**を拾い、こちらの絵の同じ量と突き合わせる

| 見る量 | 例（星空で実際に測ったもの） |
|---|---|
| 個数 | 設定の粒の数ぶんが画面に居る（透明になった粒だけ外す） |
| 分布 | 粒が画面の全体に散る 向きや位置が片側へ偏らない |
| 速さ | 1 フレームあたりの広がりの**中央値** 速度 6 で 0.72%、12 で 1.46% |
| 明るさ | 線 1 枚ぶんの濃さ 集中線は 255 中の 67 ほどで、真っ白にはならない |
| 面積 | 画面のうち線が載っている割合 濃さ 40 で 18%、80 で約 65% |

合わせる量は**平均と散らばり**で見る 1 つ 1 つの粒や線がどこに来るかは見ない
ずれを許す幅は、実測を並べて決める（星空の速さは ±25%、集中線の面積は 1.5 倍
以上の差が付くか、という粗さで足りた）

#### 種の決め方

1. **同じフレームは何度描いても同じ絵になる** 描き直すたびに変わると、止めた
   プレビューでも絵がちらつき、書き出しとプレビューも一致しない
2. **保存して開き直しても変わらない** 種は「時刻」と「オブジェクトの持ち物」
   だけから作る 実行ごとの乱数（`random.random()` や種を与えない `default_rng`）は
   使わない
3. **版を上げても変わらない** 混ぜ方は自前で持つ `np.random` の `Generator` は
   版をまたいで同じ並びを出すと約束していない（凍結されているのは `RandomState`
   の方だけ） 集中線と星空は `engine/motion_shapes.py` の `unit_randoms` /
   `_rand`（splitmix64）を、シェーダは `PRELUDE` の `hash()` を使う
4. **引き直す区切りをはっきり決める** 毎フレーム引き直すのか、`間隔`／`切り替え`
   の回ごとなのか、1 周ごとなのかを式に書く 途中で引き直すと、流れていく粒が
   毎フレーム跳ぶ（星空は「周回が変わったときだけ置き直す」）
5. **用途ごとに列を分ける** 1 本の並びから順に取り出すと、途中で 1 つ取る・
   取らないが分かれたときに、その先の値が全部ずれる 向きと太さで別の列を使う

同じ設定のオブジェクトを 2 つ並べると、**同じ絵になる**（種が時刻だけで決まるため）
ずらしたいときは `シード` を持つ効果でその値を変える 本体の側にも種の設定が無い
効果（YMM4 の `RandomMoveEffect` などは JSON に種を持たない）は、こちらでも
足していない 足すと、読み込んだ値が本体と合っているかを確かめられなくなる

#### 比較の道具での読み方

`tools/aviutl_compare.py` / `tools/ymm4_compare.py` の `report.html` は、
**乱数ものでは画素の差が大きく出る**（集中線の 1 本 1 本が別の向きに走るので、
差の絵は全面が光る） ここは落第ではない 見るのは次の順

1. 差の絵の**形** 線の載る範囲・抜けた真ん中の大きさ・広がりの向きが合っているか
2. 2 枚の**明るさの平均**が近いか 平均が 2 倍違えば、本数か濃さの読み違い
3. 時間で変わるものは、**変わり方**が合っているか 切り替えの回数が違えば、
   `flicker`／`Span` の単位を読み違えている

画素の差の数字（`report.json` の平均差）は、乱数ものだけ別に見る 他の効果の
目安（差 8 以下）をそのまま当てると、直しようのない所で止まる

#### テストの書き方

- **決め打ちの画素で比べない** 「この座標が 255」は乱数の並びを凍らせるだけで、
  実物と合っているかを何も言わない
- 見るのは統計 `tests/engine/test_concentration.py` と
  `tests/engine/test_motion_shapes.py` の `TestStarField` が見本
  （割合・中央値・個数・相関）
- 試験の名前には**壊れ方**を書く 「同じ時刻なら同じ星」「太い線が空きへ食い込む」
  「線の並びが NumPy 由来だと版で変わる」のように、落ちたときに何が起きるかが
  分かる名前にする
- 上の 1〜3 の決まりは、決まりごとに試験を 1 本ずつ持つ 同じフレームを 2 度描いて
  一致するか、`np.random` を封じても描けるか、を直に確かめる

#### いま実物で多いのはこれ

手元の配布テンプレート 73 本（`tests/fixtures/ymm4` の 2 種類）を数えた結果

| 回数 | 種類 |
|---|---|
| 25 | `NoiseDisplacementMapEffect` |
| 17 | `NoiseBrushParameter` |
| 14 | `PerlinNoiseParameter` |
| 13 | `RandomMoveEffect` |
| 12 | `FractalNoiseParameter` |
| 9 | `RandomRotateEffect` / `RandomNoiseParameter` |
| 7 | `VoronoiNoiseParameter` |
| 6 | `StripeGlitchNoiseEffect` / `NoiseEffect` |
| 4 | `BlockNoiseParameter` |
| 3 | `RandomZoomEffect` |
| 2 | `ConcentrationLineShapeParameter` / `ParticleOutputEffect` |

**ノイズの模様が群を抜いて多い** 集中線とパーティクルは目立つ割に数は少ない
手を入れる順はこの数に従う

AviUtl2 側は、手元のエイリアス 38 本に乱数ものが **1 件も無い**
（`テキスト` 36・`標準描画` 34・`縁取り` 26・`グラデーション` 8・`テレビ字幕` 3）
AviUtl の乱数ものは、エイリアスではなくスクリプト（`obj.rand`）から来る

### DLL の中身は書き直さず、実物を呼ぶ

配布スクリプトの中には、処理を DLL（中身が DLL の ``.mod2``）へ切り出している物がある
（テレビ字幕の ``TVSubtitle.scan`` は、文字の絵から行ごとの四角を探す） DLL の中身は
公開されておらず、説明書きから書き直すと必ず外れる 実際に呼んで測ったら、1 文字ずつ
ではなく 1 行ずつの四角で、「接着間隔」は上下の行の隙間に効いていた

- **利用者の AviUtl2 に入っている DLL をそのまま呼ぶ**（``compat/aviutl/native.py``）
  呼び方は AviUtl ExEdit2 Plugin SDK の ``module2.h`` に従う（MIT ライセンス）
- DLL は Sashimono と同じ権限で動く（Lua の閉じ込めの外） 読むのはスクリプトフォルダに
  本人が置いた物だけにし、設定で切れるようにしてある
- 配布物の DLL はリポジトリに入れない 試験は、Python で作った関数を C の関数として
  渡し、DLL と同じ作法で引数を読み結果を積ませて確かめる 実物での確認は、DLL が
  入っている機械でだけ走る試験（無ければ飛ぶ）に分ける

### `obj.module` の相手は、ファイルとは限らない

**汎用プラグイン（`.aux2`）が名前を付けて登録したモジュール**がある
合成フォントの `obj.module("compositefont")` がそれで、`compositefont.mod2` という
ファイルはどこにも無い 名前でファイルを探すだけだと、永遠に見つからない

- 読む側は `compat/aviutl/plugin.py` 作法は SDK の `plugin2.h` に従う
  `InitializePlugin` → `RegisterPlugin(HOST_APP_TABLE*)` の順で呼び、プラグインが
  `register_script_module_name(表, 名前)` で登録してきた表を受け取る
  **`GetCommonPluginTable` は `InitializePlugin` より後**（実物はそうしないと初期化に失敗する）
- **読むのは、名前を出すと確かめたプラグインだけ**（`plugin.KNOWN_PROVIDERS`
  いまは `compositefont` → `comfont.aux2`） 何を登録するかは初期化するまで分からないので、
  前は `obj.module` が引かれるたびに `Plugin` フォルダの全部を初期化していた テレビ字幕
  （`TVSubtitle` は `.mod2` のファイル）を描くだけで WhisperAutoSub が Python を起動し、
  `Plugin\WhisperAutoSub\whisper_subtitle` の `whisper_subtitle.ini`・`temp\probe_env.py`・
  `whisper_debug.log` を書いていた（Issue #135） 表に無いプラグインのモジュールを使いたい人は
  `表示 → 設定…` の「AviUtl2 の汎用プラグインを全部読んで探す」で全部を読む作りへ戻せる
  （既定は切） 見つからなかった名前には、その設定で探せることを互換性レポートに残す
  表へ足すのは、実物を読んで登録を確かめた物だけ
- **Windows だけの機能**（#612） DLL は Windows 用なので、ほかの OS では読みに行かない 黙って空を返さず、
  読むはずだったプラグイン（置き場にある物と、求められた名前を出すと分かっている物）と `.mod2` の DLL を
  互換性レポートに「Windows だけの機能」として残す（`native.WINDOWS_ONLY`） 設定の DLL の 2 項目も
  「（Windows だけ）」と出して止める 分かれ道は `native.supported()` の 1 か所で、試験はここを差し替える
  AviUtl2 の場所をレジストリから探す所（`aup2._associated_exe`）と、報告の短い名前を伏せる所
  （`report_masking.short_path`）もほかの OS では要らないので Windows だけのまま（理由はそれぞれの説明）
- 試験は本人の `Plugin` フォルダを読まない `tests/conftest.py` が既定の置き場と
  プラグインへ渡す設定の置き場を一時フォルダへ向け、本物の置き場の DLL を読もうとしたら
  `pytest.fail` で落とす 実物を使う試験は `real_comfont` で `comfont.aux2` だけを
  一時フォルダへ写して読む（無ければ飛ぶ）
- `HOST_APP_TABLE` の 29 の窓口は、どれも「登録を受け取るが何もしない」で返す
  編集中のプロジェクトもメニューもこちらには無い
- `SCRIPT_MODULE_PARAM.edit` は空にしない 空のまま渡すと、編集の情報を見に来た
  モジュールが nullptr の先を読んで Sashimono ごと落ちる（合成フォントに書体名を
  渡すと `get_font` を引きに来る） 何も返さない関数を並べた `EDIT_SECTION` を渡す
  先頭の枠だけは関数ではなく `EDIT_INFO*` なので、0 で埋めた `EDIT_INFO` を指す
- 名乗る本体の版は `native.HOST_VERSION`（2010601＝v2.1.6a） 写した表の並びが
  どの版まで含むかを表す それより新しい版を `RequiredVersion` で求める DLL は、
  こちらの表の外を呼びうるので読まずに断り、理由を記録する
- 合成フォントは設定（`%PROGRAMDATA%\aviutl2\compositefont\profiles.json`）が無いと
  本文をそのまま返す 組み替えを試すときは `tools/aviutl_compare.py profile` で見本を
  作業フォルダへ書き、`preview --app-data <作業フォルダ>\appdata` で描く
  （`plugin.set_app_data_path` プラグインを読む前にだけ効く） 利用者の置き場へは
  道具から書かず、写すのは本人
- 組み替えた結果は書体を変える制御文字（`<@游明朝>ここに<@>`）で返ってくる
  読み込みで `register_font_collection` は呼ばれず、書体名を渡して `get_font` が
  空で返っても組み替えの結果は同じだった 描けるかどうかは、テキストの描き方が
  この制御文字を読むかどうかで決まる（下の「テキストの制御文字」）
- 見本の設定の書体名は、AviUtl2 の書体の一覧に出る名前（日本語の名前を持つ書体は日本語）
  で書く 英語の名前（`Yu Mincho`）で書いた見本は、AviUtl2 がどれも見つけられずに既定の
  Yu Gothic UI で描いた

### テキストの文字揃え（横書き 9 と縦書き 9）

AviUtl2 の `文字揃え` は横書きの 9 通り（`左寄せ[上]`〜`右寄せ[下]`）と縦書きの 9 通り（`縦書 上寄[右]`〜
`縦書 下寄[左]` 名前は AviUtl2 v2.1.6a の本体から読んだ）がある 2026-10-15 に 18 通りを AviUtl2 に
描かせて `tools/aviutl_compare.py` で比べた（Yu Gothic UI 80 `Hg字あ` と `長い二行目の字` の 2 行）

- 横書きは前から合っていた（差 0.13〜0.37）
- 縦書きは名前を知らずに横書きの中央揃え[下] で描いていた（差 2.69〜2.99） 名前を読み、縦書きの
  道で描くようにした（差 0.21〜0.25）
  - 上寄・中央・下寄は塊の上端・真ん中・下端を位置に合わせ、短い列も同じ向きに寄せる
  - [右]・[中]・[左] は塊の右端・真ん中・左端を位置に合わせる 列は右から左へ並ぶ
  - 字の送りも列の幅も字の大きさ（標準の組み方は行の高さ 106） 字は升目の縦の真ん中に字の輪郭の
    真ん中を合わせる（g の下がりの字も H も、升目の上からの空きが輪郭の高さで決まった）
  - 列の揃え・送り・字の置き方を変えるのは AviUtl2 の組み方だけ 標準の組み方の縦書きは前のまま
  - 字間と行間は字と字・列と列の間にだけ入る（字間 20・-10、行間 30・-10 を測った 塊の長さは
    字の数 x 大きさ + 間の数 x 字間） 字の横の位置は字間を足す前の送り幅で列の真ん中に合わせる
    （Qt の字間は 1 字ごとの送り幅に入るので引く） 差は字間 20 で 2.44 → 0.25、-10 で 2.01 → 0.26
    行間は前から合っていた（0.25 真ん中の揃えでは列の外に数えても同じ所に出るため）
  - 入れ物（文字の枠）は列の升目を並べた塊 縦書きに掛けたグラデーションの中心が塊の真ん中だった
    （下寄[左] の縦と横・上寄[右] の縦で 0.61〜0.70 → 0.07〜0.08 グラデーションは横書きと同じく
    テキストの塗りへ写す）
  - 太字は前から合っていた（Yu Gothic UI の太字の書体で、字の外形の差は 1〜2 画素 差 0.30 太字で
    ない縦書きは 0.25）
- 知らない名前（`左揃え[上]` のような書き間違い）は中央揃え[下] で読み、未対応として数える
  AviUtl2 は同じ名前で左上を基準にしたので、読み方が違う（実物には無い）
- AviUtl1 の番号（`align` 9〜17 が縦書き）は手元で描けないので測っていない

### テキストの制御文字

AviUtl2 の組み方のテキスト（`layout` が `aviutl`）は、本文の `<@書体>` `<#色>` `<s大きさ>`
を読む（`compat/aviutl/text_tags.py` と `engine/sources.py` の `_aviutl_lines`）
YMM4 や Sashimono の文字は読まない 本文に `<@` と書いた人の字を消さないため
決まりは 2026-09-24 に AviUtl2 v2.1.6a に見本（`tools/aviutl_tag_probes.py`）を描かせて測った

| 見たこと | 決まり |
|---|---|
| `<@Meiryo>` `<@MS Gothic>` `<@Yu Mincho>` も設定欄の `フォント=Meiryo` も Yu Gothic UI で描かれた | 日本語の名前を持つ書体は日本語の名前（`メイリオ`）でしか見つからない 見つからなければ既定の Yu Gothic UI（設定欄の書体ではない） |
| 書体・大きさが混ざった行の字の下端がそろう | 1 本のベースラインに乗る |
| Arial・メイリオ・ＭＳ ゴシック・游明朝の行が上 99・下 61 の 160 | 行の高さとベースラインは、その行で**行送りのいちばん大きい書体 1 つ**で決まる（上の高さの最大と下の深さの最大を足すのではない） 行送りは #64 と同じ（上 + 下 + 行間の余白） |
| 行ごとに書体を変えた 3 行が 150 + 115 + 100 | 行の高さは行ごと |
| `H\n<s200>\nH` の真ん中の行が大きさ 200 の高さ | 文字の無い行は、その行の終わりの書体と大きさの行送り |
| `<@メイリオ>H\nHH<@>` の 2 行目もメイリオ | 切り替えは改行をまたいで続く |
| 入れ子の後の `<@>` で設定欄の書体へ | `<@>` は 1 つ前ではなく設定欄の書体へ戻る |
| `H<s50>H<s>H<s*2>H<s+20>H` の大きさが 100・50・100・200・220 | `+` `-` `*` はその時点の大きさに効く `<s>` は大きさと `<s>` で指定した書体を戻す |
| `<#ff0000>` は字だけ赤、`<#00ff00,0000ff>` は縁も青、`<#red>` は ff0000 | 2 つ目は影・縁色 色の名前は既定のプリセット色（`default.palette` の名前の付いた 8 色） |

比べた結果（`report.json` の見本ごとの差の平均 24 本） 読む前 8.32 → 読んだ後 0.10
字の外形は、縁取りの見本（前からの縁の差で 2 画素）と読んでいない文字装飾の見本を除いて 1 画素以内

2026-09-25 に残りを測って足した（#134 見本 `tag24`〜`tag52` `--only` で足した見本だけを並べられる）

| 見たこと | 決まり |
|---|---|
| `H<@メイリオ>H<s50>H<s>H` と `<s50,ＭＳ ゴシック>` の 4 文字目がメイリオ | `<s>` は `<s>` の前の書体へ戻る（`<@書体>` の後なら設定欄ではなくその書体） |
| `H<s50,ＭＳ ゴシック>H<@>H` の 3 文字目が Arial の 50 | `<@>` は `<s>` で指定した書体も戻すが、大きさは残す |
| `<@Arial,1>`〜`<@Arial,6>` が影・薄い影・縁・細い縁・太い縁・角の縁 `<@,3>` は何も変えない | 番号は `aviutl2.txt` の文字装飾 書体名が空なら丸ごと効かない 縁と影は影・縁色 |
| `<@+B>` で太字、`<@-B>` で戻る、`<@+I>` で斜体、`<@>` で素の字 `<s,,B>` も同じ | スタイルは B と I を読む 取り消し線（S）は読まずに数える |
| `<s,,,0>` `4` `8` `20` で縁取り文字の H が 57・61・65・76 | 縁の太さの数は両側の合計（片側に半分） 設定欄に縁が無い字には付けない（測っていない） |
| 字間 20 の上の `<gw40>` で字の間が 40、行間 20 の上の `<gh40>` で行の間が 40 | 設定欄に足さず置き換える 字間はその字の前、行間はその行の終わりの値で次の行との間 |
| `<tw0.5>` `<th0.5>` `<tr45>` の字が送り幅を変えずに枠の真ん中で縮み、時計回りに回る | 字の枠（送り幅 x 行の高さ）の真ん中を中心に 1 文字ずつ変形する `<tr+15>` は今の角度に足す |
| `H<//コメント//>H</>H` が H 3 つ | コメントと区切りは字を出さない |

比べた結果（読まない物を除く見本 字の外形） 1〜2 画素以内 縁取り文字の縁は前からの表
（`compat/decoration.py`）が AviUtl2 より片側 2〜3 画素細かった 表は #184 で測り直した（下の
「フィルタと中身を AviUtl2 で測る」）

まだ読まない物（文字のまま残す 黙って捨てると描けていないことに気付けない 実物の配布物 326 本には
1 度も出てこなかった）

- `<r>` `<w>` `<c>` 時間で出る字が変わる（見本 `tag39`〜`tag41` 見本の長さの中で `<r5>` の後は
  1 文字だけ、`<w1>` の後と `<c>` の前は出なかった）
- `<p>` 座標 相対は字をずらした分だけ行の幅と高さを広げ、`<p>` で戻した後は広げない 絶対は
  組み方の枠まで変わる（見本 `tag34` `tag35` `tag52`）
- ふりがな `<!>`、絵文字 `<&>`、プリセット `<$>`、本人が書き換えたプリセット色
- 大きさを変えた字の縁取りの太さ（今は設定欄の大きさで決まる）

縦に伸ばしたり回したりした字は、文字の枠（テキストの入れ物）で切る（#184 AviUtl2 は `H<th2>H<th>H` の
真ん中の字を高さ 114 の枠の上下で切った）

### シーンチェンジは場面切り替えとして描く

AviUtl のシーンチェンジ（`.exa` の `[v.0]` `_name=シーンチェンジ`）は、YMM4 のために作った
場面切り替え（生成オブジェクト `transition`）として置く（#196） 前の場面と後の場面の取り方
（頭より前に始まったクリップを切れ目の手前で止めた物と、今の時刻の下の絵）も YMM4 と同じ

- スクリプトの物（`name=ディザワイプ(時計)@ディザσ`）は、`.scn` のスクリプトを場面切り替えの
  効果の列に積む 描く側は種類の拡張子（`.scn` `.scn2`）で見分け、前の場面へ掛ける効果とは
  別に走らせる（`engine/render/renderer.py` の `_draw_scene_change`）
- **前の場面をオブジェクト、後の場面をフレームバッファ**に入れて走らせ、フレームバッファ
  （後の場面）の上へスクリプトの描画を重ねる 進み具合（0〜1）は `obj.getvalue("scenechange")`
  向きは配布物 4 本の書かれ方から読んだ どれも 0 でオブジェクトをそのまま描き、1 へ向けて
  オブジェクトを削ってフレームバッファを見せる
- `調整` はスクリプトの `track0` として読む（配布物 4 本とも `track0` の行が無く、`調整` と
  `track1` だけがある） `反転` は意味を確かめていないので数える
- 走らないスクリプトは真ん中で入れ替えるだけにして（素通し）、
  「シーンチェンジのスクリプトが走らない（素通し）: 名前」と数える
  **ffi は許さない**（2026-09-25 利用者の決定 配布スクリプトから任意のメモリや DLL に
  触れられるため） 実物の sigma のディザ 4 本はどれも `sigma_dither` を通して ffi を使うので、
  ここへ来る（ディザフェードアウトイン は ffi を使わない真ん中の 1 枚と頭の 1 枚だけ走る）
- 組み込みは名前で写せる物だけ（`クロスフェード` → `fade`） 名前の無い物は `type` の番号で
  数える 番号と種類の対応、AviUtl2 の書き方は実物が無く確かめていない

どれも実物の AviUtl で並べて測ってはいない 測るときは、前後の場面の取り方・進み具合の
数え方（こちらは範囲の頭から `経過 / 長さ` 最後のフレームでも 1 にならない）・
場面に黒を敷くことを見る

---

## 6. Git の使い方

### ブランチ

| | |
|---|---|
| `main` | 常に `tools/verify.py` が通る状態を保つ |
| `phase/*` | フェーズ単位の作業 例 `phase/p7-proxy` |
| `fix/*` | 不具合の修正 |

`main` へ直接 push しない

### PR はフェーズ単位

1 フェーズ = 1 PR 細かく切りすぎると全体像が見えず、大きすぎるとレビューが
成立しない **フェーズの完了条件を満たしたら PR を出す**

PR には必ず含める:

- 何をしたか、**なぜその作りにしたか**
- `tools/verify.py` の結果（テスト件数）
- 途中で見つけた不具合と、その直し方
- 実物で確かめた場合はその結果（「配布物 36 本すべて通した」など）

### 懸念点は同じブランチで直す

作業中やレビューで出た懸念点は、別の Issue や PR に分けず、**できるだけ今のブランチで直す**
（利用者の決定） PR を分けるとレビューの回数が増え、同じ所を何度も見直すことになる
切り出すのは、今のブランチで直せない物だけ

- 実物のアプリ（AviUtl・YMM4・配る本体）の起動や、利用者の判断が要る物
- 外のライブラリの中（こちらのファイルからは包めない物）

切り出したときは、直せなかった理由を Issue に書き、PR の本文からも示す
レビューの道具（`.coderabbit.yaml`・`AGENTS.md` の「Review guidelines」）にも、別の PR に分けるよう
勧めず、この PR の中で直す前提で指摘するよう頼んである

### AI のレビューを受ける

レビュー役は 4 つ どれも無料枠（Copilot は Pro の月の回数）で動かしているので、
回数が切れる役が必ず出る **PR を出したら Codex 以外の全員に頼み、指摘を突き合わせる** 枠が
切れた役は飛ばしてよい Codex は使う量を抑えるため、最後に 1 回だけ頼む
（下の「Codex のレビューは最後に 1 回」）

| レビュー役 | 頼み方 | 設定 |
|---|---|---|
| [CodeRabbit](https://coderabbit.ai/) | PR で `@coderabbitai review`（公開リポジトリでは自動で走らない） | `.coderabbit.yaml` |
| GitHub Copilot | `gh pr edit <番号> --add-reviewer @copilot`（自動にはしない 月の回数を守るため） | なし |
| Sourcery | `@sourcery-ai review` | Web の画面（Review Settings） 言語は日本語、`tests/fixtures/**` を外す |
| Codex | `@codex review`（CodeRabbit の承認の後に 1 回） | `AGENTS.md` の「Review guidelines」 |

#### 承認（Approved）の出し方

CodeRabbit と Sourcery は承認を出す 指摘が残っている間は「変更を求める」状態で、
全部片付くと承認に変わるので、**PR の一覧を見るだけで手が要るかどうかが分かる**

- CodeRabbit … `.coderabbit.yaml` の `reviews.request_changes_workflow: true`
  承認へ変わるのは「指摘が全部解決」「最新のコミットまで見た」とき
  **こちらの CI の結果は見ていない** CI が赤でも承認は出るので、承認を CI の代わりにしない
- Sourcery … Web の画面（Review Settings）の `Let Sourcery approve pull requests`
- Copilot の承認は**有効にしない** 既定のまま（指摘だけ） 承認 1 つで必須承認を
  満たせてしまい、門として弱くなるため
- Codex は指摘のコメントを書くだけで、承認を門には使わない

**承認はマージの門ではない**（`main` の必須承認は 0 のまま）
門は CI 2 本（Windows の `verify (3.12)`・`verify (3.14)`）と会話の解決
Linux の `verify-ubuntu (…)` は必須にしていないが、PR に付いた検査として通してからマージする（下の「マージの前に確かめること」）

ただし **CodeRabbit の「変更を求める」は、必須承認が 0 でもマージを止める**
（PR #18 で確かめた `reviewDecision` が `CHANGES_REQUESTED` になり `BLOCKED` に変わる）
止まったときの外し方は 2 つ

1. 指摘を直すか返事をしてスレッドを解決し、`@coderabbitai review` で見直してもらう
   （これが普通の道 承認へ変わる 見るのは前回のレビューからの差分なので、
   PR 全体を見直してほしいときは `@coderabbitai full review`）
2. CodeRabbit の枠が切れて見直しが返ってこないときは、**管理者が GitHub の画面で
   その レビューを Dismiss する**（`main` の保護は管理者に強制していないので外せる）

`@coderabbitai approve` と `@coderabbitai resolve` は**使わない** 指摘を見ないまま
承認や解決ができてしまい、承認の表示と実際に見た範囲が食い違う

約束（コメントの書き方・コア層の依存・テストの書き方）は、どの役にも同じものを渡す
`.coderabbit.yaml` を直したら、`AGENTS.md` の「Review guidelines」もそろえる

#### Codex のレビューは最後に 1 回

Codex（ChatGPT の `chatgpt-codex-connector`）は PR に `@codex review` と書くと見る
指示は `AGENTS.md` の「Review guidelines」の節から読む（日本語で書く・重さ P0〜P2 を付ける・
重い問題を中心に見る・書き方や言い回しは CodeRabbit に任せる） Codex は `AGENTS.md` を
32KiB までしか読まないので、この節は短く保つ

使う量を抑えるため、頼む回数を決めてある

1. CodeRabbit の指摘を直し、承認を取る
2. 最後に `@codex review` を 1 回だけ頼む
3. Codex の P0・P1 を直したときだけ、もう一度 `@codex review` で頼み直す
4. P2 は直してスレッドに返信し、締める（頼み直さない）

Codex はマージの必須条件にしていない（`main` の必須の検査は `verify (3.12)` と
`verify (3.14)` だけ） 頼み忘れても止まらないので、マージの前に Codex の
レビューが済み、P0・P1 が残っていないかを自分で見る

以前は Qodo を使い、`Qodo review` という status を必須にしていたが、試用が切れて
レビューが止まったのでやめた（status を出す workflow と判定の道具も消した）

Gemini Code Assist（GitHub の PR レビュー）は使わない GitHub 向けの無料 consumer version は
2026-07-17 に提供を終え、GitHub のレビュー機能で残っているのは Google Cloud の有料契約が要る
enterprise 版だけのため

- **指摘は読んで判断する** 機械的に全部直すのでも、全部無視するのでもない
- 直さないときは、その理由を PR のコメントに残す
- **同じ指摘が何役からも来る** 直すのは 1 回で、どのスレッドにも同じコミットを示して返す
- 役どうしで言うことが食い違ったら、どちらを採ったかと理由を PR に残す

#### Dependabot の PR

CodeRabbit は契約の席を人にしか割り当てないので、Dependabot などボットが作った PR は
「Review skipped」と書くだけで審査しない
（[席の割り当て](https://docs.coderabbit.ai/management/seat-assignment)）
Codex は枠が小さく、毎月届く更新すべてには使えない そこで扱いを次のように決めた

- `.github/dependabot.yml` の `groups` で、種類（`package-ecosystem` GitHub Actions・pip）ごとに
  1 本の PR へまとめる 1 部品 1 本だと、同じ確かめ方を何度も繰り返すことになる
- 大きな版上げ（major）と小さい物（minor・patch）は別の PR に分ける 確かめる手間が違い、
  混ぜると小さい物まで大きな版上げの確かめ方に巻き込まれる 分けても 1 つの種類で月に多くて 2 本
- pip は版上げの PR を出させず（`open-pull-requests-limit: 0`）、脆弱性の修正だけが届く
  そのまとめ方は `applies-to: security-updates` で指す
- TypeScript の SDK（`sdk/typescript`）の npm は、版上げと脆弱性の修正の両方を受ける どちらも
  大きな版上げと小さい物に分けてまとめ、脆弱性の修正のまとめは `applies-to: security-updates` で指す
  （書かないと版上げのまとめにしか効かず、脆弱性の修正は 1 部品 1 本で来る） Node.js 本体の下限（`engines`）は
  Dependabot が上げないので、週に 1 度の `.github/workflows/node-floor.yml` が `tools/node_floor.py` で
  同じ系列の新しい脆弱性の修正版を探し、下限・lock・SDK の README を上げる PR を `github-actions[bot]` が出す
  確かめ方は Dependabot の小さい物と同じで、CI が通り、変わったのが版の数字だけならマージしてよい
  GITHUB_TOKEN で作った PR では CI が走らないので、同じ流れが `ci.yml` を起こす
  動かすには、リポジトリの設定（Actions → General）で GitHub Actions に PR を作ることを許す
  リポジトリに `dependencies` のラベルも要る 無いと Dependabot は付けずに注意を書き込み、node-floor.yml は
  `gh pr create --label` で PR を作れずに落ちる（2026-12-11 まで無かったのを #625 の書き込みで見つけた）
  手元の Node.js が下限より古いと、SDK の部品を入れた木では `tools/verify.py` の「Node.js の下限」が落ちる
  （CI の `npm ci --engine-strict` と同じ検査）
- TypeScript の 6 以上は `ignore` で出させていない 型を作る openapi-typescript が peer で `^5.x` しか
  受け付けず、7 は openapi-typescript が呼ぶ API ごと無くなったため（#627 #628） openapi-typescript の
  peer が広がると `tests/http_api/test_sdk_node_version.py` が落ちるので、そのとき `ignore` を外して上げる
  部品の都合で上げられない版上げが来たら、同じように理由と外す条件を書いて止め、外し時を試験で知らせる
  `versions` で書いた `ignore` は脆弱性の修正にも効く 止めた範囲にしか修正が無い脆弱性は PR が来ないので、
  Security タブの Dependabot alerts で気付き、そのときは止めた理由（生成の道具）から先に片付ける
- `.coderabbit.yaml` の `reviews.auto_review.ignore_usernames` に `dependabot[bot]` を入れ、
  「Review skipped」の書き込みも出させない

マージの前に確かめること

1. CI がすべて通る（必須の `verify (3.12)`・`verify (3.14)` だけでなく、Linux の `verify-ubuntu (…)` ほか PR に付いた検査すべて）
2. 変わったのが版の数字（とロックファイル）だけ ほかの行が変わっていたら、なぜかを読む
3. 大きな版上げなら、部品の変更点（リリースノート・CHANGELOG）を読み、こちらの使い方
   （workflow の `with:` の入力・呼んでいる関数・動く環境の下限）が変わる所が無いか見る

大きな版上げのときだけ `@codex review` を 1 回頼む 小さい物は上の 1・2 で足りるので頼まない
P0・P1 が出たときの扱いは人の PR と同じ（上の「Codex のレビューは最後に 1 回」）

### コミットメッセージ

1 行目に何をしたか、空行を挟んで**なぜそうしたか** 日本語で書く

```
YMM4 互換を、実配布の .ymmt に合わせて書き直す

推測で書いていた読み手では 1 本も読めなかった ZIP を素の JSON として開いて
1 バイト目で落ちていた

実物と違っていたのは 4 点
- .ymmt は ZIP 中の catalog.json が本体
...
```

---

## 7. リリース

正式リリースの条件と残っている課題は
[Issues](https://github.com/kagemorikosame/sashimono-edit/issues) と
[マイルストーン](https://github.com/kagemorikosame/sashimono-edit/milestones)で追う

いまは **β 版** 作りが大きく変わることがある 互換の穴（AviUtl / YMM4 で
まだ再現できていないもの）は、実際に呼ばれた回数つきで Issue に出す
数の多い順に埋める方針なので、回数が書かれていないと優先順位が付けられない

### 配る zip を作る

```
.venv\Scripts\python.exe tools\build_package.py
```

`dist\SashimonoEdit-<版>-windows-x64.zip` ができる 最後に**その zip を別の場所へ展開し、
中の exe で `--self-check` を走らせる**ところまでが 1 回の作業

- 組み立てた直後のフォルダで確かめない 開発機の Python や DLL を拾って通ってしまう
  配るのは zip なので、zip から確かめる 確かめるときの `PATH` も Windows の分だけにする
- `--self-check` は画面を出さずに、GL で描く・書き出す・Lua を走らせる・pip が
  あるか、を 1 行ずつ出す 起動しただけでは積み忘れは分からない
  （読み込みは遅延で、呼んだ時点で初めて DLL を探しに行く）
- 使う人の機械で動かないと言われたら、zip の中の `README.txt` にあるとおり
  `Sashimono.exe --self-check | more` の結果を貼ってもらう
- 標準出力の無い起動（パイプを付けずに打った・ダブルクリック）では、結果を OS のメッセージ窓で出す
  Windows は user32 の MessageBoxW macOS は `osascript` Linux は `zenity` か `kdialog`（無ければ
  Qt の項目が通ったときだけ Qt の窓）（#612） **窓は確かめる部品に頼らない** Qt も Rust の部品も
  自己診断が確かめる項目で、それらで窓を出すと、積み忘れたときにまさに窓が出ない
- zip の一番上（`Sashimono\` の隣）に入れ方の説明 `はじめにお読みください.txt`（`INSTALL_NOTE_TEXT`）を
  置く exe だけを取り出すと隣の `_internal` の Python が読めず、アプリより前の PyInstaller の起動処理が
  `Failed to load Python DLL` で止まる（#485） アプリの中では知らせられないので、zip を開いた所に置く
  zip から確かめる段で、一番上にこの版の中身で入っているかも見る（`install_note_failures`）
  自動更新は exe のあるフォルダだけを選ぶので、一番上の説明は読まない
- 字幕起こしと AI 連携は積まない（合わせて 2 GB を超える） 開発機に入っていても
  拾わないよう、`tools/build_package.py` の `EXCLUDED_MODULES` で外している 画面の解析
  （onnxruntime と winrt の包み #324）も同じく外し、`--add-on-check` で入れて読む 顔の検出の
  モデルは zip に積まず、導入のボタンで落とす（取りに行く所は `tests/test_model_files.py` が見る）
- **Rust の部品**（`sashimono/native/_ext.pyd` #607）は組み立ての前に `tools/build_native.py` で組む
  （crate が変わっていなければ組まない） 積んだかは組み立て（`native_extension_problems`）と自己診断の
  「Rust の部品」が見る 組む機械には Rust の道具（`native/rust-toolchain.toml` の版）が要る
- **名前で読み込む部品**（lupa の Lua の実体、pip）は PyInstaller が辿れない
  組み立ては通ってしまうので、`COLLECTED_PACKAGES` でまとめて積む
  足すときは `--self-check` にその部品を実際に動かす項目も足す
- **標準ライブラリは丸ごと積む**（`stdlib_arguments` Tk・Python 自身の試験・開発の道具は
  除く） 後から入れる部品（AI 連携・字幕起こし）とその依存が使う標準ライブラリは、
  本体が import しないと積まれない AI 連携を入れて送った途端に `No module named
  'zoneinfo'`（pydantic が読む）で止まった 1 つずつ足すと次の穴で落ちるので丸ごと
  2026-10-01 に測った増え方は、展開して 229 → 231 MB、zip で 95 → 96 MB tzdata は積まない
  （zoneinfo を import するだけでは要らず、時刻の名前を引く所が無い）
- 本体も一部を使うので配布版に入り、後から入れる部品も使う包み（cryptography など
  `SHARED_WITH_ADD_ONS`）は下の部品まで全部積む 配布版に入った包みは、後から入れた置き場の
  同じ包みより先に読まれ、本体の使う部品だけでは mcp の読む物が無かった
- 後から入れた置き場の `.pth` も読む（`runtime.read_path_files`） pywin32 が要る
  配布版では、そのうえで置き場の `pywin32_system32` を探す道へ足す 固めた exe の中の
  pywintypes は DLL を探す道の上でしか探さず、足さないと AI 連携が import で落ちる
  （0.1.0 の zip で起きた）
- pywin32 は積まない（`EXCLUDED_MODULES`） 開発の .venv に入っていると標準の
  logging.handlers から拾われ、DLL を探す道へ足す PyInstaller の差し込みまで積まれる
  手元で組んだ zip でだけ AI 連携が動き、CI で組んだ zip の不具合を見落とした
- 配布版の導入ボタンは wheel しか入れない（`--only-binary :all:` `runtime.install_arguments`）
  sdist しか無い版を選ぶと、pip がソースから組むために `sys.executable`（Sashimono.exe）で
  子を立て、編集画面が裏で立って導入が終わらない 守りとして、配布版の exe は最初の引数が
  `.py` なら編集画面を立てずに 1 で終わる（`app.refuse_script`） 台本は走らせない
  配布版は `PYTHONPATH` を読まないので、走らせても pip の組み立ては通らない
- 組み立てた後に、後から入れる部品が import する標準ライブラリが配布版に全部あるかを字面で
  数える（`missing_stdlib`） zip からの確かめでは、後から入れる部品を**使う人と同じ道で**
  入れて読む 導入ボタンと同じ引数と走らせ方で exe の中の pip に一時の導入先へ入れ（CUDA
  ランタイムは除く）、起動のときと同じ読み方（`--import-check` 前へ足して `.pth` も読む）で import する
  入れ方と読み方は exe 自身が持つ（`Sashimono.exe --add-on-check <置き場>`
  `sashimono/addon_check.py`） 組み立ての道具も CI の clean-machine（ファイアウォールを
  戻した後）も同じ口を呼ぶ
  **ネットにつなぐ** 落とした物は pip の控えに残り、2 回目からはほとんど落とさない
  つながらないと落ちる 開発の .venv から読ませる確かめは、pip の `--target` と並びが違い、
  0.1.0 の不具合を手元で見落としたのでやめた
- **PyInstaller の起動部（bootloader）は組み直した物を使う** PyPI の wheel に入った既成の
  起動部は多くのマルウェアと同じ物で、Windows Defender の機械学習の推測に引っ掛かりやすい
  0.1.1 の zip は展開しただけで `Trojan:Win32/Bearfoos.A!ml` として exe ごと消された
  CI（package.yml）は依存を入れる 1 回の導入で PyInstaller だけを sdist から入れ
  （`--no-binary pyinstaller` と `PYINSTALLER_COMPILE_BOOTLOADER=1` MSVC で組む）、
  `tools/check_bootloader.py` で同じ版の既成の wheel とハッシュを比べ、1 つでも同じなら止める
  比べた結果は Actions の要約に残る 配る zip は CI で組んだ物なので、ここが守り
  手元で組むときも同じにする MSVC（Visual Studio Build Tools の「C++ によるデスクトップ開発」）が
  要る 無ければ入れてから

  ```
  $env:PYINSTALLER_COMPILE_BOOTLOADER = "1"
  uv pip install --python .venv\Scripts\python.exe --reinstall-package pyinstaller --no-binary pyinstaller "pyinstaller==<THIRD_PARTY_NOTICES.md の版>"
  .venv\Scripts\python.exe tools\check_bootloader.py
  ```

  起動部の中身が毎回少しずつ違っても構わない（既成の物と同じでなければよい）
  検出されたかは PowerShell で `& "$env:ProgramFiles\Windows Defender\MpCmdRun.exe" -Scan -ScanType 3 -File "<展開した Sashimono.exe の絶対パス>" -DisableRemediation`
  で見る（読むだけ 設定も除外も変えない）
- **配布版の pip は子を起こさず、アプリのプロセスの中で走らせる**（`runtime.run_pip_here`）
  起動部を組み直した 0.1.3 も、利用者の機械（見本を送る既定の設定）では `tools/release.py` の
  段 6 の `--add-on-check` の途中で `Bearfoos.A!ml` として消された 消されたのは毎回、exe が
  自分自身を `-m pip` で子として起こし、PyPI から落とした物を置き場へ書き、さらに別の exe で
  `--import-check` を走らせる所 CI の実行機では同じ exe が検出されなかった 導入ボタンも
  同じ流れなので、流れそのものを無くした
  - 導入ボタンが組むコマンド（`Sashimono.exe -m pip ...`）は画面に見せるためにそのまま組み、
    走らせる所（`install_runtime`）で exe 自身の pip と分かれば作業スレッドで
    `pip._internal.cli.main.main` を呼ぶ 開発の環境は今までどおり `python -m pip` を子で走らせる
  - pip は 1 回で終わるプロセスのつもりで、標準出力・logging の根・警告の出し方・ロケール・
    環境変数（`PIP_NO_INPUT`）を書き換えて戻さない 走らせる前に控えて戻し、読み込んだ pip は
    `sys.modules` から捨てる（2 回目もまっさらな pip で走る） 標準出力は書いたスレッドで振り分け、
    pip の作業スレッドの分だけを導入の欄へ 1 行ずつ渡す
  - 2 本は重ねない（錠で 1 本ずつ） 中断は作業スレッドへ `KeyboardInterrupt` の仲間を投げ込む
    （pip に止める口が無い pip はそれを「利用者が止めた」として片付けてから返す）
    pip が落ちても `sys.exit` で抜けても、例外は外へ出さず 0 でない終了コードで返す
  - `--add-on-check` も同じプロセスの中で入れて読む（`--import-check` と同じ読み方を
    `app.import_check` で） 段を 1 つ待つ秒数を過ぎた pip は中断して `[NG]` を書く
  - pip は作業スレッド（daemon）で走らせ、呼んだ側は期限や中断を見ながら待つ（`run_pip_in_worker`）
    投げた中断は Python の行が進んだ所でしか届かず、同期の読み書きの中にいる pip は戻らない
    中断を投げて 10 秒待っても戻らなければ待たずに返す 導入の欄は閉じられ、`--add-on-check` は
    `[NG]` を書いて 1 で終わる（残った pip はプロセスの終わりで一緒に消える）
  - 戻らずに残したときは普通の失敗と分ける（`PIP_LEFT_RUNNING`） 残った pip は錠と、pip の物に
    書き換えた標準出力・logging・警告を持ったままなので、戻るまで（`pip_left_running` が偽に
    なるまで）導入の欄と字幕起こしの導入の窓は導入のボタンを押せなくし、「アプリを再起動してから
    導入し直してください」と出す 戻れば押せる状態へ戻す 残っている間に頼まれた導入は走らせずに断る

- **exe のプロパティ（版情報）に製品名と版を入れる**（`build_package.version_info_text`
  PyInstaller の `--version-file`） コード署名（SignPath Issue #255）の条件で、署名する exe の
  製品名と版をそろえる 版は `__version__`（タグから `v` を除いた形 `0.2.0b1` ならそのまま）、
  会社名と著作権は `LICENSE` の持ち主の行から作る（個人名を書かない 書き写さない）
  中身は試験（`tests/test_packaging.py`）が PyInstaller と同じ読み方で読んで見る 配る zip の exe に
  入ったかは、clean-machine が `(Get-Item).VersionInfo` で `build-info.json` の版と照らす

依存が何も入っていない機械（VC++ ランタイムなど Windows 側の部品も無い）での
確認は、開発機ではできない **CI のまっさらな Windows で zip だけを持って確かめる**（Issue #33）

### 組み立てる Python の版

配る zip には組み立てた Python がそのまま入る 使う人の手元の ssl・zipfile・tarfile・urllib は
その版の物なので、**脆弱性の修正が出た Python で組む**（#410） 0.2.2 は 3.14.8（9-30 公開
ssl・zipfile・tarfile・urllib の修正）が出た後の 10-14 に 3.14.7 で組まれていた setup-python に
`"3.14"` とだけ書いていて、実行機に先に入っていた版が選ばれた

- 組み立てる workflow（`package.yml` の build `release.yml` はそれを呼ぶ）の setup-python には
  `check-latest: true` を付ける 毎回 python.org の最新の修正版を取りにいく 組むジョブを足したときに
  付け忘れていないかは `tests/test_release_workflow.py` が見る
- 試験だけの workflow（`ci.yml`・`mutation.yml`）には付けない 配る物を組まないうえ、PR ごと・版ごとに
  版の一覧を取りにいき、実行機の版が古い間は毎回 Python を落とし直す 配る物と同じ最新の Python での
  試験は、タグのときに `package.yml` の検証が走らせる
- 下限は `tools/build_package.py` の `MINIMUM_PYTHON` の 1 か所 組み立て（`build_package.py`）は
  走らせている Python と、組み立てたフォルダに入った `python3XX.dll` の版を見て、下限より古ければ
  組む前に止める リリースの道具（`tools/release.py` の段 4）は、落とした zip の中の DLL を読む
  手元で組んだ確認用の zip でも、使う人へ届く物で見分けられる
- 版は DLL の版情報の固定の欄（VS_FIXEDFILEINFO）から読む 3 つ目の欄は
  `micro * 1000 + 段階 * 10 + 番号` で、正式版の 3.14.7 なら 7150（CPython の `PC/python_ver_rc.h`）
- 手元の開発（`tools/verify.py`）は下限を見ない 開発機の Python が古くても試験は走る
  手元で zip を組むときだけ、Python を下限以上へ上げて `.venv` を作り直す

**下限を上げる時** 使っている系列（今は 3.14）の Python のセキュリティリリースが
python.org（https://www.python.org/downloads/ と discuss.python.org の告知）に出たら、
次のリリースを組む前に上げる

1. `MINIMUM_PYTHON` を出た版にする（例 `(3, 14, 9)` → `(3, 14, 10)`） 試験は下限から作った版で
   確かめるので、数字のほかに直す所は無い
2. setup-python が新しい版を取れるかを Package の手動の実行（workflow_dispatch）で見る 版の一覧に
   載るまで数日掛かることがあり、その間は組み立てが下限で止まる 止まったら待つ（下限を戻さない）
3. 手元で zip を組むなら、手元の Python も上げて `.venv` を作り直す

Python の系列を上げる（3.14 → 3.15）ときは、setup-python の `python-version` と下限を一緒に変える
系列が変わると後から入れる部品の入れ直しが要る（下の「自動更新の仕組み」の python_abi）

### まっさらな Windows で zip から起動する（CI）

`.github/workflows/package.yml` が zip を組み立て（build）、別の機械（clean-machine）へ zip だけを
渡して `tools/check_clean_machine.ps1` を走らせる 確かめる機械には Python・uv・依存を入れない

- 展開先と使う人の置き場（APPDATA・LOCALAPPDATA・USERPROFILE・TEMP）は `C:\テスト 利用者\…`
  （日本語と空白） 環境変数は Windows の分と置き場だけにして、PATH から runner の Python・
  uv・FFmpeg を外し、PYTHONHOME や PYTHONPATH も渡さない
- **ファイアウォールと監査の設定に触るのは CI の runner（`GITHUB_ACTIONS` が true）だけ**
  触る前の設定（各プロファイルの有効・無効と監査の設定）を控え、終わりに（落ちても）戻し、
  足した規則も消す 送り出しの既定には触らない 手元で走らせると、この確かめは理由を出して飛ばす
- `-Root` に前からあるフォルダを渡すと止まる 消すのは、この道具が作った印（`.sashimono-clean-check`）
  のあるフォルダだけ
- exe はファイアウォールで外へ出られなくする（CI） 自己診断（自動更新の項目を含む）は外へ出ずに
  通らなければならない 止めた接続は Windows Filtering Platform の監査（イベント 5157）で exe ごとに
  数え、自己診断の間に 1 件でもあれば落とす（ファイアウォールの記録 pfirewall.log は runner では
  何も書かなかった） 先に別の exe（curl の写し）で、止まることと数えられることを確かめる
- 環境変数は削りすぎない 素の Windows の利用者が持つ変数（ProgramFiles・PATHEXT・PSModulePath
  など）は渡す 外すと PowerShell 5.1 の起動が遅くなり、使う人の機械では起きない失敗になる
  その利用者が初めて PowerShell を起こすときは、CI で 11〜22 秒かかった 入れ替え係が走り始める
  のを待つ時間（`swap.START_SECONDS`）はこれを見て 60 秒にしてある
- 自己診断の結果を 1 項目ずつ実行の要約へ書く **GPU が無いので GL の 2 項目（描く・書き出す）
  だけは、GL の理由（`GLContextError`）で落ちていれば通す** ほかの項目は全部通らなければ落とす
  FFmpeg は GL を通さない項目（日本語のフォルダへ符号化して読み戻す）で確かめる
- exe の pip で見本の wheel を日本語のフォルダへ入れる
- 引数無しで起動して窓が出ること、GL の無い機械で描けない理由をプレビューの所に出したまま
  動き続けること、閉じて終了コード 0 で終わること（#149）を見る 窓の写真とログは
  `clean-machine-report` として残る
- 実の利用者の置き場（runner の `%APPDATA%\Sashimono` など）に書いていないことを見る
- 自動更新の入れ替えを本物の exe で通す（#279） 展開した版の隣へ今組んだ zip を `.new` として
  置き（書き付けの版は `9999.0.0` に上げる）、覚え書きに〔次の起動で入れる〕を書いて、作業場所を
  インストール先にして起こす 入れ替え係が `healthy`（入れた版が窓を出した）まで進み、
  インストール先の版が上がることを見る 今組んだ版からは必ず通す 1 つ前の公開版（GitHub Releases の
  latest を `gh release download` で落とす）からは、その版が台本を持てば必ず通し、持たなければ
  （0.2.0 まで）失敗を警告に記録するだけ 切り替えは `Test-PreviousMustPass` の 1 か所

タグのとき（`release.yml` から呼ばれたとき）と手動のときだけ、組み立ての前に ffmpeg を入れて
`tools/verify.py` も走らせる タグの push では ci.yml が走らないため main と PR では ci.yml が
走らせるので二重にしない 本番のタグで初めて走らせて落ちると公開が止まるので、出す前に
`gh workflow run package.yml --ref <ブランチ>` で同じ道を通しておける
ci.yml の 3.14 も同じ制約（積む版）で入れて verify する 3.12 は留めずに最新で入れる
0.2.5 は CI が最新の PyAV 19 だけで通り、タグの後の組み立て（PyAV 18）で mypy が落ちて打ち直した
手元で配る版の型を見るなら、制約で入れた別の仮想環境で `python -m mypy` を走らせる
ffmpeg の版とハッシュは `.github/actions/ffmpeg` の 1 か所（ci.yml と package.yml が使う）
走らせるのは main への push、タグの push（`release.yml` から呼ぶ 落ちたら下書きへ上げない）、
手で（workflow_dispatch）、組み立てと確かめに関わるファイルを変える PR 組み立てだけで
10 分ほどかかるので、ほかの PR では走らせない

CI で組むときは、積む包みを `THIRD_PARTY_NOTICES.md` の一覧の版に留める
（標準ライブラリだけで動く `tools/package_notices.py --write-constraints` で、依存を入れる前に
制約を書き、最初の `uv pip install -c` から使う 制約の無い導入を先に通すと、その日の新しい
依存が壊れていたときに制約まで届かずに止まる） 依存では入らないが積む包み（pip Python に最初から
入っている）は制約では入れ直されないので、`--write-requirements` で一覧の版の要件を書き、
同じ導入で `-r` で入れる（`package_notices.INSTALLED_BESIDE` 必ず積む包みを足したら、依存か
ここのどちらかに入っていることを試験が見る）
依存は下限だけで書いてあるので、留めないとその日の最新が入り、一覧と版が食い違って止まる
（2026-10 に av 19 が出て、写しの無い DLL を積もうとして止まった） 包みを上げるときは、
一覧と写しを先に直す

CI には GPU が無いので、**GL で描く確かめは開発機の `build_package.py`（zip からの確かめ）**で行う
Qt のソフトウェアの GL（`opengl32sw.dll` Mesa llvmpipe）は積まない 取れるのは OpenGL 3.0 までで、
描く関数は PyOpenGL が Windows の `opengl32.dll` から引くので Qt がそちらで作った
コンテキストへ届かず、積んでも GPU の無い機械では描けない（`UNUSED_QT_PARTS`）

### 使用許諾（配る zip は GPL の条件で配る）

Sashimono 本体のソースは MIT PyAV の wheel に入っている FFmpeg は組み込みの表記が
「LGPL version 3 or later」だが、同じ wheel に GPL の libx264 と libx265 が入っていて、
CPU での書き出しは libx264 を使う **zip は全体として GPL の条件で配る** と決めた
（Issue #32） 本体の MIT は GPL と両立するので、ソースは MIT のまま

- 部品ごとの使用許諾とソースの入手先は `THIRD_PARTY_NOTICES.md` に手で書く
  zip には `THIRD_PARTY_NOTICES.txt` として入る
- GNU の使用許諾の全文は `licenses/` に置く（どの包みも dist-info に持っていないため）
- PyAV の wheel の DLL（FFmpeg・x264・x265 ほか）と LuaJIT も写しを持っていないので、
  上流から積んだのと同じ版の写しを取ってきて `licenses/<部品>-<版>/` に置いてある
  版と取得元は `THIRD_PARTY_NOTICES.md` の表に書く PyAV を上げたら、pyav-ffmpeg の
  組み立て設定（`scripts/pkg.py`）で版を確かめて取り直す
- Python の包みの使用許諾は、組み立てのたびに dist-info から `licenses\<名前>-<版>\` へ写す
  **包みの名前は決め打ちにしない** 組み立ての記録（PyInstaller の TOC）から、積んだ
  ファイル 1 つずつの出どころを辿って数える PyInstaller は入っていれば拾うので、組み立てる
  機械が変わると積む包みも変わる
- 次のどれかがあると、zip を作る前に止まる
  - 出どころの分からないファイル（どの包みでも、Sashimono のソースでも、Python 本体でもない）
  - 使用許諾の写しが見つからない包み（写しを持たない包みは `WITHOUT_LICENSE_FILES` で名指しする
    その前に `THIRD_PARTY_NOTICES.md` へ書く）
  - `THIRD_PARTY_NOTICES.md` の一覧に無い包み
- 使わない Qt の部品（PDF を絵として読むプラグインと Qt6Pdf、仮想キーボードと
  それが読む Qt6Quick・Qt6Qml）は組み立てたあとに外す（`UNUSED_QT_PARTS`） 外した物を
  残った DLL が読んでいないかは、組み立てのたびに DLL の import 表で確かめる
  外すと zip が 8 MB 小さくなり、qtwebengine（580 MB）などのソースを添付しなくてよくなる
- wheel の中の DLL（`av.libs`）と LuaJIT は、`NATIVE_LICENSES` でリポジトリの写しと
  結び付ける 表に無い DLL が増えたら止まる
- 包みの版は一覧の表の版と突き合わせる 依存は下限だけで指定しているので、新しい版が
  入ったら一覧を直すまで zip を作らない
- `--skip-build` でも、組み立ての記録に無いファイル（手で足した DLL など）がフォルダに
  あれば止まる
- zip から確かめる段では、使用許諾の一覧と写しが組み立てたときと同じ中身か（sha256）を見る
- 組み立てる間は `PATH` を Windows の分にする 開発機の `PATH` にある
  Git for Windows の OpenSSL が、Qt の通信部品のためとして積まれていた
- zip から確かめる段でも、一覧と全文が入っているかを見る
- Qt は LGPL-3.0 で使う onedir で組み立てるので Qt の DLL は別のファイルのまま残り、
  使う人が差し替えられる 1 つの exe へまとめる形（onefile）に変えるときは、これを考え直す

### リリースにソースを添付する

GPL と LGPL の部品（FFmpeg・x264・x265・LAME・libiconv・Qt・PySide6）は、配る側が
対応するソースを渡せる状態を保たなければならない 上流の置き場は消えたり移ったりするので、
**版ごとのソースのリリース `sources-<版>`（例 `sources-0.2.9`）に、積んだのと同じ版のソースを添付する**

0.2.8 までは zip と同じ版のリリース（`v<版>`）に並べていた 配る zip 1 つに tarball が 11 個並び、
初めて来た人がどれを落とせばよいか分からず帰ってしまう恐れがあった（#571 0.2.4 以降、tarball の
ダウンロードはどれも 0 回） 0.2.9 からは分ける

- 版のリリースの Assets は、配る zip・部品の一覧（`.cdx.json`）・目録（`update.json`）・署名
  （`update.json.sig`）だけ（`release.py` の `distributed_names`） ほかの物があれば 8 の段で、公開を
  尋ねる前に止まる 公開した後の Assets は書き換えないので、下書きのうちに外す
- ソースのリリースはプレリリースにする `latest` に選ばれず（自動更新の固定の URL は版のリリースを
  指したまま）、一覧でも配る版より目立たない 名前に版を入れるので、配った zip とソースの組み合わせは
  名前で分かる 本文には版のリリースと配る zip へ戻るリンクを書く
- 版のリリースノートの雛形（`release.yml`）の「ソース」の節から 1 回のクリックで辿れる 名前は
  `collect_sources.release_tag` と同じ（揃っているかは `tests/test_release_workflow.py` が見る）
- **0.2.8 までの版のページは書き換えない** 公開済みの物の Assets を消すと、前の版のソースを探す人が困る
  前の版のソースは、その版のリリース（`v<版>`）に残る

リリースでは `tools/release.py`（下の「自動更新のリリース」）が、下書きから落とした zip を
展開した物を数えてここを走らせ、`sources-<版>` へ上げる リリースが無ければ、集め終えてから
下書きのプレリリースで作る（出す commit を `--target` にし、タグは公開したときに GitHub が打つ）
飛ばすのは、`sources-<版>` の `sources-manifest.json` に載ったファイルが全部、同じ大きさと sha256 で
そこにあり、`sources-SHA256SUMS.txt` もあるときだけ 欠けていれば足りない分だけ上げ直す 上げるときは
本体を上げ終えてから、別の呼び出しで索引（`sources-manifest.json` と `sources-SHA256SUMS.txt`）を上げる
1 回で並べて上げると、途中で落ちたときに索引だけが上がり、次に打ったときに揃ったと見て、ソースが
欠けたまま公開まで進む 公開は 8 の段で、版より先にソースのリリースを公開する（版のノートのリンクが
公開した時から辿れる） 手で行うときも、本体 → 索引の順に上げ、ソース → 版の順に公開する

- 索引に載った物が揃っていても、名前の組が展開した zip の部品から決まる物（`collect_sources.sources_for`
  積んだ Qt のモジュールの分）と違えば集め直す 前に組み立てた zip（Qt や FFmpeg の版が違う）の索引の
  まま飛ばすと、配る zip と違う版のソースを公開する 今の索引に載らない物は上げた後に外す
  外す途中で落ちて残った物は、索引の物が揃っていても次に打ったときに外す（集め直しはしない）
- ソースのリリースが無いか下書きのときに、`sources-<版>` のタグが origin にあって出す commit と違う所を
  指していれば、集める前に止まる（`gh release delete` は `--cleanup-tag` が無いとタグを残す 下書きの後から
  手で打つこともある タグがあると GitHub は `--target` を使わず、そのタグの commit にリリースを作り・公開する）
  下書きがあれば `gh release delete sources-<版> -y` で先に消し、`git push origin :refs/tags/sources-<版>` で
  タグを消してから打ち直す 公開済みならタグは打ち終わっているので見ない
- ソースを使い回す（索引の名前が揃っていて集めない）かを決める前に、展開した zip に積んだ部品（FFmpeg・Qt・
  PySide6）の版を `collect_sources.bundled_mismatches` で一覧の版と照らし、食い違えば止まる 名前は一覧の
  固定の版から作るので、zip の Qt だけが上がっていても名前は揃い、照らさないと違う版のソースのまま公開する
- 下書きの `sources-<版>` が出す commit でない所（`targetCommitish`）を指していれば止まる タグを
  直した commit に打ち直すと、前の commit の下書きがソースの揃ったまま残り、公開したときに
  `sources-<版>` のタグが出していない commit に打たれる `gh release delete sources-<版> -y` で消して
  から打ち直す 版の下書きとタグを消して打ち直すときは、`sources-<版>` の下書きも一緒に消す
- 「無い」と見るのは gh が `release not found` と返したときだけ ほかの失敗（通信が一時的に落ちた）で
  「無い」と見ると、同じ名前の下書きをもう 1 つ作る

```
.venv\Scripts\python.exe tools\collect_sources.py --check
.venv\Scripts\python.exe tools\collect_sources.py
gh release create sources-<版> --draft --prerelease --target <出す commit> --title "Sashimono Edit <版> のソース" --notes "<版のリリースへのリンク>"
gh release upload sources-<版> dist\sources\*.tar.* --clobber
gh release upload sources-<版> dist\sources\sources-SHA256SUMS.txt dist\sources\sources-manifest.json --clobber
gh release edit sources-<版> --draft=false --prerelease
```

- `--check` は入手先に届くかだけを見る（中身は落とさない） 落とすと 100 MB ほど
- **上流は置き場を消すことがある** 0.2.4 では、0.2.3 のときに落とせた pyav-ffmpeg の `8.1.2-1` の
  タグとリリースが上流から消え、5 の段で 404 で止まった（タグを打ち、組み立てを待った後）
  - `release.py` は 2 の段でタグを打つ直前に、Qt のモジュール以外の入手先に届くかを見る dry-run でも出る
    Qt はどのモジュールを積むかが組み立てるまで分からず、公式の置き場が古い版も残すので見ない
  - 消えた物は、前のリリースに添付した写しから落とす URL は `collect_sources.attached_url(<版>, <名前>)`
    で書く 0.2.8 までの版の写しは版のリリース（`v<版>`）、0.2.9 からの版の写しは `sources-<版>` にある
    （境は `SEPARATE_SOURCES_SINCE`） 写しの sha256 は、その版の `sources-SHA256SUMS.txt` と照らして
    から一覧を直す（`recorded_sha256`） 中身が同じなので、渡すソースは変わらない 今は pyav-ffmpeg を
    0.2.3 の写し（`v0.2.3`）から落とす
  - 一時的に応えない置き場もある（ffmpeg.org は手元の確かめで 1 度だけ届かなかった） 打ち直して
    通れば直さない
- Qt のソースは、組み立てたフォルダ（`dist\Sashimono`）に積んだ Qt のファイルが属する
  モジュールの分だけ落とす（`QT_FILE_MODULES`） 先に `tools/build_package.py` を走らせる
  どのモジュールの物か分からない Qt のファイルがあれば止まる
- 落とすと `dist\sources` にアーカイブと `sources-SHA256SUMS.txt` `sources-manifest.json`
  （取得元・版・sha256）ができる 上流が sha256 を公開している物は照合し、合わなければ止まる
- 版は `tools/collect_sources.py` に手で書いてある 組み立てたフォルダから実際に積んだ版を読み、
  食い違うと落とす前に止まる 上げたら一覧と `THIRD_PARTY_NOTICES.md` を一緒に直す
  道具を動かす Python 環境の版は見ない 開発用の `.venv` と配る zip の部品は版が違うことがある
  （0.2.3 では `.venv` が PySide6 6.12.0・FFmpeg 9.0.2、zip が 6.11.2・8.1.2 で、正しい zip を止めた）
  - FFmpeg は `_internal\av.libs` の FFmpeg 本体の DLL すべての版情報の `ProductVersion`
    （`FileVersion` は avcodec などの版で FFmpeg の版ではない）
  - Qt は `_internal\PySide6\Qt6Core.dll` の版情報の `FileVersion`
  - PySide6 は DLL に版情報が無いので、同じ版で作られる `_internal\shiboken6\Shiboken.pyd` の
    `__version_info__` の隣の版
  - 読めないときも止まる 部品の組み立て方が変わって読めなくなったら、読み方を直す
- x264 の本家（code.videolan.org）は道具からの取得をボット避けの画面で断るので、同じ
  コミットを持つ GitHub の写しから落とす

### 部品の一覧（SBOM）を添付する（#517）

配る zip に積んだ部品を、機械で読める一覧にして同じ GitHub Release に添付する 依存の版・使用許諾・
脆弱性の照合を、zip を展開せずに確かめられるようにするため

- 形式は CycloneDX 1.6 の JSON（`SashimonoEdit-windows-x64.cdx.json`） SPDX ではなく CycloneDX に
  したのは、部品の中に DLL のファイルを入れ子にして SHA-256 を持たせる形が素直に書け、主な脆弱性の
  照合の道具（Dependency-Track・Trivy・Grype）がそのまま読むため 書くのは標準ライブラリだけで、
  新しい依存は足していない
- 名前に版を入れない 公開した後に `releases/latest/download/` の決まった URL で前の版の一覧を読む
  （目録 `update.json` と同じ置き方）
- 作るのは `tools/sbom.py` 読むのは配る zip だけ 何を積んだかは、組み立て（`build_package.py`）が
  zip に入れる出どころの記録 `bundled-files.json`（`bundle_record`）から読む 積んだファイル 1 つずつに、
  どの包みから来たか・Python 本体か・本体（sashimono）か・組み立てが作った物かと、積んだ包みの版が
  書いてある 出どころは組み立ての記録（PyInstaller の TOC）と包みのファイルの表で、組み立てるときにだけ
  正しく分かる 初めは zip の中身からフォルダの名前や拡張子で推していたが、当てはめの漏れが PR #548 の
  レビューで 3 度続いたので、推すのをやめた
- zip のファイルと記録は 1 対 1 で合わなければ止める（記録に無いファイル・記録にあるが zip に無い
  ファイル・出どころの分からないファイル） 包みの名前と版は zip の中の使用許諾の一覧
  （`THIRD_PARTY_NOTICES.txt`）の表と照らし、表に無い・版が違えば止める av.libs と lupa の DLL は
  `build_package.NATIVE_LICENSES`（組み立ての確かめと同じ表）で 1 つずつ部品へ当て、当たらなければ止める
- 記録の無い zip（0.2.6 までの zip）からは作らない 0.2.2 の組み立ての残り（TOC と組み立てたフォルダ）
  から記録を作って 0.2.2 の zip に足し、全部のファイルが記録で合って同じ 39 の部品が出ることを確かめた
- Python の包みには purl、脆弱性の照合に使う名前が決まっている部品（Python・OpenSSL・SQLite・Qt・
  FFmpeg・zlib・libwebp・libvpx・libiconv・dav1d・Opus）には CPE を書く 推測の CPE は書かない
  （照合で別の製品に当たる）
- 表の「Python と同梱の OpenSSL・libffi など」の 1 行は、部品ごと（Python・OpenSSL・SQLite・libffi）に
  分けて載せる 脆弱性は部品ごとの版で決まるため Python の版は python3XX.dll から（表は「3.14」まで
  しか書かない）、ほかは各 DLL の版情報（ProductVersion）から読む 読めない部品（libffi）には版を
  付けない 表に版の書けない部品（VC++ の実行時の部品など）も、DLL の版情報がそろっていればその版にする
- DLL ごとの SHA-256 と、zip そのものの SHA-256（一覧の頭 `metadata.component`）も書く zip の中の
  DLL・拡張・exe は 1 つ残らずどこかの部品にハッシュを載せる 表の名前の型の無い行（OpenBLAS・PortAudio・
  freeglut など）は置き場の DLL を、表の部品に当たらない拡張は出どころの包み（Python 本体の物は Python）を、
  本体と組み立てが作った物（`Sashimono.exe`）は一覧の頭を持ち主にする 載らない DLL があると、同じ版のまま
  組み直されたり差し替えられたりしても「違いは無い」と出る 0.2.2 では 197 個すべてに載った
- 一覧を比べるとき、ハッシュの欄が無い・空・形が違う物は「ハッシュ無し」として比べる（落ちない）
  release.py の 4 は作り直した一覧とそのまま比べるので、欄の欠けた下書きの一覧は「違う」と出て止まる
  8 は参考に見せるだけなので止めず、ハッシュの付いた一覧とは中身が違うと出す
- 同じ zip からは同じ一覧ができる（時刻を入れない 通し番号は zip の SHA-256 から決める）

```
.venv\Scripts\python.exe tools\sbom.py write
.venv\Scripts\python.exe tools\sbom.py check <zip> <一覧.cdx.json>
.venv\Scripts\python.exe tools\sbom.py diff <前.cdx.json> <今.cdx.json>
```

止める所と止めない所（0.2.4 は上流の取得元が消えてリリースが止まった 一覧はネットへ出ずに作るので、
同じ理由では止まらない 止めるのは一覧が誤る時だけ）

| 段 | 止める | 止めない |
| --- | --- | --- |
| 組み立て（`package.yml` の build） | zip のファイルと出どころの記録が合わない 積んだ包みが一覧の表に無い・版が違う av.libs と lupa の DLL の部品が決まっていない 積んだ包みに当たらない写しのフォルダがある 書き付け・出どころの記録・使用許諾の一覧・Python の DLL が無い このときは一覧を書かず、ジョブが落ちて zip も上げない | 表にあるが積んでいない物（表は積む候補を広めに書いてある 載せずに名前を出す） |
| 下書きへ上げる（`release.yml` の publish） | 一覧が無い 一覧に書いた zip の SHA-256 が組み立てた zip と違う | ─ |
| `release.py` の 4 | 下書きの一覧が、落とした zip から作り直した物と違う 作り直せない | 下書きに一覧が無い（一覧を作る前の run で上げた下書き）ときは、手元で作って上げて進む |
| `release.py` の 8 | ─ | 前に公開した版の一覧と比べた違い（足した・外した・版が変わった・版が同じで中身が違う）を要約に出す 前の一覧が読めなくても止めない |

- `main` への push でも組み立てが走るので、一覧への足し忘れはリリースを待たずに分かる
- 4 で違うと言われたら、`gh release delete-asset <タグ> SashimonoEdit-windows-x64.cdx.json -y` で
  外して打ち直すと、手元で zip から作った物を上げる 作れないときは `THIRD_PARTY_NOTICES.md` と
  `build_package.NATIVE_LICENSES` を直し、版を上げて出す
- 「版が同じで中身が違う」は、上流が同じ版の名前で組み直したか、組み立てで別の物を拾った印
  公開する前に、その部品の出どころを確かめる

### 入口の記録（#576）

リポジトリを見に来た人の参照元とダウンロードを手元に積み、入口の改善（Releases のページ・README・
Wiki）がどれだけ効いたかを比べる GitHub の traffic は持ち主にしか見えず、14 日で消えるので、直す前の
値を今から取っておかないと後で比べられない

```
.venv\Scripts\python.exe tools\entrance_history.py record          （今の値を取って足す）
.venv\Scripts\python.exe tools\entrance_history.py weekly          （週ごとの表を Markdown で出す）
.venv\Scripts\python.exe tools\entrance_history.py weekly --weeks 8
```

- 取るのは traffic の 4 種（views・clones・参照元・人気のページ）と、版ごとの配る zip のダウンロード数
  `gh api` で読むだけで何も書き換えない ダウンロード数は下書きと配る zip でない物（SBOM・目録・ソース）を
  数えない 自動更新が落とす分も入るので、新しく来た人の数そのものではなく、増え方を比べるのに使う
- **打つのは手で週 1 回と、入口の子を 1 つ終えるたび** 定期実行にすると、持ち主の権限の鍵を
  置く所が要る
- 記録は本人の退避の置き場（`userdirs.state_root()` の下の `entrance-history\history.json`
  Windows では `%LOCALAPPDATA%\Sashimono\entrance-history` 環境変数 `SASHIMONO_ENTRANCE_HISTORY`
  で変えられる） 参照元には他のサイトの名前が入るので、リポジトリに入れない・公開しない 消えると
  14 日より前の値は取り直せないので、キャッシュの下には置かない
- 同じ日に 2 回取っても重ならない 日ごとの値は日付で 1 つにまとめて大きい方を残し（今日の値は
  取るたびに増え、窓の端の日は途中までしか数えられていないことがある）、取った日のまとめ（参照元・
  人気のページ・ダウンロード数）は同じ日の物を置き換える 日付は traffic と同じ UTC で区切る
  ただし今ある方が後で取った物（`taken_at` が新しい）なら置き換えない 取るのは鍵の外なので、先に
  取った値が後から書かれることがあり、古い値で置き換えると zip の合計が減って次の週の増えが大きく出る
  `taken_at` は秒で切らず小数部まで書く（同じ秒に始まった 2 つの前後を見分ける 前の秒までの記録も読める）
  終わりに出す数は、取った値でなく記録に書いた方のまとめから出す
- 権限の無い鍵（push できない人・fine-grained で Administration の読み取りが無い）で打つと、
  どの鍵に何を足せばよいかを出して止まり、記録は書かない 404（リポジトリの名前の違い）は権限の話と分けて案内する
  記録が読めないときも書き直さずに止まる
- 週の表の「見た人」は日ごとの人数の和（同じ人が 2 日来れば 2） 「zip の増え」は、その週の最後に
  取った合計と、前の週までの最後に取った合計の差 取った日の間の増えは後で取った日の週に数える
  zip ごとに照らし、前にあった zip が消えた・数が減った（消して上げ直した）週は「—」にする 合計の差だと
  消えた zip の数を減りとして出し、ほかの zip の増えも隠す 新しく出た版の zip は 0 から増えたと数える
- 書く直前に記録を読み直して足す 取っている間に別の record が書いた日を、読んだ時の記録で上書きして
  消さないため 読み直しから書き終わりまでは、記録の隣の `history.lock` に OS のファイルの鍵
  （Windows は `msvcrt.locking`）を掛けて、ほかの record を待たせる 鍵をファイルの有無で表すと、
  止まった実行が鍵を残して次の週に打てなくなるが、OS の鍵はプロセスが終われば OS が外す
  10 秒待っても取れなければ記録を書かずに止まる
- 記録は `write_atomic(..., durable=True)` で書く 14 日より前の値は取り直せないので、電源が落ちても
  中身の無いファイルに置き換わらないようにする

### 報告の受け口

使う人の不具合の報告・要望・質問は **Discussions** で受ける **Issue は開発者が直す作業の置き場**
Discussions で確かめた報告（再現した不具合、取り掛かると決めた要望）を、開発者が Issue に起こし、
元の Discussion へのリンクを書く 確かめる前の報告と質問が Issue の一覧に混ざると、
直す作業の数と優先順位が読めなくなる

- ソフトの〔ヘルプ〕→〔不具合・要望を送る〕とバージョン情報、配る zip の `README.txt` は
  `sashimono.links.REPORT_URL`（Discussions のカテゴリを選ぶ画面）を指す
- Issue の雛形は置かず、白紙の Issue も閉じてある（`.github/ISSUE_TEMPLATE/config.yml`）
  Issue を作る画面は Discussions の各カテゴリへの案内だけを出す 書き込み権限のある人は白紙で作れる
  開発者が作るときは `docs/issue-templates/` の雛形と `tools\new_issue.py` を使う（下の「Issue の書き方」）
- カテゴリの書き込み欄は `.github/DISCUSSION_TEMPLATE/<スラッグ>.yml` 受け付けるのは
  `body` `labels` `title` だけ（Issue の雛形の `name` `description` は書かない）

| カテゴリの名前 | スラッグ | 説明に書く言葉 | 書き込み欄 | 形式 |
|---|---|---|---|---|
| Bug reports | `bug-reports` | 不具合の報告 動かない・落ちる・思った通りにならない | `bug-reports.yml` | Open-ended discussion |
| Compatibility | `compatibility` | 互換（AviUtl／YMM4）の報告 配布物が読めない・違って見える | `compatibility.yml` | Open-ended discussion |
| Ideas | `ideas` | 要望 こういうことができるようにしてほしい | `ideas.yml` | 最初からある物 |
| Q&A | `q-a` | 質問 使い方・どちらか分からないこと | `q-a.yml` | 最初からある物（Question / Answer） |

名前を英語にしているのはスラッグを決めるため 日本語の名前から GitHub がどんなスラッグを
作るかは確かめていない 日本語は説明と書き込み欄の中に書く

**スラッグはカテゴリの名前から GitHub が作り、名前を変えるとスラッグも変わる** 書き込み欄の
ファイルの名前がスラッグと違うと、GitHub は欄を出さずに白紙の書き込みにする スラッグは
カテゴリを開いたときの URL（`/discussions/categories/<スラッグ>`）で確かめる 変えたら
書き込み欄のファイルの名前、`config.yml` の行き先、`sashimono.links.DISCUSSION_CATEGORIES` を
一緒に直す（`tests/test_help_links.py` が食い違いを落とす）

### 診断情報（#516）

利用者の機械でだけ起きる不具合は、〔ヘルプ〕→〔診断情報を作る…〕で作った報告を添えてもらう
**自動では送らない** 窓に伏せた後の全文を出し、本人が読んで（消したい所を消して）保存し、報告の窓口へ
自分で添える 送る口とサーバーは持たない（要るかは #502 で別に決める）

- 組むのは `sashimono/diagnostic_report.py`（Qt を使わない） 版と環境・設定・画面の止まりの表・拾われなかった
  エラー・正しく終わらなかった起動だけを載せる 作品の中身（字幕・素材の一覧）は載せない
- 伏せ方は書き足さない 素材の名前と場所・字幕と文字は AI へ送る物と同じ `ai/outbound.py`
  （`file_secrets` `text_secrets` `redact` `hide_text`）、本人の置き場と秘密（API の鍵・トークン）は
  `ui/report_masking.py` 並びの中の場所は伏せる前に `stall_watch.program_place` で本体の中の場所にする
  （伏せると何行目で落ちたかが消える） 伏せる順は `diagnostic_report.mask` の説明に書いた
- 記録は `sashimono/fault_log.py` 編集画面の起動だけが掛ける（自己診断・pip・書き出しの子は掛けない）
  拾われなかったエラーは `diagnostics/errors.log` へ足し、落ちた起動は起動ごとの `diagnostics/sessions/<印>.log`
  （`faulthandler` の書き先）で見分ける 正しく終わった起動は自分の記録を消すので、残っていて錠の持ち主が
  いない物が落ちた起動 Windows の `faulthandler` は落ちない例外でも書くことがあるので、正しく終わった
  起動の記録は中身を見ずに捨てる
- 前の起動の記録には、今の作品から作る伏せる表に無い名前と本文が入りうる 表を起動をまたいで持つと伏せたい
  物を書き残すことになるので持たない 名前の形を探して伏せる作りはレビューのたびに漏れ道が見つかった（PR #550
  で 4 回）ので、決まった形の行から要る所だけを取り出して組み直し、ほかは丸ごと伏せる エラーの記録と
  faulthandler の記録は形が違うので読み手を分ける（`mask_error_record` `mask_fault_record`） 残すのは記録の頭・
  並びの行の場所と行の番号と関数の名前・例外の種類と OS の番号（`[Errno 2]`）・致命的な例外の種類・スレッドの
  番号・部品の名前だけ ソースの行と例外の本文は写さない
- 設定の文字の値は、アプリが決めた選択肢だけを持つ欄（`ui.workspace.CHOICE_PREFERENCES` 読み手が `_choice` で
  読む欄 試験が照らす）のときだけ写し、ほかは「設定あり」にする 英数字だけの本人の名前（`alias:CustomerA`）は
  形では見分けられない 同じ訳で、致命的な例外の理由は決まった物だけ、部品の名前は項目ごとに全体で照らし、
  例外の種類は作り付けか読み込んである部品の物だけ、版は数で始まる物だけを写す
- 並びの中の本体の場所は、本当の本体の置き場の下か、配布版が書く相対の場所だけを本体と見る 途中に
  `sashimono` という名前のフォルダがあるかでは決めない（本人のフォルダの名前がそれだと外の部品の場所まで残る）
- 秘密は何より先に伏せる 後の伏せ方が鍵の名前を印に変えると、名前で見つける秘密の伏せ方が値を見落とす
- 止まりの記録で欄の型が違う行は飛ばして数を報告に書く（1 行で全部の記録を集められなくならないように）
  記録を回せない・古い記録を片付けられない・錠を見られないときも、書くことと集めることは続ける
  記録を書く所が落ちても（文字にできない・置き場に書けない）前の受け手（`sys.excepthook` など）へは必ず渡す
  掛け始めに失敗した起動は、作りかけの記録を消してから錠を手放す（残すと落ちた起動に数える）
- 保存の置き場は、保存するたびに比べずに `save(…, always={"report_folder"})` で必ず書き、書けたときだけ画面の
  中を替える 同じなら書かない作りにすると、保存が変えた所を見分ける元が古いまま残り、後の別の保存でほかの窓の
  置き場を書き戻す（PR #550 で 3 回） 書いてある中身を見るだけなら `PreferenceStore.stored`（`load` は元を替える）
  部品の名前とスレッドの名前も、頭だけでなく名前の全体で照らす
- 場所は、引用符で囲んだ物は閉じる引用符まで、囲んでいない物はファイルの名前に使えない文字（`"<>|?*`）まで
  伏せる 空白・括弧・アポストロフィ・読点は名前に使えるので止めない（`mask_places`）（`report_masking.mask_record_text`） 場所は空白で止めずに伏せる（`mask_places` 空白を含む名前の後ろを
  残さない） 在るのに読めなかった記録は「なし」にせず「読めなかった記録」に書く
- 画面の止まりの数え方は `sashimono/stall_summary.py` に 1 つ `tools/stall_report.py` は入口だけ
- 保存の窓を初めに開く所は設定の「診断情報を保存する場所」（`Preferences.report_folder` 空は「ドキュメント」）
  保存した所を覚える 台帳の行は読むだけ（`help.diagnostics` と `preferences.report_folder`）

### 起動画面（#526）

`QApplication` を作った直後、編集画面の部品を読む前に、ロゴと版と進み具合の文字の起動画面を出す
（`ui/splash.py`） 待たせているのはほぼ部品の import（2026-11-24 開発の環境で、`QApplication` まで 0.29 秒・
`main_window` の import が温まって 1.66 秒・最初の 1 回 6.69 秒・`MainWindow` を作るのが 0.09 秒）

- **起動画面より前に重い物を読まない** `sashimono.ui` の頭は `MainWindow` を引かれたときに読む（読むと
  `ui` の下のどの部品を読んでも編集画面の部品まで読む） サーフェス形式は `engine/gl_format.py`
  （`engine.gpu` の頭は合成とエフェクトの部品まで読む） `tests/ui/test_splash.py` が別のプロセスで見張る
- 設定の読み手（`ui.workspace`）は重いので、テーマと「起動画面の動き」だけを直に読む（`splash_choices`
  読み手と同じ決まりかを試験が照らす） 既定は `SPLASH_MOTION_DEFAULT` の 1 か所
- ロゴは動かさない import の間は描けないので、段の間で文字を切り替える 設定で切ると「起動しています」のまま
- 前に出し続ける印を付けない 編集画面を出したら `finish` で閉じる 失敗したら `showing_splash` が閉じてから
  投げ直す 復元と素材の確かめの窓は、起動画面を閉じた後に出す
- PyInstaller の起動画面（`pyi_splash`）は使っていない 配布版で、アイコンを押してから起動画面が出るまでを
  測って、1 秒を超えるなら併用を考える

### Issue の書き方（#376）

Issue を書くのは人・AI・並行して動く別のエージェントと複数いる 書く人によって節が
あったり無かったり、ラベルやロードマップへの登録が抜けたりしないよう、**開発者の Issue は
雛形から `tools\new_issue.py` で作る** 白紙から `gh issue create` で作らない

雛形は `docs/issue-templates/` に置く `.github/ISSUE_TEMPLATE/` には置かない
（上の「報告の受け口」 置くと使う人が Discussions を通らずに Issue を作れてしまう
`tests/test_new_issue_tool.py` が、そこに `config.yml` 以外が増えたら落とす）
GitHub の Issue フォーム（`.yml`）を使わないのも同じ理由

| 種類 | 雛形 | 既定の種類のラベル | 必須の節 |
|---|---|---|---|
| 新機能 | `feature.md` | `enhancement` | 一行の目的・今の状態・目標・設定画面に出す項目・確かめること |
| 不具合 | `bug.md` | `bug` | 一行の目的・症状・再現の手順・確かめること |
| 調査・親 | `investigation.md` | `enhancement` | 一行の目的・調べた結果・チェックリスト |

必須でない節は、要らなければ空のまま残してよい 道具が送る前に外す（小さな不具合は
必須の節だけで足りる 雛形を重くして書く人が手で作り始めると、そろえる意味が無くなる）
雛形の中の `<!-- -->` の注意書きも送る前に外す 必須の印はこの注意書きの頭の「必須」で、
道具はそれを読んで確かめる 雛形の節を変えるときは注意書きの印も一緒に直す

```
.venv\Scripts\python.exe tools\new_issue.py draft feature .work\issue.md
.venv\Scripts\python.exe tools\new_issue.py create feature --title "題" --area 編集の土台 --size 中 --milestone 0.2.6 --body-file .work\issue.md --dry-run
.venv\Scripts\python.exe tools\new_issue.py create feature --title "題" --area 編集の土台 --size 中 --milestone 0.2.6 --body-file .work\issue.md
```

`create` が一度に行うこと 1 から 3 のどれかに引っ掛かれば、何も作らずに止まる

1. 必須の節がそろって埋まっているか 空の任意の節は外して知らせる
2. 題と本文に句点が無いか Issue はリポジトリの外なので `tools\punctuation.py` の検査が届かない
   `--fix` を付けると同じ決まりで直し、手元のファイル（リポジトリの中の物だけ）にも書き戻す
   コードの囲みとインラインのコードの中はデータとして見ない 字幕整形の不具合を再現する文や
   ログから句点を消すと、再現できない報告になる 貼った `<!-- -->` もそこでは残す
3. 同じ題の開いた Issue が無いか（やり直しで 2 本作らない 別の物なら `--allow-same-title`）
   並行するエージェントが同じ時に確かめると両方とも通るので、これだけでは重複を防げない
   並行して進めるときは、Issue を作る担当を 1 人（1 つのセッション）に決める
4. ラベル（下の 4 種類）とマイルストーンを付けて、本家（`kagemorikosame/sashimono-edit`）に作る
   手元の gh が fork を既定にしていても本家に作る
5. 公開のロードマップ（プロジェクト 3）に足し、Status を「未着手」、「大きさ」の欄をラベルに合わせる
   欄と選択肢は足す前にすべて確かめる（足した後で止まると Status の無い項目が残るため）
   「大きさ」の欄は、そのときのラベルを写すだけ あとで大きさのラベルを変えたら
   `register` を打ち直して欄を合わせる（作ったり登録したりしている途中には変えない）

止まったときのやり直し方

- **4 で止まった**（gh が失敗した・120 秒で返らなかった） GitHub 側では作られたかもしれない
  `gh issue list --repo kagemorikosame/sashimono-edit --author @me --state all --limit 20` で確かめ
  （閉じられた物も出す 見つからなければ `--limit` を増やす）、作られていれば `.venv\Scripts\python.exe tools\new_issue.py register <番号>` で登録だけを行う
  `--parent` で作った子なら親に付いているかも見て、付いていなければ GitHub の画面で親に付ける
  作られたか分からない間は `create` を打ち直さない（同じ Issue が 2 つできる）
  一覧に無く、作られていないと確かめられたら、原因を直してから `create` を打ち直す
- **5 で止まった**（`gh` に `project` の権限が無いなど） `gh auth refresh -s project` を打ってから
  `.venv\Scripts\python.exe tools\new_issue.py register <番号>` でやり直す
  `GH_TOKEN` か `GITHUB_TOKEN` を使っているときは `gh auth refresh` ではそのトークンが変わらない
  `project` の権限のあるトークンに替えてから打つ
  何度打っても項目は 1 つにしかならない
  既に Status が付いていれば変えない（作業中やレビュー中の物を「未着手」へ戻さない）
  板の API には「空のときだけ書く」が無いので、`register` が終わるまで板の Status は手で変えない
  （空と読んだ直後に変えると「未着手」で上書きされる）
  大きさのラベルがちょうど 1 つでなければ止まる

`--parent` は gh の `issue create --parent` を使う これを知らない古い gh は、作る前に
「知らない引数」で止まる（作りかけは残らない） そのときは gh を上げる

#### ラベル

| 種類 | ラベル | 付け方 |
|---|---|---|
| 種類 | `bug` `enhancement` `決めるだけ` | 必ず 1 つ 雛形の既定と違うときは `--type` |
| 分野 | `編集の土台` `配る準備` `互換: AviUtl` `互換: YMM4` | 必ず決める どれにも当たらない（開発の段取りなど）ときは `--area なし` |
| 大きさ | `小`（半日） `中`（PR 1 本ぶん） `大`（PR 1 本では収まらない） | 必ず 1 つ |
| 状態 | `材料待ち` `本人の手が要る` | 当たるときだけ `--state`（重ねてよい） |

分野と大きさを省けないようにしてあるのは、急いでいる人や AI が付け忘れたまま作るため
`なし` を選ぶのは手間だが、付け忘れと「当たらない」を見分けられる

#### マイルストーンとロードマップ

- マイルストーンは必ず付ける 次に出す版に入れる物はその版、決まっていない物は
  その次の版（あとで動かせる） 付けないと、版ごとの板の見え方から漏れる
- ロードマップの Status は、作ると「未着手」 着手したら「作業中」、PR を出したら
  「レビュー中」、マージしたら「完了」へ動かす（道具が受け持つのは「未着手」まで）
- ロードマップに載せるのは Issue だけで、PR は載せない

#### 親と子に分ける

大きさが「大」の物（PR 1 本に収まらない物）は、1 本にまとめると着手の単位が分からない
`investigation` の雛形で親の Issue にし、チェックリストを着手の単位ごとに子の Issue へ分ける
子は `--parent <親の番号>` で作ると、GitHub の sub-issue として親に付く
`feature` や `bug` を「大」で作ろうとすると、道具がこの分け方を勧める（止めはしない）

#### このプロジェクトの決まりへの言及

雛形に節があるので、埋めるときに次を書き落とさない

- 好みが分かれる所は設定画面へ（新機能の「設定画面に出す項目」 無ければ「なし」と理由）
- 互換層は実物で確かめる（「確かめること」に、実際の配布物で確かめる本数）
- 試験は失敗の仕方を書く（「確かめること」に、壊れたときに使う人に何が起きるか）
- 使う人の報告から起こした物は、元の Discussion へのリンクを冒頭に書く

前からある Issue は書き直さない 新しく作る物から当てはめる

### 色の範囲

扱うのは **SDR の sRGB / Rec.709 だけ** HDR と広色域は今後の課題（Issue #32 で決めた）
新しく色を扱う処理を足すときも、この範囲を前提にしてよい 範囲の外の素材を正しく
扱うふりはしない

色の変換と印は `src/sashimono/engine/colorspace.py` の 1 か所にまとめてある
YUV と RGB の行き来は全部 PyAV（swscale）に任せ、自前の行列やシェーダーは持たない
（2026-10-02 に実装と突き合わせた 変えたらこの表も直す）

| 所 | いまの動き |
|---|---|
| 書き出し | `yuv420p`（8 ビット）へ **BT.709 の行列・リミテッドレンジ**（16〜235）で変換し、ストリームに `color_primaries=bt709` `color_trc=bt709` `colorspace=bt709` `color_range=tv` を書く（`to_bt709` `tag_bt709`） 変換の行列と印は必ず同じ |
| 書き出しの符号化方式 | 画面で選べるのは `h264_nvenc` `h264_amf` `h264_qsv` `libx264` のうちこの機械で開けて 1 コマ書けた物 自動で試す順は NVIDIA → AMD → Intel → CPU で、表示 → 設定… の「エンコーダの優先」で替えられる（控えの作成も同じ） 自動のときは、開けなかったり途中で書けなくなったりしたら次の候補で最初から書き直し、何で書いたかを知らせる AMF には `quality=balanced` と、指定の 1.5 倍の `maxrate` を渡す（`engine/encoders.py` の `encoder_options`） 印はどれにも同じく付く（AMF の選択肢と印は AMD の実機で確かめていない #365） |
| 色の印を外から変える | `color_*` の指定と、`x264-params` などの中の `colorprim` `transfer` `colormatrix` `range` は書き出す前に断る 行列と印が食い違うのを防ぐため |
| 伝達特性の印 | 合成した値は sRGB の曲線だが、印は `bt709` にする 再生ソフトと動画サイトが sRGB の印（`iec61966-2-1`）を扱えないことがあるため（意図した食い違い `colorspace.py` に理由） |
| 読み込み（映像） | 素材の行列の印と範囲の印（`colorspace` `color_range`）に従って RGBA へ変換する 印の無い素材は大きさで見当を付ける（幅 1280 以上か高さ 576 超えは BT.709、それ以外は BT.601） フルレンジ（`yuvj*` など）も印どおりに読む |
| 読み込み（静止画・エフェクトの画像） | 同じく PyAV で RGBA にする ICC プロファイルと PNG の gAMA・cHRM は**読まない**（sRGB とみなす） |
| 控え（プロキシ） | 書き出しと同じく BT.709・リミテッドレンジに変換して印を付ける |
| 合成 | 素材は sRGB のテクスチャ（読むと線形）で受け、半精度の画面で合成し、最後に sRGB の曲線へ戻す 半透明の混ぜ方はプロジェクトの設定（「半透明の重ね合わせはプロジェクトの設定」） エフェクトはいつも線形で計算する |
| プロジェクトの `color_space` | `rec709` を保存するだけで、描画も書き出しも読まない（将来 HDR を足すときの置き場） |

範囲の外の素材（いまの動き 直すときはここを消す）

- **HDR（PQ / HLG）と BT.2020** 変換はしないが、見分けて知らせる 行列だけ BT.2020 で変換し、
  伝達特性と原色は変換せずに SDR として出すので、白っぽく褪せて見える トーンマッピングは無い
  控えには、中身は PQ / HLG のままなのに `bt709` の印が付く（原本の見え方とは揃っている）
  - 見分けは素材の印だけで行う 読み込みの調べ（`probe.py`）が伝達特性（`color_trc`）と原色
    （`color_primaries`）を `VideoStreamInfo.color_transfer` `color_primaries` に覚え、保存もする
    `smpte2084`（PQ）と `arib-std-b67`（HLG）は HDR、原色の `bt2020` は広色域と呼ぶ
    （`VideoStreamInfo.color_outside_sdr`） 印の無い素材は推し量らない
  - 読み込んだときに 1 度だけ窓で知らせる（`ui/hdr_notice.py` まとめて読み込んだ分は 1 つの窓
    同じファイルはその窓を閉じるまで 2 度出さない） 設定の「HDR の素材を読み込んだら知らせる」
    （`Preferences.hdr_notice` 既定は入）と、窓の〔次から知らせない〕で切れる
  - 素材一覧の行には設定に関係なく印（`HDR（PQ）` など）を付け、補足に白っぽく出る訳を書く
  - 印を覚える前に保存した作品の素材は、印が無いものとして開く（描き方は同じで、知らせが出ないだけ）
- **10 ビット以上** 読むときに 8 ビットへ落とす 書き出しも 8 ビット（`yuv420p`）だけ
- **広色域の静止画**（Display P3 の写真など） ICC を読まないので sRGB として出る

### コード署名の方針と、通信する所の一覧

配る exe には SignPath Foundation の無料のコード署名を使う予定（Issue #255） 最初の申し込みは、まだ広く知られていないという理由で通らなかった（2026-10） 知られるようになったら申し込み直すので、方針のページと通信の表はこのまま保つ
条件として [docs/code-signing-policy.md](code-signing-policy.md) を公開する（決まった文言・役割・
個人情報の扱い Wiki にも同じ物を写す） 審査は英語なので英語の節が大本で、日本語の節をそろえる

- **外と通信する所を足す・変えるときは、同じ PR でこのページの表を直す**（いつ・どこへ・何を送るか・
  どう切るか） 書いていない通信があると、署名の条件（利用者のプライバシーに関わる機能を明示する）に
  反し、署名を打ち切られることがある
- 通信する機能は、利用者が切れるようにする（好みが分かれる所と同じく `表示 → 設定…` へ出す）
  既定で入っている通信は、いまは更新の確かめだけ

### 自動更新の仕組み

配った zip（`Sashimono.exe`）は、自分で新しい版へ入れ替わる（Issue #36 設計は計画書の F-12）
部品は `src/sashimono/update/`（Qt を読まない）と、画面の側の `ui/updates.py`

| 段 | すること | 場所 |
|---|---|---|
| 確かめる | 起動して 3 秒後に裏で、目録（`update.json`）と署名（`update.json.sig`）を固定の URL から読む REST API は叩かない 数時間に 1 回まで 失敗は黙る | `update/check.py` |
| 信じる | 埋め込んだ公開鍵（2 本）のどちらかで署名が通ったときだけ中身を読む **公開鍵が入っていない版は何もしない** | `update/signing.py` |
| 落とす | 転送を追う 行き先は `github.com` と GitHub の CDN だけ（下の注） 大きさと SHA-256 を目録と照らす | `update/fetch.py` |
| 置く | 今の版のフォルダの隣（`Sashimono.new`）へ展開し、中の `build-info.json` の版と Python の ABI を目録と照らす | `update/package.py` |
| 入れる | 本人の合図（〔今すぐ再起動して入れる〕か〔次の起動で入れる〕）で、本体の外の PowerShell が改名で入れ替える | `update/swap.py` |
| 戻す | 入れた版が 2 回続けて窓を出せなければ前の版へ戻す メニュー〔ヘルプ〕→〔前の版に戻す…〕でも戻せる | `update/swap.py` |

- 固定の URL は `links.py` の `STABLE_MANIFEST_URL`（`releases/latest/download/update.json`）と
  `BETA_MANIFEST_URL`（`releases/download/beta/update.json`） **配った版が読み続けるので変えない**
- 転送先は計画書では `objects.githubusercontent.com` だったが、2025 年から GitHub は
  `release-assets.githubusercontent.com` へ転送している（2026-10-02 に実物の転送先を見て確かめた）
  両方を許す（`fetch.py` の `ALLOWED_HOSTS`）
- 目録の形（`schema` `version` `minimum` `python_abi` `notes_url` `package{url size sha256}`）は契約
  キーを消したり意味を変えたりしない 足すのは自由（古い版は知らないキーを読み飛ばす）
  形を大きく変えるときは `minimum` を上げ、古い版には配布のページを案内させる
- 入れ替えは同じ親の下の改名だけ（`Sashimono` → `Sashimono.previous`、`Sashimono.new` → `Sashimono`）
  親に書けない場所（`Program Files`）では入れ替えず、配布のページを案内する 既定の置き場は
  `%LOCALAPPDATA%\Programs\Sashimono`（zip の README に書いてある）
- 入れ替え係は Windows に入っている PowerShell 5.1 に、`swap.py` の台本を毎回書いて渡す 別の
  実行ファイルを作らないのは、Python を積んだ物をもう 1 つ配り、それ自身も入れ替える羽目になるため
  場所は環境変数で渡す（日本語の名前でも化けない） 走り始めた印を見てから本体を終える
  （台本の実行を止めた会社の機械で、本体だけ消えて誰も起こし直さない、を防ぐ）
- 新しい版は窓を出したところで印のファイルを書く（`app.py` の `mark_started`） 書かずに落ちたら
  入れ替え係が数え、2 回続けば `Sashimono.failed` へよけて前の版を起こす 戻した版は次から飛ばす
- 編集・書き出し・AI の作業・字幕起こしの途中では再起動しない（`MainWindow.update_blockers`）
  AI の側は会話・環境の導入・部品の自動更新を分けて見る（`ChatPanel.responding` `setting_up`
  `updating_parts`） 前の 2 つは理由を言い分けて断る 部品の自動更新は本人が頼んだ物ではなく
  数十秒で終わるので断らず（`MainWindow.update_waits`）、終わりの知らせ（`ChatPanel.parts_settled`
  失敗も含む）で入れ替えへ進む（`UpdateController.resume_waiting` #528） 〔入れる前に尋ねる〕が
  入っていれば進む前にもう一度尋ねる（待つ間に編集を続けている人の画面を急に消さない）
  待つ間に会話を始めたら今の文言で断り、選び直したら待つのをやめ、窓を閉じたら進まない
  待つのは選んだ版で、待つ間に別の版へ変わったら進まない
  渡してよいかの見直しは入れ替え係へ渡す 1 か所（`UpdateController._hand_over`）にまとめ、
  落とす側の錠（`STAGE_LOCK`）を押さえてから行う 尋ねる窓や保存の確認の間も画面の時計は回り、
  部品の自動更新・会話・ほかの窓の落としや入れ替え係が始まるため 見直すのは断る作業と待てる
  作業・入れ替え係の錠・選んだ版の 3 つ そこから入れ替え係が走り出すまでは画面の時計を回さない
  起動の頭の入れ替え（`apply_on_start`）も同じ錠を押さえる 落とす側（`prepare`）と置き場の
  片付け（`settle`）は、落とす側の錠を取ってから入れ替え係の錠を見る（取る前に見ると、見た後に
  起きた入れ替え係を見逃す） 錠を作れない所では起動を止めず、入れ替えも片付けもしない
  待っている間は右下のボタンにも出す（ステータスバーの文言はほかの知らせに上書きされる）
  書き出しなどほかの窓が開いている間はその窓の中で進まず、閉じてから進む 尋ねる窓を出す前と
  新しい頼みを見る前に、前の待ちをやめる
  保存していない変更は、入れ替え係を起こす**前に**尋ねる 取り消されたら起こさない
  （先に起こすと、迷っている間に入れ替え係が待つのを諦めて今の版を起こし、本体が 2 つ動く）
- Release の workflow は組み立て（依存を入れる 書く権限なし `persist-credentials: false`）と
  下書きへ上げる（依存を入れない `contents: write`）をジョブで分ける 依存のどれかが悪さをしても、
  リリースを書き換えられるトークンに届かない
- 本人の持ち物（設定・スクリプト・テンプレート・入れた実行環境）はフォルダの外にあるので消えない
  （下の「更新で消えない置き場」） exe の隣の `scripts` に置かれた物は、入れ替える前に新しい版へ写す
  （`carry_user_files`） 前の版へ戻すときも、戻る先の版へ写す（戻すと今の版は `.previous` へ回り、
  次に新しい版を入れたときに消える）
- Python が上がる版（`python_abi` が変わる）では、入れてある字幕起こしと AI 連携の環境が読めなくなる
  入れる前の確認でそう言い、入れた後は導入先を読まずに「入れ直してください」と出す
  （`runtime.stale_runtime` 導入先の `.python-abi` に機能ごとの ABI を書いておく） 消しはしない
  確認には、入れ直しが要る機能と、落とし直す大きさと時間の目安を添える（`update/reinstall.py`）
  大きさは今の導入先を実際に測る（入れ直すと同じ物をもう 1 度落とす） 1.5 秒で測り終えなければ
  （時計はファイル 1 つごとに見る 1 つのフォルダに数万のファイルがあっても窓を固めない）
  機能ごとの目安（`FeaturePack.size_mb`）を使い、目安だと書く 時間は 100 Mbps と 20 Mbps の 2 つで出す
  配布のページから手で入れ替えるよう案内するとき（自動では入れ替えられない置き場・`minimum` より
  古い版）も、手で確かめた窓に同じ案内と exe の隣の `scripts` の注意を添える
- 古い形式のプロジェクトを今の形式で上書きする前に、横へ `名前.sme.bak` を残す
  （前の版へ戻した人が、上げる前の作品を開けるように）
- 好みは `Preferences` の `update_check`（起動時に確かめる 既定は入）・`update_beta`
  （ベータも受け取る 既定は切）・`update_confirm`（入れる前に尋ねる 既定は入 切ると次の起動の頭で入れる）
  確かめるのを切れば今の版に留まる（〔ヘルプ〕→〔更新を確かめる…〕で手で確かめられる）
  exe の隣の `scripts` の扱いは `scripts_move`（自動で移す 既定・尋ねる・何もしない 下の「exe の隣の
  `scripts`」）

設定を切り替えたときの、待っている版（落として展開した版）と次の起動の予約は、次の表で
決める 画面で切り替えたとき（`UpdateController.apply_preferences`）も、起動の頭
（`apply_on_start`）も同じ `update.flow.reconcile` を通すので、どの向きに切り替えても
「今の好みで初めから決めた形」にそろう 予約には 2 種類ある 本人が〔次の起動で入れる〕を
選んだ物（`apply_chosen`）と、尋ねない設定が自動で付けた物

| 設定 | 向き | 待っている版 | 本人が選んだ予約 | 自動の予約 |
|---|---|---|---|---|
| 起動したときに確かめる | 入 → 切 | 残す（手で入れられる） | 外す | 外す |
| 起動したときに確かめる | 切 → 入 | 残す | （外れたまま 選び直す） | 尋ねない設定なら付ける |
| 入れる前に尋ねる | 入 → 切 | 残す | 残す | 付ける（次の起動の頭で入れる） |
| 入れる前に尋ねる | 切 → 入 | 残す | 残す | 外す |
| ベータ版も受け取る | 入 → 切 | 先行版なら外す（ボタンも下げ、置き場も片付ける） 正式版なら残す | 先行版なら外す | 先行版なら外す |
| ベータ版も受け取る | 切 → 入 | 変えない（次の確認でベータを読む） | 変えない | 変えない |

- 先にベータの決まり、次に確かめるかの決まり、最後に尋ねるかの決まりの順に当てる
  （ベータを切った人に先行版を入れない 確かめるのを切った人には何も予約しない）
- 入れ替えに失敗した版（結果のファイルに失敗が書かれた・入れ替え係を起こせなかった）は、
  尋ねない設定でも自動では予約し直さない（`auto_blocked` 起動のたびに失敗し続けて待たされない）
  本人が〔新しい版を入れる…〕から選べば入れる
- 窓を何枚開いていても、更新は 1 つずつ進める 落として展開する間は `update\stage.lock`
  （窓が持つ）、入れ替え係が走る間は `update\swap.lock`（PowerShell が誰にも開かせずに持つ）
  ほかの窓が進めている間は、落とさず・入れ替え係を起こさず、「この窓を閉じれば入れ替わる」と知らせる
  入れ替え係が走っている間に起動したら、画面を出さずに終わる（入れ替え係が新しい版を起こす）
  入れ替え係の台本と結果は起こすたびに別の名前にし、走っている間は結果を読まない
- 改名が断られて元の名前へも戻せないときは、前の版を `.previous`（戻すときは `.rolling`）から
  直に起こし、次の起動でフォルダの名前を戻すよう案内する 空の場所を起こして何も出ないままにしない
- 別の Python 向けに残った機能は、名前の上で入っていても動かせない扱いにする（`PackStatus.ready`）
  片方だけを入れ直すと導入先は読まれるので、もう片方を古い拡張モジュールのまま動かさないため
- 配る zip の確かめ（`tools/build_package.py`）は、配布版の exe の中で、使い捨ての鍵と見本の
  リリースを使って署名・照合・展開・PowerShell の入れ替えまでを通す（自己診断の「自動更新」）
  ネットワークへは出ない 試験も同じで、取り口は偽物（`MemoryTransport`）
  予行は本体の作業場所をインストール先にして入れ替え係を起こす（下の教訓）

#### 入れ替えの教訓（#279）

0.2.0 までの版は、使う人の機械で入れ替えが毎回「今の版のフォルダを動かせなかった」で失敗した
試験と自己診断の予行は通っていた 分かったことと、そこから決めたこと

- **入れ替え係は版をまたぐ契約** 入れ替え係を起こすのは今の版、入れ替えた後に起こされるのは
  新しい版 今の版の中の台本を使うと、台本を直しても 1 つ前の版からの更新には効かない
  0.2.1 から、zip に台本（`_internal/sashimono-update-helper.ps1`）を積み、`build-info.json` に
  受け渡しの版（`swap.SWAP_CONTRACT`）と場所を書く 入れ替える側は、受け渡しの版が自分と同じ
  ときだけ、確かめて展開した新しい版の台本を写して走らせ、合わない・無いときは自分の台本に戻す
  環境変数の名前・結果の言葉・錠の持ち方を変えたら受け渡しの版を上げる 起こされた側
  （新しい版）も契約の一部で、入れ替え係が錠を持ったまま窓を待つことを知っていなければならない
  （起動できた印の場所か `SASHIMONO_UPDATE_RELAUNCHED` があれば、錠を見ても終わらない）
- **作業場所と開いたハンドルで改名が断られる** Windows は、どれかのプロセスの作業場所になって
  いるフォルダの名前を変えさせない Explorer やショートカットから起こした本体は作業場所が
  インストール先で、それを受け継いだ入れ替え係が自分で改名を断らせていた 入れ替え係は
  更新の置き場で起こし（`launch` の `cwd`）、台本の頭でも作業場所を移す 本体は配布版だけ、
  起動の頭で作業場所がインストール先の中なら利用者のホームへ移す（開くプロジェクトの引数は
  先に絶対の場所にする） 起こし直す版の作業場所も利用者のホーム 断っているプロセスは
  名前を出せない（作業場所だけ持つプロセスは Restart Manager に出ない）ので、表示には
  よくある例（Explorer・ターミナル・ウイルス対策）を書き、同じわけで 2 回続けば手で
  入れ替える手順と配布のページを出す
- **確かめは本物の起こし方の条件で** 一時のフォルダで台本だけを走らせる試験は、本体が
  どこから起こされたかを作らない 試験（`tests/update`）・自己診断の予行・clean-machine の
  CI（本物の exe を、作業場所をインストール先にして起こし、入れ替えて窓を出すまで）の
  どれにも、作業場所をインストール先にした条件を入れてある 新しい条件を見つけたら、
  直す前に 3 つに足す

0.2.0 までの版から 0.2.1 への更新には、この直しが効かない（古い版は自分の台本を使う）
古い版の利用者は、本体を作業場所がインストール先でない形で起こしてから更新するか、
配布のページから zip を入れ直す 一度失敗して `Sashimono.new` が残った人は、本体を閉じて
`Sashimono` → `Sashimono.previous`、`Sashimono.new` → `Sashimono` と名前を変えれば入れ替わる
`release.py` は目録の minimum を既定で 0.2.1（`OLDEST_SWAPPABLE`）にする 古い版は自動で
入れようとせず（失敗すると分かっている入れ替えを試さず）、最初から配布のページを案内する
（`check.py` の `MANUAL`） `--minimum` を付け忘れても守れるよう既定にし、0.2.1 より下げる指定は
打った時点で断る（署名まで進んでから気付くと、古い版が失敗する目録を公開しかねない）

### 更新で消えない置き場

本人が作った物・入れた物の置き場と、更新で残るか（Issue #244 2026-10-05 にコードを読んで確かめた）
置き場の名前は `core/userdirs.py` の 1 か所から取る（4 章の「本人の置き場の名前は 1 か所」）
新しく本人の物を書く所を足すときは、ここに行を足し、インストール先（exe の隣）には書かない

| 持ち物 | 置き場 | 決めている所 | 自動更新 | 手で入れ替える |
|---|---|---|---|---|
| 設定・画面配置・ショートカット・新規作成の雛形 | `%APPDATA%\Sashimono`（`preferences.json` `workspace.ini` `shortcuts.json` `project_presets.json`） | `ui/workspace.py` `ui/project_presets.py` | 残る | 残る |
| エフェクトのプリセット（`.smep`） | `%APPDATA%\Sashimono\presets` | `core/io/presets.py` | 残る | 残る |
| エイリアス（右クリックの〔追加〕に並ぶ自分のクリップ `.smea`） | `%APPDATA%\Sashimono\aliases` | `core/io/aliases.py` | 残る | 残る |
| 置いた言語パック（`.json` か、それを入れたフォルダ #578） | `%APPDATA%\Sashimono\languages` | `core/i18n.py` の `pack_root` | 残る | 残る |
| 自分で足すテンプレート（`.exa` `.exa2` `.object` `.exo` `.exo2` `.ymmt`） | `%APPDATA%\Sashimono\templates` | `compat/catalog.py` の `default_template_roots` | 残る | 残る |
| スクリプト | `%APPDATA%\Sashimono\scripts` | `compat/aviutl/catalog.py` の `default_script_roots` | 残る | 残る |
| 退避・保存前のバックアップ | `%LOCALAPPDATA%\Sashimono\recovery` `backups`（設定で別の置き場も選べる 下の注） | `core/io/recovery.py` `ui/backup_settings.py` | 残る | 残る |
| キャッシュ（波形・サムネイル・控え） | `%LOCALAPPDATA%\Sashimono\cache` | `engine/cache/store.py` | 残る | 残る |
| 入れた字幕起こし・AI 連携 | `%LOCALAPPDATA%\Sashimono\runtime` | `runtime.py` の `runtime_target_dir` | 残る（Python が上がる版では読めなくなる 消しはしない） | 同じ |
| 字幕起こしのモデル | `%USERPROFILE%\.cache\huggingface\hub`（`HF_HOME` があればその下） | `asr/environment.py` | 残る | 残る |
| 自動更新の覚え書き | `%LOCALAPPDATA%\Sashimono\update` | `update/state.py` | 残る | 残る |
| AviUtl2 の `Script` `Alias` `Plugin` と `.aux2` `.mod2` | `%PROGRAMDATA%\aviutl2` | 読むだけ | 触らない | 触らない |
| YMM4 のアイテムテンプレート | `%LOCALAPPDATA%\YukkuriMovieMaker\ItemTemplate` | 読むだけ | 触らない | 触らない |
| exe の隣の `scripts` に置いた物 | インストール先の中 | `update/portable.py` | 新しい版へ写す | **消える**（起動したときに `%APPDATA%` 側へ移す） |

- 退避とバックアップの置き場は設定（#271）で本人が選べる 選んだフォルダの下の `Sashimono` を使う
  選べないのはインストール先（exe の隣）の中と書けない場所（既定へ戻すときも確かめる）
  （`ui/backup_settings.py` の `folder_refusal`） 同期フォルダとネットワークの場所は確かめてから使う
  選んだ置き場へ書けないときは、その起動の間は既定の置き場へ書いて知らせ、落ちた作業は
  両方の置き場と、前に退避を書いた置き場（既定の置き場の `places.json` に覚える）から探す 〔バックアップのフォルダを開く〕も同じ置き場を探し、置き場を変える前の控えへたどれる 窓ごとの錠（`open`）は動かさない（同じ機械の窓どうしが同じ所を見るため）
- Sashimono が本人の退避とバックアップを消す道は下の表ですべて（#271 で総点検した）
  どの道も次の 2 つを守る 道を足すときは表に行を足し、`tests/ui/test_deletion_paths.py` に試験を足す
  - (a) 確かめに出した物か、はじめから消すと決めて知らせる決まりの物しか消さない
    確かめで見せた数と、実際に消える数が一致する
  - (b) 新しい物を書けたことを確かめてから古い物を消す（失敗すると何も残らない順番にしない）
  - 退避と控えとして読む・数える・消すのは、Sashimono が付けた名前の形に合う物だけ
    （退避は起動ごとの番号 `uuid4().hex`、控えのフォルダは `<名前>-<要約 10 桁>`、控えは
    `<時刻>-<連番>.sme`） 設定で選んだフォルダの下には必ず Sashimono 専用のフォルダ
    （`Sashimono`）を挟み、その中だけを使う 本人が同じ名前のフォルダに置いた物には触らない
  - 控えは一時の名前（`.<時刻>-<乱数>.copying`）へ写し終えて大きさを確かめてから、最後の
    名前へ排他で置く 一時の名前の物と中身の無い控えは世代に数えない（消しもしない 一時の物は
    写し始めて 1 時間たってから片付ける）
  - 途中の 1 件を消せなくても止めずに続け、消せた物と消せなかった数の両方を知らせる
    （途中で例外を上げると、それまでに消した物が知らされない） 退避は中身を先に消し、
    中身を消せなければ何も消さない 中身を消せた後のメモや錠は、消せなくても「消せた」とする

| 道 | いつ | 消す物 | (a) 消してよい訳 | (b) 順番 |
|---|---|---|---|---|
| 世代の入れ替え | 上書き保存 | そのプロジェクトのいちばん古い控え 1 本まで（`backup_before_save` の `most=1`） | 決まり（1 本作って 1 本消す 設定の説明に書く） 世代数を超えていても 1 本より多くは消さない | 新しい控えを書き終えてから |
| 世代数を詰める | 設定の OK（世代数を減らした・入れ直した・置き場を変えた） | 当てる先の置き場（選んだ置き場と既定の置き場）で世代数を超えた控え | 見せた一覧（`plan_prune`）そのものを OK のときに消す 数は一致 | 残す控えは既にある |
| 容量の上限を入れる | 設定の OK（上限を入れた・下げた・置き場を変えた） | 古い控え・勧めた落ちた作業 | 見せた一覧（`plan_trim` 世代数で詰める分を引いて立てる）そのものを消す 当てる時に計画を立て直さない | 各プロジェクトのいちばん新しい控え・今の退避・勧めていない落ちた作業は消さない |
| 容量の上限 | 上書き保存の後・起動して復元を尋ねた後 | 同上 | 決まり（上限を入れるときに確かめてある） 消した物をステータスバーで知らせる この起動で初めて勧めた落ちた作業は候補から外す（〔あとで決める〕を選んだ直後に消さない） | 新しい控えを書き終えてから 各プロジェクトのいちばん新しい控えは消さない |
| 残った退避の日数 | 起動して復元を尋ねた後 | 勧めた印のある落ちた作業のうち日数を過ぎた物 | 決まり（既定は片付けない） 数を知らせる 一度も勧めていない物は消さない 日数は退避した時刻と初めて勧めた時刻（印の時刻 付け直さない）の遅い方から数える 古い退避を初めて見せた起動では消さず、日数を過ぎてもう 1 度勧めた後に消す | 消すだけ |
| 保存したら退避を消す | 上書き保存・名前を付けて保存 | この起動の退避 | 守る物がプロジェクトのファイルへ移った | プロジェクトを書けてから（書けなければ消さない） |
| 閉じる | 窓を閉じる | この起動の退避 | 保存したか、捨てると本人が選んだ後 | 同左 |
| 置き場の切り替え | 設定の OK | この起動の退避（前の置き場に書いていた物） 前の置き場に前からある退避と控えは移さず、消さない | 同じ作業を新しい置き場へ写した | 新しい置き場へ書けてから前を閉じる 書けなければ前のまま |
| 書けなかったときの戻し | 退避の途中で選んだ置き場へ書けない | 選んだ置き場の退避 | 同じ作業を既定の置き場へ写した | 既定の置き場へ書けてから前を閉じる 既定にも書けなければ前のまま |
| 復元 | 復元の窓で選ぶ | 元の落ちた作業 | 同じ作業をこの起動の退避へ写した | 写せてから捨てる 写せなければ残す |
| 復元の窓で捨てる | 復元の窓で〔破棄〕 | 選んだ 1 件 | 本人が選んだ | 消すだけ |
| 中身の無いメモ | 復元の検索 | 中身の無い退避のメモと印 | 守る中身が無い | 消すだけ |

- 覚えた置き場の一覧（`places.json`）から置き場を忘れるのは、`recovery`・`backups`・各プロジェクトの
  控えのフォルダの一覧を読めて、退避も控えも無いと確かめられたときだけ 消すのは本人の物ではなく一覧だけ
  控えだけが残る置き場は忘れない 一覧を読めない（権限・回線の一時的な失敗）ときと、ドライブごと
  見えないときも、空とは見なさず覚えたままにする
- 退避とバックアップの置き場で、読んでから書き戻す所と、違う設定の窓が同時に動いたときの扱い
  （#271 で総点検した 足すときは行を足す）

| 所 | 読んでから書き戻すか | 同時に動いたとき |
|---|---|---|
| 覚えた置き場の一覧 `places.json`（`remember_root` `forget_empty_roots`） | する | 読んでから置き換えるまでを錠 `places.lock`（窓の錠と同じ `try_hold`）で守る 2 秒待っても取れなければ上げ、窓は次の退避のときに覚え直す |
| 退避のメモ `<起動>.json` | しない（その起動だけが書く） | 仮のファイルの名前を書き手ごとに別にして置き換える |
| 勧めた印 `<起動>.offered` | しない | 排他作成（`"xb"`） 先に作った方の時刻が残る |
| 控え `backups/<プロジェクト>/<時刻>-<連番>.sme` | しない | 一時の名前（書き手ごとに別）へ写し終えてから、最後の名前へ排他で置く（Windows は `rename`、ほかは `link`） 世代の入れ替えで 2 つの窓が同じ古い控えを消しに行っても、無ければ飛ばす |
| 容量の上限・日数の片付け | 一覧を作ってから消す | 消すのは一覧の物だけ ほかの窓が先に消していれば飛ばす 一覧を作った後に増えた物は消さない |
| 設定 `preferences.json` | しない（その窓の設定を丸ごと書く） | #271 の前からの作り 窓ごとの設定を書くので、後から書いた窓の設定が残る |
- テンプレートは読むだけで、Sashimono が書く所は無い 棚へ足すのは本人が `templates` へ置いた物
- `.exa`（AviUtl のエイリアス）は読むだけで書き出さない Sashimono のエイリアスは `.smea` で、
  `%APPDATA%` の側に保存する どちらもインストール先には書かない

### exe の隣の `scripts`

配布版の `Sashimono.exe` の隣の `scripts` は、**読む置き場として残す** 前の版の案内どおりそこへ
置いた人がいて、読むのをやめるとその人のスクリプトが更新の前から使えなくなる
ただし勧める置き場は `%APPDATA%\Sashimono\scripts`（〔互換〕→〔スクリプトフォルダを開く〕）

- 自動更新は入れ替える前に新しい版へ写す（`carry_user_files`） 前の版へ戻すときも戻る先へ写す
  **本人の物は今の版の側が正** 同梱の物は写さない
  - 戻すとき 戻る先の `previous` に更新する前の古い中身が残っていれば、今の側で上書きする
    （直した中身を飛ばすと、戻した版に入らず、次の自動更新で `.previous` ごと消える PR #245 の
    Codex の指摘） 上書きで消える古い中身は取っておかない（本人が直す前の物で、直した側が正）
    今の側で消した物は `previous` から消さない（消すのは取り返しが付かず、残っても読まれるだけ）
  - 新しい版を入れるとき 入れ替え先は展開したばかりで、在る物はすべて新しい版の同梱物 同梱物は
    新しい版の物を残す **束（移す側と同じ `portable.bundles`）で振り分ける** 束の中に新しい版の
    同梱物とぶつかる物（同じ名前で中身が違う、またはモジュールの名前が同梱物と重なる）が 1 つでも
    あれば、束ごと `%APPDATA%\Sashimono\scripts` へ写す（`%APPDATA%` が後に読まれて勝つので、
    使われる物が変わらない 効果だけ新しい版へ、モジュールだけ `%APPDATA%` へ、と割れると、効果が
    自分のフォルダの新しい版の同梱モジュールを読んで描画が変わる PR #245 の Codex の指摘）
    `%APPDATA%` にも同じ名前の別の物があれば、どこへ写しても束が割れるか本人の物が落ちるので、
    入れ替えを止めて知らせる（手で片付けてもらう） 止めるときは `%APPDATA%` へ写した物を外す
    （`%APPDATA%` は今の版でも読まれる） `%APPDATA%` へは置き換えずに置く（確かめた後に置かれた物を残す）
  - 写した物は、本来の名前を付ける前に元と照らす（写している間に書き換わった物を置かない）
  - **1 つでも写せなければ入れ替えない**（`CarryError` PR #245 の CodeRabbit の指摘） 写せないまま
    入れ替えると、本人の物は次の更新で消える版（`previous` か `.new` へよけた側）にだけ残る
    全部を試してから、写せなかった物を並べて知らせる 画面からの入れ替え・戻すは入れ替え係を
    起こさずに止める 起動の頭の入れ替えは今の版で起動し、窓を出した後に 1 度、窓を塞がずに
    知らせる（`UpdateState.pending_notice`） その版は本人が選ぶまで自動では入れない（`auto_blocked`）
    落として確かめた `.new` は完全な新しい版なので残す（直してから選べば落とし直さない） 写せた物は
    今の版の本人の物と同じ中身なのでそのまま置く 作業用の写し（`.moving`）は片付ける
  - 起動したときに移す（`portable.py`）は元を消さずに写せなかった物を数えて知らせる 移せなかった
    物は exe の隣に残り、今までどおり読まれるので止める物は無い
- zip を手で展開し直してフォルダごと入れ替えると消える（元のフォルダへ上書きで展開するだけなら残る）
- そこで、起動したときに `%APPDATA%\Sashimono\scripts` へ移す（`UpdateController.offer_script_move`
  起動の 3 秒後 `start_updates` の中） 好みは `Preferences.scripts_move`
  自動で移す（`auto` 既定 利用者の決定）・移すかを尋ねる（`ask` 同じ物は 1 度だけ）・何もしない（`off`）
  どれでも〔互換〕→〔exe の隣のスクリプトを移す…〕から移せる
- 移す決まり（`update/portable.py`）
  - 同梱の物（`BUNDLED_SCRIPT_FILES` 今は直下の `README.txt` だけ）は移さない 配る zip の `scripts` に
    物を足したら、ここにも足す（`tests/update/test_portable.py` が `build_package.assemble` と照らす）
  - **束（一緒に動く物）で移すか、束で残す** 束は置き場の直下のフォルダ 1 つ（中の階層ごと）と、
    直下に置かれたファイル全部（同じフォルダを分け合う）の 2 種類（`bundles`）
    スクリプトはモジュール（`.lua` `.mod` `.mod2` と DLL）を自分のフォルダ → 置き場の直下 →
    1 段下 → 深い所の順に探す（`compat/aviutl/runtime.py` の `_find_module`） 効果だけ移して
    モジュールを残すと、移した先の同じフォルダの別のモジュールが先に見つかり、更新しただけで描画が
    変わる（PR #245 の Codex の指摘）
    - 移し先に同じ名前で中身の違う物があれば、その束は一式残す 中身が同じ（バイト列が同じ）なら
      衝突ではないので一式移す（移す側の重なった物は消すだけ）
    - 束の中のモジュールの名前が、移し先のどこか（どの深さでも）に、同じ場所・同じ中身でない形で
      あれば一式残す 名前で探すので、移した後にどちらが先に見つかるかが変わりうる
    - 残した束と同じ名前のモジュールを持つ束も残す（たどって広げる） 片方だけ移すと、exe の隣の
      中で決まっていた勝ち負けが置き場の順（exe の隣が先）で決まるように変わる
    - ほかにスクリプトが同じフォルダから読む物は無い（2026-10-05 に確かめた） `obj.load` の画像と
      動画は未対応、`--file` は利用者が選んだ絶対の場所、フォントは名前で引く DLL のモジュールが
      隣の DLL を読む場合も、束で動かすので崩れない
  - 別の名前で写すことはしない 別の名前にするとスクリプトの名前（`aviutl:相対の場所:名前`）が
    変わり、同じ物が棚に 2 つ並ぶ
  - 束を一式、移し先と同じドライブの作業用のフォルダ（`%APPDATA%\Sashimono\.scripts-moving-<番号>`
    置き場の外なので途中の物は読まれない）へ写し、元と中身を照らす 全部そろってから移し先へ名前を
    付け替えて確定し、確定し終えてから元を消す（`_place_bundle` PR #245 の Codex の指摘）
    - 写す途中・確定の途中で失敗したら、確定した分を移し先から外し、作業用を片付ける 元には触らない
      束が 2 つの置き場に割れると、相対で読む物（モジュール・画像）が別れて描けない
    - 確定の途中で落ちても元は消していない 移し先に入った分は元と同じ中身なので、次の起動で
      「同じ中身」と見て束ごと移し直す
    - 確定の前に「この束をこれから置く」記録（`%APPDATA%\Sashimono\scripts-move.journal.<番号>.json`
      置く物の相対の場所と中身のハッシュ）を書いて読み戻し、確定して元を片付け終えたら消す 書けなければ
      その束は移さない 次に錠を取ったら（よけた元を戻した後に）記録を見て、元が全部 exe の隣に
      残っていれば（元を片付け始める前に止まった）、移し先にあって記録のハッシュと同じ物だけを外して
      巻き戻す 落ちた後に元を書き直すと、移し先の古い写しが後に読まれて書き直した中身を隠し続ける
      ため（PR #245 の Codex の指摘） 元を片付け始めていた（一部の元が無い）なら外さない（移し先に
      一式そろっている 一部を外すと束が割れる）
    - 元を消す段で一部を消せなくても、移し先に一式そろっていて、後に読まれる `%APPDATA%` が勝つ
      消せなかった物は数えて知らせる
    - **移すのは 1 つずつ** `%APPDATA%\Sashimono\scripts-move.lock`（自動更新の `stage.lock` と同じ
      `core.io.locks` の錠）を持って移す 取れなければ何もせず次の起動へ回す 持ち主が落ちた錠は
      次に取るときに片付く 錠を取れたら、落ちた起動の作業用のフォルダも片付ける
      2 つの Sashimono が同じ束を同時に移すと、片方の写しを当てにしてもう片方が元を消し、最初の方の
      巻き戻しで写しが外れて両方の置き場から失われていた（PR #245 の Codex の指摘）
    - 巻き戻しで外すのは自分が名前を付けて置いた写しで、しかも元が exe の隣に残っているときだけ
      （錠を持たない古い版の移しと重なっても、当てにされた写しを外さない）
  - 移すのは裏のスレッド 一覧を作る（scripts 全体を辿る）ところから裏で行い、尋ねる設定のときだけ
    一覧を画面の側へ返して尋ね、答えを受けてから裏で移す 知らせとスクリプトの読み直しだけ画面の側
    （大きな配布物で編集画面を固めない） 移している途中でアプリを閉じても待たせない 元は確定し
    終えてから消すので失われない 移している間は〔今すぐ再起動して入れる〕〔前の版に戻す〕を断る
    （写す側と移す側が同じファイルを同時に触る） 入れ替え係が走っている（`swap.lock`）間は移さない
  - 元は消す代わりに、exe の隣のフォルダの作業用の場所（`.scripts-removing-<番号>` 同じドライブ
    なので名前の付け替えだけ 置き場の外なので読まれない）へよける よけた物は外のエディタや同期
    ソフトが元の場所へ書いても変わらないので、よけた物を移し先と照らし、全部一致したら消す
    1 つでも違えば（よける前に書き換わった）、または元の場所に新しい物が現れたら、よけた物を戻し、
    移し先へ置いた写しを外して束を元の側に戻す（移し先の方が後に読まれて勝つので、古い写しを残すと
    書き換えた中身が使われなくなる 次の起動で改めて移す PR #245 の Codex の指摘） 照らしてから
    消すまでの隙が無い よけた所で落ちても、次に錠を取ったときに元の場所へ戻す
  - 画面のスレッドでは辿らない・写さない・測らない 一覧・移し・手で入れ替える案内の注意
    （`_by_hand_notes` scripts を辿り導入先を測る）・入れる前の確認の入れ直しの見積もり（導入先を
    最大 1.5 秒測る）は裏のスレッドで作る 起動時の自動の確認では注意そのものを作らない
    画面から入れ替える・戻すときの写し（`carry_user_files`）だけはその場で行い、待つ印の矢印を出す
    保存の確認が済んだ後なので、裏へ出すと写している間に編集でき、閉じるときにその変更を尋ねずに
    捨てる（すぐ後に入れ替え係を待ち、窓を閉じて終わる）

  隅の場合（PR #245 で洗い出して確かめた）

  | 場合 | 扱い |
  |---|---|
  | ほかのプログラムが開いている | 読めなければ写せない → 束ごと残す 消せなければ数えて残す（移し先の一式が勝つ 次の起動で同じ中身と見て消し直す） |
  | 読み取り専用 | 消す直前に印を外す（付いたままだと Windows は消させず、毎回残っていた） 作業用の片付けと、戻すときの上書きも同じ |
  | 隠し | 普通のファイルと同じに数えて移す（スクリプトの読み込みは隠しの印を見ないので、印が写っても写らなくても読める） |
  | exe の隣の `scripts` そのものがリンク | 何も移さない（辿って移すと、元を消す段でリンクの先 AviUtl と分け合う Script フォルダや同期先が空になる PR #245 の Codex の指摘） 1 度だけ知らせる 自動更新は中身を辿らず、同じ先を指すリンクとして作り直す（入れ替え先の `scripts` が同梱物だけなら外してリンクにし、本人の物があれば止める） 移し先（`%APPDATA%` の `scripts`）がリンクでも、先にある物は消さない（写しの途中の物を名前で探す片付けもリンクの先ではしない） |
  | シンボリックリンク・ジャンクション | 辿らない・消さない リンクを含む束は残す 自動更新はリンクを作り直す（ジャンクションは本人の権限で作れる 作れなければ入れ替えを止め、リンクを消して入れ替えた後に作り直す手順を出す） 扱いは普通のファイルと揃える 戻すときに戻る先に別の先を指すリンクがあれば、リンクそのものだけを外して今の先へ付け直す（先の中身は消えない リンクではない本当のフォルダは外さない PR #245 の CodeRabbit の指摘） 新しい版を入れるときに同梱物と同じ名前なら `%APPDATA%` の空いている所へ作る |
  | 長いパス・使えない文字 | 写せなければ束ごと残す（元には触らない） 名前は今の置き場に在る物なので、同じドライブの移し先でも付けられる |
  | 大文字小文字だけ違う名前 | Windows では同じ物 束の名前と衝突の確かめは大文字小文字を揃えて比べる |
  | exe の隣が OneDrive などの中 | 自動では移さない（元を消すと、ほかの機械からも消え、その機械の `%APPDATA%` には写っていない） 1 度だけ知らせる 手で選べば、そのことを添えて尋ねてから移す（`in_synced_folder` 環境変数と名前で見分ける） |
  | 移している最中の電源断 | 元は確定し終えてから消す 作業用のフォルダと写しの途中の物（`.moving`）は、次に錠を取れたときに片付ける 錠は持ち主が落ちていれば取り直せる |
  | 移し先の空き不足 | 写す前に空きを見る（写す量と 64 MB の余り） 足りなければ写し始めない |
  | ファイルがとても多い | 裏のスレッドで行う 走査はリンクを辿らない |
  | 自動更新の入れ替えと同時 | 下の「重なったときの錠と順番」 |

  失敗を握りつぶさない（PR #245 の CodeRabbit の指摘） 錠・印・照合・よけた元のどれかで失敗したら、
  黙って先へ進まずに止める 握りつぶしてよいのは、残っても読まれず次に片付く物（作業用の写し・
  空のフォルダ）と、残ると安全な側に倒れる物（外し損ねた印は移しを止める側）だけ

  | 所 | 失敗したとき |
  |---|---|
  | 「入れ替え係を待っている」印を書く | 読み戻して確かめる 書けなければ入れ替えを止め、`%APPDATA%` へ写した物を外す |
  | 一覧を作る（読めないフォルダ・ファイル） | 黙って飛ばさない 移しはその束を残し、引き継ぎは入れ替えを止める |
  | よけた元を戻す（落ちた後） | 戻せない・取っておけない物があれば、引き継ぎは入れ替えを止める 書き直された物より前の中身は `%APPDATA%\Sashimono\scripts-recovered` へ取っておく |
  | 止めるときに `%APPDATA%` へ写した物を外す | 外せなかった物を知らせに足す（手で消してもらう） |
  | 自分の印を外す・済んだ印を片付ける | 握りつぶす 残ると移しが期限（10 分）まで止まるだけ |
  | 作業用の写し・作業用のフォルダ・空のフォルダを片付ける | 握りつぶす 置き場の外か読まれない名前で、次に錠を取ったときに片付く |

  重なったときの錠と順番（PR #245 で決めた 5 つの仕事 それぞれ試験で押さえる）

  - 移す（M） 窓を出した後に裏のスレッドで exe の隣の物を `%APPDATA%` へ移す `move_user_scripts`
  - 引き継ぐ（C） 入れ替える・戻す前に、exe の隣の物を入れ替え先の版（と `%APPDATA%`）へ写す `carry_user_files`
  - 入れ替え（S） PowerShell の入れ替え係がフォルダを付け替える（全部の窓が閉じるのを待つ）
  - 戻す（R） 〔前の版に戻す…〕 C（上書き）の後に S
  - 起動時の更新（A） 窓を出す前の `apply_on_start` C の後に S

  錠は 3 つ `scripts-move.lock`（`%APPDATA%\Sashimono` M と C が持つ）・`stage.lock`（落として展開する間）・
  `swap.lock`（入れ替え係が持つ） どれも持ち主が落ちれば次に取るときに片付く
  入れ替え係は別のプロセス（PowerShell）で `scripts-move.lock` を受け取れない そこで C は、写し終えて
  錠を放す**前に** `%APPDATA%\Sashimono\scripts-move.swap-pending.<識別子>`（入れ替える前の版と時刻
  識別子はプロセス番号と乱数で引き継ぎごとに別 2 つの窓が続けて引き継いでも、外すのは自分の印だけ
  PR #245 の CodeRabbit の指摘）を置く
  M は錠を取った後に、この印が新しい（10 分以内）か `swap.lock` が持たれていれば始めない（受け渡しの
  隙を塞ぐ PR #245 の CodeRabbit の指摘） 印は、入れ替え係を起こせなければ呼び手がすぐ外し、
  入れ替えが済めば次の起動（印の版と今の版が違う）で外す 失敗して残っても 10 分で効かなくなる
  M は束ごとに今の版のフォルダが在るかも確かめ、付け替えられていれば次の束に入らない

  | 重なり | 錠と順番 | 試験 |
  |---|---|---|
  | M と M（2 つの窓） | `scripts-move.lock` 後の方は何もせず次の起動へ 巻き戻しは自分が置いて元が残る物だけ | `test_two_moves_at_once_do_not_lose_anything` `test_a_rollback_never_takes_back_a_copy_someone_relied_on` |
  | M と C（別の窓の移しの最中に入れ替え・戻す・起動時の更新） | C も `scripts-move.lock` を計画から巻き戻しまで持つ 10 秒まで待ち、取れなければ入れ替えを止めて知らせる | `test_carrying_waits_for_a_move_and_stops_if_it_does_not_end` `test_a_move_in_another_window_stops_the_swap` |
  | M と C（同じ窓） | 移している間は〔今すぐ再起動して入れる〕〔前の版に戻す〕を断る | `test_restarting_waits_for_the_move` |
  | M と S | 入れ替え係が走っている（`swap.lock`）間は移さない（画面で始める前と、錠を取った後の 2 度見る） C が錠を放してから入れ替え係が `swap.lock` を取るまでは「入れ替え係を待っている」印で移さない 束ごとに今の版のフォルダが在るかを見る 窓を閉じるときは移しが今の束を終えるのを待ち（10 秒まで）、新しい束には入らない | `test_no_move_while_the_swapper_runs` `test_no_move_while_the_swapper_holds_its_lock` `test_no_move_while_a_swap_is_pending` `test_the_swap_pending_marker_follows_the_swapper` `test_a_failed_launch_clears_only_its_own_marker_so_moves_are_not_held_10_minutes` `test_a_finished_swap_s_marker_is_cleared_so_moves_are_not_held_10_minutes` `test_clearing_one_window_s_marker_keeps_the_other` `test_finished_and_stale_markers_are_cleared_per_window` `test_the_marker_is_kept_until_the_version_changes` `test_a_folder_swapped_away_stops_before_the_next_bundle` `test_closing_waits_for_the_bundle_being_moved` `test_stopping_finishes_the_bundle_and_starts_no_new_one` |
  | M が途中で止まった後の A・R・C | C は錠を取ったら、まずよけたまま残った元を元の場所へ戻し、作業用の物を片付けてから写す（入れ替え先へ回る前に戻す） | `test_originals_left_parked_are_put_back_before_carrying` `test_parked_originals_return_before_the_swap` |
  | M が途中で止まった後の M | 錠を取ったら同じく戻し・片付けてから移す | `test_originals_left_parked_by_a_crash_are_put_back` `test_leftovers_of_a_power_cut_are_cleared` |
  | C と C（2 つの窓） | `scripts-move.lock` で 1 つずつ 入れ替え係は `swap.lock` で 1 つ（起こす前にも確かめて断る） | `test_carrying_waits_for_a_move_and_stops_if_it_does_not_end` `test_another_window_at_work_starts_nothing` |
  | C と S | C を終えてから入れ替え係を起こす C で写せなければ起こさない 入れ替え係はこの窓が閉じるのを待つ | `test_files_that_cannot_be_carried_stop_the_update` `test_files_that_cannot_be_carried_stop_the_swap` |
  | S と S | `swap.lock` | `test_another_window_at_work_starts_nothing` `test_losing_the_race_says_so` |
  | R と A・S | R は C（上書き）を終えてから入れ替え係を起こす 写せなければ戻さず、飛ばす版にも記録しない A は窓を出す前に済み、走っている入れ替え係があれば画面を出さずに終わる | `test_files_that_cannot_be_carried_stop_the_rollback` `test_rolling_back_takes_the_edited_one` |
  - 移して空になったフォルダは片付ける `scripts` そのものは残す
- **読む順は変わらない** 読む順は exe の隣 → `%APPDATA%` → AviUtl2 で、後に読んだ方が同じ名前で勝つ
  移すのはいちばん負ける exe の隣から次の `%APPDATA%` へだけで、`%APPDATA%` に同じ名前があれば
  移さない（前から `%APPDATA%` の方が勝っている） 名前は置き場からの相対なので、作品の中の名前も変わらない
- 知らせは 1 度だけ（`UpdateState.scripts_offered` に見た物を覚える） 自動で移した知らせは、窓を塞がない
  窓（modeless）で出す 塞ぐと、出ている間は編集画面を閉じられない（Windows の閉じる知らせも
  塞がれた窓には届かず、`check_clean_machine.ps1` の「閉じる知らせを送って待つ」が落ちる）
  ほかの窓（退避の復元など）を尋ねている最中なら、何もせずに次の起動へ回す
- まっさらな Windows の確かめ（`check_clean_machine.ps1`）は、exe の隣に見本を置いて起動し、閉じた後に
  `%APPDATA%` 側へ移ったことを見る

### リリースノート

下書きの本文は Release の workflow（`release.yml`）が雛形で作る 公開する前に「変わった所」を書く
雛形には「更新のしかた」（自動更新と手で入れ替えるときの違い、exe の隣の `scripts` が手で入れ替えると
消えること）が毎回同じ言い方で入る 消さない

頭には「ダウンロード」の節が入る（#571） 初めて来た人が Assets の並びから選ばずに済むようにするため
消さない

- 配る zip への直リンク（`releases/download/<タグ>/<上げた zip の名前>`）
- 入れ方の Wiki（`links.INSTALL_URL` と同じページ Wiki のページの名前を変えたら両方を直す 揃って
  いるかは `tests/test_release_workflow.py` が見る）と、Assets のほかの物は入れるのに要らないこと
- 画面の写真（`docs/screenshot.png` をタグの物で指す main の物を指すと、写真を差し替えたときに
  前の版のノートまで今の画面に変わる）

終わりには「ソース」の節が入り、その版の `sources-<版>`（上の「リリースにソースを添付する」）へ
リンクする 変数を広げる所（`cat <<EOF`）には逆引用符を書かない bash がコマンドとして走らせ、
本文から消える（試験が見る） Python が変わる版の注意（下）は「ダウンロード」の節より前に入る

#### Python が上がる版を出すとき

`python_abi`（配布版の Python の上 2 桁 `cp314` など）が前の正式版から変わる版は、字幕起こしと AI 連携を
入れた人が全員入れ直しになる（入れてある物は消さないが、入れ直すまで使えない 合わせて 2 GB を超える）

- **リリースノートの先頭に書く** 雛形は、前の正式版の目録（固定の URL）と zip の `build-info.json` を
  比べ、変わっていれば先頭に注意を入れる（初めての公開などで前の目録が読めなければ比べない）
  書くのは、入れ直しが要る機能・落とし直す大きさ（数百 MB から 2 GB 超）・時間（回線で数分から 20 分ほど）・
  締め切りの前は更新を後にすること
- `tools/release.py` は公開を尋ねる前の要約で、この版が置き換える目録（正式版は固定の URL、ベータは `beta`）
  と比べ、変わるなら目立つ注意を出す 読めなければ「確かめられない」と出す 先頭に書いたかを見てから y と答える
- アプリの側は、入れる前の確認に入れ直しの機能・大きさ・時間を出す（上の「自動更新の仕組み」）
- Python を上げる PR では、`build_package.py` の zip からの確かめ（後から入れる部品の読み込みまで）を
  通してから出す 後から入れる部品が新しい Python 向けの wheel を出していなければ、入れ直せない

### 自動更新の署名鍵

**Ed25519 の鍵を 2 本**（今使う鍵と予備の鍵）持つ 考え方は minisign と同じで、実装は cryptography
ソフトに埋め込むのは公開鍵だけ（`src/sashimono/update/signing.py` の `TRUSTED_PUBLIC_KEYS`）
どちらかで署名が通れば信じる 2026-10-03 に利用者が手元で作った 2 本を埋め込んである
（この版より前に配った版は鍵を持たないので、更新を確かめない 手で入れ直してもらう）

秘密鍵は**本人がパスワード管理アプリ（原本）とオフラインの控え（USB や紙）に置く** ビルド機・
リポジトリ・CI には置かない 署名はリリースのときだけ手元で行う
（前は Actions の Secrets に置くと決めていた（Issue #32）が、workflow を書き換えられる人なら誰でも
取り出せるので、2026-10 に利用者と決め直した）

鍵を作る（1 度だけ）

```
.venv\Scripts\python.exe tools\update_keys.py generate --out <鍵を書くフォルダ>
```

1. 今使う鍵と予備の鍵の合言葉を尋ねられる（12 文字以上 別々にしてよい）
2. `sashimono-update-current.key` と `sashimono-update-spare.key` ができる 中身は合言葉で包んである
   （scrypt と AES-256-GCM） 画面に出るのは公開鍵だけ
3. 出てきた 2 行を `src/sashimono/update/signing.py` の `TRUSTED_PUBLIC_KEYS` に貼り、PR で入れる
   **貼った版を配るまで、配った版は更新を確かめない**（鍵の無い版は黙って何もしない）
4. 鍵のファイルを、パスワード管理アプリの添付とオフラインの控えへ移し、書いたフォルダからは消す
   合言葉もパスワード管理アプリに置く 予備の鍵は普段使わないので、控えだけに置いてもよい

鍵を差し替える（今使う鍵を失くした・漏れたかもしれない）

1. 予備の鍵で署名して出せば、配った版はそのまま受け取る（両方を埋め込んであるため）
2. その版で `TRUSTED_PUBLIC_KEYS` を差し替える 漏れた鍵を外し、予備の鍵を 1 本目へ、
   新しく作った鍵（`update_keys.py generate` で作り直し、要る方だけ使う）を 2 本目へ
3. 差し替えた版を予備の鍵で署名して出す 配った版が受け取った後は、新しい組で回る
4. 2 本とも失くすと、配った版へ更新を届ける道は無い（手で入れ直してもらう） 控えを 2 か所に置く

公開鍵が手元の鍵と対になっているかは `tools\update_keys.py show <鍵のファイル>` で見る（合言葉は要らない）

### 自動更新のリリース

`__version__` を上げた PR を main へ入れ、CI と Package が通ったら、main の手元で 1 コマンド打つ

```
.venv\Scripts\python.exe tools\release.py <版> --key <鍵のファイル>
.venv\Scripts\python.exe tools\release.py <版> --key <鍵のファイル> --dry-run   （何も変えずに残りを見る）
```

`--key` に鍵を入れたフォルダを渡すと、中の `sashimono-update-current.key`（今使う鍵）を使う
予備の鍵で署名するとき（鍵の差し替え）は、そのファイルを直に渡す

道具（`tools/release.py`）は次の段を順に進める **どの段も済んでいれば飛ばす** 途中で落ちたら
公開せずに止まり、次に何をするかを出す 直してから同じコマンドを打てば、続きから進む

| 段 | すること | 済んでいれば |
|---|---|---|
| 1. 前提 | 引数の版と `__version__` が同じ 手元が main で汚れていない origin/main と同じ 出す commit の CI と Package が success（走っている途中なら待つ） gh が使える 鍵が `TRUSTED_PUBLIC_KEYS` にある | ─ |
| 2. タグ | `v<版>` を注釈付きで打って push する 打つ前に、添付するソースの入手先（Qt のモジュール以外）に届くかを見る 届かなければ打たずに止まる | push 済みのタグが main の歴史の中で同じ版の commit を指せば飛ばす それ以外なら止まる |
| 3. 組み立て | Actions の Release（`release.yml`）がそのタグで終わるのを待つ | success なら飛ばす 落ちていれば止まる |
| 4. 下書き | リリースが下書きか確かめ、zip を `dist\release` へ落として GitHub の digest と照らし、zip に入った Python が下限より古くないかを見て（上の「組み立てる Python の版」）、展開する 部品の一覧を zip から作り直して下書きの物と照らす（上の「部品の一覧（SBOM）を添付する」） | 落とした zip が同じなら落とし直さない 公開済みなら下の「公開済みに打ち直したとき」 |
| 5. ソース | 足りない物を `collect_sources.py` で集め、ソースのリリース `sources-<版>` へ、本体を上げ終えてから別の呼び出しで索引を上げる リリースが無ければ集め終えてから下書きのプレリリースで作る | `sources-<版>` の `sources-manifest.json` に載ったファイルが全部、同じ大きさと sha256 でそこにあり、`sources-SHA256SUMS.txt` もあれば飛ばす（索引に無い資産が残っていれば外すだけする） 欠けていれば足りない分だけ上げ直す |
| 6. 自己診断 | 展開した zip を `build_package.py` と同じ確かめ（`--self-check` ほか）に掛け、アプリを起こして「GL で描けていたか y/N」と尋ねる（`--skip-launch` で起こさない） Defender に誤検出されたら、普通の失敗と分けて組み直しを尋ねる（下の「6 で Defender に誤検出されたら」） | 同じ zip で通した印（`dist\release\release-checked.json`）があれば飛ばす |
| 7. 目録と署名 | `update_sign.py` の manifest → sign（合言葉を尋ねる）→ verify → 下書きへ上げる | 下書きにあれば落として verify し、今の引数（`--minimum` など）と zip で作り直した目録と全部の項目が同じなら飛ばす 違えば止まり、消して打ち直すか前と同じ引数で打ち直すかを出す（道具は消さない） 手元に上げ損ねた署名済みの目録があれば同じく比べ、同じなら上げるだけ 違えば作り直して署名し直す |
| 8. 公開 | 版のリリースに配る物（zip・部品の一覧・目録・署名）でない資産があれば尋ねる前に止まる（--dry-run でも [NG] で出す） 版・zip の大きさと sha256・資産の数・ソースのリリースの様子・署名した鍵・前に公開した版からの部品の違いを出し、**y と答えたときだけ**、ソースのリリース（下書きなら）→ 版の順に公開する 公開した後、固定の URL がこの版を指すかを見る | ソースのリリースが公開済みなら、版だけを公開する |

- 6 で起こしたアプリでは、GL で描けたかに加えてプレビューに映ったコマも数える 作った 1080p60 の
  素材を置いて再生し、`tools/count_shown_frames.py screen` でプレビューの枠を撮って、同じ枠の
  `reference`（ffplay）と並べる 手順と前に測った値は上の「再生の時計と、画面に出たコマ」
  アプリと ffplay を交互に 3 回ずつ撮り、同じ回どうしの比（アプリ ÷ ffplay）の中央の値を前の版と
  比べる 前の版より 5 ポイントを越えて下がっていたら公開しない 映った fps そのものは手元の状態で
  1 割ほど動き、比も同じ版で 100.0〜103.6% まで揺れた（#471） 1 回ずつや fps そのもので比べると、
  揺れだけで公開が止まるか、本当の落としを見逃す 5 ポイントの内で下がったときと、中央の値が 95% を
  下回ったときは、ほかに動いている物を止めて 3 回ずつ撮り直してから決める 撮り直した中央の値が
  95% 以上で、前の版からの下がりが 5 ポイントの内なら公開してよい 撮り直しても 95% を下回るときは、
  前の版からの下がりが 5 ポイントの内でも公開しない 95% は #471 の完了条件で、前の版が高くても
  そこを割った版は落としが戻ったと見なす 人の判断で通す道は作らず、不具合の Issue を立てて直してから出す
  比べる先は下の表の前の版の行 ffplay の映った fps がその行の ffplay の 3 つの値の中央より 1 割を
  越えて低い回は、比が 100% でも判定に使わない アプリと ffplay が一緒に落ちると比は揺れず、
  画面ごと遅いのを見逃すので、手元を確かめて撮り直す
  前の版の行が無いとき・行の「手元」と今の手元（画面の Hz・拡大率・GPU）が違うとき・行の「枠」
  （`--region` の x y 幅 高さ 物理の画素）が今の枠と違うとき・行の「撮り方」（`ddagrab` か `gdigrab`）
  が今の撮り方と違うときは、前の版の zip を今の手元・今の撮り方・同じ素材・今の枠で、今の版と
  交互に 3 回ずつ撮り、その値を比べる先にする 取り直すときも、ほかに動いている
  物を止めてから撮る 表に入れるのは止めた中で撮った行だけ 重さの中で撮った ffplay の値を比べる
  先にすると、1 割の低さの除外が働かず、両方の版がそろって落ちていても比は 100% に見える
  画面の Hz が違うと ffplay の値も変わり、前の手元の値と比べると撮り直しても判定が付かない
  枠の大きさや位置が違うと比もずれ、5 ポイントの判定が枠の差で動くため `gdigrab` は ffplay でも
  48 fps ほどしか数えられず、`ddagrab` で撮った行と比べると 1 割の低さの除外に掛かって判定が付かない
  撮った値は判定まで `dist\release\fps-ratio.md`（git に載らない）に書き、公開を終えてから
  表へ写して PR で入れる 段 6 の中で表を書き換えると作業ツリーが汚れ、止まって打ち直したときに
  段 1 のきれいな作業ツリーの前提が崩れるため

  | 版 | 撮った日 | 手元 | 枠 | 撮り方 | アプリ | ffplay | 比 | 比の中央 |
  | --- | --- | --- | --- | --- | --- | --- | --- | --- |
  | main 9c193338（0.2.5 の前） | 2026-11-10 | RTX 5060 Ti 60Hz 拡大率 100% | 304 104 972 578 | ddagrab | 57.2 / 55.8 / 56.9 | 55.2 / 55.5 / 56.9 | 103.6% / 100.5% / 100.0% | 100.5% |

- 公開は必ず人が y と答える 確かめを全部飛ばす旗は作らない 取り返しが付かないのは公開だけで、
  そこを機械に任せると、署名の通らない版や描けない版を配って全員の自動更新を止める
- 秘密鍵と合言葉は画面にもファイルにも出さない 合言葉は `update_sign.py sign` と同じく
  getpass で尋ねる 鍵を開くのは署名する一瞬だけ
- タグの後に main へ文書の直しなどが入っていてもよい 出すのはタグの commit で、CI と Package も
  その commit の物を見る（手元の HEAD は origin/main と同じであればよい）
- `--dry-run` は git と gh の読み取りだけをする（タグ・落とす・上げる・署名・公開をしない）
  zip が手元に無ければ、6 と 7 は「残り」として出る
- ベータ（`1.3.0b1` のような版）は、プレリリースとして公開し、目録を `beta` へ上げ直す
  正式版で `beta` のリリースがあれば、そちらにも正式版の目録を上げ直す
- 公開した後（beta へ上げる所・固定の URL の確かめ）で落ちたときは「公開は済んでいる」と出し、
  手で打つ残り（`gh release upload beta … --clobber` など）を並べる 公開の呼び出し自体が落ちた
  ときも、GitHub の側で公開まで済んでいれば同じに扱う（通信が切れただけのことがある）
- 公開済みに打ち直したとき zip や目録は差し替えない 公開されている目録と署名を落とし、下書きの
  ときに手元で確かめた写し（`dist\release\update.json` か `dist\release\remote\update.json`）と
  バイト列まで同じで、埋め込んだ鍵で通るときだけ、公開した後の残り（beta の目録・固定の URL の
  確かめ）を y で続ける 公開済みと分かった後はどこで止まっても「公開はしていない」とは出さない
  - 写しが無い・落とすのに失敗した：手で打つ残りを出す
  - 公開されている目録が写しと違う・公開に目録が無い：残りの手順は出さない（違う目録を beta へ
    広げない） 誰が差し替えたかを先に確かめる
- **6 で Defender に誤検出されたら組み直せる** 利用者の機械（見本を送る既定の設定）で通った exe は、
  ほかの人の機械でも通る見込みが高い なので 6 を本物の判定として使う（0.1.3 と 0.1.4 の作り直しの
  1 つが、ここで `Trojan:Win32/Bearfoos.A!ml` として消された CI の実行機では検出されなかった）
  - 見分ける印は 3 つ 確かめやアプリを起こせない（`WinError 225`）・展開した exe が消えた・
    `Get-MpThreatDetection` に確かめの間に増えた記録があって `Sashimono.exe` を指す 確かめが
    通った後でも見る（終わった直後に隔離されることがある） 記録は読むだけで、Defender の設定・
    除外には触らない 隔離された物も戻さない
  - 見分けたら `[誤検出]` と検出名（`Get-MpThreat` で取れれば）を出し、検出された zip を
    `dist\release\detected\` へ残して、場所・SHA-256・検出名・記録を
    `dist\release\defender-detections.json` へ足す Microsoft へ誤検出として報告するときに使う
    （https://www.microsoft.com/wdsi/filesubmission 送るのは人）
  - 「組み直しますか y/N」と尋ね、y なら下書きが未公開で `update.json` と `.sig` が無いことを
    確かめてから、下書きの zip を外して、そのタグの Release の run を `gh run rerun` で走らせ直す
    （`release.yml` は目録の無い下書きの zip を `--clobber` で上げ直す ソースは別のリリース
    `sources-<版>` にあり、版が同じなので触らない）
    試みの番号が進んで終わるのを待ち、4（落として照らす）から続ける 署名済み・公開済みの下書きは
    組み直さない（zip の SHA-256 が変わり署名と食い違う `release.yml` の守りと同じ）
  - N なら公開せずに止まる 普通の失敗（自己診断の `[NG]`）では組み直しを勧めない
  - 組み直しは版ごとに 5 回まで（`REBUILD_LIMIT` 回数は記録のファイルから数える） 超えたら尋ねずに
    止め、コード署名か Microsoft への報告を案内する

中で何をしているか・道具が使えないときの手作業

```
1. __version__ を上げて main へ入れ、タグ v<版> を打って push する
2. Actions（.github/workflows/release.yml）がタグと版を照らし、zip を組み立て、リリースの下書きへ上げる
3. 下書きから zip を落とし、展開して Sashimono.exe --self-check | more で確かめ、起こして GL で描けるかを見る
4. 目録を作る    .venv\Scripts\python.exe tools\update_sign.py manifest <zip> [--minimum <版>]
5. 署名する      .venv\Scripts\python.exe tools\update_sign.py sign update.json --key <鍵のファイル>
6. 確かめる      .venv\Scripts\python.exe tools\update_sign.py verify update.json
7. 上げる        gh release upload v<版> update.json update.json.sig
                 （ソースの添付は上の「リリースにソースを添付する」 版のリリースには上げない）
8. 下書きを公開する（ここで初めて releases/latest/download/… が新しい版を指す）
                 gh release edit sources-<版> --draft=false --prerelease   （ソースを先に）
                 gh release edit v<版> --draft=false --latest
```

- **公開した後・署名を上げた後に zip を差し替えない** 組み立て直した zip は SHA-256 が変わり、
  署名した `update.json` と食い違って、全員の自動更新が照合で止まる workflow は、同じタグを
  走らせ直したときに、公開済みのリリースか、`update.json` / `update.json.sig` を上げた下書きなら
  上げる前に止まる 組み立て直したいときは、下書きから目録と署名を消してから走らせ直し、
  4 からやり直す 公開した後に直すなら、版を上げて新しいタグで出す
- **6 が通るまで下書きのままにする** 公開した瞬間に固定の URL が切り替わるので、署名の無い
  目録を誰かに見せない（署名が無ければ配った版は黙って飛ばすが、その間は誰も受け取れない）
- workflow は秘密鍵を使わない（`contents: write` だけ） まっさらな Windows で zip から起動する
  確かめ（`package.yml` の clean-machine）が通らなければ下書きへ上げない GPU が無いので
  GL で描く確かめは 3 で手元で行う
- 目録は `update_sign.py manifest` が zip の中の `build-info.json` から版と Python を読んで作る
  手で書き直すと署名が通らなくなる（署名は目録のバイト列そのものに付く） 直すなら作り直す
- `minimum` は、この版へ自動では上げられない古い版の境 目録の形や入れ替えの手順を変えたときだけ上げる

ベータ

- ベータは `v1.3.0b1` のようなタグで出し、下書きをプレリリースとして公開する
  （`latest` はプレリリースを飛ばすので、正式版を受け取る人には届かない）
- ベータの目録は、動かすリリース `beta`（タグ `beta` プレリリース 1 つだけ作っておく）へ上げる

```
gh release upload beta update.json update.json.sig --clobber
```

- 正式版を出したら、`beta` にも正式版の目録を上げ直す（直し忘れても、ベータを受け取る人は
  正式版の目録も読むので、新しい方を受け取る）

---

## 8. README と Wiki の画面写真

**手で撮らない** 画面写真は `tools/shots.py` が撮る

```
.venv\Scripts\python.exe tools\shots.py
.venv\Scripts\python.exe tools\shots.py --list
.venv\Scripts\python.exe tools\shots.py --only screenshot subtitle
.venv\Scripts\python.exe tools\shots.py --wiki <Wiki の clone>
```

リポジトリの根から走らせる 撮れた物は `docs/` へ上書きされる
（`--output` で行き先を変えられる 先に別の場所へ出して見比べるとよい）
Wiki の写真（手順書と、プリセットや AI アシスタントなど操作のページ）は `--wiki` に Wiki の clone を
渡したときだけ撮り、その `images/` へ書く `--only` で Wiki の写真を名指しするときも `--wiki` が要る

手で撮ると、撮った人の画面配置・重なった別の窓・本人のファイル名が写り込み、
画面が変わったときに同じ絵を作り直せない 道具は窓そのものを `QWidget.grab()` で
写すので、机の上に何が出ていても結果は変わらない 窓は机の上に出さずに描かせる
（`WA_DontShowOnScreen`） GL のプレビューもこのまま写る メニューは開くと別の窓に
なるので、机に出さずに開いて描かせ、メニューバーの下へ重ねる 手順書で押す所は
橙の枠で囲む

| | |
|---|---|
| 窓の大きさ | 1280x800（`WINDOW_SIZE`） 窓の最小の幅は 1280 より狭い（4 章の「狭い画面でも崩さない」）ので、頼んだ大きさのまま撮れる 素材一覧と設定パネルの幅は `DOCK_WIDTHS`（250・450 プレビューの下の帯が全部入る幅を残す） 棚のダイアログは 820x520 |
| 見本の素材 | ffmpeg でその場で作る `見本.mp4`（1280x720 / 30fps / 8 秒 色の帯と、強弱を付けた正弦波） |
| 見本のプロジェクト | 1280x720 置き方の方式は新しく作ったときの既定（混合） テンプレートを置く写真だけ 1080p（見本のテンプレートは 1080p 前提で座標を書いている） |
| 見本のテンプレート | 道具が書く AviUtl2 のエイリアス 3 本（`見本の字幕/`）と YMM4 の `.ymmt` 1 本（中に 3 本） 配布物は使わない |
| 見本のスクリプト | 道具が書く `見本のゆらゆら.anm2`（`--track` `--check` の 3 行） |
| 置き場 | 作業用のフォルダを `%USERPROFILE%` の外（既定はリポジトリのあるドライブの根、そこに書けない標準の利用者ではリポジトリの中の `.work/shots` どちらもホームの下は使わないので、リポジトリが `%USERPROFILE%` の下にあってドライブの根にも書けないときは、`--work` でホームの外の書ける場所を渡す（渡さなければ理由を出して止まる） `--work` にホームの下を渡しても断る）に作り、`APPDATA` `LOCALAPPDATA` `PROGRAMDATA` `USERPROFILE` `HOME` `TEMP` `TMP` をそこへ向ける 撮る人の設定・画面配置・AviUtl2 の配布物は読まず、書き換えもしない 走らせる場所もそこへ移すので、棚に出る場所は `見本のテンプレート\…` の相対になる |
| 見た目 | テーマは既定（暗い） ボタンの文言は本番と同じく日本語の訳を当てる |

**本人の動画・音声・配布物は絶対に使わない** 素材もテンプレートも毎回その場で作る

撮る写真と、その中身（`--list` で一覧が出る）

| 写真 | 中身 |
|---|---|
| `screenshot.png` | 見本の素材＋テロップ＋グロー（範囲にキーフレーム 3 つ） |
| `subtitle.png` | 同じ素材に見本の起こし結果を入れ、字幕パネルを前に出す |
| `ai.png` | AI パネル **本物の Claude には送らない** 見本の会話（`SAMPLE_CHAT`）を本物と同じ描き方で並べ、タイムラインは会話のとおりに組む 会話が全部入るようタイムラインを少し縮める（`AI_TIMELINE_HEIGHT`） |
| `aviutl.png` | 見本のスクリプトを積んだ所 |
| `templates.png` `ymm4.png` | 見本のエイリアスの棚と、自分で打った字幕に `見本の金文字` を着せた所 |
| `ymm4-shelf.png` `ymm4-template.png` | 見本の `.ymmt` の棚と、`回転しながら登場` を置いて 6 フレーム目で止めた所 |
| `preferences.png` | 〔表示〕→〔設定…〕を既定の値のまま、巻物にせず全部が見える高さで開いた所 |
| `external-connect.png` `external-settings.png` `external-status.png` | 手順書 `docs/external-ai.md`（外の AI から操作する #561） 接続を許すかの窓（3 つのボタンを囲む 残りの秒の時計は止める）・設定の窓の外の AI の節だけを切り出す（許した外の AI に見本の名乗り 2 つ 貼る文の場所は見本の `C:\Program Files\Sashimono Edit\Sashimono.exe` 〔コピー〕を囲む）・編集画面の状態の表示の右半分（本物の帳面に見本の接続を `hello` と `attach` で 1 つ繋ぐ パイプは開かない） |
| `compat-report.png` | 〔互換〕→〔互換性レポート…〕 見本の記録を並べ、探索先は相対の名前に差し替える |
| `explorer.png` | エクスプローラーのパネルだけ 見本の素材を 3 本写した動画のフォルダと、その場で作った正弦波の効果音のフォルダを登録し、アイコンの表示で 1 本を下見に出した所 下見の音は鳴らさない |
| `first-*.png` ほか | Wiki の手順書（最初の 1 本・字幕・テンプレート・AviUtl のスクリプト・重い素材・困ったとき） |
| `library-manage.png` `library-save.png` | Wiki のプリセットとエイリアス 見本のプリセット 6 つ（`SAMPLE_PRESETS` 撮るたびに置き場を作り直す）を並べた一覧の窓と、保存済みの一覧から上書きする物を選んだ保存の窓（上書きの印を囲む 前といまの見本が並ぶ） |
| `edit-strokes.png` `edit-layout.png` `edit-snap.png` | Wiki の基本の編集 縁取りの層 2 つのテキスト（プレビューと設定パネルだけを切り出し〔＋ 縁取りを追加〕を囲む）・見本のエイリアスを置いたテキストの〔組み方を「標準」にする〕・タイムラインの〔磁石〕と再生ヘッドの吸い付き（タイムラインだけを切り出す） |
| `ai-question.png` | Wiki の AI アシスタント 見本の会話（`SAMPLE_QUESTION_CHAT`）と選択肢 3 つの質問（`SAMPLE_QUESTION` 道具と同じ確かめを通す） **本物の Claude には送らない** AI のパネルだけを切り出す |
| `ai-direction.png` | Wiki の AI アシスタントと手順書 見本の会話（`SAMPLE_DIRECTION_CHAT`）と演出の計画の欄 2 つ目の項目の印を外した所 見本の素材は 8 秒でレシピの 1 分あたりの上限では 1 つも選ばれないので、選び方（`plan_direction`）だけを飛ばし、付ける先を決める `build_items` と欄は本物を通す **本物の Claude には送らない** AI のパネルだけを切り出す |

気を付けること

- **プレビューが真っ黒なら止まる** `QWidget.grab()` が GL の中身を拾うかは環境で
  変わるので、GL の面は `grabFramebuffer()` で取り直して重ね、明るさを見て確かめる
- 書き出しの窓の出力先は、ホーム（作業用のフォルダ）の部分を `%USERPROFILE%` と書き換えて撮る
- 編集画面のステータスバーの一時の知らせは写さない（`keep_status_bar_quiet`） 控えと解析が終わった
  知らせは裏の仕事が終わった時に出るので、撮る時に出ているかが撮るたびに変わる
- 設定パネルや AI のパネルの下の方を見せる写真（縁取りの層・AI の質問）は、窓を 1280x1000 に伸ばして
  タイムラインを縮め、見せる所だけを切り出す 1280x800 のままだと巻物の下に隠れる 囲む部品が
  巻物の見えている所に無ければ止まる（何も無い所を囲まない）
- README の本文が名前を引き合いに出している見本（`見本の金文字` `回転しながら登場`）は
  `SAMPLE_ALIAS_NAME` `SAMPLE_YMM4_NAME` で名指ししてある 本文を変えたらここも変える
- 写真を撮り直したら、**README と Wiki の本文と食い違っていないか**を読み返す
  止めたフレーム・エフェクトの名前・写っている値は本文に書いてある Wiki の手順書の頭に
  撮った版を書いてあるので、版を上げて画面が変わったら撮り直して版も書き換える
- 撮った写真は 1 枚ずつ目で確かめる ユーザー名・フォルダの名前・配布物が写っていないか
