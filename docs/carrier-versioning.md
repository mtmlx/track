# Track & Trace carrier versioning

For each carrier behavior change, increment its version in
`deploy/carrier-changes.json` by one and replace the summary. For changes to
shared behavior or deployment infrastructure, increment `shared`. A common
image rollout does not by itself increment each carrier version. Version zero
is the baseline at adoption, not a reconstruction of earlier changes.

After verifying the production ECS schedule targets, the deployment workflow
publishes `carrier-deployments.json` in the release evidence artifact and the
existing S3 release evidence prefix. Each carrier entry records its declared
version, whether it changed relative to the release commit's first parent,
and its verified ECS task definition. The record includes the common image
digest, commit, verification time, workflow run and attempt, execution identity,
Git commit author, PR author and merger when an exact merged PR is associated,
and both the original workflow actor and triggering actor (which can differ
on reruns). It verifies deployment, not that a scheduled worker has run.

Silvia's initial handoff is read-only: inspect the source in GitHub and verify
the deployed ONE schedule and logs using the TrackTraceReadOnly AWS session.
No code edits, pushes, deployments, task runs, or permission changes are
needed for the handoff.
