"""Discord presence tracker.

Logs how long tracked users spend online / idle / dnd / offline, sends a
message every time their status changes, and shows totals via slash commands.

All private settings (token, user IDs, channel) come from environment
variables / a local `.env` file that is git-ignored.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
import os
import re
import sys
import time
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

from ai import Assistant
from storage import Store

load_dotenv()
log = logging.getLogger("presence")


# --------------------------------------------------------------------------- config

def _ids(name: str) -> set[int]:
    raw = os.getenv(name, "")
    try:
        return {int(x) for x in raw.replace(" ", "").split(",") if x}
    except ValueError:
        sys.exit(f"{name} must be a comma-separated list of numeric Discord IDs")


def _int(name: str) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return 0
    if not raw.isdigit():
        sys.exit(f"{name} must be a number")
    return int(raw)


TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
TRACKED = _ids("TRACKED_USER_IDS")
# Accounts that receive alerts and can use commands. Never falls back to the
# tracked accounts: a tracked account must never receive its own report.
OWNERS = _ids("OWNER_IDS")
GUILD_ID = _int("GUILD_ID")
NOTIFY_CHANNEL_ID = _int("NOTIFY_CHANNEL_ID")
PING_ON_ONLINE = os.getenv("PING_ON_ONLINE", "true").strip().lower() not in ("0", "false", "no", "off")
TZ = ZoneInfo(os.getenv("TIMEZONE", "UTC").strip() or "UTC")


def _report_time(raw: str) -> dt.time | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        h, m = (int(p) for p in raw.split(":"))
        return dt.time(h, m)  # wall-clock time in TZ
    except ValueError:
        sys.exit("SUMMARY_TIME must look like HH:MM (24h), or be empty to turn the summary off")


SUMMARY_AT = _report_time(os.getenv("SUMMARY_TIME", "23:59"))
SUMMARY_KEY = "summary_last_sent"  # meta key: date of the last summary posted
AI_KEY = "ai_assistant"  # meta key: "on" when owners have turned the AI assistant on
DB_PATH = os.getenv("DB_PATH", "presence.db").strip() or "presence.db"
# How often the bot saves a timestamp to the database. Lower = less time lost
# if it crashes; higher = fewer wake-ups (better battery on a phone).
HEARTBEAT_SECONDS = max(15, _int("HEARTBEAT_SECONDS") or 60)

STATUS_ORDER = ["online", "idle", "dnd", "offline"]
STATUS_LABEL = {"online": "🟢 Online", "idle": "🌙 Idle", "dnd": "⛔ Do not disturb", "offline": "⚫ Offline"}


def mask(user_id: int) -> str:
    """Short form for console logs so full IDs don't end up in shared logs."""
    return f"...{str(user_id)[-4:]}"


# --------------------------------------------------------------------------- helpers

def devices_of(member: discord.Member) -> str:
    parts = (
        ("desktop", member.desktop_status),
        ("mobile", member.mobile_status),
        ("web", member.web_status),
    )
    return ",".join(name for name, s in parts if s is not discord.Status.offline)


def normalize(status: discord.Status) -> str:
    s = str(status)
    return "offline" if s == "invisible" else s


def window(period: str) -> tuple[float, float, str]:
    now = dt.datetime.now(TZ)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "yesterday":
        return (midnight - dt.timedelta(days=1)).timestamp(), midnight.timestamp(), "Yesterday"
    if period == "week":
        return (now - dt.timedelta(days=7)).timestamp(), now.timestamp(), "Last 7 days"
    if period == "month":
        return (now - dt.timedelta(days=30)).timestamp(), now.timestamp(), "Last 30 days"
    return midnight.timestamp(), now.timestamp(), "Today"


def summary_moment(day: dt.date, at: dt.time) -> dt.datetime:
    return dt.datetime.combine(day, at, tzinfo=TZ)


def due_summary_day(now: dt.datetime, at: dt.time, last_sent: dt.date | None) -> dt.date | None:
    """The day whose summary should be posted now, or None.

    Only the most recent missed day is returned, so a bot that was down for a
    while posts one catch-up summary rather than a burst of old ones.
    """
    day = now.date()
    if now < summary_moment(day, at):
        day -= dt.timedelta(days=1)
    if last_sent is not None and day <= last_sent:
        return None
    return day


