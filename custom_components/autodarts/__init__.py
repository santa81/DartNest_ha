"""Autodarts integration: local Autodarts boards plus local games in Home Assistant.

Everything runs locally against the Board Manager (http://<host>:3180/api/...).
Local games with players, bot and statistics live in spiel.py and x01.py. Every board is a
config entry of its own; players, statistics and tournaments are shared (spiel.Ablage).
"""

from __future__ import annotations

from pathlib import Path

from homeassistant.components import panel_custom
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .ansager import Ansager
from .api import board_erstellen
from .assist import async_setup_assist
from .clips import Clips, async_setup_clips
from .const import CONF_HOST, CONF_PORT, DOMAIN, GERAETENAME, STANDARD_PORT
from .coordinator import DartsDaten, DartsEntry, SystemKoordinator, ZustandKoordinator, board_name, ist_haupt
from .fernseher import Fernseher, async_setup_tv
from .kamerawache import KameraWache
from .lichter import Lichtshow
from .pixel import PixelAnzeigen
from .protokoll import Protokoll
from .services import async_setup_services
from .spiel import Spielleiter, ablage_holen
from .verteiler import Bildverteiler
from .ziehen import ZiehWaechter

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.SELECT,
    Platform.UPDATE,
    Platform.EVENT,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


KARTEN_URL = f"/{DOMAIN}/autodarts-cards.js"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the actions and the dashboard cards once for the whole integration."""
    async_setup_services(hass)
    await _karten_anmelden(hass)
    await async_setup_tv(hass)
    await async_setup_clips(hass)
    return True


async def _karten_anmelden(hass: HomeAssistant) -> None:
    """Serve the dashboard cards and load them in every dashboard (no resource needed)."""
    if hass.http is None or "frontend" not in hass.config.components:
        return
    datei = Path(__file__).parent / "frontend" / "autodarts-cards.js"
    await hass.http.async_register_static_paths([StaticPathConfig(KARTEN_URL, str(datei), True)])
    version = (await async_get_integration(hass, DOMAIN)).version
    url = f"{KARTEN_URL}?v={version}"
    add_extra_js_url(hass, url)
    # own sidebar entry "Autodarts" with all cards as tabs, ready without any setup
    if "autodarts" not in hass.data.get("frontend_panels", {}):
        await panel_custom.async_register_panel(
            hass, frontend_url_path="autodarts", webcomponent_name="autodarts-panel", sidebar_title="DartNest",
            sidebar_icon="mdi:bullseye-arrow", module_url=url, require_admin=False,
        )


async def async_setup_entry(hass: HomeAssistant, entry: DartsEntry) -> bool:
    """Set up the board from a config entry.

    The board PC is often switched off by a smart plug. The integration still loads and
    reports "Offline" until the board answers again (see quality_scale.yaml).
    """
    board = board_erstellen(hass, entry.data[CONF_HOST], entry.data.get(CONF_PORT, STANDARD_PORT))
    haupt = ist_haupt(entry)
    endung = "" if haupt else f"_{entry.entry_id}"
    protokoll = Protokoll(hass, endung)
    await protokoll.laden()
    board.on_command = lambda pfad, fehler: protokoll.dazu("command", path=pfad, **({"error": fehler} if fehler else {}))
    zustand = ZustandKoordinator(hass, entry, board, protokoll)
    system = zustand.system = SystemKoordinator(hass, entry, board, zustand)
    await zustand.async_config_entry_first_refresh()
    await system.async_config_entry_first_refresh()
    geraet = DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=GERAETENAME if haupt else entry.title,
        manufacturer="Autodarts",
        model="Board Manager (local)",
        configuration_url=board.url,
    )
    ablage = ablage_holen(hass)
    spiel = Spielleiter(hass, board, zustand, ablage, entry.entry_id, haupt, lambda: board_name(hass, entry))
    await spiel.laden()
    lichter = Lichtshow(hass, endung, protokoll)
    await lichter.laden()

    def werkstatt() -> Ansager | None:
        """The board that makes and checks the sound packs (they are shared): the first one."""
        for le in ablage.alle():
            e = hass.config_entries.async_get_entry(le.kennung)
            if e is not None and hasattr(e, "runtime_data"):
                w: Ansager = e.runtime_data.ansager
                return w
        return None

    ansager = Ansager(hass, lambda: spiel.stand, lambda: [str(p.get("name") or "") for p in spiel.daten["spieler"]], endung,
                      lambda: werkstatt() or ansager)
    await ansager.laden()
    fernseher = Fernseher(hass, spiel)
    clips = Clips(hass)
    pixel = PixelAnzeigen(hass)
    entry.runtime_data = DartsDaten(board, zustand, system, geraet, spiel, lichter, ansager, fernseher, clips, pixel, Bildverteiler(hass, board),
                                    "" if haupt else f"{entry.entry_id}_")
    fernseher.daten = clips.daten = pixel.daten = entry.runtime_data
    spiel.clips_info = clips.attribute
    spiel.pixel_info = pixel.attribute
    clips.starten()
    pixel.starten()
    entry.async_on_unload(spiel.ereignis_hoerer(fernseher.ereignis))
    entry.async_on_unload(spiel.ereignis_hoerer(lichter.ereignis))
    entry.async_on_unload(spiel.ereignis_hoerer(ansager.ereignis))
    entry.async_on_unload(zustand.async_add_listener(spiel.board_aenderung))

    def grundlicht() -> None:
        lichter.grundlicht(spiel.lichtstand())

    entry.async_on_unload(zustand.async_add_listener(grundlicht))
    entry.async_on_unload(spiel.hoerer(grundlicht))
    waechter = ZiehWaechter(hass, board, zustand)
    entry.async_on_unload(zustand.async_add_listener(waechter.aenderung))
    entry.async_on_unload(waechter.abbrechen)
    wache = KameraWache(hass, board, zustand, system, spiel)
    entry.async_on_unload(system.async_add_listener(wache.aenderung))
    _assist(hass)
    entry.async_on_unload(lambda: _assist(hass, ohne=entry.entry_id))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


@callback
def _assist(hass: HomeAssistant, ohne: str | None = None) -> None:
    """Voice commands once for all boards; they go to the board somebody plays on."""
    daten = hass.data.setdefault(DOMAIN, {})
    noch = [e for e in hass.config_entries.async_loaded_entries(DOMAIN) if e.entry_id != ohne] if ohne else [True]
    if noch and "assist" not in daten:
        ablage = ablage_holen(hass)
        daten["assist"] = async_setup_assist(hass, ablage.aktuellster)
    elif not noch and (abmelden := daten.pop("assist", None)):
        abmelden()


async def async_unload_entry(hass: HomeAssistant, entry: DartsEntry) -> bool:
    """Unload a config entry."""
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok and entry.runtime_data.spiel:
        await entry.runtime_data.spiel.beenden()
        await entry.runtime_data.lichter.beenden()
        await entry.runtime_data.ansager.beenden()
        await entry.runtime_data.clips.beenden()
        await entry.runtime_data.pixel.beenden()
        await entry.runtime_data.bilder.beenden()
        await entry.runtime_data.zustand.protokoll.speichern()
    return ok
