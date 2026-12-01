'''
===============================================================
 File      : reaction_roles.py
 Project   : Discordbot
 Purpose   : Reaction roles - react to a message to get a role
===============================================================

Slash commands (all need Manage Roles or Administrator):
  /reactionrole create  emoji role message [channel]
  /reactionrole list
  /reactionrole delete  message_id [delete_message]

Discord cannot have both "/reactionrole" and "/reactionrole list" as real
commands, so creating is "/reactionrole create".

How it works:
  - "create" posts the announcement, adds the emoji, and saves a row in the
    reaction_roles table (see memory.py), so it survives restarts.
  - on_raw_reaction_add / on_raw_reaction_remove give / take the role. Raw
    events fire even when the message is not in the bot's cache.
  - If an announcement message or its channel is deleted, its rows are
    cleaned up automatically.

This is a cog on your existing bot (see setup_hook in main.py). It reuses
the same Memory object / memory.db and does not start anything new.
'''

import asyncio
import sqlite3
import weakref
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from memory import Memory

MAX_ANNOUNCEMENT_LENGTH = 2000   # Discord's message limit
LIST_CHUNK_LENGTH = 3800         # keeps each /list embed under Discord's limit
CHANNEL_TYPES = (discord.TextChannel, discord.Thread, discord.VoiceChannel, discord.StageChannel)
NO_MENTIONS = discord.AllowedMentions.none()


def _log(text: str) -> None:
    print(f"[reaction roles] {text}")


# ---------- emoji helpers ----------

def parse_emoji(raw: str) -> Optional[discord.PartialEmoji]:
    """Turn what the user typed into an emoji, or None if it isn't one.
    Accepts a unicode emoji (😀) or a custom emoji (<:name:123456789>)."""
    raw = raw.strip()
    if not raw:
        return None
    emoji = discord.PartialEmoji.from_str(raw)
    if emoji.id is not None:
        return emoji                                  # custom emoji
    name = emoji.name or ""
    # Plain text like "smile" or ":smile:" is not an emoji. Real unicode
    # emoji (including keycaps like 1️⃣) always contain a non-ASCII character.
    if not name or name.isascii() or any(c.isspace() for c in name) or len(name) > 32:
        return None
    return emoji


def emoji_key(emoji: discord.PartialEmoji) -> str:
    """What two emoji must share to count as 'the same'.
    Custom emoji match by id (names can change); unicode by text, ignoring
    the invisible variation selector that Discord sometimes adds/omits."""
    if emoji.id is not None:
        return f"custom:{emoji.id}"
    return "unicode:" + (emoji.name or "").replace("️", "")


def stored_key(stored: str) -> str:
    return emoji_key(discord.PartialEmoji.from_str(stored))


def emoji_label(stored: str) -> str:
    """Short readable form for autocomplete (custom emoji show as :name:)."""
    emoji = discord.PartialEmoji.from_str(stored)
    return f":{emoji.name}:" if emoji.id is not None else stored


def message_url(guild_id: int, channel_id: int, message_id: int) -> str:
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


