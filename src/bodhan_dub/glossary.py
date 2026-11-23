"""Terminology extraction. The LLM only touches the English side."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .clients import LLMClient

ACRONYM = re.compile(r"\b[A-Z][A-Z0-9&/-]{1,}\b")
NUMBER_UNIT = re.compile(r"\b\d+(?:\.\d+)?\s*(?:%|kg|km|cm|m|s|ms|°|radians?|degrees?| rupees?| ohms?)\b", re.I)
PROPER_NOUN = re.compile(r"\b(?:[A-Z][a-z]{2,}\s+){0,2}[A-Z][a-z]{2,}\b")


@dataclass
class Glossary:
    terms: list[str] = field(default_factory=list)
    hints: dict[str, str] = field(default_factory=dict)
    user_terms: list[str] = field(default_factory=list)

    def relevant_terms(self, text: str) -> list[str]:
        lower = text.lower()
        return [term for term in self.terms if term.lower() in lower]

    def english_side(self, text: str) -> str:
        terms = self.relevant_terms(text)
        if not terms:
            return text
        preserved = ", ".join(sorted((term for term in terms[:12]), key=str.lower))
        return f"{text}\n[Keep these English terms and numbers unchanged: {preserved}.]"


def deterministic_terms(transcript: str) -> list[str]:
    found: list[str] = []
    for pattern in (ACRONYM, NUMBER_UNIT, PROPER_NOUN):
        for match in pattern.findall(transcript):
            term = match.strip() if isinstance(match, str) else str(match[0])
            if term and term.lower() not in {t.lower() for t in found}:
                found.append(term)
    return found[:60]


def load_user_glossary(path: Path | None) -> dict[str, Any]:
    if not path or not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def build_glossary(
    transcript: str,
    user_path: Path | None,
    llm: LLMClient,
    logger: logging.Logger,
) -> Glossary:
    user = load_user_glossary(user_path)
    fallback = {"terms": deterministic_terms(transcript)}
    system = (
        "Extract the English names, acronyms, numbers, units and technical terms from a transcript "
        "that a translator must keep consistent. Return ONLY JSON: {\"terms\": [\"...\"]}. "
        "Output English terms only; do not translate anything."
    )
    result = llm.ask_json(system, transcript[:12000], fallback, stage="glossary")
    terms = result.get("terms") if isinstance(result, dict) else None
    if not isinstance(terms, list):
        terms = fallback["terms"]
    cleaned: list[str] = []
    for term in list(terms) + [str(t) for t in user.get("terms", [])]:
        text = str(term).strip()
        if text and text.lower() not in {t.lower() for t in cleaned}:
            cleaned.append(text)
    hints = {str(k): str(v) for k, v in (user.get("preserve") or user.get("hints") or {}).items()}
    user_terms = [str(term).strip() for term in user.get("terms", []) if str(term).strip()]
    glossary = Glossary(terms=cleaned[:80], hints=hints, user_terms=user_terms)
    logger.info("glossary built", extra={"stage": "glossary", "terms": len(glossary.terms), "llm": llm.enabled})
    return glossary
