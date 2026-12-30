"""Smart-Training: Ziele, Punkte, Aufgabenwahl und Auswertung (ohne Home Assistant).

Das Training gibt bei jedem Dart das Ziel vor. Damit ist nicht nur bekannt, wo ein Dart
steckt, sondern auch, wohin er sollte. Gespeichert werden je Spieler die letzten
Trainings (`profil["smart"]`); beim Spielstart wird daraus die `basis` berechnet und im
Spiel abgelegt, damit das Spiel beim erneuten Durchrechnen immer gleich verläuft.

Ziele: "S20" = die ganze 20 (Single, Double oder Triple), "E20" = nur das Single, "T20", "D16" und "B" (Bull und 25).

Stufen: erst die ganze Zahl, dann nur ihr Single, dann ihr Triple. Bei Triple und Doppel zählt der Rest der Zahl
anfangs einen Punkt; wer den Ring oft genug trifft, kommt in die Stufe "genau", in der nur noch
der Ring zählt. Sie gilt für alle Triple oder alle Doppel und wird nur beim Start eines Trainings
gewechselt, damit sie am Ende des vorigen angekündigt werden kann. Gespeichert wird sie als "T20!".

Ein Triple von T7 bis T20 kommt im normalen Training jedes zweite Mal dran, im langen immer, egal in welcher Stufe die
Zahl ist. T20, T19 und T18 kommen doppelt so oft wie die anderen.

Schnellrunde: ein bis drei Aufgaben je Training, in denen jeder Dart ein anderes Ziel hat, für alle Spieler dieselben. Jeder
Treffer zählt einen Punkt. Ihr Ziel heißt "schnell", die neun einzelnen stehen in `ziele`.

Checkout zum Schluss (auf Wunsch): eine zusätzliche Aufgabe mit dem Ziel "aus", Double Out. Das Finish setzt sich aus den
Zahlen und dem Doppel dieses Trainings zusammen und wird gespielt, bis es geschafft ist (höchstens AUS_AUFNAHMEN).
Sein Bereich richtet sich nach dem Spieler und wandert mit jedem schnellen Checkout nach oben, sonst nach unten.
In Trainings von früher (ohne `auslauf`) ist es ein zufälliges Finish mit drei Aufnahmen.

Für die Statistik merkt sich jedes Training, wo die Darts auf jedes Ziel gelandet sind ("w") und was in den
Schnellrunden auf die einzelnen Ziele getroffen wurde ("q").
"""

from __future__ import annotations

from datetime import date
import math
import random
from typing import Any

from . import x01

AUFNAHMEN_JE_BLOCK = 3
DARTS_JE_BLOCK = AUFNAHMEN_JE_BLOCK * 3
BLOECKE_STANDARD = 6
MAX_SITZUNGEN = 300
MAX_POSITIONEN = 100  # in so vielen der neuesten Trainings bleiben auch die Positionen der Darts
VERGESSEN = 0.85  # ein älteres Training zählt je Sitzung weniger
VORWISSEN = 9  # so viele Darts wiegt die Annahme, solange kaum Würfe da sind
WEITER_AB = {"S": 0.55, "E": 0.50}  # Trefferquote, ab der die nächste Stufe einer Zahl kommt
WEITER_DARTS = 13  # so viele Darts müssen dafür mindestens zählen, also mehr als eine Aufgabe
RINGE = ("T", "D")
GENAU_AB = 0.20  # Trefferquote auf den Ring, ab der nur noch der Ring zählt
GENAU_BIS = 0.10  # erst darunter geht es wieder zurück
GENAU_DARTS = 27  # so viele Darts müssen dafür mindestens zählen

STAT_DARTS = 18  # ab so vielen Darts wird eine Zahl eingestuft
STAT_ABSTAND = 0.03  # so weit muss sie dafür vom Schnitt des Spielers weg sein

ZAHLEN = (20, 19, 18, 17, 16, 15)
DOPPEL = ("D20", "D16", "D8", "D10", "D12", "D18")
TRIPLE = tuple(f"T{n}" for n in range(20, 6, -1))  # kommen auch dran, bevor der Spieler bei der Zahl so weit ist
TRIPLE_WICHTIG = TRIPLE[:3]  # doppelt so oft wie die anderen
EINMESSEN = ("S20", "S19", "S18", "D20", "S17", "B", "S16", "S15", "D16", "T20", "D8", "T19")
# Annahme für neue Spieler: Punkte je Dart
ANNAHME = {"S": 0.35, "E": 0.30, "T": 0.45, "D": 0.30, "B": 0.20}
ABLAUF = ("schwach", "stark", "doppel", "schwach", "wenig", "bull", "schwach", "stark", "doppel")
# mit `andere`: mehr verschiedene Zahlen, auch 1 bis 14, und die Revanche nur im langen Training
ABLAUF_BUNT = ("schwach", "andere", "doppel", "stark", "andere", "bull", "schwach", "andere", "doppel")
# mit `ringe`: "ring" ist ein Doppel oder der Bull, "ring2" bei Schwäche auf Doppel eins von beiden, sonst eine starke Zahl
ABLAUF_RINGE = ("schwach", "andere", "ring", "ring2", "andere", "bull", "schwach", "andere", "doppel")
ANDERE = tuple(range(1, 15))
REVANCHE_AB = 8  # Aufgaben
ABWECHSLUNG = 100  # so viele geübte Darts lassen eine Zahl bei der Auswahl doppelt so stark aussehen
SCHNELL = "schnell"
AUS = "aus"
AUS_BREITE = 25  # so weit liegen das kleinste und das größte mögliche Finish auseinander
AUS_GRENZEN = (32, 170)
AUS_DIREKT = 40  # wer kaum Doppel trifft, bekommt bis hier nur Finishes, die mit einem Dart ausgehen
AUS_AUFNAHMEN = 10  # danach ist auch ohne Checkout Schluss
AUS_ZWEI_STERNE = 5  # Aufnahmen
MAX_ABWEICHUNG = 90.0  # mm; weiter weg war es ein Ausrutscher und keine Richtung


