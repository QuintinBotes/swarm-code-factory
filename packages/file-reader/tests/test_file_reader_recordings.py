"""Recordings (#785). The models are stood in for, but for the last test."""

from __future__ import annotations

import io
import itertools
import shutil
import subprocess
import sys
import threading
import wave
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from scf_reader import recordings, server
from scf_reader.client import FileRefusedError, FileWaitsError, ReaderUnavailableError, ask_reader
from scf_reader.kinds import KINDS, Refused, is_recording, kind_of
from scf_reader.recordings import RATE, joined, marked, windows

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def sound(seconds: float, rate: int = RATE) -> bytes:
    """A recording with one tone in it."""
    out = io.BytesIO()
    tone = np.sin(np.arange(int(seconds * rate)) / rate * 2 * np.pi * 440) * 9_000
    with wave.open(out, "wb") as made:
        made.setparams((1, 2, rate, 0, "NONE", ""))
        made.writeframes(tone.astype("<i2").tobytes())
    return out.getvalue()


@pytest.fixture
def heard(monkeypatch: pytest.MonkeyPatch) -> list[recordings.Part]:
    """What the models hear in a recording of ``b"<seconds>"``."""
    said: list[recordings.Part] = []

    def spoken(_: Any, __: Any) -> Iterable[recordings.Part]:
        return said

    monkeypatch.setattr(recordings, "_models", dict)
    monkeypatch.setattr(recordings, "_sound", lambda data: range(int(float(data) * RATE)))
    monkeypatch.setattr(recordings, "_spoken", spoken)
    return said


def test_a_recording_says_when_and_who(heard: list[recordings.Part]) -> None:
    heard += [
        (0.4, 6.2, 4, "Shall we renew it?"),
        (6.6, 9.0, 1, "For one year."),
        (9.5, 12.0, 1, "At the old price."),
        (65.0, 65.2, 4, "Agreed."),
    ]
    assert recordings.read(b"601", 2) == {
        "text": "<!-- time 0:00:00 0:00:06 Speaker 1 -->\n\nShall we renew it?\n\n"
        "<!-- time 0:00:06 0:00:12 Speaker 2 -->\n\nFor one year. At the old price.\n\n"
        "<!-- time 0:01:05 0:01:06 Speaker 1 -->\n\nAgreed.",
        "scanned": 2,  # 10 minutes and a second
    }


def test_what_is_not_read(heard: list[recordings.Part]) -> None:
    with pytest.raises(Refused, match="switched that on"):
        recordings.read(b"5", None)
    with pytest.raises(Refused, match="longer than 2 hours"):
        recordings.read(b"7201", 100)
    with pytest.raises(Refused, match="nobody speaks") as nobody:
        recordings.read(b"5", 1)
    assert nobody.value.scanned == 1  # it was listened to
    with pytest.raises(Refused, match="daily limit") as waits:
        recordings.read(b"1201", 2)
    assert (waits.value.later, waits.value.pages, waits.value.scanned) == (True, 3, 0)


