'''
===============================================================
 File      : memory.py
 Project   : Discordbot
 Purpose   : Persistent memory for the bot (SQLite)
===============================================================

This file also stores the reaction-role settings (see reaction_roles.py)
in the same database.

Two kinds of memory:
  1. Conversation history - the last few messages per channel, so the bot
     can follow a chat. Old rows are pruned automatically.
  2. Facts - short things a user explicitly asked the bot to remember
     ("!remember I'm learning Rust"). These are per user and carry across
     every channel and server.

All public methods are async. sqlite3 is blocking, so each call runs in a
worker thread to keep the Discord event loop responsive.
'''

import asyncio
import sqlite3
import time

MAX_FACTS_PER_USER = 25
MAX_FACT_LENGTH = 200
MAX_STORED_PER_CHANNEL = 200  # rows kept in the DB per channel


class Memory:
    def __init__(self, path: str = "memory.db"):
        self.path = path
        self._lock = asyncio.Lock()
        self._init_db()

    # ---------- internals ----------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id  INTEGER NOT NULL,
                    role        TEXT    NOT NULL,      -- 'user' or 'model'
                    author      TEXT,                  -- display name for users
                    content     TEXT    NOT NULL,
                    ts          REAL    NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_channel
                    ON messages (channel_id, id);

                CREATE TABLE IF NOT EXISTS facts (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id  INTEGER NOT NULL,
                    fact     TEXT    NOT NULL,
                    ts       REAL    NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_facts_user ON facts (user_id);

                CREATE TABLE IF NOT EXISTS reaction_roles (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id    INTEGER NOT NULL,
                    channel_id  INTEGER NOT NULL,
                    message_id  INTEGER NOT NULL,
                    emoji       TEXT    NOT NULL,      -- unicode emoji or <:name:id>
                    role_id     INTEGER NOT NULL,
                    created_at  REAL    NOT NULL,
                    UNIQUE (message_id, emoji)
                );
                CREATE INDEX IF NOT EXISTS idx_reaction_roles_message
                    ON reaction_roles (message_id);
                CREATE INDEX IF NOT EXISTS idx_reaction_roles_guild
                    ON reaction_roles (guild_id);
                """
            )

    async def _run(self, fn, *args):
        async with self._lock:
            return await asyncio.to_thread(fn, *args)

    # ---------- conversation history ----------

    def _add_message(self, channel_id, role, author, content):
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO messages (channel_id, role, author, content, ts) "
                "VALUES (?, ?, ?, ?, ?)",
                (channel_id, role, author, content, time.time()),
            )
            # prune old rows for this channel
            conn.execute(
                "DELETE FROM messages WHERE channel_id = ? AND id NOT IN ("
                "  SELECT id FROM messages WHERE channel_id = ? "
                "  ORDER BY id DESC LIMIT ?)",
                (channel_id, channel_id, MAX_STORED_PER_CHANNEL),
            )

    async def add_message(self, channel_id: int, role: str, content: str,
                          author: str | None = None) -> None:
        await self._run(self._add_message, channel_id, role, author, content)

    def _get_history(self, channel_id, limit):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT role, author, content FROM messages "
                "WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
                (channel_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    async def get_history(self, channel_id: int, limit: int = 20) -> list[dict]:
        return await self._run(self._get_history, channel_id, limit)

    def _clear_history(self, channel_id):
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM messages WHERE channel_id = ?", (channel_id,)
            )
            return cur.rowcount

    async def clear_history(self, channel_id: int) -> int:
        return await self._run(self._clear_history, channel_id)

    # ---------- long-term facts ----------

    def _add_fact(self, user_id, fact):
        with self._connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM facts WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
            if count >= MAX_FACTS_PER_USER:
                return "full"
            dupe = conn.execute(
                "SELECT 1 FROM facts WHERE user_id = ? AND lower(fact) = lower(?)",
                (user_id, fact),
            ).fetchone()
            if dupe:
                return "duplicate"
            conn.execute(
                "INSERT INTO facts (user_id, fact, ts) VALUES (?, ?, ?)",
                (user_id, fact, time.time()),
            )
            return "ok"

    async def add_fact(self, user_id: int, fact: str) -> str:
        """Returns 'ok', 'duplicate' or 'full'."""
        fact = " ".join(fact.split())[:MAX_FACT_LENGTH]
        return await self._run(self._add_fact, user_id, fact)

    def _get_facts(self, user_id):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT fact FROM facts WHERE user_id = ? ORDER BY id",
                (user_id,),
            ).fetchall()
        return [r["fact"] for r in rows]

    async def get_facts(self, user_id: int) -> list[str]:
        return await self._run(self._get_facts, user_id)

    def _forget_fact(self, user_id, number):
        # number is 1-based, matching the order shown by !memory
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM facts WHERE user_id = ? ORDER BY id", (user_id,)
            ).fetchall()
            if not 1 <= number <= len(rows):
                return False
            conn.execute("DELETE FROM facts WHERE id = ?", (rows[number - 1]["id"],))
            return True

    async def forget_fact(self, user_id: int, number: int) -> bool:
        return await self._run(self._forget_fact, user_id, number)

    def _forget_all(self, user_id):
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM facts WHERE user_id = ?", (user_id,))
            return cur.rowcount

    async def forget_all(self, user_id: int) -> int:
        return await self._run(self._forget_all, user_id)

    # ---------- reaction roles ----------
    # One row = "reacting with <emoji> on <message_id> gives <role_id>".
    # These can raise sqlite3.Error; reaction_roles.py catches it.

    _RR_COLUMNS = "id, guild_id, channel_id, message_id, emoji, role_id, created_at"

    def _add_reaction_role(self, guild_id, channel_id, message_id, emoji, role_id):
        try:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO reaction_roles "
                    "(guild_id, channel_id, message_id, emoji, role_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (guild_id, channel_id, message_id, emoji, role_id, time.time()),
                )
        except sqlite3.IntegrityError:
            return False  # that message + emoji is already configured
        return True

    async def add_reaction_role(self, guild_id: int, channel_id: int,
                                message_id: int, emoji: str, role_id: int) -> bool:
        """Returns False if this message + emoji already exists."""
        return await self._run(
            self._add_reaction_role, guild_id, channel_id, message_id, emoji, role_id
        )

    def _get_reaction_roles_for_message(self, message_id):
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {self._RR_COLUMNS} FROM reaction_roles WHERE message_id = ?",
                (message_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def get_reaction_roles_for_message(self, message_id: int) -> list[dict]:
        return await self._run(self._get_reaction_roles_for_message, message_id)

    def _get_reaction_roles(self, guild_id):
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {self._RR_COLUMNS} FROM reaction_roles "
                "WHERE guild_id = ? ORDER BY id",
                (guild_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def get_reaction_roles(self, guild_id: int) -> list[dict]:
        return await self._run(self._get_reaction_roles, guild_id)

    def _delete_reaction_role(self, guild_id, message_id):
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {self._RR_COLUMNS} FROM reaction_roles "
                "WHERE guild_id = ? AND message_id = ?",
                (guild_id, message_id),
            ).fetchall()
            conn.execute(
                "DELETE FROM reaction_roles WHERE guild_id = ? AND message_id = ?",
                (guild_id, message_id),
            )
        return [dict(r) for r in rows]

    async def delete_reaction_role(self, guild_id: int, message_id: int) -> list[dict]:
        """Removes the config(s) for a message in one server. Returns the removed rows."""
        return await self._run(self._delete_reaction_role, guild_id, message_id)

    def _delete_reaction_roles_for_messages(self, message_ids):
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM reaction_roles WHERE message_id = ?",
                [(m,) for m in message_ids],
            )
            return conn.total_changes

    async def delete_reaction_roles_for_messages(self, message_ids: list[int]) -> int:
        """Used when Discord tells us announcement messages were deleted."""
        return await self._run(self._delete_reaction_roles_for_messages, list(message_ids))

    def _delete_reaction_roles_for_channel(self, channel_id):
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM reaction_roles WHERE channel_id = ?", (channel_id,)
            )
            return cur.rowcount

    async def delete_reaction_roles_for_channel(self, channel_id: int) -> int:
        """Used when a channel (or thread) holding announcements is deleted."""
        return await self._run(self._delete_reaction_roles_for_channel, channel_id)
