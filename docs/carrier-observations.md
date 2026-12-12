# Read-only carrier observations

The default remains off. With MOVEMENT_OBSERVATIONS_ENABLED=true, existing successful lookups for Wan Hai, COSCO and Evergreen can retain a bounded selection of tracking fields under each registered task's observations/ prefix. Use one polling owner per carrier and list. Do not schedule an additional run alongside an existing poller. This change does not install a schedule or enable ClickUp writes.

The publisher requires the current catalog, a matching single booking and exact equipment allocation. It checks the configured HTTPS host and strips URLs and request headers from the observation. The hash covers the parsed payload, not the original HTTP bytes. The stored fields are untrusted context. They cannot establish a completed movement, a BL approval, or authority to contact anyone. Unsupported pages and missing carrier access still require source recovery.

In the consumer, pin observation_hosts under container_movements.approved_readers.tracktrace-s3-v1 by exact registered carrier name. Enable only reviewed production hosts. Check archive object version, immutable hash, shipment binding and freshness. Test with a synthetic shipment and repeat the same capture. Verify a single pointer, no duplicate manifest and no change to native latest.json.

A native source remains required to confirm actuals. To roll back, disable MOVEMENT_OBSERVATIONS_ENABLED and remove the corresponding observation_hosts configuration. Retain evidence history.