def fmt(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    m = int(seconds // 60)
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def bar(fraction: float, width: int = 14) -> str:
    filled = round(fraction * width)
    return "█" * filled + "░" * (width - filled)


def dur(seconds: float, exact: bool) -> str:
    """Duration, marked 'at least' if tracking started partway through."""
    return fmt(seconds) if exact else f"at least {fmt(seconds)}"


def on_devices(devices: str) -> str:
    return f" on {devices.replace(',', ', ')}" if devices else ""


def came_online_message(name: str, status: str, devices: str, offline_secs: float, exact: bool, at: float) -> str:
    return (
        f"{STATUS_LABEL[status]} · **{name}** came online{on_devices(devices)}\n"
        f"-# was offline for {dur(offline_secs, exact)} · <t:{int(at)}:T>"
    )


def change_message(name: str, old: str, new: str, devices: str, old_secs: float, exact: bool, at: float) -> str:
    return (
        f"{STATUS_LABEL[new]} · **{name}**{on_devices(devices)}\n"
        f"-# was {STATUS_LABEL[old]} for {dur(old_secs, exact)} · <t:{int(at)}:T>"
    )


def went_offline_message(name: str, totals: dict[str, float], session_secs: float, exact: bool, since: float) -> str:
    parts = [f"{STATUS_LABEL[s].split(' ')[0]} {fmt(totals[s])}" for s in ("online", "idle", "dnd") if totals.get(s)]
    return (
        f"⚫ **{name}** went offline · was on for **{dur(session_secs, exact)}**\n"
        f"-# {' · '.join(parts) or 'no time recorded'} · came on <t:{int(since)}:t>"
    )


# --------------------------------------------------------------------------- bot

class Tracker(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.presences = True  # privileged: enable in the Developer Portal
        intents.members = True    # privileged: enable in the Developer Portal
        intents.message_content = True  # privileged: needed by /export and the AI assistant
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.store = Store(DB_PATH)
        # Used for alerts. `exact` is False when the bot started mid-way, so the
        # real start time is unknown and durations are shown as "at least".
        self.since: dict[int, tuple[str, float, bool]] = {}         # user -> (status, started, exact)
        self.online_since: dict[int, tuple[float, bool]] = {}       # user -> (came online, exact)
        self.sending_summary = False
        self.assistant = Assistant()

    async def setup_hook(self) -> None:
        self.store.close_stale()
        if GUILD_ID:
            guild = discord.Object(GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        if SUMMARY_AT and self.store.get_meta(SUMMARY_KEY) is None:
            # First run: don't post a summary for a day we never tracked.
            first = due_summary_day(dt.datetime.now(TZ), SUMMARY_AT, None)
            self.store.set_meta(SUMMARY_KEY, first.isoformat())
        self.heartbeat.change_interval(seconds=HEARTBEAT_SECONDS)
        self.heartbeat.start()

    async def on_message(self, message: discord.Message) -> None:
        """@mention the bot to talk to the AI assistant (when an owner has turned it on)."""
        if message.author.bot or message.guild is None or self.user not in message.mentions:
            return
        if self.store.get_meta(AI_KEY) != "on":
            await message.reply("The AI assistant is turned off right now.", mention_author=False)
            return
        prompt = re.sub(rf"<@!?{self.user.id}>", "", message.content).strip()

        async def send(*args, **kwargs):
            kwargs.setdefault("mention_author", False)
            kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
            return await message.reply(*args, **kwargs)

        await self.assistant.handle(message.author, message.channel, prompt, send)

    async def on_ready(self) -> None:
        log.info("Logged in as %s, tracking %d user(s)", self.user, len(TRACKED))
        self.snapshot()
        await self.maybe_send_summary()

    def find_member(self, user_id: int) -> discord.Member | None:
        for guild in self.guilds:
            member = guild.get_member(user_id)
            if member:
                return member
        return None

    def snapshot(self) -> None:
        """Record everyone's current state (on start and after reconnects)."""
        now = time.time()
        for uid in TRACKED:
            member = self.find_member(uid)
            if member is None:
                log.warning("Tracked user %s isn't in any server the bot is in", mask(uid))
                continue
            self.seed(uid, normalize(member.status), devices_of(member), now)

    def seed(self, uid: int, status: str, devices: str, now: float) -> None:
        """Start tracking state without sending alerts (start time unknown)."""
        self.store.record(uid, status, devices, now)
        if self.since.get(uid, ("",))[0] != status:
            self.since[uid] = (status, now, False)
        if status == "offline":
            self.online_since.pop(uid, None)
        elif uid not in self.online_since:
            self.online_since[uid] = (now, False)

    async def on_presence_update(self, before: discord.Member, after: discord.Member) -> None:
        uid = after.id
        if uid not in TRACKED:
            return
        now = time.time()
        status, devices = normalize(after.status), devices_of(after)

        prev = self.since.get(uid)
        if prev is None:
            self.seed(uid, status, devices, now)
            return
        self.store.record(uid, status, devices, now)
        old, old_start, exact = prev
        if old == status:
            return  # only a device change, or a duplicate from another server
        self.since[uid] = (status, now, True)
        log.info("%s %s -> %s", mask(uid), old, status)
        name = after.display_name

        if old == "offline":
            self.online_since[uid] = (now, True)
            await self.notify(came_online_message(name, status, devices, now - old_start, exact, now),
                              ping=PING_ON_ONLINE)
        elif status == "offline":
            start, exact_start = self.online_since.pop(uid, (old_start, exact))
            totals, _ = self.store.totals(uid, start, now)
            await self.notify(went_offline_message(name, totals, now - start, exact_start, start))
        else:
            await self.notify(change_message(name, old, status, devices, now - old_start, exact, now))

    async def tracked_can_see(self, channel) -> bool:
        """True if any tracked account could read this channel."""
        guild = getattr(channel, "guild", None)
        if guild is None:
            return True  # not a server channel: can't verify, so treat as unsafe
        for uid in TRACKED:
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except discord.NotFound:
                    continue  # not in this server
            if channel.permissions_for(member).view_channel:
                return True
        return False

    async def notify(self, text: str | None = None, *, ping: bool = False,
                     embeds: list[discord.Embed] | None = None) -> bool:
        """Send to NOTIFY_CHANNEL_ID, or DM the owners if no channel is set.
        Returns False if sending failed.

        Never sends anything to a tracked account: OWNERS can't contain tracked
        IDs (checked at startup), and the channel is skipped if a tracked
        account can see it.
        """
        try:
            if NOTIFY_CHANNEL_ID:
                channel = self.get_channel(NOTIFY_CHANNEL_ID) or await self.fetch_channel(NOTIFY_CHANNEL_ID)
                if not await self.tracked_can_see(channel):
                    if ping and text:
                        text = " ".join(f"<@{o}>" for o in sorted(OWNERS)) + " " + text
                    await channel.send(
                        text, embeds=embeds or [],
                        allowed_mentions=discord.AllowedMentions(users=ping, everyone=False, roles=False),
                    )
                    return True
                log.error("A tracked account can see the alert channel, so the alert was sent by DM "
                          "instead. Make the channel private (see README).")
            for owner_id in OWNERS:  # DMs always notify, no mention needed
                if owner_id in TRACKED:
                    continue
                user = self.get_user(owner_id) or await self.fetch_user(owner_id)
                await user.send(text, embeds=embeds or [])
            return True
        except discord.HTTPException as e:
            log.warning("Couldn't send message: %s", e)
            return False

    @tasks.loop(seconds=60)  # real interval set from HEARTBEAT_SECONDS in setup_hook
    async def heartbeat(self) -> None:
        self.store.heartbeat()
        await self.maybe_send_summary()

    async def maybe_send_summary(self) -> None:
        """Post the daily summary once SUMMARY_TIME has passed.

        Checked on every heartbeat instead of using one long timer: on a phone,
        timers stop while Android deep-sleeps, which made the summary arrive
        hours late. If it's late anyway, it still covers the right day.
        """
        if not SUMMARY_AT or self.sending_summary or not self.is_ready():
            return
        raw = self.store.get_meta(SUMMARY_KEY)
        last = dt.date.fromisoformat(raw) if raw else None
        day = due_summary_day(dt.datetime.now(TZ), SUMMARY_AT, last)
        if day is None:
            return
        self.sending_summary = True
        try:
            start = summary_moment(day, dt.time(0, 0)).timestamp()
            end = summary_moment(day, SUMMARY_AT).timestamp()
            label = f"Daily summary · {day:%a %d %b}"
            embeds = [self.stats_embed(uid, start, end, label) for uid in sorted(TRACKED)]
            if not embeds or await self.notify(embeds=embeds[:10]):
                self.store.set_meta(SUMMARY_KEY, day.isoformat())
        finally:
            self.sending_summary = False

    def stats_embed(self, user_id: int, start: float, end: float, label: str) -> discord.Embed:
        totals, mobile = self.store.totals(user_id, start, end)
        tracked = sum(totals.values()) or 1
        member = self.find_member(user_id)
        name = member.display_name if member else "Unknown user"

        lines = []
        for status in STATUS_ORDER:
            secs = totals.get(status, 0.0)
            lines.append(f"{STATUS_LABEL[status]}\n`{bar(secs / tracked)}` **{fmt(secs)}**")

        embed = discord.Embed(title=f"{name} · {label}", description="\n".join(lines), color=0x5865F2)
        active = sum(v for k, v in totals.items() if k != "offline")
        embed.add_field(name="Active total", value=fmt(active))
        embed.add_field(name="On mobile", value=fmt(mobile))
        stretches = self.store.active_stretches(user_id, start, end)
        if stretches:
            longest = max(e - s for s, e in stretches)
            embed.add_field(name="Times came online", value=str(len(stretches)))
            embed.add_field(name="Longest session", value=fmt(longest))
            embed.add_field(
                name="First on · last seen",
                value=f"<t:{int(stretches[0][0])}:t> · <t:{int(stretches[-1][1])}:t>",
            )
        embed.set_footer(text=f"Tracked {fmt(sum(totals.values()))} of this period")
        return embed


client = Tracker()


# --------------------------------------------------------------------------- commands

def pick_user(interaction: discord.Interaction, user: discord.User | None) -> int | None:
    if user is not None:
        return user.id if user.id in TRACKED else None
    return min(TRACKED) if TRACKED else None


async def guard(interaction: discord.Interaction) -> bool:
    if interaction.user.id in OWNERS:
        return True
    await interaction.response.send_message("You're not allowed to use this bot.", ephemeral=True)
    return False


PERIODS = [
    app_commands.Choice(name="Today", value="today"),
    app_commands.Choice(name="Yesterday", value="yesterday"),
    app_commands.Choice(name="Last 7 days", value="week"),
    app_commands.Choice(name="Last 30 days", value="month"),
]


# Commands are hidden from everyone except server admins (you, as server
# owner), so the tracked account doesn't even see them in the / menu.
@client.tree.command(description="Time spent online / idle / offline")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
@app_commands.describe(period="Time range", user="Tracked user (defaults to the first one)")
@app_commands.choices(period=PERIODS)
async def stats(
    interaction: discord.Interaction,
    period: app_commands.Choice[str] | None = None,
    user: discord.User | None = None,
) -> None:
    if not await guard(interaction):
        return
    uid = pick_user(interaction, user)
    if uid is None:
        await interaction.response.send_message("That user isn't being tracked.", ephemeral=True)
        return
    start, end, label = window(period.value if period else "today")
    await interaction.response.send_message(
        embed=client.stats_embed(uid, start, end, label), ephemeral=True
    )


@client.tree.command(description="List of status changes for a day")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
@app_commands.describe(day="Which day", user="Tracked user (defaults to the first one)")
@app_commands.choices(day=PERIODS[:2])
async def timeline(
    interaction: discord.Interaction,
    day: app_commands.Choice[str] | None = None,
    user: discord.User | None = None,
) -> None:
    if not await guard(interaction):
        return
    uid = pick_user(interaction, user)
    if uid is None:
        await interaction.response.send_message("That user isn't being tracked.", ephemeral=True)
        return
    start, end, label = window(day.value if day else "today")
    rows = []
    for s in client.store.sessions(uid, start, end):
        t0 = dt.datetime.fromtimestamp(s.started_at, TZ).strftime("%H:%M")
        t1 = dt.datetime.fromtimestamp(s.ended_at, TZ).strftime("%H:%M")
        devices = f" ({s.devices})" if s.devices else ""
        rows.append(f"`{t0}–{t1}` {STATUS_LABEL.get(s.status, s.status)}{devices} · {fmt(s.ended_at - s.started_at)}")
    text = "\n".join(rows[-40:]) or "No data for this day yet."
    if len(rows) > 40:
        text = f"_…{len(rows) - 40} earlier entries hidden_\n" + text
    await interaction.response.send_message(
        embed=discord.Embed(title=f"Timeline · {label}", description=text[:4000], color=0x5865F2),
        ephemeral=True,
    )


@client.tree.command(description="Start a timer (10 seconds by default)")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
@app_commands.describe(seconds="How long to wait, 1 to 600 seconds")
async def timer(interaction: discord.Interaction, seconds: app_commands.Range[int, 1, 600] = 10) -> None:
    if not await guard(interaction):
        return
    ends = int(time.time()) + seconds
    await interaction.response.send_message(f"⏱️ Timer set for **{fmt(seconds)}**, ends <t:{ends}:R>")
    await asyncio.sleep(seconds)
    await interaction.followup.send(
        f"⏰ {interaction.user.mention} time's up! ({fmt(seconds)})",
        allowed_mentions=discord.AllowedMentions(users=[interaction.user], everyone=False, roles=False),
    )


def export_line(m: discord.Message) -> str:
    """One message as a line of plain text for /export."""
    when = m.created_at.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")
    parts = []
    ref = m.reference.resolved if m.reference else None
    if isinstance(ref, discord.Message):
        parts.append(f"(reply to {ref.author.display_name})")
    if m.clean_content:
        parts.append(m.clean_content)
    parts += [f"[file: {a.filename} {a.url}]" for a in m.attachments]
    parts += [f"[sticker: {s.name}]" for s in m.stickers]
    parts += [f"[embed: {e.title or e.description or e.url or 'no text'}]" for e in m.embeds]
    if m.edited_at:
        parts.append("(edited)")
    text = " ".join(parts).replace("\n", "\n    ")
    return f"[{when}] {m.author.display_name}: {text}\n"


def split_export(lines: list[str], header: str, limit: int) -> list[bytes]:
    """Group lines into files of at most `limit` bytes each."""
    parts: list[bytes] = []
    current = bytearray(header.encode())
    for line in lines:
        b = line.encode()
        if len(current) + len(b) > limit and len(current) > len(header):
            parts.append(bytes(current))
            current = bytearray(header.encode())
        current += b[:limit - len(current)]  # a single giant line is cut, not dropped
    parts.append(bytes(current))
    return parts


exporting: set[int] = set()  # users with an export running, so one person can't stack them


# Open to everyone in the server: the file goes only to the person who ran it, by DM,
# and the channel sees a public "Done!" that mentions them.
@client.tree.command(description="Get every message in this channel as a text file in your DMs")
@app_commands.guild_only()
async def export(interaction: discord.Interaction) -> None:
    channel = interaction.channel
    if not hasattr(channel, "history"):
        await interaction.response.send_message("I can't read messages in this kind of channel.", ephemeral=True)
        return
    if not interaction.permissions.read_message_history:
        await interaction.response.send_message("You can't read this channel's history, so you can't export it.",
                                                ephemeral=True)
        return
    if interaction.user.id in exporting:
        await interaction.response.send_message("You already have an export running. Wait for it to finish.",
                                                ephemeral=True)
        return
    exporting.add(interaction.user.id)
    only_user = discord.AllowedMentions(users=[interaction.user], everyone=False, roles=False)
    try:
        await interaction.response.defer(thinking=True)  # public: "Bot is thinking..."
        try:
            lines = [export_line(m) async for m in channel.history(limit=None, oldest_first=True)]
        except discord.Forbidden:
            await interaction.followup.send(
                "I don't have permission to read this channel's history. Ask an admin to give me "
                "**View Channel** and **Read Message History** here.")
            return

        now = dt.datetime.now(TZ)
        header = (f"#{channel.name} · {interaction.guild.name}\n"
                  f"Exported {now:%Y-%m-%d %H:%M} ({TZ.key}) · {len(lines)} messages\n\n")
        limit = 10 * 1024 * 1024 - 64 * 1024  # DMs use the default 10 MB upload limit
        parts = split_export(lines, header, limit)
        base = f"{channel.name}-{now:%Y%m%d-%H%M}"
        summary = f"📄 **{len(lines)}** messages from {channel.mention} in {interaction.guild.name}"
        if len(parts) > 1:
            summary += f" ({len(parts)} files)"
        try:
            for i in range(0, len(parts), 10):  # Discord allows 10 files per message
                files = [discord.File(io.BytesIO(data),
                                      filename=f"{base}.txt" if len(parts) == 1 else f"{base}-part{n}.txt")
                         for n, data in enumerate(parts[i:i + 10], i + 1)]
                await interaction.user.send(summary if i == 0 else None, files=files)
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ {interaction.user.mention} I couldn't DM you. Turn on **Direct Messages** for this "
                "server (server name → Privacy Settings), then try again.", allowed_mentions=only_user)
            return
        done = f"✅ Done! Export sent to your DMs {interaction.user.mention}"
        try:
            await interaction.followup.send(done, allowed_mentions=only_user)
        except discord.NotFound:  # took over 15 minutes, so the interaction expired: post normally
            await channel.send(done, allowed_mentions=only_user)
        log.info("Exported %d messages from a channel", len(lines))
    finally:
        exporting.discard(interaction.user.id)

@client.tree.command(name="ai", description="Turn the AI assistant on or off (owners only)")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
@app_commands.describe(state="On, off, or show whether it's on. Leave empty to flip it.")
@app_commands.choices(state=[
    app_commands.Choice(name="On", value="on"),
    app_commands.Choice(name="Off", value="off"),
    app_commands.Choice(name="Status", value="status"),
])
async def ai_toggle(interaction: discord.Interaction, state: app_commands.Choice[str] | None = None) -> None:
    if not await guard(interaction):
        return
    current = client.store.get_meta(AI_KEY) == "on"
    value = state.value if state else ("off" if current else "on")  # no choice = flip it
    if value != "status":
        client.store.set_meta(AI_KEY, value)
        current = value == "on"
        log.info("AI assistant turned %s", value)
    note = ("\n-# It won't answer yet: `ANTHROPIC_API_KEY` isn't set in `.env`."
            if current and not client.assistant.enabled else "")
    text = ("🤖 AI assistant is **on**. Anyone in the server can @mention me to use it."
            if current else "🤖 AI assistant is **off**. I'll ignore requests until an owner turns it on.")
    await interaction.response.send_message(text + note, ephemeral=True)


# --------------------------------------------------------------------------- main

def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not TOKEN:
        sys.exit("DISCORD_TOKEN is missing. Copy .env.example to .env and fill it in.")
    if not TRACKED:
        sys.exit("TRACKED_USER_IDS is empty. Add at least one Discord user ID to .env.")
    if not OWNERS:
        sys.exit("OWNER_IDS is empty. Add the account that should receive the reports.")
    if OWNERS & TRACKED:
        sys.exit("An ID is in both OWNER_IDS and TRACKED_USER_IDS. "
                 "Tracked accounts must never receive reports, so remove it from OWNER_IDS.")
    try:
        client.run(TOKEN, log_handler=None)
    finally:
        client.store.close()


if __name__ == "__main__":
    main()
