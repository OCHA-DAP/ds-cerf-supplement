# ds-cerf-supplement

Supplements CERF allocation data with the IBTrACS storm(s) each storm allocation
relates to and the **valid period** (the months of the actual meteorological
drought) of each drought allocation, and publishes the results as a static site
on GitHub Pages.

A daily pipeline (no interactive app), chained so each stage runs after the last:

1. **Refresh OneGMS mirror** (Databricks job `CERF Supplement Daily`, task `refresh`) — daily 13:00 UTC. Upserts the CERF feed into `aa.cerf_allocation` so newly-published allocations are matchable. On success it triggers the matchers.
2. **Match storms** (task `match_storms`) — runs after the mirror. Stage 1 backfills SIDs that resolve unambiguously from the allocation title and opens a GitHub issue (tagging the maintainer) for the rest; stage 2 (Claude) researches the remainder and applies validated, high-confidence matches.
3. **Match droughts** (task `match_droughts`) — runs after the storm matcher (matchers serialize — they share `aa.cerf_supplement` writes). Claude reads each undated drought allocation's OneGMS narratives (+ web search) to date the **rainfall deficit** — often up to a year before the allocation — and the apply step writes only validated, confidence ≥ 0.8 periods; the rest get a `cerf-drought` issue to confirm.
4. **Deploy site** (task `publish_site` → [workflow](.github/workflows/deploy-site.yml)) — runs after matching. The site's data is regenerated from the DB, parked on the dev blob and deployed to Pages by GitHub Actions: a **landing page** at the root (team landing-page convention, HDX v2 styling) with each product under its own path — the Storms / Droughts review page at **https://ocha-dap.github.io/ds-cerf-supplement/review/** and the CBPF mirror ERD at **https://ocha-dap.github.io/ds-cerf-supplement/mirror/**.
5. **Refresh the other mirrors** (task `refresh_mirrors`) — runs after the site, whatever happened before it: the CBPF, donor-contribution and CERF project mirrors. Nothing above reads them, so a flaky feed here fails the job without holding up the matchers or the site.
6. **Refresh the complete raw CBPF mirror** (task `refresh_cbpf_full`) — the job's last task, also whatever happened before it: every public CBPF API surface into schema `cbpf` (about 45 minutes), then the mirror ERD is regenerated and the site redeployed.

Annotations live in the **dev DB** (schema `aa`), next to the `aa.cerf_allocation`
feed mirror. SIDs are added by the matcher; anything it can't resolve is filled by
Claude or by a human reply on the issue, keyed by `ApplicationCode`.

## Storage (dev DB, schema `aa`)

Source of truth is the DB (not a blob) — the matches are mutable, row-level
records, and they join to the rest of the AA data:

- `aa.cerf_allocation_storm (application_code, sid)` — one row per matched storm (multi-storm friendly, e.g. Haiti 2008 = Fay/Gustav/Hanna/Ike)
- `aa.cerf_supplement (application_code, not_tc, valid_month_start, valid_year_start, valid_month_end, valid_year_end, confidence, notes, updated_at)` — `valid_*` hold the drought valid period (start/end month+year — it can span a year boundary); `confidence` is the Claude matcher's stated confidence for auto-applied picks (NULL = set by a human)

Both keyed on `ApplicationCode` (**not** `ApplicationID` — reused across unrelated
allocations in the feed). One join gives allocation × storm × track:

```sql
SELECT a.country_name, a.year, i.name, i.season
FROM aa.cerf_allocation_storm s
JOIN aa.cerf_allocation  a USING (application_code)
JOIN storms.ibtracs_storms i USING (sid);
```

`src/storage.py` reads/writes these tables (same DataFrame API as before). The
old blob parquet (`global/cerf/cerf_supplemental_data.parquet`) is retired;
`scripts/migrate_blob_to_db.py` did the one-off migration.

### The `aa.cerf_allocation` mirror

