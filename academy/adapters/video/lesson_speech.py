"""Batch-only speech decoder. Every external process receives a local file and fixed arguments."""

import json
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path("/opt/academy-captions")
PART_SECONDS = 600
MAX_SECONDS = 4 * 3600
MAX_CUES = 6000
QUESTION = re.compile(r"(?:^|[\s,])(?:문제\s*)?([1-9][0-9]{0,2})\s*번(?:\s|문제|을|이|은|입니다|[.,?!]|$)")


def collect(rows, *, offset, end, cues):
    if not isinstance(rows, list):
        raise ValueError("unexpected_transcription")
    previous = cues[-1]["end"] if cues else 0
    for segment in rows:
        text = " ".join(segment["text"].split())
        if not text or text in ("[BLANK_AUDIO]", "[음악]", "(음악)"):
            continue
        a, b = segment["offsets"]["from"], segment["offsets"]["to"]
        if type(a) is not int or type(b) is not int or a < 0 or b < a:
            raise ValueError("invalid_segment")
        start, stop = max(offset + a, previous), min(offset + b, end)
        if stop <= start:
            continue
        if len(text) > 500 or len(cues) >= MAX_CUES:
            raise ValueError("caption_limits")
        cues.append({"start": start, "end": stop, "text": text, "chapter": "", "question": None})
        previous = stop


def propose_chapters(cues):
    """Derive an editable index, never an asserted question/grade association."""
    previous = None
    question = None
    for row in cues:
        match = QUESTION.search(row["text"])
        if match and question != int(match[1]):
            question = row["question"] = int(match[1])
            row["chapter"] = f"{question}번 풀이"
        elif previous is None or row["start"] - previous >= 300_000:
            row["chapter"] = row["text"][:60]
        if row["chapter"]:
            previous = row["start"]
    return cues


def decode(path: Path, *, duration: int, work: Path, language="ko", threads=2):
    if not 0 < duration <= MAX_SECONDS or language not in ("ko", "en"):
        raise ValueError("unsupported_lesson")
    cues = []
    audio = work / "speech.wav"
    base = work / "lesson"
    transcript = base.with_suffix(".json")
    for second in range(0, duration, PART_SECONDS):
        limit = min(PART_SECONDS, duration - second)
        transcript.unlink(missing_ok=True)
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe",
            "-ss", str(second), "-i", str(path), "-t", str(limit), "-map", "0:a:0", "-vn",
            "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(audio),
        ], stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=120)
        if audio.stat().st_size <= 100:
            continue
        subprocess.run([
            str(ROOT / "whisper-cli"), "-ng", "-t", str(threads), "-l", language,
            "-m", str(ROOT / "base.bin"), "-f", str(audio), "-oj", "-of", str(base),
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=900)
        if not 0 < transcript.stat().st_size <= 4 * 1024 * 1024:
            raise ValueError("invalid_transcript_size")
        rows = json.loads(transcript.read_text(encoding="utf-8"))["transcription"]
        collect(rows, offset=second * 1000, end=(second + limit) * 1000, cues=cues)
    if not cues:
        raise ValueError("no_speech")
    return propose_chapters(cues)


def packaged_smoke(audio=ROOT / "example.wav"):
    with tempfile.TemporaryDirectory() as temp:
        rows = decode(audio, duration=12, work=Path(temp), language="en", threads=1)
        if not rows[0]["chapter"] or not any(
            re.search(r"book|today|mathematics|study", row["text"], re.IGNORECASE) for row in rows
        ):
            raise RuntimeError("caption_decoder_failed")
        return rows


if __name__ == "__main__":
    packaged_smoke()
