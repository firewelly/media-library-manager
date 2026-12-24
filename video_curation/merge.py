# -*- coding: utf-8 -*-
"""ffmpeg 合并/重编码工具（合集重剪、片段拼接）。

- 以第一段为基准统一分辨率、帧率、SAR 和像素格式；
- 异向/异分辨率片段等比缩小 + 黑边填充，避免 concat 输入参数不一致；
- 音频统一 44.1kHz 立体声 AAC；
- macOS 优先尝试 VideoToolbox 硬编，失败自动回退 libx264。
"""

from __future__ import annotations

import os
import platform
import subprocess

from .common import probe_video, validate_encoded


def _base_video_args() -> list[str]:
    return ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]


def merge_segments(segments, out_path: str, log_path: str | None = None,
                   prefer_hw: bool = True) -> tuple[bool, object]:
    """把若干片段拼成一个视频。

    segments: [(path, start_seconds, end_seconds), ...]；start/end 为 None 表示整段；
              end 可以是浮点秒数。
    返回 (True, duration) 或 (False, error_message)。
    """
    if not segments:
        return False, "no segments"
    inputs: list[str] = []
    idx_map: dict[str, int] = {}
    for path, _, _ in segments:
        if not os.path.exists(path):
            return False, f"input missing: {path}"
        if path not in idx_map:
            idx_map[path] = len(inputs)
            inputs.append(path)

    base_meta = probe_video(segments[0][0])
    if base_meta.get("probe_error"):
        return False, f"base probe failed: {base_meta['probe_error']}"
    if not base_meta.get("has_audio"):
        return False, "base has no audio stream"

    TW = base_meta.get("width") or 1280
    TH = base_meta.get("height") or 720
    TFPS = base_meta.get("fps") or 30.0
    vnorm = (
        f"fps={TFPS:.3f},"
        f"scale={TW}:{TH}:force_original_aspect_ratio=decrease,"
        f"pad={TW}:{TH}:(ow-iw)/2:(oh-ih)/2:color=black,"
        "setsar=1,format=yuv420p"
    )
    anorm = "aformat=sample_rates=44100:channel_layouts=stereo"

    parts = []
    for k, (path, start, end) in enumerate(segments):
        i = idx_map[path]
        if start is None:
            parts.append(f"[{i}:v]setpts=PTS-STARTPTS,{vnorm}[v{k}]")
            parts.append(f"[{i}:a]asetpts=PTS-STARTPTS,{anorm}[a{k}]")
        else:
            parts.append(
                f"[{i}:v]trim=start={float(start):.3f}:end={float(end):.3f},"
                f"setpts=PTS-STARTPTS,{vnorm}[v{k}]"
            )
            parts.append(
                f"[{i}:a]atrim=start={float(start):.3f}:end={float(end):.3f},"
                f"asetpts=PTS-STARTPTS,{anorm}[a{k}]"
            )
    parts.append(
        "".join(f"[v{k}][a{k}]" for k in range(len(segments)))
        + f"concat=n={len(segments)}:v=1:a=1[vout][aout]"
    )
    filter_complex = ";".join(parts)

    base_cmd = _base_video_args()
    for p in inputs:
        base_cmd += ["-i", p]
    tail = [
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ]

    attempts = []
    if prefer_hw and platform.system() == "Darwin":
        attempts.append(["-c:v", "h264_videotoolbox", "-q:v", "65"])
    attempts.append(["-c:v", "libx264", "-preset", "fast", "-crf", "20"])

    logf = open(log_path, "a", encoding="utf-8") if log_path else None
    try:
        last_err = ""
        for vi, vopt in enumerate(attempts):
            cmd = base_cmd + vopt + tail
            if logf:
                logf.write("CMD: " + " ".join(cmd) + "\n")
                logf.flush()
                r = subprocess.run(cmd, stdout=logf, stderr=logf)
            else:
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0 and r.stderr:
                    last_err = r.stderr[-300:]
            if r.returncode == 0:
                ok, ret = validate_encoded(out_path)
                if ok:
                    return True, ret
                last_err = f"encoded invalid: {ret}"
            else:
                last_err = last_err or f"ffmpeg(v{vi}) failed rc={r.returncode}"
            try:
                if os.path.exists(out_path):
                    os.unlink(out_path)
            except OSError:
                pass
        return False, last_err or "ffmpeg failed"
    finally:
        if logf:
            logf.close()
