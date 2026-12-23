from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web.services.content import (
    build_hot_analysis,
    build_low_performance_analysis,
    classify_video_performance,
)
from web.services.diagnosis import build_video_diagnosis, select_diagnosis_peers


def _peer(bvid: str, title: str, view: int, like: int, favorite: int, reply: int, share: int, coin: int = 0) -> dict:
    return {
        "bvid": bvid,
        "title": title,
        "author": f"UP-{bvid}",
        "url": f"https://www.bilibili.com/video/{bvid}",
        "view": view,
        "like": like,
        "favorite": favorite,
        "reply": reply,
        "share": share,
        "coin": coin,
    }


class DiagnosisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.resolved = {
            "bv_id": "BV1target0001",
            "title": "法国赶海遇蜘蛛蟹，徒手抓了十几只回家",
            "topic": "赶海收获记录",
            "partition": "life",
            "partition_label": "生活",
            "keywords": ["法国", "赶海", "蜘蛛蟹"],
            "stats": {
                "view": 12000,
                "like": 240,
                "coin": 30,
                "favorite": 80,
                "reply": 12,
                "share": 5,
                "like_rate": 0.02,
                "coin_rate": 0.0025,
                "favorite_rate": 0.0067,
            },
        }
        self.peers = [
            _peer("BV1peer00001", "法国赶海蜘蛛蟹收获满满", 300000, 18000, 5000, 800, 200, 900),
            _peer("BV1peer00002", "赶海遇到蜘蛛蟹，徒手抓了十几只", 150000, 9000, 2000, 400, 100, 500),
            _peer("BV1peer00003", "法国海边赶海捡海鲜", 80000, 4000, 900, 150, 40, 200),
            _peer("BV1peer00004", "蜘蛛蟹繁殖季赶海记录", 60000, 2000, 500, 90, 20, 80),
        ]

    def test_peer_relative_diagnosis_marks_weaknesses_with_numbers(self) -> None:
        result = build_video_diagnosis(self.resolved, self.peers)

        self.assertEqual(result["diagnosis_type"], "peer_relative")
        self.assertEqual(result["peer_count"], 4)
        self.assertFalse(result["is_hot"])
        self.assertTrue(result["weaknesses"])
        self.assertIn("播放量", result["weaknesses"][0])
        self.assertIn("115,000", result["weaknesses"][0])
        # 同方向标杆要能说明好在哪
        top_peer = result["benchmark_insights"]["top_peers"][0]
        self.assertEqual(top_peer["bvid"], "BV1peer00001")
        self.assertIn("播放", top_peer["why_better"])
        self.assertTrue(result["benchmark_insights"]["what_good_looks_like"])
        # 改进动作要指向具体短板指标
        actions = " ".join(result["improvement_actions"])
        self.assertIn("播放", actions)
        self.assertIn("点赞率", actions)

    def test_peer_relative_diagnosis_recognizes_true_quality_video(self) -> None:
        strong = dict(self.resolved)
        strong["stats"] = {
            "view": 500000,
            "like": 40000,
            "coin": 8000,
            "favorite": 12000,
            "reply": 2500,
            "share": 600,
            "like_rate": 0.08,
            "coin_rate": 0.016,
            "favorite_rate": 0.024,
        }
        result = build_video_diagnosis(strong, self.peers)

        self.assertTrue(result["is_hot"])
        self.assertGreaterEqual(result["score"], 82)
        self.assertTrue(result["strengths"])
        self.assertIn("前", result["strengths"][0])
        self.assertIn("优势", " ".join(result["key_findings"]))

    def test_fallback_without_peers_uses_absolute_thresholds(self) -> None:
        result = build_video_diagnosis(self.resolved, [])

        self.assertEqual(result["diagnosis_type"], "absolute_fallback")
        self.assertEqual(result["peer_count"], 0)
        self.assertTrue(result["weaknesses"])
        self.assertTrue(result["improvement_actions"])

    def test_select_diagnosis_peers_prefers_overlap_and_excludes_target(self) -> None:
        peers = list(self.peers) + [
            {"bvid": "BV1target0001", "title": "法国赶海遇蜘蛛蟹", "view": 999999},
            {"bvid": "BV1other0001", "title": "完全无关的钢琴演奏", "view": 999999},
        ]
        selected = select_diagnosis_peers(self.resolved, peers)

        bvids = [item["bvid"] for item in selected]
        self.assertNotIn("BV1target0001", bvids)
        self.assertNotIn("BV1other0001", bvids)

    def test_classify_and_analysis_helpers_include_benchmark_points(self) -> None:
        performance = classify_video_performance(self.resolved, peers=self.peers)
        low_analysis = build_low_performance_analysis(self.resolved, performance, {"diagnosis": "标题偏长"}, {"ideas": []})
        hot_analysis = build_hot_analysis(self.resolved, performance, {"ideas": []})

        self.assertEqual(performance["diagnosis_type"], "peer_relative")
        self.assertTrue(any("标题层面" in point or "同方向标杆" in point for point in low_analysis["analysis_points"]))
        self.assertTrue(low_analysis["improvement_actions"])
        self.assertTrue(any("同方向标杆" in point for point in hot_analysis["analysis_points"]))
        self.assertEqual(hot_analysis["benchmark_insights"]["top_peers"][0]["bvid"], "BV1peer00001")


