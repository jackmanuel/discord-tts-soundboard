# Command Reference

The bot uses `%` as its command prefix. Most playback commands require you to be connected to a voice channel.

## Soundboard

| Command | Description |
| --- | --- |
| `%sb <sound_name>` or `%soundboard <sound_name>` | Plays a saved sound. |
| `%sb all [seconds\|full]` | Plays a generated clip using all available sounds (supports tenths of a second down to `0.1`; rounded to nearest `0.1`s). |
| `%sb seq [seconds\|full]` | Plays a generated sequence of available sounds (supports tenths of a second down to `0.1`; rounded to nearest `0.1`s). |
| `%listsounds` or `%ls` | Lists saved sounds, plus the special `all` and `seq` modes. |
| `%topsounds [username] [limit]` (aliases: `%leaderboard`, `%lb`) | Shows a leaderboard of the most played soundboard sounds in the current server, optionally filtered to a username (default 10, max 25). |
| `%addsound <name> [url]` or `%upload <name> [url]` | Adds a sound from an attachment or URL. |
| `%deletesound <name>` or `%rmsound <name>` | Deletes a sound. Requires administrator permissions. |
| `%stop` or `%skip` | Stops the currently playing audio. |

### Upload Sources

`%addsound` accepts one source at a time:

- An attached `.mp3`, `.wav`, or `.opus` file.
- A direct HTTP or HTTPS audio URL.
- A supported media link, including YouTube, YouTube Music, SoundCloud, Vimeo, Twitch, TikTok, Twitter/X, and Instagram.

Uploaded sounds are converted to `.opus` and saved in `soundboard/`.

Current limits:

- Discord attachment uploads: 3 MB.
- Direct audio URLs: 5 MB.
- yt-dlp media links: 15 MB and under 10 minutes.

## Join And Leave Sounds

| Command | Description |
| --- | --- |
| `%setjoinsound <sound_name>` | Plays that sound when you join a voice channel. |
| `%setleavesound <sound_name>` | Plays that sound when you leave a voice channel. |
| `%unsetjoinsound` | Removes your join sound. |
| `%unsetleavesound` | Removes your leave sound. |
| `%mysounds` | Shows your current join and leave sounds. |

Join and leave sound settings are saved per user in `data/user_sounds.json`.

## TTS And LLM Commands

Audio playback commands in this section are disabled when the bot is started with `--no-tts`. `%llmstatus` remains available for diagnostics.

| Command | Description |
| --- | --- |
| `%say <text>` | Converts text to speech and plays it in your voice channel. |
| `%ask <text>` | Sends text to the configured LLM provider, then speaks the response. |
| `%llmstatus` | Shows the configured LLM provider, model, endpoint, and connection status. |
| `%replay` or `%repeat` | Replays the most recent TTS audio file. |

Kokoro powers local TTS. `%ask` also requires LLM provider settings in `.env`.

Set `LLM_PROVIDER="openrouter"` with `OPENROUTER_API_KEY` and `OPENROUTER_MODEL`, or set `LLM_PROVIDER="local"` with `LOCAL_LLM_URL` and `LOCAL_LLM_MODEL` for a local OpenAI-compatible chat completions server.
