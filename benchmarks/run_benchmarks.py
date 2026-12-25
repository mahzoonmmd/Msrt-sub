"""
Reproducible local performance benchmark suite for MSRT.

Measures strictly local processing performance (never makes live Gemini
API calls) and outputs structured JSON + human-readable summary to stdout
or an optional --output file.

Usage:
    python benchmarks/run_benchmarks.py
    python benchmarks/run_benchmarks.py --quick
    python benchmarks/run_benchmarks.py --output benchmarks_baseline.json
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any, Callable, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (p / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _measure(fn: Callable[[], Any], iterations: int, warmup: int = 1) -> Dict[str, Any]:
    for _ in range(warmup):
        fn()

    wall_ms: List[float] = []
    cpu_ms: List[float] = []
    last_result = None
    for _ in range(iterations):
        t0 = time.perf_counter()
        c0 = time.process_time()
        last_result = fn()
        c1 = time.process_time()
        t1 = time.perf_counter()
        wall_ms.append((t1 - t0) * 1000.0)
        cpu_ms.append((c1 - c0) * 1000.0)

    return {
        "iterations": iterations,
        "warmup": warmup,
        "median_ms": round(statistics.median(wall_ms), 4),
        "p95_ms": round(_percentile(wall_ms, 95), 4),
        "min_ms": round(min(wall_ms), 4),
        "max_ms": round(max(wall_ms), 4),
        "median_cpu_ms": round(statistics.median(cpu_ms), 4),
        "last_result_meta": last_result if isinstance(last_result, dict) else None,
    }


def _env_metadata() -> Dict[str, Any]:
    ffmpeg_ver = "unavailable"
    if shutil.which("ffmpeg"):
        proc = subprocess.run(["ffmpeg", "-version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode == 0:
            ffmpeg_ver = proc.stdout.decode("utf-8", errors="ignore").splitlines()[0]

    deps: Dict[str, str] = {}
    for pkg in ("PyQt6", "requests", "keyring", "hypothesis"):
        try:
            from importlib.metadata import version

            deps[pkg] = version(pkg)
        except Exception:
            deps[pkg] = "not-installed"

    return {
        "os": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count(),
        "python": sys.version.split()[0],
        "ffmpeg": ffmpeg_ver,
        "dependencies": deps,
    }


def _generate_synthetic_segments(n: int):
    from app.srt_utils import Segment

    segments = []
    t = 0.0
    words_en = ["hello", "world", "subtitle", "testing", "benchmark", "performance", "video", "audio"]
    words_fa = ["سلام", "دنیا", "زیرنویس", "هوشمند", "می‌خواهم", "تست", "عملکرد", "ویدیو"]
    for i in range(n):
        dur = 2.5
        gap = 0.5 if i % 5 != 0 else 4.0
        if i % 2 == 0:
            text = " ".join(words_en[(i + j) % len(words_en)] for j in range(7))
        else:
            text = " ".join(words_fa[(i + j) % len(words_fa)] for j in range(7))
        segments.append(Segment(start=round(t, 3), end=round(t + dur, 3), text=text))
        t += dur + gap
    return segments


def _generate_synthetic_mp4(path: Path, duration_s: float) -> None:
    """Create a lightweight real MP4 with 1fps black video + real AAC audio of `duration_s`."""
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c=black:s=64x64:r=1:d={duration_s}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={duration_s}",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "64k",
        "-shortest", str(path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="ignore"))


def _dir_total_bytes(root: Path) -> int:
    total = 0
    for p in root.rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    return total


def bench_ffmpeg(quick: bool) -> Dict[str, Any]:
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        return {"skipped": "ffmpeg/ffprobe not found"}

    import app.ffmpeg_utils as ff

    cases = [
        ("short_30s", 30.0),
        ("medium_650s", 650.0),
    ]
    if not quick:
        cases.append(("long_1850s", 1850.0))

    results: Dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="msrt_bench_media_") as media_dir:
        media_root = Path(media_dir)
        for label, dur in cases:
            video_path = media_root / f"{label}.mp4"
            _generate_synthetic_mp4(video_path, dur)

            iterations = 2 if quick else 3
            wall_ms: List[float] = []
            meta: Dict[str, Any] = {}

            for it in range(iterations + 1):  # 1 warmup
                invocations = {"ffmpeg": 0, "ffprobe": 0}
                orig_popen = subprocess.Popen

                def _count_cmd(cmd, inv=invocations):
                    exe = Path(cmd[0]).name.lower() if cmd else ""
                    if "ffprobe" in exe:
                        inv["ffprobe"] += 1
                    elif "ffmpeg" in exe:
                        inv["ffmpeg"] += 1

                class CountingPopen(orig_popen):
                    _count_fn = staticmethod(_count_cmd)

                    def __init__(self, *args, **kwargs):
                        if args and isinstance(args[0], (list, tuple)):
                            self._count_fn(args[0])
                        super().__init__(*args, **kwargs)

                subprocess.Popen = CountingPopen  # type: ignore[assignment]
                try:
                    with tempfile.TemporaryDirectory(prefix="msrt_bench_run_") as run_tmp:
                        tmp_path = Path(run_tmp)
                        t0 = time.perf_counter()
                        if hasattr(ff, "extract_and_split_audio"):
                            chunks = ff.extract_and_split_audio(str(video_path), tmp_path)
                            chunk_paths = [c.path for c in chunks]
                            timeline_end = chunks[-1].end_seconds if chunks else 0.0
                        else:
                            audio = ff.extract_audio(str(video_path), tmp_path)
                            chunk_paths = ff.split_audio_fixed_chunks(audio)
                            timeline_end = ff.get_audio_duration_seconds(audio)
                        t1 = time.perf_counter()
                        temp_disk_bytes = _dir_total_bytes(tmp_path)
                        output_audio_bytes = sum(p.stat().st_size for p in chunk_paths if p.exists())
                finally:
                    subprocess.Popen = orig_popen  # type: ignore[assignment]

                if it > 0:
                    wall_ms.append((t1 - t0) * 1000.0)
                    meta = {
                        "duration_s": dur,
                        "chunk_count": len(chunk_paths),
                        "ffmpeg_invocations": invocations["ffmpeg"],
                        "ffprobe_invocations": invocations["ffprobe"],
                        "temp_disk_bytes": temp_disk_bytes,
                        "output_audio_bytes": output_audio_bytes,
                        "timeline_end_s": round(timeline_end, 3),
                        "timeline_error_s": round(abs(timeline_end - dur), 3),
                    }

            results[label] = {
                "iterations": iterations,
                "warmup": 1,
                "median_ms": round(statistics.median(wall_ms), 2),
                "min_ms": round(min(wall_ms), 2),
                "max_ms": round(max(wall_ms), 2),
                **meta,
            }
    return results


def bench_request_memory() -> Dict[str, Any]:
    """Measure peak Python heap while encoding a realistic 4.8 MB 10-minute 64kbps audio chunk."""
    payload_bytes = b"\xff\xfb\x90\x00" * (1_200_000)  # 4.8 MB
    with tempfile.TemporaryDirectory(prefix="msrt_bench_req_") as tmp:
        chunk_file = Path(tmp) / "chunk.mp3"
        chunk_file.write_bytes(payload_bytes)

        tracemalloc.start()
        t0 = time.perf_counter()
        audio_b64 = base64.b64encode(chunk_file.read_bytes()).decode("ascii")
        body = {
            "contents": [{
                "parts": [
                    {"text": "Transcribe and translate this audio clip as instructed."},
                    {"inline_data": {"mime_type": "audio/mp3", "data": audio_b64}},
                ],
            }]
        }
        encoded = json.dumps(body).encode("utf-8")
        t1 = time.perf_counter()
        current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    return {
        "raw_audio_bytes": len(payload_bytes),
        "b64_bytes": len(audio_b64),
        "json_payload_bytes": len(encoded),
        "wall_ms": round((t1 - t0) * 1000.0, 2),
        "peak_python_heap_mb": round(peak / (1024 * 1024), 2),
    }


def bench_srt(quick: bool) -> Dict[str, Any]:
    from app.srt_utils import parse_srt, rechunk_by_words, segments_to_srt

    sizes = [100, 1000] if quick else [100, 1000, 10000]
    out: Dict[str, Any] = {"serialize": {}, "parse": {}, "rechunk": {}}
    for n in sizes:
        segs = _generate_synthetic_segments(n)
        srt_text = segments_to_srt(segs)
        iters = 20 if n <= 1000 else 5
        out["serialize"][str(n)] = _measure(lambda s=segs: segments_to_srt(s), iterations=iters, warmup=2)
        out["parse"][str(n)] = _measure(lambda t=srt_text: parse_srt(t), iterations=iters, warmup=2)
        out["rechunk"][str(n)] = _measure(lambda s=segs: rechunk_by_words(s, 5), iterations=iters, warmup=2)
    return out


def bench_active_lookup(quick: bool) -> Dict[str, Any]:
    import app.srt_utils as srt_utils

    sizes = [100, 1000, 10000] if quick else [100, 1000, 10000, 100000]
    rng = random.Random(42)
    out: Dict[str, Any] = {}

    for n in sizes:
        segs = _generate_synthetic_segments(n)
        max_t = segs[-1].end + 5.0
        # 500 queries: mix of sequential playback ticks and random seeks + gaps
        queries = [max_t * (i / 250.0) for i in range(250)] + [rng.uniform(0.0, max_t) for _ in range(250)]

        has_index = hasattr(srt_utils, "SegmentIndex")
        if has_index:
            t_build0 = time.perf_counter()
            idx = srt_utils.SegmentIndex(segs)
            t_build1 = time.perf_counter()

            def run_indexed(q_list=queries, index=idx):
                acc = 0
                for q in q_list:
                    acc += index.find_active(q)
                return acc

            res = _measure(run_indexed, iterations=10, warmup=2)
            res["index_build_ms"] = round((t_build1 - t_build0) * 1000.0, 4)
            res["query_count"] = len(queries)
            res["mode"] = "SegmentIndex"
        else:
            def run_linear(q_list=queries, seg_list=segs):
                acc = 0
                for q in q_list:
                    acc += srt_utils.find_active_segment_index(seg_list, q)
                return acc

            res = _measure(run_linear, iterations=5 if n >= 100000 else 10, warmup=1)
            res["query_count"] = len(queries)
            res["mode"] = "find_active_segment_index"

        out[str(n)] = res
    return out


def bench_history(quick: bool) -> Dict[str, Any]:
    import app.config as config_mod
    import app.history as history_mod
    from app.srt_utils import segments_to_srt

    sizes = [100, 500] if quick else [100, 500, 1000]
    sample_segs = _generate_synthetic_segments(80)
    sample_srt = segments_to_srt(sample_segs)
    sample_text = "\n".join(s.text for s in sample_segs)

    orig_cfg = config_mod.HISTORY_FILE
    orig_hist = history_mod.HISTORY_FILE
    out: Dict[str, Any] = {}
    try:
        for n in sizes:
            with tempfile.TemporaryDirectory(prefix="msrt_bench_hist_") as tmp:
                hfile = Path(tmp) / "history.json"
                config_mod.HISTORY_FILE = hfile
                history_mod.HISTORY_FILE = hfile

                # Pre-populate n items on disk directly so we benchmark load + single add/save cleanly
                items = [
                    {
                        "id": f"item-{i}",
                        "created_at": 1_700_000_000.0 + i,
                        "kind": "video",
                        "filename": f"video_{i:04d}.mp4",
                        "source_lang": "en",
                        "words_per_line": 6,
                        "original_text": sample_text,
                        "translated_text": sample_text,
                        "srt_source": sample_srt,
                        "srt_translated": sample_srt,
                    }
                    for i in range(n)
                ]
                hfile.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
                file_size_mb = round(hfile.stat().st_size / (1024 * 1024), 2)

                limit_val = max(1000, n)

                def _new_store(limit=limit_val):
                    try:
                        return history_mod.HistoryStore(max_items=limit)
                    except TypeError:
                        return history_mod.HistoryStore()

                load_res = _measure(_new_store, iterations=5, warmup=1)
                store = _new_store()
                all_res = _measure(lambda s=store: s.all(), iterations=20, warmup=2)
                save_res = _measure(lambda s=store: s._save(), iterations=5, warmup=1)

                out[str(n)] = {
                    "file_size_mb": file_size_mb,
                    "load": load_res,
                    "list_all": all_res,
                    "save": save_res,
                }
    finally:
        config_mod.HISTORY_FILE = orig_cfg
        history_mod.HISTORY_FILE = orig_hist
    return out


def bench_ui_rendering(quick: bool) -> Dict[str, Any]:
    from PyQt6.QtWidgets import QApplication
    from ui.widgets import BidiTextEdit

    app = QApplication.instance() or QApplication([])
    sizes = [100, 1000] if quick else [100, 1000, 5000]
    out: Dict[str, Any] = {}
    for n in sizes:
        segs = _generate_synthetic_segments(n)
        edit = BidiTextEdit()
        set_res = _measure(lambda e=edit, s=segs: e.set_segments(s, "fa"), iterations=3, warmup=1)
        edit.set_segments(segs, "fa")
        indices = [i % n for i in range(0, 200)]

        def run_highlights(e=edit, idx_list=indices):
            for idx in idx_list:
                e.highlight_index(idx)
            # Also test no-op repeated highlights at same index
            for _ in range(200):
                e.highlight_index(idx_list[-1])

        hl_res = _measure(run_highlights, iterations=5, warmup=1)
        edit.deleteLater()
        app.processEvents()
        out[str(n)] = {"set_segments": set_res, "highlight_400_calls": hl_res}
    return out


def bench_mocked_api_requests() -> Dict[str, Any]:
    """Count API requests for deterministic mocked translation workloads."""
    from unittest.mock import MagicMock
    from app.gemini_client import GeminiClient

    segs = _generate_synthetic_segments(450)
    calls = 0

    def fake_post(url, headers=None, json=None, timeout=None, **kwargs):
        nonlocal calls
        calls += 1
        req_text = json["contents"][0]["parts"][0]["text"]
        import json as _json

        items = _json.loads(req_text)
        # Normal complete response
        payload = [{"i": it["i"], "text": f"TR:{it['text']}"} for it in items]
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "candidates": [{
                "finishReason": "STOP",
                "content": {"parts": [{"text": _json.dumps(payload)}]},
            }],
            "usageMetadata": {"totalTokenCount": 500},
        }
        return resp

    client = GeminiClient("test-key-not-real")
    if hasattr(client, "_session"):
        client._session.post = fake_post  # type: ignore[assignment]
    else:
        client._post = fake_post  # type: ignore[assignment]

    t0 = time.perf_counter()
    translated = client.translate_segments(segs, "en", "fa")
    t1 = time.perf_counter()
    return {
        "cue_count": len(segs),
        "translated_count": len(translated),
        "api_request_count": calls,
        "mocked_wall_ms": round((t1 - t0) * 1000.0, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="MSRT local performance benchmark suite")
    parser.add_argument("--quick", action="store_true", help="Run smaller sizes for rapid checks")
    parser.add_argument("--output", type=str, default="", help="Write JSON report to this path")
    args = parser.parse_args()

    report = {
        "environment": _env_metadata(),
        "quick_mode": args.quick,
        "benchmarks": {
            "ffmpeg_pipeline": bench_ffmpeg(args.quick),
            "request_memory": bench_request_memory(),
            "srt": bench_srt(args.quick),
            "active_cue_lookup": bench_active_lookup(args.quick),
            "history": bench_history(args.quick),
            "ui_rendering": bench_ui_rendering(args.quick),
            "mocked_api_requests": bench_mocked_api_requests(),
        },
    }

    text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"Wrote benchmark results to {args.output}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
