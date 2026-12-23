"""Tests for Pydantic output validation schemas."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from core.schemas import (
    CopywritingResultSchema,
    OptimizationSuggestionSchema,
    ScriptSectionSchema,
    TopicIdeaSchema,
    TopicResultSchema,
    validate_llm_output,
)


class TestCopywritingResultSchema:
    def test_valid_minimal(self):
        data = {"titles": ["标题一"], "script": [], "description": "", "tags": [], "pinned_comment": ""}
        result = CopywritingResultSchema.model_validate(data)
        assert len(result.titles) == 1

    def test_valid_full(self):
        data = {
            "titles": ["标题一", "标题二", "标题三"],
            "script": [
                {"section": "开头", "duration": "0-8s", "content": "大家好"},
                {"section": "正文", "duration": "8-30s", "content": "今天分享"},
                {"section": "高潮", "duration": "30-50s", "content": "最关键"},
                {"section": "结尾", "duration": "50-60s", "content": "下期见"},
            ],
            "description": "这是一个视频",
            "tags": ["tag1", "tag2", "tag3"],
            "pinned_comment": "欢迎评论",
        }
        result = CopywritingResultSchema.model_validate(data)
        assert len(result.titles) == 3
        assert len(result.script) == 4

    def test_empty_titles_fails(self):
        data = {"titles": [], "script": [], "description": "", "tags": [], "pinned_comment": ""}
        with pytest.raises(ValidationError):
            CopywritingResultSchema.model_validate(data)

    def test_missing_titles_fails(self):
        data = {"script": [], "description": "", "tags": [], "pinned_comment": ""}
        with pytest.raises(ValidationError):
            CopywritingResultSchema.model_validate(data)

    def test_script_section_missing_content_fails(self):
        data = {
            "titles": ["标题"],
            "script": [{"section": "开头", "duration": "0-8s"}],
            "description": "",
            "tags": [],
            "pinned_comment": "",
        }
        with pytest.raises(ValidationError):
            CopywritingResultSchema.model_validate(data)

    def test_tags_filtered_by_min_length(self):
        data = {
            "titles": ["标题"],
            "script": [],
            "description": "",
            "tags": ["ab", "a", "有效标签"],
            "pinned_comment": "",
        }
        result = CopywritingResultSchema.model_validate(data)
        assert "a" not in result.tags
        assert "ab" in result.tags
        assert "有效标签" in result.tags

    def test_titles_filtered_empty_strings(self):
        data = {"titles": ["有效标题", "", "  ", "另一个"], "script": [], "description": "", "tags": [], "pinned_comment": ""}
        result = CopywritingResultSchema.model_validate(data)
        assert len(result.titles) == 2


class TestOptimizationSuggestionSchema:
    def test_valid(self):
        data = {
            "diagnosis": "播放量偏低",
            "optimized_titles": ["新标题一", "新标题二"],
            "cover_suggestion": "使用对比色",
            "content_suggestions": ["建议一", "建议二"],
        }
        result = OptimizationSuggestionSchema.model_validate(data)
        assert len(result.optimized_titles) == 2

    def test_empty_is_valid(self):
        data = {}
        result = OptimizationSuggestionSchema.model_validate(data)
        assert result.diagnosis == ""
        assert result.optimized_titles == []


class TestTopicIdeaSchema:
    def test_valid(self):
        data = {"topic": "赶海vlog", "reason": "热度高", "video_type": "生活", "keywords": ["赶海"], "score": 85.0}
        result = TopicIdeaSchema.model_validate(data)
        assert result.topic == "赶海vlog"

    def test_empty_topic_fails(self):
        data = {"topic": "", "reason": "x"}
        with pytest.raises(ValidationError):
            TopicIdeaSchema.model_validate(data)

    def test_negative_score_fails(self):
        data = {"topic": "test", "score": -1.0}
        with pytest.raises(ValidationError):
            TopicIdeaSchema.model_validate(data)


class TestValidateLlmOutput:
    def test_valid_returns_true(self):
        data = {"titles": ["标题"], "script": [], "description": "", "tags": [], "pinned_comment": ""}
        is_valid, err = validate_llm_output(data, CopywritingResultSchema)
        assert is_valid is True
        assert err == ""

    def test_invalid_returns_false(self):
        data = {"titles": []}
        is_valid, err = validate_llm_output(data, CopywritingResultSchema)
        assert is_valid is False
        assert "titles" in err.lower() or "at least" in err.lower() or "min_length" in err.lower()

    def test_none_schema_always_valid(self):
        data = {"anything": "goes"}
        is_valid, err = validate_llm_output(data, CopywritingResultSchema)
        # This should fail because titles is missing
        assert is_valid is False
