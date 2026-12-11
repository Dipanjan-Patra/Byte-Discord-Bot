import os
import random
import logging
import re
import sqlite3
import datetime
from collections import defaultdict, deque

import discord
from discord import app_commands
from dotenv import load_dotenv
from better_profanity import profanity  # pip install better-profanity

# ───────────────────────── Config ─────────────────────────
load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
if TOKEN is None:
    raise ValueError("DISCORD_TOKEN not found in .env file")

# Optional settings (add them to .env when you want them)
DEV_GUILD_ID = os.getenv("DEV_GUILD_ID")      # your test server ID -> commands update instantly there
LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID")  # channel for moderation + message logs
AUTOROLE_ID = os.getenv("AUTOROLE_ID")        # role automatically given to new members

THEME_COLOR = discord.Color.from_rgb(0, 229, 255)
ERROR_COLOR = discord.Color.red()
SUCCESS_COLOR = discord.Color.green()

# ───────────────────────── Logging ─────────────────────────
# Writes to the console AND to bot.log so you can see what went wrong later.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.FileHandler("bot.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("bot")

# ───────────────────────── Intents ─────────────────────────
# Both of these must ALSO be switched on in the Developer Portal → Bot → Privileged Gateway Intents
intents = discord.Intents.default()
intents.members = True          # welcome/goodbye, autorole, userinfo
intents.message_content = True  # lets message logs show what a deleted/edited message said


