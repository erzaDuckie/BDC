import asyncio
import json
import re
import sqlite3
from pathlib import Path
from uuid import uuid4

import discord


def validate(fields):
    if not isinstance(fields, dict) or not 1 <= len(fields) <= 4:
        raise ValueError("Form HIGH harus punya 1–4 dropdown.")
    for name, labels in fields.items():
        if not re.fullmatch(r"[a-zA-Z0-9_]{1,36}\[\d+\]", name):
            raise ValueError("Nama dropdown HIGH tidak didukung.")
        if not isinstance(labels, list) or not 1 <= len(labels) <= 25:
            raise ValueError(f"{name} perlu 1–25 opsi.")
        if any(not isinstance(label, str) or not 1 <= len(label) <= 100
               or label != " ".join(label.split()) for label in labels) or len(set(labels)) != len(labels):
            raise ValueError(f"Label {name} kosong, ganda, tidak normal, atau terlalu panjang.")


def capture(queue, race, fields):
    if race not in ("accretia", "bellato", "cora"):
        raise ValueError("Race tidak terbaca.")
    validate(fields)
    if sum(len(item) + 1 for labels in fields.values() for item in labels) > 5000:
        raise ValueError("Katalog terlalu panjang untuk pratinjau Discord.")
    queue.save_race(race, fields)


def load_catalog(queue):
    catalog = json.loads(Path(__file__).with_name("warden-high.json").read_text(encoding="utf-8"))
    if set(catalog) != {"bellato", "cora", "accretia"}:
        raise ValueError("Katalog tiga ras belum lengkap.")
    for fields in catalog.values():
        validate(fields)
    with queue.transaction() as db:
        row = db.execute("SELECT value FROM high_config WHERE key='draft'").fetchone()
        if row and any(catalog.get(race) != fields for race, fields in json.loads(row[0]).items()):
            raise ValueError("Draf berbeda. Periksa Kelola event dulu sebelum mengosongkan draf.")
        db.execute("INSERT OR REPLACE INTO high_config VALUES ('draft', ?)", (json.dumps(catalog),))


def seed(queue):
    if not queue.config("active") and not queue.config("draft"):
        load_catalog(queue)


