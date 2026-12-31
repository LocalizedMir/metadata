#!/usr/bin/env python3
"""Metadata V2 aggregator for LocalizedMir/metadata.

Fetches legacy localization metadata (LGC, Most Korabli, Fonts, Mir Korabley),
computes SHA-256 digests and exact byte sizes, inspects Mir Korabley EE archives
against declared submodule patterns, stages immutable content-addressed artifacts
for Cloudflare R2 (`lm-artifacts` -> `r2.localizedmir.org`), and writes `dist/v2/`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import hashlib
import io
import json
import shutil
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

LEGACY_BASE = "https://localizedkorabli.org"
LEGACY_LGC_URL = f"{LEGACY_BASE}/metadata/lgc/l10n.json"
LEGACY_MOST_URL = f"{LEGACY_BASE}/metadata/most/l10n.json"
LEGACY_FONTS_URL = f"{LEGACY_BASE}/metadata/fonts/metadata.json"
LEGACY_FONTS_DL_TEMPLATE = "https://dl.localizedkorabli.org/fonts/{font_id}.7z"

MK_EE_SUBMODULES: list[dict[str, Any]] = [
    {"id": "ime", "group": "ime", "default": True, "patterns": ["ime_config.xml"]},
    {
        "id": "mod_compat",
        "group": "text_l10n",
        "default": True,
        "patterns": ["texts/ru/LC_MESSAGES/zzzz_lk_compat_*.mo"],
    },
    {
        "id": "game_title",
        "group": "text_l10n",
        "default": True,
        "patterns": ["texts/ru/LC_MESSAGES/zzz_lk_ee_zjsj.mo"],
    },
    {
        "id": "elite_academy",
        "group": "image_l10n",
        "default": True,
        "patterns": ["gui/crew_commander/elite_academy_onboarding/step_2.png"],
    },
    {
        "id": "game_loading",
        "group": "image_l10n",
        "default": True,
        "patterns": ["gui/game_loading/**"],
    },
    {
        "id": "unbound2_unasn",
        "group": "unbound2",
        "default": True,
        "patterns": ["gui/unbound2/mods/devs/lk/unasn/**"],
    },
    {
        "id": "unbound2_kts",
        "group": "unbound2",
        "default": True,
        "patterns": ["gui/unbound2/mods/devs/lk/kts/**"],
    },
]

ZERO_SHA256 = "0" * 64


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_url(base: str, path: str) -> str:
    if path.startswith(("http://", "https://")):
        return path
    return f"{base.rstrip('/')}/{path.lstrip('/')}"


def fetch_bytes(url: str, timeout: int = 45) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "LocalizedMir-Aggregator/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def match_ee_pattern(arcname: str, pattern: str) -> bool:
    norm = arcname.replace("\\", "/").lstrip("/").lower()
    pat = pattern.replace("\\", "/").lstrip("/").lower()
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        return norm.startswith(f"{prefix}/")
    return fnmatch.fnmatchcase(norm, pat)


def inspect_ee_zip(data: bytes) -> tuple[list[str], list[str]]:
    found: set[str] = set()
    unmatched: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/").lstrip("/")
            if not name:
                continue
            matched_id = None
            for sub in MK_EE_SUBMODULES:
                if any(match_ee_pattern(name, p) for p in sub["patterns"]):
                    matched_id = sub["id"]
                    break
            if matched_id:
                found.add(matched_id)
            else:
                unmatched.append(name)
    ordered = [sub["id"] for sub in MK_EE_SUBMODULES if sub["id"] in found]
    return ordered, unmatched


def stage_r2_artifact(
    r2_stage_dir: Path,
    r2_base_url: str,
    r2_plan: list[dict[str, Any]],
    seen_keys: set[str],
    r2_key: str,
    data: bytes,
    content_type: str,
) -> dict[str, Any]:
    sha = sha256_hex(data)
    size = len(data)
    local_path = r2_stage_dir / r2_key
    if r2_key not in seen_keys:
        seen_keys.add(r2_key)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(data)
        r2_plan.append(
            {
                "r2_key": r2_key,
                "local_path": str(local_path),
                "sha256": sha,
                "size": size,
                "content_type": content_type,
            }
        )
    return {
        "url": f"{r2_base_url.rstrip('/')}/{r2_key.lstrip('/')}",
        "sha256": sha,
        "size": size,
    }


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_mk_manifest(
    mk_index_path: Path,
    generated_at: str,
    skip_remote: bool,
    r2_stage_dir: Path,
    r2_base_url: str,
    r2_plan: list[dict[str, Any]],
    seen_keys: set[str],
) -> dict[str, Any]:
    raw = json.loads(mk_index_path.read_text(encoding="utf-8"))
    channels: dict[str, Any] = {"production": {"languages": {}}, "pts": {"languages": {}}}

    for lang in raw.get("languages", []):
        lang_id = lang["id"]
        native_name = lang["native_name"]
        default_font = lang.get("default_font")
        required_fonts = lang.get("required_fonts", [])
        routes_by_ch = lang.get("routes", {})

        for ch_name in ("production", "pts"):
            ch_routes = routes_by_ch.get(ch_name, {})
            if not ch_routes:
                continue

            version_major = ""
            version_sub = None
            mo_artifacts: dict[str, dict[str, Any]] = {}
            ee_artifacts: dict[str, dict[str, Any]] = {}
            available_submodules: list[str] = [s["id"] for s in MK_EE_SUBMODULES]

            if skip_remote:
                for rkey, entry in ch_routes.items():
                    mo_artifacts[rkey] = {
                        "url": entry["mo"],
                        "sha256": entry.get("mo_sha256") or ZERO_SHA256,
                        "size": 0,
                    }
                    ee_artifacts[rkey] = {
                        "url": entry["ee"],
                        "sha256": entry.get("ee_sha256") or ZERO_SHA256,
                        "size": 0,
                    }
            else:
                mo_mirrored = False
                ee_mirrored = False
                for rkey, entry in ch_routes.items():
                    if not version_major:
                        try:
                            vtext = fetch_bytes(entry["version"]).decode("utf-8", errors="ignore")
                            lines = [ln.strip() for ln in vtext.splitlines() if ln.strip()]
                            if len(lines) >= 2:
                                version_sub, version_major = lines[0], lines[1]
                        except urllib.error.URLError as exc:
                            print(f"[warn] MK {lang_id}/{ch_name}/{rkey} version.info: {exc}", file=sys.stderr)
                    try:
                        mo_bytes = fetch_bytes(entry["mo"])
                        sha = sha256_hex(mo_bytes)
                        mo_artifacts[rkey] = {"url": entry["mo"], "sha256": sha, "size": len(mo_bytes)}
                        if not mo_mirrored:
                            r2_key = f"l10n/mir_korabley/{ch_name}/{lang_id}/global-{sha[:12]}.mo"
                            mo_artifacts["cloudflare"] = stage_r2_artifact(
                                r2_stage_dir,
                                r2_base_url,
                                r2_plan,
                                seen_keys,
                                r2_key,
                                mo_bytes,
                                "application/octet-stream",
                            )
                            mo_mirrored = True
                    except urllib.error.URLError as exc:
                        print(f"[warn] MK {lang_id}/{ch_name}/{rkey} global.mo: {exc}", file=sys.stderr)
                    try:
                        ee_bytes = fetch_bytes(entry["ee"])
                        sha = sha256_hex(ee_bytes)
                        ee_artifacts[rkey] = {"url": entry["ee"], "sha256": sha, "size": len(ee_bytes)}
                        if not ee_mirrored:
                            r2_key = f"l10n/mir_korabley/{ch_name}/{lang_id}/ee-{sha[:12]}.zip"
                            ee_artifacts["cloudflare"] = stage_r2_artifact(
                                r2_stage_dir,
                                r2_base_url,
                                r2_plan,
                                seen_keys,
                                r2_key,
                                ee_bytes,
                                "application/zip",
                            )
                            found, unmatched = inspect_ee_zip(ee_bytes)
                            available_submodules = found
                            if unmatched:
                                print(
                                    f"[warn] MK {lang_id}/{ch_name}/{rkey} unclassified EE entries: {unmatched[:10]}",
                                    file=sys.stderr,
                                )
                            ee_mirrored = True
                    except (urllib.error.URLError, zipfile.BadZipFile) as exc:
                        print(f"[warn] MK {lang_id}/{ch_name}/{rkey} ee.zip: {exc}", file=sys.stderr)

            components: list[dict[str, Any]] = [
                {
                    "id": "core",
                    "kind": "core_l10n",
                    "required": True,
                    "version": version_major,
                    "sub_version": version_sub,
                    "compat": {"mode": "major_minor", "supported_version": version_major or None},
                    "format": "gettext_mo",
                    "install_strategy": "mk_mkmod_pack",
                    "artifacts": mo_artifacts,
                },
                {
                    "id": "ee",
                    "kind": "enhancement",
                    "required": False,
                    "version": version_major,
                    "sub_version": version_sub,
                    "compat": {"mode": "major_minor", "supported_version": version_major or None},
                    "format": "archive_zip",
                    "install_strategy": "mk_mkmod_pack",
                    "unmatched_policy": "include_when_enabled",
                    "submodules": MK_EE_SUBMODULES,
                    "available_submodules": available_submodules,
                    "artifacts": ee_artifacts,
                },
            ]
            channels[ch_name]["languages"][lang_id] = {
                "native_name": native_name,
                "default_font": default_font,
                "required_fonts": required_fonts,
                "components": components,
            }

    return {
        "schema_version": 2,
        "product": "mir_korabley",
        "generated_at": generated_at,
        "channels": channels,
    }


def build_lgc_manifest(
    generated_at: str,
    skip_remote: bool,
    r2_stage_dir: Path,
    r2_base_url: str,
    r2_plan: list[dict[str, Any]],
    seen_keys: set[str],
) -> dict[str, Any]:
    languages: dict[str, Any] = {}
    if not skip_remote:
        try:
            meta = json.loads(fetch_bytes(LEGACY_LGC_URL).decode("utf-8"))
            url = resolve_url(LEGACY_BASE, meta["path"])
            blob = fetch_bytes(url)
            sha = sha256_hex(blob)
            expected = (meta.get("sha256") or "").lower()
            if len(expected) == 64 and sha != expected:
                print(f"[warn] LGC sha256 mismatch: expected {expected}, got {sha}", file=sys.stderr)
            r2_key = f"l10n/lgc/lgc-{meta['version']}-{sha[:12]}.7z"
            r2_art = stage_r2_artifact(
                r2_stage_dir,
                r2_base_url,
                r2_plan,
                seen_keys,
                r2_key,
                blob,
                "application/x-7z-compressed",
            )
            for lang in meta.get("supported_languages", []):
                languages[lang["id"]] = {
                    "native_name": lang.get("name", lang["id"]),
                    "components": [
                        {
                            "id": "app",
                            "kind": "core_l10n",
                            "required": True,
                            "version": meta["version"],
                            "compat": {
                                "mode": "exact",
                                "supported_version": meta["supported_lgc_version"],
                            },
                            "format": "archive_7z",
                            "install_strategy": "body_replace_backup",
                            "artifacts": {
                                "cloudflare": r2_art,
                                "legacy": {"url": url, "sha256": sha, "size": len(blob)},
                            },
                        }
                    ],
                }
        except urllib.error.URLError as exc:
            print(f"[warn] LGC metadata fetch failed: {exc}", file=sys.stderr)

    return {
        "schema_version": 2,
        "product": "lgc",
        "generated_at": generated_at,
        "channels": {"production": {"languages": languages}},
    }


def build_most_manifest(
    generated_at: str,
    skip_remote: bool,
    r2_stage_dir: Path,
    r2_base_url: str,
    r2_plan: list[dict[str, Any]],
    seen_keys: set[str],
) -> dict[str, Any]:
    languages: dict[str, Any] = {}
    if not skip_remote:
        try:
            items = json.loads(fetch_bytes(LEGACY_MOST_URL).decode("utf-8"))
            for item in items:
                lang_id = item["id"]
                app_pkg = item["l10n_app"]
                mods_pkg = item["l10n_mods"]
                app_url = resolve_url(LEGACY_BASE, app_pkg["path"])
                mods_url = resolve_url(LEGACY_BASE, mods_pkg["path"])

                app_blob = fetch_bytes(app_url)
                app_sha = sha256_hex(app_blob)
                app_r2 = stage_r2_artifact(
                    r2_stage_dir,
                    r2_base_url,
                    r2_plan,
                    seen_keys,
                    f"l10n/most_korabli/{lang_id}/app-{app_pkg['version']}-{app_sha[:12]}.7z",
                    app_blob,
                    "application/x-7z-compressed",
                )

                mods_blob = fetch_bytes(mods_url)
                mods_sha = sha256_hex(mods_blob)
                mods_r2 = stage_r2_artifact(
                    r2_stage_dir,
                    r2_base_url,
                    r2_plan,
                    seen_keys,
                    f"l10n/most_korabli/{lang_id}/mods-{mods_pkg['version']}-{mods_sha[:12]}.7z",
                    mods_blob,
                    "application/x-7z-compressed",
                )

                languages[lang_id] = {
                    "native_name": item.get("name", lang_id),
                    "components": [
                        {
                            "id": "app",
                            "kind": "core_l10n",
                            "required": True,
                            "version": app_pkg["version"],
                            "compat": {
                                "mode": "exact",
                                "supported_version": app_pkg.get("supported_most_version"),
                            },
                            "format": "archive_7z",
                            "install_strategy": "body_replace_backup",
                            "artifacts": {
                                "cloudflare": app_r2,
                                "legacy": {"url": app_url, "sha256": app_sha, "size": len(app_blob)},
                            },
                        },
                        {
                            "id": "mods",
                            "kind": "mods_l10n",
                            "required": True,
                            "version": mods_pkg["version"],
                            "compat": {
                                "mode": "exact",
                                "supported_version": mods_pkg.get("supported_most_version"),
                            },
                            "format": "archive_7z",
                            "install_strategy": "body_replace_backup",
                            "artifacts": {
                                "cloudflare": mods_r2,
                                "legacy": {"url": mods_url, "sha256": mods_sha, "size": len(mods_blob)},
                            },
                        },
                    ],
                }
        except urllib.error.URLError as exc:
            print(f"[warn] MOST metadata fetch failed: {exc}", file=sys.stderr)

    return {
        "schema_version": 2,
        "product": "most_korabli",
        "generated_at": generated_at,
        "channels": {"production": {"languages": languages}},
    }


def build_fonts_manifest(
    generated_at: str,
    skip_remote: bool,
    r2_stage_dir: Path,
    r2_base_url: str,
    r2_plan: list[dict[str, Any]],
    seen_keys: set[str],
) -> dict[str, Any]:
    fonts: dict[str, Any] = {}
    if not skip_remote:
        try:
            meta = json.loads(fetch_bytes(LEGACY_FONTS_URL).decode("utf-8"))
            for fid, entry in meta.get("fonts", {}).items():
                url = LEGACY_FONTS_DL_TEMPLATE.format(font_id=fid)
                blob = fetch_bytes(url)
                sha = sha256_hex(blob)
                r2_art = stage_r2_artifact(
                    r2_stage_dir,
                    r2_base_url,
                    r2_plan,
                    seen_keys,
                    f"fonts/{fid}-{sha[:12]}.7z",
                    blob,
                    "application/x-7z-compressed",
                )
                fonts[fid] = {
                    "version": entry.get("version", ""),
                    "compatible_products": ["mir_korabley"],
                    "format": "archive_7z",
                    "artifacts": {
                        "cloudflare": r2_art,
                        "legacy": {"url": url, "sha256": sha, "size": len(blob)},
                    },
                }
        except urllib.error.URLError as exc:
            print(f"[warn] fonts metadata fetch failed: {exc}", file=sys.stderr)
    return {"schema_version": 2, "generated_at": generated_at, "fonts": fonts}


def build_app_blaze_manifest(sources_dir: Path, generated_at: str) -> dict[str, Any]:
    src = sources_dir / "app_blaze.json"
    channels: dict[str, Any] = {}
    if src.is_file():
        channels = json.loads(src.read_text(encoding="utf-8")).get("channels", {})
    return {"schema_version": 2, "generated_at": generated_at, "channels": channels}


def build_empty_product(product: str, generated_at: str) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "product": product,
        "generated_at": generated_at,
        "channels": {},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Aggregate legacy metadata into LM Blaze V2 format.")
    parser.add_argument("--out", default=Path("dist"), type=Path, help="Output dir (writes v2/ inside).")
    parser.add_argument("--sources", default=Path("sources"), type=Path, help="Source config dir.")
    parser.add_argument("--r2-base-url", default="https://r2.localizedmir.org", help="Public R2 base URL.")
    parser.add_argument("--r2-stage", default=Path("r2_stage"), type=Path, help="Staging dir for R2 uploads.")
    parser.add_argument("--skip-remote", action="store_true", help="Offline dry run without HTTP fetches.")
    args = parser.parse_args()

    generated_at = utc_now_iso()
    v2_root = args.out / "v2"
    r2_plan: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    if args.r2_stage.exists():
        shutil.rmtree(args.r2_stage)
    args.r2_stage.mkdir(parents=True, exist_ok=True)

    write_json(
        v2_root / "catalog.json",
        {
            "schema_version": 2,
            "generated_at": generated_at,
            "min_client_version": "0.1.0",
            "mirrors": [
                {"id": "cloudflare", "region": "global", "base_url": "https://meta.localizedmir.org/v2"},
            ],
            "shared_fonts": "shared/fonts.json",
            "app_manifest": "app/blaze.json",
            "products": {
                "lgc": "products/lgc.json",
                "most_korabli": "products/most_korabli.json",
                "most_tanki": "products/most_tanki.json",
                "mir_korabley": "products/mir_korabley.json",
                "mir_tankov": "products/mir_tankov.json",
                "tanks_blitz": "products/tanks_blitz.json",
            },
        },
    )
    write_json(
        v2_root / "products" / "lgc.json",
        build_lgc_manifest(generated_at, args.skip_remote, args.r2_stage, args.r2_base_url, r2_plan, seen_keys),
    )
    write_json(
        v2_root / "products" / "most_korabli.json",
        build_most_manifest(generated_at, args.skip_remote, args.r2_stage, args.r2_base_url, r2_plan, seen_keys),
    )
    write_json(v2_root / "products" / "most_tanki.json", build_empty_product("most_tanki", generated_at))
    write_json(
        v2_root / "products" / "mir_korabley.json",
        build_mk_manifest(
            args.sources / "mir_korabley.json",
            generated_at,
            args.skip_remote,
            args.r2_stage,
            args.r2_base_url,
            r2_plan,
            seen_keys,
        ),
    )
    write_json(v2_root / "products" / "mir_tankov.json", build_empty_product("mir_tankov", generated_at))
    write_json(v2_root / "products" / "tanks_blitz.json", build_empty_product("tanks_blitz", generated_at))
    write_json(
        v2_root / "shared" / "fonts.json",
        build_fonts_manifest(generated_at, args.skip_remote, args.r2_stage, args.r2_base_url, r2_plan, seen_keys),
    )
    write_json(v2_root / "app" / "blaze.json", build_app_blaze_manifest(args.sources, generated_at))

    headers_src = Path("public/_headers")
    if headers_src.is_file():
        args.out.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(headers_src, args.out / "_headers")

    write_json(args.r2_stage / "r2_plan.json", {"generated_at": generated_at, "objects": r2_plan})
    print(f"Generated Metadata V2 tree at {v2_root} ({len(r2_plan)} R2 object(s) staged)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
