"""Owner-local launcher for the official tunnel client. No remote setup or key access."""
import getpass
import os
from pathlib import Path
import subprocess
import sys
import time

from .core import BridgeError, require, NAME
from .jobs import environment

KEY_SERVICE = 'CompCommand Runtime'


def _key():
    existing = os.environ.get('CONTROL_PLANE_API_KEY')
    if existing:
        return existing
    if sys.platform == 'darwin':
        try:
            response = subprocess.run(['/usr/bin/security', 'find-generic-password',
                                      '-a', os.environ.get('USER') or getpass.getuser(),
                                      '-s', KEY_SERVICE, '-w'], capture_output=True,
                                      text=True, timeout=120, check=False)
            if response.returncode == 0 and response.stdout.strip():
                return response.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return getpass.getpass('Runtime API key (hidden): ').strip()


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
    try:
        check = subprocess.run(base+['doctor']+flags+['--explain'], env=env, timeout=120)
        if check.returncode:
            raise BridgeError('Tunnel doctor failed. Review the local output; no reconnection attempted.')
        for attempt in range(reconnect+1):
            start=time.monotonic()
            print('  [CONNECT] Starting secure tunnel.', flush=True)
            result = subprocess.run(base+['run']+flags, env=env)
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
        env.pop('CONTROL_PLANE_API_KEY', None)
