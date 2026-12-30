"""Lokale X01-Spiele in Home Assistant (ohne Autodarts-Konto, ohne Internet).

Der Spielleiter hört auf die Würfe des Boards (Zustand-Koordinator), legt sie als
Aufnahmen ab und lässt `x01.auswerten` alles Weitere ausrechnen. Spieler, Statistik,
Verlauf und ein laufendes Spiel liegen in .storage/autodarts.spiel (übersteht Neustarts).

Several boards: every board has its own Spielleiter (game, power plug, TV, clips, pixel
displays); players, statistics, history and the tournament are shared (Ablage). The first
board keeps its part at the top of the store (as before 1.38), every other board under
"boards" → its config entry id.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import random
import re
import time
from typing import Any
import uuid

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import auswertung, smart, spielarten, turnier, x01
from .board import AutodartsBoard, AutodartsError
from .const import DOMAIN
from .coordinator import ZustandKoordinator

_LOGGER = logging.getLogger(__name__)

SPEICHER_VERSION = 1
MAX_SPIELER = 8
MAX_VERLAUF = 50
STANDARD = {"spiel": "x01", "startwert": 501, "einwurf": "straight", "auswurf": "double", "legs": 1, "sets": 0, "bull_off": False,
            "variante": "", "zahlen": "classic", "runden": 0, "leben": 3, "zielwert": 0,
            "bull_5050": False, "max_runden": 0, "handicap": {}, "abschluss": False}
EINSTELLUNGEN = ("spiel", "startwert", "einwurf", "auswurf", "legs", "sets", "bull_off", "variante", "zahlen", "runden", "leben", "zielwert",
                 "bull_5050", "max_runden", "handicap", "abschluss")
STARTWERTE = (101, 170, 301, 501, 701, 901)
MAX_TEAM = 4
MODI = ("straight", "double", "master")
STAT_FELDER = ("punkte", "darts", "f9p", "f9d", "versuche", "treffer", "n180", "n140", "n100", "legs", "sets")


def _fehler(schluessel: str, **platzhalter: str) -> ServiceValidationError:
    """Translated error for wrong input to an action."""
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=schluessel, translation_placeholders=platzhalter or None)


WACH_MINUTEN = 45  # keep the detection awake this long after the last change in a running game


class Ablage:
    """What all boards share: players, statistics, history, last settings, the tournament (one store)."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.store: Store[dict[str, Any]] = Store(hass, SPEICHER_VERSION, "autodarts.spiel")
        self.daten: dict[str, Any] = {"spieler": [], "statistik": {}, "verlauf": [], "letzte": dict(STANDARD), "spiel": None}
        self.leiter: dict[str, Spielleiter] = {}  # board id (config entry id) -> its game master, first board first
        self.geladen = False
        self._sperre = asyncio.Lock()

    async def laden(self) -> None:
        async with self._sperre:
            if self.geladen:
                return
            gespeichert = await self.store.async_load()
            if isinstance(gespeichert, dict):
                self.daten.update(gespeichert)
            self.daten["letzte"] = {**STANDARD, **(self.daten.get("letzte") or {})}
            self.geladen = True

    def speichern(self) -> None:
        self.store.async_delay_save(lambda: self.daten, 2)

    def alle(self) -> list[Spielleiter]:
        return list(self.leiter.values())

    def belegt(self, turnier_id: str) -> dict[str, str]:
        """Tournament matches that are being played now: match key -> name of the board."""
        aus: dict[str, str] = {}
        for le in self.alle():
            sp = le.spiel
            ref = (sp or {}).get("turnier")
            if sp and ref and ref.get("id") == turnier_id and sp.get("phase") != "beendet":
                aus[_ref_schluessel(ref)] = le.name()
        return aus

    def aktuellster(self) -> Spielleiter | None:
        """The board somebody plays on now (last change), else the first board (voice commands)."""
        alle = self.alle()
        laufend = [le for le in alle if le.spiel and le.spiel.get("phase") in ("bulloff", "laeuft")]
        if laufend:
            return max(laufend, key=lambda le: le.aktiv)
        return alle[0] if alle else None


def ablage_holen(hass: HomeAssistant) -> Ablage:
    """The shared part of all boards (made once)."""
    daten: dict[str, Any] = hass.data.setdefault(DOMAIN, {})
    if "ablage" not in daten:
        daten["ablage"] = Ablage(hass)
    ablage: Ablage = daten["ablage"]
    return ablage


