"""ONE DCSA T&T on the production apix domain; no operational writes."""
import os
import re
import time
from dataclasses import replace
from datetime import datetime, timezone

import requests

from shipment_sync.carriers.common import bounded_response_json, reject_response_redirect, parse_event_time, to_dcsa_movement_name
from shipment_sync.destination import same_port
from shipment_sync.models import ContainerMovementRecord, MovementEvent, ShipmentRef, ShipmentStatus
from shipment_sync.one_split_bookings import container_bookings
from shipment_sync.movement_archive import native_batch


class BookingLifecycleUnavailable(ValueError):
    """A successful containerless lookup has no explicit booking lifecycle."""


class OneDcsaClient:
    def __init__(self):
        self.key = os.getenv('ONE_DCSA_API_KEY', '').strip()
        self.secret = os.getenv('ONE_DCSA_API_SECRET', '').strip()
        self.base = 'https://apix.one-line.com'
        self.timeout = int(os.getenv('ONE_TIMEOUT_SECONDS', '60'))
        self.session = requests.Session()
        self.token = None
        self.expires = 0.0

    def _request(self, method, path, **kwargs):
        for attempt in range(3):
            try:
                response = self.session.request(method, self.base + path, timeout=self.timeout,
                    stream=True, allow_redirects=False, hooks={'response': reject_response_redirect}, **kwargs)
            except requests.RequestException:
                if attempt == 2:
                    raise RuntimeError('ONE DCSA connection failed') from None
                time.sleep(2 ** attempt)
                continue
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                response.close()
                time.sleep(2 ** attempt)
                continue
            try:
                if response.status_code >= 400:
                    raise RuntimeError(f'ONE DCSA HTTP {response.status_code}')
                return bounded_response_json(response), dict(response.headers)
            finally:
                response.close()
        raise RuntimeError('ONE DCSA request failed')

    def _token(self):
        if not self.key or not self.secret:
            raise RuntimeError('ONE DCSA credentials are missing')
        if self.token and time.monotonic() < self.expires:
            return self.token
        payload, _ = self._request('POST', '/v1/oauth/accesstoken?grant_type=client_credentials',
            auth=(self.key, self.secret), headers={'apikey': self.key, 'Content-Type': 'application/x-www-form-urlencoded'}, data='')
        products = payload.get('api_product_list_json', payload.get('api_product_list', ''))
        if 'DCSA TNT_PROD' not in products or not payload.get('access_token'):
            raise RuntimeError('ONE token lacks DCSA Track & Trace entitlement')
        self.token = payload['access_token']
        self.expires = time.monotonic() + max(0, int(payload.get('expires_in', 0)) - 60)
        return self.token

    def events(self, shipment, *, require_booking_identity=False):
        containers = re.findall(r'\b[A-Z]{4}\d{7}\b', (shipment.container_no or '').upper())
        if len(set(containers)) > 1:
            raise ValueError('ONE DCSA needs a single container per shipment record')
        if containers:
            params = {'equipmentReference': containers[0], 'limit': 100}
        elif shipment.booking_no:
            params = {'carrierBookingReference': shipment.booking_no.strip(), 'limit': 100}
        else:
            raise ValueError('ONE DCSA requires a container or booking reference')
        events, seen_cursors = [], set()
        for _ in range(20):
            token = self._token()
            try:
                page, headers = self._request('GET', '/v2/events', params=params,
                    headers={'Authorization': 'Bearer ' + token, 'apikey': self.key})
            except RuntimeError as exc:
                if str(exc) != 'ONE DCSA HTTP 401':
                    raise
                self.token = None
                page, headers = self._request('GET', '/v2/events', params=params,
                    headers={'Authorization': 'Bearer ' + self._token(), 'apikey': self.key})
            if not isinstance(page, list) or any(not isinstance(e, dict) for e in page):
                raise ValueError('ONE DCSA returned an invalid event list')
            for event in page:
                refs = [event.get('equipmentReference')] + [r.get('referenceValue') for r in event.get('references', []) if r.get('referenceType') == 'EQ']
                bookings = [r.get('documentReferenceValue') for r in event.get('documentReferences', []) if r.get('documentReferenceType') == 'BKG']
                if require_booking_identity and set(bookings) != {shipment.booking_no}:
                    raise ValueError('ONE split booking event has missing or conflicting booking identity')
                if containers and any(ref and ref != containers[0] for ref in refs):
                    raise ValueError('ONE DCSA returned a conflicting container')
                if shipment.booking_no and bookings and shipment.booking_no.strip() not in bookings:
                    raise ValueError('ONE DCSA returned a conflicting booking')
            events.extend(page)
            cursor = next((v for k, v in headers.items() if k.lower() in ('next-page-cursor', 'nextpagecursor')), None)
            if not cursor:
                if any(k.lower() == 'link' and 'rel="next"' in v for k, v in headers.items()):
                    raise ValueError('ONE DCSA returned unsupported link pagination')
                if len(page) >= 100:
                    raise ValueError('ONE DCSA full page without next cursor; completeness uncertain')
                break
            if cursor in seen_cursors:
                raise ValueError('ONE DCSA repeated a pagination cursor')
            seen_cursors.add(cursor)
            params['cursor'] = cursor
        else:
            raise ValueError('ONE DCSA pagination limit reached')
        unique = {}
        for event in events:
            identity = event.get('eventID')
            if not identity:
                raise ValueError('ONE DCSA event has no identity')
            old = unique.get(identity)
            if old is None or (event.get('eventCreatedDateTime', '') > old.get('eventCreatedDateTime', '')):
                unique[identity] = event
        return list(unique.values()), containers

    def fetch_status(self, shipment: ShipmentRef) -> ShipmentStatus:
        allocation = container_bookings(shipment)
        references = sorted(set(re.findall(r'\b[A-Z]{4}\d{7}\b', (shipment.container_no or '').upper())))
        discovery = None
        if not references or (shipment.expected_container_count and len(references) < shipment.expected_container_count):
            if not shipment.booking_no:
                raise ValueError('ONE DCSA needs a booking to discover the missing containers')
            discovery, _ = self.events(replace(shipment, container_no=None))
            discovered = _discovered_containers(discovery)
            if not set(references).issubset(discovered):
                raise ValueError('ONE DCSA booking does not include the listed containers')
            references = discovered
            if not references and not (shipment.container_no or '').strip():
                return self._map_booking_status(shipment, discovery)
        if not references or len(references) > 20:
            raise ValueError('ONE DCSA needs between one and twenty validated containers')
        if shipment.expected_container_count and len(references) != shipment.expected_container_count:
            raise ValueError('ONE DCSA container population does not match the shipment count')
        statuses = []
        movement_evidence = []
        for reference in references:
            scoped = replace(shipment, container_no=reference,
                             booking_no=allocation[reference] if allocation else shipment.booking_no)
            if allocation:
                events, requested = self.events(scoped, require_booking_identity=True)
            else:
                events, requested = (discovery, [reference]) if discovery is not None and len(references) == 1 else self.events(scoped)
            statuses.append(self._map_status(
                scoped, events, requested, require_return_identity=len(references) > 1))
            movement_evidence.append(native_batch(events, self.base + '/v2/events',
                request_booking=scoped.booking_no, request_container=reference))
        status = statuses[0] if len(statuses) == 1 else _aggregate_statuses(shipment, references, statuses)
        status.container_movements = [ContainerMovementRecord(
            container=reference,
            booking=allocation[reference] if allocation else shipment.booking_no,
            source_url=item.source_url, movements=list(item.recent_moves))
            for reference, item in zip(references, statuses)]
        status.movement_evidence = movement_evidence
        status.container_discovery_authoritative = bool(shipment.container_no)
        if allocation:
            status.container_booking_map = allocation
            details = []
            for reference, item in zip(references, statuses):
                eta = item.eta_local_text or (item.eta_time.isoformat() if item.eta_time else 'not available')
                details.append(f'{reference}: booking {allocation[reference]}, '
                               f'destination vessel {item.final_vessel_voyage or "not established"}, ETA {eta}, '
                               f'source {item.source_url}')
            status.movement_details = (status.movement_details or '') + '\nVerified split booking allocation:\n' + '\n'.join(details)
        return status

    def _map_booking_status(self, shipment, events):
        # Booking lifecycle evidence is independent of container allocation.
        # Never project booking-wide physical events onto an unassigned unit.
        booking_status = _booking_status(events, shipment.booking_no)
        if booking_status is None:
            raise BookingLifecycleUnavailable('ONE booking has no explicit lifecycle evidence; preserve existing shipment fields')
        arrivals = []
        for event in events:
            if event.get('eventType') != 'TRANSPORT' or event.get('transportEventTypeCode') != 'ARRI':
                continue
            if event.get('eventClassifierCode') not in ('EST', 'PLN'):
                continue
            call = event.get('transportCall') or {}
            location = event.get('eventLocation') or {}
            port = location.get('UNLocationCode') or call.get('UNLocationCode') or location.get('locationName')
            if not same_port(shipment.destination_port, port):
                continue
            if not event.get('eventDateTime'):
                continue
            date = _booking_event_time(event)
            arrivals.append((date, event))
        arrival = max(arrivals, default=None, key=lambda item: item[0])
        confirmed = booking_status == 'Confirmed'
        schedule_moves = []
        if confirmed:
            for event in events:
                if event.get('eventType') != 'TRANSPORT' or event.get('transportEventTypeCode') != 'DEPA':
                    continue
                # Booking-wide schedules need positive identity, not just an absent conflict.
                bookings = {r.get('documentReferenceValue') for r in event.get('documentReferences', [])
                            if r.get('documentReferenceType') == 'BKG'}
                if bookings != {shipment.booking_no}:
                    continue
                if event.get('eventClassifierCode') not in ('EST', 'PLN'):
                    continue
                call = event.get('transportCall') or {}
                location = event.get('eventLocation') or {}
                schedule_moves.append(MovementEvent(
                    name='Transport Departed (DEPA)', event_time=_booking_event_time(event),
                    event_time_local_text=event['eventDateTime'], event_state='estimated',
                    location_code=location.get('UNLocationCode') or call.get('UNLocationCode'),
                    transport_mode=call.get('modeOfTransport'),
                    vessel_voyage=(call.get('vessel') or {}).get('vesselName')))
        return ShipmentStatus(
            status_text=booking_status, booking_status_text=booking_status,
            booking_only=True, raw_source=self.base + '/v2/events',
            source_url=('https://ecomm.one-line.com/one-ecom/manage-shipment/cargo-tracking?trakNoParam='
                        + shipment.booking_no.strip() + '&trakNoTpCdParam=B'),
            eta_time=arrival[0] if confirmed and arrival else None,
            eta_local_text=arrival[1]['eventDateTime'] if confirmed and arrival else None,
            destination_forecast=MovementEvent(
                name='Transport Arrived (ARRI)', location=shipment.destination_port,
                event_time=arrival[0], event_time_local_text=arrival[1]['eventDateTime'],
                event_state='estimated',
            ) if confirmed and arrival else None,
            origin_departure=_origin_departure(schedule_moves, shipment.destination_port),
            final_vessel_voyage=_destination_sailing_voyage(arrival[1], events) if confirmed and arrival else None,
            destination_port=shipment.destination_port, require_destination_evidence=True,
            movement_details='Booking lifecycle only; containers are not yet assigned. No physical milestone inferred.')

    def _map_status(self, shipment, events, requested, *, require_return_identity=False):
        if not events:
            raise ValueError('ONE DCSA returned no events; preserve existing shipment fields')
        discovered = _discovered_containers(events)
        if requested and discovered and discovered != requested:
            raise ValueError('ONE DCSA mapped an unexpected container population')
        discovered = discovered or requested
        # Booking-wide movements must not be projected onto an arbitrary container.
        if not requested and len(discovered) != 1:
            raise ValueError('ONE DCSA booking has multiple/no containers; container-level tracking required')
        now = datetime.now(timezone.utc)
        moves, arrivals = [], []
        for e in events:
            if e.get('eventType') not in ('EQUIPMENT', 'TRANSPORT'):
                continue
            tc = e.get('transportCall') or {}
            loc = e.get('eventLocation') or {}
            code = loc.get('UNLocationCode') or tc.get('UNLocationCode')
            location = loc.get('locationName') or tc.get('otherFacility') or code
            raw_time = e.get('eventDateTime')
            if not isinstance(raw_time, str) or datetime.fromisoformat(raw_time.replace('Z', '+00:00')).tzinfo is None:
                raise ValueError('ONE DCSA event lacks an explicit timezone')
            dt = parse_event_time(raw_time)
            if dt is None or dt.tzinfo is None:
                raise ValueError('ONE DCSA event lacks a timezone-aware timestamp')
            classifier = e.get('eventClassifierCode')
            if classifier not in ('ACT', 'EST', 'PLN'):
                raise ValueError('ONE DCSA event has unknown classifier')
            if classifier == 'ACT' and dt > now:
                raise ValueError('ONE DCSA actual event is in the future')
            event_code = e.get('equipmentEventTypeCode') or e.get('transportEventTypeCode')
            vessel = (tc.get('vessel') or {}).get('vesselName')
            voyage = tc.get('exportVoyageNumber') or tc.get('importVoyageNumber')
            vv = ' '.join(str(x) for x in (vessel, voyage) if x) or None
            name = to_dcsa_movement_name(event=e)
            source_name = None
            if event_code == 'GTIN' and e.get('emptyIndicatorCode') == 'EMPTY':
                if require_return_identity and _discovered_containers([e]) != [shipment.container_no]:
                    continue
                source_name = 'Empty Container Returned from Customer'
            moves.append(MovementEvent(name=name, location=location, event_time=dt,
                event_time_local_text=raw_time, event_state='actual' if classifier == 'ACT' else 'estimated',
                vessel_voyage=vv, source_event_name=source_name, location_code=code,
                transport_mode=tc.get('modeOfTransport'),
                source_event_id=e.get('eventID'), container_reference=e.get('equipmentReference'),
                equipment_load_state=e.get('emptyIndicatorCode') if e.get('eventType') == 'EQUIPMENT' else None))
            if event_code == 'ARRI' and same_port(shipment.destination_port, code or location):
                arrivals.append((classifier == 'ACT', dt, raw_time, e))
        moves.sort(key=lambda m: m.event_time, reverse=True)
        actual = [m for m in moves if m.event_state == 'actual']
        latest = actual[0] if actual else None
        arrival = max(arrivals, default=None, key=lambda a: (a[0], a[1]))
        final_vessel = _destination_sailing_voyage(arrival[3], events) if arrival else None
        return ShipmentStatus(status_text=latest.name if latest else 'Awaiting actual ONE event',
            location=latest.location if latest else None, event_time=latest.event_time if latest else None,
            eta_time=arrival[1] if arrival else None, eta_local_text=arrival[2] if arrival else None,
            latest_move=latest, recent_moves=moves, discovered_containers=discovered,
            container_discovery_authoritative=bool(requested), raw_source=self.base + '/v2/events',
            source_url=('https://ecomm.one-line.com/one-ecom/manage-shipment/cargo-tracking?trakNoParam=' + discovered[0] + '&trakNoTpCdParam=C') if discovered else None,
            vessel_voyage=final_vessel,
            final_vessel_voyage=final_vessel,
            origin_departure=_origin_departure(moves, shipment.destination_port),
            destination_port=shipment.destination_port, require_destination_evidence=True)


