# app/core/deleted_accounts.py
"""
Account eliminati (2026-12-27): nei tour già fatti restano id, nome e saluto
della guida e le foto mostrate. Quando la guida elimina l'account si tolgono.
Restano i dati tecnici del tour (orari, licenza, numero di ospiti).

Chi è stato eliminato lo dice Itinerarium, che gestisce gli account (è l'unico
con la chiave di servizio di Supabase). Si agisce solo su un "deleted"
esplicito: se la risposta manca o non è chiara, non si tocca niente.

Modifica i dati solo con ACCOUNT_CLEANUP_ENABLED=1; altrimenti conta e basta.
"""
from __future__ import annotations

import logging
import os
import re
import uuid

import requests
from sqlalchemy.orm import Session

from app.models.event import Event
from app.models.session import Session as SessionModel

logger = logging.getLogger("uvicorn.error")

DEFAULT_CHECK_URL = "https://tourbook.voiceguideapp.com/api/app/accounts/check"
BATCH = 50
# Seconda guida: log_event(..., "cohost_joined", f"user={id}")
_COHOST_EVENT = "cohost_joined"
_COHOST_USER = re.compile(r"^user=([0-9a-fA-F-]{36})$")


def enabled() -> bool:
    return os.getenv("ACCOUNT_CLEANUP_ENABLED") == "1"


def _is_uuid(value: str | None) -> bool:
    try:
        return bool(value) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def fetch_deleted(ids: list[str]) -> set[str]:
    """Gli id eliminati. Qualsiasi risposta incompleta solleva un errore."""
    r = requests.post(os.getenv("ACCOUNT_CHECK_URL") or DEFAULT_CHECK_URL, json={"ids": ids}, timeout=30)
    r.raise_for_status()
    accounts = r.json()["accounts"]
    if any(accounts.get(i) not in ("exists", "deleted") for i in ids):
        raise ValueError("risposta incompleta sugli account")
    return {i for i in ids if accounts[i] == "deleted"}


def forget_deleted_guides(db: Session, *, apply: bool, check=fetch_deleted) -> dict[str, int]:
    guides = {g for (g,) in db.query(SessionModel.guide_user_id).filter(SessionModel.guide_user_id.isnot(None)).distinct()}
    cohosts: dict[str, list] = {}
    for event_id, text in db.query(Event.id, Event.description).filter(Event.type == _COHOST_EVENT):
        m = _COHOST_USER.match(text or "")
        if m:
            cohosts.setdefault(m.group(1), []).append(event_id)

    ids = sorted(i for i in guides | set(cohosts) if _is_uuid(i))
    deleted: set[str] = set()
    for n in range(0, len(ids), BATCH):
        deleted |= check(ids[n : n + BATCH])

    result = {"accounts": len(ids), "deleted": len(deleted), "sessions": 0, "events": 0}
    if not deleted:
        return result

    # Un tour ancora aperto non si tocca: ci si ripassa al giro dopo
    sessions = db.query(SessionModel).filter(SessionModel.guide_user_id.in_(deleted), SessionModel.is_active.is_(False))
    events = [e for guide in deleted for e in cohosts.get(guide, [])]
    if not apply:
        return {**result, "sessions": sessions.count(), "events": len(events)}

    try:
        result["sessions"] = sessions.update(
            {
                SessionModel.guide_user_id: None,
                SessionModel.guide_name: None,
                SessionModel.guide_greeting: None,
                SessionModel.story_photos: None,
            },
            synchronize_session=False,
        )
        if events:
            result["events"] = (
                db.query(Event).filter(Event.id.in_(events)).update({Event.description: "user=eliminato"}, synchronize_session=False)
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    return result
