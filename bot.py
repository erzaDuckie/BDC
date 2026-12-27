import asyncio
import time
import high_event
import json
import logging
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import timedelta
from hmac import compare_digest
from uuid import UUID

import discord
from aiohttp import ClientError, web
from discord import app_commands

from queue_store import REACTIONS, Queue, database_path


log = logging.getLogger(__name__)
BOT_VERSION = "1.3.3"
NICK_PREFIX = (
    r"(?:nick[ _-]*name|nick[ _-]+(?:in[ _-]*game|game)|nick|i\.?g\.?n\.?|"
    r"in[ _-]*game[ _-]+name|nama[ _-]+(?:karakter|char(?:acter)?|in[ _-]*game))"
    r"(?:[ \t]*[:=：–—-][ \t]*|[ \t]+)"
)
NICK_LINE = re.compile(NICK_PREFIX + r"([\w][\w.-]{0,31})", re.IGNORECASE)
HIGH_NICK_LINE = re.compile(NICK_PREFIX + r"([\w][\w.!?-]{0,31})", re.IGNORECASE)
HIGH_CHOICE_LINE = re.compile(
    r"(mask|booster|boster|bosster|booseter|shieldd|shield|sheild|shiled|shild)"
    r"(?:[ \t]*[:=：][ \t]*|[ \t]+)(.*)", re.IGNORECASE
)
HIGH_RACE_SUFFIX = re.compile(r"\s+(?:bells|bellato|cora|accretia)\s*$", re.IGNORECASE)
HIGH_CHOICE_ALIASES = {
    "mask": {"warrior": "warrior", "warior": "warrior", "wr": "warrior", "ranger": "ranger",
        "rangger": "ranger", "ramger": "ranger", "renger": "ranger", "force": "force",
        "mage": "force", "masklubu+7(force)": "force", "launcher": "launcher", "laucher": "launcher",
        "lau": "launcher", "launcer": "launcher", "lc": "launcher"},
    "booster": {"defense": "defense", "def": "defense", "deff": "defense", "deffense": "defense", "deffend": "defense",
        "avoid": "avoid", "avo": "avoid", "void": "avoid", "miss": "avoid", "hin": "avoid", "hind": "avoid", "hindaran": "avoid",
        "serhind": "avoid", "boostercelestial+7(avoid)": "avoid"},
    "shield": {"warrior": "warrior", "shield": "warrior", "shield+7": "warrior",
        "defense": "warrior", "def": "warrior", "deff": "warrior", "deffense": "warrior", "deffend": "warrior",
        "deff+7": "warrior", "favor+7": "warrior", "shield(deff)": "warrior", "sheild": "warrior",
        "shiled": "warrior", "shild": "warrior", "shielddefense": "warrior",
        "shielddef": "warrior", "shielddeff": "warrior", "ranger": "ranger",
        "sub": "ranger", "subshield": "ranger", "shubshield": "ranger", "subshiled": "ranger", "subshild": "ranger",
        "voidshield": "ranger", "subshieldcelestial": "ranger", "shieldavo": "ranger",
        "shieldranger": "ranger", "avoid": "ranger", "hin": "ranger", "hind": "ranger", "hindaran": "ranger"},
}
HIGH_CHOICE_HELP = {
    "mask": "Warrior, Ranger, Force, atau Launcher",
    "booster": "Defense atau Avoid",
    "shield": "Shield +7 atau SubShield",
}
HIGH_SLASH_OPTIONS = {
    "mask": {"warrior": "Warrior", "ranger": "Ranger", "force": "Force (Cora/Bellato)",
        "launcher": "Launcher (Accretia)"},
    "booster": {"defense": "Defense", "avoid": "Avoid"},
    "shield": {"warrior": "Celestial Shield +7", "ranger": "Celestial SubShield"},
}
HIGH_CLAIM_EXAMPLE = "Nick : NamaKarakter\nMask : ranger\nBooster : avo\nShield : sub"
GAMECP_HOST_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.gamecp\.net")
HISTORY_LOOKBACK = timedelta(hours=24)
HISTORY_POLL_SECONDS = 300