class MyBot(discord.Client):
    def __init__(self):
        super().__init__(
            intents=intents,
            activity=discord.Activity(type=discord.ActivityType.watching, name="/help"),
        )
        self.tree = app_commands.CommandTree(self)
        self.start_time = discord.utils.utcnow()

    async def setup_hook(self):
        if DEV_GUILD_ID:
            # Instant sync to your test server while developing
            guild = discord.Object(id=int(DEV_GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d commands to dev server", len(synced))
        else:
            # Global sync (can take a while to show up everywhere)
            synced = await self.tree.sync()
            log.info("Synced %d global commands", len(synced))


bot = MyBot()


# ───────────────────────── Helpers ─────────────────────────
def make_embed(title, description=None, color=THEME_COLOR):
    return discord.Embed(title=title, description=description, color=color, timestamp=discord.utils.utcnow())


async def send_log(guild, embed):
    """Send an embed to the log channel, if one is configured."""
    if not LOG_CHANNEL_ID or guild is None:
        return
    channel = guild.get_channel(int(LOG_CHANNEL_ID))
    if channel is None:
        return
    try:
        await channel.send(embed=embed)
    except discord.HTTPException:
        log.warning("Could not send to log channel %s", LOG_CHANNEL_ID)


async def mod_log(guild, action, target, moderator, reason):
    embed = make_embed(f"🛡️ {action}", color=discord.Color.orange())
    embed.add_field(name="User", value=f"{target} ({target.id})")
    embed.add_field(name="Moderator", value=moderator.mention)
    embed.add_field(name="Reason", value=reason, inline=False)
    await send_log(guild, embed)


def hierarchy_problem(interaction, member):
    """Return an error message if the mod/bot can't act on this member, else None."""
    guild = interaction.guild
    if member == interaction.user:
        return "You can't use this on yourself."
    if member == guild.owner:
        return "You can't use this on the server owner."
    if interaction.user != guild.owner and member.top_role >= interaction.user.top_role:
        return "That member's top role is equal to or higher than yours."
    if member.top_role >= guild.me.top_role:
        return "My role is too low. Move my role above theirs in Server Settings → Roles."
    return None


async def deny(interaction, message):
    await interaction.response.send_message(embed=make_embed("❌ Can't do that", message, ERROR_COLOR), ephemeral=True)


# ───────────────────────── Global error handler ─────────────────────────
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "You need: " + ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
    elif isinstance(error, app_commands.BotMissingPermissions):
        msg = "I'm missing: " + ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
    elif isinstance(error, app_commands.CommandOnCooldown):
        msg = f"Slow down! Try again in {error.retry_after:.1f}s."
    elif isinstance(error, app_commands.NoPrivateMessage):
        msg = "This command only works inside a server."
    else:
        name = interaction.command.name if interaction.command else "unknown"
        log.error("Error in /%s", name, exc_info=error)
        msg = "Something went wrong. The error has been logged."

    embed = make_embed("❌ Error", msg, ERROR_COLOR)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


# ───────────────────────── Events ─────────────────────────
@bot.event
async def on_ready():
    log.info("Logged in as %s (ID %s) | discord.py %s | %d servers",
             bot.user, bot.user.id, discord.__version__, len(bot.guilds))


@bot.event
async def on_member_join(member: discord.Member):
    if AUTOROLE_ID:
        role = member.guild.get_role(int(AUTOROLE_ID))
        if role:
            try:
                await member.add_roles(role, reason="Autorole")
            except discord.HTTPException:
                log.warning("Could not give autorole to %s", member)

    channel = member.guild.system_channel
    if channel:
        embed = make_embed("👋 Welcome!", f"Glad to have you here, {member.mention}!\n"
                                          f"You are member **#{member.guild.member_count}**.")
        embed.set_thumbnail(url=member.display_avatar.url)
        await channel.send(embed=embed)


@bot.event
async def on_member_remove(member: discord.Member):
    embed = make_embed("📤 Member left", f"{member} ({member.id})", discord.Color.dark_grey())
    await send_log(member.guild, embed)


@bot.event
async def on_message_delete(message: discord.Message):
    if message.author.bot or message.guild is None:
        return
    embed = make_embed("🗑️ Message deleted", color=discord.Color.red())
    embed.add_field(name="Author", value=message.author.mention)
    embed.add_field(name="Channel", value=message.channel.mention)
    embed.add_field(name="Content", value=(message.content or "*no text*")[:1024], inline=False)
    await send_log(message.guild, embed)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if before.author.bot or before.guild is None or before.content == after.content:
        return
    embed = make_embed("✏️ Message edited", f"[Jump to message]({after.jump_url})", discord.Color.gold())
    embed.add_field(name="Author", value=before.author.mention)
    embed.add_field(name="Before", value=(before.content or "*no text*")[:1024], inline=False)
    embed.add_field(name="After", value=(after.content or "*no text*")[:1024], inline=False)
    await send_log(before.guild, embed)


# ───────────────────────── Auto-moderation ─────────────────────────
# The bot checks messages against TWO lists:
#   1) A large built-in English list from the better-profanity library (set False to turn it off)
#   2) Each server's own words, saved in bot.db and managed with /badword add | remove | list
USE_BUILTIN_LIST = True
profanity.load_censor_words()

DB = sqlite3.connect("bot.db")
DB.execute("CREATE TABLE IF NOT EXISTS bad_words (guild_id INTEGER, word TEXT, PRIMARY KEY (guild_id, word))")
DB.commit()

# Copy of the database kept in memory, so checking a message never waits on the disk
custom_words = defaultdict(set)  # guild_id -> {words}
for _guild_id, _word in DB.execute("SELECT guild_id, word FROM bad_words"):
    custom_words[_guild_id].add(_word)

# Common tricks people use to dodge filters: "h3ll0" -> "hello", "@ss" -> "ass"
LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"})
# Splits text into words. Works for any script (English, Hindi, Bengali, ...)
SEPARATORS = re.compile(r"[\s.,!?;:'\"()\[\]{}<>*_~|/\\\-]+")


def clean_entry(raw):
    """Normalise a word/phrase the same way messages are normalised."""
    return " ".join(SEPARATORS.split(raw.lower().translate(LEET))).strip()

SPAM_LIMIT = 5        # this many messages...
SPAM_SECONDS = 5      # ...within this many seconds counts as spam
MAX_MENTIONS = 5      # pinging this many people in one message counts as spam
STRIKE_RESET = datetime.timedelta(hours=24)  # strikes older than this are forgotten

strikes = {}  # (guild_id, user_id) -> list of strike times. Resets when the bot restarts.
recent_messages = defaultdict(lambda: deque(maxlen=SPAM_LIMIT))


def contains_bad_word(guild_id, original):
    words = custom_words.get(guild_id)
    if words:
        text = original.lower().translate(LEET)
        variants = {
            text,
            re.sub(r"(.)\1+", r"\1", text),        # "baaaad" -> "bad"
            re.sub(r"(.)\1{2,}", r"\1\1", text),   # "assss" -> "ass" (keeps real double letters)
        }
        for v in variants:
            tokens = SEPARATORS.split(v)
            if set(tokens) & words:                          # single words
                return True
            spaced = " " + " ".join(tokens) + " "
            if any(" " in w and f" {w} " in spaced for w in words):  # phrases
                return True

    if USE_BUILTIN_LIST and profanity.contains_profanity(original):
        return True
    return False


async def punish(message, reason):
    """Delete the message and apply an escalating punishment."""
    member = message.author
    guild = message.guild
    key = (guild.id, member.id)
    now = discord.utils.utcnow()

    history = [t for t in strikes.get(key, []) if now - t < STRIKE_RESET]
    history.append(now)
    strikes[key] = history
    count = len(history)

    try:
        await message.delete()
    except discord.HTTPException:
        pass

    # Strike 1: warning | 2: 10 min timeout | 3: 1 hour timeout | 4+: ban
    try:
        if count == 1:
            action = "Warning"
        elif count == 2:
            action = "Timed out for 10 minutes"
            await member.timeout(datetime.timedelta(minutes=10), reason=f"AutoMod: {reason}")
        elif count == 3:
            action = "Timed out for 1 hour"
            await member.timeout(datetime.timedelta(hours=1), reason=f"AutoMod: {reason}")
        else:
            action = "Banned"
            try:
                await member.send(f"You were banned from **{guild.name}** by AutoMod. Reason: {reason}")
            except discord.HTTPException:
                pass
            await member.ban(reason=f"AutoMod: {reason} (strike {count})", delete_message_seconds=3600)
            strikes.pop(key, None)
    except discord.Forbidden:
        action += " (failed: my role is too low or I'm missing permissions)"
        log.warning("AutoMod could not punish %s", member)

    embed = make_embed("🚫 AutoMod", f"{member.mention}, {reason.lower()} isn't allowed here.\n"
                                    f"**Action:** {action} · Strike {count}", ERROR_COLOR)
    try:
        await message.channel.send(embed=embed, delete_after=10)
    except discord.HTTPException:
        pass
    await mod_log(guild, f"AutoMod: {action}", member, bot.user, f"{reason} (strike {count})")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.guild is None or not isinstance(message.author, discord.Member):
        return
    # Staff are never auto-punished
    if message.author.guild_permissions.manage_messages:
        return

    if contains_bad_word(message.guild.id, message.content):
        return await punish(message, "Abusive language")

    if len(message.mentions) >= MAX_MENTIONS:
        return await punish(message, "Mass mentioning")

    times = recent_messages[(message.guild.id, message.author.id)]
    times.append(discord.utils.utcnow())
    if len(times) == SPAM_LIMIT and (times[-1] - times[0]).total_seconds() < SPAM_SECONDS:
        times.clear()
        return await punish(message, "Spamming")


@bot.tree.command(name="strikes", description="See or reset a member's AutoMod strikes")
@app_commands.describe(member="Which member?", reset="Clear their strikes?")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
async def strikes_cmd(interaction: discord.Interaction, member: discord.Member, reset: bool = False):
    key = (interaction.guild.id, member.id)
    if reset:
        strikes.pop(key, None)
        text = f"Cleared all strikes for {member.mention}."
    else:
        now = discord.utils.utcnow()
        count = len([t for t in strikes.get(key, []) if now - t < STRIKE_RESET])
        text = f"{member.mention} has **{count}** strike(s) in the last 24 hours."
    await interaction.response.send_message(embed=make_embed("📋 Strikes", text), ephemeral=True)


# /badword add | remove | list  — only visible to people with Manage Messages
badword_group = app_commands.Group(
    name="badword",
    description="Manage this server's AutoMod word list",
    guild_only=True,
    default_permissions=discord.Permissions(manage_messages=True),
)


@badword_group.command(name="add", description="Block words or phrases (separate with commas)")
@app_commands.describe(words="e.g. word1, word2, some phrase")
@app_commands.checks.has_permissions(manage_messages=True)
async def badword_add(interaction: discord.Interaction, words: str):
    gid = interaction.guild.id
    new = {clean_entry(w) for w in words.split(",")} - {""} - custom_words[gid]
    if not new:
        return await deny(interaction, "Those are already on the list.")
    DB.executemany("INSERT OR IGNORE INTO bad_words VALUES (?, ?)", [(gid, w) for w in new])
    DB.commit()
    custom_words[gid].update(new)
    await interaction.response.send_message(embed=make_embed(
        "✅ Added", f"Added **{len(new)}**. This server now blocks **{len(custom_words[gid])}** custom entries.",
        SUCCESS_COLOR), ephemeral=True)


@badword_group.command(name="remove", description="Unblock a word or phrase")
@app_commands.describe(word="The word or phrase to remove")
@app_commands.checks.has_permissions(manage_messages=True)
async def badword_remove(interaction: discord.Interaction, word: str):
    gid = interaction.guild.id
    entry = clean_entry(word)
    if entry not in custom_words[gid]:
        return await deny(interaction, "That isn't on this server's list.")
    DB.execute("DELETE FROM bad_words WHERE guild_id = ? AND word = ?", (gid, entry))
    DB.commit()
    custom_words[gid].discard(entry)
    await interaction.response.send_message(embed=make_embed(
        "🗑️ Removed", f"||{entry}|| is no longer blocked.", SUCCESS_COLOR), ephemeral=True)


@badword_group.command(name="list", description="Show this server's blocked words (only you see it)")
@app_commands.checks.has_permissions(manage_messages=True)
async def badword_list(interaction: discord.Interaction):
    words = sorted(custom_words[interaction.guild.id])
    text = ""
    for w in words:
        piece = f"||{w}||, "  # spoiler tags so nobody sees them by accident
        if len(text) + len(piece) > 3900:
            text += "…and more"
            break
        text += piece
    embed = make_embed(f"🚫 Blocked words ({len(words)})",
                       text.rstrip(", ") or "No custom words yet. Add some with `/badword add`.")
    embed.set_footer(text=f"Built-in English list: {'ON' if USE_BUILTIN_LIST else 'OFF'}")
    await interaction.response.send_message(embed=embed, ephemeral=True)


bot.tree.add_command(badword_group)


# ───────────────────────── General commands ─────────────────────────
@bot.tree.command(name="ping", description="Check bot latency")
@app_commands.checks.cooldown(1, 5.0, key=lambda i: i.user.id)
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        embed=make_embed("🏓 Pong!", f"Bot latency: `{round(bot.latency * 1000)} ms`"))


@bot.tree.command(name="hello", description="Get a greeting")
@app_commands.describe(name="Who should I greet?")
async def hello(interaction: discord.Interaction, name: str):
    await interaction.response.send_message(
        embed=make_embed(f"👋 Hello, {name}!", "Welcome! Hope you're having an amazing day."))


@bot.tree.command(name="help", description="See what I can do")
async def help_cmd(interaction: discord.Interaction):
    # Built automatically, so new commands always show up here
    lines = [f"**/{cmd.name}** — {cmd.description}"
             for cmd in sorted(bot.tree.get_commands(), key=lambda c: c.name)]
    embed = make_embed("📖 Commands", "\n".join(lines))
    embed.set_footer(text="Made by Dipanjan and Mridusmita")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="8ball", description="Ask the magic 8-ball")
