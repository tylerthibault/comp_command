"""Single owner-local launcher for dashboard and the configured tunnel."""
import os
from pathlib import Path
import signal
import threading

from .connection import connect, _on_term
from .dashboard import create_dashboard
from .dashboard_session import open_dashboard_browser


def start(config, client=None, profile="compcommand", reconnect=3, open_browser=True):
    # Keep tunnel execution on the main thread so keychain prompts, Ctrl+C
    # and signal handling behave the same as a regular connect command.
    restarting = threading.Event()
    with create_dashboard(config) as dashboard:
        def request_restart():
            restarting.set()
            os.kill(os.getpid(), signal.SIGTERM)
        dashboard.updates.restart = request_restart
        worker = threading.Thread(target=dashboard.serve_forever, kwargs={"poll_interval": .2},
                                  name="compcommand-owner-dashboard", daemon=True)
        worker.start()
        main_thread = threading.current_thread() is threading.main_thread()
        old_term = signal.signal(signal.SIGTERM, _on_term) if main_thread else None
        try:
            open_dashboard_browser(dashboard, open_browser)
            print("Dashboard and secure tunnel share this session. Ctrl+C stops both.", flush=True)
            result = connect(client, profile, reconnect)
        except KeyboardInterrupt:
            result = 130
        finally:
            # shutdown() must run on a different thread than serve_forever().
            if main_thread:
                signal.signal(signal.SIGTERM, old_term)
            dashboard.shutdown()
            worker.join(timeout=5)
    if restarting.is_set():
        # sys.prefix still names the old runtime after the atomic swap.
        # Resolve the fixed current executable from its known installed parent.
        import sys
        runtime = Path(sys.prefix).resolve()
        executable = runtime.parent / "current/bin/compcommand"
        args = [str(executable),"--config",str(config),"start","--profile",profile,"--reconnect",str(reconnect)]
        if client is not None: args += ["--client",str(client)]
        if not open_browser: args.append("--no-browser")
        os.execv(str(executable),args)
    return result
