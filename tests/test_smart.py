"""Smart training: choice of tasks, stars, memory of a player, direction, page with buttons."""

from __future__ import annotations

from datetime import date
import json
import random

from aiohttp import ClientError
from homeassistant.core import HomeAssistant
import pytest

from custom_components.autodarts import smart, spielarten, x01
from custom_components.autodarts.diagnostics import async_get_config_entry_diagnostics

from .conftest import BASIS, board_mock
from .test_fernseher import _token, mit_http  # noqa: F401
from .test_spiel import SPIEL, _attr, _board, _dienst, _spieler

HEUTE = date(2026, 12, 25)


def _spiel(grundlagen: list, bloecke: int = 6) -> dict:
    return {
        "id": "abc", "phase": "laeuft", "aufnahmen": [], "reihenfolge": list(range(len(grundlagen))),
        "einstellungen": {"spiel": "smart", "runden": bloecke, "legs": 1, "sets": 0},
        "spieler": [{"id": str(i), "name": f"S{i}", "smart": g} for i, g in enumerate(grundlagen)],
    }


def _durchspielen(spiel: dict, wurf) -> dict:
    """Play to the end; `wurf(player, target)` gives a field or a complete dart."""
    stand = spielarten.auswerten(spiel)
    for _ in range(500):
        if stand["gewinner"] is not None:
            return stand
        p = stand["am_zug"]
        ziel = stand["spieler"][p]["smart"]["block"]["z"]
        d = [wurf(p, ziel) for _ in range(3)]
        spiel["aufnahmen"].append({"p": p, "d": [x if isinstance(x, dict) else {"f": x, "q": "hand"} for x in d], "zu": True})
        stand = spielarten.auswerten(spiel)
    pytest.fail("the training does not end")


def _treffer(ziel: str) -> str:
    return "D25" if ziel == "B" else ziel.replace("E", "S")


@pytest.mark.parametrize(("ziel", "feld", "erwartet"), [
    ("S20", "S20", (1, True)), ("S20", "T20", (1, True)), ("S20", "D20", (1, True)), ("S20", "S5", (0, False)), ("S20", "M", (0, False)),
    ("T20", "T20", (3, True)), ("T20", "S20", (1, False)), ("D16", "D16", (3, True)), ("D16", "S16", (1, False)), ("D16", "D8", (0, False)),
    ("E20", "S20", (1, True)), ("E20", "T20", (0, False)), ("E20", "D20", (0, False)), ("E20", "S1", (0, False)),
    ("B", "D25", (3, True)), ("B", "S25", (2, True)), ("B", "S20", (0, False)), ("S2", "S20", (0, False)),
])
def test_punkte(ziel: str, feld: str, erwartet: tuple) -> None:
    assert smart.punkte(ziel, feld) == erwartet


def test_erstes_training_misst_ein() -> None:
    stand = _durchspielen(_spiel([smart.basis({})]), lambda p, z: _treffer(z))
    m = stand["spieler"][0]["smart"]
    assert m["neu"] and [z["z"] for z in m["ziele"]] == list(smart.EINMESSEN[:6])
    assert m["sterne"] == [3] * 6 and m["summe"] == 18
    # a new player starts with whole numbers, never with a treble
    assert m["ziele"][0]["z"] == "S20" and all(z["z"][0] != "T" for z in m["ziele"])


def test_schwache_zahlen_kommen_dran_und_triple_erst_wenn_sicher() -> None:
    profil = {"smart": [{"id": "x", "t": "2026-12-24", "s": 5, "b": 6, "z": {
        "S20": [27, 20, 8], "S19": [27, 3, 2], "S18": [27, 9, 4], "S17": [27, 10, 4], "S16": [27, 10, 4], "S15": [27, 10, 4]}}]}
    plan = smart.Plan(smart.basis(profil), 6)
    assert (plan.block["z"], plan.block["grund"]) == ("S19", "schwach")
    assert plan.zahlen()[:2] == ["E20", "S19"]  # a safe number: its single alone comes next, then the treble
    profil["smart"][0]["z"]["E20"] = [27, 20, 8]
    assert smart.Plan(smart.basis(profil), 6).zahlen()[0] == "T20"


@pytest.mark.parametrize("seed", range(6))
def test_zwei_ungleiche_spieler_bleiben_fair(seed: int) -> None:
    """Each one is measured by himself: over several trainings the weaker player gets stars as well."""
    zufall, koennen, profile, sterne = random.Random(seed), [0.2, 0.7], [{}, {}], [0, 0]
    for runde in range(10):
        spiel = _spiel([smart.basis(p) for p in profile], 6)
        stand = _durchspielen(spiel, lambda p, z: _treffer(z) if zufall.random() < koennen[p] * (1 if z[0] in "SE" else 0.4) else "M")
        for p, prof in enumerate(profile):
            m = stand["spieler"][p]["smart"]
            assert len(m["sterne"]) == 6 and all(b["d"] % 9 == 0 for b in m["ziele"])
            smart.nachtragen(prof, f"g{runde}", m, 1, HEUTE)
            sterne[p] += m["summe"] if runde > 3 else 0
    assert sterne[0] >= 20 and sterne[1] >= 20 and max(sterne) < 2.5 * min(sterne)


def test_sitzung_merken_und_vergessen() -> None:
    profil: dict = {}
    stand = _durchspielen(_spiel([smart.basis(profil)], 4), lambda p, z: _treffer(z))
    m = stand["spieler"][0]["smart"]
    smart.nachtragen(profil, "a", m, 1, HEUTE)
    smart.nachtragen(profil, "a", m, 1, HEUTE)  # never twice
    assert len(profil["smart"]) == 1 and smart.basis(profil)["rekord"]["S20"] == 9 and smart.basis(profil)["letzte"]["S20"] == 1
    smart.nachtragen(profil, "a", m, -1, HEUTE)
    assert profil["smart"] == [] and smart.Plan(smart.basis(profil), 4).neu


@pytest.mark.parametrize("ziel", ["S20", "S17", "T20", "D20", "B"])
def test_richtung(ziel: str) -> None:
    """Darts 15 mm to the right of the target are reported as "right" on the upper and the lower half of the board."""
    plan = smart.Plan(None, 6)
    zx, zy = x01.zielpunkt("D25" if ziel == "B" else ziel)
    for i in range(20):
        plan._abweichung(ziel, {"q": "board", "x": (zx + 15 + i % 3) / x01.R_D2, "y": zy / x01.R_D2})
    rechts, hoch = plan.richtung()
    assert 12 <= rechts <= 20 and hoch == 0
    plan.dx.clear()
    plan._abweichung(ziel, {"q": "hand", "x": 0.5, "y": 0.5})  # typed in: no real position
    assert plan.richtung() == [0, 0] and not plan.dx


