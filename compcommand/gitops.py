"""Read-only Git inspection with an isolated metadata snapshot.

No repository configuration, hooks, filters, credential helpers, remote URLs,
or externally supplied Git arguments are loaded. Linked worktrees, alternates,
SHA-256 and split-index repositories are deliberately unsupported. As with
Bridge, a malicious local process racing directory changes is outside scope.
"""
import contextlib
import difflib
import hashlib
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import tempfile
import time

from .core import BridgeError, DIR_FLAGS, FILE_FLAGS, MAX_FILE, parts, require

GIT = "/usr/bin/git"
OID = re.compile(r"[0-9a-f]{40}\Z")
MAX_METADATA = 8 * 1024 * 1024
MAX_OUTPUT = 2 * 1024 * 1024
MAX_STATUS_FILES = 500
MAX_STATUS_BYTES = 24 * 1024 * 1024
MAX_ROWS = 200
MAX_DIFF_INPUT = 128 * 1024
MAX_DIFF_OUTPUT = 24 * 1024
MAX_OBJECT_ENTRIES = 100_000
TIMEOUT = 8.0
REGULAR_MODES = {"100644", "100755"}

def _allowed(path):
    try:
        parts(path)
        return True
    except (BridgeError, UnicodeError):
        return False

def _read_meta(directory, components, limit=MAX_METADATA, optional=False):
    fd = os.dup(directory)
    try:
        for name in components[:-1]:
            child = os.open(name, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        item = os.open(components[-1], FILE_FLAGS, dir_fd=fd)
        with os.fdopen(item, "rb") as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and
                    before.st_size <= limit, "Git metadata is unsafe or too large.")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            require(len(data) <= limit and (before.st_mtime_ns, before.st_size) ==
                    (after.st_mtime_ns, after.st_size), "Git metadata changed; retry.")
            return data
    except FileNotFoundError:
        if optional:
            return None
        raise BridgeError("Git metadata is missing.") from None
    except OSError:
        raise BridgeError("Git metadata is unsafe or unavailable.") from None
    finally:
        os.close(fd)

def _head(gitfd):
    value = _read_meta(gitfd, ["HEAD"], 4096).decode("utf-8").strip()
    if OID.fullmatch(value):
        return None, value
    require(value.startswith("ref: refs/heads/"), "Unsupported Git HEAD format.")
    ref = value[5:]
    names = ref.split("/")
    require(len(names) <= 32 and all(n and len(n.encode("utf-8")) <= 255 and
            not n.startswith(".") and ".." not in n and not n.endswith(".lock") and
            not any(c in n for c in "\\:*?[]^~ ") and
            not any(ord(c) < 32 or ord(c) == 127 for c in n) for n in names)
            and "@{" not in ref, "Unsafe Git branch reference.")
    branch = ref[len("refs/heads/"):]
    raw = _read_meta(gitfd, names, 4096, optional=True)
    if raw is not None:
        oid = raw.decode("ascii").strip()
        require(OID.fullmatch(oid), "Unsupported Git object format or symbolic branch reference.")
        return branch, oid
    packed = _read_meta(gitfd, ["packed-refs"], optional=True)
    if packed:
        suffix = b" " + ref.encode("utf-8")
        for line in packed.splitlines():
            if line.endswith(suffix):
                oid = line[:-len(suffix)].decode("ascii")
                require(OID.fullmatch(oid), "Unsupported packed branch object format.")
                return branch, oid
    return branch, None  # unborn branch

def _check_objects(gitfd):
    """Refuse symlinks, nonregular files and any alternates in the object store."""
    rootfd = os.open("objects", DIR_FLAGS, dir_fd=gitfd)
    try:
        require(_read_meta(rootfd, ["info", "alternates"], 4096, optional=True) in (None, b"") and
                _read_meta(rootfd, ["info", "http-alternates"], 4096, optional=True) in (None, b""),
                "Git object alternates are not supported.")
        count = 0
        def walk(fd, depth):
            nonlocal count
            require(depth <= 2, "Unsupported nested Git object directory.")
            with os.scandir(fd) as entries:
                for item in entries:
                    count += 1
                    require(count <= MAX_OBJECT_ENTRIES, "Git object store exceeds inspection limit.")
                    meta = item.stat(follow_symlinks=False)
                    if stat.S_ISDIR(meta.st_mode):
                        require(depth == 0 and (item.name in ("pack", "info") or
                                re.fullmatch(r"[0-9a-f]{2}", item.name)),
                                "Unsupported nested Git object directory.")
                        child = os.open(item.name, DIR_FLAGS, dir_fd=fd)
                        try:
                            walk(child, depth + 1)
                        finally:
                            os.close(child)
                    else:
                        require(stat.S_ISREG(meta.st_mode), "Git object store contains an unsafe entry.")
        walk(rootfd, 0)
    finally:
        os.close(rootfd)

