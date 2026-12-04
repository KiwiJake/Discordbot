'''
===============================================================
 File      : onboarding.py
 Project   : Discordbot
 Purpose   : Onboarding-style role picker (questions with buttons)
===============================================================

Looks and feels like Discord's own "Channels & Roles" onboarding:
a few questions, each with option buttons. Click to toggle, the check
mark shows what you have, and roles are given / taken straight away.

Admins build it with slash commands (all need Manage Roles):
  /onboarding add-question  title [multiple]       e.g. "Location"
  /onboarding add-option    question role [label] [emoji]
  /onboarding remove-option / remove-question
  /onboarding list
  /onboarding post [channel] [title] [description]  posts the Customize button

Members press the button on the posted message and get their own private
(ephemeral) wizard, one question per page. Their current roles are shown
as already selected, so they can come back any time and change answers.

Everything is saved in memory.db. The posted button keeps working after
a restart. This replaces the old /reactionrole commands.
'''

import asyncio
import sqlite3
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from memory import Memory

MAX_QUESTIONS = 10        # per server
MAX_OPTIONS = 20          # per question: 4 rows of 5 buttons, row 5 is navigation
LABEL_LENGTH = 80         # Discord's button label limit
WIZARD_TIMEOUT = 600      # seconds of inactivity before the buttons switch off
PANEL_BUTTON_ID = "onboarding:start"
NO_MENTIONS = discord.AllowedMentions.none()

DEFAULT_PANEL_TITLE = "Channels & Roles"
DEFAULT_PANEL_TEXT = "Answer a few quick questions to get access to more channels and roles."


def _log(text: str) -> None:
    print(f"[onboarding] {text}")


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


def _button_emoji(stored: Optional[str]) -> Optional[discord.PartialEmoji]:
    return parse_emoji(stored) if stored else None


# ======================================================================
# the member's wizard (private, one per click)
# ======================================================================

class OptionButton(discord.ui.Button):
    def __init__(self, wizard: "Wizard", option: dict, selected: bool, row: int):
        super().__init__(
            label=(("✓ " if selected else "") + option["label"])[:LABEL_LENGTH],
            emoji=_button_emoji(option["emoji"]),
            style=discord.ButtonStyle.primary if selected else discord.ButtonStyle.secondary,
            row=row,
        )
        self.wizard = wizard
        self.option = option

    async def callback(self, interaction: discord.Interaction):
        await self.wizard.toggle(interaction, self.option)


class NavButton(discord.ui.Button):
    def __init__(self, wizard: "Wizard", kind: str):
        labels = {"back": "Back", "next": "Next", "done": "Done"}
        styles = {
            "back": discord.ButtonStyle.secondary,
            "next": discord.ButtonStyle.primary,
            "done": discord.ButtonStyle.success,
        }
        super().__init__(
            label=labels[kind],
            style=styles[kind],
            row=4,
            disabled=(kind == "back" and wizard.page == 0),
        )
        self.wizard = wizard
        self.kind = kind

    async def callback(self, interaction: discord.Interaction):
        await self.wizard.navigate(interaction, self.kind)


