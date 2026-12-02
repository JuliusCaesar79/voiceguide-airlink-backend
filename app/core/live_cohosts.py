# app/core/live_cohosts.py
"""
Due guide nello stesso tour (2026-12-02).

La guida principale crea un codice d'invito; una seconda guida (con il suo
account) lo inserisce ed entra nel live con il permesso di parlare. Il
microfono "passa" tra le due: ognuna vede se l'altra è in onda.

Come segnali e foto è un'informazione del live: in memoria (un solo
processo), senza database. Una sola seconda guida per tour.
"""
from __future__ import annotations

import secrets
import threading

_lock = threading.Lock()
# session_id -> {"code": str, "cohost_uid": str | None}
_by_session: dict[str, dict] = {}
# code -> session_id
_codes: dict[str, str] = {}
# session_id -> {"guide": bool, "cohost": bool}
_on_air: dict[str, dict[str, bool]] = {}


def invite(session_id: str) -> str:
    """Codice d'invito (sempre lo stesso per lo stesso live)."""
    with _lock:
        entry = _by_session.get(session_id)
        if entry:
            return entry["code"]
        for _ in range(50):
            code = f"{secrets.randbelow(1_000_000):06d}"
            if code not in _codes:
                break
        _codes[code] = session_id
        _by_session[session_id] = {"code": code, "cohost_uid": None}
        return code


def session_for_code(code: str) -> str | None:
    with _lock:
        return _codes.get((code or "").strip())


def join(session_id: str, user_id: str) -> bool:
    """False se il posto di seconda guida è già di un altro account."""
    with _lock:
        entry = _by_session.get(session_id)
        if not entry:
            return False
        if entry["cohost_uid"] and entry["cohost_uid"] != user_id:
            return False
        entry["cohost_uid"] = user_id
        return True


def cohost_uid(session_id: str) -> str | None:
    with _lock:
        entry = _by_session.get(session_id)
        return entry["cohost_uid"] if entry else None


def leave(session_id: str) -> None:
    with _lock:
        entry = _by_session.get(session_id)
        if entry:
            entry["cohost_uid"] = None
        state = _on_air.get(session_id)
        if state:
            state["cohost"] = False


def set_on_air(session_id: str, who: str, on_air: bool) -> None:
    with _lock:
        state = _on_air.setdefault(session_id, {"guide": False, "cohost": False})
        state[who] = bool(on_air)


def status(session_id: str) -> dict:
    with _lock:
        entry = _by_session.get(session_id)
        state = _on_air.get(session_id) or {"guide": False, "cohost": False}
        return {
            "invited": bool(entry),
            "connected": bool(entry and entry["cohost_uid"]),
            "on_air": dict(state),
        }


def forget(session_id: str) -> None:
    """A fine sessione."""
    with _lock:
        entry = _by_session.pop(session_id, None)
        if entry:
            _codes.pop(entry["code"], None)
        _on_air.pop(session_id, None)
