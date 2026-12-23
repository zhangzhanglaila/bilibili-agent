"""Data-driven video diagnosis against same-direction benchmark peers.

Instead of answering with hard-coded templates, every conclusion here is derived
from the target video's own numbers compared with a set of benchmark videos
(same-direction hot samples, partition samples, search results, ...):

* percentile rank per metric (view / like / coin / favorite / reply / share)
* strengths & weaknesses with concrete numbers and peer medians
* what the top benchmark videos do better (metrics + data-driven title features)
* concrete, metric-linked improvement actions

When no benchmark peers are available the module degrades to an absolute
statistical baseline and clearly marks ``diagnosis_type = "absolute_fallback"``
so callers never mistake it for a relative benchmark conclusion.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Tuple

# 同方向高表现视频的标题特征词（只描述“结构/语气”特征，不绑定任何具体赛道）。
CONFLICT_STYLE_TOKENS = (
    "竟然", "居然", "结果", "反而", "却", "没想到", "本来", "原来", "终于",
    "第一次", "不是", "别再", "翻车", "崩溃", "反转", "对比", "差距", "原来如此",
)
HOWTO_STYLE_TOKENS = (
    "教程", "攻略", "方法", "技巧", "怎么", "如何", "为什么", "保姆级", "避坑",
    "指南", "入门", "实测", "测评", "开箱", "盘点", "清单",
)

# (key, label, weight, kind)
METRIC_SPECS: Tuple[Tuple[str, str, float, str], ...] = (
    ("view", "播放量", 0.30, "int"),
    ("like_rate", "点赞率", 0.20, "rate"),
    ("favorite_rate", "收藏率", 0.15, "rate"),
    ("reply_rate", "评论率", 0.15, "rate"),
    ("share_rate", "转发率", 0.10, "rate"),
    ("coin_rate", "投币率", 0.10, "rate"),
)

_ACTION_TEMPLATES = {
    "view": "点击率优先：把最有结果感的词或核心对象前置到标题前 10 个字，封面只保留一个主体 + 6-10 字文案；当前播放 {value}，同方向中位数 {median}，可先对标《{top_title}》的标题写法。",
    "like_rate": "提升共鸣：在核心结论处给出明确态度句，结尾用一句话收束观点；当前点赞率 {value}，目标先追到同方向中位数 {median}。",
    "favorite_rate": "提升收藏率：把内容做成可反复查看的清单/步骤/对比结论，并在开头说明值得先收藏；当前收藏率 {value}，同方向中位数 {median}。",
    "reply_rate": "提升评论率：结尾抛一个低门槛的二选一、站队题或可补充的观点缺口；当前评论率 {value}，同方向中位数 {median}。",
    "share_rate": "提升转发率：强化「转给朋友看」的场景（避坑、反差结论、共识表达）；当前转发率 {value}，同方向中位数 {median}。",
    "coin_rate": "提升深度认可：增加只有看完才拿得到的总结/资料/结论，结尾自然引导投币支持；当前投币率 {value}，同方向中位数 {median}。",
}


def _to_int(value: Any) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if value in (None, ""):
            return 0
        return int(float(str(value).replace(",", "").strip()))
    except Exception:
        return 0


def _to_float(value: Any) -> float:
    try:
        if value in (None, ""):
            return 0.0
        return float(value)
    except Exception:
        return 0.0


def _tokenize(text: str) -> List[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    try:
        from core.bm25 import _tokenize as _bm25_tokenize

        return _bm25_tokenize(raw)
    except Exception:
        import re

        return [w for w in re.findall(r"[A-Za-z]{2,}|[一-鿿]{2,}", raw.lower())]


def _clean_title(title: str) -> str:
    import re

    return re.sub(r"\s+", " ", str(title or "")).strip()


def _format_metric(key: str, value: float) -> str:
    if key == "view":
        return f"{int(round(value)):,}"
    return f"{value:.2%}"


def _as_peer_dict(item: Any) -> Dict[str, Any]:
    if hasattr(item, "to_dict"):
        try:
            return dict(item.to_dict())
        except Exception:
            pass
    return dict(item or {}) if isinstance(item, dict) else {}


def _extract_raw(item: Dict[str, Any], key: str) -> Tuple[bool, float]:
    """Return (available, value) for a raw count key.

    A key is considered available when it exists explicitly (even if 0); legacy
    minimal payloads simply omit keys that were never fetched.
    """
    stats = item.get("stats") if isinstance(item.get("stats"), dict) else {}
    for source in (stats, item):
        if key in source and source[key] not in (None, ""):
            return True, float(_to_int(source[key]))
    return False, 0.0


def _extract_metrics(item: Any) -> Dict[str, Dict[str, Any]]:
    payload = _as_peer_dict(item)
    stats = payload.get("stats") if isinstance(payload.get("stats"), dict) else {}
    view_available, view = _extract_raw(payload, "view")
    if view_available and view <= 0:
        view_available = False

    metrics: Dict[str, Dict[str, Any]] = {
        "view": {"available": view_available, "value": view if view_available else 0.0},
    }

    rate_sources = {
        "like_rate": ("like", "like_rate"),
        "coin_rate": ("coin", "coin_rate"),
        "favorite_rate": ("favorite", "favorite_rate"),
        "reply_rate": ("reply", "reply_rate"),
        "share_rate": ("share", "share_rate"),
    }
    for rate_key, (count_key, precomputed_key) in rate_sources.items():
        count_available, count = _extract_raw(payload, count_key)
        precomputed = _to_float(stats.get(precomputed_key) if precomputed_key in stats else payload.get(precomputed_key))
        if not view_available:
            metrics[rate_key] = {"available": False, "value": 0.0}
            continue
        if count_available:
            metrics[rate_key] = {"available": True, "value": count / max(view, 1.0)}
        elif precomputed > 0:
            metrics[rate_key] = {"available": True, "value": precomputed}
        elif precomputed_key in stats or precomputed_key in payload:
            # 明确给了 0 比例也算有效数据
            metrics[rate_key] = {"available": True, "value": 0.0}
        else:
            metrics[rate_key] = {"available": False, "value": 0.0}
    return metrics


def _percentile(value: float, values: List[float]) -> float:
    if not values:
        return 0.5
    less = sum(1 for item in values if item < value)
    equal = sum(1 for item in values if item == value)
    return (less + 0.5 * equal) / len(values)


def _median(values: List[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    size = len(ordered)
    mid = size // 2
    if size % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _quantile(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return ordered[index]


def _title_features(title: str) -> Dict[str, Any]:
    clean = _clean_title(title)
    tokens = _tokenize(clean)
    return {
        "title": clean,
        "length": len(clean),
        "tokens": tokens,
        "has_number": bool(__import__("re").search(r"\d", clean)),
        "has_conflict": any(token in clean for token in CONFLICT_STYLE_TOKENS),
        "has_howto": any(token in clean for token in HOWTO_STYLE_TOKENS),
        "has_bracket": any(pair in clean for pair in ("【", "《", "（", "(")),
    }


def _peer_target_terms(resolved: Dict[str, Any]) -> List[str]:
    terms: List[str] = []
    for token in _tokenize(str(resolved.get("title") or "")) + _tokenize(str(resolved.get("topic") or "")):
        if token not in terms:
            terms.append(token)
    for keyword in resolved.get("keywords") or []:
        for token in _tokenize(str(keyword or "")):
            if token not in terms:
                terms.append(token)
    return terms


def select_diagnosis_peers(resolved: Dict[str, Any], peers: Iterable[Any] | None, limit: int = 12) -> List[Dict[str, Any]]:
    """Pick same-direction peers for the target video.

    Peers are ranked by lexical overlap with the target title/topic/keywords and
    exclude the target video itself. When no peer overlaps at all we keep the
    incoming order (caller already fetched them for this direction).
    """
    target_bvid = str(resolved.get("bv_id") or "").strip().lower()
    target_terms = set(_peer_target_terms(resolved))
    scored: List[Tuple[int, int, Dict[str, Any]]] = []
    for index, raw in enumerate(peers or []):
        item = _as_peer_dict(raw)
        if not item:
            continue
        bvid = str(item.get("bvid") or "").strip().lower()
        if target_bvid and bvid and bvid == target_bvid:
            continue
        # 分区热词的伪样本（bvid 以 tag- 开头）不是真实视频，不能作为对标样本。
        if bvid.startswith("tag-"):
            continue
        peer_metrics = _extract_metrics(item)
        if not peer_metrics["view"]["available"]:
            continue
        peer_terms = set(_tokenize(str(item.get("title") or "")))
        for keyword in item.get("keywords") or []:
            peer_terms.update(_tokenize(str(keyword or "")))
        overlap = len(target_terms & peer_terms)
        scored.append((overlap, -index, item))
    if not scored:
        return []
    has_overlap = any(item[0] > 0 for item in scored)
    if has_overlap:
        relevant = [item for item in scored if item[0] > 0]
        relevant.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
        # 相关性不足 2 条时保留全部同方向候选作为弱对标，避免过拟合单条样本。
        if len(relevant) >= 2:
            scored = relevant
    scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [item[2] for item in scored[:limit]]


def collect_diagnosis_peers(source: Any, extra: Iterable[Any] | None = None) -> List[Dict[str, Any]]:
    """Collect peer dicts from a market snapshot / topic result / plain list."""
    peers: List[Dict[str, Any]] = []
    if isinstance(source, dict):
        for key in ("peer_samples", "partition_samples", "hot_board", "videos"):
            value = source.get(key)
            if isinstance(value, list):
                peers.extend(value)
    elif isinstance(source, list):
        peers.extend(source)
    if extra:
        peers.extend(extra)
    return peers


def _build_absolute_performance(resolved: Dict[str, Any]) -> Dict[str, Any]:
    """Fallback when no peers are available: absolute thresholds on stats only."""
    stats = resolved.get("stats", {}) if isinstance(resolved.get("stats"), dict) else {}
    view = _to_int(stats.get("view"))
    favorite = _to_int(stats.get("favorite"))
    like_rate = _to_float(stats.get("like_rate"))
    coin_rate = _to_float(stats.get("coin_rate"))
    favorite_rate = _to_float(stats.get("favorite_rate"))
    if like_rate <= 0 and view > 0:
        like_rate = _to_int(stats.get("like")) / max(view, 1)
    if coin_rate <= 0 and view > 0:
        coin_rate = _to_int(stats.get("coin")) / max(view, 1)
    if favorite_rate <= 0 and view > 0:
        favorite_rate = _to_int(stats.get("favorite")) / max(view, 1)

    score = 50
    reasons: List[str] = []
    strengths: List[str] = []
    weaknesses: List[str] = []

    if view >= 500000:
        score += 18
        text = f"当前播放 {view:,}，已经是明显爆款量级。"
        reasons.append(text)
        strengths.append(text)
    elif view >= 200000:
        score += 16
        text = f"当前播放 {view:,}，已经具备很强的自然放大能力。"
        reasons.append(text)
        strengths.append(text)
    elif view >= 100000:
        score += 14
        text = f"当前播放 {view:,}，已经达到明显起量水平。"
        reasons.append(text)
        strengths.append(text)
    elif view >= 50000:
        score += 11
        text = f"当前播放 {view:,}，处于比较健康的流量区间。"
        reasons.append(text)
        strengths.append(text)
    elif view >= 20000:
        score += 8
        text = f"当前播放 {view:,}，有一定自然流量基础。"
        reasons.append(text)
    elif view >= 10000:
        score += 5
        text = f"当前播放 {view:,}，已经有基础曝光，但离更大放量还有距离。"
        reasons.append(text)
        weaknesses.append(text)
    elif view >= 3000:
        score += 2
        text = f"当前播放 {view:,}，还处于早期验证阶段。"
        reasons.append(text)
        weaknesses.append(text)
    else:
        text = f"当前播放 {view:,}，整体曝光偏弱，仍有明显提升空间。"
        reasons.append(text)
        weaknesses.append(text)

    if favorite_rate >= 0.03 or favorite >= 5000:
        score += 16
        text = f"收藏 {favorite:,}、收藏率 {favorite_rate:.2%}，内容留存价值很强。"
        strengths.append(text)
    elif favorite_rate >= 0.02 or favorite >= 2000:
        score += 13
        text = f"收藏 {favorite:,}、收藏率 {favorite_rate:.2%}，内容具备较强复用价值。"
        strengths.append(text)
    elif favorite_rate >= 0.012 or favorite >= 800:
        score += 10
        text = f"收藏 {favorite:,}、收藏率 {favorite_rate:.2%}，收藏表现已经不错。"
        strengths.append(text)
    elif favorite_rate >= 0.008 or favorite >= 300:
        score += 7
        text = f"收藏 {favorite:,}、收藏率 {favorite_rate:.2%}，内容开始体现留存价值。"
        reasons.append(text)
    elif favorite_rate >= 0.004 or favorite >= 100:
        score += 4
        text = f"收藏 {favorite:,}、收藏率 {favorite_rate:.2%}，有一定收藏价值，但还不够强。"
        weaknesses.append(text)
    elif favorite_rate >= 0.002 or favorite >= 30:
        score += 2
        text = f"收藏 {favorite:,}、收藏率 {favorite_rate:.2%}，留存价值偏弱。"
        weaknesses.append(text)
    else:
        text = f"收藏 {favorite:,}、收藏率 {favorite_rate:.2%}，内容的留存价值还不够突出。"
        weaknesses.append(text)

    if like_rate >= 0.08:
        score += 8
        text = f"点赞率 {like_rate:.2%}，互动质量很高。"
        strengths.append(text)
    elif like_rate >= 0.05:
        score += 6
        text = f"点赞率 {like_rate:.2%}，互动质量较高。"
        strengths.append(text)
    elif like_rate >= 0.03:
        score += 4
        text = f"点赞率 {like_rate:.2%}，基本达到可继续放大的水平。"
        reasons.append(text)
    elif like_rate >= 0.015:
        score += 2
        text = f"点赞率 {like_rate:.2%}，基础互动尚可。"
        reasons.append(text)
    else:
        text = f"点赞率 {like_rate:.2%}，说明内容共鸣还不够强。"
        weaknesses.append(text)

    if coin_rate >= 0.008:
        score += 4
        text = f"投币率 {coin_rate:.2%}，用户认可度较高。"
        strengths.append(text)
    elif coin_rate >= 0.005:
        score += 3
        text = f"投币率 {coin_rate:.2%}，有一定深度认可。"
        reasons.append(text)
    elif coin_rate >= 0.002:
        score += 1
        text = f"投币率 {coin_rate:.2%}，有少量高意愿互动。"
        reasons.append(text)
    else:
        text = f"投币率 {coin_rate:.2%}，深度认可仍然偏弱。"
        weaknesses.append(text)

    score = min(96, max(50, score))
    is_hot = score >= 82
    reasons = strengths + weaknesses or reasons
    return {
        "label": "热门爆款" if is_hot else "播放偏低",
        "is_hot": is_hot,
        "score": score,
        "reasons": reasons,
        "summary": "这条视频更接近热门爆款，可重点拆解它为什么能火。"
        if is_hot
        else "这条视频当前更像播放偏低的视频，优先做针对性优化。",
        "diagnosis_type": "absolute_fallback",
        "peer_count": 0,
        "metrics": [],
        "strengths": strengths,
        "weaknesses": weaknesses,
        "benchmark_insights": {
            "peer_count": 0,
            "top_peers": [],
            "metric_gaps": [],
            "title_gap": [],
            "what_good_looks_like": [],
            "note": "未获取到同方向对标样本，以下结论仅基于当前视频绝对指标。",
        },
        "improvement_actions": _fallback_actions(weaknesses, strengths, stats),
        "key_findings": (strengths if is_hot else weaknesses) or reasons,
    }


def _fallback_actions(weaknesses: List[str], strengths: List[str], stats: Dict[str, Any]) -> List[str]:
    actions: List[str] = []
    joined = " ".join(weaknesses)
    if "播放" in joined:
        actions.append("标题与封面优先：把结果词/核心对象放到标题最前面，封面只保留一个主体和 6-10 字文案。")
    if "点赞率" in joined:
        actions.append("提升共鸣：在核心结论处给出明确态度句，结尾用一句话收束观点。")
    if "收藏" in joined:
        actions.append("提升收藏率：把内容整理成可反复查看的清单/步骤/对比结论。")
    if "投币率" in joined:
        actions.append("提升深度认可：增加只有看完才拿得到的总结/资料/结论。")
    if not actions:
        actions.append("当前指标已达到常规健康水平，优先保持结构，并做标题与封面的 A/B 测试。")
    return actions[:4]


def _build_peer_relative_performance(resolved: Dict[str, Any], peer_dicts: List[Dict[str, Any]]) -> Dict[str, Any]:
    target = _extract_metrics(resolved)
    peer_metrics = [_extract_metrics(item) for item in peer_dicts]

    # 只保留至少有一个对标样本有数据的维度
    dimensions: List[Dict[str, Any]] = []
    weighted_sum = 0.0
    weight_total = 0.0
    for key, label, weight, kind in METRIC_SPECS:
        if not target[key]["available"]:
            continue
        peer_values = [m[key]["value"] for m in peer_metrics if m[key]["available"]]
        if not peer_values:
            continue
        value = target[key]["value"]
        median = _median(peer_values)
        top = _quantile(peer_values, 0.9)
        percentile = _percentile(value, peer_values)
        if percentile >= 0.7:
            status = "strength"
        elif percentile <= 0.35:
            status = "weakness"
        else:
            status = "normal"
        ratio = (value / median) if median > 0 else 0.0
        if status == "strength":
            if key == "view":
                gap_text = (
                    f"播放量 {_format_metric(key, value)}，是同方向对标中位数（{_format_metric(key, median)}）的 {ratio:.1f} 倍，"
                    f"处于同方向前 {max(1, int(round((1 - percentile) * 100)))}%。"
                )
            else:
                gap_text = (
                    f"{label} {_format_metric(key, value)}，高于同方向对标中位数（{_format_metric(key, median)}），"
                    f"处于同方向前 {max(1, int(round((1 - percentile) * 100)))}%。"
                )
        elif status == "weakness":
            if key == "view":
                gap_text = (
                    f"播放量 {_format_metric(key, value)}，仅为同方向对标中位数（{_format_metric(key, median)}）的 {ratio:.0%}，"
                    f"位于同方向后 {max(1, int(round(percentile * 100)))}%。"
                )
            else:
                gap_text = (
                    f"{label} {_format_metric(key, value)}，仅为同方向对标中位数（{_format_metric(key, median)}）的 {ratio:.0%}，"
                    f"位于同方向后 {max(1, int(round(percentile * 100)))}%。"
                )
        else:
            gap_text = f"{label} {_format_metric(key, value)}，接近同方向对标中位数（{_format_metric(key, median)}）。"
        dimensions.append(
            {
                "key": key,
                "label": label,
                "kind": kind,
                "weight": weight,
                "value": value,
                "display": _format_metric(key, value),
                "peer_median": median,
                "peer_median_display": _format_metric(key, median),
                "peer_top": top,
                "peer_top_display": _format_metric(key, top),
                "percentile": round(percentile, 4),
                "percentile_rank": max(1, int(round((1 - percentile) * 100))),
                "status": status,
                "gap_text": gap_text,
            }
        )
        weighted_sum += weight * percentile
        weight_total += weight

    weighted_percentile = (weighted_sum / weight_total) if weight_total > 0 else 0.5
    view_dim = next((dim for dim in dimensions if dim["key"] == "view"), None)
    view_percentile = view_dim["percentile"] if view_dim else 0.5
    is_hot = weighted_percentile >= 0.75 and view_percentile >= 0.45
    score = int(round(40 + weighted_percentile * 56))
    score = min(96, max(40, score))

    strengths_dims = sorted(
        [dim for dim in dimensions if dim["status"] == "strength"],
        key=lambda dim: dim["weight"] * dim["percentile"],
        reverse=True,
    )
    weakness_dims = sorted(
        [dim for dim in dimensions if dim["status"] == "weakness"],
        key=lambda dim: dim["weight"] * (1 - dim["percentile"]),
        reverse=True,
    )
    strengths = [dim["gap_text"] for dim in strengths_dims]
    weaknesses = [dim["gap_text"] for dim in weakness_dims]
    if not strengths and dimensions:
        best = max(dimensions, key=lambda dim: dim["percentile"])
        if best["status"] != "weakness":
            strengths = [best["gap_text"]]
    if not weaknesses and dimensions and not is_hot:
        worst = min(dimensions, key=lambda dim: dim["percentile"])
        if worst["status"] != "strength":
            weaknesses = [worst["gap_text"]]

    # 同方向高表现样本：按播放分位 + 互动率分位排序取前 3
    ranked_peers: List[Tuple[float, Dict[str, Any], Dict[str, Dict[str, Any]]]] = []
    for item, metrics in zip(peer_dicts, peer_metrics):
        view_values = [m["view"]["value"] for m in peer_metrics if m["view"]["available"]]
        view_pct = _percentile(metrics["view"]["value"], view_values) if metrics["view"]["available"] else 0.5
        engage_parts = []
        for rate_key in ("like_rate", "favorite_rate", "reply_rate"):
            if metrics[rate_key]["available"]:
                values = [m[rate_key]["value"] for m in peer_metrics if m[rate_key]["available"]]
                engage_parts.append(_percentile(metrics[rate_key]["value"], values))
        engage_pct = sum(engage_parts) / len(engage_parts) if engage_parts else 0.5
        ranked_peers.append((view_pct * 0.6 + engage_pct * 0.4, item, metrics))
    ranked_peers.sort(key=lambda entry: entry[0], reverse=True)
    top_peer_entries = ranked_peers[: min(3, len(ranked_peers))]
    top_peers: List[Dict[str, Any]] = []
    for composite_pct, item, metrics in top_peer_entries:
        view_values = [m["view"]["value"] for m in peer_metrics if m["view"]["available"]]
        like_values = [m["like_rate"]["value"] for m in peer_metrics if m["like_rate"]["available"]]
        why_parts = []
        if metrics["view"]["available"] and view_values:
            v_pct = _percentile(metrics["view"]["value"], view_values)
            why_parts.append(
                f"播放 {int(metrics['view']['value']):,}（同方向前 {max(1, int(round((1 - v_pct) * 100)))}%）"
            )
        if metrics["like_rate"]["available"] and like_values:
            l_pct = _percentile(metrics["like_rate"]["value"], like_values)
            why_parts.append(
                f"点赞率 {metrics['like_rate']['value']:.2%}（同方向前 {max(1, int(round((1 - l_pct) * 100)))}%）"
            )
        for rate_key, label in (("favorite_rate", "收藏率"), ("coin_rate", "投币率"), ("reply_rate", "评论率"), ("share_rate", "转发率")):
            if metrics[rate_key]["available"]:
                values = [m[rate_key]["value"] for m in peer_metrics if m[rate_key]["available"]]
                if values:
                    p = _percentile(metrics[rate_key]["value"], values)
                    if p >= 0.6:
                        why_parts.append(f"{label} {metrics[rate_key]['value']:.2%}（同方向前 {max(1, int(round((1 - p) * 100)))}%）")
        top_peers.append(
            {
                "title": _clean_title(item.get("title", "")),
                "author": str(item.get("author") or "").strip(),
                "bvid": str(item.get("bvid") or "").strip(),
                "url": str(item.get("url") or "").strip(),
                "view": int(metrics["view"]["value"]) if metrics["view"]["available"] else 0,
                "like": _to_int(item.get("like")),
                "like_rate": round(metrics["like_rate"]["value"], 4) if metrics["like_rate"]["available"] else _to_float(item.get("like_rate")),
                "composite_percentile": round(composite_pct, 4),
                "why_better": "、".join(why_parts) if why_parts else "综合表现位于同方向前列",
            }
        )

    # 标题特征差距：用同方向高表现样本的标题特征和当前标题做对比
    target_title = _title_features(str(resolved.get("title") or ""))
    top_title_features = [_title_features(peer["title"]) for peer in top_peers if peer.get("title")]
    title_gap: List[str] = []
    title_actions: List[str] = []
    peer_total = len(top_title_features)
    if peer_total:
        avg_len = sum(feat["length"] for feat in top_title_features) / peer_total
        if target_title["length"] > avg_len * 1.3 and target_title["length"] >= 18:
            title_gap.append(f"同方向高表现标题平均 {avg_len:.0f} 字，当前标题 {target_title['length']} 字，偏长。")
            title_actions.append(f"把标题压缩到 {max(8, int(round(avg_len)))} 字左右，删掉铺垫词，把结果/对象前置。")
        number_count = sum(1 for feat in top_title_features if feat["has_number"])
        if number_count >= max(1, (peer_total + 1) // 2) and not target_title["has_number"]:
            title_gap.append(f"同方向高表现样本 {number_count}/{peer_total} 条标题包含数字或年份，当前标题没有具体数字。")
            title_actions.append("在标题里补一个具体数字/数量/时间点，增强信息密度和确定性。")
        conflict_count = sum(1 for feat in top_title_features if feat["has_conflict"])
        if conflict_count >= max(1, (peer_total + 1) // 2) and not target_title["has_conflict"]:
            title_gap.append(f"同方向高表现样本 {conflict_count}/{peer_total} 条标题使用反差/结果类词，当前标题偏平铺。")
            title_actions.append("把标题改成「本来…结果…」「不是…而是…」「终于…」这类带反差或结果落点的结构。")
        howto_count = sum(1 for feat in top_title_features if feat["has_howto"])
        if howto_count >= max(1, (peer_total + 1) // 2) and not target_title["has_howto"]:
            title_gap.append(f"同方向高表现样本 {howto_count}/{peer_total} 条标题带教程/清单/实测等收益词，当前标题收益指向不明确。")
            title_actions.append("在标题中点明观众能拿到的具体收益（实测结果/避坑清单/步骤）。")
        # 高频词：出现在至少一半高表现标题里、但当前标题没有的词
        token_counts: Dict[str, int] = {}
        for feat in top_title_features:
            for token in set(feat["tokens"]):
                if len(token) >= 2:
                    token_counts[token] = token_counts.get(token, 0) + 1
        threshold = max(2, (peer_total + 1) // 2)
        target_tokens = set(target_title["tokens"])
        common_tokens = [token for token, count in sorted(token_counts.items(), key=lambda kv: (-kv[1], kv[0])) if count >= threshold and token not in target_tokens][:4]
        if common_tokens:
            title_gap.append(f"同方向高表现标题高频词：{'、'.join(common_tokens)}（当前标题未出现）。")
            title_actions.append(f"把同方向高频词「{'、'.join(common_tokens[:2])}」自然融入标题或标签。")

    metric_gaps: List[str] = []
    for dim in weakness_dims:
        metric_gaps.append(
            f"同方向高表现视频的{dim['label']}中位数为 {dim['peer_median_display']}（前 10% 达到 {dim['peer_top_display']}），"
            f"你当前为 {dim['display']}。"
        )
    for dim in strengths_dims[:2]:
        metric_gaps.append(
            f"优势维度：{dim['label']} {dim['display']}，高于同方向中位数 {dim['peer_median_display']}（前 10% 为 {dim['peer_top_display']}）。"
        )

    what_good: List[str] = []
    for peer in top_peers[:3]:
        if peer.get("title"):
            what_good.append(f"《{peer['title']}》——{peer['why_better']}。")
    if title_gap:
        what_good.extend(title_gap[:2])

    # 改进动作：短板维度 + 标题特征差距
    actions: List[str] = []
    top_title = top_peers[0]["title"] if top_peers and top_peers[0].get("title") else (str(resolved.get("title") or "")[:24] or "同方向高表现视频")
    for dim in weakness_dims[:3]:
        template = _ACTION_TEMPLATES.get(dim["key"], "")
        if template:
            actions.append(
                template.format(
                    value=dim["display"],
                    median=dim["peer_median_display"],
                    top_title=top_title,
                )
            )
    actions.extend(title_actions[:2])
    if not actions:
        actions.append(f"各维度已达到或超过同方向中位数，优先保持当前结构并做标题/封面 A/B 测试；可直接对标《{top_title}》。")
    actions = list(dict.fromkeys(actions))[:5]

    reasons = strengths + weaknesses
    def _strip_end(text: str) -> str:
        return str(text or "").strip().rstrip("。")

    if is_hot:
        summary = (
            f"对比 {len(peer_dicts)} 条同方向对标样本，综合处于同方向前 {max(1, int(round((1 - weighted_percentile) * 100)))}%，"
            f"优势主要来自：{_strip_end(strengths[0]) if strengths else '各维度表现均衡'}。"
        )
    else:
        lead = weaknesses[0] if weaknesses else (dimensions[0]["gap_text"] if dimensions else "对比样本不足")
        summary = (
            f"对比 {len(peer_dicts)} 条同方向对标样本，综合处于同方向后 {max(1, int(round(weighted_percentile * 100)))}%，"
            f"主要短板：{_strip_end(lead)}。"
        )

    key_findings = (strengths[:3] + weaknesses[:3] + metric_gaps[:2] + title_gap[:2]) if is_hot else (weaknesses[:3] + title_gap[:2] + strengths[:1])
    return {
        "label": "热门爆款" if is_hot else "播放偏低",
        "is_hot": is_hot,
        "score": score,
        "reasons": reasons,
        "summary": summary,
        "diagnosis_type": "peer_relative",
        "peer_count": len(peer_dicts),
        "weighted_percentile": round(weighted_percentile, 4),
        "metrics": dimensions,
        "strengths": strengths,
        "weaknesses": weaknesses,
        "benchmark_insights": {
            "peer_count": len(peer_dicts),
            "top_peers": top_peers,
            "metric_gaps": metric_gaps,
            "title_gap": title_gap,
            "what_good_looks_like": what_good,
        },
        "improvement_actions": actions,
        "key_findings": list(dict.fromkeys(key_findings)),
    }


def build_video_diagnosis(resolved: Dict[str, Any], peers: Iterable[Any] | None = None) -> Dict[str, Any]:
    """Diagnose a video, preferring peer-relative comparison when possible."""
    resolved = resolved if isinstance(resolved, dict) else {}
    peer_dicts = select_diagnosis_peers(resolved, peers)
    if len(peer_dicts) < 2:
        absolute = _build_absolute_performance(resolved)
        absolute["peer_count"] = len(peer_dicts)
        absolute["benchmark_insights"]["peer_count"] = len(peer_dicts)
        if peer_dicts:
            absolute["benchmark_insights"]["note"] = (
                f"仅获取到 {len(peer_dicts)} 条同方向对标样本，不足以做分位对比，结论以绝对指标为准。"
            )
        return absolute
    return _build_peer_relative_performance(resolved, peer_dicts)
