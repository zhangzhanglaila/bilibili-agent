"""Tests for the evaluation framework."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from evaluation.eval_runner import (
    EvalCase,
    EvalRunner,
    EvalReport,
    load_golden_cases,
    evaluate_create_result,
    evaluate_copy_result,
    format_report,
)


GOLDEN_CASES_PATH = Path(__file__).parent.parent / "evaluation" / "golden_cases.json"


class TestLoadGoldenCases:
    def test_loads_all_cases(self):
        cases = load_golden_cases(GOLDEN_CASES_PATH)
        assert len(cases) >= 5

    def test_case_structure(self):
        cases = load_golden_cases(GOLDEN_CASES_PATH)
        for case in cases:
            assert case.id
            assert case.module in ("module_create", "module_analyze", "copy")
            assert isinstance(case.input, dict)
            assert isinstance(case.expectations, dict)

    def test_file_not_found(self):
        with pytest.raises(FileNotFoundError):
            load_golden_cases("nonexistent.json")


class TestEvaluateCreateResult:
    def test_valid_result_passes(self):
        result = {
            "topic_result": {
                "ideas": [
                    {"topic": "t1", "reason": "r1", "video_type": "干货", "keywords": [], "score": 80},
                    {"topic": "t2", "reason": "r2", "video_type": "干货", "keywords": [], "score": 70},
                    {"topic": "t3", "reason": "r3", "video_type": "干货", "keywords": [], "score": 60},
                ]
            },
            "copy_result": {
                "titles": ["标题一", "标题二", "标题三"],
                "script": [
                    {"section": "s1", "duration": "0-8s", "content": "c1"},
                    {"section": "s2", "duration": "8-20s", "content": "c2"},
                    {"section": "s3", "duration": "20-40s", "content": "c3"},
                    {"section": "s4", "duration": "40-60s", "content": "c4"},
                ],
                "tags": ["tag1", "tag2", "tag3", "tag4", "tag5"],
            },
        }
        checks = evaluate_create_result(result, {"no_question_titles": True})
        assert all(checks.values()), f"Failed checks: {checks}"

    def test_missing_titles_fails(self):
        result = {
            "topic_result": {"ideas": []},
            "copy_result": {"titles": [], "script": [], "tags": []},
        }
        checks = evaluate_create_result(result, {})
        assert checks.get("copy_titles_count") is False
        assert checks.get("topic_ideas_count") is False

    def test_question_title_fails(self):
        result = {
            "topic_result": {"ideas": [{"topic": "t1"}]},
            "copy_result": {
                "titles": ["这是标题？", "另一个标题", "第三个"],
                "script": [
                    {"section": "s1", "content": "c1"},
                    {"section": "s2", "content": "c2"},
                    {"section": "s3", "content": "c3"},
                    {"section": "s4", "content": "c4"},
                ],
                "tags": ["t1", "t2", "t3", "t4", "t5"],
            },
        }
        checks = evaluate_create_result(result, {"no_question_titles": True})
        assert checks.get("no_question_titles") is False


class TestEvaluateCopyResult:
    def test_valid_copy(self):
        result = {
            "titles": ["标题一", "标题二", "标题三"],
            "script": [
                {"section": "s1", "content": "c1"},
                {"section": "s2", "content": "c2"},
                {"section": "s3", "content": "c3"},
                {"section": "s4", "content": "c4"},
            ],
            "tags": ["tag1", "tag2", "tag3", "tag4", "tag5"],
        }
        checks = evaluate_copy_result(result, {})
        assert all(checks.values()), f"Failed checks: {checks}"

    def test_bad_title_pattern(self):
        result = {
            "titles": ["如何做美食", "第二个标题", "第三个"],
            "script": [
                {"section": "s1", "content": "c1"},
                {"section": "s2", "content": "c2"},
                {"section": "s3", "content": "c3"},
                {"section": "s4", "content": "c4"},
            ],
            "tags": ["t1", "t2", "t3", "t4", "t5"],
        }
        checks = evaluate_copy_result(result, {"no_question_titles": True})
        assert checks.get("no_question_titles") is False


class TestEvalRunner:
    def test_evaluate_case(self):
        runner = EvalRunner()
        case = EvalCase(
            id="test_001",
            module="copy",
            input={"topic": "test", "style": "干货"},
            expectations={"titles_count": 3, "no_question_titles": True, "script_min_sections": 4, "tags_count_min": 5},
        )
        result = {
            "titles": ["t1", "t2", "t3"],
            "script": [
                {"section": "s1", "content": "c1"},
                {"section": "s2", "content": "c2"},
                {"section": "s3", "content": "c3"},
                {"section": "s4", "content": "c4"},
            ],
            "tags": ["tag1", "tag2", "tag3", "tag4", "tag5"],
        }
        eval_result = runner.evaluate_case(case, result, latency_ms=100)
        assert eval_result.passed is True
        assert eval_result.case_id == "test_001"

    def test_run_suite(self):
        runner = EvalRunner()
        cases = [
            EvalCase(
                id="s1",
                module="copy",
                input={},
                expectations={"titles_count": 2, "no_question_titles": False, "script_min_sections": 2, "tags_count_min": 2},
            ),
        ]
        def mock_runner(input_data):
            return {
                "titles": ["t1", "t2"],
                "script": [
                    {"section": "s1", "content": "c1"},
                    {"section": "s2", "content": "c2"},
                ],
                "tags": ["tag1", "tag2"],
            }

        report = runner.run_suite(cases, mock_runner)
        assert report.total == 1
        assert report.passed == 1
        assert report.pass_rate == 1.0


class TestFormatReport:
    def test_format(self):
        report = EvalReport(
            total=2, passed=1, failed=1, pass_rate=0.5,
            results=[],
            summary={"by_module": {"copy": {"total": 2, "passed": 1, "pass_rate": 0.5}}, "avg_latency_ms": 100},
        )
        text = format_report(report)
        assert "50.0%" in text
        assert "copy" in text
