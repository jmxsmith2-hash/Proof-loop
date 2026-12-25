"""The always-on server's guards (``proofloop printers serve``), and the unpack size limit."""

import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from proofloop.app.loop_server import create_app
from proofloop.app.serve_guard import home_address, protect
from proofloop.core import zips
from proofloop.loopfiles import threemf
from proofloop.monitor.service import App


@pytest.fixture
def served(tmp_path):
    app = App(tmp_path, connect=False)
    yield app
    app.shutdown()


def client(app, host="192.168.1.20:8484", ip="192.168.1.50"):
    return TestClient(protect(create_app(app), app), base_url=f"http://{host}", client=(ip, 50000))


@pytest.mark.parametrize("host", ["192.168.1.20:8484", "127.0.0.1", "[::1]:8484", "localhost:8484", "nas:8484",
                                  "printpc.local", "farm.tail1234.ts.net", "mybox.example.org"])
def test_addresses_on_your_network_are_served(host):
    assert home_address(host, {"mybox.example.org"})


@pytest.mark.parametrize("host", ["", "evil.example", "192.168.1.20.nip.io:8484", "localhost.evil.example",
                                  "[broken"])
def test_names_a_website_could_point_here_are_refused(host):
    assert not home_address(host, set())


def test_a_rebound_website_name_gets_nothing(served):
    assert client(served, host="evil.example:8484").get("/api/state").status_code == 403


def test_another_website_cannot_change_anything(served):
    c = client(served)
    for origin in ("https://evil.example", "null", "http://192.168.1.20:9999"):
        r = c.post("/api/restore", headers={"Origin": origin}, files={"file": ("b.zip", b"x")})
        assert r.status_code == 403
        assert "ProofLoop's own page" in r.json()["detail"]
    r = client(served, ip="127.0.0.1").post("/api/restore", files={"file": ("b.zip", b"x")},
                                            headers={"Origin": "http://192.168.1.20:8484"})
    assert r.status_code == 422  # ProofLoop's own page gets through to the file check


def test_a_backup_does_not_leave_for_another_computer_without_a_token(served):
    assert client(served).get("/api/backup").status_code == 403
    assert client(served).post("/api/restore", files={"file": ("b.zip", b"x")}).status_code == 403
    assert client(served, ip="127.0.0.1").get("/api/backup").status_code == 200


def test_a_token_opens_it_and_a_wrong_one_does_not(served):
    served.settings.app_token = "right-token"
    c = client(served, host="farm.example.org")
    assert c.get("/api/backup").status_code == 401
    assert c.get("/api/backup", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/api/backup", headers={"Authorization": "Bearer right-token"}).status_code == 200
    assert c.get("/api/backup", params={"token": "right-token"}).status_code == 200


def test_the_pages_cannot_be_framed(served):
    assert client(served).get("/").headers["x-frame-options"] == "DENY"


def test_a_file_that_unpacks_too_far_is_not_opened(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Metadata/plate_1.gcode", "G1 X1\n" * 1000)
    monkeypatch.setattr(zips, "MAX_UNPACKED", 1000)
    with pytest.raises(threemf.PlateFileError, match="more than 2 GB"):
        threemf.loads(buf.getvalue())
