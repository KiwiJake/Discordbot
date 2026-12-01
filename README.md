# Discord AI Bot

A Discord bot powered by Gemini AI.

## Installation

```bash
pip install discord.py google-genai python-dotenv
```

## Reaction roles

Slash commands (need the Manage Roles permission):

- `/reactionrole create` - post a message; reacting with the emoji gives the role, un-reacting removes it
- `/reactionrole list` - show this server's reaction roles
- `/reactionrole delete` - remove one (the message stays unless you pick `delete_message`)

The bot needs the **Manage Roles** permission, and its highest role must sit above any role it hands out.
Invite it with both the `bot` and `applications.commands` scopes.
