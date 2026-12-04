from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from shipment_sync.clickup_client import ClickUpClient, _ata_field_id, _build_direct_event_field_updates
from shipment_sync.models import MovementEvent, ShipmentRef, ShipmentStatus


NOW = datetime.now(timezone.utc)
DAY = NOW - timedelta(days=7)
CARRIERS = ("ONE", "Maersk", "CMA CGM", "MSC", "Wan Hai")


def move(state, days=0, *, port="GTPRQ", mode="VESSEL", name="Transport Arrived (ARRI)"):
    time = DAY + timedelta(days=days)
    return MovementEvent(name, event_time=time, event_state=state,
                         event_occurrence_time=time, location_code=port, transport_mode=mode)


@pytest.mark.parametrize("carrier", CARRIERS)
@pytest.mark.parametrize(("case", "labels"), [
    ("overdue forecast", {"ETA": 0}),
    ("transshipment", {}),
    ("rail", {}),
    ("unknown classifier", {}),
    ("future actual", {}),
    ("missing ATA", {"Discharge date": 2}),
    ("actual and separate discharge", {"ATA": 1, "Discharge date": 2}),
])
def test_read_only_carrier_arrival_preview(carrier, case, labels):
    forecast = move("estimated")
    actual = move("actual", 1)
    discharge = move("actual", 2, name="Container Discharged (DISC)")
    events = {
        "overdue forecast": [forecast],
        "transshipment": [move("actual", port="PABLB")],
        "rail": [move("actual", mode="RAIL")],
        "unknown classifier": [move(None)],
        "future actual": [move("actual", 30)],
        "missing ATA": [forecast, actual, discharge],
        "actual and separate discharge": [forecast, actual, discharge],
    }[case]
    shipment = ShipmentRef("preview", "Preview", carrier, None, None, "list",
                           destination_port="Puerto Quetzal", ata_field_id=None if case == "missing ATA" else "ata")
    status = ShipmentStatus("preview", eta_time=actual.event_time, recent_moves=events,
                            destination_port=shipment.destination_port, require_destination_evidence=True)
    settings = SimpleNamespace(shared_arrival_fields=True, cf_eta="eta", cf_discharge_date="disc",
                               cf_etd=None, cf_gate_out_delivery=None, cf_gate_in_empty=None,
                               cf_gate_out_empty=None, cf_gate_in_full=None)
    updates = _build_direct_event_field_updates(status=status, settings=settings, shipment=shipment)
    assert {update.label: update.value.date() for update in updates} == {
        label: (DAY + timedelta(days=offset)).date() for label, offset in labels.items()
    }


def test_ata_requires_one_exact_date_field():
    field = {"type": "date", "name": "ATA/"}
    assert _ata_field_id({"ata": field, "eta": {"type": "date", "name": "ETA/"}}) == "ata"
    assert _ata_field_id({"one": field, "two": field}) is None
    assert _ata_field_id({"ata": {"type": "formula", "name": "ATA/"}}) is None


@pytest.mark.parametrize("carrier", CARRIERS)
def test_legal_case_blocks_preview_write_plan(carrier):
    shipment = ShipmentRef("protected", "Legal case", carrier, None, None, "list",
                           tags=("legal case",))
    with pytest.raises(ValueError, match="LEGAL CASE - DO NOT UPDATE"):
        ClickUpClient.plan_shipment_update(None, shipment, ShipmentStatus("preview"))
