"""Scoped, conflict-checked file operations and recoverable project trash.

Source and destination directories are opened relative to the authorized workspace.
Names are never interpreted by a shell. File operations are deliberately nonrecursive,
and rename uses the platform's atomic no-replace primitive (never a check-then-overwrite).
"""
import contextlib
import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import time
import uuid

from .core import (BridgeError, DIR_FLAGS, FILE_FLAGS, MAX_FILE, MAX_SCAN,
                   parts, private_dir, private_file, require, sha)
from .jobs import dump_atomic

MAX_COPY = 512 * 1024 * 1024
COPY_CHUNK = 1024 * 1024
TRASH_NAME = ".compcommand-trash"
PAYLOADS_NAME = "trash-payloads"
TRASH_ID = re.compile(r"[0-9a-f]{32}\Z")
VERSION = re.compile(r"[0-9a-f]{64}\Z")


def _stat_identity(s):
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns,
            s.st_mode, s.st_nlink, s.st_uid)


def _valid_file(s):
    require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1,
            "Only regular, single-link files are allowed.")


def _snapshot(fd, path):
    before = os.fstat(fd)
    _valid_file(before)
    digest = None
    # Large videos and other assets use stat fingerprints rather than a full scan.
    if before.st_size <= MAX_FILE:
        h = hashlib.sha256()
        offset = 0
        while offset < before.st_size:
            chunk = os.pread(fd, before.st_size - offset, offset)
            require(bool(chunk), "File changed during inspection; retry.")
            h.update(chunk)
            offset += len(chunk)
        digest = h.hexdigest()
    require(_stat_identity(before) == _stat_identity(os.fstat(fd)),
            "File changed during inspection; retry.")
    result = {
        "path": path,
        "bytes": before.st_size,
        "mtime_ns": str(before.st_mtime_ns),
        "version": sha(json.dumps([*_stat_identity(before), digest]).encode()),
        "sha256": digest,
    }
    return result, before


def _expect(snapshot, expected):
    require(isinstance(expected, str) and VERSION.fullmatch(expected) and
            expected == snapshot["version"],
            "File changed or version is invalid; inspect the current file again.")


def _same_named(parent, name, source_stat):
    try:
        now = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except OSError:
        raise BridgeError("File changed or disappeared; inspect again.") from None
    require(_stat_identity(now) == _stat_identity(source_stat),
            "File changed or disappeared; inspect again.")


