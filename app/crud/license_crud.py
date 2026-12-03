# app/crud/license_crud.py
import uuid
from typing import Optional, Dict, Any, List, Tuple
from datetime import timedelta
from sqlalchemy.orm import Session
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from app.models.license import License
from app.models.session import Session as SessionModel
from app.models.listener import Listener
from app.core.utils import gen_pin, utcnow, compute_expiry
from app.core.session_end import end_session_logic  # NEW: usa la logica centralizzata
from app.routers.admin_agora import channel_audience_count_internal

PIN_GENERATION_TRIES = 6

# Set coerente con il vincolo DB (ck_license_max_listeners_allowed)
ALLOWED_MAX_LISTENERS = {5, 10, 15, 25, 35, 50, 100}

# =========================
#  LOOKUP / ACTIVATION
# =========================
def get_license_by_code(db: Session, code: str) -> Optional[License]:
    return db.query(License).filter(License.code == code).first()


def get_live_session_for_license(db: Session, lic: License) -> Optional[SessionModel]:
    """
    Il tour di questa licenza ancora in corso (attivo e non scaduto), se c'è.

    Serve al RIENTRO DELLA GUIDA: se l'app viene chiusa per sbaglio (es. tolta
    dalle app recenti) la guida reinserisce la stessa licenza e ritrova lo
    STESSO tour, con lo stesso PIN e gli ospiti ancora collegati, invece di
    "Licenza già usata".
    """
    if getattr(lic, "revoked_at", None) is not None:
        return None
    return (
        db.query(SessionModel)
        .filter(
            SessionModel.license_id == lic.id,
            SessionModel.is_active.is_(True),
            SessionModel.expires_at > utcnow(),
        )
        .order_by(SessionModel.started_at.desc())
        .first()
    )


def activate_license(
    db: Session,
    code: str,
) -> Tuple[Optional[License], Optional[int] | str]:
    """
    Attiva o verifica una licenza e restituisce (License, remaining_minutes).

    Ritorni possibili:
    - (None, "license_not_found") se il codice non esiste.
    - (None, "license_used") se la licenza è già stata usata/consumata.
    - (License, remaining_minutes) in tutti gli altri casi validi.

    Logica:
    - Se la licenza è "fresca" (activated_at is None): prima attivazione → imposta activated_at = now
      e is_active = True, remaining = duration_minutes.
    - Se è già attiva (activated_at non null e is_active True) → calcola remaining in base al tempo trascorso.
    - Se è già attivata ma non più attiva (is_active False) → la consideriamo CONSUMATA
      secondo la regola "una licenza = un tour secco".
    """
    lic = get_license_by_code(db, code)
    if not lic:
        return None, "license_not_found"

    now = utcnow()

    # durata di fallback se il campo non esiste o è null
    duration_minutes = int(getattr(lic, "duration_minutes", 240) or 240)

    activated_at = getattr(lic, "activated_at", None)
    is_active = bool(getattr(lic, "is_active", False))

    # Caso: licenza già attivata in passato ma non più attiva
    # -> per la nostra regola commerciale, la trattiamo come "già usata".
    # TRANNE se il suo tour è ancora in corso: è un rientro della guida
    # (app chiusa per sbaglio) e la lasciamo passare.
    if activated_at is not None and not is_active:
        live = get_live_session_for_license(db, lic)
        if live is None:
            return None, "license_used"
        remaining = max(0, int((live.expires_at - now).total_seconds() / 60.0))
        return lic, remaining

    # Prima attivazione: la licenza non era mai stata attivata
    if activated_at is None:
        lic.is_active = True
        if hasattr(lic, "activated_at"):
            lic.activated_at = now
        if hasattr(lic, "updated_at"):
            lic.updated_at = now

        db.add(lic)
        db.commit()
        db.refresh(lic)
        return lic, duration_minutes

    # Caso: licenza già attiva (activated_at valorizzato, is_active True)
    elapsed_minutes = max(0, int((now - activated_at).total_seconds() / 60.0))
    remaining = max(0, duration_minutes - elapsed_minutes)

    # opzionale: aggiorna updated_at
    if hasattr(lic, "updated_at"):
        lic.updated_at = now
        db.add(lic)
        db.commit()
        db.refresh(lic)

    return lic, remaining


