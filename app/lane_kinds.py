"""Which agent kinds may get a lane, asked by the dialogs, the window and
Hive Plans alike.
"""

from . import lanes
from .process_worker import AgentKind

# The agent kinds the New Agent dialog and Ctrl+Shift+T may give a lane.
# A Codex, Gemini, Grok or Muse lane has no AI Hive hooks (overlap
# notices, the Stop reminder): it gets its lane instructions and the
# review step through coordination.codex_lane_text, gemini_lane_text,
# grok_lane_text or muse_lane_text. Muse takes no per-run instructions, so
# its rules are the AGENTS.md at its lane's root: not in a repository
# that tracks its own AGENTS.md (_muse_lane_blocked), and never in a
# shared lane, where another CLI would read them as its own.
LANE_KINDS = (AgentKind.CLAUDE, AgentKind.OPENAI, AgentKind.GEMINI,
              AgentKind.GROK, AgentKind.MUSE)
LANE_KINDS_TEXT = "Lanes are for Claude, Codex, Gemini, Grok and Muse agents."


def _muse_lane_blocked(repo_root: str) -> bool:
    """Whether the repository tracks its own AGENTS.md, where a Muse lane's
    rules would have to go (coordination.write_muse_rules)."""
    from . import coordination
    if not repo_root:
        return False
    r = lanes.git(["ls-files", "--", coordination.MUSE_RULES_FILENAME],
                  repo_root)
    return bool(r.ok and r.out)
