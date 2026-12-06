"""中轉流程測試：用戶 → 話題（上行）、客服 → 用戶（下行）、修改同步、送不出去時的提示。

Telegram 換成假的，不會真的連網。這裡關掉首次驗證，只看中轉本身；三項防護在 test_protection.py。
"""
import logging

from telegram.error import TimedOut

import texts
from db import IN, NOTE, OUT
from tests.fakes import (
    AGENT,
    AGENT2,
    ALICE,
    ANONYMOUS_ADMIN,
    BOB,
    BOT,
    CHANNEL_SENDER,
    OTHER_BOT,
    STAFF_CHAT,
    TOPIC,
    group_edit,
    user_edit,
)
from tests.harness import RelayTestCase

GROUP = STAFF_CHAT["id"]


class UpstreamTest(RelayTestCase):
    """上行：用戶私訊機器人 → 綁定的話題。"""

    async def test_first_message_posts_a_card_then_forwards_into_the_bound_topic(self):
        message_id = await self.user_says(ALICE, "請問還有貨嗎")

        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        card = self.only("sendMessage")
        self.assertEqual((card["chat_id"], card["message_thread_id"]), (GROUP, TOPIC))
        for expected in ("小明", "@ming", "100"):
            self.assertIn(expected, card["text"])
        forward = self.only("forwardMessage")
        self.assertEqual((forward["chat_id"], forward["message_thread_id"]), (GROUP, TOPIC))
        self.assertEqual((forward["from_chat_id"], forward["message_id"]), (ALICE["id"], message_id))
        self.assertEqual(self.said_to(ALICE), [], "轉進去就好，不必每則都回用戶")

        row = self.db.find_mapping(GROUP, forward["_message_id"])
        self.assertEqual((row["user_id"], row["user_message_id"], row["direction"]), (ALICE["id"], message_id, IN))
        self.assertEqual(self.db.find_mapping(GROUP, card["_message_id"])["direction"], NOTE)

    async def test_card_is_posted_only_once_per_user(self):
        await self.user_says(ALICE, "第一則")
        await self.user_says(ALICE, "第二則")
        self.assertEqual(self.names(), ["forwardMessage"])

    async def test_any_kind_of_content_is_forwarded_as_is(self):
        await self.user_says(ALICE, None, photo=[{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}])
        self.assertEqual(len(self.sent("forwardMessage")), 1)
        await self.user_says(ALICE, None, sticker={
            "file_id": "s", "file_unique_id": "u", "width": 1, "height": 1,
            "is_animated": False, "is_video": False, "type": "regular",
        })
        self.assertEqual(self.names(), ["forwardMessage"])

    async def test_start_shows_welcome_and_is_not_forwarded(self):
        await self.user_says(ALICE, "/start")
        self.assertEqual(self.said_to(ALICE), [texts.DEFAULT_WELCOME])
        self.assertEqual(self.sent("forwardMessage"), [])

    async def test_user_is_told_when_the_message_could_not_reach_staff(self):
        self.req.errors["forwardMessage"] = "Bad Request: message thread not found"
        await self.user_says(ALICE, "有人嗎")
        self.assertEqual(self.said_to(ALICE), [texts.RELAY_FAILED])

        self.req.errors.clear()
        await self.user_says(ALICE, "再試一次")
        self.assertEqual(self.names(), ["forwardMessage"], "小卡已經貼過，恢復後直接轉發")

    async def test_user_edit_adds_a_note_and_forwards_the_new_version(self):
        message_id = await self.user_says(ALICE, "我要退火")
        first_copy = self.only("forwardMessage")["_message_id"]

        await self.feed(user_edit(ALICE, message_id, "我要退貨"))
        note = self.only("sendMessage")
        self.assertEqual(note["text"], texts.USER_EDITED)
        self.assertEqual(note["reply_parameters"]["message_id"], first_copy)
        again = self.only("forwardMessage")
        self.assertEqual(again["message_id"], message_id)

        # 客服回覆新的那一則，一樣送得到這位用戶
        await self.agent_says("好的", reply_to=again["_message_id"])
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

    async def test_edit_of_a_message_that_was_never_forwarded_is_ignored(self):
        await self.feed(user_edit(ALICE, 31337, "改了一則沒轉進去的"))
        self.assert_silent()

    async def test_content_forwarded_by_the_user_is_labelled_with_who_actually_sent_it(self):
        # 用戶把別人的訊息轉傳過來時，Telegram 顯示的來源是那個「別人」，客服會看不出是哪位用戶傳的
        origin = {"type": "hidden_user", "date": 1, "sender_user_name": "某個第三人"}
        await self.user_arrives(ALICE)

        await self.user_says(ALICE, "別人說的話", forward_origin=origin)
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"])
        self.assertEqual(self.said_in_topic(), [texts.forwarded_by("小明（@ming，ID 100）")])
        note_id = self.only("sendMessage")["_message_id"]

        await self.user_says(ALICE, "還有這則", forward_origin=origin)
        self.assertEqual(self.names(), ["forwardMessage"], "同一人連續轉傳，只說明一次")

        await self.user_arrives(BOB)
        await self.user_says(ALICE, "再一則", forward_origin=origin)
        self.assertEqual(self.names(), ["sendMessage", "forwardMessage"], "中間隔了別的用戶，要再說明一次")

        await self.agent_says("收到", reply_to=note_id)
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"], "回覆說明那一則也送得到這位用戶")


