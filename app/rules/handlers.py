"""Claim-type handlers (M7 extensibility point).

A new claim type can be introduced by adding an entry under `claim_types.handlers`
in the policy YAML (using ConfigurableHandler flags), or by registering a custom
Python handler class with `register_handler`. The adjudication engine never needs
to change for a new claim type.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable

from ..schemas import LineItem


class ClaimTypeHandler:
    def __init__(self, name: str, config: dict[str, Any] | None = None):
        self.name = name
        self.config = config or {}

    @property
    def room_rent_limit_applies(self) -> bool:
        return bool(self.config.get("room_rent_limit_applies", True))

    @property
    def room_rent_proportionate_applies(self) -> bool:
        return bool(self.config.get("room_rent_proportionate_applies", True))

    @property
    def copay_applies(self) -> bool:
        return bool(self.config.get("copay_applies", True))

    @property
    def waiting_periods_apply(self) -> bool:
        return bool(self.config.get("waiting_periods_apply", True))

    @property
    def copay_ignore_age(self) -> bool:
        return bool(self.config.get("copay_ignore_age", False))

    @property
    def room_rent_clause(self) -> str:
        return str(self.config.get("room_rent_clause", "4.1"))

    @property
    def copay_clause(self) -> str:
        return str(self.config.get("copay_clause", "6.1"))

    def copay_rate(self, copay_config: dict[str, Any]) -> Decimal:
        by_type = copay_config.get("by_claim_type") or {}
        if self.name in by_type:
            return Decimal(str(by_type[self.name]))
        if "default" in by_type and not self.name:
            return Decimal(str(by_type["default"]))
        return Decimal(str(copay_config.get("rate", 0)))

    def allowed_categories(self) -> set[str] | None:
        cats = self.config.get("allowed_categories")
        return set(cats) if cats else None

    def preprocess_items(self, items: list[LineItem]) -> list[LineItem]:
        return items

    def extra_missing_information(self) -> list[str]:
        return list(self.config.get("required_fields", []))


class StandardHandler(ClaimTypeHandler):
    pass


class DayCareHandler(ClaimTypeHandler):
    """Example configurable non-inpatient handler: no room rent deduction by default."""

    def __init__(self, name: str = "daycare", config: dict[str, Any] | None = None):
        cfg = {"room_rent_limit_applies": False, "room_rent_proportionate_applies": False}
        cfg.update(config or {})
        super().__init__(name, cfg)


HandlerFactory = Callable[[str, dict[str, Any]], ClaimTypeHandler]

_HANDLER_CLASSES: dict[str, type[ClaimTypeHandler]] = {
    "standard": StandardHandler,
    "daycare": DayCareHandler,
}


def register_handler(name: str, handler_cls: type[ClaimTypeHandler]) -> None:
    _HANDLER_CLASSES[name.lower()] = handler_cls


def get_handler(claim_type: str | None, policy_data: dict[str, Any]) -> ClaimTypeHandler:
    claim_types = (policy_data.get("claim_types") or {})
    handlers_cfg = claim_types.get("handlers") or {}
    default_name = claim_types.get("default", "standard")
    name = (claim_type or default_name or "standard").lower()
    cfg = handlers_cfg.get(name)
    if cfg is None:
        # Unknown claim type requested: fall back to configured default, never crash.
        name = default_name
        cfg = handlers_cfg.get(name, {})
    cfg = dict(cfg or {})
    cls_name = str(cfg.get("handler", name)).lower()
    handler_cls = _HANDLER_CLASSES.get(cls_name, ClaimTypeHandler)
    return handler_cls(name, cfg)


__all__ = [
    "ClaimTypeHandler",
    "StandardHandler",
    "DayCareHandler",
    "get_handler",
    "register_handler",
]
