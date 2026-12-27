"""Smart-Training: Ziele, Punkte, Aufgabenwahl und Auswertung (ohne Home Assistant).

Das Training gibt bei jedem Dart das Ziel vor. Damit ist nicht nur bekannt, wo ein Dart
steckt, sondern auch, wohin er sollte. Gespeichert werden je Spieler die letzten
Trainings (`profil["smart"]`); beim Spielstart wird daraus die `basis` berechnet und im
Spiel abgelegt, damit das Spiel beim erneuten Durchrechnen immer gleich verläuft.

Ziele: "S20" = die ganze 20 (Single, Double oder Triple), "T20", "D16" und "B" (Bull und 25).
"""

from __future__ import annotations

from datetime import date
import math
from typing import Any

from . import x01

AUFNAHMEN_JE_BLOCK = 3
DARTS_JE_BLOCK = AUFNAHMEN_JE_BLOCK * 3
BLOECKE_STANDARD = 6
MAX_SITZUNGEN = 60
VERGESSEN = 0.85  # ein älteres Training zählt je Sitzung weniger
VORWISSEN = 9  # so viele Darts wiegt die Annahme, solange kaum Würfe da sind
TRIPLE_AB = 0.55  # Trefferquote auf die ganze Zahl, ab der das Triple dazukommt

ZAHLEN = (20, 19, 18, 17, 16, 15)
DOPPEL = ("D20", "D16", "D8", "D10", "D12", "D18")
EINMESSEN = ("S20", "S19", "S18", "D20", "S17", "B", "S16", "S15", "D16", "T20", "D8", "T19")
# Annahme für neue Spieler: Punkte je Dart
ANNAHME = {"S": 0.35, "T": 0.45, "D": 0.40, "B": 0.25}
ABLAUF = ("schwach", "stark", "doppel", "schwach", "wenig", "bull", "schwach", "stark", "doppel")
MAX_ABWEICHUNG = 90.0  # mm; weiter weg war es ein Ausrutscher und keine Richtung


def punkte(ziel: str, feld: str) -> tuple[int, bool]:
    """(Punkte, getroffen) eines Darts auf `feld`, wenn `ziel` gefordert war."""
    if not feld or feld == "M":
        return 0, False
    if ziel == "B":
        return {"D25": (3, True), "S25": (2, True)}.get(feld, (0, False))
    if feld[1:] != ziel[1:]:
        return 0, False
    if ziel[0] == "S":
        return 1, True
    return (3, True) if feld[0] == ziel[0] else (1, False)


def hoechstens(ziel: str) -> int:
    """Die meisten Punkte, die ein Block auf dieses Ziel bringt."""
    return DARTS_JE_BLOCK * (1 if ziel[0] == "S" else 3)


def basis(profil: dict[str, Any]) -> dict[str, Any]:
    """Was das Training über einen Spieler weiß: je Ziel Darts und Punkte (Neues zählt mehr), letzte Quote, Rekord."""
    werte: dict[str, list[float]] = {}
    letzte: dict[str, float] = {}
    rekord: dict[str, int] = {}
    sitzungen = profil.get("smart") or []
    for alter, s in enumerate(reversed(sitzungen)):
        gewicht = VERGESSEN**alter
        for z, (darts, pkt, best) in s["z"].items():
            w = werte.setdefault(z, [0.0, 0.0])
            w[0] += darts * gewicht
            w[1] += pkt * gewicht
            if darts:
                letzte.setdefault(z, round(pkt / darts, 3))
            rekord[z] = max(rekord.get(z, 0), best)
    return {"werte": {z: [round(d, 2), round(p, 2)] for z, (d, p) in werte.items()}, "letzte": letzte, "rekord": rekord, "anzahl": len(sitzungen)}


def nachtragen(profil: dict[str, Any], spiel_id: str, smart: dict[str, Any], vorzeichen: int, heute: date) -> None:
    """Ein beendetes Training merken (+1) oder nach Rückgängig wieder vergessen (-1)."""
    liste = [s for s in profil.get("smart") or [] if s["id"] != spiel_id]
    if vorzeichen > 0:
        liste.append({"id": spiel_id, "t": heute.isoformat(), "s": smart["summe"], "b": smart["von"],
                      "z": {z["z"]: [z["d"], z["p"], z["best"]] for z in smart.get("ziele") or []}})
    profil["smart"] = liste[-MAX_SITZUNGEN:]