def find_nicknames(lines, pattern):
    found = {}
    for line in lines:
        match = pattern.fullmatch(line.strip())
        if match:
            nick = match.group(1)
            found.setdefault(nick.casefold(), nick)
    return list(found.values())


def parse_nickname(content):
    nicknames = find_nicknames(content.splitlines(), NICK_LINE)
    return nicknames[0] if len(nicknames) == 1 else None


def parse_high_claim(content):
    lines = content.splitlines()
    nicknames = find_nicknames(lines, HIGH_NICK_LINE)
    if len(nicknames) > 1:
        raise ValueError("Kirim satu nickname per pesan.")

    choices = {}
    errors = {}
    for line in lines:
        match = HIGH_CHOICE_LINE.fullmatch(line.strip())
        if not match:
            continue
        field, raw_choice = match.groups()
        field = field.lower()
        if field in ("boster", "bosster", "booseter"):
            field = "booster"
        elif field in ("sheild", "shiled", "shild", "shieldd"):
            field = "shield"
        item_choice = HIGH_RACE_SUFFIX.sub("", raw_choice)
        alias = re.sub(r"[\s_-]+", "", item_choice.casefold())
        requested = {HIGH_CHOICE_ALIASES[field].get(part) for part in alias.split("/")}
        if None in requested:
            errors[field] = f"Pilihan {field.title()} belum diisi atau tidak dikenal. Pilih {HIGH_CHOICE_HELP[field]}."
            continue
        if len(requested) != 1:
            errors[field] = f"Tulis satu pilihan {field.title()} per pesan. Pilih {HIGH_CHOICE_HELP[field]}."
            continue
        choice = requested.pop()
        if field in choices and choices[field] != choice:
            errors[field] = f"Tulis satu pilihan {field.title()} per pesan. Pilih {HIGH_CHOICE_HELP[field]}."
            continue
        choices[field] = choice

    if not nicknames and not choices and not errors:
        return None, None
    missing = [field.title() for field in HIGH_CHOICE_ALIASES if field not in choices and field not in errors]
    if not nicknames:
        missing.insert(0, "Nick")
    if missing:
        errors["missing"] = f"Lengkapi bagian ini: {', '.join(missing)}."
    if errors:
        raise ValueError("\n".join(errors.values()))
    return nicknames[0], choices


def package_channels(env):
    channels = {}
    for package, key, fallback in (
        ("medium", "DISCORD_MEDIUM_CHANNEL_ID", env.get("DISCORD_CHANNEL_ID", "")),
        ("high", "DISCORD_HIGH_CHANNEL_ID", ""),
    ):
        value = (env.get(key) or fallback).strip()
        if not value:
            continue
        channel_id = int(value)
        if channel_id <= 0 or channel_id in channels:
            raise ValueError("ID channel HIGH dan MEDIUM harus valid dan berbeda.")
        channels[channel_id] = package
    if not channels:
        raise ValueError("Isi DISCORD_MEDIUM_CHANNEL_ID atau DISCORD_HIGH_CHANNEL_ID.")
    return channels


def high_selections(raw):
    selections = json.loads(raw or "{}")
    if not isinstance(selections, dict) or len(selections) > 20 or any(
        not key.strip() or len(key) > 64 or not isinstance(value, str) or not value.strip() or len(value) > 200
        for key, value in selections.items()
    ):
        raise ValueError("HIGH_ITEM_SELECTIONS harus JSON object berisi nama field dan label item GameCP.")
    return {key.strip(): value.strip() for key, value in selections.items()}


def parse_admin_ids(raw):
    ids = set()
    for value in raw.split(","):
        value = value.strip()
        if value:
            if not re.fullmatch(r"[0-9]{1,20}", value) or int(value) == 0:
                raise ValueError("ADMIN_IDS harus berisi kumpulan ID Discord yang dipisah koma.")
            ids.add(int(value))
    return ids


