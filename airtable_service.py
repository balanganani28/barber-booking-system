"""All Airtable calls live here. Nothing else in the app talks to Airtable.

The token and base ID come from environment variables only. Airtable record IDs
(rec...) stay inside the server: pages use the slot's start time ("slot key")
or the Request ID number instead.
"""
import os
import re
from datetime import datetime, timezone

from pyairtable import Api

_api = None
RECORD_ID_RE = re.compile(r"^rec[A-Za-z0-9]{14}$")


def _table(name):
    global _api
    if _api is None:
        _api = Api(os.environ["AIRTABLE_TOKEN"])
    return _api.table(os.environ["AIRTABLE_BASE_ID"], name)


def esc(value):
    """Escape a value for use inside '...' in an Airtable formula (stops formula injection)."""
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def parse_dt(value):
    """Airtable sends UTC like 2026-12-20T07:00:00.000Z. Return an aware UTC datetime."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def slot_key(dt):
    """Public, record-ID-free identifier for a slot: its UTC start time, e.g. 20261220T0700Z."""
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ Slots
def _slot(rec):
    f = rec["fields"]
    start = parse_dt(f.get("Start"))
    if start is None:
        return None
    return {
        "id": rec["id"],
        "key": slot_key(start),
        "start": start,
        "end": parse_dt(f.get("End")),
        "status": f.get("Status"),
        "visible_to": f.get("Visible to", "Everyone"),
        "opens_at": parse_dt(f.get("Opens to everyone at")),
        "client_ids": f.get("Booked client", []),
    }


def list_upcoming_slots():
    """Future slots, soonest first. (We never write to the 'Slot label' formula field.)"""
    recs = _table("Slots").all(formula="IS_AFTER({Start}, NOW())", sort=["Start"])
    return [s for s in (_slot(r) for r in recs) if s]


def get_slot_by_key(key):
    for s in list_upcoming_slots():
        if s["key"] == key:
            return s
    return None


def get_slot(record_id):
    return _slot(_table("Slots").get(record_id))


def set_slot_status(slot_id, status):
    _table("Slots").update(slot_id, {"Status": status})


# ------------------------------------------------------------------ Clients
def _client(rec):
    f = rec["fields"]
    return {
        "id": rec["id"],
        "name": f.get("Name", ""),
        "phone": f.get("Phone", ""),
        "tier": f.get("Tier", "New"),
        "visits": f.get("Completed visits", 0),
        "strikes": f.get("Strikes", 0),
        "blacklisted": bool(f.get("Blacklisted")),
    }


def find_client_by_phone(phone):
    rec = _table("Clients").first(formula="{Phone}='%s'" % esc(phone))
    return _client(rec) if rec else None


def create_client(name, phone):
    rec = _table("Clients").create(
        {"Name": name, "Phone": phone, "Tier": "New", "Completed visits": 0, "Strikes": 0}
    )
    return _client(rec)


def get_clients(ids):
    """Return {record_id: client} for the given record IDs."""
    ids = [i for i in set(ids) if i and RECORD_ID_RE.match(i)]
    if not ids:
        return {}
    formula = "OR(" + ",".join("RECORD_ID()='%s'" % esc(i) for i in ids) + ")"
    return {c["id"]: c for c in (_client(r) for r in _table("Clients").all(formula=formula))}


# ------------------------------------------------------------------ Requests
def _request(rec):
    f = rec["fields"]
    return {
        "id": rec["id"],
        "number": f.get("Request ID"),
        "client_id": (f.get("Client") or [None])[0],
        "slot_id": (f.get("Slot") or [None])[0],
        "service": f.get("Service"),
        "status": f.get("Status"),
        "created": f.get("Created") or rec.get("createdTime") or "",
    }


def list_requests(status):
    recs = _table("Requests").all(formula="{Status}='%s'" % esc(status))
    return [_request(r) for r in recs]


def get_request_by_number(number):
    rec = _table("Requests").first(formula="{Request ID}=%d" % int(number))
    return _request(rec) if rec else None


def create_request(client_id, slot_id, service):
    _table("Requests").create(
        {"Client": [client_id], "Slot": [slot_id], "Service": service, "Status": "Pending"}
    )


def approved_services_by_slot():
    return {r["slot_id"]: r["service"] for r in list_requests("Approved")}


def decline_request(request_id):
    _table("Requests").update(request_id, {"Status": "Declined", "Decided at": _now_iso()})


def approve_request(req, client_id, other_pending_ids):
    """Book the slot, approve this request, decline the rest for that slot.

    Airtable has no transactions, so these are separate calls. The slot is
    claimed first; app.py also holds a lock so two approvals cannot interleave.
    """
    now = _now_iso()
    _table("Slots").update(req["slot_id"], {"Status": "Booked", "Booked client": [client_id]})
    _table("Requests").update(req["id"], {"Status": "Approved", "Decided at": now})
    if other_pending_ids:
        _table("Requests").batch_update(
            [{"id": i, "fields": {"Status": "Declined", "Decided at": now}} for i in other_pending_ids]
        )