def test_jeder_dart_ist_nachzaehlbar() -> None:
    """Hits and points of a task are always those of its listed darts, also with corrected, missing and removed darts."""
    zufall = random.Random(3)
    felder = ["S20", "T20", "D20", "S19", "T19", "S18", "D20", "D16", "S25", "D25", "S5", "M"]
    spiel = _spiel([smart.basis({}), smart.basis({})], 6)
    for _ in range(36):
        p = spielarten.auswerten(spiel)["am_zug"]
        spiel["aufnahmen"].append({"p": p, "d": [{"f": zufall.choice(felder), "q": "hand"} for _ in range(zufall.choice([0, 2, 3, 3, 3]))], "zu": True})
        if zufall.random() < 0.3 and spiel["aufnahmen"][-1]["d"]:
            spiel["aufnahmen"][-1]["d"][0]["f"] = zufall.choice(felder)
    art = spielarten.SmartTraining(spiel["einstellungen"], 2, "abc")
    art.vorbereiten(spiel["spieler"])
    art.leg_start()
    for i, aufn in enumerate(spiel["aufnahmen"]):
        art.visit_start(i % 2)
        for k, d in enumerate(aufn["d"]):
            art.wurf = d
            art.dart(i % 2, d["f"], k)
        art.visit_ende(i % 2, [d["f"] for d in aufn["d"]])
    for p in range(2):
        geworfen = [([d["f"] for d in a["d"]] + ["", "", ""])[:3] for a in spiel["aufnahmen"][p::2]]
        for nr, b in enumerate(art.plan[p].bloecke):
            erwartet = [f for a in geworfen[nr * 3:nr * 3 + 3] for f in a]
            assert [f for f, _ in b["w"]] == erwartet
            assert b["t"] == sum(smart.punkte(b["z"], f)[1] for f in erwartet) and b["p"] == sum(pkt for _, pkt in b["w"])


def test_genau_zaehlt_nur_der_ring() -> None:
    assert smart.punkte("T20", "T20", True) == (1, True) and smart.punkte("D16", "D16", True) == (1, True)
    assert smart.punkte("T20", "S20", True) == (0, False) and smart.punkte("D16", "T16", True) == (0, False)


@pytest.mark.parametrize(("darts", "treffer", "vorher", "erwartet"), [
    (18, 18, False, False), (27, 5, False, False), (27, 6, False, True), (40, 5, True, True), (40, 3, True, False), (0, 0, False, False),
])
def test_stufe_haengt_an_der_quote(darts: int, treffer: int, vorher: bool, erwartet: bool) -> None:
    assert smart.ist_genau([darts, treffer], vorher) is erwartet


@pytest.mark.parametrize("seed", range(8))
def test_jede_neue_stufe_wird_vorher_angesagt(seed: int) -> None:
    """What the result announces is exactly what the next training does, up and down; the first task of it says so again."""
    zufall, profil, angesagt, gesehen = random.Random(seed), {}, set(), set()
    for runde in range(40):
        # good for a while, then out of practice, then good again
        q = 0.02 if 15 <= runde < 28 else 0.45
        grund = json.loads(json.dumps(smart.basis(profil)))
        plan = smart.Plan(grund, 6)
        wechsel = {"genau" + r for r in plan.genau if r not in plan.vorher} | {"zurueck" + r for r in plan.vorher if r not in plan.genau}
        assert wechsel == {a for a in angesagt if a[:5] in ("genau", "zurue")}
        assert {a for a in angesagt if a[0] in "TE"} <= set(plan.zahlen())
        spiel = _spiel([grund], 6)
        stand = _durchspielen(spiel, lambda p, z, q=q: _treffer(z) if zufall.random() < (0.8 if z[0] in "SE" else q) else f"S{z[1:]}" if z[0] in "TD" else "M")
        m = stand["spieler"][0]["smart"]
        art = spielarten.SmartTraining(spiel["einstellungen"], 1, "abc")
        art.vorbereiten(spiel["spieler"])
        art.leg_start()
        for a in spiel["aufnahmen"]:
            for d in a["d"]:
                art.plan[0].dart(d["f"], d)
            art.plan[0].aufnahme_ende(True)
        bloecke = art.plan[0].bloecke[:6]
        for r in "TD":
            erste = next((b for b in bloecke if b["z"][0] == r), None)
            if erste and any(w.endswith(r) for w in wechsel):
                assert erste["stufe"] in wechsel
                gesehen.add(erste["stufe"])
        smart.nachtragen(profil, f"g{runde}", m, 1, HEUTE)
        # announced but the ring did not come up: it is announced again
        angesagt = set(m["naechstes"])
    assert {"genauT", "genauD", "zurueckT", "zurueckD"} <= gesehen


def test_alte_trainings_ohne_treffer() -> None:
    b = smart.basis({"smart": [{"id": "x", "t": "2026-12-26", "s": 5, "b": 6, "z": {"D20": [9, 5, 5], "S20": [9, 4, 4]}}]})
    assert b["ringe"] == {} and b["genau"] == [] and b["werte"]["D20"] == [9, 5]


def test_letzte_aufgabe_bleibt_sichtbar() -> None:
    """The third visit is closed after two darts: the next task is up, the finished one can still be read."""
    spiel = _spiel([smart.basis({})])
    for darts in (["S20", "T20", "S5"], ["M", "S20", "S1"], ["S20", "D20"]):
        spiel["aufnahmen"].append({"p": 0, "d": [{"f": f, "q": "hand"} for f in darts], "zu": True})
    m = spielarten.auswerten(spiel)["spieler"][0]["smart"]
    assert m["block"]["z"] == "S19" and not m["block"]["w"]
    assert (m["zuletzt"]["z"], m["zuletzt"]["t"], len(m["zuletzt"]["w"]), m["zuletzt"]["w"][-1]) == ("S20", 5, 9, ["", 0])


async def test_spiel_mit_board(hass: HomeAssistant, geladen) -> None:
    anna, ben = await _spieler(hass, "Anna", "Ben")
    await _dienst(hass, "spiel_starten", spieler=[anna, ben], spiel="smart", runden=4)
    assert _attr(hass, "art") == "smart"
    _board(hass, geladen, [])
    _board(hass, geladen, ["S20", "T20", "S5"])
    b = _attr(hass, "spieler")[0]["smart"]["block"]
    assert (b["z"], b["p"], b["t"], b["a"]) == ("S20", 2, 2, 1)
    _board(hass, geladen, [])
    assert _attr(hass, "am_zug") == 1
    for _ in range(23):
        for k in range(3):
            await _dienst(hass, "wurf_aendern", dart=k, feld="S20")
        await _dienst(hass, "weiter")
        if hass.states.get(SPIEL).state == "finished":
            break
    assert hass.states.get(SPIEL).state == "finished"
    profil = geladen.runtime_data.spiel.daten["profil"]
    assert len(profil[anna]["smart"]) == len(profil[ben]["smart"]) == 1
    await _dienst(hass, "rueckgaengig")
    assert not profil[anna]["smart"] and hass.states.get(SPIEL).state == "running"


