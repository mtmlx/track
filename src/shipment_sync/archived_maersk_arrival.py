"""Recognize a verified final-port vessel arrival in an archived Maersk response."""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .carriers.common import extract_container_numbers
from .carriers.maersk import _event_location_code
from .destination import same_port
from .movement_archive import NATIVE_HOSTS, carrier, instant


def has_verified_arrival(shipment, status, *, now=None):
    if carrier(shipment.shipping_line) != 'maersk' or not shipment.booking_no:
        return False
    expected = set(extract_container_numbers({'equipmentReference': shipment.container_no}))
    if not expected or shipment.expected_container_count != len(expected):
        return False

    now = now or datetime.now(timezone.utc)
    arrival_times = set()
    for batch in status.movement_evidence:
        source = urlsplit(batch['source_url'])
        if (batch.get('provider_native') is not True or batch.get('complete') is not True
                or batch.get('request_booking') != shipment.booking_no or batch.get('request_container')
                or source.scheme != 'https' or source.hostname not in NATIVE_HOSTS['maersk']
                or source.port not in (None, 443) or source.username or source.password):
            continue
        observed = instant(batch['observed_at'])
        if not now - timedelta(hours=1) <= observed <= now:
            continue
        events = batch['events']
        if set(extract_container_numbers({'events': events})) != expected:
            continue
        for event in events:
            call = event.get('transportCall') or {}
            modes = {source['modeOfTransport'] for source in (event, call) if source.get('modeOfTransport')}
            if (event.get('eventType') == 'TRANSPORT' and event.get('transportEventTypeCode') == 'ARRI'
                    and event.get('eventClassifierCode') == 'ACT' and modes == {'VESSEL'}
                    and same_port(shipment.destination_port, _event_location_code(event))
                    and event.get('eventID') and event.get('eventDateTime')):
                occurrence = instant(event['eventDateTime'])
                if occurrence <= observed:
                    arrival_times.add(occurrence)
    return len(arrival_times) == 1
