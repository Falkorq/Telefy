"""ffprobe parsing tests; the binary itself is optional in this environment."""

import json

from spotify_bot.audio.probe import probe_audio


async def test_probe_reads_first_audio_stream(tmp_path, monkeypatch):
    path = tmp_path / "candidate.webm"
    path.write_bytes(b"audio")
    payload = {
        "streams": [
            {"codec_type": "video", "codec_name": "vp9"},
            {
                "codec_type": "audio",
                "codec_name": "opus",
                "bit_rate": "160000",
                "sample_rate": "48000",
                "duration": "216.0",
            },
        ],
        "format": {"duration": "216.1", "size": "4096", "bit_rate": "160000"},
    }

    async def fake_run(args, timeout_s):
        return 0, json.dumps(payload), ""

    monkeypatch.setattr("spotify_bot.audio.probe.run_command", fake_run)

    probe = await probe_audio(path)

    assert probe is not None
    assert probe.codec == "opus"
    assert probe.bitrate == 160_000
    assert probe.duration_s == 216.0
    assert probe.sample_rate == 48_000
    assert probe.size == 4096


async def test_probe_returns_none_without_audio_stream(tmp_path, monkeypatch):
    async def fake_run(args, timeout_s):
        return 0, json.dumps({"streams": [{"codec_type": "video"}]}), ""

    monkeypatch.setattr("spotify_bot.audio.probe.run_command", fake_run)

    assert await probe_audio(tmp_path / "video.webm") is None


async def test_probe_returns_none_on_failure(tmp_path, monkeypatch):
    async def fake_run(args, timeout_s):
        return 1, "", "ffprobe: not found"

    monkeypatch.setattr("spotify_bot.audio.probe.run_command", fake_run)

    assert await probe_audio(tmp_path / "broken.opus") is None
