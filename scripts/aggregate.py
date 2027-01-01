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
from typing import Any, Callable

VALID_TARGETS: frozenset[str] = frozenset(
    {
        "lgc",
        "most_korabli",
        "most_tanki",
        "mir_korabley",
        "mir_tankov",
        "tanks_blitz",
        "fonts",
        "app",
    }
)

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


def parse_targets(raw_values: list[str] | None) -> set[str] | None:
    """Parse repeatable/comma-separated `--only` flags.

    Returns `None` when a full rebuild should run (empty, `all`, or unknown target).
    """
    if not raw_values:
        return None
    tokens: list[str] = []
    for raw in raw_values:
        for item in raw.split(","):
            name = item.strip().lower()
            if name:
                tokens.append(name)
    if not tokens or "all" in tokens:
        return None
    unknown = sorted(set(tokens) - VALID_TARGETS)
    if unknown:
        print(
            f"[warn] Unknown --only target(s) {unknown}; falling back to full rebuild.",
            file=sys.stderr,
        )
        return None
    return set(tokens)


def copy_or_build(
    target_name: str,
    rel_path: str,
    selected_targets: set[str] | None,
    base_v2: Path | None,
    out_v2: Path,
    builder: Callable[[], dict[str, Any]],
) -> str:
    """Reuse an existing manifest from `base_v2` when untouched, otherwise rebuild it."""
    dst = out_v2 / rel_path
    if selected_targets is not None and target_name not in selected_targets and base_v2 is not None:
        src = base_v2 / rel_path
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            print(f"[reuse] {rel_path}")
            return "reused"
        print(
            f"[warn] Missing baseline manifest {rel_path} in {base_v2}; rebuilding {target_name}.",
            file=sys.stderr,
        )
    write_json(dst, builder())
    return "built"


def build_mk_manifest(
    mk_index_path: Path,
    generated_at: str,
    skip_remote: bool,
    r2_stage_dir: Path,
    r2_base_url: str,
    r2_plan: list[dict[str, Any]],
    seen_keys: set[str],
    base_manifest_path: Path | None = None,
    only_lang: str | None = None,
    only_channel: str | None = None,
) -> dict[str, Any]:
    raw = json.loads(mk_index_path.read_text(encoding="utf-8"))
    languages_cfg = raw.get("languages", [])
    channels: dict[str, Any] = {"production": {"languages": {}}, "pts": {"languages": {}}}

    eff_lang = (only_lang or "").strip() or None
    eff_channel = (only_channel or "").strip().lower() or None

    if eff_lang is not None or eff_channel is not None:
        if base_manifest_path is not None and base_manifest_path.is_file():
            try:
                base_data = json.loads(base_manifest_path.read_text(encoding="utf-8"))
                base_channels = base_data.get("channels", {})
                if isinstance(base_channels, dict):
                    for ch_name in ("production", "pts"):
                        ch_obj = base_channels.get(ch_name)
                        if isinstance(ch_obj, dict) and isinstance(ch_obj.get("languages"), dict):
                            channels[ch_name] = {"languages": dict(ch_obj["languages"])}
            except (OSError, json.JSONDecodeError) as exc:
                print(
                    f"[warn] Failed to read base MK manifest {base_manifest_path}: {exc}; rebuilding all MK entries.",
                    file=sys.stderr,
                )
                eff_lang = None
                eff_channel = None
        else:
            print(
                "[warn] MK partial filter set without an existing base manifest; rebuilding all MK entries.",
                file=sys.stderr,
            )
            eff_lang = None
            eff_channel = None

    if eff_lang is not None:
        known_langs = {lang["id"] for lang in languages_cfg}
        if eff_lang not in known_langs:
            print(
                f"[warn] Unknown --mk-lang '{eff_lang}'; rebuilding all MK languages.",
                file=sys.stderr,
            )
            eff_lang = None

    for lang in languages_cfg:
        lang_id = lang["id"]
        if eff_lang is not None and lang_id != eff_lang:
            continue
        native_name = lang["native_name"]
        default_font = lang.get("default_font")
        required_fonts = lang.get("required_fonts", [])
        routes_by_ch = lang.get("routes", {})

        for ch_name in ("production", "pts"):
            if eff_channel is not None and ch_name != eff_channel:
                continue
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


