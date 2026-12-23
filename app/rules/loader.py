"""Versioned, effective-dated policy rule configuration loader (M7)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from ..config import get_settings

log = logging.getLogger(__name__)


@dataclass
class PolicyRuleSet:
    policy_code: str
    plan_name: str
    version: str
    effective_from: date
    effective_to: date | None
    data: dict[str, Any] = field(default_factory=dict)
    source_file: str = ""

    def is_effective(self, on: date) -> bool:
        return self.effective_from <= on and (self.effective_to is None or on <= self.effective_to)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.data)


def _parse_date(value: Any) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


@lru_cache(maxsize=8)
def _load_rules(rules_dir: str) -> tuple[PolicyRuleSet, ...]:
    sets: list[PolicyRuleSet] = []
    for path in sorted(Path(rules_dir).glob("*.y*ml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict) or "policy_code" not in data:
                log.warning("Skipping invalid policy rules file %s", path.name)
                continue
            sets.append(
                PolicyRuleSet(
                    policy_code=str(data["policy_code"]).lower(),
                    plan_name=str(data.get("plan_name", data["policy_code"])),
                    version=str(data.get("version", "1.0")),
                    effective_from=_parse_date(data.get("effective_from")) or date(2000, 1, 1),
                    effective_to=_parse_date(data.get("effective_to")),
                    data=data,
                    source_file=path.name,
                )
            )
        except Exception as exc:
            log.error("Failed to load policy rules %s: %s", path.name, exc)
    return tuple(sets)


def clear_rules_cache() -> None:
    _load_rules.cache_clear()


def list_rule_sets(effective_on: date | None = None) -> list[PolicyRuleSet]:
    settings = get_settings()
    sets = list(_load_rules(str(settings.rules_dir.resolve())))
    if effective_on is not None:
        sets = [s for s in sets if s.is_effective(effective_on)]
    return sets


def resolve_plan(plan: str | None, policy_number: str | None = None, effective_on: date | None = None) -> PolicyRuleSet | None:
    """Resolve a plan name/code from core or policy number to the applicable rule version."""
    effective_on = effective_on or date.today()
    candidates = list_rule_sets(effective_on) or list_rule_sets()
    norm = (plan or "").strip().lower()
    if not norm:
        return None

    def score(rule_set: PolicyRuleSet) -> int:
        aliases = [str(a).lower() for a in rule_set.data.get("aliases", [])] + [rule_set.policy_code, rule_set.plan_name.lower()]
        if norm == rule_set.policy_code or norm == rule_set.plan_name.lower() or norm in aliases:
            return 3
        for alias in aliases:
            if alias and (alias in norm or norm in alias):
                return 2
        tokens = set(norm.replace("-", " ").replace("_", " ").split())
        if rule_set.policy_code in tokens or any(alias in tokens for alias in aliases):
            return 1
        return 0

    scored = [(score(s), s) for s in candidates]
    best_score = max((s for s, _ in scored), default=0)
    if best_score > 0:
        matches = [s for sc, s in scored if sc == best_score]
        # pick latest effective_from among matches
        return sorted(matches, key=lambda s: s.effective_from, reverse=True)[0]

    # Fallback: infer plan from tokens in policy number only when unambiguous
    if policy_number:
        pn = policy_number.lower()
        pn_tokens = set(pn.replace("-", " ").replace("_", " ").split())
        matches = []
        for s in candidates:
            aliases = [str(a).lower() for a in s.data.get("aliases", [])] + [s.policy_code]
            if any(alias in pn_tokens for alias in aliases) or any(len(alias) > 3 and alias in pn for alias in aliases):
                matches.append(s)
        if len({m.policy_code for m in matches}) == 1 and matches:
            return sorted(matches, key=lambda s: s.effective_from, reverse=True)[0]
    return None


def get_policy_rule(policy_code: str, effective_on: date | None = None) -> PolicyRuleSet | None:
    for s in list_rule_sets(effective_on) or list_rule_sets():
        if s.policy_code == policy_code.lower():
            return s
    return None