class Spielleiter:
    def __init__(self, hass: HomeAssistant, board: AutodartsBoard, zustand: ZustandKoordinator,
                 ablage: Ablage | None = None, kennung: str = "", haupt: bool = True, name: Callable[[], str] | None = None) -> None:
        self.hass = hass
        self.board = board
        self.zustand = zustand
        self.ablage = ablage or Ablage(hass)
        self.kennung = kennung  # config entry id of the board
        self.haupt = haupt  # the first board: its game and settings stay at the top of the store
        self._name = name
        self.daten: dict[str, Any] = self.ablage.daten
        self.stand: dict[str, Any] | None = None
        self._hoerer: list[Callable[[], None]] = []
        self._aktiv = 0.0  # last change in the game (dart, undo, new game …)
        self._geweckt = 0.0  # last time the detection was woken from the standby
        self._ereignis_hoerer: list[Callable[[str, dict[str, Any]], None]] = []
        self.clips_info: Callable[[], dict[str, Any]] | None = None  # set by the highlight clips (clips.py)
        self.pixel_info: Callable[[], dict[str, Any]] | None = None  # set by the pixel displays (pixel.py)
        self._ev_spiel: str | None = None
        self._ev_offen: tuple[int, int] = (-1, 0)
        self._ev_visit = -1
        self._gesehen = 0
        self._board_felder: list[str] = []
        self._bot_aufgabe: asyncio.Task[None] | None = None
        self._zufall = random.Random()
        self._sigma: dict[int, float] = {}

    # ---------- Grundlagen ----------

    async def laden(self) -> None:
        await self.ablage.laden()
        if self.haupt:
            self.ablage.leiter = {self.kennung: self, **{k: v for k, v in self.ablage.leiter.items() if k != self.kennung}}
        else:
            self.ablage.leiter[self.kennung] = self
        self._gesehen = len((self.zustand.data or {}).get("wuerfe") or [])
        self._neu_rechnen(speichern=False)

    @property
    def eigen(self) -> dict[str, Any]:
        """The part of the store that belongs to this board only (game, power plug, TV, clips, pixel)."""
        if self.haupt:
            return self.daten
        eigen: dict[str, Any] = self.daten.setdefault("boards", {}).setdefault(self.kennung, {})
        return eigen

    def name(self) -> str:
        return self._name() if self._name else ""

    @property
    def aktiv(self) -> float:
        return self._aktiv

    def hoerer(self, f: Callable[[], None]) -> Callable[[], None]:
        self._hoerer.append(f)
        return lambda: self._hoerer.remove(f)

    @property
    def spiel(self) -> dict[str, Any] | None:
        spiel: dict[str, Any] | None = self.eigen.get("spiel")
        return spiel

    @property
    def _laufend(self) -> dict[str, Any]:
        """The current game where the caller already checked that one exists."""
        spiel = self.spiel
        assert spiel is not None
        return spiel

    @property
    def _stand(self) -> dict[str, Any]:
        """The evaluated state of the current game (exists whenever a game exists)."""
        assert self.stand is not None
        return self.stand

    def _speichern(self) -> None:
        self.ablage.speichern()

    def _melden(self) -> None:
        self._aktiv = time.monotonic()
        self._ereignisse_pruefen()
        for f in list(self._hoerer):
            f()
        for andere in self.ablage.alle():
            if andere is not self:
                andere.nur_melden()

    def nur_melden(self) -> None:
        """Something the boards share changed on another board (players, statistics, tournament)."""
        for f in list(self._hoerer):
            f()

    def ereignis_hoerer(self, f: Callable[[str, dict[str, Any]], None]) -> Callable[[], None]:
        """Listen to game events (dart, 180, bust, checkout, leg won …) for the event entity."""
        self._ereignis_hoerer.append(f)
        return lambda: self._ereignis_hoerer.remove(f)

    def _ereignis(self, typ: str, daten: dict[str, Any]) -> None:
        for f in list(self._ereignis_hoerer):
            f(typ, daten)

    def _ereignisse_pruefen(self) -> None:
        """Fire events for darts and visits that are new since the last check (never for undo or edits)."""
        sp, st = self.spiel, self.stand
        if not sp or not st or sp["phase"] not in ("laeuft", "beendet"):
            self._ev_spiel = None
            return
        verlauf = st.get("verlauf") or []
        aufnahme = st["aufnahme"]["darts"]
        offen = (verlauf[-1]["i"] if verlauf and aufnahme else len(sp["aufnahmen"]), len(aufnahme))
        visit = int(st["ansage_id"]) if st.get("ansage_id") not in (None, "") else -1
        if self._ev_spiel != sp["id"]:
            # game started or loaded: nothing happened yet
            self._ev_spiel, self._ev_offen, self._ev_visit = sp["id"], offen, visit
            return
        alt_i, alt_n = self._ev_offen
        neu = aufnahme[alt_n:] if offen[0] == alt_i else (aufnahme if offen[0] > alt_i else [])
        spieler = st["spieler"]
        for dart in neu:
            feld = dart["f"]
            punkte, faktor = x01.wert(feld)
            daten = {"player": spieler[st["am_zug"]]["name"], "field": feld, "points": punkte,
                     "x": dart.get("x"), "y": dart.get("y"), "source": dart.get("q")}
            self._ereignis("dart", daten)
            if feld == "D25":
                self._ereignis("bullseye", daten)
            elif feld == "S25":
                self._ereignis("bull", daten)
            elif faktor == 3:
                self._ereignis("triple", daten)
        self._ev_offen = offen
        if visit > self._ev_visit and visit < len(verlauf):
            self._visit_ereignisse(st, verlauf[visit])
        self._ev_visit = visit

    def _visit_ereignisse(self, st: dict[str, Any], z: dict[str, Any]) -> None:
        name = st["spieler"][z["s"]]["name"]
        daten = {"player": name, "score": z["p"], "darts": z["d"], "remaining": z["r"]}
        self._ereignis("visit", daten)
        if st.get("art", "x01") != "x01":
            self._art_ereignisse(st, z, daten)
            return
        if z["b"]:
            self._ereignis("bust", daten)
        elif z["p"] == 180:
            self._ereignis("one_eighty", daten)
        elif z["p"] >= 140:
            self._ereignis("ton_forty", daten)
        elif z["p"] >= 100:
            self._ereignis("ton", daten)
        elif z["p"] >= 60:
            self._ereignis("good_visit", daten)
        elif z["p"] == 0:
            self._ereignis("no_score", daten)
        if len(z["d"]) == 3 and len(set(z["d"])) == 1 and z["d"][0] != "M":
            self._ereignis("three_in_a_bed", daten)
        if not z["c"]:
            return
        daten = {"player": name, "finish": z["p"], "darts": z["d"]}
        self._ereignis("checkout", daten)
        if z["p"] >= 100:
            self._ereignis("high_finish", daten)
        if st["spieler"][z["s"]]["leg_darts"] == 9:
            self._ereignis("nine_darter", daten)
        ansage = str(st.get("ansage") or "")
        if ansage.startswith("Spiel "):
            self._ereignis("match_won", {"player": name})
        elif ansage.startswith("Satz "):
            self._ereignis("set_won", {"player": name})
        else:
            self._ereignis("leg_won", {"player": name})

    def _art_ereignisse(self, st: dict[str, Any], z: dict[str, Any], daten: dict[str, Any]) -> None:
        """Events of Cricket, training and party games (180 & co. only in Highscore)."""
        name = daten["player"]
        if st["art"] == "highscore" and z["p"] == 180:
            self._ereignis("one_eighty", daten)
        namen = {"nine_marks": "nine_marks", "shanghai": "shanghai", "killer": "killer", "halbiert": "halved", "hole_in_one": "hole_in_one",
                 "tor": "goal", "check": "checkout", "gut": "good_visit"}
        for tag in z.get("x") or []:
            if tag in namen:
                self._ereignis(namen[tag], daten)
            elif tag.startswith("gotcha:"):
                self._ereignis("gotcha", {**daten, "victim": st["spieler"][int(tag[7:])]["name"]})
            elif tag.startswith("raus"):
                q = int(tag[5:]) if tag.startswith("raus:") else z["s"]
                self._ereignis("eliminated", {"player": st["spieler"][q]["name"]})
        if z["c"]:
            # nicht immer der, der zuletzt geworfen hat: Nach der letzten Runde gewinnt der beste Stand
            was, _, sieger = str(st.get("ansage") or "").partition(" ")
            self._ereignis("match_won" if was == "Spiel" else "leg_won", {"player": sieger or name})

    def _neu_rechnen(self, speichern: bool = True) -> None:
        sp = self.spiel
        if sp and sp.get("phase") in ("laeuft", "beendet"):
            self.stand = self._auswerten(sp)
            if sp["phase"] == "laeuft" and self.stand["gewinner"] is not None:
                self._spiel_abschliessen()
        else:
            self.stand = None
        if speichern:
            self._speichern()
        self._melden()
        self._bot_pruefen()

    async def beenden(self) -> None:
        self._bot_stoppen()
        self.ablage.leiter.pop(self.kennung, None)
        await self.ablage.store.async_save(self.daten)

    # ---------- Würfe vom Board ----------

    @callback
    def board_aenderung(self) -> None:
        d = self.zustand.data or {}
        if d.get("verbindung") != "Online":
            if self._bo_ziehen_ende():
                self._neu_rechnen()  # ohne Board geht es von Hand weiter
            return
        self._wach_halten(d)
        wuerfe = d.get("wuerfe") or []
        anzahl = len(wuerfe)
        felder = [x01.feld_aus(w["zahl"], w["faktor"]) for w in wuerfe]
        sp = self.spiel
        geaendert = bool((anzahl < self._gesehen or not anzahl) and self._bo_ziehen_ende())
        if anzahl < self._gesehen:
            # Darts gezogen: die Aufnahme ist vorbei
            self._gesehen = 0
            if geaendert:
                pass  # das waren die Darts vom Bull-Off, jetzt geht das Spiel los
            elif sp and sp["phase"] == "laeuft" and not self._ist_bot_dran():
                self._aufnahme_schliessen(nur_wenn_darts=True)
            elif sp and sp["phase"] == "beendet" and sp["aufnahmen"]:
                sp["aufnahmen"][-1]["zu"] = True  # was jetzt noch kommt, gehört nicht mehr dazu
        # Board hat einen schon gezählten Dart nachträglich korrigiert
        for i in range(min(self._gesehen, anzahl, len(self._board_felder))):
            if felder[i] != self._board_felder[i] and sp and sp["phase"] == "laeuft" and not sp.get("bo_ziehen"):
                for dart in self._offene_aufnahme().get("d", []):
                    if dart.get("b") == i and dart.get("q") == "board":
                        dart["f"] = felder[i]
                        dart["x"], dart["y"] = wuerfe[i].get("x"), wuerfe[i].get("y")
                        geaendert = True
        for i in range(self._gesehen, anzahl):
            w = wuerfe[i]
            dart = {"f": felder[i], "x": _rund(w.get("x")), "y": _rund(w.get("y")), "b": i, "q": "board"}
            if self._dart_annehmen(dart, vom_board=True):
                geaendert = True
        self._gesehen = anzahl
        self._board_felder = felder
        if geaendert:
            self._neu_rechnen()

    def _offene_aufnahme(self) -> dict[str, Any]:
        sp = self._laufend
        if not sp["aufnahmen"] or sp["aufnahmen"][-1].get("zu"):
            sp["aufnahmen"].append({"d": [], "zu": False})
        aufnahme: dict[str, Any] = sp["aufnahmen"][-1]
        return aufnahme

    @staticmethod
    def _bo_werfer(sp: dict[str, Any]) -> list[int]:
        """Wer in der aktuellen Bull-Off-Runde wirft (bei Gleichstand nur die Gleichen)."""
        return sp.get("bo_werfer") or list(range(len(sp["spieler"])))

    def _ist_bot_dran(self) -> bool:
        sp = self.spiel
        if not sp:
            return False
        if sp["phase"] == "bulloff":
            k, w = len(sp["bulloff"]), self._bo_werfer(sp)
            return k < len(w) and bool(self._werfer(sp, None, w[k]).get("bot"))
        if sp["phase"] == "laeuft" and self.stand and self.stand["gewinner"] is None:
            return bool(self._werfer(sp, self.stand, self.stand["am_zug"]).get("bot"))
        return False

    def _mitschreiben(self, dart: dict[str, Any]) -> bool:
        """Smart-Training: Darts nach einem Checkout oder Bust zählen nicht, bleiben aber stehen.

        War der Dart davor falsch erkannt, zählen sie mit, sobald er korrigiert ist."""
        sp = self.spiel
        if not sp or sp["einstellungen"].get("spiel") != "smart" or sp["phase"] not in ("laeuft", "beendet") or not self.stand or not sp["aufnahmen"]:
            return False
        aufn = sp["aufnahmen"][-1]
        if aufn.get("zu") or not self.stand["aufnahme"]["fertig"] or not 0 < len(aufn["d"]) < 3 or self._ist_bot_dran():
            return False
        aufn["d"].append(dart)
        return True

    def _dart_annehmen(self, dart: dict[str, Any], vom_board: bool) -> bool:
        sp = self.spiel
        if vom_board and self._mitschreiben(dart):
            return True
        if not sp or sp["phase"] not in ("bulloff", "laeuft"):
            return False
        if vom_board and (self._ist_bot_dran() or sp.get("bo_ziehen")):
            return False
        if sp["phase"] == "bulloff":
            sp["bulloff"].append(dart)
            if len(sp["bulloff"]) >= len(self._bo_werfer(sp)):
                self._bulloff_auswerten()
            return True
        if self.stand and (self.stand["gewinner"] is not None or self.stand["leg_gewinner"] is not None or self.stand["aufnahme"]["fertig"]):
            return False
        aufn = self._offene_aufnahme()
        if len(aufn["d"]) >= 3:
            return False
        aufn["d"].append(dart)
        return True

    def _aufnahme_schliessen(self, nur_wenn_darts: bool = False) -> bool:
        sp = self.spiel
        if not sp or sp["phase"] != "laeuft" or not self.stand or self.stand["gewinner"] is not None:
            return False
        if sp["aufnahmen"] and not sp["aufnahmen"][-1].get("zu"):
            aufn = sp["aufnahmen"][-1]
            if nur_wenn_darts and not aufn["d"]:
                return False
            aufn["zu"] = True
        elif nur_wenn_darts:
            return False
        else:
            sp["aufnahmen"].append({"d": [], "zu": True})
        self._neu_rechnen()
        return True

    def _bulloff_auswerten(self) -> None:
        sp = self._laufend
        w = self._bo_werfer(sp)
        abstaende = [x01.bull_abstand(d) for d in sp["bulloff"]]
        best = min(abstaende)
        gleich = [w[k] for k, a in enumerate(abstaende) if abs(a - best) < 1e-9]
        if len(gleich) > 1:
            # Gleichstand: nur diese werfen noch einmal
            sp.setdefault("bo_alt", []).append({"werfer": w, "darts": sp["bulloff"]})
            sp["bo_werfer"] = gleich
            sp["bulloff"] = []
            return
        sieger = gleich[0]
        n = len(sp["spieler"])
        sp["reihenfolge"] = [(sieger + k) % n for k in range(n)]
        sp["bulloff_sieger"] = sieger
        sp["phase"] = "laeuft"
        sp["aufnahmen"] = []
        if self.zustand.online and (self._gesehen or sp["bulloff"][-1].get("q") == "board"):
            sp["bo_ziehen"] = True  # erst müssen die Darts vom Bull-Off heraus

    def _bo_ziehen_ende(self) -> bool:
        """Nach dem Bull-Off nicht mehr auf das Ziehen der Darts warten; True, wenn das Spiel gerade gewartet hat."""
        return bool(self.spiel and self.spiel.pop("bo_ziehen", None))

    # ---------- Bot ----------

    def _bot_stoppen(self) -> None:
        if self._bot_aufgabe and not self._bot_aufgabe.done():
            self._bot_aufgabe.cancel()
        self._bot_aufgabe = None

    def _bot_pruefen(self) -> None:
        if self._bot_aufgabe and not self._bot_aufgabe.done():
            return
        if self._ist_bot_dran() and not self._laufend.get("bo_ziehen"):
            self._bot_aufgabe = self.hass.async_create_background_task(self._bot_werfen(), "autodarts_bot")

    async def _sigma_fuer(self, level: int) -> float:
        if level not in self._sigma:
            self._sigma[level] = await self.hass.async_add_executor_job(x01.streuung, float(level))
        return self._sigma[level]

    async def _bot_werfen(self) -> None:
        await _pause(2.0)
        sp = self.spiel
        if not sp or not self._ist_bot_dran():
            return
        if sp["phase"] == "bulloff":
            level = int(self._werfer(sp, None, self._bo_werfer(sp)[len(sp["bulloff"])])["bot"])
            dart = x01.bot_wurf("D25", await self._sigma_fuer(level), self._zufall)
            self._dart_annehmen(dart, vom_board=False)
            self._bot_aufgabe = None
            self._neu_rechnen()
            return
        p = self._stand["am_zug"]
        level = int(self._werfer(sp, self._stand, p)["bot"])
        sigma = await self._sigma_fuer(level)
        e = sp["einstellungen"]
        while True:
            st = self._stand
            if not self.spiel or self.spiel["phase"] != "laeuft" or st["am_zug"] != p or st["gewinner"] is not None:
                return
            if st["aufnahme"]["fertig"] or st["leg_gewinner"] is not None:
                break
            uebrig = 3 - len(st["aufnahme"]["darts"])
            if st["art"] == "x01":
                ziel = x01.bot_ziel(st["spieler"][p]["rest"], uebrig, st["spieler"][p]["offen"], e["einwurf"], e["auswurf"])
            else:
                ziel = st.get("bot_ziel") or ""
            if not ziel:
                break  # z. B. Golf: stehen bleiben
            self._dart_annehmen(x01.bot_wurf(ziel, sigma, self._zufall), vom_board=False)
            self._neu_rechnen_ohne_bot()
            await _pause(1.2)
        await _pause(1.5)
        self._bot_aufgabe = None
        self._aufnahme_schliessen()

    def _neu_rechnen_ohne_bot(self) -> None:
        sp = self._laufend
        self.stand = self._auswerten(sp)
        if self.stand["gewinner"] is not None:
            self._spiel_abschliessen()
        self._speichern()
        self._melden()

    # ---------- Spielende ----------

    def _spiel_abschliessen(self) -> None:
        sp = self._laufend
        sp["phase"] = "beendet"
        sp["ende"] = dt_util.now().isoformat()
        st = self._stand
        eintrag = {
            "id": sp["id"],
            "zeit": sp["ende"],
            "modus": modus_text(sp["einstellungen"]),
            "gewinner": sp["spieler"][st["gewinner"]]["name"],
            "spieler": [
                {"name": s["name"], "avg": s["avg"], "legs": s["legs"], "sets": s["sets"], "sieger": k == st["gewinner"], "bot": s.get("bot")}
                | ({"wert": s["rest"]} if st["art"] != "x01" else {})
                for k, s in enumerate(st["spieler"])
            ],
        }
        if st["art"] != "x01":
            eintrag["art"] = st["art"]
        if len(self.ablage.leiter) > 1:
            eintrag["board"] = self.name()
        self.daten["verlauf"] = [eintrag, *self.daten.get("verlauf", [])][:MAX_VERLAUF]
        auswertung.nachtragen(self.daten, sp, st, +1, dt_util.now().date())
        self._turnier_ergebnis(sp, st["gewinner"])
        if st["art"] != "x01":
            self._art_statistik(st, +1)
            return
        for k, s in enumerate(sp["spieler"]):
            if not s.get("id"):
                continue
            ges = self.daten["statistik"].setdefault(s["id"], {})
            roh = st["statistik"][k]
            for f in STAT_FELDER:
                ges[f] = ges.get(f, 0) + roh[f]
            ges["spiele"] = ges.get("spiele", 0) + 1
            ges["siege"] = ges.get("siege", 0) + (1 if k == st["gewinner"] else 0)
            ges["hoechste"] = max(ges.get("hoechste", 0), roh["hoechste"])
            ges["finish"] = max(ges.get("finish", 0), roh["finish"])
            if roh["bestes_leg"]:
                ges["bestes_leg"] = min(ges.get("bestes_leg") or 999, roh["bestes_leg"])
            avg = round(roh["punkte"] / roh["darts"] * 3, 2) if roh["darts"] else 0
            ges["bester_avg"] = max(ges.get("bester_avg", 0), avg)

    def _art_statistik(self, st: dict[str, Any], vorzeichen: int) -> None:
        """Gesamtstatistik je Spielart (Cricket, Training, Party): Spiele, Siege, Darts, Marks, Bestwert."""
        art = st["art"]
        for k, s in enumerate(self._laufend["spieler"]):
            if not s.get("id"):
                continue
            ges = self.daten["statistik"].setdefault(s["id"], {}).setdefault("arten", {}).setdefault(art, {})
            roh = st["statistik"][k]
            ges["spiele"] = max(0, ges.get("spiele", 0) + vorzeichen)
            ges["siege"] = max(0, ges.get("siege", 0) + (vorzeichen if k == st["gewinner"] else 0))
            for f in ("darts", "marks", "aufnahmen"):
                ges[f] = max(0, ges.get(f, 0) + vorzeichen * roh[f])
            if vorzeichen > 0:
                # Cricket: beste MPR; sonst Endstand (Golf: weniger ist besser)
                cricket = issubclass(spielarten.ARTEN[art], spielarten.Cricket)
                wert = st["spieler"][k]["avg" if cricket else "rest"]
                besser = cricket or spielarten.ARTEN[art].mehr_ist_besser
                if "best" not in ges or (wert > ges["best"] if besser else wert < ges["best"]):
                    ges["best"] = wert

    # ---------- Dienste ----------

    def _pruefen(self, einstellungen: dict[str, Any]) -> dict[str, Any]:
        """Einstellungen mit den letzten zusammenführen und prüfen."""
        neu = {k: v for k, v in einstellungen.items() if v is not None}
        letzte = self.daten["letzte"]
        if neu.get("spiel") and neu["spiel"] != letzte.get("spiel"):
            # another game: its variant, rounds and target do not come from the game before
            letzte = {k: v for k, v in letzte.items() if k not in ("variante", "runden", "zielwert")}
        e = {**STANDARD, **letzte, **neu}
        if e["spiel"] not in spielarten.GRUPPEN:
            raise _fehler("invalid_game")
        if int(e["startwert"]) not in STARTWERTE:
            raise _fehler("invalid_start_value")
        if e["einwurf"] not in MODI or e["auswurf"] not in MODI:
            raise _fehler("invalid_mode")
        e["legs"] = max(1, min(int(e["legs"]), 21))
        e["sets"] = max(0, min(int(e.get("sets") or 0), 13))
        e["bull_off"] = bool(e.get("bull_off"))
        e["runden"] = max(0, min(int(e.get("runden") or 0), 30))
        e["leben"] = max(1, min(int(e.get("leben") or 3), 9))
        e["variante"] = str(e.get("variante") or "")
        e["zahlen"] = str(e.get("zahlen") or "classic")
        e["zielwert"] = max(0, min(int(e.get("zielwert") or 0), 1001))
        e["bull_5050"] = bool(e.get("bull_5050"))
        e["abschluss"] = bool(e.get("abschluss"))
        e["max_runden"] = max(0, min(int(e.get("max_runden") or 0), 50))
        hc = e.get("handicap") or {}
        if not isinstance(hc, dict) or any(int(v) not in STARTWERTE for v in hc.values()):
            raise _fehler("invalid_start_value")
        e["handicap"] = {str(k): int(v) for k, v in hc.items() if int(v) != int(e["startwert"])}
        return e

    def _einer(self, x: str) -> dict[str, Any] | None:
        """A known player (id) or a bot ("bot:50")."""
        if x.startswith("bot:"):
            level = max(10, min(int(x[4:] or 50), 120))
            return {"name": f"Bot {level}", "bot": level}
        s = next((s for s in self.daten["spieler"] if s["id"] == x), None)
        return {"id": x, "name": s["name"]} if s else None

    def _spieler_aus(self, eintraege: list[str], anzahl: int, handicap: dict[str, int] | None = None) -> list[dict[str, Any]]:
        """Players from entries: id, "bot:50" or a team "team:id1+id2" (players throw in turn)."""
        spieler = []
        for x in eintraege[:anzahl]:
            x = str(x)
            if x.startswith("team:"):
                mitglieder = [m for m in (self._einer(y) for y in x[5:].split("+")[:MAX_TEAM] if y) if m]
                if len(mitglieder) < 2:
                    raise _fehler("team_size")
                s: dict[str, Any] | None = {"name": " & ".join(m["name"] for m in mitglieder), "team": mitglieder}
            else:
                s = self._einer(x)
            if s:
                s["eintrag"] = x
                if (handicap or {}).get(x):
                    s["start"] = int((handicap or {})[x])
                spieler.append(s)
        if not spieler:
            raise _fehler("no_player")
        ids = [m["id"] for s in spieler for m in (s.get("team") or [s]) if m.get("id")]
        if len(ids) != len(set(ids)):
            raise _fehler("player_twice")
        return spieler

    @staticmethod
    def _werfer(sp: dict[str, Any], st: dict[str, Any] | None, p: int) -> dict[str, Any]:
        """Who of player p throws now: the player itself, or the team member whose turn it is."""
        s: dict[str, Any] = sp["spieler"][p]
        team = s.get("team")
        if not team:
            return s
        if sp["phase"] == "bulloff" or not st:
            return dict(team[0])
        n = sum(1 for v in st.get("verlauf") or [] if v.get("s") == p)
        if n and (st.get("verlauf") or [])[-1].get("s") == p and sp["aufnahmen"] and not sp["aufnahmen"][-1].get("zu"):
            n -= 1  # the open visit is thrown by the current member
        return dict(team[n % len(team)])

    def _auswerten(self, sp: dict[str, Any]) -> dict[str, Any]:
        """Score of the game; in team games every visit carries who threw it ("w") and every team who is up ("werfer")."""
        st = spielarten.auswerten(sp)
        if any(s.get("team") for s in sp["spieler"]):
            zaehler = [0] * len(sp["spieler"])
            for v in st.get("verlauf") or []:
                team = sp["spieler"][v["s"]].get("team")
                if team:
                    v["w"] = team[zaehler[v["s"]] % len(team)]["name"]
                    zaehler[v["s"]] += 1
            for k, s in enumerate(st["spieler"]):
                if sp["spieler"][k].get("team"):
                    w = self._werfer(sp, st, k)
                    s["werfer"], s["werfer_bot"] = w["name"], w.get("bot")
        return st

    async def starten(self, eintraege: list[str] | None, einstellungen: dict[str, Any], turnier_ref: dict[str, Any] | None = None) -> None:
        e = self._pruefen(einstellungen)
        spieler = self._spieler_aus(eintraege or e.get("spieler") or [], MAX_SPIELER, e["handicap"] if e["spiel"] == "x01" else None)
        lo, hi = spielarten.SPIELER_GRENZEN.get(e["spiel"], (1, MAX_SPIELER))
        if not lo <= len(spieler) <= hi:
            raise _fehler("player_count", min=str(lo), max=str(hi))
        if turnier_ref is None:
            e["spieler"] = [s["eintrag"] for s in spieler]
            self.daten["letzte"] = e
        self._bot_stoppen()
        einst = {k: e[k] for k in EINSTELLUNGEN}
        if e["spiel"] != "x01":
            einst["sets"] = 0
        if e["spiel"] == "smart":
            einst["legs"] = 1
            einst["schnell"] = "triple"
            einst["andere"] = True
            einst["ringe"] = True
            einst["auslauf"] = True
            einst["echt"] = True
            einst["triple"] = "alle"
            for s in spieler:
                if s.get("id"):
                    s["smart"] = smart.basis(self.daten.get("profil", {}).get(s["id"], {}))
        bulloff = e["bull_off"] and len(spieler) > 1
        self.eigen["spiel"] = {
            "id": uuid.uuid4().hex[:8],
            "beginn": dt_util.now().isoformat(),
            "einstellungen": einst,
            "spieler": spieler,
            "reihenfolge": list(range(len(spieler))),
            "phase": "bulloff" if bulloff else "laeuft",
            "bulloff": [],
            "aufnahmen": [],
        }
        if turnier_ref is not None:
            self.eigen["spiel"]["turnier"] = turnier_ref
        await self._board_leeren()
        await self._erkennung_an()
        self._neu_rechnen()
        self._ereignis("game_started", {"players": [s["name"] for s in spieler], "player_ids": [s.get("id") for s in spieler]})

    def _wach_halten(self, d: dict[str, Any]) -> None:
        """A game is on but the board went into camera standby (pause): wake it again.

        Only while somebody played in the last WACH_MINUTEN, so a forgotten game does not keep
        the board PC busy for ever; a new game or the next dart typed in wakes it anyway."""
        sp, jetzt = self.spiel, time.monotonic()
        if d.get("status") != "standby" or not sp or sp.get("phase") not in ("bulloff", "laeuft"):
            return
        if jetzt - self._aktiv > WACH_MINUTEN * 60 or jetzt - self._geweckt < 30:
            return
        self._geweckt = jetzt
        self.hass.async_create_task(self._erkennung_an())

    async def _erkennung_an(self) -> None:
        """Board an, aber Erkennung gestoppt (z. B. Stop gedrückt): zum Spielstart wieder starten."""
        if not self.zustand.online or (self.zustand.data or {}).get("laeuft"):
            return
        self.zustand.manuell_gestoppt = False
        try:
            await self.board.start()
        except AutodartsError as err:
            _LOGGER.debug("Board-Start: %s", err)

    async def board_freigeben(self) -> None:
        """Free a board that hangs (mostly at "remove darts"): reset it, and restart the detection if that is not enough."""
        if not self.zustand.online:
            raise _fehler("board_offline")
        self.zustand.manuell_gestoppt = False
        try:
            if not (self.zustand.data or {}).get("laeuft"):
                await self.board.start()
            else:
                await self.board.reset()
                await _pause(0.5)
                if str((await self.board.state()).get("status") or "").lower().startswith("takeout"):
                    await self.board.stop()
                    await _pause(0.5)
                    await self.board.start()
        except AutodartsError as err:
            _LOGGER.debug("Board freigeben: %s", err)
            raise _fehler("board_offline") from err
        await self.zustand.async_request_refresh()

    async def _board_leeren(self) -> None:
        """Darts auf dem Board vergessen (Reset) und den neuen Stand sofort übernehmen."""
        self._bo_ziehen_ende()
        self._gesehen = len((self.zustand.data or {}).get("wuerfe") or [])
        if not (self.zustand.online and self._gesehen):
            return
        try:
            await self.board.reset()
            await _pause(0.3)
            jetzt = await self.board.state()
            self._gesehen = len(jetzt.get("throws") or [])
            self._board_felder = self._board_felder[: self._gesehen]
        except AutodartsError as err:
            _LOGGER.debug("Board-Reset: %s", err)

    # Turnier

    async def turnier_starten(self, eintraege: list[str] | None, einstellungen: dict[str, Any], modus: str = "ko") -> None:
        e = self._pruefen(einstellungen)
        modus = modus if modus in turnier.MODI else "ko"
        spieler = self._spieler_aus(eintraege or [], turnier.MAX_SPIELER)
        lo, hi = turnier.GRENZEN[modus]
        if not lo <= len(spieler) <= hi:
            raise _fehler("tournament_players", min=str(lo), max=str(hi))
        teilnehmer = [s["eintrag"] for s in spieler]
        self.daten["letzte"] = {**e, "spieler": teilnehmer}
        self.daten["turnier"] = {
            "id": uuid.uuid4().hex[:8],
            "beginn": dt_util.now().isoformat(),
            "teilnehmer": teilnehmer,
            "namen": [s["name"] for s in spieler],
            "einstellungen": {k: e[k] for k in EINSTELLUNGEN if k != "spieler"},
            "ergebnisse": {},
            "modus": modus,
            "legs": {},
        }
        for le in self.ablage.alle():
            if le is not self and le.spiel and le.spiel.get("turnier") and le.spiel["phase"] != "beendet":
                le.spiel.pop("turnier")  # a match of an old tournament on another board: it is a normal game now
        await self.turnier_weiter()
        # several boards: the next matches start at once on the other free boards that are on
        for le in self.ablage.alle():
            if le is not self and le.frei() and le.zustand.online:
                try:
                    await le.turnier_weiter()
                except ServiceValidationError:
                    break

    async def turnier_weiter(self) -> None:
        """Nächstes offenes Match des Turniers starten."""
        t = self.daten.get("turnier")
        if not t:
            raise _fehler("no_tournament")
        if self.spiel and self.spiel.get("turnier") and self.spiel["phase"] != "beendet":
            return  # this board still plays its match
        n = turnier.naechstes_match(t, set(self.ablage.belegt(t["id"])))
        if n is None:
            raise _fehler("tournament_over")
        k, a, b = n
        await self.starten([t["teilnehmer"][a], t["teilnehmer"][b]], t["einstellungen"], {"id": t["id"], "k": k, "t": [a, b]})

    def frei(self) -> bool:
        """No game on this board, or the last one is over."""
        return not self.spiel or self.spiel["phase"] == "beendet"

    async def turnier_abbrechen(self) -> None:
        self.daten["turnier"] = None
        for le in self.ablage.alle() or [self]:
            if le.spiel and le.spiel.get("turnier") and le.spiel["phase"] != "beendet":
                le.spiel.pop("turnier")
        self._speichern()
        self._melden()

    def _turnier_ergebnis(self, sp: dict[str, Any], gewinner: int | None) -> None:
        """Sieger eines Turnier-Matches eintragen (gewinner None = wieder herausnehmen)."""
        ref, t = sp.get("turnier"), self.daten.get("turnier")
        if not ref or not t or t["id"] != ref["id"]:
            return
        schluessel = _ref_schluessel(ref)
        if gewinner is None:
            t["ergebnisse"].pop(schluessel, None)
            t.get("legs", {}).pop(schluessel, None)
            t.pop("ende", None)
            return
        t["ergebnisse"][schluessel] = ref["t"][gewinner]
        spieler = (self.stand or {}).get("spieler") or []
        if len(spieler) == 2:  # legs (or sets) of both, for the league table
            zaehlen = "sets" if int(sp["einstellungen"].get("sets") or 0) else "legs"
            t.setdefault("legs", {})[schluessel] = [int(spieler[i].get(zaehlen) or 0) for i in (0, 1)]
        ch = turnier.champion(t)
        if ch is not None:
            t["ende"] = dt_util.now().isoformat()
            self._ereignis("tournament_won", {"player": t["namen"][ch]})

    async def abbrechen(self) -> None:
        self._bot_stoppen()
        self.eigen["spiel"] = None
        self._neu_rechnen()

    async def weiter(self) -> None:
        sp = self.spiel
        if not sp:
            raise _fehler("no_game")
        if sp["phase"] == "bulloff":
            sp["bulloff"].append({"f": "M", "q": "hand"})
            if len(sp["bulloff"]) >= len(self._bo_werfer(sp)):
                self._bulloff_auswerten()
            self._neu_rechnen()
            return
        self._bot_stoppen()
        wartet = sp.get("bo_ziehen") and not any(z["d"] for z in sp["aufnahmen"])
        await self._board_leeren()
        if wartet:
            self._neu_rechnen()  # nur das Warten nach dem Bull-Off beenden, keine Aufnahme überspringen
            return
        self._aufnahme_schliessen()

    async def rueckgaengig(self) -> None:
        sp = self.spiel
        if not sp:
            raise _fehler("no_game")
        self._bot_stoppen()
        self._gesehen = len((self.zustand.data or {}).get("wuerfe") or [])
        if sp["phase"] == "bulloff":
            if sp["bulloff"]:
                sp["bulloff"].pop()
            elif sp.get("bo_alt"):
                alt = sp["bo_alt"].pop()
                sp["bo_werfer"] = alt["werfer"]
                sp["bulloff"] = alt["darts"][:-1]
            self._neu_rechnen()
            return
        if sp["phase"] == "beendet":
            self._wieder_oeffnen()
        auf = sp["aufnahmen"]
        while auf and not auf[-1]["d"]:
            auf.pop()
        if auf:
            auf[-1]["zu"] = False
            auf[-1]["d"].pop()
        elif sp.get("bulloff_sieger") is not None:
            sp["phase"] = "bulloff"
            sp["bulloff"].pop()
            sp["reihenfolge"] = list(range(len(sp["spieler"])))
            sp.pop("bulloff_sieger", None)
            sp.pop("bo_ziehen", None)
        self._neu_rechnen()

    def _wieder_oeffnen(self) -> None:
        """Ein beendetes Spiel geht weiter: Verlauf und Statistik ohne es."""
        sp = self._laufend
        sp["phase"] = "laeuft"
        sp.pop("ende", None)
        verlauf = self.daten.get("verlauf", [])
        weg = next((i for i, v in enumerate(verlauf) if v.get("id") == sp["id"]), 0 if verlauf and "id" not in verlauf[0] else None)
        if weg is not None:
            self.daten["verlauf"] = verlauf[:weg] + verlauf[weg + 1:]
        self._statistik_abziehen()
        self._turnier_ergebnis(sp, None)

    def _statistik_abziehen(self) -> None:
        """Rückgängig nach Spielende: Gesamtstatistik wieder abziehen (Bestwerte bleiben)."""
        st = spielarten.auswerten(self._laufend)
        auswertung.nachtragen(self.daten, self._laufend, st, -1, dt_util.now().date())
        if st["art"] != "x01":
            self._art_statistik(st, -1)
            return
        for k, s in enumerate(self._laufend["spieler"]):
            ges = self.daten["statistik"].get(s.get("id") or "")
            if not ges:
                continue
            roh = st["statistik"][k]
            for f in STAT_FELDER:
                ges[f] = max(0, ges.get(f, 0) - roh[f])
            ges["spiele"] = max(0, ges.get("spiele", 0) - 1)
            if k == st["gewinner"]:
                ges["siege"] = max(0, ges.get("siege", 0) - 1)

    def lichtstand(self) -> str | None:
        """For the lights: "frei" = throw, "ziehen" = the visit is over or it is the bot's turn, None = no game."""
        sp = self.spiel
        if not sp or sp["phase"] not in ("laeuft", "bulloff"):
            return None
        d = self.zustand.data or {}
        fertig = bool(self.stand and (self.stand["aufnahme"]["fertig"] or self.stand["leg_gewinner"] is not None))
        zieht = str(d.get("status") or "").lower().startswith("takeout") or len(d.get("wuerfe") or []) >= 3
        return "ziehen" if fertig or zieht or sp.get("bo_ziehen") or self._ist_bot_dran() else "frei"

    async def wurf_aendern(self, aufnahme: int | None, dart: int, feld: str, ort: tuple[float, float] | None = None, gefallen: bool = False) -> None:
        """`ort`: where the dart really is (1 = outer edge of the double ring); the field follows from it.

        `gefallen`: the dart fell out and does not count; the miss that the board saw in the falling dart is no throw."""
        if ort:
            feld = x01.feld_an(ort[0] * x01.R_D2, ort[1] * x01.R_D2)
        sp = self.spiel
        # ein Smart-Training lässt sich auch nach dem letzten Dart noch korrigieren
        fertig = bool(sp and sp["phase"] == "beendet" and sp["einstellungen"].get("spiel") == "smart")
        if not sp or (sp["phase"] not in ("laeuft", "bulloff") and not fertig):
            raise _fehler("no_game")
        feld = (feld or "").upper().strip()
        feld = {"25": "S25", "50": "D25", "BULL": "D25", "MISS": "M", "0": "M"}.get(feld, feld)
        if feld and not x01.feld_ok(feld):
            raise _fehler("unknown_field", field=feld)
        if sp["phase"] == "bulloff":
            if 0 <= dart < len(sp["bulloff"]) and feld:
                sp["bulloff"][dart] = {"f": feld, "q": "hand"}
            elif dart == len(sp["bulloff"]) and feld and not self._ist_bot_dran():
                # ohne Board: Bull-Off-Dart von Hand eintragen
                self._dart_annehmen({"f": feld, "q": "hand"}, vom_board=False)
            self._neu_rechnen()
            return
        self._bot_stoppen()
        if aufnahme is None or aufnahme < 0:
            aufn = self._offene_aufnahme()
        else:
            if aufnahme >= len(sp["aufnahmen"]):
                raise _fehler("unknown_visit")
            aufn = sp["aufnahmen"][aufnahme]
        if fertig:
            self._wieder_oeffnen()
        if gefallen:
            self.zustand.protokoll.dazu("fell_out", dart=dart + 1, throws=[d["f"] for d in aufn["d"]])
            falscher = next((k for k in range(dart + 1, len(aufn["d"])) if aufn["d"][k]["f"] == "M" and aufn["d"][k].get("q") == "board"), None)
            if falscher is not None:
                aufn["d"].pop(falscher)
        neu = {"f": feld, "q": "hand"} | ({"x": _rund(ort[0]), "y": _rund(ort[1])} if ort else {})
        if not feld:
            if dart < len(aufn["d"]):
                aufn["d"].pop(dart)
        elif dart < len(aufn["d"]):
            aufn["d"][dart] = neu
        elif len(aufn["d"]) < 3:
            aufn["d"].append(neu)
        self._neu_rechnen()

    async def aufnahme_eintragen(self, name: str | None, punkte: int) -> None:
        """Enter a whole visit by its score (voice: "Alex has 140"); the darts are made up to fit."""
        sp, st = self.spiel, self.stand
        if not sp or sp["phase"] != "laeuft" or not st or st.get("gewinner") is not None:
            raise _fehler("no_game")
        if st.get("art", "x01") != "x01":
            raise _fehler("score_x01_only")
        wer = st["spieler"][st["am_zug"]]
        if wer.get("bot") or wer.get("werfer_bot") or (name and name.strip().lower() not in (str(wer["name"]).lower(), str(wer.get("werfer") or "").lower())):
            raise _fehler("not_your_turn", player=str(wer.get("werfer") or wer["name"]))
        rest = int(wer.get("rest") or 0)
        if punkte == rest:
            darts = x01.weg(punkte, 3, sp["einstellungen"]["auswurf"]) or x01.weg(punkte, 3, "straight")
        else:
            darts = x01.weg(punkte, 3, "straight") if punkte else []
            if darts is not None:
                darts = darts + ["M"] * (3 - len(darts))
        if darts is None or not 0 <= punkte <= 180:
            raise _fehler("invalid_score", score=str(punkte))
        self._bot_stoppen()
        self._offene_aufnahme()["d"] = [{"f": f, "q": "hand"} for f in darts]
        self._neu_rechnen()
        await self._board_leeren()
        self._aufnahme_schliessen()

    # Spieler

    async def spieler_anlegen(self, name: str) -> str:
        name = (name or "").strip()[:20]
        if not name:
            raise _fehler("name_missing")
        if any(s["name"].lower() == name.lower() for s in self.daten["spieler"]):
            raise _fehler("name_exists", name=name)
        sid = uuid.uuid4().hex[:8]
        self.daten["spieler"].append({"id": sid, "name": name, "seit": dt_util.now().date().isoformat()})
        self._speichern()
        self._melden()
        return sid

    async def spieler_aendern(self, sid: str, name: str | None, loeschen: bool) -> None:
        liste = self.daten["spieler"]
        s = next((s for s in liste if s["id"] == sid), None)
        if not s:
            raise _fehler("player_not_found")
        if loeschen:
            liste.remove(s)
            self.daten["statistik"].pop(sid, None)
            self.daten.get("profil", {}).pop(sid, None)
        elif name and name.strip():
            s["name"] = name.strip()[:20]
        self._speichern()
        self._melden()

    async def statistik_loeschen(self, sid: str | None, verlauf: bool) -> None:
        if sid:
            self.daten["statistik"].pop(sid, None)
            self.daten.get("profil", {}).pop(sid, None)
        else:
            self.daten["statistik"] = {}
            self.daten["profil"] = {}
        if verlauf:
            self.daten["verlauf"] = []
        self._speichern()
        self._melden()

    # ---------- Für die Sensoren ----------

    def phase(self) -> str:
        sp = self.spiel
        if not sp:
            return "idle"
        return {"bulloff": "bull_off", "laeuft": "running", "beendet": "finished"}[sp["phase"]]

    def spiel_attribute(self) -> dict[str, Any]:
        sp = self.spiel
        t = self.daten.get("turnier")
        ref = (sp or {}).get("turnier")
        tur = turnier.ansicht(t, _ref_schluessel(ref) if ref and ref["id"] == t["id"] else None,
                              self.ablage.belegt(t["id"]) if len(self.ablage.leiter) > 1 else None) if t else None
        if not sp:
            return {"quelle": "HA", "turnier": tur} if tur else {"quelle": "HA"}
        a: dict[str, Any] = {
            "quelle": "HA",
            "id": sp["id"],
            "phase": sp["phase"],
            "modus": modus_in(modus_text(sp["einstellungen"]), self.hass.config.language),
            "einstellungen": sp["einstellungen"],
            "beginn": sp["beginn"],
        }
        if tur:
            a["turnier"] = tur
        # nach dem Bull-Off steht das Ergebnis noch da, bis der erste Dart fliegt
        entschieden = sp["phase"] == "laeuft" and sp.get("bulloff_sieger") is not None and not any(z["d"] or z.get("zu") for z in sp["aufnahmen"])
        if sp["phase"] == "bulloff" or entschieden:
            k, w = len(sp["bulloff"]), self._bo_werfer(sp)
            liste = []
            for i, s in enumerate(sp["spieler"]):
                j = w.index(i) if i in w else None
                d = sp["bulloff"][j] if j is not None and j < k else None
                liste.append({"name": s["name"], "bot": s.get("bot"), "dart": d, "raus": j is None,
                              "werfer": s["team"][0]["name"] if s.get("team") else None,
                              "abstand": round(x01.bull_abstand(d) * 170) if d else None})
            a["bulloff"] = liste
            if entschieden:
                a["bulloff_sieger"] = sp["bulloff_sieger"]
                a["bulloff_ziehen"] = bool(sp.get("bo_ziehen"))
        if sp["phase"] == "bulloff":
            a["am_zug"] = w[min(k, len(w) - 1)]
            a["gleichstand"] = len(sp.get("bo_alt") or [])
            a["spieler"] = [{"name": s["name"], "bot": s.get("bot"), "rest": int(sp["einstellungen"]["startwert"]), "legs": 0, "sets": 0}
                            for s in sp["spieler"]]
            return a
        st = self.stand or {}
        a.update({k: st.get(k) for k in ("am_zug", "aufnahme", "weg", "spieler", "gewinner", "leg_gewinner", "leg", "set", "ansage", "ansage_id",
                                         "art", "zahlen", "verdeckt", "runden", "ziel")})
        a["reihenfolge"] = sp["reihenfolge"]
        a["bot_wirft"] = bool(self._bot_aufgabe and not self._bot_aufgabe.done())
        a["aufnahmen"] = len(sp["aufnahmen"])
        a["verlauf"] = (st.get("verlauf") or [])[-30:]
        if sp.get("ende"):
            a["ende"] = sp["ende"]
        return a

    def spieler_attribute(self) -> dict[str, Any]:
        liste = []
        heute = dt_util.now().date()
        for s in self.daten["spieler"]:
            g = self.daten["statistik"].get(s["id"], {})
            pr = self.daten.get("profil", {}).get(s["id"], {})
            aktuell, beste = auswertung.serie(pr.get("tage") or [], heute)
            liste.append({
                "id": s["id"],
                "name": s["name"],
                "spiele": g.get("spiele", 0),
                "siege": g.get("siege", 0),
                "avg": round(g["punkte"] / g["darts"] * 3, 2) if g.get("darts") else 0,
                "f9": round(g["f9p"] / g["f9d"] * 3, 2) if g.get("f9d") else 0,
                "quote": round(g["treffer"] / g["versuche"] * 100, 1) if g.get("versuche") else 0,
                "darts": g.get("darts", 0),
                "legs": g.get("legs", 0),
                "hoechste": g.get("hoechste", 0),
                "finish": g.get("finish", 0),
                "bestes_leg": g.get("bestes_leg", 0),
                "bester_avg": g.get("bester_avg", 0),
                "n180": g.get("n180", 0), "n140": g.get("n140", 0), "n100": g.get("n100", 0),
                "arten": g.get("arten", {}),
                "elo": round(pr.get("elo", auswertung.ELO_START)),
                "serie": aktuell, "beste_serie": beste,
                "felder": pr.get("felder", {}),
                "xy": pr.get("xy", []),
                "trend": [[e["art"], e["w"], e["s"]] for e in (pr.get("trend") or [])[-30:]],
                "gegen": pr.get("gegen", {}),
                "abzeichen": auswertung.abzeichen(g, pr, beste),
            })
        tv = self.eigen.get("tv") or {}
        return {"spieler": liste, "verlauf": [{**v, "modus": modus_in(v.get("modus"), self.hass.config.language)} for v in self.daten.get("verlauf", [])[:20]], "letzte": self.daten.get("letzte"),
                "strom": self.eigen.get("strom") or {},
                "tv": {"geraete": tv.get("geraete") or [], "auto": bool(tv.get("auto")),
                       "brett": bool(tv.get("brett")), "ansicht": tv.get("ansicht") or "camera_1", "alle": bool(tv.get("alle")),
                       "effekte": tv.get("effekte") or "voll"},
                "board": self.name(), "boards": len(self.ablage.leiter),
                "clips": self.clips_info() if self.clips_info else {},
                "pixel": self.pixel_info() if self.pixel_info else {}}

    def einstellung_gespeichert(self) -> None:
        """A setting of another part (e.g. the TV page) changed: store it and update the sensors."""
        self._speichern()
        self._melden()

    async def strom_setzen(self, werte: dict[str, str]) -> None:
        """Steckdose des Board-PCs für alle DartNest-Karten, optional mit Leistungsmesser,
        eigenem Ein-/Ausschalten (z. B. Skript, das den PC erst herunterfährt) und PC-online-Sensor."""
        self.eigen["strom"] = {k: v for k, v in werte.items() if v}
        self._speichern()
        self._melden()


