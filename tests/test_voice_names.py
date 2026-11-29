"""Voice names are directory names, not paths (security audit 2026-11-29).

A request must not steer _resolve_voice at ref.wav / ref.txt files outside the
voice library — neither through the API request model nor a direct call.
"""
from __future__ import annotations

import pytest

from nhj import tts_server


@pytest.mark.parametrize("bad", [
    "../evil", "a/b", "/etc/passwd", "..", "x\\y", "", "jan/../../etc",
])
def test_genreq_rejects_path_voices(bad):
    with pytest.raises(ValueError):
        tts_server.GenReq(text="hi", voice=bad)


def test_genreq_accepts_plain_names():
    assert tts_server.GenReq(text="hi", voice="jan").voice == "jan"
    assert tts_server.GenReq(text="hi").voice == "jan"


def test_resolve_voice_refuses_traversal_even_if_target_exists(tmp_path, monkeypatch):
    library = tmp_path / "voices"
    (library / "jan").mkdir(parents=True)
    (library / "jan" / "ref.wav").write_bytes(b"RIFF")
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "ref.wav").write_bytes(b"RIFF")
    (outside / "ref.txt").write_text("private")
    monkeypatch.setenv("NHJ_VOICES_DIR", str(library))

    assert tts_server._resolve_voice("../secret") == (None, "")
    assert tts_server._resolve_voice("jan")[0] == str(library / "jan" / "ref.wav")
