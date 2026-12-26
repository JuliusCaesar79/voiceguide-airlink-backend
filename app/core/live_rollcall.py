# app/core/live_rollcall.py
"""
"Ci siamo tutti?" durante il live (2026-12-26).

La guida fa l'appello: i telefoni degli ospiti vibrano, ognuno tocca "Ci sono"
e la guida vede il conto (22 su 25). Gli ospiti sono anonimi: fuori da qui
escono solo numeri, mai gli id.

Si tiene anche chi ha RICEVUTO l'appello (ha letto lo stato della sessione
dopo l'inizio): chi ha un'app vecchia, chiusa o senza rete non può rispondere,
e la guida deve saperlo per non crederlo disperso.

Informazione del momento: in memoria (un solo processo), senza database.
"""
from __future__ import annotations

import threading
import time

# Dopo quanto l'appello sparisce da solo (secondi)
DURATION = 15 * 60

_lock = threading.Lock()
# session_id -> {"id", "at", "present": set, "reached": set}
_store: dict[str, dict] = {}
_last_id = 0


def _current(session_id: str) -> dict | None:
    """Da chiamare con il lock già preso."""
    r = _store.get(session_id)
    if r and time.time() > r["at"] + DURATION:
        _store.pop(session_id, None)
        return None
    return r


def _public(r: dict, connected: set[str], listener_id: str | None) -> dict:
    # Solo chi è ancora collegato: altrimenti si vedrebbe "23 su 22"
    present = r["present"] & connected
    return {
        "id": r["id"],
        "at": r["at"],
        "present": len(present),
        "reached": len((r["reached"] | r["present"]) & connected),
        "total": len(connected),
        # Per l'ospite che chiede: ha già risposto?
        "answered": listener_id in r["present"] if listener_id else False,
    }


def start(session_id: str, connected: set[str]) -> dict:
    """Nuovo appello: sostituisce il precedente e riparte da zero."""
    global _last_id
    with _lock:
        now = time.time()
        # Id legato all'ora: resta diverso anche dopo un riavvio del server
        # (il telefono avvisa solo quando l'id cambia).
        _last_id = max(int(now * 1000), _last_id + 1)
        r = {"id": _last_id, "at": now, "present": set(), "reached": set()}
        _store[session_id] = r
        return _public(r, connected, None)


def get(session_id: str, connected: set[str], listener_id: str | None = None) -> dict | None:
    """Stato dell'appello; se chiede un ospite collegato, risulta raggiunto."""
    with _lock:
        r = _current(session_id)
        if r is None:
            return None
        if listener_id not in connected:
            listener_id = None
        if listener_id:
            r["reached"].add(listener_id)
        return _public(r, connected, listener_id)


def answer(session_id: str, rollcall_id: int, listener_id: str) -> bool:
    """"Ci sono". False se quell'appello non c'è più. Ripetibile senza danni."""
    with _lock:
        r = _current(session_id)
        if r is None or r["id"] != rollcall_id:
            return False
        r["present"].add(listener_id)
        return True


def forget(session_id: str) -> None:
    """La guida chiude l'appello, o fine sessione."""
    with _lock:
        _store.pop(session_id, None)
