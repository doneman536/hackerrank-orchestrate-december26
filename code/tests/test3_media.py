"""Unit tests for Tool 3 (`inspect_media_tool`) and deterministic `MediaProcessor` with Google ADK."""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from google.adk.flows.llm_flows.tools._caller import _build_function_response_content
from google.adk.tools import FunctionTool
from google.genai import types

CODE_DIR = Path(__file__).resolve().parents[1]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from data import Data, SAMPLE_REQUESTS_PATH  # noqa: E402
from tools import (  # noqa: E402
    EvidenceLogger,
    MediaProcessor,
    inspect_media_tool,
    set_media_processor,
)


def _probe_image_bytes(image_bytes: bytes) -> tuple[int, int]:
    """Decode (width, height) from encoded image bytes using ffprobe stdin."""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "json",
            "-",
        ],
        input=image_bytes,
        capture_output=True,
        check=True,
    )
    payload = json.loads(proc.stdout.decode("utf-8"))
    stream = payload["streams"][0]
    return int(stream["width"]), int(stream["height"])


class TestMediaToolAndProcessor(unittest.TestCase):
    """Verify deterministic media extraction + Google ADK FunctionResponse conversion."""

    def setUp(self) -> None:
        EvidenceLogger.reset()
        self.logger = EvidenceLogger()
        Data.reset()
        set_media_processor(None)

    def tearDown(self) -> None:
        set_media_processor(None)
        Data.reset()
        EvidenceLogger.reset()

    def test_adk_signature_and_no_ai_in_processor(self) -> None:
        """Verify live runtime signature, FunctionTool declaration, and absence of LLM hooks."""
        sig = inspect.signature(inspect_media_tool)
        params = list(sig.parameters.values())
        self.assertEqual([p.name for p in params], ["case_id", "media_paths"])
        self.assertIs(params[0].annotation, str)
        self.assertEqual(params[1].annotation, list[str])
        self.assertEqual(sig.return_annotation, dict[str, Any])

        adk_tool = FunctionTool(inspect_media_tool)
        decl = adk_tool._get_declaration()
        assert decl is not None and decl.parameters_json_schema is not None
        props = decl.parameters_json_schema["properties"]
        self.assertEqual(set(props.keys()), {"case_id", "media_paths"})
        self.assertEqual(decl.parameters_json_schema["required"], ["case_id", "media_paths"])

        proc = MediaProcessor()
        self.assertFalse(hasattr(proc, "analyzer"))
        self.assertFalse(hasattr(proc, "model_name"))

    def test_unknown_case_id_logs_error_and_empty_ids(self) -> None:
        """Unknown case_id returns structured error and logs zero source IDs."""
        Data(SAMPLE_REQUESTS_PATH)
        adk_tool = FunctionTool(inspect_media_tool)
        res = inspect_media_tool(
            case_id="case_9999",
            media_paths=["media/starbucks/scheduled-pickup-1094349916323568.mp4"],
        )
        self.assertEqual(res, {"error": "Unknown case_id 'case_9999'."})

        content = _build_function_response_content(adk_tool, res, "call_err")
        func_resp = content.parts[0].function_response
        assert func_resp is not None
        self.assertEqual(func_resp.response, {"error": "Unknown case_id 'case_9999'."})
        self.assertIsNone(func_resp.parts)

        events = self.logger.get_events("inspect_media_tool")
        self.assertEqual(len(events), 1)
        self.assertIn("Unknown case_id", events[0]["error"])
        self.assertEqual(events[0]["returned_source_ids"], [])
        self.assertEqual(self.logger.get_model_calls(), [])

    def test_path_validation_dedup_and_partial_failures(self) -> None:
        """Reject traversal, absolute paths, missing files, and unsupported suffixes per item."""
        Data(SAMPLE_REQUESTS_PATH)
        valid_rel = "media/starbucks/scheduled-pickup-1094349916323568.mp4"
        res = inspect_media_tool(
            case_id="case_01",
            media_paths=[
                "../secret.mp4",
                "/etc/passwd",
                "media/does-not-exist.jpg",
                "data/README.txt",
                valid_rel,
                f"./{valid_rel}",
            ],
        )

        self.assertEqual(res["case_id"], "case_01")
        self.assertEqual(list(res["assets"].keys()), [valid_rel])
        self.assertIn("../secret.mp4", res["errors"])
        self.assertIn("/etc/passwd", res["errors"])
        self.assertIn("media/does-not-exist.jpg", res["errors"])
        self.assertIn("data/README.txt", res["errors"])
        self.assertTrue(all(isinstance(p, types.Part) for p in res["media_parts"]))
        self.assertEqual(len(res["media_parts"]), len(res["part_manifest"]))

        logs = self.logger.get_logs("case_01")
        self.assertEqual(logs["media_paths"], [valid_rel])
        events = self.logger.get_events("inspect_media_tool")
        self.assertEqual(len(events), 1)
        json.dumps(events[0], allow_nan=False)

    def test_video_adk_parts_midpoints_silence_and_temp_cleanup(self) -> None:
        """Verify real ffprobe/ffmpeg extraction packages ADK FunctionResponse.parts cleanly without AI calls."""
        Data(SAMPLE_REQUESTS_PATH)
        adk_tool = FunctionTool(inspect_media_tool)

        starbucks_rel = "media/starbucks/scheduled-pickup-1094349916323568.mp4"
        cadbury_silent_rel = "media/cadbury/secret-santa-shushing-santa-10s-4489686971290814.mp4"

        created_dirs: list[Path] = []
        real_temp_dir = tempfile.TemporaryDirectory

        class TrackingTempDir:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._inner = real_temp_dir(*args, **kwargs)
                created_dirs.append(Path(self._inner.name))

            def __enter__(self) -> str:
                return self._inner.__enter__()

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
                return self._inner.__exit__(exc_type, exc, tb)

        with patch("tools.media_processor.tempfile.TemporaryDirectory", TrackingTempDir):
            res_starbucks = inspect_media_tool(case_id="case_01", media_paths=[starbucks_rel])
            res_silent = inspect_media_tool(case_id="case_34", media_paths=[cadbury_silent_rel])

        self.assertEqual(res_starbucks["errors"], {})
        self.assertEqual(res_silent["errors"], {})
        self.assertEqual(len(created_dirs), 2)
        for d in created_dirs:
            self.assertFalse(d.exists(), f"Temporary directory leaked on disk: {d}")

        # Verify Starbucks video packaged via ADK FunctionResponse.parts.
        sb_content = _build_function_response_content(adk_tool, res_starbucks, "call_sb")
        sb_fr = sb_content.parts[0].function_response
        assert sb_fr is not None and sb_fr.response is not None and sb_fr.parts is not None
        self.assertNotIn("media_parts", sb_fr.response)
        json.dumps(sb_fr.response, allow_nan=False)

        sb_asset = sb_fr.response["assets"][starbucks_rel]
        self.assertEqual((sb_asset["width"], sb_asset["height"]), (360, 640))
        self.assertEqual(sb_asset["aspect_ratio"], "9:16")
        self.assertTrue(sb_asset["has_audio_stream"])
        self.assertFalse(sb_asset["audio_is_silent"])
        self.assertEqual([round(m, 3) for m in sb_asset["segment_midpoints"]], [1.5, 3.5, 5.9, 8.902])
        self.assertLessEqual(len(sb_asset["frames"]), 12)

        timestamps = [f["timestamp_sec"] for f in sb_asset["frames"]]
        self.assertEqual(timestamps, sorted(timestamps))
        pinned_ts = [f["timestamp_sec"] for f in sb_asset["frames"] if f["pinned"]]
        for midpoint in (1.5, 3.5, 5.9, 8.902):
            self.assertTrue(any(abs(ts - midpoint) < 0.05 for ts in pinned_ts))

        manifest = sb_fr.response["part_manifest"]
        self.assertEqual(len(sb_fr.parts), len(manifest))
        self.assertEqual(manifest[-1]["kind"], "video_audio")
        self.assertEqual(sb_fr.parts[-1].inline_data.mime_type, "audio/mp3")
        self.assertTrue(sb_fr.parts[-1].inline_data.data)

        frame_bytes = sb_fr.parts[0].inline_data.data
        assert frame_bytes is not None
        self.assertEqual(sb_fr.parts[0].inline_data.mime_type, "image/jpeg")
        w, h = _probe_image_bytes(frame_bytes)
        self.assertGreaterEqual(min(w, h), 360)

        # Verify silent audio stream is flagged and no audio/mp3 part is emitted.
        cb_content = _build_function_response_content(adk_tool, res_silent, "call_cb")
        cb_fr = cb_content.parts[0].function_response
        assert cb_fr is not None and cb_fr.response is not None and cb_fr.parts is not None
        cb_asset = cb_fr.response["assets"][cadbury_silent_rel]
        self.assertTrue(cb_asset["audio_is_silent"])
        self.assertNotIn("audio", cb_asset)
        self.assertTrue(all(p.inline_data.mime_type == "image/jpeg" for p in cb_fr.parts))
        self.assertEqual(self.logger.get_model_calls(), [])

    def test_carousel_images_case89_adk_parts(self) -> None:
        """Package 8-image carousel on case_89 directly as ADK multimodal Parts with zero LLM calls."""
        Data()  # REAL_REQUESTS_PATH contains case_89.
        adk_tool = FunctionTool(inspect_media_tool)
        carousel_paths = [
            f"media/dailyobjects/stack-leatherette-fit-and-finish-2566306807184176-{i:02d}.jpg"
            for i in range(1, 9)
        ]

        res = inspect_media_tool(case_id="case_89", media_paths=carousel_paths)
        self.assertEqual(res["errors"], {})
        self.assertEqual(len(res["assets"]), 8)
        self.assertEqual(len(res["media_parts"]), 8)

        content = _build_function_response_content(adk_tool, res, "call_89")
        fr = content.parts[0].function_response
        assert fr is not None and fr.response is not None and fr.parts is not None
        self.assertNotIn("media_parts", fr.response)
        self.assertEqual(len(fr.parts), 8)
        self.assertEqual(len(fr.response["part_manifest"]), 8)
        json.dumps(fr.response, allow_nan=False)

        for idx, part in enumerate(fr.parts):
            assert part.inline_data is not None and part.inline_data.data is not None
            self.assertEqual(part.inline_data.mime_type, "image/jpeg")
            self.assertGreater(len(part.inline_data.data), 1000)
            self.assertEqual(fr.response["part_manifest"][idx]["part_index"], idx)
            self.assertEqual(fr.response["assets"][carousel_paths[idx]]["part_index"], idx)

        logs = self.logger.get_logs("case_89")
        self.assertEqual(logs["media_paths"], carousel_paths)
        self.assertEqual(self.logger.get_model_calls(), [])

        events = self.logger.get_events("inspect_media_tool")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["part_count"], 8)
        json.dumps(events[0], allow_nan=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
