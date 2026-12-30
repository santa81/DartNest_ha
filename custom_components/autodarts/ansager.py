"""Caller: announces scores, checkouts and walk-on songs on the speakers of Home Assistant.

Runs in Home Assistant (also when no dashboard is open). Settings are kept in the storage
autodarts.ansager and edited in the caller card. Sound packs are folders in the media
folder autodarts/caller/<pack> with files like 180.mp3, bust.mp3, leg.mp3; whatever a pack
does not have is spoken by the chosen voice (TTS). Walk-on songs are files in
autodarts/walkon.

Phones and tablets get the same announcements: the game card subscribes with its speaker
button (websocket autodarts/ansager/hoeren) and plays the URLs it is sent.

A pack can also be made here (ansager_pack_erzeugen): every score, "you require", player names and
game shot spoken once by the chosen voice (with Google AI a speaker like Fenrir) and saved as files.
A visit like "140 · Ben, you require 100" is joined from these files. The text is sent as it is:
a style direction in front of it ("Say loudly …:") was read out loud by Google AI (1.19), so packs
made then are repaired once (ansager_pack_pruefen): the spoken direction is cut off at the pause
after it, files where that does not work are made again.

Scores are sent to the voice as words in the language of Home Assistant ("Einhundertvierzig!"), not
as digits: with "140!" the voice had to guess the language and sometimes said another number (1.23).
When Home Assistant has speech-to-text, every score sound is listened to once: a sound that does not
say its number is spoken again (right when it is made, and once for packs made before 1.23).

One pack comes along (stimme/english.zip, 1.44.0.4): an English caller, a synthetic voice made with
Kokoro (Apache 2.0). It is unpacked once in the background; a deleted pack does not come back.
"""

from __future__ import annotations

import array
import asyncio
from collections.abc import Callable
import hashlib
import logging
from pathlib import Path
import re
import shutil
import statistics
from typing import Any
import wave
import zipfile

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
import voluptuous as vol

from . import toene

_LOGGER = logging.getLogger(__name__)

ORDNER = ("autodarts", "caller")
SONG_ORDNER = ("autodarts", "walkon")
ENDUNGEN = (".mp3", ".wav", ".ogg", ".m4a", ".flac")
MEDIA_ANNOUNCE = 1048576  # MediaPlayerEntityFeature.MEDIA_ANNOUNCE
PAKET = Path(__file__).parent / "stimme" / "english.zip"  # the pack that comes along
PAKET_NAME = "DartNest English"
PAKET_STAND = "5"  # count up when the zip has new sounds: they are added, existing files stay
NAMEN_NEU = 5  # since then the names are spoken the German way: older ones of the pack are replaced
MIX = "_mix"  # joined announcements of a pack (cache)
MIX_MAX = 300
PAUSE = 6.5  # seconds between two sounds: Google AI allows 10 a minute
NOCHMAL = 3 * 3600  # after the daily limit of the voice: try again this many seconds later
UNMOEGLICH = {163, 166, 169, 172, 173, 175, 176, 178, 179}  # scores three darts cannot make
GOOGLE_AI = "google_generative_ai_conversation"  # voices with selectable speakers (Fenrir …)
ORIGINAL = "_original"  # copies of pack files before a repair (1.20)
FENSTER = 0.02  # seconds per window when looking for pauses in a sound
STILLE = 0.2  # a pause of at least this long separates two parts of a sound
NACHLAUF = 0.35  # seconds the speakers need after a sound before the next one
MEHRTEILIG = {"leg", "set", "match", "nine", "tournament", "walk"}  # pack sounds that may have a pause of their own
VERSUCHE = 3  # a score sound that does not say its number is spoken this often at most
HOER_RATE = 16000  # speech-to-text gets 16 kHz 16-bit mono PCM