def _ref_schluessel(ref: dict[str, Any]) -> str:
    """Schlüssel des Turnier-Matches (vor 1.26 als Runde/Match gespeichert)."""
    return str(ref.get("k") or f"{ref['r']}-{ref['m']}")


async def _pause(sekunden: float) -> None:
    """Wait (own function so tests can skip the bot's pauses)."""
    await asyncio.sleep(sekunden)


def _rund(v: Any) -> Any:
    return round(v, 3) if isinstance(v, (int, float)) else None


ART_NAMEN = {"cricket": "Cricket", "wild_mouse": "Wild Mouse", "mickey": "Mickey Mouse",
             "atc": "Rund um die Uhr", "bobs27": "Bob's 27", "doppel": "Doppel-Training", "checkout121": "121 Checkout",
             "checkout": "Jedes Finish", "catch40": "Catch 40", "jdc": "JDC Challenge", "singles": "Singles-Training", "smart": "Smart-Training",
             "highscore": "Count-Up", "shanghai": "Shanghai", "killer": "Killer", "halve_it": "Halve-It", "golf": "Golf", "baseball": "Baseball",
             "bermuda": "Bermuda", "rtw": "Rund um die Welt", "gotcha": "Gotcha", "nine_lives": "Neun Leben", "football": "Fußball", "scram": "Scram"}


