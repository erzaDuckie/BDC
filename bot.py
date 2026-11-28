import asyncio
import json
import logging
import os
import re
from datetime import timedelta
from hmac import compare_digest
from uuid import UUID

import discord
from aiohttp import ClientError, web

from queue_store import REACTIONS, Queue, database_path


log = logging.getLogger(__name__)
NICK_LINE = re.compile(
    r"(?:nick[ _-]*name|nick[ _-]+(?:in[ _-]*game|game)|nick|i\.?g\.?n\.?|"
    r"in[ _-]*game[ _-]+name|nama[ _-]+(?:karakter|char(?:acter)?|in[ _-]*game))"
    r"(?:[ \t]*[:=：–—-][ \t]*|[ \t]+)([\w][\w.-]{0,31})",
    re.IGNORECASE,
)
GAMECP_HOST_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.gamecp\.net")
HISTORY_LOOKBACK = timedelta(hours=24)
HISTORY_POLL_SECONDS = 300


def parse_nickname(content):
    found = {}
    for line in content.splitlines():
        match = NICK_LINE.fullmatch(line.strip())
        if match:
            nick = match.group(1)
            found.setdefault(nick.casefold(), nick)
    return next(iter(found.values())) if len(found) == 1 else None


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


class NicknameBot(discord.Client):
    def __init__(self, queue, channels):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.queue = queue
        self.channels = channels
        self.history_checked_at = {}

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
            if missing:
                log.warning("Channel %s %s perlu izin %s", package.upper(), channel_id, ", ".join(missing))

    async def on_message(self, message):
        self.enqueue_message(message, source="live")

    def enqueue_message(self, message, *, source):
        package = self.channels.get(message.channel.id)
        if not package or message.author.bot or message.webhook_id:
            return False
        nick = parse_nickname(message.content)
        if not nick:
            return False
        queued = self.queue.enqueue(package, nick, str(message.channel.id), str(message.id), str(message.author.id))
        if not queued:
            return False
        job_id, created = queued
        log.info("Antrean %s %s nick=%s job_id=%s channel_id=%s message_id=%s sumber=%s",
            package.upper(), "baru" if created else "digabung", nick, job_id, message.channel.id, message.id, source)
        return True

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
            scanned = added = 0
            try:
                async for message in history.history(limit=None, after=after, before=started_at, oldest_first=True):
                    scanned += 1
                    if message.reactions:
                        continue
                    added += self.enqueue_message(message, source="riwayat")
            except (discord.HTTPException, ClientError, TimeoutError) as exc:
                status = getattr(exc, "status", None)
                log.warning("Riwayat %s channel=%s gagal dibaca (%s), akan dicoba lagi", package.upper(), channel_id,
                    f"HTTP {status}" if status else type(exc).__name__)
                continue
            self.history_checked_at[channel_id] = started_at
            if previous is None or added:
                log.info("Riwayat %s channel=%s dibaca=%s masuk=%s", package.upper(), channel_id, scanned, added)

    async def history_loop(self):
        while True:
            await self.wait_until_ready()
            await self.scan_recent_history()
            await asyncio.sleep(HISTORY_POLL_SECONDS)


async def deliver_reactions(client, queue):
    for item in queue.due_reactions():
        message_id = item["id"]
        message = client.get_partial_messageable(int(item["channel_id"])).get_partial_message(int(message_id))
        try:
            await message.add_reaction(REACTIONS[item["result"]])
        except discord.NotFound:
            log.info("Pesan %s sudah tidak tersedia", message_id)
        except (discord.HTTPException, ClientError, TimeoutError) as exc:
            log.warning("Reaksi untuk %s gagal (%s), akan dicoba lagi", message_id, type(exc).__name__)
            queue.mark_reaction(message_id, retry=True)
            continue
        queue.mark_reaction(message_id)


async def reaction_loop(client, queue):
    while True:
        if client.is_ready():
            await deliver_reactions(client, queue)
        await asyncio.sleep(3)


def create_app(queue, secret, gamecp_host, discord_ready, high_items=None):
    async def health(_request):
        ready = discord_ready()
        return web.json_response({"discord_ready": ready}, status=200 if ready else 503)

    async def package_queue(request):
        if not compare_digest(request.headers.get("X-GCP-Token", "").encode(), secret.encode()):
            return web.json_response({"error": "Unauthorized"}, status=403)
        try:
            data = await request.json()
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
            job, queued = queue.take(package, token)
            if job and package == "high":
                job["selections"] = high_items or {}
            return web.json_response({"job": job, "queued": queued})
        if action == "start":
            ok = queue.start(package, job_id, token)
        else:
            result, detail = data.get("result"), data.get("detail", "")
            if not isinstance(result, str) or result not in (*REACTIONS, "review") or not isinstance(detail, str):
                return web.json_response({"error": "Invalid result"}, status=400)
            ok = queue.finish(package, job_id, token, result, detail[:300])
        return web.json_response({"ok": ok}, status=200 if ok else 409)

    app = web.Application(client_max_size=8192)
    app.router.add_get("/health", health)
    app.router.add_post("/{package:medium|high}/{action:take|start|result}", package_queue)
    return app


async def main():
    discord_token = os.environ["DISCORD_TOKEN"].strip()
    queue_secret = os.environ["GCP_QUEUE_SECRET"].strip()
    channels = package_channels(os.environ)
    high_items = high_selections(os.environ.get("HIGH_ITEM_SELECTIONS", ""))
    gamecp_host = os.environ["GAMECP_HOST"].strip().lower()
    if not discord_token or len(queue_secret) < 32:
        raise ValueError("Isi token Discord dan GCP_QUEUE_SECRET minimal 32 karakter.")
    if not GAMECP_HOST_PATTERN.fullmatch(gamecp_host):
        raise ValueError("GAMECP_HOST harus nama server RZR seperti server.gamecp.net.")

    queue = Queue(database_path())
    async with NicknameBot(queue, channels) as client:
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
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