async def test_sieger_ist_nicht_der_letzte_werfer(hass: HomeAssistant, geladen) -> None:
    """The first player wins although the second one throws last: the events (caller, lights) name the winner."""
    anna, ben = await _spieler(hass, "Anna", "Ben")
    gehoert: list = []
    geladen.runtime_data.spiel.ereignis_hoerer(lambda typ, d: gehoert.append((typ, d)))
    await _dienst(hass, "spiel_starten", spieler=[anna, ben], spiel="smart", runden=2)
    for i in range(12):
        ziel = _attr(hass, "spieler")[i % 2]["smart"]["block"]["z"]
        for k in range(3):
            await _dienst(hass, "wurf_aendern", dart=k, feld=_treffer(ziel) if i % 2 == 0 else "M")
        if hass.states.get(SPIEL).state == "finished":
            break
        await _dienst(hass, "weiter")
    assert hass.states.get(SPIEL).state == "finished" and _attr(hass, "gewinner") == 0
    assert [d["player"] for t, d in gehoert if t == "match_won"] == ["Anna"]


async def test_ansage_und_diagnose(hass: HomeAssistant, geladen) -> None:
    """The caller names the next target of the player who throws next; the diagnostics have the trainings without names."""
    anna, ben = await _spieler(hass, "Anna", "Ben")
    a = geladen.runtime_data.ansager
    spiel = geladen.runtime_data.spiel
    await _dienst(hass, "spiel_starten", spieler=[anna, ben], spiel="smart", runden=2)
    assert a._smart_ansage(spiel.stand, a._t(), beginn=True)[2] == ["name_anna", "20"]
    texte = []
    for i in range(12):
        ziel = _attr(hass, "spieler")[i % 2]["smart"]["block"]["z"]
        for k in range(3):
            await _dienst(hass, "wurf_aendern", dart=k, feld=_treffer(ziel))
        texte.append(a.ansage([("visit", {"player": "x", "score": 60})]))
        if hass.states.get(SPIEL).state == "finished":
            break
        await _dienst(hass, "weiter")
    assert texte[0][2] == ["name_ben", "20"]  # Ben's first task
    assert texte[1] is texte[2] is None and texte[3] is None
    assert texte[4][2][0].startswith("smart_") and len(texte[4][2]) == 1  # Ben is still busy with his task
    assert texte[5][2][1] == "name_anna" and texte[-1][2][0].startswith("smart_")
    daten = (await async_get_config_entry_diagnostics(hass, geladen))["smart_training"]
    assert [p["name"] for p in daten["players"]] == ["Anna", "Ben"] and daten["players"][0]["trainings"][0]["b"] == 2
    assert len(daten["last_visits"]) == 12


async def _freigeben_pruefen(aktion, spiel, aioclient_mock) -> None:
    """The button resets the board; only if it still waits for the darts the detection starts anew."""
    def befehle() -> list[str]:
        return [str(u).rsplit("/", 1)[1] for m, u, *_ in aioclient_mock.mock_calls if m == "POST"]

    for status, erwartet in (("throw", ["reset"]), ("takeout", ["reset", "stop", "start"])):
        aioclient_mock.clear_requests()
        board_mock(aioclient_mock, {"status": status, "running": True, "throws": []})
        assert await aktion(aktion="freigeben") == (200, {"ok": True})
        assert befehle() == erwartet
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASIS}/api/reset", exc=ClientError())
    assert await aktion(aktion="freigeben") == (400, {"fehler": "board_offline"})
    board_mock(aioclient_mock)


def test_andere_zahlen() -> None:
    """Every training has numbers from 1 to 14, repeats little, and an old one stays as it was."""
    profil: dict = {}
    vorher: set[str] = set()
    gesehen: set[str] = set()
    for runde in range(12):
        s = _spiel([json.loads(json.dumps(smart.basis(profil)))], 6)
        s["einstellungen"] |= {"schnell": "mehrere", "andere": True}
        s["id"] = f"g{runde}"
        m = _durchspielen(s, lambda p, z, runde=runde: _treffer(z) if random.Random(f"{runde}{z}").random() < 0.4 else "M")["spieler"][0]["smart"]
        zahlen = {z["z"][1:] for z in m["ziele"] if z["z"][0] in ("S", "E", "T")}
        if runde:
            niedrig = {z for z in zahlen if int(z) < 15}
            assert niedrig and not zahlen & vorher
            assert len([z for z in m["ziele"] if z["z"] != "schnell"]) == 4  # nothing twice
            gesehen |= niedrig
        vorher = zahlen
        smart.nachtragen(profil, f"g{runde}", m, 1, HEUTE)
    assert len(gesehen) >= 10
    assert all(int(b["z"][1:]) >= 15 for b in smart.Plan(smart.basis(profil), 6).bloecke if b["z"][0] == "S")


