"""数据优化 Agent：拉取视频数据、入库并输出优化建议。"""
from __future__ import annotations

import re
from typing import Dict, List

from bilibili_api import sync, video

from core.db import SQLiteStore
from core.llm_client import LLMClient
from core.models import OptimizationSuggestion, VideoMetrics
from core.schemas import OptimizationSuggestionSchema


class OptimizationAgent:
    # 初始化优化 Agent，准备持久化快照的存储层和可选的 LLM 增强能力。
    def __init__(self, store: SQLiteStore | None = None, llm_client: LLMClient | None = None) -> None:
        self.store = store or SQLiteStore()
        self.llm = llm_client or LLMClient()

    # 统一清洗标题文本，避免模板替换后残留多余空格和标点。
    def _clean_text(self, text: str) -> str:
        value = re.sub(r"\s+", " ", text or "")
        return value.strip(" ，,。.;；:：-_")

    # 从标题里提取“第 x 期”这类期数前缀，保留原视频常见的连载感。
    def _extract_episode_prefix(self, title: str) -> tuple[str, str]:
        clean = self._clean_text(title)
        match = re.match(r"^(第\s*\d+\s*期)[：:\s-]*", clean)
        if not match:
            return "", clean
        return self._clean_text(match.group(1)), self._clean_text(clean[match.end() :])

    # 统一处理标题前缀拼接，避免多空格和孤立冒号。
    def _join_episode_prefix(self, episode: str, text: str) -> str:
        body = self._clean_text(text)
        prefix = self._clean_text(episode)
        return f"{prefix} {body}".strip() if prefix else body

    # 拆开标题主语和后半段细节，方便后续按生活流 / 实测流重新组织表达。
    def _split_title_parts(self, title: str) -> tuple[str, str, str]:
        episode, remainder = self._extract_episode_prefix(title)
        if "：" in remainder:
            subject, detail = remainder.split("：", 1)
        elif ":" in remainder:
            subject, detail = remainder.split(":", 1)
        else:
            subject, detail = remainder, ""
        return episode, self._clean_text(subject), self._clean_text(detail)

    # 让标题主语更像正常 B 站陈述句，而不是对用户说话。
    def _normalize_subject(self, subject: str) -> str:
        clean = self._clean_text(subject)
        clean = re.sub(r"^(你的|我的|我们|你们)", "", clean)
        clean = re.sub(r"(怎么|如何|为什么|教程|攻略|技巧|方法)$", "", clean)
        return self._clean_text(clean) or "这条内容"

    # 拆出标题细节里按流程记录的小片段。
    def _extract_detail_segments(self, detail: str) -> List[str]:
        clean = self._clean_text(detail)
        if not clean:
            return []
        parts = re.split(r"[+＋|｜/、，,]", clean)
        segments: List[str] = []
        for part in parts:
            value = self._clean_text(part)
            if len(value) < 2 or value in segments:
                continue
            segments.append(value)
        return segments[:8]

    # 规则模式下的标题改写：不写死任何赛道文案，完全基于原标题自身结构（期数/主语/细节）重组，
    # 并可选采用同方向高表现对标标题（要求共享核心词，避免硬搬无关标题）。
    def _build_fallback_titles(self, title: str, benchmark_titles: List[str] | None = None) -> List[str]:
        episode, subject, detail = self._split_title_parts(title)
        # 无冒号但有逗号/句号分隔时，用第一个分隔符切出「主语 + 细节」，便于做结构化前置/后置改写。
        structured_colon = "：" in title or ":" in title
        if not detail and not structured_colon:
            comma_parts = [self._clean_text(part) for part in re.split(r"[，,。；;]", subject) if self._clean_text(part)]
            if len(comma_parts) >= 2:
                subject = comma_parts[0]
                detail = "，".join(comma_parts[1:])
        subject = self._normalize_subject(subject)
        segments = self._extract_detail_segments(detail)
        original = self._clean_text(title)
        peer_titles = [self._clean_text(item) for item in (benchmark_titles or []) if self._clean_text(item)]
        result: List[str] = []

        def push(value: str) -> None:
            clean = self._clean_text(value)
            if clean and clean != original and clean not in result:
                result.append(clean)

        try:
            from web.services.reference_ranking import content_tokens

            target_tokens = set(content_tokens(title))
        except Exception:
            target_tokens = set(re.findall(r"[\u4e00-\u9fff]{2,}", title))

        def shared_tokens(peer: str) -> int:
            try:
                from web.services.reference_ranking import content_tokens

                return len(target_tokens & set(content_tokens(peer)))
            except Exception:
                return len(target_tokens & set(re.findall(r"[\u4e00-\u9fff]{2,}", peer)))

        # 1) 采用与当前主题共享核心词且重合度最高的一条同方向高表现标题
        relevant_peers = sorted(
            [peer for peer in peer_titles if shared_tokens(peer) >= 1],
            key=shared_tokens,
            reverse=True,
        )
        if relevant_peers:
            push(relevant_peers[0])
        # 2) 基于原标题结构重组：无冒号时把后半段提到冒号后，形成「对象：看点」结构；
        #    有多个细节片段时把第一个片段前置，不引入新的事实。
        if detail and not structured_colon:
            push(self._join_episode_prefix(episode, f"{subject}：{detail}"))
        if len(segments) >= 2:
            head = segments[0]
            rest = "、".join(segments[1:3])
            push(self._join_episode_prefix(episode, f"{head}，{subject}：{rest}"))
        elif detail and structured_colon:
            # 已有冒号结构：把细节提到标题最前面做“看点前置”
            push(self._join_episode_prefix(episode, f"{detail}：{subject}"))
        # 3) 兜底：没有可用对标/细节时，保留原标题本身，而不是拼出空泛套话
        if not result and original:
            result.append(original)
        return result[:2]

    # 过滤掉“90 秒讲清 / 做对这一步”这类模板化标题。
    def _is_bad_optimized_title(self, title: str) -> bool:
        clean = self._clean_text(title)
        if not clean:
            return True
        if "?" in clean or "？" in clean or clean.endswith(("吗", "呢")):
            return True
        return any(
            token in clean
            for token in [
                "90 秒讲清",
                "90秒讲清",
                "最关键的 3 个点",
                "最关键的3个点",
                "做对这一步",
                "效果会完全不一样",
                "为什么",
                "如何",
                "怎么",
                "哪种",
                "教程",
                "攻略",
                "教你",
            ]
        )

    # 统一清洗优化标题；模型就算回了模板化结果，也自动退回到规则标题。
    def _normalize_optimized_titles(self, raw_titles: object, fallback_titles: List[str]) -> List[str]:
        values = raw_titles if isinstance(raw_titles, list) else []
        result: List[str] = []
        for item in values:
            clean = self._clean_text(str(item))
            if self._is_bad_optimized_title(clean) or clean in result:
                continue
            result.append(clean)
        for item in fallback_titles:
            clean = self._clean_text(item)
            if not clean or clean in result:
                continue
            result.append(clean)
            if len(result) >= 2:
                break
        return result[:2] or fallback_titles[:2]

    # 用公开互动数据估算一个近似完播率，供规则诊断和优化建议参考。
    def _estimate_completion_rate(self, duration: int, view: int, like: int, coin: int, favorite: int) -> float:
        if duration <= 0:
            return 0.0
        weighted = (like * 1.0 + coin * 1.2 + favorite * 1.4) / max(view, 1)
        return min(0.95, 0.22 + weighted * 10)

    # 拉取目标视频指标并写入本地快照，失败时返回可比较的兜底样本。
    def fetch_video_metrics(self, bv_id: str) -> VideoMetrics:
        try:
            target = video.Video(bvid=bv_id)
            info = sync(target.get_info())
            stat = info.get("stat", {})
            duration = int(info.get("duration") or 0)
            completion_rate = self._estimate_completion_rate(
                duration=duration,
                view=int(stat.get("view") or 0),
                like=int(stat.get("like") or 0),
                coin=int(stat.get("coin") or 0),
                favorite=int(stat.get("favorite") or 0),
            )
            avg_view_duration = duration * completion_rate
            metrics = VideoMetrics(
                bvid=bv_id,
                title=info.get("title", "未知视频"),
                author=info.get("owner", {}).get("name", "未知UP"),
                mid=int(info.get("owner", {}).get("mid") or 0),
                view=int(stat.get("view") or 0),
                like=int(stat.get("like") or 0),
                coin=int(stat.get("coin") or 0),
                favorite=int(stat.get("favorite") or 0),
                reply=int(stat.get("reply") or 0),
                share=int(stat.get("share") or 0),
                duration=duration,
                avg_view_duration=avg_view_duration,
                like_rate=int(stat.get("like") or 0) / max(int(stat.get("view") or 1), 1),
                completion_rate=completion_rate,
                source="目标视频",
                url=f"https://www.bilibili.com/video/{bv_id}",
                extra={"estimated": True},
            )
            self.store.save_video_metrics(metrics)
            return metrics
        except Exception:
            metrics = VideoMetrics(
                bvid=bv_id,
                title="演示视频",
                author="演示UP",
                view=12000,
                like=620,
                coin=180,
                favorite=240,
                reply=86,
                share=30,
                duration=180,
                avg_view_duration=88,
                like_rate=620 / 12000,
                completion_rate=88 / 180,
                source="fallback",
                extra={"estimated": True},
            )
            self.store.save_video_metrics(metrics)
            return metrics

    # 把当前视频和对标样本做规则对比，输出可直接执行的诊断与内容建议。
    # 说明：播放量分布通常长尾偏态，直接取均值容易被个别爆款拉高；这里改用中位数做基准，
    # 并对比点赞率/收藏率/评论率/转发率/投币率与完播率，给出对应到具体维度的建议。
    def _rule_based_diagnosis(self, current: VideoMetrics, benchmark_videos: List[VideoMetrics]) -> Dict[str, List[str] | str]:
        def _median(values: List[float]) -> float:
            ordered = sorted(float(v) for v in values)
            size = len(ordered)
            if size == 0:
                return 0.0
            mid = size // 2
            if size % 2 == 1:
                return ordered[mid]
            return (ordered[mid - 1] + ordered[mid]) / 2.0

        view = max(int(current.view or 0), 1)
        current_rates = {
            "like_rate": float(current.like_rate or 0.0) or current.like / view,
            "favorite_rate": current.favorite / view,
            "reply_rate": current.reply / view,
            "share_rate": current.share / view,
            "coin_rate": current.coin / view,
        }
        views = [v.view for v in benchmark_videos if v.view > 0]
        median_views = _median(views) if views else float(current.view)
        median_completion = _median([v.completion_rate for v in benchmark_videos if v.completion_rate > 0]) if benchmark_videos else float(current.completion_rate)
        diagnosis: List[str] = []
        content_suggestions: List[str] = []

        def peer_median(attr: str) -> float:
            count_attr = attr[:-5] if attr.endswith("_rate") else attr  # like_rate -> like
            values = []
            for video in benchmark_videos:
                base = max(int(video.view or 0), 1)
                if attr == "like_rate":
                    value = float(video.like_rate or 0.0) or video.like / base
                else:
                    value = float(getattr(video, count_attr, 0) or 0) / base
                if value > 0:
                    values.append(value)
            return _median(values)

        if median_views > 0 and current.view < median_views * 0.6:
            diagnosis.append(
                f"当前播放（{current.view:,}）明显低于同类样本中位数（{int(median_views):,}），标题和封面吸引力不足。"
            )
            content_suggestions.append("前 3 秒直接抛出结果或反差观点，减少铺垫。")
        if current.completion_rate < min(0.45, median_completion * 0.8 if median_completion > 0 else 0.45):
            diagnosis.append("估算完播率偏低，开头钩子不够强或中段节奏偏慢。")
            content_suggestions.append("将开头控制在 8 秒内，并提前预告结尾收益点。")

        rate_meta = (
            ("like_rate", "点赞率", "增加一条可直接复制执行的清单，提高收藏和点赞意愿。"),
            ("favorite_rate", "收藏率", "把核心方法整理成可保存的步骤/清单，并在开头提示值得收藏。"),
            ("reply_rate", "评论率", "结尾抛一个低门槛二选一或站队问题，增加评论讨论。"),
            ("share_rate", "转发率", "强化「转给朋友看」的场景（避坑、反差结论或共识表达）。"),
            ("coin_rate", "投币率", "结尾自然引导“觉得有用可以投币支持”，补充只有看完才拿得到的总结。"),
        )
        for attr, label, suggestion in rate_meta:
            peer_value = peer_median(attr)
            current_value = current_rates[attr]
            # 若样本都没有该维度数据（如搜索样本 coin 常为 0），则跳过避免误判。
            if peer_value <= 0 or current_value <= 0:
                if peer_value > 0 and current_value <= 0:
                    diagnosis.append(f"{label}（0.00%）明显低于同类样本中位数（{peer_value:.2%}）。")
                    content_suggestions.append(suggestion)
                continue
            if current_value < peer_value * 0.8:
                diagnosis.append(
                    f"{label}（{current_value:.2%}）低于同类样本中位数（{peer_value:.2%}），对应维度的吸引力和转化不足。"
                )
                content_suggestions.append(suggestion)
        if not diagnosis:
            diagnosis.append("整体数据正常，建议做标题和封面的小幅 AB 测试。")
            content_suggestions.append("保持当前内容结构，只测试标题措辞和封面文案。")
        return {
            "diagnosis": "；".join(diagnosis),
            "content_suggestions": list(dict.fromkeys(content_suggestions))[:5],
        }

    # 构造基于视频真实数据与对标样本的兜底优化结果（规则模式 / LLM 不可用时的确定性输出）。
    def build_rule_optimization_payload(
        self,
        resolved: dict,
        diagnosis: dict | None = None,
        benchmark_videos: list | None = None,
    ) -> dict:
        """直接基于已解析的 resolved 数据与同方向对标样本给出优化建议，无需再次请求视频接口。"""
        title = str(resolved.get("title") or "").strip()
        performance = diagnosis if isinstance(diagnosis, dict) else {}
        benchmark_titles = [
            str((item.get("title") if isinstance(item, dict) else getattr(item, "title", "")) or "").strip()
            for item in (benchmark_videos or [])
        ]
        benchmark_titles = [item for item in benchmark_titles if item]
        weak_points = [str(item) for item in (performance.get("weaknesses") or []) if str(item).strip()]
        actions = [str(item) for item in (performance.get("improvement_actions") or []) if str(item).strip()]
        title_gap = [
            str(item)
            for item in ((performance.get("benchmark_insights") or {}).get("title_gap") or [])
            if str(item).strip()
        ]
        def _trim(value: str) -> str:
            return str(value or "").strip().rstrip("。；;，,")

        diagnosis_text = "；".join(_trim(item) for item in (weak_points[:2] + title_gap[:1]) if _trim(item)) or _trim(
            str(performance.get("summary") or "")
        )
        if not diagnosis_text:
            diagnosis_text = "当前未拿到足够对标数据，建议先基于现有指标优化标题和封面。"
        fallback_titles = self._build_fallback_titles(title, benchmark_titles)
        content_suggestions = list(dict.fromkeys(actions + title_gap))[:5]
        if not content_suggestions:
            content_suggestions = ["保持当前内容结构，优先测试标题措辞和封面文案。"]
        insights = performance.get("benchmark_insights") if isinstance(performance.get("benchmark_insights"), dict) else {}
        top_peer = next((item for item in (insights.get("top_peers") or []) if isinstance(item, dict)), None)
        if top_peer and top_peer.get("title"):
            cover_suggestion = f"对标《{top_peer['title']}》的封面构图：保留一个主体画面，配 6-10 字结果型文案。"
        else:
            cover_suggestion = "封面保留一个主体画面 + 6-10 字结果型文案，别把说明文字堆满画面。"
        return {
            "diagnosis": diagnosis_text,
            "optimized_titles": fallback_titles,
            "cover_suggestion": cover_suggestion,
            "content_suggestions": content_suggestions,
        }

    # 执行完整优化流程，先走规则兜底，再用 LLM 对建议做结构化增强。
    def run(self, bv_id: str, benchmark_videos: List[VideoMetrics] | None = None) -> OptimizationSuggestion:
        current = self.fetch_video_metrics(bv_id)
        benchmark_videos = benchmark_videos or []
        history = self.store.get_history(bv_id, limit=5)
        rules = self._rule_based_diagnosis(current, benchmark_videos)
        benchmark_titles = [video.title for video in benchmark_videos if getattr(video, "title", "")]
        fallback_titles = self._build_fallback_titles(current.title, benchmark_titles)
        fallback = {
            "diagnosis": rules["diagnosis"],
            "optimized_titles": fallback_titles,
            "cover_suggestion": "封面突出主体画面和结果词，使用高反差底色 + 6-10 字大字标题。",
            "content_suggestions": rules["content_suggestions"],
        }
        benchmark_summary = (
            f"历史记录 {len(history)} 条；对比样本 {len(benchmark_videos)} 条；"
            f"当前播放 {current.view:,}，点赞率 {current.like_rate:.2%}，估算完播率 {current.completion_rate:.2%}。"
        )
        system_prompt = "你是 B 站增长顾问，请基于数据输出可执行优化建议。"
        user_prompt = (
            f"当前视频标题：{current.title}\n"
            f"当前数据：播放 {current.view}，点赞 {current.like}，投币 {current.coin}，收藏 {current.favorite}，评论 {current.reply}，"
            f"转发 {current.share}，时长 {current.duration} 秒，估算完播率 {current.completion_rate:.2%}。\n"
            f"规则诊断：{rules['diagnosis']}\n"
            f"基准总结：{benchmark_summary}\n"
            "请返回 JSON，字段包含 diagnosis, optimized_titles(2个), cover_suggestion, content_suggestions(数组)。"
            "优化建议必须对应上面规则诊断中提到的具体指标短板；标题必须贴合原视频题材和口吻，不要提问句、不要套用通用模板。"
        )
        data = self.llm.invoke_json_validated(
            system_prompt, user_prompt, fallback, schema_cls=OptimizationSuggestionSchema,
        )
        return OptimizationSuggestion(
            bv_id=bv_id,
            diagnosis=data.get("diagnosis", fallback["diagnosis"]),
            optimized_titles=self._normalize_optimized_titles(
                data.get("optimized_titles", fallback["optimized_titles"]),
                fallback["optimized_titles"],
            ),
            cover_suggestion=data.get("cover_suggestion", fallback["cover_suggestion"]),
            content_suggestions=data.get("content_suggestions", fallback["content_suggestions"]),
            benchmark_summary=benchmark_summary,
            raw_text=str(data),
        )
