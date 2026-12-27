"""Single owner-local launcher for dashboard and the configured tunnel."""
import signal
import threading

from .connection import connect, _on_term
from .dashboard import create_dashboard
from .dashboard_session import open_dashboard_browser


def start(config, client=None, profile="compcommand", reconnect=3, open_browser=True):
    # Keep tunnel execution on the main thread so keychain prompts, Ctrl+C
    # and signal handling behave the same as a regular connect command.
    with create_dashboard(config) as dashboard:
        worker = threading.Thread(target=dashboard.serve_forever, kwargs={"poll_interval": .2},
                                  name="compcommand-owner-dashboard", daemon=True)
        worker.start()
        main_thread = threading.current_thread() is threading.main_thread()
        old_term = signal.signal(signal.SIGTERM, _on_term) if main_thread else None
        try:
            open_dashboard_browser(dashboard, open_browser)
            print("Dashboard and secure tunnel share this session. Ctrl+C stops both.", flush=True)
            return connect(client, profile, reconnect)
        except KeyboardInterrupt:
            return 130
        finally:
            # shutdown() must run on a different thread than serve_forever().
            if main_thread:
                signal.signal(signal.SIGTERM, old_term)
            dashboard.shutdown()
            worker.join(timeout=5)
