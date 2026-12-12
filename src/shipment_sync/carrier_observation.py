"""Secondary carrier observations. Never issue physical completion events."""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

HOSTS = {
    'wan hai': {'vip.wanhai.com', 'www.wanhai.com'},
    'cosco': {'elines.coscoshipping.com', 'api.lines.coscoshipping.com'},
    'evergreen': {'www.evergreen-line.com', 'ct.shipmentlink.com', 'www.shipmentlink.com'},
}
# Do not persist session parameters, HTML forms, customer details or credentials.
FIELDS = set('place_of_receipt port_of_loading port_of_discharging booking_reference booking_status estimated_departure_date estimated_arrival_date '
             'status_text event_time_local_text location vessel voyage origin destination '
             'eta etd ata atd eventdatetime eventtype status eventdescription eventlocation '
             'eventdate eventtime portname portcode containerstatus containerno containernumber '
             'equipmentreference bookingno bookingnumber vesselname voyageno milestoneName'.lower().split())


def observation(line, url, reference, payload):
    if os.getenv('MOVEMENT_OBSERVATIONS_ENABLED') != 'true' or line not in HOSTS:
        return None
    try:
        endpoint = urlsplit(url)
        if (endpoint.scheme != 'https' or endpoint.netloc not in HOSTS[line]
                or not re.fullmatch(r'[A-Za-z0-9_-]{3,40}', reference)):
            return None
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        if len(raw) > 8_000_000:
            return None
        rows = []
        def collect(obj):
            if isinstance(obj, dict):
                fields = {k: v for k,v in obj.items() if k.lower() in FIELDS
                          and isinstance(v, (int, str)) and len(str(v)) <= 150}
                if fields:
                    rows.append(fields)
                for child in obj.values():
                    collect(child)
            elif isinstance(obj, list):
                for child in obj:
                    collect(child)
        collect(payload)
        if not rows or len(rows) > 5000 or len(json.dumps(rows)) > 32768:
            return None
        return dict(carrier=line, host=endpoint.hostname, request_reference=reference,
                    observed_at=datetime.now(timezone.utc).isoformat(),
                    payload_sha256=hashlib.sha256(raw).hexdigest(), rows=rows)
    except (TypeError, ValueError, RecursionError):
        return None
