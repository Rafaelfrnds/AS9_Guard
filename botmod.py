"""
AS9_Guard — Bot de modération ASSISTÉE par boutons + analyse IA (gpt-oss-120b)
+ mini serveur HTTP/HTML pour Render Web Service / UptimeRobot.
Aucune sanction automatique : le bot détecte, alerte le staff, et c'est le
propriétaire ou un membre de la liste blanche qui décide en cliquant.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Optional

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import tasks

# ===========================================================================
# ⚙️  RÉGLAGES (renseignés via les variables d'environnement Render)
# ===========================================================================

BOT_NAME = "AS9_Guard"

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
_alert_channel_raw = os.getenv("ALERT_CHANNEL_ID", "").strip()
ALERT_CHANNEL_ID = int(_alert_channel_raw) if _alert_channel_raw.isdigit() else 0

# --- Réglages serveur HTTP / HTML (Render Web Service) ---
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0").strip()
_web_port_raw = os.getenv("PORT", "10000").strip()
WEB_PORT = int(_web_port_raw) if _web_port_raw.isdigit() else 10000

# --- Réglages API GPT-OSS 120B (compatible OpenAI Chat Completions) ---
AI_ENABLED = os.getenv("AI_ENABLED", "true").lower() in ("1", "true", "yes", "on")
AI_API_KEY = (os.getenv("GROQ_API_KEY") or os.getenv("AI_API_KEY") or "").strip()
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://api.groq.com/openai/v1").strip()
AI_MODEL = os.getenv("AI_MODEL", "openai/gpt-oss-120b").strip()
AI_TIMEOUT_SECONDS = float(os.getenv("AI_TIMEOUT_SECONDS", "8.0"))
AI_MIN_CONFIDENCE = float(os.getenv("AI_MIN_CONFIDENCE", "0.72"))
AI_COOLDOWN_SECONDS = float(os.getenv("AI_COOLDOWN_SECONDS", "3.0"))

BANNED_WORDS = [
    # --- Abréviations courantes ---
    "ntm", "nik", "nique ta mere", "nique sa mere", "fdp", "tg", "ta gueule",
    "ferme ta gueule", "ftg", "ptn", "pute", "pd", "ctb", "tamer", "tmr",
    "nsm", "ntr", "fils de pute", "filsdepute", "va te faire foutre", "vtff",
    # --- Gros mots / insultes ---
    "putain", "pute", "salope", "salopard", "connard", "connasse", "con", "conne",
    "connerie", "conneries", "encule", "enculer", "enculee", "encules",
    "batard", "batarde", "batards", "merde", "merdeux", "merdeuse", "bordel",
    "foutre", "branleur", "branleuse", "couilles", "couillon", "burne", "burnes",
    "debile", "debiles", "abruti", "abrutie", "abrutis", "cretin", "cretine",
    "cretins", "ordure", "ordures", "pourriture", "pourritures",
    "tapette", "pedale", "gouine", "trouduc", "trou du cul", "chiasse",
    "baiser", "niquer", "nique", "ta mere la pute", "sale chien", "sale chienne",
    "sale merde", "sale race", "raclure", "sous merde", "sous race",
    "bouffon", "bouffonne", "clochard", "clocharde", "fumier", "fumierr",
    "idiot", "idiote", "idiots", "imbecile", "imbeciles", "crevard", "crevarde",
    "mytho", "mange tes morts", "nique tes morts", "casse toi", "casse-toi",
]

MUTE_DURATIONS = [
    ("10 minutes", 10 * 60),
    ("1 heure", 60 * 60),
    ("24 heures", 24 * 60 * 60),
    ("7 jours", 7 * 24 * 60 * 60),
]

BAN_DURATIONS = [
    ("1 jour", 1 * 24 * 60 * 60),
    ("7 jours", 7 * 24 * 60 * 60),
    ("30 jours", 30 * 24 * 60 * 60),
    ("Permanent", None),
]

# ===========================================================================
# FIN DES RÉGLAGES
# ===========================================================================

log = logging.getLogger(BOT_NAME)


def _resolve_data_dir() -> Path:
    env_dir = os.getenv("DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    render_disk = Path("/var/data")
    if render_disk.exists() and os.access(render_disk, os.W_OK):
        return render_disk / "as9_guard"
    return Path(__file__).resolve().parent / "data"


DATA_DIR = _resolve_data_dir()
TEMPBANS_FILE = DATA_DIR / "tempbans.json"
WHITELIST_FILE = DATA_DIR / "whitelist.json"

PERMISSIONS = {
    "mute": "moderate_members",
    "kick": "kick_members",
    "ban": "ban_members",
    "delete": "manage_messages",
}
NOMS_PERMISSIONS = {
    "moderate_members": "Exclure temporairement des membres",
    "kick_members": "Expulser des membres",
    "ban_members": "Bannir des membres",
    "manage_messages": "Gérer les messages",
}


# ===========================================================================
# 0) OUTILS JSON
# ===========================================================================
def lire_json(chemin: Path, defaut):
    try:
        return json.loads(chemin.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return defaut


def ecrire_json(chemin: Path, donnees) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    chemin.write_text(json.dumps(donnees, indent=2), encoding="utf-8")


# ===========================================================================
# 1) DÉTECTION DES INSULTES / MOTS INTERDITS + ANALYSE IA (GPT-OSS 120B)
# ===========================================================================
LEET = str.maketrans({
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t",
    "@": "a", "$": "s", "!": "i", "|": "i", "€": "e", "*": "",
})
RE_REPETES = re.compile(r"(.)\1+")
RE_LETTRES_ESPACEES = re.compile(r"(?<!\w)(?:\w[\s.\-_*]+){2,}\w(?!\w)")
RE_INSULTES_PATTERNS = [
    ("attaque 't'es un(e)...'", re.compile(r"\b(?:t\s*es|tu\s+es|c\s*est)\s+(?:un|une|vraiment\s+un|vraiment\s+une)\s+(?:gros|sale|petit|vrai)\s+\w{3,}")),
    ("attaque 'espèce de...'", re.compile(r"\bespece\s+de\s+\w{3,}")),
    ("attaque 'va te...'", re.compile(r"\bva\s+te\s+(?:faire\s+\w+|cacher|pendre|mourir|niquer)\b")),
    ("attaque 'ta mère...'", re.compile(r"\b(?:ta\s+mere|ta\s+maman|sa\s+mere|tes\s+morts)\b")),
]


def normaliser(texte: str) -> str:
    texte = unicodedata.normalize("NFKD", texte)
    texte = "".join(c for c in texte if not unicodedata.combining(c))
    return texte.casefold()


def _reduire(texte: str) -> str:
    return RE_REPETES.sub(r"\1", texte.translate(LEET))


def variantes(texte: str) -> list[str]:
    norm = normaliser(texte)
    collees = RE_LETTRES_ESPACEES.sub(lambda m: re.sub(r"[\s.\-_*]+", "", m.group()), norm)
    return list({_reduire(norm), _reduire(collees)})


def compiler_mots(mots: list[str]) -> list[tuple[str, re.Pattern]]:
    resultat = []
    vus = set()
    for mot in mots:
        norm = _reduire(normaliser(mot)).strip()
        if not norm or norm in vus:
            continue
        vus.add(norm)
        corps = r"\s+".join(re.escape(p) for p in norm.split())
        resultat.append((mot, re.compile(rf"(?<!\w){corps}(?!\w)")))
    return resultat


MOTS_COMPILES = compiler_mots(BANNED_WORDS)


def detecter_mots(texte: str) -> list[str]:
    versions = variantes(texte)
    trouves: list[str] = []

    for mot, regex in MOTS_COMPILES:
        if any(regex.search(v) for v in versions):
            if mot not in trouves:
                trouves.append(mot)

    for libelle, regex in RE_INSULTES_PATTERNS:
        if any(regex.search(v) for v in versions):
            etiquette = f"insulte ({libelle})"
            if etiquette not in trouves:
                trouves.append(etiquette)

    return trouves


@dataclass
class AnalyseIA:
    flagged: bool
    confidence: float
    motif: str


async def analyser_avec_gpt_120b(session: aiohttp.ClientSession, texte: str) -> Optional[AnalyseIA]:
    if not AI_ENABLED or not AI_API_KEY:
        return None

    url = f"{AI_BASE_URL.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {AI_API_KEY}",
        "Content-Type": "application/json",
    }
    system_prompt = (
        "Tu es un assistant de détection d'insultes pour modérateurs humains sur Discord. "
        "Analyse le message et indique UNIQUEMENT s'il contient des insultes directes ou indirectes, "
        "gros mots, attaques personnelles, dénigrement méchant, harcèlement ou insultes déguisées "
        "(fautes volontaires, symboles, lettres espacées, argot). "
        "N'invente pas de problème sur un message normal, amical ou un simple débat sans insulte. "
        "Réponds strictement en JSON valide : "
        '{"flagged": true/false, "confidence": 0.0_a_1.0, "reason": "courte raison en français"}'
    )
    payload = {
        "model": AI_MODEL,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": texte[:1500]},
        ],
    }

    try:
        timeout = aiohttp.ClientTimeout(total=AI_TIMEOUT_SECONDS)
        async with session.post(url, headers=headers, json=payload, timeout=timeout) as resp:
            if resp.status != 200:
                log.warning("Erreur API IA (%s) : %s", resp.status, await resp.text())
                return None
            data = await resp.json()
            raw = data["choices"][0]["message"]["content"]
            parsed = json.loads(raw)
            flagged = bool(parsed.get("flagged", False))
            conf = float(parsed.get("confidence", 0.0))
            reason = str(parsed.get("reason", "Insulte / gros mot détecté par l'IA")).strip()
            if flagged and conf >= AI_MIN_CONFIDENCE:
                return AnalyseIA(flagged=True, confidence=conf, motif=f"🤖 IA ({conf:.0%}) — {reason}")
            return AnalyseIA(flagged=False, confidence=conf, motif=reason)
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, IndexError, ValueError, json.JSONDecodeError):
        log.exception("Échec de l'appel à gpt-oss-120b")
        return None


# ===========================================================================
# 2) LISTE BLANCHE + BANS TEMPORAIRES
# ===========================================================================
def wl_ids(guild_id: int) -> set[int]:
    return set(lire_json(WHITELIST_FILE, {}).get(str(guild_id), []))


def wl_sauver(guild_id: int, ids: set[int]) -> None:
    donnees = lire_json(WHITELIST_FILE, {})
    donnees[str(guild_id)] = sorted(ids)
    ecrire_json(WHITELIST_FILE, donnees)


def est_immunise(guild: discord.Guild, user_id: int) -> bool:
    return user_id == guild.owner_id or user_id in wl_ids(guild.id)


def ajouter_tempban(guild_id: int, user_id: int, expire_ts: float) -> None:
    entrees = [
        e for e in lire_json(TEMPBANS_FILE, [])
        if not (e["guild_id"] == guild_id and e["user_id"] == user_id)
    ]
    entrees.append({"guild_id": guild_id, "user_id": user_id, "expires_at": expire_ts})
    ecrire_json(TEMPBANS_FILE, entrees)


# ===========================================================================
# 3) OUTILS : vérifications, MP, mise à jour de l'alerte
# ===========================================================================
@dataclass
class Cible:
    uid: int
    cid: int
    alerte: discord.Message


async def recuperer_membre(guild: discord.Guild, uid: int) -> discord.Member | None:
    membre = guild.get_member(uid)
    if membre:
        return membre
    try:
        return await guild.fetch_member(uid)
    except discord.NotFound:
        return None


def verifier(
    guild: discord.Guild,
    moderateur: discord.Member,
    action: str,
    cible_id: int | None = None,
    cible: discord.Member | None = None,
) -> str | None:
    if not est_immunise(guild, moderateur.id):
        return "❌ Seuls le **propriétaire du serveur** et les membres de la **liste blanche** peuvent utiliser ces boutons."

    perm = PERMISSIONS[action]
    if not getattr(guild.me.guild_permissions, perm):
        return f"❌ Il me manque la permission **{NOMS_PERMISSIONS[perm]}** sur ce serveur."

    if cible_id is not None:
        if cible_id == guild.me.id:
            return "❌ Je ne peux pas me sanctionner moi-même."
        if est_immunise(guild, cible_id):
            return "❌ Cette personne est **immunisée** (propriétaire du serveur ou liste blanche)."
        if cible is not None and cible.top_role >= guild.me.top_role:
            return (
                "❌ Le rôle le plus haut de cette personne est **égal ou supérieur au mien**. "
                "Place le rôle du bot au-dessus dans *Paramètres du serveur → Rôles*."
            )
    return None


def contenu_depuis_alerte(alerte: discord.Message) -> str:
    if not alerte.embeds:
        return "(contenu indisponible)"
    desc = alerte.embeds[0].description or ""
    lignes = []
    for ligne in desc.splitlines():
        if ligne.startswith("> "):
            lignes.append(ligne[2:])
    if lignes:
        return "\n".join(lignes).replace("`\u200b``", "```")
    desc = desc.removeprefix("```\n").removesuffix("\n```")
    return desc.replace("`\u200b``", "```")


def vue_restante(alerte: discord.Message, retirer: set[str]) -> discord.ui.View:
    vue = discord.ui.View(timeout=None)
    for rangee in alerte.components:
        for c in getattr(rangee, "children", []):
            custom_id = getattr(c, "custom_id", None) or ""
            if not custom_id.startswith("mod:"):
                continue
            _, action, uid, cid, mid = custom_id.split(":")
            if action not in retirer:
                vue.add_item(ModButton(action, int(uid), int(cid), int(mid)))
    return vue


async def mettre_a_jour_alerte(
    alerte: discord.Message,
    titre: str,
    texte: str,
    moderateur: discord.abc.User,
    retirer: set[str],
    gris: bool = False,
) -> None:
    try:
        try:
            alerte = await alerte.channel.fetch_message(alerte.id)
        except discord.HTTPException:
            pass
        embed = alerte.embeds[0].copy()
        if gris:
            embed.colour = 0x4B5563
        embed.add_field(
            name=titre,
            value=f"{texte} • par {moderateur.mention} (<t:{int(time.time())}:R>)",
            inline=False,
        )
        await alerte.edit(embed=embed, view=vue_restante(alerte, retirer))
    except discord.HTTPException:
        log.exception("Impossible de mettre à jour l'alerte")


async def envoyer_mp(
    client: discord.Client,
    guild: discord.Guild,
    cible: Cible,
    membre: discord.Member | None,
    sanction: str,
    contenu: str,
) -> discord.Message | None:
    try:
        user = membre or await client.fetch_user(cible.uid)
        salon = guild.get_channel_or_thread(cible.cid)
        if len(contenu) > 900:
            contenu = contenu[:900] + "\n[…tronqué]"
        contenu = contenu.replace("```", "`\u200b``")

        embed = discord.Embed(
            title=f"🛡️ Modération • {guild.name}",
            colour=0xEF4444,
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Sanction appliquée", value=sanction, inline=False)
        embed.add_field(name="Salon concerné", value=f"`#{salon.name}`" if salon else "`Salon inconnu`", inline=True)
        embed.add_field(name="Extrait du message", value=f"> {contenu.replace(chr(10), chr(10) + '> ')}", inline=False)
        embed.set_footer(text="Notification envoyée par l'équipe de modération")
        return await user.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        return None


async def appliquer(
    interaction: discord.Interaction,
    action: str,
    cible: Cible,
    label: str = "",
    secondes: int | None = None,
) -> str:
    guild = interaction.guild
    mod = interaction.user
    membre = await recuperer_membre(guild, cible.uid)

    if action in ("mute", "kick") and membre is None:
        return "❌ Ce membre n'est plus sur le serveur."

    erreur = verifier(guild, mod, action, cible.uid, membre)
    if erreur:
        return erreur

    expire = None
    if action == "mute":
        sanction = f"🔇 **Mute** (`{label}`)"
        resume = f"🔇 Mute **`{label}`**"
    elif action == "kick":
        sanction = "👢 **Exclusion** du serveur"
        resume = "👢 Membre **exclu**"
    elif secondes:
        expire = time.time() + secondes
        sanction = f"🔨 **Ban temporaire** (`{label}`) — fin le <t:{int(expire)}:f>"
        resume = f"🔨 Ban **`{label}`** (<t:{int(expire)}:R>)"
    else:
        sanction = "🔨 **Ban permanent**"
        resume = "🔨 Ban **permanent**"

    mp = await envoyer_mp(interaction.client, guild, cible, membre, sanction, contenu_depuis_alerte(cible.alerte))

    raison = f"Modération assistée • par {mod} ({mod.id})"
    try:
        if action == "mute":
            await membre.timeout(timedelta(seconds=secondes), reason=f"{raison} • {label}")
        elif action == "kick":
            await membre.kick(reason=raison)
        else:
            await guild.ban(discord.Object(id=cible.uid), reason=f"{raison} • {label}", delete_message_seconds=0)
            if expire:
                ajouter_tempban(guild.id, cible.uid, expire)
    except (discord.Forbidden, discord.HTTPException) as e:
        if mp:
            try:
                await mp.delete()
            except discord.HTTPException:
                pass
        if isinstance(e, discord.Forbidden):
            return "❌ Discord a refusé l'action (permission manquante ou rôle supérieur)."
        return f"❌ Erreur Discord : {e.text or e}"

    resume += " • 📩 MP envoyé" if mp else " • 🔕 MP fermé"
    await mettre_a_jour_alerte(cible.alerte, "✅ Sanction appliquée", resume, mod, {"mute", "kick", "ban"}, gris=True)
    return f"✅ {resume} — <@{cible.uid}>"


# ===========================================================================
# 4) BOUTONS (persistants)
# ===========================================================================
class ModButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"mod:(?P<action>mute|kick|ban|delete|ignore):(?P<uid>\d+):(?P<cid>\d+):(?P<mid>\d+)",
):
    STYLES = {
        "mute": ("🔇 Mute", discord.ButtonStyle.primary),
        "kick": ("👢 Kick", discord.ButtonStyle.secondary),
        "ban": ("🔨 Ban", discord.ButtonStyle.danger),
        "delete": ("🗑️ Suppr.", discord.ButtonStyle.secondary),
        "ignore": ("✖️ Fermer", discord.ButtonStyle.secondary),
    }

    def __init__(self, action: str, uid: int, cid: int, mid: int):
        label, style = self.STYLES[action]
        super().__init__(
            discord.ui.Button(label=label, style=style, custom_id=f"mod:{action}:{uid}:{cid}:{mid}")
        )
        self.action, self.uid, self.cid, self.mid = action, uid, cid, mid

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["action"], int(match["uid"]), int(match["cid"]), int(match["mid"]))

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        alerte = interaction.message

        if not est_immunise(guild, interaction.user.id):
            return await interaction.response.send_message(
                "❌ Seuls le **propriétaire du serveur** et les membres de la **liste blanche** peuvent utiliser ces boutons.",
                ephemeral=True,
            )

        if self.action == "ignore":
            await interaction.response.defer()
            try:
                await alerte.delete()
            except discord.HTTPException:
                pass
            return

        if self.action == "delete":
            erreur = verifier(guild, interaction.user, "delete")
            if erreur:
                return await interaction.response.send_message(erreur, ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            try:
                salon = guild.get_channel_or_thread(self.cid) or await guild.fetch_channel(self.cid)
                msg = await salon.fetch_message(self.mid)
                await msg.delete()
                await interaction.followup.send("🗑️ Message supprimé.", ephemeral=True)
            except discord.NotFound:
                await interaction.followup.send("ℹ️ Le message est déjà supprimé.", ephemeral=True)
            except discord.Forbidden:
                await interaction.followup.send(
                    "❌ Je n'ai pas accès à ce salon ou pas la permission de supprimer.", ephemeral=True
                )
                return
            except discord.HTTPException as e:
                await interaction.followup.send(f"❌ Erreur Discord : {e.text or e}", ephemeral=True)
                return
            await mettre_a_jour_alerte(alerte, "🗑️ Message retiré", "Message d'origine supprimé", interaction.user, {"delete"})
            return

        membre = await recuperer_membre(guild, self.uid)
        if self.action in ("mute", "kick") and membre is None:
            return await interaction.response.send_message("❌ Ce membre n'est plus sur le serveur.", ephemeral=True)
        erreur = verifier(guild, interaction.user, self.action, self.uid, membre)
        if erreur:
            return await interaction.response.send_message(erreur, ephemeral=True)

        cible = Cible(self.uid, self.cid, alerte)
        if self.action == "kick":
            await interaction.response.send_message(
                f"⚠️ Confirmer l'**exclusion** de <@{self.uid}> ?", view=ConfirmerKick(cible), ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"⏱️ Choisis la durée du **{self.action}** pour <@{self.uid}> :",
                view=ChoixDuree(self.action, cible),
                ephemeral=True,
            )


def construire_vue(uid: int, cid: int, mid: int) -> discord.ui.View:
    vue = discord.ui.View(timeout=None)
    for action in ("mute", "kick", "ban", "delete", "ignore"):
        vue.add_item(ModButton(action, uid, cid, mid))
    return vue


class ChoixDuree(discord.ui.View):
    def __init__(self, mode: str, cible: Cible):
        super().__init__(timeout=120)
        self.mode, self.cible = mode, cible
        self.durees = MUTE_DURATIONS if mode == "mute" else BAN_DURATIONS
        select = discord.ui.Select(
            placeholder="Choisis une durée…",
            options=[discord.SelectOption(label=l, value=str(i)) for i, (l, _) in enumerate(self.durees)],
        )
        select.callback = self.on_select
        self.add_item(select)

    async def on_select(self, interaction: discord.Interaction):
        label, secondes = self.durees[int(interaction.data["values"][0])]
        await interaction.response.defer()
        message = await appliquer(interaction, self.mode, self.cible, label, secondes)
        await interaction.edit_original_response(content=message, view=None)
        self.stop()


class ConfirmerKick(discord.ui.View):
    def __init__(self, cible: Cible):
        super().__init__(timeout=60)
        self.cible = cible

    @discord.ui.button(label="Confirmer l'exclusion", style=discord.ButtonStyle.danger)
    async def confirmer(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        message = await appliquer(interaction, "kick", self.cible)
        await interaction.edit_original_response(content=message, view=None)
        self.stop()

    @discord.ui.button(label="Annuler", style=discord.ButtonStyle.secondary)
    async def annuler(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Annulé.", view=None)
        self.stop()


# ===========================================================================
# 5) COMMANDES /liste_blanche
# ===========================================================================
liste_blanche = app_commands.Group(
    name="liste_blanche",
    description="Gérer la liste blanche (propriétaire du serveur uniquement)",
    guild_only=True,
)

MSG_PROPRIO = "❌ Seul le **propriétaire du serveur** peut gérer la liste blanche."
SANS_PING = discord.AllowedMentions.none()


@liste_blanche.command(name="ajouter", description="Ajouter des membres à la liste blanche")
@app_commands.describe(
    membre="Membre à immuniser",
    membre2="Autre membre (optionnel)",
    membre3="Autre membre (optionnel)",
)
async def wl_ajouter(
    interaction: discord.Interaction,
    membre: discord.Member,
    membre2: Optional[discord.Member] = None,
    membre3: Optional[discord.Member] = None,
):
    if interaction.user.id != interaction.guild.owner_id:
        return await interaction.response.send_message(MSG_PROPRIO, ephemeral=True)

    ids = wl_ids(interaction.guild.id)
    ajoutes, ignores = [], []
    for m in (membre, membre2, membre3):
        if m is None:
            continue
        if m.bot:
            ignores.append(f"{m.mention} (bot)")
        elif m.id in ids:
            ignores.append(f"{m.mention} (déjà présent)")
        else:
            ids.add(m.id)
            ajoutes.append(m.mention)
    wl_sauver(interaction.guild.id, ids)

    lignes = []
    if ajoutes:
        lignes.append("✅ Ajouté(s) (immunisés + autorisés à mute/exclure/ban) : " + ", ".join(ajoutes))
    if ignores:
        lignes.append("ℹ️ Ignoré(s) : " + ", ".join(ignores))
    await interaction.response.send_message("\n".join(lignes), ephemeral=True, allowed_mentions=SANS_PING)


@liste_blanche.command(name="retirer", description="Retirer un membre de la liste blanche")
@app_commands.describe(membre="Membre à retirer")
async def wl_retirer(interaction: discord.Interaction, membre: discord.User):
    if interaction.user.id != interaction.guild.owner_id:
        return await interaction.response.send_message(MSG_PROPRIO, ephemeral=True)

    ids = wl_ids(interaction.guild.id)
    if membre.id not in ids:
        return await interaction.response.send_message(
            f"ℹ️ {membre.mention} n'est pas dans la liste blanche.", ephemeral=True, allowed_mentions=SANS_PING
        )
    ids.discard(membre.id)
    wl_sauver(interaction.guild.id, ids)
    await interaction.response.send_message(
        f"✅ {membre.mention} retiré de la liste blanche.", ephemeral=True, allowed_mentions=SANS_PING
    )


@liste_blanche.command(name="voir", description="Afficher la liste blanche")
async def wl_voir(interaction: discord.Interaction):
    if interaction.user.id != interaction.guild.owner_id:
        return await interaction.response.send_message(MSG_PROPRIO, ephemeral=True)

    ids = wl_ids(interaction.guild.id)
    texte = "\n".join(f"• <@{i}>" for i in sorted(ids)) if ids else "La liste blanche est vide."
    await interaction.response.send_message(
        f"**Liste blanche** ({len(ids)}) :\n{texte}", ephemeral=True, allowed_mentions=SANS_PING
    )


# ===========================================================================
# 6) LE BOT + SERVEUR HTML POUR RENDER / UPTIMEROBOT
# ===========================================================================
class ModBot(discord.Client):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(liste_blanche)
        self.http_session: Optional[aiohttp.ClientSession] = None
        self._dernier_appel_ia: dict[int, float] = {}
        self._web_runner: Optional[web.AppRunner] = None

    async def _demarrer_serveur_web(self):
        app = web.Application()
        app.router.add_get("/", self._page_html)
        app.router.add_head("/", self._page_html)
        app.router.add_get("/health", self._page_html)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, WEB_HOST, WEB_PORT)
        await site.start()
        self._web_runner = runner
        log.info("Serveur HTML actif sur http://%s:%s", WEB_HOST, WEB_PORT)

    async def _page_html(self, request: web.Request) -> web.Response:
        pret = self.is_ready() and self.user is not None
        etat = "ONLINE" if pret else "STARTING"
        tag = html.escape(str(self.user)) if self.user else "Connexion Discord..."
        nb_serveurs = len(self.guilds)
        corps = f"""<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{html.escape(BOT_NAME)} — Statut</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: #0b0f17;
      color: #f3f4f6;
      font-family: system-ui, -apple-system, sans-serif;
    }}
    .carte {{
      background: #131a26;
      border: 1px solid #243044;
      border-radius: 14px;
      padding: 28px 32px;
      max-width: 420px;
      width: 90%;
      box-shadow: 0 12px 32px rgba(0, 0, 0, .4);
    }}
    .badge {{
      display: inline-block;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      background: {"#064e3b" if pret else "#78350f"};
      color: {"#6ee7b7" if pret else "#fcd34d"};
      margin-bottom: 12px;
    }}
    h1 {{ margin: 0 0 8px; font-size: 22px; }}
    p {{ margin: 6px 0; color: #9ca3af; font-size: 14px; }}
    code {{ color: #e5e7eb; }}
  </style>
</head>
<body>
  <div class="carte">
    <div class="badge">{etat}</div>
    <h1>🛡️ {html.escape(BOT_NAME)}</h1>
    <p>Bot : <code>{tag}</code></p>
    <p>Serveurs : <code>{nb_serveurs}</code></p>
    <p>Modération assistée par boutons + IA active.</p>
  </div>
</body>
</html>"""
        return web.Response(text=corps, content_type="text/html", charset="utf-8")

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession()
        self.add_dynamic_items(ModButton)
        self.verifier_tempbans.start()
        await self._demarrer_serveur_web()

    async def close(self):
        if self._web_runner:
            await self._web_runner.cleanup()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def synchroniser_commandes(self, guild: discord.Guild):
        try:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        except discord.HTTPException:
            log.exception("Synchronisation des commandes impossible sur %s", guild.name)

    async def on_ready(self):
        print(f"✅ {BOT_NAME} connecté en tant que {self.user} ({self.user.id})")
        for guild in self.guilds:
            await self.synchroniser_commandes(guild)

    async def on_guild_join(self, guild: discord.Guild):
        await self.synchroniser_commandes(guild)

    @tasks.loop(seconds=60)
    async def verifier_tempbans(self):
        maintenant = time.time()
        restantes = []
        for e in lire_json(TEMPBANS_FILE, []):
            if e["expires_at"] > maintenant:
                restantes.append(e)
                continue
            guild = self.get_guild(e["guild_id"])
            if guild is None:
                restantes.append(e)
                continue
            try:
                await guild.unban(discord.Object(id=e["user_id"]), reason="Fin du bannissement temporaire")
                canal = self.get_channel(ALERT_CHANNEL_ID)
                if canal:
                    await canal.send(
                        f"🔓 Ban temporaire terminé : <@{e['user_id']}> (`{e['user_id']}`) a été débanni.",
                        allowed_mentions=SANS_PING,
                    )
            except discord.NotFound:
                pass
            except discord.HTTPException:
                log.exception("Échec du débannissement de %s", e["user_id"])
                restantes.append(e)
        ecrire_json(TEMPBANS_FILE, restantes)

    @verifier_tempbans.before_loop
    async def avant_boucle(self):
        await self.wait_until_ready()

    async def on_message(self, message: discord.Message):
        await self.traiter_message(message)

    async def on_message_edit(self, avant: discord.Message, apres: discord.Message):
        if avant.content != apres.content:
            await self.traiter_message(apres)

    async def traiter_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        if message.channel.id == ALERT_CHANNEL_ID:
            return
        if not message.content:
            return
        if est_immunise(message.guild, message.author.id):
            return

        motifs = [f"`{m}`" for m in detecter_mots(message.content)]
        if motifs:
            await self.envoyer_alerte(message, motifs)
            return

        if AI_ENABLED and self.http_session:
            maintenant = time.monotonic()
            dernier = self._dernier_appel_ia.get(message.author.id, 0.0)
            if maintenant - dernier >= AI_COOLDOWN_SECONDS:
                self._dernier_appel_ia[message.author.id] = maintenant
                asyncio.create_task(self.analyse_ia_arriere_plan(message))

    async def analyse_ia_arriere_plan(self, message: discord.Message):
        analyse = await analyser_avec_gpt_120b(self.http_session, message.content)
        if analyse and analyse.flagged:
            await self.envoyer_alerte(message, [analyse.motif])

    async def envoyer_alerte(self, message: discord.Message, motifs: list[str]):
        try:
            canal = self.get_channel(ALERT_CHANNEL_ID) or await self.fetch_channel(ALERT_CHANNEL_ID)
        except discord.HTTPException:
            print(f"❌ Salon d'alerte introuvable ou inaccessible (ID {ALERT_CHANNEL_ID})")
            return

        a = message.author
        contenu = message.content.replace("```", "`\u200b``")
        if len(contenu) > 1500:
            contenu = contenu[:1500] + "\n[…tronqué]"
        citation = "\n".join(f"> {ligne}" if ligne.strip() else ">" for ligne in contenu.splitlines())

        embed = discord.Embed(
            title="🚨 Alerte Modération",
            description=citation,
            colour=0xF59E0B,
            timestamp=message.created_at,
        )
        embed.set_author(name=f"{a.display_name} (@{a.name})", icon_url=a.display_avatar.url)
        embed.set_thumbnail(url=a.display_avatar.url)
        embed.add_field(
            name="👤 Membre",
            value=f"{a.mention}\n`{a.id}`",
            inline=True,
        )
        embed.add_field(
            name="💬 Salon & lien",
            value=f"{message.channel.mention}\n[Voir le message]({message.jump_url})",
            inline=True,
        )
        embed.add_field(
            name="🔎 Détection",
            value=" • ".join(motifs),
            inline=False,
        )
        embed.set_footer(text=f"Message ID : {message.id}")

        try:
            await canal.send(
                embed=embed,
                view=construire_vue(a.id, message.channel.id, message.id),
                allowed_mentions=SANS_PING,
            )
        except discord.Forbidden:
            print("❌ Je ne peux pas écrire dans le salon d'alerte (permissions manquantes).")
        except discord.HTTPException:
            log.exception("Échec de l'envoi de l'alerte")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    if not TOKEN:
        raise SystemExit("❌ Variable d'environnement DISCORD_TOKEN manquante.")
    if ALERT_CHANNEL_ID <= 0:
        raise SystemExit("❌ Variable d'environnement ALERT_CHANNEL_ID manquante ou invalide.")

    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = True

    ModBot(intents=intents).run(TOKEN)


if __name__ == "__main__":
    main()
