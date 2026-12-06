"""SQLite 資料表與所有資料操作。

DB：一隻客服機器人的資料——綁定、訊息對應表、用戶的驗證狀態、黑名單、對話紀錄。
AuditLog：管理機器人的操作紀錄——哪位業主在什麼時候做了什麼。
ManagerStore：管理機器人自己的資料——用認領連結加入的業主、後台群組、它知道的話題。

三個原則：
- 對應表只有編號。訊息的內容只存在對話紀錄（transcript）這一張表：文字，加上媒體的註記；不存媒體檔本身。
  每天由 archive.py 打包成一個檔案保留。
- 時間一律存 Unix 秒數，顯示時才轉成當地時間。
- 資料不以機器人編號區分：換金鑰（備援，或把測試機器人換成正式的）之後，綁定與黑名單仍然有效。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import config

SCHEMA = """
-- 雜項（例如上次啟動時是哪一隻機器人）
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 綁定：這隻機器人在後台只能在哪個群組的哪個話題說話（最多一列）
CREATE TABLE IF NOT EXISTS binding (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    chat_id    INTEGER NOT NULL CHECK (chat_id < 0),  -- 後台群組（群組的 ID 一定是負數）
    thread_id  INTEGER NOT NULL,              -- 話題
    chat_title TEXT,
    topic_name TEXT,
    bound_by   INTEGER,                       -- 貼綁定指令的人
    bound_at   INTEGER NOT NULL,
    code_hash  TEXT    NOT NULL               -- 當時用掉的綁定碼（只存雜湊）；同一組碼不能再用
);

-- 用戶：只記運作需要的狀態，不記訊息內容
CREATE TABLE IF NOT EXISTS users (
    user_id         INTEGER PRIMARY KEY,      -- Telegram 用戶 ID
    name            TEXT,
    username        TEXT,
    first_seen      INTEGER NOT NULL,
    verified_at     INTEGER,                  -- 通過首次驗證的時間；空值＝尚未通過
    card_message_id INTEGER,                  -- 話題裡「新用戶」小卡的編號；空值＝還沒貼過
    blocked_at      INTEGER,                  -- 列入黑名單的時間；空值＝不在黑名單
    blocked_by      INTEGER                   -- 哪一位客服封鎖的
);

-- 訊息對應表：話題裡的每一則，對應到哪位用戶、用戶私訊裡的哪一則
CREATE TABLE IF NOT EXISTS message_mapping (
    staff_chat_id    INTEGER NOT NULL,
    staff_message_id INTEGER NOT NULL,        -- 話題裡那一則
    user_id          INTEGER NOT NULL,
    user_message_id  INTEGER,                 -- 用戶私訊裡對應的那一則；小卡與註記沒有
    direction        TEXT    NOT NULL CHECK (direction IN ('in', 'out', 'note')),
    created_at       INTEGER NOT NULL,
    bot_id           INTEGER,                 -- 經手的機器人。換金鑰後，舊紀錄只用來認用戶，不再引用或同步修改
    PRIMARY KEY (staff_chat_id, staff_message_id)
);
CREATE INDEX IF NOT EXISTS idx_mapping_user ON message_mapping (user_id, user_message_id);

