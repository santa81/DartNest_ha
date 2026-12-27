"""Actions (services) for local X01 games. Registered once in async_setup."""

from __future__ import annotations

from typing import Any

from homeassistant.components.websocket_api import async_register_command
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.decorators import async_response, require_admin, websocket_command
from homeassistant.components.websocket_api.messages import event_message
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.service import async_register_admin_service
import voluptuous as vol

from .clips import ANLAESSE, KAMERAS as CLIP_KAMERAS
from .const import DOMAIN, EREIGNISSE
from .coordinator import DartsEntry, board_name, ist_haupt
from .fernseher import ANSICHTEN, EFFEKTE as TV_EFFEKTE
from .lichter import EFFEKTE, GRUNDLICHT, REGEL, wled_uebersicht
from .spiel import EINSTELLUNGEN, Spielleiter
from .spielarten import GRUPPEN

MODUS = vol.In(["straight", "double", "master"])
START = {
    vol.Optional("spiel"): vol.In(list(GRUPPEN)),
    vol.Optional("variante"): cv.string,
    vol.Optional("zahlen"): vol.In(["classic", "tactics", "random", "hidden"]),
    vol.Optional("runden"): vol.Coerce(int),
    vol.Optional("leben"): vol.Coerce(int),
    vol.Optional("zielwert"): vol.Coerce(int),
    vol.Optional("spieler"): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("startwert"): vol.Coerce(int),
    vol.Optional("einwurf"): MODUS,
    vol.Optional("auswurf"): MODUS,
    vol.Optional("legs"): vol.Coerce(int),
    vol.Optional("sets"): vol.Coerce(int),
    vol.Optional("bull_off"): cv.boolean,
    vol.Optional("bull_5050"): cv.boolean,
    vol.Optional("max_runden"): vol.All(vol.Coerce(int), vol.Range(0, 50)),
    vol.Optional("handicap"): {cv.string: vol.Coerce(int)},
}

