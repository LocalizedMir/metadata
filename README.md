# LocalizedMir Metadata V2

Source repository and CI pipeline generating the unified `https://meta.localizedmir.org/v2/` metadata tree and mirroring content-addressed binary artifacts to Cloudflare R2 (`lm-artifacts` → `https://r2.localizedmir.org/`).

## Infrastructure Checklist

- **Cloudflare Pages** project: `localizedmir-metadata`
  - Custom domain: `meta.localizedmir.org`
  - Production branch: **`published`** (no build command, output directory `/`)
- **Cloudflare R2** bucket: `lm-artifacts`
  - Custom domain: `r2.localizedmir.org`
- **GitHub Actions Secrets** (in `LocalizedMir` Organization or repo Secrets):
  - `CLOUDFLARE_ACCOUNT_ID`
  - `R2_ACCESS_KEY_ID` (R2 Object Read & Write on `lm-artifacts`)
  - `R2_SECRET_ACCESS_KEY`
  - *(No `CLOUDFLARE_API_TOKEN` needed when Cloudflare Pages deploys directly from `published`.)*

## Branches

- `main`: human-maintained `sources/`, `schemas/`, `scripts/`, `public/_headers`, and workflows.
- `published`: machine-published `v2/` snapshot and `_headers`, updated **only when semantic JSON content changes** (auto-deployed by Cloudflare Pages and ready for Gitee / GitLab mirroring).

## Local Dry Run

```powershell
# Full offline dry run
python scripts/aggregate.py --skip-remote --out dist --sources sources --r2-base-url https://r2.localizedmir.org --r2-stage r2_stage

# Incremental run (reuses untouched manifests from an existing v2/ tree)
python scripts/aggregate.py --skip-remote --base-v2 dist/v2 --only mir_korabley --mk-lang zh_CN --mk-channel production --out dist_inc --sources sources --r2-base-url https://r2.localizedmir.org --r2-stage r2_stage
```

## Upstream Event-Driven Sync

Upstream repositories can trigger incremental refreshes via GitHub `repository_dispatch` with `event_type: "upstream-l10n-updated"` and optional `client_payload` fields (`product` / `products`, `language`, `channel`, `source`, `reason`). See the local `.development/upstream-hook-integration.md` handoff note and `.development/templates/notify-localizedmir-metadata.yml` template for setup details.
