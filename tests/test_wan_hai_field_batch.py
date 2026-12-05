from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shipment_sync.wan_hai_field_batch import run_batch


class Client:
    base_url = "https://example.invalid"
    settings = SimpleNamespace(cf_shipping_line="line", cf_booking_no="booking",
                               cf_master_bl="bl", cf_container_no="containers",
                               cf_eta="eta", cf_etd="etd", cf_discharge_date="discharge",
                               shipment_terminal_statuses=("closed",))

    def __init__(self):
        self.task = {"id": "task1", "list": {"id": "approved"},
                     "status": {"status": "tránsito", "type": "custom"}, "tags": [],
                     "custom_fields": [
                         self.field("line", "Line", "Wan Hai"),
                         self.field("booking", "Booking", "BKG123"),
                         self.field("containers", "Containers", "WHSU4002923"),
                         self.field("count", "Number of Containers", "1"),
                         self.field("303d68fa-f250-43ac-abe8-17b70e07b46d", "POD", "Puerto Quetzal"),
                         self.field("eta", "ETA/", 1796378400000, "date"),
                         self.field("etd", "ETD", None, "date"),
                         self.field("pol", "POL", "Shanghai, China"),
                         self.field("ata", "ATA/", None, "date"),
                         self.field("discharge", "Discharge date", None, "date"),
                     ]}
        self.posts = []
        self.session = SimpleNamespace(post=self.post)
        self.reads = 0
        self.hold_on_read = None

    @staticmethod
    def field(id_, name, value, type_="short_text"):
        return {"id": id_, "name": name, "type": type_, "value": value}

    def _resolve_target_lists(self):
        return {"approved": ""}

    def _request(self, method, url, **kwargs):
        assert method == "get"
        self.reads += 1
        if self.reads == self.hold_on_read:
            self.task["tags"] = [{"name": "legal case"}]
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: deepcopy(self.task))

    def post(self, url, *, json, timeout):
        id_ = url.rsplit("/", 1)[-1]
        self.posts.append(id_)
        next(f for f in self.task["custom_fields"] if f["id"] == id_)["value"] = json["value"]
        return SimpleNamespace(raise_for_status=lambda: None)


@pytest.mark.parametrize("port,eligible", [("Shanghai, CN", True), ("Ningbo, CN", False), (None, False)])
def test_etd_requires_matching_origin(port, eligible):
    evidence = capture()
    evidence["estimated_departure"] = {
        "label": "Estimated Departure Date", "state": "estimated",
        "date": "2025-11-15", "port": port,
    }
    client = Client()
    plan = run_batch(client, [evidence])["plans"][0]
    if eligible:
        assert any(write["id"] == "etd" for write in plan["writes"])
    else:
        assert "blocked" in plan
    assert not client.posts


def capture():
    def row(label, state, date):
        return {"label": label, "state": state, "date": date, "port": "Puerto Quetzal, GT"}
    return {"task_id": "task1", "captured_at": datetime.now(timezone.utc).isoformat(),
            "bl": "BKG123", "pod": "Puerto Quetzal, GT", "containers": ["WHSU4002923"],
            "estimated_arrival": row("Estimated Arrival Date", "estimated", "2025-11-29"),
            "actual_arrival": {**row("Actual Arrival Date", "actual", "2025-11-30"), "vessel": "WAN HAI A13"},
            "discharges": {"WHSU4002923": {
                **row("Full Container Discharged From Vessel", "actual", "2025-12-01"), "bl": "BKG123"}}}


def test_preview_apply_verifies_ata_and_discharge_without_touching_eta_or_status():
    client, entry = Client(), capture()
    preview = run_batch(client, [entry])
    assert client.posts == []
    with pytest.raises(ValueError, match="customer notices"):
        run_batch(client, [entry], approved_digest=preview["digest"])
    result = run_batch(client, [entry], approved_digest=preview["digest"], acknowledge_customer_notices=True)
    assert client.posts == ["ata", "discharge"]
    assert result["plans"][0]["verified"] == ["ATA/", "Discharge date"]
    assert client.task["status"]["status"] == "tránsito"
    assert run_batch(client, [entry])["plans"][0]["writes"] == []


def test_hold_added_after_preview_stops_apply_before_post():
    client, entry = Client(), capture()
    preview = run_batch(client, [entry])
    client.hold_on_read = client.reads + 2
    result = run_batch(client, [entry], approved_digest=preview["digest"], acknowledge_customer_notices=True)
    assert "on hold" in result["plans"][0]["blocked"]
    assert client.posts == []


@pytest.mark.parametrize("change", ["transshipment", "pending actual", "wrong container", "out of scope"])
def test_invalid_evidence_is_held(change):
    client, entry = Client(), capture()
    if change == "transshipment":
        entry["actual_arrival"]["port"] = "Colon, PA"
    elif change == "pending actual":
        entry["actual_arrival"]["state"] = "estimated"
    elif change == "wrong container":
        entry["containers"] = ["WHSU4002924"]
    else:
        client.task["list"]["id"] = "elsewhere"
    assert "blocked" in run_batch(client, [entry])["plans"][0]
    assert client.posts == []


def test_missing_ata_never_reuses_eta():
    client, entry = Client(), capture()
    client.task["custom_fields"] = [f for f in client.task["custom_fields"] if f["id"] != "ata"]
    plan = run_batch(client, [entry])["plans"][0]
    assert [w["id"] for w in plan["writes"]] == ["discharge"]
    assert plan["skipped"] == ["ATA/: missing or ambiguous date field"]
