import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.adapters.outbound.persistence.store import ProjectStore
from app.adapters.outbound.reporting.exports import catalog_workbook
from app.application.workflow.demo import create_demo
from app.bootstrap import wire

# Tests use the production composition root; individual tests replace provider methods.
wire()


@pytest.fixture(autouse=True)
def no_machine_network_checks(monkeypatch):
    """Tests never evaluate this computer's proxy script, probe GitHub or keep check logs."""
    from app.adapters.outbound.copilot import connection_trace, system_proxy

    async def no_probes(token, proxy):
        return None

    monkeypatch.setattr(system_proxy, "_settings_or_none", lambda: None)
    monkeypatch.setattr(
        system_proxy, "direct_reachable", lambda host, port=443, timeout=3: (True, "Test")
    )
    monkeypatch.setattr(
        system_proxy,
        "proxy_reaches",
        lambda proxy, host, port=443, timeout=4, patience=8: (True, "Test"),
    )
    monkeypatch.setattr(system_proxy, "listening_ports", lambda programs, beside=None: [])
    monkeypatch.setattr(connection_trace, "github_probes", no_probes)
    monkeypatch.setattr(connection_trace, "_store_path", lambda: None)
    system_proxy.clear_cache()


@pytest.fixture
def scan_pdf():
    pages = []
    for number in (1, 2):
        image = Image.new("RGB", (600, 800), "white")
        draw = ImageDraw.Draw(image)
        draw.text((40, 40), f"MAE TEST SCAN - Seite {number}", fill="black", font_size=24)
        draw.text((40, 110), "Die Taktzeit ist 28 Sekunden.", fill="black", font_size=22)
        pages.append(image)
    output = io.BytesIO()
    pages[0].save(output, format="PDF", save_all=True, append_images=pages[1:], resolution=72)
    for image in pages:
        image.close()
    return output.getvalue()


@pytest.fixture
def catalog_bytes():
    return catalog_workbook(create_demo())


# The application trusts loopback hosts only; TestClient's default "testserver" is rejected.
LOCAL_BASE_URL = "http://127.0.0.1"


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "open_store", lambda: ProjectStore(tmp_path))
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("MAE_DEV_ORIGINS", raising=False)
    with TestClient(main.app, base_url=LOCAL_BASE_URL) as http:
        yield http
