#!/usr/bin/env python3
"""Generate a dark-themed horizontal bar timeline PNG of voice channel activity.

A "night" for a given date D covers D 12:00 PM through D+1 12:00 PM in the
selected timezone so afternoon/evening sessions that run past midnight (e.g.
until 5:00 AM) stay together on one chart.

Requires only the Python standard library and ffmpeg (built with librsvg).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_GUILD_ID = "474117897132703754"  # girl_talk
DEFAULT_TZ = "UTC-7"
DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "bot_logs.db"
DEFAULT_USER_MAP = Path(__file__).resolve().parent.parent / "data" / "user_map.json"

# Consistent Discord-dark palette matching existing charts in this repo.
USER_COLORS = {
    "giedi": "#5865f2",               # Jack — blurple
    "ryangoslingonlyfans": "#3ba55d", # Neil — emerald
    "itaintobeezy": "#28c4b0",        # Alden — teal
    "babybadboy": "#9b72e8",          # Andreas — soft purple
    "bobbybriggs": "#e0a23b",         # Juan — amber
    "shellyjohnson": "#de5d70",       # Juan 2 — coral
}
FALLBACK_COLORS = [
    "#4ea1ff",
    "#f07f52",
    "#c972d8",
    "#7ec850",
    "#e8c547",
    "#57c7d4",
]

BG_COLOR = "#1a1b1e"
PANEL_COLOR = "#23252b"
PANEL_BORDER = "#32353d"
GRID_MAJOR = "#31343d"
GRID_MINOR = "#2a2d35"
ROW_BASELINE = "#3c404a"
TEXT_PRIMARY = "#f2f3f5"
TEXT_SECONDARY = "#a6acb8"
TEXT_MUTED = "#767c89"
MIDNIGHT_COLOR = "#e8b44c"

_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


@dataclass
class Session:
    user_id: str
    username: str
    channel_id: str
    channel_name: str
    start: datetime  # timezone-aware in target tz
    end: datetime    # timezone-aware in target tz
    reconciled: bool = False
    still_open: bool = False


def parse_tz(spec: str) -> tuple[tzinfo, str]:
    """Parse a fixed offset like 'UTC-7', '-07:00', '-7', or an IANA zone."""
    s = spec.strip()
    if s.upper() in ("UTC", "Z", "GMT"):
        return timezone.utc, "UTC"

    m = _OFFSET_RE.match(s)
    if m:
        sign = -1 if m.group(1) == "-" else 1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        if hours > 14 or minutes >= 60:
            raise argparse.ArgumentTypeError(f"Invalid timezone offset: {spec!r}")
        tz = timezone(timedelta(hours=sign * hours, minutes=sign * minutes))
        if minutes:
            label = f"UTC{m.group(1)}{hours}:{minutes:02d}"
        else:
            label = f"UTC{m.group(1)}{hours}"
        return tz, label

    try:
        return ZoneInfo(s), s
    except ZoneInfoNotFoundError as exc:
        raise argparse.ArgumentTypeError(
            f"Unknown timezone {spec!r}. Use e.g. 'UTC-7', '-05:00', or 'America/Denver'."
        ) from exc


def parse_date(spec: str) -> date:
    try:
        return date.fromisoformat(spec.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid date {spec!r}. Use YYYY-MM-DD (e.g. 2026-12-19)."
        ) from exc


def parse_iso_utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def load_user_map(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def format_duration(seconds: float) -> str:
    total_sec = max(0, int(round(seconds)))
    hours, rem = divmod(total_sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m"
    if minutes > 0:
        return f"{minutes}m"
    return f"{secs}s"


def format_hour_tick(dt: datetime) -> str:
    h = dt.hour
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12} {suffix}"


def format_clock(dt: datetime) -> str:
    h = dt.hour
    suffix = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{dt.minute:02d} {suffix}"


def format_short_date(d: date) -> str:
    return f"{d.strftime('%b')} {d.day}"


def load_night_data(
    db_path: Path,
    guild_id: str,
    night_date: date,
    tz: tzinfo,
    channel_filter: str | None = None,
) -> tuple[list[Session], int, str]:
    """Return (sessions overlapping [D 12:00, D+1 12:00), event_count, guild_name)."""
    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")

    window_start = datetime.combine(night_date, time(12, 0), tzinfo=tz)
    window_end = window_start + timedelta(hours=24)
    window_start_utc = window_start.astimezone(timezone.utc)
    window_end_utc = window_end.astimezone(timezone.utc)
    now_local = datetime.now(tz)

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            """
            SELECT id, timestamp, user_id, username, guild_name,
                   voice_channel_id, voice_channel_name, event_type, reconciled
            FROM voice_events
            WHERE guild_id = ?
            ORDER BY timestamp ASC, id ASC
            """,
            (guild_id,),
        ).fetchall()
    finally:
        conn.close()

    guild_name = guild_id
    open_sessions: dict[tuple[str, str], tuple[datetime, str, str]] = {}
    all_sessions: list[Session] = []
    event_count = 0

    for _rid, ts_raw, uid, uname, gname, cid, cname, etype, reconciled in rows:
        if gname:
            guild_name = gname
        if channel_filter and cname != channel_filter and cid != channel_filter:
            continue

        dt_utc = parse_iso_utc(ts_raw)
        if dt_utc > window_end_utc:
            break

        dt_local = dt_utc.astimezone(tz)
        if window_start <= dt_local < window_end:
            event_count += 1

        key = (uid, cid)
        if etype == "join":
            if key not in open_sessions:
                open_sessions[key] = (dt_local, uname, cname)
        elif etype == "leave":
            if key in open_sessions:
                start_local, start_uname, start_cname = open_sessions.pop(key)
                all_sessions.append(
                    Session(
                        user_id=uid,
                        username=uname or start_uname,
                        channel_id=cid,
                        channel_name=cname or start_cname,
                        start=start_local,
                        end=dt_local,
                        reconciled=bool(reconciled),
                    )
                )

    # Close any sessions still open at window end (cap at min(now, window_end)).
    cap_end = min(now_local, window_end)
    for (uid, cid), (start_local, uname, cname) in open_sessions.items():
        if start_local < window_end and cap_end > start_local:
            all_sessions.append(
                Session(
                    user_id=uid,
                    username=uname,
                    channel_id=cid,
                    channel_name=cname,
                    start=start_local,
                    end=cap_end,
                    still_open=True,
                )
            )

    # Clip sessions to the night window [D 12:00, D+1 12:00).
    night_sessions: list[Session] = []
    for s in all_sessions:
        clipped_start = max(s.start, window_start)
        clipped_end = min(s.end, window_end)
        if clipped_end > clipped_start:
            night_sessions.append(
                Session(
                    user_id=s.user_id,
                    username=s.username,
                    channel_id=s.channel_id,
                    channel_name=s.channel_name,
                    start=clipped_start,
                    end=clipped_end,
                    reconciled=s.reconciled,
                    still_open=s.still_open,
                )
            )

    return night_sessions, event_count, guild_name


def list_recent_nights(db_path: Path, guild_id: str, tz: tzinfo, limit: int = 8) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT timestamp FROM voice_events WHERE guild_id = ? ORDER BY timestamp ASC",
            (guild_id,),
        ).fetchall()
    finally:
        conn.close()

    counts: dict[date, int] = defaultdict(int)
    for (ts_raw,) in rows:
        dt_local = parse_iso_utc(ts_raw).astimezone(tz)
        night = (dt_local - timedelta(hours=12)).date()
        counts[night] += 1

    recent = sorted(counts.keys(), reverse=True)[:limit]
    return [f"{d.isoformat()} ({counts[d]} events)" for d in recent]


def compute_peak_concurrency(sessions: list[Session]) -> tuple[int, datetime | None, datetime | None]:
    """Sweep-line peak number of distinct users in voice simultaneously."""
    events: list[tuple[datetime, int, str]] = []
    for s in sessions:
        events.append((s.start, 1, s.user_id))
        events.append((s.end, -1, s.user_id))
    # Process leaves before joins at identical timestamps.
    events.sort(key=lambda e: (e[0], e[1]))

    active: dict[str, int] = defaultdict(int)
    peak = 0
    peak_start: datetime | None = None
    peak_end: datetime | None = None
    cur_peak_start: datetime | None = None

    for ts, delta, uid in events:
        prev_count = len(active)
        if delta > 0:
            active[uid] += 1
        else:
            active[uid] -= 1
            if active[uid] <= 0:
                del active[uid]
        new_count = len(active)

        if prev_count == peak and new_count < peak and cur_peak_start is not None:
            if peak_end is None or (ts - cur_peak_start) > (peak_end - peak_start):
                peak_start, peak_end = cur_peak_start, ts
            cur_peak_start = None

        if new_count > peak:
            peak = new_count
            peak_start = peak_end = None
            cur_peak_start = ts
        elif new_count == peak and cur_peak_start is None and peak > 0:
            cur_peak_start = ts

    return peak, peak_start, peak_end


def resolve_axis_window(
    night_date: date,
    tz: tzinfo,
    sessions: list[Session],
    start_hour: int | None,
    end_hour: int | None,
) -> tuple[datetime, datetime]:
    """Compute displayed x-axis [axis_start, axis_end]."""
    bucket_start = datetime.combine(night_date, time(12, 0), tzinfo=tz)
    bucket_end = bucket_start + timedelta(hours=24)

    def offset_from_noon(hour: int) -> datetime:
        # 12..23 -> same day; 0..11 -> next day; 24..35 -> next day (hour - 24).
        if hour >= 24:
            return datetime.combine(night_date + timedelta(days=1), time(0, 0), tzinfo=tz) + timedelta(hours=hour - 24)
        if hour >= 12:
            return datetime.combine(night_date, time(hour, 0), tzinfo=tz)
        return datetime.combine(night_date + timedelta(days=1), time(hour, 0), tzinfo=tz)

    if start_hour is not None and end_hour is not None:
        a_start = offset_from_noon(start_hour)
        a_end = offset_from_noon(end_hour)
        if a_end <= a_start:
            a_end += timedelta(hours=24)
        return a_start, a_end

    earliest = min(s.start for s in sessions)
    latest = max(s.end for s in sessions)

    if start_hour is not None:
        a_start = offset_from_noon(start_hour)
    else:
        padded = earliest - timedelta(minutes=25)
        a_start = padded.replace(minute=0, second=0, microsecond=0)
        if a_start < bucket_start:
            a_start = bucket_start

    if end_hour is not None:
        a_end = offset_from_noon(end_hour)
        if a_end <= a_start:
            a_end += timedelta(hours=24)
    else:
        padded = latest + timedelta(minutes=25)
        a_end = padded.replace(minute=0, second=0, microsecond=0)
        if padded > a_end:
            a_end += timedelta(hours=1)
        if a_end > bucket_end:
            a_end = bucket_end

    # Ensure at least a 2-hour wide timeline so very short visits look balanced.
    if (a_end - a_start) < timedelta(hours=2):
        a_end = min(bucket_end, a_start + timedelta(hours=2))
        if (a_end - a_start) < timedelta(hours=2):
            a_start = max(bucket_start, a_end - timedelta(hours=2))

    return a_start, a_end


def build_svg(
    sessions: list[Session],
    user_map: dict[str, str],
    night_date: date,
    axis_start: datetime,
    axis_end: datetime,
    tz_label: str,
    guild_name: str,
    event_count: int,
    db_label: str,
    raw_names: bool = False,
) -> str:
    # Group sessions by user_id, ordered by first join time (top = earliest).
    by_user: dict[str, list[Session]] = defaultdict(list)
    for s in sessions:
        by_user[s.user_id].append(s)

    user_rows = sorted(
        by_user.items(),
        key=lambda item: (min(s.start for s in item[1]), item[1][0].username.lower()),
    )

    channels = sorted({s.channel_name for s in sessions})
    channel_label = ", ".join(f"#{c}" for c in channels) if channels else "voice"
    has_reconciled = any(s.reconciled for s in sessions)
    has_open = any(s.still_open for s in sessions)

    # Color assignment: known users first, deterministic fallback for others.
    color_by_user: dict[str, str] = {}
    fallback_idx = 0
    for uid, u_sessions in user_rows:
        uname = u_sessions[0].username
        if uname in USER_COLORS:
            color_by_user[uid] = USER_COLORS[uname]
        else:
            color_by_user[uid] = FALLBACK_COLORS[fallback_idx % len(FALLBACK_COLORS)]
            fallback_idx += 1

    # Layout geometry (logical SVG units; scaled up on rasterization).
    canvas_w = 1280
    pad_left = 186
    pad_right = 180
    panel_x = pad_left
    panel_w = canvas_w - pad_left - pad_right
    header_h = 110
    row_h = 68
    bar_h = 34
    panel_pad_y = 18
    n_rows = len(user_rows)
    panel_h = panel_pad_y * 2 + max(1, n_rows) * row_h
    panel_y = header_h
    axis_bottom_h = 74
    footer_h = 44
    canvas_h = panel_y + panel_h + axis_bottom_h + footer_h

    total_seconds = (axis_end - axis_start).total_seconds()

    def x_for(dt: datetime) -> float:
        frac = (dt - axis_start).total_seconds() / total_seconds
        return panel_x + frac * panel_w

    esc = html.escape
    next_date = night_date + timedelta(days=1)
    title_text = (
        f"Voice Channel Timeline: Night of {night_date.strftime('%b')} "
        f"{night_date.day}–{next_date.day}, {night_date.year}"
    )
    if night_date.month != next_date.month:
        title_text = (
            f"Voice Channel Timeline: Night of {format_short_date(night_date)}"
            f"–{format_short_date(next_date)}, {next_date.year}"
        )

    subtitle_window = (
        f"{format_short_date(axis_start.date())} {format_clock(axis_start)} – "
        f"{format_short_date(axis_end.date())} {format_clock(axis_end)}"
    )
    subtitle_text = (
        f"Channel: {channel_label}  •  Guild: {guild_name}  •  "
        f"Times in {tz_label}  •  Window: {subtitle_window}"
    )

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{canvas_w * 2}" height="{canvas_h * 2}" '
        f'viewBox="0 0 {canvas_w} {canvas_h}">',
        f'<rect width="{canvas_w}" height="{canvas_h}" fill="{BG_COLOR}"/>',
        # Header
        f'<text x="48" y="54" fill="{TEXT_PRIMARY}" font-family="DejaVu Sans" '
        f'font-size="28" font-weight="bold">{esc(title_text)}</text>',
        f'<text x="48" y="84" fill="{TEXT_SECONDARY}" font-family="DejaVu Sans" '
        f'font-size="14">{esc(subtitle_text)}</text>',
        # Plot panel
        f'<rect x="{panel_x}" y="{panel_y}" width="{panel_w}" height="{panel_h}" '
        f'rx="12" fill="{PANEL_COLOR}" stroke="{PANEL_BORDER}" stroke-width="1"/>',
    ]

    # Clip path for bars inside rounded panel
    parts.append(
        f'<defs><clipPath id="panelClip">'
        f'<rect x="{panel_x}" y="{panel_y}" width="{panel_w}" height="{panel_h}" rx="12"/>'
        f'</clipPath></defs>'
    )

    # Vertical gridlines & x-axis ticks
    total_hours = int(round(total_seconds / 3600))
    tick_step_h = 1 if total_hours <= 14 else 2

    # Half-hour minor gridlines (only when hourly ticks are spaced cleanly)
    if total_hours <= 12:
        t = axis_start + timedelta(minutes=30)
        while t < axis_end:
            gx = x_for(t)
            parts.append(
                f'<line x1="{gx:.2f}" y1="{panel_y + 1}" x2="{gx:.2f}" y2="{panel_y + panel_h - 1}" '
                f'stroke="{GRID_MINOR}" stroke-width="1" stroke-dasharray="3,4"/>'
            )
            t += timedelta(hours=1)

    t = axis_start
    tick_idx = 0
    while t <= axis_end:
        gx = x_for(t)
        is_midnight = (t.hour == 0 and t.minute == 0)
        is_interior = (axis_start < t < axis_end)
        show_label = (tick_idx % tick_step_h == 0) or is_midnight or (t == axis_end)

        if is_interior:
            if is_midnight:
                parts.append(
                    f'<line x1="{gx:.2f}" y1="{panel_y}" x2="{gx:.2f}" y2="{panel_y + panel_h}" '
                    f'stroke="{MIDNIGHT_COLOR}" stroke-width="1.5" stroke-dasharray="6,5" opacity="0.85"/>'
                )
            else:
                parts.append(
                    f'<line x1="{gx:.2f}" y1="{panel_y + 1}" x2="{gx:.2f}" y2="{panel_y + panel_h - 1}" '
                    f'stroke="{GRID_MAJOR}" stroke-width="1"/>'
                )

        if show_label:
            label_y = panel_y + panel_h + 24
            color = MIDNIGHT_COLOR if is_midnight else TEXT_SECONDARY
            weight = "bold" if is_midnight else "normal"
            anchor = "middle"
            if t == axis_start:
                anchor = "start"
            elif t == axis_end:
                anchor = "end"
            parts.append(
                f'<text x="{gx:.2f}" y="{label_y}" fill="{color}" '
                f'font-family="DejaVu Sans" font-size="13" font-weight="{weight}" '
                f'text-anchor="{anchor}">{esc(format_hour_tick(t))}</text>'
            )
            if t == axis_start or is_midnight:
                date_color = MIDNIGHT_COLOR if is_midnight else TEXT_MUTED
                parts.append(
                    f'<text x="{gx:.2f}" y="{label_y + 17}" fill="{date_color}" '
                    f'font-family="DejaVu Sans" font-size="11" '
                    f'text-anchor="{anchor}">{esc(format_short_date(t.date()))}</text>'
                )

        t += timedelta(hours=1)
        tick_idx += 1

    # X-axis title
    axis_title_y = panel_y + panel_h + 64
    parts.append(
        f'<text x="{panel_x + panel_w / 2:.2f}" y="{axis_title_y}" fill="{TEXT_MUTED}" '
        f'font-family="DejaVu Sans" font-size="13" text-anchor="middle">'
        f'Time ({esc(tz_label)})</text>'
    )

    # Row baselines & bars
    parts.append('<g clip-path="url(#panelClip)">')
    for idx, (uid, u_sessions) in enumerate(user_rows):
        cy = panel_y + panel_pad_y + idx * row_h + row_h / 2
        bar_y = cy - bar_h / 2
        color = color_by_user[uid]

        # Subtle horizontal baseline
        parts.append(
            f'<line x1="{panel_x}" y1="{cy:.2f}" x2="{panel_x + panel_w}" y2="{cy:.2f}" '
            f'stroke="{ROW_BASELINE}" stroke-width="1"/>'
        )

        # Draw each session bar
        for s in sorted(u_sessions, key=lambda x: x.start):
            bs = max(s.start, axis_start)
            be = min(s.end, axis_end)
            if be <= bs:
                continue
            bx = x_for(bs)
            bx_end = x_for(be)
            bw = max(3.0, bx_end - bx)
            rx = min(6.0, bw / 2.0)

            stroke_attr = f'stroke="{PANEL_COLOR}" stroke-width="1.25"'
            if s.reconciled or s.still_open:
                stroke_attr = f'stroke="{TEXT_PRIMARY}" stroke-width="1.25" stroke-dasharray="4,3"'

            parts.append(
                f'<rect x="{bx:.2f}" y="{bar_y:.2f}" width="{bw:.2f}" height="{bar_h}" '
                f'rx="{rx:.2f}" fill="{color}" {stroke_attr}/>'
            )
    parts.append('</g>')

    # Left labels & right duration/span labels
    for idx, (uid, u_sessions) in enumerate(user_rows):
        cy = panel_y + panel_pad_y + idx * row_h + row_h / 2
        uname = u_sessions[0].username
        mapped = None if raw_names else user_map.get(uid) or user_map.get(uname)
        display_name = mapped or uname

        # Left label
        label_x = panel_x - 18
        if mapped:
            parts.append(
                f'<text x="{label_x}" y="{cy - 2:.2f}" fill="{TEXT_PRIMARY}" '
                f'font-family="DejaVu Sans" font-size="16" font-weight="bold" '
                f'text-anchor="end">{esc(display_name)}</text>'
            )
            parts.append(
                f'<text x="{label_x}" y="{cy + 16:.2f}" fill="{TEXT_MUTED}" '
                f'font-family="DejaVu Sans" font-size="12" '
                f'text-anchor="end">@{esc(uname)}</text>'
            )
        else:
            parts.append(
                f'<text x="{label_x}" y="{cy + 5:.2f}" fill="{TEXT_PRIMARY}" '
                f'font-family="DejaVu Sans" font-size="16" font-weight="bold" '
                f'text-anchor="end">{esc(display_name)}</text>'
            )

        # Right summary: total duration + first join – last leave
        total_user_sec = sum((s.end - s.start).total_seconds() for s in u_sessions)
        first_join = min(s.start for s in u_sessions)
        last_leave = max(s.end for s in u_sessions)
        span_text = f"{format_clock(first_join)} – {format_clock(last_leave)}"
        if any(s.still_open for s in u_sessions):
            span_text += " (open)"

        right_x = panel_x + panel_w + 18
        parts.append(
            f'<text x="{right_x}" y="{cy - 2:.2f}" fill="{TEXT_PRIMARY}" '
            f'font-family="DejaVu Sans" font-size="15" font-weight="bold" '
            f'text-anchor="start">{esc(format_duration(total_user_sec))}</text>'
        )
        parts.append(
            f'<text x="{right_x}" y="{cy + 16:.2f}" fill="{TEXT_MUTED}" '
            f'font-family="DejaVu Sans" font-size="11.5" '
            f'text-anchor="start">{esc(span_text)}</text>'
        )

    # Footer summary
    peak_n, peak_s, peak_e = compute_peak_concurrency(sessions)
    footer_parts = [
        f"Source: {db_label}",
        f"{event_count} voice events ({guild_name})",
        f"{n_rows} users",
    ]
    if peak_n > 0:
        peak_str = f"Peak: {peak_n} {'user' if peak_n == 1 else 'users'}"
        if peak_s and peak_e and peak_n > 1:
            peak_str += f" ({format_clock(peak_s)} – {format_clock(peak_e)})"
        footer_parts.append(peak_str)
    if has_reconciled:
        footer_parts.append("Dashed bar = reconciled leave")
    if has_open:
        footer_parts.append("Dashed bar = still in voice")

    footer_y = canvas_h - 18
    parts.append(
        f'<text x="48" y="{footer_y}" fill="{TEXT_MUTED}" '
        f'font-family="DejaVu Sans" font-size="12">{esc("  •  ".join(footer_parts))}</text>'
    )

    parts.append("</svg>")
    return "\n".join(parts)


def render_svg_to_png(svg_content: str, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmpdir:
        svg_path = Path(tmpdir) / "timeline.svg"
        svg_path.write_text(svg_content, encoding="utf-8")
        result = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(svg_path), str(output_path)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"ffmpeg failed to render PNG (exit {result.returncode}): {result.stderr.strip()}"
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate a horizontal bar timeline PNG of Discord voice channel sessions for a night.",
        epilog=(
            "Examples:\n"
            "  python3 scripts/voice_timeline.py --date 2026-12-19\n"
            "  python3 scripts/voice_timeline.py --date 2026-12-10 --start-hour 17 --end-hour 1\n"
            "  python3 scripts/voice_timeline.py --date 2026-12-11 --tz America/Denver -o dec11.png\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--date",
        type=parse_date,
        default=None,
        help="Night starting date in YYYY-MM-DD (covers D 12:00 PM to D+1 12:00 PM). Defaults to yesterday.",
    )
    parser.add_argument(
        "--tz",
        default=DEFAULT_TZ,
        help="Timezone offset or IANA name (default: %(default)s). Examples: UTC-7, -08:00, America/Denver.",
    )
    parser.add_argument(
        "--start-hour",
        type=int,
        default=None,
        help="Override x-axis start hour (0-23, e.g. 17 for 5 PM). Auto-fits to activity if omitted.",
    )
    parser.add_argument(
        "--end-hour",
        type=int,
        default=None,
        help="Override x-axis end hour (e.g. 5 for 5 AM next day, or 29). Auto-fits to activity if omitted.",
    )
    parser.add_argument(
        "-o", "--output",
        type=Path,
        default=None,
        help="Output PNG path (default: voice_timeline_YYYY-MM-DD.png).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB,
        help="Path to SQLite bot logs database (default: %(default)s).",
    )
    parser.add_argument(
        "--user-map",
        type=Path,
        default=DEFAULT_USER_MAP,
        help="Path to user_map.json for display names (default: %(default)s).",
    )
    parser.add_argument(
        "--guild-id",
        default=DEFAULT_GUILD_ID,
        help="Discord guild ID to filter (default: %(default)s, girl_talk).",
    )
    parser.add_argument(
        "--channel",
        default=None,
        help="Optional voice channel name or ID filter.",
    )
    parser.add_argument(
        "--raw-names",
        action="store_true",
        help="Show Discord usernames only instead of mapped display names.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    tz, tz_label = parse_tz(args.tz)
    night_date = args.date if args.date is not None else (datetime.now(tz) - timedelta(days=1)).date()
    output_path = args.output if args.output is not None else Path(f"voice_timeline_{night_date.isoformat()}.png")

    sessions, event_count, guild_name = load_night_data(
        db_path=args.db,
        guild_id=args.guild_id,
        night_date=night_date,
        tz=tz,
        channel_filter=args.channel,
    )

    if not sessions:
        recent = list_recent_nights(args.db, args.guild_id, tz)
        print(
            f"No voice sessions found for night of {night_date.isoformat()} "
            f"({tz_label}, guild {guild_name}).",
            file=sys.stderr,
        )
        if recent:
            print("Recent nights with activity:", file=sys.stderr)
            for item in recent:
                print(f"  - {item}", file=sys.stderr)
        return 1

    axis_start, axis_end = resolve_axis_window(
        night_date=night_date,
        tz=tz,
        sessions=sessions,
        start_hour=args.start_hour,
        end_hour=args.end_hour,
    )

    user_map = load_user_map(args.user_map)
    repo_root = Path(__file__).resolve().parent.parent
    try:
        db_label = str(args.db.resolve().relative_to(repo_root))
    except ValueError:
        db_label = str(args.db)

    svg = build_svg(
        sessions=sessions,
        user_map=user_map,
        night_date=night_date,
        axis_start=axis_start,
        axis_end=axis_end,
        tz_label=tz_label,
        guild_name=guild_name,
        event_count=event_count,
        db_label=db_label,
        raw_names=args.raw_names,
    )
    render_svg_to_png(svg, output_path)
    print(f"Wrote {output_path} ({len(sessions)} sessions, {len({s.user_id for s in sessions})} users)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
