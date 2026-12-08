"""Mythic+ session signup bot.

Slash commands:
  /mplus create  - post a signup for a play session (limit_specs: True lets you pick which specs may join)
  /mplus list    - show upcoming sessions
  /mplus cancel  - cancel a session (creator or Manage Events)

Players pick their spec from a dropdown (custom eagle icons), or click Tentative / Withdraw.
Signups are sorted into 5-player groups (1 tank, 1 healer, 3 DPS) by signup order.
"""
import math
import os
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

from db import DB

load_dotenv()
TOKEN = os.environ["DISCORD_TOKEN"]
# optional: server ID(s), comma-separated, where slash commands appear instantly. Empty = every server.
GUILD_IDS = [int(g) for g in os.getenv("GUILD_ID", "").replace(" ", "").split(",") if g]
DEFAULT_TZ = os.getenv("DEFAULT_TZ", "America/New_York")
REMINDER_MINUTES = int(os.getenv("REMINDER_MINUTES", "15"))
DB_PATH = os.getenv("DB_PATH", "mplus.db")

db = DB(DB_PATH)

ROLE_EMOJI = {"tank": "🛡️", "healer": "💚", "dps": "⚔️", "tentative": "❔"}

# spec key -> (label, role, icon file in emojis/ without .png)
SPECS = {
    "guardian_druid": ("Guardian Druid", "tank", "guardian_druid"),
    "blood_dk": ("Blood Death Knight", "tank", "blood_dk"),
    "resto_shaman": ("Restoration Shaman", "healer", "resto_shaman"),
    "arms_warrior": ("Arms Warrior", "dps", "arms_warrior"),
    "sub_rogue": ("Subtlety Rogue", "dps", "sub_rogue"),
    "ret_paladin": ("Retribution Paladin", "dps", "ret_paladin"),
    "havoc_dh": ("Havoc Demon Hunter", "dps", "havoc_dh"),
    "frost_dk": ("Frost Death Knight", "dps", "frost_dk"),
    "ele_shaman": ("Elemental Shaman", "dps", "ele_shaman"),
}
EMOJI_DIR = Path(__file__).parent / "emojis"
ICONS: dict[str, discord.Emoji] = {}  # filled at startup from the bot's application emojis


def icon(name: str, fallback: str = "") -> str:
    e = ICONS.get(name)
    return str(e) if e else fallback


def spec_icon(spec: str | None, role: str) -> str:
    return icon(SPECS[spec][2], ROLE_EMOJI[role]) if spec in SPECS else ROLE_EMOJI[role]
PREFIX = "mplus"  # custom_id format: mplus:<action>:<session_id>


# ---------------------------------------------------------------- helpers
def parse_when(when: str, tz_name: str) -> datetime:
    """Accepts 'YYYY-MM-DD HH:MM', 'MM/DD HH:MM', or just 'HH:MM' (next occurrence). 12h like '8:30pm' ok."""
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    text = when.strip().lower().replace(" am", "am").replace(" pm", "pm")
    time_fmts = ["%H:%M", "%I:%M%p", "%I%p"]
    for tf in time_fmts:
        for df, has_year in (("%Y-%m-%d ", True), ("%m/%d ", False), ("", None)):
            try:
                parsed = datetime.strptime(text, df + tf)
            except ValueError:
                continue
            if has_year is None:  # time only -> today or tomorrow
                dt = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
                if dt <= now:
                    dt += timedelta(days=1)
                return dt
            year = parsed.year if has_year else now.year
            dt = parsed.replace(year=year, tzinfo=tz)
            if not has_year and dt < now - timedelta(days=1):
                dt = dt.replace(year=year + 1)
            return dt
    raise ValueError(
        "Couldn't read that time. Try `2026-12-10 20:00`, `12/10 8pm`, or `20:30`."
    )


def allowed_specs(session) -> list[str]:
    """Spec keys this session accepts, in dropdown order."""
    if not session["allowed_specs"]:
        return list(SPECS)
    chosen = set(session["allowed_specs"].split(","))
    return [k for k in SPECS if k in chosen]


def is_meta(spec: str | None) -> bool:
    """A spec counts toward a group only if it has its own eagle icon."""
    return spec in SPECS and SPECS[spec][2] != "off_meta"


