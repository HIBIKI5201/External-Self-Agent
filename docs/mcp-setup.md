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
