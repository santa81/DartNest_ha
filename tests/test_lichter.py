"""Light effects on game events."""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar
from unittest.mock import patch

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.autodarts import lichter as lichter_modul
from custom_components.autodarts.const import DOMAIN
from tests.test_spiel import _board, _spieler

FARBIG = {"supported_color_modes": ["hs"], "color_mode": "hs", "hs_color": [30.0, 50.0], "brightness": 120}
WEISS = {"supported_color_modes": ["color_temp"], "color_mode": "color_temp", "color_temp_kelvin": 3000, "brightness": 200}


@pytest.fixture
def lampen(hass: HomeAssistant) -> list[tuple[str, str, dict[str, Any]]]:
    """Fake light services that change the state like a real light."""
    aufrufe: list[tuple[str, str, dict[str, Any]]] = []

    async def dienst(call: ServiceCall) -> None:
        for e in call.data["entity_id"]:
            aufrufe.append((call.service, e, dict(call.data)))
            alt = hass.states.get(e)
            hass.states.async_set(e, "on" if call.service == "turn_on" else "off", alt.attributes if alt else {})

    hass.services.async_register("light", "turn_on", dienst)
    hass.services.async_register("light", "turn_off", dienst)
    hass.states.async_set("light.bunt", "on", FARBIG)
    hass.states.async_set("light.weiss", "on", WEISS)
    hass.states.async_set("light.aus", "off", {"supported_color_modes": ["onoff"]})
    hass.states.async_set("light.weg", "unavailable", {})
    return aufrufe


async def _setzen(hass: HomeAssistant, regeln: list[dict[str, Any]]) -> None:
    await hass.services.async_call(DOMAIN, "lichteffekte_setzen", {"regeln": regeln}, blocking=True)


async def _fertig(hass: HomeAssistant, show: lichter_modul.Lichtshow) -> None:
    await asyncio.gather(*show._laeufe.values(), return_exceptions=True)
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def schnell():
    with patch.object(lichter_modul, "TAKT", 0.05):
        yield


async def test_regeln_speichern_und_lesen(hass: HomeAssistant, geladen, hass_ws_client, hass_storage) -> None:
    await _setzen(hass, [{"ereignis": "one_eighty", "lichter": ["light.bunt"], "effekt": "regenbogen"}])
    show = geladen.runtime_data.lichter
    assert show.regeln[0]["dauer"] == 3 and show.regeln[0]["aktiv"] and len(show.regeln[0]["id"]) == 8
    assert hass_storage["autodarts.lichter"]["data"]["regeln"] == show.regeln
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "autodarts/lichteffekte"})
    antwort = await ws.receive_json()
    assert antwort["result"]["regeln"][0]["effekt"] == "regenbogen"
    assert "bust" in antwort["result"]["ereignisse"] and "pulsieren" in antwort["result"]["effekte"]
    with pytest.raises(ServiceValidationError):
        await _setzen(hass, [{"ereignis": "gibtsnicht", "lichter": ["light.bunt"]}])
    with pytest.raises(ServiceValidationError):
        await _setzen(hass, [{"ereignis": "bust", "lichter": ["switch.x"]}])
    # rules are loaded again after a restart; broken ones are skipped
    hass_storage["autodarts.lichter"]["data"]["regeln"].append({"ereignis": "kaputt"})
    await show.laden()
    assert len(show.regeln) == 1


async def test_ws_ohne_eintrag(hass: HomeAssistant, geladen, hass_ws_client) -> None:
    await hass.config_entries.async_unload(geladen.entry_id)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "autodarts/lichteffekte"})
    assert (await ws.receive_json())["result"]["regeln"] == []