if __name__ == "__main__":
    unittest.main()


class AnalysisDefaultsTests(unittest.TestCase):
    def test_finalized_analysis_uses_peer_data_instead_of_templates(self) -> None:
        from web.services.reference import normalize_module_analysis_payload

        resolved = {
            "bv_id": "BV1target0001",
            "url": "https://www.bilibili.com/video/BV1target0001",
            "title": "法国赶海遇蜘蛛蟹，徒手抓了十几只回家",
            "topic": "赶海收获记录",
            "partition": "life",
            "partition_label": "生活",
            "keywords": ["法国", "赶海", "蜘蛛蟹"],
            "stats": {"view": 12000, "like": 240, "coin": 30, "favorite": 80, "reply": 12, "share": 5},
        }
        peers = [
            _peer("BV1peer00001", "法国赶海蜘蛛蟹收获满满", 300000, 18000, 5000, 800, 200, 900),
            _peer("BV1peer00002", "赶海遇到蜘蛛蟹，徒手抓了十几只", 150000, 9000, 2000, 400, 100, 500),
            _peer("BV1peer00003", "法国海边赶海捡海鲜", 80000, 4000, 900, 150, 40, 200),
        ]
        for peer in peers:
            peer["duration"] = 180
            peer["like_rate"] = peer["like"] / peer["view"]
        performance = build_video_diagnosis(resolved, peers)
        reference_videos = [{"title": peer["title"], "url": peer["url"], "duration": 180} for peer in peers]

        analysis = normalize_module_analysis_payload(
            {},
            resolved=resolved,
            performance=performance,
            topic_result={"ideas": []},
            optimize_result={},
            reference_videos=reference_videos,
        )

        formulas = analysis["benchmark_analysis"]["common_title_formulas"]
        self.assertTrue(formulas)
        self.assertTrue(any("同方向 3 条高表现标题" in item for item in formulas))
        rhythm = analysis["benchmark_analysis"]["common_rhythm_formulas"]
        self.assertTrue(any("平均时长约 180 秒" in item for item in rhythm))
        self.assertTrue(any("播放量" in item for item in analysis["analysis_points"]))
        self.assertTrue(any("播放" in item for item in analysis["content_suggestions"]))
        # 不再出现写死的分区模板话术
        self.assertFalse(any("前 3 秒先抛结论" in item or "工作日 19:00-22:00" in item for item in analysis["analysis_points"] + analysis["content_suggestions"]))