@app_commands.describe(question="Your question")
async def eightball(interaction: discord.Interaction, question: str):
    answers = ["Obviously, not even a question.", "Never, not even in dreams.",
               "Maybe later, but doesn't seem like now.", "Definitely a yes.",
               "Ask again later.", "I wouldn't count on it."]
    embed = make_embed("🎱 Magic 8-Ball")
    embed.add_field(name="Question", value=question, inline=False)
    embed.add_field(name="Answer", value=random.choice(answers), inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="choose", description="Let me pick for you")
@app_commands.describe(options="Separate options with commas")
async def choose(interaction: discord.Interaction, options: str):
    items = [o.strip() for o in options.split(",") if o.strip()]
    if len(items) < 2:
        return await deny(interaction, "Give me at least two options, separated by commas.")
    await interaction.response.send_message(f"🤔 I choose: **{random.choice(items)}**")


@bot.tree.command(name="poll", description="Create a yes/no poll")
@app_commands.describe(question="What should people vote on?")
@app_commands.guild_only()
@app_commands.checks.bot_has_permissions(add_reactions=True)
async def poll(interaction: discord.Interaction, question: str):
    embed = make_embed("📊 Poll", question)
    embed.set_footer(text=f"Asked by {interaction.user.display_name}")
    await interaction.response.send_message(embed=embed)
    message = await interaction.original_response()
    await message.add_reaction("👍")
    await message.add_reaction("👎")


