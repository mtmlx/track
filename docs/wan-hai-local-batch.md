# Local Wan Hai browser batch

Use the same ClickUp list discovery settings as Track & Trace, with the
operator's own ClickUp API token or OAuth access token in a private local
environment. The ClickUp browser session does not automatically authenticate
the CLI. No AWS SSO, ECS task, or carrier credentials are needed.

1. Review every eligible Wan Hai task in the configured lists. Exclude legal
   holds, closed tasks, and terminal statuses. Look up each booking or B/L in
   the official Wan Hai browser form. Stop on a challenge and have the operator
   complete it. Transcribe only explicit carrier evidence from B/L Data and
   linked container histories. Keep the capture file and output private.
2. Run the preview below. Report tasks with no usable evidence separately.
   Resolve any unsafe writes, then re-preview. The digest binds the exact
   evidence, planned date changes, and current task identity.
3. Apply only a reviewed digest after acknowledging that **each field write
   can trigger a customer notice**. Apply verifies each date by reading it
   back. Inspect ClickUp before retrying an uncertain result. No status,
   comments, or Last T&T timestamps are written.

```sh
python -m shipment_sync.wan_hai_field_batch captures.json --env-file /path/to/private.env
python -m shipment_sync.wan_hai_field_batch canary.json --env-file /path/to/private.env --canary-task task123
python -m shipment_sync.wan_hai_field_batch captures.json --env-file /path/to/private.env \
  --apply-preview REVIEWED_DIGEST --acknowledge-customer-notices
```

Example capture shape (illustrative dates and references only):

```json
{
  "schema_version": 1,
  "captures": [{
    "task_id": "task123",
    "captured_at": "2026-12-04T18:00:00Z",
    "bl": "031G123456",
    "pod": "PUERTO QUETZAL (GT)",
    "containers": ["WHSU4002923"],
    "estimated_arrival": {
      "label": "Estimated Arrival Date", "state": "estimated",
      "port": "PUERTO QUETZAL (GT)", "date": "2026-12-27"
    }
  }]
}
```

Omit unsupported rows. For `estimated_departure`, use the explicit carrier
label `Estimated Departure Date`, state `estimated`, date, and the matching
port of loading (not a transshipment port). For `actual_arrival`, use the explicit carrier label
`Actual Arrival Date`, state `actual`, destination port, date, and `vessel`.
An actual arrival preserves the previous ETA. For `discharges`, key each row
by assigned container; require the same `bl`, explicit carrier label
`Full Container Discharged From Vessel`, state `actual`, port, and date for
each container. Write the last validated discharge date separately from ATA.
Do not convert a date-only forecast, generic gate movement, or unclear
carrier label into an actual event. If the B/L covers a split, supply the
full visible B/L roster and the exact `booking` on ClickUp; the task needs
both its Master B/L and independently assigned container numbers.
