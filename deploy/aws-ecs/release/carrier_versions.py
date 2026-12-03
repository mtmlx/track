import json
import os
from datetime import datetime, timezone
from urllib.request import Request, urlopen


def changed_components(current, previous, components):
    if set(current) != set(components):
        raise ValueError("Carrier manifest must enumerate every carrier and shared code")
    changed = []
    for name, item in current.items():
        version = item.get("version")
        summary = item.get("summary")
        if type(version) is not int or version < 0 or not isinstance(summary, str) or not summary.strip():
            raise ValueError(f"Invalid carrier version entry: {name}")
        old = previous.get(name)
        if old is None:
            if version:
                changed.append(name)
        elif item != old:
            if version != old["version"] + 1:
                raise ValueError(f"Increment the carrier version exactly once: {name}")
            changed.append(name)
    return sorted(changed)


def github_provenance(sha):
    def get(path):
        request = Request(f"https://api.github.com/repos/mtmlx/track/{path}", headers={
            "Authorization": "Bearer " + os.environ["RELEASE_GITHUB_TOKEN"],
            "Accept": "application/vnd.github+json",
        })
        with urlopen(request, timeout=20) as response:
            return json.load(response)

    commit = get(f"commits/{sha}")
    candidates = get(f"commits/{sha}/pulls")
    pulls = [get(f"pulls/{pr['number']}") for pr in candidates]
    matches = [pr for pr in pulls if pr["merge_commit_sha"] == sha and pr["merged_at"]]
    if len(matches) > 1:
        raise RuntimeError("Ambiguous pull request provenance")
    pr = matches[0] if matches else {}
    return {
        "commit_author": (commit.get("author") or {}).get("login"),
        "commit_author_name": commit["commit"]["author"]["name"],
        "pr_author": (pr.get("user") or {}).get("login"),
        "merged_by": (pr.get("merged_by") or {}).get("login"),
        "merged_at": pr.get("merged_at"),
        "pull_request": pr.get("html_url"),
        "workflow_actor": os.environ["GITHUB_ACTOR"],
        "deployment_triggering_actor": os.environ["GITHUB_TRIGGERING_ACTOR"],
        "workflow_run": f"https://github.com/mtmlx/track/actions/runs/{os.environ['GITHUB_RUN_ID']}",
        "run_attempt": int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
    }


def deployment_record(sha, image, manifest, changed, carriers, schedules, provenance, aws_role):
    return {
        "schema_version": 1,
        "commit": sha,
        "image": image,
        "schedule_targets_verified_at": datetime.now(timezone.utc).isoformat(),
        "aws_execution_identity": aws_role,
        "provenance": provenance,
        "shared": {**manifest["shared"], "changed": "shared" in changed},
        "carriers": {
            carrier: {
                **manifest[carrier],
                "carrier_change": carrier in changed,
                "shared_change": "shared" in changed,
                "task_definition": schedules[f"track-trace-{carrier}-every-6h"]["Target"]
                ["EcsParameters"]["TaskDefinitionArn"],
            }
            for carrier in carriers
        },
    }
