"""Pydantic schemas for validating LLM JSON output."""
from __future__ import annotations

from typing import Any, Dict, List

from pydantic import BaseModel, Field, field_validator


class ScriptSectionSchema(BaseModel):
    """A single section of a video script."""
    section: str = Field(..., min_length=1, max_length=100)
    duration: str = Field(default="", max_length=50)
    content: str = Field(..., min_length=1, max_length=2000)


class CopywritingResultSchema(BaseModel):
    """Validates LLM output for copywriting generation."""
    titles: List[str] = Field(..., min_length=1, max_length=5)
    script: List[ScriptSectionSchema] = Field(default_factory=list)
    description: str = Field(default="", max_length=2000)
    tags: List[str] = Field(default_factory=list)
    pinned_comment: str = Field(default="", max_length=1000)

    @field_validator("titles")
    @classmethod
    def validate_titles(cls, v: List[str]) -> List[str]:
        return [t for t in v if isinstance(t, str) and t.strip()]

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, v: List[str]) -> List[str]:
        return [t for t in v if isinstance(t, str) and len(t.strip()) >= 2]


class OptimizationSuggestionSchema(BaseModel):
    """Validates LLM output for video optimization."""
    diagnosis: str = Field(default="", max_length=2000)
    optimized_titles: List[str] = Field(default_factory=list, max_length=5)
    cover_suggestion: str = Field(default="", max_length=1000)
    content_suggestions: List[str] = Field(default_factory=list)

    @field_validator("optimized_titles")
    @classmethod
    def validate_titles(cls, v: List[str]) -> List[str]:
        return [t for t in v if isinstance(t, str) and t.strip()]


class TopicIdeaSchema(BaseModel):
    """Validates a single topic idea."""
    topic: str = Field(..., min_length=1, max_length=200)
    reason: str = Field(default="", max_length=500)
    video_type: str = Field(default="干货", max_length=50)
    keywords: List[str] = Field(default_factory=list)
    score: float = Field(default=0.0, ge=0.0, le=100.0)


class TopicResultSchema(BaseModel):
    """Validates LLM output for topic generation."""
    ideas: List[TopicIdeaSchema] = Field(default_factory=list)


class ModuleCreateResultSchema(BaseModel):
    """Validates the combined result of module-create (topic + copywriting)."""
    normalized_profile: str = Field(default="", max_length=500)
    seed_topic: str = Field(default="", max_length=200)
    partition: str = Field(default="knowledge", max_length=50)
    style: str = Field(default="干货", max_length=50)
    chosen_topic: str = Field(default="", max_length=200)
    topic_result: TopicResultSchema | None = None
    copy_result: CopywritingResultSchema | None = None


def validate_llm_output(data: dict[str, Any], schema_cls: type[BaseModel]) -> tuple[bool, str]:
    """Validate a dict against a Pydantic schema.

    Returns (is_valid, error_message).
    """
    try:
        schema_cls.model_validate(data)
        return True, ""
    except Exception as exc:
        return False, str(exc)
