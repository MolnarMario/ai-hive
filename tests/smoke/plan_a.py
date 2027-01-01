"""Hive Plans, the plan file and the contracts between its parts
(app/plans.py, app/plan_contracts.py).

check_interfaces() is for the other plan_* modules too: it holds what a part
publishes against plan_contracts.INTERFACES.
"""

import importlib
import importlib.util
import inspect
import subprocess
import sys

from .harness import ROOT, check


def check_interfaces(role):
    """One check per name `role` publishes. A module that hasn't landed yet
    passes: its owner adds the file, and from then on it is held to this."""
    from app import plan_contracts as pc
    rows = [i for i in pc.INTERFACES if i.role == role]
    check(f"plan contracts: role {role} has interfaces", bool(rows))
    for i in rows:
        name = f"plan contracts: {i.module}.{i.name}"
        if importlib.util.find_spec(i.module) is None:
            check(f"{name} (not landed yet)", True)
            continue
        obj = importlib.import_module(i.module)
        for part in i.name.split("."):
            obj = getattr(obj, part, None)
        got = None
        if obj is not None and i.params is not None:
            got = tuple(p for p in inspect.signature(obj).parameters
                        if p != "self")
        check(name, obj is not None and got == i.params,
              f"wants {i.params}, has {got}")


def _parse(old="", new=""):
    """parse() of the example with one text swapped, which must be there."""
    from app import plan_contracts as pc
    from app import plans
    assert old in pc.EXAMPLE_PLAN, old
    return plans.parse(pc.EXAMPLE_PLAN.replace(old, new, 1))


def _line(text):
    from app import plan_contracts as pc
    return pc.EXAMPLE_PLAN.split("\n").index(text) + 1


def _bad(name, old, new, code, line):
    """The swap gives exactly this error on this line, and no plan."""
    got = _parse(old, new)
    check(f"plans: {name}", got.plan is None
          and [(e.code, e.line) for e in got.errors] == [(code, line)],
          [str(e) for e in got.errors] or "no error")


def test_plan_a_fixture():
    from app import plan_contracts as pc
    from app import plans, reviewers
    got = plans.parse(pc.EXAMPLE_PLAN.encode("utf-8"))
    check("plans: the example parses", got.plan is not None,
          [str(e) for e in got.errors])
    p = got.plan
    check("plans: 3 stages and 6 tasks, in document order",
          [[t.id for t in s.tasks] for s in p.stages]
          == [["search-api"], ["search-panel", "filters", "index-cache"],
              ["integration-tests", "help-and-shortcuts"]])
    check("plans: the settings", (p.title, p.state, p.target, p.parallel,
                                  p.shipping, p.on_blocker)
          == ("Workspace search", "final", "main", 3, "per-stage", "pause"))
    check("plans: profiles", [(x.name, x.provider, x.model, x.effort)
                              for x in p.profiles]
          == [("build", "openai", "gpt-6.2-sol", "high"),
              ("lead", "claude", "claude-opus-5-6", "high")])
    check("plans: the integrator", (p.integrator.agent,
                                    p.integrator.reviewers)
          == ("lead", ("build", "lead")))
    t = p.task("filters")
    check("plans: a task's fields and text",
          (t.agent, t.reviewers, t.owns, t.accept, t.verify)
          == ("build", ("lead", "build"),
              "Search filter control and filter tests",
              "Clearing a filter restores all matches.",
              "Run filter and keyboard tests.")
          and t.text.startswith("Add the agent selector")
          and t.text.endswith("to its owner."))
    check("plans: a stage's name and pass", p.stage_of("filters").name
          == "Search tools" and p.stages[1].passes.startswith("Open a"))
    check("plans: goal and decisions", p.goal.startswith("Find text")
          and p.decisions.endswith("account limits."))
    check("plans: nothing is open", not p.unresolved() and p.needs[0].done)
    check("plans: records know their line",
          t.line == _line("### Task filters")
          and t.line_of("owns") == _line(
              "- owns: Search filter control and filter tests"))
    for task in p.tasks:
        rs = p.reviewer_list(task.reviewers)
        check(f"plans: {task.id}'s reviewers are kept as written",
              reviewers.clean(rs) == rs)
    same = plans.parse(b"\xef\xbb\xbf" + pc.EXAMPLE_PLAN.replace(
        "\n", "\r\n").encode())
    check("plans: a BOM and CRLF are the same revision",
          same.plan == p and same.plan.revision == p.revision)
    check("plans: another text is another revision",
          _parse("parallel: 3", "parallel: 2").plan.revision != p.revision)


