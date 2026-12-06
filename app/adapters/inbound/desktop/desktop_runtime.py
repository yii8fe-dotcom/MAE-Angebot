"""Own one local server and one Windows file lock for each desktop profile."""

import asyncio
import http.cookiejar
import json
import logging
import logging.handlers
import os
import re
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

from app.adapters.inbound.api.desktop_bridge import DesktopBridge, active_work
from app.adapters.inbound.desktop.desktop_browser import DesktopBrowser
from app.adapters.inbound.desktop.desktop_settings import SettingsStore
from app.infrastructure.paths import resource_root

# Settings a Windows account may carry for other GitHub tools. The Copilot
# runtime reads some of them (GH_HOST/COPILOT_GH_HOST next to its token check),
# so one account could send MAE's token to another host or use another library.
_FOREIGN_GITHUB_ENVIRONMENT = (
    "GH_HOST",
    "COPILOT_GH_HOST",
    "GITHUB_SERVER_URL",
    "GITHUB_API_URL",
    "COPILOT_API_URL",
    "COPILOT_DEBUG_GITHUB_API_URL",
    "COPILOT_RUNTIME_PROVIDER_LIB",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


def drop_foreign_github_environment() -> list[str]:
    """Remove other tools' GitHub hosts and credentials; return only their names."""
    removed = [
        key
        for key in tuple(os.environ)
        if key.upper() in _FOREIGN_GITHUB_ENVIRONMENT
        or (key.upper().startswith(("COPILOT_", "GITHUB_COPILOT_")) and "TOKEN" in key.upper())
    ]
    for key in removed:
        os.environ.pop(key, None)
    return sorted(removed)


def prepare(profile: Path):
    profile.mkdir(parents=True, exist_ok=True)
    removed = drop_foreign_github_environment()
    from app.adapters.outbound.copilot.connection_trace import remember_dropped_environment

    remember_dropped_environment(removed)
    if removed:
        logging.getLogger(__name__).info(
            "Nicht übernommene GitHub-Umgebungsvariablen dieses Windows-Kontos: %s",
            ", ".join(removed),
        )
    os.environ["MAE_DATA_DIR"] = str(profile / "data")
    if getattr(sys, "frozen", False):
        os.environ["COPILOT_CLI_PATH"] = str(
            resource_root() / "copilot-runtime" / "copilot-runtime.exe"
        )
        os.environ["COPILOT_SKIP_CLI_DOWNLOAD"] = "1"
        os.environ.pop("COPILOT_SDK_DEFAULT_CONNECTION", None)
    # Only this Windows application's explicitly saved credentials are used.
    SettingsStore(profile).apply()


class InstanceLock:
    def __init__(self, profile: Path):
        self.profile = profile
        self.file = None
        self.mutex = None
        self.state = profile / "instance.json"
        # Release reported by an already running instance (None if it predates that).
        self.existing_release = None

    def acquire(self) -> bool:
        import msvcrt

        self.profile.mkdir(parents=True, exist_ok=True)
        self.file = (self.profile / "instance.lock").open("a+b")
        if self.file.tell() == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            import ctypes

            self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self.kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            self.kernel.CreateMutexW.restype = ctypes.c_void_p
            self.kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            self.kernel.CloseHandle.restype = ctypes.c_bool
            self.mutex = self.kernel.CreateMutexW(None, False, "Local\\MAE-Agent-Desktop")
            return True
        except OSError:
            self.file.close()
            self.file = None
            if self.mutex:
                self.kernel.CloseHandle(self.mutex)
                self.mutex = None
            return False

    def existing_url(self, timeout=20) -> str:
        deadline = time.monotonic() + timeout
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.monotonic() < deadline:
            try:
                state = json.loads(self.state.read_text(encoding="utf-8"))
                port = int(state["port"])
                if not 1024 <= port <= 65535 or not re.fullmatch(
                    r"[A-Za-z0-9_-]{43}", state["key"]
                ):
                    raise ValueError("Invalid instance state")
                with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
                    health = json.load(response)
                if health.get("desktop_instance") == state["instance_id"]:
                    release = health.get("release")
                    self.existing_release = release if isinstance(release, str) else None
                    return f"http://127.0.0.1:{port}/desktop/open/{state['key']}"
            except (OSError, ValueError, KeyError, TypeError):
                pass
            time.sleep(0.2)
        raise ValueError("MAE Agent wird bereits gestartet. Bitte kurz warten und erneut öffnen.")

    def publish(self, bridge: DesktopBridge):
        temporary = self.state.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "port": bridge.port,
                    "key": bridge.secret,
                    "instance_id": bridge.instance_id,
                }
            ),
            encoding="utf-8",
        )
        os.replace(temporary, self.state)

    def open_existing(self):
        url = self.existing_url()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        with opener.open(url, timeout=5):
            pass
        base = url.split("/desktop/open/", 1)[0]
        request = urllib.request.Request(
            base + "/api/desktop/action/open-browser", data=b"", method="POST"
        )
        with opener.open(request, timeout=5):
            pass

    def close(self):
        if self.file:
            import msvcrt

            self.state.unlink(missing_ok=True)
            self.file.seek(0)
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            self.file.close()
            self.file = None
            if self.mutex:
                self.kernel.CloseHandle(self.mutex)
                self.mutex = None


