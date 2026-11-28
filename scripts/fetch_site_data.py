"""
Deploy-side counterpart of publish_site_data.py: download every file the daily
Databricks job parked on the dev blob (src/site_blob.SITE_FILES) into site/.
Run by deploy-site.yml on the GitHub runner (needs DSCI_AZ_BLOB_DEV_SAS).

A required file that is missing or not valid JSON fails the run. An optional
one is skipped with a GitHub warning annotation, and its page shows its own
"failed to load" message, so the other products still deploy.
"""
import json
import sys
from pathlib import Path

import ocha_stratus as stratus

sys.path.insert(0, str(Path(__file__).parent.parent))
from src.site_blob import BLOB_CONTAINER, BLOB_STAGE, SITE_FILES  # noqa: E402

SITE = Path(__file__).parent.parent / "site"


def fetch(rel: str, blob_name: str) -> None:
    payload = stratus.load_blob_data(blob_name, stage=BLOB_STAGE, container_name=BLOB_CONTAINER)
    if isinstance(payload, str):
        payload = payload.encode()
    doc = json.loads(payload)  # fail loudly on a truncated / empty upload
    out = SITE / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(payload)
    count = len(doc.get("rows", doc.get("tables", [])))
    print(f"wrote {out} ({len(payload):,} bytes, {count} entries, generated {doc.get('generated_at')})")


def main():
    for product, (rel, blob_name, required) in SITE_FILES.items():
        try:
            fetch(rel, blob_name)
        except Exception as e:  # noqa: BLE001
            if required:
                raise
            first_line = (str(e).strip().splitlines() or [""])[0][:200]
            print(f"::warning::{product}: could not fetch {blob_name} ({type(e).__name__}: {first_line}); "
                  f"site/{rel} not deployed")


if __name__ == "__main__":
    main()
