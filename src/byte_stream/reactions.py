"""Emotes: pictures that float up over the movie on both screens."""

import random
from pathlib import Path

from PySide6.QtCore import QEasingCurve, QPoint, Qt, QVariantAnimation
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QWidget

# The names go over the network and are also the names of the files.
EMOTES = {
    "laugh": "Laughing", "love": "Love it", "wow": "Wow", "cry": "Crying",
    "scared": "Scared", "angry": "Angry", "fire": "Fire", "clap": "Clapping",
}
GAP = 0.1  # seconds between two, so that nobody can flood the connection
MOST = 24  # on screen at once
SIZE = 72
TIME = 2600  # milliseconds on screen


def picture(name: str) -> QPixmap:
    return QPixmap(str(Path(__file__).with_name("emotes") / f"{name}.png"))


class Emote(QWidget):
    """One of them on its way up. It removes itself."""

    def __init__(self, page: QWidget, name: str, mine: bool):
        super().__init__(page)
        self.name, self.mine = name, mine
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.resize(SIZE, SIZE)
        self._picture = picture(name)
        self._opacity = 1.0
        # Your own rise on the right and your friend's on the left.
        edge = random.randint(24, 150)
        self._start = QPoint(page.width() - edge - SIZE if mine else edge, page.height() - 110 - SIZE)
        self._way = min(300, page.height() // 2)
        self._rise = QVariantAnimation(self, startValue=0.0, endValue=1.0, duration=TIME)
        self._rise.setEasingCurve(QEasingCurve.OutQuad)
        self._rise.valueChanged.connect(self._move)
        self._rise.finished.connect(self.deleteLater)
        self._move(0.0)
        self.show()
        self._rise.start()

    def _move(self, part: float) -> None:
        self._opacity = min(1.0, (1 - part) * 4)
        self.move(self._start - QPoint(0, round(part * self._way)))
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.setOpacity(self._opacity)
        painter.drawPixmap(self.rect(), self._picture)
