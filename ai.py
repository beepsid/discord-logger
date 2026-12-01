"""AI assistant for the bot: "@bot take me to the first message here", "/ai make a channel called memes".

Claude reads the request and calls the tools below, which run inside the bot.
Every tool checks the Discord permissions of the person who asked, so the
assistant can never do something that person couldn't do by hand. Destructive
actions (deleting channels or messages) also need a button click to confirm.

The assistant has no access to the presence-tracking database.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import re
import time
from typing import Awaitable, Callable

import anthropic
import discord
from anthropic import beta_async_tool
from anthropic.lib.tools import ToolError

log = logging.getLogger("presence.ai")

MODEL = os.getenv("AI_MODEL", "claude-opus-5-5").strip() or "claude-opus-5-5"
COOLDOWN_SECONDS = 10
MAX_STEPS = 12  # tool calls Claude may make for one request

SYSTEM = """You are a helpful assistant inside a Discord server, running as a bot.
People talk to you by mentioning you or with /ai. Use the tools to look things up and to make
changes they ask for. Each tool already checks that the person asking is allowed to do it; if a
tool says they aren't, tell them plainly. Don't ask for confirmation yourself: actions that need
it show the person a button.

Reply in the same language and tone as the person, briefly, the way people write in Discord.
When you point to a message, include its link, because a link takes them straight to it.
Refer to channels as <#id> and to people as <@id> so Discord shows them as clickable."""


# --------------------------------------------------------------------------- helpers

