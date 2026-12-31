# LocalizedMir Metadata V2

Source repository and CI pipeline generating the unified `https://localizedmir.org/v2/` metadata tree and mirroring content-addressed binary artifacts to Cloudflare R2 (`lm-artifacts` → `https://r2.localizedmir.org/`).

## Infrastructure Checklist

- **Cloudflare Pages** project: `localizedmir-metadata`
  - Custom domain: `localizedmir.org`
- **Cloudflare R2** bucket: `lm-artifacts`
  - Custom domain: `r2.localizedmir.org`
- **GitHub Actions Secrets** (in `LocalizedMir/metadata` → Settings → Secrets and variables → Actions):
  - `CLOUDFLARE_ACCOUNT_ID`
  - `CLOUDFLARE_API_TOKEN` (Pages Edit permission)
  - `R2_ACCESS_KEY_ID` (R2 Object Read & Write on `lm-artifacts`)
  - `R2_SECRET_ACCESS_KEY`

## Branches

- `main`: human-maintained `sources/`, `schemas/`, `scripts/`, `public/_headers`, and workflows.
- `published`: machine-published `v2/` snapshot updated **only when semantic JSON content changes** (ready for Gitee / GitLab mirroring).

## Local Dry Run

```powershell
python scripts/aggregate.py --skip-remote --out dist --sources sources --r2-base-url https://r2.localizedmir.org --r2-stage r2_stage
```
