"""Speech recognition over newline-delimited JSON on stdin/stdout."""

import json
import logging
import os
import re
import sys
from pathlib import Path
from time import monotonic

SAMPLE_RATE = 16_000
MAX_PAUSE = 1.0
MEDIA_FORMATS = frozenset({"mp3", "wav", "mov", "mp4", "m4a", "webm", "matroska", "ogg", "flac"})
LOGGER = logging.getLogger("transcription.ml")


class JobError(Exception):
    """An error code safe to send to the HTTP process."""


def device_for(requested, cuda_available):
    if requested not in {"auto", "cpu", "cuda"}:
        raise JobError("ML_CONFIG")
    if requested == "cuda" and not cuda_available:
        raise JobError("CUDA_UNAVAILABLE")
    return ("cuda" if cuda_available else "cpu") if requested == "auto" else requested


def speaker_turns(segments):
    words = []
    for segment in segments:
        if not segment.get("words"):
            words.append({**segment, "speaker": None})
            continue
        anchor = segment["start"]
        for word in segment["words"]:
            start = word.get("start", anchor)
            end = word.get("end", start)
            speaker = word.get("speaker") if "start" in word and "end" in word else None
            words.append({"start": start, "end": end, "speaker": speaker, "text": word["word"]})
            anchor = end

    turns = []
    for word in sorted(words, key=lambda item: item["start"]):
        text = word["text"].strip()
        if not text:
            continue
        previous = turns[-1] if turns else None
        if (
            previous
            and previous["speaker"] == word["speaker"]
            and word["start"] - previous["end"] <= MAX_PAUSE
        ):
            separator = (
                "" if re.match(r"^[,.;:!?…%)\]»]", text) or previous["text"].endswith(("(", "«")) else " "
            )
            previous["text"] += separator + text
            previous["end"] = max(previous["end"], word["end"])
        else:
            turns.append({**word, "text": text})
    return turns


def decode_audio(path, max_minutes):
    import av
    import numpy as np

    pcm = bytearray()
    max_bytes = max_minutes * 60 * SAMPLE_RATE * 2
    try:
        # Probe known media containers only. In particular, never open playlists or network URLs.
        with av.open(
            path,
            options={
                "format_whitelist": ",".join(sorted(MEDIA_FORMATS)),
                "protocol_whitelist": "file",
            },
        ) as source:
            streams = source.streams.audio
            if not streams or not MEDIA_FORMATS.intersection(source.format.name.split(",")):
                raise JobError("INVALID_AUDIO")
            resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
            for frame in source.decode(audio=0):
                for output in resampler.resample(frame):
                    pcm.extend(output.to_ndarray().tobytes())
                    if len(pcm) > max_bytes:
                        raise JobError("DURATION_LIMIT")
            for output in resampler.resample(None):
                pcm.extend(output.to_ndarray().tobytes())
    except av.error.FFmpegError:
        raise JobError("INVALID_AUDIO") from None
    if len(pcm) > max_bytes:
        raise JobError("DURATION_LIMIT")
    if not pcm:
        raise JobError("INVALID_AUDIO")
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    audio /= 32768
    return audio