class _Git:
    def __init__(self, root, temp, branch, head, git_identity, object_identity):
        self.root, self.temp, self.branch, self.head = root, temp, branch, head
        self.git_identity, self.object_identity = git_identity, object_identity

    def run(self, args, limit=MAX_OUTPUT, worktree=False):
        for p, identity in ((self.root / ".git", self.git_identity),
                            (self.root / ".git" / "objects", self.object_identity)):
            st = p.lstat()
            require(stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == identity,
                    "Git repository changed; retry.")
        require(os.path.isfile(GIT) and os.access(GIT, os.X_OK), "Git is not installed at /usr/bin/git.")
        argv = [GIT, "--no-pager", "--git-dir=" + str(self.temp),
                "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-c", "core.commitGraph=false", "-c", "core.multiPackIndex=false"]
        if worktree:
            argv += ["--work-tree=" + str(self.root)]
        argv += args
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.temp), "XDG_CONFIG_HOME": str(self.temp),
               "LANG": "C", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
               "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
               "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
               "GIT_LITERAL_PATHSPECS": "1",
               "GIT_OBJECT_DIRECTORY": str(self.root / ".git" / "objects")}
        proc = subprocess.Popen(argv, cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        output = bytearray()
        try:
            deadline = time.monotonic() + TIMEOUT
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    require(remaining > 0 and bool(selector.select(remaining)), "Git inspection timed out.")
                    chunk = os.read(proc.stdout.fileno(), min(65536, limit + 1 - len(output)))
                    if not chunk:
                        break
                    output.extend(chunk)
                    require(len(output) <= limit, "Git inspection output exceeded its limit.")
            remaining = deadline - time.monotonic()
            try:
                code = proc.wait(timeout=max(0.01, remaining))
            except subprocess.TimeoutExpired:
                raise BridgeError("Git inspection timed out.") from None
            require(code == 0, "Git could not read the isolated repository metadata. Linked worktrees, split-index and partial clones may be unsupported.")
            return bytes(output)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()

@contextlib.contextmanager
def _repo(bridge, workspace):
    root, _ = bridge.workspace(workspace)
    try:
        with bridge.directory(workspace) as rootfd:
            try:
                gitfd = os.open(".git", DIR_FLAGS, dir_fd=rootfd)
            except OSError:
                raise BridgeError("Git inspection requires a standard checkout with its own .git directory. Linked worktrees and .git pointers are unsupported.") from None
            try:
                _check_objects(gitfd)
                branch, head = _head(gitfd)
                index = _read_meta(gitfd, ["index"], optional=True)
                exclude = _read_meta(gitfd, ["info", "exclude"], optional=True)
                gitstat = os.fstat(gitfd)
                objstat = os.stat("objects", dir_fd=gitfd, follow_symlinks=False)
                with tempfile.TemporaryDirectory(prefix="git-inspect-", dir=bridge.state) as tmp:
                    temp = Path(tmp)
                    (temp / "objects").mkdir()
                    (temp / "refs").mkdir()
                    (temp / "info").mkdir()
                    (temp / "HEAD").write_text("ref: refs/heads/compcommand-inspection\n", encoding="ascii")
                    # No original local config, remotes, attributes, hooks, refs or config includes.
                    (temp / "config").write_text("[core]\nrepositoryformatversion = 0\nbare = true\n", encoding="ascii")
                    if index is not None:
                        (temp / "index").write_bytes(index)
                    if exclude is not None:
                        (temp / "info" / "exclude").write_bytes(exclude)
                    yield _Git(root, temp, branch, head, (gitstat.st_dev, gitstat.st_ino),
                               (objstat.st_dev, objstat.st_ino))
            finally:
                os.close(gitfd)
    except (OSError, UnicodeError, ValueError):
        raise BridgeError("Git inspection failed safely. Check local repository metadata.") from None

def _entries(git, path=None):
    index_args = ["ls-files", "--cached", "--stage", "-z"]
    if path is not None:
        index_args += ["--", path]
    index = {}
    for row in git.run(index_args).split(b"\0"):
        if not row:
            continue
        meta, filename = row.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        try:
            name = filename.decode("utf-8")
        except UnicodeError:
            continue
        require(OID.fullmatch(oid) and stage in ("0", "1", "2", "3"), "Unsupported Git index format.")
        if _allowed(name) and (path is None or name == path):
            index.setdefault(name, {})[stage] = (mode, oid)
    head = {}
    if git.head is not None:
        tree_args = ["ls-tree", "-r", "-z", git.head]
        if path is not None:
            tree_args += ["--", path]
        for row in git.run(tree_args).split(b"\0"):
            if not row:
                continue
            meta, filename = row.split(b"\t", 1)
            mode, typ, oid = meta.decode("ascii").split()
            require(OID.fullmatch(oid), "Unsupported Git tree object format.")
            try:
                name = filename.decode("utf-8")
            except UnicodeError:
                continue
            if _allowed(name) and (path is None or name == path):
                head[name] = (mode, oid)
    return index, head

def _working(bridge, workspace, path, limit):
    """Read only secure regular files; explicitly mark missing, unsafe or oversized."""
    ps = parts(path)
    fd = None
    try:
        with bridge.directory(workspace) as rootfd:
            fd = os.dup(rootfd)
            for name in ps[:-1]:
                try:
                    child = os.open(name, DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    return "missing", None, None
                except OSError:
                    return "unsafe", None, None
                os.close(fd)
                fd = child
            try:
                filefd = os.open(ps[-1], FILE_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                return "missing", None, None
            except OSError:
                return "unsafe", None, None
            with os.fdopen(filefd, "rb") as stream:
                s = os.fstat(stream.fileno())
                if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
                    return "unsafe", None, None
                if s.st_size > limit:
                    return "oversized", None, None
                raw = stream.read(limit + 1)
                after = os.fstat(stream.fileno())
                if len(raw) > limit or (s.st_mtime_ns, s.st_size) != (after.st_mtime_ns, after.st_size):
                    return "changed", None, None
                return "present", raw, "100755" if s.st_mode & stat.S_IXUSR else "100644"
    except OSError:
        return "unsafe", None, None
    finally:
        if fd is not None:
            os.close(fd)

def _blob_oid(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()

def _change(a, b):
    if a == b:
        return None
    if a is None:
        return "added"
    if b is None:
        return "deleted"
    if a[0] != b[0]:
        return "mode_changed" if a[0] in REGULAR_MODES and b[0] in REGULAR_MODES and a[1] == b[1] else "type_or_content_changed"
    return "modified"

def git_status(bridge, workspace):
    """Return branch/hash, staged and raw-byte working tree changes, bounded rows."""
    with _repo(bridge, workspace) as git:
        index, head = _entries(git)
        rows = []
        checked = consumed = unchecked = 0
        for path in sorted(set(index) | set(head)):
            stages = index.get(path, {})
            recorded = stages.get("0")
            previous = head.get(path)
            if any(stage != "0" for stage in stages):
                if all(entry[0] in REGULAR_MODES for entry in stages.values()) and (
                        previous is None or previous[0] in REGULAR_MODES):
                    rows.append({"path": path, "staged": "conflict", "working": None})
                else:
                    unchecked += 1
                continue
            if any(entry is not None and entry[0] not in REGULAR_MODES for entry in (recorded, previous)):
                unchecked += 1
                continue
            staged = _change(previous, recorded)
            if checked >= MAX_STATUS_FILES or consumed >= MAX_STATUS_BYTES:
                working = "unchecked"
                unchecked += 1
            else:
                checked += 1
                state, raw, mode = _working(bridge, workspace, path, min(MAX_FILE, MAX_STATUS_BYTES - consumed))
                if state == "present":
                    consumed += len(raw)
                    current = (mode, _blob_oid(raw))
                    working = _change(recorded, current)
                elif state == "missing":
                    working = _change(recorded, None)
                else:
                    working = state
                    unchecked += 1
            if staged or working:
                rows.append({"path": path, "staged": staged, "working": working})
        # Git honors repository ignore patterns without loading repository config,
        # global exclusions or any worktree filters.
        untracked_truncated = False
        try:
            raw_names = git.run(["ls-files", "--others", "--exclude-standard", "-z"], worktree=True)
            for raw in raw_names.split(b"\0"):
                if not raw:
                    continue
                try:
                    name = raw.decode("utf-8")
                except UnicodeError:
                    continue
                if not _allowed(name) or name in index or name in head:
                    continue
                # Validate names without reading untracked contents.
                try:
                    with bridge.file(workspace, name):
                        pass
                except BridgeError:
                    continue
                rows.append({"path": name, "staged": None, "working": "untracked"})
        except BridgeError:
            untracked_truncated = True
        rows.sort(key=lambda row: row["path"])
        return {"branch": git.branch, "head": git.head, "detached": git.branch is None,
                "changes": rows[:MAX_ROWS], "change_rows": len(rows),
                "working_files_checked": checked, "working_files_unchecked": unchecked,
                "truncated": len(rows) > MAX_ROWS or unchecked > 0 or untracked_truncated,
                "comparison": "raw bytes and executable bit; no filters, rename inference or global ignore patterns"}

def _blob(git, entry):
    if entry is None:
        return b""
    mode, oid = entry
    require(mode in REGULAR_MODES, "Only regular Git file objects can be inspected.")
    size_raw = git.run(["cat-file", "-s", oid], 64)
    size = int(size_raw)
    require(0 <= size <= MAX_DIFF_INPUT, "Git file is too large for a text diff.")
    result = git.run(["cat-file", "blob", oid], MAX_DIFF_INPUT)
    require(len(result) == size, "Git blob changed; retry.")
    return result

def _text(raw):
    require(b"\0" not in raw, "Binary files do not have a text diff.")
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        raise BridgeError("Only UTF-8 text files can be diffed.") from None

def git_diff(bridge, workspace, path, staged=False):
    """Compare one explicit permitted text path, never shell or arbitrary Git args."""
    parts(path)
    require(type(staged) is bool, "staged must be a boolean.")
    with _repo(bridge, workspace) as git:
        index, head = _entries(git, path)
        stages = index.get(path, {})
        require(not any(stage != "0" for stage in stages), "Resolve merge conflicts before inspecting this diff.")
        entry = stages.get("0")
        previous = head.get(path)
        require(entry is not None or previous is not None, "This path is not tracked by Git.")
        # Even a staged diff refuses an existing unsafe (e.g. symlink or hardlink) worktree path.
        state, current, mode = _working(bridge, workspace, path, MAX_DIFF_INPUT)
        require(state in ("present", "missing", "oversized"), "Working path is unsafe or changed; retry.")
        if staged:
            require(previous is None or previous[0] in REGULAR_MODES, "Only regular Git file objects can be inspected.")
            before, after = _blob(git, previous), _blob(git, entry)
        else:
            require(state != "oversized", "Working file is too large for a text diff.")
            before, after = _blob(git, entry), (current or b"")
        left, right = _text(before), _text(after)
        require(len(left.splitlines()) <= 4000 and len(right.splitlines()) <= 4000,
                "Git text file exceeds the diff line limit.")
        lines = difflib.unified_diff(left.splitlines(keepends=True), right.splitlines(keepends=True),
                                     fromfile="a/" + path, tofile="b/" + path, n=3)
        result = []
        length = 0
        truncated = False
        for line in lines:
            size = len(line.encode("utf-8"))
            if length + size > MAX_DIFF_OUTPUT:
                truncated = True
                break
            length += size
            result.append(line)
        return {"path": path, "staged": staged, "diff": "".join(result), "truncated": truncated,
                "before_bytes": len(before), "after_bytes": len(after)}
