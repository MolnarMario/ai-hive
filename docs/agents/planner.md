# The Planner role, Collaborators and each CLI's limits

What the role is and who may change it: `CLAUDE.md` and the docstring of
`app/widgets/planning.py`. What a collaborator is sent and how it is kept
from acting: `app/collaborators.py`. This file lists what differs per CLI,
so a gap is tracked instead of guessed at.

## Planner

Every AI CLI can have the role. What differs is how its instructions arrive.

| CLI | At launch | When the role changes in a conversation |
| --- | --- | --- |
| Claude | `--append-system-prompt` | It resumes with `--system-prompt-snapshot off`, since Claude Code otherwise keeps the prompt its conversation began with. A Claude Code without that flag gets a message instead |
| Codex | `developer_instructions` | It resumes, and gets a message too: whether a resumed thread takes the new text is not verified |
| Gemini | `AGENTS.md` of its own rules folder, read again every turn | A message |
| Grok | `--rules`, ignored on a resume | A message |
| Muse | Only in a lane, as the lane's `AGENTS.md` | A message, also for one made the Planner before its first conversation. Outside a lane a later new conversation starts without the role's text, so there the user begins with New plan, whose brief carries what it needs |

The user begins a plan by asking for it in the Planner's chat. The Planner
runs `aihive-plan new`, and AI Hive answers with the path of a file that holds
the brief New plan would type (`Planning._begin_in_chat`). Claude may run
exactly that without asking, any other CLI may ask the first time. Every
restored Claude Planner resumes with its current instructions, so an update
reaches a conversation that began under an older AI Hive. Grok, Gemini and
Codex conversations may keep older ones until a new conversation.

A role message waits for a free prompt and an empty input box, and goes only
into the conversation it was written for.

## Integrator

Every AI CLI can have the role, in a lane of its own. All get the same
instructions (`coordination._integrator_text`), at launch by the channels in
the table above and, for a role that changes in a conversation, the same way
a Planner's do.

| CLI | Ship finished lanes | Auto-ship, its stages and plans |
| --- | --- | --- |
| Claude | Yes. A draft in its box is cleared first, and the dialog says so | Yes |
| Codex | Yes, when its box holds no draft | Yes: its empty box and its open approvals are both recognised |
| Gemini, Grok, Muse | Yes, when no key was typed since the last message. The dialog always asks the user to look at the card | No |

A CLI leaves the last row (`providers.READABLE`) once AI Hive can tell from
its screen that its box is empty and that it is asking for nothing. Until then
an open approval looks like a quiet prompt, and Enter would answer it.

Not verified: no full ship was run with an integrator other than Claude. Codex
sends `git add`, `commit`, `merge`, `fetch` and `push` and `gh` through its
approval step, so without an `approvals_reviewer` it stops for the user.

## Collaborators

The Planner asks for them with `aihive-consult`. The command only leaves a
request in the draft's folder; AI Hive runs the models and writes back what
the command prints (`app/consult.py`, THE COMMAND ASKS, AI HIVE ACTS).

- Claude may run exactly that command without asking
  (`session_hook.PLANNER_ALLOW_RULES`). Any other CLI may ask the user for
  permission the first time.
- The command waits for the models, which can take longer than a CLI lets
  one command run. Run again on the same draft, it joins the round that is
  under way or prints its result. It never asks a model twice.
- A Planner that runs in a sandbox needs to write to the draft's folder,
  which it already does for the draft.

Each runs headless in an empty temporary folder. The flags were read from
each CLI's own help and docs. No real consultation was run to verify them, so
the first one per CLI is worth a look.

- Codex: `unified_exec` still reports as on with its shell tool off. The
  read-only sandbox is what keeps it from writing.
- Grok: the one tool it has reads files, and it can read outside the
  temporary folder.
- Gemini: its effort is part of the model's name, so there is no effort to
  pick. Commands, writes and MCP are denied for the run. Reading is not.
- A CLI too old for a flag refuses to start. That shows as that model
  giving no answer.
