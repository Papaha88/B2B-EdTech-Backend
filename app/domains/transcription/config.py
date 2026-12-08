"""HTTP limits and subprocess settings, independent of ML imports."""

import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ML_ROOT = Path(__file__).resolve().parents[3] / "transcription-ml"
MIB = 1024 * 1024


class TranscriptionSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TRANSCRIPTION_", env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    queue_dir: Path | None = None
    meeting_spool_dir: Path | None = None
    kafka_topic: str = "edtech.transcription.v1"

    python: Path = ML_ROOT / ".venv/bin/python"
    max_file_size_mb: int = Field(default=200, ge=1, le=1024)
    max_duration_minutes: int = Field(default=180, ge=1, le=180)
    max_concurrent_jobs: int = Field(default=1, ge=1, le=8)
    timeout_seconds: float = Field(default=7200, gt=0, le=86400)
    device: Literal["auto", "cpu", "cuda"] = "cpu"
    engine: Literal["faster-whisper", "whisperx"] = "faster-whisper"
    model: str | None = None
    compute_type: str | None = None
    cpu_threads: int = Field(default=4, ge=1, le=64)
    batch_size: int | None = Field(default=None, ge=1, le=64)
    language: str = "ru"
    diarization_model: str = "pyannote/speaker-diarization-community-1"
    model_cache_dir: Path = Path(".cache/transcription")
    offline: bool = False
    hf_token: SecretStr | None = Field(default=None, validation_alias="HF_TOKEN")

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_size_mb * MIB

    def worker_environment(self) -> dict[str, str]:
        # Pass only settings relevant to ML, excluding database/JWT/provider secrets.
        allowed = {
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "LD_LIBRARY_PATH",
            "CUDA_VISIBLE_DEVICES",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        }
        env = {key: value for key, value in os.environ.items() if key in allowed and value}
        env["PYANNOTE_METRICS_ENABLED"] = "0"
        env["HF_HUB_DISABLE_TELEMETRY"] = "1"
        env["PYTHONUTF8"] = "1"
        for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
            env[name] = str(self.cpu_threads)
        for name in (
            "engine",
            "device",
            "model",
            "compute_type",
            "batch_size",
            "cpu_threads",
            "language",
            "diarization_model",
            "model_cache_dir",
            "offline",
            "max_duration_minutes",
        ):
            if (value := getattr(self, name)) is not None:
                env[f"TRANSCRIPTION_{name.upper()}"] = str(value)
        if self.hf_token:
            env["HF_TOKEN"] = self.hf_token.get_secret_value()
        return env
