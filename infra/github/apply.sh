#!/usr/bin/env bash
# Applies the repository settings in this folder with the GitHub CLI. Safe to re-run.
# Runbook: docs/runbooks/github-bootstrap.md. Usage: infra/github/apply.sh OWNER/REPO
set -euo pipefail
cd "$(dirname "$0")"
repo="${1:?usage: apply.sh OWNER/REPO}"

gh api -X PATCH "repos/$repo" --input repo.json > /dev/null
gh api -X PUT "repos/$repo/actions/permissions" --input actions-permissions.json
gh api -X PUT "repos/$repo/actions/permissions/workflow" --input workflow-permissions.json
gh api -X PUT "repos/$repo/actions/permissions/fork-pr-contributor-approval" --input fork-pr-approval.json
gh api -X PUT "repos/$repo/vulnerability-alerts"
gh api -X PUT "repos/$repo/automated-security-fixes"
gh api -X PUT "repos/$repo/private-vulnerability-reporting"
echo "Repository and Actions settings applied to $repo."

# The ruleset would block the first push of main, so it is applied only once main exists.
# Only a 404 means "not pushed yet"; any other error stops the script, so main is never left unprotected silently.
if ! probe=$(gh api "repos/$repo/branches/main" 2>&1 > /dev/null); then
  if grep -q "HTTP 404" <<< "$probe"; then
    echo "main does not exist yet: push it, wait for CI to go green, then re-run this script."
    exit 0
  fi
  echo "Could not check for main: $probe" >&2
  exit 1
fi
id=$(gh api "repos/$repo/rulesets" --jq '.[] | select(.name == "main") | .id')
if [ -z "$id" ]; then
  gh api -X POST "repos/$repo/rulesets" --input ruleset-main.json > /dev/null
else
  gh api -X PUT "repos/$repo/rulesets/$id" --input ruleset-main.json > /dev/null
fi
echo "Ruleset 'main' applied (all-checks and CodeQL required)."
gh api "repos/$repo/rules/branches/main" --jq '[.[].type] | join(", ")'
