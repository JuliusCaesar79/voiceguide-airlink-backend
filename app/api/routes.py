# app/api/routes.py
from __future__ import annotations

import os
import logging
from datetime import datetime, timedelta

import uuid
import time

from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, Request, Header
from sqlalchemy.orm import Session
from sqlalchemy import text

# DB session
from app.db.session import get_db

# Schemi e CRUD
from app.schemas.license import LicenseActivateIn, LicenseActivateOut
from app.schemas.session import SessionOut
from app.crud import license_crud

# Modelli
from app.models.listener import Listener as ListenerModel
from app.models.session import Session as SessionModel  # ⬅️ modello Session
from app.models.license import License as LicenseModel

# Log eventi (non deve mai bloccare il flusso)
from app.core.utils import log_event

# End session centralized logic (DB authoritative)
from app.core.session_end import end_session_logic

# Kill switch internal service (Agora disband)
from app.routers.admin_agora import disband_channel_internal

# Generazione token Agora (best-effort: torna None finché AGORA_APP_CERTIFICATE non è impostato)
from app.core.agora_token import generate_rtc_token, ROLE_PUBLISHER, ROLE_SUBSCRIBER

# Notifiche admin
from app.services.notify import Notifier

# Segnali silenziosi degli ospiti durante il live (in memoria)
from app.core import live_signals
from app.core import live_moments
from app.core import live_cohosts
from app.core import live_meetups
from app.core import live_rollcall
from app.core import tour_story
from app.core.supabase_auth import guide_from_bearer, user_id_from_bearer
from pydantic import BaseModel

# Event Bus (best-effort)
try:
    from app.services.event_bus import queue_event
except Exception:
    queue_event = None

# Router modulari
from app.api import events as events_api

router = APIRouter(prefix="/api", tags=["airlink"])

logger = logging.getLogger("airlink.api")

# =====================================================================
# PROVA GENERALE (2026-11-17)
# Live gratuito di 5 minuti, fino a 5 ascoltatori, senza consumare licenze:
# per fare pratica, provare con un collega o un secondo telefono, convincere
# chi è indeciso. Si crea al volo una licenza "VG-PROVA-…" già attiva; da lì
# il flusso è quello normale (start-session, join-pin, end-session).
# =====================================================================
REHEARSAL_PREFIX = "VG-PROVA-"
REHEARSAL_MINUTES = 5
REHEARSAL_LISTENERS = 5  # il minimo ammesso dal vincolo della tabella licenses
REHEARSAL_PER_HOUR = 10  # per indirizzo IP, contro gli abusi
_rehearsal_hits: dict[str, list[datetime]] = {}


@router.post("/rehearsal", summary="Prova generale: licenza gratuita di 5 minuti")
def create_rehearsal(request: Request, db: Session = Depends(get_db)):
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (
        request.client.host if request.client else "?"
    )
    now = datetime.utcnow()
    recent = [t for t in _rehearsal_hits.get(ip, []) if now - t < timedelta(hours=1)]
    if len(recent) >= REHEARSAL_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many rehearsals")
    recent.append(now)
    _rehearsal_hits[ip] = recent

    lic = LicenseModel(
        code=f"{REHEARSAL_PREFIX}{uuid.uuid4().hex[:8].upper()}",
        duration_minutes=REHEARSAL_MINUTES,
        max_listeners=REHEARSAL_LISTENERS,
        is_active=True,
        activated_at=now,
    )
    db.add(lic)
    db.commit()
    db.refresh(lic)
    try:
        log_event(db, "rehearsal_created", f"code={lic.code}")
    except Exception:
        pass
    return {
        "code": lic.code,
        "max_guests": REHEARSAL_LISTENERS,
        "duration_minutes": REHEARSAL_MINUTES,
    }


# =====================================================================
# Helpers per meta info DB
# =====================================================================
def _table_exists(db: Session, table: str) -> bool:
    q = text(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_name = :t
        LIMIT 1
    """
    )
    return db.execute(q, {"t": table}).first() is not None


def _has_col(db: Session, table: str, col: str) -> bool:
    q = text(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_name = :t AND column_name = :c
        LIMIT 1
    """
    )
    return db.execute(q, {"t": table, "c": col}).first() is not None