# =========================
#  SESSION MANAGEMENT
# =========================
def start_session_for_license(
    db: Session,
    license_obj: License,
    requested_max_listeners: int = None,
):
    """
    Avvia una sessione collegata a una licenza.

    Regole:
    - La licenza deve essere attiva (is_active True) e con activated_at valorizzato.
    - La licenza non deve essere scaduta rispetto a duration_minutes.
    - max_listeners deve rientrare in ALLOWED_MAX_LISTENERS.
    - CREA UNA SOLA SESSIONE PER LICENZA:
      appena viene creata una sessione, la licenza viene marcata come non attiva
      (consumata) secondo la regola "una licenza = un tour secco".
    """
    now = utcnow()

    # Rientro della guida: il tour di questa licenza è ancora in corso →
    # restituiamo LO STESSO tour (stesso PIN, ospiti ancora collegati).
    live = get_live_session_for_license(db, license_obj)
    if live is not None:
        live.resumed = True  # attributo solo in memoria, letto dall'endpoint
        return live, None

    # check license attiva e marcata come attivata
    if not getattr(license_obj, "is_active", False) or not getattr(license_obj, "activated_at", None):
        return None, "license_not_active"

    duration_minutes = int(getattr(license_obj, "duration_minutes", 240) or 240)
    elapsed = (now - license_obj.activated_at).total_seconds() / 60.0
    if elapsed >= duration_minutes:
        # la licenza è scaduta: la marchiamo come non attiva
        license_obj.is_active = False
        if hasattr(license_obj, "updated_at"):
            license_obj.updated_at = now
        db.add(license_obj)
        db.commit()
        return None, "license_expired"

    # valida max_listeners in base al vincolo DB
    default_ml = int(getattr(license_obj, "max_listeners", 10) or 10)
    max_listeners = int(requested_max_listeners or default_ml)
    if max_listeners not in ALLOWED_MAX_LISTENERS:
        return None, "invalid_max_listeners"

    # Regola commerciale: UNA LICENZA = UN TOUR.
    # Appena creiamo una sessione, marchiamo la licenza come NON ATTIVA
    # in modo che non possa più essere usata per iniziare altri tour.
    license_obj.is_active = False
    if hasattr(license_obj, "updated_at"):
        license_obj.updated_at = now
    db.add(license_obj)

    # genera PIN univoco
    pin = None
    for _ in range(PIN_GENERATION_TRIES):
        candidate = gen_pin(6)
        exists = (
            db.query(SessionModel)
            .filter(SessionModel.pin == candidate, SessionModel.is_active.is_(True))
            .first()
        )
        if not exists:
            pin = candidate
            break
    if not pin:
        return None, "pin_generation_failed"

    remaining_minutes = max(0, int(duration_minutes - int(elapsed)))
    expires_at = compute_expiry(now, remaining_minutes)

    session = SessionModel(
        license_id=license_obj.id,
        pin=pin,
        started_at=now,
        expires_at=expires_at,
        max_listeners=max_listeners,
        is_active=True,
    )
    db.add(session)
    try:
        db.commit()
        db.refresh(session)
    except IntegrityError:
        db.rollback()
        return None, "db_error"
    return session, None


def join_session_by_pin(
    db: Session,
    pin: str,
    display_name: str = None,
    listener_id: str = None,
):
    """
    Ingresso ospite tramite PIN.

    - Il limite max_listeners conta solo gli ospiti ancora collegati:
      prima chiediamo ad Agora chi è nel canale, altrimenti usiamo
      is_connected=True nel DB. Chi è uscito libera il suo posto.
    - Rientro idempotente: se l'app passa il listener_id ricevuto al primo
      ingresso (stessa sessione), riusiamo quel listener invece di crearne
      uno nuovo, così un ospite che chiude e riapre l'app non occupa un
      secondo posto.
    """
    session = (
        db.query(SessionModel)
        .filter(SessionModel.pin == pin, SessionModel.is_active.is_(True))
        .first()
    )
    if not session:
        return None, "session_not_found"

    now = utcnow()
    if session.expires_at <= now:
        session.is_active = False
        db.add(session)
        db.commit()
        return None, "session_expired"

    existing = None
    if listener_id:
        try:
            listener_uuid = uuid.UUID(str(listener_id))
        except ValueError:
            listener_uuid = None  # id non valido: trattato come nuovo ingresso
        if listener_uuid is not None:
            existing = (
                db.query(Listener)
                .filter(Listener.id == listener_uuid, Listener.session_id == session.id)
                .first()
            )

    if existing is not None and existing.is_connected:
        # Già collegato (es. app chiusa senza "Esci"): stesso posto
        return existing, None

    # Fonte principale: chi è davvero nel canale audio secondo Agora (vale
    # anche per le app che non avvisano quando l'ospite chiude l'app).
    # Se Agora non risponde, ripieghiamo sugli ospiti collegati nel DB.
    connected_count = channel_audience_count_internal(cname=session.pin)
    if connected_count is None:
        connected_count = (
            db.query(Listener)
            .filter(Listener.session_id == session.id, Listener.is_connected.is_(True))
            .count()
        )
    if connected_count >= session.max_listeners:
        return None, "session_full"

    if existing is not None:
        # Era uscito con "Esci" e rientra: riattiviamo lo stesso listener
        existing.is_connected = True
        existing.left_at = None
        db.add(existing)
        db.commit()
        db.refresh(existing)
        return existing, None

    listener = Listener(session_id=session.id, display_name=display_name)
    db.add(listener)
    db.commit()
    db.refresh(listener)
    return listener, None


