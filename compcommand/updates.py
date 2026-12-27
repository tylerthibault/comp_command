"""Owner-local update flow; deliberately not registered as an MCP tool."""
import fcntl
import os
from pathlib import Path
import re
import shutil
import signal
import secrets
import subprocess
import sys
import tempfile
import threading
import tomllib

from . import __version__
from .core import Bridge, BridgeError, private_dir, require, within
from .jobs import Jobs, JOB_ID, environment

SOURCE = "https://github.com/tylerthibault/comp_command.git"
BRANCH = "main"
SHA = re.compile(r"[0-9a-f]{40}\Z")


def version_tuple(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", value),
            "Only stable numeric versions can be installed.")
    return tuple(map(int, value.split(".")))


def install_prefix():
    # A source checkout or arbitrary venv is not an installed release.
    # Never create or replace an unrelated environment.
    runtime = Path(sys.prefix).resolve()
    prefix = runtime.parent
    current = prefix / "current"
    require(runtime.name.startswith("runtime.") and current.is_symlink() and
            current.resolve(strict=True) == runtime and runtime.stat().st_uid == os.getuid(),
            "In-app updates require a CompCommand installation. Run the installer once.")
    private_dir(prefix)
    return prefix


def busy(config):
    jobs = Jobs(Bridge(config))
    return any(jobs._get(p.stem)["status"] in {"queued","running","cancelling"}
               for p in jobs.dir.glob("*.json") if JOB_ID.fullmatch(p.stem))


def git_env():
    env = environment()
    # No credentials, Git config rewrites, custom subprocess helpers or prompts.
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="0")
    return env


