import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from compcommand.core import Bridge, BridgeError, MAX_FILE
from compcommand.fileops import (MAX_COPY, TRASH_NAME, PAYLOADS_NAME, file_info, copy_file,
    move_file, trash_file, list_trash, restore_file, preview_file_ops)


class FileOperations(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        self.other = self.home / "other"
        self.other.mkdir()
        self.private = self.home / "private"
        self.private.mkdir(mode=0o700)
        self.config = self.private / "config.json"
        self.body = {"version": 1, "workspaces": {
            "demo": {"root": str(self.root), "writable": True},
            "other": {"root": str(self.other), "writable": True}}}
        self.save()
        self.bridge = Bridge(self.config)
        self.data = b"example\x00\xff.bin"
        (self.root / "source.bin").write_bytes(self.data)
        (self.root / "folder").mkdir()

    def save(self):
        self.config.write_text(json.dumps(self.body))
        self.config.chmod(0o600)

    def version(self, path="source.bin"):
        return file_info(self.bridge, "demo", path)["version"]

    def test_info_and_preview(self):
        info = file_info(self.bridge, "demo", "source.bin")
        self.assertEqual(info["sha256"], hashlib.sha256(self.data).hexdigest())
        self.assertEqual(info["bytes"], len(self.data))
        self.assertEqual(info["path"], "source.bin")
        self.assertEqual(info["version"], self.version())
        p = preview_file_ops(self.bridge, "demo", ["source.bin"])
        self.assertEqual(p["files"], [info])
        with self.assertRaises(BridgeError):
            preview_file_ops(self.bridge, "demo", ["source.bin", "source.bin"])
        with self.assertRaises(BridgeError):
            preview_file_ops(self.bridge, "demo", [])
        self.assertFalse((self.root / TRASH_NAME).exists())
        self.assertEqual((self.root / "source.bin").read_bytes(), self.data)

    def test_copy_and_move(self):
        source = self.root / "source.bin"
        source.chmod(0o640)
        version = self.version()
        copied = copy_file(self.bridge, "demo", "source.bin", "folder/copy.bin", version)
        self.assertEqual((self.root / "folder/copy.bin").read_bytes(), self.data)
        self.assertFalse(source.samefile(self.root / "folder/copy.bin"))
        self.assertEqual((self.root / "folder/copy.bin").stat().st_mode & 0o777, 0o640)
        self.assertEqual(copied["version"], self.version("folder/copy.bin"))
        self.assertEqual(version, self.version())
        moved = move_file(self.bridge, "demo", "source.bin", "folder/renamed.bin", version)
        self.assertFalse(source.exists())
        self.assertEqual((self.root / "folder/renamed.bin").read_bytes(), self.data)
        self.assertEqual(moved["version"], self.version("folder/renamed.bin"))

    def test_conflicts_and_destination_existing(self):
        old = self.version()
        (self.root / "source.bin").write_bytes(b"edited")
        (self.root / "existing.bin").write_bytes(b"keep")
        for op in (copy_file, move_file):
            with self.subTest(op=op.__name__):
                with self.assertRaises(BridgeError):
                    op(self.bridge, "demo", "source.bin", "unused.bin", old)
                with self.assertRaises(BridgeError):
                    op(self.bridge, "demo", "source.bin", "existing.bin", self.version())
                with self.assertRaises(BridgeError):
                    op(self.bridge, "demo", "source.bin", "source.bin", self.version())
        with self.assertRaises(BridgeError):
            trash_file(self.bridge, "demo", "source.bin", old)
        self.assertEqual((self.root / "existing.bin").read_bytes(), b"keep")
        self.assertEqual((self.root / "source.bin").read_bytes(), b"edited")
        self.assertFalse((self.root / "unused.bin").exists())

    def test_large_copy_cap_and_move(self):
        p = self.root / "huge.bin"
        with p.open("wb") as f:
            f.seek(MAX_COPY)
            f.write(b"1")
        info = file_info(self.bridge, "demo", "huge.bin")
        self.assertEqual(info["bytes"], MAX_COPY + 1)
        self.assertIsNone(info["sha256"])
        with self.assertRaises(BridgeError):
            copy_file(self.bridge, "demo", "huge.bin", "copy.bin", info["version"])
        self.assertFalse((self.root / "copy.bin").exists())
        move_file(self.bridge, "demo", "huge.bin", "huge2.bin", info["version"])
        self.assertEqual((self.root / "huge2.bin").stat().st_size, MAX_COPY + 1)

    def test_trash_restore_and_visibility(self):
        a = trash_file(self.bridge, "demo", "source.bin", self.version())
        self.assertFalse((self.root / "source.bin").exists())
        self.assertEqual(a["original_path"], "source.bin")
        self.assertEqual(a["sha256"], hashlib.sha256(self.data).hexdigest())
        self.assertEqual(list_trash(self.bridge, "demo")["items"], [a])
        self.assertEqual(list_trash(self.bridge, "other")["items"], [])
        self.assertFalse((self.root / TRASH_NAME).exists())
        self.assertNotIn(TRASH_NAME, [r["name"] for r in self.bridge.list_files("demo")["entries"]])
        with self.assertRaises(BridgeError):
            file_info(self.bridge, "demo", TRASH_NAME + "/" + a["id"])
        with self.assertRaises(BridgeError):
            restore_file(self.bridge, "other", a["id"], a["version"])
        restored = restore_file(self.bridge, "demo", a["id"], a["version"])
        self.assertEqual(restored["path"], "source.bin")
        self.assertEqual((self.root / "source.bin").read_bytes(), self.data)
        self.assertEqual(list_trash(self.bridge, "demo")["items"], [])
        with self.assertRaises(BridgeError):
            restore_file(self.bridge, "demo", a["id"], a["version"])

    def test_recoverable_collision_and_alternate_restore(self):
        a = trash_file(self.bridge, "demo", "source.bin", self.version())
        (self.root / "source.bin").write_bytes(b"replacement")
        with self.assertRaises(BridgeError):
            restore_file(self.bridge, "demo", a["id"], a["version"])
        with self.assertRaises(BridgeError):
            restore_file(self.bridge, "demo", a["id"], "a" * 64, "restored.bin")
        self.assertEqual(list_trash(self.bridge, "demo")["items"], [a])
        restored = restore_file(self.bridge, "demo", a["id"], a["version"], "folder/restored.bin")
        self.assertEqual(restored["path"], "folder/restored.bin")
        self.assertEqual((self.root / "folder/restored.bin").read_bytes(), self.data)
        self.assertEqual((self.root / "source.bin").read_bytes(), b"replacement")

    def test_trash_pagination_and_root_reauthorization(self):
        first = trash_file(self.bridge, "demo", "source.bin", self.version())
        (self.root / "another.bin").write_bytes(b"two")
        second = trash_file(self.bridge, "demo", "another.bin", self.version("another.bin"))
        row = list_trash(self.bridge, "demo", 0, 1)
        self.assertEqual(row["items"][0]["id"], second["id"])
        self.assertEqual(row["next_offset"], 1)
        self.assertEqual(list_trash(self.bridge, "demo", 1, 1)["items"][0]["id"], first["id"])
        # Renaming the owner-configured workspace root must not reveal old records.
        new_root = self.home / "new"
        new_root.mkdir()
        self.body["workspaces"]["demo"]["root"] = str(new_root)
        self.save()
        b = Bridge(self.config)
        self.assertEqual(list_trash(b, "demo")["items"], [])
        with self.assertRaises(BridgeError):
            restore_file(b, "demo", first["id"], first["version"])

    def test_read_only(self):
        a = trash_file(self.bridge, "demo", "source.bin", self.version())
        (self.root / "source.bin").write_bytes(self.data)
        self.body["workspaces"]["demo"]["writable"] = False
        self.save()
        b = Bridge(self.config)
        version = file_info(b, "demo", "source.bin")["version"]
        for op in (copy_file, move_file):
            with self.assertRaises(BridgeError):
                op(b, "demo", "source.bin", "new.bin", version)
        with self.assertRaises(BridgeError):
            trash_file(b, "demo", "source.bin", version)
        with self.assertRaises(BridgeError):
            restore_file(b, "demo", a["id"], a["version"], "new.bin")
        self.assertEqual(list_trash(b, "demo")["items"], [a])

    def test_link_attacks_and_protected_paths(self):
        outside = self.home / "private.txt"
        outside.write_bytes(b"keep")
        os.symlink(outside, self.root / "link.bin")
        os.symlink(self.home, self.root / "linkdir")
        os.link(outside, self.root / "hard.bin")
        os.mkfifo(self.root / "fifo")
        (self.root / ".env").write_bytes(b"hidden")
        (self.root / "token.txt").write_bytes(b"hidden")
        paths = ("link.bin", "hard.bin", "fifo", "folder", "../private.txt",
                 str(outside), ".env", "token.txt", "linkdir/private.txt")
        version = self.version()
        for path in paths:
            with self.subTest(path=path):
                with self.assertRaises(BridgeError):
                    file_info(self.bridge, "demo", path)
                for op in (copy_file, move_file):
                    with self.assertRaises(BridgeError):
                        op(self.bridge, "demo", path, "new.bin", version)
                    with self.assertRaises(BridgeError):
                        op(self.bridge, "demo", "source.bin", path, version)
                with self.assertRaises(BridgeError):
                    trash_file(self.bridge, "demo", path, version)
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertEqual((self.root / "source.bin").read_bytes(), self.data)

    def test_unsafe_trash_directory_and_payload(self):
        target = self.home / "unapproved_dir"
        target.mkdir()
        payload_root = self.bridge.state / PAYLOADS_NAME
        os.symlink(target, payload_root)
        with self.assertRaises(BridgeError):
            trash_file(self.bridge, "demo", "source.bin", self.version())
        self.assertEqual(list(target.iterdir()), [])
        payload_root.unlink()
        payload_root.mkdir(mode=0o755)
        payload_root.chmod(0o755)
        with self.assertRaises(BridgeError):
            trash_file(self.bridge, "demo", "source.bin", self.version())
        payload_root.chmod(0o700)
        a = trash_file(self.bridge, "demo", "source.bin", self.version())
        fake = payload_root / ("a" * 32)
        fake.write_bytes(b"not a known trash item")
        self.assertEqual(list_trash(self.bridge, "demo")["items"], [a])
        payload = payload_root / a["id"]
        payload.unlink()
        os.symlink(fake, payload)
        self.assertEqual(list_trash(self.bridge, "demo")["items"], [])
        with self.assertRaises(BridgeError):
            restore_file(self.bridge, "demo", a["id"], a["version"])
        self.assertEqual(fake.read_bytes(), b"not a known trash item")

    def test_project_trash_fallback(self):
        # Emulate a project on a different volume from private state without
        # requiring a mounted device in CI.
        with patch("compcommand.fileops._storage_for", return_value="project"):
            target = self.home / "outside"
            target.mkdir()
            os.symlink(target, self.root / TRASH_NAME)
            with self.assertRaises(BridgeError):
                trash_file(self.bridge, "demo", "source.bin", self.version())
            self.assertEqual(list(target.iterdir()), [])
            (self.root / TRASH_NAME).unlink()
            a = trash_file(self.bridge, "demo", "source.bin", self.version())
            self.assertTrue((self.root / TRASH_NAME / a["id"]).exists())
            self.assertEqual(list_trash(self.bridge, "demo")["items"], [a])
            restore_file(self.bridge, "demo", a["id"], a["version"])
            self.assertEqual((self.root / "source.bin").read_bytes(), self.data)
            self.assertEqual(list_trash(self.bridge, "demo")["items"], [])

    def test_one_concurrent_move_wins(self):
        version = self.version()
        def move(destination):
            try:
                return move_file(self.bridge, "demo", "source.bin", destination, version)
            except BridgeError:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(move, ["one.bin", "two.bin", "three.bin"]))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(sum((self.root / p).exists() for p in ("one.bin","two.bin","three.bin")), 1)


if __name__ == "__main__":
    unittest.main()
