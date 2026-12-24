# -*- coding: utf-8 -*-
"""视频清理/去重/合并工具 —— 公共函数。

约定：
- 时间字段使用本地时间字符串 ``YYYY-MM-DD HH:MM:SS``；
- 文件名前导 ``!`` 编码用户星数：1 个 = 2 星，2 个 = 3 星，3 个 = 4 星，4+ 个 = 5 星；
  无前缀通常表示 0/1 星；DB 的 ``file_name`` 不含前缀，``file_path`` 保留真实文件名；
- 删除默认使用 ``send2trash`` 移入废纸篓，可恢复。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime

VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".ts", ".m2ts", ".flv", ".wmv")
TIME_FMT = "%Y-%m-%d %H:%M:%S"


def now_str() -> str:
    return datetime.now().strftime(TIME_FMT)


def stars_from_name(name: str) -> int:
    """从文件名前导 ``!`` 解析用户星数。"""
    n = 0
    for ch in os.path.basename(name):
        if ch == "!":
            n += 1
        else:
            break
    if n == 0:
        return 0
    if n == 1:
        return 2
    if n == 2:
        return 3
    if n == 3:
        return 4
    return 5


def bang_prefix(stars) -> str:
    stars = int(stars or 0)
    return "!" * (stars - 1) if stars >= 2 else ""


def strip_bangs(name: str) -> str:
    return name.lstrip("!")


def split_tags(tags: str | None) -> list[str]:
    out = []
    seen = set()
    for item in (tags or "").split(","):
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def tags_union(*vals) -> str:
    out = []
    seen = set()
    for val in vals:
        for tag in split_tags(val):
            if tag not in seen:
                seen.add(tag)
                out.append(tag)
    return ", ".join(out)


def unique_target_path(directory: str, name: str, taken: set[str] | None = None) -> str:
    """在目标目录中生成不冲突的文件路径（必要时追加 ``_1``、``_2``...）。"""
    taken = taken if taken is not None else set()
    path = os.path.join(directory, name)
    base, ext = os.path.splitext(name)
    n = 1
    while os.path.exists(path) or path in taken:
        path = os.path.join(directory, f"{base}_{n}{ext}")
        n += 1
    taken.add(path)
    return path


def md5_of(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def trash_path(path: str) -> None:
    """把文件/目录移入系统废纸篓。"""
    from send2trash import send2trash

    if path and os.path.exists(path):
        send2trash(path)


def _fps_from_stream(stream: dict) -> float:
    for key in ("avg_frame_rate", "r_frame_rate"):
        raw = stream.get(key) or ""
        try:
            num, den = raw.split("/")
            if float(den):
                return float(num) / float(den)
        except Exception:
            pass
    return 0.0


def probe_video(path: str) -> dict:
    """用 ffprobe 读取视频基础信息（失败时返回带 probe_error 的字典）。"""
    if not os.path.exists(path):
        return {
            "duration": 0, "vduration": 0, "size": 0, "bitrate": 0,
            "width": 0, "height": 0, "fps": 0, "resolution": "",
            "has_video": False, "has_audio": False, "rotation": 0,
            "probe_error": "file not found",
        }
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=duration,size,bit_rate:"
                "stream=codec_type,width,height,duration,r_frame_rate,avg_frame_rate:"
                "stream_tags=rotate:stream_side_data=rotation",
                "-of", "json", path,
            ],
            capture_output=True, text=True, check=False,
        )
        info = json.loads(r.stdout or "{}")
        fmt = info.get("format", {})
        streams = info.get("streams", [])
        v = next((s for s in streams if s.get("codec_type") == "video"), {})
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        w = int(v.get("width") or 0)
        h = int(v.get("height") or 0)
        dur = float(fmt.get("duration") or 0)
        vdur = 0.0
        try:
            vdur = float(v.get("duration") or 0)
        except Exception:
            pass
        if not vdur:
            vdur = dur
        rotation = 0
        tags = v.get("tags") or {}
        if tags.get("rotate") is not None:
            try:
                rotation = int(float(tags["rotate"]))
            except Exception:
                pass
        for sd in v.get("side_data_list") or []:
            if sd.get("rotation") is not None:
                try:
                    rotation = int(float(sd["rotation"]))
                except Exception:
                    pass
        display_w, display_h = w, h
        if abs(rotation) % 180 == 90:
            display_w, display_h = h, w
        return {
            "duration": dur,
            "vduration": vdur,
            "size": int(fmt.get("size") or os.path.getsize(path)),
            "bitrate": float(fmt.get("bit_rate") or 0),
            "width": display_w,
            "height": display_h,
            "fps": _fps_from_stream(v),
            "resolution": f"{display_w}x{display_h}" if display_w and display_h else "",
            "has_video": bool(v),
            "has_audio": has_audio,
            "rotation": rotation,
            "probe_error": "" if r.returncode == 0 else (r.stderr or "")[:200],
        }
    except Exception as e:  # pragma: no cover - 环境异常兜底
        return {
            "duration": 0, "vduration": 0,
            "size": os.path.getsize(path) if os.path.exists(path) else 0,
            "bitrate": 0, "width": 0, "height": 0, "fps": 0,
            "resolution": "", "has_video": False, "has_audio": False,
            "rotation": 0, "probe_error": str(e),
        }


def validate_encoded(path: str, min_duration: float = 1.0, min_size: int = 10_000) -> tuple[bool, object]:
    """检查 ffmpeg 输出文件是否可解析且时长/大小合理。"""
    if not os.path.exists(path) or os.path.getsize(path) < min_size:
        return False, "output missing/too small"
    info = probe_video(path)
    if info.get("probe_error"):
        return False, "ffprobe failed: " + info["probe_error"]
    if not info.get("has_video"):
        return False, "no video stream"
    if info.get("duration", 0) < min_duration:
        return False, f"duration too short: {info.get('duration')}"
    return True, info["vduration"] or info["duration"]
