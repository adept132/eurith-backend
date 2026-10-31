"""Reviewed catalog bindings; absent assets never inherit legacy donor photos."""
import json
from functools import lru_cache
from pathlib import Path, PurePosixPath
from scripts.validate_exercise_media import validate_media_release

REGISTRY = Path(__file__).resolve().parents[1] / "data/exercise_media_licenses.json"

@lru_cache(maxsize=1)
def _registry():
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


def resolve_technique_media(key, registry):
    binding = next((b for b in registry["bindings"] if b["exercise_key"] == key), None)
    if binding is None:
        return None
    empty = dict(image_urls=[], image_approx=False, image_difference_note=None,
                 media_revision=binding["media_revision"], media_attribution=None, image_difference_notes=None)
    if validate_media_release(registry["licenses"], [binding], []):
        return empty
    assets = {a["asset_id"]: a for a in registry["licenses"]}
    selected = [assets[i] for i in binding["asset_ids"]]
    paths = [a.get("media_path", "") for a in selected]
    if not all(p and not PurePosixPath(p).is_absolute() and ".." not in PurePosixPath(p).parts and ":" not in p and "\\" not in p for p in paths):
        return empty
    return dict(image_urls=paths, image_approx=bool(binding["approximate"]),
                image_difference_note=binding.get("difference_note"),
                image_difference_notes=binding.get("difference_notes"),
                media_revision=binding["media_revision"],
                media_attribution="\n".join(dict.fromkeys(a["attribution"] for a in selected)))


def technique_media(key):
    return resolve_technique_media(key, _registry())
