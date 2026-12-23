from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web.services.reference import (
    build_reference_rank_entry,
    build_reference_search_queries,
    build_video_benchmark_profile,
    has_semantic_reference_title,
    select_reference_videos,
)
from web.services.reference_ranking import (
    content_tokens,
    engagement_score,
    evaluate_candidate,
    extract_noun_phrases,
    extract_terms,
    relevance_score,
    target_terms,
)


class ReferenceRankingTests(unittest.TestCase):
    def test_profile_terms_come_from_video_itself(self) -> None:
        resolved = {
            "title": "露营夜里突然下暴雨，帐篷差点被吹跑",
            "topic": "露营夜里突然下暴雨",
            "partition": "life",
            "partition_label": "生活",
            "tname": "",
            "keywords": ["露营", "暴雨", "帐篷"],
        }

        profile = build_video_benchmark_profile(resolved)

        self.assertIn("露营", profile["terms"])
        self.assertIn("暴雨", profile["terms"])
        self.assertTrue(profile["queries"])
        # 不包含写死赛道模板词
        self.assertNotIn("赶海", " ".join(profile["terms"]))
        self.assertNotIn("网络喷子", " ".join(profile["terms"]))

    def test_noun_phrase_extraction_is_generic(self) -> None:
        self.assertIn("网络喷子", extract_noun_phrases("终于抓到了当初骂我的网络喷子"))
        self.assertIn("生活记录", extract_noun_phrases("开启2026生活记录"))
        # 跨分句不拼接
        phrases = extract_noun_phrases("法国赶海遇蜘蛛蟹繁殖，徒手抓十几只")
        self.assertFalse(any("记录法国" in phrase for phrase in phrases))

    def test_relevance_ranking_prefers_semantic_match_over_view_count(self) -> None:
        resolved = {
            "title": "露营夜里突然下暴雨，帐篷差点被吹跑",
            "topic": "露营夜里突然下暴雨",
            "partition": "life",
            "partition_label": "生活",
            "keywords": ["露营", "暴雨", "帐篷"],
        }
        terms = target_terms(resolved)
        matching = {"title": "露营遇到暴雨，帐篷进水一整夜", "view": 50000, "like": 3000, "partition": "life"}
        unrelated_big = {"title": "钢琴演奏合集", "view": 9000000, "like": 300000, "partition": "ent"}

        matching_rel, _ = relevance_score(matching, terms)
        unrelated_rel, _ = relevance_score(unrelated_big, terms)
        self.assertGreater(matching_rel, 0.3)
        self.assertEqual(unrelated_rel, 0.0)

        matching_key, matching_meta = build_reference_rank_entry(matching, resolved=resolved)
        unrelated_key, unrelated_meta = build_reference_rank_entry(unrelated_big, resolved=resolved)
        self.assertTrue(matching_meta["is_related"])
        self.assertFalse(unrelated_meta["is_related"])
        self.assertGreater(matching_key, unrelated_key)

    def test_engagement_score_uses_interaction_rates(self) -> None:
        low = {"view": 10000, "like": 100, "favorite": 10, "reply": 5}
        high = {"view": 10000, "like": 800, "favorite": 300, "reply": 100, "coin": 80, "share": 30}

        self.assertGreater(engagement_score(high), engagement_score(low) * 3)

    def test_select_reference_videos_orders_by_composite_score(self) -> None:
        resolved = {
            "bv_id": "BV1target0001",
            "title": "露营夜里突然下暴雨，帐篷差点被吹跑",
            "topic": "露营夜里突然下暴雨",
            "partition": "life",
            "partition_label": "生活",
            "keywords": ["露营", "暴雨", "帐篷"],
            "mid": 1,
            "up_name": "测试UP",
        }
        candidates = [
            {
                "bvid": "BV1weak00001",
                "title": "露营暴雨帐篷记录",
                "author": "UP1",
                "url": "https://www.bilibili.com/video/BV1weak00001",
                "cover": "https://example.com/1.jpg",
                "view": 120000,
                "like": 2000,
                "partition": "life",
                "source": "当前视频相关推荐",
            },
            {
                "bvid": "BV1strong001",
                "title": "露营遇到暴雨，帐篷进水后我这样处理",
                "author": "UP2",
                "url": "https://www.bilibili.com/video/BV1strong001",
                "cover": "https://example.com/2.jpg",
                "view": 180000,
                "like": 15000,
                "coin": 2000,
                "favorite": 6000,
                "reply": 1200,
                "share": 400,
                "partition": "life",
                "source": "当前视频相关推荐",
            },
        ]

        with patch("web.app.fetch_direct_related_reference_videos", return_value=[]):
            with patch("web.app.fetch_same_up_reference_videos", return_value=[]):
                with patch("web.app.fetch_search_reference_videos", return_value=[]):
                    with patch("web.app.fetch_reference_video_detail", return_value=None):
                        result = select_reference_videos(candidates, exclude_bvid=resolved["bv_id"], limit=6, resolved=resolved)

        self.assertEqual(
            [item["title"] for item in result],
            ["露营遇到暴雨，帐篷进水后我这样处理", "露营暴雨帐篷记录"],
        )

    def test_search_queries_and_semantic_title_are_generic(self) -> None:
        resolved = {
            "title": "露营夜里突然下暴雨，帐篷差点被吹跑",
            "topic": "露营夜里突然下暴雨",
            "partition": "life",
            "partition_label": "生活",
            "keywords": ["露营", "暴雨"],
        }
        queries = build_reference_search_queries(resolved=resolved)

        self.assertTrue(any("露营" in query for query in queries))
        self.assertTrue(has_semantic_reference_title("露营夜里突然下暴雨"))
        self.assertFalse(has_semantic_reference_title(""))


if __name__ == "__main__":
    unittest.main()