class DownstreamTest(RelayTestCase):
    """下行：客服在話題裡回覆 → 用戶。"""

    async def test_reply_is_copied_to_that_user_and_marked_as_delivered(self):
        user_message_id = await self.user_says(ALICE, "請問還有貨嗎")
        in_topic = self.only("forwardMessage")["_message_id"]

        reply_id = await self.agent_says("有的，今天可以出貨", reply_to=in_topic)

        self.assertEqual(self.names(), ["copyMessage", "setMessageReaction"])
        copy = self.only("copyMessage")
        self.assertEqual((copy["chat_id"], copy["from_chat_id"], copy["message_id"]), (ALICE["id"], GROUP, reply_id))
        # 用戶端會顯示成「回覆他原本那一則」
        self.assertEqual(copy["reply_parameters"]["message_id"], user_message_id)
        # 先要求「一定要引用得到」：用戶若已刪除原本那一則，Telegram 才會告訴我們（之後會再不強求地重送一次）
        self.assertFalse(copy["reply_parameters"]["allow_sending_without_reply"])
        mark = self.only("setMessageReaction")
        self.assertEqual((mark["chat_id"], mark["message_id"]), (GROUP, reply_id))
        self.assertEqual(mark["reaction"][0]["emoji"], texts.REACTION_SENT)

        row = self.db.find_mapping(GROUP, reply_id)
        self.assertEqual((row["user_id"], row["user_message_id"], row["direction"]), (ALICE["id"], copy["_message_id"], OUT))

    async def test_each_reply_goes_to_the_user_whose_message_was_replied_to(self):
        alice_msg = await self.user_arrives(ALICE, "我是小明")
        bob_msg = await self.user_arrives(BOB, "我是小華")

        await self.agent_says("給小華", reply_to=bob_msg)
        self.assertEqual(self.only("copyMessage")["chat_id"], BOB["id"])
        await self.agent_says("給小明", reply_to=alice_msg, sender=AGENT2)
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

    async def test_reply_to_the_card_reaches_the_user(self):
        await self.user_says(ALICE)
        card_id = self.only("sendMessage")["_message_id"]

        await self.agent_says("您好", reply_to=card_id)
        copy = self.only("copyMessage")
        self.assertEqual(copy["chat_id"], ALICE["id"])
        self.assertNotIn("reply_parameters", copy, "小卡在用戶端沒有對應的訊息，不帶回覆對象")

    async def test_reply_to_a_staff_message_stays_internal_and_staff_are_told(self):
        # 客服之間互相回覆討論，不可以被送給用戶
        in_topic = await self.user_arrives(ALICE)
        sent_to_user = await self.agent_says("明天出貨", reply_to=in_topic)

        comment = await self.agent_says("你確定嗎？倉庫說沒貨了", reply_to=sent_to_user, sender=AGENT2)

        self.assertEqual(self.sent("copyMessage"), [])
        hint = self.only("sendMessage")
        self.assertEqual(hint["text"], texts.REPLY_TO_STAFF)
        self.assertEqual(hint["reply_parameters"]["message_id"], comment)

    async def test_reply_to_a_bot_message_with_no_known_user_is_not_dropped_silently(self):
        # 例如回覆的是機器人的提示訊息，或轉發當下連線逾時、沒記到對應的那一則
        await self.agent_says("好的馬上處理", reply_to=555, reply_from=BOT)
        self.assertEqual(self.sent("copyMessage"), [])
        self.assertEqual(self.said_in_topic(), [texts.NO_USER_FOR_REPLY])

    async def test_messages_that_do_not_reply_to_a_user_stay_internal(self):
        await self.user_arrives(ALICE)

        await self.agent_says("這位客人昨天也來問過")  # 沒按回覆
        self.assert_silent()
        await self.agent_says("同意", reply_to=987654)  # 回覆的是客服之間的討論
        self.assert_silent()

    async def test_text_or_caption_starting_with_slash_is_never_sent_to_the_user(self):
        in_topic = await self.user_arrives(ALICE)
        await self.agent_says("/blokc", reply_to=in_topic)
        self.assertEqual(self.sent("copyMessage"), [])
        self.assertEqual(self.said_in_topic(), [texts.unknown_command(BOT["username"])])

        photo = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]
        await self.agent_says(None, reply_to=in_topic, photo=photo, caption="/blokc 附圖")
        self.assertEqual(self.sent("copyMessage"), [], "附圖的指令也不可以送給用戶")

    async def test_staff_posting_anonymously_or_as_a_channel_is_relayed(self):
        in_topic = await self.user_arrives(ALICE)
        await self.agent_says("我們查一下", reply_to=in_topic, sender=ANONYMOUS_ADMIN, sender_chat=dict(STAFF_CHAT))
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])
        channel = {"id": -100_5555555555, "type": "channel", "title": "官方頻道"}
        await self.agent_says("查到了", reply_to=in_topic, sender=CHANNEL_SENDER, sender_chat=channel)
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

    async def test_messages_from_other_bots_are_not_relayed(self):
        in_topic = await self.user_arrives(ALICE)
        await self.agent_says("自動訊息", reply_to=in_topic, sender=OTHER_BOT)
        self.assert_silent()

    async def test_every_item_of_an_album_reply_is_sent(self):
        in_topic = await self.user_arrives(ALICE)
        photo = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]

        await self.agent_says(None, reply_to=in_topic, photo=photo, media_group_id="album-1")
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])
        # 就算後面幾張沒有帶回覆對象，也沿用同一組相簿的對象
        await self.agent_says(None, photo=photo, media_group_id="album-1")
        self.assertEqual(self.only("copyMessage")["chat_id"], ALICE["id"])

        self.now += 61  # 過了有效時間，同一個相簿編號不再沿用
        await self.agent_says(None, photo=photo, media_group_id="album-1")
        self.assert_silent()

    async def test_staff_are_told_when_the_user_cannot_be_reached(self):
        in_topic = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = (403, "Forbidden: bot was blocked by the user")

        reply_id = await self.agent_says("還在嗎", reply_to=in_topic)

        notice = self.only("sendMessage")
        self.assertEqual(notice["text"], texts.OUT_FORBIDDEN)
        self.assertEqual((notice["chat_id"], notice["message_thread_id"]), (GROUP, TOPIC))
        self.assertEqual(notice["reply_parameters"]["message_id"], reply_id)
        self.assertEqual(self.sent("setMessageReaction"), [], "沒送達就不能標成已送達")
        self.assertIsNone(self.db.find_mapping(GROUP, reply_id))

    async def test_staff_are_told_when_delivery_is_uncertain(self):
        # 連線逾時不代表沒送到；如果說「沒有送達」，客服重傳就可能變成重複
        in_topic = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = TimedOut()
        await self.agent_says("您好", reply_to=in_topic)
        self.assertEqual(self.said_in_topic(), [texts.OUT_UNCERTAIN])
        self.assertEqual(self.sent("setMessageReaction"), [])

    async def test_staff_see_the_reason_when_a_message_cannot_be_copied(self):
        in_topic = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = "Bad Request: message can't be copied"
        await self.agent_says("（一則無法複製的訊息）", reply_to=in_topic)
        self.assertEqual(self.said_in_topic(), [texts.out_failed("Message can't be copied")])

    async def test_staff_are_told_when_the_group_restricts_saving_content(self):
        in_topic = await self.user_arrives(ALICE)
        self.req.errors["copyMessage"] = "Bad Request: CHAT_FORWARDS_RESTRICTED"
        await self.agent_says("你好", reply_to=in_topic)
        self.assertEqual(self.said_in_topic(), [texts.OUT_PROTECTED])

    async def test_a_failed_delivery_mark_does_not_break_the_relay(self):
        in_topic = await self.user_arrives(ALICE)
        self.req.errors["setMessageReaction"] = "Bad Request: REACTION_INVALID"

        with self.assertLogs("bot", level=logging.WARNING) as logs:
            reply_id = await self.agent_says("收到", reply_to=in_topic)
        self.assertEqual(len(self.sent("copyMessage")), 1)
        self.assertIsNotNone(self.db.find_mapping(GROUP, reply_id))
        self.assertEqual(self.said_in_topic(), [])
        self.assertIn("表情回應", logs.output[0])

    async def test_copy_without_an_id_yet_still_routes_but_cannot_be_edited_later(self):
        in_topic = await self.user_arrives(ALICE)
        self.req.copy_message_id = 0  # Telegram 排了程、還沒真正送出

        reply_id = await self.agent_says("稍後送達", reply_to=in_topic)
        self.assertIsNone(self.db.find_mapping(GROUP, reply_id)["user_message_id"])
        await self.feed(group_edit(AGENT, reply_id, "改一下", reply_to=in_topic))
        self.assert_silent()


