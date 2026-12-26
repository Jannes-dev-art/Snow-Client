import os
import io
import sqlite3
import asyncio
import random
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
    voice_trigger_id INTEGER,
    giveaway_channel_id INTEGER,
    mod_storage_channel_id INTEGER,
    mod_release_channel_id INTEGER,
    counting_channel_id INTEGER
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
# Add columns when an older database already exists.
try:
    db.execute("ALTER TABLE settings ADD COLUMN giveaway_channel_id INTEGER")
except sqlite3.OperationalError:
    pass
for column in ("mod_storage_channel_id", "mod_release_channel_id", "counting_channel_id"):
    try:
        db.execute(f"ALTER TABLE settings ADD COLUMN {column} INTEGER")
    except sqlite3.OperationalError:
        pass
# Ticket category fields are added safely for existing Railway databases.
for table, column in (("pending_tickets", "ticket_type"), ("tickets", "ticket_type")):
    try:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    except sqlite3.OperationalError:
        pass
db.commit()

db.execute("""
CREATE TABLE IF NOT EXISTS mod_releases (
    release_id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    mod_name TEXT NOT NULL,
    version TEXT NOT NULL,
    minecraft_version TEXT NOT NULL,
    loader TEXT NOT NULL,
    changelog TEXT NOT NULL,
    storage_channel_id INTEGER NOT NULL,
    storage_message_id INTEGER NOT NULL,
    storage_attachment_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    release_channel_id INTEGER NOT NULL,
    release_message_id INTEGER NOT NULL,
    created_at REAL NOT NULL
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS voice_rooms (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL,
    panel_message_id INTEGER,
    created_at TEXT NOT NULL
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS counting_state (
    guild_id INTEGER PRIMARY KEY,
    last_number INTEGER NOT NULL DEFAULT 0,
    last_user_id INTEGER
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS giveaways (
    message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    prize TEXT NOT NULL,
    winners INTEGER NOT NULL,
    ends_at REAL NOT NULL,
    ended INTEGER NOT NULL DEFAULT 0
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS giveaway_entries (
    message_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (message_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS staff_roles (
    guild_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, role_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS autoroles (
    guild_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (guild_id, role_id)
)
""")