# ───────────────────────── Info commands ─────────────────────────
@bot.tree.command(name="userinfo", description="Info about a member")
@app_commands.describe(member="Which member? (leave empty for yourself)")
@app_commands.guild_only()
async def userinfo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    roles = [r.mention for r in reversed(member.roles[1:])]  # skip @everyone
    embed = make_embed(member.display_name, color=member.color if member.color.value else THEME_COLOR)
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Username", value=str(member))
    embed.add_field(name="ID", value=member.id)
    embed.add_field(name="Joined server",
                    value=discord.utils.format_dt(member.joined_at, "D") if member.joined_at else "Unknown")
    embed.add_field(name="Account created", value=discord.utils.format_dt(member.created_at, "D"))
    embed.add_field(name=f"Roles ({len(roles)})", value=" ".join(roles[:15]) or "None", inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="avatar", description="Show someone's avatar")
@app_commands.describe(user="Whose avatar? (leave empty for yours)")
async def avatar(interaction: discord.Interaction, user: discord.User = None):
    user = user or interaction.user
    embed = make_embed(f"{user.display_name}'s avatar")
    embed.set_image(url=user.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="serverinfo", description="Info about this server")
@app_commands.guild_only()
async def serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    embed = make_embed(g.name)
    if g.icon:
        embed.set_thumbnail(url=g.icon.url)
    embed.add_field(name="Owner", value=f"<@{g.owner_id}>")
    embed.add_field(name="Members", value=g.member_count)
    embed.add_field(name="Created", value=discord.utils.format_dt(g.created_at, "D"))
    embed.add_field(name="Channels", value=f"{len(g.text_channels)} text / {len(g.voice_channels)} voice")
    embed.add_field(name="Roles", value=len(g.roles))
    embed.add_field(name="Boosts", value=g.premium_subscription_count)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="botinfo", description="Stats about me")
