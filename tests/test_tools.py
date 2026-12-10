"""通过插件工具和网关入口验证聊天归属与消息操作。"""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

from nio import Event

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "matrix_adapter", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
)
assert spec and spec.loader
sys.modules["matrix_adapter"] = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sys.modules["matrix_adapter"])

from matrix_adapter.client import MatrixSession  # noqa: E402
from matrix_adapter.plugin import MatrixAdapterPlugin  # noqa: E402
from matrix_adapter.storage import AdapterStore  # noqa: E402

ROOM = "!room:example.org"
BOT = "@bot:example.org"


class MatrixToolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.plugin = MatrixAdapterPlugin()
        self.plugin.set_plugin_config({"plugin": {"config_version": "0.1.0"}, "matrix": {"text_chunk_chars": 500}})
        self.session = AsyncMock(spec=MatrixSession)
        self.session.user_id = BOT
        self.plugin._session = self.session
        self.plugin._ready = True
        self.plugin._account_id = BOT
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = AdapterStore(Path(tmp.name) / "matrix.sqlite3")
        await self.store.initialize()
        self.plugin._store = self.store
        self.stream = dict(session_id="chat", platform="matrix", account_id=BOT, is_group_session=True, group_id=ROOM)
        self.plugin._set_context(Mock())
        self.plugin.ctx.chat.get_all_streams = AsyncMock(return_value=[self.stream])

    async def test_react_in_current_dm(self):
        self.stream.update(is_group_session=False, user_id="@alice:example.org")
        await self.store.save_dm_room("@alice:example.org", ROOM)
        await self.store.claim_event("$message", ROOM, "@alice:example.org", "hello")
        self.session.send_reaction.return_value = "$reaction"
        result = await self.plugin.tool_react("$message", "👍", stream_id="chat")
        self.assertTrue(result["success"])
        self.session.send_reaction.assert_awaited_once_with(ROOM, "$message", "👍")

    async def test_reaction_checks_room_and_stream(self):
        await self.store.claim_event("$message", "!other:example.org", BOT, "hello")
        for stream in ("chat", "", "unknown"):
            result = await self.plugin.tool_react("$message", "👍", stream_id=stream)
            self.assertFalse(result["success"])
        self.session.send_reaction.assert_not_called()

    async def test_uncached_reaction_checks_matrix_before_sending(self):
        self.session.get_room_event.side_effect = ValueError("unknown event")
        result = await self.plugin.tool_react("$missing", "👍", stream_id="chat")
        self.assertFalse(result["success"])
        self.session.get_room_event.assert_awaited_once_with(ROOM, "$missing")
        self.session.send_reaction.assert_not_called()

    async def send_chunks(self, count):
        self.session.send_text.side_effect = [f"$part{i}" for i in range(count)]
        result = await self.plugin.send_to_matrix({
            "message_id": "host-id", "platform": "matrix", "account_id": BOT,
            "message_info": {"group_info": {"group_id": ROOM}},
            "raw_message": [{"type": "text", "data": "a" * (500 * count)}],
        })
        self.assertTrue(result["success"], result)

    async def test_edit_and_recall_all_chunks_after_restart(self):
        await self.send_chunks(2)
        self.plugin._store = AdapterStore(self.store.path)
        self.session.edit_text.side_effect = ["$edit1", "$edit2", "$edit3"]
        self.session.send_text.side_effect = ["$extra"]
        result = await self.plugin.tool_edit("$part0", "b" * 1001, "chat")
        self.assertTrue(result["success"], result)
        self.assertEqual(self.session.edit_text.await_args_list, [
            call(ROOM, "$part0", "b" * 500), call(ROOM, "$part1", "b" * 500),
        ])
        self.assertEqual((await self.store.message_meta("$extra"))["body"], "b")
        result = await self.plugin.tool_edit("host-id", "short", "chat")
        self.assertTrue(result["success"], result)
        self.assertEqual((await self.store.message_meta("$part0"))["body"], "short")
        self.assertEqual(self.session.redact.await_args_list, [
            call(ROOM, "$edit2"), call(ROOM, "$part1"), call(ROOM, "$extra"),
        ])
        self.session.redact.reset_mock()
        result = await self.plugin.tool_recall("$part1", "chat")
        self.assertTrue(result["success"], result)
        self.assertCountEqual(self.session.redact.await_args_list, [
            call(ROOM, "$edit1"), call(ROOM, "$edit3"), call(ROOM, "$part0"),
        ])
        self.assertEqual((await self.store.message_meta("$part0"))["body"], "[消息已撤回]")
        self.session.redact.reset_mock()
        self.assertTrue((await self.plugin.tool_recall("host-id", "chat"))["success"])
        self.session.redact.assert_not_called()

    async def test_partial_recall_can_resume(self):
        await self.send_chunks(2)
        self.session.redact.side_effect = [None, ValueError("temporarily offline"), None]
        self.assertFalse((await self.plugin.tool_recall("host-id", "chat"))["success"])
        self.assertTrue((await self.plugin.tool_recall("host-id", "chat"))["success"])
        self.assertEqual(self.session.redact.await_args_list, [
            call(ROOM, "$part0"), call(ROOM, "$part1"), call(ROOM, "$part1"),
        ])

    async def test_partial_gateway_send_keeps_successful_part(self):
        self.session.send_text.side_effect = ["$first", ValueError("offline")]
        result = await self.plugin.send_to_matrix({
            "message_id": "partial", "platform": "matrix", "account_id": BOT,
            "message_info": {"group_info": {"group_id": ROOM}},
            "raw_message": [{"type": "text", "data": "x" * 501}],
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["metadata"]["matrix_event_ids"], ["$first"])
        self.assertTrue((await self.plugin.tool_recall("partial", "chat"))["success"])
        self.session.redact.assert_awaited_once_with(ROOM, "$first")

    async def test_mixed_message_can_be_recalled_but_not_text_edited(self):
        await self.store.record_part("mixed", "$text", ROOM, BOT, "text", "caption")
        await self.store.record_part("mixed", "$pic", ROOM, BOT, "image", "cat.png")
        self.assertFalse((await self.plugin.tool_edit("mixed", "updated", "chat"))["success"])
        self.session.edit_text.assert_not_called()
        self.assertTrue((await self.plugin.tool_recall("mixed", "chat"))["success"])
        self.assertEqual(self.session.redact.await_args_list, [call(ROOM, "$text"), call(ROOM, "$pic")])

    async def test_legacy_event_lookup_checks_author_and_room(self):
        def old_event(sender):
            return Event.parse_event(dict(type="m.room.message", event_id="$old", sender=sender, origin_server_ts=1,
                                          content={"msgtype": "m.text", "body": "legacy"}))
        self.session.get_room_event.return_value = old_event("@alice:example.org")
        self.assertFalse((await self.plugin.tool_recall("$old", "chat"))["success"])
        self.session.redact.assert_not_called()
        self.session.get_room_event.return_value = old_event(BOT)
        self.session.edit_text.return_value = "$new"
        self.assertTrue((await self.plugin.tool_edit("$old", "updated", "chat"))["success"])
        self.session.get_room_event.assert_awaited_with(ROOM, "$old")

    async def test_inbound_edit_order_sender_and_redactions(self):
        sender = "@alice:example.org"

        async def sync(event_type, event_id, content, user=sender, ts=1, **fields):
            event = Event.parse_event(dict(type=event_type, event_id=event_id, sender=user,
                                           origin_server_ts=ts, content=content, **fields))
            await self.plugin._handle_event(ROOM, event, self.session)

        def edit(body):
            return {"msgtype": "m.text", "body": "* " + body, "m.new_content": {"msgtype": "m.text", "body": body},
                    "m.relates_to": {"rel_type": "m.replace", "event_id": "$original"}}

        await sync("m.room.message", "$new", edit("new"), ts=4)
        await self.store.claim_event("$original", ROOM, sender, "original")
        await sync("m.room.message", "$older", edit("older"), ts=2)
        await sync("m.room.message", "$forged", edit("wrong"), user=BOT, ts=5)
        self.assertEqual((await self.store.message_meta("$original"))["body"], "new")
        self.session.room.return_value = Mock(room_version="10")
        await sync("m.room.redaction", "$conflict", {"redacts": "$original"}, redacts="$unrelated")
        self.assertEqual((await self.store.message_meta("$original"))["body"], "new")
        with self.assertLogs("nio.events.misc", level="WARNING"):
            await sync("m.room.redaction", "$v11", {"redacts": "$new"})
        self.assertEqual((await self.store.message_meta("$original"))["body"], "older")
        await sync("m.room.redaction", "$v10", {}, redacts="$original")
        self.assertEqual((await self.store.message_meta("$original"))["body"], "[消息已撤回]")
        self.plugin.ctx.gateway.route_message.assert_not_called()
