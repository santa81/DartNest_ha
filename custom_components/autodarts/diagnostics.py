"""Diagnostics: what the integration currently knows about the board and the local game."""

from __future__ import annotations

import json
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_HOST
from .coordinator import DartsEntry
from .spiel import Spielleiter

# Address and host details identify the home network; the TV key opens the TV page.
VERDECKT = {"apiKey", "boardId", "tlsCert", "tlsKey", "hostname", "ip", "macAddress", "mac", "token", "url"}


def _training(spiel: Spielleiter) -> dict[str, Any]:
    """The smart trainings, to tune the difficulty: numbers only, with the names of the players."""
    d = spiel.daten
    ids = [s["id"] for s in d["spieler"]]
    profile = [d.get("profil", {}).get(i, {}) for i in ids]
    return {
        "players": [{"player": n + 1, "name": d["spieler"][n]["name"], "trainings": [{k: json.dumps(x, separators=(",", ":")) if k in ("w", "q") else x for k, x in s.items() if k != "id"} for s in p.get("smart") or []]}
                    for n, p in enumerate(profile) if p.get("smart")],
        # the throws of the running or last training, visit by visit
        "last_visits": [[w.get("f") for w in a["d"]] for a in (spiel.spiel or {}).get("aufnahmen", [])]
        if (spiel.spiel or {}).get("einstellungen", {}).get("spiel") == "smart" else [],
    }


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: DartsEntry) -> dict[str, Any]:
    d = entry.runtime_data
    system = dict(d.system.data or {})
    netz = system.pop("netz", {})
    spiel = d.spiel
    return async_redact_data(
        {
            "entry": {"data": async_redact_data(dict(entry.data), {CONF_HOST}), "version": entry.version},
            "board": {
                "online": d.zustand.online,
                "state": d.zustand.data,
                "system": system,
                "calibration_cameras": sorted(netz),
                "devices": d.system.geraete,
            },
            "game": {
                "phase": spiel.phase() if spiel else None,
                "players": len(spiel.daten["spieler"]) if spiel else 0,
                "finished_games": len(spiel.daten.get("verlauf") or []) if spiel else 0,
                "running": bool(spiel and spiel.spiel),
            },
            "smart_training": _training(spiel) if spiel else {},
            "board_log": list(d.zustand.protokoll.eintraege),
        },
        VERDECKT,
    )
