from dataclasses import dataclass
from decimal import Decimal
from functools import cache
import json
from pathlib import Path
from uuid import UUID


@dataclass(frozen=True)
class CatalogStaple:
    food_id: UUID
    names: frozenset[str]
    nutrients: dict[str, Decimal | None]


@cache
def catalog_staples() -> dict[int, CatalogStaple]:
    entries = json.loads(Path(__file__).with_name("staples.json").read_text(encoding="utf-8"), parse_float=Decimal)
    return {
        entry["fdcId"]: CatalogStaple(
            food_id=UUID(f"3fbe7548-591e-40e2-88f4-{entry['fdcId']:012x}"),
            names=frozenset(entry["names"].values()),
            nutrients={key: Decimal(value) if value is not None else None for key, value in entry["nutrients"].items()},
        )
        for entry in entries
    }
