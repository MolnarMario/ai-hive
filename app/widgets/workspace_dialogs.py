"""The workspace dialogs: New Workspace and Connect to repo.

Both only collect what the user picked. MainWindow clones, connects and
starts the team after they close.
"""

import os
from urllib.parse import urlparse

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QPushButton, QSizePolicy,
                               QStackedWidget, QVBoxLayout, QWidget)

from .. import lane_team
from .. import lanes
from .. import repo_activity
from ..process_worker import clean_agent_default
from ..workspace_manager import MAX_AGENTS_PER_WORKSPACE
from ..lane_kinds import _muse_lane_blocked
from ..perf_sections import perf_section
from .lane_team_panel import LaneTeamPanel
from .lanes_help import help_link as lanes_help_link


class NewWorkspaceDialog(QDialog):
    """Choose an existing project folder or clone a GitHub repository's
    default branch (see `clone_default_branch`).

    The Lanes box starts the workspace with its ⎇ Lanes toggle on
    (`Workspace.lanes`), so the first Claude agent opens with Own lane
    ticked and its card offers Make integrator right away. The box needs a
    git repository: an existing folder outside one greys it out
    (`lanes.find_repo_root`, a folder walk, no git), a clone always is one.
    With the Options switch "Lanes in every workspace" on, the box shows
    ticked and locked and sets nothing, so turning that switch off later
    leaves the workspace as the user left it.

    While the box is ticked the team panel (app/widgets/lane_team_panel.py)
    sits under it: start with an integrator, how many implementers of each
    CLI on which model and effort, and who reviews them. The panel is made
    when first shown, so a workspace without lanes never asks the CLIs
    anything. Make this the default (`default`, lane_team.clean_team) saves
    the team, and every later New Workspace opens with Lanes ticked and
    that team. Saved with Lanes unticked it clears the default. A folder
    inside a larger repository starts unticked even then: its lanes would
    copy the whole repository, which the user should choose knowingly.

    A full path to a folder that does not exist yet, as the project folder
    or as the GitHub page's Clone into folder, turns the button into Create
    folder and workspace, and the main window makes the folder
    (`MainWindow._on_add_workspace_clicked`), so a new project needs no trip
    to Explorer first. The check rides the Lanes debounce: one `exists` per
    pause, since a network path can stall each one.
    """

    LANES_TEXT = "Lanes (each agent in its own git worktree)"
    CREATE_TEXT = "Create workspace"
    CREATE_FOLDER_TEXT = "Create folder and workspace"

    @perf_section("dialog")
    def __init__(self, start_dir: str, parent=None, lanes_forced: bool = False,
                 default=None, agent_default=None):
        super().__init__(parent)
        self.setWindowTitle("New Workspace")
        self.setMinimumWidth(480)
        self._lanes_forced = bool(lanes_forced)
        self._default = lane_team.clean_team(default)
        self._agent_default = clean_agent_default(agent_default)
        # the user's tick, kept while greyed out; it starts at the default's
        self._lanes_wanted = bool(self._default)
        self._lanes_touched = False     # ticked or unticked by hand
        self._repo_root = ""    # of the picked folder, "" for a clone
        self._nested_in = ""    # the larger repository the folder is in
        self._muse_checked = ("", False)    # (repo, tracks its AGENTS.md)
        self.team_panel = None  # made when Lanes is first ticked
        # the reviewer rows' models (MainWindow._reviewer_dialog_inputs)
        self._reviewer_inputs = getattr(parent, "_reviewer_dialog_inputs",
                                        None)

        root = QVBoxLayout(self)
        form = QFormLayout()
        self.source_combo = QComboBox(self)
        self.source_combo.addItems(["Existing folder", "GitHub repository"])
        form.addRow("Source", self.source_combo)
        root.addLayout(form)

        self.pages = QStackedWidget(self)
        folder_page = QWidget(self.pages)
        folder_form = QFormLayout(folder_page)
        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit(start_dir, folder_page)
        folder_browse = QPushButton("Browse…", folder_page)
        folder_browse.clicked.connect(self._browse_folder)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(folder_browse)
        folder_form.addRow("Project folder", folder_row)
        self.pages.addWidget(folder_page)

        repo_page = QWidget(self.pages)
        repo_form = QFormLayout(repo_page)
        self.repo_edit = QLineEdit(repo_page)
        self.repo_edit.setPlaceholderText("https://github.com/owner/repository.git")
        repo_form.addRow("GitHub URL", self.repo_edit)
        self.repo_name_edit = QLineEdit(repo_page)
        self.repo_name_edit.setPlaceholderText("Repository name")
        self._suggested_name = ""
        repo_form.addRow("Workspace name", self.repo_name_edit)
        parent_row = QHBoxLayout()
        self.parent_edit = QLineEdit(start_dir, repo_page)
        parent_browse = QPushButton("Browse…", repo_page)
        parent_browse.clicked.connect(self._browse_parent)
        parent_row.addWidget(self.parent_edit, 1)
        parent_row.addWidget(parent_browse)
        repo_form.addRow("Clone into", parent_row)
        note = QLabel("AI Hive will clone the repository's default branch "
                      "(main, master or whatever it is called) into a new folder.",
                      repo_page)
        self.repo_note = note
        note.setWordWrap(True)
        repo_form.addRow("", note)
        self.pages.addWidget(repo_page)
        root.addWidget(self.pages)

        self.lanes_check = QCheckBox(self.LANES_TEXT, self)
        self.lanes_check.toggled.connect(self._on_lanes_toggled)
        lanes_row = QHBoxLayout()
        lanes_row.addWidget(self.lanes_check)
        lanes_row.addStretch(1)
        lanes_row.addWidget(lanes_help_link(self))
        root.addLayout(lanes_row)
        self._team_lay = QVBoxLayout()
        root.addLayout(self._team_lay, 1)
        self.default_check = QCheckBox(
            "Make this the default for new workspaces", self)
        self.default_check.setVisible(False)
        root.addWidget(self.default_check)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel |
            QDialogButtonBox.StandardButton.Ok, parent=self)
        self.ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText(self.CREATE_TEXT)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self.source_combo.currentIndexChanged.connect(self._show_source)
        self.repo_edit.textChanged.connect(self._suggest_repo_name)
        # the repository check walks the folder's parents, and on a network
        # path each step can stall for seconds: once per pause, not per key
        self._lanes_timer = QTimer(self)
        self._lanes_timer.setSingleShot(True)
        self._lanes_timer.setInterval(250)
        self._lanes_timer.timeout.connect(self._refresh_folder_state)
        self.folder_edit.textChanged.connect(
            lambda _text: self._lanes_timer.start())
        self.parent_edit.textChanged.connect(
            lambda _text: self._lanes_timer.start())
        self._show_source(0)

    def _show_source(self, index: int) -> None:
        """Show one source's page, as tall as that page alone. A stacked
        widget takes its tallest page's height, so the one-row folder page
        left a gap the GitHub page's four rows fill, above the Lanes row."""
        for i in range(self.pages.count()):
            self.pages.widget(i).setSizePolicy(
                QSizePolicy.Policy.Preferred,
                QSizePolicy.Policy.Preferred if i == index
                else QSizePolicy.Policy.Ignored)
        self.pages.setCurrentIndex(index)
        self.pages.updateGeometry()
        self._refresh_folder_state()
        self._fit_height()

    def _on_lanes_toggled(self, on: bool) -> None:
        if self.lanes_check.isEnabled():
            self._lanes_wanted = bool(on)
            self._lanes_touched = True
        self._refresh_team()

    def _refresh_team(self) -> None:
        """Show the team panel while Lanes is ticked, and the default box
        while it has something to save or a default to clear."""
        on = self.lanes_check.isChecked()
        if on and self.team_panel is None:
            self.team_panel = LaneTeamPanel(
                self._default, self._agent_default, self._reviewer_inputs,
                MAX_AGENTS_PER_WORKSPACE, self)
            self.team_panel.resized.connect(self._fit_height)
            self._team_lay.addWidget(self.team_panel)
        if self.team_panel is not None:
            self.team_panel.setVisible(on)
            if on:
                self._tell_team_repo()
                self.team_panel.fit()
        self.default_check.setVisible(
            on or (bool(self._default) and self.lanes_check.isEnabled()))
        self.default_check.setToolTip(
            "New Workspace opens with Lanes ticked and this integrator, "
            "these agents and these reviewers from now on. Tick it again on "
            "another setup to change the default." if on else
            "New Workspace opens with Lanes unticked again from now on.")
        self._fit_height()

    def _tell_team_repo(self) -> None:
        """Tell the panel why Muse can't have a lane in this folder. The
        tracked AGENTS.md check is one git read, asked once per folder and
        only with Muse installed."""
        panel, why = self.team_panel, ""
        root = self._repo_root
        if "muse" in panel.providers and root:
            if self._nested_in:
                why = ("Muse reads its lane rules at its workspace's top "
                       "folder, so a Muse agent gets a lane only in a "
                       "workspace at the repository's top folder.")
            else:
                if self._muse_checked[0] != root:
                    self._muse_checked = (root, _muse_lane_blocked(root))
                if self._muse_checked[1]:
                    why = ("This repository tracks its own AGENTS.md, the "
                           "file Muse reads its rules from, so a Muse agent "
                           "can't be given its lane rules here.")
        panel.set_repo(self._nested_in, why)

    def _fit_height(self) -> None:
        """As tall as its content, and never narrower than it: a minimum
        width set by hand replaces the layout's own, which cut the team
        rows off at the right."""
        self.layout().activate()
        self.setMinimumWidth(max(480, self.layout().minimumSize().width()))
        if not self.isVisible():
            return
        self.resize(self.width(), self.sizeHint().height())
        # a dialog that grew stays on the screen, buttons included
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            over = self.frameGeometry().bottom() - avail.bottom()
            if over > 0:
                self.move(self.x(), max(avail.top(), self.y() - over))

    def _settle_lanes(self) -> None:
        """Run the check the debounce still holds, so OK never reads a box
        that is behind the folder field."""
        if self._lanes_timer.isActive():
            self._lanes_timer.stop()
            self._refresh_folder_state()

    @perf_section("folder_state")
    def _refresh_folder_state(self) -> None:
        self._refresh_lanes_check()
        missing = self.folder_is_missing()
        self.ok_button.setText(
            self.CREATE_FOLDER_TEXT if missing else self.CREATE_TEXT)
        self.ok_button.setToolTip(
            "This folder does not exist yet. AI Hive will create it, with "
            "any missing folders above it." if missing else "")

    def folder_is_missing(self) -> bool:
        """Does the shown page's folder (the project folder, or the GitHub
        page's Clone into) name a full path with nothing there yet, on a
        drive or share that is there? A relative path would land in AI
        Hive's own working folder, a file in the way is no folder to make,
        and a missing drive can only fail, so all three stay plain
        errors."""
        edit = (self.folder_edit if self.source_combo.currentIndex() == 0
                else self.parent_edit)
        folder = edit.text().strip()
        if not (os.path.isabs(folder) and not os.path.exists(folder)):
            return False
        drive = os.path.splitdrive(folder)[0]
        return not drive or os.path.isdir(drive + os.sep)

    def accept(self) -> None:
        """Enter inside the debounce must not create a folder under a button
        that still says Create workspace: when settling changes what the
        button does, the dialog stays open showing the new label."""
        shown = self.ok_button.text()
        self._settle_lanes()
        if self.ok_button.text() != shown:
            return
        super().accept()

    def _refresh_lanes_check(self) -> None:
        cb = self.lanes_check
        folder = self.folder_edit.text().strip()
        cb.blockSignals(True)
        # a relative path, "" included, would resolve against AI Hive's own
        # working folder
        existing = self.source_combo.currentIndex() == 0
        self._repo_root = (lanes.find_repo_root(folder)
                           if existing and os.path.isabs(folder) else "")
        self._nested_in = (
            "" if not self._repo_root
            or lanes.same_path(self._repo_root, folder) else self._repo_root)
        if existing and not self._repo_root:
            cb.setText("Lanes (needs a git repository)")
            cb.setChecked(False)
            cb.setEnabled(False)
            cb.setToolTip(
                "This folder is not in a git repository. A lane is a git "
                "worktree, so lanes need one.")
        elif self._lanes_forced:
            cb.setText(self.LANES_TEXT)
            cb.setChecked(True)
            cb.setEnabled(False)
            cb.setToolTip(
                "Lanes are on for every workspace (the Options switch "
                "\"Lanes in every workspace\"). Turn that off to choose per "
                "workspace.")
        else:
            cb.setText(self.LANES_TEXT)
            cb.setChecked(self._lanes_wanted and (
                self._lanes_touched or not self._nested_in))
            cb.setEnabled(True)
            cb.setToolTip(
                "Turns on this workspace's Lanes toggle: the New Agent dialog "
                "ticks Own lane for each new Claude agent, so it works in its "
                "own git worktree and branch beside the repository and agents "
                "cannot overwrite each other's work. Pick one of them as the "
                "integrator to ship their finished work.\nThe toggle in the "
                "workspace header changes it later.")
        cb.blockSignals(False)
        self._refresh_team()

    def wants_lanes(self) -> bool:
        """Should the new workspace start with its Lanes toggle on?"""
        self._settle_lanes()
        return self.lanes_check.isEnabled() and self.lanes_check.isChecked()

    def _browse_folder(self):
        path = QFileDialog.getExistingDirectory(
            self, "Choose the project folder", self.folder_edit.text())
        if path:
            self.folder_edit.setText(path)

    def _browse_parent(self):
        path = QFileDialog.getExistingDirectory(
            self, "Choose where to clone the repository", self.parent_edit.text())
        if path:
            self.parent_edit.setText(path)

    def _suggest_repo_name(self, value: str):
        if (self.repo_name_edit.text().strip()
                and self.repo_name_edit.text() != self._suggested_name):
            return
        path = urlparse(value.strip()).path.rstrip("/")
        name = path.rsplit("/", 1)[-1]
        if name.endswith(".git"):
            name = name[:-4]
        if name:
            self._suggested_name = name
            self.repo_name_edit.setText(name)

    def result_data(self) -> dict:
        if self.source_combo.currentIndex() == 0:
            path = self.folder_edit.text().strip()
            return {"mode": "folder", "path": path,
                    "name": os.path.basename(os.path.normpath(path)) or "Workspace",
                    "lanes": self.wants_lanes(),
                    "create": self.folder_is_missing(),
                    "team": self.team()}
        return {"mode": "github", "url": self.repo_edit.text().strip(),
                "name": self.repo_name_edit.text().strip(),
                "parent": self.parent_edit.text().strip(),
                "lanes": self.wants_lanes(),
                "create": self.folder_is_missing(),
                "team": self.team()}

    def team(self) -> dict:
        """The team to start the workspace with (app/lane_team.py), {} for
        one without lanes. Under the Options switch the locked box counts:
        those agents get lanes too."""
        self._settle_lanes()
        return (self.team_panel.team() if self.lanes_check.isChecked()
                and self.team_panel is not None else {})

    def default_setup(self):
        """What OK makes the default for new workspaces: a team, {} for
        starting without lanes again, or None when the box is not ticked."""
        self._settle_lanes()
        if self.default_check.isHidden() or not self.default_check.isChecked():
            return None
        return (self.team_panel.setup() if self.lanes_check.isChecked()
                and self.team_panel is not None else {})


