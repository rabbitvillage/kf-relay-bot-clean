"""整體流程測試共用的基底：建立一隻用假傳輸層的機器人，並提供「用戶說話」「客服說話」等模擬操作。

每個測試結束時都會檢查一次最重要的性質：機器人在後台只在綁定的話題出現，而且從不把訊息「轉發」給用戶。
這個檢查是在測試這一側重新寫的規則，不是呼叫出口閘門自己的函式，所以兩邊可以互相印證。
"""
from __future__ import annotations

import logging
import unittest

from telegram import Update

from bot import build_application
from db import DB
from tests.fakes import AGENT, BIND_CODE, BOT, STAFF_CHAT, TOPIC, FakeRequest, click, group_message, make_cfg, user_message

# 會在某個對話裡產生新訊息、因此必須指定話題的動作
POSTING = ("sendMessage", "forwardMessage", "copyMessage")


class RelayTestCase(unittest.IsolatedAsyncioTestCase):
    CFG: dict = {}  # 各測試類別可以覆蓋的設定
    BOUND = True  # 測試開始前是否先完成綁定

    async def asyncSetUp(self):
        for name in ("bot", "guard"):  # 預期中的警告不要洗版；要檢查紀錄的測試會用 assertLogs
            logging.getLogger(name).setLevel(logging.CRITICAL + 1)
        self.now = 1_760_000_000.0
        self.req = FakeRequest()
        self.db = DB(":memory:")
        self.allowed: set[tuple[int, int]] = set()  # 測試中機器人被綁定過的（群組, 話題）
        self.errors: list[BaseException] = []
        self.guards: list = []  # 測試中啟動過的每一隻機器人的出口閘門
        self.app = await self.start(self.db)
        if self.BOUND:
            await self.bind()
        self.req.calls.clear()

    async def start(self, db: DB, **cfg):
        """啟動一隻機器人（可以對同一個資料庫再啟動一次，模擬重啟）。"""
        app = build_application(
            make_cfg(**{**self.CFG, **cfg}), db, request=self.req, rate_limit=False, clock=lambda: self.now
        )

        async def capture(update, context):
            self.errors.append(context.error)

        app.add_error_handler(capture)
        await app.initialize()
        self.addAsyncCleanup(app.shutdown)
        self.rt = app.bot_data["rt"]
        self.guards.append(app.bot_data["guard"])
        return app

    async def asyncTearDown(self):
        self.assert_confined()
        self.db.close()

    # ---------- 模擬操作 ----------

    async def feed(self, update: dict, app=None) -> None:
        self.req.calls.clear()
        app = app or self.app
        await app.process_update(Update.de_json(update, app.bot))
        self.assertEqual(self.errors, [], "處理過程不應該出錯")

    async def bind(self, *, chat: dict = STAFF_CHAT, topic: int = TOPIC, code: str = BIND_CODE, app=None) -> None:
        """在話題裡貼上綁定指令，並確認真的綁定成功。"""
        await self.feed(group_message(AGENT, f"/bind@{BOT['username']} {code}", chat=chat, topic=topic), app)
        binding = self.db.get_binding()
        self.assertIsNotNone(binding, "綁定應該成功")
        self.assertEqual((binding.chat_id, binding.thread_id), (chat["id"], topic))
        self.allowed.add((chat["id"], topic))

    async def user_says(self, user: dict, text: str | None = "你好", **content) -> int:
        """用戶私訊機器人，回傳那一則訊息的編號。"""
        update = user_message(user, text, **content)
        await self.feed(update)
        return update["message"]["message_id"]

    async def agent_says(self, text: str | None = "收到", *, sender: dict = AGENT, **kwargs) -> int:
        """客服在群組發言（預設在綁定的話題裡），回傳那一則訊息的編號。"""
        update = group_message(sender, text, **kwargs)
        await self.feed(update)
        return update["message"]["message_id"]

    async def press(self, user: dict, data: str) -> None:
        await self.feed(click(user, data))

    async def user_arrives(self, user: dict, text: str = "你好") -> int:
        """用戶傳一則訊息並成功轉進話題，回傳話題裡那一則的編號。"""
        await self.user_says(user, text)
        return self.only("forwardMessage")["_message_id"]

    # ---------- 檢查工具 ----------

    def names(self) -> list[str]:
        return [name for name, _ in self.req.calls]

    def sent(self, api: str) -> list[dict]:
        return [params for name, params in self.req.calls if name == api]

    def only(self, api: str) -> dict:
        calls = self.sent(api)
        self.assertEqual(len(calls), 1, f"預期剛好一次 {api}，實際：{self.names()}")
        return calls[0]

    def said_in_topic(self) -> list[str]:
        """這一步機器人在綁定的話題裡說了哪些話。"""
        return [p["text"] for p in self.sent("sendMessage") if int(p["chat_id"]) < 0]

    def said_to(self, user: dict) -> list[str]:
        """這一步機器人私訊這位用戶說了哪些話。"""
        return [p["text"] for p in self.sent("sendMessage") if int(p["chat_id"]) == user["id"]]

    def assert_silent(self) -> None:
        self.assertEqual(self.names(), [], "機器人不應該有任何動作")

    def all_actions(self) -> list[str]:
        """整個測試到目前為止機器人做過的所有動作（啟動時查自己身分的那一次不算）。"""
        return [name for name, _ in self.req.log if name != "getMe"]

    def assert_confined(self) -> None:
        """整個測試期間，機器人對群組做的每一件事都只能落在綁定過的話題；對用戶絕不使用轉發。"""
        for guard in self.guards:
            # 處理流程在送不出去時只會記錄與提示，所以被閘門擋下的請求要另外檢查：有任何一筆都代表程式寫錯
            self.assertEqual(guard.blocked, [], "有請求被出口閘門擋下")
        allowed_chats = {chat_id for chat_id, _ in self.allowed}
        for api, params in self.req.log:
            if "chat_id" not in params or api == "leaveChat":
                continue
            chat_id = int(params["chat_id"])
            if chat_id > 0:
                self.assertNotEqual(api, "forwardMessage", "對用戶不可以用轉發，會露出客服身分")
                if api == "copyMessage":
                    self.assertIn(int(params["from_chat_id"]), allowed_chats, "只能複製後台群組裡的訊息給用戶")
                continue
            if api in POSTING:
                place = (chat_id, int(params.get("message_thread_id") or 0))
                self.assertIn(place, self.allowed, f"{api} 發到了綁定話題以外的地方：{place}")
            else:
                self.assertIn(chat_id, allowed_chats, f"{api} 動到了綁定群組以外的群組：{chat_id}")
