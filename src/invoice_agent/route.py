"""Decide whether an invoice can be auto-approved."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from .match import MatchResult

Route = Literal["auto_approved", "needs_review"]


@dataclass(frozen=True)
class RouteDecision:
    route: Route
    reasons: tuple[str, ...] = ()


def route_invoice(
    extraction_succeeded: bool, failures: Sequence[str], match: MatchResult | None
) -> RouteDecision:
    """Combine prior failures and PO results into one routing decision."""
    reasons = tuple(failures)
    if match is not None:
        reasons += match.reasons
        if extraction_succeeded and match.matched and not reasons:
            return RouteDecision("auto_approved")

    if not reasons:
        reasons = ("po_match_failed" if extraction_succeeded else "extraction_failed",)
    return RouteDecision("needs_review", reasons)
