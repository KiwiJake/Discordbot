# Discord AI Bot

A Discord bot powered by Gemini AI. Scholar has a different personality every day and reaction roles.

## Installation

```bash
pip install discord.py google-genai python-dotenv tzdata
```

(`tzdata` is only needed on Windows, but it does no harm elsewhere.)

## Daily personalities

Scholar's speaking style changes once a day at midnight New Zealand time. Everyone in every server gets the same one. Every personality gets a turn before any repeats, and never two days in a row. The bot's status line shows the current one.

| Command | What it does | Who |
|---|---|---|
| `/personality today` | Today's personality and when it changes | everyone |
| `/personality list` | Everything in the rotation | everyone |
| `/personality set` | Force one (great for testing) | Manage Server |
| `/personality auto` | Back to the daily rotation | Manage Server |

To add your own, copy an entry in `personalities.py` and give it a new `id`. The permanent rules (friendly by default, adult humour, safety, memory privacy) live in `prompts.py` and always apply on top.

## 18+ mode

Sexual jokes, naughty comments and rougher, human-style insults only switch on when the person talking to Scholar is verified 18+. Everyone else gets the PG-13 version. Set it up with `/adult setup` (Manage Server):

- **Whole server is 18+** (default): adult mode is always on.
- **Verified role or age-restricted channels only**: on in age-restricted channels and for members with the 18+ role you pick. In this mode it follows the person talking to Scholar, so others in the channel can see the replies.
- **Off**: always PG-13.

`/adult status` shows the current setup. Adult mode is always off in DMs. To hand out the 18+ role, make a reaction role that gives members that role.

Gemini's own safety filters still apply on top, so very explicit requests may get blocked or toned down.

## Reaction roles

Members click an emoji under a message to get a role, and click it again to remove it.

- `/reactionrole create` - pick the emoji, the role and the message (and the channel if it's elsewhere)
- `/reactionrole list` - see what's set up
- `/reactionrole delete` - remove one

The bot needs the **Manage Roles** permission, and its highest role must sit above every role it hands out.

## Notes

- Invite the bot with both the `bot` and `applications.commands` scopes.
- New slash commands can take a few minutes to show up after the first start.
