# app/core/live_meetups.py
"""
"Ritrovo" e "Dov'è il gruppo?" durante il live (2026-12-02).

- Ritrovo: la guida fissa un punto (dove si trova) e un orario ("tra 10
  minuti"); tutti gli ospiti lo vedono, con un avviso e la strada per arrivarci.
- Posizione della guida: se la guida lo attiva, l'app manda ogni tanto dove
  si trova; l'ospite rimasto indietro può raggiungere il gruppo.

Informazioni del momento: in memoria (un solo processo), senza database.
La posizione della guida vale solo se recente.
"""
from __future__ import annotations

import threading
import time

# Dopo quanto la posizione della guida non si mostra più (secondi)
LOCATION_FRESH = 5 * 60
# Il ritrovo resta visibile fino a 15 minuti dopo l'orario fissato
MEETUP_GRACE = 15 * 60

_lock = threading.Lock()
_meetups: dict[str, dict] = {}
_locations: dict[str, dict] = {}
_counter = 0


def set_meetup(session_id: str, lat: float, lng: float, minutes: int, note: str | None) -> dict:
    global _counter
    with _lock:
        _counter += 1
        m = {
            "id": _counter,
            "lat": lat,
            "lng": lng,
            "at": time.time() + minutes * 60,
            "note": note or None,
        }
        _meetups[session_id] = m
        return dict(m)


def get_meetup(session_id: str) -> dict | None:
    with _lock:
        m = _meetups.get(session_id)
        if m and time.time() > m["at"] + MEETUP_GRACE:
            _meetups.pop(session_id, None)
            return None
        return dict(m) if m else None


def clear_meetup(session_id: str) -> None:
    with _lock:
        _meetups.pop(session_id, None)


def set_location(session_id: str, lat: float, lng: float) -> None:
    with _lock:
        _locations[session_id] = {"lat": lat, "lng": lng, "updated": time.time()}


def get_location(session_id: str) -> dict | None:
    with _lock:
        loc = _locations.get(session_id)
        if not loc or time.time() - loc["updated"] > LOCATION_FRESH:
            return None
        return dict(loc)


def clear_location(session_id: str) -> None:
    with _lock:
        _locations.pop(session_id, None)


def forget(session_id: str) -> None:
    """A fine sessione."""
    with _lock:
        _meetups.pop(session_id, None)
        _locations.pop(session_id, None)