async def botinfo(interaction: discord.Interaction):
    uptime = str(discord.utils.utcnow() - bot.start_time).split(".")[0]
    embed = make_embed("🤖 Bot info")
    embed.set_thumbnail(url=bot.user.display_avatar.url)
    embed.add_field(name="Servers", value=len(bot.guilds))
    embed.add_field(name="Latency", value=f"{round(bot.latency * 1000)} ms")
    embed.add_field(name="Uptime", value=uptime)
    embed.add_field(name="discord.py", value=discord.__version__)
    embed.set_footer(text="Made by Dipanjan and Mridusmita")
    await interaction.response.send_message(embed=embed)


# ───────────────────────── Moderation ─────────────────────────
# default_permissions hides the command from people who can't use it;
# has_permissions double-checks; bot_has_permissions checks the bot itself.

@bot.tree.command(name="clear", description="Delete recent messages")
@app_commands.describe(amount="How many messages to delete (1-100)")
@app_commands.guild_only()
@app_commands.default_permissions(manage_messages=True)
@app_commands.checks.has_permissions(manage_messages=True)
@app_commands.checks.bot_has_permissions(manage_messages=True, read_message_history=True)
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"🧹 Deleted {len(deleted)} messages", ephemeral=True)
    await send_log(interaction.guild, make_embed(
        "🧹 Messages cleared",
        f"{interaction.user.mention} deleted {len(deleted)} messages in {interaction.channel.mention}",
        discord.Color.orange()))


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.describe(member="Member to kick", reason="Why?")
@app_commands.guild_only()
@app_commands.default_permissions(kick_members=True)
@app_commands.checks.has_permissions(kick_members=True)
@app_commands.checks.bot_has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if problem := hierarchy_problem(interaction, member):
        return await deny(interaction, problem)
    await interaction.response.defer()
    try:
        await member.send(f"You were kicked from **{interaction.guild.name}**. Reason: {reason}")
    except discord.HTTPException:
        pass  # their DMs are closed
    await member.kick(reason=f"{interaction.user}: {reason}")
    await interaction.followup.send(embed=make_embed(
        "👢 Member kicked", f"{member.mention} was kicked.\n**Reason:** {reason}", SUCCESS_COLOR))
    await mod_log(interaction.guild, "Kick", member, interaction.user, reason)


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.describe(member="Member to ban", reason="Why?", delete_days="Delete their messages from the last N days (0-7)")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.checks.bot_has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member,
              reason: str = "No reason provided", delete_days: app_commands.Range[int, 0, 7] = 0):
    if problem := hierarchy_problem(interaction, member):
        return await deny(interaction, problem)
    await interaction.response.defer()
    try:
        await member.send(f"You were banned from **{interaction.guild.name}**. Reason: {reason}")
    except discord.HTTPException:
        pass
    await member.ban(reason=f"{interaction.user}: {reason}", delete_message_seconds=delete_days * 86400)
    await interaction.followup.send(embed=make_embed(
        "🔨 Member banned", f"{member.mention} was banned.\n**Reason:** {reason}", SUCCESS_COLOR))
    await mod_log(interaction.guild, "Ban", member, interaction.user, reason)