def _zahlwort(n: int, sprache: str) -> str:
    """A number 1–999 as one word in German ("Einhundertvierzig") or as words in English."""
    if sprache == "de":
        eins = ["", "eins", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht", "neun"]
        zehner = ["", "zehn", "zwanzig", "dreißig", "vierzig", "fünfzig", "sechzig", "siebzig", "achtzig", "neunzig"]
        teen = {11: "elf", 12: "zwölf", 16: "sechzehn", 17: "siebzehn"}

        def klein(x: int) -> str:
            if x < 10:
                return eins[x]
            if x in teen:
                return teen[x]
            if x < 20:
                return eins[x - 10] + "zehn"
            e, z = x % 10, x // 10
            return ((("ein" if e == 1 else eins[e]) + "und") if e else "") + zehner[z]

        wort = (("ein" if n // 100 == 1 else eins[n // 100]) + "hundert" if n >= 100 else "") + klein(n % 100)
        return wort[:1].upper() + wort[1:]
    eins_en = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
               "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
    zehner_en = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]

    def klein_en(x: int) -> str:
        if x < 20:
            return eins_en[x]
        return zehner_en[x // 10] + ("-" + eins_en[x % 10] if x % 10 else "")

    if n < 100:
        wort = klein_en(n)
    else:
        wort = eins_en[n // 100] + " hundred" + (" and " + klein_en(n % 100) if n % 100 else "")
    return wort[:1].upper() + wort[1:]


def _passt(gehoert: str, n: int, sprache: str) -> bool | None:
    """Does what speech-to-text heard say the number n? None when nothing was heard."""
    t = gehoert.lower()
    if not re.sub(r"[\W_]+", "", t):
        return None
    ziffern = re.findall(r"\d+", t.replace(".", "").replace(",", ""))
    if ziffern:
        return str(n) in ziffern

    def norm(x: str) -> str:
        x = re.sub(r"[^a-zäöüß]+", " ", x.lower())
        x = re.sub(r"\b(and|und)\b", " ", x) if sprache != "de" else x
        x = x.replace(" ", "")
        if sprache == "de":
            x = x.replace("hundertund", "hundert")
            x = x[3:] if x.startswith("einhundert") else x
        else:
            x = re.sub(r"^(a|one)hundred", "hundred", x)
        return x

    return norm(_zahlwort(n, sprache)) == norm(t) if n else None


def _pcm(ffmpeg: str, pfad: Path) -> bytes | None:
    """A sound file as 16 kHz 16-bit mono PCM for speech-to-text."""
    import subprocess

    try:
        r = subprocess.run([ffmpeg, "-v", "error", "-i", str(pfad), "-ac", "1", "-ar", str(HOER_RATE), "-f", "s16le", "-"],
                           capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and r.stdout else None


def _player(wert: Any) -> str:
    text = str(wert)
    if not text.startswith("media_player."):
        raise vol.Invalid("only media players")  # noqa: TRY003
    return text


EINSTELLUNGEN = vol.Schema({
    vol.Optional("aktiv", default=False): bool,
    vol.Optional("lautsprecher", default=[]): [_player],
    vol.Optional("stimme", default=""): str,
    vol.Optional("pack", default=""): str,
    vol.Optional("nur_pack", default=False): bool,  # with a pack: never the voice, what the pack lacks stays silent
    vol.Optional("punkte", default=True): bool,
    vol.Optional("rest", default=True): bool,
    vol.Optional("ende", default=True): bool,
    vol.Optional("besondere", default=True): bool,
    # sound effects (1.39, single switches 1.40): every dart, fanfares of big moments, crowd, suspense
    vol.Optional("ton_dart", default=True): bool,
    vol.Optional("ton_moment", default=True): bool,
    vol.Optional("ton_publikum", default=True): bool,
    vol.Optional("ton_spannung", default=True): bool,
    vol.Optional("game_on", default=True): bool,
    vol.Optional("walkon", default=True): bool,
    vol.Optional("walkon_sekunden", default=15): vol.All(vol.Coerce(int), vol.Range(5, 60)),
    vol.Optional("songs", default={}): {str: str},
}, extra=vol.REMOVE_EXTRA)

TEXTE = {
    "en": {
        "180": "One hundred and eighty!", "bust": "No score!", "rest": "{n}, you require {r}",
        "game_on": "Game on!", "leg": "Game shot, and the leg, {n}!", "set": "Game shot, and the set, {n}!",
        "match": "Game shot, and the match, {n}!", "nine": "A nine-darter! {n}!", "tournament": "{n} wins the tournament!",
        "shanghai": "Shanghai, {n}!", "killer": "{n} is a killer!", "eliminated": "{n} is out!", "walk": "Ladies and gentlemen: {n}!",
        "goal": "Goal, {n}!", "gotcha": "Gotcha! {v} goes back to zero!",
        "require": "you require", "0": "No score!",
        "p_require": "You require", "p_leg": "Game shot, and the leg!", "p_set": "Game shot, and the set!",
        "p_match": "Game shot, and the match!", "p_nine": "A nine-darter!", "p_tournament": "wins the tournament!",
        "p_walk": "Ladies and gentlemen!",
        "smart_0": "Shake it off!", "smart_1": "So close!", "smart_2": "Well done!", "smart_3": "Outstanding!",
        "smart_rekord": "New personal best!", "smart_stufe": "Next level!", "smart_schnell": "Quick round!",
        "smart_single": "Single", "smart_double": "Double", "smart_treble": "Treble", "smart_bull": "Bullseye!",
    },
    "de": {
        "180": "Einhundertachtzig!", "bust": "Überworfen!", "rest": "{n}, du brauchst {r}",
        "game_on": "Game on!", "leg": "Game shot! Leg für {n}!", "set": "Game shot! Satz für {n}!",
        "match": "Game shot! Spiel für {n}!", "nine": "Ein Neun-Darter! {n}!", "tournament": "{n} gewinnt das Turnier!",
        "shanghai": "Shanghai, {n}!", "killer": "{n} ist Killer!", "eliminated": "{n} ist raus!", "walk": "Meine Damen und Herren: {n}!",
        "goal": "Tor für {n}!", "gotcha": "Gotcha! {v} muss zurück auf null!",
        "require": "du brauchst", "0": "No score!",
        "p_require": "Du brauchst", "p_leg": "Game shot! Und das Leg!", "p_set": "Game shot! Und der Satz!",
        "p_match": "Game shot! Und das Spiel!", "p_nine": "Ein Neun-Darter!", "p_tournament": "gewinnt das Turnier!",
        "p_walk": "Meine Damen und Herren!",
        "smart_0": "Abhaken, weiter!", "smart_1": "Fast!", "smart_2": "Geschafft!", "smart_3": "Überragend!",
        "smart_rekord": "Neuer Rekord!", "smart_stufe": "Neue Stufe!", "smart_schnell": "Schnellrunde!",
        "smart_single": "Single", "smart_double": "Doppel", "smart_treble": "Triple", "smart_bull": "Bull!",
    },
}


def _slug(name: Any) -> str:
    return "name_" + (re.sub(r"\W+", "_", str(name).lower()).strip("_") or "x")


def _dauer(pfad: Path) -> float:
    """Length of a sound file in seconds (WAV exact, other files estimated from their size)."""
    try:
        if pfad.suffix.lower() == ".wav":
            with wave.open(str(pfad), "rb") as w:
                return w.getnframes() / float(w.getframerate() or 1)
        return pfad.stat().st_size / 16000  # about 128 kbit/s
    except (OSError, wave.Error, EOFError):
        return 2.0


def _mischen(ordner: Path, dateien: list[str]) -> str | None:
    """Join the WAV files of one announcement (with a short pause) into ordner/_mix; None if not possible."""
    name = hashlib.sha1("+".join(dateien).encode()).hexdigest()[:16] + ".wav"
    ziel = ordner / MIX / name
    if ziel.is_file():
        return name
    teile: list[bytes] = []
    art = None
    for d in dateien:
        try:
            with wave.open(str(ordner / d), "rb") as w:
                a = (w.getnchannels(), w.getsampwidth(), w.getframerate())
                if art not in (None, a):
                    return None
                art = a
                teile.append(w.readframes(w.getnframes()))
        except (OSError, wave.Error, EOFError):
            return None
    if not art:
        return None
    pause = b"\0" * int(art[2] * 0.12) * art[0] * art[1]
    ziel.parent.mkdir(exist_ok=True)
    alte = sorted(ziel.parent.glob("*.wav"), key=lambda f: f.stat().st_mtime)
    for f in alte[: max(0, len(alte) - MIX_MAX + 1)]:
        f.unlink(missing_ok=True)
    with wave.open(str(ziel), "wb") as w:
        w.setnchannels(art[0])
        w.setsampwidth(art[1])
        w.setframerate(art[2])
        w.writeframes(pause.join(teile))
    return name


def _verketten(ordner: Path, namen: list[str]) -> str | None:
    """Join sound effects (all made in the same format) one after the other into ordner/_mix."""
    name = "k_" + hashlib.sha1("+".join(namen).encode()).hexdigest()[:16] + ".wav"
    ziel = ordner / MIX / name
    if ziel.is_file():
        return name
    teile: list[bytes] = []
    for n in namen:
        try:
            with wave.open(str(ordner / n), "rb") as w:
                teile.append(w.readframes(w.getnframes()))
        except (OSError, wave.Error, EOFError):
            return None
    _platz(ziel.parent)
    with wave.open(str(ziel), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(toene.RATE)
        w.writeframes(b"".join(teile))
    return name


def _platz(mix: Path) -> None:
    mix.mkdir(parents=True, exist_ok=True)
    alte = sorted(mix.glob("*.wav"), key=lambda f: f.stat().st_mtime)
    for f in alte[: max(0, len(alte) - MIX_MAX + 1)]:
        f.unlink(missing_ok=True)


def _wav_lesen(pfad: Path) -> array.array[int] | None:
    """Samples of a WAV in the format of the sound effects (44.1 kHz, 16 bit, mono), else None."""
    try:
        with wave.open(str(pfad), "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, toene.RATE):
                return None
            daten = array.array("h")
            daten.frombytes(w.readframes(w.getnframes()))
            return daten
    except (OSError, wave.Error, EOFError):
        return None


def _py_mischen(teile: list[Path], bett: Path | None, ab: int, ziel: Path) -> bool:
    """Join the parts and lay the crowd under them from sample `ab` on, in Python (fast, no ffmpeg)."""
    folge = array.array("h")
    for t in teile:
        d = _wav_lesen(t)
        if d is None:
            return False
        folge.extend(d)
    if bett is not None:
        b = _wav_lesen(bett)
        if b is None:
            return False
        if len(folge) < ab + len(b):
            folge.extend(array.array("h", bytes(2 * (ab + len(b) - len(folge)))))
        for i, v in enumerate(b):
            x = folge[ab + i] + int(v * 0.4)
            folge[ab + i] = 32767 if x > 32767 else -32768 if x < -32768 else x
    tmp = ziel.with_suffix(".tmp.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(toene.RATE)
        w.writeframes(folge.tobytes())
    tmp.replace(ziel)
    return True


def _normieren(ffmpeg: str, quelle: Path, ziel: Path) -> dict[str, str]:
    """Prepare a pack once in the format of the sound effects (ziel/<key>.wav), so a game never waits for a
    conversion; returns the prepared files by key. Files the pack no longer has are removed."""
    import subprocess

    ziel.mkdir(parents=True, exist_ok=True)
    dateien = _dateien(quelle)
    for key, name in dateien.items():
        q, z = quelle / name, ziel / f"{key}.wav"
        try:
            if z.is_file() and z.stat().st_mtime >= q.stat().st_mtime:
                continue
        except OSError:
            continue
        if q.suffix.lower() == ".wav" and _wav_lesen(q) is not None:
            shutil.copyfile(q, z)
            continue
        try:
            subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(q), "-ac", "1", "-ar", str(toene.RATE), "-sample_fmt", "s16",
                            str(z)], capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            z.unlink(missing_ok=True)
    gueltig = {f"{k}.wav" for k in dateien}
    for alt in ziel.glob("*.wav"):
        if alt.name not in gueltig:
            alt.unlink(missing_ok=True)
    return {k: f"{k}.wav" for k in dateien if (ziel / f"{k}.wav").is_file()}


def _mit_toenen(ffmpeg: str, ordner: Path, kopf: list[str], stimme: Path, bett: str | None, nach: list[str] | None = None) -> str | None:
    """Sound effects in front of the voice and after it, the crowd under it: one WAV in ordner/_mix
    (in Python when the voice is prepared, else with ffmpeg)."""
    import subprocess

    try:
        stand = stimme.stat().st_mtime
    except OSError:
        return None
    nach = nach or []
    if not all((ordner / k).is_file() for k in [*kopf, *nach, *([bett] if bett else [])]):
        return None  # the sounds could not be made
    name = "s_" + hashlib.sha1(f"{kopf}|{stimme}|{stand}|{bett}|{nach}".encode()).hexdigest()[:16] + ".wav"
    ziel = ordner / MIX / name
    if ziel.is_file():
        return name
    _platz(ziel.parent)
    ab = sum(int(_dauer(ordner / k) * toene.RATE + 0.5) for k in kopf)
    if _py_mischen([*(ordner / k for k in kopf), stimme, *(ordner / k for k in nach)], ordner / bett if bett else None, ab, ziel):
        return name
    eingaenge: list[str] = []
    for d in [*(str(ordner / k) for k in kopf), str(stimme), *(str(ordner / k) for k in nach), *([str(ordner / bett)] if bett else [])]:
        eingaenge += ["-i", d]
    form = "aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono"
    n = len(kopf) + 1 + len(nach)
    graph = "".join(f"[{i}:a]{form}[a{i}];" for i in range(n)) + "".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[folge]"
    if bett:
        vor = sum(_dauer(ordner / k) for k in kopf)
        ms = int(vor * 1000)
        graph += f";[{n}:a]{form},volume=0.4,adelay={ms}|{ms}[bett];[folge][bett]amix=inputs=2:duration=longest:normalize=0[aus]"
    else:
        graph += ";[folge]anull[aus]"
    tmp = ziel.with_suffix(".tmp.wav")
    try:
        r = subprocess.run([ffmpeg, "-y", "-v", "error", *eingaenge, "-filter_complex", graph, "-map", "[aus]",
                            "-ac", "1", "-ar", "44100", "-sample_fmt", "s16", str(tmp)],
                           capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        _LOGGER.debug("Caller: joining the sounds failed: %s", r.stderr[-300:])
        return None
    tmp.replace(ziel)
    return name


# other spellings of the file names that packs from elsewhere use
ANDERE_NAMEN = {"gameon": "game_on", "ninedarter": "nine", "nine_darter": "nine", "you_require": "require",
                "requires": "require", "noscore": "bust", "no_score": "bust", "busted": "bust", "walkon": "walk"}


def _schluessel(stamm: str) -> str:
    """Key of a sound file: its name without ending, lower case, "-" and spaces as "_" (Game-On → game_on)."""
    k = re.sub(r"[\s\-]+", "_", stamm.strip().lower())
    return ANDERE_NAMEN.get(k, k)


def _dateien(ordner: Path) -> dict[str, str]:
    """Sound files of a folder by their key (180, bust, game_on …)."""
    if not ordner.is_dir():
        return {}
    aus: dict[str, str] = {}
    for d in sorted(ordner.iterdir()):
        if d.is_file() and d.suffix.lower() in ENDUNGEN:
            aus.setdefault(_schluessel(d.stem), d.name)
    return aus


def _abspielbar(keys: list[str], pack: dict[str, str]) -> list[str]:
    """Pack keys of an announcement that can be played; empty when the pack cannot say it.

    A missing player name is left out ("Bust" … "you require 92" without the name); without "require"
    or the rest number the rest is left out, so the pack's own score or bust sound still plays. Only
    the walk-on needs the name.
    """
    k = [x.lower() for x in keys]
    if "require" in k:
        i = k.index("require")
        if any(x not in pack for x in k[i:]):
            k = k[:i]
    namen = [x for x in k if x.startswith("name_") and x not in pack]
    if namen and k and k[0] == "walk":
        return []
    k = [x for x in k if x not in namen]
    return k if k and all(x in pack for x in k) else []


def _uebersicht(basis: Path) -> dict[str, Any]:
    """Packs and songs in the media folder; creates the folders so they show up in the media browser."""
    packs: dict[str, list[str]] = {}
    for teil in (ORDNER, SONG_ORDNER):
        try:
            basis.joinpath(*teil).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    caller = basis.joinpath(*ORDNER)
    if caller.is_dir():
        for d in sorted(caller.iterdir()):
            if d.is_dir():
                packs[d.name] = sorted(_dateien(d))
    return {"packs": packs, "songs": sorted(_dateien(basis.joinpath(*SONG_ORDNER)).values())}


def _pausen(pfad: Path) -> tuple[float, list[float], float] | None:
    """Length of a 16-bit WAV, the end times of its pauses (between speech) and when speech ends."""
    try:
        with wave.open(str(pfad), "rb") as w:
            kanaele, breite, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            roh = w.readframes(n)
    except (OSError, wave.Error, EOFError):
        return None
    if breite != 2 or not rate or not n:
        return None
    werte = array.array("h", roh)
    schritt = max(1, int(rate * FENSTER)) * kanaele
    huelle = [max(abs(max(werte[i:i + schritt])), abs(min(werte[i:i + schritt]))) for i in range(0, len(werte), schritt)]
    spitze = max(huelle) if huelle else 0
    if not spitze:
        return n / rate, [], 0.0
    laut = [h > spitze * 0.06 for h in huelle]
    erste = laut.index(True)
    letzte = len(laut) - 1 - laut[::-1].index(True)
    enden: list[float] = []
    lauf = 0
    for i in range(erste, letzte + 1):
        if not laut[i]:
            lauf += 1
            continue
        if lauf * FENSTER >= STILLE:
            enden.append(i * FENSTER)
        lauf = 0
    return n / rate, enden, (letzte + 1) * FENSTER


def _zu_wav(ffmpeg: str, quelle: Path, ziel: Path) -> bool:
    """Convert a sound file to a 16-bit mono WAV, same rate (packs are joined from WAVs)."""
    import subprocess

    try:
        r = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(quelle), "-ac", "1",
                            "-sample_fmt", "s16", str(ziel)], capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and ziel.is_file()


def _schneiden(quelle: Path, ziel: Path, ab: float) -> None:
    """Write the WAV quelle from the given second on (a little before, inside the pause) to ziel."""
    with wave.open(str(quelle), "rb") as w:
        par = w.getparams()
        w.setpos(min(par.nframes, max(0, int((ab - 0.06) * par.framerate))))
        rest = w.readframes(par.nframes)
    with wave.open(str(ziel), "wb") as w:
        w.setparams(par)
        w.writeframes(rest)


def _pruefen(ordner: Path, reparieren: bool, ffmpeg: str = "ffmpeg") -> dict[str, Any]:
    """Find a spoken direction at the start of the pack sounds and cut it off (see the module text).

    Sounds that are not WAV (Home Assistant saves voices as MP3 by default) are converted first;
    with reparieren they stay WAV, so a pack can be joined. The direction is the same words in every
    file. A sound of one word ("140!", "Game on!") has no pause of its own, so its last pause ends the
    direction; when at least half of them have one, the direction is there and their median tells
    where it ends. Sounds of several words (leg, set …) are cut at their pause nearest to that. A
    sound that is longer but cannot be cut is removed (made again), a shorter one never had the
    direction. Originals are kept in _original.
    """
    import tempfile

    quellen = {k: ordner / d for k, d in _dateien(ordner).items()} if ordner.is_dir() else {}
    bericht: dict[str, Any] = {"dateien": len(quellen), "vorspann": None, "geschnitten": 0, "neu": [], "ohne": 0, "umgewandelt": 0}
    if not quellen:
        return bericht
    sicher = ordner / ORIGINAL

    def sichern(q: Path, verschieben: bool) -> None:
        sicher.mkdir(exist_ok=True)
        if (sicher / q.name).exists():
            if verschieben:
                q.unlink(missing_ok=True)
            return
        (shutil.move if verschieben else shutil.copy2)(str(q), str(sicher / q.name))

    with tempfile.TemporaryDirectory() as tmp:
        wavs: dict[str, Path] = {}
        for k, q in quellen.items():
            if q.suffix.lower() == ".wav":
                wavs[k] = q
            elif _zu_wav(ffmpeg, q, Path(tmp) / f"{k}.wav"):
                wavs[k] = Path(tmp) / f"{k}.wav"
        daten = {k: x for k, w in wavs.items() if (x := _pausen(w))}
        # sounds of one word ("140!", "Game on!") have no pause of their own: their last pause ends the direction
        letzte = {k: x[1][-1] for k, x in daten.items() if k not in MEHRTEILIG and x[1] and x[1][-1] >= 1.5}
        einzeln = [k for k in daten if k not in MEHRTEILIG]
        vorspann = statistics.median(letzte.values()) if einzeln and len(letzte) >= len(einzeln) / 2 else None
        bericht["vorspann"] = round(vorspann, 2) if vorspann else None
        bericht["beispiele"] = {k: [round(daten[k][0], 2), [round(e, 2) for e in daten[k][1]], round(daten[k][2], 2)]
                                for k in ("180", "140", "26", "game_on", "require", "leg") if k in daten}
        for k, (laenge, enden, sprache) in daten.items():
            q, w = quellen[k], wavs[k]
            ziel = ordner / f"{k}.wav"
            schnitt = None
            if vorspann and k in MEHRTEILIG:
                nah = min(enden, key=lambda e: abs(e - vorspann), default=None)
                schnitt = nah if nah is not None and abs(nah - vorspann) <= 0.7 else None
            elif vorspann and k in letzte and abs(letzte[k] - vorspann) <= 1.2:
                schnitt = letzte[k]
            if schnitt is not None and sprache - schnitt >= 0.25:
                bericht["geschnitten"] += 1
                if reparieren:
                    sichern(q, verschieben=q != ziel)
                    _schneiden(w if w != ziel else sicher / q.name, ziel, schnitt)
            elif vorspann and laenge >= vorspann:
                bericht["neu"].append(k)
                if reparieren:
                    sichern(q, verschieben=True)
            else:
                bericht["ohne"] += 1
                if reparieren and q != ziel:
                    shutil.copyfile(w, ziel)
                    sichern(q, verschieben=True)
                    bericht["umgewandelt"] += 1
    if reparieren:
        shutil.rmtree(ordner / MIX, ignore_errors=True)
    return bericht


def _auspacken(zipdatei: Path, caller: Path, ffmpeg: str) -> bool:
    """Unpack the pack that comes along, once per PAKET_STAND; files that exist already stay as they are.

    The exception are the names of an older pack; one that was changed after it was unpacked is the user's own and stays."""
    marke = caller / ".dartnest_english"
    bis = 0.0
    try:
        stand = marke.read_text("utf-8").strip()
        if stand == PAKET_STAND:
            return False
        if stand.isdigit() and int(stand) < NAMEN_NEU:
            bis = marke.stat().st_mtime + 1
    except OSError:
        pass
    ordner = caller / PAKET_NAME
    ordner.mkdir(parents=True, exist_ok=True)
    da = _dateien(ordner)
    with zipfile.ZipFile(zipdatei) as z:
        for name in z.namelist():
            key = Path(name).stem
            if key in da:
                alt = ordner / da[key]
                if not key.startswith("name_") or alt.stat().st_mtime > bis:
                    continue
                alt.unlink()
            roh = ordner / f"{key}.neu.mp3"
            roh.write_bytes(z.read(name))
            if _zu_wav(ffmpeg, roh, ordner / f"{key}.wav"):  # joining needs WAV
                roh.unlink()
            else:
                roh.replace(ordner / f"{key}.mp3")  # no ffmpeg: single sounds still play
    if bis:
        shutil.rmtree(ordner / MIX, ignore_errors=True)  # announcements joined with the old names
    marke.write_text(PAKET_STAND, "utf-8")
    return True


def _leer_weg(ordner: Path) -> None:
    """Remove a pack folder that got no sound (e.g. daily limit right away), so no empty pack shows up."""
    try:
        if ordner.is_dir() and not _dateien(ordner):
            shutil.rmtree(ordner, ignore_errors=True)
    except OSError:
        pass


class Ansager:
    """Turns game events into announcements on the chosen speakers."""

    def __init__(self, hass: HomeAssistant, stand: Callable[[], dict[str, Any] | None],
                 namen: Callable[[], list[str]] | None = None, endung: str = "",
                 werkstatt: Callable[[], Ansager] | None = None) -> None:
        self.hass = hass
        self._stand = stand
        self._namen = namen or list
        # settings (speakers, voice, pack …) per board; the sound packs in the media folder are shared
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"autodarts.ansager{endung}")
        # several boards: one of them makes, checks and listens to the packs (see werkstatt())
        self._werkstatt = werkstatt
        # a pack that is still being made (survives a restart; continues by itself after the daily limit)
        self._auftrag_store: Store[dict[str, Any]] = Store(hass, 1, "autodarts.ansager_auftrag")
        self._auftrag: dict[str, Any] = {}
        # packs whose score sounds were listened to (speech-to-text) once
        self._gehoert_store: Store[dict[str, Any]] = Store(hass, 1, "autodarts.ansager_gehoert")
        self._gehoert: dict[str, Any] = {}
        self._hoerprobe: asyncio.Task[None] | None = None
        self._wecker: Callable[[], None] | None = None
        self.einst: dict[str, Any] = EINSTELLUNGEN({})
        self._puffer: list[tuple[str, dict[str, Any]]] = []
        self._geplant = False
        # one announcement at a time: while one plays only the newest waits, older ones are dropped,
        # so a fast game never builds a long tail of announcements (1.38.2)
        self._spricht = False
        self._frei_ab = 0.0
        self._wartet: tuple[Any, ...] | None = None
        self._frei_wecker: Callable[[], None] | None = None
        self._pack: dict[str, str] = {}
        self._norm: dict[str, str] = {}  # the pack prepared for joining with the sound effects (toene/_pack/<pack>)
        self._norm_pack = ""
        self._vorlader: asyncio.Task[None] | None = None
        self._aufgaben: set[asyncio.Task[None]] = set()
        self._einlauf: asyncio.Task[None] | None = None
        self._hoerer: set[Callable[[dict[str, Any]], None]] = set()
        self.erzeugung: dict[str, Any] = {}
        self.pruefung: dict[str, Any] = {}
        self._ffmpeg_bin = "ffmpeg"
        self._erzeuger: asyncio.Task[None] | None = None
        self._paket: asyncio.Task[None] | None = None

    @callback
    def hoeren(self, senden: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """A phone or tablet that plays the announcements itself; returns the function to stop."""
        self._hoerer.add(senden)
        return lambda: self._hoerer.discard(senden)

    @property
    def _boxen(self) -> bool:
        return bool(self.einst["aktiv"] and self.einst["lautsprecher"])

    @property
    def _basis(self) -> Path:
        return Path(self.hass.config.media_dirs.get("local") or self.hass.config.path("media"))

    async def laden(self) -> None:
        try:
            self.einst = EINSTELLUNGEN((await self._store.async_load()) or {})
        except vol.Invalid as err:
            _LOGGER.warning("Caller settings ignored: %s", err)
        await self._pack_lesen()
        try:
            await self.hass.async_add_executor_job(toene.bereitstellen, self._basis)
        except OSError:
            _LOGGER.warning("Caller: the sound effects could not be saved in the media folder", exc_info=True)
        self._auftrag = (await self._auftrag_store.async_load()) or {}
        self._gehoert = (await self._gehoert_store.async_load()) or {}
        if self.werkstatt() is not self:
            return  # another board already continues unfinished packs
        self._paket = self.hass.async_create_background_task(self._paket_auspacken(), "autodarts caller pack")
        if self._auftrag.get("pack"):
            self._wecken(120)  # continue a pack that was not finished before the restart
        elif await self.hass.async_add_executor_job(self._ungehoert):
            self._wecken(180)  # packs made before 1.23: listen to their score sounds once

    async def _paket_auspacken(self) -> None:
        try:
            if await self.hass.async_add_executor_job(_auspacken, PAKET, self._basis.joinpath(*ORDNER), self._ffmpeg()):
                await self._pack_lesen()
        except (OSError, zipfile.BadZipFile):
            _LOGGER.warning("Caller: the English pack could not be unpacked", exc_info=True)

    def werkstatt(self) -> Ansager:
        """The caller that makes and checks the shared sound packs (the first board's)."""
        return self._werkstatt() if self._werkstatt else self

    async def setzen(self, einst: dict[str, Any]) -> None:
        self.einst = EINSTELLUNGEN(dict(einst))
        await self._store.async_save(self.einst)
        await self._pack_lesen()

    async def uebersicht(self) -> dict[str, Any]:
        await self._pack_lesen()  # sounds uploaded after the pack was chosen count at once
        daten = await self.hass.async_add_executor_job(_uebersicht, self._basis)
        stimmen = sorted(self.hass.states.async_entity_ids("tts"))
        soll = set(self.pack_texte(self._namen()))
        info = {k: {"toene": len(v), "fehlen": len(soll - set(v)) if k.startswith("Meisterschaft") else None}
                for k, v in daten["packs"].items()}
        w = self.werkstatt()
        return {"einstellungen": self.einst, "stimmen": stimmen, "erzeugung": w.erzeugung, "pruefung": w.pruefung,
                "info": info, "auftrag": w._auftrag, "hoeren": self._stt() is not None, "gehoert": w._gehoert, **daten}

    async def _pack_lesen(self) -> None:
        pack = self.einst["pack"]
        self._pack = await self.hass.async_add_executor_job(_dateien, self._basis.joinpath(*ORDNER, pack)) if pack else {}
        if self._norm_pack != pack:
            self._norm, self._norm_pack = {}, pack
        if pack and self._mit_effekten and (self._vorlader is None or self._vorlader.done()):
            # prepare the pack now (start, other pack, new sounds), not during the game
            self._vorlader = self.hass.async_create_background_task(self._vorladen(pack), "autodarts caller prepare")

    @property
    def _mit_effekten(self) -> bool:
        e = self.einst
        return bool(e["ton_dart"] or e["ton_moment"] or e["ton_publikum"] or e["ton_spannung"])

    def _norm_ordner(self, pack: str) -> Path:
        return self._basis.joinpath(*toene.ORDNER, "_pack", pack)

    async def _vorladen(self, pack: str) -> None:
        try:
            norm = await self.hass.async_add_executor_job(_normieren, self._ffmpeg(), self._basis.joinpath(*ORDNER, pack),
                                                          self._norm_ordner(pack))
        except OSError:
            _LOGGER.debug("Caller: preparing pack %s failed", pack, exc_info=True)
            return
        if self.einst["pack"] == pack:
            self._norm = norm

    async def beenden(self) -> None:
        if self._wecker:
            self._wecker()
            self._wecker = None
        if self._frei_wecker:
            self._frei_wecker()
            self._frei_wecker = None
        self._wartet = None
        alle = [t for t in [*self._aufgaben, self._einlauf, self._erzeuger, self._hoerprobe, self._vorlader, self._paket] if t]
        for t in alle:
            t.cancel()
        await asyncio.gather(*alle, return_exceptions=True)

    # -- events ---------------------------------------------------------------------

    @callback
    def ereignis(self, typ: str, daten: dict[str, Any]) -> None:
        """Game event from the game manager; events of one visit come together and give one announcement."""
        if not self._boxen and not self._hoerer:
            return
        if typ == "game_started":
            self._wartet = None  # nothing of the last game is said any more
            if self._einlauf:
                self._einlauf.cancel()
            self._einlauf = self.hass.async_create_background_task(self._spielbeginn(daten), "autodarts walk-on")
            return
        if typ == "dart" and not (self.einst["ton_dart"] or self.einst["ton_spannung"]):
            return
        self._puffer.append((typ, daten))
        if not self._geplant:
            self._geplant = True
            self.hass.loop.call_soon(self._auswerten)

    @callback
    def _auswerten(self) -> None:
        self._geplant = False
        puffer, self._puffer = self._puffer, []
        effekte = self.effekte(puffer)
        teil = self.ansage(puffer)
        if teil or (effekte and "visit" in dict(puffer)):
            self._einreihen((*(teil or ("", "", [])), effekte))
        elif effekte and not self._spricht and self._frei_ab <= self.hass.loop.time():
            # the sound of a single dart: only when nothing plays, it would come too late otherwise
            self._los(self._der_reihe_nach(("", "", [], effekte)))

    def effekte(self, puffer: list[tuple[str, dict[str, Any]]]) -> tuple[list[str], str | None, list[str]] | None:
        """Sound effects of these events: (sounds in front of the voice, crowd under the voice,
        sounds after the voice), or None."""
        ein = self.einst
        e = dict(puffer)
        darts = [d for t, d in puffer if t == "dart"]
        kopf = [toene.datei(toene.dart_ton(darts[-1].get("field", "")))] if darts and ein["ton_dart"] else []
        bett = None
        nach: list[str] = []
        st = self._stand() or {}
        x01 = st.get("art", "x01") == "x01"
        if darts and "visit" not in e and x01 and ein["ton_spannung"]:
            im_wurf = [d.get("f") for d in ((st.get("aufnahme") or {}).get("darts") or [])]
            if toene.riser([str(f) for f in im_wurf]):
                kopf.append(toene.datei(toene.RISER))  # the third dart can make it
        if "visit" in e:
            v = e["visit"]
            m = toene.moment(int(v.get("score") or 0) if x01 else 0, "bust" in e,
                             "leg_won" in e or "set_won" in e, "match_won" in e or "tournament_won" in e,
                             len(v.get("darts") or []) if x01 else 0)
            if m:
                lead, unter = toene.MOMENTE[m]
                if ein["ton_moment"]:
                    kopf.append(toene.datei(lead))
                bett = toene.datei(unter) if unter and ein["ton_publikum"] else None
            if ein["ton_spannung"] and x01 and m not in ("checkout", "match") and st.get("gewinner") is None and st.get("weg"):
                spieler = st.get("spieler") or []
                zug = st.get("am_zug")
                wer = spieler[zug] if isinstance(zug, int) and zug < len(spieler) else {}
                if wer and not wer.get("bot") and 1 < int(wer.get("rest") or 0) <= 170:
                    nach.append(toene.datei(toene.HERZ))  # the next one can finish: heartbeat
        return (kopf, bett, nach) if kopf or nach or bett else None

    @callback
    def _einreihen(self, teil: tuple[Any, ...]) -> None:
        """Play now, or keep it as the one that comes next (replacing an older one that waits)."""
        rest = self._frei_ab - self.hass.loop.time()
        if not self._spricht and rest <= 0:
            self._wartet = None
            self._los(self._der_reihe_nach(teil))
            return
        if self._wartet is not None:
            _LOGGER.debug("Caller: dropped %s, a newer announcement came", self._wartet[1])
        self._wartet = teil
        if not self._spricht:
            self._frei_planen(rest)

    @callback
    def _frei_planen(self, sekunden: float) -> None:
        if self._frei_wecker:
            self._frei_wecker()

        @callback
        def frei(_jetzt: Any) -> None:
            self._frei_wecker = None
            if self._wartet is not None and not self._spricht:
                teil, self._wartet = self._wartet, None
                self._los(self._der_reihe_nach(teil))

        self._frei_wecker = async_call_later(self.hass, max(0.0, sekunden), frei)

    async def _der_reihe_nach(self, teil: tuple[Any, ...]) -> None:
        self._spricht = True
        dauer = 0.0
        try:
            dauer = await self._sagen(teil[0], teil[1], teil[2], effekte=teil[3] if len(teil) > 3 else None)
        finally:
            self._spricht = False
            self._frei_ab = self.hass.loop.time() + dauer
            if self._wartet is not None:
                self._frei_planen(dauer)

    def ansage(self, puffer: list[tuple[str, dict[str, Any]]]) -> tuple[str, str, list[str]] | None:
        """(sound file key, text, keys of the pack files to join) for the events of one visit, or None."""
        e, tx = dict(puffer), self._t()
        st = self._stand() or {}
        name = next((d.get("player") for _, d in puffer if d.get("player")), "")
        if "tournament_won" in e and self.einst["ende"]:
            n = e["tournament_won"].get("player", name)
            return "tournament", tx["tournament"].format(n=n), [_slug(n), "tournament"]
        if self.einst["besondere"] and "nine_darter" in e:
            return "nine", tx["nine"].format(n=name), ["nine", _slug(name)]
        for k, schluessel in (("match_won", "match"), ("set_won", "set"), ("leg_won", "leg")):
            if k in e and self.einst["ende"]:
                n = e[k].get("player", name)
                return schluessel, tx[schluessel].format(n=n), [schluessel, _slug(n)]
        if self.einst["besondere"]:
            for k in ("shanghai", "killer", "eliminated", "gotcha", "goal"):
                if k in e:
                    return k, tx[k].format(n=e[k].get("player", name), v=e[k].get("victim", "")), []
        if "visit" not in e:
            return None
        if st.get("art") == "smart":
            return self._smart_ansage(st, tx)
        teile: list[str] = []
        keys: list[str] = []
        schluessel = ""
        if self.einst["punkte"]:
            if "bust" in e:
                schluessel, text = "bust", tx["bust"]
            else:
                p = int(e["visit"].get("score") or 0)
                schluessel, text = str(p), tx.get(str(p)) or _zahlwort(p, self._sprache())
            teile.append(text)
            keys.append(schluessel)
        if self.einst["rest"] and st.get("art", "x01") == "x01" and st.get("gewinner") is None:
            spieler = st.get("spieler") or []
            zug = st.get("am_zug")
            wer = spieler[zug] if isinstance(zug, int) and zug < len(spieler) else {}
            name = wer.get("werfer") or wer.get("name", "")  # in team games the one who throws now
            if wer and not wer.get("bot") and not wer.get("werfer_bot") and 1 < int(wer.get("rest") or 0) <= 170 and st.get("weg"):
                teile.append(tx["rest"].format(n=name, r=wer["rest"]))
                keys += [_slug(name), "require", str(wer["rest"])]
                if len(teile) > 1:
                    schluessel = ""  # a single file would leave out the rest
        return (schluessel, ". ".join(teile), keys) if teile else None

    def _smart_ansage(self, st: dict[str, Any], tx: dict[str, str], beginn: bool = False) -> tuple[str, str, list[str]] | None:
        """Smart training: how a finished task went and what the next player aims at. No scores, they mean nothing here."""
        spieler = st.get("spieler") or []
        teile: list[str] = []
        keys: list[str] = []
        block = {} if beginn else spieler[st["am_zug"]]["smart"]["block"]
        if self.einst["punkte"] and block.get("s") is not None:
            k = "smart_rekord" if block["rekord"] else f"smart_{block['s']}"
            teile.append(tx[k])
            keys.append(k)
        elif self.einst["punkte"] and block.get("bust"):
            teile.append(tx["bust"])
            keys.append("bust")
        danach = st.get("danach")
        wer = spieler[danach] if isinstance(danach, int) else {}
        ziel = (wer.get("smart") or {}).get("kommt")
        schnell = (wer.get("smart") or {}).get("kommt_ziele")
        checkout = (wer.get("smart") or {}).get("kommt_rest")
        if self.einst["rest"] and checkout and not wer.get("bot"):
            name = str(wer.get("name") or "")
            teile.append(tx["rest"].format(n=name, r=checkout))
            keys += [_slug(name), "require", str(checkout)]
        elif self.einst["rest"] and schnell and not wer.get("bot"):
            # a new target with every dart: all three before the visit, there is no time in between
            if ziel:
                teile.append(tx["smart_schnell"])
                keys.append("smart_schnell")
            name = str(wer.get("name") or "")
            ringe = [({"D": "smart_double", "T": "smart_treble", "B": "smart_bull"}.get(z[0], ""), z[1:]) for z in schnell]
            teile.append(f"{name}: " + ", ".join(" ".join(x for x in (tx[r].rstrip("!") if r else "", z) if x) for r, z in ringe))
            keys += [_slug(name)] + [x for paar in ringe for x in paar if x]
        elif self.einst["rest"] and ziel and not wer.get("bot"):
            name = str(wer.get("name") or "")
            if wer["smart"].get("kommt_stufe"):
                teile.append(tx["smart_stufe"])
                keys.append("smart_stufe")
            ring = {"E": "smart_single", "D": "smart_double", "T": "smart_treble", "B": "smart_bull"}.get(ziel[0], "")
            zahl = ziel[1:]
            teile.append(f"{name}, " + " ".join(x for x in (tx[ring] if ring else "", zahl) if x))
            keys += [x for x in (_slug(name), ring, zahl) if x]
        return ("", " ".join(teile), keys) if teile else None

    async def _spielbeginn(self, daten: dict[str, Any]) -> None:
        """Walk-on songs of the players (each for some seconds), then "Game on"."""
        try:
            await self._pack_lesen()  # sounds uploaded since the last game
            if self.einst["walkon"]:
                for sid, name in zip(daten.get("player_ids") or [], daten.get("players") or [], strict=False):
                    song = self.einst["songs"].get(str(sid)) if sid else None
                    if not song:
                        continue
                    await self._sagen("", self._t()["walk"].format(n=name), ["walk", _slug(name)])
                    await asyncio.sleep(3)
                    await self._spielen(self._url(SONG_ORDNER, song), ansage=False)
                    await asyncio.sleep(self.einst["walkon_sekunden"])
                    if self._boxen:
                        await self._dienst("media_player", "media_stop", {"entity_id": self.einst["lautsprecher"]})
                    self._melden({"stop": True})
            if self.einst["game_on"]:
                await self._sagen("game_on", self._t()["game_on"])
            st = self._stand() or {}
            if st.get("art") == "smart" and (erste := self._smart_ansage(st, self._t(), beginn=True)):
                await asyncio.sleep(1.5 if self.einst["game_on"] else 0)
                await self._sagen(*erste)
        except asyncio.CancelledError:
            pass
        except Exception:  # a speaker that does not answer must not break the game
            _LOGGER.warning("Walk-on failed", exc_info=True)

    # -- output -----------------------------------------------------------------------

    def _sprache(self) -> str:
        return "de" if str(self.hass.config.language).startswith("de") else "en"

    def _t(self) -> dict[str, str]:
        return TEXTE[self._sprache()]

    def _url(self, teil: tuple[str, ...], datei: str) -> str:
        return "media-source://media_source/local/" + "/".join((*teil, datei))

    def _los(self, coro: Any) -> None:
        t = self.hass.async_create_background_task(coro, "autodarts caller")
        self._aufgaben.add(t)
        t.add_done_callback(self._aufgaben.discard)

    async def testen(self, text: str | None = None, sprecher: str | None = None) -> None:
        """A text, or an example visit: "140 · Wadim, you require 92" (joined from the pack if it has the sounds).

        With a speaker (Google AI) the voice says "180" live with that speaker: a sample before making a pack.
        """
        if sprecher:
            await self._sagen("", text or self._t()["180"], sprecher=sprecher)
            return
        if text:
            await self._sagen("", text, stimme_immer=True)
            return
        await self._pack_lesen()
        tx = self._t()
        name = next((k for k in self._pack if k.startswith("name_")), "")
        wer = name[5:].replace("_", " ").title() if name else "Alex"
        await self._sagen("", _zahlwort(140, self._sprache()) + ". " + tx["rest"].format(n=wer, r=92), ["140", name or _slug(wer), "require", "92"])

    def _stimme(self) -> str:
        if self.hass.states.get(self.einst["stimme"]):
            return str(self.einst["stimme"])
        return next(iter(sorted(self.hass.states.async_entity_ids("tts"))), "")

    def _google(self, stimme: str) -> bool:
        e = er.async_get(self.hass).async_get(stimme)
        return bool(e and e.platform == GOOGLE_AI)

    def _ffmpeg(self) -> str:
        try:
            from homeassistant.components.ffmpeg import get_ffmpeg_manager

            return get_ffmpeg_manager(self.hass).binary
        except (ImportError, ValueError, KeyError):
            return "ffmpeg"

    def _speichern_wav(self, ordner: Path, key: str, endung: str, daten: bytes) -> None:
        """Save a sound of the voice as WAV (the voice gives MP3 by default; joining needs WAV)."""
        roh = ordner / f"{key}.roh.{endung}"
        roh.write_bytes(daten)
        try:
            if _zu_wav(self._ffmpeg_bin, roh, ordner / f"{key}.wav"):
                for alt in ordner.glob(f"{key}.*"):
                    if alt.suffix.lower() in ENDUNGEN and alt.suffix.lower() != ".wav" and alt != roh:
                        alt.unlink()  # an older sound of the same key
            else:
                roh.rename(ordner / f"{key}.{endung}")  # no ffmpeg: keep it as it came, still playable
        finally:
            roh.unlink(missing_ok=True)

    def _optionen(self, stimme: str) -> dict[str, Any] | None:
        """Live sentences with the speaker of the chosen championship pack, so the voice does not change."""
        if m := re.fullmatch(r"Meisterschaft (\w+)", self.einst["pack"]):
            if self._google(stimme):
                return {"voice": m.group(1).lower()}
        return None

    async def _sagen(self, schluessel: str, text: str, keys: list[str] | None = None, sprecher: str | None = None,
                     stimme_immer: bool = False, effekte: tuple[list[str], str | None, list[str]] | None = None) -> float:
        """Play the pack files (joined), the pack file of the key, or speak the text (not with "pack only").

        Sound effects (dart, big moment) come in front of it, the crowd under it.
        Returns about how long it plays (seconds), so the next announcement waits for it.
        """
        try:
            if sprecher:
                keys, schluessel = None, ""
            pfad = await self._pack_pfad(schluessel, keys, vorbereitet=bool(effekte))
            if pfad is not None:
                if effekte:
                    tordner = self._basis.joinpath(*toene.ORDNER)
                    name = await self.hass.async_add_executor_job(_mit_toenen, self._ffmpeg(), tordner, effekte[0], pfad, effekte[1], effekte[2])
                    if name:
                        await self._spielen(self._url((*toene.ORDNER, MIX), name))
                        return await self._laenge(tordner / MIX / name)
                    vorlauf = await self._effekte_spielen(effekte[0], None, [])  # without ffmpeg: one after the other
                    await asyncio.sleep(max(0.0, vorlauf - NACHLAUF))
                await self._spielen(self._url(tuple(pfad.parent.relative_to(self._basis).parts), pfad.name))
                return await self._laenge(pfad)
            ohne_stimme = not text or (self.einst["nur_pack"] and self.einst["pack"] and not sprecher and not stimme_immer)
            if ohne_stimme:
                if text:
                    _LOGGER.debug("Caller: pack %s has no sound for %s", self.einst["pack"], keys or schluessel or text)
                return await self._effekte_spielen(*effekte) if effekte else 0.0
            vorlauf = 0.0
            if effekte:
                vorlauf = await self._effekte_spielen(effekte[0], None, [])
                await asyncio.sleep(max(0.0, vorlauf - NACHLAUF))
            stimme = self._stimme()
            if not stimme:
                _LOGGER.warning("Caller: no voice (TTS) available")
                return 0.0
            optionen = {"voice": sprecher} if sprecher and self._google(stimme) else self._optionen(stimme)
            if self._boxen:
                await self._dienst("tts", "speak", {"entity_id": stimme, "media_player_entity_id": self.einst["lautsprecher"],
                                                    "message": text, "cache": True, **({"options": optionen} if optionen else {})})
            if self._hoerer:
                from homeassistant.components.tts import generate_media_source_id

                await self._handy(generate_media_source_id(self.hass, text, engine=stimme, options=optionen, cache=True))
            # the voice: about 14 characters a second plus the start of the speakers
            return 1.0 + len(text) / 14 + NACHLAUF
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.warning("Caller could not play %s", schluessel or text, exc_info=True)
        return 0.0

    async def _pack_pfad(self, schluessel: str, keys: list[str] | None, vorbereitet: bool = False) -> Path | None:
        """The sound file of the pack for this announcement (several pack files joined), or None.

        `vorbereitet`: from the prepared pack when it has all of them (joined with the sound effects in Python)."""
        if keys:
            keys = _abspielbar(keys, self._pack)
        pack, ordner = self._pack, self._basis.joinpath(*ORDNER, self.einst["pack"])
        noetig = [k.lower() for k in (keys or ([schluessel] if schluessel else []))]
        if vorbereitet and noetig and all(k in self._norm for k in noetig):
            pack, ordner = self._norm, self._norm_ordner(self.einst["pack"])
        if keys and len(keys) > 1:
            datei = await self.hass.async_add_executor_job(_mischen, ordner, [pack[k] for k in keys])
            if datei:
                return ordner / MIX / datei
        if keys:
            schluessel = keys[0]
        if schluessel and schluessel.lower() in pack:
            return ordner / pack[schluessel.lower()]
        return None

    async def _effekte_spielen(self, kopf: list[str], bett: str | None, nach: list[str]) -> float:
        """Only the sound effects (no voice): one after the other, the crowd last."""
        tordner = self._basis.joinpath(*toene.ORDNER)
        namen = [*kopf, *([bett] if bett else []), *nach]
        if not namen:
            return 0.0
        name = await self.hass.async_add_executor_job(_verketten, tordner, namen) if len(namen) > 1 else namen[0]
        if not name or (len(namen) == 1 and not (tordner / name).is_file()):
            return 0.0
        pfad = tordner / MIX / name if len(namen) > 1 else tordner / name
        await self._spielen(self._url((*toene.ORDNER, MIX) if len(namen) > 1 else toene.ORDNER, name))
        return await self._laenge(pfad)

    async def _laenge(self, pfad: Path) -> float:
        return min(12.0, await self.hass.async_add_executor_job(_dauer, pfad)) + NACHLAUF

    async def _spielen(self, url: str, ansage: bool = True) -> None:
        if self._hoerer:
            await self._handy(url)
        if not self._boxen:
            return
        mit: list[str] = []
        ohne: list[str] = []
        for e in self.einst["lautsprecher"]:
            s = self.hass.states.get(e)
            (mit if ansage and s and int(s.attributes.get("supported_features") or 0) & MEDIA_ANNOUNCE else ohne).append(e)
        # Music Assistant rings a chime before every announcement: it delays and chops the caller, so not for DartNest
        reg = er.async_get(self.hass)
        ma = [e for e in mit if (x := reg.async_get(e)) is not None and x.platform == "music_assistant"]
        mit = [e for e in mit if e not in ma]
        for liste, extra in ((ma, {"announce": True, "extra": {"use_pre_announce": False}}), (mit, {"announce": True}), (ohne, {})):
            if liste:
                await self._dienst("media_player", "play_media", {"entity_id": liste, "media_content_id": url,
                                                                  "media_content_type": "music", **extra})

    async def vorlade_urls(self) -> list[str]:
        """Addresses of the sound effects, for a phone or tablet to load them before the game."""
        if not self._mit_effekten:
            return []
        from homeassistant.components import media_source
        from homeassistant.components.media_player.browse_media import async_process_play_media_url

        ordner = self._basis.joinpath(*toene.ORDNER)
        urls: list[str] = []
        for name in toene.ALLE:
            if not (ordner / toene.datei(name)).is_file():
                continue
            try:
                item = await media_source.async_resolve_media(self.hass, self._url(toene.ORDNER, toene.datei(name)), None)
            except Exception:  # the media folder is not there: nothing to load
                return urls
            urls.append(async_process_play_media_url(self.hass, item.url, allow_relative_url=True))
        return urls

    async def _handy(self, media_id: str) -> None:
        """Send a playable address (TTS or media file) to the phones and tablets that listen."""
        from homeassistant.components import media_source
        from homeassistant.components.media_player.browse_media import async_process_play_media_url

        item = await media_source.async_resolve_media(self.hass, media_id, None)
        self._melden({"url": async_process_play_media_url(self.hass, item.url, allow_relative_url=True)})

    @callback
    def _melden(self, daten: dict[str, Any]) -> None:
        for senden in list(self._hoerer):
            senden(daten)

    # -- making a pack ------------------------------------------------------------------

    def pack_texte(self, namen: list[str]) -> dict[str, str]:
        """File key → text of a full pack: scores 0–180, you require, game shot …, player names."""
        tx = self._t()
        # as words: with digits ("140!") the voice guessed the language and sometimes said another number
        texte = {str(p): (tx["180"] if p == 180 else tx["0"] if p == 0 else _zahlwort(p, self._sprache()) + "!")
                 for p in range(181) if p not in UNMOEGLICH}
        texte.update({"bust": tx["bust"], "game_on": tx["game_on"]})
        texte.update({k: tx["p_" + k] for k in ("require", "leg", "set", "match", "nine", "tournament", "walk")})
        texte.update({_slug(n): f"{n}!" for n in namen if n})
        return texte

    def pack_erzeugen(self, name: str, namen: list[str], sprecher: str | None, nur: list[str] | None, neu: bool = False,
                      merken: bool = False) -> None:
        """Start making a pack in the background (keeps files that already exist, so it can be resumed).

        A whole pack is remembered, so it continues after the daily limit or a restart; with merken also
        only some sounds made again (the ones the listening check found wrong).
        """
        if self._erzeuger and not self._erzeuger.done():
            return
        texte = self.pack_texte(namen)
        if nur:
            texte = {k: v for k, v in texte.items() if k in nur}
        self.erzeugung = {"pack": name, "fertig": 0, "gesamt": len(texte), "laeuft": True, "fehler": None, "falsch": []}
        nutzen = not (merken and nur)  # sounds made again after listening: the pack in use stays
        self._erzeuger = self.hass.async_create_background_task(self._erzeugen(name, texte, sprecher, neu, nutzen), "autodarts caller pack")
        if not nur:
            self.hass.async_create_task(self._auftrag_setzen({"pack": name, "sprecher": sprecher}))
        elif merken:
            self.hass.async_create_task(self._auftrag_setzen({"pack": name, "sprecher": sprecher, "nur": list(texte)}))

    async def _erzeugen(self, name: str, texte: dict[str, str], sprecher: str | None, neu: bool = False, nutzen: bool = True) -> None:
        from homeassistant.components.tts import async_get_media_source_audio, generate_media_source_id

        stimme = self._stimme()
        ordner = self._basis.joinpath(*ORDNER, name)
        st = self.erzeugung
        self._ffmpeg_bin = self._ffmpeg()
        try:
            if not stimme:
                st["fehler"] = "no voice"
                return
            google = self._google(stimme)
            await self.hass.async_add_executor_job(lambda: ordner.mkdir(parents=True, exist_ok=True))
            da = set() if neu else set(await self.hass.async_add_executor_job(_dateien, ordner))
            for f in await self.hass.async_add_executor_job(lambda: list((ordner / MIX).glob("*.wav"))):
                await self.hass.async_add_executor_job(f.unlink)  # joined sounds would keep the old voice
            fehler = 0
            for key, text in texte.items():
                if key in da:
                    st["fertig"] += 1
                    continue
                for versuch in range(VERSUCHE):
                    while True:
                        try:
                            mid = generate_media_source_id(
                                self.hass, text, engine=stimme, options={"preferred_format": "wav", **({"voice": sprecher} if sprecher else {})}, cache=False)
                            endung, daten = await async_get_media_source_audio(self.hass, mid)
                            break
                        except asyncio.CancelledError:
                            raise
                        except Exception as err:  # rate limit of the voice service: wait and try again
                            fehler += 1
                            if "per_day" in str(err) or "PerDay" in str(err):
                                st["fehler"] = "daily limit"  # the voice allows only so many a day: continues by itself later
                                self._wecken(NOCHMAL)
                                return
                            if fehler > 6:
                                st["fehler"] = str(err)[:200]
                                return
                            await asyncio.sleep(20 * fehler)
                    fehler = 0
                    await self.hass.async_add_executor_job(self._speichern_wav, ordner, key, endung, daten)
                    if google:
                        await asyncio.sleep(PAUSE)
                    # listen to a score sound: the voice sometimes says another number
                    if not key.isdigit() or await self._anhoeren(ordner, key) is not False:
                        break
                    _LOGGER.info("Caller pack %s: sound %s did not say its number (try %s)", name, key, versuch + 1)
                    if versuch == VERSUCHE - 1:
                        st["falsch"].append(key)
                st["fertig"] += 1
                if (nur := self._auftrag.get("nur")) and self._auftrag.get("pack") == name and key in nur:
                    await self._auftrag_setzen({**self._auftrag, "nur": [k for k in nur if k != key]})
            await self._auftrag_setzen({})
            if self._stt() is not None and not da:
                await self._gehoert_setzen(name, True)  # every score sound was listened to when it was made
            self._wecken(60)  # listen to packs made before 1.23
            if name != self.einst["pack"] and nutzen:
                await self.setzen({**self.einst, "pack": name})  # the pack just made is used right away
            elif name == self.einst["pack"]:
                await self._pack_lesen()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning("Making the caller pack failed", exc_info=True)
            st["fehler"] = str(err)[:200]
        finally:
            st["laeuft"] = False
            await self.hass.async_add_executor_job(_leer_weg, ordner)

    async def pack_pruefen(self, name: str, reparieren: bool = True) -> dict[str, Any]:
        """Look for a spoken direction in the sounds of a pack and cut it off (1.19 packs)."""
        ordner = self._basis.joinpath(*ORDNER, name)
        if ordner.parent != self._basis.joinpath(*ORDNER):
            return {"dateien": 0}
        bericht = await self.hass.async_add_executor_job(_pruefen, ordner, reparieren, self._ffmpeg())
        _LOGGER.info("Caller pack %s checked: %s", name, bericht)
        self.pruefung = {"pack": name, "repariert": reparieren, **bericht}
        if reparieren and name == self.einst["pack"]:
            await self._pack_lesen()
        return bericht

    async def pack_anhalten(self) -> None:
        """Stop making a pack (what is made stays); it does not continue by itself any more."""
        if self._erzeuger and not self._erzeuger.done():
            self._erzeuger.cancel()
            await asyncio.gather(self._erzeuger, return_exceptions=True)
        await self._auftrag_setzen({})
        if self.erzeugung:
            self.erzeugung = {**self.erzeugung, "laeuft": False, "fehler": "stopped"}

    async def _auftrag_setzen(self, auftrag: dict[str, Any]) -> None:
        if not auftrag and self._wecker:
            self._wecker()
            self._wecker = None
        if auftrag != self._auftrag:
            self._auftrag = auftrag
            await self._auftrag_store.async_save(auftrag)

    @callback
    def _wecken(self, sekunden: float) -> None:
        if self._wecker:
            self._wecker()

        @callback
        def weiter(_jetzt: Any) -> None:
            self._wecker = None
            if self._erzeuger and not self._erzeuger.done():
                return
            if (a := self._auftrag).get("pack"):
                nur = a.get("nur")
                if nur == []:  # all sounds made again
                    self.hass.async_create_task(self._auftrag_setzen({}))
                    return
                self.pack_erzeugen(a["pack"], self._namen(), a.get("sprecher"), nur, neu=bool(nur), merken=True)
            elif not (self._hoerprobe and not self._hoerprobe.done()):
                self.hass.async_create_task(self._naechstes_anhoeren())

        self._wecker = async_call_later(self.hass, sekunden, weiter)

    # -- listening to the score sounds (speech-to-text) ---------------------------------------

    def _stt(self) -> str | None:
        """A speech-to-text entity that understands the language of Home Assistant (Home Assistant Cloud first)."""
        try:
            from homeassistant.components import stt
        except ImportError:
            return None
        if stt.DOMAIN not in self.hass.config.components:
            return None
        ids = sorted(self.hass.states.async_entity_ids("stt"), key=lambda x: x != "stt.home_assistant_cloud")
        for eid in ids:
            ent = stt.async_get_speech_to_text_entity(self.hass, eid)
            if ent and self._stt_sprache(ent) and stt.AudioSampleRates.SAMPLERATE_16000 in ent.supported_sample_rates \
                    and stt.AudioFormats.WAV in ent.supported_formats and stt.AudioCodecs.PCM in ent.supported_codecs:
                return eid
        return None

    def _stt_sprache(self, ent: Any) -> str | None:
        sprache = str(self.hass.config.language)
        tags = list(ent.supported_languages)
        return next((t for t in tags if t.lower() == sprache.lower()), None) \
            or next((t for t in tags if t.lower().split("-")[0] == sprache.lower().split("-")[0]), None)

    async def _anhoeren(self, ordner: Path, key: str) -> bool | None:
        """Does the score sound of the key say its number? None when it cannot be told (no speech-to-text …)."""
        from homeassistant.components import stt

        eid = self._stt()
        datei = (await self.hass.async_add_executor_job(_dateien, ordner)).get(key)
        ent = stt.async_get_speech_to_text_entity(self.hass, eid) if eid else None
        if not ent or not datei:
            return None
        pcm = await self.hass.async_add_executor_job(_pcm, self._ffmpeg_bin, ordner / datei)
        if not pcm:
            return None
        meta = stt.SpeechMetadata(language=self._stt_sprache(ent) or "", format=stt.AudioFormats.WAV, codec=stt.AudioCodecs.PCM,
                                  bit_rate=stt.AudioBitRates.BITRATE_16, sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
                                  channel=stt.AudioChannels.CHANNEL_MONO)

        async def strom() -> Any:
            for i in range(0, len(pcm), 3200):
                yield pcm[i:i + 3200]

        try:
            ergebnis = await ent.internal_async_process_audio_stream(meta, strom())
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug("Speech-to-text failed for %s", key, exc_info=True)
            return None
        if ergebnis.result != stt.SpeechResultState.SUCCESS:
            return None
        gut = _passt(ergebnis.text or "", int(key), self._sprache())
        if gut is False:
            _LOGGER.info("Caller sound %s heard as %r", key, ergebnis.text)
        return gut

    def _ungehoert(self) -> list[str]:
        """Packs made by the voice (Meisterschaft …) whose score sounds were not listened to yet."""
        basis = self._basis.joinpath(*ORDNER)
        try:
            packs = [d.name for d in sorted(basis.iterdir()) if d.is_dir()] if basis.is_dir() else []
        except OSError:
            return []
        packs = [p for p in packs if p.startswith("Meisterschaft") and p not in self._gehoert]
        return sorted(packs, key=lambda p: p != self.einst["pack"])  # the pack in use first

    async def _gehoert_setzen(self, name: str, wert: bool | None) -> None:
        g = dict(self._gehoert)
        if wert:
            g[name] = True
        else:
            g.pop(name, None)
        if g != self._gehoert:
            self._gehoert = g
            await self._gehoert_store.async_save(g)

    async def _naechstes_anhoeren(self) -> None:
        if offen := await self.hass.async_add_executor_job(self._ungehoert):
            self.pack_anhoeren(offen[0])

    def pack_anhoeren(self, name: str) -> bool:
        """Listen to every score sound of a pack in the background; wrong ones are spoken again. False without speech-to-text."""
        if self._stt() is None or (self._hoerprobe and not self._hoerprobe.done()):
            return False
        self.pruefung = {"pack": name, "hoeren": True, "laeuft": True, "fertig": 0, "gesamt": 0, "falsch": [], "unklar": 0}
        self._hoerprobe = self.hass.async_create_background_task(self._pack_anhoeren(name), "autodarts caller listen")
        return True

    async def _pack_anhoeren(self, name: str) -> None:
        ordner = self._basis.joinpath(*ORDNER, name)
        st = self.pruefung
        self._ffmpeg_bin = self._ffmpeg()
        try:
            if ordner.parent != self._basis.joinpath(*ORDNER):
                return
            da = await self.hass.async_add_executor_job(_dateien, ordner)
            keys = sorted((k for k in da if k.isdigit() and k != "0"), key=int)
            st["gesamt"] = len(keys)
            for key in keys:
                gut = await self._anhoeren(ordner, key)
                if gut is False:
                    st["falsch"].append(key)
                elif gut is None:
                    st["unklar"] += 1
                st["fertig"] += 1
            if st["unklar"] > len(keys) / 2:
                return  # speech-to-text did not work: try again after the next start
            _LOGGER.info("Caller pack %s listened to: %s wrong (%s)", name, len(st["falsch"]), st["falsch"])
            if (auf := self._auftrag.get("pack")) and auf != name:
                return  # another pack is being made: this one is listened to again afterwards
            await self._gehoert_setzen(name, True)
            if not st["falsch"]:
                if not auf:
                    self._wecken(30)  # the next pack
                return
            # speak the wrong ones again (and what is still missing of a pack being made);
            # the old sound plays until the new one is there
            fehlt = [k for k in self.pack_texte(self._namen()) if k not in da] if auf == name else []
            nur = st["falsch"] + [k for k in fehlt if k not in st["falsch"]]
            if self._erzeuger and not self._erzeuger.done():
                self._erzeuger.cancel()
                await asyncio.gather(self._erzeuger, return_exceptions=True)
            m = re.fullmatch(r"Meisterschaft (\w+)", name)
            sprecher = m.group(1).lower() if m else self._auftrag.get("sprecher")
            self.pack_erzeugen(name, self._namen(), sprecher, nur, neu=True, merken=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.warning("Listening to the caller pack failed", exc_info=True)
        finally:
            st["laeuft"] = False

    async def pack_loeschen(self, name: str) -> None:
        """Delete a pack folder (only below autodarts/caller)."""
        if self._auftrag.get("pack") == name:
            await self.pack_anhalten()
        if self._erzeuger and not self._erzeuger.done() and self.erzeugung.get("pack") == name:
            self._erzeuger.cancel()
        ordner = self._basis.joinpath(*ORDNER, name)
        if ordner.parent == self._basis.joinpath(*ORDNER):
            await self.hass.async_add_executor_job(lambda: shutil.rmtree(ordner, ignore_errors=True))
        await self._gehoert_setzen(name, None)
        if self.einst["pack"] == name:
            await self.setzen({**self.einst, "pack": ""})

    async def _dienst(self, domain: str, name: str, daten: dict[str, Any]) -> None:
        await self.hass.services.async_call(domain, name, daten, blocking=True)
