"""The catalog of LLM models that providers have retired or scheduled to retire.

Loaded from ``retirements.yaml``, which is transcribed row by row from the
providers' official deprecation pages. Pure data: no network, no LLM.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml

from depfix.core.urgency import ForcedReason, Urgency

CATALOG_PATH = Path(__file__).with_name("retirements.yaml")


@dataclass(frozen=True)
class ModelRetirement:
    """One retired or retiring model ID, as the provider lists it."""

    model: str
    provider: str
    retires: date | None
    replacement: str | None
    note: str
    source_url: str

    def urgency(self, today: date) -> Urgency:
        """The same forced-migration verdict ``depfix scan`` uses for API sunsets."""
        if self.retires is None:
            return Urgency()
        return Urgency(ForcedReason.DEADLINE, self.retires, (self.retires - today).days)

    def status(self, today: date) -> str:
        if self.retires is None:
            return "deprecated"
        return "retired" if self.retires <= today else "retiring"


@dataclass(frozen=True)
class RetirementCatalog:
    entries: dict[str, ModelRetirement]
    verified: date | None = None

    def get(self, model: str) -> ModelRetirement | None:
        return self.entries.get(model)

    def final_replacement(self, model: str) -> str | None:
        """Follow replacements until one is not itself retiring.

        A replacement named years ago may be retired by now (``o1-preview`` ->
        ``o3`` -> ``gpt-6.1-sol``), and pointing code at it would only move the
        outage. Returns ``None`` when any step has no single named replacement.
        """
        seen = {model}
        current = model
        while (entry := self.entries.get(current)) is not None:
            if entry.replacement is None or entry.replacement in seen:
                return None
            current = entry.replacement
            seen.add(current)
        return current


def load_catalog(path: Path | None = None) -> RetirementCatalog:
    """Read a retirement catalog; raises ``ValueError`` on a malformed file."""
    data = yaml.safe_load((path or CATALOG_PATH).read_text(encoding="utf-8")) or {}
    entries: dict[str, ModelRetirement] = {}
    for provider, block in (data.get("providers") or {}).items():
        source_url = block.get("source_url", "")
        for row in block.get("models") or []:
            retires = row.get("retires")
            if retires is not None and not isinstance(retires, date):
                raise ValueError(f"{provider}: retires must be a YYYY-MM-DD date, got {retires!r}")
            for model in row["ids"]:
                if model in entries:
                    raise ValueError(f"{provider}: model {model!r} is listed twice")
                entries[model] = ModelRetirement(
                    model=model,
                    provider=provider,
                    retires=retires,
                    replacement=row.get("replacement"),
                    note=row.get("note", ""),
                    source_url=source_url,
                )
    verified = data.get("verified")
    return RetirementCatalog(entries, verified if isinstance(verified, date) else None)


@lru_cache(maxsize=1)
def default_catalog() -> RetirementCatalog:
    return load_catalog()