def test_plan_a_errors():
    from app import plans
    _bad("a duplicate task id", "### Task filters", "### Task search-api",
         plans.E_DUPLICATE, _line("### Task filters"))
    _bad("a task id that is no slug", "### Task filters", "### Task Filters",
         plans.E_VALUE, _line("### Task filters"))
    _bad("an unknown agent profile", "- agent: lead\n- reviewers: build\n"
         "- owns: Work", "- agent: boss\n- reviewers: build\n- owns: Work",
         plans.E_REFERENCE, _line("### Task search-panel") + 1)
    _bad("an unknown reviewer profile", "reviewers: lead, build\n- owns: "
         "Search filter", "reviewers: lead, bulid\n- owns: Search filter",
         plans.E_REFERENCE, _line("### Task filters") + 2)
    api = _line("### Task search-api")
    _bad("a task without a reviewers field", "- reviewers: lead\n", "",
         plans.E_MISSING, api)
    _bad("a task with an empty reviewers field", "- reviewers: lead\n",
         "- reviewers:\n", plans.E_MISSING, api + 2)
    _bad("a reviewer listed twice", "- reviewers: lead\n",
         "- reviewers: lead, lead\n", plans.E_DUPLICATE, api + 2)
    _bad("a trailing comma among reviewers", "- reviewers: lead\n",
         "- reviewers: lead,\n", plans.E_MISSING, api + 2)
    lead = "- lead: claude / claude-opus-5-6 / high"
    got = _parse(lead, lead + "\n- twin: claude / claude-opus-5-6 / high")
    got = plans.parse(got.plan.source.replace(
        "- reviewers: lead\n", "- reviewers: lead, twin\n", 1))
    check("plans: two names for one reviewer", [e.code for e in got.errors]
          == [plans.E_DUPLICATE])
    got = _parse(lead, "\n".join([lead] + [
        f"- r{n}: claude / claude-opus-5-{n} / high" for n in range(4)]))
    got = reviewed_by(got.plan, "search-api",
                      ["lead", "r0", "r1", "r2", "r3"])
    check("plans: too many reviewers", [e.code for e in got.errors]
          == [plans.E_VALUE])
    _bad("a duplicate field", "- parallel: 3", "- parallel: 3\n- parallel: 4",
         plans.E_DUPLICATE, _line("- parallel: 3") + 1)
    _bad("an unknown field", "- parallel: 3", "- parallel: 3\n- speed: 9",
         plans.E_UNKNOWN, _line("- parallel: 3") + 1)
    for value in ("0", "21", "-1", "three"):
        _bad(f"parallel {value}", "- parallel: 3", f"- parallel: {value}",
             plans.E_VALUE, _line("- parallel: 3"))
    _bad("a target that reads as an option", "target: main",
         "target: --force", plans.E_VALUE, _line("- target: main"))
    _bad("an unknown section", "## Goal", "## Notes\nhm\n\n## Goal",
         plans.E_UNKNOWN, _line("## Goal"))
    _bad("a stage out of order", "## Stage 2 -", "## Stage 3 -",
         plans.E_STRUCTURE, _line("## Stage 2 - Search tools"))
    _bad("an unknown provider", "build: openai", "build: acme",
         plans.E_VALUE, _line("## Profiles") + 1)
    _bad("a model that reads as an option", "/ gpt-6.2-sol /", "/ --yolo /",
         plans.E_VALUE, _line("## Profiles") + 1)
    _bad("a final plan with a question", "None", "- Which color?",
         plans.E_UNRESOLVED, _line("None"))
    _bad("a final plan with an unchecked need", "- [x]", "- [ ]",
         plans.E_UNRESOLVED, _line("## Needs from the user") + 1)
    _bad("open questions left empty", "None\n", "\n",
         plans.E_MISSING, _line("## Open questions"))
    _bad("a reviewers line below the blank line is not ignored",
         "Connect the menu", "- reviewers: lead\nConnect the menu",
         plans.E_STRUCTURE, _line("### Task search-panel") + 7)
    _bad("a control character", "Connect the menu", "Connect \x1b[201~menu",
         plans.E_ENCODING, _line("### Task search-panel") + 7)

    got = _parse("- format: 1", "- format: 2\n- mode: turbo")
    check("plans: an unsupported version is the only error reported",
          [(e.code, e.line) for e in got.errors]
          == [(plans.E_VERSION, _line("- format: 1"))]
          and "format 2" in str(got.errors[0]), got.errors)
    got = plans.parse(b"# T\n\n\xff\xfe")
    check("plans: not UTF-8, on its line", [(e.code, e.line)
                                           for e in got.errors]
          == [(plans.E_ENCODING, 3)])
    got = _parse("Connect the menu", "```\nConnect the menu")
    check("plans: a fence that never closes names its own line",
          got.plan is None and any(
              e.code == plans.E_STRUCTURE
              and e.line == _line("### Task search-panel") + 7
              for e in got.errors))
    for text in ("", "# Only a title", "hello"):
        got = plans.parse(text)
        check(f"plans: {text!r} gives errors, no crash",
              got.plan is None and bool(got.errors))
    got = plans.parse(_parse().plan.source.replace("- agent: build", "")
                      .replace("- parallel: 3", "- parallel: x"))
    check("plans: every error is reported, by line",
          len(got.errors) == 4
          and [e.line for e in got.errors]
          == sorted(e.line for e in got.errors))


