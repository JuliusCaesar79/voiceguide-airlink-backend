# app/core/tour_story.py
"""
"Racconto del tour" (2026-12-26): la cartolina di fine tour per l'ospite.

Mette insieme nome e saluto della guida, durata e foto mostrate con "Guardate
qui". Le foto si salvano nel database (non in memoria): il Racconto si legge a
tour finito e deve resistere a un riavvio del server.

Salvare una foto nel Racconto non deve mai bloccare la diretta.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.listener import Listener as ListenerModel
from app.models.session import Session as SessionModel

logger = logging.getLogger("airlink.tour_story")

# Limite di sicurezza: oltre, si tengono le più recenti
MAX_PHOTOS = 60


def _photos(session: SessionModel) -> list[dict]:
    try:
        data = json.loads(session.story_photos or "[]")
        return [p for p in data if isinstance(p, dict) and p.get("url")]
    except Exception:
        return []


def _save(db: Session, session: SessionModel, photos: list[dict]) -> None:
    try:
        session.story_photos = json.dumps(photos[-MAX_PHOTOS:])
        db.add(session)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Racconto: foto non salvate")


def add_photo(db: Session, session: SessionModel, url: str) -> None:
    # La stessa foto mostrata due volte compare una volta sola
    photos = [p for p in _photos(session) if p["url"] != url]
    photos.append({"url": url, "at": time.time()})
    _save(db, session, photos)


def remove_photo(db: Session, session: SessionModel, url: str) -> None:
    _save(db, session, [p for p in _photos(session) if p["url"] != url])


def _utc(d: datetime | None) -> datetime | None:
    """
    Data in UTC senza fuso. Nel database vero listeners.left_at ha il fuso
    (timestamptz), le altre colonne no: senza questo passaggio il confronto
    fallisce e la cartolina non arriva a chi risulta uscito.
    """
    if d is None or d.tzinfo is None:
        return d
    return d.astimezone(timezone.utc).replace(tzinfo=None)


def _epoch(d: datetime) -> float:
    """d: UTC senza fuso (vedi _utc)."""
    return d.replace(tzinfo=timezone.utc).timestamp()


def build(session: SessionModel, listener: ListenerModel | None) -> dict:
    now = datetime.utcnow()
    end = min(_utc(session.ended_at) or now, _utc(session.expires_at), now)
    # Chi è uscito prima: racconto fino alla sua uscita
    if listener is not None and listener.left_at:
        end = min(end, _utc(listener.left_at))
    # Durata per l'ospite: da quando è entrato, non da quando esiste il PIN
    start = _utc(listener.joined_at if listener is not None else session.started_at)
    end_s = _epoch(end)
    return {
        "guide_name": session.guide_name,
        "greeting": session.guide_greeting,
        "started_at": _epoch(start),
        "minutes": max(1, round((end - start).total_seconds() / 60)),
        "photos": [p["url"] for p in _photos(session) if float(p.get("at") or 0) <= end_s],
    }
