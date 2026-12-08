import asyncio
import os
import re
import shutil
import subprocess
import tempfile

import discord

import soundboard_generator
from logger_config import bot_logger

from .. import settings
from ..db import get_top_sounds
from ..soundboard_uploads import download_sound_from_url

DEFAULT_TOP_SOUNDS_LIMIT = 10
MAX_TOP_SOUNDS_LIMIT = 25
USER_MENTION_RE = re.compile(r"^<@!?(\d+)>$")
LEADERBOARD_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def _format_sound_choices(available_sounds):
    if len(available_sounds) > 1:
        return ", ".join(available_sounds[:-1]) + f", or {available_sounds[-1]}"
    if available_sounds:
        return available_sounds[0]
    return ""


def _format_playback_duration(total_seconds):
    minutes = int(total_seconds) // 60
    if minutes > 0:
        seconds = int(total_seconds) % 60
        return f"{minutes}m {seconds}s"
    if total_seconds < 10:
        rounded = round(total_seconds, 1)
        seconds_str = f"{rounded:.1f}".rstrip("0").rstrip(".")
        return f"{seconds_str}s"
    return f"{int(total_seconds)}s"


async def _play_generated_sound(ctx, state, name, duration_key, filepath):
    if state.voice_client is None or not state.voice_client.is_connected():
        voice_channel = ctx.author.voice.channel
        bot_logger.info(f"Command %soundboard: Connecting to voice channel '{voice_channel.name}'")
        state.voice_client = await voice_channel.connect()

    duration_display = "full" if duration_key == "full" else f"{duration_key}s"
    bot_logger.info(f"Command %soundboard: Playing '{name}' ({duration_display}) ({filepath})")

    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", filepath],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if probe.returncode == 0 and probe.stdout.strip():
            total_seconds = float(probe.stdout.strip())
            formatted_duration = _format_playback_duration(total_seconds)
            await ctx.send(f"Playing **{name}** ({duration_display}) - {formatted_duration}")
    except Exception:
        pass

    source = await discord.FFmpegOpusAudio.from_probe(filepath)
    state.voice_client.play(source)

    while state.voice_client.is_playing():
        await asyncio.sleep(1)

    bot_logger.info(f"Command %soundboard: Finished playing '{name}' ({duration_display}) for {ctx.author.name}")


def _parse_special_duration(name, option):
    if name == "all":
        default_duration = soundboard_generator.DEFAULT_ALL_DURATION
        usage = "%sb all [seconds|full]"
    else:
        default_duration = soundboard_generator.DEFAULT_SEQ_DURATION
        usage = "%sb seq [seconds|full]"

    if option is None:
        return soundboard_generator.parse_duration_key(default_duration), None
    if option.strip().lower() == "full":
        return "full", None

    try:
        duration_key = soundboard_generator.parse_duration_key(option)
    except ValueError as exc:
        if "at least" in str(exc):
            return None, str(exc)
        return None, f"Invalid option. Usage: `{usage}`"

    return duration_key, None


def _parse_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_user_target(target):
    mention_match = USER_MENTION_RE.match(target.strip())
    if mention_match:
        return None, mention_match.group(1), None

    username = target.strip().lstrip("@")
    if not username:
        return None, None, "Please provide a valid username. Usage: `%topsounds [username] [limit]`"
    return username, None, None


def _parse_top_sounds_args(arg1, arg2):
    if arg1 is None and arg2 is None:
        return None, None, DEFAULT_TOP_SOUNDS_LIMIT, None

    if arg2 is None:
        limit_value = _parse_int(arg1)
        if limit_value is not None:
            if limit_value < 1 or limit_value > MAX_TOP_SOUNDS_LIMIT:
                return (
                    None,
                    None,
                    None,
                    f"Limit must be between 1 and {MAX_TOP_SOUNDS_LIMIT}. Usage: `%topsounds [username] [limit]`",
                )
            return None, None, limit_value, None
        username, user_id, error = _parse_user_target(arg1)
        return username, user_id, DEFAULT_TOP_SOUNDS_LIMIT, error

    limit_value = _parse_int(arg2)
    target_arg = arg1
    if limit_value is None:
        arg1_int = _parse_int(arg1)
        if arg1_int is not None:
            limit_value = arg1_int
            target_arg = arg2
        else:
            return (
                None,
                None,
                None,
                f"Please provide a number between 1 and {MAX_TOP_SOUNDS_LIMIT} for the limit. Usage: `%topsounds [username] [limit]`",
            )

    if limit_value < 1 or limit_value > MAX_TOP_SOUNDS_LIMIT:
        return (
            None,
            None,
            None,
            f"Limit must be between 1 and {MAX_TOP_SOUNDS_LIMIT}. Usage: `%topsounds [username] [limit]`",
        )

    username, user_id, error = _parse_user_target(target_arg)
    return username, user_id, limit_value, error