def punkte(ziel: str, feld: str, genau: bool = False) -> tuple[int, bool]:
    """(Punkte, getroffen) eines Darts auf `feld`, wenn `ziel` gefordert war; `genau`: nur der Ring zählt."""
    if not feld or feld == "M":
        return 0, False
    if ziel == "B":
        return {"D25": (3, True), "S25": (2, True)}.get(feld, (0, False))
    if feld[1:] != ziel[1:]:
        return 0, False
    if ziel[0] == "S":
        return 1, True
    if ziel[0] == "E":
        return (1, True) if feld[0] == "S" else (0, False)
    if genau:
        return (1, True) if feld[0] == ziel[0] else (0, False)
    return (3, True) if feld[0] == ziel[0] else (1, False)


def hoechstens(ziel: str, genau: bool = False) -> int:
    """Die meisten Punkte, die ein Block auf dieses Ziel bringt."""
    return DARTS_JE_BLOCK * (1 if genau or ziel == SCHNELL or ziel[0] in "SE" else 3)


def schnellziele(seed: str, triple: bool = False) -> list[str]:
    """Neun verschiedene Ziele: ganze Zahlen (hohe und andere), dazu am Ende je einer Aufnahme ein Doppel, der Bull und ein Triple.

    `triple` ist nur bei Trainings von früher aus: Dann ist es eine ganze Zahl mehr."""
    zufall = random.Random(seed)
    doppel = zufall.choice(DOPPEL)
    ring = zufall.choice([t for t in TRIPLE + TRIPLE_WICHTIG if t[1:] != doppel[1:]]) if triple else ""
    vergeben = {int(z[1:]) for z in (doppel, ring) if z}
    zahlen = zufall.sample([n for n in ZAHLEN if n not in vergeben], 3 if triple else 4) + zufall.sample([n for n in range(1, 15) if n not in vergeben], 3)
    zufall.shuffle(zahlen)
    aus = [f"S{n}" for n in zahlen]
    stellen = [2, 5, 8] if triple else sorted(zufall.sample([2, 5, 8], 2))
    besondere = [doppel, "B", *([ring] if ring else [])]
    zufall.shuffle(besondere)
    for stelle, ziel in zip(stellen, besondere, strict=True):
        aus.insert(stelle, ziel)
    return aus


