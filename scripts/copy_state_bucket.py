"""Migrate Sir's entire Railway state bucket to private R2 with writers paused.

No arguments inventories both buckets without writing. --apply copies only
missing keys. --verify-only checks a completed copy without performing a probe.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
from hashlib import md5, sha256
import json
import os
import re
from typing import Any
from uuid import uuid4


class TransferError(RuntimeError):
    """Only non-sensitive diagnostics may cross the command boundary."""


def _env(*names: str, default: str | None = None) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            if "${" in value:
                raise TransferError(f"Unresolved variable: {name}")
            return value
    if default is not None:
        return default
    raise TransferError(f"Missing variable: {names[0]}")


@dataclass
class _Bucket:
    client: Any
    name: str

    def read(self, key):
        response = self.client.get_object(Bucket=self.name, Key=key)
        with closing(response["Body"]) as body:
            data = body.read()
        if len(data) != response["ContentLength"]:
            raise TransferError("Incomplete object read")
        return data, response

    def inventory(self, *, match_etag=False):
        result = {}
        pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=self.name)
        for page in pages:
            for entry in page.get("Contents", []):
                key = entry["Key"]
                data, _ = self.read(key)
                if key in result or len(data) != entry["Size"]:
                    raise TransferError("Bucket changed during inventory")
                # Plain single-part S3 ETags use MD5. Only use it for this compatibility check.
                digest = md5(data, usedforsecurity=False) if match_etag else sha256(data)
                result[key] = (len(data), digest.hexdigest())
        return result

    def create(self, key, data, **headers):
        self.client.put_object(Bucket=self.name, Key=key, Body=data,
                               ContentLength=len(data), IfNoneMatch="*", **headers)

    def probe(self):
        key = "state/_migration_probe_" + uuid4().hex
        data = uuid4().bytes
        self.create(key, data)
        if self.read(key)[0] != data:
            raise TransferError("Probe mismatch, refused to delete an unverified object")
        self.client.delete_object(Bucket=self.name, Key=key)
        page = self.client.list_objects_v2(Bucket=self.name, Prefix=key)
        if page.get("Contents") or page.get("KeyCount", 0):
            raise TransferError("R2 probe removal could not be verified")


def _buckets(*, source_only=False):
    source = _env("STATE_BUCKET", "AWS_S3_BUCKET_NAME", "AWS_BUCKET")
    target = "sir-5rm8-memory" if source_only else _env("R2_STATE_BUCKET")
    endpoint = _env("SOURCE_ENDPOINT", "STORAGE_ENDPOINT", "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL", "S3_ENDPOINT").rstrip("/")
    r2 = "" if source_only else _env("R2_ENDPOINT").rstrip("/")
    if endpoint not in {"https://storage.railway.app", "https://t3.storageapi.dev"} or (not source_only and not re.fullmatch(
        r"https://[a-f0-9]{32}(?:\.eu|\.fedramp)?\.r2\.cloudflarestorage\.com", r2
    )):
        raise TransferError("Expected separate Railway and Cloudflare R2 endpoints")
    if source == target or target != "sir-5rm8-memory" or not re.fullmatch(r"[a-z0-9._-]+", source):
        raise TransferError("Expected separate Sir state buckets")

    import boto3
    from botocore.config import Config

    def client(url, key, secret, *, region="auto", style="path"):
        return boto3.client(
            "s3", endpoint_url=url, region_name=region,
            aws_access_key_id=key, aws_secret_access_key=secret,
            config=Config(signature_version="s3v4", s3={"addressing_style": style},
                          request_checksum_calculation="when_required"),
        )

    if _env("SOURCE_ACCESS_KEY_ID", default=""):
        key, secret = _env("SOURCE_ACCESS_KEY_ID"), _env("SOURCE_SECRET_ACCESS_KEY")
    elif _env("STATE_ACCESS_KEY_ID", default="") and _env("STATE_SECRET_ACCESS_KEY", default=""):
        key, secret = _env("STATE_ACCESS_KEY_ID"), _env("STATE_SECRET_ACCESS_KEY")
    else:
        key, secret = _env("AWS_ACCESS_KEY_ID", "ACCESS_KEY_ID"), _env("AWS_SECRET_ACCESS_KEY", "SECRET_ACCESS_KEY")
    region = _env("STORAGE_REGION", "AWS_REGION", "AWS_DEFAULT_REGION", default="auto")
    force_path = _env("STORAGE_FORCE_PATH_STYLE", "AWS_S3_FORCE_PATH_STYLE", default="").lower()
    style = "path" if force_path in ("1", "true", "yes", "on") else "virtual"
    railway = client(endpoint, key, secret, region=region, style=style)
    if source_only:
        return _Bucket(railway, source)
    cloudflare = client(r2, _env("R2_ACCESS_KEY_ID"), _env("R2_SECRET_ACCESS_KEY"))
    return _Bucket(railway, source), _Bucket(cloudflare, target)


def verify_r2_manifest(expected_sha256: str) -> dict:
    """Compare three fresh Railway reads to an authenticated R2 listing without R2 credentials.

    Supply the SHA-256 of compact JSON of sorted [key, byte length, single-part
    ETag] triples. Check the listing again independently after this command.
    """
    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise TransferError("Expected the digest of a single-part R2 manifest")
    try:
        source = _buckets(source_only=True)
        for _ in range(3):
            files = source.inventory(match_etag=True)
            entries = sorted((key, size, etag) for key, (size, etag) in files.items())
            payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode()
            if not entries or sha256(payload).hexdigest() != expected_sha256:
                raise TransferError("Railway contents differ from the R2 manifest")
        return {"objects": len(files), "bytes": sum(size for size, _ in files.values()),
                "manifest_sha256": expected_sha256, "verified_rounds": 3}
    except TransferError:
        raise
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        reason = code if code in {"AccessDenied", "SignatureDoesNotMatch", "NoSuchBucket",
                                  "InvalidAccessKeyId", "InvalidRequest"} else type(exc).__name__
        raise TransferError(f"Railway read failed ({reason})") from None


def copy_state_bucket(*, apply: bool = False, verify_only: bool = False) -> dict:
    """Return sanitized counts and digest, fail closed on ambiguous state."""
    if apply and verify_only:
        raise ValueError("Choose apply or verify_only")
    operation = "configuration"
    try:
        source, target = _buckets()
        operation = "Railway inventory"
        original = source.inventory()
        operation = "R2 inventory"
        existing = target.inventory()
        missing = original.keys() - existing.keys()
        extra = existing.keys() - original.keys()
        conflicts = sum(existing[k] != original[k] for k in original.keys() & existing.keys())
        report = {
            "objects": len(original), "bytes": sum(size for size, _ in original.values()),
            "inventory_sha256": sha256(json.dumps(original, sort_keys=True).encode()).hexdigest(),
            "missing_before": len(missing), "extra": len(extra), "conflicts": conflicts,
            "copied": 0, "verified_rounds": 0,
        }
        if not (apply or verify_only):
            return report
        if not original:
            raise TransferError("Unexpected empty source bucket")
        if conflicts or extra or (verify_only and missing):
            raise TransferError(f"Bucket mismatch: conflicts={conflicts} extra={len(extra)} missing={len(missing)}")
        if apply:
            operation = "R2 permissions probe"
            target.probe()
            operation = "conditional copy"
            for key in sorted(missing):
                data, response = source.read(key)
                if (len(data), sha256(data).hexdigest()) != original[key]:
                    raise TransferError("Source changed before copy")
                fields = ("ContentType", "ContentEncoding", "ContentDisposition", "ContentLanguage",
                          "CacheControl", "Expires", "Metadata")
                target.create(key, data, **{k: response[k] for k in fields if k in response})
                report["copied"] += 1
        for n in range(1, 4):
            operation = f"verification round {n}"
            if source.inventory() != original or target.inventory() != original:
                raise TransferError(f"Bucket contents changed during {operation}")
            report["verified_rounds"] = n
        return report
    except TransferError:
        raise
    except Exception as exc:
        # SDK messages can include private keys, URLs and object paths.
        response = getattr(exc, "response", {})
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode") if isinstance(response, dict) else None
        reason = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
        raise TransferError(f"Bucket {operation} failed ({reason})") from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify-only", action="store_true")
    try:
        print(json.dumps(copy_state_bucket(**vars(parser.parse_args())), sort_keys=True))
    except TransferError as error:
        raise SystemExit(str(error)) from None
