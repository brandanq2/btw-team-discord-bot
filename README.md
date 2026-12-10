# M+ Signup Bot

A Discord bot for organizing Mythic+ play sessions. Post a session, players pick their spec from a dropdown (with custom eagle spec icons), and the bot sorts them into 5-player groups (1 tank / 1 healer / 3 DPS) in signup order. It pings everyone before start time.

## Commands
| Command | What it does |
|---|---|
| `/mplus create title when [keys] [notes] [timezone] [limit_specs]` | Posts a signup with a spec dropdown plus Tentative / Withdraw buttons. With `limit_specs: True`, you first get a private checklist to choose which specs may sign up |
| `/mplus reschedule session_id when [timezone]` | Organizer/officer: move a session directly and ping everyone signed up |
| `/mplus bump [session_id]` | Re-posts a signup at the bottom of the channel, with signups kept, and deletes the old post. With no session given, it bumps the next one posted in that channel. Each session can be bumped once every 5 minutes |
| `/mplus list` | Upcoming sessions with links (only you see it) |
| `/mplus cancel session_id` | Cancels and pings signups (creator or anyone with Manage Events) |

**Full team ping:** when a group fills all 5 slots, the bot posts in the channel and tags those 5 players. Each group is announced once. If someone withdraws and the spot gets refilled, it's announced again.

**Proposing a new time:** anyone can click **🕒 Propose time** on a post and enter a time, e.g. `9pm`, which means 9pm on the session's day, and their timezone. The bot re-posts the signup at the bottom of the channel and pings everyone signed up so they can vote. It does this at most once every 5 minutes per session; later proposals within that window are added quietly. Proposals show on the post with vote counts. Each proposed time gets a letter (**A**–**D**, up to 4 at once). The post lists each time in every viewer's local time, with the names of who voted 👍 *Works* and 👎 *Can't*. Players vote with the `👍 A · 3` / `👎 A · 0` buttons, and clicking the same button again removes their vote. In the organizer menu, the organizer or an officer can **accept** a time, which moves the session, clears the proposals, resets the reminder and pings everyone signed up, or **decline** it, which removes it and lets the proposer know. Whoever proposed a time can also decline their own.

Commands that take a `session_id` show a picker as you type, so you don't need to remember the number.

`when` accepts `2026-12-10 20:00`, `12/10 8pm`, or `20:30` (next occurrence). The post shows the time in each viewer's own local timezone.

## Spec icons
The PNGs in `emojis/` are uploaded automatically the first time the bot starts, as *application emojis*. They belong to the bot, so they work in any server it's in and don't use your server's emoji slots. The specs:

- **Tanks:** Guardian Druid, Blood DK
- **Healer:** Resto Shaman
- **DPS:** Arms Warrior, Sub Rogue, Ret Paladin, Havoc DH, Frost DK, Elemental Shaman

Only these 9 specs can sign up. The emo-despair eagle is on the Withdraw button. To add a spec, drop a 128×128 PNG into `emojis/` and add a line to `SPECS` in `bot.py`.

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

## Adding the bot to another server
1. In the Developer Portal → your app → **OAuth2 → URL Generator**, select scopes `bot` + `applications.commands` and permissions View Channels, Send Messages, Embed Links, Read Message History. Open the link and pick the new server. You need **Manage Server** there.
2. Add the new server's ID to `GUILD_ID`, comma-separated (e.g. `111111111111,222222222222`), and redeploy. Or clear `GUILD_ID` to make the commands work in every server. That can take a while to show up the first time.
3. For private channels, give the bot's role access to the channel.

Each server's sessions are kept separate. The eagle icons work in every server automatically.

## Hosting on Railway
The repo already includes `railway.json` (start command and auto-restart) and `.python-version`.

1. **Create the project:** at https://railway.com, click **New Project → Deploy from GitHub repo** and pick `btw-team-discord-bot`. Authorize Railway on GitHub if it asks. The first deploy will crash because there's no token yet. That's expected.
2. **Add a volume, so signups survive redeploys:** right-click the service (or use **Ctrl/Cmd+K → "Volume"**), choose **Add Volume** and set the mount path to `/data`.
3. **Set variables:** in the service's **Variables** tab, add:
   | Name | Value |
   |---|---|
   | `DISCORD_TOKEN` | your bot token |
   | `GUILD_ID` | your server ID |
   | `DEFAULT_TZ` | e.g. `America/New_York` |
   | `DB_PATH` | `/data/mplus.db` |
4. **Deploy:** saving the variables redeploys the bot. In **Deployments → View logs**, look for `Logged in as ...`.

It doesn't need a public domain or port, since the bot connects out to Discord. Every push to `main` redeploys it automatically. Railway's Hobby plan ($5/month, includes $5 of usage) easily covers a small bot like this.

## Other hosting
The bot only works while `python bot.py` is running. To keep it up 24/7, use any always-on machine: a Raspberry Pi, a cheap VPS (e.g., a $5 droplet), or a host like Railway or fly.io. Data lives in `mplus.db` (SQLite), so keep that file between restarts. Buttons keep working after restarts.
