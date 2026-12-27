"""Prova di app/core/deleted_accounts.py su un database in memoria.
Uso: .venv/Scripts/python.exe -m scripts.test_deleted_accounts"""
import os

os.environ["DATABASE_URL"] = "sqlite://"
import uuid
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session as Db

from app.core import deleted_accounts as da
from app.models.event import Event
from app.models.license import License
from app.models.listener import Listener
from app.models.session import Session


@compiles(JSONB, "sqlite")
def _json(*_a, **_k):
    return "JSON"


LIVE, GONE = str(uuid.uuid4()), str(uuid.uuid4())
calls = []


def check(ids):
    calls.append(ids)
    return {i for i in ids if i == GONE}


def make():
    engine = create_engine("sqlite://")
    for t in (License, Session, Listener, Event):
        for col in t.__table__.columns:
            if col.server_default is not None and "gen_random_uuid" in str(col.server_default.arg):
                col.server_default = None
        t.__table__.indexes.clear()  # indici doppi nei modelli: qui non servono
        t.__table__.create(engine)
    db = Db(engine)
    lic = License(id=uuid.uuid4(), code="X")
    db.add(lic)
    for pin, guide, active in (("LIVE01", LIVE, False), ("GONE01", GONE, False), ("GONE02", GONE, True), ("NOBODY", None, False)):
        db.add(Session(id=uuid.uuid4(), license_id=lic.id, pin=pin, expires_at=datetime.utcnow(), max_listeners=5, is_active=active,
                       guide_user_id=guide, guide_name="Nome", guide_greeting="Ciao", story_photos="[]"))
    db.add(Event(id=uuid.uuid4(), type="cohost_joined", description=f"user={GONE}"))
    db.add(Event(id=uuid.uuid4(), type="cohost_joined", description=f"user={LIVE}"))
    db.commit()
    return db


def names(db):
    db.expire_all()
    return {s.pin: (s.guide_user_id, s.guide_name, s.guide_greeting, s.story_photos) for s in db.query(Session)}


full = lambda g: (g, "Nome", "Ciao", "[]")
db = make()
before = names(db)
assert da.forget_deleted_guides(db, apply=False, check=check) == {"accounts": 2, "deleted": 1, "sessions": 1, "events": 1}
assert names(db) == before, "la prova a vuoto non deve modificare niente"

assert da.forget_deleted_guides(db, apply=True, check=check)["sessions"] == 1
after = names(db)
assert after["GONE01"] == (None,) * 4 and after["LIVE01"] == full(LIVE) and after["GONE02"] == full(GONE) and after["NOBODY"] == full(None)
assert sorted(e.description for e in db.query(Event)) == sorted(["user=eliminato", f"user={LIVE}"])


def broken(_ids):
    raise RuntimeError("rete")


db = make()
before = names(db)
try:
    da.forget_deleted_guides(db, apply=True, check=broken)
    raise SystemExit("doveva fermarsi")
except RuntimeError:
    assert names(db) == before


class Reply:
    def __init__(self, body): self.body = body
    def raise_for_status(self): pass
    def json(self): return self.body


for body in ({"accounts": {}}, {"accounts": {GONE: "boh"}}, {}):
    da.requests.post = lambda *a, _b=body, **k: Reply(_b)
    try:
        da.fetch_deleted([GONE])
        raise SystemExit(f"doveva rifiutare {body}")
    except (ValueError, KeyError):
        pass
da.requests.post = lambda *a, **k: Reply({"accounts": {GONE: "deleted", LIVE: "exists"}})
assert da.fetch_deleted([GONE, LIVE]) == {GONE}
print("OK: tutte le prove superate")
