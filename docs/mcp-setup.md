# 共通 MCP サーバー（`esagent`）のセットアップ手順

E.S. Agent の `esagent/mcp_server.py` を各 AI クライアントへ登録すると、**Claude Code / Codex / Antigravity / Gemini CLI のどこからでも共通のタスク・記憶・プロジェクト文脈・カレンダー予定・黒猫 Es への進捗通知（`notify_es`）** を利用できます。

## 起動コマンド（共通）

- コマンド: `python`
- 引数: `["C:\\ESAgent\\esagent\\mcp_server.py"]`
- トランスポート: `stdio`

## 1. Claude Code

```powershell
claude mcp add esagent -- python C:\ESAgent\esagent\mcp_server.py
```

## 2. Gemini CLI

```powershell
gemini mcp add esagent python C:\ESAgent\esagent\mcp_server.py
```

## 3. Codex CLI

`~/.codex/config.toml` に以下を追記します:

```toml
[mcp_servers.esagent]
command = "python"
args = ["C:\\ESAgent\\esagent\\mcp_server.py"]
```

## 4. Antigravity

Antigravity の MCP 設定ファイル（`mcp_config.json`）の `mcpServers` に以下を追記します:

```json
{
  "mcpServers": {
    "esagent": {
      "command": "python",
      "args": ["C:\\ESAgent\\esagent\\mcp_server.py"]
    }
  }
}
```

## 提供されるツール一覧（`--mode full`、12 ツール）

| ツール | 役割 |
|---|---|
| `list_tasks` / `get_task` / `add_task` / `update_task` | タスク一覧・詳細・追加・更新 |
| `complete_handoff` | 引き継ぎ作業の完了要約をタスクメモへ書き戻す |
| `get_memories` / `add_memory` | Es の記憶（好み・方針・前提）の読み書き |
| `get_project_context` | プロジェクト一覧（説明・フォルダ）の取得 |
| `get_recent_chat` | E.S. Agent の直近会話履歴の取得 |
| `get_calendar_events` | キャッシュ済み Google カレンダー予定の取得 |
| `notify_es` | デスクトップ黒猫 Es の吹き出し・発言ログへ進捗・完了を通知 |
| `hub_sync` | 並列作業の管制（`claim` / `memo` / `heartbeat` / `peers` / `release`、#355） |

`list_tasks` は id・タイトル・状態・締切・プロジェクトだけを返す（メモは `get_task` で取る）。返事は空白なしの JSON。

## 作業エージェント向けの軽量モード（`--mode worker`、#355）

コードを書くエージェントは、ツールを 6 個（`list_tasks` / `get_task` / `update_task` / `complete_handoff` / `hub_sync` / `notify_es`）に絞り、
説明も短くした `--mode worker` で登録すると、毎ターン入力に乗るツール定義がおよそ半分になる。

```powershell
claude mcp add esagent -- python C:\ESAgent\esagent\mcp_server.py --mode worker
```

環境変数 `ESAGENT_MCP_MODE=worker` でも切り替えられる。

## MCP を使わない軽量 CLI（`esagent/agent_cli.py`、#355）

着手と完了のときだけシェルで呼ぶので、ツール定義の固定費が 0 になる。Unity の実装や単体テストのような、
EsAgent と着手時・完了時だけ連動すれば足りる作業はこちらを使う。

```powershell
# 着手・排他ロック取得（衝突なら終了コード 3 と ok:false）
python C:\ESAgent\esagent\agent_cli.py claim --project SymphonyKillChord --agent claude --task 42 --paths Assets/Scripts/Audio/
# 他エージェントの稼働状況（--agent を付けると未読の連絡も受け取る）
python C:\ESAgent\esagent\agent_cli.py peers --project SymphonyKillChord
# 共有メモ（200 字以内）
python C:\ESAgent\esagent\agent_cli.py memo --project SymphonyKillChord --agent claude "IBeatSyncにGetPhase追加"
# 長い作業の延長・人の確認待ち
python C:\ESAgent\esagent\agent_cli.py heartbeat --session <id> [--waiting]
# 作業完了・ロック解放・黒猫 Es への通知
python C:\ESAgent\esagent\agent_cli.py done --session <id> --summary "同期修正完了・テスト通過"
# 外部フックからの軽量通知（トークン消費ゼロ）
python C:\ESAgent\esagent\agent_cli.py notify --agent claude --event waiting
# 共有リソースの排他ロック・1ターンラッパー・4エージェント共通 Hook
python C:\ESAgent\esagent\agent_cli.py lock --resource unity-editor --agent claude --wait 180
python C:\ESAgent\esagent\agent_cli.py unlock --resource unity-editor --force
python C:\ESAgent\esagent\agent_cli.py locks
python C:\ESAgent\esagent\agent_cli.py run unity-editor -- dotnet test
python C:\ESAgent\esagent\agent_cli.py hook --phase pre
# .es-agent/ を作り直す
python C:\ESAgent\esagent\agent_cli.py setup [--project SymphonyKillChord]
```

