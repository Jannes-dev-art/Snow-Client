import os
import io
import sqlite3
import asyncio
from datetime import datetime, timezone

import discord
from dotenv import load_dotenv
load_dotenv()
from discord import app_commands
from discord.ext import commands

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN fehlt. Lege eine .env-Datei an oder setze die Umgebungsvariable.")

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents)
db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

db.execute("""
CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER PRIMARY KEY,
    staff_role_id INTEGER,
    ticket_category_id INTEGER,
    log_channel_id INTEGER,
    autorole_id INTEGER,
    rules_text TEXT,
    voice_trigger_id INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS tickets (
    user_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    opened_at TEXT NOT NULL,
    PRIMARY KEY (user_id, guild_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS pending_tickets (
    user_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, guild_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS invite_uses (
    guild_id INTEGER NOT NULL,
    inviter_id INTEGER NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, inviter_id)
)
""")
db.commit()

invite_cache = {}
temporary_voice_channels = set()


def get_settings(guild_id: int):
    row = db.execute("SELECT * FROM settings WHERE guild_id=?", (guild_id,)).fetchone()
    if row:
        return row
    db.execute("INSERT OR IGNORE INTO settings (guild_id) VALUES (?)", (guild_id,))
    db.commit()
    return db.execute("SELECT * FROM settings WHERE guild_id=?", (guild_id,)).fetchone()


def update_setting(guild_id: int, key: str, value):
    allowed = {
        "staff_role_id", "ticket_category_id", "log_channel_id",
        "autorole_id", "rules_text", "voice_trigger_id"
    }
    if key not in allowed:
        raise ValueError("Ungültige Einstellung")
    db.execute(f"UPDATE settings SET {key}=? WHERE guild_id=?", (value, guild_id))
    db.commit()


def is_staff(member: discord.Member, settings) -> bool:
    role_id = settings["staff_role_id"]
    return bool(role_id and any(role.id == role_id for role in member.roles))


async def refresh_invites(guild: discord.Guild):
    try:
        invites = await guild.invites()
        invite_cache[guild.id] = {inv.code: inv.uses or 0 for inv in invites}
    except (discord.Forbidden, discord.HTTPException):
        invite_cache[guild.id] = {}


async def send_log(guild: discord.Guild, embed: discord.Embed):
    settings = get_settings(guild.id)
    channel_id = settings["log_channel_id"]
    if not channel_id:
        return
    channel = guild.get_channel(channel_id)
    if channel:
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass


class TicketOpenView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Ticket per DM öffnen", style=discord.ButtonStyle.primary,
                       emoji="✉️", custom_id="dm_ticket_open")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild:
            return await interaction.response.send_message("Bitte nutze den Button auf dem Server.", ephemeral=True)
        settings = get_settings(interaction.guild.id)
        if not settings["ticket_category_id"]:
            return await interaction.response.send_message(
                "Das Ticketsystem ist noch nicht eingerichtet. Ein Admin muss zuerst `/ticketkategorie` ausführen.",
                ephemeral=True
            )
        existing = db.execute(
            "SELECT channel_id FROM tickets WHERE user_id=? AND guild_id=?",
            (interaction.user.id, interaction.guild.id)
        ).fetchone()
        if existing:
            return await interaction.response.send_message(
                "Du hast bereits ein offenes Ticket. Schreibe dem Bot per DM.", ephemeral=True
            )
        try:
            await interaction.user.send(
                f"👋 Hallo! Dein Ticket für **{interaction.guild.name}** ist bereit.\n"
                "Schreibe hier einfach deine Nachricht. Deine Nachrichten werden an das Staff-Team weitergeleitet.\n"
                "Zum Schließen schreibe `!close`."
            )
            await interaction.response.send_message(
                "✅ Ich habe dir eine DM geschickt. Antworte dort, um dein Ticket zu starten.",
                ephemeral=True
            )
        except discord.Forbidden:
            await interaction.response.send_message(
                "❌ Ich kann dir keine DM schicken. Aktiviere Direktnachrichten für diesen Server und klicke erneut.",
                ephemeral=True
            )