DIENSTE = {
    "spiel_starten": vol.Schema(START),
    "turnier_starten": vol.Schema({**START, vol.Optional("turnier_modus", default="ko"): vol.In(["ko", "doppel_ko", "gruppen", "liga"])}),
    "spiel_abbrechen": vol.Schema({}),
    "turnier_weiter": vol.Schema({}),
    "turnier_abbrechen": vol.Schema({}),
    "weiter": vol.Schema({}),
    "rueckgaengig": vol.Schema({}),
    "wurf_aendern": vol.Schema({
        vol.Optional("aufnahme"): vol.Coerce(int),
        vol.Required("dart"): vol.Coerce(int),
        vol.Optional("feld", default=""): cv.string,
    }),
    "spieler_anlegen": vol.Schema({vol.Required("name"): cv.string}),
    "spieler_aendern": vol.Schema({
        vol.Required("id"): cv.string,
        vol.Optional("name"): cv.string,
        vol.Optional("loeschen", default=False): cv.boolean,
    }),
    "lichteffekte_setzen": vol.Schema({vol.Required("regeln"): [dict], vol.Optional("grundlicht"): dict}),
    "strom_setzen": vol.Schema({
        vol.Optional("schalter", default=""): vol.Any("", cv.entity_id),
        vol.Optional("leistung", default=""): vol.Any("", cv.entity_id),
        vol.Optional("einschalten", default=""): vol.Any("", cv.entity_id),
        vol.Optional("ausschalten", default=""): vol.Any("", cv.entity_id),
        vol.Optional("pc_online", default=""): vol.Any("", cv.entity_id),
    }),
    "lichteffekt_testen": vol.Schema({vol.Required("regel"): dict}),
    "fernseher_zeigen": vol.Schema({vol.Optional("geraete"): cv.entity_ids}),
    "fernseher_beenden": vol.Schema({vol.Optional("geraete"): cv.entity_ids}),
    "fernseher_setzen": vol.Schema({
        vol.Optional("geraete"): vol.Any(cv.entity_ids, []),
        vol.Optional("auto"): cv.boolean,
        vol.Optional("neuer_link", default=False): cv.boolean,
        vol.Optional("brett"): cv.boolean,
        vol.Optional("ansicht"): vol.In(ANSICHTEN),
        vol.Optional("alle"): cv.boolean,
        vol.Optional("effekte"): vol.In(TV_EFFEKTE),
    }),
    "clips_setzen": vol.Schema({
        vol.Optional("an"): cv.boolean,
        vol.Optional("kamera"): vol.In(CLIP_KAMERAS),
        vol.Optional("anlaesse"): [vol.In(ANLAESSE)],
        vol.Optional("anzahl"): vol.All(vol.Coerce(int), vol.Range(1, 200)),
        vol.Optional("wiederholung"): cv.boolean,
        vol.Optional("effekt"): cv.boolean,
    }),
    "clip_loeschen": vol.Schema({vol.Optional("id"): cv.string, vol.Optional("alle", default=False): cv.boolean}),
    "clip_speichern": vol.Schema({}),
    "pixel_setzen": vol.Schema({vol.Optional("an"): cv.boolean, vol.Optional("effekte"): cv.boolean}),
    "pixel_hinzufuegen": vol.Schema({vol.Required("adresse"): cv.string}),
    "pixel_entfernen": vol.Schema({vol.Required("adresse"): cv.string}),
    "pixel_testen": vol.Schema({vol.Optional("adresse"): cv.string}),
    "aufnahme_eintragen": vol.Schema({
        vol.Optional("spieler"): cv.string,
        vol.Required("punkte"): vol.All(vol.Coerce(int), vol.Range(0, 180)),
    }),
    "ansager_setzen": vol.Schema({vol.Required("einstellungen"): dict}),
    "ansager_testen": vol.Schema({vol.Optional("text"): cv.string, vol.Optional("sprecher"): cv.string}),
    "ansager_pack_anhalten": vol.Schema({}),
    "ansager_pack_erzeugen": vol.Schema({
        vol.Optional("name", default="Meisterschaft"): vol.All(cv.string, vol.Match(r"^[\w\- ]{1,40}$")),
        vol.Optional("sprecher"): cv.string,
        vol.Optional("nur"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("neu", default=False): cv.boolean,
    }),
    "ansager_pack_pruefen": vol.Schema({vol.Required("name"): vol.All(cv.string, vol.Match(r"^[\w\- ]{1,40}$")),
                                        vol.Optional("reparieren", default=True): cv.boolean,
                                        vol.Optional("anhoeren", default=False): cv.boolean}),
    "ansager_pack_loeschen": vol.Schema({vol.Required("name"): vol.All(cv.string, vol.Match(r"^[\w\- ]{1,40}$"))}),
    "statistik_loeschen": vol.Schema({
        vol.Optional("id"): cv.string,
        vol.Optional("verlauf", default=False): cv.boolean,
    }),
}


# Settings and everything that reaches other devices or deletes data: admins only.
# The game itself (start, throws, players, TV on/off) stays open for every user of the household.
NUR_ADMIN = frozenset({
    "lichteffekte_setzen", "lichteffekt_testen", "strom_setzen", "fernseher_setzen", "clips_setzen", "clip_loeschen",
    "pixel_setzen", "pixel_hinzufuegen", "pixel_entfernen", "pixel_testen", "ansager_setzen",
    "ansager_pack_erzeugen", "ansager_pack_pruefen", "ansager_pack_loeschen", "statistik_loeschen",
})
MIT_ANTWORT = frozenset({"spieler_anlegen", "ansager_pack_pruefen", "pixel_hinzufuegen"})


BOARD = vol.Optional("board")  # several boards: device id, config entry id or name of the board; without it the first board


def _eintraege(hass: HomeAssistant) -> list[DartsEntry]:
    """Loaded boards, the first board first."""
    return sorted(hass.config_entries.async_loaded_entries(DOMAIN), key=lambda e: not ist_haupt(e))


def _eintrag(hass: HomeAssistant, board: Any = None) -> DartsEntry:
    eintraege = _eintraege(hass)
    if not eintraege:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_set_up")
    if not board:
        return eintraege[0]
    board = str(board)
    geraet = dr.async_get(hass).async_get(board)
    for e in eintraege:
        if board == e.entry_id or (geraet is not None and e.entry_id in geraet.config_entries):
            return e
    for e in eintraege:
        if board.casefold() in (board_name(hass, e).casefold(), e.title.casefold()):
            return e
    raise ServiceValidationError(translation_domain=DOMAIN, translation_key="unknown_board", translation_placeholders={"board": board})


def _leiter(hass: HomeAssistant, board: Any = None) -> Spielleiter:
    return _eintrag(hass, board).runtime_data.spiel


async def _lichter(hass: HomeAssistant, name: str, d: dict[str, Any]) -> None:
    show = _eintrag(hass, d.get("board")).runtime_data.lichter
    try:
        if name == "lichteffekte_setzen":
            await show.setzen(d["regeln"], d.get("grundlicht"))
        else:
            show.abspielen(REGEL(d["regel"]))
    except vol.Invalid as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="light_rule", translation_placeholders={"error": str(err)}
        ) from err