class HighClaimModal(discord.ui.Modal, title="Klaim Paket EVENT"):
    def __init__(self, bot):
        super().__init__(timeout=300)
        self.bot = bot
        self.nickname = discord.ui.TextInput(custom_id="nick", min_length=1, max_length=32,
            placeholder="Nickname sesuai GameCP")
        self.add_item(discord.ui.Label(text="Nickname", component=self.nickname))

        self.item_selects = {}
        for field, options in HIGH_SLASH_OPTIONS.items():
            select = discord.ui.Select(custom_id=field, placeholder=f"Pilih {field.title()}",
                options=[discord.SelectOption(label=label, value=value) for value, label in options.items()])
            self.item_selects[field] = select
            self.add_item(discord.ui.Label(text=field.title(), component=select))

    def to_components(self):
        components = super().to_components()
        for label in components:
            component = label["component"]
            # These fields are generated by discord.py but do not belong inside a modal label.
            component.pop("disabled", None)
            component.pop("label", None)
        return components

    async def on_submit(self, interaction: discord.Interaction):
        choices = {field: select.values[0] if len(select.values) == 1 else ""
            for field, select in self.item_selects.items()}
        await self.bot.submit_high_claim(interaction, self.nickname.value, choices)


class NicknameBot(discord.Client):
    def __init__(self, queue, channels, admin_ids=(), *, high_command_name="claimhigh", high_command_description=""):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.queue = queue
        self.channels = channels
        self.admin_ids = frozenset(admin_ids)
        self.history_checked_at = {}
        self.command_tree = app_commands.CommandTree(self)
        high_command_name = high_command_name.strip().removeprefix("/").lower() or "claimhigh"
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", high_command_name):
            log.warning("DISCORD_HIGH_COMMAND_NAME tidak valid. Memakai /claimhigh.")
            high_command_name = "claimhigh"
        high_command_description = high_command_description.strip()
        if len(high_command_description) > 100:
            log.warning("DISCORD_HIGH_COMMAND_DESCRIPTION melebihi 100 karakter. Memakai deskripsi bawaan.")
            high_command_description = ""
        self.high_command = app_commands.Command(
            name=high_command_name, description=high_command_description or "Ajukan klaim paket EVENT Warden.",
            callback=self.claim_high
        )
        self.high_command_synced = False

    async def setup_hook(self):
        self.add_view(high_event.Panel(self))

    async def on_ready(self):
        log.info("Discord siap. Routing channel: %s", self.channels)
        for channel_id, package in self.channels.items():
            channel = self.get_channel(channel_id)
            if not isinstance(channel, (discord.TextChannel, discord.Thread)):
                log.warning("Channel %s %s belum terlihat oleh bot. Cek ID channel dan izin View Channel.",
                    package.upper(), channel_id)
                continue
            member = channel.guild.me
            if member is None:
                continue
            permissions = channel.permissions_for(member)
            missing = [name for name in ("view_channel", "read_message_history", "add_reactions")
                if not getattr(permissions, name)]
            if package == "high":
                send_permission = "send_messages_in_threads" if isinstance(channel, discord.Thread) else "send_messages"
                if not getattr(permissions, send_permission):
                    missing.append(send_permission)
            if missing:
                log.warning("Channel %s %s perlu izin %s", package.upper(), channel_id, ", ".join(missing))
            if package == "high" and not self.high_command_synced:
                self.command_tree.add_command(self.high_command, guild=channel.guild, override=True)
                try:
                    await self.command_tree.sync(guild=channel.guild)
                except (discord.HTTPException, app_commands.CommandSyncFailure) as exc:
                    log.warning("Pendaftaran /%s gagal guild_id=%s (%s)", self.high_command.name,
                        channel.guild.id, type(exc).__name__)
                else:
                    self.high_command_synced = True
                    log.info("/%s terdaftar guild_id=%s channel_id=%s", self.high_command.name,
                        channel.guild.id, channel_id)

    async def claim_high(self, interaction: discord.Interaction):
        if self.channels.get(interaction.channel_id) != "high":
            await interaction.response.send_message(
                f"Gunakan /{self.high_command.name} di channel HIGH.", ephemeral=True
            )
            return
        if self.queue.config("active") or self.queue.config("draft") or getattr(self, "warden_event", False):
            return await high_event.open_form(self, interaction)
        await interaction.response.send_modal(HighClaimModal(self))

    async def submit_high_claim(self, interaction: discord.Interaction, nick: str, choices):
        if self.channels.get(interaction.channel_id) != "high":
            await interaction.response.send_message(
                f"Gunakan /{self.high_command.name} di channel HIGH.", ephemeral=True
            )
            return

        nick = nick.strip()
        if not HIGH_NICK_LINE.fullmatch(f"Nick : {nick}"):
            await interaction.response.send_message("Isi nickname karakter persis seperti di GameCP.", ephemeral=True)
            return
        if any(value not in HIGH_SLASH_OPTIONS[field] for field, value in choices.items()):
            await interaction.response.send_message("Pilih Mask, Booster, dan Shield dari daftar.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        message = await interaction.original_response()
        try:
            job_id, status = self.enqueue_claim("high", nick, interaction.channel_id, message.id,
                interaction.user.id, source="slash", choices=choices)
        except sqlite3.Error:
            log.exception("Antrean /%s gagal message_id=%s", self.high_command.name, message.id)
            await interaction.edit_original_response(content="Klaim belum tercatat. Coba lagi sebentar.")
            return

        result_text = {
            "baru": "Masuk antrean HIGH",
            "digabung": "Mengikuti klaim HIGH yang sudah aktif",
            "pilihan berbeda": "Ditolak. Nickname ini sudah punya klaim HIGH aktif dengan pilihan berbeda",
            "ditolak karena kuota": "Ditolak. Batas klaim Discord tercapai",
        }.get(status, "Klaim HIGH sudah tercatat")
        items = " · ".join(HIGH_SLASH_OPTIONS[field][value] for field, value in choices.items())
        await interaction.edit_original_response(
            content=f"**{result_text}.**\n`{nick}` · {items}" + (f" · #{job_id}" if job_id is not None else "")
        )

    async def on_message(self, message):
        if message.channel.id not in self.channels or message.author.bot or message.webhook_id:
            return
        parts = message.content.split(maxsplit=1)
        if parts and parts[0].lower() in ("!panelhigh", "!panelevent", "!draftevent") and self.channels[message.channel.id] == "high":
            if message.author.id in self.admin_ids:
                if parts[0].lower() == "!draftevent":
                    try:
                        await asyncio.to_thread(high_event.load_catalog, self.queue)
                        reply = "Draf tiga ras siap. Periksa Kelola event sebelum aktivasi."
                    except ValueError as exc:
                        reply = str(exc)
                    await message.channel.send(reply)
                    return
                await message.channel.send("**Klaim Paket EVENT · WARDEN**\nIsi nama karakter sesuai GameCP dan pilih item.",
                                           view=high_event.Panel(self))
            return
        if parts and parts[0].lower() == "!unlockevent" and self.channels[message.channel.id] == "high":
            if message.author.id in self.admin_ids:
                nick = parts[1].strip() if len(parts) > 1 else ""
                if not re.fullmatch(r"[\w][\w.!?-]{0,16}", nick):
                    await message.channel.send("Gunakan !unlockevent NamaKarakter")
                    return
                removed = await asyncio.to_thread(self.queue.unlock_high, nick)
                log.info("Unlock EVENT admin=%s nick=%s removed=%s", message.author.id, nick, removed)
                await message.channel.send("Blokir antrean dicabut. Batas WARDEN tetap berlaku." if removed
                                           else "Karakter ini belum diblokir.")
            return
        if parts and parts[0].lower() == "!resetclaims":
            if message.author.id in self.admin_ids:
                await self.handle_claim_reset(message, parts[1].strip() if len(parts) > 1 else "")
            else:
                log.warning("Reset klaim ditolak user_id=%s channel_id=%s", message.author.id, message.channel.id)
            return
        _status, feedback = self.enqueue_message(message, source="live")
        if feedback:
            try:
                await message.reply(feedback, mention_author=False)
            except (discord.HTTPException, ClientError, TimeoutError) as exc:
                log.warning("Balasan format HIGH gagal message_id=%s (%s)", message.id, type(exc).__name__)

    async def handle_claim_reset(self, message, target):
        user_id = None
        if target.lower() not in ("", "all"):
            match = re.fullmatch(r"(?:<@!?([0-9]{1,20})>|([0-9]{1,20}))", target)
            if match:
                user_id = int(match.group(1) or match.group(2))
        valid = target.lower() in ("", "all") or bool(user_id)
        if valid:
            reset_count = self.queue.reset_claims(str(message.id), str(user_id) if user_id else None)
            if reset_count is not None:
                log.info("Reset klaim admin_id=%s target=%s catatan=%s", message.author.id, user_id or "semua", reset_count)
        else:
            log.warning("Format reset klaim tidak valid admin_id=%s message_id=%s", message.author.id, message.id)
        try:
            await message.add_reaction(REACTIONS["success" if valid else "failed"])
        except (discord.HTTPException, ClientError, TimeoutError) as exc:
            log.warning("Reaksi command reset gagal message_id=%s (%s)", message.id, type(exc).__name__)

    def enqueue_message(self, message, *, source):
        package = self.channels.get(message.channel.id)
        if not package or message.author.bot or message.webhook_id:
            return "bot atau webhook", None
        if not message.content.strip():
            return "konten kosong", None
        choices = None
        if package == "high":
            if self.queue.config("active") or self.queue.config("draft") or getattr(self, "warden_event", False):
                return "panel HIGH", None
            try:
                nick, choices = parse_high_claim(message.content)
            except ValueError as exc:
                return "format HIGH tidak valid", f"{exc}\nKirim ulang klaim HIGH dengan format ini:\n```\n{HIGH_CLAIM_EXAMPLE}\n```"
        else:
            nick = parse_nickname(message.content)
        if not nick:
            return "format lain", None
        _, status = self.enqueue_claim(package, nick, message.channel.id, message.id, message.author.id,
            source=source, choices=choices)
        if status == "pilihan berbeda":
            return status, "Nickname ini sudah punya klaim HIGH aktif dengan pilihan berbeda. Cek klaim sebelumnya bersama GM."
        return status, None

    def enqueue_claim(self, package, nick, channel_id, message_id, user_id, *, source, choices):
        queued = self.queue.enqueue(package, nick, str(channel_id), str(message_id), str(user_id),
            from_history=source == "riwayat", high_choices=choices)
        if not queued:
            return None, "sudah tercatat"
        job_id, status = queued
        if status != "sudah tercatat":
            log.info("Antrean %s %s nick=%s job_id=%s channel_id=%s message_id=%s sumber=%s",
                package.upper(), status, nick, job_id, channel_id, message_id, source)
        return job_id, status

    async def scan_recent_history(self):
        for channel_id, package in self.channels.items():
            started_at = discord.utils.utcnow()
            cutoff = started_at - HISTORY_LOOKBACK
            previous = self.history_checked_at.get(channel_id)
            # Keep a small overlap so Discord snowflake timestamp boundaries never lose a message.
            after = max(cutoff, previous - timedelta(seconds=1)) if previous is not None else cutoff
            channel = self.get_channel(channel_id)
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                member = channel.guild.me
                if member is not None and not channel.permissions_for(member).read_message_history:
                    log.warning("Riwayat %s channel=%s perlu izin Read Message History", package.upper(), channel_id)
                    continue
            history = self.get_partial_messageable(channel_id)
            outcomes = Counter()
            try:
                async for message in history.history(limit=None, after=after, before=started_at, oldest_first=True):
                    outcome = "sudah bereaksi" if message.reactions else self.enqueue_message(message, source="riwayat")[0]
                    outcomes[outcome] += 1
            except (discord.HTTPException, ClientError, TimeoutError) as exc:
                status = getattr(exc, "status", None)
                log.warning("Riwayat %s channel=%s gagal dibaca (%s), akan dicoba lagi", package.upper(), channel_id,
                    f"HTTP {status}" if status else type(exc).__name__)
                continue
            self.history_checked_at[channel_id] = started_at
            if previous is None or outcomes:
                active = self.queue.active_counts(package)
                log.info("Riwayat %s channel=%s dibaca=%s masuk=%s bereaksi=%s tercatat=%s kuota=%s "
                    "konten_kosong=%s format_lain=%s bot_webhook=%s reaksi_dijadwalkan_ulang=%s antre=%s dikerjakan=%s review=%s "
                    "format_high_invalid=%s pilihan_high_berbeda=%s",
                    package.upper(), channel_id, sum(outcomes.values()), outcomes["baru"] + outcomes["digabung"],
                    outcomes["sudah bereaksi"], outcomes["sudah tercatat"], outcomes["ditolak karena kuota"],
                    outcomes["konten kosong"], outcomes["format lain"], outcomes["bot atau webhook"],
                    outcomes["reaksi dijadwalkan ulang"], active.get("pending", 0),
                    active.get("reserved", 0) + active.get("processing", 0), active.get("review", 0),
                    outcomes["format HIGH tidak valid"], outcomes["pilihan berbeda"])

    async def history_loop(self):
        while True:
            await self.wait_until_ready()
            await self.scan_recent_history()
            await asyncio.sleep(HISTORY_POLL_SECONDS)


async def deliver_reactions(client, queue):
    for item in queue.due_reactions():
        message_id = item["id"]
        message = client.get_partial_messageable(int(item["channel_id"])).get_partial_message(int(message_id))
        emoji = REACTIONS[item["result"]]
        try:
            await message.add_reaction(emoji)
        except discord.NotFound:
            log.info("Pesan %s sudah tidak tersedia", message_id)
        except (discord.HTTPException, ClientError, TimeoutError) as exc:
            log.warning("Reaksi untuk %s gagal (%s), akan dicoba lagi", message_id, type(exc).__name__)
            queue.mark_reaction(message_id, retry=True)
            continue
        else:
            log.info("Reaksi %s %s hasil=%s job_id=%s channel_id=%s message_id=%s", item["package"].upper(), emoji,
                item["result"], item["job_id"], item["channel_id"], message_id)
        queue.mark_reaction(message_id)


async def reaction_loop(client, queue):
    while True:
        if client.is_ready():
            await deliver_reactions(client, queue)
        await asyncio.sleep(3)


def create_app(queue, secret, gamecp_host, discord_ready, high_items=None):
    async def health(_request):
        ready = discord_ready()
        return web.json_response({"discord_ready": ready, "bot_version": BOT_VERSION}, status=200 if ready else 503)

    async def package_queue(request):
        if not compare_digest(request.headers.get("X-GCP-Token", "").encode(), secret.encode()):
            return web.json_response({"error": "Unauthorized"}, status=403)
        try:
            data = await request.json()
            if request.match_info["action"] == "catalog":
                if gamecp_host != "warden.gamecp.net" or data.get("gamecp_host") != gamecp_host:
                    raise ValueError("Domain salah")
                try:
                    high_event.capture(queue, data["race"], data["fields"])
                except ValueError as exc:
                    return web.json_response({"error": str(exc)}, status=400)
                return web.json_response({"ok": True})
            token = str(UUID(data["claim_token"], version=None))
            if request.match_info["action"] != "take":
                job_id = data["job_id"]
                if type(job_id) is not int or not 0 < job_id < 2**63:
                    raise ValueError("Invalid job ID")
        except (ValueError, KeyError, TypeError, AttributeError):
            return web.json_response({"error": "Invalid request"}, status=400)

        package, action = request.match_info["package"], request.match_info["action"]
        if action == "take":
            if data.get("gamecp_host") != gamecp_host:
                return web.json_response({"error": f"Domain GameCP harus {gamecp_host}"}, status=422)
            if package == "high" and data.get("supports_high_choices") is not True:
                return web.json_response({"error": "Reload GCP Auto Railway 1.4.0 untuk memproses klaim HIGH"}, status=426)
            if package == "high" and (gamecp_host == "warden.gamecp.net" or queue.config("active") or queue.config("draft")):
                if data.get("event_protocol") != 1:
                    return web.json_response({"error": "Update extension HIGH ke 1.5.0"}, status=426)
                stamp = int(time.time())
                if stamp - (queue.config("pulse") or 0) >= 10:
                    await asyncio.to_thread(queue.configure, "pulse", stamp)
                if not queue.config("active"):
                    return web.json_response({"job": None, "queued": 0})
            job, queued = await asyncio.to_thread(queue.take, package, token)
            if job and package == "high":
                job.setdefault("choices", None)
                if job["choices"] is None:
                    job["selections"] = high_items or {}
            return web.json_response({"job": job, "queued": queued})
        if action == "start":
            owner = data.get("worker_id")
            if owner is not None:
                try:
                    owner = str(UUID(owner))
                except (ValueError, AttributeError, TypeError):
                    return web.json_response({"error": "Invalid worker ID"}, status=400)
            ok = await asyncio.to_thread(queue.start, package, job_id, token, owner)
            if ok:
                log.info("GCP Auto mulai %s job_id=%s", package.upper(), job_id)
        else:
            result, detail = data.get("result"), data.get("detail", "")
            if result == "blocked" and isinstance(detail, str):
                try:
                    owner = str(UUID(data["worker_id"]))
                except (KeyError, ValueError, TypeError, AttributeError):
                    return web.json_response({"error": "Invalid worker ID"}, status=400)
                ok = await asyncio.to_thread(queue.release_unsubmitted, package, job_id, token, owner, detail[:300])
                if ok:
                    log.warning("GameCP tertunda %s job_id=%s kembali ke antrean", package.upper(), job_id)
                return web.json_response({"ok": ok}, status=200 if ok else 409)
            if not isinstance(result, str) or result not in (*REACTIONS, "review") or not isinstance(detail, str):
                return web.json_response({"error": "Invalid result"}, status=400)
            ok = await asyncio.to_thread(queue.finish, package, job_id, token, result, detail[:300],
                                         data.get("claim_count") if gamecp_host == "warden.gamecp.net" else None)
            if ok:
                log.info("Hasil GCP Auto %s job_id=%s status=%s", package.upper(), job_id, result)
        return web.json_response({"ok": ok}, status=200 if ok else 409)

    app = web.Application(client_max_size=65536)
    app.router.add_post("/{package:high}/{action:catalog}", package_queue)
    app.router.add_get("/health", health)
    app.router.add_post("/{package:medium|high}/{action:take|start|result}", package_queue)
    return app


async def main():
    discord_token = os.environ["DISCORD_TOKEN"].strip()
    queue_secret = os.environ["GCP_QUEUE_SECRET"].strip()
    channels = package_channels(os.environ)
    admin_ids = parse_admin_ids(os.environ.get("ADMIN_IDS", ""))
    max_claims = int(os.environ.get("MAX_CLAIM", "1").strip() or "1")
    high_items = high_selections(os.environ.get("HIGH_ITEM_SELECTIONS", ""))
    gamecp_host = os.environ["GAMECP_HOST"].strip().lower()
    if not discord_token or len(queue_secret) < 32:
        raise ValueError("Isi token Discord dan GCP_QUEUE_SECRET minimal 32 karakter.")
    if not GAMECP_HOST_PATTERN.fullmatch(gamecp_host):
        raise ValueError("GAMECP_HOST harus nama server RZR seperti server.gamecp.net.")

    queue = Queue(database_path(), max_claims=max_claims)
    if gamecp_host == "warden.gamecp.net" and "high" in channels.values():
        high_event.seed(queue)
    log.info("Bot v%s commit=%s max_claim=%s admin=%s", BOT_VERSION,
        (os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "lokal")[:12], max_claims, len(admin_ids))
    async with NicknameBot(queue, channels, admin_ids,
            high_command_name=os.environ.get("DISCORD_HIGH_COMMAND_NAME", "claimhigh"),
            high_command_description=os.environ.get("DISCORD_HIGH_COMMAND_DESCRIPTION", "")) as client:
        client.warden_event = gamecp_host == "warden.gamecp.net"
        runner = web.AppRunner(create_app(queue, queue_secret, gamecp_host, client.is_ready, high_items), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", "5678"))).start()
        try:
            async with asyncio.TaskGroup() as group:
                reactions = group.create_task(reaction_loop(client, queue))
                history = group.create_task(client.history_loop())
                try:
                    await client.start(discord_token)
                finally:
                    reactions.cancel()
                    history.cancel()
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    asyncio.run(main())