class CopywritingFallbackTests(unittest.TestCase):
    def test_copy_agent_fallback_is_topic_driven_without_lane_templates(self) -> None:
        from agents.copywriting_agent import CopywritingAgent
        from web.services.runtime import normalize_copy_result_payload

        agent = CopywritingAgent.__new__(CopywritingAgent)
        result = agent._fallback("露营夜里突然下暴雨", "干货")
        self.assertEqual(len(result.titles), 3)
        self.assertTrue(all("露营" in title for title in result.titles))
        self.assertEqual(len(result.script), 4)
        self.assertTrue(all("露营" in item["content"] for item in result.script))
        joined = " ".join(result.titles) + result.description + result.pinned_comment
        self.assertNotIn("异地恋", joined)
        self.assertNotIn("早午餐", joined)

        # 其他赛道也走同一套逻辑，不再出现写死的固定文案
        romance = agent._fallback("和女朋友在酒店吃早午餐的一天", "干货")
        self.assertNotIn("小清吧", " ".join(romance.titles) + romance.description)

        payload = normalize_copy_result_payload({"titles": ["露营遇到暴雨"], "script": []}, "露营夜里突然下暴雨", "干货")
        self.assertEqual(payload["titles"][0], "露营遇到暴雨")
        self.assertEqual(len(payload["script"]), 4)
        self.assertIn("露营夜里突然下暴雨", payload["description"])


class RulesDiagnosisWiringTests(unittest.TestCase):
    def test_rules_analysis_branches_expose_diagnosis_block(self) -> None:
        from web.services.diagnosis import build_video_diagnosis as diagnose

        resolved = {
            "bv_id": "BV1target0001",
            "title": "法国赶海遇蜘蛛蟹，徒手抓了十几只回家",
            "topic": "赶海收获记录",
            "partition": "life",
            "partition_label": "生活",
            "keywords": ["法国", "赶海", "蜘蛛蟹"],
            "stats": {"view": 12000, "like": 240, "coin": 30, "favorite": 80, "reply": 12, "share": 5},
        }
        peers = [
            _peer("BV1peer00001", "法国赶海蜘蛛蟹收获满满", 300000, 18000, 5000, 800, 200, 900),
            _peer("BV1peer00002", "赶海遇到蜘蛛蟹，徒手抓了十几只", 150000, 9000, 2000, 400, 100, 500),
            _peer("BV1peer00003", "法国海边赶海捡海鲜", 80000, 4000, 900, 150, 40, 200),
        ]
        performance = classify_video_performance(resolved, peers=peers)
        low = build_low_performance_analysis(resolved, performance, {"diagnosis": "测试诊断"}, {"ideas": []})
        hot = build_hot_analysis(resolved, performance, {"ideas": []})

        for analysis in (low, hot):
            block = analysis["diagnosis"]
            self.assertEqual(block["diagnosis_type"], "peer_relative")
            self.assertEqual(block["peer_count"], 3)
            self.assertTrue(block["metrics"])
            self.assertTrue(block["benchmark_insights"]["top_peers"])
            self.assertTrue(block["improvement_actions"])

    def test_pseudo_tag_samples_are_excluded_from_peer_diagnosis(self) -> None:
        from web.services.diagnosis import select_diagnosis_peers

        resolved = {
            "title": "法国赶海遇蜘蛛蟹",
            "partition": "life",
            "keywords": ["赶海", "蜘蛛蟹"],
        }
        peers = [
            {"bvid": "tag-赶海 教程/趋势", "title": "赶海 教程/趋势", "view": 999999},
            _peer("BV1peer00001", "法国赶海蜘蛛蟹收获满满", 300000, 18000, 5000, 800, 200),
        ]
        selected = select_diagnosis_peers(resolved, peers)
        self.assertEqual([item["bvid"] for item in selected], ["BV1peer00001"])