@pytest.mark.parametrize("effekt", [e for e in lichter_modul.EFFEKTE if e not in ("lampe", "preset")])
async def test_effekte_und_zurueck(hass: HomeAssistant, geladen, lampen, effekt: str) -> None:
    show = geladen.runtime_data.lichter
    await _setzen(hass, [{"ereignis": "bust", "lichter": ["light.bunt", "light.weiss", "light.aus", "light.weg"],
                          "effekt": effekt, "farbe": [0, 0, 255], "dauer": 1, "helligkeit": 80},
                         {"ereignis": "bust", "lichter": ["light.weg"], "aktiv": True},
                         {"ereignis": "bust", "lichter": ["light.bunt"], "aktiv": False}])
    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz):
        show.ereignis("dart", {})
        assert not show._laeufe
        show.ereignis("bust", {})
        await _fertig(hass, show)
    farbe = [a for a in lampen if a[0] == "turn_on" and a[1] == "light.bunt" and "rgb_color" in a[2]]
    assert farbe and "rgb_color" not in next(a for a in lampen if a[1] == "light.aus" and a[0] == "turn_on")[2]
    # everything back as before
    assert lampen[-3:] == [
        ("turn_on", "light.bunt", {"entity_id": ["light.bunt"], "brightness": 120, "hs_color": [30.0, 50.0]}),
        ("turn_on", "light.weiss", {"entity_id": ["light.weiss"], "brightness": 200, "color_temp_kelvin": 3000}),
        ("turn_off", "light.aus", {"entity_id": ["light.aus"]}),
    ]
    assert not show._vorher and not show._besitz


_echt = asyncio.sleep


async def _kurz(sekunden: float) -> None:
    await _echt(min(sekunden, 0.05))


async def test_uebernahme_und_testen(hass: HomeAssistant, geladen, lampen) -> None:
    show = geladen.runtime_data.lichter
    await hass.services.async_call(DOMAIN, "lichteffekt_testen", {"regel": {"ereignis": "bust", "lichter": ["light.bunt", "light.weiss"],
                                                                             "effekt": "blinken", "dauer": 5}}, blocking=True)
    await asyncio.sleep(0.1)
    # a second effect takes over one light: the first run gives it back only to the new run
    show.abspielen(lichter_modul.regel_pruefen({"ereignis": "checkout", "lichter": ["light.bunt"], "effekt": "farbe", "dauer": 1}))
    await asyncio.sleep(0.05)
    await show.beenden()
    await hass.async_block_till_done()
    assert hass.states.get("light.bunt").state == "on"
    zurueck = [a for a in lampen if a[1] == "light.bunt" and "hs_color" in a[2]]
    assert len(zurueck) == 1 and not show._vorher
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "lichteffekt_testen", {"regel": {"ereignis": "bust", "lichter": []}}, blocking=True)
    # no usable light: nothing runs
    show.abspielen(lichter_modul.regel_pruefen({"ereignis": "bust", "lichter": ["light.weg"]}))
    assert not show._laeufe


async def test_fehler_stoert_nicht(hass: HomeAssistant, geladen, lampen, caplog) -> None:
    show = geladen.runtime_data.lichter

    async def kaputt(call: ServiceCall) -> None:
        raise RuntimeError("weg")

    hass.services.async_register("light", "turn_on", kaputt)
    show.abspielen(lichter_modul.regel_pruefen({"ereignis": "bust", "lichter": ["light.bunt"], "dauer": 1}))
    await _fertig(hass, show)
    assert "Light effect failed" in caplog.text and "Could not restore" in caplog.text


async def test_spiel_ereignis_loest_aus(hass: HomeAssistant, geladen, lampen) -> None:
    show = geladen.runtime_data.lichter
    await _setzen(hass, [{"ereignis": "one_eighty", "lichter": ["light.aus"], "dauer": 1}])
    geladen.runtime_data.spiel._ereignis("one_eighty", {})
    assert show._laeufe
    await show.beenden()


@pytest.fixture
def wled(hass: HomeAssistant, lampen) -> MockConfigEntry:
    """A WLED strip with preset select and speed/intensity numbers (as the WLED integration registers them)."""
    eintrag = MockConfigEntry(domain="wled")
    eintrag.add_to_hass(hass)
    geraet = dr.async_get(hass).async_get_or_create(config_entry_id=eintrag.entry_id, identifiers={("wled", "aa")})
    reg = er.async_get(hass)
    for domain, uid, key, oid in [("light", "l", None, "streifen"), ("select", "p", "preset", "streifen_preset"),
                                  ("number", "s", "speed", "streifen_speed"), ("number", "i", "intensity", "streifen_intensity"),
                                  ("select", "x", "playlist", "streifen_playlist")]:
        reg.async_get_or_create(domain, "wled", uid, device_id=geraet.id, translation_key=key, suggested_object_id=oid)
    hass.states.async_set("light.streifen", "on", {**FARBIG, "effect_list": ["Solid", "Fireworks"], "effect": "Solid"})
    hass.states.async_set("select.streifen_preset", "Abend", {"options": ["Abend", "Party"]})
    hass.states.async_set("number.streifen_speed", "128")
    hass.states.async_set("number.streifen_intensity", "100")
    return eintrag