-- 對話紀錄：用戶與客服之間每一則訊息的內容。只增不改：修改訊息會多一列，原本那一列留著。
-- Telegram 不會通知機器人「訊息被刪除」。只有在系統自己發現時（見 via）才會多一列「已刪除」，內容照抄那一則最後的樣子；
-- 沒被發現的刪除不會有記號，但收到當下的內容仍然留在這裡。
CREATE TABLE IF NOT EXISTS transcript (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,             -- 這段對話的用戶
    direction   TEXT    NOT NULL CHECK (direction IN ('in', 'out')),
    event       TEXT    NOT NULL CHECK (event IN ('new', 'edit', 'delete')),
    chat_id     INTEGER NOT NULL,             -- 這一則原本在哪裡：用戶的私訊，或後台群組
    message_id  INTEGER NOT NULL,
    sender_id   INTEGER,                      -- 說話的人：用戶本人，或哪一位客服
    sender_name TEXT,
    kind        TEXT    NOT NULL,             -- 文字、圖片、檔案…（給人看的說法）
    text        TEXT,                         -- 文字，或媒體的說明文字
    media_note  TEXT,                         -- 媒體的註記（檔名、長度…）
    delivered   INTEGER NOT NULL DEFAULT 0,   -- 有沒有送到對方那邊（用戶來訊＝轉進話題；客服回覆＝送給用戶）
    via         TEXT,                         -- 只有「已刪除」那一列有：是怎麼發現的（見 VIA_TEXT）
    last_seen   INTEGER                       -- 只有「已刪除」那一列有：最後一次確定這一則還在的時間
);
CREATE INDEX IF NOT EXISTS idx_transcript_at ON transcript (at);
CREATE INDEX IF NOT EXISTS idx_transcript_message ON transcript (chat_id, message_id);
"""

# direction『方向』的三種值
IN = "in"  # 用戶 → 話題（轉發進來的）
OUT = "out"  # 客服 → 用戶（複製出去的）
NOTE = "note"  # 機器人自己貼在話題的小卡或註記

# 對話紀錄的 event『事件』的兩種值
NEW = "new"  # 新的一則
EDIT = "edit"  # 修改了先前的某一則（內容是修改後的）
DELETE = "delete"  # 發現先前的某一則已經被刪除（內容照抄它最後的樣子）

# 對話紀錄的 via『怎麼發現被刪除的』-> 給人看的說法
VIA_REPLY = "reply"
VIA_TEXT = {
    VIA_REPLY: "客服回覆這一則時，Telegram 回覆找不到它",
}
NO_RECORD = "（沒有紀錄）"  # 被刪除的那一則是對話紀錄功能上線前收到的，內容沒有留下


@dataclass(frozen=True)
class Binding:
    chat_id: int
    thread_id: int
    chat_title: str | None
    topic_name: str | None
    bound_by: int | None
    bound_at: int
    code_hash: str


class DB:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None：交易由 tx() 自己明確開始與結束
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        # 之後資料表要新增欄位時，除了改上面的 SCHEMA，也要在這裡加一行 self._ensure_column(...)，
        # 已經在主機上運行的舊資料庫才會自動補上欄位（每隻機器人各有一個資料庫）。
        self._ensure_column("message_mapping", "bot_id", "INTEGER")
        self._ensure_column("transcript", "via", "TEXT")
        self._ensure_column("transcript", "last_seen", "INTEGER")

    def close(self) -> None:
        self.conn.close()

    def _ensure_column(self, table: str, column: str, decl: str) -> None:
        columns = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    @contextmanager
    def tx(self):
        """把多個寫入包成一次，全部成功才生效。"""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ---------- 雜項 ----------

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # ---------- 綁定 ----------

    def get_binding(self) -> Binding | None:
        row = self.conn.execute(
            "SELECT chat_id, thread_id, chat_title, topic_name, bound_by, bound_at, code_hash FROM binding"
        ).fetchone()
        return Binding(**dict(row)) if row else None

    def set_binding(
        self,
        chat_id: int,
        thread_id: int,
        chat_title: str | None,
        topic_name: str | None,
        bound_by: int | None,
        code_hash: str,
        now: int,
    ) -> None:
        """綁定（或改綁）到一個話題。換了地方之後，每位用戶下次來訊時會重新貼一張小卡。"""
        with self.tx() as conn:
            conn.execute("DELETE FROM binding")
            conn.execute(
                "INSERT INTO binding (id, chat_id, thread_id, chat_title, topic_name, bound_by, bound_at, code_hash)"
                " VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, thread_id, chat_title, topic_name, bound_by, now, code_hash),
            )
            if code_hash:
                # 用掉的綁定碼另外記一份：之後就算解除綁定，同一組碼也不能再拿來用
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('used_code_hash', ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (code_hash,),
                )
            conn.execute("UPDATE users SET card_message_id = NULL")

    def clear_binding(self) -> None:
        """解除綁定。之後用戶的訊息不會轉給客服，直到重新綁定。"""
        with self.tx() as conn:
            conn.execute("DELETE FROM binding")
            conn.execute("UPDATE users SET card_message_id = NULL")

    def code_was_used(self, code_hash: str) -> bool:
        """這組綁定碼是不是已經用過。綁定碼只能用一次，解除綁定之後也一樣。"""
        binding = self.get_binding()
        return self.get_meta("used_code_hash") == code_hash or (binding is not None and binding.code_hash == code_hash)

    # ---------- 用戶 ----------

    def see_user(self, user_id: int, name: str | None, username: str | None, now: int) -> None:
        """用戶來訊時呼叫：第一次見面就建檔，之後只更新名稱與帳號。"""
        self.conn.execute(
            "INSERT INTO users (user_id, name, username, first_seen) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (user_id) DO UPDATE SET name = excluded.name, username = excluded.username",
            (user_id, name, username, now),
        )

    def get_user(self, user_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

    def is_verified(self, user_id: int) -> bool:
        row = self.conn.execute("SELECT verified_at FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return bool(row and row["verified_at"])

    def mark_verified(self, user_id: int, now: int) -> None:
        self.conn.execute("UPDATE users SET verified_at = ? WHERE user_id = ?", (now, user_id))

    def needs_card(self, user_id: int) -> bool:
        row = self.conn.execute("SELECT card_message_id FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return row is None or row["card_message_id"] is None

    def set_card(self, user_id: int, message_id: int) -> None:
        self.conn.execute("UPDATE users SET card_message_id = ? WHERE user_id = ?", (message_id, user_id))

    # ---------- 黑名單 ----------

    def is_blocked(self, user_id: int) -> bool:
        row = self.conn.execute("SELECT blocked_at FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return bool(row and row["blocked_at"])

    def block(self, user_id: int, blocked_by: int | None, now: int) -> bool:
        """列入黑名單。回傳 False 代表本來就在黑名單內。"""
        with self.tx() as conn:
            conn.execute("INSERT OR IGNORE INTO users (user_id, first_seen) VALUES (?, ?)", (user_id, now))
            changed = conn.execute(
                "UPDATE users SET blocked_at = ?, blocked_by = ? WHERE user_id = ? AND blocked_at IS NULL",
                (now, blocked_by, user_id),
            ).rowcount
        return changed > 0

    def unblock(self, user_id: int) -> bool:
        """移出黑名單。回傳 False 代表本來就不在黑名單內。"""
        changed = self.conn.execute(
            "UPDATE users SET blocked_at = NULL, blocked_by = NULL WHERE user_id = ? AND blocked_at IS NOT NULL",
            (user_id,),
        ).rowcount
        return changed > 0

    def blocklist(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT user_id, name, username, blocked_at, blocked_by FROM users"
            " WHERE blocked_at IS NOT NULL ORDER BY blocked_at DESC, user_id DESC"
        ).fetchall()

    # ---------- 訊息對應表 ----------

    def add_mapping(
        self,
        staff_chat_id: int,
        staff_message_id: int,
        user_id: int,
        user_message_id: int | None,
        direction: str,
        now: int,
        bot_id: int | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO message_mapping"
            " (staff_chat_id, staff_message_id, user_id, user_message_id, direction, created_at, bot_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (staff_chat_id, staff_message_id, user_id, user_message_id, direction, now, bot_id),
        )

    def find_mapping(self, staff_chat_id: int, staff_message_id: int) -> sqlite3.Row | None:
        """話題裡的這一則是哪位用戶的？查不到代表它和任何用戶無關（例如客服之間的討論）。"""
        return self.conn.execute(
            "SELECT * FROM message_mapping WHERE staff_chat_id = ? AND staff_message_id = ?",
            (staff_chat_id, staff_message_id),
        ).fetchone()

    def latest_inbound(self, user_id: int, user_message_id: int) -> sqlite3.Row | None:
        """用戶的這一則訊息，最近一次被轉到話題的紀錄（用戶修改訊息時用來找原本那一則）。"""
        return self.conn.execute(
            "SELECT * FROM message_mapping WHERE user_id = ? AND user_message_id = ? AND direction = 'in'"
            " ORDER BY created_at DESC, staff_message_id DESC LIMIT 1",
            (user_id, user_message_id),
        ).fetchone()

    # ---------- 對話紀錄 ----------

    def add_transcript(
        self,
        *,
        user_id: int,
        direction: str,
        event: str,
        chat_id: int,
        message_id: int,
        sender_id: int | None,
        sender_name: str | None,
        kind: str,
        text: str | None,
        media_note: str | None,
        delivered: bool,
        now: int,
    ) -> None:
        """記下一則訊息的內容。內容裡若有長得像機器人金鑰的字串，存之前先遮掉。"""
        if text:
            text = config.TOKEN_PATTERN.sub("<金鑰>", text)
        self.conn.execute(
            "INSERT INTO transcript (at, user_id, direction, event, chat_id, message_id, sender_id, sender_name,"
            " kind, text, media_note, delivered) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, user_id, direction, event, chat_id, message_id, sender_id, sender_name, kind, text, media_note,
             int(delivered)),
        )

    def has_transcript(self, chat_id: int, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM transcript WHERE chat_id = ? AND message_id = ? LIMIT 1", (chat_id, message_id)
        ).fetchone()
        return row is not None

    def mark_delivered(self, chat_id: int, message_id: int) -> None:
        """這一則（連同它的修改）已經送到對方那邊了。"""
        self.conn.execute(
            "UPDATE transcript SET delivered = 1 WHERE chat_id = ? AND message_id = ? AND delivered = 0",
            (chat_id, message_id),
        )

    def is_marked_deleted(self, chat_id: int, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM transcript WHERE chat_id = ? AND message_id = ? AND event = ? LIMIT 1",
            (chat_id, message_id, DELETE),
        ).fetchone()
        return row is not None

    def add_deletion(self, *, chat_id: int, message_id: int, user_id: int, direction: str, via: str, now: int) -> bool:
        """記下「發現這一則已經被刪除」。同一則只記一次；回傳 False 代表先前已經記過。

        內容照抄那一則最後的樣子，這樣單看發現當天的打包檔就知道被刪掉的是什麼。
        """
        if via not in VIA_TEXT:
            raise ValueError(f"沒有 {via} 這種發現方式")
        with self.tx() as conn:
            where = "WHERE chat_id = ? AND message_id = ?"
            if conn.execute(f"SELECT 1 FROM transcript {where} AND event = ? LIMIT 1", (chat_id, message_id, DELETE)).fetchone():
                return False
            last = conn.execute(f"SELECT * FROM transcript {where} ORDER BY id DESC LIMIT 1", (chat_id, message_id)).fetchone()
            conn.execute(
                "INSERT INTO transcript (at, user_id, direction, event, chat_id, message_id, sender_id, sender_name,"
                " kind, text, media_note, delivered, via, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now, user_id, direction, DELETE, chat_id, message_id,
                    last["sender_id"] if last else None,
                    last["sender_name"] if last else None,
                    last["kind"] if last else NO_RECORD,
                    last["text"] if last else None,
                    last["media_note"] if last else None,
                    last["delivered"] if last else 1,
                    via,
                    last["at"] if last else None,
                ),
            )
        return True


AUDIT_SCHEMA = """
-- 操作紀錄：誰在什麼時候對哪一隻機器人做了什麼。絕對不存金鑰。
CREATE TABLE IF NOT EXISTS audit (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    at       INTEGER NOT NULL,
    actor_id INTEGER,                         -- 做這件事的業主；系統自動做的為空值
    action   TEXT    NOT NULL,                -- 見 AUDIT_ACTIONS
    slot     TEXT,                            -- 機器人的代號
    bot_id   INTEGER,
    detail   TEXT                             -- 補充說明（例如機器人帳號）
);
"""

# action『動作』的值 -> 給人看的說法
AUDIT_ACTIONS = {
    "import_paste": "貼上金鑰匯入",
    "import_managed": "一鍵建立",
    "replace_token": "換金鑰",
    "regenerate_token": "重新產生金鑰",
    "token_refreshed": "金鑰自動更新",
    "disable": "停用",
    "enable": "重新啟用",
    "alert_failed": "偵測到金鑰失效",
    "claim_owner": "用認領連結成為業主",
    "staff_group_set": "設定後台群組",
    "create_topic": "建立話題",
    "bind_request": "指定綁定的話題",
    "unbind_request": "解除綁定",
}


class AuditLog:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(AUDIT_SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def record(
        self, action: str, *, actor_id: int | None, slot: str | None, bot_id: int | None, detail: str, now: int
    ) -> None:
        if action not in AUDIT_ACTIONS:
            raise ValueError(f"沒有 {action} 這種操作紀錄")
        if config.TOKEN_PATTERN.search(detail):
            raise ValueError("操作紀錄不可以包含金鑰")
        self.conn.execute(
            "INSERT INTO audit (at, actor_id, action, slot, bot_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (now, actor_id, action, slot, bot_id, detail),
        )

    def recent(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


MANAGER_SCHEMA = """
-- 雜項（目前只有後台群組的設定進度）
CREATE TABLE IF NOT EXISTS manager_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 用認領連結加入的業主。共用設定 OWNER_IDS 裡的業主不在這裡。
CREATE TABLE IF NOT EXISTS owners (
    user_id    INTEGER PRIMARY KEY,
    name       TEXT,
    username   TEXT,
    claimed_at INTEGER NOT NULL,
    code_hash  TEXT    NOT NULL UNIQUE         -- 用掉的認領碼（只存雜湊）；同一組碼不能再用
);

