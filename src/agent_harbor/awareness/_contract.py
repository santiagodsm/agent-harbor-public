"""Shared pieces of the awareness contracts (task 0077): the "not available yet" answer every
stub gives until its owning package fills it.

Task 0099 (N0 foundation of the 2026-10-29 night) adds `Result` / `unavailable()` (what a contract
function returns while its package has not shipped) and `stub_preview()` (what a stub preview
kind writes to its preview file). Standard library only."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import NoReturn

NOT_AVAILABLE = "not available yet"


class NotAvailable(NotImplementedError):
    """A contract whose owning package has not shipped yet. str(e) is the user-facing line."""

    def __init__(self, what: str):
        super().__init__(f"{what} is {NOT_AVAILABLE}")
        self.what = what


def not_available(what: str) -> NoReturn:
    raise NotAvailable(what)


@dataclass(frozen=True)
class Result:
    """The answer of a contract function (task 0099). `available` False = the package that owns
    it has not filled it yet; `text` is then "<what> is not available yet"."""

    ok: bool
    text: str
    data: dict = field(default_factory=dict)
    available: bool = True


def unavailable(what: str) -> Result:
    return Result(False, f"{what} is {NOT_AVAILABLE}", {}, False)


def stub_preview(kind: str, eng: dict | None = None) -> dict:
    """preview_run's answer for a registered stub kind: nothing run, no model, no cost."""
    who = ""
    if isinstance(eng, dict) and eng.get("person"):
        who = f" (person {eng.get('person')}, scope {eng.get('scope')})"
    return {"text": f"{kind} preview is {NOT_AVAILABLE}: stub, nothing was run{who}", "model_run": False}
