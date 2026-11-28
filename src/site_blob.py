"""Where the Databricks job leaves the site's generated files for the Pages deploy.

The Pages workflow runs on a GitHub runner, which cannot reach the DB any
more, so the daily job exports each product's data file and parks it on the
dev blob; the deploy workflow just downloads them (see
scripts/publish_site_data.py and scripts/fetch_site_data.py).

Each entry: product -> (path under site/, blob name, required). A required file
missing on the blob fails the deploy; an optional one is skipped with a
warning, so one product's missing data never blocks the others.
"""

BLOB_STAGE = "dev"
BLOB_CONTAINER = "projects"

SITE_FILES = {
    # Storms / Droughts review page; written by the publish_site task. The blob
    # name predates the /review/ move and is kept so old and new code agree.
    "review": ("review/data.json", "ds-cerf-supplement/site/data.json", True),
    # CBPF mirror ERD page; written by the refresh_cbpf_full task.
    "mirror": ("mirror/meta.json", "ds-cerf-supplement/site/mirror/meta.json", False),
}