class EventForm(discord.ui.Modal, title="Klaim EVENT"):
    def __init__(self, bot, event, race):
        super().__init__(timeout=600)
        self.bot = bot
        self.event = event
        self.race = race
        self.suffix = f" · {race.title()}" if race else ""
        self.title = "Klaim EVENT" + self.suffix
        self.catalog = event["races"][race] if race else next(iter(event["races"].values()))
        self.nick = discord.ui.TextInput(max_length=17, placeholder="Sesuai GameCP")
        self.add_item(discord.ui.Label(text="Nama karakter", component=self.nick))
        self.fields = {}
        for name, labels in self.catalog.items():
            options = [discord.SelectOption(label=event["aliases"].get(label, label), value=str(i))
                       for i, label in enumerate(labels)]
            select = discord.ui.Select(options=options, placeholder="Pilih item")
            self.fields[name] = select
            self.add_item(discord.ui.Label(text=name.removesuffix("[0]").title(), component=select))

    async def on_submit(self, interaction):
        nick = self.nick.value.strip()
        if not re.fullmatch(r"[\w][\w.!?-]{0,16}", nick):
            return await interaction.response.send_message("Periksa nama karakter.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        fields = self.catalog
        items = {key: fields[key][int(select.values[0])] for key, select in self.fields.items()}
        choices = {"event": self.event["version"], "race": self.race, "items": items}
        try:
            job, status = await asyncio.to_thread(self.bot.enqueue_claim, "high", nick, interaction.channel_id,
                f"ui:{interaction.id}", interaction.user.id, source="panel", choices=choices)
            message = {
                "baru": f"Klaim #{job} masuk antrean.",
                "digabung": f"Klaim #{job} sudah masuk antrean.",
                "pilihan berbeda": "Karakter sudah punya klaim aktif dengan pilihan lain.",
                "ditolak karena kuota": "Batas klaim Discord tercapai.",
                "event berubah": "Event berubah. Buka ulang form.",
            }.get(status, "Cek status klaim.")
            if status in ("baru", "digabung"):
                message += f"\n{nick}{self.suffix}\n" + "\n".join(items.values())
        except sqlite3.Error:
            message = "Antrean belum bisa dibaca. Cek status sebelum mencoba lagi."
        await interaction.edit_original_response(content=message, allowed_mentions=discord.AllowedMentions.none())


async def open_form(bot, interaction):
    event = bot.queue.config("active")
    if not event:
        return await interaction.response.send_message("Event belum aktif.", ephemeral=True)
    races = list(event["races"])
    if set(races) == {"accretia", "bellato", "cora"} and all(
            fields == event["races"][races[0]] for fields in event["races"].values()):
        return await interaction.response.send_modal(EventForm(bot, event, None))
    if len(races) == 1:
        return await interaction.response.send_modal(EventForm(bot, event, races[0]))
    view = discord.ui.View(timeout=300)
    select = discord.ui.Select(options=[discord.SelectOption(label=r.title(), value=r) for r in races])

    async def choose(click):
        await click.response.send_modal(EventForm(bot, event, select.values[0]))

    select.callback = choose
    view.add_item(select)
    await interaction.response.send_message("Pilih ras karakter.", view=view, ephemeral=True)


class AliasForm(discord.ui.Modal, title="Label Discord"):
    original = discord.ui.TextInput(label="Nama lengkap item di WARDEN", max_length=100)
    alias = discord.ui.TextInput(label="Nama pendek", max_length=100)

    def __init__(self, draft):
        super().__init__()
        self.draft = draft

    async def on_submit(self, interaction):
        name = self.original.value.strip()
        alias = self.alias.value.strip()
        if not alias or not any(name in labels for fields in self.draft.catalog.values() for labels in fields.values()):
            return await interaction.response.send_message("Periksa nama item dan label.", ephemeral=True)
        self.draft.aliases[name] = alias
        await interaction.response.send_message(f"{name} → {alias}", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


class Preview(discord.ui.View):
    def __init__(self, bot, catalog):
        super().__init__(timeout=600)
        self.bot = bot
        self.catalog = catalog
        self.aliases = {}

    @discord.ui.button(label="Kosongkan draf", style=discord.ButtonStyle.danger)
    async def discard(self, interaction, button):
        ok = await asyncio.to_thread(self.bot.queue.clear_draft, self.catalog)
        message = "Draf dihapus. Baca ulang form untuk tiap ras." if ok else "Draf berubah. Buka pratinjau lagi."
        await interaction.response.edit_message(content=message, view=None)

    @discord.ui.button(label="Ubah label")
    async def rename(self, interaction, button):
        await interaction.response.send_modal(AliasForm(self))

    @discord.ui.button(label="Aktifkan event", style=discord.ButtonStyle.success)
    async def activate(self, interaction, button):
        for fields in self.catalog.values():
            for labels in fields.values():
                if len({self.aliases.get(label, label).casefold() for label in labels}) != len(labels):
                    return await interaction.response.send_message("Ada label ganda.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        event = {"version": uuid4().hex, "races": self.catalog, "aliases": self.aliases}
        try:
            ok = await asyncio.to_thread(self.bot.queue.configure, "active", event, self.catalog)
            msg = "Event aktif." if ok else "Draf berubah. Buka pratinjau lagi."
        except ValueError as exc:
            msg = str(exc)
        await interaction.edit_original_response(content=msg)


class Panel(discord.ui.View):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    async def interaction_check(self, interaction):
        return self.bot.channels.get(interaction.channel_id) == "high"

    @discord.ui.button(label="Klaim EVENT", custom_id="high:claim", style=discord.ButtonStyle.success)
    async def claim(self, interaction, button):
        await self.bot.claim_high(interaction)

    @discord.ui.button(label="Cek status klaim", custom_id="high:status")
    async def status(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        row = await asyncio.to_thread(self.bot.queue.latest_high, interaction.user.id)
        msg = "Belum ada klaim EVENT."
        if row:
            labels = {"pending": "Dalam antrean", "reserved": "Diproses", "processing": "Diproses",
                      "review": "Menunggu verifikasi GM", "success": "Berhasil", "already": "Sudah diklaim",
                      "failed": "Gagal", "not_req": "Syarat belum terpenuhi"}
            msg = f"#{row['id']} · {row['nick']} · {labels[row['result'] or row['state']]}"
            if row["state"] == "review":
                msg += "\nTunggu konfirmasi GM sebelum mencoba lagi."
            elif row["result"] == "failed" and row["detail"].startswith("Ras berbeda."):
                msg += "\nRas yang dipilih berbeda dari ras karakter. Buka Klaim EVENT dan pilih ras yang sesuai."
            elif row["result"] == "failed":
                msg += "\nPeriksa nama karakter dan pilihan item. Hubungi GM jika masih gagal."
        await interaction.edit_original_response(content=msg,
                                                allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Kelola event", custom_id="high:admin")
    async def admin(self, interaction, button):
        if interaction.user.id not in self.bot.admin_ids:
            return await interaction.response.send_message("Khusus admin.", ephemeral=True)
        draft = self.bot.queue.config("draft")
        if not draft:
            return await interaction.response.send_message("Buka detail karakter HIGH di GameCP lalu klik Baca form HIGH di extension.", ephemeral=True)
        embeds = []
        for race, fields in draft.items():
            embed = discord.Embed(title=race.title())
            for key, labels in fields.items():
                chunk = []
                for label in labels:
                    if sum(len(line) + 1 for line in chunk) + len(label) > 1024:
                        embed.add_field(name=key, value="\n".join(chunk), inline=False)
                        chunk = []
                    chunk.append(label)
                embed.add_field(name=key, value="\n".join(chunk), inline=False)
            embeds.append(embed)
        await interaction.response.defer(ephemeral=True, thinking=True)
        for embed in embeds:
            await interaction.followup.send(embed=embed, ephemeral=True)
        await interaction.followup.send(
            "Periksa semua ras. Aktivasi menahan antrean HIGH lama untuk review GM.",
            view=Preview(self.bot, draft), ephemeral=True)