def clip(text: str, n: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def describe(m: discord.Message) -> str:
    when = m.created_at.strftime("%Y-%m-%d %H:%M UTC")
    body = clip(m.clean_content) or "(no text)"
    if m.attachments:
        body += f" [{len(m.attachments)} attachment(s)]"
    return f"{m.author.display_name} (<@{m.author.id}>) at {when}: {body}\nlink: {m.jump_url}"


def split_reply(text: str, limit: int = 2000) -> list[str]:
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return parts + [text] if text else parts


class ConfirmView(discord.ui.View):
    """Yes / Cancel buttons that only the person who asked can press."""

    def __init__(self, user_id: int) -> None:
        super().__init__(timeout=60)
        self.user_id = user_id
        self.approved: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the person who asked can confirm.", ephemeral=True)
            return False
        return True

    async def finish(self, interaction: discord.Interaction, approved: bool) -> None:
        self.approved = approved
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()

    @discord.ui.button(label="Yes, do it", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.finish(interaction, True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self.finish(interaction, False)


# --------------------------------------------------------------------------- one request

class Request:
    """The context of one request: who asked, where, and the tools bound to it."""

    def __init__(self, member: discord.Member, channel: discord.abc.GuildChannel,
                 send: Callable[..., Awaitable[discord.Message]]) -> None:
        self.member = member
        self.guild = member.guild
        self.channel = channel
        self.send = send

    # ---- lookups and permission checks

    def need(self, perm: str, where: discord.abc.GuildChannel | None = None) -> None:
        mine = where.permissions_for(self.member) if where else self.member.guild_permissions
        bots = where.permissions_for(self.guild.me) if where else self.guild.me.guild_permissions
        nice = perm.replace("_", " ").title()
        if not getattr(mine, perm):
            raise ToolError(f"{self.member.display_name} doesn't have the {nice} permission, so I won't do this.")
        if not getattr(bots, perm):
            raise ToolError(f"I (the bot) don't have the {nice} permission. A server admin has to give it to me.")

    def find_channel(self, ref: str) -> discord.abc.GuildChannel:
        """A channel by id, <#mention> or name. Empty means the current channel."""
        ref = ref.strip().lstrip("#")
        if not ref:
            channel = self.channel
        elif re.fullmatch(r"<#?\d+>|\d+", ref):
            channel = self.guild.get_channel_or_thread(int(re.sub(r"\D", "", ref)))
        else:
            key = ref.lower().replace(" ", "-")
            channel = next((c for c in self.guild.channels if c.name.lower() in (key, ref.lower())), None)
        if channel is None or not channel.permissions_for(self.member).view_channel:
            raise ToolError(f"No channel '{ref}' that {self.member.display_name} can see.")
        return channel

    def readable(self, ref: str) -> discord.abc.Messageable:
        channel = self.find_channel(ref)
        if not hasattr(channel, "history"):
            raise ToolError(f"#{channel.name} has no messages to read.")
        if not channel.permissions_for(self.member).read_message_history:
            raise ToolError(f"{self.member.display_name} can't read the history of #{channel.name}.")
        return channel

    def find_member(self, ref: str) -> discord.Member:
        ref = ref.strip()
        digits = re.sub(r"\D", "", ref)
        if digits and (m := self.guild.get_member(int(digits))):
            return m
        key = ref.lstrip("@").lower()
        for m in self.guild.members:
            if key in (m.name.lower(), m.display_name.lower(), (m.global_name or "").lower()):
                return m
        raise ToolError(f"No member called '{ref}' in this server.")

    def find_role(self, ref: str) -> discord.Role:
        digits = re.sub(r"\D", "", ref)
        role = self.guild.get_role(int(digits)) if digits else None
        role = role or discord.utils.find(lambda r: r.name.lower() == ref.strip().lstrip("@").lower(), self.guild.roles)
        if role is None:
            raise ToolError(f"No role called '{ref}'.")
        return role

    def can_manage(self, target: discord.Member | discord.Role) -> None:
        """Discord's role hierarchy: you can only act on members/roles below your top role."""
        top = target.top_role if isinstance(target, discord.Member) else target
        if self.member != self.guild.owner and top >= self.member.top_role:
            raise ToolError(f"{target} is at or above {self.member.display_name}'s highest role.")
        if top >= self.guild.me.top_role:
            raise ToolError(f"{target} is at or above my highest role. Move my role higher in Server Settings → Roles.")

    async def confirm(self, question: str) -> None:
        view = ConfirmView(self.member.id)
        await self.send(f"⚠️ {self.member.mention} {question}", view=view,
                        allowed_mentions=discord.AllowedMentions(users=[self.member]))
        await view.wait()
        if not view.approved:
            raise ToolError("The person cancelled (or didn't answer within 60 seconds). Nothing was changed.")

    def reason(self) -> str:
        return f"Asked by {self.member} via the AI assistant"

    # ---- tools

    def tools(self) -> list:
        r = self

        @beta_async_tool
        async def server_info() -> str:
            """Basic facts about this server: name, owner, member count, when it was made, and where the request came from."""
            g = r.guild
            return (f"Server: {g.name} (id {g.id}), owner <@{g.owner_id}>, {g.member_count} members, "
                    f"created {g.created_at:%Y-%m-%d}. Request came from <@{r.member.id}> "
                    f"({r.member.display_name}) in <#{r.channel.id}> (#{r.channel.name}). "
                    f"Now: {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC.")

        @beta_async_tool
        async def list_channels() -> str:
            """List the server's channels the person asking can see, with ids, types and categories."""
            rows = []
            for c in sorted(r.guild.channels, key=lambda c: (c.position, c.id)):
                if isinstance(c, discord.CategoryChannel) or not c.permissions_for(r.member).view_channel:
                    continue
                cat = f" in {c.category.name}" if c.category else ""
                rows.append(f"<#{c.id}> #{c.name} ({c.type.name}{cat})")
            return "\n".join(rows) or "No channels visible."

        @beta_async_tool
        async def first_messages(channel: str = "", count: int = 1) -> str:
            """The oldest message(s) in a channel, with links that jump to them.

            Args:
                channel: Channel id, <#mention> or name. Leave empty for the current channel.
                count: How many of the oldest messages to return (1-10).
            """
            ch = r.readable(channel)
            msgs = [m async for m in ch.history(limit=max(1, min(count, 10)), oldest_first=True)]
            return "\n\n".join(map(describe, msgs)) or "That channel has no messages."

        @beta_async_tool
        async def recent_messages(channel: str = "", count: int = 30) -> str:
            """The newest messages in a channel, oldest first. Use it to summarise or answer questions about a chat.

            Args:
                channel: Channel id, <#mention> or name. Leave empty for the current channel.
                count: How many recent messages to read (1-200).
            """
            ch = r.readable(channel)
            msgs = [m async for m in ch.history(limit=max(1, min(count, 200)))]
            return "\n\n".join(map(describe, reversed(msgs))) or "That channel has no messages."

        @beta_async_tool
        async def messages_around_date(date: str, channel: str = "") -> str:
            """The first messages sent on or after a date, with links. Use for "take me to messages from 5 Nov".

            Args:
                date: The day as YYYY-MM-DD (UTC).
                channel: Channel id, <#mention> or name. Leave empty for the current channel.
            """
            ch = r.readable(channel)
            try:
                day = dt.datetime.fromisoformat(date).replace(tzinfo=dt.timezone.utc)
            except ValueError:
                raise ToolError("date must look like 2026-11-05")
            msgs = [m async for m in ch.history(limit=5, after=day, oldest_first=True)]
            return "\n\n".join(map(describe, msgs)) or "No messages on or after that date."

        @beta_async_tool
        async def search_messages(query: str = "", author: str = "", channel: str = "",
                                  scan_limit: int = 2000) -> str:
            """Find messages containing some text and/or sent by someone, newest first, with links.

            Args:
                query: Text to look for (case-insensitive). Can be empty when searching by author only.
                author: Member name, id or @mention to limit to. Optional.
                channel: Channel id, <#mention> or name. Leave empty for the current channel.
                scan_limit: How many recent messages to look through (max 5000).
            """
            ch = r.readable(channel)
            who = r.find_member(author) if author else None
            q = query.lower()
            found = []
            async for m in ch.history(limit=max(1, min(scan_limit, 5000))):
                if (who is None or m.author.id == who.id) and q in m.content.lower():
                    found.append(describe(m))
                    if len(found) == 15:
                        break
            return "\n\n".join(found) or "No matching messages found in the scanned range."

        @beta_async_tool
        async def list_roles() -> str:
            """The server's roles from highest to lowest, with ids and member counts."""
            return "\n".join(f"<@&{x.id}> {x.name} ({len(x.members)} members)"
                             for x in reversed(r.guild.roles) if not x.is_default())

        @beta_async_tool
        async def member_info(member: str) -> str:
            """Details about a member: names, roles, when they joined.

            Args:
                member: Name, display name, id or @mention.
            """
            m = r.find_member(member)
            roles = ", ".join(x.name for x in reversed(m.roles) if not x.is_default()) or "none"
            joined = f"{m.joined_at:%Y-%m-%d}" if m.joined_at else "unknown"
            return (f"<@{m.id}> username {m.name}, display name {m.display_name}, bot: {m.bot}, "
                    f"joined {joined}, account created {m.created_at:%Y-%m-%d}, roles: {roles}")

        @beta_async_tool
        async def create_channel(name: str, kind: str = "text", category: str = "", topic: str = "") -> str:
            """Create a new channel.

            Args:
                name: The channel name.
                kind: "text" or "voice".
                category: Name of an existing category to put it in. Optional.
                topic: Channel topic for text channels. Optional.
            """
            r.need("manage_channels")
            cat = None
            if category:
                cat = discord.utils.find(lambda c: c.name.lower() == category.lower(), r.guild.categories)
                if cat is None:
                    raise ToolError(f"No category called '{category}'.")
            if kind == "voice":
                ch = await r.guild.create_voice_channel(name, category=cat, reason=r.reason())
            else:
                ch = await r.guild.create_text_channel(name, category=cat, topic=topic or None, reason=r.reason())
            return f"Created <#{ch.id}>."

        @beta_async_tool
        async def edit_channel(channel: str, new_name: str = "", topic: str = "",
                               slowmode_seconds: int = -1) -> str:
            """Rename a channel, change its topic, or set slowmode. Only the fields given are changed.

            Args:
                channel: Channel id, <#mention> or name. Empty means the current channel.
                new_name: New name. Optional.
                topic: New topic (text channels). Optional.
                slowmode_seconds: Seconds between messages per person, 0 to turn off, -1 to leave as is.
            """
            ch = r.find_channel(channel)
            r.need("manage_channels", ch)
            changes: dict = {}
            if new_name:
                changes["name"] = new_name
            if topic:
                changes["topic"] = topic
            if slowmode_seconds >= 0:
                changes["slowmode_delay"] = min(slowmode_seconds, 21600)
            if not changes:
                raise ToolError("Nothing to change was given.")
            await ch.edit(**changes, reason=r.reason())
            return f"Updated <#{ch.id}>: " + ", ".join(changes)

        @beta_async_tool
        async def delete_channel(channel: str) -> str:
            """Delete a channel and everything in it. The person is asked to confirm with a button first.

            Args:
                channel: Channel id, <#mention> or name.
            """
            ch = r.find_channel(channel)
            r.need("manage_channels", ch)
            await r.confirm(f"Delete **#{ch.name}** and all its messages? This can't be undone.")
            await ch.delete(reason=r.reason())
            return f"Deleted #{ch.name}."

        @beta_async_tool
        async def delete_recent_messages(count: int, author: str = "") -> str:
            """Delete the most recent messages in the current channel. The person confirms with a button first.

            Args:
                count: How many recent messages to look at and delete (1-100).
                author: Only delete this member's messages. Optional.
            """
            ch = r.channel
            r.need("manage_messages", ch)
            who = r.find_member(author) if author else None
            count = max(1, min(count, 100))
            whose = f" from {who.display_name}" if who else ""
            await r.confirm(f"Delete the last {count} messages{whose} in this channel?")
            deleted = await ch.purge(limit=count + 2, check=lambda m: (who is None or m.author.id == who.id),
                                     reason=r.reason(), bulk=True)
            return f"Deleted {len(deleted)} messages."

        @beta_async_tool
        async def create_role(name: str, color_hex: str = "", mentionable: bool = False) -> str:
            """Create a role (with no extra permissions).

            Args:
                name: Role name.
                color_hex: Colour like #ff8800. Optional.
                mentionable: Whether everyone can @mention the role.
            """
            r.need("manage_roles")
            colour = discord.Colour.from_str(color_hex) if color_hex else discord.Colour.default()
            role = await r.guild.create_role(name=name, colour=colour, mentionable=mentionable, reason=r.reason())
            return f"Created role <@&{role.id}>."

        @beta_async_tool
        async def change_member_role(member: str, role: str, add: bool = True) -> str:
            """Give a role to a member, or take it away.

            Args:
                member: Name, id or @mention.
                role: Role name, id or @mention.
                add: true to give the role, false to remove it.
            """
            r.need("manage_roles")
            m, role_ = r.find_member(member), r.find_role(role)
            r.can_manage(role_)
            if add:
                await m.add_roles(role_, reason=r.reason())
                return f"Gave {role_.name} to {m.display_name}."
            await m.remove_roles(role_, reason=r.reason())
            return f"Removed {role_.name} from {m.display_name}."

        @beta_async_tool
        async def timeout_member(member: str, minutes: int, reason: str = "") -> str:
            """Time a member out (they can't talk) for some minutes. 0 minutes removes a timeout.

            Args:
                member: Name, id or @mention.
                minutes: 0 to 40320 (28 days).
                reason: Shown in the audit log. Optional.
            """
            r.need("moderate_members")
            m = r.find_member(member)
            r.can_manage(m)
            until = dt.timedelta(minutes=min(minutes, 40320)) if minutes > 0 else None
            await m.timeout(until, reason=f"{r.reason()}: {reason}" if reason else r.reason())
            return f"Removed {m.display_name}'s timeout." if until is None else f"Timed out {m.display_name} for {minutes} min."

        @beta_async_tool
        async def pin_message(message_link: str, unpin: bool = False) -> str:
            """Pin or unpin a message in the current channel.

            Args:
                message_link: The message link or id.
                unpin: true to unpin instead.
            """
            r.need("manage_messages", r.channel)
            ids = re.findall(r"\d{15,}", message_link)
            if not ids:
                raise ToolError("Give a message link or id.")
            msg = await r.channel.fetch_message(int(ids[-1]))
            await (msg.unpin if unpin else msg.pin)(reason=r.reason())
            return ("Unpinned " if unpin else "Pinned ") + msg.jump_url

        return [server_info, list_channels, first_messages, recent_messages, messages_around_date,
                search_messages, list_roles, member_info, create_channel, edit_channel, delete_channel,
                delete_recent_messages, create_role, change_member_role, timeout_member, pin_message]


# --------------------------------------------------------------------------- entry point

class Assistant:
    def __init__(self) -> None:
        self.enabled = bool(os.getenv("ANTHROPIC_API_KEY", "").strip())
        self.client = anthropic.AsyncAnthropic() if self.enabled else None
        self.busy: set[int] = set()
        self.last_used: dict[int, float] = {}

    async def handle(self, member: discord.Member, channel, prompt: str,
                     send: Callable[..., Awaitable[discord.Message]]) -> None:
        """Answer one request. `send` posts a message in reply to the person."""
        if not self.enabled:
            await send("The AI assistant is off: `ANTHROPIC_API_KEY` isn't set in the bot's `.env`.")
            return
        if not prompt.strip():
            await send("Ask me something, e.g. *take me to the first message in this channel*.")
            return
        wait = COOLDOWN_SECONDS - (time.monotonic() - self.last_used.get(member.id, 0))
        if member.id in self.busy or wait > 0:
            await send("One request at a time, please. Try again in a few seconds.")
            return
        self.busy.add(member.id)
        self.last_used[member.id] = time.monotonic()
        try:
            async with channel.typing():
                text = await self.run(Request(member, channel, send), prompt)
        except anthropic.AuthenticationError:
            text = "My Anthropic API key isn't valid. The bot owner needs to fix `ANTHROPIC_API_KEY` in `.env`."
        except anthropic.RateLimitError:
            text = "I'm being rate limited by the AI service. Try again in a minute."
        except anthropic.APIStatusError as e:
            log.warning("AI request failed: %s", e)
            text = "The AI service returned an error. Try again later."
        except anthropic.APIConnectionError:
            text = "I couldn't reach the AI service (no internet on the bot's phone?)."
        finally:
            self.busy.discard(member.id)
        for part in split_reply(text):
            await send(part)

    async def run(self, request: Request, prompt: str) -> str:
        runner = self.client.beta.messages.tool_runner(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            tools=request.tools(),
            messages=[{"role": "user", "content": f"{request.member.display_name}: {prompt}"}],
            output_config={"effort": "low"},  # quick chat replies
            max_iterations=MAX_STEPS,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if the model declines, the API retries on a fallback model
        )
        final = await runner.until_done()
        if final.stop_reason == "refusal":
            return "Sorry, I can't help with that."
        text = "\n".join(b.text for b in final.content if b.type == "text").strip()
        return text or "Done."