def _booking_event_time(event):
    value = event.get('eventDateTime') or event.get('eventCreatedDateTime')
    try:
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (AttributeError, TypeError, ValueError):
        raise ValueError('ONE booking event lacks a valid timestamp') from None
    if date.tzinfo is None:
        raise ValueError('ONE booking event lacks an explicit timezone')
    return date


def _booking_status(events, booking):
    candidates = []
    for event in events:
        if event.get('eventType') != 'SHIPMENT' or event.get('documentTypeCode') != 'BKG':
            continue
        references = [event.get('documentID'), event.get('carrierBookingReference')]
        references += [r.get('documentReferenceValue') for r in event.get('documentReferences', [])
                       if r.get('documentReferenceType') == 'BKG']
        if booking not in references:
            raise ValueError('ONE booking lifecycle event lacks matching booking identity')
        if event.get('eventClassifierCode') != 'ACT':
            raise ValueError('ONE booking lifecycle event is not actual')
        date = _booking_event_time(event)
        if date > datetime.now(timezone.utc):
            raise ValueError('ONE booking lifecycle event is in the future')
        candidates.append((date, event.get('shipmentEventTypeCode')))
    if not candidates:
        return None
    latest = max(date for date, _ in candidates)
    codes = {code for date, code in candidates if date == latest}
    if len(codes) != 1:
        raise ValueError('ONE booking lifecycle events conflict at the same timestamp')
    code = codes.pop()
    return {'CONF':'Confirmed', 'PENC':'Pending', 'CANC':'Cancelled', 'REJE':'Rejected',
            'VOID':'Cancelled', 'HOLD':'Pending'}.get(code, 'Unconfirmed')