def test_plan_a_text_is_text():
    """What looks like structure inside a fence or a task's prose is not."""
    from app import plan_contracts as pc
    from app import plans
    fenced = ("Like this:\n\n```markdown\n## Stage 9 - Fake\n### Task fake\n"
              "- agent: nobody\n~~~\n```\n\nDone.")
    p = _parse("Connect the menu and panel to the search API.", fenced).plan
    check("plans: a fenced example adds no stage or task",
          p is not None and len(p.stages) == 3 and len(p.tasks) == 6
          and "### Task fake" in p.task("search-panel").text)
    whole = pc.EXAMPLE_PLAN.replace(
        "Connect the menu", "````\n" + pc.EXAMPLE_PLAN + "````\n\nConnect "
        "the menu", 1)
    p = plans.parse(whole).plan
    check("plans: a whole plan inside a fence is text",
          p is not None and len(p.tasks) == 6)
    p = _parse("Connect the menu", "- Label: Search\n- Key: Enter\n\n"
               "#### Layout\nConnect the menu").plan
    check("plans: bullets with a colon are text below the fields",
          p is not None
          and p.task("search-panel").text.startswith("- Label: Search")
          and "#### Layout" in p.task("search-panel").text)
    p = _parse("Find text in", "### Why\nFind text in").plan
    check("plans: a ### heading in Goal is text",
          p is not None and p.goal.startswith("### Why"))
    p = _parse("- verify: Run filter and keyboard tests.",
               "- verify: Run filter\n  and keyboard tests.").plan
    check("plans: an indented line continues a field",
          p is not None and p.task("filters").verify
          == "Run filter and keyboard tests.")
    p = _parse("- build: openai / gpt-6.2-sol / high",
               "- build: openai / gpt-6.2-sol / high\n"
               "- flash: gemini / Gemini 4 Hydrogen (High) / default").plan
    check("plans: a model name with spaces, and the CLI's own effort",
          p is not None and (p.profile("flash").model,
                             p.profile("flash").effort)
          == ("Gemini 4 Hydrogen (High)", ""))
    p = _parse("- lead: claude / claude-opus-5-6 / high",
               "- lead: claude / claude-opus-5-6 / default")
    check("plans: a reviewer has to name its effort", p.plan is None
          and {e.code for e in p.errors} == {plans.E_VALUE})


