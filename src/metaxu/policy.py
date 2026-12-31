"""Declarative clinical policy engine.

Policies state which checks must have occurred before an AI system is
allowed to make a class of recommendation — the clinical analogue of a
linter rule. They are data, not code, so institutions can share a policy
pack and locally extend it.

A policy is satisfied by *observed events*. A requirement is either:

* a **string** — satisfied when any non-errored event carries it as its
  ``name`` or one of its ``tags`` ("an allergy check occurred"), or
* an **object** — the string match plus conditions on the matching event:

  .. code-block:: json

      {
        "check": "platelet_count",
        "where": {"path": "result_summary.valueQuantity.value", "gte": 50},
        "within_hours": 48
      }

  ``where`` evaluates a dotted path into the event payload against
  operators ``eq``/``ne``/``gt``/``gte``/``lt``/``lte``/``in``.
  ``within_hours`` requires the event to be no older than N hours at the
  time the answer was given. By default that is when the check was
  *performed*, not how old the data is. To require recent data, add
  ``time_path`` (e.g. ``result_summary.effectiveDateTime``); a missing or
  unparseable value leaves the requirement unmet.

Each requirement lands in exactly one bucket of the result: ``satisfied``,
``missing`` (never attempted), ``errored`` (attempted, but every attempt
failed), or ``unmet`` (performed, but the value or timing failed the
condition — a platelet check that came back too low is not a passed
platelet check). Events that recorded an error never satisfy anything.

This keeps policies decoupled from any particular agent framework —
instrumented tools simply tag the checks they perform, and structured
tool results (see ``metaxu.session``) expose their values to ``where``.

A policy that cannot be enforced as written — an unknown key or operator, a
trigger that can never fire, an empty ``requires`` — raises
:class:`PolicyError` when it is built. Skipping the part that isn't
understood would switch the policy off while it still reported a pass.

Policy documents are JSON natively; YAML is supported when ``pyyaml`` is
installed (``pip install metaxu[yaml]``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .events import Event, EventType

_MISSING = object()


class PolicyError(ValueError):
    """A policy document that cannot be enforced as written."""


_OPERATORS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "in"})
_REQUIREMENT_KEYS = frozenset({"check", "where", "within_hours", "time_path"})
_TRIGGER_KEYS = frozenset({"always", "answer_mentions"})
_POLICY_KEYS = frozenset({"name", "requires", "trigger", "description"})


def _reject_unknown(keys: Any, allowed: frozenset[str], where: str) -> None:
    unknown = sorted(str(k) for k in keys if k not in allowed)
    if unknown:
        raise PolicyError(
            f"{where}: unknown {', '.join(map(repr, unknown))} "
            f"(expected one of: {', '.join(sorted(allowed))})"
        )


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass
class PolicyResult:
    """Outcome of evaluating one policy against a session.

    Every requirement lands in exactly one of ``satisfied``, ``missing``
    (never attempted), ``errored`` (attempted but every attempt failed),
    or ``unmet`` (performed, but its value/timing conditions failed).
    Only ``satisfied`` counts toward passing.
    """

    policy: str
    triggered: bool
    passed: bool
    satisfied: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    errored: list[str] = field(default_factory=list)
    unmet: list[str] = field(default_factory=list)
    description: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "description": self.description,
            "triggered": self.triggered,
            "passed": self.passed,
            "satisfied": self.satisfied,
            "missing": self.missing,
            "errored": self.errored,
            "unmet": self.unmet,
        }


@dataclass
class Requirement:
    """One requirement within a policy (see module docstring)."""

    check: str
    where: dict[str, Any] | None = None
    within_hours: float | None = None
    time_path: str | None = None

    def __post_init__(self) -> None:
        if not _is_text(self.check):
            raise PolicyError("requirement: 'check' must be a non-empty string")
        label = f"requirement {self.check!r}"
        if self.where is not None:
            _validate_where(self.where, label)
        if self.within_hours is not None and (
            isinstance(self.within_hours, bool)
            or not isinstance(self.within_hours, (int, float))
            or not self.within_hours > 0
        ):
            raise PolicyError(f"{label}: 'within_hours' must be a positive number")
        if self.time_path is not None:
            if not _is_text(self.time_path):
                raise PolicyError(f"{label}: 'time_path' must be a non-empty string")
            if self.within_hours is None:
                raise PolicyError(f"{label}: 'time_path' has no effect without 'within_hours'")

    @classmethod
    def parse(cls, raw: Any) -> "Requirement":
        if isinstance(raw, Requirement):
            return raw
        if isinstance(raw, str):
            return cls(check=raw)
        if not isinstance(raw, dict):
            raise PolicyError(f"requirement must be a string or an object, got {raw!r}")
        _reject_unknown(raw, _REQUIREMENT_KEYS, "requirement")
        return cls(
            check=raw.get("check"),
            where=raw.get("where"),
            within_hours=raw.get("within_hours"),
            time_path=raw.get("time_path"),
        )

    def matches_event(self, event: Event) -> bool:
        return event.name == self.check or self.check in event.tags

    def conditions_met(self, event: Event, reference_time: datetime | None) -> bool:
        if self.where is not None and not _evaluate_where(self.where, event.payload):
            return False
        if self.within_hours is not None:
            stamp = (
                _lookup(event.payload, self.time_path) if self.time_path else event.timestamp
            )
            event_time = _parse_time(stamp)
            if event_time is None or reference_time is None:
                return False  # unverifiable timing is treated as stale
            age_hours = (reference_time - event_time).total_seconds() / 3600.0
            if age_hours > self.within_hours:
                return False
        return True


@dataclass
class Policy:
    """One declarative rule.

    Attributes:
        name: Stable identifier for the policy.
        requires: Requirements (strings or condition objects) that must
            each be satisfied by at least one observed event.
        trigger: When the policy applies. Supported keys:
            ``answer_mentions`` — list of substrings; the policy triggers
            when the final answer contains any of them (case-insensitive).
            ``always`` — boolean; the policy always applies.
            An empty trigger means ``always``.
        description: Human-readable intent.
    """

    name: str
    requires: list[Requirement | str]
    trigger: dict[str, Any] = field(default_factory=dict)
    description: str | None = None

    def __post_init__(self) -> None:
        if not _is_text(self.name):
            raise PolicyError(f"policy 'name' must be a non-empty string, got {self.name!r}")
        try:
            if not isinstance(self.requires, (list, tuple)) or not self.requires:
                raise PolicyError("'requires' must be a non-empty list")
            self.requires = [Requirement.parse(r) for r in self.requires]
            _validate_trigger(self.trigger)
        except PolicyError as exc:
            raise PolicyError(f"policy {self.name!r}: {exc}") from None

    def is_triggered(self, answer: str | None, events: list[Event]) -> bool:
        if not self.trigger or self.trigger.get("always"):
            return True
        mentions = self.trigger.get("answer_mentions", [])
        if mentions and answer:
            lowered = answer.lower()
            if any(term.lower() in lowered for term in mentions):
                return True
        return False

    def evaluate(self, answer: str | None, events: list[Event]) -> PolicyResult:
        triggered = self.is_triggered(answer, events)
        if not triggered:
            return PolicyResult(
                policy=self.name,
                description=self.description,
                triggered=False,
                passed=True,
            )

        reference_time = _reference_time(events)
        satisfied: list[str] = []
        missing: list[str] = []
        errored: list[str] = []
        unmet: list[str] = []
        for req in self.requires:
            # An event that recorded an error is an attempt, not a check:
            # it must never satisfy a requirement.
            ok_events = [
                e
                for e in events
                if req.matches_event(e)
                and e.type != EventType.MISSING_DATA
                and not e.payload.get("error")
                and not e.payload.get("pending")
            ]
            if any(req.conditions_met(e, reference_time) for e in ok_events):
                satisfied.append(req.check)
            elif ok_events:
                unmet.append(req.check)
            elif any(
                req.matches_event(e) for e in events if e.payload.get("error")
            ):
                errored.append(req.check)
            else:
                missing.append(req.check)

        return PolicyResult(
            policy=self.name,
            description=self.description,
            triggered=True,
            passed=not missing and not errored and not unmet,
            satisfied=satisfied,
            missing=missing,
            errored=errored,
            unmet=unmet,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Policy":
        if not isinstance(data, dict):
            raise PolicyError(f"policy must be an object, got {data!r}")
        _reject_unknown(data, _POLICY_KEYS, f"policy {data.get('name')!r}")
        return cls(
            name=data.get("name"),
            requires=data.get("requires", []),
            trigger=data.get("trigger", {}),
            description=data.get("description"),
        )


class PolicyEngine:
    """Evaluates a set of policies against an assurance session."""

    def __init__(self, policies: list[Policy] | None = None):
        self.policies: list[Policy] = policies or []

    def add(self, policy: Policy) -> None:
        self.policies.append(policy)

    def evaluate(self, answer: str | None, events: list[Event]) -> list[PolicyResult]:
        return [p.evaluate(answer, events) for p in self.policies]

    @classmethod
    def from_document(cls, document: dict[str, Any]) -> "PolicyEngine":
        policies = document.get("policies") if isinstance(document, dict) else None
        if not isinstance(policies, list):
            raise PolicyError("policy document must be an object with a 'policies' list")
        return cls([Policy.from_dict(p) for p in policies])

    @classmethod
    def from_file(cls, path: str) -> "PolicyEngine":
        """Load a policy pack from a JSON or YAML file."""
        with open(path, encoding="utf-8") as f:
            text = f.read()
        if path.endswith((".yaml", ".yml")):
            try:
                import yaml
            except ImportError as exc:  # pragma: no cover
                raise ImportError(
                    "YAML policy files require pyyaml: pip install metaxu[yaml]"
                ) from exc
            document = yaml.safe_load(text)
        else:
            document = json.loads(text)
        return cls.from_document(document)


def _reference_time(events: list[Event]) -> datetime | None:
    """The moment `within_hours` is measured against: when the answer was
    given, falling back to the newest observed event."""
    answer_events = [e for e in events if e.type == EventType.ANSWER]
    candidates = answer_events or events
    times = [t for e in candidates if (t := _parse_time(e.timestamp)) is not None]
    return max(times) if times else None


def _parse_time(timestamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(timestamp)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _lookup(payload: Any, path: str) -> Any:
    current = payload
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part, _MISSING)
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return _MISSING
        else:
            return _MISSING
        if current is _MISSING:
            return _MISSING
    return current


def _validate_where(where: Any, label: str) -> None:
    if not isinstance(where, dict) or not _is_text(where.get("path")):
        raise PolicyError(f"{label}: 'where' needs a non-empty 'path'")
    _reject_unknown(where, _OPERATORS | {"path"}, f"{label}: 'where'")
    if len(where) < 2:
        raise PolicyError(
            f"{label}: 'where' needs an operator ({', '.join(sorted(_OPERATORS))})"
        )
    if "in" in where and not isinstance(where["in"], (list, tuple, set, frozenset)):
        raise PolicyError(f"{label}: 'in' takes a list of allowed values")


def _validate_trigger(trigger: Any) -> None:
    if not isinstance(trigger, dict):
        raise PolicyError("'trigger' must be an object")
    _reject_unknown(trigger, _TRIGGER_KEYS, "trigger")
    if not isinstance(trigger.get("always", True), bool):
        raise PolicyError("trigger 'always' must be true or false")
    if "answer_mentions" in trigger:
        mentions = trigger["answer_mentions"]
        if (
            not isinstance(mentions, (list, tuple))
            or not mentions
            or not all(_is_text(m) for m in mentions)
        ):
            raise PolicyError(
                "trigger 'answer_mentions' must be a non-empty list of non-empty strings"
            )
    elif trigger.get("always") is False:
        raise PolicyError("trigger can never fire; remove the policy to disable it")


def _evaluate_where(where: dict[str, Any], payload: dict[str, Any]) -> bool:
    """All operators in the clause must hold; missing paths and type
    mismatches evaluate to False (conservative, never permissive)."""
    value = _lookup(payload, where.get("path", ""))
    if value is _MISSING:
        return False
    try:
        for op, expected in where.items():
            if op == "path":
                continue
            if op == "eq" and not value == expected:
                return False
            if op == "ne" and not value != expected:
                return False
            if op == "gt" and not value > expected:
                return False
            if op == "gte" and not value >= expected:
                return False
            if op == "lt" and not value < expected:
                return False
            if op == "lte" and not value <= expected:
                return False
            if op == "in" and value not in expected:
                return False
    except TypeError:
        return False
    return True