@bot.event
async def on_ready():
    bot.add_view(TicketOpenView())
    try:
        synced = await bot.tree.sync()
        print(f"Angemeldet als {bot.user} | {len(synced)} Slash-Commands synchronisiert")
    except Exception as exc:
        print(f"Slash-Command Sync fehlgeschlagen: {exc}")
    for guild in bot.guilds:
        await refresh_invites(guild)


@bot.event
async def on_guild_join(guild):
    await refresh_invites(guild)


@bot.event
async def on_member_join(member: discord.Member):
    settings = get_settings(member.guild.id)

    # Autorole
    role_id = settings["autorole_id"]
    if role_id:
        role = member.guild.get_role(role_id)
        if role:
            try:
                await member.add_roles(role, reason="Automatische Begrüßungsrolle")
            except discord.HTTPException:
                pass

    # Invite tracking
    try:
        current = await member.guild.invites()
        before = invite_cache.get(member.guild.id, {})
        used = next((inv for inv in current if (inv.uses or 0) > before.get(inv.code, 0)), None)
        invite_cache[member.guild.id] = {inv.code: inv.uses or 0 for inv in current}
        if used and used.inviter:
            db.execute("""
                INSERT INTO invite_uses (guild_id, inviter_id, uses) VALUES (?, ?, 1)
                ON CONFLICT(guild_id, inviter_id) DO UPDATE SET uses=uses+1
            """, (member.guild.id, used.inviter.id))
            db.commit()
            inviter_text = used.inviter.mention
        else:
            inviter_text = "Unbekannt (z. B. Vanity-URL oder Invite nicht erkennbar)"
    except (discord.Forbidden, discord.HTTPException):
        inviter_text = "Nicht verfügbar – dem Bot fehlt eventuell `Einladungen verwalten`."

    embed = discord.Embed(title="📥 Mitglied beigetreten", color=discord.Color.green())
    embed.add_field(name="Mitglied", value=f"{member.mention} (`{member.id}`)", inline=False)
    embed.add_field(name="Eingeladen von", value=inviter_text, inline=False)
    await send_log(member.guild, embed)


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    # DM-based tickets
    if isinstance(message.channel, discord.DMChannel):
        pending = db.execute(
            "SELECT guild_id FROM pending_tickets WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
            (message.author.id,)
        ).fetchone()
        if pending:
            guild = bot.get_guild(pending["guild_id"])
            settings = get_settings(pending["guild_id"])
            category = guild.get_channel(settings["ticket_category_id"]) if guild and settings["ticket_category_id"] else None
            if guild and isinstance(category, discord.CategoryChannel):
                staff_role = guild.get_role(settings["staff_role_id"]) if settings["staff_role_id"] else None
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
                }
                if staff_role:
                    overwrites[staff_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
                try:
                    channel = await guild.create_text_channel(
                        name=f"ticket-{message.author.name}".lower().replace(" ", "-")[:90],
                        category=category,
                        overwrites=overwrites,
                        topic=f"DM-Ticket von {message.author} ({message.author.id})"
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO tickets (user_id, guild_id, channel_id, opened_at) VALUES (?, ?, ?, ?)",
                        (message.author.id, guild.id, channel.id, datetime.now(timezone.utc).isoformat())
                    )
                    db.execute("DELETE FROM pending_tickets WHERE user_id=? AND guild_id=?", (message.author.id, guild.id))
                    db.commit()
                    await channel.send(
                        f"🎫 **Neues DM-Ticket** von {message.author.mention} (`{message.author.id}`).\n"
                        f"Staff: {staff_role.mention if staff_role else 'Keine Staff-Rolle konfiguriert'}\n"
                        "Antwortet hier, um dem Nutzer per DM zu schreiben."
                    )
                    await channel.send(f"**Nachricht:**\n{message.content[:1800] or '*Keine Textnachricht*'}")
                    for attachment in message.attachments:
                        await channel.send(attachment.url)
                    await message.channel.send("✅ Dein Ticket wurde erstellt. Ab jetzt kannst du hier mit dem Staff-Team schreiben.")
                    return
                except discord.HTTPException as exc:
                    await message.channel.send(f"❌ Ticket konnte nicht erstellt werden: {exc}")
                    return

        rows = db.execute(
            "SELECT guild_id, channel_id FROM tickets WHERE user_id=?",
            (message.author.id,)
        ).fetchall()

        if message.content.strip().lower() == "!close":
            if not rows:
                return await message.channel.send("Du hast kein offenes Ticket.")
            for row in rows:
                guild = bot.get_guild(row["guild_id"])
                staff_channel = guild.get_channel(row["channel_id"]) if guild else None
                if staff_channel:
                    await staff_channel.send(f"🔒 Ticket von {message.author.mention} wurde per DM geschlossen.")
                    transcript_lines = [
                        f"Ticket-Transkript | Server: {guild.name}",
                        f"User: {message.author} ({message.author.id})",
                        f"Export: {datetime.now(timezone.utc).isoformat()}",
                        "-" * 60
                    ]
                    async for msg in staff_channel.history(limit=500, oldest_first=True):
                        stamp = msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
                        transcript_lines.append(f"[{stamp}] {msg.author}: {msg.content}")
                        for attachment in msg.attachments:
                            transcript_lines.append(f"  Anhang: {attachment.url}")
                    settings = get_settings(guild.id)
                    log_channel = guild.get_channel(settings["log_channel_id"]) if settings["log_channel_id"] else None
                    if log_channel:
                        data = "\n".join(transcript_lines).encode("utf-8")
                        await log_channel.send(
                            embed=discord.Embed(
                                title="🔒 Ticket geschlossen",
                                description=f"Ticket von {message.author.mention} wurde per DM geschlossen.",
                                color=discord.Color.red()
                            ),
                            file=discord.File(io.BytesIO(data), filename=f"ticket-{message.author.id}.txt")
                        )
                    try:
                        await staff_channel.delete(reason="Ticket per DM geschlossen")
                    except discord.HTTPException:
                        pass
                db.execute("DELETE FROM tickets WHERE user_id=? AND guild_id=?",
                           (message.author.id, row["guild_id"]))
            db.commit()
            return await message.channel.send("✅ Dein Ticket wurde geschlossen.")

        if not rows and message.content.strip().lower() in {"ticket", "!ticket", "start"}:
            return await message.channel.send(
                "Um ein Ticket zu öffnen, klicke bitte zuerst im Server auf **Ticket per DM öffnen**."
            )

        if rows:
            delivered = False
            for row in rows:
                guild = bot.get_guild(row["guild_id"])
                staff_channel = guild.get_channel(row["channel_id"]) if guild else None
                if not staff_channel:
                    continue
                embed = discord.Embed(
                    title="📩 Neue DM im Ticket",
                    description=message.content[:4000] or "*Keine Textnachricht*",
                    color=discord.Color.blurple(),
                    timestamp=message.created_at
                )
                embed.set_author(name=str(message.author), icon_url=message.author.display_avatar.url)
                if message.attachments:
                    embed.add_field(name="Anhänge", value="\n".join(a.url for a in message.attachments)[:1000], inline=False)
                await staff_channel.send(embed=embed)
                delivered = True
            if delivered:
                await message.add_reaction("✅")
            return

    # Staff messages in ticket channels -> relay to user
    if message.guild:
        ticket = db.execute(
            "SELECT user_id FROM tickets WHERE guild_id=? AND channel_id=?",
            (message.guild.id, message.channel.id)
        ).fetchone()
        if ticket:
            settings = get_settings(message.guild.id)
            if is_staff(message.author, settings):
                user = await bot.fetch_user(ticket["user_id"])
                try:
                    content = message.content[:1900] or "*Staff hat eine Nachricht/Datei gesendet.*"
                    await user.send(f"**Staff – {message.guild.name}:**\n{content}")
                    for attachment in message.attachments:
                        await user.send(attachment.url)
                except discord.HTTPException:
                    await message.reply("❌ Die DM an den Nutzer konnte nicht zugestellt werden.")
                return

    await bot.process_commands(message)


@bot.event
async def on_voice_state_update(member, before, after):
    settings = get_settings(member.guild.id)
    trigger_id = settings["voice_trigger_id"]
    if after.channel and trigger_id and after.channel.id == trigger_id:
        category = after.channel.category
        try:
            channel = await member.guild.create_voice_channel(
                name=f"🔊 {member.display_name}",
                category=category,
                reason="Temporärer Voice-Channel"
            )
            temporary_voice_channels.add(channel.id)
            await member.move_to(channel)
        except discord.HTTPException:
            return

    if before.channel and before.channel.id in temporary_voice_channels:
        if len(before.channel.members) == 0:
            temporary_voice_channels.discard(before.channel.id)
            try:
                await before.channel.delete(reason="Temporärer Voice-Channel ist leer")
            except discord.HTTPException:
                pass


@bot.tree.command(name="staffrolle", description="Legt fest, welche Rolle Tickets sehen und beantworten darf.")
@app_commands.checks.has_permissions(administrator=True)
async def staffrolle(interaction: discord.Interaction, rolle: discord.Role):
    update_setting(interaction.guild_id, "staff_role_id", rolle.id)
    await interaction.response.send_message(f"✅ Staff-Rolle gesetzt: {rolle.mention}", ephemeral=True)


@bot.tree.command(name="ticketkategorie", description="Legt die Kategorie für interne Ticket-Kanäle fest.")
@app_commands.checks.has_permissions(administrator=True)
async def ticketkategorie(interaction: discord.Interaction, kategorie: discord.CategoryChannel):
    update_setting(interaction.guild_id, "ticket_category_id", kategorie.id)
    await interaction.response.send_message(f"✅ Ticket-Kategorie gesetzt: **{kategorie.name}**", ephemeral=True)


@bot.tree.command(name="ticketlogs", description="Legt den Kanal für Ticket- und Serverlogs fest.")
@app_commands.checks.has_permissions(administrator=True)
async def ticketlogs(interaction: discord.Interaction, kanal: discord.TextChannel):
    update_setting(interaction.guild_id, "log_channel_id", kanal.id)
    await interaction.response.send_message(f"✅ Log-Kanal gesetzt: {kanal.mention}", ephemeral=True)


@bot.tree.command(name="ticketpanel", description="Sendet das Ticket-Panel mit DM-Ticket-Button.")
@app_commands.checks.has_permissions(administrator=True)
async def ticketpanel(interaction: discord.Interaction, kanal: discord.TextChannel):
    embed = discord.Embed(
        title="🎫 Support-Tickets",
        description="Du brauchst Hilfe? Klicke auf den Button. Die Unterhaltung mit dem Support läuft anschließend über deine DMs.",
        color=discord.Color.blurple()
    )
    await kanal.send(embed=embed, view=TicketOpenView())
    await interaction.response.send_message("✅ Ticket-Panel wurde gesendet.", ephemeral=True)


@bot.tree.command(name="regeltext", description="Speichert den Regeltext für /regeln.")
@app_commands.checks.has_permissions(administrator=True)
async def regeltext(interaction: discord.Interaction, text: str):
    update_setting(interaction.guild_id, "rules_text", text)
    await interaction.response.send_message("✅ Regeltext gespeichert.", ephemeral=True)


@bot.tree.command(name="regeln", description="Zeigt die gespeicherten Serverregeln.")
async def regeln(interaction: discord.Interaction):
    settings = get_settings(interaction.guild_id)
    rules = settings["rules_text"] or "Es wurden noch keine Regeln eingerichtet. Ein Admin kann `/regeltext` verwenden."
    embed = discord.Embed(title="📜 Serverregeln", description=rules[:4000], color=discord.Color.blurple())
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="autorole", description="Legt die Rolle fest, die neue Mitglieder automatisch erhalten.")
@app_commands.checks.has_permissions(administrator=True)
async def autorole(interaction: discord.Interaction, rolle: discord.Role):
    update_setting(interaction.guild_id, "autorole_id", rolle.id)
    await interaction.response.send_message(f"✅ Auto-Role gesetzt: {rolle.mention}", ephemeral=True)


