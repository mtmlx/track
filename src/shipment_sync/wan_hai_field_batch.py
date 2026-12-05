"""Preview and apply reviewed, date-only Wan Hai browser evidence."""

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re

from dotenv import load_dotenv
from requests import RequestException

from .clickup_client import (
    ClickUpClient, _ata_field_id, _expected_container_count, _field_map, _field_text,
    _field_value_changed, _is_open_task, _shipment_destination, _task_status_text, _task_tags,
)
from .config import Settings
from .destination import same_port
from .models import ShipmentFieldWrite
from .one_write_holds import legal_case_hold
from .sync import _terminal_shipment_status
from .tracking_failures import carrier_name


def _date_fields(client, fields):
    settings = client.settings
    configured = {"ETD": settings.cf_etd, "ETA/": settings.cf_eta,
                  "ATA/": _ata_field_id(fields), "Discharge date": settings.cf_discharge_date}
    return {label: key if fields.get(key, {}).get("type") == "date" else None
            for label, key in configured.items()}


def _origin(fields):
    matches = [_field_text(field) for field in fields.values()
               if str(field.get("name", "")).strip().casefold() in {"pol", "port of loading"}]
    if len(matches) != 1 or not matches[0]:
        return None
    return re.sub(r",\s*China\s*$", ", CN", matches[0], flags=re.IGNORECASE)


def _tokens(value):
    return set(re.findall(r"\b[A-Z]{4}\d{7}\b", (value or "").upper()))


def _read(client, task_id):
    response = client._request("get", f"{client.base_url}/task/{task_id}", timeout=30)
    response.raise_for_status()
    return response.json()


def _identity(client, task, task_id, allowed_lists):
    settings = client.settings
    fields = _field_map(task.get("custom_fields", []))
    status = _task_status_text(task)
    if (task.get("id") != task_id or str((task.get("list") or {}).get("id")) not in allowed_lists
            or not status or not _is_open_task(task) or legal_case_hold(_task_tags(task))
            or _terminal_shipment_status(status, settings.shipment_terminal_statuses)
            or carrier_name(_field_text(fields.get(settings.cf_shipping_line)) or "") != "Wan Hai"):
        raise ValueError("Task is out of scope, not Wan Hai, closed, or on hold")
    booking = _field_text(fields.get(settings.cf_booking_no))
    bl = _field_text(fields.get(settings.cf_master_bl))
    pod = _shipment_destination(fields)
    roster = _tokens(_field_text(fields.get(settings.cf_container_no)))
    if not (booking or bl) or not pod or not roster or _expected_container_count(task["custom_fields"]) != len(roster):
        raise ValueError("Missing or ambiguous task booking/B/L, destination, or expected containers")
    identity = (str(task["list"]["id"]), status, booking, bl, pod, _origin(fields), sorted(roster))
    return identity, fields


def _day(row, label, state, pod, now):
    if (not isinstance(row, dict) or row.get("label") != label or row.get("state") != state
            or not same_port(pod, row.get("port"))):
        raise ValueError("Carrier evidence is not explicitly classified at the required port")
    day = date.fromisoformat(row["date"])
    if state == "actual" and day > now.date():
        raise ValueError("Actual carrier event is future-dated")
    return day


def _plan(client, task_id, evidence, allowed_lists, now):
    captured = datetime.fromisoformat(evidence["captured_at"])
    if captured.tzinfo is None or not timedelta(0) <= now - captured <= timedelta(hours=6):
        raise ValueError("Carrier evidence must be captured within six hours with a timezone")
    identity, fields = _identity(client, _read(client, task_id), task_id, allowed_lists)
    _, _, booking, bl, pod, origin, roster = identity
    anchor = evidence.get("bl")
    visible = evidence.get("containers")
    if (not anchor or anchor != (bl or booking) or not same_port(pod, evidence.get("pod"))
            or not isinstance(visible, list) or not all(isinstance(v, str) for v in visible)
            or len(set(visible)) != len(visible) or not set(roster).issubset(visible)
            or (set(visible) != set(roster)
                and (not bl or not booking or evidence.get("booking") != booking))):
        raise ValueError("Carrier B/L, destination, or complete container roster did not match")
    forecast = evidence.get("estimated_arrival")
    arrival = evidence.get("actual_arrival")
    discharges = evidence.get("discharges")
    dates = {}
    departure = evidence.get("estimated_departure")
    if departure is not None:
        dates["ETD"] = _day(departure, "Estimated Departure Date", "estimated", origin, now)
    if forecast:
        dates["ETA/"] = _day(forecast, "Estimated Arrival Date", "estimated", pod, now)
    if arrival:
        if not isinstance(arrival, dict) or not str(arrival.get("vessel") or "").strip():
            raise ValueError("Actual arrival requires carrier vessel evidence")
        dates["ATA/"] = _day(arrival, "Actual Arrival Date", "actual", pod, now)
        dates.pop("ETA/", None)
    if discharges:
        if not isinstance(discharges, dict) or set(discharges) != set(roster):
            raise ValueError("Discharge requires independently matched evidence for every assigned container")
        days = []
        for row in discharges.values():
            if not isinstance(row, dict) or row.get("bl") != anchor:
                raise ValueError("Discharge history does not identify this B/L")
            days.append(_day(row, "Full Container Discharged From Vessel", "actual", pod, now))
        if dates.get("ATA/") and min(days) < dates["ATA/"]:
            raise ValueError("Discharge precedes the verified vessel arrival")
        dates["Discharge date"] = max(days)
    ids = _date_fields(client, fields)
    writes, skipped = [], []
    for label, day in dates.items():
        field_id = ids[label]
        if not field_id or list(ids.values()).count(field_id) != 1:
            skipped.append(f"{label}: missing or ambiguous date field")
            continue
        field = ShipmentFieldWrite(field_id, _at_noon(day), "date", label)
        current = fields[field_id].get("value")
        if _field_value_changed(field, current):
            writes.append({"field": label, "id": field_id, "before": current, "after": day.isoformat()})
    return {"task_id": task_id, "identity": identity, "writes": writes, "skipped": skipped}