class Updates:
    def __init__(self, config):
        self.config = Path(config)
        self.lock = threading.RLock()
        self.state = "idle"
        self.message = "Check the official CompCommand repository for a newer release."
        self.version = self.commit = None
        self.stage = None
        self.closed = False
        self.restart = None
        self.log = ""

    def snapshot(self):
        with self.lock:
            return self.state, self.message, self.version, self.commit

    def _discard(self):
        if self.stage is not None:
            shutil.rmtree(self.stage, ignore_errors=True)
            self.stage = None

    def close(self):
        with self.lock:
            self.closed = True
            if self.state not in {"checking","installing"}:
                self._discard()

    def _clone(self, checkout):
        subprocess.run(["git","-c","protocol.file.allow=never","clone","--quiet",
                        "--depth","1","--single-branch","--branch",BRANCH,"--",
                        SOURCE,str(checkout)], env=git_env(), cwd=str(checkout.parent),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=120, check=True)
        return subprocess.check_output(["git","-C",str(checkout),"rev-parse","HEAD"],
                                       env=git_env(), timeout=10, text=True).strip()

    def _check(self):
        try:
            stage = Path(tempfile.mkdtemp(prefix="update-", dir=private_dir(self.config.parent/"updates")))
            with self.lock:
                self.stage = stage
            checkout = stage/"source"
            commit = self._clone(checkout)
            require(SHA.fullmatch(commit), "Invalid repository revision.")
            manifest = checkout/"pyproject.toml"
            require(manifest.is_file() and not manifest.is_symlink() and manifest.stat().st_size<=65536,
                    "Invalid release manifest.")
            project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
            require(project["name"] == "compcommand", "Unexpected project.")
            version = project["version"]
            with self.lock:
                self.version, self.commit = version, commit
                if version_tuple(version) <= version_tuple(__version__):
                    self.state, self.message = "current", "You already have the latest stable version."
                    self._discard()
                else:
                    self.state, self.message = "available", "Review this exact revision before installing."
        except Exception:
            with self.lock:
                self.state, self.message = "failed", "Could not check the official repository. Check your internet connection and try again."
                self._discard()
        finally:
            with self.lock:
                if self.closed: self._discard()

    def check(self):
        with self.lock:
            require(not self.closed and self.state not in {"checking","installing","installed","restarting"},
                    "An update is already underway or awaiting restart.")
            self._discard()
            self.state, self.message = "checking", "Checking the official repository…"
            self.version = self.commit = None
            self.log = ""
            threading.Thread(target=self._check, daemon=True).start()

    def _install(self, prefix, stage, version, commit):
        try:
            # Independent dashboard instances cannot install simultaneously.
            with (prefix/".update.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                require(install_prefix() == prefix and not busy(self.config),
                        "The runtime changed or a job is running. Try again later.")
                checkout = stage/"source"
                actual = subprocess.check_output(["git","-C",str(checkout),"rev-parse","HEAD"],
                                                  env=git_env(), timeout=10, text=True).strip()
                require(actual == commit, "Reviewed revision changed.")
                require(not subprocess.check_output(["git","-C",str(checkout),"status","--porcelain","--untracked-files=all"],
                                                     env=git_env(), timeout=10), "Reviewed source changed.")
                installer = checkout/"scripts/install.sh"
                require(installer.is_file() and not installer.is_symlink(), "Missing installer.")
                env = environment()
                env.update(PYTHON=sys.executable, COMPCOMMAND_INSTALL_DIR=str(prefix))
                # Installer stages the next runtime, runs the full suite and
                # smoke tests, then atomically swaps current. Existing config is untouched.
                previous = (prefix/"current").resolve(strict=True)
                try:
                    with (stage/"install.log").open("wb") as out:
                        proc = subprocess.Popen(["/bin/sh",str(installer)], cwd=str(checkout), env=env,
                                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                                start_new_session=True)
                        try:
                            require(proc.wait(timeout=1800) == 0, "Installer failed.")
                        except subprocess.TimeoutExpired:
                            # Stop the entire install group before rolling back.
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait()
                            raise
                    actual_version = subprocess.check_output([str(prefix/"current/bin/compcommand"),"--version"],
                                                             env=environment(), timeout=15, text=True).strip()
                    require(actual_version == version, "Installed version did not match reviewed version.")
                except Exception:
                    if (prefix/"current").resolve() != previous:
                        temp = prefix/(".rollback-"+secrets.token_hex(8))
                        temp.symlink_to(previous)
                        try: os.replace(temp,prefix/"current")
                        finally: temp.unlink(missing_ok=True)
                    raise
                finally:
                    output = stage/"install.log"
                    if output.is_file():
                        with output.open("rb") as f:
                            f.seek(max(0,output.stat().st_size-8192))
                            with self.lock: self.log = f.read(8192).decode("utf-8","replace")
            with self.lock:
                self.state, self.message = "installed", f"Version {version} installed; tests passed. Restart to use it."
        except Exception:
            with self.lock:
                self.state, self.message = "failed", "Installation failed. The updater did not confirm a new version; see the local output below."
        finally:
            with self.lock:
                self._discard()

    def install(self, commit):
        with self.lock:
            require(not self.closed and self.state == "available" and commit == self.commit and
                    self.stage is not None, "Check again and review the available revision.")
            prefix = install_prefix()
            require(not busy(self.config), "Finish active jobs before installing an update.")
            # The updater and runtime must be outside writable remote project roots.
            b = Bridge(self.config)
            require(not any(within(prefix, p) or within(p, prefix) or within(self.stage, p) for p,_ in b.roots.values()),
                    "Update storage cannot be inside an authorized workspace.")
            self.state, self.message = "installing", "Installing and testing. Keep CompCommand running; refresh for status."
            threading.Thread(target=self._install, args=(prefix,self.stage,self.version,self.commit),
                             daemon=True).start()

    def request_restart(self):
        with self.lock:
            require(self.state == "installed" and self.restart is not None,
                    "Start the new version using ccstart after closing the old sessions.")
            require(not busy(self.config), "Finish active jobs before restarting.")
            require(not self.closed, "Dashboard is closing.")
            self.state, self.message = "restarting", "Restarting the combined launcher."
            return self.restart