def _queue_event_if_ready(
    db: Session,
    background_tasks: BackgroundTasks,
    event_type: str,
    payload: dict,
) -> None:
    try:
        if queue_event is None:
            return
        # Prove generali: niente eventi verso sito/admin (non sono tour veri)
        if str(payload.get("license_code") or "").startswith(REHEARSAL_PREFIX):
            return
        if not _table_exists(db, "event_logs"):
            return
        queue_event(db, background_tasks, event_type, payload)
    except Exception:
        pass


# =====================================================================
# Kill switch helper (best-effort)
# =====================================================================
def _extract_cname_from_session(session: SessionModel) -> str | None:
    """
    Strategia NO-ALEMBIC:
    il modello Session non ha campi cname/channel.
    Usiamo quindi il PIN come channel name Agora (cname).
    """
    v = getattr(session, "pin", None)
    if isinstance(v, str) and v.strip():
        return v.strip()
    return None


def _kill_switch_disband(*, db: Session, session: SessionModel, reason: str) -> dict:
    """
    Kill Switch best-effort: prova a disbandare il canale Agora della sessione.
    NON deve mai bloccare la chiusura DB (end_session_logic lo gestisce già).
    """
    cname = _extract_cname_from_session(session)
    if not cname:
        # Fail soft: log e basta
        try:
            log_event(
                db,
                "KILL_SWITCH_FAIL",
                "missing_cname",
                session_id=str(session.id),
            )
        except Exception:
            pass
        logger.warning("KILL_SWITCH_FAIL session_id=%s missing_cname", session.id)
        return {"ok": False, "error": "missing_cname"}

    # Chiamata reale: funzione interna che parla con Agora
    result = disband_channel_internal(cname=cname, time=60, privileges=["join_channel"])
    return {"ok": True, "cname": cname, "result": result}


# =====================================================================
# ATTIVA LICENZA
# =====================================================================
@router.post(
    "/activate-license",
    response_model=LicenseActivateOut,
    summary="Attiva una licenza (client → guida)",
)
def activate_license_endpoint(
    payload: LicenseActivateIn,
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    lic, rem_or_err = license_crud.activate_license(db, payload.license_code)

    if lic is None:
        if rem_or_err == "license_not_found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="License not found",
            )
        if rem_or_err == "license_used":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="License already used",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(rem_or_err),
        )

    max_guests = int(getattr(lic, "max_listeners", 25) or 25)

    try:
        log_event(db, "license_activated", f"code={payload.license_code}")
    except Exception:
        pass

    _queue_event_if_ready(
        db,
        background_tasks,
        "license_activated",
        {
            "license_code": payload.license_code,
            "license_id": str(lic.id),
            "remaining_minutes": rem_or_err,
            "activated_at": lic.activated_at.isoformat()
            if getattr(lic, "activated_at", None)
            else None,
            "max_guests": max_guests,
        },
    )

    return {
        "id": str(lic.id),
        "code": lic.code,
        "is_active": lic.is_active,
        "activated_at": lic.activated_at,
        "remaining_minutes": rem_or_err,
        "max_guests": max_guests,
    }