@bot.tree.command(name="invites", description="Zeigt, wie viele Mitglieder eine Person eingeladen hat.")
async def invites(interaction: discord.Interaction, mitglied: discord.Member = None):
    target = mitglied or interaction.user
    row = db.execute(
        "SELECT uses FROM invite_uses WHERE guild_id=? AND inviter_id=?",
        (interaction.guild_id, target.id)
    ).fetchone()
    count = row["uses"] if row else 0
    await interaction.response.send_message(f"📨 **{target.display_name}** hat laut Bot **{count}** Mitglieder eingeladen.")


@bot.tree.command(name="voice_setup", description="Setzt einen Voice-Kanal als Beitrittskanal für temporäre Räume.")
@app_commands.checks.has_permissions(administrator=True)
async def voice_setup(interaction: discord.Interaction, kanal: discord.VoiceChannel):
    update_setting(interaction.guild_id, "voice_trigger_id", kanal.id)
    await interaction.response.send_message(
        f"✅ {kanal.mention} ist jetzt der Join-to-Create-Kanal. Beim Beitreten wird ein eigener Voice erstellt.",
        ephemeral=True
    )


@bot.tree.command(name="ticket_close", description="Schließt das Ticket, in dem der Befehl ausgeführt wird.")
async def ticket_close(interaction: discord.Interaction):
    if not interaction.guild:
        return await interaction.response.send_message("Nur auf einem Server möglich.", ephemeral=True)
    row = db.execute(
        "SELECT user_id FROM tickets WHERE guild_id=? AND channel_id=?",
        (interaction.guild_id, interaction.channel_id)
    ).fetchone()
    if not row:
        return await interaction.response.send_message("Dies ist kein Ticket-Kanal.", ephemeral=True)
    settings = get_settings(interaction.guild_id)
    if not is_staff(interaction.user, settings) and row["user_id"] != interaction.user.id:
        return await interaction.response.send_message("Dazu hast du keine Berechtigung.", ephemeral=True)

    user = await bot.fetch_user(row["user_id"])
    try:
        await user.send(f"🔒 Dein Ticket auf **{interaction.guild.name}** wurde vom Staff geschlossen.")
    except discord.HTTPException:
        pass
    await interaction.response.send_message("🔒 Ticket wird geschlossen.")
    transcript_lines = [
        f"Ticket-Transkript | Server: {interaction.guild.name}",
        f"User: {user} ({user.id})",
        f"Export: {datetime.now(timezone.utc).isoformat()}",
        "-" * 60
    ]
    async for msg in interaction.channel.history(limit=500, oldest_first=True):
        stamp = msg.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
        transcript_lines.append(f"[{stamp}] {msg.author}: {msg.content}")
        for attachment in msg.attachments:
            transcript_lines.append(f"  Anhang: {attachment.url}")
    data = "\n".join(transcript_lines).encode("utf-8")
    file = discord.File(io.BytesIO(data), filename=f"ticket-{user.id}.txt")
    await send_log(interaction.guild, discord.Embed(
        title="🔒 Ticket geschlossen",
        description=f"Ticket von {user.mention} wurde geschlossen. Transkript angehängt, sofern Log-Kanal gesetzt.",
        color=discord.Color.red()
    ))
    settings = get_settings(interaction.guild_id)
    log_channel = interaction.guild.get_channel(settings["log_channel_id"]) if settings["log_channel_id"] else None
    if log_channel:
        await log_channel.send(file=file)
    db.execute("DELETE FROM tickets WHERE user_id=? AND guild_id=?", (user.id, interaction.guild_id))
    db.commit()
    await interaction.channel.delete(reason="Ticket geschlossen")


async def main():
    await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ Dafür brauchst du Administrator-Rechte."
    else:
        msg = f"❌ Fehler: {error}"
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


