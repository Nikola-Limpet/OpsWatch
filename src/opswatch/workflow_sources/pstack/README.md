# pstack source subset

Upstream: https://github.com/cursor/plugins/tree/main/pstack

Revision and sync date: see `sources.json`.

Author: Lauren Tan. License: MIT; see `LICENSE` in this directory.

These files are an unmodified subset of the upstream plugin at the pinned
revision. `sources.json` records SHA-256 hashes and original paths. OpsWatch uses
the selected playbook and seven principle documents as saved, versioned guidance
for each agent job. The poteto-mode routing document is retained as reference.

To compare with upstream, run `python3 scripts/update-pstack.py --check` from the
repository root. Run it without `--check` to save the new text. Read the diff before
committing it, because these documents become part of agent prompts. Then revise the
step summaries in `src/opswatch/pstack.py` and set `summaries_reviewed` in
`sources.json` to the new revision. The tests fail while the two revisions differ.

OpsWatch's catalog summaries and UI steps are adaptations. This is not a Cursor
plugin host: it does not execute upstream commands, load the entire skill tree,
spawn the upstream model defaults, or edit shared skills. The configured local
Hermes/Codex engine remains responsible for a read-only response based on the
supplied evidence. The app exposes source links and saves the actual documents
used, so an owner can inspect the methodology behind a result.
