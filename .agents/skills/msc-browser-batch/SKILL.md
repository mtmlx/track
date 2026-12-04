---
name: msc-browser-batch
description: Capture an explicitly approved MSC shipment batch in the browser and package it for read-only AWS preview.
---

# MSC browser batch preview

Use this workflow only with a fresh, privately supplied batch manifest approved
by a reviewer. Do not discover or add unapproved shipments. The single-shipment
operator test remains documented in `docs/msc-operator-test/README.md`.

Follow `docs/msc-browser-batch-preview.md`. Use the normal MSC tracking page.
Stop on a challenge or missing evidence. Do not bypass controls, guess shipment
identity, or drop a failed capture to make a batch pass.

Return the private package and SHA-256 to the authorized AWS preview reviewer.
Do not run AWS tasks, use production credentials, apply results, or write to
ClickUp as part of operator capture.
