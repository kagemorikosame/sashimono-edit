"""外の AI（Claude Code・Codex）から、起動中のアプリへ繋ぐ受け口（#559）

外の AI は ``Sashimono.exe --mcp`` を標準入出力の MCP サーバとして起こす その子は
編集画面を出さず、Windows の名前付きパイプで起動中のアプリへ要求を中継するだけ
保存していない作品はアプリのメモリにしか無いので、ファイルを読む形では届かない

層の分け方:

- :mod:`~sashimono.external.mcp` — MCP の JSON-RPC（標準入出力の 1 行 1 通）
- :mod:`~sashimono.external.pipe` — 名前付きパイプ（今のユーザーだけが開ける）
- :mod:`~sashimono.external.relay` — ``--mcp`` の入口 MCP の要求をパイプへ中継する
- :mod:`~sashimono.external.limits` — 1 通の大きさの上限

**このパッケージは Qt も AI の部品も読まない** ``--mcp`` の子は外の AI が道具を使うたびに
起こされうるので、編集画面の部品（PySide6 と :mod:`sashimono.ai` の一式 起動に 1 秒以上）を
読むと待たせる 読まないことは試験で押さえている アプリの側の受け口は
:mod:`sashimono.ai.remote` で、契約（:mod:`sashimono.ai.contract`）とブリッジはそちらが持つ
``claude_agent_sdk`` と ``mcp`` の包みにも頼らない どちらも配る zip に入っておらず、
AI 連携を入れていない人も外の AI から繋げるように
"""
