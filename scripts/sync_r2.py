#!/usr/bin/env python3
"""Idempotent S3-compatible uploader syncing content-addressed artifacts to Cloudflare R2."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Upload staged immutable artifacts to Cloudflare R2.")
    parser.add_argument("--plan", required=True, type=Path, help="Path to r2_stage/r2_plan.json.")
    parser.add_argument("--bucket", default="lm-artifacts", help="Target R2 bucket name.")
    args = parser.parse_args()

    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    if not (account_id and access_key and secret_key):
        print("[skip] R2 credentials not configured; skipping artifact upload.")
        return 0

    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    objects = plan.get("objects", [])
    if not objects:
        print("[skip] No R2 artifacts staged.")
        return 0

    import boto3
    from botocore.exceptions import ClientError

    s3 = boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )

    uploaded = 0
    skipped = 0
    for item in objects:
        key = item["r2_key"]
        local_path = Path(item["local_path"])
        sha256 = item["sha256"]
        content_type = item.get("content_type", "application/octet-stream")

        try:
            s3.head_object(Bucket=args.bucket, Key=key)
            skipped += 1
            continue
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code not in ("404", "NoSuchKey", "NotFound"):
                raise

        s3.upload_file(
            str(local_path),
            args.bucket,
            key,
            ExtraArgs={
                "ContentType": content_type,
                "CacheControl": "public, max-age=31536000, immutable",
                "Metadata": {"sha256": sha256},
            },
        )
        uploaded += 1
        print(f"[upload] s3://{args.bucket}/{key} ({item['size']} bytes)")

    print(f"R2 sync complete: {uploaded} uploaded, {skipped} already present.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