def _destination_sailing_voyage(arrival, events):
    call = arrival.get('transportCall') or {}
    vessel = call.get('vessel') or {}
    name = str(vessel.get('vesselName') or '').strip()
    if not name:
        return None
    export = str(call.get('exportVoyageNumber') or '').strip()
    inbound = str(call.get('importVoyageNumber') or '').strip()
    arrival_time = parse_event_time(arrival['eventDateTime'])
    candidates = []
    forecasts = set()
    for event in events:
        classifier = event.get('eventClassifierCode')
        if classifier not in ('ACT', 'EST', 'PLN'):
            continue
        code = event.get('equipmentEventTypeCode') or event.get('transportEventTypeCode')
        if code not in ('LOAD', 'DEPA'):
            continue
        other_call = event.get('transportCall') or {}
        other = other_call.get('vessel') or {}
        if str(other.get('vesselName') or '').strip().upper() != name.upper():
            continue
        if vessel.get('vesselIMONumber') and other.get('vesselIMONumber') and vessel['vesselIMONumber'] != other['vesselIMONumber']:
            continue
        voyage = str(other_call.get('exportVoyageNumber') or '').strip()
        when = parse_event_time(event.get('eventDateTime'))
        if not voyage or when is None or when > arrival_time:
            continue
        # Bind evidence to the voyage number, not an earlier rotation of the same ship.
        reference = export or inbound
        if reference and _voyage_number(voyage) != _voyage_number(reference):
            continue
        if classifier == 'ACT':
            candidates.append((when, voyage))
        else:
            forecasts.add(voyage)
    if candidates:
        latest = max(when for when, _ in candidates)
        voyages = {voyage for when, voyage in candidates if when == latest}
        if len(voyages) != 1:
            return None
        export = next(iter(voyages))
    elif not export and forecasts:
        # A unique export schedule may supply a forecast vessel, never actual transit.
        if len(forecasts) != 1:
            return None
        export = next(iter(forecasts))
    # An arrival import voyage is not the sailing voyage printed on documents.
    return f'{name} {export}' if export else None


