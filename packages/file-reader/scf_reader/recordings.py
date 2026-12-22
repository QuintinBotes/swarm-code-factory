"""What is said in a recording, when, and by which speaker (#785).

``ffmpeg`` turns the file into plain sound; Whisper writes the words, and two other models tell
the speakers apart, through ``sherpa-onnx``. All of it is in the optional image only, and the
models are in a folder that the operator fills (:data:`ROOM`). The numbers that tell one
voice from another are gone when the process ends.
"""

from __future__ import annotations

import difflib
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import numpy as np

from scf_reader.kinds import Refused
from scf_reader.marks import UNSURE, plain, time_mark

__all__ = ["MAX_SECONDS", "MODELS", "read"]

RATE = 16_000
MAX_SECONDS = 2 * 3_600
#: This many seconds use one page of the source's daily limit.
PAGE_SECONDS = 600
#: Whisper takes 30 seconds at a time.
WINDOW = 28.0
#: One speaker's words are one part up to here, and while they are not silent for longer.
MAX_PART = 60.0
MAX_PAUSE = 2.0

ROOM = Path("/models")
MODELS = {
    "encoder": "sherpa-onnx-whisper-small/small-encoder.int8.onnx",
    "decoder": "sherpa-onnx-whisper-small/small-decoder.int8.onnx",
    "tokens": "sherpa-onnx-whisper-small/small-tokens.txt",
    "turns": "sherpa-onnx-pyannote-segmentation-3-0/model.onnx",
    "voices": "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
}

#: Which reader ``ffmpeg`` uses. It never picks one itself: a playlist names other files.
_FORMATS: tuple[tuple[Callable[[bytes], bool], str], ...] = (
    (lambda head: head.startswith(b"RIFF"), "wav"),
    (lambda head: head.startswith(b"OggS"), "ogg"),
    (lambda head: head.startswith(b"fLaC"), "flac"),
    (lambda head: head[4:8] == b"ftyp", "mov"),
    (lambda head: True, "mp3"),
)
#: A Chinese character, or anything else up to a space.
_WORD = re.compile(r"[\u4e00-\u9fff]|[^\s\u4e00-\u9fff]+")

#: ``(start, end, speaker, words)`` in seconds.
Part = tuple[float, float, int, str]
Sound = Any  # a numpy array of float32, one for each sample