def build_groups(rows):
    by_role = {"tank": [], "healer": [], "dps": [], "tentative": [], "offmeta": []}
    for r in rows:
        if r["role"] != "tentative" and not is_meta(r["spec"]):
            by_role["offmeta"].append((r["user_id"], r["spec"], r["role"]))
        else:
            by_role[r["role"]].append((r["user_id"], r["spec"]))
    n = max(1, len(by_role["tank"]), len(by_role["healer"]), math.ceil(len(by_role["dps"]) / 3))
    groups = []
    for i in range(n):
        groups.append({
            "tank": by_role["tank"][i] if i < len(by_role["tank"]) else None,
            "healer": by_role["healer"][i] if i < len(by_role["healer"]) else None,
            "dps": [by_role["dps"][j] if j < len(by_role["dps"]) else None for j in range(3 * i, 3 * i + 3)],
        })
    return groups, by_role


def render_embed(session) -> discord.Embed:
    rows = db.signups(session["id"])
    groups, by_role = build_groups(rows)
    ts = session["start_ts"]

    color = discord.Color.dark_grey() if session["cancelled"] else discord.Color.purple()
    title = ("~~" + session["title"] + "~~ (CANCELLED)") if session["cancelled"] else session["title"]
    desc = [f"🕗 <t:{ts}:F> (<t:{ts}:R>)"]
    if session["key_level"]:
        desc.append(f"🔑 Keys: **{session['key_level']}**")
    if session["notes"]:
        desc.append(f"📝 {session['notes']}")
    if session["allowed_specs"]:
        desc.append("🎯 Open to: " + ", ".join(
            f"{icon(SPECS[k][2])} {SPECS[k][0]}".strip() for k in allowed_specs(session)))
    e = discord.Embed(title=title, description="\n".join(desc), color=color)

    def slot(member, role):
        if not member:
            return f"{ROLE_EMOJI[role]} *open*"
        uid, spec = member
        return f"{spec_icon(spec, role)} <@{uid}>"

    for i, g in enumerate(groups, 1):
        full = g["tank"] and g["healer"] and all(g["dps"])
        lines = [slot(g["tank"], "tank"), slot(g["healer"], "healer"), *[slot(d, "dps") for d in g["dps"]]]
        e.add_field(name=f"Group {i} {'✅' if full else ''}", value="\n".join(lines), inline=True)

    if by_role["offmeta"]:
        e.add_field(
            name=f"{icon('off_meta', '🔒')} Off-meta, behind bars ({len(by_role['offmeta'])}) · doesn't fill a slot",
            value=", ".join(f"<@{u}> ({role})" for u, _, role in by_role["offmeta"]),
            inline=False,
        )
    if by_role["tentative"]:
        e.add_field(
            name=f"{ROLE_EMOJI['tentative']} Tentative ({len(by_role['tentative'])})",
            value=", ".join(f"<@{u}>" for u, _ in by_role["tentative"]),
            inline=False,
        )
    counts = " · ".join(f"{ROLE_EMOJI[r]} {len(by_role[r])}" for r in ("tank", "healer", "dps"))
    e.set_footer(text=f"Session #{session['id']} · {counts} · groups filled in signup order")
    return e


def spec_options(keys) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(label=SPECS[k][0], value=k, description=SPECS[k][1].capitalize(),
                             emoji=ICONS.get(SPECS[k][2]) or ROLE_EMOJI[SPECS[k][1]])
        for k in keys
    ]


def signup_view(session) -> discord.ui.View:
    session_id = session["id"]
    v = discord.ui.View(timeout=None)
    options = spec_options(allowed_specs(session))
    v.add_item(discord.ui.Select(
        placeholder="Sign up: pick your spec", options=options,
        custom_id=f"{PREFIX}:spec:{session_id}", row=0,
    ))
    v.add_item(discord.ui.Button(label="Tentative", style=discord.ButtonStyle.secondary, emoji="❔",
                                 custom_id=f"{PREFIX}:tentative:{session_id}", row=1))
    v.add_item(discord.ui.Button(label="Withdraw", style=discord.ButtonStyle.secondary,
                                 emoji=ICONS.get("emo_despair") or "✖️",
                                 custom_id=f"{PREFIX}:withdraw:{session_id}", row=1))
    return v