def test_plan_a_drafts():
    from app import plan_contracts as pc
    from app import plans
    d = pc.example_draft()
    check("plans: a draft with open items can be previewed",
          d is not None and d.state == plans.DRAFT and len(d.tasks) == 6)
    check("plans: ...and says what is open", [i.text for i in d.unresolved()]
          == ["Should a result open in a new card?",
              "Local test transcripts and signed-in review accounts "
              "available"])
    text = d.source.replace(
        "- Should a result open in a new card?",
        "1. First\n   goes on\n\n   and on\n2. Second\n\nThird, plain")
    check("plans: open questions as a list or as paragraphs",
          [i.text for i in plans.parse(text).plan.open_items]
          == ["First goes on and on", "Second", "Third, plain"])
    got = plans.parse(d.source.replace("- reviewers: lead\n", ""))
    check("plans: a draft needs its reviewers too", got.plan is None
          and [e.code for e in got.errors] == [plans.E_MISSING])


def reviewed_by(plan, task_id, names):
    """`plan` with other reviewers, named by profile, for one task."""
    from app import plans
    return plans.with_crew(plan, {task_id: (
        plan.profile(plan.task(task_id).agent).reviewer(),
        plan.reviewer_list(names))})


def test_plan_a_using():
    from app import plan_contracts as pc
    from app import plans
    p = pc.example_plan()
    new = reviewed_by(p, "search-api", ["build", "lead"]).plan
    check("plans: other reviewers for one task", new is not None
          and new.task("search-api").reviewers == ("build", "lead")
          and new.revision != p.revision
          and new.task("filters") == p.task("filters"))
    check("plans: no reviewers is an error, not a default",
          reviewed_by(p, "filters", []).plan is None)
    new_one = {"provider": "openai", "model": "gpt-6.3-astra",
               "effort": "high"}
    doer = {"provider": "grok", "model": "", "effort": ""}
    new = plans.with_crew(p, {t.id: (doer, [new_one]) for t in p.tasks}).plan
    check("plans: one pick for every task adds each new model once",
          new is not None and len(new.profiles) == len(p.profiles) + 2
          and {new.profile(t.agent).provider for t in new.tasks} == {"grok"}
          and all(new.reviewer_list(t.reviewers) == [new_one]
                  for t in new.tasks)
          and new.integrator.agent == p.integrator.agent
          and [(t.id, t.text, t.owns) for t in new.tasks]
          == [(t.id, t.text, t.owns) for t in p.tasks])
    text = plans.assignment(p, "filters")
    t = p.task("filters")
    check("plans: an assignment holds all the agent needs",
          all(part in text for part in (
              p.goal, p.decisions, t.text, t.owns, t.accept, t.verify,
              p.stage_of("filters").passes)))
    check("plans: ...names its peers, and no later stage",
          "- search-panel: " in text and "- index-cache: " in text
          and "integration-tests" not in text and "search-api" not in text)
    odd = _parse("# Workspace search", "# /clear").plan
    check("plans: an assignment never starts with the plan's words",
          plans.assignment(odd, "filters").startswith("Your assignment"))


def test_plan_a_contracts():
    from app import plan_contracts as pc
    check_interfaces("a")
    got = subprocess.run(
        [sys.executable, "-c", "import sys, app.plan_contracts;"
         "print(any(m.startswith('PySide6') for m in sys.modules))"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    check("plan contracts: Qt-free", got.stdout.strip() == "False",
          got.stdout + got.stderr)
    check("plan contracts: every later role publishes something",
          {i.role for i in pc.INTERFACES} == set("abcdef"))
    names = [(i.module, i.name) for i in pc.INTERFACES]
    check("plan contracts: each name once", len(names) == len(set(names)))
    check("plan contracts: a step keeps its identity",
          pc.action_id("r", pc.SEND_TASK, "x") == "r/send-task/x/1"
          and pc.action_id("r", pc.SHIP_STAGE, 2, 3) == "r/ship-stage/stage-2/3")
