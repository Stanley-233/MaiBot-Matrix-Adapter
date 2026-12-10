"""通过插件工具和网关入口验证聊天归属与消息操作。"""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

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
    def setUp(self):
        self.plugin = MatrixAdapterPlugin()
        self.session = AsyncMock(spec=MatrixSession)
        self.session.user_id = BOT
        self.plugin._session = self.session
        self.plugin._ready = True
        self.plugin._account_id = BOT
        self.store = AsyncMock(spec=AdapterStore)
        self.plugin._store = self.store
        self.stream = dict(session_id="chat", platform="matrix", account_id=BOT, is_group_session=True, group_id=ROOM)
        self.plugin._set_context(Mock())
        self.plugin.ctx.chat.get_all_streams = AsyncMock(return_value=[self.stream])

    async def test_react_in_current_dm(self):
        self.stream.update(is_group_session=False, user_id="@alice:example.org")
        self.store.room_for_user.return_value = ROOM
        self.store.message_meta.return_value = {"room_id": ROOM}
        self.session.send_reaction.return_value = "$reaction"
        result = await self.plugin.tool_react("$message", "👍", stream_id="chat")
        self.assertTrue(result["success"])
        self.session.send_reaction.assert_awaited_once_with(ROOM, "$message", "👍")

    async def test_reaction_checks_room_and_stream(self):
        self.store.message_meta.return_value = {"room_id": "!other:example.org"}
        for stream in ("chat", "", "unknown"):
            result = await self.plugin.tool_react("$message", "👍", stream_id=stream)
            self.assertFalse(result["success"])
        self.session.send_reaction.assert_not_called()

    async def test_uncached_reaction_checks_matrix_before_sending(self):
        self.store.message_meta.return_value = None
        self.session.get_room_event.side_effect = ValueError("unknown event")
        result = await self.plugin.tool_react("$missing", "👍", stream_id="chat")
        self.assertFalse(result["success"])
        self.session.get_room_event.assert_awaited_once_with(ROOM, "$missing")
        self.session.send_reaction.assert_not_called()