# =====================================================================
# START SESSION
# =====================================================================
@router.post(
    "/start-session",
    response_model=SessionOut,
    summary="Avvia una sessione voce (guida)",
)
def start_session_endpoint(
    license_code: str,
    max_listeners: int | None = None,
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    authorization: str | None = Header(default=None),
):
    lic = license_crud.get_license_by_code(db, license_code)
    if not lic:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="License not found",
        )

    session, err = license_crud.start_session_for_license(
        db, lic, requested_max_listeners=max_listeners
    )
    if err:
        mapping = {
            "license_not_active": (status.HTTP_409_CONFLICT, "License not active"),
            "license_expired": (status.HTTP_409_CONFLICT, "License expired"),
            "invalid_max_listeners": (status.HTTP_422_UNPROCESSABLE_ENTITY, "invalid max_listeners"),
            "pin_generation_failed": (status.HTTP_500_INTERNAL_SERVER_ERROR, "pin_generation_failed"),
        }
        sc, msg = mapping.get(err, (status.HTTP_500_INTERNAL_SERVER_ERROR, err))
        raise HTTPException(status_code=sc, detail=msg)

    resumed = bool(getattr(session, "resumed", False))

    # Guida collegata al live (solo se il token del suo account è valido).
    # Al rientro non cambiamo la guida già registrata.
    guide = guide_from_bearer(authorization)
    if guide and not (resumed and getattr(session, "guide_user_id", None)):
        try:
            session.guide_user_id = guide["id"]
            session.guide_name = guide["name"]
            session.guide_greeting = guide["greeting"]
            db.add(session)
            db.commit()
            db.refresh(session)
        except Exception:
            db.rollback()
            logger.exception("guide_user_id non salvato per la sessione %s", session.id)

    if resumed:
        # Rientro della guida nello stesso tour: nuovo token, nessuna notifica
        try:
            log_event(db, "session_resumed", f"pin={session.pin}", session_id=str(session.id))
        except Exception:
            pass
        remaining_seconds = max(60, int((session.expires_at - datetime.utcnow()).total_seconds()))
        session.agora_token = generate_rtc_token(
            channel_name=session.pin,
            uid=0,
            role=ROLE_PUBLISHER,
            expire_seconds=remaining_seconds,
        )
        return session

    try:
        log_event(
            db,
            "session_started",
            f"pin={session.pin}",
            session_id=str(session.id),
        )
    except Exception:
        pass

    _queue_event_if_ready(
        db,
        background_tasks,
        "session_started",
        {
            "session_id": str(session.id),
            "license_code": license_code,
            "pin": session.pin,
            "max_listeners": max_listeners,
            "started_at": session.started_at.isoformat()
            if getattr(session, "started_at", None)
            else None,
        },
    )

    # Token Agora per la guida (ruolo publisher): None finché l'App Certificate
    # non è configurato lato Agora, l'app in quel caso resta su modalità solo-AppId
    remaining_seconds = max(60, int((session.expires_at - datetime.utcnow()).total_seconds()))
    session.agora_token = generate_rtc_token(
        channel_name=session.pin,
        uid=0,
        role=ROLE_PUBLISHER,
        expire_seconds=remaining_seconds,
    )

    try:
        if license_code.startswith(REHEARSAL_PREFIX):
            return session  # prova generale: nessuna notifica all'admin
        n = Notifier()
        n.notify(
            "Session Started",
            {
                "event": "session_started",
                "session_id": str(session.id),
                "license_code": license_code,
                "pin": session.pin,
            },
        )
    except Exception:
        pass

    return session


# =====================================================================
# JOIN PIN (ospite)
# =====================================================================
@router.post("/join-pin", summary="Entra in una sessione tramite PIN (ascoltatore)")
def join_pin_endpoint(
    pin: str,
    display_name: str | None = None,
    listener_id: str | None = None,
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    listener, err = license_crud.join_session_by_pin(db, pin, display_name, listener_id)
    if err:
        mapping = {
            "session_not_found": (status.HTTP_404_NOT_FOUND, "Session not found"),
            "session_expired": (status.HTTP_410_GONE, "Session expired"),
            "session_full": (status.HTTP_409_CONFLICT, "Session full"),
        }
        sc, msg = mapping.get(err, (status.HTTP_400_BAD_REQUEST, err))
        raise HTTPException(status_code=sc, detail=msg)

    try:
        log_event(
            db,
            "listener_joined",
            f"listener={listener.id}",
            session_id=str(listener.session_id),
        )
    except Exception:
        pass

    _queue_event_if_ready(
        db,
        background_tasks,
        "listener_joined",
        {
            "session_id": str(listener.session_id),
            "listener_id": str(listener.id),
            "pin": pin,
            "display_name": display_name,
        },
    )

    # Token Agora per l'ospite (ruolo subscriber, solo ascolto): None finché
    # l'App Certificate non è configurato lato Agora
    remaining_seconds = max(60, int((listener.session.expires_at - datetime.utcnow()).total_seconds()))
    agora_token = generate_rtc_token(
        channel_name=pin,
        uid=0,
        role=ROLE_SUBSCRIBER,
        expire_seconds=remaining_seconds,
    )

    return {
        "id": str(listener.id),
        "session_id": str(listener.session_id),
        "joined_at": listener.joined_at,
        "agora_token": agora_token,
        # Ricordo del tour: chi è la guida (None se il live è partito senza account)
        "guide_user_id": getattr(listener.session, "guide_user_id", None),
    }


# =====================================================================
# GET LISTENER STATUS
# =====================================================================
@router.get(
    "/listeners/{listener_id}",
    summary="Stato listener (polling ospite)",
)
def get_listener_status(
    listener_id: str,
    db: Session = Depends(get_db),
):
    listener = (
        db.query(ListenerModel)
        .filter(ListenerModel.id == listener_id)
        .first()
    )

    if listener is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listener not found",
        )

    return {
        "id": str(listener.id),
        "session_id": str(listener.session_id),
        "is_connected": listener.is_connected,
        "joined_at": listener.joined_at,
        "left_at": listener.left_at,
    }