`--project` は、作業フォルダが登録済みプロジェクトのフォルダの中なら省略できる。`--cwd` と `--branch` は今のフォルダと Git のブランチが入る。

| 使い分け | 向いている作業 |
|---|---|
| `--mode worker` の MCP | 会話の途中で何度もタスクを見たり更新したりする対話的な作業 |
| `agent_cli.py` | 着手時と完了時だけ EsAgent と連動する局所的な作業（固定費 0） |

## プロジェクト側の `.es-agent/`（#355）

EsAgent は起動時と、管理画面でプロジェクトのフォルダを設定したときに、各プロジェクトのフォルダ（とその Git worktree すべて）へ次を書く。

- `.es-agent/PROTOCOL.md` … いつ `claim` / `memo` / `done` を呼ぶかだけの 10〜15 行
- `.es-agent/skills/esagent-workflow/SKILL.md` … 衝突時・引き継ぎ・タスク分割の詳しい手順（必要なときだけ読む）
- `.git/info/exclude` に `/.es-agent/` を 1 回だけ追加（`.gitignore` は変えないので、チームのリポジトリに差分は出ない）

止めるときは `config.json` の `"agent_hub_setup": false`（管理画面の「エージェント管制」でも切り替えられる）。

## 各エージェントのグローバル入口（1 回だけ）

プロジェクトの `CLAUDE.md` や `AGENTS.md` は変えず、各エージェントのグローバル設定
（`~/.claude/CLAUDE.md`、`~/.codex/AGENTS.md`、`~/.gemini/GEMINI.md` など）に次の 1 文を足す。

```text
作業ディレクトリ直下に `.es-agent/PROTOCOL.md` が存在する場合、コード実装・編集の着手前と完了時にのみそれを参照し、EsAgent 経由で着手宣言（claim）と完了報告（done）を行うこと。
```

## 並列作業の約束（Unity）

同じ作業フォルダで複数のエージェントが同時に編集すると、別のファイルでも Unity の `.meta` 生成・再コンパイル・Git のインデックス更新がぶつかる。
並列作業は必ず `git worktree add` で別のフォルダに分ける。Unity プロジェクトでは `claim` に作業フォルダ（CLI は今のフォルダ、MCP は `cwd`）が必須で、同じ作業コピー（そのサブフォルダを含む）での 2 つ目の `claim` は `reason: same_worktree` で止まる。

稼働中のエージェントとロックは、チャット画面の右ペイン「稼働中のエージェント」に出る（異常終了したセッションは「強制解放」でロックを外せる）。

## 外部エージェントの自動通知と CLI フック（トークン消費ゼロ、#361）

外部エージェント側の LLM に `notify_es` を呼ばせなくても、EsAgent 内部の操作フックと外部 CLI のライフサイクルフックから黒猫 Es の吹き出し・TTS へ自動通知できます。

### 通知の 2 系統とイベント種別

| イベント種別 (`event`) | 発火経路 | 既定メッセージ例 | クールダウン扱い |
|---|---|---|---|
| `task_added` | MCP `add_task` 成功時 | `タスク「〇〇」を登録したよ` | 通常（`cooldown_sec` 以内は TTS をスキップし吹き出しのみ更新） |
| `claim` | `agent_hub.claim` 成功時 | `<project>「〇〇」の作業を始めたよ` | 通常 |
| `conflict` | `agent_hub.claim` 衝突時 | `<project> でロックがぶつかって止まったよ` | 優先（クールダウン免除・1 秒以内の同一メッセージ重複のみ抑止） |
| `waiting` | `heartbeat --waiting` 初回遷移 / CLI Hook | `確認待ちで止まってるよ` | 優先（即時発話） |
| `error` | CLI Hook / ラッパー異常終了 | `エラーで止まっちゃったよ` | 優先（即時発話） |
| `done` | `agent_hub.release` / CLI Hook (`Stop`) | `作業が終わったよ` | 通常 |
| `info` | `notify_es` / `agent_cli.py notify` 既定 | `お知らせがあるよ` | 通常 |

### `agent_cli.py notify` の使い方

```powershell
# 承認待ち通知（--message 省略時は定型文を自動適用）
python C:\ESAgent\esagent\agent_cli.py notify --agent claude --event waiting

# エラー停止通知（カスタムメッセージ指定）
python C:\ESAgent\esagent\agent_cli.py notify --agent codex --event error --message "テスト実行で失敗したよ"

# 吹き出しと発言ログのみ（TTS なし）
python C:\ESAgent\esagent\agent_cli.py notify --agent gemini --event info --no-speak --message "調査メモを更新したよ"
```

EsAgent サーバーが起動していない場合でも、`utterances` DB への記録のみ行って終了コード `0` で終了します。

### Claude Code の Hook 設定例（`~/.claude/settings.json`）

Claude Code のグローバル設定 `~/.claude/settings.json` に `Notification` / `Stop` フックを登録すると、承認待ちや作業完了時に LLM のトークンを消費せず即時通知できます。

