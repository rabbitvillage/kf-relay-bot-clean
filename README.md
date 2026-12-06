# kf-relay-bot — Telegram customer-service relay bot template

Customers only ever talk to a **support bot**. The bot forwards each message into a
dedicated forum topic of a private staff group; staff reply inside that topic and the bot
relays the reply back to the customer. Customers never see staff members' personal
accounts, so any spam report can only target the bot.

This is a **template**: the only per-bot input is the bot token. Everything else
(code, settings, texts) is shared, and the owner can add, replace and disable bots from
inside Telegram without a developer.

## Architecture

| Component | What it does | Who touches it |
| --- | --- | --- |
| Support bots (`bot.py`, many) | Relay messages between customers and staff topics | Customers, staff |
| Manager bot (`manager.py`, one) | Lets the owner add / re-key / disable support bots, view status and the audit log | Owner only |
| Supervisor (`supervisor.py`) | Starts one process per support bot and restarts it when needed | Nobody (background) |
| Daily archive (`archive.py`) | Packs each day's transcripts into a `.tar` file and prunes old ones | Nobody (background) |
| `botctl` / `botctl.py` | Developer CLI: store tokens, list, check, re-issue bind codes | Developer |
| `query.py` | Read-only queries against a bot's SQLite database | Developer |
| `deploy.sh` | Builds a Docker image on a remote host over SSH and swaps containers with automatic rollback | Developer |

Each bot keeps its own SQLite database under `bots/<slot>/data`. Tokens live only in
`bots/<slot>/token` and `manager/token` (both git-ignored); they are never put in
environment files or command-line arguments.

## Requirements

- Python 3 (tested with 3.14, the version used by the Docker image)
- `python-telegram-bot[rate-limiter]` and `python-dotenv` (see `requirements.txt`)
- Docker on the target host if you use `deploy.sh`

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

./botctl manager                 # paste the manager bot token (input is hidden)
cp shared.env.example shared.env # then fill in OWNER_IDS etc.
./botctl add agent-a             # optional: pre-load a support bot token
```

### Shared settings (`shared.env`)

All settings are optional; see the comments in `shared.env.example`.

| Variable | Description |
| --- | --- |
| `UPDATE_MODE` | How updates are received. Only `polling` is supported. |
| `OWNER_IDS` | Comma-separated numeric Telegram user IDs allowed to control the manager bot and bind topics. |
| `MAX_BOTS` | Maximum number of support bots (including disabled ones). |
| `WELCOME_TEXT` | Greeting shown on `/start`; `\n` for new lines. |
| `VERIFY_ENABLED` | `1` = first-time customers must pass an emoji check. |
| `FLOOD_MAX_MESSAGES` / `FLOOD_WINDOW_SECONDS` | Per-customer flood limit. |
| `STAFF_CHAT_ID` | Optional: lock all bots to one staff group (ID starts with `-100`). |
| `ARCHIVE_KEEP_DAYS` | Days to keep daily transcript archives (`0` = keep forever). |
| `TIMEZONE` | Time zone for logs, queries and the archive day boundary. |

### Environment variables (see `.env.example`)

| Variable | Used by | Description |
| --- | --- | --- |
| `DEPLOY_HOST` | `deploy.sh` | SSH host (alias from `~/.ssh/config`) to deploy to. Defaults to the placeholder `your-server`. |
| `BOTS_DIR`, `MANAGER_DIR`, `ARCHIVE_DIR` | runtime | Data folders (the Docker image sets them to `/app/...`). |
| `SHARED_ENV` | runtime | Path of the shared settings file. |
| `BOT_DIR` | `bot.py`, `query.py` | Folder of a single support bot (set by the supervisor). |

## Running

```bash
.venv/bin/python supervisor.py   # all support bots
.venv/bin/python manager.py      # the manager bot
```

Or deploy with Docker to a host you control:

```bash
export DEPLOY_HOST=my-ssh-alias
./deploy.sh            # build, test, swap containers (auto rollback on failure)
./deploy.sh --status   # read-only status
```

The remote data folder defaults to `/srv/<image-name>`; edit `REMOTE_DIR` in `deploy.sh`
if you need a different location.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -t .   # functional tests (offline, fake Telegram/Docker/SSH)
.venv/bin/python -m unittest discover -s meta-tests   # checks on the tests and repo rules themselves
```

## Documentation

- [Docs/owner-guide.md](Docs/owner-guide.md) — owner manual (Traditional Chinese)
- [Docs/FR/ACTIVE.md](Docs/FR/ACTIVE.md) — feature refinement records
- [Docs/glossary.md](Docs/glossary.md) — glossary and Telegram API notes
- [Docs/custom-queries/README.md](Docs/custom-queries/README.md) — ready-made status / data queries

## License

MIT — see [LICENSE](LICENSE).

---

## 繁體中文說明

用戶只跟客服機器人對話；機器人把訊息轉進後台群組的指定話題，客服在話題裡回覆，機器人再轉回給用戶。
用戶看不到客服的個人帳號，檢舉的對象只會是機器人。

這是一份**模板**：每隻客服機器人唯一不同的輸入只有金鑰，其餘全部共用。業主可以自己在 Telegram 裡
用管理機器人新增、換金鑰、停用客服機器人，並把它綁到話題，不需要開發者。

- 第一次架設：`./botctl manager` 放入管理機器人金鑰 → 複製 `shared.env.example` 為 `shared.env` 並填 `OWNER_IDS`『業主名單』→
  設定環境變數 `DEPLOY_HOST`『部署主機的 SSH 名稱』後執行 `./deploy.sh`。
- 客服回覆用戶：在話題裡對用戶的訊息按「回覆」再輸入內容；沒有按回覆的訊息當作內部討論，不會送出。
- 金鑰只存在 `bots/<代號>/token` 與 `manager/token`，這兩個資料夾不進版本控管。
- 業主操作細節見 [Docs/owner-guide.md](Docs/owner-guide.md)。授權：MIT。
