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
import time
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
def parse_when(when: str, tz_name: str, base_ts: int | None = None) -> datetime:
    """Accepts 'YYYY-MM-DD HH:MM', 'MM/DD HH:MM', or just 'HH:MM'. 12h like '8:30pm' ok.
    A time on its own is the next occurrence, or with base_ts, that time on the session's day."""
    tz = ZoneInfo(tz_name)
    now = datetime.now(tz)
    base = datetime.fromtimestamp(base_ts, tz) if base_ts and base_ts > now.timestamp() else now
    text = when.strip().lower().replace(" am", "am").replace(" pm", "pm")
    time_fmts = ["%H:%M", "%I:%M%p", "%I%p"]
    for tf in time_fmts:
        for df, has_year in (("%Y-%m-%d ", True), ("%m/%d ", False), ("", None)):
            try:
                parsed = datetime.strptime(text, df + tf)
            except ValueError:
                continue
            if has_year is None:  # time only -> today or tomorrow
                dt = base.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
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


def full_groups(session) -> list[dict]:
    """Groups (in order) that have all 5 slots filled."""
    groups, _ = build_groups(db.signups(session["id"]))
    return [g for g in groups if g["tank"] and g["healer"] and all(g["dps"])]


async def announce_full_groups(interaction: discord.Interaction, session):
    """Tag a group's players the moment it fills. Each group is announced once; if one
    breaks up (someone withdraws) and refills, it's announced again."""
    full = full_groups(session)
    already = session["full_announced"]
    if len(full) != already:
        db.set_full_announced(session["id"], len(full))
    for n, g in enumerate(full[already:], start=already + 1):
        members = [(g["tank"], "tank"), (g["healer"], "healer"), *[(d, "dps") for d in g["dps"]]]
        roster = " ".join(f"{spec_icon(m[1], role)} <@{m[0]}>" for m, role in members)
        label = "a full team" if n == 1 else f"a full Group {n}"
        try:
            await interaction.followup.send(
                f"✅ **{session['title']}** has {label}! {roster}\nStarts <t:{session['start_ts']}:F> "
                f"(<t:{session['start_ts']}:R>).")
        except discord.HTTPException as err:
            print(f"Full-team announcement for session {session['id']} failed: {err}")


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
    proposals = db.proposals(session["id"])[:MAX_PROPOSALS]
    if proposals:
        def who(users):
            return " ".join(f"<@{u}>" for u in users.split(",")) if users else "nobody yet"
        e.add_field(
            name="🕒 Proposed times · vote with the buttons below",
            value="\n\n".join(
                f"**{LETTERS[i]}** · <t:{p['start_ts']}:f> (<t:{p['start_ts']}:R>) · proposed by <@{p['user_id']}>\n"
                f"👍 Works ({p['yes']}): {who(p['yes_users'])}\n"
                f"👎 Can't ({p['no']}): {who(p['no_users'])}"
                for i, p in enumerate(proposals)),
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
    v.add_item(discord.ui.Button(label="Propose time", style=discord.ButtonStyle.secondary, emoji="🕒",
                                 custom_id=f"{PREFIX}:propose:{session_id}", row=1))
    proposals = db.proposals(session_id)[:MAX_PROPOSALS]
    for i, p in enumerate(proposals):
        row = 2 + i // 2  # two proposals (four buttons) per row: rows 2 and 3
        v.add_item(discord.ui.Button(label=f"{LETTERS[i]} · {p['yes']}", emoji="👍", style=discord.ButtonStyle.success,
                                     custom_id=f"{PREFIX}:pvote:{session_id}:y:{p['id']}", row=row))
        v.add_item(discord.ui.Button(label=f"{LETTERS[i]} · {p['no']}", emoji="👎", style=discord.ButtonStyle.danger,
                                     custom_id=f"{PREFIX}:pvote:{session_id}:n:{p['id']}", row=row))
    if proposals:
        options = []
        for i, p in enumerate(proposals):
            options.append(discord.SelectOption(label=f"Accept {LETTERS[i]}", value=f"a:{p['id']}", emoji="✅",
                                                description=f"Move the session to time {LETTERS[i]}"))
            options.append(discord.SelectOption(label=f"Decline {LETTERS[i]}", value=f"d:{p['id']}", emoji="❌",
                                                description=f"Remove time {LETTERS[i]} (organizer or its proposer)"))
        v.add_item(discord.ui.Select(placeholder="Organizer: accept or decline a proposed time",
                                     options=options, custom_id=f"{PREFIX}:accept:{session_id}", row=4))
    return v


def can_manage(user, session) -> bool:
    perms = getattr(user, "guild_permissions", None)
    return user.id == session["creator_id"] or bool(perms and (perms.manage_events or perms.manage_guild))


async def repost(interaction: discord.Interaction, session, content: str):
    """Post the signup fresh at the bottom of the channel (as the interaction's reply, which works
    even without channel access) and retire the old post."""
    old_channel, old_message = session["channel_id"], session["message_id"]
    await interaction.response.send_message(content, embed=render_embed(session), view=signup_view(session))
    new = await interaction.original_response()
    db.move_message(session["id"], interaction.channel_id, new.id)
    if old_message and old_message != new.id:
        old = bot.get_partial_messageable(old_channel).get_partial_message(old_message)
        try:
            await old.delete()
        except discord.HTTPException:
            try:  # can't delete (no access)? at least point people to the new post
                await old.edit(content=f"⬇️ This signup moved: {new.jump_url}", embed=None, view=None)
            except discord.HTTPException:
                pass


MAX_PROPOSALS = 4  # what fits as vote buttons on one post
LETTERS = "ABCD"
PROPOSAL_PING_COOLDOWN = 5 * 60
last_proposal_ping: dict[int, float] = {}


class ProposeModal(discord.ui.Modal, title="Propose a new start time"):
    when = discord.ui.TextInput(label="New start time", placeholder="9pm, 21:30, or 12/10 8pm", max_length=40)
    tz = discord.ui.TextInput(label="Your timezone", default=DEFAULT_TZ, max_length=40)

    def __init__(self, session_id: int):
        super().__init__()
        self.session_id = session_id

    async def on_submit(self, interaction: discord.Interaction):
        session = db.get_session(self.session_id)
        if not session or session["cancelled"]:
            await interaction.response.send_message("This session is no longer active.", ephemeral=True)
            return
        try:
            dt = parse_when(self.when.value, self.tz.value.strip() or DEFAULT_TZ, session["start_ts"])
        except ZoneInfoNotFoundError:
            await interaction.response.send_message(
                f"Unknown timezone `{self.tz.value}`. Use a name like `America/Chicago`.", ephemeral=True)
            return
        except ValueError as err:
            await interaction.response.send_message(str(err), ephemeral=True)
            return
        if int(dt.timestamp()) == session["start_ts"]:
            await interaction.response.send_message("That's already the start time.", ephemeral=True)
            return
        others = [p for p in db.proposals(session["id"]) if p["user_id"] != interaction.user.id]
        if len(others) >= MAX_PROPOSALS:
            await interaction.response.send_message(
                f"There are already {MAX_PROPOSALS} proposed times. Vote on those, or ask the organizer to"
                " decline one first.", ephemeral=True)
            return
        ts = int(dt.timestamp())
        db.propose(session["id"], interaction.user.id, ts)

        # Re-post at the bottom and ping everyone signed up, at most once per cooldown per session.
        if time.time() - last_proposal_ping.get(session["id"], 0) < PROPOSAL_PING_COOLDOWN:
            await interaction.response.edit_message(embed=render_embed(session), view=signup_view(session))
            await interaction.followup.send(
                "Added your proposal to the post. Players were pinged about a proposal a few minutes ago,"
                " so no new ping this time.", ephemeral=True)
            return
        last_proposal_ping[session["id"]] = time.time()
        mentions = " ".join(f"<@{r['user_id']}>" for r in db.signups(session["id"])
                            if r["user_id"] != interaction.user.id)
        await repost(interaction, session,
                     f"🕒 {interaction.user.mention} proposed a new time for **{session['title']}**: "
                     f"<t:{ts}:F> (<t:{ts}:R>). Vote in the 🗳️ menu below! {mentions}".rstrip())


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
        parts = cid.split(":")  # mplus:<action>:<session>[:<extra>...]
        action, sid, extra = parts[1], parts[2], parts[3:]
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
        elif action == "propose":
            await interaction.response.send_modal(ProposeModal(session["id"]))
            return
        elif action == "pvote":  # 👍 / 👎 button: extra = [y|n, proposal id]
            p = db.get_proposal(int(extra[1]))
            if not p or p["session_id"] != session["id"]:
                await interaction.response.send_message("That proposal is gone.", ephemeral=True)
                return
            db.set_vote(p["id"], interaction.user.id, 1 if extra[0] == "y" else -1)
        elif action in ("vote", "accept"):
            value = interaction.data["values"][0]
            # values look like "y:12"; posts made before decline existed send a bare "12"
            code, pid = value.split(":") if ":" in value else ("y" if action == "vote" else "a", value)
            p = db.get_proposal(int(pid))
            if not p or p["session_id"] != session["id"]:
                await interaction.response.send_message("That proposal is gone.", ephemeral=True)
                return
            if action == "vote":
                db.set_vote(p["id"], interaction.user.id, 1 if code == "y" else -1)
            elif code == "d":
                if not (can_manage(interaction.user, session) or interaction.user.id == p["user_id"]):
                    await interaction.response.send_message(
                        "Only the organizer, an officer, or whoever proposed it can decline a time."
                        " Vote 👎 in the vote menu instead.", ephemeral=True)
                    return
                db.delete_proposal(p["id"])
                await interaction.response.edit_message(embed=render_embed(session), view=signup_view(session))
                if interaction.user.id != p["user_id"]:
                    await interaction.followup.send(
                        f"❌ {interaction.user.mention} declined <@{p['user_id']}>'s proposed time "
                        f"(<t:{p['start_ts']}:f>). **{session['title']}** stays at <t:{session['start_ts']}:F>.")
                return
            else:
                if not can_manage(interaction.user, session):
                    await interaction.response.send_message(
                        "Only the organizer or an officer can accept a time. Use the vote menu instead.",
                        ephemeral=True)
                    return
                db.reschedule(session["id"], p["start_ts"])
                session = db.get_session(session["id"])
                await interaction.response.edit_message(embed=render_embed(session), view=signup_view(session))
                mentions = " ".join(f"<@{r['user_id']}>" for r in db.signups(session["id"]))
                await interaction.followup.send(
                    f"🕒 **{session['title']}** moved to <t:{p['start_ts']}:F> (<t:{p['start_ts']}:R>). {mentions}")
                return
        # re-sending the view resets the dropdown so the next person sees the placeholder
        await interaction.response.edit_message(embed=render_embed(session), view=signup_view(session))
        if action in ("spec", "tentative", "withdraw"):
            await announce_full_groups(interaction, session)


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


def is_filled(session) -> bool:
    """True when every group has all 5 slots taken (so there's nobody left to recruit)."""
    groups, _ = build_groups(db.signups(session["id"]))
    return all(g["tank"] and g["healer"] and all(g["dps"]) for g in groups)


def session_choices(interaction: discord.Interaction, current: str, only_open: bool = False):
    """Lets people pick a session by name instead of remembering its number."""
    out = []
    for s in db.upcoming(interaction.guild_id):
        if only_open and is_filled(s):
            continue
        when = datetime.fromtimestamp(s["start_ts"], ZoneInfo(DEFAULT_TZ)).strftime("%a %b %d %I:%M %p")
        name = f"#{s['id']} {s['title']} · {when}"[:100]
        if current.lower() in name.lower():
            out.append(app_commands.Choice(name=name, value=s["id"]))
    return out[:25]


async def session_autocomplete(interaction: discord.Interaction, current: str):
    return session_choices(interaction, current)


async def open_session_autocomplete(interaction: discord.Interaction, current: str):
    return session_choices(interaction, current, only_open=True)


BUMP_COOLDOWN = 5 * 60
last_bump: dict[int, float] = {}


@mplus.command(name="bump", description="Re-post a signup at the bottom of this channel so it isn't buried")
@app_commands.describe(session_id="Which session (leave empty for the next one in this channel that still needs players)")
@app_commands.autocomplete(session_id=open_session_autocomplete)
async def bump(interaction: discord.Interaction, session_id: int | None = None):
    if session_id is None:
        here = [s for s in db.upcoming(interaction.guild_id)
                if s["channel_id"] == interaction.channel_id and not is_filled(s)]
        if not here:
            await interaction.response.send_message(
                "No session in this channel needs players right now. They're all full, or none are posted here.",
                ephemeral=True)
            return
        s = here[0]
    else:
        s = db.get_session(session_id)
    if not s or s["guild_id"] != interaction.guild_id or s["cancelled"]:
        await interaction.response.send_message("No such active session.", ephemeral=True)
        return
    if is_filled(s):
        await interaction.response.send_message(
            f"**{s['title']}** is already full, so there's no need to bump it. 🎉", ephemeral=True)
        return
    wait = int(last_bump.get(s["id"], 0) + BUMP_COOLDOWN - time.time())
    if wait > 0:
        await interaction.response.send_message(
            f"That signup was just bumped. Try again in {wait // 60 + 1} min.", ephemeral=True)
        return
    last_bump[s["id"]] = time.time()

    await repost(interaction, s, f"📣 Bump! Still looking for players. Sign up below, <t:{s['start_ts']}:R>.")


@mplus.command(name="cancel", description="Cancel a session")
@app_commands.describe(session_id="Session number (shown in the post footer or /mplus list)")
@app_commands.autocomplete(session_id=session_autocomplete)
async def cancel(interaction: discord.Interaction, session_id: int):
    s = db.get_session(session_id)
    if not s or s["guild_id"] != interaction.guild_id:
        await interaction.response.send_message("No such session.", ephemeral=True)
        return
    if not can_manage(interaction.user, s):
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


@mplus.command(name="reschedule", description="Change a session's start time directly")
@app_commands.describe(session_id="Session number (shown in the post footer or /mplus list)",
                       when="New time, e.g. '9pm' (same day) or '12/11 20:00'",
                       timezone=f"Timezone of the time you typed (default {DEFAULT_TZ})")
@app_commands.autocomplete(timezone=tz_autocomplete, session_id=session_autocomplete)
async def reschedule(interaction: discord.Interaction, session_id: int, when: str, timezone: str | None = None):
    s = db.get_session(session_id)
    if not s or s["guild_id"] != interaction.guild_id or s["cancelled"]:
        await interaction.response.send_message("No such active session.", ephemeral=True)
        return
    if not can_manage(interaction.user, s):
        await interaction.response.send_message("Only the creator or an officer can reschedule this.", ephemeral=True)
        return
    try:
        dt = parse_when(when, timezone or DEFAULT_TZ, s["start_ts"])
    except ZoneInfoNotFoundError:
        await interaction.response.send_message(f"Unknown timezone `{timezone}`.", ephemeral=True)
        return
    except ValueError as err:
        await interaction.response.send_message(str(err), ephemeral=True)
        return
    ts = int(dt.timestamp())
    db.reschedule(session_id, ts)
    s = db.get_session(session_id)
    try:
        channel = bot.get_channel(s["channel_id"]) or await bot.fetch_channel(s["channel_id"])
        msg = await channel.fetch_message(s["message_id"])
        await msg.edit(embed=render_embed(s), view=signup_view(s))
    except discord.HTTPException:
        pass
    mentions = " ".join(f"<@{r['user_id']}>" for r in db.signups(session_id))
    await interaction.response.send_message(f"🕒 **{s['title']}** moved to <t:{ts}:F> (<t:{ts}:R>). {mentions}")


def missing_roles(g) -> list[str]:
    need = []
    if not g["tank"]:
        need.append(f"{ROLE_EMOJI['tank']} 1 tank")
    if not g["healer"]:
        need.append(f"{ROLE_EMOJI['healer']} 1 healer")
    open_dps = sum(1 for d in g["dps"] if not d)
    if open_dps:
        need.append(f"{ROLE_EMOJI['dps']} {open_dps} DPS")
    return need


def reminder_message(s, rows) -> str:
    """Pre-start ping. Says plainly when a group is short and can't start yet."""
    groups, by_role = build_groups(rows)
    full = [g for g in groups if not missing_roles(g)]
    when = f"<t:{s['start_ts']}:R>"
    tag = lambda m: f"<@{m[0]}>"
    lines = []
    if full:
        lines.append(f"⏰ **{s['title']}** starts {when}!")
    else:
        lines.append(f"⚠️ **{s['title']}** starts {when}, but **there's no full group yet, "
                     f"so it can't go ahead** unless someone fills in.")
    for i, g in enumerate(groups, 1):
        members = " ".join(tag(m) for m in [g["tank"], g["healer"], *g["dps"]] if m)
        need = missing_roles(g)
        if need:
            lines.append(f"🔴 **Group {i}** ({members}): can't start, still needs " + ", ".join(need) + ".")
        else:
            lines.append(f"✅ **Group {i}:** {members}")
    if any(missing_roles(g) for g in groups):
        fillers = [f"<@{u}>" for u, _ in by_role["tentative"]] + [f"<@{u}>" for u, _, _ in by_role["offmeta"]]
        if fillers:
            lines.append("❔ Can any of you fill in? " + " ".join(fillers))
        lines.append("Organizer: try `/mplus bump` for more players, or `/mplus reschedule` / `/mplus cancel`.")
    elif by_role["offmeta"]:
        lines.append("**Off-meta (standby):** " + " ".join(f"<@{u}>" for u, _, _ in by_role["offmeta"]))
    return "\n".join(lines)


@tasks.loop(minutes=1)
async def reminder_loop():
    for s in db.due_reminders(REMINDER_MINUTES * 60):
        db.mark_reminded(s["id"])
        rows = db.signups(s["id"])
        if not rows:
            continue
        try:
            channel = bot.get_channel(s["channel_id"]) or await bot.fetch_channel(s["channel_id"])
            await channel.send(reminder_message(s, rows))
        except discord.HTTPException as err:
            print(f"Reminder for session {s['id']} failed: {err}")


@reminder_loop.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


if __name__ == "__main__":
    bot.run(TOKEN)