def _at_noon(day):
    return datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)


def run_batch(client, captures, *, approved_digest=None, acknowledge_customer_notices=False):
    if not isinstance(captures, list) or not captures:
        raise ValueError("Provide a non-empty captures list")
    ids = [entry.get("task_id") if isinstance(entry, dict) else None for entry in captures]
    if (any(not isinstance(value, str) or not re.fullmatch(r"[a-z0-9]+", value) for value in ids)
            or len(ids) != len(set(ids))):
        raise ValueError("Captures require distinct internal ClickUp task IDs")
    if approved_digest and not acknowledge_customer_notices:
        raise ValueError("Applying date changes requires acknowledgement of customer notices")
    now = datetime.now(timezone.utc)
    allowed = set(client._resolve_target_lists())
    if not allowed:
        raise ValueError("No configured Track & Trace lists")
    plans = []
    for task_id, entry in zip(ids, captures, strict=True):
        try:
            plans.append(_plan(client, task_id, entry, allowed, now))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            plans.append({"task_id": task_id, "blocked": str(exc)})
        except RequestException as exc:
            plans.append({"task_id": task_id, "blocked": f"ClickUp read failed ({type(exc).__name__})"})
    claims = {}
    for plan in plans:
        if "identity" not in plan:
            continue
        _, _, booking, bl, _, _, roster = plan["identity"]
        for container in roster:
            claims.setdefault((bl or booking, container), []).append(plan)
    for claimants in claims.values():
        if len(claimants) > 1:
            for plan in claimants:
                plan["writes"] = []
                plan["blocked"] = "Overlapping container assignment across tasks on this B/L"
    digest = hashlib.sha256(json.dumps([captures, plans], sort_keys=True).encode()).hexdigest()
    if not approved_digest:
        return {"mode": "preview", "digest": digest, "plans": plans}
    if digest != approved_digest:
        raise ValueError("Preview no longer matches the live batch; review a fresh preview")
    for plan in plans:
        if not plan.get("writes"):
            continue
        task_id = plan["task_id"]
        plan["verified"] = []
        for write in plan["writes"]:
            try:
                identity, fields = _identity(client, _read(client, task_id), task_id, allowed)
                field_id = write["id"]
                live_ids = _date_fields(client, fields)
                if (identity != plan["identity"] or live_ids[write["field"]] != field_id
                        or list(live_ids.values()).count(field_id) != 1
                        or fields[field_id].get("value") != write["before"]):
                    raise ValueError("Task identity, eligibility, or target date changed after preview")
                value = _at_noon(date.fromisoformat(write["after"]))
                url = f"{client.base_url}/task/{task_id}/field/{field_id}"
                # Don't retry an ambiguous POST: even a repeated date write may notify customers.
                response = client.session.post(url, json={"value": int(value.timestamp() * 1000)}, timeout=30)
                response.raise_for_status()
                identity, fields = _identity(client, _read(client, task_id), task_id, allowed)
                field = ShipmentFieldWrite(field_id, value, "date")
                if identity != plan["identity"] or _field_value_changed(field, fields.get(field_id, {}).get("value")):
                    raise ValueError("Write readback did not match; inspect ClickUp before any retry")
                plan["verified"].append(write["field"])
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                plan["blocked"] = str(exc)
                break
            except Exception as exc:
                plan["blocked"] = f"Write outcome not verified ({type(exc).__name__}); inspect ClickUp before any retry"
                break
    return {"mode": "apply", "plans": plans}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_file", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--canary-task", help="Require exactly this one internal ClickUp task ID")
    parser.add_argument("--apply-preview")
    parser.add_argument("--acknowledge-customer-notices", action="store_true")
    args = parser.parse_args()
    load_dotenv(args.env_file) if args.env_file else load_dotenv()
    payload = json.loads(args.capture_file.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        parser.error("Expected reviewed Wan Hai evidence schema version 1")
    captures = payload.get("captures")
    if args.canary_task and (not isinstance(captures, list) or len(captures) != 1
                             or not isinstance(captures[0], dict)
                             or captures[0].get("task_id") != args.canary_task):
        parser.error("Canary input must contain exactly the specified task")
    print(json.dumps(run_batch(ClickUpClient(Settings.from_env()), captures,
                               approved_digest=args.apply_preview,
                               acknowledge_customer_notices=args.acknowledge_customer_notices), indent=2))


if __name__ == "__main__":
    main()
