"""Evaluation framework for measuring agent output quality.

Loads golden test cases, runs them through the pipeline, and reports scores.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

# Bad title patterns (same as copywriting agent)
_BAD_TITLE_PATTERNS = ["为什么", "如何", "怎么", "哪种", "教你", "教程", "攻略", "更容易起量"]


@dataclass
class EvalCase:
    """A single evaluation test case."""
    id: str
    module: str
    input: Dict[str, Any]
    expectations: Dict[str, Any]


@dataclass
class EvalResult:
    """Result of evaluating a single case."""
    case_id: str
    module: str
    passed: bool
    checks: Dict[str, bool]
    latency_ms: float
    errors: List[str] = field(default_factory=list)


@dataclass
class EvalReport:
    """Aggregated evaluation report."""
    total: int
    passed: int
    failed: int
    pass_rate: float
    results: List[EvalResult]
    summary: Dict[str, Any] = field(default_factory=dict)


def load_golden_cases(path: str | Path) -> List[EvalCase]:
    """Load golden test cases from a JSON file."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    cases = []
    for item in data:
        cases.append(EvalCase(
            id=item["id"],
            module=item["module"],
            input=item["input"],
            expectations=item.get("expectations", {}),
        ))
    return cases


def _check_no_question_titles(titles: List[str]) -> bool:
    """Check that titles don't contain question marks or bad patterns."""
    for title in titles:
        if not isinstance(title, str):
            return False
        if "?" in title or "？" in title:
            return False
        for pattern in _BAD_TITLE_PATTERNS:
            if pattern in title:
                return False
    return True


def _check_script_quality(script: List[Dict[str, Any]], min_sections: int = 4) -> bool:
    """Check that script has enough sections with required fields."""
    if not isinstance(script, list):
        return False
    if len(script) < min_sections:
        return False
    for section in script:
        if not isinstance(section, dict):
            return False
        if not section.get("content"):
            return False
    return True


def _check_tags_quality(tags: List[str], min_count: int = 5, min_length: int = 2) -> bool:
    """Check that tags meet quality requirements."""
    if not isinstance(tags, list):
        return False
    valid = [t for t in tags if isinstance(t, str) and len(t.strip()) >= min_length]
    return len(valid) >= min_count


def evaluate_create_result(result: Dict[str, Any], expectations: Dict[str, Any]) -> Dict[str, bool]:
    """Evaluate a module-create result against expectations."""
    checks: Dict[str, bool] = {}

    # Topic result checks
    topic_result = result.get("topic_result") or {}
    ideas = topic_result.get("ideas") or []
    expected_ideas = expectations.get("topic_result_ideas_count", 3)
    checks["topic_ideas_count"] = len(ideas) >= expected_ideas

    # Copy result checks
    copy_result = result.get("copy_result") or {}
    titles = copy_result.get("titles") or []
    expected_titles = expectations.get("copy_result_titles_count", 3)
    checks["copy_titles_count"] = len(titles) >= expected_titles

    if expectations.get("no_question_titles", True):
        checks["no_question_titles"] = _check_no_question_titles(titles)

    script = copy_result.get("script") or []
    min_sections = expectations.get("copy_result_script_min_sections", 4)
    checks["script_quality"] = _check_script_quality(script, min_sections)

    tags = copy_result.get("tags") or []
    min_tags = expectations.get("tags_count_min", 5)
    checks["tags_quality"] = _check_tags_quality(tags, min_tags)

    return checks


def evaluate_analyze_result(result: Dict[str, Any], expectations: Dict[str, Any]) -> Dict[str, bool]:
    """Evaluate a module-analyze result against expectations."""
    checks: Dict[str, bool] = {}

    if expectations.get("has_diagnosis", True):
        opt = result.get("optimize_result") or {}
        checks["has_diagnosis"] = bool(opt.get("diagnosis"))

    if expectations.get("has_titles", True):
        opt = result.get("optimize_result") or {}
        titles = opt.get("optimized_titles") or []
        checks["has_titles"] = len(titles) >= 1

    return checks


