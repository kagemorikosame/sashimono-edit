# Code signing policy（コード署名の方針）

[English](#english) | [日本語](#日本語)

---

## English

Planned: free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

> Status: the SignPath Foundation did not approve the first application (October 2026) because the
> project is not yet widely known. We plan to apply again once it has gained broader recognition.
> Releases up to and including 0.2.10 are **not** signed.
> This page will be updated when signed releases begin.

### What is signed

- Only `Sashimono.exe`, the program of Sashimono Edit, inside the release zip
  (`SashimonoEdit-<version>-windows-x64.zip` on [GitHub Releases](https://github.com/kagemorikosame/sashimono-edit/releases)).
- `Sashimono.exe` is built by GitHub Actions on `windows-latest` from the source code of this
  repository (`.github/workflows/release.yml` calls `.github/workflows/package.yml` when a `v*` tag
  is pushed). The PyInstaller bootloader is compiled from source in the same job; it is not taken
  from the prebuilt PyPI wheel.
- Third-party files in the zip (Python, Qt / PySide6, FFmpeg, and other DLLs and libraries listed in
  [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)) are **not** signed by this project.
- Nothing built on a developer machine is signed.

### Team roles

Sashimono Edit is developed by a single maintainer. All roles are held by the repository owner.

| Role | Member |
|---|---|
| Committers and reviewers | [kagemorikosame](https://github.com/kagemorikosame) (repository owner) |
| Approvers | [kagemorikosame](https://github.com/kagemorikosame) (repository owner) |

- By project rule, changes reach `main` through pull requests (branch protection requires the CI
  checks to pass). Pull requests from anyone else (including Dependabot) are reviewed and merged by
  the owner.
- Every signing request is approved manually by the approver, once per release.
- Everyone with one of the roles uses multi-factor authentication on GitHub and on SignPath.

### Privacy policy

Sashimono Edit does not send any information to other networked systems unless the user asks for
it or turns on a feature that does so, with two exceptions that are **on by default**: the update
check and, once the user has installed the AI assistant, the AI component update, both described
below. The program does not collect usage statistics, crash reports, or
identifiers. The only network connections it makes are listed below.

**On by default: update check.** The release build (the zip from GitHub Releases) checks for a new
version about 3 seconds after startup, at most once every 6 hours. It sends only HTTPS GET requests
for the update manifest and its signature on GitHub (User-Agent `SashimonoEdit/<version> (auto-update)`;
no project data, file names, settings or identifiers). If a newer version is found, the zip is
downloaded in the background and verified; by default the user is asked before it is installed.
To turn this off, open View → Settings… (〔表示〕→〔設定…〕) and uncheck "Check for new versions at
startup" (起動したときに新しい版を確かめる). Builds run from source never check at startup.

**On by default after the AI assistant is installed: AI component update.** New Claude models need a
newer Claude Code, which comes bundled with the Claude Agent SDK. In the release build, when the AI
assistant has been installed, the program reads the package list of `claude-agent-sdk` from the
Python Package Index about one minute after startup, at most once a day (User-Agent
`SashimonoEdit/<version> (component-check)`; nothing else). If a newer version within the tested
range (`>=0.2.174,<0.3`) exists, it is installed in the background with pip into a separate folder
and then swapped in, never while the assistant is answering. The same happens once if Claude Code
refuses the selected model because it is too old. To turn this off, open View → Settings…
(〔表示〕→〔設定…〕) and uncheck "Update the AI components automatically"
(AI の部品を自動で新しくする). Builds run from source never do this.

Everything else in the table below connects only after the user takes an action (pressing an
install button, starting a transcription, or sending a message to the AI assistant).

| Feature | When it connects | Where | What is sent | How to turn it off |
|---|---|---|---|---|
| Update check (release zip only, **on by default**) | About 3 seconds after startup, at most once every 6 hours, and when the user chooses Help → Check for updates (〔ヘルプ〕→〔更新を確かめる…〕) | Always: `https://github.com/kagemorikosame/sashimono-edit/releases/latest/download/update.json` and `https://github.com/kagemorikosame/sashimono-edit/releases/latest/download/update.json.sig`. When "Receive beta versions" (ベータ版も受け取る, off by default) is on, also `https://github.com/kagemorikosame/sashimono-edit/releases/download/beta/update.json` and `https://github.com/kagemorikosame/sashimono-edit/releases/download/beta/update.json.sig`. Redirects are followed only over HTTPS (port 443) to `github.com`, `objects.githubusercontent.com` and `release-assets.githubusercontent.com` | Only plain HTTPS GET requests. The request carries the User-Agent `SashimonoEdit/<version> (auto-update)`. No project data, file names, settings or identifiers are sent. As with any HTTPS connection, GitHub can see the IP address | View → Settings… (〔表示〕→〔設定…〕), uncheck "Check for new versions at startup" (起動したときに新しい版を確かめる). Help → Check for updates still works on request |
| Update download (on by default, together with the check) | When the check finds a newer version, in the background | The zip URL written in the signed `update.json` (a GitHub release asset). The program refuses any URL outside the three hosts above | Nothing besides the download request (same User-Agent). The zip is verified (Ed25519 signature of `update.json` and SHA-256 of the zip) before use. By default the user is asked before it is installed ("Ask before installing a new version", 新しい版を入れる前に尋ねる) | Same setting as the update check |
| Installing optional components (speech-to-text, speaker separation, AI assistant, screen analysis, decorated-text OCR with RapidOCR, whose recognition models come inside the package and never download at run time) | Only when the user presses the install button in the app. The command is shown before it runs | The Python Package Index (`pypi.org`, `files.pythonhosted.org`) through pip | The package download requests. pip adds its standard User-Agent (pip, Python and operating system versions) | Do not press the install button. Nothing is installed by default |
| Face detection model (screen analysis) | Only when the user installs the screen analysis components (View → Settings… → Screen analysis components…, 〔表示〕→〔設定…〕→〔画面の解析の部品…〕), right after pip finishes. The source is shown before it starts | `https://media.githubusercontent.com/media/opencv/opencv_zoo/<fixed commit>/models/face_detection_yunet/face_detection_yunet_2026may.onnx` (YuNet, MIT, about 230 KB); stored in `%LOCALAPPDATA%\Sashimono\models` | One HTTPS GET request with the User-Agent `SashimonoEdit/<version> (model-download)`. Nothing else. The file is checked against a fixed SHA-256 and size and is not used if it differs. **Text and faces are found on the computer; frames are never uploaded** | Do not install the screen analysis components |
| Checking for newer optional components | Only when the user presses Check for updates (更新を確かめる) in the install section | `https://pypi.org/pypi/<package>/json` (the package list on the Python Package Index) | One HTTPS GET request with the User-Agent `SashimonoEdit/<version> (component-check)`. Nothing else | Do not press the button |
| AI component update (release zip only, **on by default once the AI assistant is installed**) | About one minute after startup, at most once a day, and once when Claude Code refuses the selected model because it is too old. Never while the assistant is answering | `https://pypi.org/pypi/claude-agent-sdk/json`, then pip downloads from the Python Package Index (`pypi.org`, `files.pythonhosted.org`) | The package list request (User-Agent `SashimonoEdit/<version> (component-check)`) and pip's download requests (pip's standard User-Agent). Only versions within the tested range are installed; the new version is installed into a separate folder first and swapped in only when complete, so a failure leaves the current version in place | View → Settings… (〔表示〕→〔設定…〕), uncheck "Update the AI components automatically" (AI の部品を自動で新しくする). Manual update from the install section still works |
| Speech-to-text models | The first time the user starts a transcription with a model that is not yet downloaded | Hugging Face Hub (`huggingface.co`), through faster-whisper and huggingface_hub; stored in `%USERPROFILE%\.cache\huggingface\hub` (or `HF_HOME`) | Only the model download requests with the standard headers of the download library. **Audio is transcribed locally and never uploaded** | Do not use speech-to-text |
| Speaker separation models | The first time the user separates speakers (話者を分ける…) after installing the speaker separation component | Hugging Face Hub (`huggingface.co`, the public repositories `csukuangfj/sherpa-onnx-pyannote-segmentation-3-0` and `csukuangfj/speaker-embedding-models`, no account needed), through huggingface_hub; stored in the same folder as the speech-to-text models | Only the model download requests with the standard headers of the download library. **Audio is separated locally by sherpa-onnx and never uploaded** | Do not install the speaker separation component |
| AI assistant | Only after the user installs it and sends a message in the AI panel, or presses Log in… (ログイン…) in the AI panel, which opens Claude Code in its own window for the user to sign in | Anthropic, through Claude Code (bundled with the Claude Agent SDK), using the user's own Claude sign-in or API key | The user's message, the answers to the assistant's questions, the assistant's instructions, and the results of the editing tools the model calls, and the work plan the assistant writes for a long task (its own goal and steps with the instruction it was made for; read back when the user presses 続ける to resume, and kept only while the app runs and the same project is open). Always sent: the project structure (settings, tracks, clip positions, effects and their values, scenes, the undo history, numbers measured from the mixed sound such as the loudness curve, silent parts and the speech or music guess, and what the screen shows: the visible timeline range, whether it is playing, what is selected in the timeline, the media list and the subtitle panel, the value shown in the graph editor, and export progress) and the app's own settings (preferences, shortcuts, panel layout, version, update state, names of saved presets, aliases and template-shelf entries, and the AviUtl compatibility report's records). **Asked before the first time** (one setting each, default "Ask before sending"): preview frames rendered as images (including the graph of the sound level), subtitle and text-clip text (transcription results, marker names, the project's editing style guide, the scene descriptions the assistant wrote from frames, and text read from the picture by on-device OCR), and the names and full paths of media files, of the project and export folders (including where portable packages are written and unpacked), the folder names of the template shelf, of images read by effects, and of the script folders. The dialog shows what is sent and where, with a preview of the actual content (the number of lines and characters and the first lines of text, thumbnails of the frames, and each name or path next to its placeholder); read-only tools are run first to build the preview and their result is returned to the assistant only after "Send". A local record of what was sent (date, tool, kind and count, never the content) is kept in `ai_sends.json` in the settings folder for 90 days and can be turned off or cleared in Settings; the content of the last item sent of each kind is kept in memory until the app closes. "Send (don't ask again)" is remembered, "Send until the app closes" and "Don't send" are not. Tools that need refused frames or text are not run, except undo, redo, the undo history, the hand-off summary of an instruction that stopped partway, reading the work plan and the tools that set or read clip values, whose results have the refused text replaced with 〔伏せ字〕; refused names and paths are replaced with placeholders such as 〔素材 m_…〕. The tools that copy a frame or a subtitle line to the operating system clipboard follow the same frame and text choices. Processing by Anthropic is covered by Anthropic's terms and privacy policy. Claude Code's built-in tools (file access, shell, web) are disabled. Claude Code's automatic memory is turned off, so the user's memo files are not sent. The conversation runs with session persistence off, so its full text and the frames are not written to the computer (conversations kept by earlier versions under `%USERPROFILE%\.claude\projects` stay there until the user removes them). Claude Code itself adds its environment details (the working folder path, which can contain the Windows user name, and the operating system) and the signed-in account's email address to the conversation. Sashimono Edit does not read or store the credentials | Do not install the AI assistant, or do not send messages and do not press Log in…. To choose what is sent, open View → Settings… (〔表示〕→〔設定…〕) and set "AI へ送る物" (What is sent to the AI) for frames, text, and file names to Ask before sending (送る前に尋ねる), Send without asking (尋ねずに送る), or Don't send (送らない) |
| Narration voices (on this computer only) | Only when the AI assistant is asked to read the voice list or make a narration (list_voices, generate_narration; writing the WAV file is confirmed every time), when the user chooses Subtitles → Make a narration… (〔字幕〕→〔ナレーションを作る…〕), and when the user presses Read voices (声の一覧を読む) or View terms (規約を見る) in View → Settings… (〔表示〕→〔設定…〕) or in that window | Only the speech engine the user installed and started on the same computer, at the address in View → Settings… → "ナレーション: エンジンの場所" (default `http://127.0.0.1:50021` for VOICEVOX; `http://127.0.0.1:10101` for AivisSpeech). Only http to loopback addresses (127.0.0.0/8 such as 127.0.0.1, and ::1) or localhost is accepted; proxies and redirects are not followed. No speech engine is bundled and no paid online speech service is used | The narration script and the voice settings (voice ID, speed, volume, pitch, intonation), as plain HTTP requests with the User-Agent `SashimonoEdit/<version> (narration)`. Nothing leaves the computer. The script is not included in what the assistant's tool returns; the voice list, the voice credits and the engine's terms text are returned to the assistant like the app's own settings | Do not ask the AI assistant for narration, do not use the menu item and do not press the buttons. Nothing connects unless an engine is running |
| Command line (`Sashimono-cli.exe`, `Sashimono.exe --cli`, `python -m sashimono.cli`) | Never. Making, reading, editing and saving projects from the command line does not connect | Nowhere. Results are written only to standard output and, with `--json-out`, to a file on the computer | Nothing leaves the computer. The AI assistant is not used, and no consent to send is asked because nothing is sent. If another program (an AI tool, a batch file) reads the output, that is the work of the program the user chose to run | Nothing to turn off |
| Connections from outside AI tools (on this computer only, **off by default**) | Only while View → Settings… → "Accept connections from outside AI" (〔表示〕→〔設定…〕→「外の AI からの接続を受け付ける」) is on, when an AI tool the user set up (such as Claude Code or Codex) starts `Sashimono.exe --mcp` and calls a tool | Nothing leaves the computer through Sashimono Edit. `Sashimono.exe --mcp` talks MCP over its standard input and output with the AI tool that started it, and passes each request to the running app through a Windows named pipe (`\\.\pipe\SashimonoEdit-mcp-<user SID>`) that only the current Windows user can open; connections from other computers are refused, and the `--mcp` side checks that the app on the other end runs as the same user. When the setting is off the pipe does not exist | 12 tools that read the project (project settings, media, tracks, clips, scenes, markers, effects, subtitles, chapters, selection and screen state) and the edits that can be undone (placing, moving, trimming and deleting clips, text, effects, keyframes, markers, tracks, scenes and subtitle corrections). Each edit runs only after the user allows it in a window of the app that names the outside AI (unless "外の AI の変更を自動で承認する", Auto-approve changes from outside AI, is on; off by default and separate from the AI panel's auto-approve), lands as one undo step named after the outside AI, and waits while the AI assistant inside the app is working. It is refused without changing the project if the user does not answer, or the assistant does not finish, within "外の AI の頼みを待つ長さ" (default 45 seconds), or if the outside AI disconnects or cancels, another project is opened, or the project changes while it waits. File paths given by the outside AI are accepted only inside the project folder and the explorer folders registered for AI use. Saving, exporting, opening files, narration, undo and redo, the shared clipboard, the selection, the playhead, questions and the work plan are not listed and are refused even if called by name. The outside AI's own name and version and the process ID of `Sashimono.exe --mcp` are passed to the app only to show them in the window and the undo history. Results go to the AI tool that called them, which may send them to its own provider (for example Anthropic or OpenAI) under that provider's terms. Frames, text and file names follow the same "AI へ送る物" (What is sent to the AI) choices and dialog as the AI assistant; answers given in the dialog for the outside AI are kept apart from the AI panel's answers, and items sent are recorded in the same local record | Leave the setting off (the default), or turn it off. Remove `Sashimono.exe --mcp` from the AI tool's MCP settings |
| HTTP API (on this computer only, **off by default**) | Only while View → Settings… → "Accept the HTTP API" (〔表示〕→〔設定…〕→「HTTP の API を受け付ける」) is on, when a program on the same computer sends a request | Nothing leaves the computer through Sashimono Edit. The app listens on `127.0.0.1` only (port 47823 by default, changeable in Settings) and refuses requests from other addresses, with a different `Host`, or from web pages (an `Origin` header, or a `Sec-Fetch-Site` header other than `none`). Every request except `/v1/nonce` must prove it knows the passphrase shown in Settings (signed with HMAC-SHA256, or as a bearer token). When the setting is off the port is not opened | The same read tools and undoable edits as connections from outside AI tools, with the same approval window (unless "HTTP の API の変更を自動で承認する", Auto-approve changes from the HTTP API, is on; off by default and separate from the outside AI setting), the same waiting time, the same folder limits and the same "AI へ送る物" (What is sent to the AI) choices. The name the program sends in the `X-Sashimono-Client` header is shown only in the window and the undo history. Results go only to the program that called | Leave the setting off (the default), or turn it off. Regenerating the passphrase in Settings makes the old one stop working |

Links in the Help menu (manual, reports) and in update messages (release notes, releases page) open
in the user's web browser; the program itself does not connect when they are opened.
Help → Roll back to the previous version (〔ヘルプ〕→〔前の版に戻す…〕) uses the copy kept on the
computer and does not connect.
Help → Create diagnostic information (〔ヘルプ〕→〔診断情報を作る…〕) builds a report from records kept
on the computer (errors that were not handled and runs that did not end normally), hides file names,
places, subtitles and keys, and shows it to the user. It is never sent: the user reads it, saves it,
and attaches it to a report themselves.

---

## 日本語

Planned: free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

（予定 SignPath.io の無料のコード署名を使い、証明書は SignPath Foundation が持つ）

> 最初の申し込み（2026 年 10 月）は、まだ広く知られていないという理由で SignPath Foundation に通らなかった
> 知られるようになったら申し込み直す 0.2.10 までの版は署名していない
> 署名した版を出し始めたら、このページを直す

### 署名する物

- リリースの zip（[GitHub Releases](https://github.com/kagemorikosame/sashimono-edit/releases) の
  `SashimonoEdit-<版>-windows-x64.zip`）の中の、Sashimono Edit 本体の `Sashimono.exe` だけ
- `Sashimono.exe` は、このリポジトリのソースから GitHub Actions（`windows-latest`）で組む
  `v*` のタグを push すると `.github/workflows/release.yml` が `.github/workflows/package.yml` を呼ぶ
  PyInstaller の起動部は同じジョブでソースから組み直し、PyPI の既成の物は使わない
- zip の中の第三者の物（Python・Qt / PySide6・FFmpeg ほか、[THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)
  にある DLL や部品）は、このプロジェクトでは署名しない
- 開発者の機械で組んだ物には署名しない

### 役割

一人で開発しているので、役割はすべてリポジトリの持ち主が担う

| 役割 | 担う人 |
|---|---|
| 作る人と見る人（Committers and reviewers） | [kagemorikosame](https://github.com/kagemorikosame)（リポジトリの持ち主） |
| 承認する人（Approvers） | [kagemorikosame](https://github.com/kagemorikosame)（リポジトリの持ち主） |

- `main` へは PR で入れる決まり（ブランチの保護で CI が通ることを求める） 他の人（Dependabot を含む）の PR は、
  持ち主が見てからマージする
- 署名の頼みは、版ごとに承認する人が手で承認する
- 役割を持つ人は、GitHub と SignPath の両方で二段階認証を使う

### 個人情報の扱い

Sashimono Edit は、利用者が求めるか、通信する機能を利用者が入れない限り、ほかのネットワークの
システムへ情報を送らない ただ 2 つ、下の更新の確かめと、AI アシスタントを入れた後の AI の部品の
更新だけは**既定で入っている**
使い方の統計・落ちたときの報告・利用者を見分ける値は集めない 通信するのは次の所だけ

**既定で入っている通信: 更新の確かめ** 配布版（GitHub Releases の zip）は、起動して 3 秒ほど後に
新しい版を確かめる（6 時間に 1 回まで） 送るのは、GitHub の上の更新の目録とその署名を読む HTTPS の
GET の頼みだけ（名乗りは `SashimonoEdit/<版> (auto-update)` プロジェクトの中身・ファイル名・設定・
利用者を見分ける値は送らない） 新しい版が見つかれば裏で zip を落として確かめ、既定では入れる前に尋ねる
切るには〔表示〕→〔設定…〕の「起動したときに新しい版を確かめる」を外す ソースから動かした物は
起動のときに確かめない

**AI アシスタントを入れた後に既定で入る通信: AI の部品の更新** 新しい Claude のモデルは、
Claude Agent SDK に同梱の新しい Claude Code でないと使えない 配布版で AI アシスタントを入れて
あれば、起動して 1 分ほど後に Python Package Index から `claude-agent-sdk` の版の一覧を読む
（1 日に 1 回まで 名乗りは `SashimonoEdit/<版> (component-check)` ほかには何も送らない） 試した範囲
（`>=0.2.174,<0.3`）の中に新しい版があれば、pip で別の置き場へ裏で入れてから入れ替える
アシスタントが応えている間は入れない 選んだモデルが Claude Code が古いために断られたときも 1 度だけ
同じことをする 切るには〔表示〕→〔設定…〕の「AI の部品を自動で新しくする」を外す ソースから
動かした物はこれをしない

ほかの通信は、どれも利用者が何かをしたとき（導入ボタンを押す・字幕起こしを始める・AI アシスタントへ
指示を送る）だけ

| 機能 | いつ通信するか | どこへ | 何を送るか | 切り方 |
|---|---|---|---|---|
| 更新の確かめ（配布の zip の版だけ **既定で入**） | 起動して 3 秒ほど後（6 時間に 1 回まで）と、〔ヘルプ〕→〔更新を確かめる…〕を選んだとき | いつも `https://github.com/kagemorikosame/sashimono-edit/releases/latest/download/update.json` と `https://github.com/kagemorikosame/sashimono-edit/releases/latest/download/update.json.sig` 「ベータ版も受け取る」（既定は切）を入れていれば、`https://github.com/kagemorikosame/sashimono-edit/releases/download/beta/update.json` と `https://github.com/kagemorikosame/sashimono-edit/releases/download/beta/update.json.sig` も 転送は HTTPS（443 番）で `github.com`・`objects.githubusercontent.com`・`release-assets.githubusercontent.com` へだけ追う | HTTPS の GET の頼みだけ 名乗り（User-Agent）は `SashimonoEdit/<版> (auto-update)` プロジェクトの中身・ファイル名・設定・利用者を見分ける値は送らない HTTPS で通信する以上、IP アドレスは GitHub から見える | 〔表示〕→〔設定…〕の「起動したときに新しい版を確かめる」を切る 切っても〔ヘルプ〕→〔更新を確かめる…〕で手で確かめられる |
| 更新を落とす（既定で入 確かめと一緒） | 確かめて新しい版が見つかったとき 裏で落とす | 署名した `update.json` に書いた zip の URL（GitHub のリリースの資産） 上の 3 つのホストの外の URL は断る | 落とす頼みだけ（名乗りは上と同じ） 使う前に目録の署名（Ed25519）と zip の SHA-256 を確かめる 既定では入れる前に尋ねる（「新しい版を入れる前に尋ねる」） | 更新の確かめと同じ設定 |
| 後から入れる部品（字幕起こし・話者の分離・AI アシスタント・画面の解析・飾った文字の読み取り（RapidOCR） RapidOCR の読み取りのモデルは包みの中にあり、使うときに落とさない）の導入 | 利用者がアプリの中の導入ボタンを押したときだけ 走らせるコマンドは走らせる前に画面に出す | pip で Python Package Index（`pypi.org`・`files.pythonhosted.org`） | 包みを落とす頼み pip は決まった名乗り（pip・Python・OS の版）を付ける | 導入ボタンを押さない 既定では何も入れない |
| 顔の検出のモデル（画面の解析） | 利用者が画面の解析の部品を入れたとき（〔表示〕→〔設定…〕→〔画面の解析の部品…〕）だけ pip が終わった直後 取得元は始める前に画面に出す | `https://media.githubusercontent.com/media/opencv/opencv_zoo/<決めたコミット>/models/face_detection_yunet/face_detection_yunet_2026may.onnx`（YuNet MIT 約 230 KB） 置き場は `%LOCALAPPDATA%\Sashimono\models` | HTTPS の GET の頼み 1 つだけ 名乗りは `SashimonoEdit/<版> (model-download)` ほかには何も送らない 決めた SHA-256 と大きさで照らし、違えば使わない **文字と顔は手元で調べ、絵は外へ送らない** | 画面の解析の部品を入れない |
| 後から入れる部品の新しい版の確かめ | 利用者が導入の欄の〔更新を確かめる〕を押したときだけ | `https://pypi.org/pypi/<部品の名前>/json`（Python Package Index の版の一覧） | HTTPS の GET の頼み 1 つだけ 名乗りは `SashimonoEdit/<版> (component-check)` ほかには何も送らない | ボタンを押さない |
| AI の部品の更新（配布の zip の版だけ **AI アシスタントを入れた後は既定で入**） | 起動して 1 分ほど後（1 日に 1 回まで）と、選んだモデルを Claude Code が古いために断られたときに 1 度 アシスタントが応えている間はしない | `https://pypi.org/pypi/claude-agent-sdk/json` を読んでから、pip で Python Package Index（`pypi.org`・`files.pythonhosted.org`）から落とす | 版の一覧を読む頼み（名乗りは `SashimonoEdit/<版> (component-check)`）と pip の落とす頼み（pip の決まった名乗り） 入れるのは試した範囲の中の版だけ 新しい版は別の置き場へ入れ終えてから入れ替えるので、途中で失敗しても今の版が残る | 〔表示〕→〔設定…〕の「AI の部品を自動で新しくする」を切る 切っても導入の欄から手で更新できる |
| 字幕起こしのモデル | まだ落としていないモデルで、初めて字幕起こしを始めたとき | faster-whisper と huggingface_hub を通して Hugging Face Hub（`huggingface.co`） 置き場は `%USERPROFILE%\.cache\huggingface\hub`（`HF_HOME` があればその下） | モデルを落とす頼みだけ（落とす部品の決まった頭書きが付く） **音声は手元で起こし、外へ送らない** | 字幕起こしを使わない |
| 話者の分離のモデル | 話者の分離の部品を入れた後、初めて〔話者を分ける…〕で分けたとき | huggingface_hub を通して Hugging Face Hub（`huggingface.co` 登録の要らない公開の置き場 `csukuangfj/sherpa-onnx-pyannote-segmentation-3-0` と `csukuangfj/speaker-embedding-models`） 置き場は字幕起こしのモデルと同じ | モデルを落とす頼みだけ（落とす部品の決まった頭書きが付く） **音声は手元の sherpa-onnx で分け、外へ送らない** | 話者の分離の部品を入れない |
| AI アシスタント | 利用者が入れて、AI パネルで指示を送ったときと、AI パネルの「ログイン…」を押したとき（Claude Code が別の窓で開き、利用者がそこでログインする）だけ | Claude Code（Claude Agent SDK に同梱）を通して Anthropic へ 利用者自身の Claude のログインか API キーを使う | 利用者の指示、アシスタントの質問への答え、アシスタントへの決まった説明、モデルが呼んだ編集の道具の結果、長い作業でアシスタントが書く計画（自分で書いた目標と手順と、計画を作った元の指示 〔続ける〕で続きを頼んだときに読み直す アプリを閉じるまで、同じ作品を開いている間だけ持つ） いつも送る物は、編集の構成（プロジェクトの設定・トラック・クリップの位置・エフェクトとその値・シーン・操作の履歴・混ぜた音から測った数 音量の推移・無音の所・話し声か音楽かの見立て・画面の表示 タイムラインの見えている範囲・再生しているか・タイムラインと素材一覧と字幕パネルで選んでいる物・グラフエディタが出している値・書き出しの進み具合）とアプリ自身の設定（好み・ショートカット・画面配置・版・更新の様子・保存したプリセットとエイリアスとテンプレートの棚の名前・AviUtl の互換性レポートの記録・エクスプローラーで AI に使わせる分類と BGM を自動で付けてよいか） **初めて送る前に尋ねる物**（それぞれ 1 つの設定 既定は「送る前に尋ねる」）は、プレビューを描いた絵（音量の推移のグラフも）、字幕とテキストのクリップの文（字幕起こしの結果・目印の名前・タイムラインのメモの本文（「AI に読ませない」メモは送らない）・作品の編集の方針・AI が絵を見て覚えた場面の説明・手元の OCR で画面から読み取った文字）、素材のファイル名と置き場のパス・作品と書き出しの場所（持ち出し用パッケージの書き出し先と展開した場所を含む）・テンプレートの棚のフォルダの名前・エフェクトが読む画像とスクリプトの置き場の場所・エクスプローラーに登録したフォルダの場所と、AI に使わせる分類のフォルダの中の素材のファイル名とフォルダの名前 尋ねる窓には何をどこへ送るかと、送る中身の下見（文の行数と文字数と頭の行・絵の縮小・名前と場所とその伏せ字）を出す 読み取りだけの道具は下見のために先に動かし、結果は「送る」と答えた後にだけアシスタントへ返す 送った物の記録（日時・道具・種類・件数 中身は残さない）を設定の置き場の `ai_sends.json` に 90 日まで残し、設定で切ることも消すこともできる 種類ごとに最後に送った物の中身はアプリを閉じるまでだけ持つ 「送る（次からは尋ねない）」は覚え、「アプリを閉じるまで送る」と「送らない」は設定に書かない 送らないと決めた絵と文を使う道具は動かさず（取り消し・やり直しと操作の履歴と途中で止まった指示の引き継ぎと計画を読む道具とクリップの値を変える・読む道具だけは動かし、結果の中の文を〔伏せ字〕にする）、名前と場所は〔素材 m_…〕のような伏せ字にして送る 絵と字幕の文を OS のクリップボードへ写す道具も、絵と文字の同じ選び方に従う Anthropic での扱いは Anthropic の規約と個人情報の方針による Claude Code の組み込みの道具（ファイルの読み書き・シェル・Web）は止めてある Claude Code の自動メモは止めてあり、本人のメモは送らない 会話の記録も止めてあり、会話の全文と絵はこの機械に残さない（前の版が `%USERPROFILE%\.claude\projects` に残した記録は、本人が消すまで残る） Claude Code 自身が、環境の欄（作業場所の場所 Windows のユーザー名を含むことがある・OS）とログインしたアカウントのメールを会話に足す ログインの情報を Sashimono Edit は読まず、持たない | AI アシスタントを入れない、または指示を送らず「ログイン…」も押さない 送る物は〔表示〕→〔設定…〕の「AI へ送る物」で、絵・文字・名前と場所ごとに「送る前に尋ねる」「尋ねずに送る」「送らない」から選ぶ |
| ナレーションの声（自分の機械の中だけ） | AI アシスタントに声の一覧を読ませたときとナレーションを作らせたとき（list_voices・generate_narration WAV を書くのは毎回確かめる）と、〔字幕〕→〔ナレーションを作る…〕を選んだときと、〔表示〕→〔設定…〕かその窓の〔声の一覧を読む〕〔規約を見る〕を押したときだけ | 利用者が同じ機械に入れて起動した音声合成のエンジンだけ 場所は〔表示〕→〔設定…〕の「ナレーション: エンジンの場所」（既定は VOICEVOX の `http://127.0.0.1:50021` AivisSpeech は `http://127.0.0.1:10101`） 受け付けるのはループバックの番地（127.0.0.1 など 127.0.0.0/8 と ::1）か localhost への http だけで、プロキシと転送は通さない 音声合成の部品は同梱せず、外の有料の音声合成のサービスは使わない | ナレーションの台本の文と声の設定（声の ID・速さ・音量・高さ・抑揚） 名乗りは `SashimonoEdit/<版> (narration)` の素の HTTP の頼み 機械の外へは出ない 台本の文はアシスタントの道具の結果に入れない 声の一覧・声の表記・エンジンの規約の文は、アプリ自身の設定と同じくアシスタントへ返す | AI アシスタントにナレーションを頼まず、メニューも使わず、ボタンを押さない エンジンが動いていなければどこへもつながない |
| コマンドの行（`Sashimono-cli.exe`・`Sashimono.exe --cli`・`python -m sashimono.cli`） | しない コマンドの行で作品を作る・読む・編集する・保存するのは通信しない | どこへも 結果は標準出力と、`--json-out` を渡したときの手元のファイルへ書くだけ | 何も外へ出ない AI アシスタントは使わず、送らないので送る前の同意も尋ねない 外のプログラム（AI の道具・バッチ）が出力を読むのは、使う人が自分で選んで動かした道具の働き | 切る物は無い |
| 外の AI からの接続（自分の機械の中だけ **既定は切**） | 〔表示〕→〔設定…〕の「外の AI からの接続を受け付ける」を入れている間に、利用者が設定した外の AI（Claude Code・Codex など）が `Sashimono.exe --mcp` を起こして道具を呼んだときだけ | Sashimono Edit からは外へ出ない `Sashimono.exe --mcp` は起こした外の AI と標準入出力で MCP を話し、要求を 1 つずつ Windows の名前付きパイプ（`\\.\pipe\SashimonoEdit-mcp-<ユーザーの SID>` Linux と macOS は今のユーザーだけの置き場の Unix ドメインソケット）で起動中のアプリへ渡す 受け口は今のユーザーだけが開け、別の PC からの接続は断る `--mcp` の側も、相手のアプリが同じユーザーで動いているかを確かめてから送る 設定が切のときは受け口が無い | 出すのは作品を読むだけの 13 個の道具（作品の設定・素材・トラック・クリップ・シーン・目印・メモ・エフェクト・字幕・チャプター・選択と画面の様子）と、取り消せる編集（クリップを置く・動かす・切る・消す、テキスト・エフェクト・キーフレーム・目印・メモ・トラック・シーン・字幕の直し） 編集は、外の AI の名前を書いたアプリの窓で利用者が許したときだけ行う（「外の AI の変更を自動で承認する」が入なら窓を出さない 既定は切で、AI パネルの自動の承認とは別） 取り消し 1 回で戻る段として、外の AI の名前を付けて積む アプリの中の AI が作業中なら終わるまで待つ 「外の AI の頼みを待つ長さ」（既定 45 秒）のうちに答えが無い・作業が終わらない・外の AI が切れたか取り消した・別の作品を開いた・待つ間に作品が変わったときは、作品を変えずに断る 外の AI が渡したファイルの場所は、作品のフォルダとエクスプローラーで AI に使わせる分類に登録したフォルダの中だけ受ける 保存・書き出し・ファイルを開く・ナレーション・取り消しとやり直し・コピーの置き場・選択・再生位置・質問と計画の道具は一覧に出さず、名前で呼ばれても断る 外の AI の名乗り（名前と版）と `Sashimono.exe --mcp` のプロセスの番号は、窓と取り消しの名前に出すためだけにアプリへ渡す 結果は呼んだ外の AI へ渡り、その AI が自分の提供元（Anthropic・OpenAI など）へその規約で送りうる 絵・文・ファイルの名前は AI アシスタントと同じ「AI へ送る物」の設定と確かめの窓に従う 外の AI の分の窓の答えはアプリの中の AI パネルの答えと分けて持ち、送った物は同じ手元の記録に残す | 設定を切ったままにする（既定）か切る 外の AI の MCP の設定から `Sashimono.exe --mcp` を外す |
| HTTP の API（自分の機械の中だけ **既定は切**） | 〔表示〕→〔設定…〕の「HTTP の API を受け付ける」を入れている間に、同じ機械のプログラムが要求を送ったときだけ | Sashimono Edit からは外へ出ない アプリは `127.0.0.1` だけで受け（既定のポートは 47823 設定で変えられる）、ほかの番地からの要求・`Host` が違う要求・ブラウザのページからの要求（`Origin` の見出しか、`none` 以外の `Sec-Fetch-Site` の見出しがある）は断る `/v1/nonce` 以外の要求は、設定画面に出る合言葉を知っていることを示さないと断る（HMAC-SHA256 の署名か、Bearer の見出し） 設定が切のときはポートを開かない | 外の AI からの接続と同じ読むだけの道具と取り消せる編集 許可の窓（「HTTP の API の変更を自動で承認する」が入なら窓を出さない 既定は切で、外の AI の設定とは別）・待つ長さ・受けるフォルダの範囲・「AI へ送る物」の設定も同じ 呼んだプログラムが `X-Sashimono-Client` の見出しで送る名乗りは、窓と取り消しの名前に出すためだけに使う 結果は呼んだプログラムへだけ返す | 設定を切ったままにする（既定）か切る 設定画面で合言葉を作り直すと、前の合言葉では呼べなくなる |

〔ヘルプ〕の中のリンク（使い方・報告の受け口）と、更新の知らせの中のリンク（変わった所・配布のページ）は、
利用者のブラウザで開く 開くときにアプリ自身は通信しない
〔ヘルプ〕→〔前の版に戻す…〕は手元に残した前の版を使い、通信しない
〔ヘルプ〕→〔診断情報を作る…〕は、手元に残した記録（拾われなかったエラーと正しく終わらなかった起動）から
報告を作り、ファイルの名前・場所・字幕・鍵を伏せて本人に見せる 送らない 本人が読んで保存し、自分で報告に添える
