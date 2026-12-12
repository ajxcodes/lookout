"""YAMNet acoustic classification adapter for emergency and pet distress detection.

The adapter never infers a label from raw byte contents. It classifies only when
a real model (or a test-injected model/classifier) is available; otherwise the
capability reports an explicit unavailable reason and returns an empty label.
"""

from __future__ import annotations

import csv
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from lookout.config.schema import AudioClassifierConfig
from lookout.domain.acoustic import resolve_acoustic_category
from lookout.domain.audio import decode_pcm_wav
from lookout.domain.models import InferenceProvenance
from lookout.model_paths import resolve_model_path
from lookout.ports.egress import AudioClassifierPort

__all__ = [
    "AUDIOSET_LABEL_ALIASES",
    "OnnxYamnetModel",
    "YamnetAudioClassifierAdapter",
    "resolve_acoustic_category",
]

# AudioSet display-name -> Lookout taxonomy. Most-specific tokens come first so
# "Car alarm" never flattens into the generic "alarm" bucket.
AUDIOSET_LABEL_ALIASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("car alarm",), "car_alarm"),
    (("smoke detector", "smoke alarm", "fire alarm"), "smoke_alarm"),
    (("bark", "dog", "bow-wow", "howl", "growl"), "dog_bark"),
    (("whimper",), "dog_whimper"),
    (("cat", "meow"), "cat_meow"),
    (("glass", "shatter"), "glass_break"),
    (("gunshot", "gunfire"), "gunshot"),
    (("siren",), "siren"),
    (("scream",), "scream"),
    (("doorbell",), "doorbell"),
    (("speech", "conversation"), "speech"),
    (("alarm",), "alarm"),
)

_UNSUPPORTED_SUFFIXES = (".tflite",)


def audioset_label(display_name: str) -> str:
    """Map one AudioSet display name into the Lookout acoustic taxonomy."""
    name = display_name.strip().lower()
    for tokens, label in AUDIOSET_LABEL_ALIASES:
        if any(token in name for token in tokens):
            return label
    return "other"


def _load_class_map(class_map_path: str) -> tuple[str, ...]:
    """Load the YAMNet class map CSV ``display_name`` column."""
    path = resolve_model_path(class_map_path)
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    names: list[str] = []
    for index, row in enumerate(rows):
        if not row:
            continue
        display = row[2] if len(row) >= 3 else row[-1]
        if index == 0 and display.strip().lower() in ("display_name", "name"):
            continue
        names.append(display.strip())
    return tuple(names)


class OnnxYamnetModel:
    """Lazy ONNX YAMNet runner with an explicit unavailable state."""

    def __init__(
        self,
        model_path: str,
        class_map_path: str,
        sample_rate: int = 16000,
    ) -> None:
        self.model_path = model_path
        self.class_map_path = class_map_path
        self.sample_rate = sample_rate
        self.available = False
        self.unavailable_reason: str | None = None
        self.class_names: tuple[str, ...] = ()
        self._session: Any = None
        self._input_name: str | None = None
        self._input_shape: list[Any] = []
        self._load()

    def _load(self) -> None:
        path = Path(self.model_path)
        if path.suffix.lower() in _UNSUPPORTED_SUFFIXES:
            self.unavailable_reason = "model_format_unsupported"
            return

        resolved = resolve_model_path(self.model_path)
        if not resolved.exists():
            self.unavailable_reason = "model_not_found"
            return

        try:
            import numpy as np  # type: ignore[import-not-found, unused-ignore]
            import onnxruntime as ort  # type: ignore[import-not-found, unused-ignore]
        except Exception:  # noqa: BLE001 - optional ml extra
            self.unavailable_reason = "onnxruntime_unavailable"
            return
        _ = np

        try:
            self.class_names = _load_class_map(self.class_map_path)
        except FileNotFoundError:
            self.unavailable_reason = "class_map_not_found"
            return
        except (OSError, csv.Error):
            self.unavailable_reason = "class_map_invalid"
            return
        if not self.class_names:
            self.unavailable_reason = "class_map_invalid"
            return

        try:
            options = ort.SessionOptions()
            options.intra_op_num_threads = 1
            self._session = ort.InferenceSession(
                str(resolved), options, providers=["CPUExecutionProvider"]
            )
            meta = self._session.get_inputs()[0]
            self._input_name = str(getattr(meta, "name", "input"))
            self._input_shape = list(getattr(meta, "shape", []) or [])
        except Exception:  # noqa: BLE001 - a failed load is a capability state
            self._session = None
            self.unavailable_reason = "model_load_failed"
            return

        self.available = True

    def infer(self, samples: Sequence[float]) -> list[list[float]]:
        """Run the model, slicing a fixed window into contiguous chunk inputs."""
        if self._session is None:
            return []
        import numpy as np  # type: ignore[import-not-found, unused-ignore]

        values = np.asarray(list(samples), dtype=np.float32)
        window = self._fixed_window()
        rows: list[list[float]] = []
        if window is not None:
            for start in range(0, len(values), window):
                chunk = values[start : start + window]
                if len(chunk) < window:
                    # Final partial window is padded INSIDE the analyzed span only.
                    chunk = np.pad(chunk, (0, window - len(chunk)))
                feed = chunk.reshape(1, window) if len(self._input_shape) == 2 else chunk
                scores = self._session.run(None, {self._input_name: feed})[0]
                rows.extend(self._score_rows(np, scores))
            return rows

        feed = values.reshape(1, -1) if len(self._input_shape) == 2 else values
        scores = self._session.run(None, {self._input_name: feed})[0]
        rows.extend(self._score_rows(np, scores))
        return rows

    def _fixed_window(self) -> int | None:
        if not self._input_shape:
            return None
        last = self._input_shape[-1]
        if isinstance(last, int) and last > 0:
            return last
        return None

    def _score_rows(self, np: Any, scores: Any) -> list[list[float]]:
        array = np.asarray(scores, dtype=np.float32)
        class_count = len(self.class_names) or (array.shape[-1] if array.ndim else 0)
        if class_count <= 0:
            return []
        return list(array.reshape(-1, class_count).tolist())


