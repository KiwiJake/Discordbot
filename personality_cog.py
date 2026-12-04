'''
===============================================================
 File      : personality_cog.py
 Project   : Discordbot
 Purpose   : /personality commands + daily status line
===============================================================

  /personality today   what Scholar sounds like today, and when it changes
  /personality list    every personality in the rotation
  /personality set     force one (needs Manage Server), handy for testing
  /personality auto    go back to the daily rotation (needs Manage Server)

The bot's status line ("Hippie mode") follows the active personality and
is refreshed automatically when the day rolls over in New Zealand.
'''

import sqlite3

import discord
from discord import app_commands
from discord.ext import commands, tasks

import personalities
from memory import Memory

OVERRIDE_KEY = "personality_override"


def _log(text: str) -> None:
    print(f"[personality] {text}")


class PersonalityCog(commands.Cog):
    def __init__(self, bot: commands.Bot, memory: Memory):
        self.bot = bot
        self.memory = memory
        self._shown_id = None

    async def cog_load(self):
        # restore a forced personality that survived a restart
        try:
            saved = await self.memory.get_setting(OVERRIDE_KEY)
        except sqlite3.Error as e:
            _log(f"could not read saved override: {e}")
            saved = None
        if saved and personalities.get_personality(saved):
            personalities.override_id = saved
            _log(f"override restored: {saved}")
        self.update_status.start()

    async def cog_unload(self):
        self.update_status.cancel()

    # ---------- status line ----------

    @tasks.loop(minutes=10)
    async def update_status(self):
        p = personalities.active_personality()
        if p["id"] == self._shown_id:
            return
        try:
            await self.bot.change_presence(
                activity=discord.CustomActivity(name=f"{p['emoji']} {p['name']} mode")
            )
            self._shown_id = p["id"]
        except Exception as e:
            _log(f"could not update status: {type(e).__name__}: {e}")

    @update_status.before_loop
    async def _wait_ready(self):
        await self.bot.wait_until_ready()

    # ---------- slash commands ----------

    personality = app_commands.Group(
        name="personality",
        description="Scholar's personality of the day",
    )

    @personality.command(name="today", description="See today's personality")
    async def p_today(self, interaction: discord.Interaction):
        p = personalities.active_personality()
        forced = personalities.override_id == p["id"]
        embed = discord.Embed(
            title=f"{p['emoji']} {p['name']}",
            description=f"*{p['blurb']}*",
        )
        if forced:
            embed.set_footer(text="Forced by an admin. /personality auto goes back to the daily rotation.")
        else:
            when = int(personalities.next_change().timestamp())
            embed.add_field(name="Changes", value=f"<t:{when}:R> (midnight in New Zealand)")
        await interaction.response.send_message(embed=embed)

    @personality.command(name="list", description="See every personality in the rotation")
    async def p_list(self, interaction: discord.Interaction):
        lines = [f"{p['emoji']} **{p['name']}** - {p['blurb']}" for p in personalities.PERSONALITIES]
        embed = discord.Embed(title="Scholar's personalities", description="\n".join(lines))
        embed.set_footer(text="One per day, every one gets a turn before any repeats.")
        await interaction.response.send_message(embed=embed)

    @personality.command(name="set", description="Force a personality (Manage Server)")
    @app_commands.describe(which="The personality to use until you run /personality auto")
    @app_commands.choices(which=[
        app_commands.Choice(name=f"{p['emoji']} {p['name']}", value=p["id"])
        for p in personalities.PERSONALITIES
    ])
    async def p_set(self, interaction: discord.Interaction, which: app_commands.Choice[str]):
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message("You need the **Manage Server** permission for that.", ephemeral=True)
            return
        p = personalities.get_personality(which.value)
        if p is None:
            await interaction.response.send_message("I don't know that personality.", ephemeral=True)
            return
        personalities.override_id = p["id"]
        try:
            await self.memory.set_setting(OVERRIDE_KEY, p["id"])
        except sqlite3.Error as e:
            _log(f"could not save override: {e}")
        await self.update_status()
        await interaction.response.send_message(
            f"Locked in: {p['emoji']} **{p['name']}**. Use `/personality auto` to go back to the daily rotation.",
            ephemeral=True,
        )

    @personality.command(name="auto", description="Go back to the daily rotation (Manage Server)")
    async def p_auto(self, interaction: discord.Interaction):
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message("You need the **Manage Server** permission for that.", ephemeral=True)
            return
        personalities.override_id = None
        try:
            await self.memory.delete_setting(OVERRIDE_KEY)
        except sqlite3.Error as e:
            _log(f"could not clear override: {e}")
        await self.update_status()
        p = personalities.active_personality()
        await interaction.response.send_message(
            f"Back on the daily rotation. Today is {p['emoji']} **{p['name']}**.", ephemeral=True
        )