async def test_seite(hass: HomeAssistant, mit_http, hass_client_no_auth, aioclient_mock) -> None:  # noqa: F811
    client = await hass_client_no_auth()
    url = f"/autodarts/tv/{_token(hass)}/training"
    for falsch in ("", "/live"):
        assert (await client.get("/autodarts/tv/falsch/training" + falsch)).status == 404
    assert (await client.post("/autodarts/tv/falsch/training/aktion", json={"aktion": "ende"})).status == 404
    r = await client.get(url)
    assert r.status == 200 and "Smart-Training" in await r.text()
    # the TV page changes to it by itself
    assert "/training#tv" in await (await client.get(url.removesuffix("/training"))).text()

    async def aktion(**d) -> tuple[int, dict]:
        r = await client.post(url + "/aktion", json=d)
        return r.status, await r.json() if r.content_type == "application/json" else {}

    assert await aktion(aktion="spieler", name="Anna") == (200, {"ok": True})
    assert await aktion(aktion="spieler", name="Anna") == (400, {"fehler": "name_exists"})
    assert (await aktion(aktion="spieler", name="Ben"))[0] == 200
    r = await client.get(url + "/live")
    d = json.loads((await r.content.readuntil(b"\n\n")).decode()[6:])
    r.close()
    assert [s["name"] for s in d["spieler"]] == ["Anna", "Ben"] and set(d["spieler"][0]) == {"id", "name", "trainings", "letzte"}
    ids = [s["id"] for s in d["spieler"]]
    assert (await aktion(aktion="start", spieler=[], bloecke=4))[0] in (200, 400)
    for unsinn in ({"aktion": "start", "spieler": "x"}, {"aktion": "start", "spieler": ["gibtsnicht"]}, {"aktion": "board_neustart"}, {}):
        assert (await aktion(**unsinn))[0] == 400
    assert await aktion(aktion="start", spieler=ids, bloecke=4) == (200, {"ok": True})
    assert _attr(hass, "art") == "smart" and _attr(hass, "spieler")[1]["smart"]["von"] == 4
    # correct a dart: the exact point decides about the field, a missing dart is added, a wrong one removed
    _board(hass, mit_http, [])
    _board(hass, mit_http, ["S5", "S1"])
    spiel = mit_http.runtime_data.spiel
    assert await aktion(aktion="wurf", aufnahme=0, dart=0, x=0.0, y=0.6) == (200, {"ok": True})
    assert spiel.spiel["aufnahmen"][0]["d"][0] == {"f": "T20", "q": "hand", "x": 0.0, "y": 0.6}
    assert (await aktion(aktion="wurf", aufnahme=0, dart=2, x=0.99, y=0))[0] == 200
    assert (await aktion(aktion="wurf", aufnahme=0, dart=1, feld="M"))[0] == 200
    r = await client.get(url + "/live")
    d = json.loads((await r.content.readuntil(b"\n\n")).decode()[6:])
    r.close()
    assert d["aufnahmen"] == [{"i": 0, "s": 0, "d": ["T20", "M", "D6"]}]
    assert (await aktion(aktion="wurf", aufnahme=0, dart=2, feld=""))[0] == 200
    # the first dart fell out, the board saw a miss in it: one dart is a miss, the other two are still to throw
    _board(hass, mit_http, [])
    _board(hass, mit_http, ["S20"])
    _board(hass, mit_http, ["S20", "M"])
    assert (await aktion(aktion="wurf", aufnahme=1, dart=0, feld="gefallen"))[0] == 200
    assert [w["f"] for w in spiel.spiel["aufnahmen"][1]["d"]] == ["M"] and not spiel.stand["aufnahme"]["fertig"]
    _board(hass, mit_http, ["S20", "M", "S19"])
    assert (await aktion(aktion="wurf", aufnahme=1, dart=2, x=0.0, y=0.6))[0] == 200
    assert [w["f"] for w in spiel.spiel["aufnahmen"][1]["d"]] == ["M", "S19", "T20"]
    assert mit_http.runtime_data.zustand.protokoll.eintraege[-1]["k"] == "fell_out"
    for unsinn in ({"aufnahme": True, "dart": 0, "x": 0, "y": 0}, {"aufnahme": 0, "dart": 3, "x": 0, "y": 0}, {"aufnahme": -1, "dart": 0, "feld": "M"}, {"aufnahme": 99, "dart": 0, "feld": "M"},
                   {"aufnahme": 0, "dart": 0, "x": 9, "y": 0}, {"aufnahme": 0, "dart": 0, "x": "0", "y": 0}, {"aufnahme": 0, "dart": 0, "feld": "T20"}, {}):
        assert (await aktion(aktion="wurf", **unsinn))[0] == 400
    await _freigeben_pruefen(aktion, spiel, aioclient_mock)
    assert (await aktion(aktion="weiter"))[0] == 200
    assert (await aktion(aktion="zurueck"))[0] == 200
    assert (await aktion(aktion="ende"))[0] == 200
    # another game is none of the page's business
    await _dienst(hass, "spiel_starten", spieler=ids, spiel="x01", startwert=301)
    assert await aktion(aktion="ende") == (400, {"fehler": "no_game"})
    assert hass.states.get(SPIEL).state == "running"
    # no plain forms from other sites, no nonsense
    assert (await client.post(url + "/aktion", data={"aktion": "ende"})).status == 415
    assert (await client.post(url + "/aktion", data="[]", headers={"Content-Type": "application/json"})).status == 400


@pytest.mark.parametrize(("ziel", "genau", "darts", "gut"), [
    ("S20", False, ["S20", "T20", "S20"], True), ("S20", False, ["S20", "T20", "S1"], False), ("E20", False, ["S20", "T20", "S20"], False),
    ("T20", False, ["T20", "S5", "T20"], True), ("T20", False, ["S20", "S20", "S20"], True), ("T20", False, ["T20", "S20", "S5"], False),
    ("T20", True, ["S20", "S20", "S20"], False), ("D16", True, ["D16", "D16"], True), ("B", False, ["S25", "S25", "M"], True), ("S20", False, [], False),
])
def test_gute_aufnahme(ziel: str, genau: bool, darts: list, gut: bool) -> None:
    plan = smart.Plan(smart.basis({}), 6)
    plan.block.update(z=ziel, genau=genau)
    for feld in darts:
        plan.dart(feld, {})
    assert plan.gute_aufnahme() is gut


async def test_gute_aufnahme_meldet_sich(hass: HomeAssistant, geladen) -> None:
    (anna,) = await _spieler(hass, "Anna")
    typen: list[str] = []
    geladen.runtime_data.spiel.ereignis_hoerer(lambda typ, daten: typen.append(typ))
    await _dienst(hass, "spiel_starten", spieler=[anna], spiel="smart")
    zahl = smart.EINMESSEN[0][1:]
    _board(hass, geladen, [])
    _board(hass, geladen, [f"S{zahl}"] * 3)
    assert typen.count("good_visit") == 1
    assert geladen.runtime_data.spiel.stand["spieler"][0]["smart"]["gut"]
    _board(hass, geladen, [])
    assert not geladen.runtime_data.spiel.stand["spieler"][0]["smart"]["gut"]
    _board(hass, geladen, [f"S{zahl}", "M", "M"])
    assert typen.count("good_visit") == 1
    _board(hass, geladen, [])
    await _dienst(hass, "spiel_abbrechen")
    typen.clear()
    await _dienst(hass, "spiel_starten", spieler=[anna], startwert=301)
    _board(hass, geladen, [])
    _board(hass, geladen, ["S20", "S20", "S20"])
    assert "good_visit" in typen and "ton" not in typen


