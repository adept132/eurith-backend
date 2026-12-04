#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

base="${1:?Missing deployed backend SHA}"
candidate="${2:?Missing candidate backend SHA}"
run="${EURITH_ANDROID_QA_RUN_ID:?Missing reviewed Android QA workflow run ID}"
repo="adept132/eurith-mobile"
[[ "$base" =~ ^[a-f0-9]{40}$ && "$candidate" =~ ^[a-f0-9]{40}$ && "$run" =~ ^[1-9][0-9]{0,19}$ ]]

mobile_sha="$(gh api "repos/$repo/actions/runs/$run" | jq -er '
  select(.path == ".github/workflows/mobile-release-qa.yml" and
    .event == "workflow_dispatch" and .status == "completed" and
    .conclusion == "success" and .head_branch == "main")
  | .head_sha | select(test("^[a-f0-9]{40}$"))
')"
evidence="$(mktemp -d)"
trap 'rm -f -- "$evidence/proof.zip"; rmdir -- "$evidence" 2>/dev/null || true' EXIT
artifact_id="$(gh api "repos/$repo/actions/runs/$run/artifacts" | jq -er --arg name "android-qa-approval-$mobile_sha" '
  [.artifacts[] | select(.name == $name and .expired == false)]
  | select(length == 1) | .[0].id | select(type == "number")
')"
gh api "repos/$repo/actions/artifacts/$artifact_id/zip" > "$evidence/proof.zip"
python3 - "$evidence" "$mobile_sha" "$base" "$candidate" <<'PY'
import json
import sys
import zipfile
from pathlib import Path

root, mobile, base, candidate = sys.argv[1:]

with zipfile.ZipFile(Path(root) / "proof.zip") as proof:
    documents = []
    for name in ("report.json", "scope-input.json", "scope.json"):
        entry = proof.getinfo(name)
        if proof.namelist().count(name) != 1 or entry.file_size > 8 * 1024 * 1024:
            sys.exit("Invalid Android QA evidence document")
        documents.append(json.loads(proof.read(entry)))
report, inputs, scope = documents

if not (
    report.get("schemaVersion") == 1
    and report.get("platform") == "android"
    and report.get("mobileCommit") == mobile == inputs.get("mobileCommit")
    and report.get("backendCommit") == candidate == inputs.get("backendCommit")
    and inputs.get("backendBase") == base
    and scope.get("scope")
    and report.get("scopeDigest") == scope.get("digest")
):
    sys.exit("Android QA evidence must match the currently deployed backend and candidate")
PY