class _SessionYamnetModel:
    """Test seam wrapping a raw ONNX-style session plus a class-name list."""

    def __init__(self, session: Any, class_names: Sequence[str]) -> None:
        self._session = session
        self.class_names = tuple(class_names)
        self.available = True
        self.unavailable_reason: str | None = None

    def infer(self, samples: Sequence[float]) -> list[list[float]]:
        import numpy as np  # type: ignore[import-not-found, unused-ignore]

        values = np.asarray(list(samples), dtype=np.float32).reshape(1, -1)
        input_name = "input"
        try:
            meta = self._session.get_inputs()[0]
            input_name = str(getattr(meta, "name", "input"))
        except Exception:  # noqa: BLE001 - a stub session may omit metadata
            input_name = getattr(self._session, "input_name", "input")
        scores = self._session.run(None, {input_name: values})[0]
        array = np.asarray(scores, dtype=np.float32)
        return list(array.reshape(-1, len(self.class_names)).tolist())


class YamnetAudioClassifierAdapter(AudioClassifierPort):
    """Egress adapter executing YAMNet acoustic event classification on waveforms."""

    def __init__(
        self,
        config: AudioClassifierConfig | None = None,
        classifier: Callable[[bytes], tuple[str, float]] | None = None,
        model: Any | None = None,
        session: Any | None = None,
        class_names: Sequence[str] | None = None,
    ) -> None:
        self.config = config or AudioClassifierConfig()
        self._classifier = classifier
        self._model: Any = model
        self._available = True
        self._unavailable_reason: str | None = None

        if self.config.enabled is False:
            self._available = False
            self._unavailable_reason = "audio_classifier_disabled"
            return
        if self._classifier is not None:
            return
        if self._model is None and session is not None:
            self._model = _SessionYamnetModel(session, class_names or ())
        if self._model is None:
            self._model = OnnxYamnetModel(
                self.config.model_path,
                self.config.class_map_path,
                self.config.sample_rate,
            )
        self._available = bool(getattr(self._model, "available", True))
        if not self._available:
            self._unavailable_reason = (
                getattr(self._model, "unavailable_reason", None) or "model_unavailable"
            )

    def status(self) -> dict[str, Any]:
        """Return one capability snapshot read by health, settings, and metadata."""
        return {
            "enabled": bool(self.config.enabled),
            "available": self._available,
            "reason": self._unavailable_reason,
            "model_path": self.config.model_path,
            "class_map_path": self.config.class_map_path,
            "backend": "onnx",
            "sample_rate": self.config.sample_rate,
        }

    async def classify_audio(self, audio_bytes: bytes) -> tuple[str, float, InferenceProvenance]:
        """Classify audio sample returning label, confidence, and provenance."""
        start = time.perf_counter()

        if self._classifier is not None:
            label, confidence = self._classifier(audio_bytes)
        elif not self._available:
            latency_ms = max(0.5, (time.perf_counter() - start) * 1000.0)
            return (
                "",
                0.0,
                InferenceProvenance(
                    provider="yamnet",
                    model_name=self.config.model_path,
                    latency_ms=latency_ms,
                    confidence=0.0,
                    raw_output="",
                    abstain_reason=self._unavailable_reason,
                ),
            )
        else:
            label, confidence = self._classify_with_model(audio_bytes)

        latency_ms = max(0.5, (time.perf_counter() - start) * 1000.0)

        provenance = InferenceProvenance(
            provider="yamnet",
            model_name=self.config.model_path,
            latency_ms=latency_ms,
            confidence=confidence,
            raw_output=f"{label}:{confidence:.2f}",
        )

        return label, confidence, provenance

    def _classify_with_model(self, audio_bytes: bytes) -> tuple[str, float]:
        samples, _duration = decode_pcm_wav(audio_bytes, self.config.sample_rate)
        if not samples:
            return "silence", 1.0
        try:
            rows = self._model.infer(samples)
        except Exception:  # noqa: BLE001 - inference failure is an abstention
            return "", 0.0
        if not rows:
            return "", 0.0
        class_names = tuple(getattr(self._model, "class_names", ()) or ())
        if not class_names:
            return "", 0.0
        totals = [0.0] * len(class_names)
        for row in rows:
            for index, score in enumerate(row[: len(class_names)]):
                value = float(score)
                if value > totals[index]:
                    totals[index] = value
        best = max(range(len(totals)), key=totals.__getitem__)
        return audioset_label(class_names[best]), totals[best]