async def sync_icons(client: discord.Client):
    """Upload any icon in emojis/ the application doesn't have yet. App emojis work in every server."""
    try:
        existing = {e.name: e for e in await client.fetch_application_emojis()}
        for png in sorted(EMOJI_DIR.glob("*.png")):
            name = png.stem
            if name not in existing:
                existing[name] = await client.create_application_emoji(name=name, image=png.read_bytes())
                print(f"Uploaded emoji :{name}:")
        ICONS.update(existing)
    except discord.HTTPException as err:
        print(f"Couldn't sync custom emojis, falling back to plain ones: {err}")


# ---------------------------------------------------------------- bot
class MPlusBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await sync_icons(self)
        self.tree.add_command(mplus)
        if GUILD_IDS:
            for gid in GUILD_IDS:
                guild = discord.Object(id=gid)
                self.tree.copy_global_to(guild=guild)
                try:
                    synced = await self.tree.sync(guild=guild)
                    print(f"Registered {len(synced)} command(s) in server {gid}")
                except discord.HTTPException as err:
                    hint = (" (is the bot in that server, invited with the applications.commands scope,"
                            " and is this a server ID?)" if err.code == 50001 else "")
                    print(f"Couldn't register commands in server {gid}: {err}{hint}")
        else:
            await self.tree.sync()
        reminder_loop.start()

    async def on_ready(self):
        print(f"Logged in as {self.user} ({self.user.id})")

    async def on_interaction(self, interaction: discord.Interaction):
        # Button clicks work across restarts because state lives in the custom_id + DB.
        if interaction.type != discord.InteractionType.component:
            return
        cid = (interaction.data or {}).get("custom_id", "")
        if not cid.startswith(PREFIX + ":"):
            return
        _, action, sid = cid.split(":")
        session = db.get_session(int(sid))
        if not session or session["cancelled"]:
            await interaction.response.send_message("This session is no longer active.", ephemeral=True)
            return
        if action == "withdraw":
            db.withdraw(session["id"], interaction.user.id)
        elif action == "spec":
            spec = interaction.data["values"][0]
            if spec not in allowed_specs(session):
                await interaction.response.send_message("That spec isn't open for this session.", ephemeral=True)
                return
            db.signup(session["id"], interaction.user.id, SPECS[spec][1], spec)
        elif action == "tentative":
            db.signup(session["id"], interaction.user.id, action)
        # re-sending the view resets the dropdown so the next person sees the placeholder
        await interaction.response.edit_message(embed=render_embed(session), view=signup_view(session))


bot = MPlusBot()
mplus = app_commands.Group(name="mplus", description="Mythic+ session signups")


async def tz_autocomplete(_: discord.Interaction, current: str):
    common = ["America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
              "Europe/London", "Europe/Berlin", "Europe/Paris", "Australia/Sydney", "UTC"]
    return [app_commands.Choice(name=z, value=z) for z in common if current.lower() in z.lower()][:25]