def test_schnellrunde() -> None:
    """Two of six tasks: nine different targets, the same for both players, every hit is one."""
    profil = {"smart": [{"id": "x", "t": "2026-12-24", "s": 5, "b": 6, "z": {"S20": [27, 11, 5], "S19": [27, 11, 5], "D16": [18, 6, 3, 2]}}]}
    for seed in range(200):
        ziele = smart.schnellziele(str(seed))
        assert len(ziele) == 9 and len({z[1:] for z in ziele}) == 9 and ziele.count("B") == 1 and sum(z[0] == "D" for z in ziele) == 1
        assert all(z[0] == "S" for i, z in enumerate(ziele) if i % 3 != 2)
        ziele = smart.schnellziele(str(seed), True)
        assert len({z[1:] for z in ziele}) == 9 and sorted(z[0] for z in ziele[2::3]) == ["B", "D", "T"]
        assert all(z[0] == "S" for i, z in enumerate(ziele) if i % 3 != 2) and next(z for z in ziele if z[0] == "T") in smart.TRIPLE
    spiel = _spiel([smart.basis(profil), smart.basis(profil), smart.basis({})])
    spiel["einstellungen"]["schnell"] = "mehrere"
    gesehen: list[list] = [[], [], []]
    ansagen = []
    stand = spielarten.auswerten(spiel)
    while stand["gewinner"] is None:
        p = stand["am_zug"]
        m = stand["spieler"][p]["smart"]
        b = m["block"]
        if b["z"] == "schnell":
            assert m["nr"] in (3, 5) and stand["spieler"][p]["ziel"] == b["ziele"][b["a"] * 3]
            ansagen.append(m["kommt_ziele"])
        d = [_treffer(x) for x in b["ziele"][b["a"] * 3:][:3]] if b["z"] == "schnell" else ["M"] * 3
        if b["z"] == "schnell" and b["a"] == 1:
            d = [d[0], "M"]  # one missed, one not seen
        spiel["aufnahmen"].append({"p": p, "d": [{"f": x, "q": "hand"} for x in d], "zu": False})
        zu = spielarten.auswerten(spiel)["spieler"][p]["smart"]
        gesehen[p].append(json.loads(json.dumps(zu["block"])))
        spiel["aufnahmen"][-1]["zu"] = True
        stand = spielarten.auswerten(spiel)
    for p in range(2):
        z = next(z for z in stand["spieler"][p]["smart"]["ziele"] if z["z"] == "schnell")
        assert (z["d"], z["t"], z["p"], z["oft"]) == (18, 14, 14, None)
        assert sum(z["z"] == "schnell" for z in stand["spieler"][p]["smart"]["ziele"]) == 1
    assert len(ansagen) == 12 and ansagen[0] == ansagen[1] and all(len(x) == 3 for x in ansagen)
    assert all(b["z"] != "schnell" for b in gesehen[2])  # the first training only finds out what the player can do
    block = next(b for b in gesehen[0] if b["z"] == "schnell")
    assert 2 <= block["soll"] <= 4 and block["drei"] > block["soll"]
    smart.nachtragen(profil, "a", stand["spieler"][0]["smart"], 1, HEUTE)
    grund = smart.basis(profil)
    assert grund["rekord"]["schnell"] == 7 and grund["werte"]["schnell"] == [18, 14]
    plan = smart.Plan(grund, 6, smart.schnellrunden(6, "b"))
    assert plan.quote("schnell") > 0.45  # it adapts like every other task


def test_schnellrunden_nach_laenge() -> None:
    """Short: one, normal: two, long: three, each with its own targets; never the last task."""
    assert [list(smart.schnellrunden(n, "a")) for n in (2, 4, 6, 10)] == [[], [2], [2, 4], [2, 5, 8]]
    assert len({tuple(z) for z in smart.schnellrunden(10, "a").values()}) == 3
    # a training that was started with one quick round stays the same
    assert smart.schnellrunden(6, "a", False) == {3: smart.schnellziele("a")}


async def test_schnellrunde_im_spiel(hass: HomeAssistant, geladen) -> None:
    (anna,) = await _spieler(hass, "Anna")
    await _dienst(hass, "spiel_starten", spieler=[anna], spiel="smart")
    assert geladen.runtime_data.spiel.spiel["einstellungen"]["schnell"] == "triple"


def test_checkout_bereich() -> None:
    """The finish suits the player, moves with every result, and equal players get the same one."""
    def grund(quote: float, checkouts: list) -> dict:
        return {"werte": {"S20": [200, round(200 * quote)]}, "checkouts": checkouts}

    for quote, frueher in ((0.1, []), (0.42, []), (0.8, []), (0.42, [[45, 2]] * 30), (0.42, [[45, 0]] * 30)):
        b = grund(quote, frueher)
        bis = smart.checkout_bis(b)
        werte = {smart.checkout_wert(b, str(i)) for i in range(300)}
        assert 32 <= bis <= 170 and len(werte) > 10
        assert all(bis - smart.AUS_BREITE <= w <= bis and x01.weg(w, 3) for w in werte)
        assert smart.checkout_wert(b, "a") == smart.checkout_wert(grund(quote, frueher), "a")
    assert smart.checkout_bis(grund(0.2, [])) < smart.checkout_bis(grund(0.8, []))
    mitte = smart.checkout_bis(grund(0.6, []))
    assert smart.checkout_bis(grund(0.6, [[40, 0]])) < mitte < smart.checkout_bis(grund(0.6, [[40, 3]])) < smart.checkout_bis(grund(0.6, [[40, 1]]))
    assert smart.checkout_wert(None, "a") >= 2


def _bis_checkout() -> dict:
    spiel = _spiel([None, None])
    spiel["einstellungen"] |= {"runden": 4, "abschluss": True}
    for v in range(24):
        spiel["aufnahmen"].append({"p": v % 2, "d": [{"f": "S20", "q": "hand"}] * 3, "zu": True})
    return spiel


def _wirf(spiel: dict, felder: list[str], zu: bool = True) -> dict:
    p = spielarten.auswerten(spiel)["am_zug"]
    spiel["aufnahmen"].append({"p": p, "d": [{"f": f, "q": "hand"} for f in felder], "zu": zu})
    return spielarten.auswerten(spiel)