class Wizard(discord.ui.View):
    """One question per page. Roles change the moment a button is pressed."""

    def __init__(self, guild: discord.Guild, member: discord.Member, questions: list[dict]):
        super().__init__(timeout=WIZARD_TIMEOUT)
        self.guild = guild
        self.member = member
        self.questions = questions
        self.page = 0
        # what the member has right now (the interaction payload is fresh)
        self.owned = {r.id for r in member.roles}
        self.opened_by: Optional[discord.Interaction] = None
        self._lock = asyncio.Lock()
        self.render()

    # ---------- drawing ----------

    def render(self) -> None:
        self.clear_items()
        question = self.questions[self.page]
        for i, option in enumerate(question["options"][:MAX_OPTIONS]):
            self.add_item(OptionButton(self, option, option["role_id"] in self.owned, row=i // 5))
        self.add_item(NavButton(self, "back"))
        self.add_item(NavButton(self, "done" if self.page == len(self.questions) - 1 else "next"))

    def embed(self) -> discord.Embed:
        question = self.questions[self.page]
        hint = "Choose all that apply." if question["multiple"] else "Choose one."
        embed = discord.Embed(title=question["title"], description=hint, colour=discord.Colour.blurple())
        embed.set_footer(text=f"Question {self.page + 1} of {len(self.questions)}")
        return embed

    def summary(self) -> discord.Embed:
        picked = []
        for question in self.questions:
            roles = [f"<@&{o['role_id']}>" for o in question["options"] if o["role_id"] in self.owned]
            picked.append(f"**{question['title']}**: " + (", ".join(roles) if roles else "*nothing picked*"))
        return discord.Embed(
            title="You're all set!",
            description="\n".join(picked) + "\n\nPress the Customize button again any time to change these.",
            colour=discord.Colour.green(),
        )

    # ---------- interactions ----------

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.member.id:
            await interaction.response.send_message("That one isn't yours. Press Customize to get your own.", ephemeral=True)
            return False
        return True

    async def toggle(self, interaction: discord.Interaction, option: dict) -> None:
        await interaction.response.defer()
        async with self._lock:
            question = self.questions[self.page]
            role = self.guild.get_role(option["role_id"])
            problem = None
            if role is None:
                problem = "That role doesn't exist any more. Tell an admin."
            else:
                reason = f"Onboarding: {question['title']}"
                try:
                    if role.id in self.owned:
                        await self.member.remove_roles(role, reason=reason)
                        self.owned.discard(role.id)
                    else:
                        if not question["multiple"]:
                            others = [
                                r for o in question["options"]
                                if o["role_id"] != role.id and o["role_id"] in self.owned
                                for r in [self.guild.get_role(o["role_id"])] if r is not None
                            ]
                            if others:
                                await self.member.remove_roles(*others, reason=reason)
                                self.owned.difference_update(r.id for r in others)
                        await self.member.add_roles(role, reason=reason)
                        self.owned.add(role.id)
                except discord.Forbidden:
                    problem = ("I'm not allowed to give you that role. An admin needs to move my role "
                               "above it in Server Settings -> Roles.")
                except discord.HTTPException as e:
                    _log(f"could not change {role.name} in {self.guild.name}: {e}")
                    problem = "Discord had a hiccup changing your role. Try again in a moment."

            self.render()
            try:
                await interaction.edit_original_response(embed=self.embed(), view=self)
            except discord.HTTPException as e:
                _log(f"could not refresh the wizard: {e}")
            if problem:
                await interaction.followup.send(problem, ephemeral=True)

    async def navigate(self, interaction: discord.Interaction, kind: str) -> None:
        if kind == "done":
            self.stop()
            await interaction.response.edit_message(embed=self.summary(), view=None)
            return
        self.page = max(0, min(len(self.questions) - 1, self.page + (1 if kind == "next" else -1)))
        self.render()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.opened_by is not None:
            try:
                await self.opened_by.edit_original_response(view=self)
            except discord.HTTPException:
                pass  # message dismissed or too old, nothing to tidy up

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        _log(f"wizard error {type(error).__name__}: {error}")
        try:
            if interaction.response.is_done():
                await interaction.followup.send("Something went wrong, please try again.", ephemeral=True)
            else:
                await interaction.response.send_message("Something went wrong, please try again.", ephemeral=True)
        except discord.HTTPException:
            pass


# ======================================================================
# the button on the posted message (survives restarts)
# ======================================================================

class PanelView(discord.ui.View):
    def __init__(self, cog: "Onboarding"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Customize", emoji="✨", style=discord.ButtonStyle.primary, custom_id=PANEL_BUTTON_ID)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.start_wizard(interaction)


# ======================================================================
# the cog
# ======================================================================

class Onboarding(commands.Cog):
    def __init__(self, bot: commands.Bot, memory: Memory):
        self.bot = bot
        self.memory = memory

    async def cog_load(self):
        self.bot.add_view(PanelView(self))

    # ---------- opening the wizard ----------

    async def start_wizard(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await self._reply(interaction, "This only works inside a server.")
            return
        try:
            questions = await self._usable_questions(guild)
        except sqlite3.Error as e:
            _log(f"database error opening the wizard: {e}")
            await self._reply(interaction, "I hit a database error, please try again in a moment.")
            return
        if not questions:
            await self._reply(interaction, "Nothing is set up here yet. Ask an admin to add some questions.")
            return
        wizard = Wizard(guild, member, questions)
        wizard.opened_by = interaction
        await interaction.response.send_message(embed=wizard.embed(), view=wizard, ephemeral=True)

    async def _usable_questions(self, guild: discord.Guild) -> list[dict]:
        """Questions with their dead options (deleted roles) filtered out."""
        usable = []
        for q in await self.memory.get_onboarding(guild.id):
            q["options"] = [o for o in q["options"] if guild.get_role(o["role_id"]) is not None][:MAX_OPTIONS]
            if q["options"]:
                usable.append(q)
        return usable

    # ---------- helpers ----------

    @staticmethod
    def _is_manager(user) -> bool:
        perms = getattr(user, "guild_permissions", None)
        return bool(perms and (perms.manage_roles or perms.administrator))

    @staticmethod
    async def _reply(interaction: discord.Interaction, text: Optional[str] = None, **kwargs):
        kwargs.setdefault("allowed_mentions", NO_MENTIONS)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True, **kwargs)
            else:
                await interaction.response.send_message(text, ephemeral=True, **kwargs)
        except discord.HTTPException as e:
            _log(f"could not reply to interaction: {e}")

    async def _safely(self, interaction: discord.Interaction, work):
        try:
            await work
        except sqlite3.Error as e:
            _log(f"database error: {e}")
            await self._reply(interaction, "I hit a database error, nothing was changed. Please try again.")
        except Exception as e:
            _log(f"unexpected {type(e).__name__}: {e}")
            await self._reply(interaction, "Something went wrong, please try again in a moment.")

    async def _bot_member(self, guild: discord.Guild) -> Optional[discord.Member]:
        if guild.me is not None:
            return guild.me
        try:
            return await guild.fetch_member(self.bot.user.id)
        except discord.HTTPException:
            return None

    async def _check_manager(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await self._reply(interaction, "This only works inside a server.")
            return False
        if not self._is_manager(interaction.user):
            await self._reply(interaction, "You need the **Manage Roles** permission to do that.")
            return False
        return True

    # ======================================================================
    # slash commands
    # ======================================================================

    onboarding = app_commands.Group(
        name="onboarding",
        description="Set up the Channels & Roles questions",
        guild_only=True,
        default_permissions=discord.Permissions(manage_roles=True),
    )

    # ---------- add-question ----------

    @onboarding.command(name="add-question", description="Add a question, like Location or Notifications")
    @app_commands.describe(
        title="The question people see, e.g. Location",
        multiple="Can people pick more than one answer? (default: yes)",
    )
    async def add_question(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 45],
        multiple: bool = True,
    ):
        await self._safely(interaction, self._add_question(interaction, title.strip(), multiple))

    async def _add_question(self, interaction, title, multiple):
        await interaction.response.defer(ephemeral=True)
        if not await self._check_manager(interaction):
            return
        existing = await self.memory.get_onboarding(interaction.guild.id)
        if len(existing) >= MAX_QUESTIONS:
            await self._reply(interaction, f"You can have up to {MAX_QUESTIONS} questions. Remove one first.")
            return
        if any(q["title"].lower() == title.lower() for q in existing):
            await self._reply(interaction, "You already have a question with that title.")
            return
        await self.memory.add_onboarding_question(interaction.guild.id, title, multiple)
        kind = "choose all that apply" if multiple else "choose one"
        await self._reply(
            interaction,
            f"Added **{title}** ({kind}). Now give it answers with `/onboarding add-option`.",
        )

    # ---------- add-option ----------

    @onboarding.command(name="add-option", description="Add an answer button that gives a role")
    @app_commands.describe(
        question="Which question this answer belongs to",
        role="The role this answer gives",
        label="Button text (default: the role's name)",
        emoji="Optional emoji for the button (paste the emoji itself)",
    )
    async def add_option(
        self,
        interaction: discord.Interaction,
        question: str,
        role: discord.Role,
        label: Optional[app_commands.Range[str, 1, LABEL_LENGTH - 2]] = None,
        emoji: Optional[str] = None,
    ):
        await self._safely(interaction, self._add_option(interaction, question, role, label, emoji))

    @add_option.autocomplete("question")
    async def question_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._question_choices(interaction, current)

    async def _question_choices(self, interaction, current):
        guild = interaction.guild
        if guild is None or not self._is_manager(interaction.user):
            return []
        try:
            questions = await self.memory.get_onboarding(guild.id)
        except sqlite3.Error as e:
            _log(f"database error in autocomplete: {e}")
            return []
        return [
            app_commands.Choice(name=q["title"][:100], value=str(q["id"]))
            for q in questions
            if not current or current.lower() in q["title"].lower()
        ][:25]

    async def _add_option(self, interaction, question_text, role, label, emoji_text):
        await interaction.response.defer(ephemeral=True)
        if not await self._check_manager(interaction):
            return
        guild, user = interaction.guild, interaction.user

        if not question_text.isdigit():
            await self._reply(interaction, "Pick the question from the list that pops up as you type.")
            return

        emoji = None
        if emoji_text and emoji_text.strip():
            emoji = parse_emoji(emoji_text)
            if emoji is None:
                await self._reply(interaction, "That doesn't look like an emoji. Paste the emoji itself (like 🌏), not its name.")
                return
            if emoji.id is not None and self.bot.get_emoji(emoji.id) is None:
                await self._reply(interaction, "I can't use that custom emoji. It has to come from a server I'm also in.")
                return

        me = await self._bot_member(guild)
        if me is None:
            await self._reply(interaction, "I couldn't look up my own permissions, please try again.")
            return
        if not me.guild_permissions.manage_roles:
            await self._reply(interaction, "I don't have the **Manage Roles** permission. Give it to my role in Server Settings -> Roles.")
            return
        if role.is_default():
            await self._reply(interaction, "Everyone already has @everyone, pick a different role.")
            return
        if role.managed:
            await self._reply(interaction, f"{role.mention} is managed by a bot or integration, so it can't be handed out.")
            return
        if role >= me.top_role:
            await self._reply(
                interaction,
                f"{role.mention} is higher than (or equal to) my highest role, so I can't give it out. "
                "Drag my role **above** it in Server Settings -> Roles, then try again.",
            )
            return
        if user.id != guild.owner_id and role >= user.top_role:
            await self._reply(interaction, f"You can only use roles below your own highest role, and {role.mention} isn't.")
            return

        text = (label or role.name).strip()
        result = await self.memory.add_onboarding_option(
            guild.id, int(question_text), text, str(emoji) if emoji else None, role.id, MAX_OPTIONS
        )
        if result == "no_question":
            await self._reply(interaction, "I can't find that question any more. Check `/onboarding list`.")
        elif result == "full":
            await self._reply(interaction, f"A question can have up to {MAX_OPTIONS} answers.")
        elif result == "duplicate":
            await self._reply(interaction, f"{role.mention} is already an answer on that question.")
        else:
            await self._reply(interaction, f"Added {emoji or ''} **{text}** -> {role.mention}.")

    # ---------- remove-question ----------

    @onboarding.command(name="remove-question", description="Delete a question and all its answers")
    @app_commands.describe(question="The question to delete")
    async def remove_question(self, interaction: discord.Interaction, question: str):
        await self._safely(interaction, self._remove_question(interaction, question))

    @remove_question.autocomplete("question")
    async def remove_question_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._question_choices(interaction, current)

    async def _remove_question(self, interaction, question_text):
        await interaction.response.defer(ephemeral=True)
        if not await self._check_manager(interaction):
            return
        if not question_text.isdigit():
            await self._reply(interaction, "Pick the question from the list that pops up as you type.")
            return
        removed = await self.memory.delete_onboarding_question(interaction.guild.id, int(question_text))
        await self._reply(
            interaction,
            "Question deleted. Roles people already have are left alone." if removed
            else "I can't find that question. Check `/onboarding list`.",
        )

    # ---------- remove-option ----------

    @onboarding.command(name="remove-option", description="Delete one answer button")
    @app_commands.describe(option="The answer to delete")
    async def remove_option(self, interaction: discord.Interaction, option: str):
        await self._safely(interaction, self._remove_option(interaction, option))

    @remove_option.autocomplete("option")
    async def remove_option_autocomplete(self, interaction: discord.Interaction, current: str):
        guild = interaction.guild
        if guild is None or not self._is_manager(interaction.user):
            return []
        try:
            questions = await self.memory.get_onboarding(guild.id)
        except sqlite3.Error as e:
            _log(f"database error in autocomplete: {e}")
            return []
        choices = []
        for q in questions:
            for o in q["options"]:
                name = f"{q['title']} -> {o['label']}"[:100]
                if current and current.lower() not in name.lower():
                    continue
                choices.append(app_commands.Choice(name=name, value=str(o["id"])))
        return choices[:25]

    async def _remove_option(self, interaction, option_text):
        await interaction.response.defer(ephemeral=True)
        if not await self._check_manager(interaction):
            return
        if not option_text.isdigit():
            await self._reply(interaction, "Pick the answer from the list that pops up as you type.")
            return
        removed = await self.memory.delete_onboarding_option(interaction.guild.id, int(option_text))
        await self._reply(
            interaction,
            "Answer deleted. Roles people already have are left alone." if removed
            else "I can't find that answer. Check `/onboarding list`.",
        )

    # ---------- list ----------

    @onboarding.command(name="list", description="Show the questions and answers set up in this server")
    async def list_setup(self, interaction: discord.Interaction):
        await self._safely(interaction, self._list(interaction))

    async def _list(self, interaction):
        await interaction.response.defer(ephemeral=True)
        if not await self._check_manager(interaction):
            return
        guild = interaction.guild
        questions = await self.memory.get_onboarding(guild.id)
        if not questions:
            await self._reply(interaction, "Nothing is set up yet. Start with `/onboarding add-question`.")
            return
        embeds = []
        for number, q in enumerate(questions, 1):
            lines = []
            for o in q["options"]:
                role = guild.get_role(o["role_id"])
                role_text = role.mention if role else f"⚠️ deleted role ({o['role_id']})"
                lines.append(f"{o['emoji'] or '▫️'} {o['label']} -> {role_text}")
            kind = "choose all that apply" if q["multiple"] else "choose one"
            embeds.append(discord.Embed(
                title=f"{number}. {q['title']}",
                description=("\n".join(lines) or "*no answers yet, use `/onboarding add-option`*")[:4000],
            ).set_footer(text=kind))
        await self._reply(interaction, embeds=embeds[:10])

    # ---------- post ----------

    @onboarding.command(name="post", description="Post the Customize button for people to press")
    @app_commands.describe(
        channel="Where to post it (default: this channel)",
        title="Heading of the message (default: Channels & Roles)",
        description="Text under the heading",
    )
    async def post(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        title: Optional[app_commands.Range[str, 1, 200]] = None,
        description: Optional[app_commands.Range[str, 1, 2000]] = None,
    ):
        await self._safely(interaction, self._post(interaction, channel, title, description))

    async def _post(self, interaction, channel, title, description):
        await interaction.response.defer(ephemeral=True)
        if not await self._check_manager(interaction):
            return
        guild, user = interaction.guild, interaction.user
        if not await self._usable_questions(guild):
            await self._reply(interaction, "Add at least one question with an answer first (`/onboarding add-question`, then `add-option`).")
            return
        target = channel or interaction.channel
        if not isinstance(target, (discord.TextChannel, discord.Thread)):
            await self._reply(interaction, "I can't post in that kind of channel. Pick a text channel.")
            return
        user_perms = target.permissions_for(user)
        if not (user_perms.view_channel and user_perms.send_messages):
            await self._reply(interaction, f"You can't post in {target.mention}, so I won't post there for you.")
            return
        me = await self._bot_member(guild)
        if me is None:
            await self._reply(interaction, "I couldn't look up my own permissions, please try again.")
            return
        bot_perms = target.permissions_for(me)
        missing = [
            name for name, ok in (
                ("View Channel", bot_perms.view_channel),
                ("Send Messages", bot_perms.send_messages),
                ("Embed Links", bot_perms.embed_links),
            ) if not ok
        ]
        if missing:
            await self._reply(interaction, f"In {target.mention} I'm missing: **{', '.join(missing)}**.")
            return

        embed = discord.Embed(
            title=title or DEFAULT_PANEL_TITLE,
            description=(description or DEFAULT_PANEL_TEXT).replace("\\n", "\n"),
            colour=discord.Colour.blurple(),
        )
        try:
            sent = await target.send(embed=embed, view=PanelView(self), allowed_mentions=NO_MENTIONS)
        except discord.HTTPException as e:
            _log(f"could not post the panel: {e}")
            await self._reply(interaction, "Discord refused to post it. Please try again.")
            return
        await self._reply(interaction, f"Posted in {target.mention}: [jump to it]({sent.jump_url}).")

    # ======================================================================
    # clean-up when a role is deleted in Discord
    # ======================================================================

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        try:
            count = await self.memory.delete_onboarding_options_for_role(role.guild.id, role.id)
        except sqlite3.Error as e:
            _log(f"database error during role clean-up: {e}")
            return
        if count:
            _log(f"role {role.name} deleted, removed {count} answer(s)")
