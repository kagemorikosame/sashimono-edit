<img src="docs/logo.png" width="96" align="left" alt="Sashimono Edit">

# Sashimono Edit

[日本語](README.md) | English

[![CI](https://github.com/kagemorikosame/sashimono-edit/actions/workflows/ci.yml/badge.svg)](https://github.com/kagemorikosame/sashimono-edit/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

<br clear="left">

**A free video editor for Windows (beta), written in Python.**<br>
It loads AviUtl scripts and YMM4 templates as they are, and keeps subtitles attached to the source media so they stay in sync through cuts.<br>
Ask the built-in AI assistant, or an external agent such as Claude Code or Codex over MCP, to edit your project, then review and approve each change on the timeline.

[![Download the latest release](https://img.shields.io/github/v/release/kagemorikosame/sashimono-edit?label=Download&style=for-the-badge&logo=windows)](https://github.com/kagemorikosame/sashimono-edit/releases/latest)

Get `SashimonoEdit-<version>-windows-x64.zip` from the Assets (Windows 10 / 11, 64-bit; no installer, just unzip).<br>
[Install](#install) · [Connect an AI agent](#control-it-from-an-ai-agent-mcp) · [Questions and ideas (Discussions)](https://github.com/kagemorikosame/sashimono-edit/discussions)

> [!NOTE]
> **From 0.2.9 the user interface can be shown in English** (see [Display language](#display-language)). Earlier versions are Japanese only.
> Menu names below are given in Japanese with the English label in parentheses, so they match either language.
> The manual ([Wiki](https://github.com/kagemorikosame/sashimono-edit/wiki)) is Japanese. Questions in English are welcome in Discussions.

![From an instruction in Claude Code to approval in Sashimono](docs/demo-external-ai.gif)

![The editor](docs/screenshot.png)

## What it does

- **Editing**: multi-track cutting (split, ripple delete, trim), keyframes with a graph editor, nested scenes and groups, markers and chapters.
  GPU-composited preview; heavy media such as 4K or screen recordings gets lightweight proxies in the background.
- **Look**: over 100 effects, 26 blend modes, transitions, text and shapes, a 3D camera with lights and shadows, scenery (snow, rain, clouds), presets and aliases picked from a thumbnail list.
- **Subtitles**: transcription (faster-whisper, installed on demand), cleanup, speaker separation, silence cutting, burn-in, SRT / VTT export.
  Subtitles belong to the source media, so cutting or retiming never knocks them out of sync.
- **AI**: the built-in assistant (Claude) edits for real and checks its own result from rendered frames and measurements.
  External agents (Claude Code, Codex) can read the open project over MCP and make undoable edits that you approve in the app.
  Your own tools and TypeScript code can call the same operations through a local HTTP API (see [Control it over HTTP](#control-it-over-http)).
- **Compatibility**: runs AviUtl scripts (Lua 5.1) and reads `.exo` / `.exa` / `.object`, AviUtl2 projects (`.aup2`), AviUtl2 aliases and YMM4 item templates.
  Since 0.2.10, camera controls and the built-in filters read from `.aup2` are drawn the way AviUtl2 draws them. Settings that are not supported yet (such as HSV color mixing in gradients) are listed in Compatibility → Compatibility Report….
  Templates can be placed on the timeline or applied only as a look to existing subtitles.
- **Export and hand-off**: GPU (NVENC, AMF, QSV) or CPU export to MP4, MOV, MKV, WebM and audio-only formats;
  a portable package (`.smex`) bundling a project with its media; a headless CLI (`Sashimono-cli.exe`).

## Install

1. Open the [latest release](https://github.com/kagemorikosame/sashimono-edit/releases/latest) and download `SashimonoEdit-<version>-windows-x64.zip` from Assets.
2. Extract the `Sashimono` folder **as a whole folder**. `%LOCALAPPDATA%\Programs` is recommended: you can write there without admin rights, so automatic updates work.
3. Run `Sashimono.exe` inside the folder. For a desktop icon, create a **shortcut**; do not copy `Sashimono.exe` out on its own.

Requirements: Windows 10 / 11 (64-bit) and a GPU with OpenGL 4.1 or later.
The executable is not code-signed yet, so Windows SmartScreen may show "Windows protected your PC" on first launch; choose "More info", then "Run anyway".

If it fails right away with "Failed to load Python DLL", the app cannot start at all, so check the folder first:
`Sashimono.exe` must sit next to its `_internal` folder, `_internal` must contain `python314.dll` (or it was cut short by extraction or quarantined by antivirus), and the folder should not be inside OneDrive.
If it starts but something does not work, open PowerShell in the `Sashimono` folder and run `.\Sashimono.exe --self-check | more` to see which component is failing.

### Linux preview

Starting with 0.2.11, the same Assets list includes a **preview** build for Linux, `SashimonoEdit-<version>-linux-x64.tar.gz`.
It has only been tested on WSL (Ubuntu inside Windows) and on Ubuntu in CI. **It has not been tested on a real Linux machine.**

Requirements: 64-bit (x86_64) Ubuntu 22.04 or later, or another distribution with glibc 2.35 or later, and a GPU and driver with OpenGL 4.1 or later.

1. Extract the tar.gz and put the `Sashimono` folder somewhere you can write to, as a whole folder (for example `~/.local/opt`).
2. Install the system libraries it needs (Ubuntu / Debian names; a desktop install already has most of them):

   ```
   sudo apt install libgl1 libegl1 libgl1-mesa-dri libglib2.0-0 libfontconfig1 \
     libdbus-1-3 libgssapi-krb5-2 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 \
     libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 \
     libxcb-shape0 libxcb-xkb1 libwayland-cursor0 libwayland-egl1 libportaudio2 \
     ca-certificates fonts-noto-cjk
   ```

3. Run `Sashimono` inside the folder. The command-line tool is `./Sashimono-cli`.

Differences from the Windows version:

- It does not update itself. It tells you when a new version is out; download it and replace the folder. Your settings (`~/.config/sashimono`), backups (`~/.local/state/sashimono`) and installed add-ons (`~/.local/share/sashimono`) are kept.
- AviUtl2 plug-ins (`.aux2` and other Windows binaries) cannot be used.
- Windows fonts are not available, so text in the same project may look different or change width.
- GPU rendering and encoding on real hardware, sound output, and Japanese input on GNOME or KDE have not been tested.

If something does not work, run `./Sashimono --self-check` and include the output in your report.

## Display language

From 0.2.9, the interface is available in Japanese and English.

- On the first launch on a PC whose Windows regional format (the locale used for dates and numbers) is not Japanese, Sashimono asks once whether to switch to English (or to an installed language pack for that language).
- To change it later, choose 表示 → 設定… (View → Settings), pick 表示の言語 (Display language), press OK, and restart Sashimono. The language changes on restart.
- Text that has no translation yet is shown in Japanese. Error messages from the AI tools are translated on screen; what is sent to the AI stays Japanese.

Other languages can be added without touching the code: put a language pack (a JSON table of translations) in `%APPDATA%\Sashimono\languages`, which 言語パックのフォルダを開く (Open language pack folder) under the Display language setting opens.
The format and the glossary used for English are in [docs/language-packs.md](docs/language-packs.md) (Japanese).

## Control it from an AI agent (MCP)

Since 0.2.8, an AI agent running on the same PC (Claude Code, Codex, or another MCP client) can read the project open in Sashimono Edit, including unsaved edits, and make undoable edits.
This is separate from the built-in assistant; the agent's plan and usage are with its own provider.

1. In 表示 → 設定… (View → Settings), turn on 外の AI からの接続を受け付ける (Accept connections from external AI) and press OK. It is off by default.
2. Open 表示 → 設定… again and copy the text under Claude Code に繋ぐ (Connect to Claude Code) or Codex に繋ぐ (Connect to Codex) with 〔コピー〕 (Copy), then register it:
   - **Claude Code**: paste the copied line into PowerShell and run it. It looks like this, with the path of your own `Sashimono.exe`
     (it is written for PowerShell; Command Prompt and Git Bash will not accept it):

     ```
     claude mcp add --scope user sashimono '--' 'C:\path\to\Sashimono\Sashimono.exe' --mcp
     ```

   - **Codex**: add the copied section to the end of `%USERPROFILE%\.codex\config.toml`.
     If the file already has a `[mcp_servers.sashimono]` section, replace that whole section instead; two sections with the same name break the file.

3. Restart the agent (in Claude Code, `/mcp` shows whether `sashimono` is connected). The first time it calls a tool, Sashimono asks whether to allow the connection: for this session only, or from now on.

Before every change to the project, the app asks for your approval (the default button is "deny"), and each change can be undone in one step.
If you turn on 外の AI の変更を自動で承認する (Approve external AI changes automatically) in Settings, it no longer asks; changes still go through Undo.
Saving, exporting, and opening files are not available to the agent. Only programs of the current Windows user on this PC can connect, through a named pipe.

| Can | Cannot |
|---|---|
| Read the project, clips, subtitles, media, and markers | Save, export, open, or create projects (anything Undo cannot revert) |
| Make undoable edits: add text, move, split or delete clips, fix subtitles, change volume, and more | Undo / Redo, use the clipboard, or wait on background analysis |
| Every change is undone with one Undo, labelled with the agent's name | Connect from another PC |

The full guide, including Codex approval settings and troubleshooting, is [docs/external-ai.md](docs/external-ai.md) (Japanese).

Sashimono Edit is listed on Glama, a directory of MCP servers:

[![kagemorikosame/sashimono-edit MCP server](https://glama.ai/mcp/servers/kagemorikosame/sashimono-edit/badges/score.svg)](https://glama.ai/mcp/servers/kagemorikosame/sashimono-edit)

### Control it over HTTP

Since 0.2.9, programs other than AI agents (your own tools, Node.js or TypeScript, any language) can read the open project and request undoable edits over HTTP.
The operations are the same as for external agents, and edits happen only when you allow them in the app.

1. In 表示 → 設定… (View → Settings), turn on HTTP の API を受け付ける (Accept the HTTP API) below the external AI section and press OK. It is off by default, and no port is opened while it is off.
2. Copy the passphrase under HTTP の API の合言葉 (HTTP API passphrase) with 〔コピー〕 (Copy) and give it to the calling program.
3. Send requests to `http://127.0.0.1:<port>`, where the port is the HTTP の API のポート (HTTP API port) setting (47823 by default). From TypeScript, the typed SDK in `sdk/typescript` makes the calls for you.

Only this PC (127.0.0.1) is accepted; other PCs and web pages cannot call it.
HTTP の API の変更を自動で承認する (Automatically approve changes from the HTTP API) skips the approval window and is separate from the external AI setting (off by default).
While it is listening, the status bar shows "HTTP API listening".
The full guide, with authentication, the list of operations, and the SDK, is [docs/http-api.md](docs/http-api.md) (Japanese).

## Questions, ideas, and bug reports

Please use [Discussions](https://github.com/kagemorikosame/sashimono-edit/discussions) rather than Issues: [Q&A](https://github.com/kagemorikosame/sashimono-edit/discussions/new?category=q-a), [Ideas](https://github.com/kagemorikosame/sashimono-edit/discussions/new?category=ideas), [Bug reports](https://github.com/kagemorikosame/sashimono-edit/discussions/new?category=bug-reports), [Compatibility](https://github.com/kagemorikosame/sashimono-edit/discussions/new?category=compatibility).
Issues track work the developers have confirmed.
To contribute, start with [CONTRIBUTING.md](CONTRIBUTING.md) (Japanese).

## License

The source code is MIT ([LICENSE](LICENSE)).
The distributed zip as a whole is offered under the GPL, because it bundles GPL components (libx264 and libx265 inside FFmpeg).
See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for every bundled component.

## Other documents

The full feature list is [docs/features.md](docs/features.md) (Japanese).
Everything else, including the subtitle and AI assistant details, AviUtl / YMM4 compatibility, and the CLI, is in the Japanese [README](README.md); step-by-step guides are in the [Wiki](https://github.com/kagemorikosame/sashimono-edit/wiki) (Japanese).
The English text here covers only the first steps; when the two differ, the Japanese README is current.
