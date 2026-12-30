"""TV scoreboard: a page without login for Fire TV, Google TV or any browser.

The page (frontend/tv.html) gets the game live over server-sent events. It shows the
scoreboard while a game runs and a rest screen (clock, ranking, last games) otherwise.
Several boards: every board has its own page; with "all boards" the page of a board shows
the games of all boards on one screen (frontend/tv-alle.html, one board page each).

Smart training: …/training is a big page of its own for the screen at the board
(frontend/training.html). Unlike the TV page it also has buttons: with the link one can
start a training, go on, undo, stop and add a player, nothing else.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import hmac
import json
import logging
from pathlib import Path
import secrets
from typing import TYPE_CHECKING, Any

from aiohttp import web
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.loader import async_get_integration

from . import auswertung, smart
from .board import Stream
from .clips import clip_antwort
from .const import DOMAIN
from .spiel import Spielleiter, modus_in

if TYPE_CHECKING:
    from .coordinator import DartsDaten

_LOGGER = logging.getLogger(__name__)

TV_URL = f"/{DOMAIN}/tv"
BILDER_URL = f"/{DOMAIN}/bilder"
# TV platforms DartNest can start the page on (only through their public actions)
PLATTFORMEN = ("androidtv", "androidtv_remote")
SILK = "com.amazon.cloud9"
PING = 20.0
TV_VERSION = f"{DOMAIN}_tv_version"
# dartboard next to the scoreboard: drawn board or the straightened image of a board camera
ANSICHTEN = ("graphic", "camera_1", "camera_2", "camera_3")
EFFEKTE = ("voll", "leicht", "aus")  # effects on the page: all, light (weak TVs: fewer particles, no shaking), none
_STROEME: tuple[Stream, ...] = ("cam0", "cam1", "cam2")
TRAINING_TAKT = 1 / 5  # seconds between two images on the training page: enough to see the darts, less work for the board PC
SILK_AUS = "DARTNEST_SILK_OFF"  # printed by the ADB command when Silk is switched off


def _adb_befehl(url: str) -> str:
    """Fire TV: Silk browser; marks a switched-off Silk; other Android TVs: their default browser."""
    oeffnen = f"am start -a android.intent.action.VIEW -d '{url}'"
    return (f"if pm list packages -e {SILK} | grep -q {SILK}; then {oeffnen} {SILK}; "
            f"elif pm path {SILK} >/dev/null 2>&1; then echo {SILK_AUS}; else {oeffnen}; fi")


def _fehler(schluessel: str, **platzhalter: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=schluessel, translation_placeholders=platzhalter or None)


class Fernseher:
    """Settings of the TV page and starting it on the TVs."""

    def __init__(self, hass: HomeAssistant, spiel: Spielleiter, daten: DartsDaten | None = None) -> None:
        self.hass = hass
        self.spiel = spiel
        self.daten = daten  # board, cameras and calibration (set once the integration is ready)

    @property
    def einst(self) -> dict[str, Any]:
        e: dict[str, Any] = self.spiel.eigen.setdefault("tv", {})
        if not e.get("token"):
            e["token"] = secrets.token_hex(16)
        e.setdefault("geraete", [])
        e.setdefault("auto", False)
        e.setdefault("brett", False)
        e.setdefault("alle", False)
        if e.get("ansicht") not in ANSICHTEN:
            e["ansicht"] = "camera_1"
        if e.get("effekte") not in EFFEKTE:
            e["effekte"] = "voll"
        return e

    def token_passt(self, token: str) -> bool:
        return hmac.compare_digest(token.encode(), str(self.einst["token"]).encode())

    def url(self) -> str:
        """Address of the page in the home network (the TV reaches Home Assistant directly)."""
        try:
            basis = get_url(self.hass, allow_external=False, allow_cloud=False, prefer_external=False)
        except NoURLAvailableError:
            try:
                basis = get_url(self.hass)
            except NoURLAvailableError:
                return ""  # no network address set in Home Assistant yet
        return f"{basis}{TV_URL}/{self.einst['token']}"

    def alle_zeigen(self) -> bool:
        """The page shows the games of all boards (several boards and switched on)."""
        return bool(self.einst["alle"]) and len(self.spiel.ablage.leiter) > 1

    def boards(self) -> dict[str, Any]:
        """For the page of all boards: name, own page and game state of each board."""
        liste = []
        for le in self.spiel.ablage.alle():
            eintrag = self.hass.config_entries.async_get_entry(le.kennung)
            f: Fernseher | None = getattr(getattr(eintrag, "runtime_data", None), "fernseher", None)
            if f is None:
                continue
            sp = le.spiel or {}
            liste.append({"name": le.name(), "token": f.einst["token"], "phase": sp.get("phase"), "id": sp.get("id"),
                          "ende": sp.get("ende"), "eigen": f is self})
        return {"boards": liste, "sprache": self.hass.config.language}

    async def setzen(self, geraete: list[str] | None, auto: bool | None, neuer_link: bool,
                     brett: bool | None = None, ansicht: str | None = None, alle: bool | None = None,
                     effekte: str | None = None) -> None:
        e = self.einst
        if effekte in EFFEKTE:
            e["effekte"] = effekte
        if alle is not None:
            e["alle"] = bool(alle)
        if geraete is not None:
            e["geraete"] = [g for g in dict.fromkeys(geraete) if g]
        if auto is not None:
            e["auto"] = bool(auto)
        if brett is not None:
            e["brett"] = bool(brett)
        if ansicht in ANSICHTEN:
            e["ansicht"] = ansicht
        if neuer_link:
            e["token"] = secrets.token_hex(16)
        self.spiel.einstellung_gespeichert()

    # ---------- page on the TV ----------

    def _plattform(self, eid: str) -> str:
        eintrag = er.async_get(self.hass).async_get(eid)
        return eintrag.platform if eintrag else ""

    def _ziele(self, geraete: list[str] | None) -> list[str]:
        ziele = [g for g in (geraete or self.einst["geraete"]) if g]
        if not ziele:
            raise _fehler("no_tv")
        for g in ziele:
            if self._plattform(g) not in PLATTFORMEN:
                raise _fehler("tv_unsupported", entity=g)
        return ziele

    async def zeigen(self, geraete: list[str] | None = None) -> None:
        url = self.url()
        ziele = self._ziele(geraete)
        if not url:
            raise _fehler("tv_no_url")
        for eid in ziele:
            p = self._plattform(eid)
            try:
                if p == "androidtv":
                    # Fire TV: Silk browser; other Android TVs: their default browser
                    await self._dienst("media_player", "turn_on", eid)
                    await self._dienst("androidtv", "adb_command", eid, {"command": _adb_befehl(url)})
                    zustand = self.hass.states.get(eid)
                    antwort = str(zustand.attributes.get("adb_response") or "") if zustand else ""
                    if SILK_AUS in antwort:
                        raise _fehler("tv_silk_off", entity=eid)
                    if "Error" in antwort:
                        raise _fehler("tv_failed", entity=eid, error=antwort.strip().splitlines()[-1])
                else:  # androidtv_remote
                    await self._dienst("media_player", "turn_on", eid)
                    await self._dienst("media_player", "play_media", eid, {"media_content_type": "url", "media_content_id": url})
            except ServiceValidationError:
                raise
            except HomeAssistantError as err:
                raise _fehler("tv_failed", entity=eid, error=str(err)) from err

    async def beenden(self, geraete: list[str] | None = None) -> None:
        for eid in self._ziele(geraete):
            p = self._plattform(eid)
            try:
                if p == "androidtv":
                    await self._dienst("androidtv", "adb_command", eid, {"command": "HOME"})
                elif fernbedienung := self._fernbedienung(eid):  # androidtv_remote
                    await self.hass.services.async_call("remote", "send_command", {"entity_id": fernbedienung, "command": "HOME"}, blocking=True)
            except HomeAssistantError as err:
                raise _fehler("tv_failed", entity=eid, error=str(err)) from err

    def _fernbedienung(self, eid: str) -> str | None:
        reg = er.async_get(self.hass)
        eintrag = reg.async_get(eid)
        if not eintrag or not eintrag.device_id:
            return None
        for e in er.async_entries_for_device(reg, eintrag.device_id):
            if e.domain == "remote":
                return e.entity_id
        return None

    async def _dienst(self, domain: str, dienst: str, eid: str, daten: dict[str, Any] | None = None) -> None:
        await self.hass.services.async_call(domain, dienst, {"entity_id": eid, **(daten or {})}, blocking=True)

    def ereignis(self, typ: str, daten: dict[str, Any]) -> None:
        """Show the page by itself when a game starts (if switched on)."""
        if typ == "game_started" and self.einst["auto"] and self.einst["geraete"]:
            self.hass.async_create_task(self._auto())

    async def _auto(self) -> None:
        try:
            await self.zeigen()
        except HomeAssistantError as err:
            _LOGGER.warning("TV page could not be started: %s", err)

    # ---------- data for the page ----------

    def kamera(self) -> int | None:
        """Index of the board camera the page may show now (0–2), or None (drawn board).

        Only while the board detects: with the detection stopped the cameras are black."""
        e, d = self.einst, self.daten
        if not e["brett"] or not e["ansicht"].startswith("camera_") or d is None:
            return None
        nr = int(e["ansicht"][-1]) - 1
        laeuft = d.zustand.online and bool((d.zustand.data or {}).get("laeuft"))
        return nr if laeuft and self._kalibrierung(nr) else None

    def _kalibrierung(self, nr: int) -> dict[str, Any] | None:
        if self.daten is None:
            return None
        netz: dict[str, Any] | None = ((self.daten.system.data or {}).get("netz") or {}).get(str(nr))
        return netz

    def _brett(self) -> dict[str, Any] | None:
        e = self.einst
        if not e["brett"]:
            return None
        nr = self.kamera()
        return {"ansicht": e["ansicht"], "kamera": None if nr is None else nr + 1, "kalibrierung": None if nr is None else self._kalibrierung(nr)}

    def live(self) -> dict[str, Any]:
        sp = self.spiel
        rang = []
        for s in sp.daten["spieler"]:
            g = sp.daten["statistik"].get(s["id"], {})
            pr = sp.daten.get("profil", {}).get(s["id"], {})
            rang.append({
                "name": s["name"],
                "elo": round(pr.get("elo", auswertung.ELO_START)),
                "avg": round(g["punkte"] / g["darts"] * 3, 1) if g.get("darts") else 0,
                "spiele": g.get("spiele", 0),
                "siege": g.get("siege", 0),
                "n180": g.get("n180", 0),
            })
        rang.sort(key=lambda r: (-r["elo"], -r["avg"]))
        return {
            "spiel": sp.spiel_attribute(),
            "rang": rang[:8],
            "verlauf": [
                {"zeit": v.get("zeit"), "modus": modus_in(v.get("modus"), self.hass.config.language), "gewinner": v.get("gewinner"),
                 "spieler": [{"name": x.get("name"), "sieger": x.get("sieger"), "legs": x.get("legs")} for x in v.get("spieler") or []]}
                for v in (sp.daten.get("verlauf") or [])[:5]
            ],
            "sprache": self.hass.config.language,
            "effekte": self.einst["effekte"],
            "brett": self._brett(),
            "clip": self.daten.clips.neuester() if self.daten is not None else None,
            # the page reloads itself when another version answers (after an update)
            "version": self.hass.data.get(TV_VERSION),
        }


    def training(self) -> dict[str, Any]:
        """Data of the training page: the game, the players to choose from and the state of the board."""
        sp = self.spiel
        zustand = self.daten.zustand if self.daten is not None else None
        d = (zustand.data or {}) if zustand is not None else {}
        spieler = []
        for s in sp.daten["spieler"]:
            sitzungen = sp.daten.get("profil", {}).get(s["id"], {}).get("smart") or []
            spieler.append({"id": s["id"], "name": s["name"], "trainings": len(sitzungen), "letzte": [[x["s"], x["b"]] for x in sitzungen[-5:]]})
        return {
            "spiel": sp.spiel_attribute(),
            "ids": [s.get("id") for s in (sp.spiel or {}).get("spieler") or []],
            "spieler": spieler,
            # the last visits, to correct a dart: number of the visit, player, darts
            "aufnahmen": [{"i": z["i"], "s": z["s"], "d": z["d"]} for z in ((sp.stand or {}).get("verlauf") or [])[-12:]],
            "auswahl": [x for x in (sp.daten.get("letzte") or {}).get("spieler") or [] if any(s["id"] == x for s in spieler)],
            "abschluss": bool((sp.daten.get("letzte") or {}).get("abschluss")),
            "board": {"online": bool(zustand and zustand.online), "laeuft": bool(d.get("laeuft")),
                      "ziehen": str(d.get("status") or "").lower().startswith("takeout")},
            "kameras": self.training_kameras(),
            "sprache": self.hass.config.language,
            "version": self.hass.data.get(TV_VERSION),
        }

    def training_kameras(self) -> dict[str, dict[str, Any]]:
        """Calibration of each camera (1–3) the training page may show now: only during a smart training, while the board detects."""
        sp, d = self.spiel.spiel, self.daten
        if d is None or not sp or sp["einstellungen"].get("spiel") != "smart" or self.spiel.spiel_attribute().get("phase") != "laeuft":
            return {}
        if not d.zustand.online or not (d.zustand.data or {}).get("laeuft"):
            return {}
        return {str(nr + 1): k for nr in range(len(_STROEME)) if (k := self._kalibrierung(nr))}

    async def _wurf(self, d: dict[str, Any]) -> None:
        """Correct one dart: the point on the board, "M" for a miss or "" to remove it."""
        aufnahme, dart, x, y, feld = d.get("aufnahme"), d.get("dart"), d.get("x"), d.get("y"), d.get("feld")
        if type(aufnahme) is not int or aufnahme < 0 or type(dart) is not int or not 0 <= dart <= 2:
            raise _fehler("unknown_visit")
        if _kommazahl(x) and _kommazahl(y):
            await self.spiel.wurf_aendern(aufnahme, dart, "", (float(x), float(y)))  # type: ignore[arg-type]
        elif feld == "gefallen":
            await self.spiel.wurf_aendern(aufnahme, dart, "M", gefallen=True)
        elif feld in ("M", ""):
            await self.spiel.wurf_aendern(aufnahme, dart, feld)
        else:
            raise _fehler("unknown_field", field=str(feld)[:10])

    async def training_aktion(self, d: dict[str, Any]) -> None:
        """A button of the training page."""
        was, sp = d.get("aktion"), self.spiel
        if was == "start":
            spieler = d.get("spieler")
            if not isinstance(spieler, list) or not all(isinstance(x, str) for x in spieler):
                raise _fehler("no_player")
            await sp.starten(spieler, {"spiel": "smart", "runden": _ganzzahl(d.get("bloecke")), "bull_off": False, "abschluss": d.get("abschluss") is True})
        elif was == "spieler":
            await sp.spieler_anlegen(str(d.get("name") or ""))
        elif was in ("weiter", "zurueck", "ende", "wurf", "freigeben"):
            # an old page must not touch another game that was started meanwhile
            if not sp.spiel or sp.spiel["einstellungen"].get("spiel") != "smart":
                raise _fehler("no_game")
            if was == "wurf":
                await self._wurf(d)
                return
            await {"weiter": sp.weiter, "zurueck": sp.rueckgaengig, "ende": sp.abbrechen, "freigeben": sp.board_freigeben}[was]()
        else:
            raise _fehler("no_game")


def _kommazahl(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) <= 1.5


def _ganzzahl(v: Any) -> int:
    return v if isinstance(v, int) else 0


def _fernseher_fuer(hass: HomeAssistant, token: str) -> Fernseher | None:
    for eintrag in hass.config_entries.async_loaded_entries(DOMAIN):
        f: Fernseher = eintrag.runtime_data.fernseher
        if f.token_passt(token):
            return f
    return None


class TvSeite(HomeAssistantView):
    """The page itself, without login (the address contains a secret key)."""

    url = TV_URL + "/{token}"
    name = "autodarts:tv"
    requires_auth = False

    def __init__(self, html: str, alle_html: str = "") -> None:
        self._html = html
        self._alle = alle_html

    async def get(self, request: web.Request, token: str) -> web.Response:
        f = _fernseher_fuer(request.app["hass"], token)
        if f is None:
            return web.Response(status=404)
        html = self._alle if self._alle and f.alle_zeigen() else self._html
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


class TvOverlay(TvSeite):
    """Same page as a see-through overlay for OBS or Streamlabs (browser source)."""

    url = TV_URL + "/{token}/overlay"
    name = "autodarts:tv:overlay"


class TvEinzeln(TvSeite):
    """The page of one board, also when it is set to show all boards (inside the page of all boards)."""

    url = TV_URL + "/{token}/einzeln"
    name = "autodarts:tv:einzeln"


class TvBoards(HomeAssistantView):
    """Page of all boards: which boards there are and which of them play (server-sent events)."""

    url = TV_URL + "/{token}/boards"
    name = "autodarts:tv:boards"
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        f = _fernseher_fuer(hass, token)
        if f is None:
            return web.Response(status=404)
        antwort = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        await antwort.prepare(request)
        neu = asyncio.Event()
        abmelden = [f.spiel.hoerer(neu.set)]  # every board tells all others about its changes (Spielleiter.nur_melden)
        alt = ""
        try:
            while True:
                text = json.dumps(f.boards(), ensure_ascii=False, default=str)
                if text != alt:
                    alt = text
                    await antwort.write(f"data: {text}\n\n".encode())
                neu.clear()
                try:
                    await asyncio.wait_for(neu.wait(), PING)
                except TimeoutError:
                    await antwort.write(b": ping\n\n")
                    continue
                await asyncio.sleep(0.5)
        except (ConnectionResetError, ConnectionError):
            pass
        finally:
            for ab in abmelden:
                ab()
        return antwort


class TvClip(HomeAssistantView):
    """A highlight clip for the replay on the page."""

    url = TV_URL + "/{token}/clip/{name}"
    name = "autodarts:tv:clip"
    requires_auth = False

    async def get(self, request: web.Request, token: str, name: str) -> web.StreamResponse:
        f = _fernseher_fuer(request.app["hass"], token)
        if f is None or f.daten is None:
            return web.Response(status=404)
        return await clip_antwort([f.daten.clips], name)


class TvLive(HomeAssistantView):
    """Live data of the page as server-sent events: one message per change."""

    url = TV_URL + "/{token}/live"
    name = "autodarts:tv:live"
    requires_auth = False

    @staticmethod
    def _daten(f: Fernseher) -> dict[str, Any]:
        return f.live()

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        f = _fernseher_fuer(hass, token)
        if f is None:
            return web.Response(status=404)
        antwort = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        await antwort.prepare(request)
        neu = asyncio.Event()
        abmelden: list[Callable[[], None]] = [f.spiel.hoerer(neu.set)]
        if f.daten is not None:
            # the camera on the page follows the board (online, detection running, calibration)
            abmelden += [f.daten.zustand.async_add_listener(neu.set), f.daten.system.async_add_listener(neu.set)]
        alt = ""
        try:
            while True:
                text = json.dumps(self._daten(f), ensure_ascii=False, default=str)
                if text != alt:
                    alt = text
                    await antwort.write(f"data: {text}\n\n".encode())
                neu.clear()
                try:
                    await asyncio.wait_for(neu.wait(), PING)
                except TimeoutError:
                    # a named event, so the page sees that the connection is alive (a comment line is invisible to it)
                    await antwort.write(b"event: ping\ndata: 1\n\n")
                    continue
                await asyncio.sleep(0.12)  # several changes of one dart in one message
        except (ConnectionResetError, ConnectionError):
            pass
        finally:
            for ab in abmelden:
                ab()
        return antwort


class Training(TvSeite):
    """The training page of a board."""

    url = TV_URL + "/{token}/training"
    name = "autodarts:tv:training"


class TrainingLive(TvLive):
    """Live data of the training page."""

    url = TV_URL + "/{token}/training/live"
    name = "autodarts:tv:training:live"

    @staticmethod
    def _daten(f: Fernseher) -> dict[str, Any]:
        return f.training()


class TrainingAktion(HomeAssistantView):
    """Buttons of the training page (only what the training needs, see Fernseher.training_aktion)."""

    url = TV_URL + "/{token}/training/aktion"
    name = "autodarts:tv:training:aktion"
    requires_auth = False

    async def post(self, request: web.Request, token: str) -> web.Response:
        f = _fernseher_fuer(request.app["hass"], token)
        if f is None:
            return web.Response(status=404)
        if request.content_type != "application/json":  # other sites could send a plain form without asking the browser
            return web.Response(status=415)
        try:
            d = await request.json()
        except ValueError:
            return web.Response(status=400)
        if not isinstance(d, dict):
            return web.Response(status=400)
        try:
            await f.training_aktion(d)
        except ServiceValidationError as err:
            return self.json({"fehler": err.translation_key}, 400)
        return self.json({"ok": True})


class TrainingStatistik(HomeAssistantView):
    """Statistics of one player for the training page: hit rate and dart positions per number."""

    url = TV_URL + "/{token}/training/statistik"
    name = "autodarts:tv:training:statistik"
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.Response:
        f = _fernseher_fuer(request.app["hass"], token)
        sid = request.query.get("spieler")
        if f is None or not any(s["id"] == sid for s in f.spiel.daten["spieler"]):
            return web.Response(status=404)
        return self.json(smart.statistik(f.spiel.daten.get("profil", {}).get(sid, {})))


class TvKamera(HomeAssistantView):
    """Live image of the chosen board camera for the page (only while the page may show it)."""

    url = TV_URL + "/{token}/kamera/{nr}"
    name = "autodarts:tv:kamera"
    requires_auth = False

    async def get(self, request: web.Request, token: str, nr: str) -> web.StreamResponse | None:
        hass: HomeAssistant = request.app["hass"]
        f = _fernseher_fuer(hass, token)
        kamera = f.kamera() if f is not None else None
        if f is None or f.daten is None or kamera is None or nr != str(kamera + 1):
            return web.Response(status=404)
        return await f.daten.bilder.mjpeg(request, _STROEME[int(nr) - 1])


class TrainingKamera(HomeAssistantView):
    """Live image of a board camera for the training page (only during a smart training)."""

    url = TV_URL + "/{token}/training/kamera/{nr}"
    name = "autodarts:tv:training:kamera"
    requires_auth = False

    async def get(self, request: web.Request, token: str, nr: str) -> web.StreamResponse:
        f = _fernseher_fuer(request.app["hass"], token)
        if f is None or f.daten is None or nr not in f.training_kameras():
            return web.Response(status=404)
        return await f.daten.bilder.mjpeg(request, _STROEME[int(nr) - 1], TRAINING_TAKT)


async def async_setup_tv(hass: HomeAssistant) -> None:
    """Register the page once for the whole integration."""
    hass.data[TV_VERSION] = str((await async_get_integration(hass, DOMAIN)).version or "")
    if hass.http is None:
        return
    ordner = Path(__file__).parent / "frontend"
    html = await hass.async_add_executor_job((ordner / "tv.html").read_text, "utf-8")
    alle = await hass.async_add_executor_job((ordner / "tv-alle.html").read_text, "utf-8")
    training = await hass.async_add_executor_job((ordner / "training.html").read_text, "utf-8")
    # the boards and backgrounds of both pages: plain pictures, no key needed
    await hass.http.async_register_static_paths([StaticPathConfig(BILDER_URL, str(ordner / "bilder"), True)])
    hass.http.register_view(TvSeite(html, alle))
    hass.http.register_view(Training(training))
    hass.http.register_view(TrainingLive())
    hass.http.register_view(TrainingAktion())
    hass.http.register_view(TrainingKamera())
    hass.http.register_view(TrainingStatistik())
    hass.http.register_view(TvOverlay(html))
    hass.http.register_view(TvEinzeln(html))
    hass.http.register_view(TvBoards())
    hass.http.register_view(TvClip())
    hass.http.register_view(TvLive())
    hass.http.register_view(TvKamera())
