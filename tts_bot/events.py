import asyncio

from discord.ext import commands

from logger_config import bot_logger

from . import settings
from .audio import empty_channel_timeout
from .db import (
    get_last_seen_online,
    log_command,
    log_voice_event,
    reconcile_voice_states_async,
    record_heartbeat,
    utc_now_iso,
)
from .user_sounds import play_user_sound


def _snapshot_voice_members(bot) -> list[dict]:
    members = []
    for guild in bot.guilds:
        for channel in guild.voice_channels:
            for member in channel.members:
                if member.bot:
                    continue
                members.append(
                    {
                        "user_id": str(member.id),
                        "username": member.name,
                        "guild_id": str(guild.id),
                        "guild_name": guild.name,
                        "voice_channel_id": str(channel.id),
                        "voice_channel_name": channel.name,
                    }
                )
    return members


def register_events(bot, state, args, initialize_tts, start_background_tasks):
    @bot.event
    async def on_ready():
        bot_logger.info(f"Logged in as {bot.user.name}")

        now_ts = utc_now_iso()
        leave_ts = state.last_disconnect_at or await get_last_seen_online() or now_ts
        state.last_disconnect_at = None

        leaves, joins = await reconcile_voice_states_async(
            _snapshot_voice_members(bot),
            leave_timestamp=leave_ts,
            join_timestamp=now_ts,
        )
        if leaves or joins:
            bot_logger.info(
                f"Reconciled voice states on ready: {leaves} leave(s) at {leave_ts}, "
                f"{joins} join(s) at {now_ts}"
            )
        await record_heartbeat(timestamp=now_ts)

        if not state.initialized:
            await initialize_tts(state, args)
            start_background_tasks(bot, state, args)
            state.initialized = True

    @bot.event
    async def on_disconnect():
        if state.last_disconnect_at is None:
            state.last_disconnect_at = utc_now_iso()
            bot_logger.warning(f"Disconnected from Discord gateway at {state.last_disconnect_at}")

    @bot.event
    async def on_resumed():
        state.last_disconnect_at = None
        await record_heartbeat()

    @bot.event
    async def on_command(ctx):
        ctx.command_timestamp = utc_now_iso()
        ctx.command_succeeded = True

    @bot.event
    async def on_command_completion(ctx):
        await log_command(ctx, succeeded=getattr(ctx, "command_succeeded", True))

    @bot.event
    async def on_command_error(ctx, error):
        if isinstance(error, commands.CommandNotFound):
            return

        if ctx.command is not None:
            await log_command(ctx, succeeded=False)

        if isinstance(error, commands.UserInputError):
            bot_logger.info(f"Command %{ctx.invoked_with} rejected: {error}")
        else:
            bot_logger.error(f"Unhandled error in command %{ctx.invoked_with}: {error}")

    @bot.event
    async def on_voice_state_update(member, before, after):
        if state.voice_client and state.voice_client.is_connected():
            bot_channel = state.voice_client.channel
            if (before.channel and before.channel.id == bot_channel.id) or (
                after.channel and after.channel.id == bot_channel.id
            ):
                non_bot_members = [voice_member for voice_member in bot_channel.members if not voice_member.bot]
                if not non_bot_members:
                    if state.disconnect_task is None or state.disconnect_task.done():
                        state.disconnect_task = bot.loop.create_task(empty_channel_timeout(state))
                        bot_logger.info(
                            f"Channel '{bot_channel.name}' became empty. Starting "
                            f"{settings.EMPTY_CHANNEL_TIMEOUT_SECONDS}s disconnect timer."
                        )
                elif state.disconnect_task and not state.disconnect_task.done():
                    state.disconnect_task.cancel()
                    state.disconnect_task = None
                    bot_logger.info(
                        f"User joined voice channel '{bot_channel.name}'. Cancelled disconnect timer."
                    )

        if member.bot:
            return

        if before.channel is None and after.channel is not None:
            event_time = utc_now_iso()
            await asyncio.sleep(settings.JOIN_SOUND_DELAY_SECONDS)
            sound_played = await play_user_sound(member, after.channel, "join", state)
            await log_voice_event(
                member,
                after.channel,
                "join",
                sound_played=sound_played,
                timestamp=event_time,
            )
        elif before.channel is not None and after.channel is None:
            event_time = utc_now_iso()
            sound_played = await play_user_sound(member, before.channel, "leave", state)
            await log_voice_event(
                member,
                before.channel,
                "leave",
                sound_played=sound_played,
                timestamp=event_time,
            )
        elif before.channel is not None and after.channel is not None and before.channel.id != after.channel.id:
            event_time = utc_now_iso()
            leave_sound = await play_user_sound(member, before.channel, "leave", state)
            await log_voice_event(
                member,
                before.channel,
                "leave",
                sound_played=leave_sound,
                timestamp=event_time,
            )
            await asyncio.sleep(settings.JOIN_SOUND_DELAY_SECONDS)
            join_sound = await play_user_sound(member, after.channel, "join", state)
            await log_voice_event(
                member,
                after.channel,
                "join",
                sound_played=join_sound,
                timestamp=event_time,
            )
