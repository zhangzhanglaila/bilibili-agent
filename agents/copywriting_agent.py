"""文案 Agent：根据选题生成发布文案。"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from core.llm_client import LLMClient
from core.models import CopywritingResult, TopicIdea
from core.schemas import CopywritingResultSchema


STYLE_GUIDE = {
    "干货": "表达清晰，节奏快，强调结论先行和可执行步骤。",
    "教学": "像老师带着做一遍，步骤明确，适合新手。",
    "搞笑": "保留信息量，同时加入轻松调侃和反差包袱。",
    "混剪": "强调高能片段、节奏感和视觉冲击。",
}


class CopywritingAgent:
    # 初始化文案 Agent，并准备可选的 LLM 增强能力。
    def __init__(self, llm_client: LLMClient | None = None) -> None:
        self.llm = llm_client or LLMClient()

    # 规则模板和 LLM 输出都走同一套清洗逻辑，避免前端拿到两种风格完全不同的脏数据。
    def _clean_text(self, text: str) -> str:
        value = re.sub(r"\s+", " ", text or "")
        return value.strip(" ，,。.;；:：-_")














    # 不依赖模型时的最小兜底：只基于当前选题本身构造结构，不再使用写死的异地恋/约会/起号等文案模板。
    def _fallback(self, topic: str, style: str) -> CopywritingResult:
        clean_topic = self._clean_text(topic) or "B站内容策划"
        clean_style = self._clean_text(style) or "干货"
        titles = [
            clean_topic,
            f"{clean_topic}：完整过程记录" if not clean_topic.endswith("记录") else f"{clean_topic}的细节拆解",
            f"{clean_topic}：这次把关键细节都拍下来了",
        ]
        script = [
            {"section": "开头钩子", "duration": "0-8 秒", "content": f"先用一句话点明{clean_topic}里最值得看的结果或反差。"},
            {"section": "核心内容 1", "duration": "8-30 秒", "content": f"交代{clean_topic}最关键的场景和对象。"},
            {"section": "核心内容 2", "duration": "30-60 秒", "content": f"补充{clean_topic}的细节、对比或变化。"},
            {"section": "结尾互动", "duration": "60-75 秒", "content": f"结尾留一个和{clean_topic}有关的低门槛问题。"},
        ]
        tags = [tag for tag in [clean_topic, clean_style, "B站创作"] if len(tag) >= 2]
        return CopywritingResult(
            topic=clean_topic,
            style=clean_style,
            titles=list(dict.fromkeys(titles))[:3],
            script=script,
            description=f"围绕「{clean_topic}」的完整记录，文案风格：{clean_style}。",
            tags=tags,
            pinned_comment=f"你更想看{clean_topic}里的哪一段继续展开？评论区告诉我。",
            raw_text="fallback",
        )

    # 判断标题是否仍然落回了提问式 / 教学式模板。
    def _is_bad_title(self, title: str) -> bool:
        clean = self._clean_text(title)
        if not clean:
            return True
        if "?" in clean or "？" in clean or clean.endswith(("吗", "呢")):
            return True
        if any(clean.startswith(prefix) for prefix in ["别直接", "别一上来就"]):
            return True
        if any(
            token in clean
            for token in [
                "为什么",
                "如何",
                "怎么",
                "哪种",
                "哪类",
                "该怎么",
                "先做什么",
                "先拍什么",
                "先跳什么",
                "更容易起量",
                "更容易进推荐",
                "更容易被推荐",
                "先做哪种切口",
                "教程",
                "攻略",
                "教你",
            ]
        ):
            return True
        return False

    # 统一清洗标题列表；如果模型结果仍然模板化，则自动用规则标题补齐。
    def _normalize_titles(self, raw_titles: object, fallback_titles: List[str]) -> List[str]:
        values = raw_titles if isinstance(raw_titles, list) else []
        result: List[str] = []
        for item in values:
            clean = self._clean_text(str(item))
            if self._is_bad_title(clean) or clean in result:
                continue
            result.append(clean)

        for item in fallback_titles:
            clean = self._clean_text(item)
            if not clean or clean in result:
                continue
            result.append(clean)
            if len(result) >= 3:
                break
        return result[:3] or fallback_titles








    # 从模型结果里挑出可用标题，失败时回退到本地兜底标题。
    def _pick_titles(self, data: Dict[str, Any], fallback: CopywritingResult) -> List[str]:
        return self._normalize_titles(data.get("titles"), fallback.titles)

    # 从模型结果里挑出可用脚本段落，失败时回退到本地兜底脚本。
    def _pick_script(self, data: Dict[str, Any], fallback: CopywritingResult) -> List[Dict[str, str]]:
        raw = data.get("script")
        if not isinstance(raw, list):
            return fallback.script

        result: List[Dict[str, str]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            section = self._clean_text(str(item.get("section", "")))
            duration = self._clean_text(str(item.get("duration", "")))
            content = self._clean_text(str(item.get("content", "")))
            if not content:
                continue
            result.append(
                {
                    "section": section or "片段",
                    "duration": duration or "",
                    "content": content,
                }
            )
        if not result:
            return fallback.script
        if len(result) < 4:
            return fallback.script
        return result

    # 从模型结果里挑出可用标签，失败时回退到本地兜底标签。
    def _pick_tags(self, data: Dict[str, Any], fallback: CopywritingResult) -> List[str]:
        raw = data.get("tags")
        if not isinstance(raw, list):
            return fallback.tags

        result: List[str] = []
        for item in raw:
            clean = self._clean_text(str(item))
            if len(clean) < 2 or clean in result:
                continue
            result.append(clean)
        return result[:15] or fallback.tags

    # 执行完整文案生成流程，先准备规则兜底，再按需用 LLM 增强。
    def run(self, topic: str | None = None, topic_idea: TopicIdea | None = None, style: str = "干货") -> CopywritingResult:
        final_topic = self._clean_text(topic or (topic_idea.topic if topic_idea else "B站高效运营"))
        fallback = self._fallback(final_topic, style)
        fallback_json = {
            "titles": fallback.titles,
            "script": fallback.script,
            "description": fallback.description,
            "tags": fallback.tags,
            "pinned_comment": fallback.pinned_comment,
        }
        system_prompt = "你是 B 站百万粉 UP 主的文案总监，输出能直接发布的视频文案。"
        user_prompt = (
            f"主题：{final_topic}\n"
            f"风格：{style}\n"
            f"风格要求：{STYLE_GUIDE.get(style, STYLE_GUIDE['干货'])}\n"
            "请基于创作者场景生成自然、可直接口播和发布的 JSON，避免复读输入词，避免机械使用“高效做法”等空泛表述。"
            "其中 titles 必须是 3 个生活化、叙事感、陈述型的 B 站标题，像真实 vlog / 日常记录会使用的标题；"
            "不要提问句，不要教学口吻，不要出现“为什么 / 怎么 / 如何 / 哪种 / 先做什么 / 更容易起量 / 更容易进推荐”这类模板化表达。"
            "script 必须是可直接口播的短视频分段脚本，有具体场景、细节和情绪，按 0-8 秒开头钩子、8-30 秒核心画面1、30-60 秒核心画面2、60-75 秒结尾互动来写。"
            "避免出现“完播、推荐机制、流量、起量”等运营术语。"
            "字段为 titles(3个标题), script(数组，每项包含section/duration/content), "
            "description, tags(10-15个), pinned_comment。"
        )
        data = self.llm.invoke_json_validated(
            system_prompt, user_prompt, fallback_json, schema_cls=CopywritingResultSchema,
        )
        if not isinstance(data, dict):
            data = fallback_json

        description = self._clean_text(str(data.get("description", ""))) or fallback.description
        pinned_comment = self._clean_text(str(data.get("pinned_comment", ""))) or fallback.pinned_comment

        return CopywritingResult(
            topic=final_topic,
            style=style,
            titles=self._pick_titles(data, fallback),
            script=self._pick_script(data, fallback),
            description=description,
            tags=self._pick_tags(data, fallback),
            pinned_comment=pinned_comment,
            raw_text=str(data),
        )