def _voyage_number(voyage):
    match = re.fullmatch(r'0*(\d+)[A-Za-z]?', voyage)
    return match.group(1) if match else voyage.upper()


def _discovered_containers(events):
    return sorted({ref for e in events for ref in ([e.get('equipmentReference')] + [r.get('referenceValue') for r in e.get('references', []) if r.get('referenceType') == 'EQ']) if ref and re.fullmatch(r'[A-Z]{4}\d{7}', ref)})


def _origin_departure(moves, destination):
    departures = [m for m in moves if m.name.endswith('(DEPA)') and m.event_time is not None
                  and m.location_code and not same_port(destination, m.location_code)
                  and (m.transport_mode or '').upper() not in {'TRUCK', 'ROAD', 'RAIL', 'TRAIN'}]
    if not departures:
        return None
    first = min(departures, key=lambda m: m.event_time)
    loads = [m for m in moves if m.name.endswith('(LOAD)') and m.event_time is not None and m.location_code
             and not same_port(destination, m.location_code)
             and (m.transport_mode or '').upper() not in {'TRUCK', 'ROAD', 'RAIL', 'TRAIN'}]
    first_load = min(loads, key=lambda m: m.event_time) if loads else None
    anchors = [m for m in moves if m.event_time is not None and m.location_code
               and not same_port(destination, m.location_code)
               and m.name.endswith('(GTIN)') and m.equipment_load_state == 'LADEN'
               and (first_load is None or m.event_state == 'actual')
               and not any(out.name.endswith('(GTOT)') and out.event_time is not None
                           and (m.location_code == out.location_code
                                or same_port(m.location_code, out.location_code))
                           and m.event_time <= out.event_time
                           and (first_load is None or out.event_time <= first_load.event_time)
                           for out in moves)] + loads
    # Empty pickup may be at an inland depot or another port. Only laden
    # terminal/load evidence can bind the first sailing port, including barges.
    # A later gate-out invalidates a depot gate-in. Forecast gate-ins cannot
    # displace explicit loading evidence when the carrier schedule is unordered.
    if anchors:
        first = min(anchors, key=lambda m: m.event_time)
    origin = [m for m in departures if first.location_code == m.location_code
              or same_port(first.location_code, m.location_code)]
    if not origin:
        return None
    actual = [m for m in origin if m.event_state == 'actual']
    if actual:
        return min(actual, key=lambda m: m.event_time)
    if len({(m.event_time, m.vessel_voyage) for m in origin}) != 1:
        raise ValueError('ONE booking has conflicting origin departure schedules; confirm the rebooking before updating')
    return origin[0]