# =====================================================================
# LEAVE LISTENER
# =====================================================================
@router.post(
    "/listeners/{listener_id}/leave",
    summary="Lascia il tour (ascoltatore)",
)
def leave_listener_endpoint(
    listener_id: str,
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    listener = (
        db.query(ListenerModel)
        .filter(ListenerModel.id == listener_id)
        .first()
    )

    if listener is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Listener not found",
        )

    if not listener.is_connected:
        return {
            "ok": True,
            "listener_id": str(listener.id),
            "session_id": str(listener.session_id),
            "status": "already_disconnected",
        }

    listener.disconnect()

    try:
        log_event(
            db,
            "listener_left",
            f"listener={listener.id};reason=manual_leave",
            session_id=str(listener.session_id),
        )
    except Exception:
        pass

    _queue_event_if_ready(
        db,
        background_tasks,
        "listener_left",
        {
            "session_id": str(listener.session_id),
            "listener_id": str(listener.id),
            "reason": "manual_leave",
        },
    )

    db.commit()
    db.refresh(listener)

    return {
        "ok": True,
        "listener_id": str(listener.id),
        "session_id": str(listener.session_id),
        "status": "disconnected",
    }


# =====================================================================
# END SESSION
# =====================================================================
@router.post("/end-session", summary="Termina una sessione (guida/admin)")
def end_session_endpoint(
    session_id: str,
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    session = (
        db.query(SessionModel)
        .filter(SessionModel.id == session_id)
        .first()
    )
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )

    end_session_logic(
        db=db,
        session_id=session.id,
        reason="manual",
        event_logger=log_event,
        kill_switch=_kill_switch_disband,
    )

    _queue_event_if_ready(
        db,
        background_tasks,
        "session_ended",
        {"session_id": session_id},
    )

    live_signals.forget(str(session.id))
    live_moments.forget(str(session.id))
    live_cohosts.forget(str(session.id))
    live_meetups.forget(str(session.id))
    live_rollcall.forget(str(session.id))

    return {"ok": True}


# =====================================================================
# SEGNALI SILENZIOSI (2026-11-18)
# L'ospite: "Non sento", "Più piano", "Ho una domanda", "👍".
# La guida li vede in /sessions/{id}/status ("signals") e li può azzerare.
# =====================================================================
class SignalIn(BaseModel):
    kind: str


class SignalClearIn(BaseModel):
    kind: str | None = None


