"""Data-driven relevance + quality ranking for reference videos.

Old implementation ranked candidates with a hand-written tuple of boolean flags
and a hard-coded keyword table (sea harvest / narrative ...).  This module
scores every candidate from:

1. **Semantic relevance** – jieba token overlap between target title/topic/
   keywords and candidate title/topic/keywords, plus noun-phrase matches.
2. **Engagement quality** – like / favorite / coin / reply / share rates and
   log-scaled view count.
3. **Source/partition affinity** – same partition, same UP, related-recommend.

All components are normalized to 0..1 and combined into a single composite
score; the caller still receives a tuple key so it can keep using ``sorted()``.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, Iterable, List, Sequence, Tuple

# 只过滤“无检索价值的通用词”，不包含任何赛道/题材专用词。
GENERIC_STOPWORDS = frozenset({
    "视频", "内容", "教程", "方法", "什么", "怎么", "如何", "应该", "一个", "我们", "你们",
    "自己", "账号", "这个", "那个", "这条", "本期", "今天", "最近", "系列", "合集", "完整版",
    "原创", "更新", "日常", "记录", "分享", "推荐", "实拍", "作品", "高表现", "爆款", "参考",
    "生活", "娱乐", "知识", "科技", "游戏", "音乐", "练习", "热门", "高赞", "分区", "赛道",
    "样本", "对标", "短视频", "b站", "哔哩哔哩", "bilibili", "相关", "故事", "第1条",
})
# 仅有语气的虚词，避免进入关键词。
FILLER_TOKENS = frozenset({
    "持续", "终于", "当初", "几个", "两年", "一样", "随着", "正在", "抓到", "发现", "遇到",
    "满满", "收获", "展示", "话题", "东西", "时候", "地方", "部分", "之后", "之前", "开始",
    "开启", "做了", "做出", "变成", "成为", "就是", "还是", "不会", "不能", "可以", "没有",
})

_NOUN_POS_PREFIXES = ("n", "ns", "nt", "nz", "nr", "nrt", "vn", "eng", "l", "i", "j")
_ENGAGEMENT_CEILINGS = {
    "like_rate": 0.08,
    "favorite_rate": 0.03,
    "coin_rate": 0.01,
    "reply_rate": 0.01,
    "share_rate": 0.005,
}


def _to_int(value: Any) -> int:
    try:
        if value in (None, "", False):
            return 0
        return int(float(str(value).replace(",", "").strip()))
    except Exception:
        return 0


def _to_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except Exception:
        return 0.0


def normalize_text(text: str) -> str:
    value = re.sub(r"[【】\[\]（）()<>《》\"'`~!@#$%^&*_+=|\\/:;,.?？！，。、“”·-]+", " ", str(text or ""))
    collapsed = re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", value)
    return re.sub(r"\s+", " ", collapsed).strip().lower()


def tokenize(text: str) -> List[str]:
    clean = normalize_text(text)
    if not clean:
        return []
    try:
        from core.bm25 import _tokenize

        tokens = _tokenize(clean)
    except Exception:
        tokens = re.findall(r"[a-z0-9]+|[一-鿿]{2,}", clean)
    return [token for token in tokens if token]


def content_tokens(text: str) -> List[str]:
    """Meaningful tokens (no generic stopwords / fillers)."""
    result: List[str] = []
    for token in tokenize(text):
        if len(token) < 2 or token in GENERIC_STOPWORDS or token in FILLER_TOKENS:
            continue
        if token.isdigit():
            continue
        if token not in result:
            result.append(token)
    return result


def extract_noun_phrases(text: str) -> List[str]:
    """Adjacent noun-ish bigrams per clause, e.g. 网络+喷子 -> 网络喷子, 生活+记录 -> 生活记录.

    Clauses are split on punctuation/whitespace first so tokens from different
    keywords never get glued together; no topic-specific word list is involved.
    """
    clean = str(text or "")
    if not clean.strip():
        return []
    try:
        import jieba.posseg as pseg

        cut = lambda clause: list(pseg.cut(clause))  # noqa: E731
    except Exception:
        return []
    clauses = [re.sub(r"[【】\[\]（）()<>《》\"'`]+", " ", part).strip() for part in re.split(r"[\s，,。！？!?；;：:、|｜]+", clean)]
    phrases: List[str] = []
    for clause in clauses:
        if not clause:
            continue
        buffer: List[str] = []

        def flush() -> None:
            if len(buffer) >= 2:
                phrase = "".join(buffer)
                if 2 <= len(phrase) <= 10 and phrase not in phrases:
                    phrases.append(phrase)
            buffer.clear()

        for word, flag in cut(clause):
            if (
                len(word) >= 2
                and flag.startswith(_NOUN_POS_PREFIXES)
                and flag != "eng"
                and re.fullmatch(r"[一-鿿]+", word)
            ):
                buffer.append(word)
            else:
                flush()
        flush()
    return phrases[:6]


def extract_terms(text: str) -> List[str]:
    tokens = content_tokens(text)
    phrases = extract_noun_phrases(text)
    terms: List[str] = []
    for item in phrases + tokens:
        if item and item not in terms and item not in GENERIC_STOPWORDS:
            terms.append(item)
    return terms


# 通用中文组合词类别字（食物/生物等常见名词尾字），把「蜘蛛蟹」「油膏蟹」这类长词拆出
# 可独立检索的核心词「蜘蛛蟹」「蟹」，不绑定任何具体赛道或文案模板。
_COMPOUND_TAIL_CHARS = ("蟹", "虾", "鱼", "贝", "蛤", "螺", "蚝", "参", "胆")


def extract_compound_cores(text: str) -> List[str]:
    clean = normalize_text(text)
    cores: List[str] = []
    if not clean:
        return cores
    try:
        from core.bm25 import _tokenize

        tokens = _tokenize(clean)
    except Exception:
        tokens = re.findall(r"[一-鿿]{2,}", clean)
    for token in tokens:
        if len(token) >= 2 and token[-1] in _COMPOUND_TAIL_CHARS and token not in cores:
            cores.append(token)
            tail = token[-1]
            if tail not in cores:
                cores.append(tail)
        elif len(token) >= 3 and token[-2] in _COMPOUND_TAIL_CHARS and token not in cores:
            # 如「油膏蟹」被切成 油膏+蟹 时，上面已覆盖；这里兜底处理 3 字以上未切开的词
            cores.append(token)
    return cores[:8]


def _item_text(item: Dict[str, Any]) -> str:
    parts = [
        str(item.get("title") or ""),
        str(item.get("topic") or ""),
        str(item.get("tname") or ""),
        " ".join(str(keyword or "") for keyword in (item.get("keywords") or [])),
    ]
    return " ".join(part for part in parts if part.strip())


def target_terms(resolved: Dict[str, Any] | None, query_text: str = "") -> List[str]:
    resolved = resolved or {}
    parts = [
        str(resolved.get("title") or ""),
        str(resolved.get("topic") or ""),
        " ".join(str(keyword or "") for keyword in (resolved.get("keywords") or [])),
        str(query_text or ""),
    ]
    combined = " ".join(part for part in parts if part.strip())
    terms = extract_terms(combined)
    for core in extract_compound_cores(combined):
        if core not in terms:
            terms.append(core)
    return terms


def relevance_score(item: Dict[str, Any], terms: Sequence[str]) -> Tuple[float, List[str]]:
    if not terms:
        return 0.0, []
    item_text = _item_text(item)
    item_terms = set(extract_terms(item_text))
    item_norm = normalize_text(item_text)
    if not item_terms:
        return 0.0, []
    matched: List[str] = []
    weight_sum = 0.0
    matched_weight = 0.0
    for term in terms:
        weight = float(min(len(term), 6))
        weight_sum += weight
        if term in item_terms or (len(term) >= 3 and term in item_norm):
            matched.append(term)
            matched_weight += weight
        elif len(term) >= 2 and term in item_norm:
            # 子串命中（如 蜘蛛蟹 命中 蜘蛛蟹繁殖）给部分分
            matched.append(term)
            matched_weight += weight * 0.7
    score = matched_weight / weight_sum if weight_sum > 0 else 0.0
    return min(1.0, score), matched


def engagement_score(item: Dict[str, Any]) -> float:
    view = _to_int(item.get("view"))
    if view <= 0:
        return 0.0
    rates = {
        "like_rate": max(_to_float(item.get("like_rate")), _to_int(item.get("like")) / view),
        "favorite_rate": max(_to_float(item.get("favorite_rate")), _to_int(item.get("favorite")) / view),
        "coin_rate": max(_to_float(item.get("coin_rate")), _to_int(item.get("coin")) / view),
        "reply_rate": max(_to_float(item.get("reply_rate")), _to_int(item.get("reply")) / view),
        "share_rate": max(_to_float(item.get("share_rate")), _to_int(item.get("share")) / view),
    }
    weights = {"like_rate": 0.35, "favorite_rate": 0.2, "coin_rate": 0.15, "reply_rate": 0.2, "share_rate": 0.1}
    total = 0.0
    for key, weight in weights.items():
        total += weight * min(1.0, rates[key] / _ENGAGEMENT_CEILINGS[key])
    return min(1.0, total)


def view_score(item: Dict[str, Any]) -> float:
    view = _to_int(item.get("view"))
    if view <= 0:
        return 0.0
    # 1e3 ~ 1e7 映射到 0..1
    return min(1.0, max(0.0, (math.log10(view) - 3.0) / 4.0))


def score_candidate(
    item: Dict[str, Any],
    *,
    terms: Sequence[str],
    target_partition: str = "",
    target_mid: int = 0,
    target_author: str = "",
) -> Dict[str, Any]:
    relevance, matched = relevance_score(item, terms)
    engagement = engagement_score(item)
    views = view_score(item)
    item_partition = str(item.get("partition") or "").strip()
    same_partition = bool(target_partition and item_partition and item_partition == target_partition)
    same_up = bool(target_mid and _to_int(item.get("mid")) == target_mid)
    same_author = bool(target_author and str(item.get("author") or "").strip() == target_author)
    source = str(item.get("source") or "")

    # 相关性是主信号；同方向相关推荐/同类UP/同作者作为可信度加成
    source_bonus = 0.0
    if same_up or same_author:
        source_bonus += 0.10
    if "相关推荐" in source:
        source_bonus += 0.08
    elif "同类UP" in source or "同方向" in source:
        source_bonus += 0.05
    elif "相关搜索" in source:
        source_bonus += 0.03
    composite = 0.52 * relevance + 0.22 * engagement + 0.12 * views + 0.08 * (1.0 if same_partition else 0.0) + source_bonus
    composite = min(1.0, composite)
    return {
        "relevance": round(relevance, 4),
        "engagement": round(engagement, 4),
        "view_score": round(views, 4),
        "same_partition": same_partition,
        "same_up": same_up,
        "same_author": same_author,
        "matched_terms": matched,
        "composite": round(composite, 4),
    }


def evaluate_candidate(
    item: Dict[str, Any],
    query_text: str = "",
    resolved: Dict[str, Any] | None = None,
    require_relevance: float = 0.12,
) -> Tuple[Tuple, Dict[str, Any]]:
    """Return a descending-sort key + metadata for a candidate reference video."""
    resolved = resolved or {}
    terms = target_terms(resolved, query_text)
    target_keywords = [str(keyword or "").strip().lower() for keyword in (resolved.get("keywords") or []) if str(keyword or "").strip()]
    item_text = _item_text(item)
    item_norm = normalize_text(item_text)
    matched_keywords = [keyword for keyword in target_keywords if keyword in item_norm]
    stats = score_candidate(
        item,
        terms=terms,
        target_partition=str(resolved.get("partition") or "").strip(),
        target_mid=_to_int(resolved.get("mid")),
        target_author=str(resolved.get("up_name") or "").strip(),
    )
    relevance = stats["relevance"]
    # 严格相关性：命中关键词，或语义词重合度达到阈值；同作者/同UP直接视为相关。
    is_related = (
        stats["same_up"]
        or stats["same_author"]
        or bool(matched_keywords)
        or relevance >= require_relevance
    )
    view = _to_int(item.get("view"))
    rank_key = (
        1 if is_related else 0,
        stats["composite"],
        stats["relevance"],
        stats["engagement"],
        1 if stats["same_partition"] else 0,
        1 if stats["same_up"] else 0,
        1 if stats["same_author"] else 0,
        view,
        -_to_float(item.get("competition_score")),
        str(item.get("title") or ""),
    )
    meta = {
        "is_related": is_related,
        "matched_terms": stats["matched_terms"],
        "matched_keywords": matched_keywords,
        "same_partition": stats["same_partition"],
        "same_up": stats["same_up"],
        "same_author": stats["same_author"],
        "source_priority": 0,
        "relevance_score": stats["relevance"],
        "engagement_score": stats["engagement"],
        "composite_score": stats["composite"],
    }
    return rank_key, meta