# OG role: one configured role per server and a permanent record of the first 25 claims.
db.execute("""
CREATE TABLE IF NOT EXISTS og_role_config (
    guild_id INTEGER PRIMARY KEY,
    role_id INTEGER NOT NULL
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS og_role_claims (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    claimed_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.commit()

invite_cache = {}
temporary_voice_channels = set()
giveaway_task = None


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
        "autorole_id", "rules_text", "voice_trigger_id", "giveaway_channel_id",
        "mod_storage_channel_id", "mod_release_channel_id", "counting_channel_id"
    }
    if key not in allowed:
        raise ValueError("Ungültige Einstellung")
    db.execute(f"UPDATE settings SET {key}=? WHERE guild_id=?", (value, guild_id))
    db.commit()


def get_staff_role_ids(guild_id: int) -> set[int]:
    """Return all configured staff role IDs, including the legacy single-role setting."""
    ids = {int(row["role_id"]) for row in db.execute(
        "SELECT role_id FROM staff_roles WHERE guild_id=?", (guild_id,)
    ).fetchall()}
    legacy = get_settings(guild_id)["staff_role_id"]
    if legacy:
        ids.add(int(legacy))
    return ids


def get_autorole_ids(guild_id: int) -> set[int]:
    """Return all configured autorole IDs, including the legacy single-role setting."""
    ids = {int(row["role_id"]) for row in db.execute(
        "SELECT role_id FROM autoroles WHERE guild_id=?", (guild_id,)
    ).fetchall()}
    legacy = get_settings(guild_id)["autorole_id"]
    if legacy:
        ids.add(int(legacy))
    return ids


def is_staff(member: discord.Member, settings=None) -> bool:
    # Discord roles are identified by their numeric role ID, not by their display name.
    role_ids = get_staff_role_ids(member.guild.id)
    return member.guild_permissions.administrator or any(role.id in role_ids for role in member.roles)


def parse_duration_minutes(minutes: int) -> int:
    return max(1, min(int(minutes), 10080))


class VoiceRoomRenameModal(discord.ui.Modal, title="Voice-Channel umbenennen"):
    name = discord.ui.TextInput(
        label="Neuer Kanalname", placeholder="z. B. Gaming mit Freunden",
        min_length=1, max_length=100
    )

    def __init__(self, channel_id: int):
        super().__init__(timeout=180)
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction):
        channel = interaction.guild.get_channel(self.channel_id) if interaction.guild else None
        if not isinstance(channel, discord.VoiceChannel):
            return await interaction.response.send_message("❌ Dieser Voice-Channel existiert nicht mehr.", ephemeral=True)
        try:
            await channel.edit(name=str(self.name).strip(), reason="Voice-Raum vom Besitzer umbenannt")
            await interaction.response.send_message(f"✅ Kanalname geändert: **{channel.name}**", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ Mir fehlt die Berechtigung, den Kanal umzubenennen.", ephemeral=True)


class VoiceRoomControlView(discord.ui.View):
    """Persistent control panel posted into the voice channel's built-in chat."""
    def __init__(self):
        super().__init__(timeout=None)

    async def _get_room(self, interaction: discord.Interaction):
        room_channel_id = interaction.channel_id
        row = db.execute(
            "SELECT owner_id FROM voice_rooms WHERE channel_id=? AND guild_id=?",
            (room_channel_id, interaction.guild_id)
        ).fetchone()
        if not row:
            await interaction.response.send_message("❌ Dieser temporäre Raum ist nicht mehr registriert.", ephemeral=True)
            return None
        if interaction.user.id != row["owner_id"] and not interaction.user.guild_permissions.manage_channels:
            await interaction.response.send_message("❌ Nur der Besitzer oder ein Moderator kann diesen Raum verwalten.", ephemeral=True)
            return None
        channel = interaction.guild.get_channel(room_channel_id) if interaction.guild else None
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message("❌ Dieser Voice-Channel existiert nicht mehr.", ephemeral=True)
            return None
        return channel

    @discord.ui.button(label="Umbenennen", emoji="✏️", style=discord.ButtonStyle.primary,
                       custom_id="voice_room:rename")
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = await self._get_room(interaction)
        if channel:
            await interaction.response.send_modal(VoiceRoomRenameModal(channel.id))

    @discord.ui.button(label="Sperren", emoji="🔒", style=discord.ButtonStyle.secondary,
                       custom_id="voice_room:lock")
    async def lock(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = await self._get_room(interaction)
        if not channel:
            return
        overwrite = channel.overwrites_for(channel.guild.default_role)
        overwrite.connect = False
        try:
            await channel.set_permissions(channel.guild.default_role, overwrite=overwrite,
                                          reason="Voice-Raum vom Besitzer gesperrt")
            await interaction.response.send_message("🔒 Der Raum ist jetzt gesperrt.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ Mir fehlt die Berechtigung, den Raum zu sperren.", ephemeral=True)

    @discord.ui.button(label="Entsperren", emoji="🔓", style=discord.ButtonStyle.success,
                       custom_id="voice_room:unlock")
    async def unlock(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = await self._get_room(interaction)
        if not channel:
            return
        overwrite = channel.overwrites_for(channel.guild.default_role)
        overwrite.connect = True
        try:
            await channel.set_permissions(channel.guild.default_role, overwrite=overwrite,
                                          reason="Voice-Raum vom Besitzer entsperrt")
            await interaction.response.send_message("🔓 Der Raum ist wieder für alle zugänglich.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ Mir fehlt die Berechtigung, den Raum zu entsperren.", ephemeral=True)

    @discord.ui.button(label="Raum löschen", emoji="🗑️", style=discord.ButtonStyle.danger,
                       custom_id="voice_room:delete")
    async def delete_room(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = await self._get_room(interaction)
        if not channel:
            return
        await interaction.response.send_message("🗑️ Dein temporärer Voice-Raum wird gelöscht.", ephemeral=True)
        db.execute("DELETE FROM voice_rooms WHERE channel_id=?", (channel.id,))
        db.commit()
        try:
            await channel.delete(reason="Voice-Raum vom Besitzer gelöscht")
        except discord.HTTPException:
            pass


class GiveawayView(discord.ui.View):
    def __init__(self, message_id: int):
        super().__init__(timeout=None)
        self.message_id = message_id
        self.add_item(GiveawayEnterButton(message_id))


class GiveawayEnterButton(discord.ui.Button):
    def __init__(self, message_id: int):
        super().__init__(label="Teilnehmen", style=discord.ButtonStyle.success,
                         emoji="🎉", custom_id=f"giveaway_enter:{message_id}")
        self.message_id = message_id

    async def callback(self, interaction: discord.Interaction):
        row = db.execute("SELECT ended FROM giveaways WHERE message_id=?", (self.message_id,)).fetchone()
        if not row or row["ended"]:
            return await interaction.response.send_message("Dieses Giveaway ist bereits beendet.", ephemeral=True)
        try:
            db.execute("INSERT INTO giveaway_entries (message_id, user_id) VALUES (?, ?)",
                       (self.message_id, interaction.user.id))
            db.commit()
            await interaction.response.send_message("🎉 Du nimmst jetzt am Giveaway teil!", ephemeral=True)
        except sqlite3.IntegrityError:
            await interaction.response.send_message("Du bist bereits dabei!", ephemeral=True)


class ModDownloadButton(discord.ui.Button):
    def __init__(self, release_id: int):
        super().__init__(
            label="Download this version",
            style=discord.ButtonStyle.success,
            emoji="⬇️",
            custom_id=f"mod_download:{release_id}"
        )
        self.release_id = release_id

    async def callback(self, interaction: discord.Interaction):
        row = db.execute(
            "SELECT * FROM mod_releases WHERE release_id=? AND guild_id=?",
            (self.release_id, interaction.guild_id)
        ).fetchone()
        if not row:
            return await interaction.response.send_message(
                "❌ This mod release could not be found.", ephemeral=True
            )
        channel = bot.get_channel(row["storage_channel_id"])
        if channel is None:
            try:
                channel = await bot.fetch_channel(row["storage_channel_id"])
            except discord.HTTPException:
                channel = None
        if channel is None:
            return await interaction.response.send_message(
                "❌ The mod storage channel is unavailable. Please contact an administrator.",
                ephemeral=True
            )
        try:
            stored_message = await channel.fetch_message(row["storage_message_id"])
            attachment = next(
                (item for item in stored_message.attachments
                 if item.id == row["storage_attachment_id"]),
                None
            )
            if attachment is None:
                return await interaction.response.send_message(
                    "❌ The stored file could not be found.", ephemeral=True
                )
            file = await attachment.to_file(use_cached=True)
            await interaction.response.send_message(
                content=f"⬇️ **{row['mod_name']} – {row['version']}**",
                file=file,
                ephemeral=True
            )
        except discord.HTTPException:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ Download unavailable right now. Please try again later.",
                    ephemeral=True
                )


class ModDownloadView(discord.ui.View):
    def __init__(self, release_id: int):
        super().__init__(timeout=None)
        self.add_item(ModDownloadButton(release_id))


class ComposeModal(discord.ui.Modal):
    def __init__(self, mode: str):
        super().__init__(title="Leak erstellen" if mode == "leak" else "Nachricht erstellen")
        self.mode = mode
        self.headline = discord.ui.TextInput(label="Überschrift", max_length=250,
                                             placeholder="z. B. Sneak Peek / Ankündigung")
        self.body = discord.ui.TextInput(label="Text", style=discord.TextStyle.paragraph,
                                         max_length=3500, placeholder="Schreibe hier deinen Text ...")
        self.footer = discord.ui.TextInput(label="Zusatz / Quelle (optional)", required=False, max_length=500)
        self.add_item(self.headline)
        self.add_item(self.body)
        self.add_item(self.footer)

    async def on_submit(self, interaction: discord.Interaction):
        if self.mode == "leak":
            embed = discord.Embed(
                title=f"👀・{self.headline.value}",
                description=f"```ansi\n\u001b[1;36m🔒 EXCLUSIVE LEAK\u001b[0m\n```\n{self.body.value}",
                color=discord.Color.from_rgb(30, 190, 210),
                timestamp=discord.utils.utcnow()
            )
            embed.add_field(name="📡 Status", value="**UNCONFIRMED / SNEAK PEEK**", inline=True)
            if self.footer.value:
                embed.add_field(name="📝 Quelle / Hinweis", value=self.footer.value, inline=False)
            embed.set_footer(text="Community Intel • Bitte als Leak behandeln")
        else:
            embed = discord.Embed(title=self.headline.value, description=self.body.value,
                                  color=discord.Color.blurple(), timestamp=discord.utils.utcnow())
            if self.footer.value:
                embed.set_footer(text=self.footer.value)
        await interaction.response.send_message(embed=embed)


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


TICKET_TYPES = {
    "helper": ("🛟 Helper Application", "Bewerbung als Helper"),
    "staff": ("🛡️ Staff Application", "Bewerbung als Staff"),
    "moderator": ("🔨 Moderator Application", "Bewerbung als Moderator"),
    "bug": ("🐛 Bug Report", "Bug melden"),
    "partner": ("🤝 Partner Application", "Partnerschaft anfragen"),
    "media": ("🎥 Media Application", "Media-Bewerbung"),
    "question": ("❓ Question", "Eine Frage stellen"),
    "idea": ("💡 Idea / Suggestion", "Eine Idee oder einen Vorschlag einreichen"),
}


class TicketTypeSelect(discord.ui.Select):
    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        options = [
            discord.SelectOption(label=label, value=key, description=description, emoji=label.split(" ")[0])
            for key, (label, description) in TICKET_TYPES.items()
        ]
        super().__init__(
            placeholder="Wähle den Grund für dein Ticket …",
            min_values=1, max_values=1, options=options,
            custom_id=f"dm_ticket_type_select:{guild_id}"
        )

    async def callback(self, interaction: discord.Interaction):
        guild = bot.get_guild(self.guild_id)
        if guild is None:
            return await interaction.response.send_message("❌ Dieser Server ist momentan nicht erreichbar.")
        settings = get_settings(guild.id)
        if not settings["ticket_category_id"]:
            return await interaction.response.send_message("❌ Das Ticketsystem ist auf diesem Server noch nicht eingerichtet.")
        existing = db.execute(
            "SELECT channel_id FROM tickets WHERE user_id=? AND guild_id=?",
            (interaction.user.id, guild.id)
        ).fetchone()
        if existing:
            return await interaction.response.send_message("Du hast bereits ein offenes Ticket. Schreibe einfach hier in diesen DMs weiter.")
        pending = db.execute(
            "SELECT 1 FROM pending_tickets WHERE user_id=? AND guild_id=?",
            (interaction.user.id, guild.id)
        ).fetchone()
        if pending:
            return await interaction.response.send_message("Du hast bereits eine Ticket-Kategorie ausgewählt. Schreibe jetzt deine Nachricht hier in den DMs.")
        ticket_type = self.values[0]
        label = TICKET_TYPES[ticket_type][0]
        db.execute(
            "INSERT OR REPLACE INTO pending_tickets (user_id, guild_id, created_at, ticket_type) VALUES (?, ?, ?, ?)",
            (interaction.user.id, guild.id, datetime.now(timezone.utc).isoformat(), ticket_type)
        )
        db.commit()
        await interaction.response.send_message(
            f"✅ **{label}** ausgewählt. Schreibe jetzt deine Nachricht hier in den DMs. "
            "Deine Nachricht wird automatisch als Ticket an das Team weitergeleitet. Zum Schließen schreibe `!close`."
        )


class TicketDMView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.add_item(TicketTypeSelect(guild_id))


class TicketGuildSelect(discord.ui.Select):
    def __init__(self, guilds: list[discord.Guild]):
        options = [discord.SelectOption(label=g.name[:100], value=str(g.id), description="Support-Ticket auf diesem Server öffnen") for g in guilds[:25]]
        super().__init__(placeholder="Wähle den Server für dein Ticket …", min_values=1, max_values=1, options=options, custom_id="dm_ticket_guild_select")

    async def callback(self, interaction: discord.Interaction):
        guild_id = int(self.values[0])
        guild = bot.get_guild(guild_id)
        if not guild:
            return await interaction.response.send_message("❌ Dieser Server ist nicht erreichbar.")
        settings = get_settings(guild.id)
        if not settings["ticket_category_id"]:
            return await interaction.response.send_message("❌ Das Ticketsystem ist auf diesem Server noch nicht eingerichtet.")
        await interaction.response.send_message(
            f"🎫 **Support für {guild.name}**\nWähle jetzt deine Ticket-Kategorie:",
            view=TicketDMView(guild.id)
        )


class TicketGuildView(discord.ui.View):
    def __init__(self, guilds: list[discord.Guild]):
        super().__init__(timeout=None)
        if guilds:
            self.add_item(TicketGuildSelect(guilds))


class TicketOpenButton(discord.ui.Button):
    def __init__(self, guild_id: int):
        super().__init__(label="Ticket per DM öffnen", emoji="🎫", style=discord.ButtonStyle.primary,
                         custom_id=f"dm_ticket_open:{guild_id}")
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        guild = bot.get_guild(self.guild_id)
        if guild is None:
            return await interaction.response.send_message("❌ Dieser Server ist momentan nicht erreichbar.", ephemeral=True)
        try:
            await interaction.user.send(
                f"👋 Willkommen beim Support von **{guild.name}**!\n"
                "Wähle unten eine Kategorie aus. Danach läuft die gesamte Unterhaltung hier in deinen DMs.",
                view=TicketDMView(self.guild_id)
            )
            await interaction.response.send_message("✅ Ich habe dir das Ticket-Panel per DM geschickt.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ Deine DMs sind geschlossen. Bitte erlaube Direktnachrichten von Servermitgliedern und versuche es erneut.", ephemeral=True)


class TicketOpenView(discord.ui.View):
    """Public server panel; the actual category selection and conversation happen in DMs."""
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.add_item(TicketOpenButton(guild_id))


class OGRoleClaimView(discord.ui.View):
    """Persistent button for the limited first-25 OG role claim."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="OG-Rolle sichern", style=discord.ButtonStyle.success,
                       emoji="👑", custom_id="royal_bad_boys:claim_og_role")
    async def claim_og_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "❌ Die OG-Rolle kann nur auf dem Server abgeholt werden.", ephemeral=True)

        guild = interaction.guild
        config = db.execute("SELECT role_id FROM og_role_config WHERE guild_id=?",
                            (guild.id,)).fetchone()
        if not config:
            return await interaction.response.send_message(
                "❌ Das OG-Rollen-System wurde noch nicht eingerichtet.", ephemeral=True)
        role = guild.get_role(config["role_id"])
        if role is None:
            return await interaction.response.send_message(
                "❌ Die konfigurierte OG-Rolle existiert nicht mehr. Bitte Admin informieren.", ephemeral=True)
        if role in interaction.user.roles:
            return await interaction.response.send_message(
                "👑 Du hast die OG-Rolle bereits.", ephemeral=True)

        # Reserve a slot atomically so simultaneous clicks cannot exceed 25 claims.
        try:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT 1 FROM og_role_claims WHERE guild_id=? AND user_id=?",
                (guild.id, interaction.user.id)).fetchone()
            if existing:
                db.commit()
                return await interaction.response.send_message(
                    "Du hast deinen OG-Platz bereits beansprucht. Falls dir die Rolle fehlt, melde dich beim Team.",
                    ephemeral=True)
            count = db.execute(
                "SELECT COUNT(*) FROM og_role_claims WHERE guild_id=?", (guild.id,)).fetchone()[0]
            if count >= 25:
                db.rollback()
                return await interaction.response.send_message(
                    "❌ Alle 25 OG-Plätze sind bereits vergeben.", ephemeral=True)
            db.execute(
                "INSERT INTO og_role_claims (guild_id, user_id, claimed_at) VALUES (?, ?, ?)",
                (guild.id, interaction.user.id, datetime.now(timezone.utc).isoformat()))
            db.commit()
        except Exception:
            db.rollback()
            raise

        try:
            await interaction.user.add_roles(role, reason="Einer der ersten 25 OG-Rollen-Claims")
        except discord.Forbidden:
            db.execute("DELETE FROM og_role_claims WHERE guild_id=? AND user_id=?",
                       (guild.id, interaction.user.id))
            db.commit()
            return await interaction.response.send_message(
                "❌ Ich darf diese Rolle nicht vergeben. Bitte prüfe meine Rollenposition und Berechtigungen.",
                ephemeral=True)
        except discord.HTTPException:
            db.execute("DELETE FROM og_role_claims WHERE guild_id=? AND user_id=?",
                       (guild.id, interaction.user.id))
            db.commit()
            return await interaction.response.send_message(
                "❌ Discord konnte die Rolle gerade nicht vergeben. Bitte versuche es erneut.", ephemeral=True)

        claimed = count + 1
        await interaction.response.send_message(
            f"👑 Glückwunsch! Du hast dir die OG-Rolle gesichert. **Platz {claimed}/25**.",
            ephemeral=True)


@bot.tree.command(name="og_panel", description="Richtet die OG-Rolle ein und sendet das Claim-Panel.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(rolle="Die Rolle, die die ersten 25 Mitglieder erhalten",
                       kanal="Textkanal, in den das OG-Panel gesendet wird")
async def og_panel(interaction: discord.Interaction, rolle: discord.Role, kanal: discord.TextChannel):
    if rolle.is_default() or interaction.guild.me is None or rolle >= interaction.guild.me.top_role:
        return await interaction.response.send_message(
            "❌ Diese Rolle kann ich nicht vergeben. Meine Bot-Rolle muss über der OG-Rolle stehen.",
            ephemeral=True)
    db.execute(
        "INSERT INTO og_role_config (guild_id, role_id) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET role_id=excluded.role_id",
        (interaction.guild_id, rolle.id))
    db.commit()

    embed = discord.Embed(
        title="👑 Royal Bad Boys – OG-Rolle",
        description=(f"Sichere dir die **{rolle.name}**!\n\n"
                     "Nur die **ersten 25 Mitglieder**, die auf den Button klicken, erhalten diese Rolle.\n"
                     "Danach ist die Vergabe dauerhaft geschlossen."),
        color=discord.Color.gold())
    embed.set_footer(text="First come, first served · Maximal 25 OG-Mitglieder")
    await kanal.send(embed=embed, view=OGRoleClaimView())
    await interaction.response.send_message(
        f"✅ OG-Panel in {kanal.mention} gesendet. Rolle: {rolle.mention}. "
        "Die ersten 25 erfolgreichen Claims bekommen sie.", ephemeral=True)


@bot.tree.command(name="og_status", description="Zeigt, wie viele OG-Rollenplätze noch frei sind.")
@app_commands.checks.has_permissions(manage_guild=True)
async def og_status(interaction: discord.Interaction):
    config = db.execute("SELECT role_id FROM og_role_config WHERE guild_id=?",
                        (interaction.guild_id,)).fetchone()
    if not config:
        return await interaction.response.send_message(
            "Noch nicht eingerichtet. Nutze `/og_panel`.", ephemeral=True)
    count = db.execute("SELECT COUNT(*) FROM og_role_claims WHERE guild_id=?",
                       (interaction.guild_id,)).fetchone()[0]
    role = interaction.guild.get_role(config["role_id"])
    await interaction.response.send_message(
        f"👑 **OG-Rolle:** {role.mention if role else 'Rolle nicht gefunden'}\n"
        f"**Vergeben:** {count}/25\n**Frei:** {max(0, 25-count)}", ephemeral=True)


@bot.event
async def on_ready():
    global giveaway_task
    bot.add_view(VoiceRoomControlView())
    bot.add_view(OGRoleClaimView())
    configured_ticket_guilds = [g for g in bot.guilds if get_settings(g.id)["ticket_category_id"]]
    if configured_ticket_guilds:
        bot.add_view(TicketGuildView(configured_ticket_guilds))
    for configured_guild in configured_ticket_guilds:
        bot.add_view(TicketOpenView(configured_guild.id))
        bot.add_view(TicketDMView(configured_guild.id))
    try:
        synced = await bot.tree.sync()
        print(f"Angemeldet als {bot.user} | {len(synced)} Slash-Commands synchronisiert")
    except Exception as exc:
        print(f"Slash-Command Sync fehlgeschlagen: {exc}")
    for guild in bot.guilds:
        await refresh_invites(guild)
    for row in db.execute("SELECT message_id FROM giveaways WHERE ended=0").fetchall():
        bot.add_view(GiveawayView(row["message_id"]))
    for row in db.execute("SELECT release_id, release_message_id FROM mod_releases").fetchall():
        bot.add_view(ModDownloadView(row["release_id"]), message_id=row["release_message_id"])
    if giveaway_task is None or giveaway_task.done():
        giveaway_task = bot.loop.create_task(giveaway_watcher())


@bot.event
async def on_guild_join(guild):
    await refresh_invites(guild)


@bot.event
async def on_member_join(member: discord.Member):
    settings = get_settings(member.guild.id)

    # Autorole
    role_ids = get_autorole_ids(member.guild.id)
    roles = [member.guild.get_role(rid) for rid in role_ids]
    roles = [role for role in roles if role and role < member.guild.me.top_role]
    if roles:
        try:
            await member.add_roles(*roles, reason="Automatische Begrüßungsrollen")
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
            "SELECT guild_id, ticket_type FROM pending_tickets WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
            (message.author.id,)
        ).fetchone()
        if pending:
            guild = bot.get_guild(pending["guild_id"])
            settings = get_settings(pending["guild_id"])
            ticket_type = pending["ticket_type"] or "question"
            ticket_label = TICKET_TYPES.get(ticket_type, TICKET_TYPES["question"])[0]
            category = guild.get_channel(settings["ticket_category_id"]) if guild and settings["ticket_category_id"] else None
            if guild and isinstance(category, discord.CategoryChannel):
                staff_role_ids = get_staff_role_ids(guild.id)
                staff_roles = [guild.get_role(role_id) for role_id in staff_role_ids]
                staff_roles = [role for role in staff_roles if role is not None]
                bot_member = guild.me or guild.get_member(bot.user.id)
                overwrites = {
                    guild.default_role: discord.PermissionOverwrite(view_channel=False),
                }
                if bot_member:
                    overwrites[bot_member] = discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True,
                        manage_channels=True, manage_messages=True, attach_files=True,
                        embed_links=True
                    )
                # Every configured staff role receives access to the ticket channel.
                for staff_role in staff_roles:
                    overwrites[staff_role] = discord.PermissionOverwrite(
                        view_channel=True, send_messages=True, read_message_history=True,
                        attach_files=True, embed_links=True
                    )
                try:
                    safe_type = ticket_type.replace("_", "-")
                    safe_user = "".join(ch for ch in message.author.name.lower() if ch.isalnum() or ch == "-")[:40] or str(message.author.id)
                    channel = await guild.create_text_channel(
                        name=f"{safe_type}-{safe_user}"[:95],
                        category=category,
                        overwrites=overwrites,
                        topic=f"{ticket_label} | DM-Ticket von {message.author} ({message.author.id})"
                    )
                    db.execute(
                        "INSERT OR REPLACE INTO tickets (user_id, guild_id, channel_id, opened_at, ticket_type) VALUES (?, ?, ?, ?, ?)",
                        (message.author.id, guild.id, channel.id, datetime.now(timezone.utc).isoformat(), ticket_type)
                    )
                    db.execute("DELETE FROM pending_tickets WHERE user_id=? AND guild_id=?", (message.author.id, guild.id))
                    db.commit()
                    await channel.send(
                        f"🎫 **Neues Ticket: {ticket_label}**\n"
                        f"**Nutzer:** {message.author.mention} (`{message.author.id}`)\n"
                        f"**Staff:** {', '.join(role.mention for role in staff_roles) if staff_roles else 'Keine Staff-Rolle konfiguriert'}\n"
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

        if not rows:
            configured_guilds = [g for g in bot.guilds if get_settings(g.id)["ticket_category_id"]]
            if configured_guilds:
                try:
                    if len(configured_guilds) == 1:
                        target_guild = configured_guilds[0]
                        await message.channel.send(
                            f"👋 Willkommen beim Support von **{target_guild.name}**!\n"
                            "Wähle zuerst eine Ticket-Kategorie aus. Danach kannst du hier direkt mit dem Team schreiben.",
                            view=TicketDMView(target_guild.id)
                        )
                    else:
                        await message.channel.send(
                            "👋 Willkommen beim Support! Wähle zuerst den Server und danach die Ticket-Kategorie:",
                            view=TicketGuildView(configured_guilds)
                        )
                except discord.HTTPException:
                    pass
                return
            return await message.channel.send(
                "❌ Das Ticketsystem ist noch nicht eingerichtet. Bitte kontaktiere die Server-Administration."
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

    # Counting: correct sequence, no consecutive turns by the same user, and reset on mistakes.
    if message.guild:
        settings = get_settings(message.guild.id)
        if settings["counting_channel_id"] and message.channel.id == settings["counting_channel_id"]:
            state = db.execute(
                "SELECT last_number, last_user_id FROM counting_state WHERE guild_id=?",
                (message.guild.id,)
            ).fetchone()
            last_number = int(state["last_number"]) if state else 0
            last_user_id = int(state["last_user_id"]) if state and state["last_user_id"] else None
            expected = last_number + 1
            raw = message.content.strip()
            same_user = last_user_id == message.author.id
            if not raw.isdigit() or int(raw) != expected or same_user:
                db.execute(
                    "INSERT INTO counting_state (guild_id, last_number, last_user_id) VALUES (?, 0, NULL) "
                    "ON CONFLICT(guild_id) DO UPDATE SET last_number=0, last_user_id=NULL",
                    (message.guild.id,)
                )
                db.commit()
                try:
                    await message.add_reaction("❌")
                    reason = "You cannot count twice in a row." if same_user else f"The correct next number was **{expected}**."
                    error_embed = discord.Embed(
                        title="❌ Counting failed!",
                        description=(
                            f"**{message.author.display_name}** broke the counting sequence.\\n"
                            f"{reason}\\n\\nThe count has been reset to **0**. Start again with **1**!"
                        ),
                        color=discord.Color.red()
                    )
                    await message.reply(embed=error_embed, mention_author=False)
                except discord.HTTPException:
                    pass
                return
            db.execute(
                "INSERT INTO counting_state (guild_id, last_number, last_user_id) VALUES (?, ?, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET last_number=excluded.last_number, last_user_id=excluded.last_user_id",
                (message.guild.id, expected, message.author.id)
            )
            db.commit()
            try:
                await message.add_reaction("✅")
            except discord.HTTPException:
                pass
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

    # Join-to-create: create a private room and put its management panel in
    # the voice channel's native text chat (not in a separate text channel).
    if after.channel and trigger_id and after.channel.id == trigger_id:
        category = after.channel.category
        try:
            overwrites = {
                member.guild.default_role: discord.PermissionOverwrite(connect=True, view_channel=True, send_messages=True),
                member: discord.PermissionOverwrite(connect=True, view_channel=True, send_messages=True),
                member.guild.me: discord.PermissionOverwrite(connect=True, view_channel=True, send_messages=True,
                                                             manage_channels=True, move_members=True)
            }
            channel = await member.guild.create_voice_channel(
                name=f"🔊・{member.display_name}"[:100],
                category=category,
                user_limit=0,
                overwrites=overwrites,
                reason="Temporärer Voice-Channel"
            )
            db.execute(
                "INSERT OR REPLACE INTO voice_rooms (channel_id, guild_id, owner_id, created_at) VALUES (?, ?, ?, ?)",
                (channel.id, member.guild.id, member.id, datetime.now(timezone.utc).isoformat())
            )
            db.commit()
            await member.move_to(channel)
            embed = discord.Embed(
                title="🎙️ Dein Voice-Raum",
                description=(
                    f"Hallo {member.mention}! Dieser Chat gehört zu deinem temporären Sprachkanal.\n\n"
                    "Nutze die Schaltflächen, um deinen Raum zu verwalten. "
                    "Das Panel bleibt direkt im Chat dieses Voice-Channels."
                ),
                color=discord.Color.blurple()
            )
            panel = await channel.send(embed=embed, view=VoiceRoomControlView())
            db.execute("UPDATE voice_rooms SET panel_message_id=? WHERE channel_id=?", (panel.id, channel.id))
            db.commit()
        except discord.Forbidden:
            # Keep the bot running; missing channel/chat permissions are visible in the log.
            print(f"Keine Berechtigung zum Erstellen/Verwalten des Voice-Raums in Guild {member.guild.id}")
        except discord.HTTPException as exc:
            print(f"Voice-Raum konnte nicht erstellt werden: {exc}")

    # Delete a temporary room once its last member leaves, including after a bot restart.
    if before.channel:
        room = db.execute("SELECT channel_id FROM voice_rooms WHERE channel_id=?", (before.channel.id,)).fetchone()
        if room and len(before.channel.members) == 0:
            db.execute("DELETE FROM voice_rooms WHERE channel_id=?", (before.channel.id,))
            db.commit()
            try:
                await before.channel.delete(reason="Temporärer Voice-Channel ist leer")
            except discord.HTTPException:
                pass


@bot.tree.command(name="staffrolle", description="Fügt Staff-Rollen hinzu oder entfernt sie.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(aktion=[
    app_commands.Choice(name="Hinzufügen", value="add"),
    app_commands.Choice(name="Entfernen", value="remove"),
    app_commands.Choice(name="Alle anzeigen", value="list")
])
async def staffrolle(interaction: discord.Interaction, aktion: app_commands.Choice[str],
                     rolle: discord.Role = None):
    if aktion.value == "list":
        ids = get_staff_role_ids(interaction.guild_id)
        entries = [
            f"{interaction.guild.get_role(rid).mention} (`{rid}`)"
            for rid in sorted(ids) if interaction.guild.get_role(rid)
        ]
        return await interaction.response.send_message(
            "👮 **Staff-Rollen (Discord-Rollen-IDs):**\n" +
            ("\n".join(entries) if entries else "Keine gesetzt. Nutze `/staffrolle` → Hinzufügen."),
            ephemeral=True)
    if rolle is None:
        return await interaction.response.send_message("Bitte wähle eine Rolle aus.", ephemeral=True)
    if rolle.is_default() or rolle >= interaction.guild.me.top_role:
        return await interaction.response.send_message("Diese Rolle kann der Bot nicht verwalten.", ephemeral=True)
    if aktion.value == "add":
        db.execute("INSERT OR IGNORE INTO staff_roles (guild_id, role_id) VALUES (?, ?)",
                   (interaction.guild_id, rolle.id))
        db.commit()
        msg = f"✅ {rolle.mention} ist jetzt eine Staff-Rolle."
    else:
        db.execute("DELETE FROM staff_roles WHERE guild_id=? AND role_id=?",
                   (interaction.guild_id, rolle.id))
        db.commit()
        if get_settings(interaction.guild_id)["staff_role_id"] == rolle.id:
            update_setting(interaction.guild_id, "staff_role_id", None)
        msg = f"✅ {rolle.mention} wurde aus den Staff-Rollen entfernt."
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="ticketstatus", description="Zeigt Ticket-Kategorie und erkannte Staff-Rollen.")
@app_commands.checks.has_permissions(administrator=True)
async def ticketstatus(interaction: discord.Interaction):
    settings = get_settings(interaction.guild_id)
    category = interaction.guild.get_channel(settings["ticket_category_id"]) if settings["ticket_category_id"] else None
    role_lines = []
    for role_id in sorted(get_staff_role_ids(interaction.guild_id)):
        role = interaction.guild.get_role(role_id)
        role_lines.append(f"{role.mention if role else '`Gelöschte Rolle`'} — ID `{role_id}`")
    embed = discord.Embed(title="🎫 Ticket-System – Status", color=discord.Color.blurple())
    embed.add_field(name="Ticket-Kategorie", value=category.mention if isinstance(category, discord.CategoryChannel) else "Nicht eingerichtet", inline=False)
    embed.add_field(name="Erkannte Staff-Rollen", value="\n".join(role_lines) if role_lines else "Keine Staff-Rollen gesetzt", inline=False)
    embed.set_footer(text="Die Unterhaltung läuft vollständig per DM; intern wird ein privater Staff-Kanal erstellt.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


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


@bot.tree.command(name="ticketpanel", description="Sendet das Ticket-Panel mit Auswahl der Ticket-Kategorie.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(kanal="Textkanal, in den das Ticket-Panel gesendet werden soll")
async def ticketpanel(interaction: discord.Interaction, kanal: discord.TextChannel):
    embed = discord.Embed(
        title="🎫 Support Center",
        description=(
            "Wähle unten aus, worum es bei deinem Ticket geht.\n\n"
            "🛟 **Helper / Staff / Moderator** – Bewerbungen\n"
            "🐛 **Bug Report** – Fehler melden\n"
            "🤝 **Partner** – Partnerschaft anfragen\n"
            "🎥 **Media** – Media-Bewerbung\n"
            "❓ **Question** – Fragen\n"
            "💡 **Idea** – Ideen und Vorschläge\n\n"
            "Klicke auf den Button. Das Kategorie-Panel und die komplette Unterhaltung werden dir per DM geschickt."
        ),
        color=discord.Color.blurple()
    )
    await kanal.send(embed=embed, view=TicketOpenView(interaction.guild_id))
    await interaction.response.send_message("✅ Ticket-Panel wurde gesendet.", ephemeral=True)


@bot.tree.command(name="counting_setup", description="Set the counting channel and reset the count to 0.")
@app_commands.checks.has_permissions(administrator=True)
async def counting_setup(interaction: discord.Interaction, channel: discord.TextChannel):
    update_setting(interaction.guild_id, "counting_channel_id", channel.id)
    db.execute(
        "INSERT INTO counting_state (guild_id, last_number, last_user_id) VALUES (?, 0, NULL) "
        "ON CONFLICT(guild_id) DO UPDATE SET last_number=0, last_user_id=NULL",
        (interaction.guild_id,)
    )
    db.commit()
    embed = discord.Embed(
        title="🔢 Counting starts!",
        description="Count upwards together from **1**. Every correct number gets a ✅ reaction. The same person cannot count twice in a row. Any mistake resets the count to **0**.",
        color=discord.Color.green()
    )
    await channel.send(embed=embed)
    await interaction.response.send_message(f"✅ Counting channel set to {channel.mention}. The next number is **1**.", ephemeral=True)


@bot.tree.command(name="counting_status", description="Show the current counting status.")
@app_commands.checks.has_permissions(administrator=True)
async def counting_status(interaction: discord.Interaction):
    settings = get_settings(interaction.guild_id)
    state = db.execute("SELECT last_number FROM counting_state WHERE guild_id=?", (interaction.guild_id,)).fetchone()
    channel = interaction.guild.get_channel(settings["counting_channel_id"]) if settings["counting_channel_id"] else None
    current = (int(state["last_number"]) + 1) if state else 1
    await interaction.response.send_message(
        f"**Channel:** {channel.mention if channel else 'Not configured'}\n**Next number:** {current}", ephemeral=True
    )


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


@bot.tree.command(name="autorole", description="Verwaltet automatische Rollen für neue Mitglieder.")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(aktion=[
    app_commands.Choice(name="Hinzufügen", value="add"),
    app_commands.Choice(name="Entfernen", value="remove"),
    app_commands.Choice(name="Anzeigen", value="list")
])
async def autorole(interaction: discord.Interaction, aktion: app_commands.Choice[str],
                   rolle: discord.Role = None):
    if aktion.value == "list":
        ids = get_autorole_ids(interaction.guild_id)
        entries = [
            f"{interaction.guild.get_role(rid).mention} (`{rid}`)"
            for rid in sorted(ids) if interaction.guild.get_role(rid)
        ]
        return await interaction.response.send_message(
            "🤖 **Auto-Roles (Discord-Rollen-IDs):**\n" +
            ("\n".join(entries) if entries else "Keine gesetzt. Nutze `/autorole` → Hinzufügen."),
            ephemeral=True)
    if rolle is None:
        return await interaction.response.send_message("Bitte wähle eine Rolle aus.", ephemeral=True)
    if rolle.is_default() or rolle >= interaction.guild.me.top_role:
        return await interaction.response.send_message("Diese Rolle kann der Bot nicht vergeben.", ephemeral=True)
    if aktion.value == "add":
        db.execute("INSERT OR IGNORE INTO autoroles (guild_id, role_id) VALUES (?, ?)",
                   (interaction.guild_id, rolle.id))
        db.commit()
        msg = f"✅ {rolle.mention} wird neuen Mitgliedern automatisch gegeben."
    else:
        db.execute("DELETE FROM autoroles WHERE guild_id=? AND role_id=?",
                   (interaction.guild_id, rolle.id))
        db.commit()
        if get_settings(interaction.guild_id)["autorole_id"] == rolle.id:
            update_setting(interaction.guild_id, "autorole_id", None)
        msg = f"✅ {rolle.mention} wird nicht mehr automatisch vergeben."
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="invites", description="Zeigt, wie viele Mitglieder eine Person eingeladen hat.")
async def invites(interaction: discord.Interaction, mitglied: discord.Member = None):
    target = mitglied or interaction.user
    row = db.execute(
        "SELECT uses FROM invite_uses WHERE guild_id=? AND inviter_id=?",
        (interaction.guild_id, target.id)
    ).fetchone()
    count = row["uses"] if row else 0
    await interaction.response.send_message(f"📨 **{target.display_name}** hat laut Bot **{count}** Mitglieder eingeladen.")


@bot.tree.command(name="voice_setup", description="Wählt den Voice-Trigger; neue Räume erhalten ein Steuerungs-Panel im Voice-Chat.")
@app_commands.checks.has_permissions(administrator=True)
async def voice_setup(interaction: discord.Interaction, kanal: discord.VoiceChannel):
    update_setting(interaction.guild_id, "voice_trigger_id", kanal.id)
    await interaction.response.send_message(
        f"✅ {kanal.mention} ist jetzt der Join-to-Create-Kanal. Beim Beitreten wird ein eigener Voice-Raum erstellt und das Steuerungs-Panel direkt im Chat dieses Voice-Channels gepostet.",
        ephemeral=True
    )



@bot.tree.command(name="nachricht", description="Erstellt eine gestaltete Embed-Nachricht.")
@app_commands.checks.has_permissions(manage_messages=True)
async def nachricht(interaction: discord.Interaction):
    await interaction.response.send_modal(ComposeModal("message"))


@bot.tree.command(name="leak", description="Erstellt eine stylische Leak-/Sneak-Peek-Nachricht.")
@app_commands.checks.has_permissions(manage_messages=True)
async def leak(interaction: discord.Interaction):
    await interaction.response.send_modal(ComposeModal("leak"))


@bot.tree.command(name="giveaway", description="Startet ein Giveaway mit Teilnahme-Button.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(preis="Was kann man gewinnen?", dauer_minuten="Dauer in Minuten (1 bis 10080)",
                       gewinner="Anzahl der Gewinner", kanal="Zielkanal (optional)")
async def giveaway(interaction: discord.Interaction, preis: str, dauer_minuten: app_commands.Range[int, 1, 10080],
                   gewinner: app_commands.Range[int, 1, 10] = 1,
                   kanal: discord.TextChannel = None):
    target = kanal or interaction.channel
    ends_at = discord.utils.utcnow().timestamp() + dauer_minuten * 60
    embed = discord.Embed(
        title="🎉・GIVEAWAY",
        description=f"**Preis:** {preis}\n\nKlicke auf **Teilnehmen**, um dabei zu sein!\n\n"
                    f"**Gewinner:** {gewinner}\n**Endet:** <t:{int(ends_at)}:R>",
        color=discord.Color.gold(), timestamp=discord.utils.utcnow()
    )
    embed.set_footer(text=f"Gestartet von {interaction.user}")
    msg = await target.send(embed=embed)
    db.execute("INSERT INTO giveaways (message_id, guild_id, channel_id, prize, winners, ends_at) VALUES (?, ?, ?, ?, ?, ?)",
               (msg.id, interaction.guild_id, target.id, preis, gewinner, ends_at))
    db.commit()
    await msg.edit(view=GiveawayView(msg.id))
    await interaction.response.send_message(f"✅ Giveaway in {target.mention} gestartet!", ephemeral=True)


@bot.tree.command(name="giveaway_beenden", description="Beendet ein Giveaway sofort.")
@app_commands.checks.has_permissions(manage_guild=True)
async def giveaway_beenden(interaction: discord.Interaction, nachrichten_id: str):
    row = db.execute("SELECT * FROM giveaways WHERE message_id=? AND guild_id=? AND ended=0",
                     (int(nachrichten_id), interaction.guild_id)).fetchone()
    if not row:
        return await interaction.response.send_message("Aktives Giveaway nicht gefunden.", ephemeral=True)
    await finish_giveaway(row)
    await interaction.response.send_message("✅ Giveaway beendet.", ephemeral=True)


async def finish_giveaway(row):
    db.execute("UPDATE giveaways SET ended=1 WHERE message_id=?", (row["message_id"],))
    db.commit()
    entries = [r["user_id"] for r in db.execute(
        "SELECT user_id FROM giveaway_entries WHERE message_id=?", (row["message_id"],)).fetchall()]
    winners = random.sample(entries, min(len(entries), row["winners"])) if entries else []
    channel = bot.get_channel(row["channel_id"])
    if not channel:
        return
    try:
        msg = await channel.fetch_message(row["message_id"])
        embed = msg.embeds[0] if msg.embeds else discord.Embed(title="🎉 Giveaway")
        embed.color = discord.Color.dark_grey()
        embed.add_field(name="🏁 Ergebnis", value=", ".join(f"<@{uid}>" for uid in winners)
                        if winners else "Keine Teilnahmen – kein Gewinner.", inline=False)
        embed.set_footer(text="Giveaway beendet")
        await msg.edit(embed=embed, view=None)
        if winners:
            await channel.send(f"🎉 Glückwunsch {', '.join(f'<@{uid}>' for uid in winners)}! "
                               f"Ihr habt **{row['prize']}** gewonnen.")
        else:
            await channel.send(f"Das Giveaway für **{row['prize']}** ist beendet. Es gab keine Teilnahmen.")
    except discord.HTTPException:
        pass


@bot.tree.command(name="mod_setup", description="Configure the mod storage and release channels.")
@app_commands.checks.has_permissions(administrator=True)
async def mod_setup(interaction: discord.Interaction,
                    storage_channel: discord.TextChannel,
                    release_channel: discord.TextChannel):
    update_setting(interaction.guild_id, "mod_storage_channel_id", storage_channel.id)
    update_setting(interaction.guild_id, "mod_release_channel_id", release_channel.id)
    await interaction.response.send_message(
        "✅ Mod system configured.\\n"
        f"**File storage:** {storage_channel.mention}\\n"
        f"**Release channel:** {release_channel.mention}",
        ephemeral=True
    )


@bot.tree.command(name="mod_upload", description="Upload a Minecraft mod (.jar) and publish a new release.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    file="The mod file (.jar)",
    mod_name="The mod name",
    version="Release version, e.g. 2.1.0",
    minecraft_version="Minecraft version, e.g. 1.21.11",
    loader="Mod loader, e.g. Fabric, Forge or NeoForge",
    changelog="What is new in this version?"
)
async def mod_upload(interaction: discord.Interaction,
                     file: discord.Attachment,
                     mod_name: str,
                     version: str,
                     minecraft_version: str,
                     loader: str,
                     changelog: str):
    settings = get_settings(interaction.guild_id)
    storage_id = settings["mod_storage_channel_id"]
    release_id = settings["mod_release_channel_id"]
    if not storage_id or not release_id:
        return await interaction.response.send_message(
            "❌ The mod system is not configured yet. An administrator must run `/mod_setup` first.",
            ephemeral=True
        )
    if not (1 <= len(mod_name) <= 80 and 1 <= len(version) <= 32
            and 1 <= len(minecraft_version) <= 32 and 1 <= len(loader) <= 24
            and 1 <= len(changelog) <= 1500):
        return await interaction.response.send_message(
            "❌ Invalid field lengths: mod name max. 80, version/Minecraft version max. 32, "
            "loader max. 24 and changelog max. 1500 characters.",
            ephemeral=True
        )
    if not file.filename.lower().endswith(".jar"):
        return await interaction.response.send_message(
            "❌ Please upload a Minecraft mod file with the `.jar` extension.",
            ephemeral=True
        )
    if file.size <= 0:
        return await interaction.response.send_message("❌ The file is empty.", ephemeral=True)
    max_upload = getattr(interaction.guild, "filesize_limit", None)
    if max_upload and file.size > max_upload:
        return await interaction.response.send_message(
            f"❌ The file is too large: **{file.size / 1024 / 1024:.1f} MB**. "
            f"The maximum file size on this server is **{max_upload / 1024 / 1024:.1f} MB**. "
            "Please upload a smaller `.jar` file or increase the server upload limit.", ephemeral=True
        )

    storage_channel = interaction.guild.get_channel(storage_id)
    release_channel = interaction.guild.get_channel(release_id)
    if not isinstance(storage_channel, discord.TextChannel) or not isinstance(release_channel, discord.TextChannel):
        return await interaction.response.send_message(
            "❌ The storage or release channel was deleted or is unavailable. Please run `/mod_setup` again.",
            ephemeral=True
        )

    # Download the slash-command attachment explicitly, then upload the bytes.
    # This avoids Discord's "HTTP 415: failed to get asset" error that can occur
    # when reusing the attachment asset through Attachment.to_file().
    me = interaction.guild.me
    storage_permissions = storage_channel.permissions_for(me)
    if not storage_permissions.send_messages or not storage_permissions.attach_files:
        return await interaction.response.send_message(
            "❌ I need **Send Messages** and **Attach Files** permissions in the storage channel.",
            ephemeral=True
        )

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        file_bytes = await file.read()
        if not file_bytes:
            return await interaction.followup.send(
                "❌ The uploaded file could not be downloaded or is empty. Please upload it again.",
                ephemeral=True
            )

        uploaded_file = discord.File(
            fp=io.BytesIO(file_bytes),
            filename=file.filename,
            description=f"{mod_name} version {version}"
        )
        stored_message = await storage_channel.send(
            content=f"📦 **Mod file:** {mod_name} · **Version:** {version} · "
                    f"**Minecraft:** {minecraft_version} · **Uploaded by:** {interaction.user} (`{interaction.user.id}`)",
            file=uploaded_file
        )
        stored_attachment = stored_message.attachments[0]
        embed = discord.Embed(
            title=f"📦 {mod_name} · v{version}",
            description=f"**Minecraft:** `{minecraft_version}`\n"
                        f"**Loader:** `{loader}`\n"
                        f"**File:** `{file.filename}` · **Size:** {file.size / 1024 / 1024:.2f} MB",
            color=discord.Color.from_rgb(55, 145, 235),
            timestamp=discord.utils.utcnow()
        )
        embed.add_field(name="📝 Changelog", value=changelog, inline=False)
        embed.add_field(name="📚 Versions", value="Older releases remain available through their respective download buttons.", inline=False)
        embed.set_footer(text=f"Release published by {interaction.user}")
        release_message = await release_channel.send(embed=embed)
        cursor = db.execute(
            """INSERT INTO mod_releases
            (guild_id, mod_name, version, minecraft_version, loader, changelog,
             storage_channel_id, storage_message_id, storage_attachment_id,
             filename, file_size, release_channel_id, release_message_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (interaction.guild_id, mod_name, version, minecraft_version, loader, changelog,
             storage_channel.id, stored_message.id, stored_attachment.id,
             stored_attachment.filename, stored_attachment.size,
             release_channel.id, release_message.id, discord.utils.utcnow().timestamp())
        )
        db.commit()
        release_pk = cursor.lastrowid
        await release_message.edit(view=ModDownloadView(release_pk))
        bot.add_view(ModDownloadView(release_pk), message_id=release_message.id)
        await interaction.followup.send(
            f"✅ **{mod_name} v{version}** was saved and published in {release_channel.mention} veröffentlicht.",
            ephemeral=True
        )
    except discord.HTTPException as exc:
        await interaction.followup.send(
            f"❌ Upload/publication failed (HTTP {getattr(exc, 'status', 'unknown')}): "
            f"{getattr(exc, 'text', None) or str(exc)[:300]}. "
            "Check the Discord server file-size limit and the bot's **Send Messages** "
            "and **Attach Files** permissions in the storage channel, then try uploading the JAR again.",
            ephemeral=True
        )


@bot.tree.command(name="mod_versions", description="Show all published versions of a mod.")
@app_commands.describe(mod_name="Name of the mod whose version history you want to view")
async def mod_versions(interaction: discord.Interaction, mod_name: str):
    rows = db.execute(
        """SELECT version, minecraft_version, loader, release_channel_id,
                  release_message_id, created_at
           FROM mod_releases
           WHERE guild_id=? AND lower(mod_name)=lower(?)
           ORDER BY created_at DESC LIMIT 20""",
        (interaction.guild_id, mod_name)
    ).fetchall()
    if not rows:
        return await interaction.response.send_message(
            f"No versions have been published for **{mod_name}** yet.", ephemeral=True
        )
    lines = []
    for row in rows:
        channel = interaction.guild.get_channel(row["release_channel_id"])
        if channel:
            link = f"https://discord.com/channels/{interaction.guild_id}/{row['release_channel_id']}/{row['release_message_id']}"
            lines.append(
                f"• **v{row['version']}** · MC `{row['minecraft_version']}` · `{row['loader']}` "
                f"— [Release & Download]({link})"
            )
        else:
            lines.append(f"• **v{row['version']}** · MC `{row['minecraft_version']}` · `{row['loader']}`")
    embed = discord.Embed(
        title=f"📚 {mod_name} – Version History",
        description="\n".join(lines),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Each version keeps its own download button.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="mod_liste", description="Zeigt die zuletzt veröffentlichten Mods.")
async def mod_liste(interaction: discord.Interaction):
    rows = db.execute(
        """SELECT mod_name, version, minecraft_version, loader, release_channel_id, release_message_id
           FROM mod_releases WHERE guild_id=? ORDER BY created_at DESC LIMIT 15""",
        (interaction.guild_id,)
    ).fetchall()
    if not rows:
        return await interaction.response.send_message("Es wurden noch keine Mods veröffentlicht.", ephemeral=True)
    lines = []
    for row in rows:
        link = f"https://discord.com/channels/{interaction.guild_id}/{row['release_channel_id']}/{row['release_message_id']}"
        lines.append(f"• **{row['mod_name']}** v{row['version']} · MC `{row['minecraft_version']}` · [Download]({link})")
    embed = discord.Embed(title="📦 Mod-Bibliothek", description="\n".join(lines), color=discord.Color.blurple())
    await interaction.response.send_message(embed=embed, ephemeral=True)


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


async def giveaway_watcher():
    await bot.wait_until_ready()
    while not bot.is_closed():
        expired = db.execute("SELECT * FROM giveaways WHERE ended=0 AND ends_at<=?",
                             (discord.utils.utcnow().timestamp(),)).fetchall()
        for row in expired:
            await finish_giveaway(row)
        await asyncio.sleep(15)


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


