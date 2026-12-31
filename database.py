import os
import random
import aiosqlite

DB_PATH = os.getenv("DB_PATH", "confessions.db")
db_dir = os.path.dirname(DB_PATH)
if db_dir:
    os.makedirs(db_dir, exist_ok=True)


_blacklist_cache: set[int] = set()


async def init_db():
    global _blacklist_cache
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                confess_channel_id INTEGER,
                log_channel_id INTEGER,
                next_number INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS confessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                number INTEGER NOT NULL,
                author_id INTEGER NOT NULL,
                message_id INTEGER,
                thread_id INTEGER
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ships (
                user1_id INTEGER NOT NULL,
                user2_id INTEGER NOT NULL,
                percentage INTEGER NOT NULL,
                PRIMARY KEY (user1_id, user2_id)
            )
            """
        )
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS blacklist (
                user_id INTEGER PRIMARY KEY,
                reason TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await conn.commit()

        cursor = await conn.execute("SELECT user_id FROM blacklist")
        rows = await cursor.fetchall()
        _blacklist_cache = {row[0] for row in rows}


def is_blacklisted(user_id: int) -> bool:
    """Fast in-memory check whether a user ID is blacklisted."""
    return user_id in _blacklist_cache


async def add_blacklist(user_id: int, reason: str | None = None):
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO blacklist (user_id, reason) VALUES (?, ?)",
            (user_id, reason or "No reason provided"),
        )
        await conn.commit()
    _blacklist_cache.add(user_id)


async def remove_blacklist(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as conn:
        cursor = await conn.execute(
            "DELETE FROM blacklist WHERE user_id = ?",
            (user_id,),
        )
        await conn.commit()
        removed = cursor.rowcount > 0
    _blacklist_cache.discard(user_id)
    return removed


async def get_blacklist() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT user_id, reason, created_at FROM blacklist ORDER BY created_at DESC"
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_ship(user1_id: int, user2_id: int) -> int | None:
    """Return the saved compatibility percentage for two users, or None if not yet set."""
    u1, u2 = min(user1_id, user2_id), max(user1_id, user2_id)
    async with aiosqlite.connect(DB_PATH) as conn:
        cursor = await conn.execute(
            "SELECT percentage FROM ships WHERE user1_id = ? AND user2_id = ?",
            (u1, u2),
        )
        row = await cursor.fetchone()
        return row[0] if row is not None else None


async def set_ship(user1_id: int, user2_id: int, percentage: int) -> int:
    """Force-set (insert or overwrite) the saved compatibility percentage for two users."""
    u1, u2 = min(user1_id, user2_id), max(user1_id, user2_id)
    pct = max(0, min(100, int(percentage)))
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            """
            INSERT INTO ships (user1_id, user2_id, percentage)
            VALUES (?, ?, ?)
            ON CONFLICT(user1_id, user2_id) DO UPDATE SET percentage = excluded.percentage
            """,
            (u1, u2, pct),
        )
        await conn.commit()
    return pct


async def get_or_create_ship(user1_id: int, user2_id: int) -> int:
    """Return the saved compatibility percentage for two users, creating it if needed."""
    u1, u2 = min(user1_id, user2_id), max(user1_id, user2_id)
    async with aiosqlite.connect(DB_PATH) as conn:
        cursor = await conn.execute(
            "SELECT percentage FROM ships WHERE user1_id = ? AND user2_id = ?",
            (u1, u2),
        )
        row = await cursor.fetchone()
        if row is not None:
            return row[0]

        percentage = 100 if u1 == u2 else random.randint(0, 100)
        await conn.execute(
            "INSERT INTO ships (user1_id, user2_id, percentage) VALUES (?, ?, ?)",
            (u1, u2, percentage),
        )
        await conn.commit()
        return percentage


async def _ensure_guild_row(conn, guild_id: int):
    await conn.execute(
        "INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,)
    )


async def get_settings(guild_id: int):
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def set_confess_channel(guild_id: int, channel_id: int):
    async with aiosqlite.connect(DB_PATH) as conn:
        await _ensure_guild_row(conn, guild_id)
        await conn.execute(
            "UPDATE guild_settings SET confess_channel_id = ? WHERE guild_id = ?",
            (channel_id, guild_id),
        )
        await conn.commit()


async def set_log_channel(guild_id: int, channel_id):
    async with aiosqlite.connect(DB_PATH) as conn:
        await _ensure_guild_row(conn, guild_id)
        await conn.execute(
            "UPDATE guild_settings SET log_channel_id = ? WHERE guild_id = ?",
            (channel_id, guild_id),
        )
        await conn.commit()


async def next_number(guild_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as conn:
        await _ensure_guild_row(conn, guild_id)
        cursor = await conn.execute(
            "SELECT next_number FROM guild_settings WHERE guild_id = ?", (guild_id,)
        )
        row = await cursor.fetchone()
        number = row[0]
        await conn.execute(
            "UPDATE guild_settings SET next_number = ? WHERE guild_id = ?",
            (number + 1, guild_id),
        )
        await conn.commit()
        return number


async def create_confession(guild_id: int, number: int, author_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as conn:
        cursor = await conn.execute(
            "INSERT INTO confessions (guild_id, number, author_id) VALUES (?, ?, ?)",
            (guild_id, number, author_id),
        )
        await conn.commit()
        return cursor.lastrowid


async def set_message_id(confession_id: int, message_id: int):
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE confessions SET message_id = ? WHERE id = ?",
            (message_id, confession_id),
        )
        await conn.commit()


async def set_thread_id(confession_id: int, thread_id: int):
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE confessions SET thread_id = ? WHERE id = ?",
            (thread_id, confession_id),
        )
        await conn.commit()


async def get_confession(confession_id: int):
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT * FROM confessions WHERE id = ?", (confession_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

