"""Backend-neutral search requests. No SDK, HTTP, database or filter grammar."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable


@dataclass(frozen=True)
class Match:
    field: str
    value: str | int | bool

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.field):
            raise ValueError("Invalid filter field")
        if type(self.value) not in (str, int, bool):
            raise ValueError("Filter values must be text, integers or booleans")


@dataclass(frozen=True)
class Junction:
    operator: str
    clauses: tuple[Match | Junction, ...]

    def __post_init__(self):
        if self.operator not in {"all", "any"} or not self.clauses:
            raise ValueError("A filter junction needs an operator and conditions")
        if not isinstance(self.clauses, tuple) or any(
            not isinstance(clause, (Match, Junction)) for clause in self.clauses
        ):
            raise ValueError("Filter junctions accept only typed conditions")


Filter = Match | Junction


def all_of(*clauses: Filter | None) -> Filter | None:
    present = tuple(clause for clause in clauses if clause is not None)
    if not present:
        return None
    return present[0] if len(present) == 1 else Junction("all", present)


def any_of(field: str, values: Iterable[str]) -> Filter:
    clauses = tuple(Match(field, value) for value in values)
    if not clauses:
        return Match("doc_id", "__none__")
    return clauses[0] if len(clauses) == 1 else Junction("any", clauses)


def domain_tags_filter(tags: Iterable[str]) -> Filter | None:
    from .domain_tags.base import normalize_tag_key

    keys = dict.fromkeys(
        key for tag in tags
        if (key := normalize_tag_key(tag if isinstance(tag, str) else str(tag)))
    )
    return all_of(*(Match("domain_tags", key) for key in keys))


@dataclass(frozen=True)
class SearchQuery:
    text: str = ""
    filters: Filter | None = None
    limit: int = 10
    offset: int = 0
    mode: str | None = None
    ef_search: int | None = None
    alpha: float = 0.6
    ranking_method: str = "rrf"
    rrf_k: int = 60
    attributes: tuple[str, ...] | None = None
    show_highlights: bool | None = None
