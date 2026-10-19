"""Local microWakeWord detection."""

from __future__ import annotations

import logging
from pathlib import Path

from pymicro_wakeword import MicroWakeWord, MicroWakeWordFeatures

_LOGGER = logging.getLogger(__name__)

# Scores above this start a "candidate" episode; its peak is logged when it ends,
# so near-misses are visible alongside real detections.
NEAR_MISS_THRESHOLD = 0.5


class MicroWakeWordDetector:
    def __init__(self, config_path: Path, cutoff: float | None = None) -> None:
        self._model = MicroWakeWord.from_config(config_path=config_path)
        # The model's own 0.97 cutoff let TV and conversation through once the
        # satellite started hearing the clean beam: three false wakes on
        # 2026-10-18 scored 0.970-0.977 while real ones scored 0.986+.
        self._cutoff = self._model.probability_cutoff if cutoff is None else cutoff
        self._features = MicroWakeWordFeatures()
        self._episode_peak = 0.0

    @property
    def phrase(self) -> str:
        return self._model.wake_word

    def process(self, pcm: bytes) -> bool:
        detected = False
        cutoff = self._cutoff
        for features in self._features.process_streaming(pcm):
            prob = self._model.process_streaming_prob(features)
            if prob is None:
                continue
            if prob >= NEAR_MISS_THRESHOLD:
                self._episode_peak = max(self._episode_peak, prob)
                if prob >= cutoff and not detected:
                    detected = True
                    _LOGGER.info(
                        "Wake word probability %.3f (cutoff %.3f): DETECTED", prob, cutoff
                    )
            elif self._episode_peak:
                self._log_near_miss(cutoff)
        return detected

    def _log_near_miss(self, cutoff: float) -> None:
        if self._episode_peak <= cutoff:
            _LOGGER.info(
                "Wake word probability peaked at %.3f (cutoff %.3f): ignored",
                self._episode_peak,
                cutoff,
            )
        self._episode_peak = 0.0

    def reset(self) -> None:
        self._model.reset()
        self._features.reset()
        self._episode_peak = 0.0
