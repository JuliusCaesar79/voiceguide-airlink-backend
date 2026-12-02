# app/core/live_moments.py
"""
"Guardate qui" durante il live (2026-12-02).

La guida, mentre parla, manda una foto (un dettaglio dell'opera, una mappa,
com'era il luogo un tempo): compare sul telefono di tutti gli ospiti, dentro
lo stato della sessione che già leggono ogni pochi secondi.

Come i segnali silenziosi è un'informazione del momento: si tiene in memoria
(il backend gira in un solo processo), senza database. Una foto alla volta:
la nuova sostituisce la precedente; la guida può toglierla.
"""
from __future__ import annotations

import threading
import time

_lock = threading.Lock()
# session_id -> {"id": int, "url": str, "caption": str | None, "at": float}
_store: dict[str, dict] = {}
_counter = 0


def set_moment(session_id: str, url: str, caption: str | None) -> dict:
    global _counter
    with _lock:
        _counter += 1
        moment = {"id": _counter, "url": url, "caption": caption or None, "at": time.time()}
        _store[session_id] = moment
        return dict(moment)


def get(session_id: str) -> dict | None:
    with _lock:
        m = _store.get(session_id)
        return dict(m) if m else None


def clear(session_id: str) -> None:
    with _lock:
        _store.pop(session_id, None)


def forget(session_id: str) -> None:
    """A fine sessione."""
    clear(session_id)