async def test_wled_effekt_und_preset(hass: HomeAssistant, geladen, lampen, wled, hass_ws_client) -> None:
    show = geladen.runtime_data.lichter
    zahlen = async_mock_service(hass, "number", "set_value")
    auswahl = async_mock_service(hass, "select", "select_option")
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "autodarts/lichteffekte"})
    assert (await ws.receive_json())["result"]["wled"] == {"light.streifen": {"presets": ["Abend", "Party"], "tempo": True, "haupt": False}}

    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz):
        show.abspielen(lichter_modul.regel_pruefen({"ereignis": "bust", "lichter": ["light.streifen", "light.weiss"], "effekt": "lampe",
                                                    "lampen_effekt": "Fireworks", "tempo": 200, "staerke": 50, "dauer": 1}))
        await asyncio.sleep(0)
        hass.states.async_set("light.streifen", "on", {**FARBIG, "effect_list": ["Solid", "Fireworks"], "effect": "Fireworks"})
        await _fertig(hass, show)
    an = [a for a in lampen if a[1] == "light.streifen" and a[0] == "turn_on"]
    # the preset from before brings back colour, effect, speed and intensity
    assert an[0][2]["effect"] == "Fireworks" and an[-1][2] == {"entity_id": ["light.streifen"], "brightness": 120}
    assert [c.data["option"] for c in auswahl] == ["Abend"]
    auswahl.clear()
    assert "effect" not in next(a for a in lampen if a[1] == "light.weiss")[2]
    assert sorted((c.data["entity_id"], c.data["value"]) for c in zahlen) == [
        ("number.streifen_intensity", 50), ("number.streifen_speed", 200)]

    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz):
        show.abspielen(lichter_modul.regel_pruefen({"ereignis": "bust", "lichter": ["light.streifen", "light.weiss"], "effekt": "preset",
                                                    "preset": "Party", "dauer": 1}))
        await _fertig(hass, show)
    assert [c.data for c in auswahl] == [{"entity_id": "select.streifen_preset", "option": o} for o in ("Party", "Abend")]
    # a light that is not WLED gets the colour instead
    assert any(a[1] == "light.weiss" and a[0] == "turn_on" and a[2].get("brightness_pct") for a in lampen)
    assert not show._vorher and not show._besitz
    assert lichter_modul.wled_teile(hass, "light.weiss") == {}