@mplus.command(name="create", description="Post a signup for an M+ session")
@app_commands.describe(
    title="e.g. 'Tuesday key push'",
    when="e.g. '2026-12-10 20:00', '12/10 8pm', or '20:30'",
    keys="Key range, e.g. '+10 to +12'",
    notes="Anything else (vault farming, specific dungeons...)",
    timezone=f"Timezone of the time you typed (default {DEFAULT_TZ})",
    limit_specs="Pick which specs may sign up (you'll get a checklist before it posts)",
)
@app_commands.autocomplete(timezone=tz_autocomplete)
async def create(interaction: discord.Interaction, title: str, when: str,
                 keys: str | None = None, notes: str | None = None, timezone: str | None = None,
                 limit_specs: bool = False):
    try:
        dt = parse_when(when, timezone or DEFAULT_TZ)
    except ZoneInfoNotFoundError:
        await interaction.response.send_message(f"Unknown timezone `{timezone}`.", ephemeral=True)
        return
    except ValueError as err:
        await interaction.response.send_message(str(err), ephemeral=True)
        return

    def new_session(specs=None):
        sid = db.create_session(interaction.guild_id, interaction.channel_id, interaction.user.id,
                                title, int(dt.timestamp()), keys, notes, specs)
        return db.get_session(sid)

    if not limit_specs:
        s = new_session()
        await interaction.response.send_message(embed=render_embed(s), view=signup_view(s))
        db.set_message(s["id"], (await interaction.original_response()).id)
        return

    # Ask the organizer (privately) which specs may join, then post the signup publicly.
    picker = discord.ui.Select(placeholder="Specs allowed to sign up", options=spec_options(SPECS),
                               min_values=1, max_values=len(SPECS))

    async def picked(pick: discord.Interaction):
        if pick.user.id != interaction.user.id:
            return
        s = new_session(picker.values)
        await pick.response.edit_message(content=f"✅ Posted **{title}** (session #{s['id']}).", view=None)
        # Post as an interaction follow-up, not channel.send: it works even where the bot itself
        # can't see the channel (private channels, or a bot invited without channel access).
        try:
            msg = await pick.followup.send(embed=render_embed(s), view=signup_view(s), wait=True)
        except discord.HTTPException as err:
            db.cancel(s["id"])
            await pick.edit_original_response(content=f"Couldn't post here: {err}")
            return
        db.set_message(s["id"], msg.id)

    picker.callback = picked
    view = discord.ui.View(timeout=600)
    view.add_item(picker)
    await interaction.response.send_message(
        f"Which specs can sign up for **{title}**? Pick one or more.", view=view, ephemeral=True)


@mplus.command(name="list", description="Show upcoming M+ sessions")
async def list_sessions(interaction: discord.Interaction):
    rows = db.upcoming(interaction.guild_id)
    if not rows:
        await interaction.response.send_message("No upcoming sessions. Make one with `/mplus create`.", ephemeral=True)
        return
    lines = []
    for s in rows:
        n = len(db.signups(s["id"]))
        link = f"https://discord.com/channels/{s['guild_id']}/{s['channel_id']}/{s['message_id']}"
        lines.append(f"**#{s['id']}** [{s['title']}]({link}) · <t:{s['start_ts']}:f> · {n} signed up")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@mplus.command(name="cancel", description="Cancel a session")
@app_commands.describe(session_id="Session number (shown in the post footer or /mplus list)")
async def cancel(interaction: discord.Interaction, session_id: int):
    s = db.get_session(session_id)
    if not s or s["guild_id"] != interaction.guild_id:
        await interaction.response.send_message("No such session.", ephemeral=True)
        return
    perms = interaction.user.guild_permissions
    if interaction.user.id != s["creator_id"] and not (perms.manage_events or perms.manage_guild):
        await interaction.response.send_message("Only the creator or an officer can cancel this.", ephemeral=True)
        return
    db.cancel(session_id)
    s = db.get_session(session_id)
    try:
        channel = bot.get_channel(s["channel_id"]) or await bot.fetch_channel(s["channel_id"])
        msg = await channel.fetch_message(s["message_id"])
        await msg.edit(embed=render_embed(s), view=None)
    except discord.HTTPException:
        pass
    mentions = " ".join(f"<@{r['user_id']}>" for r in db.signups(session_id))
    await interaction.response.send_message(f"❌ **{s['title']}** was cancelled. {mentions}")


@tasks.loop(minutes=1)
async def reminder_loop():
    for s in db.due_reminders(REMINDER_MINUTES * 60):
        db.mark_reminded(s["id"])
        rows = db.signups(s["id"])
        if not rows:
            continue
        groups, by_role = build_groups(rows)
        lines = []
        for i, g in enumerate(groups, 1):
            members = [g["tank"], g["healer"], *g["dps"]]
            lines.append(f"**Group {i}:** " + " ".join(f"<@{m[0]}>" for m in members if m))
        if by_role["offmeta"]:
            lines.append("**Off-meta (standby):** " + " ".join(f"<@{u}>" for u, _, _ in by_role["offmeta"]))
        try:
            channel = bot.get_channel(s["channel_id"]) or await bot.fetch_channel(s["channel_id"])
            await channel.send(f"⏰ **{s['title']}** starts <t:{s['start_ts']}:R>!\n" + "\n".join(lines))
        except discord.HTTPException as err:
            print(f"Reminder for session {s['id']} failed: {err}")


@reminder_loop.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


if __name__ == "__main__":
    bot.run(TOKEN)
