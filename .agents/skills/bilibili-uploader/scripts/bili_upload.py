import asyncio
import difflib
import hashlib
import json
import os
import re
import sys
import time
import shutil
import subprocess
from bilibili_api import video_uploader, Credential, sync
from bilibili_api.video_uploader import VideoUploaderEvents, Lines
from bilibili_api.utils.network import Api, get_api, request_settings

request_settings.set_timeout(60)

# Patch _probe to guarantee a fallback line when all CDN probes fail.
# Without this, _probe() returns None if every CDN probe times out,
# and VideoUploader._preupload crashes with 'NoneType' is not subscriptable.
_orig_probe = video_uploader._probe


async def _safe_probe():
    result = await _orig_probe()
    if result is None:
        first_line = next(iter(video_uploader.LINES_INFO.values()))
        print("⚠️ B站线路探测全部失败，使用默认线路 fallback。", flush=True)
        return first_line
    return result


video_uploader._probe = _safe_probe

# The shared *.bilivideo.com edge certificate expired (notAfter 2026-07-11),
# so every upcdn line fails TLS while the mirrorcos edge still serves a valid
# certificate. Keep verification on and only rewrite the upload endpoint host.
_MIRROR_HOST = os.environ.get("BILI_UPLOAD_MIRROR", "upos-sz-mirrorcos.bilivideo.com")
_orig_switch_endpoint = video_uploader.VideoUploader._switch_upload_endpoint


def _mirror_switch_endpoint(preupload, line=None):
    preupload = _orig_switch_endpoint(preupload, line)
    endpoint = preupload.get("endpoint") or ""
    if endpoint:
        preupload["endpoint"] = re.sub(r"^//[^/]+", "//" + _MIRROR_HOST, endpoint)
    return preupload


# Route GLM models through Bailian (Dashscope) instead of Zhipu
os.environ.setdefault("ACTIVE_LLM_VENDOR", "Alibaba (Bailian)")

_COMMON_DIRS = (
    "/Users/shanfu/cc/Library/Tools/common",
    "/Users/shanfu/cc/Library/Tools/autosub/Library/Tools/common",
)
for _common_dir in _COMMON_DIRS:
    if os.path.isdir(_common_dir) and _common_dir not in sys.path:
        sys.path.insert(0, _common_dir)
try:
    from llm_utils import get_client as _get_llm_client, LLMProvider as _LLMProvider
    _LLM_AVAILABLE = True
except Exception:
    _LLM_AVAILABLE = False
try:
    from cover_utils import generate_platform_covers
    _COVER_UTILS_AVAILABLE = True
except Exception:
    _COVER_UTILS_AVAILABLE = False
try:
    from subtitle_title import SubtitleTitleError, build_subtitle_grounded_title
    _SUBTITLE_TITLE_AVAILABLE = True
except Exception:
    SubtitleTitleError = ValueError
    _SUBTITLE_TITLE_AVAILABLE = False

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_COOKIES = os.path.join(SKILL_DIR, "assets", "cookies.json")
PRE_INFO_CACHE_PATH = os.path.join(SKILL_DIR, "assets", "pre_info_cache.json")
PRE_INFO_CACHE_TTL_SECONDS = 600


def _normalize_bili_tags(tags):
    """Keep tags within Bilibili's 12-count / 20-character submission limits."""
    normalized = []
    seen = set()
    for raw in tags or []:
        tag = str(raw or "").replace(",", " ").replace("，", " ").strip()
        if not tag:
            continue
        if len(tag) > 20:
            acronym = re.search(r"[（(]\s*([A-Za-z0-9]{2,20})\s*[)）]", tag)
            tag = acronym.group(1) if acronym else tag[:20].rstrip()
        key = tag.casefold()
        if not tag or key in seen:
            continue
        normalized.append(tag)
        seen.add(key)
        if len(normalized) >= 12:
            break
    return normalized or ["人工智能", "AI"]