class WledNachbau:
    """A WLED controller like the firmware: any change ends the preset, a preset sets all segments.

    Two segments (RGBW strip, white PWM output) plus main light.
    """

    PRESETS: ClassVar[dict[str, Any]] = {
        "Abend": {"streifen": ((0, 0, 0, 255), "Solid", 90, 10, "Default"), "pwm": ("on", 200)},
        "Party": {"streifen": ((255, 0, 0, 0), "Fireworks", 255, 200, "Party"), "pwm": ("off", 0)},
    }

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.folge: list[tuple[str, str, dict[str, Any]]] = []
        self.haupt: dict[str, Any] = {"an": True, "hell": 150}
        self.preset: str | None = None
        self.playlist: str | None = None
        eintrag = MockConfigEntry(domain="wled")
        eintrag.add_to_hass(hass)
        geraet = dr.async_get(hass).async_get_or_create(config_entry_id=eintrag.entry_id, identifiers={("wled", "bb")})
        reg = er.async_get(hass)
        for domain, key, oid in [("light", "main", "haupt"), ("light", "segment", "pwm"), ("light", None, "streifen"),
                                 ("select", "preset", "preset"), ("select", "playlist", "playlist"),
                                 ("select", "color_palette", "palette"), ("number", "speed", "tempo")]:
            reg.async_get_or_create(domain, "wled", oid, device_id=geraet.id, translation_key=key, suggested_object_id=oid)
        for domain, dienste in {"light": ("turn_on", "turn_off"), "select": ("select_option",), "number": ("set_value",)}.items():
            for d in dienste:
                hass.services.async_register(domain, d, self._dienst)
        self._laden("Abend")
        self.melden()

    def _laden(self, name: str) -> None:
        p = self.PRESETS[name]
        farbe, effekt, hell, tempo, palette = p["streifen"]
        self.streifen = {"an": True, "farbe": farbe, "effekt": effekt, "hell": hell, "tempo": tempo, "palette": palette}
        self.pwm = {"an": p["pwm"][0] == "on", "hell": p["pwm"][1]}
        self.haupt["an"] = True
        self.preset = name

    def bild(self) -> tuple[Any, ...]:
        # Home Assistant does not know the brightness of a light that is off
        pwm = dict(self.pwm) if self.pwm["an"] else {"an": False}
        return dict(self.streifen), pwm, dict(self.haupt), self.preset, self.playlist

    async def _dienst(self, call: ServiceCall) -> None:
        ids = call.data["entity_id"]
        for e in [ids] if isinstance(ids, str) else ids:
            self.folge.append((call.service, e, dict(call.data)))
            if e == "select.preset":
                self._laden(call.data["option"])
                self.playlist = None
                continue
            if e == "select.playlist":
                self.playlist = call.data["option"]
                self.preset = None
                continue
            self.preset = self.playlist = None
            if e == "select.palette":
                self.streifen["palette"] = call.data["option"]
            elif e == "number.tempo":
                self.streifen["tempo"] = call.data["value"]
            else:
                teil = {"light.streifen": self.streifen, "light.pwm": self.pwm, "light.haupt": self.haupt}.get(e)
                if teil is None:  # a light that is not WLED
                    self.hass.states.async_set(e, "on" if call.service == "turn_on" else "off", self.hass.states.get(e).attributes)
                    continue
                teil["an"] = call.service == "turn_on"
                if "brightness" in call.data:
                    teil["hell"] = call.data["brightness"]
                if "brightness_pct" in call.data:
                    teil["hell"] = round(call.data["brightness_pct"] * 2.55)
                if "rgb_color" in call.data:
                    teil["farbe"] = (*call.data["rgb_color"], 0)
                if "rgbw_color" in call.data:
                    teil["farbe"] = tuple(call.data["rgbw_color"])
                if "effect" in call.data:
                    teil["effekt"] = call.data["effect"]
        self.melden()

    def melden(self) -> None:
        s = self.streifen
        an = {"supported_color_modes": ["rgbw"], "color_mode": "rgbw", "rgbw_color": s["farbe"], "hs_color": (0.0, 0.0),
              "brightness": s["hell"], "effect": s["effekt"], "effect_list": ["Solid", "Fireworks"]}
        setzen = self.hass.states.async_set
        setzen("light.streifen", "on" if s["an"] else "off", an if s["an"] else {k: an[k] for k in ("supported_color_modes", "effect_list")})
        for name, teil in (("pwm", self.pwm), ("haupt", self.haupt)):
            setzen(f"light.{name}", "on" if teil["an"] else "off",
                   {"supported_color_modes": ["brightness"], "color_mode": "brightness", "brightness": teil["hell"]})
        setzen("select.preset", self.preset or "unknown", {"options": list(self.PRESETS)})
        setzen("select.playlist", self.playlist or "unknown", {"options": ["Runde"]})
        setzen("select.palette", s["palette"], {"options": ["Default", "Party"]})
        setzen("number.tempo", str(s["tempo"]))


@pytest.fixture
def nachbau(hass: HomeAssistant, geladen) -> WledNachbau:
    return WledNachbau(hass)


async def _spielen(hass: HomeAssistant, show: lichter_modul.Lichtshow, **regel: Any) -> None:
    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz):
        show.abspielen(lichter_modul.regel_pruefen({"ereignis": "bust", "lichter": ["light.streifen"], "dauer": 1, **regel}))
        await _fertig(hass, show)
    assert not show._vorher and not show._besitz and not getattr(show, "_wled", None)


WLED_EFFEKTE = [{"effekt": "preset", "preset": "Party"}, {"effekt": "farbe"}, {"effekt": "blinken"},
                {"effekt": "lampe", "lampen_effekt": "Fireworks", "tempo": 99}]


