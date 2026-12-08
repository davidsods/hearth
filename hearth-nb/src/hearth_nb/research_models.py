"""Pydantic schemas for multi-step research (HEA-98)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ResearchPlanOutput(BaseModel):
    sub_questions: list[str] = Field(min_length=3, max_length=6)


class SourcedFact(BaseModel):
    claim: str = Field(min_length=1)
    source_url: str = Field(min_length=8)


class FactExtractionOutput(BaseModel):
    facts: list[SourcedFact] = Field(default_factory=list)


def research_plan_json_schema() -> dict:
    return ResearchPlanOutput.model_json_schema()


def fact_extraction_json_schema() -> dict:
    return FactExtractionOutput.model_json_schema()