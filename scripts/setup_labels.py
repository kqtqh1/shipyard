"""One-time target repository setup: create Shipyard's labels from labels.yml.

This is NOT part of Shipyard's agent: it runs with YOUR token (a fine-grained personal access token
with "Issues: read and write" on the target repo only), never with the GitHub App, and the shipyard
package never imports it. It is idempotent: existing labels are left alone or updated in place.

    GITHUB_SETUP_TOKEN=... python scripts/setup_labels.py owner/repo            # show the plan
    GITHUB_SETUP_TOKEN=... python scripts/setup_labels.py owner/repo --apply    # create/update labels
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import quote

import httpx
import yaml

DEFAULT_LABELS = Path(__file__).resolve().parents[1] / "shipyard_kit" / "templates" / "labels.yml"


def plan(wanted: list[dict], existing: list[dict]) -> list[tuple[str, dict]]:
    current = {label["name"].lower(): label for label in existing}
    steps = []
    for label in wanted:
        body = {"name": label["name"], "color": label["color"].lstrip("#"), "description": label["description"]}
        found = current.get(label["name"].lower())
        if found is None:
            steps.append(("create", body))
        elif (found["color"].lower(), found.get("description") or "") != (body["color"].lower(), body["description"]):
            steps.append(("update", body))
    return steps


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", help="target repository, owner/name")
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS, help="labels.yml to apply")
    parser.add_argument("--apply", action="store_true", help="make the changes (default: only print them)")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_SETUP_TOKEN")
    if not token:
        print("set GITHUB_SETUP_TOKEN to a personal access token for the target repo", file=sys.stderr)
        return 2
    wanted = yaml.safe_load(args.labels.read_text())
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "shipyard-setup"}
    with httpx.Client(base_url=f"https://api.github.com/repos/{args.repo}", headers=headers, timeout=30) as http:
        existing, url = [], "/labels?per_page=100"
        while url:
            response = http.get(url)
            response.raise_for_status()
            existing += response.json()
            url = response.links.get("next", {}).get("url")
        steps = plan(wanted, existing)
        for action, body in steps:
            print(f"{'' if args.apply else '[plan] '}{action} {body['name']}")
            if args.apply:
                if action == "create":
                    response = http.post("/labels", json=body)
                else:
                    response = http.patch(f"/labels/{quote(body['name'], safe='')}", json=body)
                response.raise_for_status()
    print(f"{len(steps)} change(s){'' if args.apply else ' planned; rerun with --apply'}; {len(wanted)} labels in {args.labels.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