def evaluate_copy_result(result: Dict[str, Any], expectations: Dict[str, Any]) -> Dict[str, bool]:
    """Evaluate a copy result against expectations."""
    checks: Dict[str, bool] = {}

    titles = result.get("titles") or []
    expected_titles = expectations.get("titles_count", 3)
    checks["titles_count"] = len(titles) >= expected_titles

    if expectations.get("no_question_titles", True):
        checks["no_question_titles"] = _check_no_question_titles(titles)

    script = result.get("script") or []
    min_sections = expectations.get("script_min_sections", 4)
    checks["script_quality"] = _check_script_quality(script, min_sections)

    tags = result.get("tags") or []
    min_tags = expectations.get("tags_count_min", 5)
    checks["tags_quality"] = _check_tags_quality(tags, min_tags)

    return checks


class EvalRunner:
    """Runs evaluation cases and produces reports."""

    def __init__(self) -> None:
        self._evaluators = {
            "module_create": evaluate_create_result,
            "module_analyze": evaluate_analyze_result,
            "copy": evaluate_copy_result,
        }

    def evaluate_case(self, case: EvalCase, result: Dict[str, Any], latency_ms: float = 0.0) -> EvalResult:
        """Evaluate a single case result."""
        evaluator = self._evaluators.get(case.module)
        if evaluator is None:
            return EvalResult(
                case_id=case.id,
                module=case.module,
                passed=False,
                checks={},
                latency_ms=latency_ms,
                errors=[f"unknown module: {case.module}"],
            )

        checks = evaluator(result, case.expectations)
        passed = all(checks.values()) if checks else False

        return EvalResult(
            case_id=case.id,
            module=case.module,
            passed=passed,
            checks=checks,
            latency_ms=latency_ms,
        )

    def run_suite(
        self,
        cases: List[EvalCase],
        runner_func: Any,
    ) -> EvalReport:
        """Run a suite of evaluation cases.

        Args:
            cases: List of evaluation cases.
            runner_func: Function that takes (case.input) -> (result_dict, latency_ms).
        """
        results = []
        for case in cases:
            try:
                t0 = time.time()
                result = runner_func(case.input)
                latency_ms = (time.time() - t0) * 1000
                eval_result = self.evaluate_case(case, result, latency_ms)
            except Exception as exc:
                eval_result = EvalResult(
                    case_id=case.id,
                    module=case.module,
                    passed=False,
                    checks={},
                    latency_ms=0,
                    errors=[str(exc)],
                )
            results.append(eval_result)

        passed = sum(1 for r in results if r.passed)
        total = len(results)

        return EvalReport(
            total=total,
            passed=passed,
            failed=total - passed,
            pass_rate=passed / max(total, 1),
            results=results,
            summary={
                "by_module": self._summarize_by_module(results),
                "avg_latency_ms": sum(r.latency_ms for r in results) / max(total, 1),
            },
        )

    def _summarize_by_module(self, results: List[EvalResult]) -> Dict[str, Dict[str, Any]]:
        modules: Dict[str, List[EvalResult]] = {}
        for r in results:
            modules.setdefault(r.module, []).append(r)
        summary = {}
        for mod, mod_results in modules.items():
            total = len(mod_results)
            passed = sum(1 for r in mod_results if r.passed)
            summary[mod] = {"total": total, "passed": passed, "pass_rate": passed / max(total, 1)}
        return summary


def format_report(report: EvalReport) -> str:
    """Format an evaluation report as a readable string."""
    lines = [
        f"=== Evaluation Report ===",
        f"Total: {report.total}  Passed: {report.passed}  Failed: {report.failed}  Pass Rate: {report.pass_rate:.1%}",
        f"Avg Latency: {report.summary.get('avg_latency_ms', 0):.0f}ms",
        "",
    ]
    for mod, stats in report.summary.get("by_module", {}).items():
        lines.append(f"  [{mod}] {stats['passed']}/{stats['total']} ({stats['pass_rate']:.1%})")
    lines.append("")
    for r in report.results:
        status = "PASS" if r.passed else "FAIL"
        lines.append(f"  [{status}] {r.case_id} ({r.module}) {r.latency_ms:.0f}ms")
        for check, ok in r.checks.items():
            lines.append(f"    {'  OK' if ok else 'FAIL'} {check}")
        for err in r.errors:
            lines.append(f"    ERR {err}")
    return "\n".join(lines)