-- 管理機器人知道的話題：它自己建立的，加上它進後台群組之後別人建立的（系統訊息會通知它）
CREATE TABLE IF NOT EXISTS topics (
    chat_id    INTEGER NOT NULL,
    thread_id  INTEGER NOT NULL,
    name       TEXT    NOT NULL,
    closed     INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (chat_id, thread_id)
);
"""

STAFF_KEY = "staff"


class ManagerStore:
    """管理機器人自己的資料。和操作紀錄放在同一個資料庫檔案。"""

    def __init__(self, path: str) -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(MANAGER_SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # ---------- 業主 ----------

    def claimed_owner_ids(self) -> set[int]:
        return {row["user_id"] for row in self.conn.execute("SELECT user_id FROM owners")}

    def claim_used(self, code_hash: str) -> bool:
        return self.conn.execute("SELECT 1 FROM owners WHERE code_hash = ?", (code_hash,)).fetchone() is not None

    def add_owner(self, user_id: int, name: str | None, username: str | None, code_hash: str, now: int) -> bool:
        """記下用認領碼加入的業主。這組碼已經用過、或這個人已經是業主時不做事，回傳 False。"""
        if self.claim_used(code_hash):
            return False
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO owners (user_id, name, username, claimed_at, code_hash) VALUES (?, ?, ?, ?, ?)",
            (user_id, name, username, now, code_hash),
        )
        return cursor.rowcount == 1

    # ---------- 後台群組 ----------

    def get_staff(self) -> dict | None:
        """後台群組的設定進度：chat_id、title、ready（都設定好了沒）、problems（還缺什麼）、added_by、at。"""
        row = self.conn.execute("SELECT value FROM manager_meta WHERE key = ?", (STAFF_KEY,)).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["value"])
        except ValueError:
            return None
        return data if isinstance(data, dict) and isinstance(data.get("chat_id"), int) else None

    def set_staff(self, staff: dict) -> None:
        self.conn.execute(
            "INSERT INTO manager_meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (STAFF_KEY, json.dumps(staff, ensure_ascii=False)),
        )

    def move_topics(self, old_chat_id: int, new_chat_id: int) -> None:
        """群組升級成超級群組、編號換了：話題跟著搬過去。"""
        self.conn.execute("UPDATE OR REPLACE topics SET chat_id = ? WHERE chat_id = ?", (new_chat_id, old_chat_id))

    # ---------- 話題 ----------

    def add_topic(self, chat_id: int, thread_id: int, name: str, created_by: int | None, now: int) -> None:
        self.conn.execute(
            "INSERT INTO topics (chat_id, thread_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (chat_id, thread_id) DO UPDATE SET name = excluded.name",
            (chat_id, thread_id, name, created_by, now),
        )

    def rename_topic(self, chat_id: int, thread_id: int, name: str) -> None:
        self.conn.execute("UPDATE topics SET name = ? WHERE chat_id = ? AND thread_id = ?", (name, chat_id, thread_id))

    def set_topic_closed(self, chat_id: int, thread_id: int, closed: bool) -> None:
        self.conn.execute(
            "UPDATE topics SET closed = ? WHERE chat_id = ? AND thread_id = ?", (int(closed), chat_id, thread_id)
        )

    def topics(self, chat_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT thread_id, name, closed, created_by, created_at FROM topics WHERE chat_id = ? ORDER BY created_at, thread_id",
            (chat_id,),
        ).fetchall()

    def get_topic(self, chat_id: int, thread_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT thread_id, name, closed FROM topics WHERE chat_id = ? AND thread_id = ?", (chat_id, thread_id)
        ).fetchone()
