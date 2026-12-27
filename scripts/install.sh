#!/bin/sh
# Explicitly run this from a reviewed checkout. No sudo, no listener, no launch agent.
set -eu
umask 077
here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
python=${PYTHON:-python3}
"$python" -c 'import sys; assert sys.version_info >= (3,11), "Python 3.11+ required"'
prefix=${COMPCOMMAND_INSTALL_DIR:-"$HOME/.local/share/compcommand"}
mkdir -p "$prefix"
chmod 700 "$prefix"
# Stage the venv so a failed build/test never replaces a working runtime.
new=$(mktemp -d "$prefix/runtime.XXXXXXXX")
cleanup() { if [ "${success:-0}" != 1 ]; then rm -rf -- "$new"; fi; }
trap cleanup EXIT
"$python" -m venv "$new"
"$new/bin/python" -m pip install --disable-pip-version-check "$here"
(
    cd "$here"
    "$new/bin/python" -m unittest discover -s tests -v
)
"$new/bin/compcommand" --version
"$new/bin/python" "$here/scripts/smoke_installed.py" "$new/bin/compcommand"
# Keep previous version for manual rollback; update the symlink atomically.
CURRENT="$prefix/current" NEW="$new" "$new/bin/python" - <<'PY'
import os, pathlib
p=pathlib.Path(os.environ["CURRENT"]); n=pathlib.Path(os.environ["NEW"])
tmp=p.with_name(".current-"+n.name)
if p.exists() and not p.is_symlink():
    raise SystemExit("Refusing to replace a real directory at current.")
tmp.symlink_to(n)
try: os.replace(tmp,p)
finally: tmp.unlink(missing_ok=True)
PY
success=1
# Offer a single combined launcher without replacing an existing command/alias.
launcher="$HOME/.local/bin/ccstart"
if [ -z "${COMPCOMMAND_INSTALL_DIR:-}" ] && mkdir -p "$HOME/.local/bin"; then
    if [ ! -e "$launcher" ] && [ ! -L "$launcher" ]; then
        ln -s "$prefix/current/bin/ccstart" "$launcher" || printf 'Could not create optional ccstart shortcut.\n'
    fi
fi
printf 'Combined launcher: %s/current/bin/ccstart (or ccstart when ~/.local/bin is on PATH)\n' "$prefix"
printf '\nCompCommand is installed and its test suite passed.\n'
printf 'Executable: %s/current/bin/compcommand\n' "$prefix"
printf 'Nothing is running or connected. Review README.md for setup.\n'
