"""持久化登录凭据、私聊房间映射与消息归属；所有 SQLite 操作在线程中完成。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, Optional


@dataclass(frozen=True)
class SentPart:
    message_id: str
    event_id: str
    kind: str
    redacted: bool


class AdapterStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize)

    def _initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS accounts ("
                "homeserver TEXT, user_id TEXT, device_id TEXT, access_token TEXT, updated_at REAL NOT NULL, "
                "PRIMARY KEY(homeserver, user_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS dm_rooms (user_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, updated_at REAL NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS message_rooms ("
                "event_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, sender TEXT NOT NULL, "
                "body TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS failed_events ("
                "event_id TEXT PRIMARY KEY, room_id TEXT, error TEXT NOT NULL, "
                "traceback TEXT NOT NULL, failed_at REAL NOT NULL)"
            )
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sent_parts (
                    event_id TEXT PRIMARY KEY, message_id TEXT NOT NULL, account_id TEXT NOT NULL,
                    room_id TEXT NOT NULL, kind TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sent_group ON sent_parts(account_id, room_id, message_id);
                CREATE TABLE IF NOT EXISTS message_edits (
                    event_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, room_id TEXT NOT NULL,
                    sender TEXT NOT NULL, body TEXT NOT NULL, timestamp_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS edits_target ON message_edits(room_id, target_id, sender);
                CREATE TABLE IF NOT EXISTS redactions (
                    room_id TEXT NOT NULL, target_id TEXT NOT NULL, PRIMARY KEY(room_id, target_id)
                );
            """)

    async def load_account(self, homeserver: str, user_id: str) -> Optional[Dict[str, str]]:
        return await asyncio.to_thread(self._load_account, homeserver, user_id)

    def _load_account(self, homeserver: str, user_id: str) -> Optional[Dict[str, str]]:
        with self._connection() as db:
            row = db.execute(
                "SELECT device_id, access_token FROM accounts WHERE homeserver = ? AND user_id = ?",
                (homeserver, user_id),
            ).fetchone()
        return {"device_id": row[0], "access_token": row[1]} if row else None

    async def save_account(
        self, homeserver: str, user_id: str, device_id: str, access_token: str
    ) -> None:
        await asyncio.to_thread(
            self._save_account, homeserver, user_id, device_id, access_token
        )

    def _save_account(
        self, homeserver: str, user_id: str, device_id: str, access_token: str
    ) -> None:
        with self._connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO accounts VALUES (?, ?, ?, ?, ?)",
                (homeserver, user_id, device_id, access_token, time.time()),
            )

    async def clear_account(self, homeserver: str, user_id: str) -> None:
        await asyncio.to_thread(self._clear_account, homeserver, user_id)

    def _clear_account(self, homeserver: str, user_id: str) -> None:
        with self._connection() as db:
            db.execute(
                "DELETE FROM accounts WHERE homeserver = ? AND user_id = ?",
                (homeserver, user_id),
            )

    async def save_dm_room(self, user_id: str, room_id: str) -> None:
        await asyncio.to_thread(self._save_dm_room, user_id, room_id)

    def _save_dm_room(self, user_id: str, room_id: str) -> None:
        with self._connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO dm_rooms VALUES (?, ?, ?)",
                (user_id, room_id, time.time()),
            )

    async def room_for_user(self, user_id: str) -> Optional[str]:
        return await asyncio.to_thread(self._room_for_user, user_id)

    def _room_for_user(self, user_id: str) -> Optional[str]:
        with self._connection() as db:
            row = db.execute(
                "SELECT room_id FROM dm_rooms WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row[0] if row else None

    async def claim_event(self, event_id: str, room_id: str, sender: str, body: str) -> bool:
        """首次见到该事件返回 True；同步重叠或重放返回 False。"""

        return await asyncio.to_thread(
            self._claim_event, event_id, room_id, sender, body
        )

    def _claim_event(self, event_id: str, room_id: str, sender: str, body: str) -> bool:
        with self._connection() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO message_rooms VALUES (?, ?, ?, ?, ?)",
                (event_id, room_id, sender, body[:500], time.time()),
            )
            return cursor.rowcount > 0

    async def message_meta(self, event_id: str) -> Optional[Dict[str, str]]:
        return await asyncio.to_thread(self._message_meta, event_id)

    def _message_meta(self, event_id: str) -> Optional[Dict[str, str]]:
        with self._connection() as db:
            row = db.execute(
                """SELECT m.room_id, m.sender,
                       CASE WHEN r.target_id IS NOT NULL THEN '[消息已撤回]'
                            ELSE COALESCE((
                                SELECT e.body FROM message_edits e
                                LEFT JOIN redactions er ON er.room_id=e.room_id AND er.target_id=e.event_id
                                WHERE e.target_id=m.event_id AND e.room_id=m.room_id AND e.sender=m.sender
                                  AND er.target_id IS NULL
                                ORDER BY e.timestamp_ms DESC, e.event_id DESC LIMIT 1
                            ), m.body) END
                   FROM message_rooms m
                   LEFT JOIN redactions r ON r.room_id=m.room_id AND r.target_id=m.event_id
                   WHERE m.event_id=?""",
                (event_id,),
            ).fetchone()
        return {"room_id": row[0], "sender": row[1], "body": row[2]} if row else None

    async def record_part(self, message_id: str, event_id: str, room: str, account: str, kind: str, body: str) -> None:
        def write() -> None:
            with self._connection() as db:
                db.execute("INSERT OR IGNORE INTO sent_parts VALUES (?, ?, ?, ?, ?)",
                           (event_id, message_id, account, room, kind))
                db.execute("INSERT OR IGNORE INTO message_rooms VALUES (?, ?, ?, ?, ?)",
                           (event_id, room, account, body[:500], time.time()))
        await asyncio.to_thread(write)

    async def sent_parts(self, account: str, room: str, target: str) -> list[SentPart]:
        def read() -> list[SentPart]:
            with self._connection() as db:
                rows = db.execute("""
                    SELECT p.message_id, p.event_id, p.kind, r.target_id IS NOT NULL
                    FROM sent_parts p LEFT JOIN redactions r ON r.room_id=p.room_id AND r.target_id=p.event_id
                    WHERE p.account_id=? AND p.room_id=? AND p.message_id=(
                        SELECT message_id FROM sent_parts WHERE account_id=? AND room_id=?
                          AND (event_id=? OR message_id=?) LIMIT 1
                    ) ORDER BY p.rowid
                """, (account, room, account, room, target, target)).fetchall()
            return [SentPart(message, event, kind, bool(redacted)) for message, event, kind, redacted in rows]
        return await asyncio.to_thread(read)

    async def record_edit(
        self, event: str, target: str, room: str, sender: str, body: str, timestamp_ms: Optional[int] = None
    ) -> None:
        def write() -> None:
            with self._connection() as db:
                # 同步回显与发送回执可能乱序；保留服务器给出的排序时间。
                db.execute("""
                    INSERT INTO message_edits VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET timestamp_ms=excluded.timestamp_ms WHERE ?
                """, (event, target, room, sender, body[:500],
                      int(time.time() * 1000) if timestamp_ms is None else timestamp_ms, timestamp_ms is not None))
        await asyncio.to_thread(write)

    async def edit_ids(self, room: str, target: str, sender: str) -> list[str]:
        def read() -> list[str]:
            with self._connection() as db:
                rows = db.execute("""
                    SELECT e.event_id FROM message_edits e
                    LEFT JOIN redactions r ON r.room_id=e.room_id AND r.target_id=e.event_id
                    WHERE e.room_id=? AND e.target_id=? AND e.sender=? AND r.target_id IS NULL
                """, (room, target, sender)).fetchall()
            return [row[0] for row in rows]
        return await asyncio.to_thread(read)

    async def record_redaction(self, room: str, target: str) -> None:
        def write() -> None:
            with self._connection() as db:
                db.execute("INSERT OR IGNORE INTO redactions VALUES (?, ?)", (room, target))
        await asyncio.to_thread(write)

    async def save_failed_event(
        self, event_id: str, room_id: str, error: str, traceback_text: str
    ) -> None:
        await asyncio.to_thread(
            self._save_failed_event, event_id, room_id, error, traceback_text
        )

    def _save_failed_event(
        self, event_id: str, room_id: str, error: str, traceback_text: str
    ) -> None:
        with self._connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO failed_events VALUES (?, ?, ?, ?, ?)",
                (event_id, room_id, error, traceback_text, time.time()),
            )

    async def failed_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._failed_event, event_id)

    def _failed_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        with self._connection() as db:
            row = db.execute(
                "SELECT room_id, error, traceback, failed_at FROM failed_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "room_id": row[0],
            "error": row[1],
            "traceback": row[2],
            "failed_at": row[3],
        }
