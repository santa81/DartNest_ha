"""Diagnostics test."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from custom_components.autodarts.diagnostics import async_get_config_entry_diagnostics


async def test_diagnostics(hass: HomeAssistant, geladen) -> None:
    daten = await async_get_config_entry_diagnostics(hass, geladen)
    assert daten["entry"]["data"]["host"] == "**REDACTED**"
    assert daten["board"]["online"] is True
    assert daten["board"]["system"]["host"]["hostname"] == "**REDACTED**"
    assert "netz" not in daten["board"]["system"]
    assert daten["board"]["calibration_cameras"] == ["0"]
    assert daten["game"] == {"phase": "idle", "players": 0, "finished_games": 0, "running": False}


async def test_board_protokoll(hass: HomeAssistant, geladen, hass_storage, freezer) -> None:
    """The log shows changes, commands and long takeouts, keeps them over a restart and names no keys."""
    p = geladen.runtime_data.zustand.protokoll
    p.eintraege.clear()
    system = {"cpu": 97.0, "fps": 8, "kamera_fps": [8, 8, 8]}
    for _ in range(35):
        p.zustand("takeoutInProgress", "takeoutStarted", True, ["S20", "S5"], system)
        freezer.tick(1)
    p.zustand("throw", "takeoutFinished", True, [], system)
    await hass.services.async_call("button", "press", {"entity_id": "button.autodarts_board_reset_throws"}, blocking=True)
    log = (await async_get_config_entry_diagnostics(hass, geladen))["board_log"]
    assert [e["k"] for e in log if e["k"] != "board"] == ["takeout_long", "takeout_long", "takeout_over", "command"]
    assert log[1]["seconds"] == 10 and log[1]["cpu"] == 97.0 and [e["path"] for e in log if e["k"] == "command"] == ["reset"]
    assert log[0]["throws"] == ["S20", "S5"]
    assert await hass.config_entries.async_reload(geladen.entry_id)
    await hass.async_block_till_done()
    neu = [e["k"] for e in geladen.runtime_data.zustand.protokoll.eintraege]
    assert "takeout_long" in neu and "start" in neu