def test_checkout_zum_schluss() -> None:
    spiel = _bis_checkout()
    stand = spielarten.auswerten(spiel)
    m = stand["spieler"][0]["smart"]
    wert = m["block"]["wert"]
    assert m["block"]["z"] == "aus" and (m["nr"], m["von"], m["aufgaben"]) == (5, 5, 4) and m["kommt_rest"] == wert
    assert x01.weg(wert, 3) == m["weg"] and stand["spieler"][1]["smart"]["block"]["z"] == "aus"
    # bust: the visit is over at once and the rest is back
    stand = _wirf(spiel, ["T20"], False)
    m = stand["spieler"][0]["smart"]
    assert stand["aufnahme"]["fertig"] and m["block"]["bust"] and m["block"]["rest"] == wert and m["kommt_rest"] == wert
    spiel["aufnahmen"][-1]["zu"] = True
    # done in the first visit: three stars, no further visit
    stand = _wirf(spiel, x01.weg(wert, 3), False)
    m = stand["spieler"][1]["smart"]
    assert stand["aufnahme"]["fertig"] and m["block"]["ok"] and m["block"]["s"] == 3 and m["checkout"]["a"] == 1
    spiel["aufnahmen"][-1]["zu"] = True
    # the other one goes on alone and does it in the third visit: two stars
    assert _wirf(spiel, ["M", "M", "M"])["am_zug"] == 0
    stand = _wirf(spiel, x01.weg(wert, 3))
    assert stand["gewinner"] == 1
    enden = [s["smart"] for s in stand["spieler"]]
    assert [e["checkout"]["s"] for e in enden] == [2, 3] and all(z["z"] != "aus" for e in enden for z in e["ziele"])
    profil: dict = {}
    smart.nachtragen(profil, "a", enden[0], 1, HEUTE)
    grund = smart.basis(profil)
    assert profil["smart"][0]["c"] == [wert, 3] and grund["checkouts"] == [[wert, 3]]
    assert "aus" not in grund["werte"] and "aus" not in grund["rekord"]


def test_checkout_nicht_geschafft() -> None:
    """One star if a double is left, none otherwise; a single down to zero is a bust."""
    for einmal, sterne in ((True, 1), (False, 0)):
        spiel = _bis_checkout()
        wert = spielarten.auswerten(spiel)["spieler"][0]["smart"]["block"]["wert"]
        rest = 32 if einmal else None
        for v in range(3):
            felder = ["M", "M", "M"]
            if v == 0 and rest and wert > rest:
                felder[0] = f"S{wert - rest}"
            stand = _wirf(spiel, felder)
            stand = _wirf(spiel, ["M", "M", "M"])
        b = stand["spieler"][0]["smart"]["checkout"]
        assert not b["ok"] and b["s"] == int(x01.ein_dart_finish(b["rest"], "double"))
        if einmal and wert >= 32:
            assert b["s"] == sterne
        profil: dict = {}
        smart.nachtragen(profil, "a", stand["spieler"][0]["smart"], 1, HEUTE)
        assert profil["smart"][0]["c"] == [wert, 0]


async def test_checkout_einstellung(hass: HomeAssistant, geladen) -> None:
    """Off unless asked for, and remembered for the next time."""
    (anna,) = await _spieler(hass, "Anna")
    sp = geladen.runtime_data.spiel
    await _dienst(hass, "spiel_starten", spieler=[anna], spiel="smart")
    assert sp.spiel["einstellungen"]["abschluss"] is False and spielarten.auswerten(sp.spiel)["spieler"][0]["smart"]["von"] == 6
    await sp.starten([anna], {"spiel": "smart", "abschluss": True})
    assert spielarten.auswerten(sp.spiel)["spieler"][0]["smart"]["von"] == 7 and sp.daten["letzte"]["abschluss"] is True


async def test_checkout_korrigieren(hass: HomeAssistant, geladen) -> None:
    """A wrong bust or checkout: the darts after it are kept and count once it is corrected, also after the end."""
    (anna,) = await _spieler(hass, "Anna")
    sp = geladen.runtime_data.spiel
    await sp.starten([anna], {"spiel": "smart", "runden": 2, "abschluss": True})
    for _ in range(6):
        _board(hass, geladen, ["S20", "S20", "S20"])
        _board(hass, geladen, [])

    def block() -> dict:
        return sp.stand["spieler"][0]["smart"]["block"]

    wert = block()["wert"]
    # a bust that was none: two more darts are thrown
    _board(hass, geladen, ["T20"])
    assert block()["bust"] and sp.stand["aufnahme"]["fertig"]
    _board(hass, geladen, ["T20", "S1", "M"])
    assert block()["rest"] == wert and sp.stand["verlauf"][-1]["d"] == ["T20", "S1", "M"]
    _board(hass, geladen, [])
    i = sp.stand["verlauf"][-1]["i"]
    await sp.wurf_aendern(i, 0, "S1")
    assert block()["rest"] == wert - 2 and block()["a"] == 1
    # a checkout that was none ends the training at once; the board sees the other darts still
    rest = block()["rest"]
    if rest % 2 or rest > 40:
        falsch = x01.weg(rest, 3)
    else:
        falsch = [f"D{rest // 2}"]
    _board(hass, geladen, falsch)
    assert sp.spiel["phase"] == "beendet" and len(sp.daten["profil"][anna]["smart"]) == 1
    if len(falsch) < 3:
        _board(hass, geladen, [*falsch, "M"])
        assert len(sp.stand["verlauf"][-1]["d"]) == len(falsch) + 1
    _board(hass, geladen, [])
    darts = len(sp.stand["verlauf"][-1]["d"])
    _board(hass, geladen, ["S20"])  # somebody goes on throwing: not part of it
    assert len(sp.stand["verlauf"][-1]["d"]) == darts
    await sp.wurf_aendern(sp.stand["verlauf"][-1]["i"], len(falsch) - 1, "M")
    assert sp.spiel["phase"] == "laeuft" and not block()["ok"] and block()["a"] == 2
    assert not sp.daten["profil"][anna]["smart"] and not sp.daten["verlauf"]
    await sp.wurf_aendern(sp.stand["verlauf"][-1]["i"], len(falsch) - 1, falsch[-1])
    assert sp.spiel["phase"] == "beendet" and len(sp.daten["profil"][anna]["smart"]) == 1 and len(sp.daten["verlauf"]) == 1


def _aufgaben(bloecke: int, ringe: dict, zuletzt: list[str], neu: bool = True) -> list[str]:
    g = {"werte": {f"S{n}": [40.0, 16.0] for n in smart.ZAHLEN}, "ringe": ringe, "zuletzt": zuletzt}
    plan = smart.Plan(g, bloecke, smart.schnellrunden(bloecke, "x"), andere=list(smart.ANDERE), ringe=neu)
    while len(plan.bloecke) < bloecke:
        plan.block["s"] = 2
        plan._naechster()
    return [b["z"] for b in plan.bloecke]


