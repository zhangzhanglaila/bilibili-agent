"""Topic agent: fetch public Bilibili signals and produce topic ideas."""
from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from copy import deepcopy
from statistics import mean
from typing import Any, Dict, Iterable, List
from urllib.parse import urlencode

from bilibili_api import hot, sync, user, video_zone
import requests

from core.config import CONFIG
from core.models import TopicIdea, VideoMetrics

PUBLIC_BILIBILI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

HOT_PEER_QUERY_STOPWORDS = {
    "b站",
    "哔哩哔哩",
    "视频",
    "短视频",
    "爆款",
    "热门",
    "高播放",
    "高点赞",
    "高赞",
    "高播放量",
    "分区",
    "赛道",
    "对标",
    "样本",
    "案例",
}
HOT_PEER_QUERY_WEAK_TERMS = {
    "生活",
    "娱乐",
    "知识",
    "科技",
    "游戏",
    "音乐",
    "记录",
    "练习",
    "分享",
}


class TopicAgent:
    # 初始化选题 Agent，设置请求节流间隔。
    _sample_cache: Dict[tuple[Any, ...], tuple[float, List[VideoMetrics]]] = {}

    def __init__(self, request_interval: float | None = None) -> None:
        self.request_interval = request_interval or CONFIG.request_interval
        self.cache_ttl_seconds = max(int(CONFIG.topic_cache_ttl_seconds), 0)

    # 在连续请求外部接口之间休眠，避免请求过快。
    def _sleep(self) -> None:
        time.sleep(self.request_interval)

    # 安全执行同步接口调用，失败时返回兜底值。
    def _safe_sync(self, coro, default):
        try:
            return sync(coro)
        except Exception:
            return default

    # 返回缓存命中的样本副本，避免后续打分逻辑污染缓存里的原始对象。
    def _get_cached_videos(self, cache_key: tuple[Any, ...]) -> List[VideoMetrics] | None:
        if self.cache_ttl_seconds <= 0:
            return None
        cached = self._sample_cache.get(cache_key)
        if not cached:
            return None
        expires_at, videos = cached
        if expires_at <= time.time():
            self._sample_cache.pop(cache_key, None)
            return None
        return deepcopy(videos)

    # 写入共享短时缓存，供 Web / CLI 多次请求复用同一批样本。
    def _set_cached_videos(self, cache_key: tuple[Any, ...], videos: List[VideoMetrics]) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        self._sample_cache[cache_key] = (time.time() + self.cache_ttl_seconds, deepcopy(videos))

    # 根据互动强度估算平均观看时长。
    def _estimate_avg_view_duration(self, duration: int, view: int, like: int, favorite: int, reply: int) -> float:
        if duration <= 0:
            return 0.0
        # 这里拿不到真实观看时长，只能用点赞/收藏/评论这些更强的互动信号做启发式估算，
        # 同时把比例限制住，避免推导出离谱的完播率。
        engagement = (like * 1.0 + favorite * 1.5 + reply * 2.0) / max(view, 1)
        estimated_ratio = min(0.92, 0.25 + engagement * 8)
        return duration * estimated_ratio

    # 把不同来源的视频数据整理成统一的 VideoMetrics 结构。
    def _build_metrics(self, item: Dict[str, Any], source: str) -> VideoMetrics:
        stat = item.get("stat", {})
        duration = int(item.get("duration") or item.get("duration_seconds") or 0)
        view = int(stat.get("view") or item.get("play") or 0)
        like = int(stat.get("like") or 0)
        favorite = int(stat.get("favorite") or 0)
        coin = int(stat.get("coin") or 0)
        reply = int(stat.get("reply") or 0)
        share = int(stat.get("share") or 0)
        avg_view_duration = self._estimate_avg_view_duration(duration, view, like, favorite, reply)
        completion_rate = min(1.0, avg_view_duration / max(duration, 1))
        like_rate = like / max(view, 1)
        owner = item.get("owner") or {}
        bvid = item.get("bvid") or item.get("short_link_v2", "")
        return VideoMetrics(
            bvid=bvid,
            title=item.get("title", "未知标题"),
            author=owner.get("name") or item.get("author", "未知UP"),
            cover=item.get("pic") or item.get("cover") or item.get("thumbnail") or "",
            mid=int(owner.get("mid") or item.get("mid") or 0),
            view=view,
            like=like,
            coin=coin,
            favorite=favorite,
            reply=reply,
            share=share,
            duration=duration,
            avg_view_duration=avg_view_duration,
            like_rate=like_rate,
            completion_rate=completion_rate,
            source=source,
            pubdate=int(item.get("pubdate") or 0),
            url=f"https://www.bilibili.com/video/{bvid}" if bvid else "",
            extra={"estimated": True},
        )

    # 从标题里提取一组简化后的关键词。
    # 说明：旧实现只按空格/标点切分，中文标题通常没有空格，整句会被当成一个“关键词”，
    # 导致后续相关视频匹配与题材竞争度分桶几乎失效。这里改为 jieba 分词（不可用时退回正则），
    # 并过滤停用词与单字。
    def _extract_keywords(self, title: str) -> List[str]:
        raw = str(title or "").strip()
        if not raw:
            return []
        try:
            from core.bm25 import _tokenize as _bm25_tokenize
            tokens = _bm25_tokenize(raw)
        except Exception:
            clean = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", " ", raw.lower())
            tokens = [word for word in clean.split() if len(word) >= 2]
        unique_words: List[str] = []
        seen: set[str] = set()
        for word in tokens:
            if word in seen:
                continue
            seen.add(word)
            unique_words.append(word)
        return unique_words[:6]

    # 按关键词估算每类题材的相对竞争强度。
    # 说明：旧实现用 len(group)/total_view，数值极小且量纲不固定；现改为“文档份额 / 流量份额”，
    # 表示该题材的视频供给相对于它拿到的流量是偏多（>1，竞争激烈）还是偏少（<1，蓝海），
    # 与样本规模无关，跨分区可比较。
    def _competition_scores(self, videos: List[VideoMetrics]) -> None:
        if not videos:
            return
        bucket: Dict[str, List[VideoMetrics]] = defaultdict(list)
        for video in videos:
            tags = self._extract_keywords(video.title)
            key = tags[0] if tags else "通用"
            bucket[key].append(video)
        total_docs = max(len(videos), 1)
        total_views = sum(max(video.view, 0) for video in videos) or 1
        for group in bucket.values():
            group_view = sum(max(video.view, 0) for video in group)
            doc_share = len(group) / total_docs
            view_share = group_view / total_views if group_view > 0 else 0.0
            # 流量份额为 0 时视为极度拥挤，竞争度给一个较大的有限值。
            competition = doc_share / view_share if view_share > 0 else 10.0
            for video in group:
                video.competition_score = round(float(competition), 6)

    # 根据标题关键词猜测这条视频更像哪种创作风格。
    def _pick_video_type(self, title: str) -> str:
        mapping = {
            "教程": "教学",
            "入门": "教学",
            "原理": "干货",
            "实战": "干货",
            "搞笑": "搞笑",
            "整活": "搞笑",
            "混剪": "混剪",
            "盘点": "混剪",
            "复盘": "干货",
            "测评": "干货",
        }
        for keyword, style in mapping.items():
            if keyword in title:
                return style
        return "干货"

    # 把搜索接口里可能出现的“10万”“1.2亿”之类文本转成整数。
    def _safe_metric_int(self, value: Any) -> int:
        if value in (None, ""):
            return 0
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)

        text = re.sub(r"<[^>]+>", "", str(value or "")).strip().lower()
        text = (
            text.replace(",", "")
            .replace("，", "")
            .replace("\u00a0", "")
            .replace(" ", "")
            .replace("＋", "+")
        )
        if not text:
            return 0

        multiplier = 1
        for unit, unit_multiplier in (
            ("亿", 100000000),
            ("万", 10000),
            ("千", 1000),
            ("b", 1000000000),
            ("m", 1000000),
            ("k", 1000),
            ("w", 10000),
        ):
            if unit in text:
                multiplier = unit_multiplier
                break

        match = re.search(r"\d+(?:\.\d+)?", text)
        if not match:
            return 0
        try:
            return int(float(match.group(0)) * multiplier)
        except Exception:
            return 0

    # 规范化热门对标文本，只保留数字、字母和中文。
    def _normalize_hot_peer_text(self, value: Any) -> str:
        return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").lower())

    # 从查询词中提取有效的检索词，过滤停用词和弱词。
    def _extract_hot_peer_query_terms(self, queries: Iterable[str]) -> List[str]:
        terms: List[str] = []
        seen: set[str] = set()

        for query in queries:
            raw_query = str(query or "").strip()
            if not raw_query:
                continue
            raw_terms = re.findall(r"[A-Za-z][A-Za-z0-9]*(?:\s+[A-Za-z0-9]+){0,3}|[\u4e00-\u9fff]{2,}", raw_query)
            for raw_term in raw_terms:
                normalized = self._normalize_hot_peer_text(raw_term)
                if (
                    len(normalized) < 2
                    or normalized in HOT_PEER_QUERY_STOPWORDS
                    or normalized in HOT_PEER_QUERY_WEAK_TERMS
                    or normalized in seen
                ):
                    continue
                seen.add(normalized)
                terms.append(normalized)
        return sorted(terms, key=lambda item: (-len(item), item))

    # 判断候选文本是否匹配查询词（基于语义包含关系）。
    def _hot_peer_query_matches(self, candidate_text: str, query_terms: Iterable[str]) -> bool:
        normalized_terms = [str(term or "").strip() for term in query_terms if str(term or "").strip()]
        if not normalized_terms:
            return True
        normalized_candidate = self._normalize_hot_peer_text(candidate_text)
        if not normalized_candidate:
            return False
        return any(term in normalized_candidate for term in normalized_terms)

    # 调公开 Web API 拉取 JSON，便于补同方向爆款对标样本。
    def _fetch_public_json(self, url: str) -> Dict[str, Any]:
        response = requests.get(url, headers=PUBLIC_BILIBILI_HEADERS, timeout=12)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("B站公开接口返回格式无效")
        return payload

    # 从搜索结果里抽取一批候选视频。
    def _fetch_hot_peer_candidates(self, query: str, page_size: int, order: str = "click") -> List[Dict[str, Any]]:
        params = {
            "search_type": "video",
            "keyword": query,
            "order": order,
            "page": 1,
            "page_size": max(1, min(page_size, 20)),
        }
        payload = self._fetch_public_json(f"https://api.bilibili.com/x/web-interface/search/type?{urlencode(params)}")
        if int(payload.get("code") or -1) != 0:
            raise ValueError(payload.get("message") or "B站搜索接口失败")

        data = payload.get("data") or {}
        items = data.get("result") or []
        results: List[Dict[str, Any]] = []
        for item in items[:page_size]:
            if not isinstance(item, dict):
                continue
            bvid = str(item.get("bvid") or "").strip()
            if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid, flags=re.IGNORECASE):
                continue
            results.append(
                {
                    "bvid": bvid,
                    "title": re.sub(r"<[^>]+>", "", str(item.get("title") or "")).strip(),
                    "author": re.sub(r"<[^>]+>", "", str(item.get("author") or "")).strip(),
                    "cover": item.get("pic") or item.get("cover") or "",
                    "mid": int(item.get("mid") or 0),
                    "view": self._safe_metric_int(item.get("play")),
                    "like": self._safe_metric_int(item.get("like")),
                    "favorite": self._safe_metric_int(item.get("favorites")),
                    "reply": self._safe_metric_int(item.get("review")),
                    "duration": self._parse_duration(str(item.get("duration") or "")),
                    "pubdate": int(item.get("pubdate") or 0),
                    "query": query,
                }
            )
        return results

    # 用公开视频详情接口补齐真实指标，避免只依赖搜索结果里的粗略数据。
    def _fetch_hot_peer_detail(self, bvid: str) -> Dict[str, Any] | None:
        clean_bvid = str(bvid or "").strip()
        if not re.fullmatch(r"BV[0-9A-Za-z]{10}", clean_bvid, flags=re.IGNORECASE):
            return None
        payload = self._fetch_public_json(
            f"https://api.bilibili.com/x/web-interface/view?{urlencode({'bvid': clean_bvid})}"
        )
        if int(payload.get("code") or -1) != 0:
            return None
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    # 综合流量、互动和竞争度给视频打一个排序分数。
    # 说明：返回 0~100 的归一化分数（TopicIdeaSchema 约束 0~100，前端/评估按百分制展示），
    # 各项先按经验上限截断到 [0,1] 再加权，避免单个指标量纲过大压制其他维度。
    def _score_video(self, video: VideoMetrics) -> float:
        traffic = min(1.0, max(0.0, (math.log10(max(video.view, 1)) - 2.0) / 5.0))  # 100 ~ 10,000,000 映射到 0~1
        like = min(1.0, max(0.0, float(video.like_rate or 0.0) / 0.08))
        completion = min(1.0, max(0.0, float(video.completion_rate or 0.0) / 0.60))
        competition = max(0.0, float(video.competition_score or 0.0))
        # 竞争度 1 为平均水平；越低（蓝海）得分越高，越高（红海）得分越低。
        competition_factor = 1.0 / (1.0 + competition)
        raw = 0.40 * traffic + 0.25 * like + 0.20 * completion + 0.15 * competition_factor
        return round(max(0.0, min(1.0, raw)) * 100.0, 2)

    # 拉取全站热点视频样本。
    def fetch_hot_videos(self) -> List[VideoMetrics]:
        cached = self._get_cached_videos(("hot",))
        if cached is not None:
            return cached

        data = self._safe_sync(hot.get_hot_videos(), [])
        self._sleep()
        items = data if isinstance(data, list) else data.get("list", [])
        results = [self._build_metrics(item, "全站热榜") for item in items[:20]]
        self._set_cached_videos(("hot",), results)
        return deepcopy(results)

    # 拉取指定分区的热点样本，并转换成可比较的指标结构。
    def fetch_partition_videos(self, partition_name: str | None = None) -> List[VideoMetrics]:
        normalized_partition = CONFIG.normalize_partition(partition_name)
        cache_key = ("partition", normalized_partition)
        cached = self._get_cached_videos(cache_key)
        if cached is not None:
            return cached

        tid = CONFIG.partition_tid(normalized_partition)
        data = self._safe_sync(video_zone.get_zone_hot_tags(tid), [])
        self._sleep()
        results: List[VideoMetrics] = []
        if isinstance(data, list):
            summary_data = self._safe_sync(video_zone.get_zone_videos_count_today(tid), {})
            self._sleep()
            archive_view = int(summary_data.get("archive_view", 0)) if isinstance(summary_data, dict) else 0
            archive_count = int(summary_data.get("archive", 0)) if isinstance(summary_data, dict) else 0
            for tag in data[:5]:
                name = tag.get("tag_name")
                if not name:
                    continue
                # 分区接口更偏聚合数据，没有完整的热榜视频明细，所以这里按热词构造一条
                # 可比较的伪样本，供后面的统一打分逻辑复用。
                pseudo_item = {
                    "bvid": f"tag-{name}",
                    "title": f"{name} 教程/趋势",
                    "owner": {"name": "分区热点", "mid": 0},
                    "stat": {
                        "view": int(archive_view / max(len(data), 1)),
                        "like": int(archive_view * 0.04 / max(len(data), 1)),
                        "coin": int(archive_view * 0.01 / max(len(data), 1)),
                        "favorite": int(archive_view * 0.02 / max(len(data), 1)),
                        "reply": archive_count * 3,
                        "share": archive_count,
                    },
                    "duration": 300,
                }
                results.append(self._build_metrics(pseudo_item, f"分区热榜:{normalized_partition}"))
        trimmed = results[:10]
        self._set_cached_videos(cache_key, trimmed)
        return deepcopy(trimmed)

    # 拉取同类 UP 主的近期视频样本。
    def fetch_peer_up_videos(self, up_ids: Iterable[int] | None = None) -> List[VideoMetrics]:
        target_up_ids = list(up_ids or CONFIG.default_peer_ups)
        cache_key = ("peer", tuple(target_up_ids))
        cached = self._get_cached_videos(cache_key)
        if cached is not None:
            return cached

        videos: List[VideoMetrics] = []
        for up_id in target_up_ids:
            try:
                up = user.User(up_id)
                data = self._safe_sync(up.get_videos(ps=5), {})
                items = data.get("list", {}).get("vlist", []) if isinstance(data, dict) else []
                for item in items[:5]:
                    stat = {
                        "view": int(item.get("play") or 0),
                        "like": int(item.get("comment") or 0) * 3,
                        "coin": int(item.get("play") or 0) // 100,
                        "favorite": int(item.get("play") or 0) // 80,
                        "reply": int(item.get("comment") or 0),
                        "share": int(item.get("play") or 0) // 200,
                    }
                    payload = {
                        "bvid": item.get("bvid", ""),
                        "title": item.get("title", ""),
                        "owner": {"name": item.get("author", "同类UP"), "mid": up_id},
                        "stat": stat,
                        "duration": self._parse_duration(item.get("length", "")),
                    }
                    videos.append(self._build_metrics(payload, f"同类UP:{up_id}"))
            except Exception:
                continue
            finally:
                self._sleep()
        self._set_cached_videos(cache_key, videos)
        return deepcopy(videos)

    # 按“同方向爆款”而不是“同UP近期视频”拉取对标样本。
    def fetch_hot_peer_videos(
        self,
        queries: Iterable[str] | None = None,
        exclude_bvid: str = "",
        limit: int = 6,
        recent_days: int = 30,
        min_view: int = 50000,
        min_like: int = 1000,
    ) -> List[VideoMetrics]:
        normalized_queries = [str(query or "").strip() for query in (queries or []) if str(query or "").strip()]
        if not normalized_queries:
            return []

        clean_exclude_bvid = str(exclude_bvid or "").strip().lower()
        normalized_limit = max(1, min(limit, 10))
        normalized_recent_days = max(int(recent_days or 0), 0)
        normalized_min_view = max(int(min_view or 0), 0)
        normalized_min_like = max(int(min_like or 0), 0)
        query_terms = self._extract_hot_peer_query_terms(normalized_queries)
        cache_key = (
            "hot_peer",
            tuple(normalized_queries[:4]),
            clean_exclude_bvid,
            normalized_limit,
            normalized_recent_days,
            normalized_min_view,
            normalized_min_like,
        )
        cached = self._get_cached_videos(cache_key)
        if cached is not None:
            return cached[:normalized_limit]

        cutoff_ts = int(time.time()) - normalized_recent_days * 86400 if normalized_recent_days else 0
        candidate_map: Dict[str, Dict[str, Any]] = {}

        for query in normalized_queries[:4]:
            try:
                candidates = self._fetch_hot_peer_candidates(
                    query,
                    page_size=max(normalized_limit * 3, 10),
                    order="pubdate" if normalized_recent_days else "click",
                )
            except Exception:
                candidates = []
            finally:
                self._sleep()

            for candidate in candidates:
                bvid = str(candidate.get("bvid") or "").strip()
                if not bvid or (clean_exclude_bvid and bvid.lower() == clean_exclude_bvid):
                    continue
                pubdate = int(candidate.get("pubdate") or 0)
                if cutoff_ts and pubdate and pubdate < cutoff_ts:
                    continue
                candidate_score = (
                    int(candidate.get("view") or 0),
                    int(candidate.get("like") or 0),
                    int(candidate.get("favorite") or 0),
                    pubdate,
                )
                current = candidate_map.get(bvid)
                if current is None or candidate_score > current.get("_score", (0, 0, 0, 0)):
                    candidate_copy = dict(candidate)
                    candidate_copy["_score"] = candidate_score
                    candidate_map[bvid] = candidate_copy

        ordered_candidates = sorted(
            candidate_map.values(),
            key=lambda item: item.get("_score", (0, 0, 0, 0)),
            reverse=True,
        )

        videos: List[VideoMetrics] = []
        for candidate in ordered_candidates[: max(normalized_limit * 3, 12)]:
            detail: Dict[str, Any] | None = None
            try:
                detail = self._fetch_hot_peer_detail(str(candidate.get("bvid") or ""))
            except Exception:
                detail = None
            finally:
                self._sleep()

            if isinstance(detail, dict) and detail:
                pubdate = int(detail.get("pubdate") or candidate.get("pubdate") or 0)
                if cutoff_ts and pubdate and pubdate < cutoff_ts:
                    continue
                metric = self._build_metrics(detail, f"同方向爆款:{candidate.get('query', '')}")
                metric.pubdate = pubdate
                metric.url = f"https://www.bilibili.com/video/{metric.bvid}" if metric.bvid else ""
                metric.extra["estimated"] = False
            else:
                pubdate = int(candidate.get("pubdate") or 0)
                if cutoff_ts and pubdate and pubdate < cutoff_ts:
                    continue
                fallback_payload = {
                    "bvid": candidate.get("bvid", ""),
                    "title": candidate.get("title", ""),
                    "owner": {
                        "name": candidate.get("author", ""),
                        "mid": int(candidate.get("mid") or 0),
                    },
                    "stat": {
                        "view": int(candidate.get("view") or 0),
                        "like": int(candidate.get("like") or 0),
                        "favorite": int(candidate.get("favorite") or 0),
                        "reply": int(candidate.get("reply") or 0),
                        "coin": 0,
                        "share": 0,
                    },
                    "duration": int(candidate.get("duration") or 0),
                    "pubdate": pubdate,
                    "pic": candidate.get("cover", ""),
                }
                metric = self._build_metrics(fallback_payload, f"同方向爆款搜索:{candidate.get('query', '')}")
                metric.pubdate = pubdate

            candidate_text = " ".join(
                part
                for part in [
                    metric.title,
                    metric.author,
                    str((detail or {}).get("tname") or ""),
                    str((detail or {}).get("desc") or ""),
                ]
                if str(part or "").strip()
            )
            if query_terms and not self._hot_peer_query_matches(candidate_text, query_terms):
                continue
            if metric.view < normalized_min_view or metric.like < normalized_min_like:
                continue
            videos.append(metric)
            if len(videos) >= max(normalized_limit, 8):
                break

        self._competition_scores(videos)
        ranked = sorted(
            videos,
            key=lambda item: (item.view, item.like, item.favorite, item.like_rate, item.pubdate),
            reverse=True,
        )
        trimmed = ranked[:normalized_limit]
        self._set_cached_videos(cache_key, trimmed)
        return deepcopy(trimmed)

    # 把视频时长文本解析成秒数。
    def _parse_duration(self, raw: str) -> int:
        if not raw:
            return 0
        parts = [int(part) for part in raw.split(":") if part.isdigit()]
        if not parts:
            return 0
        if len(parts) == 1:
            return parts[0]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        return parts[0] * 3600 + parts[1] * 60 + parts[2]

    # 基于热点样本生成一组趋势选题建议。
    def _generate_trending_topics(self, videos: List[VideoMetrics]) -> List[TopicIdea]:
        self._competition_scores(videos)
        enriched = sorted(videos, key=self._score_video, reverse=True)
        ideas: List[TopicIdea] = []
        seen = set()
        for video in enriched:
            keywords = self._extract_keywords(video.title)
            if not keywords:
                continue
            core = " / ".join(keywords[:2])
            # 用前两个关键词做一层去重，避免前三个选题都挤在同一类近似主题里。
            if core in seen:
                continue
            seen.add(core)
            ideas.append(
                TopicIdea(
                    topic=f"{core} 的高效做法",
                    reason=(
                        f"播放 {video.view:,}、点赞率 {video.like_rate:.2%}、"
                        f"估算完播率 {video.completion_rate:.2%}、竞争度 {video.competition_score:.6f}，"
                        f"说明该题材有流量且竞争相对可控。"
                    ),
                    video_type=self._pick_video_type(video.title),
                    keywords=keywords,
                    score=self._score_video(video),
                )
            )
            if len(ideas) >= 6:
                break
        return ideas

    # 清洗用户输入的种子主题文本。
    def _clean_seed_topic(self, seed_topic: str) -> str:
        cleaned = re.sub(r"[【\[].*?[】\]]", "", seed_topic or "")
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_|")
        return cleaned[:60]

    # 从样本里筛出和种子主题更相关的视频。
    # 说明：在“任意命中一个关键词”的基础上，按命中关键词数量与长度加权排序，优先返回更贴合的视频。
    def _find_related_videos(self, seed_topic: str, videos: List[VideoMetrics]) -> List[VideoMetrics]:
        keywords = self._extract_keywords(seed_topic)
        if not keywords:
            return []
        scored: List[tuple[float, VideoMetrics]] = []
        for video in videos:
            title = video.title.lower()
            matched = [keyword for keyword in keywords[:6] if keyword in title]
            if not matched:
                continue
            relevance = sum(len(keyword) for keyword in matched)
            scored.append((relevance, video))
        scored.sort(key=lambda item: (item[0], self._score_video(item[1])), reverse=True)
        return [video for _, video in scored]

    # 为种子主题变体生成解释文案，说明为什么值得做。
    def _build_seed_reason(
        self,
        seed_topic: str,
        variant: str,
        related_videos: List[VideoMetrics],
        partition_name: str | None,
        up_ids: Iterable[int] | None,
    ) -> str:
        if related_videos:
            sample_count = len(related_videos)
            avg_views = int(mean(video.view for video in related_videos))
            avg_like_rate = mean(video.like_rate for video in related_videos)
            avg_completion_rate = mean(video.completion_rate for video in related_videos)
            return (
                f"围绕当前链接主题《{seed_topic}》做 {variant}，命中 {sample_count} 条相关样本；"
                f"样本平均播放 {avg_views:,}、平均点赞率 {avg_like_rate:.2%}、"
                f"估算完播率 {avg_completion_rate:.2%}，适合继续做延展内容。"
            )

        partition_text = partition_name or CONFIG.default_partition
        peer_count = len(list(up_ids or CONFIG.default_peer_ups))
        return (
            f"围绕当前链接主题《{seed_topic}》做 {variant}，优先结合分区 {partition_text} "
            f"和 {peer_count} 个同类 UP 样本做延展，避免直接跟全站热榜撞题。"
        )

    # 从种子主题里提取更稳定的主体描述。
    def _seed_topic_subject(self, cleaned: str) -> str:
        markers = [
            "第一条视频",
            "第一条",
            "做系列内容时",
            "做成系列内容时",
            "别一上来就",
            "先做什么",
            "先拍什么",
            "先跳什么",
            "更容易起量",
            "更容易进推荐",
        ]
        for marker in markers:
            index = cleaned.find(marker)
            if index > 0:
                return cleaned[:index].strip(" ：，,。")

        if "：" in cleaned:
            return cleaned.split("：", 1)[0].replace("别直接硬拍", "").strip(" ：，,。")
        return cleaned

    # 把策略型种子主题整理成更适合扩写新方向的主体表达。
    def _seed_title_subject(self, cleaned: str) -> str:
        base = self._seed_topic_subject(cleaned)
        patterns = [
            r"第一条(?:视频)?",
            r"第[1一二三123]+条",
            r"做成系列内容时",
            r"做系列内容时",
            r"别一上来就",
            r"先做哪种切口",
            r"哪种切口",
            r"先做",
            r"先(?:做|拍|跳)什么",
            r"更容易(?:起量|进推荐)",
            r"更容易被点进来",
            r"下一条最适合拍什么",
            r"同样是",
            r"怎么(?:排|拍|做)?",
            r"如何",
            r"为什么",
            r"哪(?:种|类|一条)",
            r"切口",
            r"表达",
            r"镜头顺序",
            r"开场动作",
            r"前三秒",
            r"教程",
            r"攻略",
        ]
        for pattern in patterns:
            base = re.sub(pattern, " ", base, flags=re.IGNORECASE)
        base = re.sub(r"(视频|内容|账号)$", "", base)
        base = re.sub(r"\s+", " ", base).strip(" ：，,。")
        if base in {"先做", "切口", "表达", "先做 切口"}:
            return ""
        return base

    # 把长句型标题压成更适合继续扩写的主体，避免把整句原题机械拼进后续题材。
    def _compact_seed_subject(self, text: str) -> str:
        clean = self._clean_seed_topic(text)
        if not clean:
            return ""
        parts = re.split(r"[，,。！？!？；;]", clean)
        for part in parts:
            value = self._clean_seed_topic(part)
            if len(value) >= 2:
                return value
        return clean

    # 判断当前主题是否属于赶海 / 海货收获这类记录内容。
    # 说明：旧实现内置了赶海/颜值/两性/生活/知识/测评/搞笑等多套写死的赛道模板与固定文案，
    # 属于“死路径匹配的答案”。现在所有候选方向统一从输入主题自身的关键词、以及同方向真实高表现
    # 样本的标题中推导，不再依赖任何写死的赛道分支。
    def _seed_meaningful_keywords(self, text: str) -> List[str]:
        generic = {
            "视频", "内容", "展示", "记录", "分享", "日常", "生活", "话题", "系列", "合集",
            "教程", "方法", "第1条", "第2条", "第3条", "第一条", "视频内容", "短视频",
            "随着", "一样", "正在", "发现", "看到", "正在", "就是", "还是", "一个", "这个",
            "那个", "可以", "没有", "自己", "我们", "你们", "什么", "怎么", "如何",
        }
        keywords = []
        for keyword in self._extract_keywords(text):
            if len(keyword) < 2 or keyword.isdigit() or keyword in generic:
                continue
            if keyword not in keywords:
                keywords.append(keyword)
        return keywords

    def _build_seed_candidates(
        self,
        cleaned: str,
        related_videos: List[VideoMetrics] | None = None,
    ) -> List[tuple[str, str]]:
        """从主题自身关键词 + 同方向真实高表现样本标题推导 3 个延展方向。

        不再使用写死的赛道模板（赶海/颜值/两性/生活/知识/测评/搞笑等分支已全部移除），
        同样输入在不同时间、不同样本下会得到不同的、与真实市场数据一致的建议。
        """
        candidates: List[tuple[str, str]] = []
        seen: set[str] = set()

        def push(variant: str, topic: str) -> None:
            value = self._clean_seed_topic(topic)
            marker = value.lower()
            if len(value) < 4 or marker in seen:
                return
            seen.add(marker)
            candidates.append((variant, value))

        seed_keywords = self._seed_meaningful_keywords(cleaned)
        cleaned_lower = cleaned.lower()

        # 1) 优先采用同方向真实高表现样本的标题写法（与当前主题共享至少一个核心词）
        for video in related_videos or []:
            title = self._clean_seed_topic(getattr(video, "title", "") or "")
            if len(title) < 6:
                continue
            title_lower = title.lower()
            if title_lower == cleaned_lower:
                continue
            if seed_keywords and not any(keyword in title_lower for keyword in seed_keywords):
                continue
            push("同方向验证", title)
            if len(candidates) >= 2:
                break

        # 2) 从主题自身核心词组合出结构不同的延展方向
        subject = self._compact_seed_subject(self._seed_title_subject(cleaned) or self._seed_topic_subject(cleaned))
        subject = subject or self._clean_seed_topic(cleaned)
        subject_lower = subject.lower()
        extra_keywords = [keyword for keyword in seed_keywords if keyword not in subject_lower]

        if extra_keywords:
            first = extra_keywords[0]
            second = extra_keywords[1] if len(extra_keywords) > 1 else ""
            third = extra_keywords[2] if len(extra_keywords) > 2 else ""
            push("核心切口", f"{subject}里，{first}这一段最值得单独拍清楚")
            if second:
                push("对比延伸", f"同样是{subject}，重点放在{first}还是{second}，结果会差很多")
            else:
                push("对比延伸", f"同样是{subject}，把{first}提前之后整条内容的变化")
            if third:
                push("场景深化", f"{subject}里的{second or first}和{third}，放在同一条里怎么取舍")
            elif second:
                push("场景深化", f"{subject}里的{second}容易被忽略，但往往决定观感")
            else:
                push("场景深化", f"{subject}里容易被忽略的细节，{first}其实还可以再展开")
        else:
            # 主题本身已经很聚焦（关键词都在主体里）：从「节奏/对比/场景」三个通用结构给出延展
            pieces = seed_keywords[:3] or [subject]
            anchor = pieces[0]
            second = pieces[1] if len(pieces) > 1 else ""
            if second:
                push("节奏变化", f"{subject}：{anchor}和{second}的节奏拆成几段来呈现")
                push("对比呈现", f"{subject}：{anchor}和{second}放在同一条里做前后对比")
                push("场景延伸", f"{subject}：换一个场景继续拍{anchor}，看{second}的变化是否依然成立")
            else:
                push("节奏变化", f"{subject}：把{anchor}的节奏拆成几段来呈现")
                push("对比呈现", f"{subject}：{anchor}的前后状态放在同一条里做对比")
                push("场景延伸", f"{subject}：换一个场景继续拍{anchor}，看效果是否依然成立")

        return candidates[:3]

    # 基于用户种子主题生成优先级更高的选题结果。
    def _generate_seed_topics(
        self,
        seed_topic: str | None,
        videos: List[VideoMetrics],
        partition_name: str | None,
        up_ids: Iterable[int] | None,
    ) -> List[TopicIdea]:
        if not seed_topic:
            return []

        cleaned = self._clean_seed_topic(seed_topic)
        if not cleaned:
            return []

        # 用户已经给了明确方向时，优先保留这个意图，只借市场样本去扩展相邻变体，
        # 而不是直接被热点结果覆盖掉。
        related_videos = self._find_related_videos(cleaned, videos)
        keywords = self._extract_keywords(cleaned) or [cleaned[:12]]
        base_style = self._pick_video_type(cleaned)
        if related_videos:
            related_style = self._pick_video_type(related_videos[0].title)
            if related_style:
                base_style = related_style

        candidates = self._build_seed_candidates(cleaned, related_videos)

        ideas: List[TopicIdea] = []
        for index, (variant, topic) in enumerate(candidates):
            idea_keywords = list(dict.fromkeys(keywords + [variant]))[:6]
            score = 100 - index * 3
            ideas.append(
                TopicIdea(
                    topic=topic,
                    reason=self._build_seed_reason(cleaned, variant, related_videos, partition_name, up_ids),
                    video_type=base_style,
                    keywords=idea_keywords,
                    score=score,
                )
            )
        return ideas

    # 合并优先结果和补充结果，并按顺序去重截断。
    def _merge_ideas(self, preferred: List[TopicIdea], fallback: List[TopicIdea], limit: int = 3) -> List[TopicIdea]:
        result: List[TopicIdea] = []
        seen = set()
        for idea in preferred + fallback:
            key = idea.topic.strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(idea)
            if len(result) >= limit:
                break
        return result

    # 执行完整选题流程，汇总热点、分区和同类账号样本后产出最终建议。
    def run(
        self,
        partition_name: str | None = None,
        up_ids: Iterable[int] | None = None,
        seed_topic: str | None = None,
    ) -> Dict[str, Any]:
        hot_videos = self.fetch_hot_videos()
        partition_videos = self.fetch_partition_videos(partition_name)
        peer_videos = self.fetch_peer_up_videos(up_ids)
        all_videos = hot_videos + partition_videos + peer_videos

        preferred = self._generate_seed_topics(seed_topic, all_videos, partition_name, up_ids)
        trending = self._generate_trending_topics(all_videos)
        # 先用用户种子主题的结果，数量不够时再拿趋势结果补齐前三个建议。
        ideas = self._merge_ideas(preferred, trending, limit=3)

        return {
            "ideas": ideas,
            "source_count": len(all_videos),
            "videos": all_videos,
            "seed_topic": seed_topic or "",
        }
