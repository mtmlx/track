from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from shipment_sync.clickup_client import _ata_field_id, _maersk_origin_dates
from shipment_sync.models import MovementEvent


def test_departure_uses_actual_origin_and_preserves_forecast_after_loading():
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    shipment = SimpleNamespace(origin_port="Chongqing, China", atd_field_id="atd",
                               eta_field_id="eta", ata_field_id="ata", current_field_values={})
    settings = SimpleNamespace(cf_etd="etd", cf_eta="eta", cf_discharge_date="disc")

    def move(name, state, day, port="CNCKG", mode="VESSEL"):
        return MovementEvent(name=name, location_code=port, transport_mode=mode, event_state=state,
                             event_time=datetime(2026, 12, day, tzinfo=timezone.utc),
                             event_occurrence_time=datetime(2026, 12, day, tzinfo=timezone.utc))

    forecast = move("Transport Departed (DEPA)", "estimated", 10)
    load = move("Container Loaded (LOAD)", "actual", 2)
    wrong_port = move("Transport Departed (DEPA)", "actual", 3, "CNSHA")
    truck = move("Transport Departed (DEPA)", "actual", 3, mode="TRUCK")
    actual = move("Transport Departed (DEPA)", "actual", 4)
    assert [f.field_id for f in _maersk_origin_dates(shipment, [forecast], settings, now)] == ["etd"]
    assert _maersk_origin_dates(shipment, [load, wrong_port, truck, forecast], settings, now) == []
    assert [f.field_id for f in _maersk_origin_dates(shipment, [load, actual, forecast], settings, now)] == ["atd"]
    assert _maersk_origin_dates(shipment, [replace(actual, event_occurrence_time=None), forecast], settings, now) == []


def test_actual_arrival_alias_excludes_eta_and_discharge_and_rejects_ambiguity():
    fields = {key: {"type": "date", "name": name} for key, name in
              [("eta", "ETA/"), ("disc", "Discharge date/"), ("actual", "Actual time of arrival")]}
    assert _ata_field_id(fields) == "actual"
    fields["duplicate"] = {"type": "date", "name": "ATA/"}
    assert _ata_field_id(fields) is None