def end_session(db: Session, session_id: str) -> bool:
    """
    Chiude una sessione utilizzando la logica centralizzata di app.core.session_end.

    - Idempotente: se la sessione non esiste, ritorna False.
    - Se esiste:
        * marca la sessione come non attiva
        * imposta ended_at
        * disconnette tutti i listener ancora collegati

    NOTA: la regola "una licenza = un tour" è già gestita in start_session_for_license,
    dove la licenza viene marcata come non attiva appena il tour parte.
    """
    session = end_session_logic(
        db=db,
        session_id=session_id,
        reason="manual",
        event_logger=None,  # il logging di session_ended viene gestito dal router API
    )
    return session is not None


# =========================
#  ADMIN HELPERS / ACTIONS
# =========================
def _serialize_license(lic: License) -> Dict[str, Any]:
    """
    Serializza una License usando i campi reali del tuo modello.
    Campi opzionali come revoked_at / assigned_to sono riempiti se esistono.
    """
    data = {
        "id": str(lic.id),
        "key": getattr(lic, "code", None),
        "active": bool(getattr(lic, "is_active", False)),
        "activated_at": getattr(lic, "activated_at", None),
        "revoked_at": getattr(lic, "revoked_at", None) if hasattr(lic, "revoked_at") else None,
        "assigned_to": None,
    }
    if hasattr(lic, "assigned_to") and getattr(lic, "assigned_to") is not None:
        data["assigned_to"] = getattr(lic, "assigned_to")
    elif hasattr(lic, "guide_id") and getattr(lic, "guide_id") is not None:
        data["assigned_to"] = str(getattr(lic, "guide_id"))
    return data


def admin_list(
    db: Session,
    q: Optional[str] = None,
    active: Optional[bool] = None,
    revoked: Optional[bool] = None,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """
    Elenco licenze per pannello admin con filtri e paginazione.
    """
    qry = db.query(License)

    if q:
        like = f"%{q}%"
        qry = qry.filter(License.code.ilike(like))

    if active is not None:
        qry = qry.filter(License.is_active == active)

    if revoked is not None and hasattr(License, "revoked_at"):
        if revoked:
            qry = qry.filter(License.revoked_at.isnot(None))
        else:
            qry = qry.filter(License.revoked_at.is_(None))

    total = qry.count()
    qry = qry.order_by(License.activated_at.desc().nullslast(), License.code.asc())
    items: List[License] = qry.limit(limit).offset(offset).all()

    return {
        "total": total,
        "items": [_serialize_license(x) for x in items],
    }


def admin_revoke(db: Session, license_id: str) -> Optional[License]:
    lic = db.query(License).get(license_id)
    if not lic:
        return None
    lic.is_active = False
    if hasattr(lic, "revoked_at"):
        lic.revoked_at = utcnow()
    db.add(lic)
    db.commit()
    db.refresh(lic)
    return lic


def admin_reactivate(db: Session, license_id: str) -> Optional[License]:
    lic = db.query(License).get(license_id)
    if not lic:
        return None
    lic.is_active = True
    if hasattr(lic, "revoked_at"):
        lic.revoked_at = None
    db.add(lic)
    db.commit()
    db.refresh(lic)
    return lic
