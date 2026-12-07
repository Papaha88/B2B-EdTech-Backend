"""Render structured speaker turns as a UTF-8 transcript."""

from typing import NotRequired, TypedDict


class Turn(TypedDict):
    start: float
    end: float
    speaker: str | None
    text: str


class Transcript(TypedDict):
    language: str
    segments: list[Turn]
    diarized: NotRequired[bool]


def timestamp(seconds: float) -> str:
    hours, remainder = divmod(int(seconds), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_txt(transcript: Transcript) -> str:
    speakers: dict[str, int] = {}
    blocks = []
    for turn in transcript["segments"]:
        interval = f"[{timestamp(turn['start'])} – {timestamp(turn['end'])}]"
        if not transcript.get("diarized", True):
            blocks.append(f"{interval}\n{turn['text']}")
            continue
        speaker = turn["speaker"]
        label = "Спикер не определён"
        if speaker is not None:
            label = f"Спикер {speakers.setdefault(speaker, len(speakers) + 1)}"
        blocks.append(f"{interval} {label}:\n{turn['text']}")
    return "\n\n".join(blocks) + "\n"
