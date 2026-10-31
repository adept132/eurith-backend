"""Release checks, not a legal guarantee or proof that a declared worker is alive.

The release operator must reconcile process evidence with the actual owner at
release time. A queued task and an `active` flag are deliberately insufficient.
No application/database import: safe to run before ingestion or in CI.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, asdict
from datetime import datetime, timezone, timedelta
import json
import hashlib
import re
from pathlib import Path

LICENSES = {
    "CC-BY-SA-3.0": "https://creativecommons.org/licenses/by-sa/3.0/",
    "CC-BY-4.0": "https://creativecommons.org/licenses/by/4.0/",
    "CC-BY-SA-4.0": "https://creativecommons.org/licenses/by-sa/4.0/",
    "CC-BY-3.0": "https://creativecommons.org/licenses/by/3.0/",
    "CC-BY-2.0": "https://creativecommons.org/licenses/by/2.0/",
    "CC0-1.0": "https://creativecommons.org/publicdomain/zero/1.0/",
}

@dataclass(frozen=True)
class MediaPolicyIssue:
    code: str
    exercise_key: str
    detail: str


def _recent(value, now):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return timedelta(0) <= now - stamp <= timedelta(days=2)
    except (ValueError, TypeError, AttributeError):
        return False


def validate_media_release(licenses, bindings, searches, *, now=None):
    now = now or datetime.now(timezone.utc)
    issues = []
    assets = {a.get("asset_id"): a for a in licenses}
    cases = {s.get("exercise_key"): s for s in searches}
    def issue(code, key, detail):
        issues.append(MediaPolicyIssue(code, key, detail))
    if len(assets) != len(licenses):
        issue("duplicate_asset", "*", "Asset IDs must be unique")
    keys = [b.get("exercise_key") for b in bindings]
    if len(set(keys)) != len(keys):
        issue("duplicate_binding", "*", "Exercise bindings must be unique")
    for b in bindings:
        key = b.get("exercise_key", "")
        if not key or not isinstance(b.get("media_revision"), int) or b["media_revision"] < 1:
            issue("invalid_binding", key, "Exercise key and positive media revision required")
        if b.get("approximate") and not (b.get("difference_note") or "").strip():
            issue("missing_difference_note", key, "Describe actual equipment, support, count or phase difference")
        ids = b.get("asset_ids") or []
        if not ids:
            s = cases.get(key, {})
            process = s.get("process") or {}
            valid = (s.get("status") in ("searching", "candidate_under_review")
                and all(s.get(f) for f in ("owner", "next_action", "candidates"))
                and isinstance(s.get("rejection_reasons"), list)
                and _recent(s.get("last_checked_at"), now)
                and process.get("state") == "running"
                and process.get("owner") == s.get("owner")
                and all(process.get(f) for f in ("evidence_path", "last_action", "handoff_to"))
                and _recent(process.get("checked_at"), now))
            if not valid:
                issue("inactive_media_search", key, "No recent evidenced running search and accountable handoff")
        seen = set()
        def check_asset(asset_id):
            if asset_id in seen:
                issue("invalid_derivative", key, "Derivative cycle")
                return
            seen.add(asset_id)
            a = assets.get(asset_id)
            if not a:
                issue("unknown_asset", key, str(asset_id)); return
            if a.get("license_id") not in LICENSES or a.get("license_url") != LICENSES.get(a.get("license_id")):
                issue("unverified_license", key, str(asset_id))
            if "free-exercise-db" in str(a.get("source_url", "")).lower():
                issue("unverified_provenance", key, "Dataset repository license does not clear photographs")
            for f in ("source_url", "creator", "checked_at", "evidence_path", "attribution", "source_version", "frame"):
                if not a.get(f):
                    issue("missing_evidence", key, f"{asset_id}: {f}")
            if not re.fullmatch(r"[0-9a-f]{64}", str(a.get("asset_sha256", ""))):
                issue("missing_asset_hash", key, str(asset_id))
            if a.get("review_status") != "approved" or a.get("visual_review") != "approved":
                issue("unapproved_asset", key, str(asset_id))
            for use in ("commercial", "offline", "self_host", "derivatives"):
                if use not in (a.get("permitted_uses") or []):
                    issue("missing_permission", key, f"{asset_id}: {use}")
            for f in ("people", "brands", "rights_duration", "payment"):
                if not (a.get("restrictions") or {}).get(f):
                    issue("missing_restriction_review", key, f"{asset_id}: {f}")
            if a.get("license_id", "").startswith("CC-BY-SA") and not a.get("share_alike_notice"):
                issue("missing_share_alike_notice", key, str(asset_id))
            if a.get("derivative_of"):
                check_asset(a["derivative_of"])
            seen.remove(asset_id)
        for asset_id in ids:
            check_asset(asset_id)
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("--searches", required=True, type=Path)
    args = parser.parse_args()
    try:
        registry = json.loads(args.registry.read_text(encoding="utf-8"))
        searches = json.loads(args.searches.read_text(encoding="utf-8"))
        issues = validate_media_release(registry["licenses"], registry["bindings"], searches["searches"])
        # The registry cannot make an omitted catalog position silently pass.
        catalog = Path(__file__).resolve().parents[1] / "api/data/p111_exercises.json"
        required = {row["catalog_key"] for row in json.loads(catalog.read_text(encoding="utf-8"))}
        bound = {row["exercise_key"] for row in registry["bindings"]}
        issues += [MediaPolicyIssue("missing_binding", key, "Catalog position omitted") for key in sorted(required - bound)]
        # Declared evidence must exist; paths resolve relative to their manifest.
        for a in registry["licenses"]:
            if not (args.registry.parent / a.get("evidence_path", "__missing__")).is_file():
                issues.append(MediaPolicyIssue("missing_evidence_file", "*", str(a.get("asset_id"))))
        media_root = Path(__file__).resolve().parents[1] / "media"
        for a in registry["licenses"]:
            if a.get("review_status") != "approved":
                continue
            relative = a.get("media_path", "")
            target = (media_root / relative).resolve()
            if not relative or not target.is_relative_to(media_root.resolve()) or not target.is_file():
                issues.append(MediaPolicyIssue("missing_asset_file", "*", str(a.get("asset_id"))))
            elif hashlib.sha256(target.read_bytes()).hexdigest() != a.get("asset_sha256"):
                issues.append(MediaPolicyIssue("asset_hash_mismatch", "*", str(a.get("asset_id"))))
        for s in searches["searches"]:
            evidence = (s.get("process") or {}).get("evidence_path")
            if evidence and not (args.searches.parent / evidence).is_file():
                issues.append(MediaPolicyIssue("missing_process_evidence", s["exercise_key"], evidence))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)})); return 2
    print(json.dumps({"blocking_issues": len(issues), "issues": [asdict(i) for i in issues]}, ensure_ascii=False, indent=2))
    return 1 if issues else 0

if __name__ == "__main__":
    raise SystemExit(main())
