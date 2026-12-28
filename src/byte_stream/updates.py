"""Finds a newer version, and swaps the installed app for it when asked.

The public download repository has latest.json, which names the newest version,
its zip and the zip's checksum. The zip's own install.sh does the installing.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxyFactory, QNetworkReply, QNetworkRequest

from . import __version__
from .guest import cache_folder
from .network import log

SOURCE = "https://raw.githubusercontent.com/Shrimp0927/byte-stream-download/main/"
CHECK_AGAIN = 5 * 60_000  # milliseconds
BIGGEST = 200_000_000
FAILED = "The update didn't work, so you still have the version you had. Try again later."


def newer(version: str, than: str = __version__) -> bool:
    return [int(n) for n in version.split(".")] > [int(n) for n in than.split(".")]


def installed() -> bool:
    """Whether install.sh put this copy here, rather than a developer."""
    return Path(sys.prefix).parts[-3:] == ("byte-stream-app", "tools", "byte-stream")


class Updates(QObject):
    available = Signal(str)  # a version
    status = Signal(str)  # what is going on now
    failed = Signal(str)
    installed = Signal()  # the new version is in place: time to reopen

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        QNetworkProxyFactory.setUseSystemConfiguration(True)
        self._web = QNetworkAccessManager(self)
        self._reply: QNetworkReply | None = None  # one at a time
        self._then = self._otherwise = None
        self._latest: dict = {}
        self._installer: subprocess.Popen | None = None
        self._folder = cache_folder() / "update"
        self._timer = QTimer(self, interval=300)
        self._timer.timeout.connect(self._look_at_installer)
        self._again = QTimer(self, interval=CHECK_AGAIN)
        self._again.timeout.connect(self.check)

    def check(self) -> None:
        """Looks now, and every few minutes until there is something. GitHub
        shows a new version up to five minutes late."""
        self._again.start()
        if self._latest or self._reply:
            return
        self._get("latest.json", self._compare, lambda why: log(f"Couldn't check for updates: {why}"))

    def start(self) -> None:
        self.status.emit("Downloading the update…")
        self._get(self._latest["file"], self._install, self._fail)

    # Nothing here may form a loop of references with the reply. Python would
    # clean that up later from any thread, and Qt crashes when it's the wrong one.

    def _get(self, name: str, then, otherwise) -> None:
        self._then, self._otherwise = then, otherwise
        request = QNetworkRequest(QUrl(SOURCE + name))
        request.setTransferTimeout(30_000)  # without any news
        self._reply = self._web.get(request)
        self._reply.downloadProgress.connect(self._progress)
        self._reply.finished.connect(self._finished)

    def _progress(self, done: int, total: int) -> None:
        if done > BIGGEST:
            self._reply.abort()
        elif self._latest and total > 0:
            self.status.emit(f"Downloading the update… {done * 100 // total}%")

    def _finished(self) -> None:
        reply, self._reply = self._reply, None
        reply.deleteLater()
        if reply.error() != QNetworkReply.NoError:
            self._otherwise(reply.errorString())
            return
        try:
            self._then(bytes(reply.readAll()))
        except Exception as error:
            self._otherwise(f"{type(error).__name__} {error}")

    def _compare(self, data: bytes) -> None:
        latest = json.loads(data)
        if not re.fullmatch(r"download/[\w.-]+\.zip", latest["file"]) or not re.fullmatch(r"\d+(\.\d+)+", latest["version"]):
            raise ValueError("Unexpected answer")
        if newer(latest["version"]):
            self._latest = latest
            self.available.emit(latest["version"])

    def _install(self, data: bytes) -> None:
        if hashlib.sha256(data).hexdigest() != self._latest["sha256"]:
            raise ValueError("The download is damaged")
        self.status.emit("Installing the update. This can take a few minutes…")
        shutil.rmtree(self._folder, ignore_errors=True)
        self._folder.mkdir(parents=True)
        package = self._folder / "ByteStream.zip"
        package.write_bytes(data)
        with zipfile.ZipFile(package) as zipped:
            zipped.extractall(self._folder)
        # In a session of its own, so that closing the window doesn't cut it off halfway.
        with open(self._folder / "log", "wb") as output:
            self._installer = subprocess.Popen(
                ["bash", str(self._folder / "ByteStream/install.sh")], cwd=self._folder,
                env={**os.environ, "BYTE_STREAM_UPDATING": "1"},
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        self._timer.start()

    def _look_at_installer(self) -> None:
        code = self._installer.poll()
        if code is None:
            return
        self._timer.stop()
        if code:
            self._fail((self._folder / "log").read_text(errors="replace")[-2000:])
            return
        shutil.rmtree(self._folder, ignore_errors=True)
        self.installed.emit()

    def _fail(self, why: str) -> None:
        log(f"The update failed: {why}")
        self.failed.emit(FAILED)


def reopen() -> None:
    """Opens the app again as soon as this copy of it is gone."""
    if sys.platform == "darwin":
        command = ["open", str(Path.home() / "Applications/Byte Stream.app")]
    else:
        command = [sys.executable, "-I", "-m", "byte_stream.app"]
    wait = 'while kill -0 "$0" 2>/dev/null; do sleep 0.2; done; exec "$@"'
    subprocess.Popen(["/bin/sh", "-c", wait, str(os.getpid()), *command], cwd=Path.home(), start_new_session=True)
