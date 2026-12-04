'''
===============================================================
 File      : adult_cog.py
 Project   : Discordbot
 Purpose   : 18+ gate for Scholar's adult humour
===============================================================

Adult mode (sexual jokes, naughty comments, rougher human-style insults)
is only used when the person talking to Scholar is verified as 18+.

Per-server mode, set with /adult setup (needs Manage Server):
  server    the whole server is 18+, adult mode is always on (default)
  verified  on for age-restricted channels, and for members who have the
            18+ role you pick. Everyone else gets the PG-13 version.
  off       adult mode is never used in this server

Age-restricted channels count as verified because Discord itself only lets
adults who confirmed their age into them. To hand out the 18+ role, make a
reaction role (/reactionrole create) that gives members that role.
In DMs adult mode is off.
'''

import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

from memory import Memory

MODES = ("server", "verified", "off")
DEFAULT_MODE = "server"


def _log(text: str) -> None:
    print(f"[adult] {text}")


def _mode_key(guild_id: int) -> str:
    return f"adult_mode:{guild_id}"


def _role_key(guild_id: int) -> str:
    return f"adult_role:{guild_id}"


async def adult_allowed(memory: Memory, message: discord.Message) -> bool:
    """Should Scholar use adult mode for this message? Fails closed (False)."""
    guild = message.guild
    if guild is None:
        return False
    try:
        mode = await memory.get_setting(_mode_key(guild.id)) or DEFAULT_MODE
        if mode == "off":
            return False
        channel = message.channel
        if hasattr(channel, "is_nsfw") and channel.is_nsfw():
            return True
        if mode == "server":
            return True
        role_id = await memory.get_setting(_role_key(guild.id))
    except sqlite3.Error as e:
        _log(f"database error, staying PG-13: {e}")
        return False
    if role_id and isinstance(message.author, discord.Member):
        return any(r.id == int(role_id) for r in message.author.roles)
    return False


class AdultCog(commands.Cog):
    def __init__(self, bot: commands.Bot, memory: Memory):
        self.bot = bot
        self.memory = memory

    adult = app_commands.Group(
        name="adult",
        description="Control where Scholar uses 18+ humour",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @adult.command(name="setup", description="Choose when Scholar is allowed to be 18+")
    @app_commands.describe(
        mode="server = whole server is 18+, verified = 18+ role and age-restricted channels only, off = never",
        role="The role that marks a member as 18+ (used in verified mode)",
    )
    @app_commands.choices(mode=[
        app_commands.Choice(name="Whole server is 18+", value="server"),
        app_commands.Choice(name="Verified 18+ role or age-restricted channels only", value="verified"),
        app_commands.Choice(name="Off (always PG-13)", value="off"),
    ])
    async def setup(
        self,
        interaction: discord.Interaction,
        mode: app_commands.Choice[str],
        role: discord.Role | None = None,
    ):
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message("You need the **Manage Server** permission for that.", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("This only works inside a server.", ephemeral=True)
            return
        try:
            await self.memory.set_setting(_mode_key(guild.id), mode.value)
            if role is not None:
                if role.is_default():
                    await interaction.response.send_message("Pick a real role, not @everyone, or everyone counts as 18+.", ephemeral=True)
                    return
                await self.memory.set_setting(_role_key(guild.id), str(role.id))
        except sqlite3.Error as e:
            _log(f"database error saving settings: {e}")
            await interaction.response.send_message("I hit a database error, nothing was saved. Please try again.", ephemeral=True)
            return
        await interaction.response.send_message(await self._describe(guild, "Saved."), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    @adult.command(name="status", description="See how 18+ mode is set up in this server")
    async def status(self, interaction: discord.Interaction):
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message("You need the **Manage Server** permission for that.", ephemeral=True)
            return
        if interaction.guild is None:
            await interaction.response.send_message("This only works inside a server.", ephemeral=True)
            return
        await interaction.response.send_message(await self._describe(interaction.guild), ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    async def _describe(self, guild: discord.Guild, prefix: str = "") -> str:
        mode = await self.memory.get_setting(_mode_key(guild.id)) or DEFAULT_MODE
        role_id = await self.memory.get_setting(_role_key(guild.id))
        role = guild.get_role(int(role_id)) if role_id else None
        lines = [prefix] if prefix else []
        if mode == "server":
            lines.append("**Mode:** the whole server is 18+. Adult mode is always on.")
        elif mode == "off":
            lines.append("**Mode:** off. Scholar always stays PG-13 here.")
        else:
            lines.append("**Mode:** verified only. Adult mode is on in age-restricted channels and for members with the 18+ role.")
            if role:
                lines.append(f"**18+ role:** {role.mention}")
            else:
                lines.append("**18+ role:** not set yet, so only age-restricted channels count. "
                             "Set one with `/adult setup`.")
        return "\n".join(lines)