class SafeFormatter(logging.Formatter):
    def format(self, record):
        text = super().format(record)
        return re.sub(r"(?:github_pat_|gho_|ghu_|ghp_)[A-Za-z0-9_]+", "[ZUGANG ENTFERNT]", text)


def configure_logging(profile: Path):
    directory = profile / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        directory / "mae-agent.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(SafeFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(handlers=[handler], level=logging.INFO, force=True)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True


class DesktopServer:
    def __init__(self, profile: Path):
        import uvicorn

        from app.main import app

        self.settings = SettingsStore(profile)
        self.browser = DesktopBrowser(profile)
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(128)
        self.bridge = DesktopBridge(self.settings, self.socket.getsockname()[1])
        self.app = app
        app.state.desktop = self.bridge
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.bridge.port,
                access_log=False,
                log_config=None,
                loop="asyncio",
                http="h11",
                ws="none",
                timeout_graceful_shutdown=20,
            )
        )
        self.thread = threading.Thread(target=self._serve, name="MAE-Server")
        self.error = None
        self.stopping = False
        self.loop = None
        self.connection_check = None

    def _serve(self):
        async def serve():
            self.loop = asyncio.get_running_loop()
            await self.server.serve(sockets=[self.socket])

        try:
            asyncio.run(serve())
        except BaseException as exc:
            self.error = exc
            logging.getLogger(__name__).exception(
                "Der lokale Dienst konnte nicht ausgeführt werden."
            )
        finally:
            self.socket.close()

    def start(self):
        self.thread.start()

    @property
    def ready(self):
        return self.server.started and self.thread.is_alive() and not self.stopping

    def open_browser(self):
        self.browser.open(self.bridge.launch_url)

    def busy(self):
        return self.ready and active_work(self.app)

    def configure(self, token, url, model):
        with self.app.state.store.lock:
            if self.busy() or self.connection_check and not self.connection_check.done():
                raise ValueError("Bitte die laufende Analyse oder Chatantwort zuerst beenden.")
            self.settings.save(token, url, model)
            self.settings.apply()

    def check_connection(self):
        from app.adapters.outbound.copilot.copilot_adapter import check_connection

        self.connection_check = asyncio.run_coroutine_threadsafe(
            check_connection("settings_window"), self.loop
        )
        return self.connection_check

    def stop(self):
        self.stopping = True
        self.bridge.stop_state = "stopping"
        if self.connection_check:
            self.connection_check.cancel()
        self.server.should_exit = True
