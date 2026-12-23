# GitHub bootstrap (0.6)

Creates the public repo and applies its settings from `infra/github/` (settings as code, CLAUDE.md §5).
Every step changes something outside this machine, so each one needs the maintainer's approval. `apply.sh` makes
several `gh api` writes in one command, which the `gh api` ask rule cannot see, so `.claude/settings.json` asks before
any command that mentions `apply.sh`.

## Before the first push
1. Run the going-public checklist (`docs/PROJECT.md` §17): gitleaks over the tree and the full history,
   `git grep --cached` for private wording, `docs/private/` untracked.
2. Confirm `git config user.email` is the GitHub noreply address.

## Steps
1. Create the empty repo and add the remote:
   `gh repo create intake --public --source . --remote origin`
2. Apply settings before any code arrives, so push protection is on for the first push:
   `infra/github/apply.sh OWNER/intake`
   It sets merge options, secret scanning with push protection, Dependabot alerts and security updates, private
   vulnerability reporting, SHA-pinned actions only, read-only default workflow permissions, and approval before
   workflows run for any outside contributor. It skips the ruleset while `main` does not exist.
3. Push: `git push -u origin main`. Wait for the CI and CodeQL runs on `main` to go green.
4. Re-run `infra/github/apply.sh OWNER/intake` to create the `main` ruleset: PRs only (squash, no approvals needed
   for a sole maintainer), `all-checks` required, CodeQL high or higher alerts block, no force pushes or deletion,
   no bypass actors.

## Verify
- `gh api repos/OWNER/intake/rules/branches/main` lists `pull_request`, `required_status_checks` and `code_scanning`
  (read-only; `apply.sh` prints it). Do not test protection with a real push to `main`.
- A throwaway PR that breaks one backend test shows `all-checks` red and required, and cannot be merged. Close it
  without merging.
- Settings → Code security shows secret scanning and push protection enabled.

## Changing settings later
Edit the JSON in `infra/github/`, re-run `apply.sh`, and commit both in one PR. A setting changed by hand in the
web UI is drift: copy it back into the JSON, or revert it.
