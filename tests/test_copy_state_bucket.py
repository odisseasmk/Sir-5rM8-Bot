"""Offline tests for the one-time Railway to R2 transfer."""
from io import BytesIO
import os
import unittest
from unittest.mock import patch

from scripts import copy_state_bucket as migration


class Store:
    def __init__(self, objects):
        self.objects = dict(objects)
        self.created = {}
        self.deleted = []
        self.rounds = 0

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"
        return self

    def paginate(self, *, Bucket):
        self.rounds += 1
        for key, value in self.objects.items():  # one key per page
            yield {"Contents": [{"Key": key, "Size": len(value)}]}

    def list_objects_v2(self, *, Bucket, Prefix):
        return {"KeyCount": sum(k.startswith(Prefix) for k in self.objects)}

    def get_object(self, *, Bucket, Key):
        data = self.objects[Key]
        return {"Body": BytesIO(data), "ContentLength": len(data), "ContentType": "application/json"}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ContentLength, **headers):
        assert IfNoneMatch == "*" and len(Body) == ContentLength
        if Key in self.objects:
            raise RuntimeError(f"Refused collision on {Key}")
        self.objects[Key] = Body
        self.created[Key] = headers

    def delete_object(self, *, Bucket, Key):
        assert Key.startswith("state/_migration_probe_") and Key in self.created
        self.deleted.append(Key)
        del self.objects[Key]


class CopyStateBucketTests(unittest.TestCase):
    def setUp(self):
        self.keys = {"cache/db/rates.json": b'{"a":1}', "state/sticky": b"012", "other/empty": b""}
        self.source = Store(self.keys)
        self.target = Store({"state/sticky": b"012"})
        buckets = (migration._Bucket(self.source, "source"), migration._Bucket(self.target, "target"))
        patcher = patch.object(migration, "_buckets", return_value=buckets)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_manifest_verifies_all_source_pages_without_target_access(self):
        import hashlib
        import json
        entries = sorted((key, len(v), hashlib.md5(v, usedforsecurity=False).hexdigest())
                         for key, v in self.keys.items())
        digest = hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode()).hexdigest()
        with patch.object(migration, "_buckets", return_value=migration._Bucket(self.source, "source")):
            report = migration.verify_r2_manifest(digest)
            self.assertEqual(self.source.rounds, 3)
            self.assertEqual(report["objects"], 3)
            self.assertFalse(self.source.created or self.source.deleted)
            self.source.objects["state/sticky"] = b"321"
            with self.assertRaisesRegex(migration.TransferError, "differ"):
                migration.verify_r2_manifest(digest)

    def test_inventory_and_strict_verification_are_read_only(self):
        report = migration.copy_state_bucket()
        self.assertEqual(report["missing_before"], 2)
        self.assertNotIn("sticky", str(report))
        with self.assertRaisesRegex(migration.TransferError, "missing=2"):
            migration.copy_state_bucket(verify_only=True)
        self.target.objects.update(self.keys)
        verified = migration.copy_state_bucket(verify_only=True)
        self.assertEqual(verified["verified_rounds"], 3)
        self.assertEqual(verified["inventory_sha256"], report["inventory_sha256"])
        self.assertFalse(self.target.created or self.target.deleted)

    def test_preserves_existing_and_reads_all_paths_three_more_times(self):
        report = migration.copy_state_bucket(apply=True)
        self.assertEqual(report["copied"], 2)
        self.assertEqual(report["verified_rounds"], 3)
        self.assertEqual((self.source.rounds, self.target.rounds), (4, 4))
        self.assertEqual(self.target.objects, self.keys)
        self.assertFalse(self.source.created or self.source.deleted)
        self.assertNotIn("state/sticky", self.target.created)
        self.assertEqual(self.target.created["cache/db/rates.json"]["ContentType"], "application/json")
        self.assertEqual(len(self.target.deleted), 1)
        self.assertEqual(migration.copy_state_bucket(apply=True)["copied"], 0)

    def test_conflicts_and_unrelated_keys_block_even_the_probe(self):
        self.target.objects.update({"state/sticky": b"999", "extra/private": b"unrelated"})
        self.assertEqual(migration.copy_state_bucket()["conflicts"], 1)
        with self.assertRaisesRegex(migration.TransferError, "conflicts=1 extra=1") as caught:
            migration.copy_state_bucket(apply=True)
        self.assertNotIn("private", str(caught.exception))
        self.assertFalse(self.target.created or self.target.deleted)

    def test_conditional_create_denies_races_and_redacts_sdk_details(self):
        put = self.target.put_object

        def race(**kwargs):
            if kwargs["Key"] == "cache/db/rates.json":
                self.target.objects[kwargs["Key"]] = b"new data"
            put(**kwargs)

        self.target.put_object = race
        with self.assertRaisesRegex(migration.TransferError, "conditional copy") as caught:
            migration.copy_state_bucket(apply=True)
        self.assertNotIn("rates.json", str(caught.exception))
        self.assertEqual(self.target.objects["cache/db/rates.json"], b"new data")

    def test_equal_size_source_drift_in_last_round_fails(self):
        pages = self.source.paginate

        def changed(**kwargs):
            if self.source.rounds == 3:
                self.source.objects["state/sticky"] = b"321"
            return pages(**kwargs)

        self.source.paginate = changed
        with self.assertRaisesRegex(migration.TransferError, "round 3"):
            migration.copy_state_bucket(apply=True)

    def test_probe_collision_is_never_deleted(self):
        with patch.object(self.target, "put_object", side_effect=RuntimeError("private")):
            with self.assertRaisesRegex(migration.TransferError, "permissions probe"):
                migration.copy_state_bucket(apply=True)
        self.assertFalse(self.target.deleted)


class ConfigTests(unittest.TestCase):
    def test_same_endpoint_or_bucket_is_rejected_before_connection(self):
        env = {
            "STATE_BUCKET": "sir-5rm8-memory", "R2_STATE_BUCKET": "sir-5rm8-memory",
            "STORAGE_ENDPOINT": "https://storage.railway.app",
            "R2_ENDPOINT": "https://" + "a" * 32 + ".r2.cloudflarestorage.com",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(migration.TransferError, "separate Sir"):
                migration.copy_state_bucket(apply=True)
            os.environ["STORAGE_ENDPOINT"] = env["R2_ENDPOINT"]
            with self.assertRaisesRegex(migration.TransferError, "separate Railway"):
                migration.copy_state_bucket(apply=True)
