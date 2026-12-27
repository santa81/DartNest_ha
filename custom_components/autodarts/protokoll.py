"""Board log for the diagnostics file: what the board, the commands and the lights did, with the time.

It answers why a board hung: every change of the state is written down, long takeouts with the load of
the board PC and what the takeout guard saw. Only the newest entries are kept.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

MAX_EINTRAEGE = 4000  # several hours of play
SPEICHERN_NACH = 60  # seconds
HAENGT_AB = (10, 30, 60, 120, 300)  # seconds of takeout that get an entry of their own


class Protokoll:
    """Collects the entries; `letzter` and `haengt` follow the state of the board."""

    def __init__(self, hass: HomeAssistant, endung: str = "") -> None:
        self._store: Store[list[dict[str, Any]]] = Store(hass, 1, f"autodarts.protokoll{endung}")
        self.eintraege: deque[dict[str, Any]] = deque(maxlen=MAX_EINTRAEGE)
        self._letzter: tuple[Any, ...] | None = None
        self._zieht_seit: float | None = None
        self._gemeldet = 0

    async def laden(self) -> None:
        self.eintraege.extend(await self._store.async_load() or [])
        self.dazu("start")

    async def speichern(self) -> None:
        await self._store.async_save(list(self.eintraege))

    @callback
    def dazu(self, art: str, **daten: Any) -> None:
        self.eintraege.append({"t": dt_util.now().isoformat(timespec="milliseconds"), "k": art, **daten})
        self._store.async_delay_save(lambda: list(self.eintraege), SPEICHERN_NACH)

    @callback
    def zustand(self, status: str, ereignis: str, laeuft: bool, felder: list[str], system: dict[str, Any] | None = None) -> None:
        """A state of the board (every second); only changes are written down."""
        jetzt = dt_util.utcnow().timestamp()
        neu = (status, ereignis, laeuft, tuple(felder))
        if neu != self._letzter:
            self._letzter = neu
            self.dazu("board", status=status, event=ereignis, running=laeuft, throws=felder)
        if not status.lower().startswith("takeout"):
            if self._gemeldet:
                self.dazu("takeout_over", seconds=round(jetzt - (self._zieht_seit or jetzt)))
            self._zieht_seit, self._gemeldet = None, 0
            return
        if self._zieht_seit is None:
            self._zieht_seit = jetzt
        if self._gemeldet < len(HAENGT_AB) and jetzt - self._zieht_seit >= HAENGT_AB[self._gemeldet]:
            self._gemeldet += 1
            s = system or {}
            self.dazu("takeout_long", seconds=round(jetzt - self._zieht_seit), cpu=s.get("cpu"), fps=s.get("fps"), camera_fps=s.get("kamera_fps"))
