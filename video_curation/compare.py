# -*- coding: utf-8 -*-
"""逐帧内容比对与决策生成（重复/包含/合集剪辑识别）。

核心思路：
1. 每秒抽 1 帧，缩放到 48x27 灰度，缓存为 npy；
2. 两两计算帧级最小平均像素差，得到覆盖率矩阵 cov[i][j]：
   i 中有多少比例的帧能在 j 中找到几乎相同的帧；
3. 若 cov[i][j] >= DOM_RATIO 且 j 时长不短于 i，则 i 基本被 j 包含；
   同内容且时长相近时按“分辨率像素 → 码率 → 体积 → 时长”选质量更好的；
4. 覆盖率超过 RELATED_RATIO 的视频连成关联分量；
5. 每个分量选 base（库内原片优先），其余未被覆盖的片段按秒区间追加，
   有效独有内容 >= MIN_UNIQUE 秒才合并；小缝隙 <= GAP_MERGE 秒自动合并；
6. 库内原片所在分量生成 keep_lib / replace_lib；纯暂存分量生成 import_new / merge_new。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

from .common import VIDEO_EXTS, probe_video, strip_bangs


@dataclass
class CompareConfig:
    frame_width: int = 48
    frame_height: int = 27
    threshold: float = 28.0        # 帧匹配阈值（平均像素差 0-255）
    dominance_ratio: float = 0.88  # 判定“被包含”的帧覆盖率
    related_ratio: float = 0.25    # 判定存在实际素材关联的最低覆盖率
    min_unique: int = 30           # 有效独有内容最少秒数
    gap_merge: int = 4             # 独有片段间小缝隙合并秒数
    threads: int = 1               # 抽帧并行度；磁盘密集场景建议 1


class FrameCache:
    """按 path + size + mtime 缓存每秒灰度帧（npy）。"""

    def __init__(self, cache_dir: str, config: CompareConfig):
        self.cache_dir = cache_dir
        self.config = config
        os.makedirs(cache_dir, exist_ok=True)

    def key(self, path: str) -> str:
        st = os.stat(path)
        raw = f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()
        return os.path.join(self.cache_dir, hashlib.sha1(raw).hexdigest()[:16] + ".npy")

    def get(self, path: str) -> np.ndarray:
        cp = self.key(path)
        if os.path.exists(cp):
            return np.load(cp)
        r = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", path,
                "-vf", f"fps=1,scale={self.config.frame_width}:{self.config.frame_height}",
                "-f", "rawvideo", "-pix_fmt", "gray", "-",
            ],
            capture_output=True,
        )
        fw, fh = self.config.frame_width, self.config.frame_height
        data = np.frombuffer(r.stdout, dtype=np.uint8)
        n = len(data) // (fw * fh)
        if n == 0:
            arr = np.zeros((0, fh, fw), dtype=np.uint8)
        else:
            arr = data[: n * fw * fh].reshape(n, fh, fw).copy()
        try:
            np.save(cp, arr)
        except Exception:
            pass
        return arr

    def preload(self, paths: list[str]) -> dict[str, np.ndarray]:
        need = [p for p in dict.fromkeys(paths) if not os.path.exists(self.key(p))]
        if need and self.config.threads > 1:
            with ThreadPoolExecutor(max_workers=self.config.threads) as ex:
                list(ex.map(self.get, need))
        elif need:
            for p in need:
                self.get(p)
        return {p: self.get(p) for p in dict.fromkeys(paths)}


def quality_rank(meta: dict) -> tuple:
    """质量排序：分辨率像素 → 码率 → 体积 → 时长。"""
    return (
        int(meta.get("width") or 0) * int(meta.get("height") or 0),
        round(float(meta.get("bitrate") or 0)),
        int(meta.get("size") or 0),
        float(meta.get("duration") or 0),
    )


def runs_from_bool(mask, gap: int = 4, min_len: int = 30) -> list[list[int]]:
    """把布尔掩码转成 [start, end] 闭区间列表（按秒），合并小缝隙并过滤短片段。"""
    runs = []
    start = None
    for i, val in enumerate(mask):
        if val and start is None:
            start = i
        elif not val and start is not None:
            runs.append([start, i - 1])
            start = None
    if start is not None:
        runs.append([start, len(mask) - 1])
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] <= gap:
            merged[-1][1] = r[1]
        else:
            merged.append(list(r))
    return [r for r in merged if r[1] - r[0] + 1 >= min_len]


def pairwise_min_distance(frames: list[np.ndarray], threshold: float) -> list[list[np.ndarray | None]]:
    """对每对视频计算帧级最小距离数组。

    mind[i][j][t] = 视频 i 第 t 帧到视频 j 所有帧的最小平均像素差。
    分块计算以控制内存占用。
    """
    n = len(frames)
    lens = [len(f) for f in frames]
    flat = [f.reshape(len(f), -1).astype(np.float32) for f in frames]
    mind: list[list[np.ndarray | None]] = [[None] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            md_i = np.full(lens[i], 999.0, dtype=np.float32)
            md_j = np.full(lens[j], 999.0, dtype=np.float32)
            if lens[i] and lens[j]:
                A, B = flat[i], flat[j]
                for si in range(0, lens[i], 128):
                    achunk = A[si:si + 128]
                    for sj in range(0, lens[j], 64):
                        bchunk = B[sj:sj + 64]
                        d = np.abs(achunk[None, :, :] - bchunk[:, None, :]).mean(axis=2)
                        np.minimum(md_i[si:si + 128], d.min(axis=0), out=md_i[si:si + 128])
                        np.minimum(md_j[sj:sj + 64], d.min(axis=1), out=md_j[sj:sj + 64])
            mind[i][j] = md_i
            mind[j][i] = md_j
    return mind


def compute_coverage(mind: list[list[np.ndarray | None]], frames: list[np.ndarray],
                     threshold: float) -> list[list[float]]:
    n = len(frames)
    cov = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i == j:
                cov[i][j] = 1.0
            elif len(frames[i]):
                cov[i][j] = float((mind[i][j] < threshold).sum()) / len(frames[i])
    return cov


def analyze_cluster(files: list[dict], frames: list[np.ndarray], lib_idx: int | None = 0,
                    config: CompareConfig | None = None) -> dict:
    """分析一个簇并返回与 apply 兼容的决策对象。

    files: 每个视频的元数据字典，至少含 idx/role/name/path/duration/frames/size/
           resolution/bitrate/stars/tags（可带 backup/title）；
           files[lib_idx] 是库内原片（若 lib_idx 不为 None）。
    frames: 与 files 等长的每秒灰度帧数组列表。
    """
    config = config or CompareConfig()
    if lib_idx is not None and (lib_idx < 0 or lib_idx >= len(files)):
        raise ValueError("lib_idx out of range")
    n = len(files)
    lens = [len(f) for f in frames]
    metas = [{
        "width": int(str(f.get("resolution") or "0x0").split("x")[0] or 0),
        "height": int((str(f.get("resolution") or "0x0").split("x") + ["0"])[1] or 0),
        "bitrate": f.get("bitrate") or 0,
        "size": f.get("size") or 0,
        "duration": f.get("duration") or 0,
    } for f in files]

    mind = pairwise_min_distance(frames, config.threshold)
    cov = compute_coverage(mind, frames, config.threshold)

    dominated_by: list[int | None] = [None] * n
    for i in range(n):
        cand = []
        for j in range(n):
            if i == j:
                continue
            if cov[i][j] >= config.dominance_ratio and lens[j] >= lens[i] * 0.95 - 2:
                mutual = (cov[j][i] >= config.dominance_ratio and lens[i] >= lens[j] * 0.95 - 2)
                if mutual and quality_rank(metas[j]) <= quality_rank(metas[i]):
                    continue
                cand.append(j)
        if cand:
            dominated_by[i] = max(cand, key=lambda j: (lens[j], quality_rank(metas[j])))

    maximal_all = [i for i in range(n) if dominated_by[i] is None]

    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            if max(cov[i][j], cov[j][i]) >= config.related_ratio:
                union(i, j)
    comps: dict[int, list[int]] = {}
    for i in range(n):
        comps.setdefault(find(i), []).append(i)
    components = list(comps.values())

    def process_component(members: list[int], is_lib_comp: bool) -> dict:
        if len(members) == 1:
            i = members[0]
            if is_lib_comp:
                return {"action": "keep_lib", "base": i, "append": [], "drop": [], "keep": [i]}
            return {"action": "import_new", "base": i, "append": [], "drop": [], "keep": [i]}
        mem_set = set(members)
        maximal = [i for i in members if dominated_by[i] is None or dominated_by[i] not in mem_set]
        if not maximal:
            maximal = list(members)
        if is_lib_comp and lib_idx in maximal:
            base = lib_idx
        else:
            base = max(maximal, key=lambda i: (lens[i], quality_rank(metas[i])))
        others = sorted([i for i in maximal if i != base])
        accepted = [base]
        appended = []
        for i in others:
            dup_list = [mind[i][j] < config.threshold for j in accepted]
            duplicate = np.logical_or.reduce(dup_list) if dup_list else np.zeros(lens[i], dtype=bool)
            runs = runs_from_bool(~duplicate, config.gap_merge, config.min_unique)
            if sum(r[1] - r[0] + 1 for r in runs) >= config.min_unique:
                appended.append({"idx": i, "runs": runs})
                accepted.append(i)
        keep = [base] + [x["idx"] for x in appended]
        drop = [i for i in members if i not in keep]
        if is_lib_comp:
            if appended or base != lib_idx:
                return {"action": "replace_lib", "base": base, "append": appended,
                        "drop": drop, "keep": keep}
            return {"action": "keep_lib", "base": lib_idx, "append": [], "drop": drop, "keep": [lib_idx]}
        if appended:
            return {"action": "merge_new", "base": base, "append": appended,
                    "drop": drop, "keep": keep}
        return {"action": "import_new", "base": base, "append": [], "drop": drop, "keep": [base]}

    actions = []
    for comp in components:
        is_lib_comp = lib_idx is not None and lib_idx in comp
        actions.append(process_component(comp, is_lib_comp))
    actions.sort(key=lambda a: 0 if a["action"] in ("keep_lib", "replace_lib") else 1)

    out_files = []
    for i, f in enumerate(files):
        d = dict(f)
        d.update({
            "idx": i,
            "role": d.get("role") or ("LIB" if i == lib_idx else f"H{i}"),
            "name": d.get("name") or os.path.basename(d.get("path", "")),
            "duration": round(float(d.get("duration") or 0), 2),
            "frames": lens[i],
        })
        out_files.append(d)
    return {
        "files": out_files,
        "cov": [[round(cov[i][j], 3) for j in range(n)] for i in range(n)],
        "dominated_by": dominated_by,
        "maximal": maximal_all,
        "decision": {"actions": actions},
    }


def list_held_files(cluster_dir: str) -> list[str]:
    """收集簇子目录中的视频（忽略根目录输出文件与隐藏文件）。"""
    held = []
    for root, _, fs in os.walk(cluster_dir):
        if os.path.abspath(root) == os.path.abspath(cluster_dir):
            continue
        for name in fs:
            if name.startswith("."):
                continue
            if name.lower().endswith(VIDEO_EXTS):
                held.append(os.path.join(root, name))
    held.sort()
    return held


def review_hold(hold_dir: str, db_rows_by_path: dict[str, dict],
                backup_by_path: dict[str, dict] | None = None,
                backup_by_strip: dict[str, list[dict]] | None = None,
                manifest_items: list[dict] | None = None,
                config: CompareConfig | None = None,
                cache_dir: str | None = None,
                min_cluster: int | None = None,
                max_cluster: int | None = None,
                clusters: set[int] | None = None,
                progress=None) -> list[dict]:
    """扫描 hold_dir 下的 cluster_* 目录并生成 review JSON 列表。"""
    import glob
    import sqlite3  # noqa: F401  (仅用于类型提示兼容)

    config = config or CompareConfig()
    cache_dir = cache_dir or os.path.join(hold_dir, "_frame_cache")
    cache = FrameCache(cache_dir, config)
    backup_by_path = backup_by_path or {}
    backup_by_strip = backup_by_strip or {}
    by_cluster_manifest: dict[int, list[dict]] = {}
    for it in manifest_items or []:
        by_cluster_manifest.setdefault(int(it["cluster"]), []).append(it)

    cluster_dirs = []
    for d in sorted(glob.glob(os.path.join(hold_dir, "cluster_*"))):
        base = os.path.basename(d)
        try:
            cid = int(base.split("_", 1)[1])
        except Exception:
            continue
        if min_cluster is not None and cid < min_cluster:
            continue
        if max_cluster is not None and cid > max_cluster:
            continue
        if clusters and cid not in clusters:
            continue
        cluster_dirs.append((cid, d))

    all_paths = []
    clusters_data = []
    for cid, d in cluster_dirs:
        syms = []
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if os.path.islink(p):
                syms.append(os.readlink(p))
        sym = syms[0] if syms else None
        if len(syms) > 1 and progress:
            progress(f"WARN cluster {cid}: {len(syms)} symlinks, use first")
        held = list_held_files(d)
        paths = ([sym] if sym else []) + held
        clusters_data.append((cid, sym, held, paths))
        all_paths.extend(paths)

    if progress:
        progress(f"clusters={len(clusters_data)} files={len(all_paths)}")
    frames_by_path = cache.preload(all_paths)

    results = []
    for idx, (cid, sym, held, paths) in enumerate(clusters_data):
        lib_idx = 0 if sym else None
        files = []
        for i, p in enumerate(paths):
            meta = probe_video(p)
            entry = {
                "idx": i,
                "role": "LIB" if i == lib_idx else f"H{i if lib_idx is None else i - 1}",
                "name": os.path.basename(p),
                "path": p,
                "duration": meta["duration"],
                "size": meta["size"],
                "resolution": meta["resolution"],
                "bitrate": meta["bitrate"],
                "width": meta["width"],
                "height": meta["height"],
                "stars": 0,
                "tags": "",
                "title": os.path.splitext(strip_bangs(os.path.basename(p)))[0],
            }
            if i == lib_idx:
                row = db_rows_by_path.get(p)
                if row:
                    entry["stars"] = row.get("stars") or 0
                    entry["tags"] = row.get("tags") or ""
                    entry["title"] = row.get("title") or entry["title"]
            else:
                stripped = strip_bangs(os.path.basename(p))
                bk = None
                for it in by_cluster_manifest.get(cid, []):
                    if strip_bangs(os.path.basename(it.get("moved", ""))) == stripped:
                        bk = backup_by_path.get(it.get("orig", ""))
                        if bk:
                            break
                if bk is None and backup_by_strip.get(stripped):
                    bk = backup_by_strip[stripped][0]
                if bk:
                    entry["backup"] = bk
                    entry["stars"] = bk.get("stars") or 0
                    entry["tags"] = bk.get("tags") or ""
                    entry["title"] = bk.get("title") or entry["title"]
            files.append(entry)
        frames = [frames_by_path[p] for p in paths]
        info = analyze_cluster(files, frames, lib_idx=lib_idx, config=config)
        info["cluster"] = cid
        results.append(info)
        if progress:
            actions = info["decision"]["actions"]
            compact = [(a["action"], a["base"], [x["idx"] for x in a["append"]], a["drop"]) for a in actions]
            progress(f"[{idx + 1}/{len(clusters_data)}] c{cid} files={len(files)} => {compact}")
    return results


def summarize_review(review: list[dict]) -> Counter:
    cnt: Counter = Counter()
    for item in review:
        for action in item["decision"]["actions"]:
            cnt[action["action"]] += 1
    return cnt