@bot.tree.command(name="unban", description="Unban a user by their ID")
@app_commands.describe(user_id="The user's ID", reason="Why?")
@app_commands.guild_only()
@app_commands.default_permissions(ban_members=True)
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.checks.bot_has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str, reason: str = "No reason provided"):
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user, reason=f"{interaction.user}: {reason}")
    except (ValueError, discord.NotFound):
        return await deny(interaction, "That user doesn't exist or isn't banned.")
    await interaction.response.send_message(embed=make_embed(
        "✅ User unbanned", f"{user} was unbanned.", SUCCESS_COLOR))
    await mod_log(interaction.guild, "Unban", user, interaction.user, reason)


@bot.tree.command(name="timeout", description="Temporarily mute a member")
@app_commands.describe(member="Member to time out", minutes="How long (1 min – 28 days)", reason="Why?")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.checks.bot_has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    if problem := hierarchy_problem(interaction, member):
        return await deny(interaction, problem)
    await member.timeout(datetime.timedelta(minutes=minutes), reason=f"{interaction.user}: {reason}")
    await interaction.response.send_message(embed=make_embed(
        "🔇 Member timed out", f"{member.mention} for **{minutes} min**.\n**Reason:** {reason}", SUCCESS_COLOR))
    await mod_log(interaction.guild, f"Timeout ({minutes} min)", member, interaction.user, reason)


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
@app_commands.describe(member="Member to un-mute")
@app_commands.guild_only()
@app_commands.default_permissions(moderate_members=True)
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.checks.bot_has_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    if problem := hierarchy_problem(interaction, member):
        return await deny(interaction, problem)
    await member.timeout(None, reason=f"Removed by {interaction.user}")
    await interaction.response.send_message(embed=make_embed(
        "🔊 Timeout removed", f"{member.mention} can talk again.", SUCCESS_COLOR))
    await mod_log(interaction.guild, "Timeout removed", member, interaction.user, "—")


@bot.tree.command(name="slowmode", description="Set slowmode for this channel")
@app_commands.describe(seconds="Seconds between messages (0 to turn off, max 21600)")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.checks.bot_has_permissions(manage_channels=True)
async def slowmode(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    await interaction.channel.edit(slowmode_delay=seconds)
    text = "Slowmode turned off." if seconds == 0 else f"Slowmode set to **{seconds}s**."
    await interaction.response.send_message(embed=make_embed("🐢 Slowmode", text, SUCCESS_COLOR))


async def set_lock(interaction, locked):
    channel = interaction.channel
    if not isinstance(channel, discord.TextChannel):
        return await deny(interaction, "This only works in normal text channels.")
    everyone = interaction.guild.default_role
    overwrite = channel.overwrites_for(everyone)
    overwrite.send_messages = False if locked else None
    await channel.set_permissions(everyone, overwrite=overwrite, reason=f"By {interaction.user}")
    title = "🔒 Channel locked" if locked else "🔓 Channel unlocked"
    await interaction.response.send_message(embed=make_embed(title, color=SUCCESS_COLOR))


@bot.tree.command(name="lock", description="Stop everyone from talking in this channel")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.checks.bot_has_permissions(manage_roles=True)
async def lock(interaction: discord.Interaction):
    await set_lock(interaction, True)


@bot.tree.command(name="unlock", description="Let everyone talk in this channel again")
@app_commands.guild_only()
@app_commands.default_permissions(manage_channels=True)
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.checks.bot_has_permissions(manage_roles=True)
async def unlock(interaction: discord.Interaction):
    await set_lock(interaction, False)


# log_handler=None because we set up our own logging above
bot.run(TOKEN, log_handler=None)