@pytest.mark.parametrize("effekt", WLED_EFFEKTE)
@pytest.mark.parametrize("vorher", ["preset", "playlist", "von_hand", "nur_streifen"])
async def test_wled_kehrt_zurueck(hass: HomeAssistant, geladen, nachbau, effekt, vorher) -> None:
    """Issue 46: the preset from before comes back, also the white PWM output; without a preset every part."""
    if vorher == "playlist":
        nachbau.preset, nachbau.playlist = None, "Runde"
    elif vorher != "preset":  # colour chosen by hand, no preset active
        nachbau.preset = None
        nachbau.streifen["farbe"] = (0, 20, 0, 180)
        nachbau.pwm["an"] = vorher == "von_hand"
    nachbau.melden()
    alt = nachbau.bild()
    await _spielen(hass, geladen.runtime_data.lichter, **effekt)
    assert nachbau.folge
    if vorher == "playlist":  # the playlist itself sets the lights again
        assert nachbau.playlist == "Runde"
    else:
        assert nachbau.bild() == alt


async def test_wled_helligkeit_vor_preset(hass: HomeAssistant, geladen, nachbau) -> None:
    """Presets can be saved without brightness, so it is set first; the preset is the very last command."""
    await _spielen(hass, geladen.runtime_data.lichter, effekt="farbe")
    assert nachbau.folge[-2:] == [("turn_on", "light.streifen", {"entity_id": ["light.streifen"], "brightness": 90}),
                                  ("select_option", "select.preset", {"entity_id": "select.preset", "option": "Abend"})]


async def test_danach_bleiben_aus_preset(hass: HomeAssistant, geladen, nachbau) -> None:
    show = geladen.runtime_data.lichter
    hass.states.async_set("light.weiss", "on", WEISS)
    await _spielen(hass, show, effekt="preset", preset="Party", danach="bleiben")
    assert nachbau.preset == "Party"
    await _spielen(hass, show, effekt="blinken", farbe=[0, 0, 255], helligkeit=100, danach="bleiben")
    assert nachbau.streifen["an"] and nachbau.streifen["farbe"] == (0, 0, 255, 0)
    # next effect counts from what stayed
    await _spielen(hass, show, effekt="farbe", farbe=[255, 0, 0])
    assert nachbau.streifen["farbe"] == (0, 0, 255, 0)
    # off: also the outputs the preset switched on
    await _spielen(hass, show, effekt="preset", preset="Abend", danach="aus")
    assert not nachbau.streifen["an"] and not nachbau.pwm["an"] and not nachbau.haupt["an"]
    # a chosen preset, also when the strip was off before; other lights go back
    nachbau.folge.clear()
    await _spielen(hass, show, lichter=["light.streifen", "light.weiss"], effekt="farbe", danach="preset", danach_preset="Abend")
    assert nachbau.preset == "Abend" and nachbau.streifen["an"] and nachbau.pwm["an"]
    assert ("turn_on", "light.weiss", {"entity_id": ["light.weiss"], "brightness": 200, "color_temp_kelvin": 3000}) in nachbau.folge
    # a preset that no longer exists: as before
    await _spielen(hass, show, effekt="farbe", danach="preset", danach_preset="Weg")
    assert nachbau.preset == "Abend"
    with pytest.raises(ServiceValidationError):
        await _setzen(hass, [{"ereignis": "bust", "lichter": ["light.weiss"], "danach": "quatsch"}])


async def test_wled_uebernahme(hass: HomeAssistant, geladen, nachbau) -> None:
    """Quick effects one after another and rules on several segments still end in the state from before."""
    show = geladen.runtime_data.lichter
    alt = nachbau.bild()

    def regel(**r: Any) -> dict[str, Any]:
        return lichter_modul.regel_pruefen({"ereignis": "bust", "lichter": ["light.streifen"], "dauer": 1, **r})

    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz):
        show.abspielen(regel(effekt="preset", preset="Party"))
        await _echt(0.01)
        show.abspielen(regel(effekt="farbe"))
        await _echt(0.01)
        # another segment at the same time does not stop the first one
        show.abspielen(regel(lichter=["light.pwm"], effekt="blinken"))
        assert len([1 for t in show._laeufe.values() if not t.cancelling()]) == 2
        await _fertig(hass, show)
        assert nachbau.bild() == alt and not show._wled and not show._vorher
        # WLED still reports the old preset right after going back
        hass.states.async_set("select.preset", "Party", {"options": ["Abend", "Party"]})
        show.abspielen(regel(effekt="farbe"))
        await _fertig(hass, show)
    assert nachbau.bild() == alt


