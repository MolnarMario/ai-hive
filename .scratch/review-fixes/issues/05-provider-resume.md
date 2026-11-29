# Provider resume and pinning

Status: ready-for-agent

Findings: #10 (P2), #9 (P2) and #16 (P3). Spec: `../spec.md`.

This ticket owns `TerminalAgent._recover_missing_resume_target`,
`WorkspaceManager.sync_live_sessions`, the Gemini helpers in
`app/session_sync.py`, the Grok branch of `effective_args` in
`app/process_worker.py`, the Claude resolver in `app/providers.py`,
`cli_install.migrate`, and README's resume paragraph.

Don't edit `main.py`; ticket 01 owns it. Ticket 02 edits
`load_session_dict` in the same file as your `sync_live_sessions`.

## A. #10: two Grok cards in one folder resume the same conversation (P2)

### What happens now

- Grok is in `RESUME_PROVIDERS` (`app/providers.py:63`).
- Every restored Grok card gets `spec.resume = True` (`main.py:293-310`).
- The Grok branch of `effective_args` then adds `--continue`, which opens
  the folder's most recent conversation (`app/process_worker.py:207-213`).
  Grok has no per-card pin.
- So two Grok cards in one folder both reopen the same conversation, and
  the active workspace starts them together.
- The same shape (two agents resuming one conversation) once truncated a
  Claude transcript. That is why CLAUDE.md requires `--resume <id>` for
  Claude.
- README.md:56-58 promises "Each card is pinned to its own conversation
  ... Two agents in one folder never swap or overwrite each other's
  chats", which is not true for Grok.

### Fix (agreed)

- Guard the folder-wide resume at the moment of starting. That covers
  both the launch autostart and a later wake, because resume is one-shot
  and is consumed at the first start.
  - `_recover_missing_resume_target` (`app/terminal_agent.py:1018`, called
    at `:993` for resumed starts) already handles Claude and Gemini there.
    Add a Grok branch.
  - If another Grok agent with the same normalized cwd is running, or has
    already resumed during this launch, start this one fresh: set
    `spec.resume = False` and show a notice like "[another Grok card in
    this folder already resumed the folder's latest conversation; starting
    fresh]".
- The agent needs a way to ask about its folder-mates. `_sibling_sessions`
  is wired in `WorkspaceManager` (`app/workspace_manager.py:593`, backed by
  `sibling_session_ids` at `:820`). Add a similar hook for "Grok
  folder-mates already started or resumed".
- Make the collision visible: a card or audit notice when several Grok
  cards share a folder.
- Fix the README paragraph so it says Grok resumes the folder's latest
  conversation, one card per folder. Don't touch the README check count.
- Out of scope (product decision): exact per-card Grok resume. If you find
  that the installed grok CLI has a session-id flag, record it under
  `## Comments` with the CLI version.

## B. #9: Gemini cards get repinned by outside activity or other folders (P2)

### What happens now

- The Gemini half of `sync_live_sessions`
  (`app/workspace_manager.py:928-944`) takes every Gemini agent, running or
  stopped, even though the docstring says "each running ... agent". It
  also runs in the final sync before saving on close
  (`app/widgets/main_window.py:9892`; the periodic call is at `:9846`). So a Gemini terminal
  outside AI Hive can change what a stopped card resumes.
- `list_gemini_transcripts` (`app/session_sync.py:159-210`) attributes any
  conversation WITHOUT metadata to every folder (`else: match = True`,
  `:204-205`).
- Two lookups use that scanner:
  - `get_gemini_live_session` (`:230-262`), the live sync;
  - `best_gemini_recovery_id` (`:220-227`), the missing-pin recovery in
    `_recover_missing_resume_target` (`app/terminal_agent.py:1036-1046`).
- So a card can be pinned to a conversation from another folder. An empty
  pin can also fall through to `--continue` (`process_worker.py:201-203`).
- Codex already requires matching cwd metadata before it adopts a thread
  (`latest_codex_state` in `app/transcripts.py`, the cwd comparison
  around `:1746`).

### Fix (agreed)

- Live sync covers running Gemini cards only. A stopped card's explicit
  pin is never replaced.
- Require positive folder attribution, both in live sync and in the
  missing-pin recovery. Positive means either a `WorkspaceURIs` entry
  matching the folder, or the folder's own entry in
  `last_conversations.json`. A conversation without metadata is not a
  candidate.
  - If Gemini writes metadata late for a brand-new conversation, live sync
    just pins it on a later tick. That costs a delay, not a wrong pin.
  - Either a `strict` flag on the scanner or a separate helper is fine.
- Keep the current pin whenever the candidate is ambiguous.
- Empty pin with no attributed candidate:
  - if this is the only Gemini card in the folder, `--continue` is
    acceptable (the CLI scopes it to the folder);
  - if a sibling Gemini card shares the folder, start fresh instead.
    That's the same idea as the Claude rule in
    `_recover_missing_resume_target` ("no conversation of its own ...
    starting fresh").
- Existing fixtures in `test_gemini_session_pinning`
  (`tests/smoke/sessions.py:3199`) may rely on conversations without
  metadata. Give them metadata rather than weakening the rule.

## C. #16: a refused Claude migration still launches the older native binary (P3)

### What happens now

- `cli_install.migrate` (`app/cli_install.py:719-760`) installs the native
  build and then checks the file. If the native version is older than the
  outgoing install, it returns failure with "not adopted"
  (`:750-755`). A failed `--version` read (`:745-749`) also returns
  failure.
- In both cases the native `claude.exe` stays at
  `%USERPROFILE%\.local\bin\claude.exe`.
- `resolve_claude` (`app/providers.py:241-279`) picks the native file
  first whenever it exists (`:266-270`). New cards use it, and so do
  restored cards, because `AgentSpec.from_dict` re-runs `build_spec`
  (`app/process_worker.py:250-256`). The UI says the build wasn't
  adopted while new launches use it.

### Fix (agreed)

- Keep the existing install selected until a native candidate passes
  verification.
- Suggested approach: when `migrate` refuses, record the rejected native
  file's fingerprint (path, size, mtime, version) where `resolve_claude`
  can read it, and have `resolve_claude` skip a native file that matches
  it. Clear the record when a later migration verifies.
- Prefer that over moving or renaming the native file, which the native
  installer and updater own.
- `app/providers.py` must stay Qt-free (CLAUDE.md).

## Tests

- `tests/smoke/sessions.py`. Stub workers; never start a real AI CLI, and
  the suite blocks it anyway (CLAUDE.md).
  - Two restored Grok cards in one folder: exactly one gets `--continue`
    in its args, the other starts fresh with the notice. A single Grok
    card in a folder still resumes.
  - Gemini: a stopped card's pin survives a sync while a newer
    conversation for its folder appears.
  - Gemini: a conversation without metadata is never adopted by live sync
    or by missing-pin recovery.
  - Gemini: an attributed conversation is still adopted for a running
    card.
- `tests/smoke/updates.py` (`test_cli_native_migration`): after a refused
  migration (older native) and after a failed `--version`,
  `resolve_claude()` still returns the previous install. After a later
  verified migration, it returns the native one.
- Keep every fixture under the sandbox profile. `~/.gemini` and
  `~/.local/bin` resolve inside it (`tests/smoke/harness.py`).

## Done when

- No two AI Hive cards resume the same Grok conversation, and the README
  tells the truth about Grok.
- Live sync never repins a stopped Gemini card and never adopts a
  conversation it can't attribute to the card's folder.
- After a refused or unverifiable migration, AI Hive keeps launching the
  install it had.