The storm tables join to `aa.cerf_allocation` — a **pure mirror** of the OneGMS feed,
and this repo is its **sole writer**: `scripts/refresh_mirror.py` keeps it current with
a daily **upsert** (feed columns + the deterministic `aa_keyword`), keyed on
`ApplicationCode`. Everything AA-interpretive lives in separate KB-owned tables
(`aa.actual_activation` + the curated `aa.activation_allocation` crosswalk, maintained
by ds-knowledge-base's `aa-links` confirm flow) — this script never touches those.

### Donor contributions (`aa.cerf_contribution`, `aa.cbpf_contribution`, `aa.v_contribution`)

Who paid into CERF and into each CBPF / regional fund, per fiscal year — the base for
**donor shares** of anticipatory-action money (a donor's share of a fund's income in a
year × the AA that fund released / pre-arranged that year; ds-aa-tracking's donor
dashboard). `scripts/refresh_contributions.py` (third script of the `refresh_mirrors` task in
the CERF Supplement Daily Databricks job, sole writer) mirrors the CERF GMS `donorcontribution.json` feed (one row per
contribution; the nested pledge / commitment / received / write-off legs are summed)
and the CBPF OData `ContributionTotal` set (fund × donor × fiscal year, paid +
pledged), and (re)creates `aa.v_contribution`, a fund-agnostic union with donor names
harmonized across the two feeds.

### The CBPF mirrors (schema `aa` + schema `cbpf`)

This repo is the home of **all** OneGMS mirrors, CBPF included. Two layers:

- **Normalized, AA-facing** (schema `aa`, refreshed by the `refresh_mirrors` task):
  `aa.cbpf_allocation` + `aa.cbpf_fund` (`scripts/refresh_cbpf.py`, also the
  fund-agnostic `aa.v_allocation` view) and `aa.cbpf_project` +
  `_cluster` + `_subip` (`scripts/refresh_cbpf_projects.py`).
- **Complete raw mirror of the public CBPF API** (schema `cbpf`, 74 tables + 3 views,
  `scripts/refresh_cbpf_full.py`, the job's last task `refresh_cbpf_full`): one table per
  public surface of `cbpfapi.unocha.org` — 27 vo3 and the 9 surviving vo1 OData
  entity sets, 28 public `GlobalGenericDataExtract` stored queries — plus 10 tables
  from the public Beneficiary Data Tool (deduplicated people: per fund, allocation — global and US scenario — and template, with and without admin locations; group cuts are views). Columns keep the API's names
  (snake_cased) and are typed from `$metadata` or by inference; each table is
  full-replaced daily and carries `fetched_at`; `cbpf.mirror_run` logs every attempt
  (rows, requests, seconds, key uniqueness; a failed one with `n_rows` NULL and the
  reason) — the hook for monthly snapshots later. **A table is never replaced by an
  incomplete answer:** if any of its calls fails after retries (the only allowed miss
  is the three `GT_*` BDT templates, which 404 every day), or it comes back with more
  than 25 % fewer rows than its last load, it keeps its stored rows and the task
  fails. A fund, year or template that returned rows at the last load
  and returns none fails the table the same way. If a drop is real, see
  [A table that keeps failing](#a-table-that-keeps-failing-refresh_cbpf_full). A column
  whose values stop fitting its type is widened (bigint → numeric, otherwise → text),
  never narrowed or rounded; a column blank in every row keeps its type. A column
  with no values today (blank in every row, or missing from the answer) that had
  values before is noted in `mirror_run`.
  The registry (`src/cbpf_registry.py`) is the single place that says what is
  mirrored, how it is fetched, and what joins to what; its tail lists what was
  probed and left out (secured stored queries, superseded versions, dead vo1 sets).

The **ERD** of the whole CBPF mirror, with live row counts and column lists, is
published at **https://ocha-dap.github.io/ds-cerf-supplement/mirror/**
(`site/mirror/index.html`, fed by `scripts/export_cbpf_erd.py` at the end of every
`refresh_cbpf_full` task, which parks `meta.json` on the dev blob for `deploy-site.yml`).

### Deriving what the AIT reporting pipeline reads

The mirror was scoped against the *OneGMS Public API Reference* written for
`ds-ait-reporting`. Every public endpoint that pipeline consumes has a home here, so
its exports can be rebuilt from the DB instead of the API. Rule: a `cbpf.*` **table** is a
verbatim API response; anything derivable is a **view** (`cbpf.v_*`), never a table.

| Reference endpoint | Where it is now |
| --- | --- |
| `PF_PROJ_SUMMARY_V4` / `PF_PROJ_DETAIL` / `PF_ORG_SUMMARY` / `PF_GLB_STATUS` / `PF_GLB_INDIC` | `cbpf.pf_proj_summary_v4`, `cbpf.pf_proj_detail`, `cbpf.pf_org_summary`, `cbpf.pf_glb_status` (all InstanceTypeIds, column `instance_type_id`), `cbpf.pf_glb_indic` (all years the API serves, not just the current one) |
| `indicator_reference.csv` / `cluster_reference.csv` (static copies of `GLB_INDIC_MST`, `CLUSTER_LIST`) | live: `cbpf.glb_indic_mst`, `cbpf.cluster_list`, `cbpf.comm_clst_mst` |
| `AllocationTypes`, `MstPooledFund`, `Poolfund`, `PipelineProjectSummary`, `AllocationFlowByOrgType`, `LastModified` | same names, snake_cased, in `cbpf` |
| vo1 `ProjectSummary` (`ShowFullProjectInfo=1`), `Cluster`, `NarrativeReportBeneficiary` | `cbpf.project_summary_v1`, `cbpf.cluster_v1`, `cbpf.narrative_report_beneficiary_v1` |
| BDT `/templates/` | `cbpf.bdt_template` (`group_names`, `allocation_type_ids` as JSON text) |
| BDT `/beneficiary/?group_name=<group>` (US tranche groups), ± `isByLocation` | **views** `cbpf.v_bdt_reach_by_group`, `cbpf.v_bdt_reach_by_group_location` — the group route only enumerates the group's templates (same rows and figures as `template_name=`, no group-total row; verified 2026-09-21), so the group cut is `bdt_reach_by_template[_location]` joined to `bdt_template.group_names`. Combined ≠ T1 + T2 still holds: they are different templates |
| BDT `/beneficiary/?year=&only_allocation=1&allocation_category=US\|ALL` | `cbpf.bdt_reach_by_allocation_us[_location]` (US scenario — matches the tranche templates) and `cbpf.bdt_reach_by_allocation[_location]` (global scenario) |
| BDT `/beneficiary/?template_name=`, `/beneficiaryByDisabilities/` | `cbpf.bdt_reach_by_template[_location]`, `cbpf.bdt_disability_by_template`, `cbpf.bdt_disability_by_fund`, view `cbpf.v_bdt_disability_by_group` |
| NSFT (US Award) filter | not a table: `where chf_project_code like '%NSFT%'` on any project table |
| `NARR_RPT_SUMMARY`, `MONITORING_SUMMARY`, `SUB_IP_OneGMS`, `REVISION_OneGMS`, `WORKPLAN_OneGMS`, `PF_ORG_DETAIL` | **not mirrored** — secured (`cbpfapib` credentials); the public sub-grant signal is `cbpf.allocation_flow_by_org_type` + the sub-IP cells in `cbpf.project_summary` / `aa.cbpf_project_subip` |
| History (snapshots, change detection) | not built yet — `cbpf.mirror_run` + `fetched_at` are the hooks |

## Local setup

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -e .          # ocha-stratus from the local sibling path
cp .env.example .env         # fill in env vars
python scripts/export_site_data.py     # build site/review/data.json
python -m http.server -d site 8000     # preview the page at localhost:8000
```

Env vars (see `.env.example`): `DSCI_AZ_DB_DEV_HOST` / `_UID` / `_PW` (read),
`DSCI_AZ_DB_DEV_UID_WRITE` / `_PW_WRITE` (to save annotations), and
`PGSSLMODE=require`. The DB connection uses `ocha_stratus.get_engine()` — standard
OCHA stratus setup applies.

## The static site

`site/index.html` is the landing page (cards per product; `site/assets/` holds the
HDX v2 stylesheet + particle hero copied from `ds-seas5-skill`). Every product page
starts with the team's back-to-home button and lives under its own path:
`site/review/`, `site/mirror/`. `site/review/index.html` is a dependency-free page
that fetches `site/review/data.json` and
renders two searchable, sortable tabs: **Storms** (allocations × matched
IBTrACS storm(s), matched/needs-storm filter) and **Droughts** (allocations ×
valid rainfall-deficit period + confidence + notes, dated/needs-period filter),
each with CSV download. `review/data.json` is generated by
`scripts/export_site_data.py` and **not committed** (rebuilt on every deploy).
Pages source must be set to **GitHub Actions**.

## The daily pipeline (Databricks)

One Databricks job, **CERF Supplement Daily** (`databricks.yml`, 13:00 UTC),
runs the whole chain as six tasks on one ephemeral job cluster. It replaced
four `workflow_run`-chained GitHub Actions workflows in 2026-09, when the
GitHub runners lost network access to the DB. The scripts are unchanged: each
task runs them through the thin wrapper `databricks/run_task.py` (sets `STAGE`,
copies `src/` + `scripts/` + `prompts/` onto local disk, resolves the extra
secrets, runs the scripts in order, stops at the first failure; `refresh_mirrors`
and `refresh_cbpf_full` pass `--keep-going`, so each script runs even if an earlier
one fails, and the task fails at the end). The tasks run
one at a time on purpose: the wrapper copies the code into one fixed local
dir, so two tasks running at once on the shared cluster would overwrite each
other's files.

```
refresh         refresh_mirror
  └─▶ match_storms    check_storm_sids --write → prepare_claude_input → run_claude → apply_claude_matches
        └─▶ match_droughts  prepare_drought_input → run_claude → apply_drought_matches
              └─▶ publish_site   export_site_data → publish_site_data review  (data.json → dev blob, dispatch deploy-site)
                    ├─▶ Deploy site (GitHub Actions, from the blob)
                    └─▶ refresh_mirrors (run_if ALL_DONE)  refresh_cbpf → refresh_cbpf_projects → refresh_contributions → refresh_projects
                          └─▶ refresh_cbpf_full (run_if ALL_DONE)  refresh_cbpf_full → export_cbpf_erd → publish_site_data mirror  (meta.json → dev blob, dispatch deploy-site)
```

### 1. `refresh`

`scripts/refresh_mirror.py` upserts the full CERF feed into `aa.cerf_allocation`
(see [the mirror](#the-aacerf_allocation-mirror) above) — the only mirror the
matchers wait for. Preview locally with `python scripts/refresh_mirror.py --dry-run`.
The CBPF, donor-contribution and CERF project mirrors run after the site, in
`refresh_mirrors` (`run_if: ALL_DONE`, so it runs even when a matcher failed);
the project feed goes last because it is the flakiest (it gets 5 attempts with
5-minute waits, `src/cerf_api.py`).

### 2. `match_storms`

- **deterministic** (`scripts/check_storm_sids.py --write`): finds every storm allocation with no SID yet, parses the storm name(s) from the title, and **backfills** the SID(s) when every named storm resolves to exactly one IBTrACS storm within ±1 year (handles multi-storm titles like "TC Batsirai & Emnati"). For anything it can't resolve it **opens a GitHub issue** (label `cerf-sid`, assigned `@t-downing`) with candidate storms and research links, **flags `not_tc`** allocations that will never be in IBTrACS, and **auto-closes** an issue once its allocation is resolved.
- **claude**: `prepare_claude_input.py` dumps the still-unresolved allocations (+ their candidate IBTrACS storms, + any human replies on open issues) → `scripts/run_claude.py prompts/match_storms.md` runs **Claude Code** headlessly on the cluster (tools limited to Read/Write/Edit/WebSearch/WebFetch, every `DSCI_*` variable stripped from its environment — **no** DB access) and it writes `claude_work/matches.json` → `apply_claude_matches.py` validates each match (SID exists in IBTrACS, season within ±1 year) and writes only **confidence ≥ 0.8** results to the DB; lower-confidence suggestions are posted as issue comments to review.

### 3. `match_droughts`

Runs after the storm matcher (matchers chain rather than fan out — both write
`aa.cerf_supplement` via a transactional full-replace, so they must not run
concurrently). No deterministic stage (a failed rainy season can't be parsed
out of a title): `prepare_drought_input.py` dumps every undated RR drought
allocation with its OneGMS narratives (+ any human replies on open
`cerf-drought` issues, authoritative) → **Claude Code** identifies the
**rainfall-deficit months** (e.g. the failed *deyr* Oct–Dec 2016 behind a
March-2017 allocation) with a confidence → `apply_drought_matches.py` validates
(months 1–12, end ≥ start, span ≤ 24 months, within 2 years of the allocation)
and writes only **confidence ≥ 0.8** periods (confidence + reasoning stored on
the row); the rest get a `cerf-drought` issue with Claude's suggestion for a
human to confirm.

Adding yet another matcher = a new task chained off `match_droughts` in
`databricks.yml` (serialize the `aa.cerf_supplement` writers), with
`publish_site` moved to depend on it.

### 4. `publish_site` → Deploy site (`deploy-site.yml`)

`export_site_data.py` rebuilds `site/review/data.json` from the DB and
`publish_site_data.py review` uploads it to the dev blob
(`projects/ds-cerf-supplement/site/data.json`) and dispatches the
`deploy-site.yml` workflow, which downloads it and the CBPF mirror's
`meta.json` (`scripts/fetch_site_data.py`) and deploys `site/` to GitHub Pages.
The last task, `refresh_cbpf_full`, republishes `meta.json`
(`projects/ds-cerf-supplement/site/mirror/meta.json`) the same way once the raw
mirror has loaded. The workflow also runs on push to
`site/**` and daily at 16:00 UTC as a backstop.

### Operating the job

```bash
databricks bundle validate -t prod -p DEFAULT
databricks bundle deploy   -t prod -p DEFAULT      # job config changed (schedule, libs, tasks)
databricks bundle run cerf_supplement_daily -t prod -p DEFAULT   # run the chain now
```

#### A table that keeps failing (`refresh_cbpf_full`)

A raw-mirror table is never replaced by an incomplete answer, so a failing table
still holds its last complete load; the mirror page flags it, and
`cbpf.mirror_run` has a row with `n_rows` NULL and the reason in `note`. Three
causes, by what the task log says:

- **`N of M calls failed`**: the API didn't answer some fund / year / template.
  Usually transient; the next day's run fixes it.
- **`ShrinkError: … rows against … at the last load`**, **`call(s) that returned rows
  at the last load return none now`** or **`rows < expected minimum`**: the answer is
  much smaller than the last good one, a fund (or year, or template) that had rows has
  none, or the answer is empty. If the API really
  changed (a fund closed, a template retired), load the smaller answer once:

  ```bash
  databricks jobs run-now -p DEFAULT --json '{"job_id": 326008260177607,
    "only": ["refresh_cbpf_full"], "job_parameters": {"cbpf_allow_shrink": "<table>[,<table>…]"}}'
  ```

  The next normal run compares with that load. A misspelt table name fails the
  task at once. One retired BDT template blocks all three template tables, so name
  all three. The three pipeline tables (projects in approval) have no limit on how
  much they shrink, since approval rounds make them swing, but an empty answer is
  refused like any other.
- **`views this mirror doesn't own read the table`**: a column has to change type and
  a view outside the registry reads it. Drop or adjust that view, then rerun.

Code changes need no redeploy — the job pulls `main` at run time (`source: GIT`).
A feature branch can be tested as a paused dev copy:
`databricks bundle deploy -t dev -p DEFAULT --var git_branch=my-branch`, then
`bundle run ... -t dev`, then `bundle destroy -t dev`.

### Required secrets

- **Databricks `dsci` scope** (DB/blob creds `DSCI_AZ_*` come from the Job Compute
  policy): `CERF_SUPPLEMENT_GH_TOKEN` — fine-grained GitHub PAT on this repo
  with *Issues: read/write* (cerf-sid / cerf-drought issues) and *Actions:
  read/write* (deploy dispatch); `CLAUDE_CODE_OAUTH_TOKEN` — generate with
  `claude setup-token`.
- **GitHub Actions**: only the org-level `DSCI_AZ_BLOB_DEV_SAS` (read the
  exported `data.json` and `meta.json`). No DB secrets are used on GitHub any more.

## Project structure

```
site/
  index.html            # landing page (cards per product)
  assets/               # HDX v2 stylesheet + hero, shared by every page
  review/index.html     # Storms / Droughts review page (vanilla JS, no build)
  review/data.json      # generated by export_site_data.py (git-ignored)
  mirror/index.html     # CBPF mirror ERD page
  mirror/meta.json      # generated by export_cbpf_erd.py (git-ignored)
src/
  cerf_api.py           # Fetch + parse OneGMS XML → DataFrame
  db.py                 # Load storms from storms.ibtracs_storms
  storage.py            # Read/write aa.cerf_supplement + aa.cerf_allocation_storm (dev DB)
  site_blob.py          # Where publish/fetch_site_data park the site files on the dev blob
  cbpf_registry.py      # Every table of the raw CBPF mirror (schema cbpf)
  cbpf_mirror.py        # Fetch, type and full-replace the cbpf tables
  cbpf_api.py           # CBPF OData client (entity sets + stored queries)
  bdt_api.py            # Beneficiary Data Tool client
databricks.yml          # The daily job (Databricks Asset Bundle)
databricks/
  run_task.py           # Job task wrapper: runs the scripts unchanged on the cluster
prompts/
  match_storms.md       # Instructions for the daily Claude storm matcher
  match_droughts.md     # Instructions for the daily Claude drought matcher
scripts/
  refresh_mirror.py       # Daily: upsert the OneGMS feed into aa.cerf_allocation
  export_site_data.py     # Build site/review/data.json (storm matches + drought periods)
  refresh_cbpf_full.py    # Daily: complete raw CBPF API mirror into schema cbpf
  export_cbpf_erd.py      # Daily: site/mirror/meta.json for the ERD page
  check_storm_sids.py     # Daily: backfill title-resolvable SIDs, manage issues
  prepare_claude_input.py # Daily: dump unresolved storm allocations + candidates
  apply_claude_matches.py # Daily: validate + apply Claude's high-confidence matches
  prepare_drought_input.py  # Daily: dump undated drought allocations + narratives
  apply_drought_matches.py  # Daily: validate + apply drought periods, manage issues
  raise_review_issues.py  # One-off: open review issues for low-confidence matches
  migrate_blob_to_db.py   # One-off: moved the supplement from blob → DB
  seed_from_existing.py   # One-off: rebuild SIDs from the tropicalcyclones CSV
  fill_guessed_sids.py    # One-off: high-confidence SID guesses from titles
  finalize_storms.py      # One-off: flag not_tc + summary-based matches
```