@router.post("/listeners/{listener_id}/signal", summary="Segnale silenzioso alla guida (ospite)")
def send_listener_signal(listener_id: str, body: SignalIn, db: Session = Depends(get_db)):
    if body.kind not in live_signals.KINDS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown signal")
    try:
        lid = uuid.UUID(listener_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listener not found")
    listener = db.query(ListenerModel).filter(ListenerModel.id == lid).first()
    if listener is None or not listener.is_connected:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listener not found")
    session = db.query(SessionModel).filter(SessionModel.id == listener.session_id).first()
    if session is None or not session.is_active or session.expires_at <= datetime.utcnow():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Session not active")
    accepted = live_signals.add(str(session.id), str(listener.id), body.kind)
    return {"ok": True, "accepted": accepted}


@router.post("/sessions/{session_id}/signals/clear", summary="La guida azzera i segnali visti")
def clear_session_signals(session_id: str, body: SignalClearIn | None = None):
    live_signals.clear(session_id, body.kind if body else None)
    return {"ok": True}


# =====================================================================
# "GUARDATE QUI" (2026-12-02)
# La guida manda una foto durante il live; gli ospiti la vedono nello stato
# della sessione ("moment"). Solo la guida collegata al live può farlo.
# =====================================================================
class MomentIn(BaseModel):
    image_url: str
    caption: str | None = None


# Le foto arrivano solo dal nostro archivio (Cloudflare R2 di Itinerarium).
_MOMENT_URL_PREFIXES = tuple(
    p.strip()
    for p in (
        os.getenv("MOMENT_URL_PREFIXES")
        or "https://pub-71a54c00e42d42d9a23abfde0a5d19c0.r2.dev/"
    ).split(",")
    if p.strip()
)


def _session_and_role_or_403(
    db: Session, session_id: str, authorization: str | None, allow_cohost: bool = True
) -> tuple[SessionModel, str]:
    """La sessione e chi chiama: "guide" (principale) o "cohost" (seconda guida)."""
    try:
        sid = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    session = db.query(SessionModel).filter(SessionModel.id == sid).first()
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    caller = user_id_from_bearer(authorization)
    guide_uid = getattr(session, "guide_user_id", None)
    if caller and guide_uid and str(guide_uid) == str(caller):
        return session, "guide"
    if allow_cohost and caller and live_cohosts.cohost_uid(str(session.id)) == str(caller):
        return session, "cohost"
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the guide")


def _guide_session_or_403(db: Session, session_id: str, authorization: str | None) -> SessionModel:
    """Guida principale o seconda guida."""
    return _session_and_role_or_403(db, session_id, authorization)[0]


def _session_live(session: SessionModel) -> bool:
    return bool(session.is_active) and session.expires_at > datetime.utcnow()


@router.post("/sessions/{session_id}/moment", summary="La guida mostra una foto agli ospiti")
def set_session_moment(
    session_id: str,
    body: MomentIn,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    if not _session_live(session):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Session not active")
    url = (body.image_url or "").strip()
    if not url.startswith(_MOMENT_URL_PREFIXES) or len(url) > 500:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid image")
    caption = (body.caption or "").strip()[:120] or None
    moment = live_moments.set_moment(str(session.id), url, caption)
    tour_story.add_photo(db, session, url)
    return {"ok": True, "moment": moment}


@router.delete("/sessions/{session_id}/moment", summary="La guida toglie la foto")
def clear_session_moment(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    current = live_moments.get(str(session.id))
    live_moments.clear(str(session.id))
    # "Togli" = non doveva esserci: via anche dal Racconto. "Cambia" invece la lascia.
    if current:
        tour_story.remove_photo(db, session, current["url"])
    return {"ok": True}


# =====================================================================
# RACCONTO DEL TOUR (2026-12-26)
# La cartolina che l'ospite vede quando il tour finisce o quando esce.
# =====================================================================
@router.get("/sessions/{session_id}/story", summary="Racconto del tour (ospite, a fine tour)")
def get_tour_story(session_id: str, listener_id: str | None = None, db: Session = Depends(get_db)):
    try:
        sid = uuid.UUID(session_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    session = db.query(SessionModel).filter(SessionModel.id == sid).first()
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    listener = None
    if listener_id:
        try:
            listener = (
                db.query(ListenerModel)
                .filter(ListenerModel.id == uuid.UUID(listener_id), ListenerModel.session_id == sid)
                .first()
            )
        except ValueError:
            listener = None
    return tour_story.build(session, listener)


# =====================================================================
# DUE GUIDE NELLO STESSO TOUR (2026-12-02)
# La principale crea un codice; la seconda guida (con account) entra e riceve
# il permesso di parlare. Ognuna dice se è in onda, l'altra lo vede nello stato.
# =====================================================================
@router.post("/sessions/{session_id}/cohost-invite", summary="Codice per invitare una seconda guida")
def cohost_invite(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session, _ = _session_and_role_or_403(db, session_id, authorization, allow_cohost=False)
    if not _session_live(session):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Session not active")
    return {"code": live_cohosts.invite(str(session.id))}


@router.post("/cohost/join", summary="La seconda guida entra nel tour con il codice")
def cohost_join(
    code: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    caller = user_id_from_bearer(authorization)
    if not caller:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in required")
    sid = live_cohosts.session_for_code(code)
    if not sid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Code not found")
    session = db.query(SessionModel).filter(SessionModel.id == uuid.UUID(sid)).first()
    if session is None or not _session_live(session):
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="Session expired")
    if str(getattr(session, "guide_user_id", None) or "") == str(caller):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Same guide")
    if not live_cohosts.join(sid, str(caller)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cohost already present")
    remaining = max(60, int((session.expires_at - datetime.utcnow()).total_seconds()))
    try:
        log_event(db, "cohost_joined", f"user={caller}", session_id=sid)
    except Exception:
        pass
    return {
        "session_id": sid,
        "pin": session.pin,
        "max_listeners": session.max_listeners,
        "remaining_seconds": remaining,
        # Seconda guida: anche lei trasmette (publisher)
        "agora_token": generate_rtc_token(
            channel_name=session.pin, uid=0, role=ROLE_PUBLISHER, expire_seconds=remaining
        ),
    }


@router.post("/sessions/{session_id}/cohost-leave", summary="La seconda guida esce")
def cohost_leave(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session, role = _session_and_role_or_403(db, session_id, authorization)
    if role == "cohost":
        live_cohosts.leave(str(session.id))
    return {"ok": True}


class OnAirIn(BaseModel):
    on_air: bool


@router.post("/sessions/{session_id}/on-air", summary="Guida o seconda guida: in onda / in pausa")
def set_on_air(
    session_id: str,
    body: OnAirIn,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session, role = _session_and_role_or_403(db, session_id, authorization)
    live_cohosts.set_on_air(str(session.id), role, body.on_air)
    return {"ok": True}


# =====================================================================
# RITROVO E "DOV'È IL GRUPPO?" (2026-12-02)
# =====================================================================
def _valid_coords(lat: float, lng: float) -> bool:
    return -90 <= lat <= 90 and -180 <= lng <= 180 and not (lat == 0 and lng == 0)


class MeetupIn(BaseModel):
    lat: float
    lng: float
    minutes: int
    note: str | None = None


@router.post("/sessions/{session_id}/meetup", summary="La guida fissa un ritrovo")
def set_meetup(
    session_id: str,
    body: MeetupIn,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    if not _session_live(session):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Session not active")
    if not _valid_coords(body.lat, body.lng) or not (1 <= body.minutes <= 120):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid meetup")
    note = (body.note or "").strip()[:100] or None
    return {"ok": True, "meetup": live_meetups.set_meetup(str(session.id), body.lat, body.lng, body.minutes, note)}


@router.delete("/sessions/{session_id}/meetup", summary="La guida toglie il ritrovo")
def clear_meetup(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    live_meetups.clear_meetup(str(session.id))
    return {"ok": True}


class LocationIn(BaseModel):
    lat: float
    lng: float


@router.post("/sessions/{session_id}/guide-location", summary="La guida condivide dove si trova")
def set_guide_location(
    session_id: str,
    body: LocationIn,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    if not _session_live(session):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Session not active")
    if not _valid_coords(body.lat, body.lng):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid location")
    live_meetups.set_location(str(session.id), body.lat, body.lng)
    return {"ok": True}


@router.delete("/sessions/{session_id}/guide-location", summary="La guida smette di condividere la posizione")
def clear_guide_location(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    live_meetups.clear_location(str(session.id))
    return {"ok": True}


# =====================================================================
# "CI SIAMO TUTTI?" (2026-12-26)
# La guida fa l'appello, l'ospite tocca "Ci sono", la guida vede il conto.
# =====================================================================
def _connected_ids(session: SessionModel) -> set[str]:
    return {str(l.id) for l in session.listeners if l.is_connected}


@router.post("/sessions/{session_id}/rollcall", summary="La guida fa l'appello")
def start_rollcall(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    if not _session_live(session):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Session not active")
    return {"ok": True, "rollcall": live_rollcall.start(str(session.id), _connected_ids(session))}


@router.delete("/sessions/{session_id}/rollcall", summary="La guida chiude l'appello")
def end_rollcall(
    session_id: str,
    db: Session = Depends(get_db),
    authorization: str | None = Header(default=None),
):
    session = _guide_session_or_403(db, session_id, authorization)
    live_rollcall.forget(str(session.id))
    return {"ok": True}


class PresentIn(BaseModel):
    rollcall_id: int


@router.post("/listeners/{listener_id}/present", summary="L'ospite risponde all'appello")
def answer_rollcall(listener_id: str, body: PresentIn, db: Session = Depends(get_db)):
    try:
        lid = uuid.UUID(listener_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listener not found")
    listener = db.query(ListenerModel).filter(ListenerModel.id == lid).first()
    if listener is None or not listener.is_connected:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Listener not found")
    if not live_rollcall.answer(str(listener.session_id), body.rollcall_id, str(listener.id)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Rollcall closed")
    return {"ok": True}


# =====================================================================
# SESSION STATUS (polling guida)
# =====================================================================
@router.get(
    "/sessions/{session_id}/status",
    summary="Stato sessione (guida - polling)",
)
def get_session_status_endpoint(
    session_id: str,
    listener_id: str | None = None,
    db: Session = Depends(get_db),
):
    session = (
        db.query(SessionModel)
        .filter(SessionModel.id == session_id)
        .first()
    )

    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )

    now = datetime.utcnow()
    remaining_seconds = int((session.expires_at - now).total_seconds())
    if remaining_seconds < 0:
        remaining_seconds = 0

    return {
        "id": str(session.id),
        "pin": session.pin,
        "is_active": session.is_active and remaining_seconds > 0,
        "max_listeners": session.max_listeners,
        "current_listeners": session.active_listeners,
        "started_at": session.started_at,
        "ended_at": session.ended_at,
        "expires_at": session.expires_at,
        "remaining_seconds": remaining_seconds,
        # Segnali silenziosi recenti: quante persone per tipo
        "signals": live_signals.counts(str(session.id)),
        # Totali dall'inizio (riepilogo di fine tour)
        "signals_total": live_signals.totals(str(session.id)),
        # "Guardate qui": la foto che la guida sta mostrando (o null)
        "moment": live_moments.get(str(session.id)),
        # Due guide: invito, seconda guida collegata, chi è in onda
        "cohost": live_cohosts.status(str(session.id)),
        # Ritrovo e posizione della guida (se la condivide), con l'ora del server
        "meetup": live_meetups.get_meetup(str(session.id)),
        "guide_location": live_meetups.get_location(str(session.id)),
        # "Ci siamo tutti?": solo i numeri (o null). L'ospite passa listener_id:
        # così la guida sa quanti telefoni hanno ricevuto l'appello
        "rollcall": live_rollcall.get(str(session.id), _connected_ids(session), listener_id),
        "server_time": time.time(),
    }


# =====================================================================
# Admin quick stats
# =====================================================================
@router.get(
    "/admin/quick-stats",
    summary="Quick stats backend (admin)",
    tags=["admin"],
)
def admin_quick_stats(
    db: Session = Depends(get_db),
):
    now = datetime.utcnow()
    since = now - timedelta(hours=24)
    version = os.getenv("APP_VERSION", "dev")

    db_ok = True
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False

    sessions_24h = None
    listeners_24h = None
    events_24h = None
    recent_sessions = []

    if _table_exists(db, "sessions"):
        has_started_at = _has_col(db, "sessions", "started_at")

        if has_started_at:
            sessions_24h = db.execute(
                text(
                    """
                SELECT COUNT(*)::bigint
                FROM sessions
                WHERE started_at >= :since
            """
                ),
                {"since": since},
            ).scalar()

    return {
        "status": "ok" if db_ok else "degraded",
        "version": version,
        "now_utc": now.isoformat() + "Z",
        "window_hours": 24,
        "db_ok": db_ok,
        "counters": {
            "sessions_last_24h": sessions_24h,
            "listeners_last_24h": listeners_24h,
            "events_last_24h": events_24h,
        },
        "recent_sessions": recent_sessions,
    }


# =====================================================================
# Mount router relativi
# =====================================================================
router.include_router(events_api.router)