class Pipeline:
    def __init__(self):
        self.model = None
        self.alignment = None
        self.diarizer = None
        self.error_code = "MODEL_LOAD_FAILED"

    def load(self):
        cache = Path(os.getenv("TRANSCRIPTION_MODEL_CACHE_DIR", ".cache/transcription")).resolve()
        os.environ["HF_HOME"] = str(cache / "huggingface")
        os.environ["TORCH_HOME"] = str(cache / "torch")
        os.environ["NLTK_DATA"] = str(cache / "nltk")
        os.environ["MPLCONFIGDIR"] = str(cache / "matplotlib")
        offline = os.getenv("TRANSCRIPTION_OFFLINE", "false").lower()
        if offline not in {"true", "false", "1", "0"}:
            raise JobError("ML_CONFIG")
        offline = offline in {"true", "1"}
        if offline:
            os.environ["HF_HUB_OFFLINE"] = "1"
        self.engine = os.getenv("TRANSCRIPTION_ENGINE", "faster-whisper")
        if self.engine not in {"faster-whisper", "whisperx"}:
            raise JobError("ML_CONFIG")

        import ctranslate2

        threads = int(os.environ["TRANSCRIPTION_CPU_THREADS"])
        requested = os.getenv("TRANSCRIPTION_DEVICE", "cpu")
        cuda_available = requested != "cpu" and ctranslate2.get_cuda_device_count() > 0
        self.device = device_for(requested, cuda_available)
        gpu = self.device == "cuda"
        cpu_model = "base" if self.engine == "faster-whisper" else "small"
        self.model_name = os.getenv("TRANSCRIPTION_MODEL", "large-v3-turbo" if gpu else cpu_model)
        compute = os.getenv("TRANSCRIPTION_COMPUTE_TYPE", "float16" if gpu else "int8")
        self.language = os.getenv("TRANSCRIPTION_LANGUAGE", "ru")
        if compute not in ctranslate2.get_supported_compute_types(self.device):
            raise JobError("ML_CONFIG")
        LOGGER.info(
            "stage=load_whisper engine=%s model=%s device=%s cpu_threads=%d",
            self.engine, self.model_name, self.device, threads,
        )
        if self.engine == "faster-whisper":
            from faster_whisper import WhisperModel

            self.model = WhisperModel(
                self.model_name,
                device=self.device,
                compute_type=compute,
                cpu_threads=threads,
                download_root=str(cache / "whisper"),
                local_files_only=offline,
            )
        else:
            self.load_whisperx(cache, offline, compute, threads)

    def load_whisperx(self, cache, offline, compute, threads):
        token = os.getenv("HF_TOKEN") or None
        diarization_model = os.getenv(
            "TRANSCRIPTION_DIARIZATION_MODEL", "pyannote/speaker-diarization-community-1"
        )
        if not token and not offline and not Path(diarization_model).is_file():
            raise JobError("HF_TOKEN_REQUIRED")

        import nltk
        import torch
        import whisperx
        from whisperx.diarize import DiarizationPipeline

        try:
            nltk.data.find("tokenizers/punkt_tab")
        except LookupError:
            if offline or not nltk.download("punkt_tab", download_dir=os.environ["NLTK_DATA"], quiet=True):
                raise JobError("MODEL_LOAD_FAILED") from None

        torch.set_num_threads(threads)
        torch.set_num_interop_threads(1)
        try:
            self.batch = int(os.getenv("TRANSCRIPTION_BATCH_SIZE", "8" if self.device == "cuda" else "2"))
            if not 1 <= self.batch <= 64:
                raise JobError("ML_CONFIG")
        except ValueError:
            raise JobError("ML_CONFIG") from None
        self.model = whisperx.load_model(
            self.model_name,
            self.device,
            compute_type=compute,
            language=self.language,
            download_root=str(cache / "whisper"),
            local_files_only=offline,
            threads=threads,
        )
        LOGGER.info("stage=load_alignment language=%s", self.language)
        self.alignment = whisperx.load_align_model(
            language_code=self.language,
            device=self.device,
            model_dir=str(cache / "alignment"),
            model_cache_only=offline,
        )
        LOGGER.info("stage=load_diarization")
        self.diarizer = DiarizationPipeline(
            model_name=diarization_model,
            token=token,
            device=self.device,
            cache_dir=str(cache / "huggingface" / "hub"),
        )

    def run(self, path):
        started = monotonic()
        self.error_code = "MODEL_LOAD_FAILED"
        LOGGER.info("stage=decode")
        audio = decode_audio(path, int(os.environ["TRANSCRIPTION_MAX_DURATION_MINUTES"]))
        if not audio.any():
            raise JobError("NO_SPEECH")
        if self.model is None:
            self.load()
        self.error_code = "TRANSCRIPTION_FAILED"
        if self.engine == "faster-whisper":
            segments, info = self.model.transcribe(audio, language=self.language, vad_filter=True)
            turns = [
                {"start": segment.start, "end": segment.end, "text": segment.text.strip(), "speaker": None}
                for segment in segments if segment.text.strip()
            ]
            if not turns:
                raise JobError("NO_SPEECH")
            LOGGER.info(
                "engine=%s model=%s device=%s duration=%.2fs total=%.2fs segments=%d",
                self.engine, self.model_name, self.device, len(audio) / SAMPLE_RATE,
                monotonic() - started, len(turns),
            )
            return {"language": info.language, "segments": turns, "diarized": False}
        return self.run_whisperx(audio, started)

    def run_whisperx(self, audio, started):
        import whisperx

        recognition_start = monotonic()
        LOGGER.info("stage=recognize duration=%.2fs", len(audio) / SAMPLE_RATE)
        result = self.model.transcribe(audio, batch_size=self.batch, print_progress=False)
        if not any(segment["text"].strip() for segment in result["segments"]):
            raise JobError("NO_SPEECH")
        model, metadata = self.alignment
        LOGGER.info("stage=align segments=%d", len(result["segments"]))
        aligned = whisperx.align(
            result["segments"], model, metadata, audio, self.device, print_progress=False
        )
        diarization_start = monotonic()
        self.error_code = "DIARIZATION_FAILED"
        LOGGER.info("stage=diarize")
        reported = 0

        def progress(percent):
            nonlocal reported
            bucket = int(percent) // 10 * 10
            if bucket > reported:
                reported = bucket
                LOGGER.info("stage=diarize progress_pct=%d", reported)

        diarized = self.diarizer(audio, progress_callback=progress)
        assigned = whisperx.assign_word_speakers(diarized, aligned)
        turns = speaker_turns(assigned["segments"])
        LOGGER.info(
            "duration=%.2fs model=%s device=%s recognition_alignment=%.2fs diarization=%.2fs total=%.2fs speakers=%d",
            len(audio) / SAMPLE_RATE,
            self.model_name,
            self.device,
            diarization_start - recognition_start,
            monotonic() - diarization_start,
            monotonic() - started,
            len({turn["speaker"] for turn in turns if turn["speaker"] is not None}),
        )
        if not turns:
            raise JobError("NO_SPEECH")
        return {"language": self.language, "segments": turns}


def main():
    # Reserve the original stdout for IPC and suppress all third-party output.
    with (
        os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1) as protocol,
        os.fdopen(os.dup(sys.stderr.fileno()), "w", encoding="utf-8", buffering=1) as metrics,
    ):
        with open(os.devnull, "w") as null:
            os.dup2(null.fileno(), sys.stdout.fileno())
            os.dup2(null.fileno(), sys.stderr.fileno())
        handler = logging.StreamHandler(metrics)
        LOGGER.addHandler(handler)
        LOGGER.setLevel(logging.INFO)
        LOGGER.propagate = False
        pipeline = Pipeline()
        for line in sys.stdin:
            try:
                reply = {"result": pipeline.run(json.loads(line))}
            except JobError as exc:
                reply = {"error": str(exc)}
            except Exception as exc:
                memory_error = isinstance(exc, MemoryError) or "out of memory" in str(exc).lower()
                code = "ML_MEMORY" if memory_error else pipeline.error_code
                LOGGER.warning("job failed code=%s exception=%s", code, type(exc).__name__)
                reply = {"error": code}
            print(json.dumps(reply, ensure_ascii=False, allow_nan=False), file=protocol)


if __name__ == "__main__":
    main()