class ReactionRoles(commands.Cog):
    def __init__(self, bot: commands.Bot, memory: Memory):
        self.bot = bot
        self.memory = memory
        # One lock per (server, user, message) so a quick add -> remove -> add
        # is handled in order. Weak refs let unused locks clean themselves up.
        self._locks: "weakref.WeakValueDictionary[tuple, asyncio.Lock]" = weakref.WeakValueDictionary()

    # ======================================================================
    # slash commands
    # ======================================================================

    reactionrole = app_commands.Group(
        name="reactionrole",
        description="Set up roles that people get by reacting to a message",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    @reactionrole.command(name="create", description="Post a message that gives a role when people react to it")
    @app_commands.describe(
        emoji="The reaction emoji people click (paste the emoji itself)",
        role="The role to give",
        message="The announcement text to post",
        channel="Where to post it (default: this channel)",
    )
    async def rr_create(
        self,
        interaction: discord.Interaction,
        emoji: str,
        role: discord.Role,
        message: app_commands.Range[str, 1, MAX_ANNOUNCEMENT_LENGTH],
        channel: Optional[discord.TextChannel] = None,
    ):
        await self._safely(interaction, self._create(interaction, emoji, role, message, channel))

    @reactionrole.command(name="list", description="Show the reaction roles set up in this server")
    async def rr_list(self, interaction: discord.Interaction):
        await self._safely(interaction, self._list(interaction))

    @reactionrole.command(name="delete", description="Remove a reaction role (the message stays unless you ask)")
    @app_commands.describe(
        message_id="The announcement's message ID (pick from the list that appears)",
        delete_message="Also delete the announcement message itself (default: no)",
    )
    async def rr_delete(self, interaction: discord.Interaction, message_id: str, delete_message: bool = False):
        await self._safely(interaction, self._delete(interaction, message_id, delete_message))

    @rr_delete.autocomplete("message_id")
    async def rr_delete_autocomplete(self, interaction: discord.Interaction, current: str):
        guild = interaction.guild
        if guild is None or not self._is_manager(interaction.user):
            return []
        try:
            rows = await self.memory.get_reaction_roles(guild.id)
        except sqlite3.Error as e:
            _log(f"database error in autocomplete: {e}")
            return []
        choices = []
        for row in rows:
            role = guild.get_role(row["role_id"])
            role_name = role.name if role else "deleted role"
            label = f"{emoji_label(row['emoji'])} -> {role_name} ({row['message_id']})"[:100]
            if current and current.lower() not in label.lower():
                continue
            choices.append(app_commands.Choice(name=label, value=str(row["message_id"])))
            if len(choices) >= 25:  # Discord's maximum
                break
        return choices

    # ---------- command helpers ----------

    @staticmethod
    def _is_manager(user) -> bool:
        perms = getattr(user, "guild_permissions", None)
        return bool(perms and (perms.manage_roles or perms.administrator))

    async def _safely(self, interaction: discord.Interaction, work):
        """Last-resort safety net: the user always gets an answer and the
        bot never crashes because of a slash command."""
        try:
            await work
        except Exception as e:
            _log(f"unexpected {type(e).__name__}: {e}")
            await self._reply(interaction, "Something went wrong, please try again in a moment.")

    @staticmethod
    async def _reply(interaction: discord.Interaction, text: str = None, **kwargs):
        """Always ephemeral (only the person who ran the command sees it)."""
        kwargs.setdefault("allowed_mentions", NO_MENTIONS)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True, **kwargs)
            else:
                await interaction.response.send_message(text, ephemeral=True, **kwargs)
        except discord.HTTPException as e:
            _log(f"could not reply to interaction: {e}")

    async def _bot_member(self, guild: discord.Guild) -> Optional[discord.Member]:
        if guild.me is not None:
            return guild.me
        try:
            return await guild.fetch_member(self.bot.user.id)
        except discord.HTTPException:
            return None

    async def _forget_failed_message(self, sent: discord.Message) -> None:
        """Roll back an announcement we posted but could not finish setting up."""
        try:
            await sent.delete()
        except discord.HTTPException:
            pass

    # ---------- /reactionrole create ----------

    async def _create(self, interaction, emoji_text, role, text, channel):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        user = interaction.user
        if guild is None:
            await self._reply(interaction, "This only works inside a server.")
            return

        # who is asking?
        if not self._is_manager(user):
            await self._reply(interaction, "You need the **Manage Roles** permission to do that.")
            return

        # the emoji
        emoji = parse_emoji(emoji_text)
        if emoji is None:
            await self._reply(
                interaction,
                "That doesn't look like an emoji. Paste the emoji itself "
                "(like 😀), not its name.",
            )
            return
        if emoji.id is not None and self.bot.get_emoji(emoji.id) is None:
            await self._reply(
                interaction,
                "I can't use that custom emoji. It has to come from a server "
                "that I'm also in.",
            )
            return

        # can the bot actually hand out this role?
        me = await self._bot_member(guild)
        if me is None:
            await self._reply(interaction, "I couldn't look up my own permissions, please try again.")
            return
        if not me.guild_permissions.manage_roles:
            await self._reply(
                interaction,
                "I don't have the **Manage Roles** permission. Give it to my role in "
                "Server Settings -> Roles, then try again.",
            )
            return
        if role.is_default():
            await self._reply(interaction, "Everyone already has @everyone, pick a different role.")
            return
        if role.managed:
            await self._reply(
                interaction,
                f"{role.mention} is managed by a bot or integration, so it can't be handed out.",
            )
            return
        if role >= me.top_role:
            await self._reply(
                interaction,
                f"{role.mention} is higher than (or equal to) my highest role, so I can't give it out. "
                "Drag my role **above** it in Server Settings -> Roles, then try again.",
            )
            return

        # and the person asking can't hand out roles above their own
        if user.id != guild.owner_id and role >= user.top_role:
            await self._reply(
                interaction,
                f"You can only set up roles that are below your own highest role, and {role.mention} isn't.",
            )
            return

        # the channel
        target = channel or interaction.channel
        if not isinstance(target, CHANNEL_TYPES):
            await self._reply(interaction, "I can't post in that kind of channel. Pick a text channel.")
            return
        user_perms = target.permissions_for(user)
        if not (user_perms.view_channel and user_perms.send_messages):
            await self._reply(interaction, f"You can't post in {target.mention}, so I won't post there for you.")
            return
        bot_perms = target.permissions_for(me)
        missing = [
            label for label, ok in (
                ("View Channel", bot_perms.view_channel),
                ("Send Messages", bot_perms.send_messages),
                ("Add Reactions", bot_perms.add_reactions),
                ("Read Message History", bot_perms.read_message_history),
            ) if not ok
        ]
        if missing:
            await self._reply(
                interaction,
                f"In {target.mention} I'm missing: **{', '.join(missing)}**. "
                "Allow those for my role in that channel's permissions.",
            )
            return

        # post it (typing \n in a slash option gives a line break)
        announcement = text.replace("\\n", "\n")
        try:
            sent = await target.send(announcement, allowed_mentions=NO_MENTIONS)
        except discord.Forbidden:
            await self._reply(interaction, f"Discord won't let me post in {target.mention}.")
            return
        except discord.HTTPException as e:
            _log(f"send failed: {e}")
            await self._reply(interaction, "Discord refused to send the announcement. Please try again.")
            return

        # add the reaction people will click
        try:
            await sent.add_reaction(emoji)
        except discord.HTTPException as e:
            _log(f"add_reaction failed: {e}")
            await self._forget_failed_message(sent)
            if isinstance(e, discord.Forbidden):
                reason = "I'm not allowed to add reactions there."
            else:
                reason = "Discord rejected that emoji."
            await self._reply(interaction, f"{reason} I removed the announcement again; nothing was saved.")
            return

        # save it
        try:
            saved = await self.memory.add_reaction_role(
                guild.id, target.id, sent.id, str(emoji), role.id
            )
        except sqlite3.Error as e:
            _log(f"database error while saving: {e}")
            saved = None
        if not saved:
            await self._forget_failed_message(sent)
            reason = "I hit a database error." if saved is None else "That reaction role already exists."
            await self._reply(interaction, f"{reason} I removed the announcement again; nothing was saved.")
            return

        await self._reply(
            interaction,
            f"Done! Anyone who reacts with {emoji} on [the announcement]({sent.jump_url}) "
            f"in {target.mention} gets {role.mention}, and loses it again if they un-react.",
        )

    # ---------- /reactionrole list ----------

    async def _list(self, interaction):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "This only works inside a server.")
            return
        if not self._is_manager(interaction.user):
            await self._reply(interaction, "You need the **Manage Roles** permission to do that.")
            return
        try:
            rows = await self.memory.get_reaction_roles(guild.id)
        except sqlite3.Error as e:
            _log(f"database error in list: {e}")
            await self._reply(interaction, "I hit a database error reading the list. Please try again.")
            return
        if not rows:
            await self._reply(interaction, "No reaction roles are set up in this server yet. Make one with `/reactionrole create`.")
            return

        entries = []
        for number, row in enumerate(rows, 1):
            role = guild.get_role(row["role_id"])
            role_text = role.mention if role else f"⚠️ deleted role ({row['role_id']})"
            channel = guild.get_channel_or_thread(row["channel_id"])
            channel_text = channel.mention if channel else f"⚠️ missing channel ({row['channel_id']})"
            url = message_url(guild.id, row["channel_id"], row["message_id"])
            entries.append(
                f"**{number}.** {row['emoji']} → {role_text} in {channel_text}\n"
                f"Message ID: `{row['message_id']}` • [Jump to message]({url}) • <t:{int(row['created_at'])}:R>"
            )

        # split into several embeds if there are lots of entries
        chunks, current = [], ""
        for entry in entries:
            if current and len(current) + len(entry) + 2 > LIST_CHUNK_LENGTH:
                chunks.append(current)
                current = ""
            current += ("\n\n" if current else "") + entry
        chunks.append(current)

        for i, chunk in enumerate(chunks):
            title = f"Reaction roles ({len(rows)})" if i == 0 else "Reaction roles (continued)"
            await self._reply(interaction, embed=discord.Embed(title=title, description=chunk))

    # ---------- /reactionrole delete ----------

    async def _delete(self, interaction, message_id_text, delete_message):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "This only works inside a server.")
            return
        if not self._is_manager(interaction.user):
            await self._reply(interaction, "You need the **Manage Roles** permission to do that.")
            return

        # accept a plain ID or a pasted message link (last part is the message ID)
        raw = message_id_text.strip().rstrip("/").split("/")[-1]
        if not raw.isdigit() or not 0 < int(raw) < 2 ** 63:
            await self._reply(interaction, "That isn't a valid message ID. Pick one from the list that pops up, or use `/reactionrole list`.")
            return
        message_id = int(raw)

        try:
            removed = await self.memory.delete_reaction_role(guild.id, message_id)
        except sqlite3.Error as e:
            _log(f"database error in delete: {e}")
            await self._reply(interaction, "I hit a database error, nothing was deleted. Please try again.")
            return
        if not removed:
            await self._reply(interaction, "I don't have a reaction role with that message ID in this server. Check `/reactionrole list`.")
            return

        text = "Reaction role removed. People who react to that message won't get the role any more."
        if delete_message:
            text += " " + await self._delete_announcement(guild, removed[0])
        else:
            text += " The announcement message itself was left in place."
        await self._reply(interaction, text)

    async def _delete_announcement(self, guild: discord.Guild, row: dict) -> str:
        """Deletes the bot's own announcement. Returns a sentence about what happened."""
        channel = guild.get_channel_or_thread(row["channel_id"])
        try:
            if channel is None:
                channel = await self.bot.fetch_channel(row["channel_id"])
            message = await channel.fetch_message(row["message_id"])
            if message.author.id != self.bot.user.id:
                return "I didn't delete the message because it isn't one of mine."
            await message.delete()
            return "The announcement message was deleted too."
        except discord.NotFound:
            return "The announcement message was already gone."
        except discord.Forbidden:
            return "I couldn't delete the announcement message (missing permissions)."
        except discord.HTTPException as e:
            _log(f"could not delete announcement: {e}")
            return "I couldn't delete the announcement message (Discord error)."

    # ======================================================================
    # reaction events (raw = work even if the message isn't cached)
    # ======================================================================

    def _lock_for(self, key: tuple) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        await self._handle_reaction(payload, add=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        await self._handle_reaction(payload, add=False)

    async def _handle_reaction(self, payload: discord.RawReactionActionEvent, add: bool):
        if payload.guild_id is None:
            return  # DMs
        if self.bot.user is not None and payload.user_id == self.bot.user.id:
            return  # our own reaction on the announcement
        key = (payload.guild_id, payload.user_id, payload.message_id)
        async with self._lock_for(key):
            try:
                await self._apply_reaction(payload, add)
            except Exception as e:
                # never let one bad event spam tracebacks or affect the AI side
                _log(f"unexpected {type(e).__name__} handling a reaction: {e}")

    async def _apply_reaction(self, payload: discord.RawReactionActionEvent, add: bool):
        # Is this one of our messages? (cheap, indexed lookup)
        try:
            rows = await self.memory.get_reaction_roles_for_message(payload.message_id)
        except sqlite3.Error as e:
            _log(f"database error looking up message {payload.message_id}: {e}")
            return
        wanted = emoji_key(payload.emoji)
        config = next(
            (r for r in rows
             if r["guild_id"] == payload.guild_id and stored_key(r["emoji"]) == wanted),
            None,
        )
        if config is None:
            return  # some other message / some other emoji

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        role = guild.get_role(config["role_id"])
        if role is None:
            _log(f"role {config['role_id']} (message {payload.message_id}) no longer exists in {guild.name}; "
                 "run /reactionrole delete for it")
            return

        member = await self._resolve_member(guild, payload, fresh=add)
        if member is None or member.bot:
            return

        reason = f"Reaction role (message {payload.message_id})"
        try:
            if add:
                # payload.member / fetched members are fresh, so this check is reliable
                if role in member.roles:
                    return
                await member.add_roles(role, reason=reason)
            else:
                # no "do they have it" check: the cache can be stale without the
                # Members intent, and removing a role they don't have is harmless
                await member.remove_roles(role, reason=reason)
        except discord.Forbidden:
            _log(f"can't {'give' if add else 'remove'} {role.name} in {guild.name}: missing Manage Roles, "
                 "or my highest role is not above that role")
        except discord.NotFound:
            _log(f"member or role disappeared while changing {role.name} in {guild.name}")
        except discord.HTTPException as e:
            _log(f"Discord error changing {role.name} in {guild.name}: {e}")
        # (discord.py waits automatically when Discord rate-limits a request)

    async def _resolve_member(self, guild: discord.Guild, payload, fresh: bool) -> Optional[discord.Member]:
        """Find the member without needing the privileged Members intent."""
        if payload.member is not None:          # sent by Discord on 'add' events
            return payload.member
        if not fresh:
            cached = guild.get_member(payload.user_id)
            if cached is not None:
                return cached
        try:
            return await guild.fetch_member(payload.user_id)
        except discord.NotFound:
            return None                          # they left the server
        except discord.HTTPException as e:
            _log(f"could not look up member {payload.user_id}: {e}")
            return None

    # ======================================================================
    # clean-up when announcements / channels are deleted
    # ======================================================================

    async def _forget_messages(self, message_ids) -> None:
        try:
            count = await self.memory.delete_reaction_roles_for_messages(message_ids)
        except sqlite3.Error as e:
            _log(f"database error during clean-up: {e}")
            return
        if count:
            _log(f"announcement deleted, removed {count} reaction role(s)")

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if payload.guild_id is not None:
            await self._forget_messages([payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if payload.guild_id is not None:
            await self._forget_messages(payload.message_ids)

    async def _forget_channel(self, channel_id: int) -> None:
        try:
            count = await self.memory.delete_reaction_roles_for_channel(channel_id)
        except sqlite3.Error as e:
            _log(f"database error during clean-up: {e}")
            return
        if count:
            _log(f"channel deleted, removed {count} reaction role(s)")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        await self._forget_channel(channel.id)

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent):
        await self._forget_channel(payload.thread_id)
