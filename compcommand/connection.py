"""Owner-local launcher for the official tunnel client. No remote setup or key access."""
import getpass
import os
from pathlib import Path
import signal
import subprocess
import threading
import sys
import time

from .core import BridgeError, require, NAME
from .jobs import environment

# Existing installations used the first service. Retain the other as a
# compatibility fallback; an explicitly supplied runtime env wins.
KEY_SERVICE = 'CompCommand Tunnel Key'
LEGACY_KEY_SERVICE = 'CompCommand Runtime'


def _key():
    existing = os.environ.get('CONTROL_PLANE_API_KEY')
    if existing:
        return existing
    if sys.platform == 'darwin':
        for service in (KEY_SERVICE, LEGACY_KEY_SERVICE):
            try:
                response = subprocess.run(['/usr/bin/security', 'find-generic-password',
                                          '-a', os.environ.get('USER') or getpass.getuser(),
                                          '-s', service, '-w'], capture_output=True,
                                          text=True, timeout=120, check=False)
                if response.returncode == 0 and response.stdout.strip():
                    return response.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
    return getpass.getpass('Runtime API key (hidden): ').strip()


def _stop_child(proc):
    # The official tunnel may launch a local stdio child. Stop the process
    # group we created, not arbitrary matching processes on the owner's Mac.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    # Reap any remaining processes in the session, including a grandchild
    # that ignored TERM after the main tunnel process already exited.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _run_client(args, *, env, timeout=None):
    proc = subprocess.Popen(args, env=env, start_new_session=True)
    try:
        return subprocess.CompletedProcess(args, proc.wait(timeout=timeout))
    except (KeyboardInterrupt, subprocess.TimeoutExpired):
        _stop_child(proc)
        raise


def _on_term(signum, frame):
    raise KeyboardInterrupt


def connect(client=None, profile='compcommand', reconnect=3):
    """Run only a locally configured tunnel; never create or enroll a tunnel."""
    require(NAME.fullmatch(profile) and type(reconnect) is int and 0 <= reconnect <= 5,
            'Invalid profile or retry count (0–5).')
    path = Path(client or Path.home()/'.local/bin/tunnel-client').expanduser()
    require(path.is_absolute() and path.is_file() and os.access(path, os.X_OK),
            'Install the official tunnel client first, or select its absolute executable path.')
    print('\033[38;5;51m',end='')
    print(r"""
    ______ ____  __  ___ ____
   / ____// __ \/  |/  // __ \
  / /    / / / / /|_/ // /_/ /
 / /___ / /_/ / /  / // ____/
 \____/ \____/_/  /_//_/
""",end='')
    print('\033[38;5;141m',end='')
    print(r"""    ______ ____  __  ___ __  ___ ___     _   __ ____
   / ____// __ \/  |/  //  |/  //   |   / | / // __ \
  / /    / / / / /|_/ // /|_/ // /| |  /  |/ // / / /
 / /___ / /_/ / /  / // /  / // ___ | / /|  // /_/ /
 \____/ \____/_/  /_//_/  /_//_/  |_|/_/ |_//_____/
""",end='')
    print('\033[0m  PRIVATE DEVELOPMENT BRIDGE  //  Your machine. Your rules.\n',flush=True)
    key = _key()
    require(bool(key) and '\x00' not in key and '\n' not in key, 'A runtime API key is required.')
    env = environment()
    env['CONTROL_PLANE_API_KEY'] = key
    base = [str(path)]
    flags = ['--profile', profile, '--health.listen-addr', '127.0.0.1:0']
    print('  Checking tunnel configuration...', flush=True)
    # When a terminal sends Ctrl+C only our parent process receives it,
    # because the official client owns a separate group. SIGTERM must also
    # unwind the child and dashboard rather than leaving them running.
    main_thread = threading.current_thread() is threading.main_thread()
    old_term = signal.signal(signal.SIGTERM, _on_term) if main_thread else None
    try:
        check = _run_client(base+['doctor']+flags+['--explain'], env=env, timeout=120)
        if check.returncode:
            raise BridgeError('Tunnel doctor failed. Review the local output; no reconnection attempted.')
        for attempt in range(reconnect+1):
            start=time.monotonic()
            print('  [CONNECT] Starting secure tunnel.', flush=True)
            result = _run_client(base+['run']+flags, env=env)
            elapsed = time.monotonic()-start
            # Respect normal exits and stop signals. Avoid looping on invalid keys or startup failure.
            if result.returncode == 0 or result.returncode < 0 or elapsed < 30 or attempt == reconnect:
                return max(0, result.returncode) if result.returncode >= 0 else 128-result.returncode
            wait=min(5*(2**attempt),30)
            print(f'  Tunnel exited after {elapsed:.0f}s; retrying in {wait}s ({attempt+1}/{reconnect}).', flush=True)
            time.sleep(wait)
    except KeyboardInterrupt:
        print('\n  [STOP] Tunnel stopped.', flush=True)
        return 130
    except subprocess.TimeoutExpired as e:
        raise BridgeError('Tunnel health check timed out; inspect locally.') from e
    except OSError as e:
        raise BridgeError('Unable to launch the local tunnel client.') from e
    finally:
        if main_thread:
            signal.signal(signal.SIGTERM, old_term)
        env.pop('CONTROL_PLANE_API_KEY', None)
