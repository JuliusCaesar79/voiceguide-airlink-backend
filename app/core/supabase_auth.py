# app/core/supabase_auth.py
"""
Chi è la guida? (2026-11-18)

L'app manda il token del suo account (Supabase, progetto `itinerarium`) quando
avvia un live. Qui lo si verifica chiedendo a Supabase chi è l'utente: solo così
il live viene legato alla guida vera (serve a "Ricordo del tour", recensioni e
"Segui la guida"). Senza token o con token non valido il live parte lo stesso,
semplicemente senza guida collegata.
"""
from __future__ import annotations

import logging
import os

import requests

logger = logging.getLogger("airlink.supabase_auth")

# Valori pubblici (sono già dentro l'app): si possono sovrascrivere da env.
DEFAULT_SUPABASE_URL = "https://dtbcfjsqwhmdfwkxighr.supabase.co"
DEFAULT_SUPABASE_ANON_KEY = "sb_publishable_6y-VAzI3BJtZe5c9QrEB5w_h18N4DTY"


GREETING_MAX = 160


def _user_from_bearer(authorization: str | None) -> dict | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return None
    base = (os.getenv("SUPABASE_URL") or DEFAULT_SUPABASE_URL).rstrip("/")
    key = os.getenv("SUPABASE_ANON_KEY") or DEFAULT_SUPABASE_ANON_KEY
    try:
        r = requests.get(
            f"{base}/auth/v1/user",
            headers={"apikey": key, "Authorization": f"Bearer {token}"},
            timeout=8,
        )
    except Exception as e:
        logger.warning("Supabase non raggiungibile: %s", e)
        return None
    if r.status_code != 200:
        return None
    user = r.json() or {}
    return user if user.get("id") else None


def user_id_from_bearer(authorization: str | None) -> str | None:
    user = _user_from_bearer(authorization)
    return str(user["id"]) if user else None


def guide_from_bearer(authorization: str | None) -> dict | None:
    """
    Id, nome e saluto della guida (Racconto del tour). Il saluto sta nei dati
    del suo account; il nome nel suo profilo, letto con il suo stesso token.
    Se il nome non si riesce a leggere, il live parte lo stesso.
    """
    user = _user_from_bearer(authorization)
    if not user:
        return None
    greeting = (user.get("user_metadata") or {}).get("tour_greeting")
    greeting = greeting.strip()[:GREETING_MAX] if isinstance(greeting, str) else ""
    base = (os.getenv("SUPABASE_URL") or DEFAULT_SUPABASE_URL).rstrip("/")
    key = os.getenv("SUPABASE_ANON_KEY") or DEFAULT_SUPABASE_ANON_KEY
    name = ""
    try:
        r = requests.get(
            f"{base}/rest/v1/guides",
            params={"id": f"eq.{user['id']}", "select": "display_name"},
            headers={"apikey": key, "Authorization": authorization},
            timeout=4,
        )
        rows = r.json() if r.status_code == 200 else []
        name = str((rows[0] if rows else {}).get("display_name") or "").strip()[:120]
    except Exception as e:
        logger.warning("Nome della guida non letto: %s", e)
    return {"id": str(user["id"]), "name": name or None, "greeting": greeting or None}