def _absent(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    require(False, "Destination already exists; choose a new name.")


def _rename_exclusive(source_fd, source_name, destination_fd, destination_name):
    """Linux and macOS atomic rename without following or replacing the destination."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        symbol, flag = "renameatx_np", 0x00000004  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        symbol, flag = "renameat2", 1  # RENAME_NOREPLACE
    else:
        raise BridgeError("Atomic no-overwrite rename is unavailable on this platform.")
    fn = getattr(libc, symbol, None)
    require(fn is not None, "Atomic no-overwrite rename is unavailable on this platform.")
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
                   ctypes.c_uint]
    fn.restype = ctypes.c_int
    if fn(source_fd, os.fsencode(source_name), destination_fd,
          os.fsencode(destination_name), flag) != 0:
        import errno
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise BridgeError("Destination already exists; choose a new name.")
        if code == errno.EXDEV:
            raise BridgeError("This operation requires source and destination on one filesystem.")
        raise BridgeError("Atomic rename was refused by the filesystem.")


def _verify_moved(fd, parent, name, before):
    # Rename can change ctime, so specifically compare inode and unchanged content.
    try:
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except OSError:
        raise BridgeError("Rename completed, but the destination changed; inspect both paths.") from None
    after = os.fstat(fd)
    fields = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_mode,
                        s.st_nlink, s.st_uid)
    require(fields(current) == fields(after) == fields(before),
            "Rename completed, but the file changed; inspect both paths before retrying.")


@contextlib.contextmanager
def _open_regular(parent, name):
    fd = None
    try:
        fd = os.open(name, FILE_FLAGS, dir_fd=parent)
        _valid_file(os.fstat(fd))
        yield fd
    except OSError:
        raise BridgeError("File unavailable, unsafe, or permission denied.") from None
    finally:
        if fd is not None:
            os.close(fd)


def file_info(b, workspace, path):
    """Inspect a visible regular file and return its version for a mutation."""
    with b.file(workspace, path) as (fd, _):
        return _snapshot(fd, path)[0]


def copy_file(b, workspace, source, destination, expected_version):
    """Copy one file locally, without overwrite, keeping basic permission bits."""
    src, dst = parts(source), parts(destination)
    require(source != destination, "Source and destination must differ.")
    with b.mutation(), b.directory(workspace, "/".join(src[:-1]), True) as sp, \
            b.directory(workspace, "/".join(dst[:-1]), True) as dp, \
            _open_regular(sp, src[-1]) as fd:
        snapshot, before = _snapshot(fd, source)
        _expect(snapshot, expected_version)
        require(before.st_size <= MAX_COPY, "Copy exceeds 512 MiB; use an owner-approved task.")
        _absent(dp, dst[-1])
        temp = ".compcommand-copy-" + uuid.uuid4().hex
        temp_created = False
        try:
            out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                          os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dp)
            temp_created = True
            with os.fdopen(out, "wb") as output:
                remaining = before.st_size
                offset = 0
                while remaining:
                    data = os.pread(fd, min(remaining, COPY_CHUNK), offset)
                    require(bool(data), "Source changed during copy; inspect again.")
                    output.write(data)
                    remaining -= len(data)
                    offset += len(data)
                os.fchmod(output.fileno(), stat.S_IMODE(before.st_mode) & 0o777)
                output.flush()
                os.fsync(output.fileno())
            after, _ = _snapshot(fd, source)
            _expect(after, expected_version)
            _same_named(sp, src[-1], before)
            _rename_exclusive(dp, temp, dp, dst[-1])
            temp_created = False
            with _open_regular(dp, dst[-1]) as result_fd:
                result, _ = _snapshot(result_fd, destination)
            return {**result, "source": source}
        finally:
            if temp_created:
                try:
                    os.unlink(temp, dir_fd=dp)
                except FileNotFoundError:
                    pass


def move_file(b, workspace, source, destination, expected_version):
    """Rename or move one regular file in this workspace, without overwrite."""
    src, dst = parts(source), parts(destination)
    require(source != destination, "Source and destination must differ.")
    with b.mutation(), b.directory(workspace, "/".join(src[:-1]), True) as sp, \
            b.directory(workspace, "/".join(dst[:-1]), True) as dp, \
            _open_regular(sp, src[-1]) as fd:
        snapshot, before = _snapshot(fd, source)
        _expect(snapshot, expected_version)
        _absent(dp, dst[-1])
        _same_named(sp, src[-1], before)
        _rename_exclusive(sp, src[-1], dp, dst[-1])
        _verify_moved(fd, dp, dst[-1], before)
        result, _ = _snapshot(fd, destination)
        return {**result, "source": source}


def _root_signature(b, workspace):
    root, _ = b.workspace(workspace)
    return sha(json.dumps([str(root), b.roots[workspace][1]]).encode())


def _records(b):
    return private_dir(b.state / "trash")


def _record_path(b, trash_id):
    require(isinstance(trash_id, str) and TRASH_ID.fullmatch(trash_id),
            "Invalid trash item ID.")
    return _records(b) / (trash_id + ".json")


def _read_record(b, workspace, trash_id):
    path = _record_path(b, trash_id)
    try:
        private_file(path)
        require(path.stat().st_size <= 8192, "Invalid trash record.")
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BridgeError("Trash item missing or unavailable.") from None
    require(isinstance(record, dict) and record.get("id") == trash_id and
            record.get("root_signature") == _root_signature(b, workspace),
            "Trash item belongs to a different or revoked workspace.")
    require(isinstance(record.get("original_path"), str) and
            isinstance(record.get("trashed_at"), (int, float)) and
            record.get("storage") in {"private", "project"},
            "Invalid trash record.")
    parts(record["original_path"])
    return record


@contextlib.contextmanager
def _private_payloads(b, create=False):
    path = b.state / PAYLOADS_NAME
    if create:
        private_dir(path)
    try:
        fd = os.open(path, DIR_FLAGS)
    except FileNotFoundError:
        yield None
        return
    except OSError:
        raise BridgeError("Private trash directory is unsafe or unavailable.") from None
    try:
        s = os.fstat(fd)
        require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and
                not s.st_mode & 0o077, "Private trash must be owner-only.")
        yield fd
    finally:
        os.close(fd)


def _storage_for(b, source_stat):
    # Prefer keeping deleted files outside the repository to prevent an ordinary
    # git add-all from staging them. External volumes require a same-volume fallback.
    with _private_payloads(b, create=True) as fd:
        return "private" if os.fstat(fd).st_dev == source_stat.st_dev else "project"


@contextlib.contextmanager
def _trash_directory(b, workspace, storage, write=False, create=False):
    """Open only an owner-private payload directory; records bind it to a root."""
    with b.directory(workspace, "", write) as root:
        if storage == "private":
            with _private_payloads(b, create=create) as fd:
                yield fd
            return
        require(storage == "project", "Invalid trash storage.")
        try:
            fd = os.open(TRASH_NAME, DIR_FLAGS, dir_fd=root)
        except FileNotFoundError:
            if not create:
                yield None
                return
            os.mkdir(TRASH_NAME, mode=0o700, dir_fd=root)
            fd = os.open(TRASH_NAME, DIR_FLAGS, dir_fd=root)
        except OSError:
            raise BridgeError("Project trash directory is unsafe or unavailable.") from None
        try:
            s = os.fstat(fd)
            require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and
                    not s.st_mode & 0o077,
                    "Project trash must be an owner-only real directory.")
            yield fd
        finally:
            os.close(fd)


def _trash_snapshot(parent, record):
    with _open_regular(parent, record["id"]) as fd:
        snapshot, _ = _snapshot(fd, record["original_path"])
        return {**snapshot, "id": record["id"],
                "original_path": record["original_path"], "trashed_at": record["trashed_at"]}


def trash_file(b, workspace, path, expected_version):
    """Move a single regular file to recoverable, scoped trash. No permanent deletion."""
    ps = parts(path)
    b.workspace(workspace, True)
    with b.mutation(), b.directory(workspace, "/".join(ps[:-1]), True) as sp, \
            _open_regular(sp, ps[-1]) as fd:
        snapshot, before = _snapshot(fd, path)
        _expect(snapshot, expected_version)
        storage = _storage_for(b, before)
        with _trash_directory(b, workspace, storage, write=True, create=True) as tp:
            trash_id = uuid.uuid4().hex
            record_path = _record_path(b, trash_id)
            record = {"id": trash_id, "original_path": path,
                      "root_signature": _root_signature(b, workspace),
                      "trashed_at": time.time(), "storage": storage}
            # Commit recovery metadata before moving the payload. If a process crashes
            # between these actions, an unmatched record is ignored by list_trash.
            require(not record_path.exists(), "Trash ID collision; retry.")
            _absent(tp, trash_id)
            _same_named(sp, ps[-1], before)
            dump_atomic(record_path, record)
            try:
                _rename_exclusive(sp, ps[-1], tp, trash_id)
            except BridgeError:
                record_path.unlink(missing_ok=True)
                raise
            _verify_moved(fd, tp, trash_id, before)
            return _trash_snapshot(tp, record)


def list_trash(b, workspace, offset=0, limit=100):
    """List only recoverable items associated with this authorized root."""
    b.workspace(workspace)
    require(type(offset) is int and 0 <= offset < MAX_SCAN and type(limit) is int and
            1 <= limit <= 100, "Invalid pagination.")
    with b.mutation(), contextlib.ExitStack() as stack:
        records = []
        truncated = False
        storage_fds = {}
        with os.scandir(_records(b)) as entries:
            for i, entry in enumerate(entries):
                if i >= MAX_SCAN:
                    truncated = True
                    break
                name = entry.name
                if not name.endswith(".json") or not TRASH_ID.fullmatch(name[:-5]):
                    continue
                try:
                    record = _read_record(b, workspace, name[:-5])
                    storage = record["storage"]
                    if storage not in storage_fds:
                        storage_fds[storage] = stack.enter_context(
                            _trash_directory(b, workspace, storage))
                    tp = storage_fds[storage]
                    if tp is None:
                        continue
                    s = os.stat(record["id"], dir_fd=tp, follow_symlinks=False)
                    _valid_file(s)
                    records.append(record)
                except (BridgeError, OSError):
                    continue
        records.sort(key=lambda record: (-record["trashed_at"], record["id"]))
        end = offset + limit
        items = []
        for record in records[offset:end]:
            try:
                items.append(_trash_snapshot(storage_fds[record["storage"]], record))
            except BridgeError:
                truncated = True
        return {"items": items, "next_offset": end if end < len(records) else None,
                "truncated": truncated}


def restore_file(b, workspace, trash_id, expected_version, destination=None):
    """Restore one trashed file, to its old path or a new workspace-relative path."""
    b.workspace(workspace, True)
    with b.mutation():
        record = _read_record(b, workspace, trash_id)
        target = record["original_path"] if destination is None else destination
        dst = parts(target)
        with _trash_directory(b, workspace, record["storage"], write=True) as tp, \
                b.directory(workspace, "/".join(dst[:-1]), True) as dp:
            require(tp is not None, "Project trash is unavailable.")
            with _open_regular(tp, trash_id) as fd:
                snapshot, before = _snapshot(fd, record["original_path"])
                _expect(snapshot, expected_version)
                _absent(dp, dst[-1])
                _same_named(tp, trash_id, before)
                _rename_exclusive(tp, trash_id, dp, dst[-1])
                _verify_moved(fd, dp, dst[-1], before)
                result, _ = _snapshot(fd, target)
            try:
                _record_path(b, trash_id).unlink(missing_ok=True)
            except OSError:
                return {**result, "restored_from": trash_id,
                        "warning": "Restored; recovery record cleanup failed."}
            return {**result, "restored_from": trash_id}


def preview_file_ops(b, workspace, paths):
    """Inspect up to 50 explicit files for a possible cleanup; never mutates them."""
    require(isinstance(paths, list) and 1 <= len(paths) <= 50 and
            all(isinstance(path, str) for path in paths),
            "Provide 1–50 explicit workspace-relative file paths.")
    require(len(set(paths)) == len(paths), "Duplicate preview paths.")
    return {"files": [file_info(b, workspace, path) for path in paths]}