class ConnectRepoDialog(QDialog):
    """The workspace header's Connect to repo: a GitHub URL for a folder
    with no origin remote, laid out like New Workspace's GitHub page. The
    button stays off until the URL names an owner and a repository; the
    reach check and the git calls run after it closes
    (`repo_activity.connect_origin`)."""

    @perf_section("dialog")
    def __init__(self, folder: str, url: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Connect to GitHub repository")
        self.setMinimumWidth(480)
        root = QVBoxLayout(self)
        form = QFormLayout()
        folder_label = QLabel(folder, self)
        folder_label.setWordWrap(True)
        form.addRow("Folder", folder_label)
        self.repo_edit = QLineEdit(url, self)
        self.repo_edit.setPlaceholderText(
            "https://github.com/owner/repository.git")
        form.addRow("GitHub URL", self.repo_edit)
        note = QLabel("AI Hive will add this repository as the folder's "
                      "origin remote, after checking that your git account "
                      "can reach it. A folder that is not a git repository "
                      "yet becomes one first. Nothing is pushed or pulled.",
                      self)
        note.setWordWrap(True)
        self.note = note
        form.addRow("", note)
        root.addLayout(form)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel |
            QDialogButtonBox.StandardButton.Ok, parent=self)
        self.ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText("Connect")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        self.repo_edit.textChanged.connect(self._revalidate)
        self._revalidate()

    def _revalidate(self) -> None:
        self.ok_button.setEnabled(
            bool(repo_activity.github_repo_url(self.repo_edit.text())))

    def url(self) -> str:
        return self.repo_edit.text().strip()