def test_without_a_model_a_recording_waits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(recordings, "ROOM", tmp_path)
    monkeypatch.setattr(recordings.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    with pytest.raises(Refused, match=r"small-encoder.int8.onnx is missing") as waits:
        recordings.read(b"", 1)
    assert waits.value.later


def test_what_is_heard_otherwise_the_second_time_is_unsure() -> None:
    assert marked("Agreed, for the old prize.", "agreed. For the old price") == (
        "Agreed, for the old prize.[?]"
    )
    assert marked("Four percent - more.", "Four percent more") == "Four percent - more."
    assert marked("合同章于2027年", "合同将于2027年") == "合同章[?]于2027年"
    assert marked("Hello", "") == "Hello[?]"


def test_one_who_speaks_for_long_is_cut_where_it_is_quiet() -> None:
    loud = np.ones(70 * RATE, np.float32)
    loud[int(25.2 * RATE) : int(25.4 * RATE)] = 0
    parts = list(windows(loud, 0.0, 70.0))
    assert parts[0][1] == pytest.approx(25.3, abs=0.11)
    assert (parts[0][0], parts[-1][1]) == (0.0, 70.0)
    assert all(a[1] == b[0] for a, b in itertools.pairwise(parts))
    assert all(end - start <= recordings.WINDOW for start, end in parts)
    # and is a part of a minute at most, so that a result opens near its words
    assert [part[:2] for part in joined((s, e, 0, "x") for s, e in parts)] == [
        (0.0, parts[1][1]),
        (parts[1][1], 70.0),
    ]


@needs_ffmpeg
def test_the_sound_of_a_file_is_read_and_nothing_else_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(recordings._sound(sound(1.5, 8_000))) == pytest.approx(1.5 * RATE, abs=50)
    other = tmp_path / "other.wav"
    other.write_bytes(sound(1))
    playlist = f"#EXTM3U\n#EXTINF:1,\nfile://{other}\n".encode()
    for data in (
        playlist,
        b"RIFF\0\0\0\0WAVE",
        b"ID3" + playlist,
        b"\0\0\0\x18ftypM4A " + b"\0" * 99,
    ):
        with pytest.raises(Refused, match="no sound"):
            recordings._sound(data)
    monkeypatch.setattr(recordings, "MAX_SECONDS", 1)  # and no more of it than needed
    assert len(recordings._sound(sound(9))) == 2 * RATE


@needs_ffmpeg
def test_a_large_recording_fits_in_the_limits_of_its_process(tmp_path: Path) -> None:
    large = tmp_path / "large.wav"
    large.write_bytes(sound(1_500))  # 48 MB
    code = (
        "import sys; from pathlib import Path; from scf_reader import child, recordings;"
        "child._limits(60, 6 * 10**9, programs=True);"
        "print(len(recordings._sound(Path(sys.argv[1]).read_bytes())) // recordings.RATE)"
    )
    run = subprocess.run(  # nosec B603  # our own code
        [sys.executable, "-c", code, str(large)], capture_output=True, text=True, timeout=60
    )
    assert run.stdout.strip() == "1500", run.stderr


def test_which_files_are_recordings() -> None:
    names = [name for name in KINDS if is_recording(f"a{name}")]
    assert names == [".wav", ".mp3", ".m4a", ".ogg", ".flac"]
    assert kind_of("a.WAV", sound(0.1)).max_bytes == 100_000_000
    with pytest.raises(Refused, match="what its ending"):
        kind_of("a.mp3", sound(0.1))
    with pytest.raises(Refused, match="larger than 100 MB"):
        kind_of("a.wav", bytes(100_000_001))


def test_one_recording_at_a_time_and_other_files_beside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "WAIT_SECONDS", 0.01)
    running = server.serve("127.0.0.1", 0)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{running.server_address[1]}"
    server._Handler.recording_turn.acquire()
    try:
        with pytest.raises(ReaderUnavailableError, match="busy"):
            ask_reader("a.wav", sound(0.1), scans=1, url=url)
        with pytest.raises(FileRefusedError, match="switched that on"):
            ask_reader("a.png", b"\x89PNG\r\n\x1a\n", url=url)
    finally:
        server._Handler.recording_turn.release()
        running.shutdown()


def test_the_client_waits_as_long_as_a_recording_takes(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 4 * 3_600 + 90
        body = b'{"reason": "not set up", "later": true}'
        return httpx.Response(422, stream=httpx.ByteStream(body))

    transport = httpx.MockTransport(answer)
    monkeypatch.setattr("scf_reader.client.TimedTransport", lambda _clock: transport)
    with pytest.raises(FileWaitsError):
        ask_reader("a.mp3", b"", scans=1, url="http://r")


@needs_ffmpeg
@pytest.mark.skipif(not recordings.ROOM.is_dir(), reason="needs the speech models in /models")
def test_the_models_write_out_what_is_said() -> None:
    sample = recordings.ROOM / "sherpa-onnx-whisper-small/test_wavs/0.wav"
    found = recordings.read(sample.read_bytes(), 1)
    assert found["text"].startswith("<!-- time 0:00:0")
    assert "Speaker 1 -->" in found["text"]
    assert "yellow lamps would light up" in found["text"]
