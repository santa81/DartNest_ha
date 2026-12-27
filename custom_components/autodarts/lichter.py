"""Light effects on game events: chosen lights blink, flash, pulse, show a colour, a rainbow,
the light's own effect (WLED, Hue) or a WLED preset.

The rules are kept by the integration (storage autodarts.lichter) and edited in the
lights card or with the action autodarts.lichteffekte_setzen. After an effect every
light goes back to the state it had before, unless the rule says otherwise ("danach").

A WLED device is put back as a whole: any change of colour, brightness or effect ends its
active preset, and a preset changes all segments and outputs of the controller. So the preset
(or playlist) that ran before is selected again; without one every changed part is restored.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import colorsys
from dataclasses import dataclass, field
import logging
import random
from typing import Any
import uuid

from homeassistant.components.light.const import ColorMode
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
import voluptuous as vol

from .const import EREIGNISSE
from .protokoll import Protokoll

_LOGGER = logging.getLogger(__name__)

EFFEKTE = [
    "farbe", "blinken", "blitz", "pulsieren", "herzschlag", "stroboskop", "ausblenden", "wechsel",
    "regenbogen", "welle", "konfetti", "lauflicht", "funkeln", "polizei", "feuer", "gewitter",
    "lampe", "preset",
]
OHNE_FARBE = {"regenbogen", "welle", "konfetti", "polizei", "feuer"}
# "lampe" = an effect of the light itself (WLED, Hue …), "preset" = a WLED preset
WLED_ZAHLEN = {"speed": "tempo", "segment_speed": "tempo", "intensity": "staerke", "segment_intensity": "staerke"}
# colour mode -> attribute that holds the exact colour (hs_color would lose the white channel)
FARBMODI: dict[str, str] = {ColorMode.HS: "hs_color", ColorMode.XY: "xy_color", ColorMode.RGB: "rgb_color",
                            ColorMode.RGBW: "rgbw_color", ColorMode.RGBWW: "rgbww_color"}
# what happens after the effect: state from before, stay as the effect ends, off, a WLED preset
DANACH = ["vorher", "bleiben", "aus", "preset"]
# effects that may end in a dark phase: with "bleiben" the colour stays on
WECHSELHAFT = {"blinken", "blitz", "pulsieren", "herzschlag", "stroboskop", "lauflicht", "funkeln", "gewitter"}
# WLED reports a selected preset with a delay: a new effect within this time still counts from the state before
NACHLAUF = 5.0
# Zigbee and Wi-Fi lights cope with about two commands per second
TAKT = 0.5


def _licht(wert: Any) -> str:
    text = str(wert)
    if not text.startswith("light."):
        raise vol.Invalid("only lights")  # noqa: TRY003
    return text


REGEL = vol.Schema({
    vol.Optional("id"): str,
    vol.Required("ereignis"): vol.In(EREIGNISSE),
    vol.Required("lichter"): vol.All([_licht], vol.Length(min=1)),
    vol.Optional("effekt", default="farbe"): vol.In(EFFEKTE),
    vol.Optional("farbe", default=[255, 0, 0]): vol.All(
        vol.ExactSequence([vol.All(vol.Coerce(int), vol.Range(0, 255))] * 3), list
    ),
    vol.Optional("farbe2", default=[0, 0, 255]): vol.All(
        vol.ExactSequence([vol.All(vol.Coerce(int), vol.Range(0, 255))] * 3), list
    ),
    vol.Optional("helligkeit", default=100): vol.All(vol.Coerce(int), vol.Range(1, 100)),
    vol.Optional("dauer", default=3): vol.All(vol.Coerce(float), vol.Range(1, 60)),
    vol.Optional("aktiv", default=True): bool,
    vol.Optional("lampen_effekt", default=""): str,
    vol.Optional("preset", default=""): str,
    vol.Optional("danach", default="vorher"): vol.In(DANACH),
    vol.Optional("danach_preset", default=""): str,
    vol.Optional("tempo"): vol.Any(None, vol.All(vol.Coerce(int), vol.Range(0, 255))),
    vol.Optional("staerke"): vol.Any(None, vol.All(vol.Coerce(int), vol.Range(0, 255))),
})


_FARBE = vol.All(vol.ExactSequence([vol.All(vol.Coerce(int), vol.Range(0, 255))] * 3), list)
# the colour of the lights during a game: one while the board is free, one from the end of a visit until the darts are out
GRUNDLICHT = vol.Schema({
    vol.Optional("aktiv", default=False): bool,
    vol.Optional("lichter", default=list): [_licht],
    vol.Optional("frei", default=[0, 255, 0]): _FARBE,
    vol.Optional("ziehen", default=[255, 0, 0]): _FARBE,
    vol.Optional("helligkeit", default=15): vol.All(vol.Coerce(int), vol.Range(1, 100)),
})


def wled_geraet(hass: HomeAssistant, licht: str) -> str | None:
    """Device id if the light belongs to a WLED device."""
    eintrag = er.async_get(hass).async_get(licht)
    return eintrag.device_id if eintrag and eintrag.platform == "wled" else None


def wled_teile(hass: HomeAssistant, licht: str) -> dict[str, list[str]]:
    """Everything of the WLED device a light belongs to: lights (main last), presets, playlists, palettes, speed, intensity."""
    geraet = wled_geraet(hass, licht)
    if not geraet:
        return {}
    teile: dict[str, list[str]] = {k: [] for k in ("licht", "haupt", "playlist", "preset", "tempo", "staerke", "palette")}
    for e in er.async_entries_for_device(er.async_get(hass), geraet):
        if e.platform != "wled" or e.disabled_by:
            continue
        if e.domain == "light":
            teile["haupt" if e.translation_key == "main" else "licht"].append(e.entity_id)
        elif e.domain == "select" and e.translation_key in ("preset", "playlist"):
            teile[e.translation_key].append(e.entity_id)
        elif e.domain == "select" and e.translation_key in ("color_palette", "segment_color_palette"):
            teile["palette"].append(e.entity_id)
        elif e.domain == "number" and e.translation_key in WLED_ZAHLEN:
            teile[WLED_ZAHLEN[e.translation_key]].append(e.entity_id)
    teile["licht"] += teile.pop("haupt")
    return teile


def wled_uebersicht(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """For the lights card: WLED lights with their presets, whether speed/intensity exist and which one is the whole device."""
    aus: dict[str, dict[str, Any]] = {}
    for e in er.async_get(hass).entities.values():
        if e.domain != "light" or e.platform != "wled" or e.disabled_by:
            continue
        teile = wled_teile(hass, e.entity_id)
        presets: list[str] = []
        for sel in teile.get("preset", []):
            if (s := hass.states.get(sel)) and isinstance(s.attributes.get("options"), list):
                presets += [o for o in s.attributes["options"] if o not in presets]
        aus[e.entity_id] = {"presets": presets, "tempo": bool(teile.get("tempo") or teile.get("staerke")),
                            "haupt": e.translation_key == "main"}
    return aus


def _bunt(ton: float) -> tuple[int, ...]:
    return tuple(round(x * 255) for x in colorsys.hsv_to_rgb(ton % 1, 1, 1))


def regel_pruefen(daten: dict[str, Any]) -> dict[str, Any]:
    """Validate one rule and give it an id."""
    r: dict[str, Any] = REGEL(daten)
    r.setdefault("id", uuid.uuid4().hex[:8])
    return r


@dataclass
class WledStand:
    """A WLED device while effects run on it."""

    teile: dict[str, list[str]]
    vorher: dict[str, State]  # all its parts before the first effect
    laeufe: set[str] = field(default_factory=set)
    beruehrt: set[str] = field(default_factory=set)  # parts that an effect may have changed
    neues_preset: bool = False  # goes on with a preset chosen in the rule


class Lichtshow:
    """Plays the effects of the stored rules."""

    def __init__(self, hass: HomeAssistant, endung: str = "", protokoll: Protokoll | None = None) -> None:
        self.hass = hass
        self._protokoll = protokoll
        # every board has its own lights; the first board keeps the store of the time before several boards
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"autodarts.lichter{endung}")
        self.regeln: list[dict[str, Any]] = []
        self._vorher: dict[str, State] = {}  # state of each light before its effect, until it is restored
        self._wled: dict[str, WledStand] = {}  # WLED devices with a running effect
        self._wled_letzte: dict[str, tuple[float, dict[str, State]]] = {}  # just restored: when, state
        self._besitz: dict[str, str] = {}  # light -> run that currently drives it
        self._laeufe: dict[str, asyncio.Task[None]] = {}
        self.grund: dict[str, Any] = GRUNDLICHT({})
        self._grund_soll: str | None = None  # "frei", "ziehen" or None (no game)
        self._grund_vorher: dict[str, State] = {}  # the lights before the game, until they are put back
        self._grund_wled: dict[str, WledStand] = {}
        self._grund_aufgabe: asyncio.Task[None] | None = None

    async def laden(self) -> None:
        daten = await self._store.async_load() or {}
        self.regeln = []
        for r in daten.get("regeln") or []:
            try:
                self.regeln.append(regel_pruefen(r))
            except vol.Invalid as err:
                _LOGGER.warning("Light rule ignored: %s", err)
        try:
            self.grund = GRUNDLICHT(daten.get("grundlicht") or {})
        except vol.Invalid as err:
            _LOGGER.warning("Board status light ignored: %s", err)

    async def setzen(self, regeln: Iterable[dict[str, Any]], grundlicht: dict[str, Any] | None = None) -> None:
        neu, grund = [regel_pruefen(dict(r)) for r in regeln], None if grundlicht is None else GRUNDLICHT(grundlicht)
        self.regeln = neu
        if grund is not None and grund != self.grund:
            await self._grund_beenden()  # a running game sets the new colours with the next state of the board
            self.grund = grund
        await self._store.async_save({"regeln": self.regeln, "grundlicht": self.grund})

    # ---------- colour while playing: board free or pull the darts ----------

    @callback
    def grundlicht(self, soll: str | None) -> None:
        """Called with every state of the board and the game; does something only when it changes."""
        if not self.grund["aktiv"]:
            soll = None
        if soll == self._grund_soll:
            return
        if soll and not self._grund_soll:
            self._grund_merken()
        self._grund_soll = soll
        self._notieren("board_light", state={"frei": "free", "ziehen": "pull"}.get(soll or "", "off"))
        self._grund_starten()

    @callback
    def _notieren(self, art: str, **daten: Any) -> None:
        """For the board log: a light that changes at the board can look like a hand to it."""
        if self._protokoll:
            self._protokoll.dazu(art, **daten)

    @callback
    def _grund_starten(self) -> None:
        if self._grund_vorher and (self._grund_aufgabe is None or self._grund_aufgabe.done()):
            self._grund_aufgabe = self.hass.async_create_background_task(self._grund_lauf(), "autodarts board light")

    @callback
    def _grund_merken(self) -> None:
        """Remember the lights as they are before the game (or before an effect that runs right now)."""
        for e in self.grund["lichter"]:
            if e in self._grund_vorher or not (s := self._vorher.get(e) or self.hass.states.get(e)) or s.state not in (STATE_ON, STATE_OFF):
                continue
            if g := wled_geraet(self.hass, e):
                if g not in self._grund_wled:
                    if w := self._wled.get(g):
                        self._grund_wled[g] = WledStand(w.teile, dict(w.vorher))
                    else:
                        teile = wled_teile(self.hass, e)
                        self._grund_wled[g] = WledStand(teile, {x: z for liste in teile.values() for x in liste if (z := self.hass.states.get(x))})
                self._grund_wled[g].beruehrt.add(e)
                s = self._grund_wled[g].vorher.get(e) or s
            self._grund_vorher[e] = s

    async def _grund_lauf(self) -> None:
        while True:
            soll = self._grund_soll
            if soll is None:
                await self._grund_zurueck()
            else:
                await self._grund_faerben(soll)
            if soll == self._grund_soll:
                return

    async def _grund_faerben(self, soll: str) -> None:
        for e in list(self._grund_vorher):
            if e in self._besitz:  # its effect comes here again when it is over
                continue
            liste = ((s := self.hass.states.get(e)) and s.attributes.get("effect_list")) or []
            ruhig = next((x for x in ("Solid", "off", "None") if x in liste), None)
            try:
                await self._an([e], tuple(self.grund[soll]), self.grund["helligkeit"], 0.3, {"effect": ruhig} if ruhig else None)
            except Exception:  # a light that does not answer must not break the game
                _LOGGER.warning("Could not set the board status light %s", e, exc_info=True)

    async def _grund_zurueck(self) -> None:
        """No game any more: the lights as they were before it, a WLED device with its preset."""
        for g in list(self._grund_wled):
            if g not in self._wled:
                w = self._grund_wled.pop(g)
                for e in w.beruehrt:
                    self._grund_vorher.pop(e, None)
                await self._wled_zurueck(g, w)
        geraete = {e for w in self._grund_wled.values() for e in w.beruehrt}
        for e in [x for x in self._grund_vorher if x not in geraete and x not in self._besitz]:
            await self._stellen(e, self._grund_vorher.pop(e))

    async def _grund_beenden(self) -> None:
        self._grund_soll = None
        if self._grund_aufgabe and not self._grund_aufgabe.done():
            await asyncio.gather(self._grund_aufgabe, return_exceptions=True)
        await self._grund_zurueck()

    @callback
    def ereignis(self, typ: str, daten: dict[str, Any]) -> None:
        """Game event from the game manager."""
        for r in self.regeln:
            if r["aktiv"] and r["ereignis"] == typ:
                self.abspielen(r)

    @callback
    def abspielen(self, regel: dict[str, Any]) -> None:
        lichter = [e for e in regel["lichter"] if (s := self.hass.states.get(e)) and s.state in ("on", "off")]
        if not lichter:
            return
        lauf = uuid.uuid4().hex
        geraete: dict[str, str] = {}  # light -> WLED device
        for e in lichter:
            if g := wled_geraet(self.hass, e):
                geraete[e] = g
                self._wled_merken(g, e, lauf, regel)
        for e in lichter:
            if e not in self._vorher:
                stand = self._wled[geraete[e]].vorher.get(e) if e in geraete else None
                self._vorher[e] = stand or self.hass.states.get(e)  # type: ignore[assignment]
            alt = self._besitz.get(e)
            self._besitz[e] = lauf
            if alt and alt in self._laeufe:
                self._laeufe[alt].cancel()
        self._notieren("light_effect", event=regel.get("ereignis"), effect=regel["effekt"], brightness=regel.get("helligkeit"), seconds=regel.get("dauer"))
        self._laeufe[lauf] = self.hass.async_create_background_task(self._lauf(lauf, regel, lichter, geraete), "autodarts light effect")

    @callback
    def _wled_merken(self, geraet: str, licht: str, lauf: str, regel: dict[str, Any]) -> None:
        """Remember a WLED device as a whole before the first effect on it."""
        if geraet not in self._wled:
            teile = wled_teile(self.hass, licht)
            zeit, vorher = self._wled_letzte.pop(geraet, (0.0, {}))
            if not vorher or self.hass.loop.time() - zeit > NACHLAUF:
                vorher = {e: s for liste in teile.values() for e in liste if (s := self.hass.states.get(e))}
            self._wled[geraet] = WledStand(teile, vorher)
        w = self._wled[geraet]
        w.laeufe.add(lauf)
        w.beruehrt.add(licht)
        if regel["effekt"] == "preset":  # changes the whole device
            w.beruehrt.update(w.vorher)
        elif regel["effekt"] == "lampe":
            w.beruehrt.update(z for k in ("tempo", "staerke") if regel.get(k) is not None for z in w.teile[k])

    async def beenden(self) -> None:
        for task in list(self._laeufe.values()):
            task.cancel()
        await asyncio.gather(*self._laeufe.values(), return_exceptions=True)
        await self._grund_beenden()

    async def _lauf(self, lauf: str, r: dict[str, Any], lichter: list[str], geraete: dict[str, str]) -> None:
        try:
            await self._effekt(r, lichter)
        except asyncio.CancelledError:
            pass
        except Exception:  # a light that does not answer must not break the game
            _LOGGER.warning("Light effect failed", exc_info=True)
        finally:
            eigene = [e for e in lichter if self._besitz.get(e) == lauf]
            for e in eigene:
                del self._besitz[e]
            self._laeufe.pop(lauf, None)
            fertig: dict[str, WledStand] = {}  # WLED devices without a further effect
            for g in dict.fromkeys(geraete.values()):
                self._wled[g].laeufe.discard(lauf)
                if not self._wled[g].laeufe:
                    fertig[g] = self._wled.pop(g)
            # lights that show the state of the board do not go back, they get its colour again
            for e in self._grund_vorher:
                if e in eigene:
                    eigene.remove(e)
                    self._vorher.pop(e, None)
                for w in fertig.values():
                    w.beruehrt.discard(e)
            await self._danach(r, eigene, geraete, {g: w for g, w in fertig.items() if w.beruehrt})
            self._grund_starten()

    async def _danach(self, r: dict[str, Any], eigene: list[str], geraete: dict[str, str], fertig: dict[str, WledStand]) -> None:
        """After the effect: as before, stay, off or a WLED preset."""
        if r["danach"] in ("bleiben", "aus"):
            for e in eigene:
                self._vorher.pop(e, None)
            try:
                if r["danach"] == "aus":
                    # a preset may have switched on other parts of the device
                    weitere = [e for w in fertig.values() for e in w.teile["licht"] if e in w.beruehrt and e not in eigene]
                    if ziel := eigene + weitere:
                        await self._dienst("turn_off", ziel, {})
                elif eigene and r["effekt"] in WECHSELHAFT:
                    await self._an(eigene, tuple(r["farbe"]), r["helligkeit"], 0.3)
            except Exception:
                _LOGGER.warning("Could not switch the lights after the effect", exc_info=True)
            return
        if r["danach"] == "preset":
            for g in {geraete[e] for e in eigene if e in geraete}:
                if w := fertig.get(g) or self._wled.get(g):
                    self._preset_vormerken(w, r["danach_preset"])
        await self._zurueck([e for e in eigene if geraete.get(e) not in fertig])
        for g, w in fertig.items():
            await self._wled_zurueck(g, w)
            for e in w.teile["licht"]:
                if e not in self._besitz:
                    self._vorher.pop(e, None)

    @staticmethod
    def _preset_vormerken(w: WledStand, name: str) -> None:
        """Go on with this preset instead of the state before."""
        for e in w.teile["preset"]:
            if (s := w.vorher.get(e)) and name in (s.attributes.get("options") or []):
                w.vorher[e] = State(e, name, s.attributes)
                w.neues_preset = True
        if w.neues_preset:
            for e in w.teile["playlist"]:
                w.vorher.pop(e, None)

    async def _effekt(self, r: dict[str, Any], lichter: list[str]) -> None:
        rgb, hell, dauer, art = tuple(r["farbe"]), r["helligkeit"], r["dauer"], r["effekt"]
        ende = asyncio.get_running_loop().time() + dauer

        def noch() -> bool:
            return bool(asyncio.get_running_loop().time() < ende)

        if art == "farbe":
            await self._an(lichter, rgb, hell, 0.3)
            await asyncio.sleep(dauer)
        elif art == "lampe":
            await self._lampen_effekt(r, lichter, rgb, hell)
            await asyncio.sleep(dauer)
        elif art == "preset":
            await self._preset(r, lichter, rgb, hell)
            await asyncio.sleep(dauer)
        elif art == "blinken":
            while noch():
                await self._an(lichter, rgb, hell, 0)
                await asyncio.sleep(TAKT)
                await self._aus(lichter)
                await asyncio.sleep(TAKT)
        elif art == "blitz":
            while noch():
                await self._an(lichter, rgb, 100, 0)
                await asyncio.sleep(TAKT / 2)
                await self._an(lichter, rgb, max(1, hell // 10), 0)
                await asyncio.sleep(TAKT * 1.5)
        elif art == "regenbogen":
            ton = 0.0
            while noch():
                farbe = _bunt(ton)
                await self._an(lichter, farbe, hell, TAKT * 1.2)
                await asyncio.sleep(TAKT * 1.2)
                ton = (ton + 1 / 8) % 1
        elif art == "pulsieren":
            while noch():
                await self._an(lichter, rgb, hell, 1)
                await asyncio.sleep(1)
                await self._an(lichter, rgb, max(1, hell // 8), 1)
                await asyncio.sleep(1)
        else:
            await self._mehr(art, r, lichter, rgb, hell, dauer, noch)

    async def _mehr(self, art: str, r: dict[str, Any], lichter: list[str], rgb: tuple[int, ...], hell: int,
                    dauer: float, noch: Callable[[], bool]) -> None:
        """The further effects; several of them give each light its own colour."""
        schwach = max(1, hell // 8)
        if art == "herzschlag":
            while noch():
                for h, pause in ((hell, TAKT * 0.4), (schwach, TAKT * 0.4), (hell, TAKT * 0.4), (schwach, TAKT * 2)):
                    await self._an(lichter, rgb, h, 0)
                    await asyncio.sleep(pause)
        elif art == "stroboskop":
            while noch():
                await self._an(lichter, (255, 255, 255) if rgb == (0, 0, 0) else rgb, 100, 0)
                await asyncio.sleep(TAKT * 0.6)
                await self._aus(lichter)
                await asyncio.sleep(TAKT * 0.6)
        elif art == "ausblenden":
            await self._an(lichter, rgb, hell, 0)
            await asyncio.sleep(TAKT)
            await self._an(lichter, rgb, 1, max(dauer - TAKT * 2, 0.5))
            await asyncio.sleep(dauer - TAKT)
        elif art == "wechsel":
            farben = [rgb, tuple(r["farbe2"])]
            i = 0
            while noch():
                await self._an(lichter, farben[i % 2], hell, TAKT)
                await asyncio.sleep(TAKT * 2)
                i += 1
        elif art in ("welle", "konfetti", "feuer"):
            ton = 0.0
            while noch():
                paare = []
                for n, e in enumerate(lichter):
                    if art == "welle":
                        paare.append((e, _bunt(ton + n / len(lichter)), hell))
                    elif art == "konfetti":
                        paare.append((e, _bunt(random.random()), hell))
                    else:  # flickering fire: orange to red, changing brightness
                        paare.append((e, _bunt(random.uniform(0.0, 0.09)), max(1, round(hell * random.uniform(0.35, 1)))))
                await self._einzeln(paare, TAKT * 0.8)
                await asyncio.sleep(random.uniform(TAKT * 0.6, TAKT * 1.2) if art == "feuer" else TAKT * 1.2)
                ton = (ton + 1 / 12) % 1
        elif art == "polizei":
            rot, blau = (255, 0, 0), (0, 40, 255)
            i = 0
            while noch():
                await self._einzeln([(e, rot if (n + i) % 2 else blau, hell) for n, e in enumerate(lichter)], 0)
                await asyncio.sleep(TAKT)
                i += 1
        elif art == "lauflicht":
            await self._an(lichter, rgb, schwach, 0)
            i = 0
            while noch():
                vorne = lichter[i % len(lichter)]
                await self._an([vorne], rgb, hell, 0)
                await asyncio.sleep(TAKT)
                await self._an([vorne], rgb, schwach, TAKT * 0.5)
                i += 1
        elif art == "funkeln":
            await self._an(lichter, rgb, schwach, 0)
            while noch():
                e = random.choice(lichter)
                await self._an([e], rgb, hell, 0)
                await asyncio.sleep(TAKT * 0.5)
                await self._an([e], rgb, schwach, TAKT)
                await asyncio.sleep(random.uniform(TAKT * 0.3, TAKT * 1.2))
        else:  # gewitter: dim light, now and then a few bright flashes
            await self._an(lichter, rgb, max(1, hell // 12), 0.3)
            while noch():
                await asyncio.sleep(random.uniform(TAKT * 1.5, TAKT * 4))
                for _ in range(random.randint(1, 3)):
                    await self._an(lichter, (255, 255, 255), 100, 0)
                    await asyncio.sleep(TAKT * 0.3)
                    await self._an(lichter, rgb, max(1, hell // 12), 0)
                    await asyncio.sleep(TAKT * 0.4)

    async def _einzeln(self, paare: list[tuple[str, tuple[int, ...], int]], uebergang: float) -> None:
        """Each light its own colour, all at the same time."""
        await asyncio.gather(*(self._an([e], farbe, h, uebergang) for e, farbe, h in paare))

    async def _lampen_effekt(self, r: dict[str, Any], lichter: list[str], rgb: tuple[int, ...], hell: int) -> None:
        """The light's own effect (e.g. WLED "Fireworks"); lights without it show the colour."""
        name = r["lampen_effekt"]
        for e in lichter:
            for k in ("tempo", "staerke"):
                if r.get(k) is not None:
                    for z in wled_teile(self.hass, e).get(k, []):
                        await self.hass.services.async_call("number", "set_value", {"entity_id": z, "value": r[k]}, blocking=True)
        mit = [e for e in lichter if name and name in (((s := self.hass.states.get(e)) and s.attributes.get("effect_list")) or [])]
        if mit:
            await self._an(mit, rgb, hell, 0, {"effect": name})
        if rest := [e for e in lichter if e not in mit]:
            await self._an(rest, rgb, hell, 0.3)

    async def _preset(self, r: dict[str, Any], lichter: list[str], rgb: tuple[int, ...], hell: int) -> None:
        """A WLED preset; other lights show the colour."""
        rest = []
        for e in lichter:
            auswahl = [z for z in wled_teile(self.hass, e).get("preset", [])
                       if r["preset"] in (((s := self.hass.states.get(z)) and s.attributes.get("options")) or [])]
            if not auswahl:
                rest.append(e)
            for z in auswahl:
                await self.hass.services.async_call("select", "select_option", {"entity_id": z, "option": r["preset"]}, blocking=True)
        if rest:
            await self._an(rest, rgb, hell, 0.3)

    def _farbig(self, e: str) -> bool:
        s = self.hass.states.get(e)
        modi = set((s.attributes.get("supported_color_modes") or []) if s else [])
        return bool(modi & set(FARBMODI))

    async def _an(self, lichter: list[str], rgb: tuple[int, ...], hell: int, uebergang: float, extra: dict[str, Any] | None = None) -> None:
        farbig = [e for e in lichter if self._farbig(e)]
        rest = [e for e in lichter if e not in farbig]
        daten: dict[str, Any] = {"brightness_pct": hell, "transition": uebergang, **(extra or {})}
        if farbig:
            await self._dienst("turn_on", farbig, {**daten, "rgb_color": list(rgb)})
        if rest:
            await self._dienst("turn_on", rest, daten)

    async def _aus(self, lichter: list[str]) -> None:
        await self._dienst("turn_off", lichter, {"transition": 0})

    async def _dienst(self, name: str, lichter: list[str], daten: dict[str, Any]) -> None:
        await self.hass.services.async_call("light", name, {"entity_id": lichter, **daten}, blocking=True)

    async def _wled_zurueck(self, geraet: str, w: WledStand) -> None:
        """Put a WLED device back: its preset or playlist from before, otherwise every part an effect changed."""
        def merken() -> None:
            if geraet not in self._wled:
                self._wled_letzte[geraet] = (self.hass.loop.time(), w.vorher)

        merken()
        wahl = next((s for k in ("playlist", "preset") for e in w.teile[k]
                     if (s := w.vorher.get(e)) and s.state in (s.attributes.get("options") or [])), None)
        folge = [e for k in ("licht", "tempo", "staerke", "palette") for e in w.teile[k] if e in w.beruehrt]
        if wahl:  # a preset need not contain the brightness; selecting it comes last, any later change would end it
            folge = [e for e in w.teile["licht"] if e in w.beruehrt
                     and not (w.neues_preset and (s := w.vorher.get(e)) and s.state != STATE_ON)] + [wahl.entity_id]
        for e in folge:
            if geraet in self._wled:  # a new effect has taken over, it restores from the same state
                return
            if stand := w.vorher.get(e):
                await self._stellen(e, stand, wled=True, nur_hell=wahl is not None)
        merken()

    async def _zurueck(self, lichter: list[str]) -> None:
        """Put every light back the way it was before the effect."""
        for e in lichter:
            if e in self._besitz or not (s := self._vorher.get(e)):  # a new effect has taken over
                continue
            await self._stellen(e, s, wled=wled_geraet(self.hass, e) is not None)
            if e not in self._besitz:
                self._vorher.pop(e, None)

    async def _stellen(self, e: str, s: State, wled: bool = False, nur_hell: bool = False) -> None:
        """Bring one light, number or select to a remembered state."""
        try:
            if s.domain == "number":
                if s.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    await self.hass.services.async_call("number", "set_value", {"entity_id": e, "value": float(s.state)}, blocking=True)
            elif s.domain == "select":
                if s.state in (s.attributes.get("options") or []):
                    await self.hass.services.async_call("select", "select_option", {"entity_id": e, "option": s.state}, blocking=True)
            elif s.state == STATE_ON:
                await self._dienst("turn_on", [e], self._lichtdaten(e, s, wled, nur_hell))
            elif s.state == STATE_OFF:
                await self._dienst("turn_off", [e], {})
        except Exception:
            _LOGGER.warning("Could not restore %s", e, exc_info=True)

    def _lichtdaten(self, e: str, s: State, wled: bool, nur_hell: bool) -> dict[str, Any]:
        a = s.attributes
        daten: dict[str, Any] = {}
        if a.get("brightness") is not None:
            daten["brightness"] = a["brightness"]
        if nur_hell:
            return daten
        modus = a.get("color_mode")
        if modus in FARBMODI:
            if farbe := a.get(FARBMODI[modus]):
                daten[FARBMODI[modus]] = farbe
            elif a.get("hs_color"):
                daten["hs_color"] = a["hs_color"]
        elif modus == ColorMode.COLOR_TEMP and a.get("color_temp_kelvin"):
            daten["color_temp_kelvin"] = a["color_temp_kelvin"]
        elif modus == ColorMode.WHITE and "brightness" in daten and not wled:  # the WLED integration ignores "white"
            daten["white"] = daten.pop("brightness")
        jetzt = self.hass.states.get(e)
        # WLED reports its effect with a delay, so it is always sent
        if (wled and a.get("effect")) or (jetzt and jetzt.attributes.get("effect") != a.get("effect")):
            liste = a.get("effect_list") or []
            zurueck = next((x for x in (a.get("effect"), "Solid", "off", "None") if x in liste), None)
            if zurueck:
                daten["effect"] = zurueck
        return daten
