# M+ Signup Bot

A Discord bot for organizing Mythic+ play sessions. Post a session, players pick their spec from a dropdown (with custom eagle spec icons), and the bot sorts them into 5-player groups (1 tank / 1 healer / 3 DPS) in signup order. It pings everyone before start time.

## Commands
| Command | What it does |
|---|---|
| `/mplus create title when [keys] [notes] [timezone]` | Posts a signup with a spec dropdown plus Tentative / Withdraw buttons |
| `/mplus list` | Upcoming sessions with links (only you see it) |
| `/mplus cancel session_id` | Cancels and pings signups (creator or anyone with Manage Events) |

`when` accepts `2026-12-10 20:00`, `12/10 8pm`, or `20:30` (next occurrence). The post shows the time in each viewer's own local timezone.

## Spec icons
The PNGs in `emojis/` are uploaded automatically the first time the bot starts, as *application emojis*. They belong to the bot, so they work in any server it's in and don't use your server's emoji slots. The specs:

- **Tanks:** Guardian Druid, Blood DK
- **Healer:** Resto Shaman
- **DPS:** Arms Warrior, Sub Rogue, Ret Paladin, Havoc DH, Frost DK, Elemental Shaman
- **Off-meta Tank / Healer / DPS:** any spec without its own eagle. They can sign up, but they go on a separate "behind bars" list and **never fill a group slot**. Only the 9 specs above count toward the 1 tank / 1 healer / 3 DPS spots. The reminder pings them as standby.

The emo-despair eagle is on the Withdraw button. To add a spec, drop a 128×128 PNG into `emojis/` and add a line to `SPECS` in `bot.py`.

## Setup (about 10 minutes)
1. **Create the app:** go to https://discord.com/developers/applications → *New Application* → name it.
2. **Get the token:** *Bot* tab → *Reset Token* → copy it. (No privileged intents are needed.)
3. **Invite it:** *OAuth2 → URL Generator* → scopes `bot` + `applications.commands`; bot permissions **Send Messages, Embed Links, Read Message History, View Channels**. Open the URL and pick your server.
4. **Configure:**
   ```bash
   cp .env.example .env    # then paste your token; optionally add GUILD_ID
   ```
5. **Run:**
   ```bash
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   python bot.py
   ```

Set `GUILD_ID` so commands appear right away. Without it, global commands can take up to an hour to show up the first time.

## Hosting
The bot only works while `python bot.py` is running. To keep it up 24/7, use any always-on machine: a Raspberry Pi, a cheap VPS (e.g., a $5 droplet), or a host like Railway or fly.io. Data lives in `mplus.db` (SQLite), so keep that file between restarts. Buttons keep working after restarts.
