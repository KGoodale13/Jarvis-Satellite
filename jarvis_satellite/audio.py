"""Full-duplex audio access through the system's PipeWire/PulseAudio defaults."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from queue import Queue
from typing import Optional

import numpy as np
import soundcard as sc

_LOGGER = logging.getLogger(__name__)

# How much microphone audio to hold while nothing is reading it. After the wake
# word the conversation takes a second or more to connect, and everything said
# in that window has to survive until the WebRTC track starts sending.
CAPTURE_BACKLOG_SECONDS = 5.0


class PlaybackMicGate:
    """Track how long microphone audio should be suppressed during playback."""

    def __init__(self, hangover_seconds: float) -> None:
        self._hangover_seconds = max(0.0, hangover_seconds)
        self._playback_until = 0.0
        self._lock = threading.Lock()

    def add_audio(self, duration_seconds: float, *, now: float | None = None) -> bool:
        """Extend the playback window and return whether a new window started."""
        current = time.monotonic() if now is None else now
        duration = max(0.0, duration_seconds)
        with self._lock:
            was_active = current < self._playback_until + self._hangover_seconds
            self._playback_until = max(current, self._playback_until) + duration
            return not was_active

    def active(self, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        with self._lock:
            return current < self._playback_until + self._hangover_seconds


def _frame_has_sound(pcm: bytes, threshold: int = 512) -> bool:
    """True if an assistant PCM16 frame carries real audio (not silence).

    The WebRTC track delivers continuous frames (incl. silence/comfort noise)
    for the whole call, so gating on every frame muted the mic for the entire
    conversation. Only suppress while the assistant is actually making sound.
    """
    if not pcm:
        return False
    samples = np.frombuffer(pcm, dtype="<i2")
    return bool(samples.size) and int(np.abs(samples).max()) > threshold


class SoundCardAudio:
    """Continuously capture PCM16 and play server PCM16 on dedicated threads."""

    def __init__(
        self,
        *,
        input_device: str | None,
        output_device: str | None,
        input_sample_rate: int,
        output_sample_rate: int,
        block_size: int,
        playback_mic_mute_ms: float,
        capture_channel: int | None = 0,
    ) -> None:
        self.input_sample_rate = input_sample_rate
        self.output_sample_rate = output_sample_rate
        self.block_size = block_size
        # The XVF3800 sends its processed beam on the left channel and a raw AEC
        # residual on the right. Letting PulseAudio downmix both into mono adds
        # the noisy, clipping residual to the speech and wrecks transcription,
        # so record just the processed channel. None keeps the old downmix.
        self._capture_channels: int | list[int] = 1 if capture_channel is None else [capture_channel]
        self._playback_mic_gate = PlaybackMicGate(playback_mic_mute_ms / 1000.0)
        self._suppression_enabled = playback_mic_mute_ms > 0
        self._microphone = sc.get_microphone(input_device) if input_device else sc.default_microphone()
        self._speaker = sc.get_speaker(output_device) if output_device else sc.default_speaker()
        if self._microphone is None:
            raise RuntimeError("No capture device is available")
        if self._speaker is None:
            raise RuntimeError("No playback device is available")

        backlog_blocks = max(32, int(CAPTURE_BACKLOG_SECONDS * input_sample_rate / block_size))
        self.capture_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=backlog_blocks)
        self._playback_queue: Queue[Optional[bytes]] = Queue(maxsize=64)
        self._stop = threading.Event()
        self._capture_thread: threading.Thread | None = None
        self._playback_thread: threading.Thread | None = None

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        _LOGGER.info("Using microphone %s and speaker %s", self._microphone.name, self._speaker.name)
        self._capture_thread = threading.Thread(
            target=self._capture, args=(loop,), daemon=True, name="jarvis-capture"
        )
        self._playback_thread = threading.Thread(
            target=self._playback, daemon=True, name="jarvis-playback"
        )
        self._capture_thread.start()
        self._playback_thread.start()

    def _capture(self, loop: asyncio.AbstractEventLoop) -> None:
        try:
            with self._microphone.recorder(
                samplerate=self.input_sample_rate, channels=self._capture_channels, blocksize=self.block_size
            ) as recorder:
                while not self._stop.is_set():
                    samples = recorder.record(self.block_size).reshape(-1)
                    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                    if self._suppression_enabled and self._playback_mic_gate.active():
                        pcm = bytes(len(pcm))
                    loop.call_soon_threadsafe(self._enqueue_capture, pcm)
        except Exception:
            _LOGGER.exception("Audio capture stopped unexpectedly")
            loop.call_soon_threadsafe(self._enqueue_capture, b"")

    def _enqueue_capture(self, pcm: bytes) -> None:
        if self.capture_queue.full():
            try:
                self.capture_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self.capture_queue.put_nowait(pcm)

    def _playback(self) -> None:
        try:
            with self._speaker.player(samplerate=self.output_sample_rate, channels=1) as player:
                while not self._stop.is_set():
                    pcm = self._playback_queue.get()
                    if pcm is None:
                        return
                    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                    player.play(samples.reshape(-1, 1))
        except Exception:
            _LOGGER.exception("Audio playback stopped unexpectedly")

    async def play(self, pcm: bytes, sample_rate: int, channels: int) -> None:
        if sample_rate != self.output_sample_rate or channels != 1:
            raise ValueError(
                "Pipecat output must be "
                f"{self.output_sample_rate} Hz mono, received {sample_rate} Hz/{channels} channels"
            )
        duration_seconds = len(pcm) / (sample_rate * channels * 2)
        if self._suppression_enabled and _frame_has_sound(pcm) and self._playback_mic_gate.add_audio(duration_seconds):
            self._drain_capture_queue()
        await asyncio.to_thread(self._playback_queue.put, pcm)

    def _drain_capture_queue(self) -> None:
        """Discard microphone audio captured just before assistant playback."""
        while True:
            try:
                self.capture_queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def stop(self) -> None:
        self._stop.set()
        try:
            self._playback_queue.put_nowait(None)
        except Exception:
            pass
        for thread in (self._capture_thread, self._playback_thread):
            if thread is not None:
                await asyncio.to_thread(thread.join, 2.0)