```json
{
  "hooks": {
    "Notification": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "python C:\\ESAgent\\esagent\\agent_cli.py notify --agent claude --event waiting"
          }
        ]
      }
    ],
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "python C:\\ESAgent\\esagent\\agent_cli.py notify --agent claude --event done"
          }
        ]
      }
    ]
  }
}
```

### Codex CLI / Gemini CLI での利用例

各 CLI のライフサイクルフック、またはコマンド終了ステータスを監視するラッパーから 1 行実行します。

```powershell
codex ...
if ($LASTEXITCODE -eq 0) {
  python C:\ESAgent\esagent\agent_cli.py notify --agent codex --event done
} else {
  python C:\ESAgent\esagent\agent_cli.py notify --agent codex --event error
}
```

### サーバー側の通知制御（`config.json` の `ai_notify`）

`config.json` に `ai_notify` ブロックを置くことで、全体の有効/無効、TTS のみのミュート、連投クールダウン秒数、イベント種別ごとの有効/無効を切り替えられます（未設定時はすべて有効・`cooldown_sec: 5`）。

```json
"ai_notify": {
  "enabled": true,
  "tts_enabled": true,
  "cooldown_sec": 5,
  "events": {
    "task_added": true,
    "claim": true,
    "conflict": true,
    "waiting": true,
    "error": true,
    "done": true,
    "info": true
  }
}
```

## 汎用リソースロック（FIFO 順番待ち）＆ 4 エージェント共通 Hook（#364）

`unity-editor` や `port:3000`（`npm run dev`）など、同時に 1 エージェントしか使えない共有リソースを SQLite（`resource_locks`、TTL 既定 5 分、FIFO 順番待ち）で排他制御します。MCP ツール定義を増やさず CLI と Hook のみで完結するため、エージェント側のトークン消費はゼロです。

### 1. 1 ターン完結ラッパー（`es-lock` / `agent_cli.py run`）

`C:\ESAgent\tools` を Windows の `PATH` に追加すると、`es-lock` コマンドで「FIFO 待機 → ロック取得 → コマンド実行 → 異常終了・Ctrl+C を含む確実な自動解放」を 1 行で行えます。

```powershell
es-lock unity-editor -- dotnet test
es-lock port:3000 --scope global -- npm run dev
python C:\ESAgent\esagent\agent_cli.py locks
python C:\ESAgent\esagent\agent_cli.py unlock --resource unity-editor --force
```

### 2. 4 エージェント共通 Hook（`agent_cli.py hook`）

`agent_cli.py hook --phase <pre|post|stop>` は標準入力（stdin）の JSON 形式の違い（`tool_name`/`tool_input` と Antigravity の `toolCall.name`/`toolCall.args`）を吸収し、`config.json` の `resource_hooks` に一致するツール・コマンドのときだけ自動でロック待機・解放を行います（非一致時は DB を開かず即座に終了コード 0）。

`config.json` の既定 `resource_hooks`:

```json
"resource_hooks": [
  {
    "tool": "mcp__unity__*",
    "resource": "unity-editor",
    "scope": "project",
    "ttl_min": 5,
    "wait_sec": 180
  },
  {
    "tool": "*",
    "command_contains": "npm run dev",
    "resource": "port:3000",
    "scope": "global",
    "ttl_min": 5,
    "wait_sec": 180
  }
]
```

#### Claude Code（`~/.claude/settings.json`）

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "", "hooks": [{ "type": "command", "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase pre --agent claude", "timeout": 190 }] }
    ],
    "PostToolUse": [
      { "matcher": "", "hooks": [{ "type": "command", "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase post --agent claude" }] }
    ],
    "Stop": [
      { "matcher": "", "hooks": [{ "type": "command", "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase stop --agent claude" }] }
    ]
  }
}
```

#### Codex CLI（`.codex/hooks.json` 等）

Claude Code と同じ `PreToolUse` / `PostToolUse` / `Stop` を設定します。初回または設定変更時は `/hooks` で信頼承認（ハッシュ紐付け）が必要です（未承認のフックは静かにスキップされます）。

#### Antigravity（`~/.gemini/config/hooks.json` または `.agents/hooks.json`）

stdin はキャメルケース（`toolCall.name` / `toolCall.args`）、`timeout` は秒単位です。

```json
{
  "PreToolUse": [
    { "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase pre --agent antigravity", "timeout": 190 }
  ],
  "PostToolUse": [
    { "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase post --agent antigravity" }
  ],
  "Stop": [
    { "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase stop --agent antigravity" }
  ]
}
```

#### Gemini CLI（`~/.gemini/settings.json` または `.gemini/settings.json`）

イベント名は `BeforeTool` / `AfterTool`、stdin は `tool_name` / `tool_input`、`timeout` は **ミリ秒** 単位です。

```json
{
  "hooks": {
    "BeforeTool": [
      { "matcher": "*", "hooks": [{ "type": "command", "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase pre --agent gemini", "timeout": 190000 }] }
    ],
    "AfterTool": [
      { "matcher": "*", "hooks": [{ "type": "command", "command": "python C:\\ESAgent\\esagent\\agent_cli.py hook --phase post --agent gemini" }] }
    ]
  }
}
```