class EditSyncTest(RelayTestCase):
    """客服修改已送出的訊息，用戶端那一則要跟著改。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.in_topic = await self.user_arrives(ALICE)

    async def test_edited_text_is_synced_to_the_users_copy(self):
        reply_id = await self.agent_says("明天出或", reply_to=self.in_topic)
        copy_id = self.only("copyMessage")["_message_id"]

        await self.feed(group_edit(AGENT, reply_id, "明天出貨", reply_to=self.in_topic))

        edit = self.only("editMessageText")
        self.assertEqual((edit["chat_id"], edit["message_id"], edit["text"]), (ALICE["id"], copy_id, "明天出貨"))
        self.assertEqual(self.only("setMessageReaction")["reaction"][0]["emoji"], texts.REACTION_EDITED)

    async def test_edited_caption_is_synced(self):
        photo = [{"file_id": "p", "file_unique_id": "u", "width": 1, "height": 1}]
        reply_id = await self.agent_says(None, reply_to=self.in_topic, photo=photo, caption="商品找")
        copy_id = self.only("copyMessage")["_message_id"]

        await self.feed(group_edit(AGENT, reply_id, None, reply_to=self.in_topic, photo=photo, caption="商品照"))

        edit = self.only("editMessageCaption")
        self.assertEqual((edit["chat_id"], edit["message_id"], edit["caption"]), (ALICE["id"], copy_id, "商品照"))

    async def test_edit_of_an_internal_message_is_ignored(self):
        internal = await self.agent_says("內部討論")
        await self.feed(group_edit(AGENT, internal, "內部討論（修正）"))
        self.assert_silent()

    async def test_nothing_is_said_when_the_content_did_not_actually_change(self):
        reply_id = await self.agent_says("好的", reply_to=self.in_topic)
        self.req.errors["editMessageText"] = "Bad Request: message is not modified"
        await self.feed(group_edit(AGENT, reply_id, "好的", reply_to=self.in_topic))
        self.assertEqual(self.names(), ["editMessageText"])

    async def test_staff_are_told_when_an_edit_could_not_be_synced(self):
        reply_id = await self.agent_says("好的", reply_to=self.in_topic)
        self.req.errors["editMessageText"] = "Bad Request: message can't be edited"
        await self.feed(group_edit(AGENT, reply_id, "好的，馬上處理", reply_to=self.in_topic))
        self.assertEqual(self.said_in_topic(), [texts.edit_not_synced("Message can't be edited")])
        self.assertEqual(self.sent("setMessageReaction"), [])


class TokenSwapTest(RelayTestCase):
    """換過金鑰（換成另一隻機器人）之後，舊的對應紀錄只用來認用戶。"""

    OLD_BOT = 1

    async def test_old_records_still_route_but_are_not_quoted_or_edited(self):
        group = STAFF_CHAT["id"]
        # 舊機器人時期留下的紀錄：一則用戶來訊、一則客服回覆
        self.db.see_user(ALICE["id"], "小明", "ming", 1)
        self.db.add_mapping(group, 50, ALICE["id"], 777, IN, 1, self.OLD_BOT)
        self.db.add_mapping(group, 51, ALICE["id"], 778, OUT, 1, self.OLD_BOT)

        await self.agent_says("換新機器人了，還在嗎", reply_to=50)
        copy = self.only("copyMessage")
        self.assertEqual(copy["chat_id"], ALICE["id"])
        self.assertNotIn("reply_parameters", copy, "舊編號在新機器人的對話裡指的是別則訊息，不能引用")

        await self.feed(group_edit(AGENT, 51, "改舊訊息", reply_to=50))
        self.assert_silent()


class UnboundTest(RelayTestCase):
    """還沒綁定話題時。"""

    BOUND = False

    async def test_user_is_told_the_service_is_not_ready(self):
        await self.user_says(ALICE, "有人嗎")
        self.assertEqual(self.names(), ["sendMessage"])
        self.assertEqual(self.said_to(ALICE), [texts.NOT_READY])


class PrivacyTest(RelayTestCase):
    """資料最小化：訊息內容只落在對話紀錄那一張表，不進其他資料表，也不進程式的紀錄。"""

    async def test_message_content_is_only_stored_in_the_transcript_and_never_logged(self):
        secret = "我的卡號是四二四二"
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.getLogger("bot").setLevel(logging.DEBUG)
            in_topic = await self.user_arrives(ALICE, secret)
            await self.agent_says(f"收到：{secret}", reply_to=in_topic)
            logging.getLogger("bot").info("（確保至少有一筆紀錄）")

        dump = [line for line in self.db.conn.iterdump() if secret in line]
        self.assertEqual(len(dump), 2, "用戶來訊與客服回覆各一筆")
        for line in dump:
            self.assertTrue(line.startswith('INSERT INTO "transcript"'), line)
        self.assertNotIn(secret, "\n".join(record.getMessage() for record in logs.records if record.name == "bot"))
