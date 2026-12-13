"""Deterministic Media Processor: validates asset paths, runs FFmpeg/FFprobe extraction, and packages Google ADK multimodal Parts."""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

from google.genai import types
import numpy as np

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data import Data
from debug_logger import get_debug_logger

_dbg = get_debug_logger("media")

IMAGE_MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
IMAGE_EXTENSIONS = set(IMAGE_MIME_BY_EXT)
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

MAX_VIDEO_FRAMES = 12
MAD_DEDUP_THRESHOLD = 0.03
SILENCE_MAX_DB = -60.0
MIN_VIDEO_SIDE_PX = 360
MAX_VIDEO_SIDE_PX = 512


class MediaAnalysisError(RuntimeError):
    """Raised when FFmpeg/FFprobe media extraction fails."""


def _format_timestamp_sec(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    total_sec, millis = divmod(ms, 1000)
    minutes, seconds = divmod(total_sec, 60)
    tenth = round(millis / 100)
    if tenth == 10:
        seconds += 1
        tenth = 0
        if seconds == 60:
            minutes += 1
            seconds = 0
    return f"{minutes:02d}:{seconds:02d}.{tenth}"


class MediaProcessor:
    """Deterministic image and video extractor returning Google ADK-compatible multimodal Parts and metadata."""

    def __init__(self) -> None:
        data = Data()
        self.root_path = data.root_path
        self.dataset_dir = (self.root_path / "dataset").resolve()

    def resolve_safe_media_path(self, raw_path: str) -> tuple[str | None, Path | None, str | None]:
        """Validate and resolve a relative media_path strictly under dataset/."""
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None, None, "Empty media path."
        cleaned = raw_path.strip()
        candidate = Path(cleaned)
        if candidate.is_absolute():
            return None, None, f"Absolute path not permitted: '{raw_path}'"

        resolved = (self.dataset_dir / candidate).resolve()
        if not resolved.is_relative_to(self.dataset_dir):
            return None, None, f"Path traversal outside dataset rejected: '{raw_path}'"
        if not resolved.is_file():
            return None, None, f"Media file not found: '{raw_path}'"

        ext = resolved.suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            return None, None, f"Unsupported media format '{ext}' for '{raw_path}'"

        normalized = resolved.relative_to(self.dataset_dir).as_posix()
        return normalized, resolved, None

    @staticmethod
    def probe_video_metadata(video_path: Path) -> dict[str, Any]:
        """Run ffprobe to inspect duration, dimensions, aspect ratio, and audio presence."""
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            _dbg.error("ffprobe failed file=%s stderr=%s", video_path.name, proc.stderr.strip())
            raise MediaAnalysisError(f"ffprobe failed for {video_path.name}: {proc.stderr.strip()}")
        info = json.loads(proc.stdout)
        streams = info.get("streams", [])
        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        if video_stream is None:
            raise MediaAnalysisError(f"No video stream found in {video_path.name}")

        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        raw_dur = info.get("format", {}).get("duration") or video_stream.get("duration") or 0.0
        duration_sec = round(float(raw_dur), 3)
        width = int(video_stream["width"])
        height = int(video_stream["height"])
        divisor = math.gcd(width, height) or 1
        aspect_ratio = f"{width // divisor}:{height // divisor}"
        return {
            "duration_sec": duration_sec,
            "width": width,
            "height": height,
            "aspect_ratio": aspect_ratio,
            "has_audio_stream": audio_stream is not None,
        }

    def get_segment_midpoints(self, case_id: str, media_path: str, duration_sec: float) -> list[float]:
        """Look up cutoff-safe video_segment_metrics midpoints in seconds for (case_id, media_path)."""
        data = Data()
        requests_df = data.get_requests()
        matched = requests_df[requests_df["case_id"] == case_id]
        if matched.empty:
            return []
        as_of = str(matched.iloc[0]["as_of"])

        ad_rows = data.query_db("SELECT ad_id, media_path FROM ads WHERE media_path != ''")
        matching_ad_ids = [
            row["ad_id"]
            for row in ad_rows
            if any(line.strip() == media_path for line in (row["media_path"] or "").splitlines())
        ]
        if not matching_ad_ids:
            return []

        ad_marks = ",".join("?" for _ in matching_ad_ids)
        seg_rows = data.query_db(
            f"""
            SELECT DISTINCT v.segment_start_ms, v.segment_end_ms
            FROM video_segment_metrics v
            JOIN delivery_report d ON v.delivery_id = d.delivery_id
            JOIN case_scopes s ON d.scope_id = s.scope_id
            WHERE s.case_id = ?
              AND d.delivery_date <= ?
              AND v.reported_on <= ?
              AND d.ad_id IN ({ad_marks})
            ORDER BY v.segment_start_ms, v.segment_end_ms
            """,
            (case_id, as_of, as_of, *matching_ad_ids),
        )
        max_ts = max(0.0, duration_sec - 0.05)
        midpoints: list[float] = []
        for row in seg_rows:
            mid = (int(row["segment_start_ms"]) + int(row["segment_end_ms"])) / 2000.0
            mid = round(min(max(0.0, mid), max_ts), 3)
            if mid not in midpoints:
                midpoints.append(mid)
        return midpoints

    @staticmethod
    def build_sample_schedule(duration_sec: float, pinned_midpoints: list[float]) -> list[tuple[float, bool]]:
        """Build chronological (timestamp_sec, is_pinned) samples for opening, 1fps body, closing, and segments."""
        if duration_sec <= 0:
            return [(0.0, True)]

        max_valid = max(0.0, duration_sec - 0.05)
        entries: dict[float, bool] = {}

        def add_ts(sec: float, pinned: bool) -> None:
            clamped = round(min(max(0.0, sec), max_valid), 3)
            for existing in list(entries):
                if abs(existing - clamped) <= 0.12:
                    if pinned and not entries[existing]:
                        del entries[existing]
                        entries[clamped] = True
                    return
            entries[clamped] = entries.get(clamped, False) or pinned

        for mid in pinned_midpoints:
            add_ts(mid, True)
        for hook_t in (0.5, 1.5, 2.5):
            if hook_t < duration_sec:
                add_ts(hook_t, False)
        if duration_sec <= 0.5:
            add_ts(duration_sec / 2.0, True)

        closing = round(max(0.0, duration_sec - 0.3), 3)
        add_ts(closing, True)

        cursor = 3.5
        while cursor < closing - 0.2:
            add_ts(cursor, False)
            cursor += 1.0

        return sorted(entries.items(), key=lambda pair: pair[0])

    @staticmethod
    def _compute_scale_filter(width: int, height: int) -> list[str]:
        """Never downscale below 360px; cap max side at 512px when safe."""
        if min(width, height) <= MIN_VIDEO_SIDE_PX or max(width, height) <= MAX_VIDEO_SIDE_PX:
            return []
        scale = max(MAX_VIDEO_SIDE_PX / max(width, height), MIN_VIDEO_SIDE_PX / min(width, height))
        target_w = max(MIN_VIDEO_SIDE_PX, int(round(width * scale / 2) * 2))
        target_h = max(MIN_VIDEO_SIDE_PX, int(round(height * scale / 2) * 2))
        return ["-vf", f"scale={target_w}:{target_h}"]

    @staticmethod
    def _select_frames_with_dedup(
        extracted: list[tuple[float, bool, Path]],
        raw_gray_bytes: bytes,
        *,
        max_frames: int = MAX_VIDEO_FRAMES,
        mad_threshold: float = MAD_DEDUP_THRESHOLD,
    ) -> list[tuple[float, bool, Path]]:
        """Deduplicate consecutive near-identical non-pinned frames and cap total frames <= 12."""
        if not extracted:
            return []
        sigs = (
            np.frombuffer(raw_gray_bytes, dtype=np.uint8)
            .reshape(len(extracted), 64 * 64)
            .astype(np.float32)
            / 255.0
        )

        kept_indices: list[int] = [0]
        last_kept_idx = 0
        for idx in range(1, len(extracted)):
            _, is_pinned, _ = extracted[idx]
            mad = float(np.mean(np.abs(sigs[idx] - sigs[last_kept_idx])))
            if is_pinned or mad >= mad_threshold:
                kept_indices.append(idx)
                last_kept_idx = idx

        if len(kept_indices) <= max_frames:
            return [extracted[i] for i in kept_indices]

        pinned_indices = [i for i in kept_indices if extracted[i][1]]
        non_pinned = [i for i in kept_indices if not extracted[i][1]]

        if len(pinned_indices) >= max_frames:
            chosen = [pinned_indices[int(j * len(pinned_indices) / max_frames)] for j in range(max_frames)]
        else:
            slots = max_frames - len(pinned_indices)
            chosen_non = (
                [non_pinned[int(j * len(non_pinned) / slots)] for j in range(slots)]
                if slots > 0 and non_pinned
                else []
            )
            chosen = sorted(set(pinned_indices + chosen_non))

        return [extracted[i] for i in chosen]

    @staticmethod
    def _detect_audio_silence(video_path: Path) -> bool:
        """Check whether an audio stream is silent using ffmpeg volumedetect."""
        proc = subprocess.run(
            ["ffmpeg", "-i", str(video_path), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True,
            text=True,
            check=False,
        )
        match = re.search(r"max_volume:\s*([-\d.]+)\s*dB", proc.stderr)
        if not match:
            return False
        return float(match.group(1)) <= SILENCE_MAX_DB

    def extract_video_artifacts(
        self,
        video_path: Path,
        case_id: str,
        media_path: str,
        tmp_dir: Path,
    ) -> dict[str, Any]:
        """Extract metadata, deduplicated timestamped frames, and optional audio inside tmp_dir."""
        meta = self.probe_video_metadata(video_path)
        midpoints = self.get_segment_midpoints(case_id, media_path, meta["duration_sec"])
        schedule = self.build_sample_schedule(meta["duration_sec"], midpoints)
        scale_args = self._compute_scale_filter(meta["width"], meta["height"])

        extracted: list[tuple[float, bool, Path]] = []
        for ts_sec, is_pinned in schedule:
            out_img = tmp_dir / f"frame_{len(extracted):03d}.jpg"
            cmd = [
                "ffmpeg",
                "-v",
                "error",
                "-ss",
                f"{ts_sec:.3f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                *scale_args,
                "-q:v",
                "2",
                str(out_img),
            ]
            subprocess.run(cmd, check=False)
            if (not out_img.is_file() or out_img.stat().st_size == 0) and ts_sec > 0.25:
                fallback_ts = max(0.0, ts_sec - 0.25)
                cmd[4] = f"{fallback_ts:.3f}"
                subprocess.run(cmd, check=False)
            if out_img.is_file() and out_img.stat().st_size > 0:
                extracted.append((ts_sec, is_pinned, out_img))

        if not extracted:
            _dbg.error("ffmpeg extracted 0 frames for %s", media_path)
            raise MediaAnalysisError(f"Failed to extract any frames from {media_path}")

        raw_gray = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(tmp_dir / "frame_%03d.jpg"),
                "-vf",
                "scale=64:64,format=gray",
                "-f",
                "rawvideo",
                "pipe:1",
            ]
        )
        kept = self._select_frames_with_dedup(extracted, raw_gray)
        frames = [
            {
                "timestamp_sec": ts_sec,
                "timestamp": _format_timestamp_sec(ts_sec),
                "pinned": is_pinned,
                "mime_type": "image/jpeg",
                "bytes": img_path.read_bytes(),
            }
            for ts_sec, is_pinned, img_path in kept
        ]

        audio_bytes: bytes | None = None
        audio_is_silent = True
        if meta["has_audio_stream"]:
            audio_is_silent = self._detect_audio_silence(video_path)
            if not audio_is_silent:
                audio_file = tmp_dir / "audio.mp3"
                proc = subprocess.run(
                    [
                        "ffmpeg",
                        "-v",
                        "error",
                        "-y",
                        "-i",
                        str(video_path),
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-b:a",
                        "48k",
                        str(audio_file),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0 and audio_file.is_file() and audio_file.stat().st_size > 0:
                    audio_bytes = audio_file.read_bytes()

        return {
            "metadata": meta,
            "frames": frames,
            "audio_is_silent": audio_is_silent,
            "audio_bytes": audio_bytes,
            "segment_midpoints": midpoints,
            "candidate_count": len(extracted),
        }

    def prepare_asset(
        self,
        *,
        case_id: str,
        raw_path: str,
        start_part_index: int = 0,
    ) -> tuple[str | None, dict[str, Any] | None, list[dict[str, Any]], list[types.Part], str | None]:
        """Validate and extract deterministic metadata + Google ADK types.Part media payloads.

        Returns (normalized_path, asset_metadata, manifest_entries, media_parts, error_message).
        """
        norm_path, resolved, err = self.resolve_safe_media_path(raw_path)
        if err or norm_path is None or resolved is None:
            return None, None, [], [], err or "Invalid media path"

        ext = resolved.suffix.lower()
        if ext in IMAGE_EXTENSIONS:
            file_bytes = resolved.read_bytes()
            mime_type = IMAGE_MIME_BY_EXT[ext]
            part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
            asset_meta = {
                "media_type": "image",
                "mime_type": mime_type,
                "byte_size": len(file_bytes),
                "part_index": start_part_index,
            }
            manifest = [
                {
                    "part_index": start_part_index,
                    "media_path": norm_path,
                    "kind": "image",
                    "mime_type": mime_type,
                }
            ]
            return norm_path, asset_meta, manifest, [part], None

        with tempfile.TemporaryDirectory(prefix="media_proc_") as tmp_name:
            artifacts = self.extract_video_artifacts(resolved, case_id, norm_path, Path(tmp_name))

        meta = artifacts["metadata"]
        parts: list[types.Part] = []
        manifest: list[dict[str, Any]] = []
        frame_metas: list[dict[str, Any]] = []

        for frame in artifacts["frames"]:
            part_index = start_part_index + len(parts)
            parts.append(types.Part.from_bytes(data=frame["bytes"], mime_type=frame["mime_type"]))
            frame_metas.append(
                {
                    "part_index": part_index,
                    "timestamp": frame["timestamp"],
                    "timestamp_sec": frame["timestamp_sec"],
                    "pinned": frame["pinned"],
                    "mime_type": frame["mime_type"],
                }
            )
            manifest.append(
                {
                    "part_index": part_index,
                    "media_path": norm_path,
                    "kind": "video_frame",
                    "mime_type": frame["mime_type"],
                    "timestamp": frame["timestamp"],
                    "timestamp_sec": frame["timestamp_sec"],
                    "pinned": frame["pinned"],
                }
            )

        audio_meta: dict[str, Any] | None = None
        if artifacts["audio_bytes"] is not None:
            audio_idx = start_part_index + len(parts)
            parts.append(types.Part.from_bytes(data=artifacts["audio_bytes"], mime_type="audio/mp3"))
            audio_meta = {
                "part_index": audio_idx,
                "mime_type": "audio/mp3",
                "byte_size": len(artifacts["audio_bytes"]),
            }
            manifest.append(
                {
                    "part_index": audio_idx,
                    "media_path": norm_path,
                    "kind": "video_audio",
                    "mime_type": "audio/mp3",
                }
            )

        asset_meta: dict[str, Any] = {
            "media_type": "video",
            "duration_sec": meta["duration_sec"],
            "width": meta["width"],
            "height": meta["height"],
            "aspect_ratio": meta["aspect_ratio"],
            "has_audio_stream": meta["has_audio_stream"],
            "audio_is_silent": artifacts["audio_is_silent"],
            "segment_midpoints": artifacts["segment_midpoints"],
            "candidate_frames_count": artifacts["candidate_count"],
            "selected_frames_count": len(frame_metas),
            "frames": frame_metas,
        }
        if audio_meta is not None:
            asset_meta["audio"] = audio_meta

        return norm_path, asset_meta, manifest, parts, None


_ACTIVE_PROCESSOR: MediaProcessor | None = None


def get_media_processor() -> MediaProcessor:
    """Return the active MediaProcessor instance, creating the default one if needed."""
    global _ACTIVE_PROCESSOR
    if _ACTIVE_PROCESSOR is None:
        _ACTIVE_PROCESSOR = MediaProcessor()
    return _ACTIVE_PROCESSOR


def set_media_processor(processor: MediaProcessor | None) -> None:
    """Override or reset the active MediaProcessor instance (useful for tests/custom configs)."""
    global _ACTIVE_PROCESSOR
    _ACTIVE_PROCESSOR = processor