def _aggregate_statuses(shipment, references, statuses):
    # A shipment milestone is complete only when every container has actual
    # evidence for that movement at the same port. Completion is the last date.
    indexed = []
    for status in statuses:
        by_key = {}
        for move in status.recent_moves:
            if not move.location_code:
                continue
            destination_gate = same_port(shipment.destination_port, move.location_code) and (move.name.endswith('(GTOT)') or move.source_event_name == 'Empty Container Returned from Customer')
            if destination_gate and not any(
                prior.event_state == 'actual' and prior.name.endswith('(DISC)')
                and prior.equipment_load_state == 'LADEN'
                and same_port(shipment.destination_port, prior.location_code or prior.location)
                and prior.event_time <= move.event_time for prior in status.recent_moves
            ):
                continue
            key = (move.name, move.location_code, move.source_event_name, move.event_state, move.equipment_load_state)
            if key not in by_key or move.event_time > by_key[key].event_time:
                by_key[key] = move
        indexed.append(by_key)
    common = set(indexed[0]).intersection(*(set(index) for index in indexed[1:]))
    moves = []
    for key in common:
        evidence = [index[key] for index in indexed]
        last = max(evidence, key=lambda move: move.event_time)
        vessels = {move.vessel_voyage for move in evidence}
        moves.append(replace(last, vessel_voyage=last.vessel_voyage if len(vessels) == 1 else None))
    moves.sort(key=lambda move: move.event_time, reverse=True)
    actual = [move for move in moves if move.event_state == 'actual']
    all_empty_returned = any(
        move.source_event_name == 'Empty Container Returned from Customer'
        and move.equipment_load_state == 'EMPTY'
        and same_port(shipment.destination_port, move.location_code)
        and move.event_time <= datetime.now(timezone.utc)
        for move in actual
    )
    latest = actual[0] if actual else None
    eta_status = max(statuses, key=lambda status: status.eta_time) if all(status.eta_time for status in statuses) else None
    vessels = {status.final_vessel_voyage for status in statuses}
    final_vessel = next(iter(vessels)) if len(vessels) == 1 else None
    departures = [status.origin_departure for status in statuses]
    origin_departure = None
    if all(departures) and len({m.location_code for m in departures}) == 1:
        origin_departure = max(departures, key=lambda m: m.event_time)
        if any(m.event_state != 'actual' for m in departures):
            origin_departure = replace(origin_departure, event_state='estimated')
    return ShipmentStatus(status_text=latest.name if latest else 'Awaiting actual ONE event for every container',
        location=latest.location if latest else None, event_time=latest.event_time if latest else None,
        eta_time=eta_status.eta_time if eta_status else None,
        eta_local_text=eta_status.eta_local_text if eta_status else None,
        latest_move=latest, recent_moves=moves, discovered_containers=references,
        container_discovery_authoritative=bool(shipment.container_no), raw_source='https://apix.one-line.com/v2/events',
        source_url=statuses[0].source_url, vessel_voyage=final_vessel,
        final_vessel_voyage=final_vessel, destination_port=shipment.destination_port,
        origin_departure=origin_departure,
        require_destination_evidence=True,
        all_containers_empty_returned=all_empty_returned,
        movement_details=f'Shipment milestones require matching evidence across all {len(references)} containers.')