def _resolve_target_label(ctx, username, user_id):
    if username is not None:
        return username
    if user_id is not None:
        message = getattr(ctx, "message", None)
        for mentioned in getattr(message, "mentions", ()) or ():
            if str(mentioned.id) == user_id:
                return mentioned.name
        return f"user {user_id}"
    return None


def register_soundboard_commands(bot, state):
    @bot.command(name="soundboard", aliases=["sb"], help="Play a sound from the soundboard. Usage: %sb <sound_name> | %sb all [seconds|full] | %sb seq [seconds|full]")
    async def soundboard(ctx, name: str = None, option: str = None):
        if name:
            name = name.lower()
        channel_name = ctx.channel.name if ctx.channel else "DM"
        guild_name = ctx.guild.name if ctx.guild else "DM"
        voice_channel_name = ctx.author.voice.channel.name if ctx.author.voice else "None"
        bot_logger.info(
            f"Command: %soundboard | User: {ctx.author.name} ({ctx.author.id}) | Guild: {guild_name} | "
            f"Channel: {channel_name} | Voice: {voice_channel_name} | Sound: '{name}' | Option: '{option}'"
        )

        if not name:
            ctx.command_succeeded = False
            bot_logger.info("Command %soundboard rejected: No sound name provided")
            await ctx.send("Please provide a sound name. Usage: `%sb <sound_name>`")
            return
        if not ctx.author.voice:
            ctx.command_succeeded = False
            bot_logger.info(f"Command %soundboard rejected: User {ctx.author.name} not in voice channel")
            await ctx.send("You are not connected to a voice channel.")
            return

        if name in ("all", "seq"):
            duration_key, error = _parse_special_duration(name, option)
            if error:
                ctx.command_succeeded = False
                await ctx.send(error)
                return

            real_sounds = soundboard_generator.get_real_sound_names()
            if not real_sounds:
                ctx.command_succeeded = False
                await ctx.send("No sounds available to generate from.")
                return

            filepath, status_msg = await soundboard_generator.get_or_generate(name, duration_key, ctx)
            if not filepath:
                ctx.command_succeeded = False
                if not status_msg:
                    await ctx.send(f"Failed to generate {name} sound.")
                return

            try:
                await _play_generated_sound(ctx, state, name, duration_key, filepath)
            except Exception as exc:
                ctx.command_succeeded = False
                bot_logger.error(f"Command %soundboard: Error playing '{name}' for {ctx.author.name}: {exc}")
                await ctx.send(f"An error occurred: {exc}")
            return

        try:
            available_sounds = soundboard_generator.get_real_sound_names()
        except Exception:
            ctx.command_succeeded = False
            bot_logger.warning("Command %soundboard: Soundboard directory not found")
            await ctx.send("Soundboard directory not found.")
            return

        if name not in available_sounds:
            ctx.command_succeeded = False
            bot_logger.info(f"Command %soundboard rejected: Invalid sound '{name}'")
            display_sounds = available_sounds + ["all", "seq"]
            await ctx.send(f"Invalid sound. Choose from: {_format_sound_choices(display_sounds)}")
            return

        filepath = settings.SOUNDBOARD_DIR / f"{name}.opus"
        try:
            if state.voice_client is None or not state.voice_client.is_connected():
                voice_channel = ctx.author.voice.channel
                bot_logger.info(f"Command %soundboard: Connecting to voice channel '{voice_channel.name}'")
                state.voice_client = await voice_channel.connect()

            bot_logger.info(f"Command %soundboard: Playing '{name}' ({filepath})")
            source = await discord.FFmpegOpusAudio.from_probe(str(filepath))
            state.voice_client.play(source)

            while state.voice_client.is_playing():
                await asyncio.sleep(1)

            bot_logger.info(f"Command %soundboard: Finished playing '{name}' for {ctx.author.name}")
        except Exception as exc:
            ctx.command_succeeded = False
            bot_logger.error(f"Command %soundboard: Error playing '{name}' for {ctx.author.name}: {exc}")
            await ctx.send(f"An error occurred: {exc}")

    @bot.command(name="addsound", aliases=["upload"], help="Upload a new sound to the soundboard. Usage: %addsound <name> [url] or %upload <name> [url]. Supports YouTube and SoundCloud.")
    async def upload_sound(ctx, name: str = None, url: str = None):
        if name:
            name = name.lower()
        channel_name = ctx.channel.name if ctx.channel else "DM"
        guild_name = ctx.guild.name if ctx.guild else "DM"

        has_attachment = len(ctx.message.attachments) > 0
        has_url = url is not None
        source_info = f"URL: {url}" if has_url else (
            f"Attachment: {ctx.message.attachments[0].filename}" if has_attachment else "None"
        )
        bot_logger.info(
            f"Command: %addsound | User: {ctx.author.name} ({ctx.author.id}) | Guild: {guild_name} | "
            f"Channel: {channel_name} | Name: '{name}' | Source: {source_info}"
        )

        if not name:
            ctx.command_succeeded = False
            bot_logger.info("Command %addsound rejected: No sound name provided")
            await ctx.send("Please provide a name for the sound. Usage: `%addsound <name> [url]`")
            return

        settings.SOUNDBOARD_DIR.mkdir(parents=True, exist_ok=True)
        output_path = settings.SOUNDBOARD_DIR / f"{name}.opus"
        if output_path.exists():
            ctx.command_succeeded = False
            bot_logger.info(f"Command %addsound rejected: Sound '{name}' already exists")
            await ctx.send(f"A sound with the name '{name}' already exists.")
            return

        if not has_attachment and not has_url:
            ctx.command_succeeded = False
            bot_logger.info("Command %addsound rejected: No source provided")
            await ctx.send("Please either attach an audio file or provide a URL with your command.")
            return

        if has_attachment and has_url:
            ctx.command_succeeded = False
            bot_logger.info("Command %addsound rejected: Both attachment and URL provided")
            await ctx.send("Please provide either an attachment or a URL, not both.")
            return

        temp_path = None
        filename = None

        try:
            if has_attachment:
                attachment = ctx.message.attachments[0]
                if attachment.size > settings.MAX_ATTACHMENT_SIZE_MB * 1024 * 1024:
                    ctx.command_succeeded = False
                    bot_logger.info(f"Command %addsound rejected: Attachment too large ({attachment.size} bytes)")
                    await ctx.send(f"File is too large. Please keep it under {settings.MAX_ATTACHMENT_SIZE_MB}MB.")
                    return

                filename = attachment.filename.lower()
                if not (filename.endswith(".mp3") or filename.endswith(".wav") or filename.endswith(".opus")):
                    ctx.command_succeeded = False
                    bot_logger.info(f"Command %addsound rejected: Invalid file type '{filename}'")
                    await ctx.send("Invalid file type. Please upload .mp3, .wav, or .opus files only.")
                    return

                with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(filename)[1]) as temp_file:
                    await attachment.save(temp_file.name)
                    temp_path = temp_file.name
            else:
                temp_path, filename = await download_sound_from_url(ctx, name, url, output_path)
                if temp_path is None and filename is None:
                    ctx.command_succeeded = False
                    return

            if filename.endswith(".opus"):
                shutil.move(temp_path, output_path)
            else:
                command = ["ffmpeg", "-i", temp_path, "-c:a", "libopus", str(output_path)]
                subprocess.run(command, check=True, capture_output=True)
                if temp_path:
                    os.unlink(temp_path)

            bot_logger.info(f"Command %addsound: Successfully added '{name}' to soundboard")
            await ctx.send(f"Sound '{name}' added to soundboard successfully!")
            bot_logger.info("Command %addsound: Triggering regeneration of cached special sounds")
            asyncio.ensure_future(soundboard_generator.regenerate_all_cached())
        except subprocess.CalledProcessError as exc:
            ctx.command_succeeded = False
            stderr = exc.stderr.decode() if exc.stderr else str(exc)
            bot_logger.error(f"Command %addsound: ffmpeg conversion error for '{name}': {stderr}")
            await ctx.send("Failed to convert the audio file to a compatible format.")
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)
        except Exception as exc:
            ctx.command_succeeded = False
            bot_logger.error(f"Command %addsound: Error processing '{name}': {exc}")
            await ctx.send("An error occurred while processing the file.")
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

    @bot.command(name="listsounds", aliases=["ls"], help="List all available sounds in the soundboard. Usage: %listsounds or %ls")
    async def list_sounds(ctx):
        channel_name = ctx.channel.name if ctx.channel else "DM"
        guild_name = ctx.guild.name if ctx.guild else "DM"
        bot_logger.info(
            f"Command: %listsounds | User: {ctx.author.name} ({ctx.author.id}) | "
            f"Guild: {guild_name} | Channel: {channel_name}"
        )

        try:
            available_sounds = soundboard_generator.get_real_sound_names()
        except Exception:
            ctx.command_succeeded = False
            bot_logger.warning("Command %listsounds: Soundboard directory not found")
            await ctx.send("Soundboard directory not found.")
            return

        if not available_sounds:
            bot_logger.info("Command %listsounds: No sounds available")
            await ctx.send("No sounds available in the soundboard.")
            return

        bot_logger.info(f"Command %listsounds: Returning {len(available_sounds)} sounds")
        await ctx.send(f"Available sounds: {', '.join(available_sounds)}\n*Special: all, seq*")

    @bot.command(
        name="topsounds",
        aliases=["leaderboard", "lb"],
        help="Show a leaderboard of the most played soundboard sounds in this server. Usage: %topsounds [username] [limit]",
    )
    async def top_sounds(ctx, arg1: str = None, arg2: str = None):
        channel_name = ctx.channel.name if ctx.channel else "DM"
        guild_name = ctx.guild.name if ctx.guild else "DM"
        bot_logger.info(
            f"Command: %topsounds | User: {ctx.author.name} ({ctx.author.id}) | "
            f"Guild: {guild_name} | Channel: {channel_name} | Args: '{arg1}', '{arg2}'"
        )

        if ctx.guild is None:
            ctx.command_succeeded = False
            bot_logger.info("Command %topsounds rejected: Command invoked outside a server")
            await ctx.send("This command can only be used in a server.")
            return

        username, user_id, parsed_limit, error = _parse_top_sounds_args(arg1, arg2)
        if error:
            ctx.command_succeeded = False
            bot_logger.info(f"Command %topsounds rejected: Invalid args '{arg1}', '{arg2}'")
            await ctx.send(error)
            return

        try:
            leaderboard = await get_top_sounds(
                str(ctx.guild.id),
                parsed_limit,
                username=username,
                user_id=user_id,
            )
        except Exception as exc:
            ctx.command_succeeded = False
            bot_logger.error(f"Command %topsounds: Error querying top sounds: {exc}")
            await ctx.send("An error occurred while loading the soundboard leaderboard.")
            return

        target_label = _resolve_target_label(ctx, username, user_id)
        if target_label:
            title = f"🏆 Top Soundboard Sounds for {target_label} 🏆"
            footer_text = f"Based on succeeded soundboard plays by {target_label} in {ctx.guild.name}."
        else:
            title = "🏆 Top Soundboard Sounds 🏆"
            footer_text = f"Based on succeeded soundboard plays in {ctx.guild.name}."

        if not leaderboard:
            bot_logger.info(
                f"Command %topsounds: No soundboard plays recorded yet for guild {ctx.guild.id}"
                + (f" (user='{target_label}')" if target_label else "")
            )
            if target_label:
                safe_target = discord.utils.escape_markdown(target_label)
                description = f"No soundboard plays have been recorded for **{safe_target}** in this server yet."
            else:
                description = "No soundboard plays have been recorded in this server yet."
        else:
            lines = []
            for rank, (sound_name, play_count) in enumerate(leaderboard, start=1):
                prefix = LEADERBOARD_MEDALS.get(rank, f"{rank}.")
                play_label = "play" if play_count == 1 else "plays"
                display_name = discord.utils.escape_markdown(sound_name)
                lines.append(f"{prefix} **{display_name}**: **{play_count}** {play_label}")
            description = "\n".join(lines)
            bot_logger.info(f"Command %topsounds: Returning {len(leaderboard)} sounds for guild {ctx.guild.id}")

        embed = discord.Embed(
            title=title,
            description=description,
            color=discord.Color.gold(),
        )
        embed.set_footer(text=footer_text)
        await ctx.send(embed=embed)

    @bot.command(name="deletesound", aliases=["rmsound"], help="Delete a sound from the soundboard (admin only). Usage: %deletesound <sound_name> or %rmsound <sound_name>")
    async def delete_sound(ctx, name: str):
        if name:
            name = name.lower()
        channel_name = ctx.channel.name if ctx.channel else "DM"
        guild_name = ctx.guild.name if ctx.guild else "DM"
        bot_logger.info(
            f"Command: %deletesound | User: {ctx.author.name} ({ctx.author.id}) | Guild: {guild_name} | "
            f"Channel: {channel_name} | Sound: '{name}'"
        )

        if not ctx.author.guild_permissions.administrator:
            ctx.command_succeeded = False
            bot_logger.warning(f"Command %deletesound rejected: User {ctx.author.name} lacks admin permissions")
            await ctx.send("You need administrator permissions to delete sounds.")
            return

        sound_path = settings.SOUNDBOARD_DIR / f"{name}.opus"
        if not sound_path.exists():
            ctx.command_succeeded = False
            bot_logger.info(f"Command %deletesound: Sound '{name}' not found")
            await ctx.send(f"Sound '{name}' not found.")
            return

        try:
            os.remove(sound_path)
            bot_logger.info(f"Command %deletesound: Sound '{name}' deleted by {ctx.author.name}")
            await ctx.send(f"Sound '{name}' deleted successfully.")
            bot_logger.info("Command %deletesound: Triggering regeneration of cached special sounds")
            asyncio.ensure_future(soundboard_generator.regenerate_all_cached())
        except Exception as exc:
            ctx.command_succeeded = False
            bot_logger.error(f"Command %deletesound: Error deleting '{name}': {exc}")
            await ctx.send(f"An error occurred while deleting the sound: {exc}")
