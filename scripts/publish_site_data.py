"""
Park one or more of the site's generated files on the dev blob and ask GitHub
to deploy the Pages site from them. Run by the daily Databricks job:

  publish_site task:       publish_site_data.py review   (site/review/data.json)
  refresh_cbpf_full task:  publish_site_data.py mirror   (site/mirror/meta.json)

  1. upload each file -> its blob name in src/site_blob.SITE_FILES (dev blob)
  2. POST a workflow_dispatch for deploy-site.yml (needs GITHUB_TOKEN with
     actions:write on the repo; skipped with a warning when absent — the
     workflow's daily 16:00 UTC schedule is the backstop either way).

With no product named it publishes `review` (what the publish_site task ran
before the mirror page existed).
"""
import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

import ocha_stratus as stratus

sys.path.insert(0, str(Path(__file__).parent.parent))
from src.site_blob import BLOB_CONTAINER, BLOB_STAGE, SITE_FILES  # noqa: E402

SITE = Path(__file__).parent.parent / "site"
REPO = os.getenv("GITHUB_REPOSITORY", "OCHA-DAP/ds-cerf-supplement")
WORKFLOW = "deploy-site.yml"


def upload(product: str) -> None:
    rel, blob_name, _required = SITE_FILES[product]
    path = SITE / rel
    payload = path.read_bytes()
    doc = json.loads(payload)  # never park a truncated / non-JSON file
    count = len(doc.get("rows", doc.get("tables", [])))
    stratus.upload_blob_data(
        payload,
        blob_name,
        stage=BLOB_STAGE,
        container_name=BLOB_CONTAINER,
        content_type="application/json",
    )
    print(f"uploaded {rel} ({len(payload):,} bytes, {count} entries) -> {BLOB_STAGE}:{BLOB_CONTAINER}/{blob_name}")


def dispatch() -> None:
    token = os.getenv("GITHUB_TOKEN")
    if not token:
        print("WARNING: GITHUB_TOKEN not set — not dispatching deploy-site (daily schedule will pick it up)")
        return
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches",
        data=json.dumps({"ref": "main"}).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        print(f"dispatched {WORKFLOW} on {REPO}: HTTP {resp.status}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    # validated by hand: argparse rejects an empty list with choices= before 3.12
    ap.add_argument("products", nargs="*", help=f"which file(s) to publish: {', '.join(sorted(SITE_FILES))} "
                                                 "(default: review)")
    args = ap.parse_args()
    unknown = [x for x in args.products if x not in SITE_FILES]
    if unknown:
        ap.error(f"unknown product(s) {', '.join(unknown)}; choose from {', '.join(sorted(SITE_FILES))}")
    for product in args.products or ["review"]:
        upload(product)
    dispatch()


if __name__ == "__main__":
    main()
