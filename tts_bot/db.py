import asyncio
from contextlib import contextmanager
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from logger_config import bot_logger

from . import settings

SOUND_ARG_COMMANDS = {
    "soundboard",
    "addsound",
    "deletesound",
    "setjoinsound",
    "setleavesound",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS command_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp     TEXT    NOT NULL,
    user_id       TEXT    NOT NULL,
    username      TEXT    NOT NULL,
    guild_id      TEXT,
    guild_name    TEXT,
    channel_id    TEXT,
    channel_name  TEXT,
    command       TEXT    NOT NULL,
    invoked_with  TEXT    NOT NULL,
    argument      TEXT,
    extra_args    TEXT,
    succeeded     INTEGER NOT NULL CHECK (succeeded IN (0, 1))
);

CREATE TABLE IF NOT EXISTS voice_events (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp          TEXT    NOT NULL,
    user_id            TEXT    NOT NULL,
    username           TEXT    NOT NULL,
    guild_id           TEXT    NOT NULL,
    guild_name         TEXT    NOT NULL,
    voice_channel_id   TEXT    NOT NULL,
    voice_channel_name TEXT    NOT NULL,
    event_type         TEXT    NOT NULL CHECK (event_type IN ('join', 'leave')),
    sound_played       TEXT
);

CREATE INDEX IF NOT EXISTS idx_command_logs_timestamp ON command_logs (timestamp);
CREATE INDEX IF NOT EXISTS idx_command_logs_cmd_arg   ON command_logs (command, argument);
CREATE INDEX IF NOT EXISTS idx_command_logs_user      ON command_logs (user_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_command_logs_guild     ON command_logs (guild_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_command_logs_guild_cmd ON command_logs (guild_id, command, succeeded, argument);

CREATE INDEX IF NOT EXISTS idx_voice_events_timestamp ON voice_events (timestamp);
CREATE INDEX IF NOT EXISTS idx_voice_events_user      ON voice_events (user_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_voice_events_guild     ON voice_events (guild_id, event_type, timestamp);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_db_path(db_path: Path | None = None) -> Path:
    return Path(db_path) if db_path is not None else settings.DB_PATH


@contextmanager
def _connect(db_path: Path):
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> Path:
    resolved_path = _resolve_db_path(db_path)
    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(resolved_path) as conn:
        conn.executescript(SCHEMA_SQL)
    bot_logger.info(f"Initialized SQLite logging database at {resolved_path}")
    return resolved_path


def extract_command_args(ctx) -> tuple[str | None, str | None]:
    raw_args = []
    cog = getattr(ctx, "cog", None)
    for arg in getattr(ctx, "args", ()):
        if arg is ctx or (cog is not None and arg is cog):
            continue
        if arg is not None:
            raw_args.append(str(arg))

    for value in getattr(ctx, "kwargs", {}).values():
        if value is not None:
            raw_args.append(str(value))

    if not raw_args:
        return None, None

    argument = raw_args[0]
    extra_args = " ".join(raw_args[1:]) if len(raw_args) > 1 else None

    command_name = ctx.command.name.lower() if getattr(ctx, "command", None) else ""
    if command_name in SOUND_ARG_COMMANDS:
        argument = argument.lower()
        if command_name == "soundboard" and extra_args is not None:
            extra_args = extra_args.lower()

    return argument, extra_args


def insert_command_log(
    *,
    timestamp: str,
    user_id: str,
    username: str,
    guild_id: str | None,
    guild_name: str | None,
    channel_id: str | None,
    channel_name: str | None,
    command: str,
    invoked_with: str,
    argument: str | None,
    extra_args: str | None,
    succeeded: bool,
    db_path: Path | None = None,
) -> None:
    resolved_path = _resolve_db_path(db_path)
    with _connect(resolved_path) as conn:
        conn.execute(
            """
            INSERT INTO command_logs (
                timestamp, user_id, username, guild_id, guild_name,
                channel_id, channel_name, command, invoked_with, argument, extra_args, succeeded
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp,
                user_id,
                username,
                guild_id,
                guild_name,
                channel_id,
                channel_name,
                command,
                invoked_with,
                argument,
                extra_args,
                1 if succeeded else 0,
            ),
        )


def insert_voice_event(
    *,
    timestamp: str,
    user_id: str,
    username: str,
    guild_id: str,
    guild_name: str,
    voice_channel_id: str,
    voice_channel_name: str,
    event_type: str,
    sound_played: str | None,
    db_path: Path | None = None,
) -> None:
    resolved_path = _resolve_db_path(db_path)
    with _connect(resolved_path) as conn:
        conn.execute(
            """
            INSERT INTO voice_events (
                timestamp, user_id, username, guild_id, guild_name,
                voice_channel_id, voice_channel_name, event_type, sound_played
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                timestamp,
                user_id,
                username,
                guild_id,
                guild_name,
                voice_channel_id,
                voice_channel_name,
                event_type,
                sound_played,
            ),
        )


async def log_command(
    ctx,
    *,
    succeeded: bool = True,
    timestamp: str | None = None,
    db_path: Path | None = None,
) -> None:
    try:
        argument, extra_args = extract_command_args(ctx)
        guild = getattr(ctx, "guild", None)
        channel = getattr(ctx, "channel", None)
        command_name = ctx.command.name if getattr(ctx, "command", None) else ""
        invoked_with = getattr(ctx, "invoked_with", None) or command_name

        await asyncio.to_thread(
            insert_command_log,
            timestamp=timestamp or getattr(ctx, "command_timestamp", None) or utc_now_iso(),
            user_id=str(ctx.author.id),
            username=ctx.author.name,
            guild_id=str(guild.id) if guild is not None else None,
            guild_name=guild.name if guild is not None else None,
            channel_id=str(channel.id) if channel is not None else None,
            channel_name=getattr(channel, "name", None) if channel is not None else None,
            command=command_name,
            invoked_with=invoked_with,
            argument=argument,
            extra_args=extra_args,
            succeeded=succeeded,
            db_path=db_path,
        )
    except Exception as exc:
        bot_logger.error(f"Failed to log command to SQLite: {exc}")


async def log_voice_event(
    member,
    channel,
    event_type: str,
    sound_played: str | None = None,
    timestamp: str | None = None,
    db_path: Path | None = None,
) -> None:
    try:
        guild = channel.guild
        await asyncio.to_thread(
            insert_voice_event,
            timestamp=timestamp or utc_now_iso(),
            user_id=str(member.id),
            username=member.name,
            guild_id=str(guild.id),
            guild_name=guild.name,
            voice_channel_id=str(channel.id),
            voice_channel_name=channel.name,
            event_type=event_type,
            sound_played=sound_played,
            db_path=db_path,
        )
    except Exception as exc:
        bot_logger.error(f"Failed to log voice event to SQLite: {exc}")


def query_top_sounds(
    guild_id: str,
    limit: int = 10,
    *,
    username: str | None = None,
    user_id: str | None = None,
    db_path: Path | None = None,
) -> list[tuple[str, int]]:
    """Return top succeeded soundboard sounds for a guild (optionally filtered by user)."""
    if not guild_id or limit <= 0:
        return []

    conditions = [
        "command = 'soundboard'",
        "succeeded = 1",
        "guild_id = ?",
        "argument IS NOT NULL",
        "argument != ''",
    ]
    params: list[object] = [str(guild_id)]

    if user_id is not None:
        conditions.append("user_id = ?")
        params.append(str(user_id))
    elif username is not None:
        cleaned_username = username.strip()
        if not cleaned_username:
            return []
        conditions.append("LOWER(username) = LOWER(?)")
        params.append(cleaned_username)

    params.append(limit)
    where_clause = " AND ".join(conditions)

    resolved_path = _resolve_db_path(db_path)
    with _connect(resolved_path) as conn:
        rows = conn.execute(
            f"""
            SELECT argument, COUNT(*) AS play_count
            FROM command_logs
            WHERE {where_clause}
            GROUP BY argument
            ORDER BY play_count DESC, argument ASC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()

    return [(row[0], row[1]) for row in rows]


async def get_top_sounds(
    guild_id: str,
    limit: int = 10,
    *,
    username: str | None = None,
    user_id: str | None = None,
    db_path: Path | None = None,
) -> list[tuple[str, int]]:
    """Asynchronously fetch the soundboard play-count leaderboard for a guild."""
    return await asyncio.to_thread(
        query_top_sounds,
        guild_id,
        limit,
        username=username,
        user_id=user_id,
        db_path=db_path,
    )