# The stored text is German (also in games saved by older versions); it is translated when it is shown
MODUS_EN = tuple((re.compile(muster), ersatz) for muster, ersatz in (
    (r"^Rund um die Uhr\b", "Around the Clock"), (r"^Rund um die Welt\b", "Round the World"), (r"^Doppel-Training\b", "Doubles"),
    (r"^(?:Jedes Finish|Checkout-Training)\b", "Every finish"), (r"^Singles-Training\b", "Singles training"), (r"^Smart-Training\b", "Smart training"),
    (r"^Neun Leben\b", "Nine Lives"), (r"^Fußball\b", "Football"),
    (r"\bOhne Punkte\b", "No score"), (r"\bZufall\b", "Random"), (r"\bVerdeckt\b", "Hidden"), (r"(\d+) Tore\b", r"\1 goals"),
    (r"\bErster bis (\d+) Sets à (\d+) Legs\b", r"First to \1 sets of \2 legs"),
    (r"\bErster bis (\d+) Legs\b", r"First to \1 legs"), (r"\bErster bis (\d+) Leg\b", r"First to \1 leg"),
))


def modus_in(text: str | None, sprache: str | None) -> str:
    """The stored mode text in the language of Home Assistant (German or English)."""
    text = text or ""
    if (sprache or "").lower().startswith("de"):
        return text
    for muster, ersatz in MODUS_EN:
        text = muster.sub(ersatz, text)
    return text