def test_doppel_und_bull() -> None:
    schwach, stark = {"D": [60.0, 3.0]}, {"D": [60.0, 24.0]}

    def zahl(aufgaben: list[str]) -> tuple[int, int]:
        return sum(z[0] == "D" for z in aufgaben), aufgaben.count("B")

    for bloecke, ringe, ohne_bull, mit_bull in (
        (4, schwach, (0, 1), (1, 0)), (4, stark, (0, 1), (1, 0)),
        (6, schwach, (1, 1), (2, 0)), (6, stark, (0, 1), (1, 0)),
    ):
        assert zahl(_aufgaben(bloecke, ringe, ["S20", "D16"])) == ohne_bull
        assert zahl(_aufgaben(bloecke, ringe, ["S20", "B"])) == mit_bull
    lang = _aufgaben(10, schwach, ["S20", "D16"])
    assert zahl(lang)[0] >= 2 and lang.count("B") == 1
    # zwei Doppel in einem Training sind verschiedene
    doppel = [z for z in _aufgaben(6, schwach, ["B"]) if z[0] == "D"]
    assert len(set(doppel)) == 2
    # ein Training von vor dem Update bleibt, wie es war
    assert zahl(_aufgaben(6, schwach, ["S20", "D16"], neu=False)) == (1, 0)


def test_triple() -> None:
    def plan(bloecke: int, zuletzt: list[str], t: list[float]) -> smart.Plan:
        g = {"werte": {f"S{n}": [40.0, 12.0] for n in smart.ZAHLEN}, "ringe": {"D": [60.0, 3.0], "T": t}, "zuletzt": zuletzt}
        p = smart.Plan(g, bloecke, smart.schnellrunden(bloecke, "x"), andere=list(smart.ANDERE), ringe=True, echt=True, triple=smart.TRIPLE)
        while len(p.bloecke) < bloecke:
            p.block["s"] = 2
            p._naechster()
        return p

    # normal: jedes zweite Mal, im Wechsel mit dem Bull; lang: immer
    assert not [b for b in plan(6, ["D16"], [0.0, 0.0]).bloecke if b["z"][0] == "T"]
    for bloecke, zuletzt in ((6, ["B"]), (10, ["B"]), (10, ["D16"])):
        triple = [b for b in plan(bloecke, zuletzt, [0.0, 0.0]).bloecke if b["z"] in smart.TRIPLE]
        assert len(triple) == 1 and triple[0]["leicht"] and triple[0]["grund"] == "triple" and triple[0]["stufe"] is None
    assert not [b for b in plan(6, ["B"], [60.0, 9.0]).bloecke if b["leicht"]]

    # alle von T7 bis T20 kommen vor, die wichtigen öfter
    werte = {f"S{n}": [40.0, 12.0] for n in smart.ZAHLEN}
    dran: list[str] = []
    for _ in range(80):
        p = smart.Plan({"werte": werte, "zuletzt": ["B"]}, 6, andere=list(smart.ANDERE), ringe=True, triple=smart.TRIPLE)
        while p.block["grund"] != "triple":
            p.block["s"] = 2
            p._naechster()
        dran.append(p.block["z"])
        for b in p.bloecke:
            w = werte.setdefault(b["z"], [0.0, 0.0])
            w[0] += 9
            w[1] += 2.7
    assert set(dran) == set(smart.TRIPLE) == {f"T{n}" for n in range(7, 21)}
    assert min(dran.count(z) for z in smart.TRIPLE_WICHTIG) > max(dran.count(z) for z in smart.TRIPLE[3:])

    # selten getroffene Triple: zwei Sterne mit der Zahl, drei mit einem echten Triple
    for wuerfe, sterne in ((["S20"] * 9, 2), (["T20"] + ["S20"] * 8, 3), (["S20"] + ["M"] * 8, 0)):
        p = plan(6, ["B"], [0.0, 0.0])
        p.bloecke[-1] |= {"z": "T20", "genau": False, "soll": 4, "drei": 6, "echt": True, "leicht": True, "w": [], "p": 0, "t": 0, "a": 0}
        for i, f in enumerate(wuerfe):
            p.dart(f, {})
            if i % 3 == 2:
                p.aufnahme_ende(False)
        assert p.block["s"] == sterne


def test_leichter_weg() -> None:
    assert [smart.Plan._leichter_weg(r) for r in (15, 21, 37, 40, 46, 47, 50, 55, 60, 61)] == [None, ["S5", "D8"], ["S5", "D16"], None, ["S14", "D16"], ["S7", "D20"], ["S18", "D16"], ["S15", "D20"], ["S20", "D20"], None]
    for rest in [*range(17, 40, 2), *range(41, 61)]:
        weg = smart.Plan._leichter_weg(rest)
        assert weg and sum(x01.wert(f)[0] for f in weg) == rest


def test_kurzer_weg() -> None:
    """Never three darts or a treble where a single and a double do it."""
    plan = smart.Plan(None, 6, [], 40, list(smart.ANDERE), True, "x")
    plan.weg_zahlen = ([20, 1, 7, 17], [8])
    assert plan._kurzer_weg(37) == ["S5", "D16"]  # not 20, 1, D8 and not T7, D8
    assert plan._kurzer_weg(33) == ["S17", "D8"] and plan._kurzer_weg(36) == ["D18"] and plan._kurzer_weg(61) is None
    plan.weg_zahlen, plan.weg_plan = ([4, 15], [10]), ["T4", "S15", "D10"]
    assert plan._kurzer_weg(47) == ["S7", "D20"]
    for rest in range(2, 61):
        weg = plan._kurzer_weg(rest)
        assert weg and len(weg) <= 2 and weg[0][0] in "SD" and sum(x01.wert(f)[0] for f in weg) == rest


def test_checkout_nach_doppelquote() -> None:
    def g(treffer: float, checkouts: list) -> dict:
        return {"werte": {"S20": [60.0, 25.0]}, "ringe": {"D": [60.0, treffer]}, "checkouts": checkouts}

    assert smart.checkout_bis(g(2, []), True) < smart.checkout_bis(g(9, []), True) < smart.checkout_bis(g(18, []), True) == smart.checkout_bis(g(18, []))
    assert {smart.checkout_wert(g(2, []), str(i), True) for i in range(300)} == {16, 20, 24, 32, 36, 40}
    # mit geschafften Checkouts geht es darüber hinaus
    assert max(smart.checkout_wert(g(2, [[32, 1], [40, 1]]), str(i), True) for i in range(300)) > 40


def _auslauf(seed: str, grundlage: dict | None = None) -> dict:
    spiel = _bis_checkout()
    spiel["id"] = seed
    spiel["einstellungen"] |= {"schnell": "mehrere", "andere": True, "ringe": True, "auslauf": True}
    for s in spiel["spieler"]:
        s["smart"] = grundlage
    return spiel