def schnellrunden(bloecke: int, seed: str, mehrere: bool = True, triple: bool = False) -> dict[int, list[str]]:
    """Welche Aufgaben (ab 0) Schnellrunden sind und ihre Ziele: kurz eine, normal zwei, lang drei.

    `mehrere` ist nur bei Trainings aus, die mit einer einzigen Schnellrunde in der Mitte begonnen wurden."""
    if bloecke < 4:
        return {}
    if not mehrere or bloecke < 6:
        return {bloecke // 2: schnellziele(seed, triple)}
    stellen = (2, 4) if bloecke < 10 else (2, 5, 8)  # die letzte Aufgabe bleibt die Revanche
    return {nr: schnellziele(f"{seed}:{i}" if i else seed, triple) for i, nr in enumerate(stellen)}


def stufe(werte: dict[str, list[float]], zahl: int) -> str:
    """Das Ziel auf eine Zahl: erst die ganze Zahl, dann nur ihr Single, dann ihr Triple."""
    for art in ("S", "E"):
        darts, pkt = werte.get(f"{art}{zahl}", (0.0, 0.0))
        if darts < WEITER_DARTS or (VORWISSEN * ANNAHME[art] + pkt) / (VORWISSEN + darts) < WEITER_AB[art]:
            return f"{art}{zahl}"
    return f"T{zahl}"


def ist_genau(ring: list[float], vorher: bool) -> bool:
    """Zählt bei diesem Ring nur noch der Ring selbst? Hoch und zurück haben verschiedene Grenzen, sonst springt es."""
    darts, treffer = ring
    if vorher:
        return not darts or treffer / darts >= GENAU_BIS
    return darts >= GENAU_DARTS and treffer / darts >= GENAU_AB


def doppelquote(ringe: dict[str, list[float]]) -> float:
    """Wie oft dieser Spieler ein gefordertes Doppel wirklich trifft."""
    darts, treffer = ringe.get("D", (0.0, 0.0))
    return (VORWISSEN * GENAU_BIS + treffer) / (VORWISSEN + darts)


def checkout_bis(grundlage: dict[str, Any] | None, ringe: bool = False) -> int:
    """Das höchste Finish, das dieser Spieler zum Schluss bekommt; mit `ringe` zählt dafür auch die Quote auf Doppel."""
    b = grundlage or {}
    zahlen = [w for z, w in (b.get("werte") or {}).items() if z[0] == "S"]
    quote = (VORWISSEN * ANNAHME["S"] + sum(p for _, p in zahlen)) / (VORWISSEN + sum(d for d, _ in zahlen))
    bis = 20 + 60 * quote
    if ringe:
        bis *= 0.5 + 0.5 * min(1.0, doppelquote(b.get("ringe") or {}) / GENAU_AB)
    bis = max(AUS_GRENZEN[0], bis)
    for _, aufnahmen in b.get("checkouts") or []:
        # leicht geschafft: ein größerer Schritt
        bis += -5 if not aufnahmen or aufnahmen > AUS_ZWEI_STERNE else 12 if aufnahmen < 3 else 8 if aufnahmen == 3 else 2
        bis = max(AUS_GRENZEN[0], min(bis, AUS_GRENZEN[1]))
    return round(bis)


def checkout_wert(grundlage: dict[str, Any] | None, seed: str, ringe: bool = False) -> int:
    """Ein zufälliges Finish aus dem Bereich des Spielers. Gleich starke Spieler bekommen dasselbe."""
    bis = checkout_bis(grundlage, ringe)
    moeglich = [w for w in range(max(2, bis - AUS_BREITE), bis + 1) if x01.weg(w, 3)]
    if ringe and bis <= AUS_DIREKT and doppelquote((grundlage or {}).get("ringe") or {}) < GENAU_BIS:
        moeglich = sorted(2 * int(d[1:]) for d in DOPPEL)  # die Doppel, die auch geübt werden
    return moeglich[int(random.Random(f"{seed}:aus").random() * len(moeglich))]


def basis(profil: dict[str, Any]) -> dict[str, Any]:
    """Was das Training über einen Spieler weiß: je Ziel Darts und Punkte (Neues zählt mehr), letzte Quote, Rekord."""
    werte: dict[str, list[float]] = {}
    letzte: dict[str, float] = {}
    rekord: dict[str, int] = {}
    ringe: dict[str, list[float]] = {}
    zuletzt_genau: dict[str, bool] = {}
    sitzungen = profil.get("smart") or []
    for alter, s in enumerate(reversed(sitzungen)):
        gewicht = VERGESSEN**alter
        for z, (darts, pkt, best, *treffer) in s["z"].items():
            if z[0] in RINGE and treffer:  # Trainings vor 1.44.0.3 kennen die Treffer nicht
                r = ringe.setdefault(z[0], [0.0, 0.0])
                r[0] += darts * gewicht
                r[1] += treffer[0] * gewicht
                zuletzt_genau.setdefault(z[0], z.endswith("!"))
            w = werte.setdefault(z, [0.0, 0.0])
            w[0] += darts * gewicht
            w[1] += pkt * gewicht
            if darts:
                letzte.setdefault(z, round(pkt / darts, 3))
            rekord[z] = max(rekord.get(z, 0), best)
    return {"zuletzt": [z.rstrip("!") for z in sitzungen[-1]["z"]] if sitzungen else [],
            "werte": {z: [round(d, 2), round(p, 2)] for z, (d, p) in werte.items()}, "letzte": letzte, "rekord": rekord, "anzahl": len(sitzungen),
            "ringe": {z: [round(d, 4), round(t, 4)] for z, (d, t) in ringe.items()}, "genau": [z for z, g in zuletzt_genau.items() if g],
            "checkouts": [s["c"] for s in sitzungen if s.get("c")]}


def nachtragen(profil: dict[str, Any], spiel_id: str, smart: dict[str, Any], vorzeichen: int, heute: date, wuerfe: dict[str, Any] | None = None) -> None:
    """Ein beendetes Training merken (+1) oder nach Rückgängig wieder vergessen (-1)."""
    liste = [s for s in profil.get("smart") or [] if s["id"] != spiel_id]
    if vorzeichen > 0:
        c = smart.get("checkout")
        liste.append({"id": spiel_id, "t": heute.isoformat(), "s": smart["summe"], "b": smart["von"],
                      "z": {z["z"] + "!" * z["genau"]: [z["d"], z["p"], z["best"], z["t"]] for z in smart.get("ziele") or []},
                      **({"c": [c["wert"], c["a"] if c["ok"] else 0]} if c else {}), **{k: v for k, v in (wuerfe or {}).items() if v}})
        for s in liste[:-MAX_POSITIONEN]:
            s.pop("w", None)
    profil["smart"] = liste[-MAX_SITZUNGEN:]


def statistik(profil: dict[str, Any]) -> dict[str, Any]:
    """Für die Statistikseite: je Zahl Darts, Treffer, Einstufung, Verlauf, Doppel und Triple und die Positionen der Darts."""
    ziele: dict[str, list[int]] = {}  # Ziel -> Darts, Treffer
    verlauf: dict[str, list[list[int]]] = {}
    orte: dict[str, list[int]] = {}
    for s in profil.get("smart") or []:
        dieses: dict[str, list[int]] = {}
        for z, (darts, pkt, _best, *treffer) in s["z"].items():
            ziel = z.rstrip("!")
            if ziel == SCHNELL or (ziel[0] in RINGE and not treffer):  # Trainings vor 1.44.0.3 kennen die Treffer auf den Ring nicht
                continue
            if ziel == "B" and not treffer:
                continue
            w = dieses.setdefault(ziel, [0, 0])
            w[0] += darts
            w[1] += treffer[0] if treffer else pkt
        for ziel, (darts, treffer_q) in (s.get("q") or {}).items():
            w = dieses.setdefault(ziel, [0, 0])
            w[0] += darts
            w[1] += treffer_q
        for ziel, (darts, t) in dieses.items():
            w = ziele.setdefault(ziel, [0, 0])
            w[0] += darts
            w[1] += t
            if ziel[0] in "SB":
                verlauf.setdefault(ziel, []).append([darts, t])
        for ziel, xy in (s.get("w") or {}).items():
            orte.setdefault(ziel, []).extend(xy)
    alle = [w for z, w in ziele.items() if z[0] == "S"]
    schnitt = sum(t for _, t in alle) / max(1, sum(d for d, _ in alle))
    zahlen = []
    for n in (*range(1, 21), 25):
        haupt = "B" if n == 25 else f"S{n}"
        darts, t = ziele.get(haupt, [0, 0])
        # wenige Darts sagen wenig: die Quote wird zum Schnitt des Spielers hin geglättet
        glatt = (VORWISSEN * schnitt + t) / (VORWISSEN + darts)
        art = "wenig" if darts < STAT_DARTS else "" if n == 25 else "gut" if glatt >= schnitt + STAT_ABSTAND else "ueben" if glatt <= schnitt - STAT_ABSTAND else "mittel"
        zahlen.append({"n": n, "d": darts, "t": t, "art": art, "verlauf": verlauf.get(haupt, [])[-10:],
                       "ringe": {r: ziele.get(f"{r}{n}", [0, 0]) for r in ("E", "D", "T") if n != 25},
                       "orte": {z[0]: orte[z] for z in ((haupt,) if n == 25 else (haupt, f"E{n}", f"D{n}", f"T{n}")) if orte.get(z)}})
    return {"schnitt": round(schnitt, 3), "trainings": len(profil.get("smart") or []), "zahlen": zahlen}


class Plan:
    """Wählt die Aufgaben eines Spielers und zählt mit."""

    def __init__(self, grundlage: dict[str, Any] | None, bloecke: int, schnell: dict[int, list[str]] | None = None, checkout: int | None = None,
                 andere: list[int] | None = None, ringe: bool = False, auslauf: str | None = None, echt: bool = False, triple: tuple[str, ...] = ()) -> None:
        b = grundlage or {}
        self.werte: dict[str, list[float]] = {z: list(w) for z, w in (b.get("werte") or {}).items()}
        self.letzte: dict[str, float] = b.get("letzte") or {}
        self.rekord: dict[str, int] = dict(b.get("rekord") or {})
        self.neu = not self.werte
        self.anfang = {z: list(w) for z, w in self.werte.items()}
        self.ringe: dict[str, list[float]] = b.get("ringe") or {}
        self.vorher: list[str] = b.get("genau") or []
        self.genau = [r for r in RINGE if ist_genau(self.ringe.get(r, [0.0, 0.0]), r in self.vorher)]
        self.von = bloecke
        self.andere = andere  # die Zahlen 1 bis 14 in der Reihenfolge, in der gleich selten geübte drankommen; None: Training von früher
        self.zuletzt = {z[1:] for z in b.get("zuletzt") or [] if z[0] in "SET" and z != SCHNELL} if andere else set()
        self.mit_ringen = ringe  # False: Training von früher
        self.bull_dran = "B" not in (b.get("zuletzt") or [])  # Bull und Doppel wechseln sich von Training zu Training ab
        self.checkout = checkout  # das Finish der zusätzlichen Aufgabe zum Schluss; mit `auslauf` steht es erst fest, wenn sie drankommt
        self.auslauf = auslauf  # Startwert des Zufalls dafür; None: Training von früher mit drei Aufnahmen
        self.echt = echt  # auf Doppel und Triple gibt es 2 und 3 Sterne nur mit echten Treffern; False: Training von früher
        self.triple = triple  # Triple, die ihren eigenen Platz haben; leer: Training von früher
        self.bis = checkout_bis(grundlage, ringe)
        self.weg_zahlen: tuple[list[int], list[int]] = ([], [])  # Zahlen und Doppel für den Weg zum Checkout
        self.weg_plan: list[str] = []
        self.wuerfe: dict[str, dict[str, list[int]]] = {"w": {}, "q": {}}
        # erst wenn es etwas über den Spieler weiß
        self.schnell = schnell if schnell and not self.neu else {}
        self.bloecke: list[dict[str, Any]] = []
        self.falsch: dict[str, dict[str, int]] = {}
        self.dx: list[float] = []
        self.dy: list[float] = []
        self._naechster()

    @property
    def block(self) -> dict[str, Any]:
        return self.bloecke[-1]

    # ---------- Aufgabenwahl ----------

    def _schluessel(self, z: str) -> str:
        return z + "!" if z[0] in self.genau else z

    def _geuebt(self, z: str) -> float:
        return self.werte.get(self._schluessel(z), (0.0, 0.0))[0]

    def quote(self, z: str) -> float:
        """Erwartete Punkte je Dart auf ein Ziel."""
        if z == SCHNELL:
            darts, pkt = self.werte.get(z, (0.0, 0.0))
            ziele = next(iter(self.schnell.values()), [])
            annahme = sum(self._trefferquote(x) for x in ziele) / DARTS_JE_BLOCK
            return (VORWISSEN * annahme + pkt) / (VORWISSEN + darts)
        darts, pkt = self.werte.get(self._schluessel(z), (0.0, 0.0))
        annahme = ANNAHME[z[0]]
        if z[0] in self.genau:
            d, t = self.ringe.get(z[0], (0.0, 0.0))
            annahme = t / d if d else GENAU_AB
        return (VORWISSEN * annahme + pkt) / (VORWISSEN + darts)

    def _trefferquote(self, z: str) -> float:
        """Für die Schnellrunde: Trefferquote auf irgendeine ganze Zahl, irgendein Doppel oder Triple, Bull und 25."""
        if z[0] == "T":
            return self._triplequote()
        if z[0] == "D":
            return doppelquote(self.ringe)
        if z == "B":
            return self.quote("B") / 2
        zahlen = [w for x, w in self.werte.items() if x[0] == "S"]
        return (VORWISSEN * ANNAHME["S"] + sum(p for _, p in zahlen)) / (VORWISSEN + sum(d for d, _ in zahlen))

    def _triplequote(self) -> float:
        darts, treffer = self.ringe.get("T", (0.0, 0.0))
        return treffer / (VORWISSEN + darts)

    def _staerke(self, z: str) -> float:
        return self.quote(z) / (GENAU_AB if z[0] in self.genau else ANNAHME[z[0]])

    def zahlen(self) -> list[str]:
        """Jede Zahl in der Stufe, in der der Spieler bei ihr ist."""
        return [stufe(self.werte, n) for n in ZAHLEN]

    def _frei(self, ziele: list[str]) -> list[str]:
        """Ohne die letzten beiden Aufgaben und ohne alles, was schon zweimal dran war; mit `andere` möglichst ganz ohne Wiederholung."""
        letzte = {b["z"][1:] or "B" for b in [b for b in self.bloecke if b["z"] != SCHNELL][-2:]}
        alle = [b["z"] for b in self.bloecke]
        frei = [z for z in ziele if (z[1:] or "B") not in letzte and alle.count(z) < 2]
        if self.andere:
            geuebt = {b["z"][1:] or "B" for b in self.bloecke}
            frei = [z for z in ziele if (z[1:] or "B") not in geuebt] or frei
        frei = frei or ziele
        # was im letzten Training dran war, setzt möglichst einmal aus
        return [z for z in frei if z[1:] not in self.zuletzt] or frei

    def _waehlen(self) -> tuple[str, str]:
        nr = len(self.bloecke)
        if self.checkout and nr == self.von:
            return AUS, AUS
        if self.neu:
            return EINMESSEN[nr % len(EINMESSEN)], "einmessen"
        if nr in self.schnell:
            return SCHNELL, SCHNELL
        if nr == self.von - 1 and nr >= (REVANCHE_AB if self.andere else 3):
            # zum Schluss noch einmal, was in diesem Training am schlechtesten lief
            alle = [b["z"][1:] for b in self.bloecke]
            offen = [b for b in self.bloecke[:-1] if b["z"] != SCHNELL and b["s"] < 3 and alle.count(b["z"][1:]) < 2]
            if offen:
                return min(offen, key=lambda b: (b["s"], b["p"] / b["soll"]))["z"], "revanche"
        ablauf = ABLAUF_RINGE if self.mit_ringen else ABLAUF_BUNT if self.andere else ABLAUF
        art = ablauf[(nr - sum(x < nr for x in self.schnell)) % len(ablauf)]
        if art in ("ring", "ring2"):
            art = self._ring(art)
        if art == "andere":
            # immer die ganze Zahl; min nimmt bei gleich selten geübten die erste
            return min(self._frei([f"S{n}" for n in self.andere or ANDERE]), key=self._geuebt), "andere"
        if art == "triple":
            return min(self._frei(list(self.triple)), key=lambda z: self._geuebt(z) / (1 + (z in TRIPLE_WICHTIG))), "triple"
        if art == "bull":
            return "B", "bull"
        if art == "doppel":
            return min(self._frei(list(DOPPEL)), key=self._geuebt), "doppel"
        ziele = self._frei(self.zahlen())
        if art == "stark":
            return max(ziele, key=self._staerke), "stark"
        if art == "wenig":
            return min(ziele, key=self._geuebt), "wenig"
        # viel Geübtes tritt etwas zurück, sonst käme in jedem Training dieselbe Zahl
        return min(ziele, key=lambda z: self._staerke(z) * (1 + self._geuebt(z) / ABWECHSLUNG)), "schwach"

    def _ring(self, platz: str) -> str:
        """Doppel, Bull, Triple oder starke Zahl? Wer Doppel selten trifft, bekommt mit dem Bull zusammen auch eins."""
        aufgaben = self.von - len(self.schnell)
        schwach = doppelquote(self.ringe) < GENAU_AB
        wechsel = "bull" if self.bull_dran else "doppel"
        if aufgaben > ABLAUF_RINGE.index("bull"):  # lang: der Bull hat seinen eigenen Platz
            wechsel = "doppel"
        if platz == "ring2" and self.triple and wechsel == "doppel":
            return "triple"  # in jedem zweiten Training, im langen immer
        if platz == "ring2":
            return wechsel if schwach else "stark"
        return "doppel" if schwach and aufgaben > ABLAUF_RINGE.index("ring2") else wechsel

    def _stufe(self, z: str, grund: str) -> str | None:
        """Was dem Spieler vor dieser Aufgabe zu sagen ist, weil ab jetzt anders gezählt wird."""
        ring = z[0]
        if self.neu or ring not in "ETD":
            return None
        if ring == "E":
            return None if self.werte.get(z) else "einzel"
        if not any(b["z"][0] == ring for b in self.bloecke) and (ring in self.genau) != (ring in self.vorher):
            return ("genau" if ring in self.genau else "zurueck") + ring
        return "triple" if ring == "T" and grund != "triple" and not self.werte.get(z) and not self.werte.get(z + "!") else None

    def _naechster(self) -> None:
        z, grund = self._waehlen()
        if z == AUS:
            if self.auslauf:
                self.checkout = self._finish()
            self.bloecke.append({"z": AUS, "auslauf": bool(self.auslauf), "plan": self.weg_plan, "genau": False, "stufe": None, "grund": AUS, "soll": 1, "drei": 1, "p": 0, "t": 0, "a": 0, "s": None, "rekord": False, "w": [],
                                 "wert": self.checkout, "rest": self.checkout, "vor": self.checkout, "bust": False, "ok": False})
            return
        genau = z[0] in self.genau
        soll = max(1, min(math.floor(self.quote(z) * DARTS_JE_BLOCK + 0.25), hoechstens(z, genau)))
        self.bloecke.append({"z": z, "genau": genau, "stufe": self._stufe(z, grund), "grund": grund, "soll": soll, "drei": min(max(soll + 1, math.ceil(soll * 1.4)), hoechstens(z, genau)),
                             "p": 0, "t": 0, "a": 0, "s": None, "rekord": False, "w": [], "echt": self.echt and z[0] in RINGE and not genau,
                             "leicht": grund == "triple" and self._triplequote() < GENAU_BIS})
        if z == SCHNELL:
            self.block["ziele"] = self.schnell[len(self.bloecke) - 1]

    def _finish(self) -> int:
        """Das Finish zum Schluss aus den Zahlen und dem Doppel dieses Trainings, im Bereich des Spielers."""
        zahlen = list(dict.fromkeys(int(b["z"][1:]) for b in self.bloecke if b["z"][0] in "SET"))
        doppel = list(dict.fromkeys(int(b["z"][1:]) for b in self.bloecke if b["z"][0] == "D"))
        # war kein Doppel als Aufgabe dran, dann das aus der Schnellrunde
        doppel = doppel or [int(z[1:]) for b in self.bloecke if b["z"] == SCHNELL for z in b["ziele"] if z[0] == "D"] or [int(d[1:]) for d in DOPPEL]
        self.weg_zahlen = (zahlen, doppel)
        wege = [[*vor, f"D{d}"] for d in doppel for vor in (
            *([f"S{a}"] for a in zahlen), *([f"S{a}", f"S{b}"] for a in zahlen for b in zahlen if a != b),
            *([f"T{a}"] for a in zahlen), *([f"T{a}", f"S{b}"] for a in zahlen for b in zahlen if a != b))]
        werte = [(sum(x01.wert(f)[0] for f in w), w) for w in wege]
        # nicht, was schon mit einem Dart ausgeht: Die Zahlen sollen ja vorkommen
        werte = [x for x in werte if not x01.ein_dart_finish(x[0], "double")] or werte
        passend = [x for x in werte if self.bis - AUS_BREITE <= x[0] <= self.bis]
        if not passend:
            nah = min(abs(w - self.bis) for w, _ in werte)
            passend = [x for x in werte if abs(x[0] - self.bis) == nah]
        wert, self.weg_plan = passend[int(random.Random(f"{self.auslauf}:aus").random() * len(passend))]
        self.weg_plan = self._kurzer_weg(wert) or self.weg_plan
        return wert

    def _eigener_weg(self, rest: int) -> list[str] | None:
        """Der Weg mit den Zahlen und dem Doppel dieses Trainings, wenn es einen gibt."""
        for k in range(len(self.weg_plan)):
            if sum(x01.wert(f)[0] for f in self.weg_plan[k:]) == rest:
                return self.weg_plan[k:]
        zahlen, doppel = self.weg_zahlen
        for r in "ST":
            for d in doppel:
                for a in zahlen:
                    if x01.wert(f"{r}{a}")[0] + 2 * d == rest:
                        return [f"{r}{a}", f"D{d}"]
        return next(([f"S{a}", f"S{b}", f"D{d}"] for d in doppel for a in zahlen for b in zahlen if a + b + 2 * d == rest), None)

    @staticmethod
    def _leichter_weg(rest: int) -> list[str] | None:
        """Bis 60 der übliche Weg: ein Single, dann D8, D16 oder D20. Kein Triple und kein dritter Dart, wo sie nicht nötig sind."""
        if not 16 < rest <= 60 or (rest <= AUS_DIREKT and rest % 2 == 0):
            return None
        doppel = 8 if rest <= 32 else 16 if rest <= 52 and rest != 47 else 20  # 47: 7 und Tops
        return [f"S{rest - 2 * doppel}", f"D{doppel}"]

    def _kurzer_weg(self, rest: int) -> list[str] | None:
        """Bis 60 reichen zwei Darts: gleich das Doppel, sonst ein Single und ein Doppel, wenn es geht aus diesem Training."""
        if rest > 60:
            return None
        zahlen, doppel = self.weg_zahlen
        direkt = x01.weg(rest, 1) if rest <= AUS_DIREKT else None  # 50: lieber über ein Single als auf den Bull
        eigen = next(([f"S{a}", f"D{d}"] for d in doppel for a in zahlen if a + 2 * d == rest), None)
        return direkt or eigen or self._leichter_weg(rest) or x01.weg(rest, 3)

    # ---------- Würfe ----------

    @staticmethod
    def _zaehlen(b: dict[str, Any], nr: int, feld: str) -> tuple[int, bool]:
        """(Punkte, getroffen) des Darts `nr` dieser Aufgabe."""
        if b["z"] != SCHNELL:
            return punkte(b["z"], feld, b["genau"])
        getroffen = punkte(b["ziele"][nr], feld)[1]
        return int(getroffen), getroffen

    def ziel(self) -> str:
        """Worauf der nächste Dart soll."""
        b = self.block
        if b["z"] == AUS:
            weg = self.weg(3 - len(b["w"]) % 3)
            return weg[0] if weg else x01.bot_ziel(b["rest"], 3, True, "straight", "double")
        return str(b["ziele"][min(len(b["w"]), DARTS_JE_BLOCK - 1)] if b["z"] == SCHNELL else b["z"])

    def weg(self, darts: int) -> list[str] | None:
        """Der Weg zum Checkout mit den Darts, die noch da sind, sonst der mit drei."""
        rest = self.block["rest"]
        if rest and self.auslauf:
            # bis zum Treffer gibt es genug Aufnahmen: lieber über die geübten Zahlen als mit den Darts, die gerade noch da sind
            return self._kurzer_weg(rest) or self._eigener_weg(rest) or x01.weg(rest, 3)
        return x01.weg(rest, darts) or x01.weg(rest, 3) if rest else None

    def checkout_dart(self, feld: str) -> bool:
        """Ein Dart der Aufgabe "aus". True: Die Aufnahme ist vorbei (geschafft oder überworfen)."""
        b = self.block
        if len(b["w"]) == b["a"] * 3:
            b["vor"], b["bust"] = b["rest"], False
        pkt, faktor = x01.wert(feld)
        neu = b["rest"] - pkt
        b["ok"] = neu == 0 and faktor == 2
        b["bust"] = neu < 2 and not b["ok"]
        b["rest"] = b["vor"] if b["bust"] else neu
        b["w"].append([feld, int(b["ok"])])
        b["p"] = b["t"] = int(b["ok"])
        return bool(b["ok"] or b["bust"])

    def dart(self, feld: str, wurf: dict[str, Any]) -> int:
        b = self.block
        pkt, getroffen = self._zaehlen(b, len(b["w"]), feld)
        b["p"] += pkt
        b["t"] += getroffen
        b["w"].append([feld, pkt])
        self._merken(b["ziele"][len(b["w"]) - 1] if b["z"] == SCHNELL else b["z"], b["z"] == SCHNELL, feld, wurf)
        if b["z"] == SCHNELL:
            self._abweichung(b["ziele"][len(b["w"]) - 1], wurf)
            return pkt
        if not pkt and feld != "M":
            nachbarn = self.falsch.setdefault(b["z"], {})
            nachbarn[feld[1:]] = nachbarn.get(feld[1:], 0) + 1
        self._abweichung(b["z"], wurf)
        return pkt

    def _merken(self, ziel: str, schnell: bool, feld: str, wurf: dict[str, Any]) -> None:
        """Für die Statistik: wo ein Dart auf dieses Ziel gelandet ist, in Tausendsteln des Doppelrings."""
        x, y = wurf.get("x"), wurf.get("y")
        if wurf.get("q") != "bot" and isinstance(x, (int, float)) and isinstance(y, (int, float)):
            self.wuerfe["w"].setdefault(ziel, []).extend((round(x * 1000), round(y * 1000)))
        if schnell:
            q = self.wuerfe["q"].setdefault(ziel, [0, 0])
            q[0] += 1
            # beim Doppel und Bull zählt in der Statistik der Ring, wie in den Aufgaben
            q[1] += punkte(ziel, feld)[1]

    def _abweichung(self, ziel: str, wurf: dict[str, Any]) -> None:
        x, y = wurf.get("x"), wurf.get("y")
        if wurf.get("q") != "board" or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return
        zx, zy = x01.zielpunkt("D25" if ziel == "B" else ziel.replace("E", "S"))
        dx, dy = x * x01.R_D2 - zx, y * x01.R_D2 - zy
        if ziel[0] in "SE":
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

    def gute_aufnahme(self) -> bool:
        """Alle drei Darts der laufenden Aufnahme zählen, oder zwei treffen Triple, Doppel, Bull oder in der Schnellrunde ihr Ziel."""
        b = self.block
        if b["z"] == AUS:
            return False
        darts = [self._zaehlen(b, nr, b["w"][nr][0]) for nr in range(b["a"] * 3, len(b["w"]))]
        return sum(p > 0 for p, _ in darts) == 3 or (b["z"][0] in "TDBs" and sum(t for _, t in darts) >= 2)

    def aufnahme_ende(self, weiter: bool) -> dict[str, Any] | None:
        """Eine Aufnahme ist vorbei. Gibt den Block zurück, wenn er damit fertig ist."""
        b = self.block
        b["a"] += 1
        # nicht erkannte Darts zählen als daneben; das leere Feld unterscheidet sie von einem "M"
        # nach einem Checkout oder Bust sind die übrigen nicht geworfen ("-")
        b["w"] += [["-" if b["z"] == AUS and (b["ok"] or b["bust"]) else "", 0]] * (b["a"] * 3 - len(b["w"]))
        if b["z"] == AUS:
            if self.auslauf:
                if b["ok"]:
                    b["s"] = 3 if b["a"] < AUFNAHMEN_JE_BLOCK else 2 if b["a"] <= AUS_ZWEI_STERNE else 1
                elif b["a"] == AUS_AUFNAHMEN:
                    b["s"] = 0
            elif b["ok"]:
                b["s"] = 3 if b["a"] < AUFNAHMEN_JE_BLOCK else 2
            elif b["a"] == AUFNAHMEN_JE_BLOCK:
                b["s"] = int(x01.ein_dart_finish(b["rest"], "double"))
            return b if b["s"] is not None else None
        if b["a"] < AUFNAHMEN_JE_BLOCK:
            return None
        b["s"] = 3 if b["p"] >= b["drei"] else 2 if b["p"] >= b["soll"] else 1 if b["p"] >= math.ceil(b["soll"] / 2) else 0
        if b["echt"]:
            # mit der restlichen Zahl allein ist höchstens ein Stern drin, mit einem Treffer auf den Ring zwei
            # wer Triple noch kaum trifft: zwei Sterne auch mit der Zahl allein, drei mit einem echten Triple
            b["s"] = min(b["s"], 1 + b["t"] + b.get("leicht", False))
        schluessel = self._schluessel(b["z"])
        alt = self.rekord.get(schluessel)
        b["rekord"] = alt is not None and b["p"] > alt
        self.rekord[schluessel] = max(alt or 0, b["p"])
        w = self.werte.setdefault(schluessel, [0.0, 0.0])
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
            if b["s"] is None or b["z"] == AUS:
                continue
            z = aus.setdefault(b["z"], {"z": b["z"], "genau": b["genau"], "d": 0, "p": 0, "t": 0, "best": 0, "rekord": False, "vorher": self.letzte.get(self._schluessel(b["z"])), "oft": None, "ringe": {"D": 0, "T": 0}})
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

    def naechstes_mal(self) -> list[str]:
        """Neue Stufen ab dem nächsten Training: "E19" (nur das Single), "T19" (das Triple), "genauT", "genauD", "zurueckT", "zurueckD".

        Gerechnet wird wie in `basis`, damit die Ankündigung zum nächsten Start passt.
        """
        ziele = self.ziele()
        werte = {z: [d * VERGESSEN, p * VERGESSEN] for z, (d, p) in self.anfang.items()}
        ringe = {ring: [d * VERGESSEN, t * VERGESSEN] for ring, (d, t) in self.ringe.items()}
        gespielt = set()
        for z in ziele:
            w = werte.setdefault(self._schluessel(z["z"]), [0.0, 0.0])
            w[0] += z["d"]
            w[1] += z["p"]
            if z["z"][0] in RINGE:
                gespielt.add(z["z"][0])
                w = ringe.setdefault(z["z"][0], [0.0, 0.0])
                w[0] += z["d"]
                w[1] += z["t"]
        aus = [neu for n in ZAHLEN if (neu := stufe(werte, n))[0] != "S" and not werte.get(neu) and not werte.get(neu + "!")]
        for r in RINGE:
            jetzt = r in (self.genau if r in gespielt else self.vorher)
            if ist_genau(ringe.get(r, [0.0, 0.0]), jetzt) != jetzt:
                aus.append(("zurueck" if jetzt else "genau") + r)
        return aus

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