def _credential_fingerprint(cookies):
    """Identify a cache entry without persisting credential values."""
    material = "|".join(
        str(cookies.get(key, ""))
        for key in ("SESSDATA", "bili_jct", "buvid3", "buvid4")
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _load_cached_pre_info(cookies, now=None):
    try:
        with open(PRE_INFO_CACHE_PATH, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("credential_fingerprint") != _credential_fingerprint(cookies):
        return None
    try:
        saved_at = float(payload.get("saved_at", 0))
    except (TypeError, ValueError):
        return None
    current_time = time.time() if now is None else now
    if current_time - saved_at > PRE_INFO_CACHE_TTL_SECONDS:
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) and data else None


def _save_cached_pre_info(cookies, pre_info):
    if not isinstance(pre_info, dict) or not pre_info:
        return
    payload = {
        "credential_fingerprint": _credential_fingerprint(cookies),
        "saved_at": time.time(),
        "data": pre_info,
    }
    os.makedirs(os.path.dirname(PRE_INFO_CACHE_PATH), exist_ok=True)
    temporary_path = PRE_INFO_CACHE_PATH + ".tmp"
    try:
        with open(temporary_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporary_path, PRE_INFO_CACHE_PATH)
    except OSError:
        try:
            os.remove(temporary_path)
        except OSError:
            pass


def _autosub_llm_default():
    try:
        p = "/Users/shanfu/cc/Library/Tools/autosub/settings.json"
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                s = json.load(f)
            return s.get("llm_model", "glm-5.2"), s.get("llm_vendor", "dashscope").lower().replace(" (bailian)", "dashscope")
    except: pass
    return "glm-5.2", "dashscope"

def _srt_ts_to_sec(ts):
    """Convert '00:01:02,500' -> 62.5 seconds."""
    ts = ts.replace(",", ".")
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def _parse_srt_blocks(path):
    """Parse SRT into [{'index': str, 'start': float, 'end': float, 'text': str}]."""
    blocks = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
    except Exception:
        return blocks
    for chunk in re.split(r'\n\s*\n', content.strip()):
        lines = [l.strip() for l in chunk.split('\n') if l.strip()]
        if len(lines) < 2:
            continue
        idx = lines[0] if lines[0].isdigit() else str(len(blocks) + 1)
        time_line = None
        text_lines = []
        for l in lines[1:]:
            if '-->' in l:
                time_line = l
            else:
                text_lines.append(l)
        start = end = 0.0
        if time_line:
            m = re.match(r'(\d{2}:\d{2}:\d{2}[,.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,.]\d{3})', time_line)
            if m:
                start = _srt_ts_to_sec(m.group(1))
                end = _srt_ts_to_sec(m.group(2))
        blocks.append({'index': idx, 'start': start, 'end': end, 'text': ' '.join(text_lines)})
    return blocks


def _load_ad_block_ids(base):
    """Read <base>.ad_segments.json (from smart_translate.detect_ad_segments)
    and return the set of ad block indices to exclude."""
    ids = set()
    ad_path = base + ".ad_segments.json"
    if not os.path.exists(ad_path):
        return ids
    try:
        with open(ad_path, "r", encoding="utf-8") as f:
            segs = json.load(f)
        for seg in segs:
            try:
                si, ei = int(seg.get("start_block")), int(seg.get("end_block"))
                for i in range(si, ei + 1):
                    ids.add(str(i))
            except (ValueError, TypeError):
                continue
    except Exception:
        pass
    return ids


def _read_subtitle_text(video_path, max_chars=30000):
    """Read subtitle text for tag/description generation.

    Fixes vs. the old version:
    1. Excludes ad/sponsor blocks via <base>.ad_segments.json when present,
       so intro/midroll ads no longer leak into tags/description.
    2. Samples evenly across the WHOLE transcript instead of just the head,
       so the LLM sees representative content from start to end.
    3. For long videos (1hr+), sends up to 30K chars and 300 sampled blocks
       (up from 6K/40) so the LLM gets comprehensive coverage, not just a
       few hundred chars that bias tags toward the opening minutes.
    """
    base = os.path.splitext(video_path)[0]
    if base.endswith("_hardsub"):
        base = base[:-8]
    sub_path = None
    blocks = []
    for suffix in [".bi.srt", ".srt", ".cn.srt"]:
        p = base + suffix
        if os.path.exists(p):
            sub_path = p
            blocks = _parse_srt_blocks(p)
            break
    if not blocks:
        return None, None

    ad_ids = _load_ad_block_ids(base)
    content = [b for b in blocks if str(b['index']) not in ad_ids and b['text']]
    if not content:
        content = [b for b in blocks if b['text']] or blocks

    texts = [b['text'] for b in content]
    full = " ".join(texts)
    if len(full) <= max_chars:
        return full, sub_path
    # Even sampling across the whole transcript: take more blocks for longer
    # videos so the LLM sees representative content from start to end.
    sample_count = min(300, len(texts))
    step = max(1, len(texts) // sample_count)
    sampled = texts[::step]
    return (" ".join(sampled))[:max_chars], sub_path

def _generate_tags_via_llm(subtitle_text, title, source_label, llm_provider="dashscope", llm_model="glm-5.2"):
    if not _LLM_AVAILABLE: return None
    try:
        client = _get_llm_client()
        out = client.generate_content(
            f"""根据以下视频字幕内容，生成5-8个适合B站的标签。
每个标签2-6个字，用逗号分隔，包含核心主题、人物、技术概念。
不要使用泛标签，要具体。

视频标题：{title}
字幕内容（{source_label}）：
{subtitle_text}

只输出标签，逗号分隔。""",
            model_name=llm_model
        )
        if out:
            tags = [t.strip() for t in re.split(r'[,，、\n]', out.strip()) if t.strip()]
            if tags: return tags[:10]
    except Exception as e:
        print(f">>> LLM标签生成失败: {e}")
    return None

def build_description(video_path, title, description, llm_provider="dashscope", llm_model="glm-5.2"):
    if description: return description.strip()
    sub_text, sub_src = _read_subtitle_text(video_path)
    if sub_text and _LLM_AVAILABLE:
        try:
            client = _get_llm_client()
            out = client.generate_content(
                f"""根据以下视频字幕，写一段100-200字的视频简介。简洁有力，概括核心内容，不要AI味。

视频标题：{title}
字幕内容：
{sub_text}

只输出简介内容。""",
                model_name=llm_model
            )
            if out:
                print(f">>> 简介来源：根据字幕内容总结（{os.path.basename(sub_src)}）")
                return out.strip()
        except Exception as e:
            print(f">>> LLM简介生成失败: {e}")
    print(">>> 简介来源：使用标题作为简介")
    return title

def build_title(
    video_path,
    original_title,
    llm_provider="dashscope",
    llm_model="glm-5.2",
):
    """Generate a restrained Bilibili form title from subtitle content.

    The filename title is intentionally not used as LLM context or as a
    fallback. Every automatic title must either be validated against exact
    subtitle evidence or be an exact extractive subtitle clause.
    """
    if not _SUBTITLE_TITLE_AVAILABLE:
        raise SubtitleTitleError("subtitle_title module is unavailable")
    client = _get_llm_client() if _LLM_AVAILABLE else None
    grounded = build_subtitle_grounded_title(
        video_path,
        llm_client=client,
        model_name=llm_model,
        max_title_chars=48,
        min_title_chars=12,
        platform_hint="B站表单标题应平实、准确、克制，不要照搬封面标题。",
        title_style="plain",
    )
    print(f">>> 标题来源：{grounded.source}（{os.path.basename(grounded.subtitle_path)}）")
    print(f"    原标题: {original_title}")
    print(f"    新标题: {grounded.title}")
    for fragment in grounded.evidence:
        print(f"    字幕证据: {fragment}")
    return grounded.title


def build_cover_title(
    video_path,
    llm_provider="dashscope",
    llm_model="glm-5.2",
    attribution=None,
):
    """Generate the separate editorial headline rendered on Bilibili covers."""
    if not _SUBTITLE_TITLE_AVAILABLE:
        raise SubtitleTitleError("subtitle_title module is unavailable")
    client = _get_llm_client() if _LLM_AVAILABLE else None
    grounded = build_subtitle_grounded_title(
        video_path,
        llm_client=client,
        model_name=llm_model,
        max_title_chars=48,
        min_title_chars=12,
        platform_hint="B站封面标题可以更有信息量，但仍要专业、克制。",
        title_style="cover_headline",
        attribution=attribution,
    )
    print(f">>> 封面标题来源：{grounded.source}（{os.path.basename(grounded.subtitle_path)}）")
    print(f"    封面标题: {grounded.title}")
    for fragment in grounded.evidence:
        print(f"    字幕证据: {fragment}")
    return grounded.title


def _generate_bili_covers(video_path, title):
    """Generate Bilibili's 16:9 upload cover and 4:3 companion asset."""
    if not _COVER_UTILS_AVAILABLE:
        print(">>> ❌ 封面生成模块不可用，已停止上传")
        return None, None
    try:
        wide_path, four_by_three_path = generate_platform_covers(
            video_path,
            "bilibili",
            title,
        )
        return wide_path, four_by_three_path
    except Exception as e:
        print(f">>> ❌ 生成B站封面失败: {e}")
        return None, None

def find_ffmpeg():
    try:
        subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "ffmpeg"
    except:
        for p in ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"]:
            if os.path.exists(p): return f'"{p}"'
    return None

def extract_best_cover(ffmpeg_exe, video_path, cover_path):
    import tempfile
    candidates = []
    try:
        dur_out = subprocess.check_output(f'{ffmpeg_exe} -i "{video_path}" 2>&1', shell=True, text=True, errors="ignore")
        m = re.search(r'Duration:\s*(\d+):(\d+):(\d+)', dur_out)
        if m:
            total = int(m.group(1))*3600 + int(m.group(2))*60 + int(m.group(3))
            timestamps = [max(1, total//4), max(1, total//3), max(1, total//2)]
        else: timestamps = [1, 5, 10]
    except: timestamps = [1, 5, 10]
    for ts in timestamps:
        tmp = tempfile.mktemp(suffix=".jpg")
        try:
            subprocess.run(f'{ffmpeg_exe} -ss {ts} -i "{video_path}" -vframes 1 -q:v 2 "{tmp}" -y',
                          shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if os.path.exists(tmp) and os.path.getsize(tmp) > 5000:
                try:
                    from PIL import Image
                    img = Image.open(tmp)
                    pixels = list(img.getdata())  # TODO: Pillow 14 migration to get_flattened_data
                    if pixels:
                        avg = sum(sum(p[:3]) for p in pixels) / (len(pixels) * 3)
                        candidates.append((avg, tmp))
                        continue
                except: pass
            os.remove(tmp)
        except: pass
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        brightness, best = candidates[0]
        for _, tmp in candidates[1:]:
            try: os.remove(tmp)
            except: pass
        shutil.copy2(best, cover_path)
        try: os.remove(best)
        except: pass
        print(f">>> 封面已选择 (亮度评分: {int(brightness)}/255)")
    else:
        subprocess.run(f'{ffmpeg_exe} -ss 1 -i "{video_path}" -vframes 1 -q:v 2 "{cover_path}" -y',
                      shell=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def _iter_bili_partitions(pre_info):
    """Yield Bilibili's currently accepted second-level partitions."""
    for top in pre_info.get("typelist", []) or []:
        if not top.get("show", True):
            continue
        for child in top.get("children", []) or []:
            if child.get("show", True) and child.get("id") is not None:
                yield top, child


def _partition_label(top, child):
    return f"{top.get('name', '')}-{child.get('name', '')}"


def _normalize_partition_name(value):
    value = re.sub(r"\s*\(\d+\)\s*$", "", str(value or ""))
    return value.strip().casefold()


def _resolve_partition_by_name(pre_info, wanted_name):
    """Resolve a GUI label, full path, or child name against official data."""
    raw_name = str(wanted_name or "")
    id_match = re.search(r"\((\d+)\)\s*$", raw_name)
    wanted = _normalize_partition_name(raw_name)
    if not wanted:
        return None
    exact = []
    fuzzy = []
    for top, child in _iter_bili_partitions(pre_info):
        label = _partition_label(top, child)
        candidates = (_normalize_partition_name(label),
                      _normalize_partition_name(child.get("name")))
        if wanted in candidates:
            exact.append((child["id"], label))
            continue
        if id_match and child["id"] == int(id_match.group(1)):
            continue
        score = max(difflib.SequenceMatcher(None, wanted, item).ratio()
                    for item in candidates)
        if score >= 0.82:
            fuzzy.append((score, child["id"], label))
    if exact:
        return exact[0]
    if fuzzy:
        fuzzy.sort(reverse=True)
        return fuzzy[0][1:]
    return None


def _partition_exists(pre_info, tid):
    try:
        wanted = int(tid)
    except (TypeError, ValueError):
        return False
    return any(child["id"] == wanted
               for _top, child in _iter_bili_partitions(pre_info))


def _validate_explicit_partition(pre_info, tid, category_name=None):
    """Drop a stale tid, especially when B站 reuses ids across partitions."""
    if tid is None:
        return None
    try:
        wanted = int(tid)
    except (TypeError, ValueError):
        return None
    if not _partition_exists(pre_info, wanted):
        return None
    if category_name:
        resolved = _resolve_partition_by_name(pre_info, category_name)
        if not resolved or resolved[0] != wanted:
            return None
    return wanted


# B站 2026-12 启用新分区体系（pre_info.type_mode == 2）：投稿接口仍接受旧
# tid，但稿件最终按 human_type2 归入新顶级分区。只提交旧 tid 时，B站会把
# 科技类内容统一映射到“人工智能 / AI杂谈”，导致 GUI 里选的分区不生效。
# 这里把旧分区映射到新顶级分区；科技下的二级分区单独拆分。
_OLD_TOP_TO_NEW_HUMAN_TYPE = {
    160: 1030,  # 生活 -> 生活兴趣
    4: 1008,    # 游戏 -> 游戏
    5: 1002,    # 娱乐 -> 娱乐
    36: 1010,   # 知识 -> 知识
    181: 1001,  # 影视 -> 影视
    3: 1003,    # 音乐 -> 音乐
    1: 1005,    # 动画 -> 动画
    155: 1014,  # 时尚 -> 时尚美妆
    211: 1020,  # 美食 -> 美食
    223: 1013,  # 汽车 -> 汽车
    234: 1018,  # 运动 -> 体育运动
    188: 1012,  # 科技 -> 科技数码（默认）
    217: 1024,  # 动物圈 -> 动物
    129: 1004,  # 舞蹈 -> 舞蹈
    167: 1005,  # 国创 -> 动画
    119: 1007,  # 鬼畜 -> 鬼畜
    177: 1001,  # 纪录片 -> 影视
    13: 1001,   # 番剧 -> 影视
    11: 1001,   # 电视剧 -> 影视
    23: 1001,   # 电影 -> 影视
}

_TECH_CHILD_TO_NEW_HUMAN_TYPE = {
    230: 1011,  # 软件应用 -> 人工智能
    231: 1011,  # 计算机技术 -> 人工智能
    95: 1012,   # 数码 -> 科技数码
    232: 1012,  # 科工机械 -> 科技数码
    233: 1012,  # 极客DIY -> 科技数码
}


def resolve_human_type2(pre_info, tid, category_name=None):
    """Map a legacy partition to B站's new top-level human_type2 id."""
    try:
        if int(pre_info.get("type_mode") or 0) != 2:
            return None
    except (TypeError, ValueError):
        return None

    old_tid = None
    try:
        old_tid = int(tid) if tid is not None else None
    except (TypeError, ValueError):
        old_tid = None
    if old_tid is None and category_name:
        resolved = _resolve_partition_by_name(pre_info, category_name)
        if resolved:
            old_tid = resolved[0]
    if old_tid is None:
        return None

    if old_tid in _TECH_CHILD_TO_NEW_HUMAN_TYPE:
        return _TECH_CHILD_TO_NEW_HUMAN_TYPE[old_tid]
    if old_tid in _OLD_TOP_TO_NEW_HUMAN_TYPE:
        return _OLD_TOP_TO_NEW_HUMAN_TYPE[old_tid]
    for top, child in _iter_bili_partitions(pre_info):
        if child["id"] == old_tid:
            return _OLD_TOP_TO_NEW_HUMAN_TYPE.get(top["id"])
    return None


def _keyword_in_text(text, keyword):
    if keyword.isascii():
        return bool(re.search(
            rf"(?<![A-Z0-9]){re.escape(keyword)}(?![A-Z0-9])",
            text,
        ))
    return keyword in text


def _resolve_preferred_partition(pre_info, aliases, description_keywords):
    resolved = _resolve_partition_by_name(pre_info, aliases[0])
    if resolved:
        return resolved
    for alias in aliases[1:]:
        resolved = _resolve_partition_by_name(pre_info, alias)
        if resolved:
            return resolved
    # If B站 renames a partition, its official description is the next best
    # signal and avoids submitting a stale tid.
    for _top, child in _iter_bili_partitions(pre_info):
        haystack = (
            str(child.get("name", "")) + str(child.get("description", ""))
        )
        if any(keyword in haystack for keyword in description_keywords):
            return child["id"], _partition_label(_top, child)
    return None


def get_smart_partition(pre_info, match_context, full_text, category_name=None):
    if category_name:
        resolved = _resolve_partition_by_name(pre_info, category_name)
        if resolved:
            return resolved
        print(
            f">>> ⚠️ 无法在官方最新分区中找到 '{category_name}'，"
            "将按视频内容重新选择。"
        )

    text = f"{match_context} {full_text}".upper()
    rules = (
        (
            ("科技-计算机技术", "计算机技术", "软件应用"),
            ("人工智能", "大数据", "软件开发", "软硬件开发"),
            ("编程", "代码", "软件", "算法", "大数据", "深度学习",
             "人工智能", "AI", "LLM", "GPT", "CODE", "PYTHON", "SOFTWARE",
             "ENGINEER", "STARTUP", "PALANTIR", "AGENT"),
        ),
        (
            ("知识-财经商业", "财经商业"),
            ("财经", "商业", "经济金融"),
            ("投资", "股票", "基金", "金融", "财经", "商业", "经济",
             "FINANCE", "MARKET"),
        ),
        (
            ("知识-职业职场", "职业职场"),
            ("职场", "职业", "求职"),
            ("职业", "求职", "面试", "职场", "简历", "CAREER", "JOB",
             "INTERVIEW"),
        ),
    )
    for aliases, description_keywords, keywords in rules:
        if any(_keyword_in_text(text, keyword) for keyword in keywords):
            resolved = _resolve_preferred_partition(
                pre_info, aliases, description_keywords
            )
            if resolved:
                return resolved

    resolved = _resolve_preferred_partition(
        pre_info,
        ("科技-计算机技术", "计算机技术", "软件应用"),
        ("人工智能", "大数据", "软件开发", "软硬件开发"),
    )
    if resolved:
        return resolved
    raise ValueError("B站预上传信息中没有可用投稿分区")

# ---------------------------------------------------------------------------
# 合集 (UGC season) binding
#
# The archive submit endpoint bilibili_api uses (/x/vu/web/add/v3) has no
# season field, so putting season_id into the upload meta is silently dropped
# by B站. A video joins a 合集 only through the creative-center season API,
# after the archive exists and has an aid and a cid. Endpoints verified
# against a live account on 2026-11-28:
#   GET  /x2/creative/web/seasons                     列表（含 sections）
#   GET  /x2/creative/web/season/sections?seasonId=   单个合集的分区
#   POST /x2/creative/web/season/add                  新建合集，返回 season_id
#   POST /x2/creative/web/season/section/episodes/add 把稿件加入合集
#   GET  /x/web/archives                              自己的稿件（含 aid/cid）
# ---------------------------------------------------------------------------

SEASON_API_BASE = "https://member.bilibili.com/x2/creative/web"
SEASON_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SEASON_FUZZY_THRESHOLD = 0.75


def _season_headers(cookies, json_body=False, referer="https://member.bilibili.com/platform/upload/video/season"):
    parts = [
        f"SESSDATA={cookies['SESSDATA']}",
        f"bili_jct={cookies['bili_jct']}",
        f"buvid3={cookies['buvid3']}",
    ]
    if cookies.get("buvid4"):
        parts.append(f"buvid4={cookies['buvid4']}")
    headers = {
        "User-Agent": SEASON_USER_AGENT,
        "Referer": referer,
        "Cookie": "; ".join(parts),
    }
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


async def _season_get(cookies, path, params):
    import httpx
    async with httpx.AsyncClient(timeout=25) as client:
        resp = await client.get(SEASON_API_BASE + path, params=params,
                                headers=_season_headers(cookies))
    if resp.status_code != 200:
        raise RuntimeError(f"GET {path} -> HTTP {resp.status_code}")
    return resp.json()


async def _season_post(cookies, path, body):
    import httpx
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    async with httpx.AsyncClient(timeout=25) as client:
        resp = await client.post(SEASON_API_BASE + path,
                                 params={"csrf": cookies["bili_jct"]},
                                 content=payload,
                                 headers=_season_headers(cookies, json_body=True))
    if resp.status_code != 200:
        raise RuntimeError(f"POST {path} -> HTTP {resp.status_code}")
    return resp.json()


def _parse_sections(raw_sections):
    return [
        {"id": s.get("id"), "title": s.get("title") or "", "ep_count": s.get("epCount", 0)}
        for s in (raw_sections or []) if isinstance(s, dict) and s.get("id")
    ]


async def fetch_seasons(cookies):
    """List every 合集 on the account together with its sections."""
    seasons = []
    pn = 1
    while True:
        payload = await _season_get(cookies, "/seasons", {"pn": pn, "ps": 20})
        if payload.get("code") != 0:
            raise RuntimeError(
                f"B站合集列表返回 code={payload.get('code')} message={payload.get('message')}"
            )
        data = payload.get("data") or {}
        items = data.get("seasons") or []
        for item in items:
            meta = (item or {}).get("season") or {}
            if not meta.get("id"):
                continue
            seasons.append({
                "season_id": meta["id"],
                "title": meta.get("title") or "",
                "sections": _parse_sections((item.get("sections") or {}).get("sections")),
            })
        total = int((data.get("page") or {}).get("total") or data.get("total") or 0)
        if not items or pn * 20 >= total:
            break
        pn += 1
    return seasons


async def fetch_season_sections(cookies, season_id):
    payload = await _season_get(cookies, "/season/sections",
                                {"seasonId": int(season_id), "pn": 1, "ps": 20})
    if payload.get("code") != 0:
        raise RuntimeError(
            f"读取合集分区失败 code={payload.get('code')} message={payload.get('message')}"
        )
    return _parse_sections((payload.get("data") or {}).get("sections"))


def primary_section(sections):
    """B站 auto-creates a single 正片 section; prefer it over any extra ones."""
    for sec in sections or []:
        if sec.get("title") == "正片":
            return sec
    return (sections or [None])[0]


async def add_episode_to_season(cookies, section_id, aid, cid, title):
    body = {
        "sectionId": int(section_id),
        "episodes": [{
            "aid": int(aid),
            "cid": int(cid),
            "title": title or "",
            "videoTitle": "",
            "archiveTitle": "",
        }],
    }
    return await _season_post(cookies, "/season/section/episodes/add", body)


async def create_season(cookies, title, cover_url="", desc=""):
    # B站 rejects /season/add with -400 when cover is empty, so a cover URL is
    # mandatory even though the field looks optional.
    body = {"title": title, "desc": desc or "", "cover": cover_url or "",
            "isEnd": 0, "season_price": 0}
    payload = await _season_post(cookies, "/season/add", body)
    if payload.get("code") != 0:
        raise RuntimeError(
            f"新建合集失败 code={payload.get('code')} message={payload.get('message')}"
        )
    return payload.get("data")


async def _member_archives_page(cookies, pn, ps=25):
    """One page of the uploader's own archive list (member side, no 412 risk)."""
    import httpx
    headers = _season_headers(
        cookies, referer="https://member.bilibili.com/platform/upload-manager/article")
    async with httpx.AsyncClient(timeout=25) as client:
        resp = await client.get(
            "https://member.bilibili.com/x/web/archives",
            params={"pn": pn, "ps": ps, "status": "pubed", "coop": 1,
                    "interactive": 1, "tid": 0, "order": "senddate"},
            headers=headers)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")
    return (resp.json().get("data") or {}).get("arc_audits") or []


def _normalize_season_title(name):
    return re.sub(r"[\s\-_/\\·、,，.。:：;；'\"’‘”!！?？()（）\[\]【】]+", "",
                  (name or "")).upper()


def match_season_by_name(seasons, target):
    """Look an explicit name up in the season list. Returns (season, score)."""
    norm = _normalize_season_title(target)
    if not norm:
        return None, 0.0
    best, best_score = None, 0.0
    for season in seasons:
        candidate = _normalize_season_title(season.get("title"))
        if not candidate:
            continue
        if candidate == norm:
            return season, 1.0
        score = difflib.SequenceMatcher(None, norm, candidate).ratio()
        if norm in candidate or candidate in norm:
            score = max(score, 0.85)
        if score > best_score:
            best, best_score = season, score
    return best, best_score


def score_season_by_text(season, haystack):
    """Generic relevance signal: the season name shows up in the video text."""
    text = (haystack or "").upper()
    title = (season.get("title") or "").strip()
    if not title or not text:
        return 0
    if title.upper() in text:
        return 60
    for part in re.split(r"[/、,，\s\-_]+", title):
        part = part.strip().upper()
        if len(part) >= 2 and part in text:
            return 40
    return 0


def select_season_via_llm(seasons, title, description, subtitle_text, llm_model="glm-5.2"):
    """Ask the LLM to pick one of the existing 合集, or none of them."""
    if not _LLM_AVAILABLE or not seasons:
        return None
    listing = "\n".join(f"{i}. {s['title']}" for i, s in enumerate(seasons, 1))
    prompt = f"""下面是这个B站账号已有的合集：
{listing}

判断下面这条视频应该归入哪一个合集。

视频标题：{title}
视频简介：{(description or '').strip()[:400]}
字幕摘录：{(subtitle_text or '').strip()[:2500]}

要求：
1. 只能从上面的列表里选，输出时名称必须与列表完全一致。
2. 视频主题确实不属于任何一个合集时，输出：无
3. 只输出合集名称或“无”，不要解释。"""
    try:
        out = (_get_llm_client().generate_content(prompt, model_name=llm_model) or "").strip()
    except Exception as e:
        print(f">>> LLM 合集判断失败: {str(e)[:160]}")
        return None
    if not out:
        return None
    first = re.sub(r"^\d+[.、)\s]*", "", out.splitlines()[0].strip()).strip(' 　"\'“”')
    if not first or first in {"无", "无。", "None", "none", "N/A"}:
        return None
    season, score = match_season_by_name(seasons, first)
    if season and score >= SEASON_FUZZY_THRESHOLD:
        return season
    print(f">>> LLM 返回的合集名 '{first}' 不在已有列表中，已忽略")
    return None


async def resolve_season_target(cookies, title, description, subtitle_text,
                                season_name=None, season_id=None,
                                llm_model="glm-5.2", allow_create=True):
    """Decide which 合集 this video belongs to.

    Returns one of:
      {"mode": "existing", "season_id", "section_id", "title", "reason"}
      {"mode": "create",   "title", "reason"}
      {"mode": "skip",     "reason"}
    """
    try:
        seasons = await fetch_seasons(cookies)
    except Exception as e:
        return {"mode": "skip", "reason": f"读取合集列表失败: {str(e)[:160]}"}
    if seasons:
        print(">>> 已有合集: " + ", ".join(
            f"{s['title']}[{(primary_section(s['sections']) or {}).get('ep_count', 0)}]"
            for s in seasons))

    if season_id:
        for season in seasons:
            if int(season["season_id"]) == int(season_id):
                sec = primary_section(season["sections"])
                if not sec:
                    return {"mode": "skip", "reason": f"合集 {season_id} 没有可用分区"}
                return {"mode": "existing", "season_id": season["season_id"],
                        "section_id": sec["id"], "title": season["title"],
                        "reason": "命令行指定 season_id"}
        return {"mode": "skip", "reason": f"账号下不存在 season_id={season_id}"}

    if season_name and season_name.strip():
        wanted = season_name.strip()
        season, score = match_season_by_name(seasons, wanted)
        if season and score >= SEASON_FUZZY_THRESHOLD:
            sec = primary_section(season["sections"])
            if not sec:
                return {"mode": "skip", "reason": f"合集 '{season['title']}' 没有可用分区"}
            note = "精确匹配" if score >= 1.0 else f"模糊匹配 {score:.2f}"
            return {"mode": "existing", "season_id": season["season_id"],
                    "section_id": sec["id"], "title": season["title"],
                    "reason": f"指定合集名 '{wanted}'（{note}）"}
        if not allow_create:
            return {"mode": "skip",
                    "reason": f"没有名为 '{wanted}' 的合集，且已禁用自动新建"}
        return {"mode": "create", "title": wanted,
                "reason": f"账号下没有 '{wanted}'，上传成功后新建"}

    haystack = " ".join(x for x in (title, description, subtitle_text) if x)
    season = select_season_via_llm(seasons, title, description, subtitle_text,
                                   llm_model=llm_model)
    reason = "LLM 判断"
    if not season:
        scored = sorted(((score_season_by_text(s, haystack), s) for s in seasons),
                        key=lambda pair: pair[0], reverse=True)
        if scored and scored[0][0] > 0:
            season, reason = scored[0][1], f"关键词命中 score={scored[0][0]}"
    if not season:
        return {"mode": "skip", "reason": "没有足够把握的合集，跳过绑定"}
    sec = primary_section(season["sections"])
    if not sec:
        return {"mode": "skip", "reason": f"合集 '{season['title']}' 没有可用分区"}
    return {"mode": "existing", "season_id": season["season_id"],
            "section_id": sec["id"], "title": season["title"], "reason": reason}


async def resolve_archive_ids(cookies, submit_result, submit_capture, bvid):
    """Collect the aid and first-page cid the season episode API needs."""
    aid = (submit_result or {}).get("aid") or submit_capture.get("aid")
    cids = submit_capture.get("cids") or []
    cid = cids[0] if cids else None
    if aid and cid:
        return aid, cid
    if not bvid:
        return aid, cid
    try:
        for pn in range(1, 4):
            for entry in await _member_archives_page(cookies, pn):
                archive = entry.get("Archive") or {}
                if archive.get("bvid") != bvid:
                    continue
                aid = aid or archive.get("aid")
                if not cid:
                    entry_cids = entry.get("cid_list") or []
                    cid = entry_cids[0] if entry_cids else None
                if aid and cid:
                    return aid, cid
    except Exception as e:
        print(f">>> ⚠️ 回查稿件 aid/cid 失败: {str(e)[:140]}", flush=True)
    return aid, cid


async def bind_uploaded_video(cookies, credential, target, submit_result,
                              submit_capture, cover_path, video_title):
    """Create the 合集 when needed, then attach the freshly uploaded archive."""
    bvid = (submit_result or {}).get("bvid")
    aid, cid = await resolve_archive_ids(cookies, submit_result, submit_capture, bvid)
    if not aid or not cid:
        print(f">>> ❌ 合集绑定跳过：拿不到 aid/cid (aid={aid} cid={cid} bvid={bvid})",
              flush=True)
        return False

    section_id = target.get("section_id")
    season_title = target.get("title")
    if target.get("mode") == "create":
        season_title = target["title"]
        cover_url = ""
        if cover_path and os.path.exists(cover_path):
            try:
                cover_url = await video_uploader.upload_cover(cover_path, credential)
            except Exception as e:
                print(f">>> ⚠️ 合集封面上传失败: {str(e)[:140]}", flush=True)
        if not cover_url:
            print(">>> ❌ 新建合集需要封面 URL，封面不可用，已跳过合集绑定。", flush=True)
            return False
        try:
            new_season_id = await create_season(cookies, season_title, cover_url)
            sec = primary_section(await fetch_season_sections(cookies, new_season_id))
            if not sec:
                print(f">>> ❌ 新建合集 '{season_title}' 后找不到分区", flush=True)
                return False
            section_id = sec["id"]
            print(f">>> 已新建合集: {season_title} "
                  f"(season_id={new_season_id}, section_id={section_id})", flush=True)
        except Exception as e:
            print(f">>> ❌ 新建合集失败: {str(e)[:180]}", flush=True)
            return False

    waits = [3, 8, 20]
    for attempt in range(len(waits) + 1):
        try:
            payload = await add_episode_to_season(cookies, section_id, aid, cid, video_title)
        except Exception as e:
            payload = {"code": -1, "message": str(e)[:180]}
        code = payload.get("code")
        message = str(payload.get("message") or "")
        if code == 0:
            print(f">>> ✅ 已加入合集: {season_title} (aid={aid}, bvid={bvid})", flush=True)
            return True
        if "已" in message and "合集" in message:
            print(f">>> ✅ 稿件已在合集中: {season_title}", flush=True)
            return True
        if attempt < len(waits):
            print(f">>> ⚠️ 加入合集失败（第{attempt + 1}次）: code={code} "
                  f"{message[:140]}，{waits[attempt]}s 后重试", flush=True)
            await asyncio.sleep(waits[attempt])
    print(f">>> ❌ 加入合集失败，稿件已上传但未绑定: {season_title} (aid={aid})", flush=True)
    return False


def _register_bili_uploader_events(uploader, last_progress, progress_state=None,
                                   submit_capture=None):
    """Expose upload/submit transitions so the batch watchdog can see them."""

    def _mark_progress():
        if progress_state is not None:
            progress_state["last_activity"] = time.monotonic()
            progress_state["consecutive_failures"] = 0

    @uploader.on(VideoUploaderEvents.AFTER_CHUNK.value)
    async def on_after_chunk(data):
        _mark_progress()
        d = data if isinstance(data, dict) else {}
        chunk_idx = d.get("chunk_number", 0)
        total = d.get("total_chunk_count", 0)
        if total > 0:
            progress = (chunk_idx / total) * 100
            if progress - last_progress[0] >= 1.0 or progress >= 100:
                print(f">>> 上传进度: {progress:.1f}%", flush=True)
                last_progress[0] = progress
                print(f"Progress: {progress:.1f}%", flush=True)

    @uploader.on(VideoUploaderEvents.CHUNK_FAILED.value)
    async def on_chunk_failed(data):
        d = data if isinstance(data, dict) else {}
        chunk_idx = d.get("chunk_number", 0)
        total = d.get("total_chunk_count", 0)
        info = str(d.get("info") or "未知错误").strip()[:120]
        cnt = 1
        if progress_state is not None:
            cnt = int(progress_state.get("consecutive_failures", 0)) + 1
            progress_state["consecutive_failures"] = cnt
            progress_state["last_error"] = info
        if cnt <= 5 or cnt % 5 == 0:
            print(
                f">>> ⚠️ B站分块上传失败 (chunk {chunk_idx}/{total or '?'}, 连续{cnt}次): {info}",
                flush=True,
            )

    @uploader.on(VideoUploaderEvents.PREUPLOAD_FAILED.value)
    async def on_preupload_failed(data):
        if progress_state is not None:
            progress_state["consecutive_failures"] = int(progress_state.get("consecutive_failures", 0)) + 1
            progress_state["last_error"] = "预上传初始化失败"
        print(">>> ⚠️ B站预上传初始化失败，准备重试/切换线路...", flush=True)

    @uploader.on(VideoUploaderEvents.PRE_PAGE_SUBMIT.value)
    async def on_pre_page_submit(data):
        _mark_progress()
        print(">>> 分块传输完成，提交分P元数据...", flush=True)

    @uploader.on(VideoUploaderEvents.AFTER_PAGE_SUBMIT.value)
    async def on_after_page_submit(data):
        _mark_progress()
        print(">>> 分P元数据已提交...", flush=True)

    @uploader.on(VideoUploaderEvents.AFTER_PAGE.value)
    async def on_after_page(data):
        _mark_progress()
        print(">>> 分块上传完成，进入封面/发布提交...", flush=True)
        if last_progress[0] < 99.0:
            last_progress[0] = 99.0
            print("Progress: 99.0%", flush=True)

    @uploader.on(VideoUploaderEvents.PRE_COVER.value)
    async def on_pre_cover(data):
        _mark_progress()
        print(">>> 正在上传B站封面...", flush=True)

    @uploader.on(VideoUploaderEvents.AFTER_COVER.value)
    async def on_after_cover(data):
        _mark_progress()
        print(">>> B站封面上传完成...", flush=True)

    @uploader.on(VideoUploaderEvents.PRE_SUBMIT.value)
    async def on_pre_submit(data):
        _mark_progress()
        # PRE_SUBMIT carries the final meta, whose "videos" entries hold the
        # cid of each part. The season episode API needs that cid, and it is
        # not part of the submit response, so capture it here.
        if submit_capture is not None and isinstance(data, dict):
            cids = [v.get("cid") for v in (data.get("videos") or [])
                    if isinstance(v, dict) and v.get("cid")]
            if cids:
                submit_capture["cids"] = cids
        print(">>> 正在提交B站发布请求...", flush=True)

    @uploader.on(VideoUploaderEvents.AFTER_SUBMIT.value)
    async def on_after_submit(data):
        _mark_progress()
        if submit_capture is not None and isinstance(data, dict):
            if data.get("aid"):
                submit_capture["aid"] = data["aid"]
            if data.get("bvid"):
                submit_capture["bvid"] = data["bvid"]
        print(">>> B站发布请求已返回，等待解析响应...", flush=True)


def _upload_total_timeout():
    """Total wall-clock limit for one Bilibili upload attempt."""
    try:
        return float(os.environ.get("BILI_UPLOAD_TIMEOUT_SECONDS", "7200"))
    except ValueError:
        return 7200.0


def _upload_stall_timeout():
    """Max idle/no-progress duration before aborting a stalled upload attempt."""
    try:
        return float(os.environ.get("BILI_UPLOAD_STALL_TIMEOUT_SECONDS", "300"))
    except ValueError:
        return 300.0


async def _run_coro_with_heartbeat(coro, timeout=None, stall_timeout=None, progress_state=None):
    """Run an upload coroutine with heartbeats, stall detection, and a hard attempt timeout."""
    if timeout is None:
        timeout = _upload_total_timeout()
    if stall_timeout is None:
        stall_timeout = _upload_stall_timeout()
    task = asyncio.create_task(coro)
    start_t = time.monotonic()
    deadline = start_t + timeout
    next_heartbeat = 60.0
    while True:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            break
        if progress_state is not None:
            stalled_s = now - float(progress_state.get("last_activity", start_t))
            consec_fail = int(progress_state.get("consecutive_failures", 0))
            if stalled_s >= stall_timeout or consec_fail >= 15:
                last_err = progress_state.get("last_error") or "无响应"
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=10.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    pass
                raise TimeoutError(
                    f"B站上传连续 {stalled_s:.0f} 秒无进度（连续分块失败 {consec_fail} 次，最后错误：{last_err}），放弃当前线路"
                )
        wait_timeout = min(15.0, remaining)
        done, _ = await asyncio.wait({task}, timeout=wait_timeout)
        if done:
            return task.result()
        elapsed = time.monotonic() - start_t
        if elapsed >= next_heartbeat:
            mins = int(elapsed // 60)
            print(f">>> B站接口仍在等待响应（{mins}分钟）...", flush=True)
            next_heartbeat = (mins + 1) * 60.0

    if task.done():
        return task.result()

    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=10.0)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        raise TimeoutError(
            f"B站上传超过 {timeout:.0f} 秒未返回，已取消本次上传；底层任务退出时还报错: {e}"
        ) from e
    raise TimeoutError(
        f"B站上传超过 {timeout:.0f} 秒未返回，已取消本次上传。"
        "若持续出现，请检查 VPN/代理对 B站上传端点的路由。"
    )


async def _start_uploader_with_heartbeat(uploader, timeout=None, stall_timeout=None, progress_state=None):
    """Run uploader.start() with heartbeats, stall detection, and a hard attempt timeout."""
    return await _run_coro_with_heartbeat(
        uploader.start(),
        timeout=timeout,
        stall_timeout=stall_timeout,
        progress_state=progress_state,
    )


async def update_video_cover(bvid, cover_path, cover_4x3_path=None):
    """Upload replacement cover(s) and update an existing Bilibili archive via web edit API."""
    if not os.path.exists(DEFAULT_COOKIES):
        print("Error: 找不到 cookies.json", flush=True)
        return False
    if not cover_path or not os.path.isfile(cover_path):
        print(f"Error: 找不到 B站封面文件: {cover_path}", flush=True)
        return False

    with open(DEFAULT_COOKIES, "r", encoding="utf-8") as f:
        c = json.load(f)
        cred_kwargs = dict(sessdata=c["SESSDATA"], bili_jct=c["bili_jct"], buvid3=c["buvid3"])
        if c.get("buvid4"):
            cred_kwargs["buvid4"] = c["buvid4"]
        credential = Credential(**cred_kwargs)

    _API = get_api("video_uploader")
    print(f">>> 正在上传新封面到 B站 ({bvid}): {os.path.basename(cover_path)}", flush=True)
    new_cover_url = await video_uploader.upload_cover(
        video_uploader.Picture.from_file(cover_path), credential
    )
    new_cover43_url = None
    if cover_4x3_path and os.path.isfile(cover_4x3_path):
        try:
            new_cover43_url = await video_uploader.upload_cover(
                video_uploader.Picture.from_file(cover_4x3_path), credential
            )
        except Exception as exc:
            print(f">>> ⚠️ B站 4:3 备用封面上传跳过: {exc}", flush=True)

    existing = await Api(**_API["upload_args"], credential=credential).update_params(bvid=bvid).result
    arch = existing.get("archive") or {}
    videos_raw = existing.get("videos") or []
    videos_payload = [
        {
            "filename": v["filename"],
            "title": v.get("title") or arch.get("title") or "",
            "desc": v.get("desc") or "",
            "cid": v["cid"],
        }
        for v in videos_raw
        if isinstance(v, dict) and v.get("filename") and v.get("cid")
    ]
    if not arch.get("aid") or not videos_payload:
        print(f">>> ❌ 无法读取稿件现有信息: {bvid}", flush=True)
        return False

    edit_payload = {
        "aid": arch["aid"],
        "copyright": arch.get("copyright", 1),
        "source": arch.get("source") or "",
        "tid": arch["tid"],
        "cover": new_cover_url,
        "title": arch.get("title") or "",
        "desc_format_id": arch.get("desc_format_id", 0),
        "desc": arch.get("desc") or "",
        "dynamic": arch.get("dynamic") or "",
        "tag": arch.get("tag") or "",
        "interactive": arch.get("interactive", 0),
        "no_reprint": arch.get("no_reprint", 1),
        "videos": videos_payload,
        "new_web_edit": 1,
        "act_reserve_create": 0,
        "handle_staff": False,
        "topic_grey": 1,
        "web_os": 2,
        "csrf": credential.bili_jct,
    }
    if new_cover43_url:
        edit_payload["cover43"] = new_cover43_url
    elif arch.get("cover43"):
        edit_payload["cover43"] = arch["cover43"]
    if arch.get("is_only_self"):
        edit_payload["is_only_self"] = 1
    if arch.get("dtime"):
        edit_payload["dtime"] = arch["dtime"]
    if arch.get("mission_id"):
        edit_payload["mission_id"] = arch["mission_id"]

    headers = {
        "content-type": "application/json;charset=UTF-8",
        "referer": "https://member.bilibili.com",
        "user-agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    await (
        Api(**_API["edit"], credential=credential, no_csrf=True, json_body=True)
        .update_params(csrf=credential.bili_jct, t=int(time.time()))
        .update_data(**edit_payload)
        .update_headers(**headers)
        .result
    )
    print(f">>> ✅ B站封面已更新: {bvid} ({new_cover_url})", flush=True)
    return True


async def _prepare_bili_credential_and_pre_info():
    if not os.path.exists(DEFAULT_COOKIES):
        print("Error: 找不到 cookies.json", flush=True)
        return None, None, None
    with open(DEFAULT_COOKIES, "r", encoding="utf-8") as f:
        c = json.load(f)
        # buvid4 is required by bilibili_api's get_buvid_cookies(): if it's
        # missing the library calls the B站 SPI endpoint to fetch one, which
        # currently returns 412 / times out (anti-bot), stalling every upload
        # at the buvid handshake. Passing buvid4 from the stored cookies skips
        # that network fetch entirely.
        cred_kwargs = dict(sessdata=c["SESSDATA"], bili_jct=c["bili_jct"], buvid3=c["buvid3"])
        if c.get("buvid4"):
            cred_kwargs["buvid4"] = c["buvid4"]
        credential = Credential(**cred_kwargs)
    _API = get_api("video_uploader")

    async def _fetch_pre_info(attempts=5):
        last_error = None
        retry_waits = {1: 5, 2: 10, 3: 20, 4: 40}
        for attempt in range(1, attempts + 1):
            try:
                result = await Api(**_API["pre"], credential=credential).result
                _save_cached_pre_info(c, result)
                return result
            except Exception as e:
                last_error = e
                if attempt == attempts:
                    break
                wait = retry_waits.get(attempt, 40)
                brief = str(e).split("<")[0].strip()[:160]
                print(
                    f">>> ⚠️ B站预上传信息获取失败（attempt {attempt}/{attempts}）: "
                    f"{type(e).__name__}: {brief}",
                    flush=True,
                )
                print(f">>> {wait}s 后重试...", flush=True)
                await asyncio.sleep(wait)
        raise last_error

    pre_info = _load_cached_pre_info(c)
    if pre_info is None:
        pre_info = await _fetch_pre_info()
    else:
        print(">>> 使用 10 分钟内的 B站预上传信息缓存。", flush=True)
    return c, credential, pre_info


def _resolve_bili_upload_assets(
    video_path,
    title,
    pre_info,
    *,
    tid=None,
    fallback_tid=None,
    tags=None,
    description=None,
    category_name=None,
    llm_provider="dashscope",
    llm_model="glm-5.2",
    auto_title=True,
    attribution=None,
    cover_title=None,
):
    if auto_title:
        title = build_title(
            video_path,
            title,
            llm_provider=llm_provider,
            llm_model=llm_model,
        )
    if cover_title is None:
        cover_title = build_cover_title(
            video_path,
            llm_provider=llm_provider,
            llm_model=llm_model,
            attribution=attribution,
        )
    match_context = title
    validated_tid = _validate_explicit_partition(pre_info, tid, category_name)
    if tid != validated_tid:
        print(
            f">>> ⚠️ 指定分区 TID {tid} 已失效或与分区名不匹配，"
            "将改为自动选择有效分区。",
            flush=True,
        )
        tid = validated_tid
    if category_name and not tid:
        tid, pname = get_smart_partition(pre_info, match_context, f"{video_path} {description or ''}", category_name)
    elif not tid and fallback_tid:
        tid = int(fallback_tid)
        pname = f"原稿件TID:{tid}"
    elif not tid:
        tid, pname = get_smart_partition(pre_info, match_context, f"{video_path} {description or ''}")
    else:
        pname = f"TID:{tid}"
    human_type2 = resolve_human_type2(pre_info, tid, category_name)
    if human_type2:
        print(f">>> 分区选择: {pname} (TID: {tid}, 新分区: {human_type2})", flush=True)
    else:
        print(f">>> 分区选择: {pname} (TID: {tid})", flush=True)
    description = build_description(video_path, title, description, llm_provider=llm_provider, llm_model=llm_model)
    if not tags:
        sub_text, sub_src = _read_subtitle_text(video_path)
        if sub_text:
            gen_tags = _generate_tags_via_llm(sub_text, title, os.path.basename(sub_src), llm_provider=llm_provider, llm_model=llm_model)
            if gen_tags:
                tags = gen_tags
                print(f">>> 标签来源：根据字幕内容动态生成（{os.path.basename(sub_src)}）", flush=True)
        if not tags:
            tags = ["人工智能", "AI", "自动化"]
            print(">>> 标签来源：默认标签（LLM 生成失败，回退）", flush=True)
    tags = _normalize_bili_tags(tags)
    print(f">>> 分配的标签: {', '.join(tags)}", flush=True)
    cover_path, cover_4x3_path = _generate_bili_covers(video_path, cover_title)
    if not cover_path or not cover_4x3_path or not os.path.isfile(cover_path):
        raise RuntimeError("B站封面生成失败，已停止上传，避免提交随机截图封面。")
    print(f">>> B站主封面（16:9）: {cover_path}", flush=True)
    print(f">>> B站备用封面（4:3）: {cover_4x3_path}", flush=True)
    return {
        "title": title,
        "cover_title": cover_title,
        "tid": tid,
        "human_type2": human_type2,
        "description": description,
        "tags": tags,
        "cover_path": cover_path,
        "cover_4x3_path": cover_4x3_path,
    }


def _configure_uploader_line(kwargs, attempt_line):
    if attempt_line == "mirror":
        video_uploader.VideoUploader._switch_upload_endpoint = staticmethod(
            _mirror_switch_endpoint
        )
        print(f">>> 切换 B站上传线路: mirror ({_MIRROR_HOST})", flush=True)
    elif attempt_line is not None:
        video_uploader.VideoUploader._switch_upload_endpoint = staticmethod(
            _orig_switch_endpoint
        )
        kwargs["line"] = attempt_line
        print(f">>> 切换 B站上传线路: {attempt_line.value}", flush=True)
    else:
        video_uploader.VideoUploader._switch_upload_endpoint = staticmethod(
            _orig_switch_endpoint
        )


def _upload_attempt_lines():
    if os.environ.get("BILI_UPLOAD_MIRROR_FIRST"):
        return ["mirror", None, Lines.BDA2, Lines.BLDSA]
    return [None, Lines.BDA2, Lines.BLDSA, "mirror"]


async def _resolve_uploader_line(line):
    """Resolve a line choice to the line-info dict the uploader expects.

    VideoUploader.start() resolves self.line through _choose_line(), but
    replace_video() drives _upload_page() directly. Without this step
    _preupload() crashes on self.line["os"] because self.line is still None
    or a bare Lines enum.
    """
    resolved = await video_uploader._choose_line(line)
    if not isinstance(resolved, dict):
        resolved = next(iter(video_uploader.LINES_INFO.values()))
    return resolved


async def replace_video(
    bvid,
    video_path,
    title,
    tid=None,
    season_id=None,
    tags=None,
    description=None,
    is_private=True,
    season_name=None,
    category_name=None,
    llm_provider="dashscope",
    llm_model="glm-5.2",
    auto_title=True,
    attribution=None,
    cover_title=None,
    bind_season=True,
    create_season_if_missing=True,
):
    """Replace video stream + metadata + covers in-place on an existing Bilibili archive (BVID)."""
    if not video_path or not os.path.isfile(video_path):
        print(f"❌ 待替换视频文件不存在: {video_path}", flush=True)
        return False

    c, credential, pre_info = await _prepare_bili_credential_and_pre_info()
    if credential is None:
        return False

    _API = get_api("video_uploader")
    print(f">>> 正在读取B站原稿件信息以执行原地替换 ({bvid})...", flush=True)
    existing = await Api(**_API["upload_args"], credential=credential).update_params(bvid=bvid).result
    arch = existing.get("archive") or {}
    existing_videos = existing.get("videos") or []
    aid = arch.get("aid")
    # state -100 means the user deleted the archive (e.g. from 草稿箱). The
    # edit endpoint would reject the replacement with 10010 after the whole
    # video has already been uploaded, so fall back to a fresh upload here.
    if arch.get("state") == -100 or arch.get("state_desc") == "已删除":
        print(f">>> 原稿件 {bvid} 已在B站删除，改为按新稿件重新上传。", flush=True)
        return await upload_video(
            video_path,
            title,
            tid=tid,
            season_id=season_id,
            tags=tags,
            description=description,
            is_private=is_private,
            season_name=season_name,
            category_name=category_name,
            llm_provider=llm_provider,
            llm_model=llm_model,
            auto_title=auto_title,
            attribution=attribution,
            cover_title=cover_title,
            bind_season=bind_season,
            create_season_if_missing=create_season_if_missing,
        )
    if not aid:
        print(f"❌ 无法读取B站稿件 {bvid} 的 aid，不能执行原地替换", flush=True)
        return False
    old_cid = existing_videos[0].get("cid") if existing_videos and isinstance(existing_videos[0], dict) else None

    try:
        assets = _resolve_bili_upload_assets(
            video_path,
            title,
            pre_info,
            tid=tid,
            fallback_tid=arch.get("tid"),
            tags=tags,
            description=description,
            category_name=category_name,
            llm_provider=llm_provider,
            llm_model=llm_model,
            auto_title=auto_title,
            attribution=attribution,
            cover_title=cover_title,
        )
    except SubtitleTitleError as e:
        print(f">>> ❌ 标题/封面标题准备失败：{e}", flush=True)
        return False
    except Exception as e:
        print(f">>> ❌ {e}", flush=True)
        return False

    title = assets["title"]
    tid = assets["tid"]
    human_type2 = assets["human_type2"]
    description = assets["description"]
    tags = assets["tags"]
    cover_path = assets["cover_path"]
    cover_4x3_path = assets["cover_4x3_path"]

    season_target = {"mode": "skip", "reason": "已禁用合集绑定"}
    if bind_season:
        season_sub_text, _ = _read_subtitle_text(video_path)
        season_target = await resolve_season_target(
            c, title, description, season_sub_text,
            season_name=season_name, season_id=season_id,
            llm_model=llm_model, allow_create=create_season_if_missing,
        )

    attempt_lines = _upload_attempt_lines()
    max_attempts = len(attempt_lines)
    uploaded_page = None
    for attempt in range(1, max_attempts + 1):
        attempt_line = attempt_lines[attempt - 1]
        page = video_uploader.VideoUploaderPage(path=video_path, title=title)
        kwargs = {
            "pages": [page],
            "meta": {},
            "credential": credential,
            "cover": cover_path,
        }
        _configure_uploader_line(kwargs, attempt_line)
        uploader = video_uploader.VideoUploader(**kwargs)
        uploader.line = await _resolve_uploader_line(kwargs.get("line"))
        last_progress = [-10.0]
        progress_state = {
            "last_activity": time.monotonic(),
            "consecutive_failures": 0,
            "last_error": "",
        }
        _register_bili_uploader_events(uploader, last_progress, progress_state)
        try:
            print(f">>> 开始上传替换视频文件: {title} -> {bvid} (attempt {attempt}/{max_attempts})", flush=True)
            uploaded_page = await _run_coro_with_heartbeat(
                uploader._upload_page(page),
                progress_state=progress_state,
            )
            if uploaded_page and uploaded_page.get("filename"):
                break
            print("\n❌ 分P文件上传未返回有效 filename", flush=True)
        except Exception as e:
            err_brief = str(e).split("<")[0].strip()[:200]
            print(f"\n❌ 替换上传失败 (attempt {attempt}/{max_attempts}): {err_brief}", flush=True)
            import traceback
            traceback.print_exc()
            if attempt < max_attempts:
                wait = 10 * attempt
                print(f">>> {wait}s 后重试...", flush=True)
                await asyncio.sleep(wait)
                continue
            return False

    if not uploaded_page or not uploaded_page.get("filename"):
        return False

    print(f">>> 正在上传B站替换封面 ({bvid}): {os.path.basename(cover_path)}", flush=True)
    new_cover_url = await video_uploader.upload_cover(
        video_uploader.Picture.from_file(cover_path), credential
    )
    new_cover43_url = None
    if cover_4x3_path and os.path.isfile(cover_4x3_path):
        try:
            new_cover43_url = await video_uploader.upload_cover(
                video_uploader.Picture.from_file(cover_4x3_path), credential
            )
        except Exception as exc:
            print(f">>> ⚠️ B站 4:3 备用封面上传跳过: {exc}", flush=True)

    video_entry = {
        "filename": uploaded_page["filename"],
        "title": title,
        "desc": "",
    }
    if old_cid:
        video_entry["cid"] = old_cid

    edit_payload = {
        "aid": aid,
        "copyright": arch.get("copyright", 1),
        "source": arch.get("source") or "",
        "tid": tid,
        "cover": new_cover_url,
        "title": title,
        "desc_format_id": arch.get("desc_format_id", 0),
        "desc": description,
        "dynamic": "" if is_private else f"更新视频：{title}",
        "tag": ",".join(tags),
        "interactive": arch.get("interactive", 0),
        "no_reprint": arch.get("no_reprint", 1),
        "videos": [video_entry],
        "is_only_self": 1 if is_private else 0,
        "up_close_reply": bool(is_private),
        "up_close_danmu": bool(is_private),
        "new_web_edit": 1,
        "act_reserve_create": 0,
        "handle_staff": False,
        "topic_grey": 1,
        "web_os": 2,
        "csrf": credential.bili_jct,
    }
    if human_type2:
        edit_payload["human_type2"] = human_type2
    if new_cover43_url:
        edit_payload["cover43"] = new_cover43_url
    elif arch.get("cover43"):
        edit_payload["cover43"] = arch["cover43"]
    if arch.get("dtime"):
        edit_payload["dtime"] = arch["dtime"]
    if arch.get("mission_id"):
        edit_payload["mission_id"] = arch["mission_id"]

    headers = {
        "content-type": "application/json;charset=UTF-8",
        "referer": "https://member.bilibili.com",
        "user-agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }

    print(f">>> 正在提交B站稿件编辑（替换影片并更新标题/简介/标签/封面）: {bvid}", flush=True)
    try:
        edit_res = await (
            Api(**_API["edit"], credential=credential, no_csrf=True, json_body=True)
            .update_params(csrf=credential.bili_jct, t=int(time.time()))
            .update_data(**edit_payload)
            .update_headers(**headers)
            .result
        )
    except Exception as exc:
        # 10010 means the target archive is locked (under review) or has been
        # deleted by the user. Retrying the edit cannot succeed and only adds
        # a 21540 rate-limit error on top, so stop with a clear message.
        if getattr(exc, "code", None) == 10010 or "10010" in str(exc) or "稿件已锁定" in str(exc):
            print(
                f">>> ❌ 原稿件 {bvid} 已被删除或处于审核锁定，无法原地替换。"
                "请清除旧稿件记录后按新稿件重新上传。",
                flush=True,
            )
            return False
        if old_cid:
            print(f">>> ⚠️ 带原 cid 提交编辑失败，改用新分P重试（不重传视频）: {str(exc)[:140]}", flush=True)
            retry_payload = dict(edit_payload)
            retry_payload["videos"] = [
                {
                    "filename": uploaded_page["filename"],
                    "title": title,
                    "desc": "",
                }
            ]
            edit_res = await (
                Api(**_API["edit"], credential=credential, no_csrf=True, json_body=True)
                .update_params(csrf=credential.bili_jct, t=int(time.time()))
                .update_data(**retry_payload)
                .update_headers(**headers)
                .result
            )
        else:
            raise

    print("Progress: 100.0%", flush=True)
    print(f">>> ✅ B站原稿件已替换影片与元数据: {bvid} (edit_res={edit_res})", flush=True)
    if season_target.get("mode") in ("existing", "create"):
        effective_cid = old_cid or uploaded_page.get("cid")
        bound = await bind_uploaded_video(
            c,
            credential,
            season_target,
            {"aid": aid, "bvid": bvid},
            {"aid": aid, "bvid": bvid, "cids": [effective_cid] if effective_cid else []},
            cover_path,
            title,
        )
        if not bound:
            print(">>> ⚠️ 原稿件已替换，但合集绑定未完成，可在创作中心手动确认。", flush=True)
    return True


async def upload_video(video_path, title, tid=None, season_id=None, tags=None,
                      description=None, is_private=True, season_name=None,
                      category_name=None, llm_provider="dashscope", llm_model="glm-5.2",
                      auto_title=True, attribution=None, cover_title=None,
                      bind_season=True, create_season_if_missing=True):
    c, credential, pre_info = await _prepare_bili_credential_and_pre_info()
    if credential is None:
        return False
    try:
        assets = _resolve_bili_upload_assets(
            video_path,
            title,
            pre_info,
            tid=tid,
            tags=tags,
            description=description,
            category_name=category_name,
            llm_provider=llm_provider,
            llm_model=llm_model,
            auto_title=auto_title,
            attribution=attribution,
            cover_title=cover_title,
        )
    except SubtitleTitleError as e:
        print(f">>> ❌ 自动标题/封面标题失败：{e}")
        print(">>> 已停止上传。请先生成/翻译字幕，或显式使用 --no_auto_title。")
        return False
    except Exception as e:
        print(f">>> ❌ {e}")
        return False

    title = assets["title"]
    cover_title = assets["cover_title"]
    tid = assets["tid"]
    human_type2 = assets["human_type2"]
    description = assets["description"]
    tags = assets["tags"]
    cover_path = assets["cover_path"]
    cover_4x3_path = assets["cover_4x3_path"]
    meta = video_uploader.VideoMeta(
        tid=tid, title=title, desc=description, tags=tags,
        cover=cover_path if os.path.exists(cover_path) else None,
        no_reprint=True, dynamic="" if is_private else f"发布新视频：{title}"
    )
    meta_dict = meta.__dict__()
    meta_dict["copyright"] = 1
    if human_type2:
        meta_dict["human_type2"] = human_type2
    # Drop cover key entirely when no cover file exists: VideoUploader passes
    # cover through to bilibili_api Picture.from_file(), which raises TypeError
    # on None. Omitting the key lets the uploader skip the cover step.
    if not (cover_path and os.path.exists(cover_path)):
        meta_dict.pop("cover", None)
    if is_private:
        meta_dict["is_only_self"] = 1
        meta_dict["up_close_reply"] = True
        meta_dict["up_close_danmu"] = True
    # season_id is deliberately not written into meta_dict: the submit
    # endpoint has no such field and B站 drops it. The binding is a separate
    # creative-center call made after the archive exists.
    season_target = {"mode": "skip", "reason": "已禁用合集绑定"}
    if bind_season:
        season_sub_text, _season_sub_src = _read_subtitle_text(video_path)
        season_target = await resolve_season_target(
            c, title, description, season_sub_text,
            season_name=season_name, season_id=season_id,
            llm_model=llm_model, allow_create=create_season_if_missing,
        )
    if season_target.get("mode") == "existing":
        print(f">>> 目标合集: {season_target['title']} "
              f"(season_id={season_target['season_id']}, "
              f"section_id={season_target['section_id']})，依据：{season_target.get('reason')}",
              flush=True)
    elif season_target.get("mode") == "create":
        print(f">>> 目标合集: 新建 '{season_target['title']}'（{season_target.get('reason')}）",
              flush=True)
    else:
        print(f">>> 不绑定合集：{season_target.get('reason')}", flush=True)
    uploader_kwargs = dict(
        pages=[video_uploader.VideoUploaderPage(path=video_path, title=title)],
        meta=meta_dict, credential=credential,
    )
    # Only pass cover when the file actually exists — VideoUploader forwards it
    # to bilibili_api Picture.from_file(), which raises TypeError on None.
    if cover_path and os.path.exists(cover_path):
        uploader_kwargs["cover"] = cover_path
    attempt_lines = _upload_attempt_lines()
    max_attempts = len(attempt_lines)
    for attempt in range(1, max_attempts + 1):
        attempt_line = attempt_lines[attempt - 1]
        kwargs = dict(uploader_kwargs)
        _configure_uploader_line(kwargs, attempt_line)
        uploader = video_uploader.VideoUploader(**kwargs)
        last_progress = [-10.0]
        progress_state = {
            "last_activity": time.monotonic(),
            "consecutive_failures": 0,
            "last_error": "",
        }
        submit_capture = {}
        _register_bili_uploader_events(uploader, last_progress, progress_state, submit_capture)
        try:
            print(f">>> 开始上传: {title}... (attempt {attempt}/{max_attempts})", flush=True)
            result = await _start_uploader_with_heartbeat(uploader, progress_state=progress_state)
            print(f"\n>>> B站API返回: {result}", flush=True)
            if not result or "bvid" not in result:
                print("\n❌ 上传失败：B站未返回有效的 bvid", flush=True)
                if attempt < max_attempts:
                    wait = 10 * attempt
                    print(f">>> {wait}s 后重试...", flush=True)
                    await asyncio.sleep(wait)
                    continue
                return False
            print("\n✅ 上传完成！", flush=True)
            if season_target.get("mode") in ("existing", "create"):
                bound = await bind_uploaded_video(
                    c, credential, season_target, result, submit_capture,
                    cover_path, title,
                )
                if not bound:
                    print(">>> ⚠️ 视频已上传，但合集绑定未完成，可在创作中心手动加入。",
                          flush=True)
            return True
        except Exception as e:
            err_brief = str(e).split("<")[0].strip()[:200]
            print(f"\n❌ 失败 (attempt {attempt}/{max_attempts}): {err_brief}", flush=True)
            import traceback
            traceback.print_exc()
            if "21005" in str(e) or "Tag不能为空" in str(e):
                print(">>> B站拒绝发布元数据（标签为空、超过12个或单个超过20字），已停止重试。", flush=True)
                return False
            if attempt < max_attempts:
                wait = 10 * attempt
                print(f">>> {wait}s 后重试...", flush=True)
                await asyncio.sleep(wait)
                continue
            return False

import argparse
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bilibili Video Uploader")
    parser.add_argument("path", nargs="?", help="Video file path")
    parser.add_argument("title", nargs="?", help="Video title")
    parser.add_argument("--tid", type=int, default=None)
    parser.add_argument("--category_name", type=str, default=None)
    parser.add_argument("--season_id", type=int, default=None,
                        help="Bind to this 合集 id (see --list-seasons)")
    parser.add_argument("--season_name", type=str, default=None,
                        help="Bind to the 合集 with this name; created after a "
                             "successful upload when it does not exist yet")
    parser.add_argument("--no_season", action="store_true",
                        help="Never bind the video to a 合集")
    parser.add_argument("--no_create_season", action="store_true",
                        help="With --season_name, skip instead of creating a missing 合集")
    parser.add_argument("--list-seasons", action="store_true",
                        help="Print the account's 合集 (id / section id / title) and exit")
    parser.add_argument("--tags", type=str, default=None)
    parser.add_argument("--desc", type=str, default=None)
    _def_model, _def_prov = _autosub_llm_default()
    parser.add_argument("--llm-model", type=str, default=_def_model)
    parser.add_argument("--llm-provider", type=str, default=_def_prov)
    parser.add_argument("--public", action="store_true")
    parser.add_argument(
        "--no_auto_title",
        action="store_true",
        help="Keep the provided form title; cover title is still derived from subtitles",
    )
    parser.add_argument(
        "--attribution",
        default=None,
        help="Optional speaker/company prefix, e.g. Palantir CEO卡普",
    )
    parser.add_argument(
        "--cover-title",
        default=None,
        help="Text rendered on the cover image (default: subtitle-grounded title)",
    )
    parser.add_argument(
        "--update-cover",
        type=str,
        default=None,
        help="Update cover only for an existing BVID without re-uploading video",
    )
    parser.add_argument(
        "--replace-bvid",
        type=str,
        default=None,
        help="Replace video stream + metadata + covers in-place on an existing BVID",
    )
    parser.add_argument(
        "--cover-file",
        type=str,
        default=None,
        help="Explicit 16:9 cover file path used with --update-cover",
    )
    parser.add_argument(
        "--cover-4x3-file",
        type=str,
        default=None,
        help="Explicit 4:3 cover file path used with --update-cover",
    )
    args = parser.parse_args()

    def _load_cookies_or_exit():
        if not os.path.exists(DEFAULT_COOKIES):
            print("Error: 找不到 cookies.json")
            sys.exit(1)
        with open(DEFAULT_COOKIES, "r", encoding="utf-8") as handle:
            return json.load(handle)

    if args.list_seasons:
        _cookies = _load_cookies_or_exit()

        async def _list():
            for season in await fetch_seasons(_cookies):
                sec = primary_section(season["sections"]) or {}
                print(f"season_id={season['season_id']:<10} section_id={str(sec.get('id')):<10} "
                      f"ep={sec.get('ep_count', 0):<5} {season['title']}")

        asyncio.run(_list())
        sys.exit(0)

    if args.update_cover:
        cover_file = args.cover_file
        cover_4x3 = args.cover_4x3_file
        if not cover_file and args.path:
            stem = os.path.splitext(args.path)[0]
            for cand in (f"{stem}.cover.bili.jpg", f"{stem}.jpg"):
                if os.path.isfile(cand):
                    cover_file = cand
                    break
            if not cover_4x3 and os.path.isfile(f"{stem}.cover.bili.4x3.jpg"):
                cover_4x3 = f"{stem}.cover.bili.4x3.jpg"
        if not cover_file or not os.path.isfile(cover_file):
            print(f"❌ 未找到待重传的B站封面文件: {cover_file or args.path}")
            sys.exit(1)
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            ok = loop.run_until_complete(update_video_cover(args.update_cover, cover_file, cover_4x3))
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
        os._exit(0 if ok else 1)

    if not args.path or not args.title:
        parser.error("path and title are required unless --list-seasons or --update-cover is used")

    tags = [t.strip() for t in re.split(r'[,，、]', args.tags) if t.strip()] if args.tags else None
    def _run_upload():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        # Silence noisy asyncio uncaught-exception tracebacks (e.g. aiohttp
        # DNS resolution failures print a multi-line stack trace even when
        # the upload ultimately succeeds after retry). Degrade these to a
        # one-line warning instead of flooding the log.
        def _exc_handler(loop, context):
            exc = context.get("exception")
            msg = context.get("message", "")
            exc_name = type(exc).__name__ if exc else "Exception"
            brief = str(exc).split("<")[0].strip()[:120] if exc else msg[:120]
            print(f">>> ⚠️ 网络抖动（已自动重试）: {exc_name}: {brief}", flush=True)
        loop.set_exception_handler(_exc_handler)
        try:
            target_fn = replace_video if args.replace_bvid else upload_video
            common_kwargs = dict(
                tid=args.tid,
                season_id=args.season_id,
                tags=tags,
                description=args.desc,
                llm_provider=args.llm_provider,
                llm_model=args.llm_model,
                is_private=not args.public,
                season_name=args.season_name,
                category_name=args.category_name,
                auto_title=not args.no_auto_title,
                attribution=args.attribution,
                cover_title=args.cover_title,
                bind_season=not args.no_season,
                create_season_if_missing=not args.no_create_season,
            )
            if args.replace_bvid:
                return loop.run_until_complete(replace_video(args.replace_bvid, args.path, args.title, **common_kwargs))
            return loop.run_until_complete(target_fn(args.path, args.title, **common_kwargs))
        finally:
            # Cancel pending tasks before closing the loop to prevent
            # bilibili_api's atexit __clean from raising
            # "RuntimeError: Event loop is closed" on Python 3.14.
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()
    result = _run_upload()
    # The upload result is already determined above. Use os._exit to bypass
    # bilibili_api's atexit __clean callback which crashes with
    # "RuntimeError: Event loop is closed" on Python 3.14.
    import os
    os._exit(0 if result else 1)
