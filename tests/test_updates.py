"""The app finds, checks and installs a newer version. No internet needed."""

import functools
import hashlib
import http.server
import io
import json
import threading
import time
import zipfile

import pytest
from PySide6.QtWidgets import QApplication

from byte_stream import updates


def package(script):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as zipped:
        zipped.writestr("ByteStream/install.sh", script)
    return data.getvalue()


@pytest.fixture
def shelf(tmp_path, monkeypatch):
    """Offers a version whose installer is `script`."""
    app = QApplication.instance() or QApplication([])
    site = tmp_path / "site"
    (site / "download").mkdir(parents=True)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=site)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(updates, "SOURCE", f"http://127.0.0.1:{server.server_port}/")
    monkeypatch.setattr(updates, "cache_folder", lambda: tmp_path / "cache")

    def offer(version="99.0", script="exit 0", **changes):
        data = package(script)
        (site / "download/new.zip").write_bytes(data)
        latest = {"version": version, "file": "download/new.zip", "sha256": hashlib.sha256(data).hexdigest()}
        (site / "latest.json").write_text(json.dumps({**latest, **changes}))
        found, news = updates.Updates(), []
        found.available.connect(lambda v: news.append(("available", v)))
        found.failed.connect(lambda text: news.append(("failed", text)))
        found.installed.connect(lambda: news.append(("installed", None)))
        return found, news

    def wait(news, count, seconds=10):
        end = time.time() + seconds
        while len(news) < count and time.time() < end:
            app.processEvents()
            time.sleep(0.01)
        return news

    yield offer, wait
    server.shutdown()


def test_versions_compare_as_numbers():
    assert updates.newer("0.10.0", "0.9.3") and not updates.newer("0.9.3", "0.9.3") and not updates.newer("0.9", "0.10")


def test_a_newer_version_is_installed(shelf, tmp_path):
    offer, wait = shelf
    found, news = offer(script=f'echo "$BYTE_STREAM_UPDATING" > "{tmp_path}/ran"')
    found.check()
    assert wait(news, 1) == [("available", "99.0")]
    found.start()
    assert wait(news, 2)[1] == ("installed", None)
    assert (tmp_path / "ran").read_text() == "1\n"
    assert not (tmp_path / "cache/update").exists()


@pytest.mark.parametrize("changes", [
    {"version": updates.__version__}, {"version": "0.0.1"}, {"version": "new"},
    {"file": "../secret.zip"}, {"file": "https://example.com/new.zip"},
])
def test_nothing_is_offered(shelf, changes):
    offer, wait = shelf
    found, news = offer(**changes)
    found.check()
    assert wait(news, 1, 0.7) == []


def test_a_damaged_download_never_runs(shelf, tmp_path):
    offer, wait = shelf
    found, news = offer(script=f'touch "{tmp_path}/ran"', sha256="0" * 64)
    found.check(), wait(news, 1)
    found.start()
    assert wait(news, 2)[1][0] == "failed"
    assert not (tmp_path / "ran").exists()


def test_a_failed_install_is_reported(shelf):
    offer, wait = shelf
    found, news = offer(script="echo no space; exit 1")
    found.check(), wait(news, 1)
    found.start()
    assert wait(news, 2)[1] == ("failed", updates.FAILED)


def test_it_looks_again_until_there_is_something(shelf, tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "CHECK_AGAIN", 200)
    offer, wait = shelf
    found, news = offer(version=updates.__version__)
    found.check()
    assert wait(news, 1, 0.5) == []
    latest = tmp_path / "site/latest.json"
    latest.write_text(latest.read_text().replace(updates.__version__, "99.0"))
    assert wait(news, 1, 3) == [("available", "99.0")]
    assert len(wait(news, 2, 0.6)) == 1  # said once
