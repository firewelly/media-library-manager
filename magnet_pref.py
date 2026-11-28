#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
磁链优选共享模块（单一实现，各脚本统一 import）
================================================
collect_missing_magnets / crawl_uncensored_works / magnet_health_check /
javdb_actor_all / build_actor_missing_desktop 的磁力挑选逻辑都收拢到这里。

优选规则（用户设定，2026-11-15 更新，按优先级排序）:
  ① **中文字幕**第一优先：``-UC``（无码破解+中字）> ``-C``（中字）> 有「字幕/中字」标签
  ② **无码破解类型**：LTX破解 > 其他破解（``-U``/``-UC`` 等）> 有码原版
     - LTX（「LTX模型破解」）是新一代无码破解，画质优于传统 ``-U``，名字里出现
       ``LTX``（如 ``[LTX模型破解]XXX-UC``、``XXX-LTX``）即视为 LTX 破解
  ③ **清晰度**：1080p/FHD 最优，4K/720p 可用，8K 及以上不选（设备 1080p–1440p）
  ④ **体积**：5–10GB 最佳，>20GB 仅兜底；VR 类放宽到 5–25GB
  ⑤ 高清标签、体积更接近 7GB 者优先
  兜底：JavDB 页面原始顺序（排在前面的通常做种最好）。
"""

import re
from urllib.parse import unquote

# ---------- 特征检测 ----------

def is_uc_sub(name, tags=None):
    """``-UC`` = 无码破解+中字（注意：单纯"无码破解"≠有字幕）"""
    up = (name or "").upper()
    return bool(re.search(r"[-_.]UC\b|UC\.|[\[（(]?UC[\]）)]", up))


def has_sub(name, tags=None):
    """是否有中文字幕：``-UC`` > ``-C`` > 名字/标签里的「字幕/中字」"""
    tags = " ".join(tags or [])
    name = name or ""
    return bool(is_uc_sub(name)
                or re.search(r"[-_.]C\b|C\.", (name or "").upper())
                or "字幕" in tags or "中字" in tags
                or "中字" in name or "字幕" in name)


def is_ltx(name):
    """LTX 模型破解：``[LTX模型破解]XXX`` / ``XXX-LTX`` 等任何含 LTX 的名字"""
    return bool(re.search(r"LTX", (name or ""), re.IGNORECASE))


def crack_rank(name, tags=None):
    """无码破解类型分档：2=LTX破解（最好） 1=其他无码破解(-U/-UC/无码/破解) 0=有码原版"""
    name = name or ""
    if is_ltx(name):
        return 2
    if is_uc_sub(name, tags) or re.search(r"[-_.]U\b|U\.", (name or "").upper()) \
            or any(k in name for k in ("无码", "無碼", "破解")):
        return 1
    return 0


def res_tier(name):
    """分辨率偏好：1080p 最佳；720p/4K 可用；8K 及以上不选（用户设备 1080p–1440p）"""
    up = (name or "").upper()
    if "8K" in up:
        return 0
    if "1080" in up or "FHD" in up:
        return 3
    if "4K" in up or "2160" in up:
        return 2                      # 4K 允许，但不比 1080p 优先
    if "720" in up:
        return 2
    return 2                          # 名称未标注分辨率：中性


def is_vr(name, code=""):
    """VR 作品体积天生偏大，体积评分放宽"""
    s = f"{name} {code}".upper()
    return any(k in s for k in ("VR", "IPVR", "PRVR", "VRKM", "SAVR", "TMVR", "3DBD"))


def size_tier(mb, vr=False):
    """体积偏好：非 VR 以 5–10GB 最佳、>20GB 最后才选；VR 放宽到 5–25GB"""
    if not mb:
        return 2
    gb = mb / 1024.0
    if vr:
        if 5 <= gb <= 25:
            return 3
        return 2 if gb <= 40 else 1
    if 5 <= gb <= 10:
        return 3
    if 3 <= gb < 5 or 10 < gb <= 15:
        return 2
    if 2 <= gb < 3 or 15 < gb <= 20:
        return 1
    return 0


# ---------- 评分与挑选 ----------

def magnet_score(m):
    """打分元组，越大越优（按模块 docstring 的规则链排序）。

    m: dict，字段 link/name/tags/size_mb 均可选（name 缺省时从 link 的 dn 解析）
    """
    name = m.get("name") or _name_from_link(m.get("link") or "")
    up = (name or "").upper()
    tags = m.get("tags") or []
    sub = has_sub(name, tags)
    return (1 if sub else 0,                        # ① 中文字幕第一优先
            1 if (sub and is_uc_sub(name, tags)) else 0,   #    字幕类里 UC 略优
            res_tier(name),                         # ② 清晰度（1080p > 4K/720p > 8K不选）
            size_tier(m.get("size_mb", 0) or 0, is_vr(name)),   # ③ 体积合理
            crack_rank(name, tags),                 # ④ 破解类型（LTX > 其他破解 > 有码）
            4 if "4K" in up else (3 if ("高清" in " ".join(tags) or "FHD" in up)
                                  else (2 if "HD" in up else 1)),   # ⑤ 高清标签
            -(abs((m.get("size_mb", 0) or 0) - 7 * 1024)))   #    体积接近 7GB


def _name_from_link(link):
    """从磁力链接的 dn 参数里还原资源名（URL 解码）"""
    mm = re.search(r"dn=([^&\s]+)", link or "")
    return unquote(mm.group(1)) if mm else ""


def magnet_hash(link):
    """提取 btih 哈希（小写），失败返回空串"""
    mm = re.search(r"btih:([a-fA-F0-9]{32,40})", link or "")
    return mm.group(1).lower() if mm else ""


def dedupe_links(links):
    """按 btih 去重，保留 JavDB 靠前（做种最好）的那条"""
    seen, out = set(), []
    for link in links or []:
        if not link:
            continue
        h = magnet_hash(link)
        if h and h in seen:
            continue
        if h:
            seen.add(h)
        out.append(link)
    return out


def pick_best_from_links(links):
    """输入原始磁力链接列表（JavDB 顺序），返回优选的一条；空列表返回 None"""
    links = dedupe_links(links)
    if not links:
        return None
    return max(links, key=lambda l: magnet_score({"link": l}))


def pick_best(magnets):
    """输入详情页解析出的磁力 dict 列表（含 name/tags/size_mb），返回优选的一条"""
    if not magnets:
        return None
    return max(magnets, key=magnet_score)