def modus_text(e: dict[str, Any]) -> str:
    art = e.get("spiel") or "x01"
    if art != "x01":
        teile = [ART_NAMEN.get(art, art)]
        if art == "cricket":
            teile += [{"cut_throat": "Cut-Throat", "no_score": "Ohne Punkte"}.get(e.get("variante") or "", "Standard")]
            if e.get("zahlen") in ("tactics", "random", "hidden"):
                teile.append({"tactics": "Tactics", "random": "Zufall", "hidden": "Verdeckt"}[e["zahlen"]])
        if art == "gotcha":
            teile.append(str(e.get("zielwert") or 301))
        if art == "football":
            teile.append(f"{e.get('zielwert') or 10} Tore")
        if int(e.get("legs") or 1) > 1:
            teile.append(f"Erster bis {e['legs']} Legs")
        return " · ".join(teile)
    teile = [str(e["startwert"])]
    if e["einwurf"] != "straight":
        teile.append({"double": "Double In", "master": "Master In"}[e["einwurf"]])
    teile.append({"straight": "Straight Out", "double": "Double Out", "master": "Master Out"}[e["auswurf"]])
    if e.get("sets"):
        teile.append(f"Erster bis {e['sets']} Sets à {e['legs']} Legs")
    else:
        teile.append(f"Erster bis {e['legs']} Leg" + ("s" if int(e["legs"]) > 1 else ""))
    return " · ".join(teile)