@pytest.mark.parametrize("seed", [str(i) for i in range(25)])
def test_checkout_aus_dem_training(seed: str) -> None:
    """The finish is made of numbers and the double of this training, and the way leads over them."""
    quote = (0.2, 0.45, 0.8)[int(seed) % 3]
    b = {"werte": {"S20": [200, round(200 * quote)], "D20": [60, 12]}, "checkouts": []}
    plan = smart.Plan(b, 6, smart.schnellrunden(6, seed), 40, list(smart.ANDERE), True, seed)
    r = random.Random(seed)
    for _ in range(18):
        for _k in range(3):
            plan.dart(r.choice(["S20", "S5", "M", "T19"]), {"x": 0.1, "y": 0.5})
        plan.aufnahme_ende(True)
    block = plan.block
    assert block["z"] == "aus" and block["wert"] == sum(x01.wert(f)[0] for f in block["plan"]) and block["plan"][-1][0] == "D"
    geuebt = {z[1:] for x in plan.bloecke[:-1] for z in (x["ziele"] if x["z"] == "schnell" else [x["z"]])}
    assert block["wert"] <= 60 or {f[1:] for f in block["plan"]} <= geuebt | {d[1:] for d in smart.DOPPEL}
    assert plan.weg(3) == block["plan"]
    # following the way always ends with a checkout
    for f in block["plan"]:
        plan.checkout_dart(f)
    assert plan.block["ok"]


def test_checkout_bis_zum_treffer() -> None:
    """Not over after three visits: it goes on until the double is hit, ten visits at most."""
    spiel = _auslauf("a")
    for _ in range(4):
        _wirf(spiel, ["M", "M", "M"])
        stand = _wirf(spiel, ["M", "M", "M"])
    m = stand["spieler"][0]["smart"]
    assert stand["gewinner"] is None and m["block"]["a"] == 4 and m["block"]["s"] is None
    stand = _wirf(spiel, m["block"]["plan"])
    assert stand["spieler"][0]["smart"]["block"]["s"] == 2  # the fifth visit
    for _ in range(5):
        assert stand["am_zug"] == 1 and stand["gewinner"] is None
        stand = _wirf(spiel, ["M", "M", "M"])
    stand = _wirf(spiel, ["M", "M", "M"])
    assert stand["gewinner"] == 0 or stand["spieler"][1]["smart"]["checkout"]["a"] == 10
    assert stand["gewinner"] is not None and stand["spieler"][1]["smart"]["checkout"]["s"] == 0


def test_positionen_und_statistik() -> None:
    """The positions are kept per target and make the heat map; the rate needs no positions."""
    spiel = _auslauf("a", {"werte": {"S20": [200, 80]}, "checkouts": []})
    for a in spiel["aufnahmen"]:
        a["d"] = [{"f": "S20", "x": 0.01, "y": 0.7, "q": "board"}] * 3
    stand = spielarten.auswerten(spiel)
    wuerfe = stand["statistik"][0]["wuerfe"]
    assert "wuerfe" not in json.dumps(stand["spieler"])
    assert sum(len(v) for v in wuerfe["w"].values()) == 2 * 36 and sum(d for d, _ in wuerfe["q"].values()) in (9, 18)
    profil: dict = {}
    m = stand["spieler"][0]["smart"]
    for i in range(smart.MAX_POSITIONEN + 1):
        smart.nachtragen(profil, str(i), m, 1, HEUTE, wuerfe)
    assert "w" not in profil["smart"][0] and "w" in profil["smart"][1]
    smart.nachtragen(profil, "5", m, -1, HEUTE, wuerfe)
    assert len(profil["smart"]) == smart.MAX_POSITIONEN
    st = smart.statistik(profil)
    zwanzig = next(z for z in st["zahlen"] if z["n"] == 20)
    assert zwanzig["t"] == zwanzig["d"] > 0 and zwanzig["art"] == "gut" and zwanzig["orte"]["S"][:2] == [10, 700]
    assert any(z["art"] == "ueben" for z in st["zahlen"]) and len(st["zahlen"]) == 21
    leer = smart.statistik({})
    assert leer["trainings"] == 0 and all(z["art"] == "wenig" for z in leer["zahlen"])


async def test_statistik_seite(hass: HomeAssistant, mit_http, hass_client_no_auth) -> None:  # noqa: F811
    (anna,) = await _spieler(hass, "Anna")
    client = await hass_client_no_auth()
    url = f"/autodarts/tv/{_token(hass)}/training/statistik?spieler="
    r = await client.get(url + anna)
    assert r.status == 200 and len((await r.json())["zahlen"]) == 21
    assert (await client.get(url + "nobody")).status == 404
    assert (await client.get(f"/autodarts/tv/wrong/training/statistik?spieler={anna}")).status == 404


def test_sterne_nur_mit_echten_treffern() -> None:
    """Auf ein Doppel bringt die restliche Zahl allein höchstens einen Stern, zwei echte Treffer drei."""
    def sterne(felder: list[str], echt: bool = True) -> int:
        plan = smart.Plan(None, 6, echt=echt)
        plan.bloecke[-1] |= {"z": "D20", "genau": False, "soll": 3, "drei": 5, "echt": echt}
        for k in range(0, 9, 3):
            for f in felder[k:k + 3]:
                plan.dart(f, {"f": f})
            block = plan.aufnahme_ende(weiter=False)
        assert block is not None
        return block["s"]

    assert sterne(["S20"] * 9) == 1 and sterne(["S20"] * 9, echt=False) == 3
    assert sterne(["D20"] + ["S20"] * 8) == 2
    assert sterne(["D20", "D20"] + ["M"] * 7) == 3
    assert sterne(["M"] * 9) == 0


@pytest.mark.parametrize(("checkouts", "punkte", "sieger", "grund"), [
    ((5, 3), (9, 0), 1, "checkout"), ((None, 9), (9, 0), 1, "checkout"), ((None, None), (3, 6), 1, "ziel"), ((4, 4), (6, 3), 0, "ziel"), ((None, None), (3, 3), 0, "gleich")])
def test_gleichstand_wird_erklaert(checkouts: tuple, punkte: tuple, sieger: int, grund: str) -> None:
    art = spielarten.SmartTraining({"runden": 2, "abschluss": True, "auslauf": True, "echt": True}, 2, "x")
    art.leg_start()
    for p in (0, 1):
        art.plan[p].bloecke = [{"z": "S20", "p": punkte[p], "soll": 3, "s": 2}, {"z": smart.AUS, "p": 0, "soll": 1, "s": 1, "ok": checkouts[p] is not None, "a": checkouts[p] or 10}]
        art.score[p] = 7
    assert art._knapp() is None  # noch nicht zu Ende
    art.fertig = [True, True]
    k = art._knapp()
    assert art.bester() == sieger and k is not None and (k["wer"], k["grund"]) == (sieger, grund)
    art.score = [7, 8]
    assert art.bester() == 1 and art._knapp() is None