class Plan:
    """Wählt die Aufgaben eines Spielers und zählt mit."""

    def __init__(self, grundlage: dict[str, Any] | None, bloecke: int) -> None:
        b = grundlage or {}
        self.werte: dict[str, list[float]] = {z: list(w) for z, w in (b.get("werte") or {}).items()}
        self.letzte: dict[str, float] = b.get("letzte") or {}
        self.rekord: dict[str, int] = dict(b.get("rekord") or {})
        self.neu = not self.werte
        self.von = bloecke
        self.bloecke: list[dict[str, Any]] = []
        self.falsch: dict[str, dict[str, int]] = {}
        self.dx: list[float] = []
        self.dy: list[float] = []
        self._naechster()

    @property
    def block(self) -> dict[str, Any]:
        return self.bloecke[-1]

    # ---------- Aufgabenwahl ----------

    def quote(self, z: str) -> float:
        """Erwartete Punkte je Dart auf ein Ziel."""
        darts, pkt = self.werte.get(z, (0.0, 0.0))
        return (VORWISSEN * ANNAHME[z[0]] + pkt) / (VORWISSEN + darts)

    def _staerke(self, z: str) -> float:
        return self.quote(z) / ANNAHME[z[0]]

    def zahlen(self) -> list[str]:
        """Die Zahlen, bei sicheren Zahlen ihr Triple."""
        aus = []
        for n in ZAHLEN:
            s = f"S{n}"
            sicher = self.werte.get(s, (0.0, 0.0))[0] >= DARTS_JE_BLOCK / 2 and self.quote(s) >= TRIPLE_AB
            aus.append(f"T{n}" if sicher else s)
        return aus

    def _frei(self, ziele: list[str]) -> list[str]:
        """Ohne die letzten beiden Aufgaben und ohne alles, was schon zweimal dran war."""
        letzte = {b["z"][1:] or "B" for b in self.bloecke[-2:]}
        alle = [b["z"] for b in self.bloecke]
        frei = [z for z in ziele if (z[1:] or "B") not in letzte and alle.count(z) < 2]
        return frei or ziele

    def _waehlen(self) -> tuple[str, str]:
        nr = len(self.bloecke)
        if self.neu:
            return EINMESSEN[nr % len(EINMESSEN)], "einmessen"
        if nr == self.von - 1 and nr >= 3:
            # zum Schluss noch einmal, was in diesem Training am schlechtesten lief
            offen = [b for b in self.bloecke[:-1] if b["s"] < 3]
            if offen:
                return min(offen, key=lambda b: (b["s"], b["p"] / b["soll"]))["z"], "revanche"
        art = ABLAUF[nr % len(ABLAUF)]
        if art == "bull":
            return "B", "bull"
        if art == "doppel":
            return min(self._frei(list(DOPPEL)), key=lambda z: self.werte.get(z, (0.0, 0.0))[0]), "doppel"
        ziele = self._frei(self.zahlen())
        if art == "stark":
            return max(ziele, key=self._staerke), "stark"
        if art == "wenig":
            return min(ziele, key=lambda z: self.werte.get(z, (0.0, 0.0))[0]), "wenig"
        return min(ziele, key=self._staerke), "schwach"

    def _naechster(self) -> None:
        z, grund = self._waehlen()
        soll = max(1 if z == "B" else 2, min(round(self.quote(z) * DARTS_JE_BLOCK + 0.25), hoechstens(z)))
        self.bloecke.append({"z": z, "grund": grund, "soll": soll, "drei": min(max(soll + 1, math.ceil(soll * 1.5)), hoechstens(z)),
                             "p": 0, "t": 0, "a": 0, "s": None, "rekord": False, "w": []})

    # ---------- Würfe ----------

    def dart(self, feld: str, wurf: dict[str, Any]) -> int:
        b = self.block
        pkt, getroffen = punkte(b["z"], feld)
        b["p"] += pkt
        b["t"] += getroffen
        b["w"].append([feld, pkt])
        if not pkt and feld != "M":
            nachbarn = self.falsch.setdefault(b["z"], {})
            nachbarn[feld[1:]] = nachbarn.get(feld[1:], 0) + 1
        self._abweichung(b["z"], wurf)
        return pkt

    def _abweichung(self, ziel: str, wurf: dict[str, Any]) -> None:
        x, y = wurf.get("x"), wurf.get("y")
        if wurf.get("q") != "board" or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return
        zx, zy = x01.zielpunkt("D25" if ziel == "B" else ziel)
        dx, dy = x * x01.R_D2 - zx, y * x01.R_D2 - zy
        if ziel[0] == "S":
            # Auf eine ganze Zahl zielt jeder in eine andere Höhe: nur quer zur Zahl zählt, und nur bei den Zahlen oben und unten
            w = math.radians(x01.ORDER.index(int(ziel[1:])) * 18)
            if abs(math.cos(w)) < 0.8:
                return
            quer = (dx * math.cos(w) - dy * math.sin(w)) * math.copysign(1, math.cos(w))
            if abs(quer) <= MAX_ABWEICHUNG:
                self.dx.append(quer)
        elif math.hypot(dx, dy) <= MAX_ABWEICHUNG:
            self.dx.append(dx)
            self.dy.append(dy)

    def aufnahme_ende(self, weiter: bool) -> dict[str, Any] | None:
        """Eine Aufnahme ist vorbei. Gibt den Block zurück, wenn er damit fertig ist."""
        b = self.block
        b["a"] += 1
        # nicht erkannte Darts zählen als daneben; das leere Feld unterscheidet sie von einem "M"
        b["w"] += [["", 0]] * (b["a"] * 3 - len(b["w"]))
        if b["a"] < AUFNAHMEN_JE_BLOCK:
            return None
        b["s"] = 3 if b["p"] >= b["drei"] else 2 if b["p"] >= b["soll"] else 1 if b["p"] >= math.ceil(b["soll"] / 2) else 0
        alt = self.rekord.get(b["z"])
        b["rekord"] = alt is not None and b["p"] > alt
        self.rekord[b["z"]] = max(alt or 0, b["p"])
        w = self.werte.setdefault(b["z"], [0.0, 0.0])
        w[0] += DARTS_JE_BLOCK
        w[1] += b["p"]
        if weiter:
            self._naechster()
        return b

    # ---------- Auswertung ----------

    def ziele(self) -> list[dict[str, Any]]:
        """Je Ziel dieses Trainings: Darts, Punkte, Treffer, Quote vom letzten Mal, häufigstes falsches Feld, Doppel und Triple unter den Treffern."""
        aus: dict[str, dict[str, Any]] = {}
        for b in self.bloecke:
            if b["s"] is None:
                continue
            z = aus.setdefault(b["z"], {"z": b["z"], "d": 0, "p": 0, "t": 0, "best": 0, "rekord": False, "vorher": self.letzte.get(b["z"]), "oft": None, "ringe": {"D": 0, "T": 0}})
            z["d"] += DARTS_JE_BLOCK
            z["p"] += b["p"]
            z["t"] += b["t"]
            z["best"] = max(z["best"], b["p"])
            for feld, pkt in b["w"]:
                if pkt and feld[0] in z["ringe"]:
                    z["ringe"][feld[0]] += 1
            z["rekord"] = z["rekord"] or b["rekord"]
        for z in aus.values():
            falsch = self.falsch.get(z["z"]) or {}
            if falsch:
                feld, anzahl = max(falsch.items(), key=lambda f: f[1])
                if anzahl >= max(2, z["d"] * 0.2):
                    z["oft"] = [feld, anzahl]
        return list(aus.values())

    def richtung(self) -> list[int]:
        """Mittlere Abweichung in mm [rechts, oben]; 0, solange sie nicht eindeutig ist."""
        return [_eindeutig(self.dx), _eindeutig(self.dy)]

    def tipp(self) -> str:
        """Woran es sich als Nächstes am meisten lohnt zu arbeiten."""
        return min(self.zahlen(), key=self._staerke)


def _eindeutig(werte: list[float]) -> int:
    n = len(werte)
    if n < 12:
        return 0
    mittel = sum(werte) / n
    fehler = math.sqrt(sum((w - mittel) ** 2 for w in werte) / (n - 1) / n)
    return round(mittel) if abs(mittel) > max(6.0, 2 * fehler) else 0