async def test_neuer_effekt_waehrend_rueckkehr(hass: HomeAssistant, geladen, lampen) -> None:
    """An effect that starts while the lights are going back must not remember the effect colour."""
    show = geladen.runtime_data.lichter
    regel = lichter_modul.regel_pruefen({"ereignis": "bust", "lichter": ["light.bunt", "light.weiss"], "dauer": 1})
    neu = []
    echt = show._stellen

    async def stellen(e, s, **kw):
        if not neu:
            neu.append(1)
            hass.states.async_set("light.bunt", "on", {**FARBIG, "hs_color": [0.0, 100.0]})
            hass.states.async_set("light.weiss", "on", {**WEISS, "brightness": 255})
            show.abspielen(regel)
        await echt(e, s, **kw)

    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz), patch.object(show, "_stellen", stellen):
        show.abspielen(regel)
        while show._laeufe:
            await _fertig(hass, show)
    assert {a[1]: a[2] for a in lampen[-2:]} == {
        "light.bunt": {"entity_id": ["light.bunt"], "brightness": 120, "hs_color": [30.0, 50.0]},
        "light.weiss": {"entity_id": ["light.weiss"], "brightness": 200, "color_temp_kelvin": 3000}}
    assert not show._vorher


@pytest.mark.parametrize(("modus", "werte", "soll"), [
    ("rgbw", {"rgbw_color": (0, 0, 0, 255), "hs_color": (0.0, 0.0)}, {"brightness": 77, "rgbw_color": (0, 0, 0, 255)}),
    ("rgbww", {"rgbww_color": (1, 2, 3, 4, 5)}, {"brightness": 77, "rgbww_color": (1, 2, 3, 4, 5)}),
    ("rgb", {"rgb_color": (1, 2, 3)}, {"brightness": 77, "rgb_color": (1, 2, 3)}),
    ("xy", {"xy_color": (0.1, 0.2)}, {"brightness": 77, "xy_color": (0.1, 0.2)}),
    ("rgb", {"hs_color": (5.0, 6.0)}, {"brightness": 77, "hs_color": (5.0, 6.0)}),
    ("white", {}, {"white": 77}),
    ("brightness", {}, {"brightness": 77}),
])
async def test_farbe_genau_zurueck(hass: HomeAssistant, geladen, lampen, modus, werte, soll) -> None:
    hass.states.async_set("light.x", "on", {"supported_color_modes": [modus], "color_mode": modus, "brightness": 77, **werte})
    await _spielen(hass, geladen.runtime_data.lichter, lichter=["light.x"], effekt="farbe")
    assert lampen[-1] == ("turn_on", "light.x", {"entity_id": ["light.x"], **soll})


GRUND = {"aktiv": True, "lichter": ["light.streifen"], "frei": [0, 255, 0], "ziehen": [200, 0, 0], "helligkeit": 11}


async def _brett(hass: HomeAssistant, eintrag, felder: list[str], status: str = "Throw", verbindung: str = "Online") -> None:
    _board(hass, eintrag, felder)
    zustand = eintrag.runtime_data.zustand
    zustand.async_set_updated_data({**zustand.data, "status": status, "verbindung": verbindung})
    await _ruhe(hass, eintrag.runtime_data.lichter)


async def _ruhe(hass: HomeAssistant, show: lichter_modul.Lichtshow) -> None:
    if show._grund_aufgabe:
        await show._grund_aufgabe
    await hass.async_block_till_done()