def build_tanks_blitz_manifest(
    sources_path: Path,
    generated_at: str,
    skip_remote: bool,
    r2_stage_dir: Path,
    r2_base_url: str,
    r2_plan: list[dict[str, Any]],
    seen_keys: set[str],
) -> dict[str, Any]:
    languages: dict[str, Any] = {}
    if not sources_path.is_file():
        return build_empty_product("tanks_blitz", generated_at)

    src = json.loads(sources_path.read_text(encoding="utf-8"))
    if not skip_remote:
        def fetch_first_json(url_map: dict[str, str]) -> dict[str, Any] | None:
            for route, url in url_map.items():
                try:
                    return json.loads(fetch_bytes(url).decode("utf-8"))
                except (urllib.error.URLError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    print(f"[warn] tanks_blitz metadata fetch failed ({route}): {exc}", file=sys.stderr)
            return None

        def build_component_artifacts(
            archive_urls: dict[str, str],
            r2_key_template: str,
        ) -> dict[str, dict[str, Any]]:
            artifacts: dict[str, dict[str, Any]] = {}
            r2_staged = False
            for route, url in archive_urls.items():
                try:
                    blob = fetch_bytes(url)
                except urllib.error.URLError as exc:
                    print(f"[warn] tanks_blitz archive fetch failed ({route}): {exc}", file=sys.stderr)
                    continue
                sha = sha256_hex(blob)
                artifacts[route] = {"url": url, "sha256": sha, "size": len(blob)}
                if not r2_staged:
                    r2_key = r2_key_template.format(sha12=sha[:12])
                    artifacts["cloudflare"] = stage_r2_artifact(
                        r2_stage_dir,
                        r2_base_url,
                        r2_plan,
                        seen_keys,
                        r2_key,
                        blob,
                        "application/x-7z-compressed",
                    )
                    r2_staged = True
            return artifacts

        def make_compat(supported: str | None) -> dict[str, Any]:
            sup = (supported or "").strip()
            if not sup or sup == "*":
                return {"mode": "any", "supported_version": "*" if sup == "*" else None}
            return {"mode": "major_minor", "supported_version": sup}

        for entry in src.get("languages", []):
            lang_id = entry["id"]
            required_fonts = set(entry.get("required_fonts", []))
            components: list[dict[str, Any]] = []

            l10n_cfg = entry.get("l10n", {})
            l10n_meta = fetch_first_json(l10n_cfg.get("metadata_urls", {}))
            if l10n_meta is not None:
                l10n_ver = str(l10n_meta.get("version", ""))
                l10n_sup = l10n_meta.get("supported_game_version")
                l10n_artifacts = build_component_artifacts(
                    l10n_cfg.get("archive_urls", {}),
                    f"l10n/tanks_blitz/{lang_id}/core-{l10n_ver}-{{sha12}}.7z",
                )
                if l10n_artifacts:
                    components.append(
                        {
                            "id": "core",
                            "kind": "core_l10n",
                            "required": True,
                            "version": l10n_ver,
                            "compat": make_compat(l10n_sup),
                            "format": "dvpl_pack",
                            "install_strategy": "tb_dvpl_overlay",
                            "artifacts": l10n_artifacts,
                        }
                    )

            for font_cfg in entry.get("fonts", []):
                font_id = font_cfg["id"]
                font_meta = fetch_first_json(font_cfg.get("metadata_urls", {}))
                if font_meta is None:
                    continue
                font_ver = str(font_meta.get("version", ""))
                font_sup = font_meta.get("supported_game_version")
                font_artifacts = build_component_artifacts(
                    font_cfg.get("archive_urls", {}),
                    f"l10n/tanks_blitz/fonts/{font_id}-{font_ver}-{{sha12}}.7z",
                )
                if font_artifacts:
                    components.append(
                        {
                            "id": font_id,
                            "kind": "font_ref",
                            "required": font_id in required_fonts,
                            "version": font_ver,
                            "compat": make_compat(font_sup),
                            "format": "dvpl_pack",
                            "install_strategy": "tb_dvpl_overlay",
                            "artifacts": font_artifacts,
                        }
                    )

            if components:
                languages[lang_id] = {
                    "native_name": entry.get("native_name", lang_id),
                    "default_font": entry.get("default_font"),
                    "required_fonts": list(entry.get("required_fonts", [])),
                    "components": components,
                }

    return {
        "schema_version": 2,
        "product": "tanks_blitz",
        "generated_at": generated_at,
        "channels": {"production": {"languages": languages}} if languages else {},
    }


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
    parser.add_argument(
        "--only",
        action="append",
        default=None,
        help="Target(s) to refresh (repeatable or comma-separated: lgc, most_korabli, most_tanki, mir_korabley, mir_tankov, tanks_blitz, fonts, app, or all).",
    )
    parser.add_argument(
        "--base-v2",
        default=None,
        type=Path,
        help="Existing published v2/ directory used to preserve untouched manifests during incremental --only runs.",
    )
    parser.add_argument(
        "--mk-lang",
        default=None,
        help="Optional Mir Korabley language filter (e.g. zh_CN) when refreshing mir_korabley.",
    )
    parser.add_argument(
        "--mk-channel",
        choices=("production", "pts"),
        default=None,
        help="Optional Mir Korabley channel filter (production or pts) when refreshing mir_korabley.",
    )
    args = parser.parse_args()

    selected_targets = parse_targets(args.only)
    base_v2: Path | None = args.base_v2 if (args.base_v2 is not None and args.base_v2.is_dir()) else None
    if selected_targets is not None and base_v2 is None:
        print(
            "[warn] --only specified without an existing --base-v2 directory; falling back to full rebuild.",
            file=sys.stderr,
        )
        selected_targets = None

    mk_lang = args.mk_lang if (selected_targets is None or "mir_korabley" in selected_targets) else None
    mk_channel = args.mk_channel if (selected_targets is None or "mir_korabley" in selected_targets) else None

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

    built_targets: list[str] = []
    reused_targets: list[str] = []

    def run_target(name: str, rel_path: str, builder: Callable[[], dict[str, Any]]) -> None:
        status = copy_or_build(name, rel_path, selected_targets, base_v2, v2_root, builder)
        if status == "built":
            built_targets.append(name)
        else:
            reused_targets.append(name)

    run_target(
        "lgc",
        "products/lgc.json",
        lambda: build_lgc_manifest(
            generated_at, args.skip_remote, args.r2_stage, args.r2_base_url, r2_plan, seen_keys
        ),
    )
    run_target(
        "most_korabli",
        "products/most_korabli.json",
        lambda: build_most_manifest(
            generated_at, args.skip_remote, args.r2_stage, args.r2_base_url, r2_plan, seen_keys
        ),
    )
    run_target(
        "most_tanki",
        "products/most_tanki.json",
        lambda: build_empty_product("most_tanki", generated_at),
    )
    run_target(
        "mir_korabley",
        "products/mir_korabley.json",
        lambda: build_mk_manifest(
            args.sources / "mir_korabley.json",
            generated_at,
            args.skip_remote,
            args.r2_stage,
            args.r2_base_url,
            r2_plan,
            seen_keys,
            base_manifest_path=(base_v2 / "products" / "mir_korabley.json") if base_v2 is not None else None,
            only_lang=mk_lang,
            only_channel=mk_channel,
        ),
    )
    run_target(
        "mir_tankov",
        "products/mir_tankov.json",
        lambda: build_empty_product("mir_tankov", generated_at),
    )
    run_target(
        "tanks_blitz",
        "products/tanks_blitz.json",
        lambda: build_tanks_blitz_manifest(
            args.sources / "tanks_blitz.json",
            generated_at,
            args.skip_remote,
            args.r2_stage,
            args.r2_base_url,
            r2_plan,
            seen_keys,
        ),
    )
    run_target(
        "fonts",
        "shared/fonts.json",
        lambda: build_fonts_manifest(
            generated_at, args.skip_remote, args.r2_stage, args.r2_base_url, r2_plan, seen_keys
        ),
    )
    run_target(
        "app",
        "app/blaze.json",
        lambda: build_app_blaze_manifest(args.sources, generated_at),
    )

    headers_src = Path("public/_headers")
    if headers_src.is_file():
        args.out.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(headers_src, args.out / "_headers")

    write_json(args.r2_stage / "r2_plan.json", {"generated_at": generated_at, "objects": r2_plan})
    mode = "incremental" if selected_targets is not None else "full"
    filter_note = ""
    if mk_lang or mk_channel:
        filter_note = f" (mk filter: lang={mk_lang or '*'}, channel={mk_channel or '*'})"
    print(
        f"Generated Metadata V2 tree at {v2_root} [{mode}] "
        f"built={built_targets} reused={reused_targets}{filter_note} "
        f"({len(r2_plan)} R2 object(s) staged)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
