"""Select independently classified ocean arrival evidence for ClickUp dates."""

from datetime import datetime

from .destination import same_delivery_place, same_port
from .models import MovementEvent, ShipmentRef, ShipmentStatus


def destination_arrivals(
    shipment: ShipmentRef, status: ShipmentStatus, now: datetime,
) -> tuple[MovementEvent | None, MovementEvent | None]:
    pod = shipment.destination_port
    if (status.raw_source == "msc-browser-assisted:capture"
            and same_port(status.validated_ocean_port, status.destination_port)
            and same_delivery_place(pod, status.place_of_delivery)):
        pod = status.validated_ocean_port
    if not pod:
        return None, None

    estimates, actuals = [], []
    for move in status.recent_moves:
        mode = (move.transport_mode or "").strip().upper()
        if (not move.name.endswith("(ARRI)")
                or not same_port(pod, move.location_code or move.location)
                or mode not in {"", "VESSEL", "BARGE"}
                or (not mode and not (move.vessel_voyage or "").strip())
                or move.event_time is None or move.event_time.tzinfo is None):
            continue
        if (status.raw_source or "").startswith("maersk-events-api:") and not move.event_occurrence_time:
            continue
        if move.event_state == "estimated":
            estimates.append(move)
        elif (move.event_state == "actual" and not status.booking_only and move.event_time <= now
              and (status.raw_source != "msc-browser-assisted:capture" or move == status.msc_actual_arrival)):
            actuals.append(move)

    # Only carrier adapters can designate an explicit, port-bound schedule.
    fallback = status.destination_forecast
    if (not estimates and fallback and fallback.event_state == "estimated"
            and fallback.event_time is not None and fallback.event_time.tzinfo is not None
            and same_port(pod, fallback.location_code or fallback.location)):
        estimates.append(fallback)
    return (
        max(estimates, key=lambda move: move.event_time, default=None),
        max(actuals, key=lambda move: move.event_time, default=None),
    )