def _ws_eintrag(hass: HomeAssistant, msg: dict[str, Any]) -> DartsEntry | None:
    try:
        return _eintrag(hass, msg.get("board"))
    except ServiceValidationError:
        return None


@websocket_command({vol.Required("type"): "autodarts/lichteffekte", BOARD: str})
@callback
def ws_lichteffekte(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Rules of the light effects for the lights card."""
    eintrag = _ws_eintrag(hass, msg)
    regeln = eintrag.runtime_data.lichter.regeln if eintrag else []
    grund = eintrag.runtime_data.lichter.grund if eintrag else GRUNDLICHT({})
    connection.send_result(msg["id"], {"regeln": regeln, "grundlicht": grund, "ereignisse": EREIGNISSE, "effekte": EFFEKTE, "wled": wled_uebersicht(hass)})


@websocket_command({vol.Required("type"): "autodarts/ansager", BOARD: str})
@async_response
async def ws_ansager(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Caller settings, voices, sound packs and walk-on songs for the caller card."""
    eintrag = _ws_eintrag(hass, msg)
    if not eintrag:
        connection.send_result(msg["id"], {"einstellungen": {}, "stimmen": [], "packs": {}, "songs": []})
        return
    connection.send_result(msg["id"], await eintrag.runtime_data.ansager.uebersicht())


@websocket_command({vol.Required("type"): "autodarts/ansager/hoeren", BOARD: str})
@callback
def ws_ansager_hoeren(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """The game card plays the caller on this phone or tablet: sends {"url"} or {"stop"} per announcement."""
    eintrag = _ws_eintrag(hass, msg)
    if not eintrag:
        connection.send_error(msg["id"], "not_loaded", "Autodarts is not set up")
        return

    @callback
    def senden(daten: dict[str, Any]) -> None:
        connection.send_message(event_message(msg["id"], daten))

    ansager = eintrag.runtime_data.ansager
    connection.subscriptions[msg["id"]] = ansager.hoeren(senden)
    connection.send_result(msg["id"])

    async def vorladen() -> None:
        if urls := await ansager.vorlade_urls():
            senden({"vorladen": urls})

    hass.async_create_task(vorladen())


@websocket_command({vol.Required("type"): "autodarts/tv/link", BOARD: str})
@require_admin
@callback
def ws_tv_link(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Link of the TV page for the TV card. The link holds the secret key, so it is never in a state."""
    eintrag = _ws_eintrag(hass, msg)
    connection.send_result(msg["id"], {"url": eintrag.runtime_data.fernseher.url() if eintrag else ""})


async def _ansager(hass: HomeAssistant, name: str, d: dict[str, Any]) -> dict[str, Any] | None:
    ansager = _eintrag(hass, d.get("board")).runtime_data.ansager
    if name.startswith("ansager_pack_"):
        ansager = ansager.werkstatt()  # the shared packs are made by one board
    if name == "ansager_testen":
        await ansager.testen(d.get("text"), d.get("sprecher"))
        return None
    if name == "ansager_pack_anhalten":
        await ansager.pack_anhalten()
        return None
    if name == "ansager_pack_erzeugen":
        namen = [str(p.get("name") or "") for p in _eintrag(hass, d.get("board")).runtime_data.spiel.daten["spieler"]]
        ansager.pack_erzeugen(d["name"], namen, d.get("sprecher"), d.get("nur"), d["neu"])
        return None
    if name == "ansager_pack_pruefen":
        if d["anhoeren"]:  # listen to every score sound (speech-to-text), wrong ones are spoken again
            return {"gestartet": ansager.pack_anhoeren(d["name"])}
        return await ansager.pack_pruefen(d["name"], d["reparieren"])
    if name == "ansager_pack_loeschen":
        await ansager.pack_loeschen(d["name"])
        return None
    try:
        await ansager.setzen(d["einstellungen"])
    except vol.Invalid as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="caller_settings", translation_placeholders={"error": str(err)}
        ) from err
    return None


def async_setup_services(hass: HomeAssistant) -> None:
    """Register all actions of the integration."""
    async_register_command(hass, ws_lichteffekte)
    async_register_command(hass, ws_ansager)
    async_register_command(hass, ws_ansager_hoeren)
    async_register_command(hass, ws_tv_link)

    async def ausfuehren(call: ServiceCall) -> ServiceResponse:
        d = call.data
        s = _leiter(hass, d.get("board"))
        name = call.service
        if name == "spiel_starten":
            await s.starten(d.get("spieler"), {k: d.get(k) for k in EINSTELLUNGEN})
        elif name == "turnier_starten":
            await s.turnier_starten(d.get("spieler"), {k: d.get(k) for k in EINSTELLUNGEN}, d["turnier_modus"])
        elif name == "turnier_weiter":
            await s.turnier_weiter()
        elif name == "turnier_abbrechen":
            await s.turnier_abbrechen()
        elif name == "spiel_abbrechen":
            await s.abbrechen()
        elif name == "weiter":
            await s.weiter()
        elif name == "rueckgaengig":
            await s.rueckgaengig()
        elif name == "wurf_aendern":
            await s.wurf_aendern(d.get("aufnahme"), d["dart"], d.get("feld", ""))
        elif name == "aufnahme_eintragen":
            await s.aufnahme_eintragen(d.get("spieler"), d["punkte"])
        elif name == "spieler_anlegen":
            sid = await s.spieler_anlegen(d["name"])
            return {"id": sid} if call.return_response else None
        elif name == "spieler_aendern":
            await s.spieler_aendern(d["id"], d.get("name"), d["loeschen"])
        elif name == "statistik_loeschen":
            await s.statistik_loeschen(d.get("id"), d["verlauf"])
        elif name == "strom_setzen":
            await s.strom_setzen({k: d[k] for k in ("schalter", "leistung", "einschalten", "ausschalten", "pc_online")})
        elif name in ("clips_setzen", "clip_loeschen", "clip_speichern"):
            clips = _eintrag(hass, d.get("board")).runtime_data.clips
            if name == "clips_setzen":
                await clips.setzen(d)
            elif name == "clip_speichern":
                await clips.jetzt_speichern()
            elif d.get("id") or d["alle"]:
                await clips.loeschen(None if d["alle"] else d["id"])
        elif name.startswith("pixel_"):
            px = _eintrag(hass, d.get("board")).runtime_data.pixel
            if name == "pixel_setzen":
                await px.setzen(d.get("an"), d.get("effekte"))
            elif name == "pixel_hinzufuegen":
                g = await px.hinzufuegen(d["adresse"])
                return g if call.return_response else None
            elif name == "pixel_entfernen":
                await px.entfernen(d["adresse"])
            else:
                await px.testen(d.get("adresse"))
        elif name.startswith("fernseher_"):
            tv = _eintrag(hass, d.get("board")).runtime_data.fernseher
            if name == "fernseher_zeigen":
                await tv.zeigen(d.get("geraete"))
            elif name == "fernseher_beenden":
                await tv.beenden(d.get("geraete"))
            else:
                await tv.setzen(d.get("geraete"), d.get("auto"), d["neuer_link"], d.get("brett"), d.get("ansicht"), d.get("alle"), d.get("effekte"))
        elif name in ("lichteffekte_setzen", "lichteffekt_testen"):
            await _lichter(hass, name, d)
        elif name in ("ansager_setzen", "ansager_testen", "ansager_pack_erzeugen", "ansager_pack_loeschen", "ansager_pack_pruefen", "ansager_pack_anhalten"):
            antwort = await _ansager(hass, name, d)
            return antwort if call.return_response else None
        return None

    for name, schema in DIENSTE.items():
        schema = schema.extend({BOARD: cv.string})
        antwort = SupportsResponse.OPTIONAL if name in MIT_ANTWORT else SupportsResponse.NONE
        if name in NUR_ADMIN:
            async_register_admin_service(hass, DOMAIN, name, ausfuehren, schema=schema, supports_response=antwort)
        else:
            hass.services.async_register(DOMAIN, name, ausfuehren, schema=schema, supports_response=antwort)


