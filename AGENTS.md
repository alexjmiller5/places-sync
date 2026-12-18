# Places Sync

The code behind the `places-sync` agent skill (agent-config). The skill owns
the procedure and judgment; this repo owns the commands. Python 3.13 standard
library only, one script per command under `scripts/`, sibling imports.

- `package.nix` wraps every script behind `places-sync <command>`; a new
  script needs its name added to `cmds` there.
- Nothing personal in this repo: paths, ids, credentials come from env vars
  (`PLACES_SYNC_STATE`, `CDP_PORT`, `CDP_EVAL`, `PLAN_DIR`) or soma.
- Tests: `just test` (each `scripts/test_*.py` is standalone unittest).
- Ship: commit + push to main; nix-config pins this flake, bump its lock and
  switch to install.
