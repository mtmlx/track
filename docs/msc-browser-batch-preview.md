# Reviewed MSC browser batch preview

An authorized reviewer re-reads ClickUp and prepares a private JSON manifest:
`{"schema_version": 1, "shipments": [...]}`. Each entry uses the existing
single-shipment manifest format with `approved_for_preview: true` and
`reviewed_tags` containing the live task's tags (an empty array if none).
Exclude legal holds and non-eligible shipments before capture. Do not approve
any ambiguous booking, B/L, POD, or container population.

For up to ten approved shipments, look up booking/B/L and each container in
the normal MSC website. Retain the visible booking/B/L and destination with
each complete individual history. Place text captures in
`captures/<internal-task-id>/<container>.txt`. Fill in the actual capture
timestamp after capture. See the single-shipment guide for the six-hour
review and capture limits. Report failures privately without fabricating data
or changing the approved scope.

```bash
python -m shipment_sync.msc_operator_pack --batch-manifest manifest.json \
  --captures-dir captures --output-dir reviewed-preview
```

Send the manifest, batch, and report through the approved private channel,
never to GitHub. The maintainer verifies hashes and re-reads current ClickUp
identity and eligibility before using the existing ECS import procedure with
`--import-batch-url` and **without** `--apply`. The current importer rejects
`--apply` on a preview-marked package. The marker is not an IAM control or an
approval mechanism; only authorized maintainers can launch the ECS importer.

Inspect every proposed update and rejection, and verify the run reports no
ClickUp writes. Any production apply is a separate approval and operator
workflow; do not remove the marker or repurpose this package as write approval.
