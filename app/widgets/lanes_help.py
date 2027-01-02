"""The "What are lanes?" explainer (lane scopes, Phase B).

Lanes and the integrator map one to one onto how a developer worked
before AI agents: a branch per person, say when it's done, someone merges
main in, runs the tests, opens a pull request and gets it reviewed. The
explainer says that in one table, because nothing else in the app does. Opened from the
workspace header's ⎇ Lanes toggle and from the New Agent and New Workspace
dialogs.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QMessageBox

from .window_toggle import close_if_open

TITLE = "What are lanes?"

_ROWS = (
    ("Lane",
     "A feature branch in its own folder (git worktree), beside the repo "
     "in <i>repo</i>.lanes. Its agent can't overwrite or reset anyone "
     "else's work."),
    ("Lane chip ↑2 ±3 ✓",
     "A glance at git status: 2 commits of its own, 3 uncommitted files, "
     "and ✓ once its agent marked the work done, which turns the chip "
     "green. Once that work is shipped and the lane holds nothing newer, "
     "the chip turns purple and says merged. Amber means another lane, or main, changed "
     "the same files; "
     "on a done lane that shows as a yellow border on the green chip. "
     "Red means a real merge conflict, and wins over green. A red lane "
     "still ships: the integrator resolves the conflict when it merges."),
    ("Lane notices",
     "A colleague saying \"I changed that file an hour ago\". AI Hive "
     "reads every lane every 15 seconds and runs a real merge in memory, "
     "so the agent hears about a conflict before anyone merges."),
    ("Task done",
     "A developer saying \"ready to merge\". When an agent finishes its "
     "task it merges the newest main into its lane, its reviewers review "
     "the lane, the agent fixes what it finds, and then it commits with "
     "a last line of just Task done. AI Hive checks that flag: one no "
     "finished review saw, or with work left uncommitted, shows a "
     "question mark and Auto-ship waits for it. "
     "Nothing ships "
     "until you ask the integrator, or pick Ship finished lanes on its "
     "lane chip, or turn on Auto-ship there to have it ship once every "
     "lane, or the lanes you picked, is done. Ship in stages there ships "
     "groups of lanes in an order you approve once, each after the group "
     "before it is merged."),
    ("Reviewers",
     "Who reviews: GPT-6.2-Sol at high effort unless you pick others. "
     "Reviewers beside the Lanes toggle sets them for the workspace's "
     "lanes and its integrator; Reviewers in a lane agent's ⋯ sets them "
     "for that agent only, until you change the workspace's list. The "
     "integrator's ⋯ edits the workspace's Integrator list. One or "
     "several, Codex or Claude, "
     "with the model and effort you pick. A change applies at the next "
     "review."),
    ("Integrator",
     "The teammate who owns the merge: an agent you pick with Make "
     "integrator, or start with from the New Workspace dialog. When you "
     "ask it to, it combines the finished lanes into "
     "one pull request, oldest first, resolves conflicts by keeping what "
     "each lane meant to do, bumps the version, runs the full "
     "test suite, gets a code review and fixes what it finds, then "
     "merges. Any AI agent can have the role. Auto-ship and plans need a "
     "Claude or Codex one."),
    ("Plans",
     "The project plan on the wall. Plans beside Reviewers takes a job "
     "written down in stages. Once you approve and start it, AI Hive opens "
     "a lane agent per task, and the integrator merges each stage before "
     "the next one starts."),
)


def explainer_html() -> str:
    rows = "".join(
        f"<tr><td style='padding:3px 10px 3px 0'><b>{term}</b></td>"
        f"<td style='padding:3px 0'>{what}</td></tr>"
        for term, what in _ROWS)
    return (
        "<p>A lane is how a developer worked before AI: a branch per "
        "person, say when it's done, merge main in, run the tests, open a "
        "pull request, get it reviewed. AI Hive does the same for "
        "agents.</p>"
        f"<table>{rows}</table>"
        "<p>Working with one agent at a time, or agents in different "
        "repositories? A lane is then just a branch, and you can open the "
        "pull request from it yourself.</p>"
        "<p>The ⎇ Lanes toggles only decide whether a new agent starts with "
        "its own lane. An agent keeps its lane until you close its card, "
        "which removes the lane when it holds nothing unmerged.</p>")


def toggle_lanes_explainer(parent) -> None:
    """Open the explainer over `parent`, or close the one it has open."""
    for box in parent.findChildren(
            QMessageBox, "LanesExplainer",
            Qt.FindChildOption.FindDirectChildrenOnly):
        if close_if_open(box):
            return
    show_lanes_explainer(parent)


def show_lanes_explainer(parent=None) -> QMessageBox:
    """Open the explainer without blocking (like the lane notices) and
    return it. It deletes itself when closed."""
    box = QMessageBox(QMessageBox.Icon.Information, TITLE, "", parent=parent)
    box.setTextFormat(Qt.TextFormat.RichText)
    box.setText(explainer_html())
    # QMessageBox wraps at a narrow default; the table needs the room
    box.setStyleSheet("QLabel#qt_msgbox_label { min-width: 560px; }")
    box.setModal(False)
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
    box.setObjectName("LanesExplainer")
    box.show()
    return box


def help_link(parent) -> QLabel:
    """The "What are lanes?" link the New Agent and New Workspace dialogs
    put beside their lane box. It opens the explainer over `parent`, and a
    second click closes it."""
    link = QLabel("<a href='lanes'>What are lanes?</a>", parent)
    link.setObjectName("LanesHelpLink")
    link.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
    link.linkActivated.connect(lambda _href: toggle_lanes_explainer(parent))
    return link