def read(data: bytes, left: int | None) -> dict[str, Any]:
    if left is None:
        raise Refused("recordings are read only when an admin has switched that on")
    models = _models()
    sound = _sound(data)
    seconds = len(sound) / RATE
    if seconds > MAX_SECONDS:
        raise Refused(f"it is longer than {MAX_SECONDS // 3_600} hours")
    pages = max(1, -int(-seconds // PAGE_SECONDS))
    if pages > left:
        raise Refused("the daily limit is reached", later=True, pages=pages)
    found = joined(_spoken(sound, models))
    if not found:
        raise Refused("nobody speaks in it", scanned=pages)
    names: dict[int, int] = {}  # in the order they speak
    text = "\n\n".join(
        f"{time_mark(start, end, names.setdefault(speaker, len(names) + 1))}\n\n{words}"
        for start, end, speaker, words in found
    )
    return {"text": text, "notes": [], "scanned": pages}


def _models() -> dict[str, str]:
    paths = {name: str(ROOM / path) for name, path in MODELS.items()}
    if shutil.which("ffmpeg") is None:
        raise Refused("reading recordings is not set up: the file reader has no ffmpeg", later=True)
    if missing := [MODELS[name] for name, path in paths.items() if not Path(path).is_file()]:
        raise Refused(
            f"reading recordings is not set up: the model {missing[0]} is missing", later=True
        )
    return paths


def _sound(data: bytes) -> Sound:
    """The recording as one channel of plain sound, a second longer than allowed at most."""
    kind = next(name for fits, name in _FORMATS if fits(data[:16]))
    with tempfile.NamedTemporaryFile() as given:
        given.write(data)
        given.flush()
        argv = ["ffmpeg", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file,pipe"]
        argv += [
            "-f",
            kind,
            "-i",
            f"file:{given.name}",
            "-map",
            "0:a:0",
            "-t",
            str(MAX_SECONDS + 1),
        ]
        argv += ["-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1"]
        # Read into its place: two hours are half a gigabyte, which must not be there twice.
        sound = np.empty((MAX_SECONDS + 1) * RATE, np.float32)
        room, filled = memoryview(sound).cast("B"), 0
        with subprocess.Popen(argv, stdout=subprocess.PIPE) as ffmpeg:  # nosec B603  # fixed argv
            assert ffmpeg.stdout is not None  # nosec B101  # for the type checker
            while filled < len(room) and (got := ffmpeg.stdout.readinto(room[filled:])):
                filled += got
    if ffmpeg.returncode or not filled:
        raise Refused("it is broken: there is no sound to read in it")
    return sound[: filled // 4]


def _spoken(sound: Sound, models: dict[str, str]) -> Iterable[Part]:
    """Who says what, by the models."""
    import sherpa_onnx as onnx  # in the optional image only

    speakers = onnx.OfflineSpeakerDiarization(
        onnx.OfflineSpeakerDiarizationConfig(
            segmentation=onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=models["turns"])
            ),
            embedding=onnx.SpeakerEmbeddingExtractorConfig(model=models["voices"]),
            clustering=onnx.FastClusteringConfig(threshold=0.5),
        )
    )
    turns = [
        (turn.start, turn.end, turn.speaker)
        for turn in speakers.process(sound).sort_by_start_time()
    ]
    del speakers
    whisper = onnx.OfflineRecognizer.from_whisper(
        models["encoder"], models["decoder"], models["tokens"], language="", num_threads=2
    )

    def words(piece: Sound) -> str:
        stream = whisper.create_stream()
        stream.accept_waveform(RATE, piece)
        whisper.decode_stream(stream)
        return plain(stream.result.text).strip()

    for start, end, speaker in turns:
        for first, last in windows(sound, start, end):
            piece = sound[int(first * RATE) : int(last * RATE)]
            if said := words(piece):
                # Whisper doesn't say how sure it is. What it hears otherwise when the same
                # words are softer and later is what it guessed.
                later = np.concatenate([np.zeros(RATE // 2, np.float32), piece * 0.6])
                yield first, last, speaker, marked(said, words(later))


def windows(sound: Sound, start: float, end: float) -> Iterable[tuple[float, float]]:
    """``start`` to ``end`` in parts that Whisper can take, cut where it is quietest."""
    while end - start > WINDOW:
        tenth = RATE // 10
        near = sound[int((start + WINDOW - 5) * RATE) : int((start + WINDOW) * RATE)]
        loud = np.abs(near[: len(near) // tenth * tenth]).reshape(-1, tenth).mean(axis=1)
        cut = start + WINDOW - 5 + (int(loud.argmin()) + 0.5) / 10
        yield start, cut
        start = cut
    yield start, end


def marked(said: str, again: str) -> str:
    """``said``, with :data:`UNSURE` after each word that is not in ``again`` as well."""

    def bare(text: str) -> list[str]:
        return [re.sub(r"[^\w%]", "", word).lower() for word in _WORD.findall(text)]

    same = difflib.SequenceMatcher(None, bare(said), bare(again), autojunk=False)
    sure = {
        at for block in same.get_matching_blocks() for at in range(block.a, block.a + block.size)
    }
    count = -1

    def shown(word: re.Match[str]) -> str:
        nonlocal count
        count += 1
        # punctuation alone is no word
        return word[0] + (UNSURE if count not in sure and re.search(r"\w", word[0]) else "")

    return _WORD.sub(shown, said)


def joined(parts: Iterable[Part]) -> list[Part]:
    """``parts`` with what one speaker says in a row put together."""
    found: list[Part] = []
    for start, end, speaker, words in parts:
        if found:
            first, last, who, said = found[-1]
            if who == speaker and start - last <= MAX_PAUSE and end - first <= MAX_PART:
                found[-1] = (first, end, who, f"{said} {words}")
                continue
        found.append((start, end, speaker, words))
    return found
