import asyncio
from queue import Queue

from jarvis_satellite.audio import PlaybackMicGate, SoundCardAudio


def test_playback_mic_gate_accumulates_audio_and_hangover() -> None:
    gate = PlaybackMicGate(0.35)

    assert gate.add_audio(0.10, now=10.0)
    assert not gate.add_audio(0.10, now=10.05)
    assert gate.active(now=10.54)
    assert not gate.active(now=10.56)


def test_play_drains_stale_microphone_audio_when_playback_starts() -> None:
    async def scenario() -> None:
        audio = SoundCardAudio.__new__(SoundCardAudio)
        audio.output_sample_rate = 24000
        audio.capture_queue = asyncio.Queue()
        audio._playback_queue = Queue()
        audio._playback_mic_gate = PlaybackMicGate(0.35)
        audio._suppression_enabled = True
        await audio.capture_queue.put(b"stale microphone audio")

        await audio.play(b"\xff\x7f" * 480, 24000, 1)

        assert audio.capture_queue.empty()
        assert audio._playback_queue.get_nowait() == b"\xff\x7f" * 480
        assert audio._playback_mic_gate.active()

    asyncio.run(scenario())