async def test_brettlicht(hass: HomeAssistant, geladen, nachbau, hass_ws_client, hass_storage) -> None:
    """Green to throw, red from the end of the visit until the darts are out, afterwards the preset from before."""
    show, alt = geladen.runtime_data.lichter, nachbau.bild()
    await hass.services.async_call(DOMAIN, "lichteffekte_setzen", {"regeln": [], "grundlicht": GRUND}, blocking=True)
    await _setzen(hass, [{"ereignis": "one_eighty", "lichter": ["light.streifen"], "dauer": 1}])  # leaves the board light alone
    assert show.grund == GRUND == hass_storage["autodarts.lichter"]["data"]["grundlicht"]
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "autodarts/lichteffekte"})
    assert (await ws.receive_json())["result"]["grundlicht"] == GRUND
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "lichteffekte_setzen", {"regeln": [], "grundlicht": {"lichter": ["switch.x"]}}, blocking=True)
    await _brett(hass, geladen, [])
    assert nachbau.bild() == alt  # no game, no change

    def farbe() -> tuple[int, ...]:
        return tuple(nachbau.streifen["farbe"][:3])

    pwm = dict(nachbau.pwm)
    (anna,) = await _spieler(hass, "Anna")
    await hass.services.async_call(DOMAIN, "spiel_starten", {"spieler": [anna], "spiel": "x01", "startwert": 501}, blocking=True)
    await _brett(hass, geladen, [])
    assert farbe() == (0, 255, 0) and nachbau.streifen["effekt"] == "Solid" and nachbau.pwm == pwm
    await _brett(hass, geladen, ["S1"])
    assert farbe() == (0, 255, 0)
    await _brett(hass, geladen, ["S1"], "Takeout in progress")
    assert farbe() == (200, 0, 0)
    await _brett(hass, geladen, [])
    assert farbe() == (0, 255, 0)
    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz):
        await _brett(hass, geladen, ["T20", "T20", "T20"])  # an effect runs over it, then its colour comes back
        assert show._laeufe
        await _fertig(hass, show)
    await _ruhe(hass, show)
    assert farbe() == (200, 0, 0) and not show._vorher and not show._wled
    await _brett(hass, geladen, [])
    n = len(nachbau.folge)
    await _brett(hass, geladen, [])
    assert farbe() == (0, 255, 0) and len(nachbau.folge) == n  # sent only when it changes
    await hass.services.async_call(DOMAIN, "spiel_abbrechen", {}, blocking=True)
    await _ruhe(hass, show)
    assert nachbau.bild() == alt and not show._grund_vorher and not show._grund_wled


async def test_brettlicht_ende_waehrend_effekt_und_aus(hass: HomeAssistant, geladen, nachbau) -> None:
    """The game ends while an effect runs: first the effect, then the lights as before the game. Switched off in a game: at once."""
    show, alt = geladen.runtime_data.lichter, nachbau.bild()
    await hass.services.async_call(DOMAIN, "lichteffekte_setzen", {"regeln": [], "grundlicht": GRUND}, blocking=True)
    (anna,) = await _spieler(hass, "Anna")
    start = {"spieler": [anna], "spiel": "x01", "startwert": 501}
    await hass.services.async_call(DOMAIN, "spiel_starten", start, blocking=True)
    await _brett(hass, geladen, [])
    with patch.object(lichter_modul.asyncio, "sleep", side_effect=_kurz):
        show.abspielen(lichter_modul.regel_pruefen({"ereignis": "match_won", "lichter": ["light.streifen"], "dauer": 1}))
        await hass.services.async_call(DOMAIN, "spiel_abbrechen", {}, blocking=True)
        assert show._laeufe and show._grund_vorher
        await _fertig(hass, show)
    await _ruhe(hass, show)
    assert nachbau.bild() == alt and not show._grund_vorher and not show._vorher
    await hass.services.async_call(DOMAIN, "spiel_starten", start, blocking=True)
    await _brett(hass, geladen, [])
    assert nachbau.bild() != alt
    await hass.services.async_call(DOMAIN, "lichteffekte_setzen", {"regeln": [], "grundlicht": {**GRUND, "aktiv": False}}, blocking=True)
    await _ruhe(hass, show)
    assert nachbau.bild() == alt
    await hass.services.async_call(DOMAIN, "lichteffekte_setzen", {"regeln": [], "grundlicht": GRUND}, blocking=True)
    await _brett(hass, geladen, [])
    assert nachbau.bild() != alt
    await show.beenden()
    assert nachbau.bild() == alt
