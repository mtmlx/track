from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from shipment_sync import clickup_client
from shipment_sync.archived_maersk_arrival import has_verified_arrival
from shipment_sync.models import ShipmentRef, ShipmentStatus
from shipment_sync.movement_archive import native_batch


NOW = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)


@pytest.fixture
def evidence():
    shipment = ShipmentRef('test1', 'Test', 'Maersk', 'BOOK', 'ABCD1234567 EFGH1234567',
                           '1000', current_task_status='por arribar', expected_container_count=2,
                           destination_port='GTPRQ')
    batch = native_batch([
        {'eventType': 'EQUIPMENT', 'equipmentReference': 'ABCD1234567'},
        {'eventType': 'EQUIPMENT', 'equipmentReference': 'EFGH1234567'},
        {'eventType': 'TRANSPORT', 'transportEventTypeCode': 'ARRI', 'eventClassifierCode': 'ACT',
         'eventID': 'ARR-1', 'eventDateTime': '2026-12-04T18:00:00Z',
         'transportCall': {'UNLocationCode': 'GTPRQ', 'modeOfTransport': 'VESSEL'}},
    ], 'https://api.maersk.com/track', request_booking='BOOK', observed_at=NOW)
    return shipment, ShipmentStatus('arrived', movement_evidence=[batch]), batch


def test_verified_arrival(evidence):
    shipment, status, _ = evidence
    assert has_verified_arrival(shipment, status, now=NOW)


@pytest.mark.parametrize('defect', ['est', 'future', 'wrong-port', 'wrong-booking',
                                     'wrong-host', 'partial', 'road', 'conflict', 'stale'])
def test_does_not_write_on_incomplete_or_conflicting_evidence(evidence, defect):
    shipment, status, batch = evidence
    event = batch['events'][-1]
    if defect == 'est':
        event['eventClassifierCode'] = 'EST'
    elif defect == 'future':
        event['eventDateTime'] = '2026-12-04T21:00:00Z'
    elif defect == 'wrong-port':
        event['transportCall']['UNLocationCode'] = 'CNSHA'
    elif defect == 'wrong-booking':
        batch['request_booking'] = 'OTHER'
    elif defect == 'wrong-host':
        batch['source_url'] = 'https://example.com/track'
    elif defect == 'partial':
        batch['events'].pop(0)
    elif defect == 'road':
        event['transportCall']['modeOfTransport'] = 'TRUCK'
    elif defect == 'conflict':
        batch['events'].append(dict(event, eventID='ARR-2', eventDateTime='2026-12-04T19:00:00Z'))
    elif defect == 'stale':
        batch['observed_at'] = '2026-12-04T18:00:00Z'
    assert not has_verified_arrival(shipment, status, now=NOW)


def test_source_write_allowlist_identity_and_readback(evidence, monkeypatch):
    shipment, status, _ = evidence
    client = object.__new__(clickup_client.ClickUpClient)
    client.settings = Mock()
    client.get_shipments_by_task_ids = Mock()
    client._set_task_status = Mock()
    monkeypatch.setattr(clickup_client, 'has_verified_arrival',
                        lambda shipment, status: has_verified_arrival(shipment, status, now=NOW))
    monkeypatch.setattr(clickup_client, '_workflow_status_by_step',
                        lambda settings, ref: {'arriving': 'por arribar', 'arrived_port': 'en puerto destino'})
    monkeypatch.delenv('MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS', raising=False)
    assert not client.record_archived_maersk_arrival(shipment, status)
    client.get_shipments_by_task_ids.assert_not_called()
    monkeypatch.setenv('MAERSK_ARCHIVE_ARRIVAL_WRITE_TASK_IDS', 'test1')
    client.get_shipments_by_task_ids.return_value = [replace(shipment, booking_no='OTHER')]
    assert not client.record_archived_maersk_arrival(shipment, status)
    client._set_task_status.assert_not_called()
    arrived = replace(shipment, current_task_status='en puerto destino')
    client.get_shipments_by_task_ids.side_effect = [[shipment], [arrived], [arrived]]
    assert client.record_archived_maersk_arrival(shipment, status)
    assert not client.record_archived_maersk_arrival(shipment, status)
    client._set_task_status.assert_called_once_with('test1', 'en puerto destino')
