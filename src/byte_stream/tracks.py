"""Which languages and subtitles a movie has, and what to call them."""

import re
from collections import Counter
from dataclasses import dataclass

import av
from PySide6.QtCore import QLocale

LONGEST = 60  # letters of a name in the menu


@dataclass(frozen=True)
class Tracks:
    audio: tuple[str, ...] = ()
    default: int = 0  # the audio track that plays if nobody chooses
    subtitles: tuple[str, ...] = ()
    pictures: frozenset[int] = frozenset()  # subtitles that are images, which we can't show


def read(source) -> Tracks:
    """`source` is a path or an open file."""
    with av.open(source) as movie:
        audio, subtitles = movie.streams.audio, movie.streams.subtitles
        return Tracks(
            names(audio),
            default_audio(movie),
            names(subtitles),
            frozenset(n for n, stream in enumerate(subtitles) if not is_text(stream)),
        )


def default_audio(movie) -> int:
    marked = (n for n, stream in enumerate(movie.streams.audio) if stream.disposition & av.stream.Disposition.default)
    return next(marked, 0)


def is_text(stream) -> bool:
    return bool(stream.codec_context and stream.codec_context.codec.text_sub)


def names(streams) -> tuple[str, ...]:
    found = []
    for number, stream in enumerate(streams, 1):
        title = stream.metadata.get("title") or stream.metadata.get("name") or ""
        forced = bool(stream.disposition & av.stream.Disposition.forced)
        found.append(name(number, stream.metadata.get("language", ""), title, forced))
    count = Counter(found)
    return tuple(f"{text} ({n})" if count[text] > 1 else text for n, text in enumerate(found, 1))


def name(number: int, code: str, title: str = "", forced: bool = False) -> str:
    title = " ".join(title.split())
    language = QLocale.codeToLanguage(code)
    known = "" if language in (QLocale.AnyLanguage, QLocale.C) else QLocale.languageToString(language)
    if known and title and known.lower() not in title.lower():
        text = f"{known}: {title}"
    else:
        text = title or known or f"Track {number}"
    if len(text) > LONGEST:
        text = text[: LONGEST - 1] + "…"
    return f"{text} (forced)" if forced and "forced" not in text.lower() else text


def plain(text: str) -> str:
    """The words of a subtitle, without the codes that say how they should look."""
    lines = []
    for line in re.sub(r"\\[Nn]", "\n", text).splitlines():
        if not re.search(r"\{[^}]*\\p[1-9]", line):  # those are drawings
            lines.append(re.sub(r"\{[^}]*\}", "", line).replace(r"\h", " ").strip())
    return "\n".join(line for line in lines if line)
