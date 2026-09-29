#!/usr/bin/env python3
"""
Self-test — a verifier for every agent in the system.

    python -m lcagent selftest              # all fifteen
    python -m lcagent selftest verifier scorer
    python -m lcagent selftest -v           # show passing checks too

Each agent is driven through its real `run()` against known inputs and its
result is compared with an independently known answer: a correct solution must
pass, a wrong one must fail with the right status, a refused precondition must
refuse, and so on.

Nothing here touches the real repo. A scratch repo is built in a temp directory
(a copy of LC Tracker.xlsx and the notes files, a fresh git repo, a stub
fetch_problem.py) and `paths` is pointed at it. The model is replaced by a
scripted fake provider, so the run is offline, free, and deterministic — which
also means it tests the *wiring* of the five model agents (prompts, retry loop,
verify-before-install, refusal paths), not the quality of any real model's
answers. At the end the real tracker, notes, agent data and git status are
compared with how they started, and any difference is reported as a failure.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

from .core import leetcode, notes_io, paths, tracker_io
from .core.state import Context
from .core.testcase import Status, verify
from .providers import Completion, Provider, ProviderError
from . import providers as providers_pkg

# ─── fixtures: one tiny problem whose answer is known independently ──────────

LINK = "// Link: https://leetcode.com/problems/add-two-fixture/\n"

GOOD = LINK + """#include <bits/stdc++.h>
using namespace std;
class Solution {
public:
    int add(int a, int b) { return a + b; }
};
"""
STUB = LINK + """class Solution {
public:
    int add(int a, int b) {

    }
};
"""
WRONG = GOOD.replace("a + b", "a - b")
PARTIAL = GOOD.replace("return a + b;", "return a == 10 ? 0 : a + b;")
NO_COMPILE = GOOD.replace("return a + b;", "return a + b")
CRASH = GOOD.replace("return a + b;", "if (a == 3) abort(); return a + b;")
SLOW = GOOD.replace("return a + b;", "while (true) {} return a + b;")

DRIVER_TMPL = """#include <bits/stdc++.h>
#include "{pid}.cpp"
using namespace std;
int main() {{
    int t; cin >> t;
    while (t--) {{
        int a = 0, b = 0;
        {read}
        cerr << a << " " << b << "\\n---\\n";
        cout << Solution().add(a, b) << "\\n";
    }}
}}
"""
READ_OK = "cin >> a >> b;"
READ_TODO = "// TODO: parse a and b from the input"

INPUT = "3\n1 2\n3 4\n10 20\n"
EXPECTED = "3\n7\n30\n"

PROBLEM = {
    "id": "0", "title": "Add Two Fixture", "slug": "add-two-fixture",
    "difficulty": "Easy", "tags": ["Math"], "locked": False,
    "hints": ["Think about the plus operator"],
    "cpp_snippet": "class Solution {\npublic:\n    int add(int a, int b) {\n        \n    }\n};",
    "content": (
        "<p>Given two integers <code>a</code> and <code>b</code>, return their sum.</p>"
        "<p>&nbsp;</p>"
        "<p><strong class=\"example\">Example 1:</strong></p>"
        "<pre><strong>Input:</strong> a = 1, b = 2\n<strong>Output:</strong> 3\n"
        "<strong>Explanation:</strong> 1 + 2 = 3.\n</pre>"
        "<p><strong class=\"example\">Example 2:</strong></p>"
        "<pre><strong>Input:</strong> a = 3, b = 4\n<strong>Output:</strong> 7\n</pre>"
        "<p>&nbsp;</p><p><strong>Constraints:</strong></p>"
        "<ul><li><code>-100 &lt;= a, b &lt;= 100</code></li>"
        "<li>both are integers</li></ul>"
        "<p><strong>Follow up:</strong> Can you do it without the plus sign?</p>"
    ),
}

JUDGE_JSON = json.dumps({
    "time_complexity": "O(1)", "space_complexity": "O(1)", "optimal_time": "O(1)",
    "complexity_score": 25, "readability_score": 8, "readability_note": "clear",
    "better_exists": True, "better_approach": "Bit tricks", "better_time": "O(1)",
    "better_why": "no arithmetic unit needed", "verdict": "Already constant time.",
})


def fenced(code: str) -> str:
    return f"Here you go:\n```cpp\n{code}\n```\n"


# ─── a scripted stand-in for the model ───────────────────────────────────────

class FakeProvider(Provider):
    """Returns queued replies in order (the last one repeats) and records every call."""

    name = "fake"

    def __init__(self, replies=(), usable: bool = True):
        self.replies = list(replies)
        self.usable = usable
        self.calls: list[dict] = []

    def complete(self, system, prompt, *, tier="smart", max_tokens=2000, temperature=0.0):
        self.calls.append({"system": system, "prompt": prompt, "tier": tier})
        if not self.replies:
            raise ProviderError("fake provider has no reply queued")
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        text = r(system, prompt) if callable(r) else r
        return Completion(text, "fake-model", 10, 10)

    def available(self):
        return (True, "") if self.usable else (False, "fake provider switched off")


# ─── tiny test framework ─────────────────────────────────────────────────────

class Recorder:
    def __init__(self, verbose: bool):
        self.verbose = verbose
        self.results: dict[str, list[tuple[bool, str, str]]] = {}
        self.current = ""

    def section(self, name: str) -> None:
        self.current = name
        self.results.setdefault(name, [])

    def check(self, cond, label: str, detail: str = "") -> bool:
        cond = bool(cond)
        self.results[self.current].append((cond, label, detail))
        return cond

    def eq(self, got, want, label: str) -> bool:
        return self.check(got == want, label, f"got {got!r}, want {want!r}")

    def crashed(self, exc: BaseException) -> None:
        self.check(False, "agent raised an exception",
                   "".join(traceback.format_exception_only(type(exc), exc)).strip()
                   + "\n" + "".join(traceback.format_tb(exc.__traceback__)[-3:]))

    def report(self) -> int:
        bad = 0
        for name, rows in self.results.items():
            fails = [r for r in rows if not r[0]]
            bad += len(fails)
            mark = "PASS" if not fails else "FAIL"
            print(f"\n[{mark}] {name}  ({len(rows) - len(fails)}/{len(rows)})")
            for ok, label, detail in rows:
                if ok and self.verbose:
                    print(f"    ok    {label}")
                elif not ok:
                    print(f"    FAIL  {label}")
                    if detail:
                        for ln in detail.splitlines():
                            print(f"          {ln}")
        total = sum(len(r) for r in self.results.values())
        print(f"\n{'=' * 60}\n{total - bad}/{total} checks passed "
              f"across {len(self.results)} agents"
              + ("" if not bad else f" — {bad} FAILED"))
        return 1 if bad else 0


# ─── the sandbox ─────────────────────────────────────────────────────────────

def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "-"


def _real_state(real_root: Path) -> dict:
    """What must be identical after the run: the user's real files."""
    data = real_root / "lcagent" / "data"
    snap = {
        "tracker": _sha(real_root / "LC Tracker.xlsx"),
        "notes": {p.name: _sha(p) for p in (real_root / "All Codes" / "Notes").glob("*.txt")},
        "formula": _sha(real_root / "All Codes" / "Math formula" / "formula.txt"),
        "root_files": sorted(p.name for p in real_root.iterdir()),
        "data_files": sorted(str(p.relative_to(data)) for p in data.rglob("*"))
                      if data.is_dir() else [],
        "session": _sha(data / "session.json"),
    }
    git = subprocess.run(["git", "status", "--porcelain"], cwd=str(real_root),
                         capture_output=True, text=True)
    snap["git_status"] = git.stdout
    return snap


class Sandbox:
    def __init__(self, real_root: Path):
        self.real = real_root
        self.tmp = Path(tempfile.mkdtemp(prefix="lcagent_selftest_"))
        self.root = self.tmp / "repo"
        self.data = self.root / "lcagent" / "data"      # same layout as the real repo
        self.pid = ""
        self._orig: dict = {}

    def build(self) -> None:
        r = self.root
        for d in ("All Codes/All LC 1 - 4017", "Code Dirs/All LC 1 - 4017",
                  "All Codes/Notes", "All Codes/Math formula"):
            (r / d).mkdir(parents=True)
        self.data.mkdir(parents=True)
        (r / "run.sh").write_text("#!/bin/bash\n", encoding="utf-8")
        # fetch_problem.py stand-in: always fails, like an unreachable LeetCode
        (r / "fetch_problem.py").write_text(
            "import sys\nprint('cannot reach leetcode')\nsys.exit(1)\n", encoding="utf-8")
        shutil.copy2(self.real / "LC Tracker.xlsx", r / "LC Tracker.xlsx")
        for n in ("imp DS.txt", "algo_name.txt"):
            shutil.copy2(self.real / "All Codes" / "Notes" / n, r / "All Codes" / "Notes" / n)
        shutil.copy2(self.real / "All Codes" / "Math formula" / "formula.txt",
                     r / "All Codes" / "Math formula" / "formula.txt")

        self._orig = {
            "root": paths._cached_root,
            "data": paths.agent_data_dir,
            "post": leetcode.post_json,
            "gp": providers_pkg.get_provider,
        }
        paths._cached_root = r
        paths.agent_data_dir = lambda: self.data
        os.environ["LCAGENT_ROOT"] = str(r)

        def offline(*a, **k):
            raise leetcode.OfflineError("selftest: network disabled")
        leetcode.post_json = offline

        # an id the copied tracker has not solved, so marking it is observable
        for n in range(3999, 3000, -1):
            row = tracker_io.read(n)
            if not row.solved and not row.topic:
                self.pid = str(n)
                break
        subprocess.run(["git", "init", "-q"], cwd=str(r), check=True)
        for k, v in (("user.email", "selftest@example.com"), ("user.name", "selftest")):
            subprocess.run(["git", "config", k, v], cwd=str(r), check=True)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "U5")

    def git(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(self.root), capture_output=True,
                              text=True)

    def restore(self) -> None:
        paths._cached_root = self._orig["root"]
        paths.agent_data_dir = self._orig["data"]
        leetcode.post_json = self._orig["post"]
        providers_pkg.get_provider = self._orig["gp"]
        os.environ.pop("LCAGENT_ROOT", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ── problem files at the sandbox root ──
    def put(self, sol: str | None = GOOD, read: str = READ_OK, *, tests: bool = True) -> Context:
        pid = self.pid
        for f in self.root.iterdir():
            if f.is_file() and f.name[:len(pid)] == pid and f.name != "run.sh":
                f.unlink()
        if sol is not None:
            (self.root / f"{pid}.cpp").write_text(sol, encoding="utf-8")
        (self.root / f"{pid}_driver.cpp").write_text(
            DRIVER_TMPL.format(pid=pid, read=read), encoding="utf-8")
        if tests:
            (self.root / f"{pid}_input.txt").write_text(INPUT, encoding="utf-8")
            (self.root / f"{pid}_expected.txt").write_text(EXPECTED, encoding="utf-8")
        ctx = Context.for_problem(pid)
        ctx.problem = dict(PROBLEM, id=pid)
        return ctx

    def sol(self) -> str:
        return (self.root / f"{self.pid}.cpp").read_text(encoding="utf-8")

    def use_provider(self, p: Provider) -> Provider:
        """Route every agent's `get_provider()` to `p`."""
        from .agents import (classifier, debugger, driver_repair, improve, notes,
                             scorer, solver)
        for m in (classifier, debugger, driver_repair, improve, notes, scorer, solver):
            m.get_provider = lambda p=p: p
        providers_pkg.get_provider = lambda p=p: p
        return p


def _quiet():
    return contextlib.redirect_stdout(io.StringIO())


# ─── per-agent checks ────────────────────────────────────────────────────────
# Each takes (rec, sb) and drives one agent for real. Order matters only where
# stated: later agents may rely on state an earlier one legitimately created.

def t_verifier(rec: Recorder, sb: Sandbox) -> None:
    from .agents.verifier import VerifierAgent
    ag = VerifierAgent()

    def run(sol, **kw):
        ctx = sb.put(sol)
        return ctx, ag.run(ctx, **kw)

    ctx, r = run(GOOD)
    rec.check(r.ok and r.data["status"] == "OK", "correct solution -> OK")
    rec.eq((r.data["passed"], r.data["total"]), (3, 3), "reports 3/3 cases")
    rec.check(ctx.report is not None and ctx.solved, "writes the report onto the context")

    ctx, r = run(WRONG)
    rec.check(not r.ok and r.data["status"] == "WRONG_ANSWER", "wrong answer -> WRONG_ANSWER")
    rec.eq(r.data["passed"], 0, "wrong solution passes 0 cases")
    f = ctx.report.failures()
    rec.check(f and f[0].expected == "3" and f[0].actual == "-1",
              "failure carries expected and actual", str(f[:1]))
    rec.check(f and f[0].stdin_block.strip() == "1 2",
              "failure carries that case's input (from stderr)", repr(f[0].stdin_block if f else ""))

    ctx, r = run(PARTIAL)
    rec.check(r.data["status"] == "WRONG_ANSWER" and (r.data["passed"], r.data["total"]) == (2, 3),
              "one bad case -> 2/3, not all-or-nothing", str(r.data))

    ctx, r = run(NO_COMPILE)
    rec.check(not r.ok and r.data["status"] == "COMPILE_ERROR", "syntax error -> COMPILE_ERROR")
    rec.check(ctx.report.compile_result and ctx.report.compile_result.first_error(),
              "compile error text is captured")

    ctx, r = run(CRASH)
    rec.check(r.data["status"] == "RUNTIME_ERROR", "abort() -> RUNTIME_ERROR", str(r.data))

    ctx, r = run(SLOW, timeout=1.0)
    rec.check(r.data["status"] == "TIMEOUT", "infinite loop -> TIMEOUT", str(r.data))

    ctx = sb.put(GOOD, tests=False)
    r = ag.run(ctx)
    rec.check(not r.ok and r.data["status"] == "MISSING_FILES", "no test files -> MISSING_FILES")

    # trailing whitespace in expected must not cause a false failure
    ctx = sb.put(GOOD)
    (sb.root / f"{sb.pid}_expected.txt").write_text("3  \n7\n30 \n", encoding="utf-8")
    rec.check(ag.run(ctx).ok, "trailing whitespace is ignored")

    # a program that prints too few lines must fail, not silently pass
    ctx = sb.put(GOOD.replace("return a + b;", "return a + b;"))
    (sb.root / f"{sb.pid}_expected.txt").write_text(EXPECTED + "99\n", encoding="utf-8")
    r = ag.run(ctx)
    rec.check(not r.ok and (r.data["passed"], r.data["total"]) == (3, 4),
              "missing output line counts as a failed case", str(r.data))
    sb.put(GOOD)


def t_statement(rec: Recorder, sb: Sandbox) -> None:
    from .agents.statement import StatementAgent, parse_sections
    ag = StatementAgent()
    ctx = sb.put(GOOD)
    r = ag.run(ctx)
    rec.check(r.ok, "renders from supplied metadata", r.message)
    text = ctx.paths.problem.read_text(encoding="utf-8") if ctx.paths.problem.is_file() else ""
    rec.check(ctx.paths.problem.is_file(), "writes <id>_problem.txt beside the code")
    rec.check("Add Two Fixture" in text and "Easy" in text, "title and difficulty present")
    rec.eq((r.data.get("examples"), r.data.get("constraints")), (2, 2),
           "counts 2 examples and 2 constraints")
    rec.check("Expected : 3" in text and "Expected : 7" in text, "expected outputs rendered")
    rec.check("-100 <= a, b <= 100" in text, "constraint keeps its minus sign and unescapes HTML")
    rec.check("int add(int a, int b);" in text, "method signature extracted from the snippet")
    rec.check("FOLLOW UP" in text, "follow-up section present")
    rec.check("Think about the plus operator" not in text, "hints hidden by default (spoilers)")

    ag.run(ctx, brief=False)
    rec.check("Think about the plus operator" in ctx.paths.problem.read_text(encoding="utf-8"),
              "hints included with brief=False")

    ctx.problem = dict(PROBLEM, id=sb.pid, locked=True)
    r = ag.run(ctx)
    rec.check(r.ok and "PREMIUM" in r.message, "premium problem is flagged, not crashed on", r.message)

    sec = parse_sections("<p>desc</p><p><strong>Constraints:</strong></p><ul><li>-5 &lt;= x</li></ul>")
    rec.eq(sec["constraints"], ["-5 <= x"], "parse_sections: negative bound survives")

    ctx2 = Context.for_problem(sb.pid)          # no metadata, no cache, no network
    r = ag.run(ctx2)
    rec.check(not r.ok, "offline with nothing cached fails cleanly", r.message)


def t_scorer(rec: Recorder, sb: Sandbox) -> None:
    from .agents.scorer import ScorerAgent
    from .agents.verifier import VerifierAgent
    ag, ver = ScorerAgent(), VerifierAgent()
    sb.use_provider(FakeProvider(usable=False))

    r = ag.run(Context.for_problem(sb.pid))
    rec.check(not r.ok, "refuses to score before anything was verified")

    ctx = sb.put(GOOD); ver.run(ctx)
    r = ag.run(ctx)
    good_total = r.data["card"]["total"] if r.ok else -1
    rec.check(r.ok and good_total >= 90, "correct solution scores A-range with no model", r.message)
    rec.check(r.data["card"]["degraded"], "no provider -> card marked degraded")
    rec.check(abs(sum(c["max_points"] for c in ctx.score["components"]) - 100) < 1,
              "degraded card is redistributed to 100 points")
    rec.check((paths.scores_dir() / f"{sb.pid}_score.json").is_file(), "score card written to disk")

    ctx = sb.put(PARTIAL); ver.run(ctx)
    part = ag.run(ctx).data["card"]["total"]
    ctx = sb.put(WRONG); ver.run(ctx)
    wrong = ag.run(ctx).data["card"]["total"]
    rec.check(good_total > part > wrong >= 0,
              "ordering: correct > partially correct > wrong", f"{good_total} / {part} / {wrong}")
    ctx = sb.put(NO_COMPILE); ver.run(ctx)
    rec.eq(ag.run(ctx).data["card"]["total"], 0.0, "compile error scores 0")

    # with the model: judged components appear, and the "better approach" is kept
    (sb.root / "All Codes" / "All LC 1 - 4017" / f"{sb.pid}.cpp").write_text(GOOD, encoding="utf-8")
    ctx = sb.put(GOOD); ver.run(ctx)
    fake = sb.use_provider(FakeProvider([JUDGE_JSON]))
    r = ag.run(ctx)
    card = r.data["card"]
    names = [c["name"] for c in card["components"]]
    rec.check(set(names) == {"correctness", "efficiency", "complexity", "readability"},
              "model adds complexity + readability components", str(names))
    rec.check(not card["degraded"] and 90 <= card["total"] <= 100, "full card is not degraded",
              str(card["total"]))
    rec.check(card["better"] and card["better"]["approach"] == "Bit tricks",
              "better-approach verdict is carried into the card")
    rec.check(any(c["judged_by"] == "fake-model" for c in card["components"]),
              "judged components name the model that judged them")
    rec.check(GOOD.strip()[:40] in fake.calls[0]["prompt"], "the solution is sent to the model")

    sb.use_provider(FakeProvider(["```json\n" + JUDGE_JSON + "\n```"]))
    rec.check(not ag.run(ctx).data["card"]["degraded"], "JSON wrapped in a code fence still parses")

    sb.use_provider(FakeProvider(["not json at all"]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data["card"]["degraded"], "unparseable model reply degrades, not crashes")
    sb.use_provider(FakeProvider([ProviderError("rate limited")]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data["card"]["degraded"], "provider error degrades, not crashes")

    ctx = sb.put(WRONG); ver.run(ctx)
    fake = sb.use_provider(FakeProvider([JUDGE_JSON]))
    ag.run(ctx)
    rec.eq(len(fake.calls), 0, "no model call is spent on a solution that fails its tests")
    (sb.root / "All Codes" / "All LC 1 - 4017" / f"{sb.pid}.cpp").unlink()


def t_classifier(rec: Recorder, sb: Sandbox) -> None:
    from .agents.classifier import ClassifierAgent
    ag = ClassifierAgent()
    vocab = tracker_io.vocabulary(minimum=2)
    rec.check(len(vocab) > 5, "sandbox tracker offers a topic vocabulary", str(len(vocab)))
    topic = vocab[0]

    sb.use_provider(FakeProvider(usable=False))
    ctx = sb.put(GOOD); ctx.problem = dict(PROBLEM, tags=[topic.lower()])
    r = ag.run(ctx)
    rec.check(r.ok and r.data["topic"] == topic and r.data["source"] == "tags",
              "no model: LeetCode tag is mapped onto the sheet's own spelling", str(r.data))
    rec.eq(ctx.topic, topic, "topic stored on the context")

    ctx = sb.put(GOOD); ctx.problem = dict(PROBLEM, tags=[])
    rec.check(not ag.run(ctx).ok, "no tags and no model -> fails rather than guessing")

    fake = sb.use_provider(FakeProvider([vocab[1]]))
    ctx = sb.put(GOOD); ctx.problem = dict(PROBLEM, tags=["Math"])
    r = ag.run(ctx)
    rec.check(r.ok and r.data["topic"] == vocab[1] and r.data["source"] == "model",
              "model picks a label from the list", str(r.data))
    rec.check(vocab[0] in fake.calls[0]["prompt"], "the vocabulary is sent to the model")

    sb.use_provider(FakeProvider([vocab[1].upper()]))
    rec.eq(ag.run(ctx).data["topic"], vocab[1], "case-insensitive match maps back to the sheet's spelling")

    sb.use_provider(FakeProvider(["A Brand New Invented Topic"]))
    r = ag.run(ctx)
    rec.check(r.data.get("topic") != "A Brand New Invented Topic",
              "an invented label is never accepted", str(r.data))
    sb.use_provider(FakeProvider([ProviderError("down")]))
    rec.check(ag.run(ctx).ok, "provider error falls back to the tag path")


def t_archiver(rec: Recorder, sb: Sandbox) -> None:
    from .agents.archiver import ArchiverAgent
    from .agents.verifier import VerifierAgent
    ag, ver = ArchiverAgent(), VerifierAgent()
    pid = sb.pid
    dest, flat = paths.code_dirs() / pid, paths.all_codes() / f"{pid}.cpp"

    ctx = sb.put(WRONG); ver.run(ctx)
    r = ag.run(ctx)
    rec.check(not r.ok and not dest.exists() and not flat.exists(),
              "refuses to archive a failing solution, and writes nothing")

    ctx = sb.put(GOOD); ver.run(ctx)
    (sb.root / f"{pid}_debug.txt").write_text("1\n1 2\n", encoding="utf-8")
    (sb.root / f"{pid}_problem.txt").write_text("statement", encoding="utf-8")
    r = ag.run(ctx)
    rec.check(r.ok, "archives a passing solution", r.message)
    have = sorted(p.name for p in dest.iterdir()) if dest.is_dir() else []
    rec.eq(have, sorted([f"{pid}.cpp", f"{pid}_driver.cpp", f"{pid}_input.txt",
                         f"{pid}_expected.txt", f"{pid}_problem.txt"]),
           "Code Dirs holds the five expected files")
    rec.check(f"{pid}_debug.txt" not in have, "_debug.txt is never archived")
    rec.eq(flat.read_text(encoding="utf-8") if flat.is_file() else None, GOOD,
           "All Codes/<id>.cpp is the solution, byte for byte")

    r = ag.run(ctx)
    rec.check(not r.ok and "already archived" in r.message, "second archive is refused")
    (dest / f"{pid}.cpp").write_text("tampered", encoding="utf-8")
    r = ag.run(ctx, overwrite=True)
    rec.check(r.ok and (dest / f"{pid}.cpp").read_text(encoding="utf-8") == GOOD,
              "overwrite=True replaces it", r.message)

    flat.unlink()
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("completed_partial") and flat.is_file(),
              "half-present archive is completed, not refused", r.message)

    (sb.root / f"{pid}_problem.txt").unlink()
    r = ag.run(ctx, overwrite=True)
    rec.check(r.ok, "the question file is optional: archives fine without _problem.txt", r.message)

    (sb.root / f"{pid}_driver.cpp").unlink()
    r = ag.run(ctx, overwrite=True)
    rec.check(not r.ok and "missing" in r.message, "missing driver -> refuses", r.message)
    sb.put(GOOD)


def t_tracker(rec: Recorder, sb: Sandbox) -> None:
    from .agents.tracker import TrackerAgent
    from .agents.verifier import VerifierAgent
    ag, ver = TrackerAgent(), VerifierAgent()
    pid = sb.pid
    before = tracker_io.read(pid)
    rec.check(not before.solved, "precondition: problem starts unsolved")
    topic = tracker_io.vocabulary(2)[0]

    ctx = sb.put(WRONG); ver.run(ctx)
    r = ag.run(ctx, topic=topic)
    rec.check(not r.ok and not tracker_io.read(pid).solved,
              "refuses to mark a failing solution solved, sheet unchanged")

    ctx = sb.put(GOOD); ver.run(ctx)
    r = ag.run(ctx, topic=topic)
    after = tracker_io.read(pid)
    rec.check(r.ok, "marks a passing solution", r.message)
    rec.check(after.solved and after.mark_a == "✅" and after.mark_b == "✅",
              "both mark columns get the tick", f"{after.mark_a} {after.mark_b}")
    rec.eq(after.topic, topic, "topic written")
    rec.check(Path(paths.agent_data_dir() / "tracker_backups").is_dir()
              and any((paths.agent_data_dir() / "tracker_backups").iterdir()),
              "a backup was taken before writing")
    rec.eq(tracker_io.locate(pid), (int(pid) % 1000 + 1, 13),
           "row/block arithmetic (id % 1000 + 1, block M-P for 3xxx)")

    r2 = ag.run(ctx, topic="Some Other Topic")
    rec.check(r2.ok and tracker_io.read(pid).topic == topic, "existing topic is not clobbered")
    ag.run(ctx, topic="Replacement Topic", overwrite_topic=True)
    rec.eq(tracker_io.read(pid).topic, "Replacement Topic", "overwrite_topic=True replaces it")

    # a ⭐ is the user's own annotation and must survive
    import openpyxl
    rr, cc = tracker_io.locate(pid)
    wb = openpyxl.load_workbook(paths.tracker_xlsx()); ws = wb["Sheet1"]
    ws.cell(rr, cc + 1).value = tracker_io.STAR
    wb.save(paths.tracker_xlsx()); wb.close()
    ag.run(ctx, topic=topic)
    rec.eq(tracker_io.read(pid).mark_a, tracker_io.STAR, "an existing ⭐ is never overwritten")
    rec.check(tracker_io.read(pid).mark_b == "✅", "the other column still gets the tick")


def t_committer(rec: Recorder, sb: Sandbox) -> None:
    from .agents.committer import CommitterAgent
    from .agents.verifier import VerifierAgent
    ag, ver = CommitterAgent(), VerifierAgent()
    sb.git("add", "-A"); sb.git("commit", "-q", "-m", "U5")     # clean baseline, latest = U5
    head = lambda: sb.git("rev-parse", "HEAD").stdout.strip()

    ctx = sb.put(GOOD); ver.run(ctx)
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("committed") is False and "clean" in r.message,
              "committed nothing when the tree is clean", r.message)

    sb.git("add", "-A"); sb.git("commit", "-q", "-m", "U5")
    (sb.root / "newfile.txt").write_text("x", encoding="utf-8")
    ctx = sb.put(WRONG); ver.run(ctx)
    h0 = head()
    rec.check(not ag.run(ctx).ok and head() == h0, "refuses to commit failing tests")

    (sb.root / "newfile.txt").write_text("x", encoding="utf-8")
    ctx = sb.put(GOOD); ver.run(ctx)
    r = ag.run(ctx, dry_run=True)
    rec.check(r.ok and r.data["commit_message"] == "U6" and head() == h0,
              "dry run proposes the next U<n> and commits nothing", str(r.data))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("committed") and sb.git("log", "-1", "--format=%s").stdout.strip() == "U6",
              "real commit lands as U6", r.message)
    rec.check(not sb.git("status", "--porcelain").stdout.strip(), "working tree is clean afterwards")

    (sb.root / "another.txt").write_text("y", encoding="utf-8")
    r = ag.run(ctx, message="custom message")
    rec.check(sb.git("log", "-1", "--format=%s").stdout.strip() == "custom message",
              "-m overrides the generated message", r.message)
    # numbering follows the most recent U commit, not the global max
    sb.git("commit", "-q", "--allow-empty", "-m", "U99")
    sb.git("commit", "-q", "--allow-empty", "-m", "U7")
    (sb.root / "third.txt").write_text("z", encoding="utf-8")
    r = ag.run(ctx, dry_run=True)
    rec.eq(r.data.get("commit_message"), "U8", "next number follows the latest U commit, not the max")


def t_fetcher(rec: Recorder, sb: Sandbox) -> None:
    from .agents.fetcher import FetcherAgent
    ag = FetcherAgent()
    pid = sb.pid
    arch = paths.code_dirs() / pid
    rec.check(arch.is_dir(), "precondition: archiver left an archive entry to scaffold from")

    for f in list(sb.root.glob(f"{pid}*")):
        f.unlink()
    ctx = Context.for_problem(pid)
    r = ag.run(ctx, offline=True)
    rec.check(r.ok and r.data.get("from_archive"), "scaffolds from the local archive offline", r.message)
    stub_text = sb.sol() if ctx.paths.solution.is_file() else ""
    rec.check("class Solution" in stub_text and "a + b" not in stub_text,
              "the solution is an EMPTY stub, not the archived answer", stub_text)
    rec.check(stub_text.startswith("// Link:"), "the // Link: line survives into the stub")
    for n in ("_driver.cpp", "_input.txt", "_expected.txt"):
        rec.check((sb.root / f"{pid}{n}").read_bytes() == (arch / f"{pid}{n}").read_bytes(),
                  f"{n} copied unchanged from the archive")
    rec.eq((sb.root / f"{pid}_debug.txt").read_text(encoding="utf-8") if ctx.paths.debug.is_file() else None,
           "1\n1 2\n", "_debug.txt holds just the first case")
    rec.check(ctx.paths.problem.is_file(), "the archived question file is copied too")
    st = verify(pid, root=sb.root).status
    rec.check(st not in (Status.COMPILE_ERROR, Status.MISSING_FILES),
              "the scaffold compiles and runs (an empty stub just gets wrong answers)", st.value)

    r = ag.run(ctx, offline=True)
    rec.check(r.ok and r.data.get("reused"), "already scaffolded -> reuses, changes nothing")

    # transactional guarantee: a failed refetch leaves work-in-progress untouched
    mine = "// my work in progress\n"
    ctx.paths.solution.write_text(mine, encoding="utf-8")
    shutil.move(str(arch), str(arch) + "_gone")
    r = ag.run(ctx, offline=True, force=True)
    rec.check(not r.ok and ctx.paths.solution.read_text(encoding="utf-8") == mine,
              "failed --force refetch leaves the solution byte-identical", r.message)
    r = ag.run(ctx, force=True, replace_previous=False)          # online path -> stub script fails
    rec.check(not r.ok and ctx.paths.solution.read_text(encoding="utf-8") == mine,
              "failed online fetch also rolls back", r.message)
    shutil.move(str(arch) + "_gone", str(arch))

    # only one problem at a time at the root; unarchived work is rescued
    other = "9100"
    (sb.root / f"{other}.cpp").write_text("class Solution { int precious(){ return 42; } };", encoding="utf-8")
    (sb.root / f"{other}_driver.cpp").write_text("int main(){}", encoding="utf-8")
    for f in list(sb.root.glob(f"{pid}*")):
        f.unlink()
    r = ag.run(Context.for_problem(pid), offline=True)
    rescued = paths.agent_data_dir() / "replaced" / f"{other}.cpp"
    rec.check(r.ok and not (sb.root / f"{other}.cpp").exists(),
              "the previous problem is cleared from the root", r.message)
    rec.check(rescued.is_file() and "precious" in rescued.read_text(encoding="utf-8"),
              "…but its unarchived solution is saved to data/replaced/ first")

    (sb.root / f"{pid}_driver.cpp").write_text(
        DRIVER_TMPL.format(pid=pid, read=READ_TODO) + "// TODO: another one\n", encoding="utf-8")
    rec.eq(ag.count_todos(Context.for_problem(pid)), 2, "count_todos counts unfilled TODO lines")
    sb.put(GOOD)


def t_driver_repair(rec: Recorder, sb: Sandbox) -> None:
    from .agents.driver_repair import DriverRepairAgent
    ag = DriverRepairAgent()
    pid = sb.pid
    good_driver = DRIVER_TMPL.format(pid=pid, read=READ_OK)

    ctx = sb.put(GOOD)
    fake = sb.use_provider(FakeProvider([fenced(good_driver)]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("changed") is False and not fake.calls,
              "no TODOs -> nothing to do, and no model call spent", r.message)

    ctx = sb.put(GOOD, read=READ_TODO)
    rec.check(verify(pid, root=sb.root).status is Status.WRONG_ANSWER,
              "precondition: the TODO driver really is broken")
    sb.use_provider(FakeProvider(usable=False))
    r = ag.run(ctx)
    rec.check(not r.ok, "no provider -> refuses")

    fake = sb.use_provider(FakeProvider([fenced(good_driver)]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("changed"), "repairs the TODO driver", r.message)
    rec.check(verify(pid, root=sb.root).all_passed, "the repaired driver makes the real tests pass")
    rec.check("TODO" in fake.calls[0]["prompt"] and GOOD.split("\n")[-3] in fake.calls[0]["prompt"],
              "prompt carries the TODO lines and the solution")
    rec.check(ctx.report is None, "stale verdict is cleared after the driver changes")

    ctx = sb.put(GOOD, read=READ_TODO)
    before = (sb.root / f"{pid}_driver.cpp").read_bytes()
    sb.use_provider(FakeProvider([fenced("int main() { this does not compile }")]))
    r = ag.run(ctx)
    rec.check(not r.ok and (sb.root / f"{pid}_driver.cpp").read_bytes() == before,
              "a driver that does not compile is rejected; the file is untouched", r.message)

    fake = sb.use_provider(FakeProvider([fenced("int main() { broken }"), fenced(good_driver)]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("attempts") == 2 and "IT FAILED" in fake.calls[1]["prompt"],
              "a bad first attempt is retried with the compiler error fed back", r.message)

    ctx = sb.put(STUB, read=READ_TODO)                    # empty stub: held to compiling only
    sb.use_provider(FakeProvider([fenced(good_driver)]))
    r = ag.run(ctx)
    rec.check(r.ok, "with an empty stub the driver is only required to compile", r.message)
    sb.put(GOOD)


def t_solver(rec: Recorder, sb: Sandbox) -> None:
    from .agents.solver import SolverAgent
    ag = SolverAgent()
    pid = sb.pid

    ctx = sb.put(GOOD)
    fake = sb.use_provider(FakeProvider([fenced(WRONG)]))
    r = ag.run(ctx)
    rec.check(not r.ok and not fake.calls and sb.sol() == GOOD,
              "refuses to overwrite an existing solution without force; no model call")

    ctx = sb.put(STUB)
    sb.use_provider(FakeProvider(usable=False))
    rec.check(not ag.run(ctx).ok and sb.sol() == STUB, "no provider -> refuses, stub untouched")

    ctx = sb.put(STUB)
    ctx.paths.problem.unlink(missing_ok=True)
    sb.use_provider(FakeProvider([fenced(GOOD)]))
    rec.check(not ag.run(ctx).ok, "no problem statement -> refuses")

    ctx = sb.put(STUB)
    ctx.paths.problem.write_text("Add two integers a and b.", encoding="utf-8")
    fake = sb.use_provider(FakeProvider([fenced(GOOD)]))
    r = ag.run(ctx)
    rec.check(r.ok, "fills an empty stub", r.message)
    rec.check(verify(pid, root=sb.root).all_passed, "the written solution passes the real tests")
    rec.check(sb.sol().startswith("// Link:"), "the // Link: header is preserved")
    rec.check("Add two integers" in fake.calls[0]["prompt"], "the statement is in the prompt")
    rec.check(ctx.report is None and ctx.score is None, "stale report and score are cleared")

    ctx = sb.put(STUB)
    ctx.paths.problem.write_text("Add two integers a and b.", encoding="utf-8")
    fake = sb.use_provider(FakeProvider([fenced(WRONG), fenced(GOOD)]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("attempts") == 2, "wrong first answer is retried", r.message)
    rec.check("IT FAILED" in fake.calls[1]["prompt"] and "expected" in fake.calls[1]["prompt"],
          "the failing case is fed back into the retry prompt")

    ctx = sb.put(STUB)
    ctx.paths.problem.write_text("Add two integers a and b.", encoding="utf-8")
    sb.use_provider(FakeProvider([fenced(WRONG)]))
    r = ag.run(ctx)
    rec.check(not r.ok and sb.sol() == STUB,
              "a solution that never passes is NOT written; the stub is untouched", r.message)

    ctx = sb.put(PARTIAL)
    ctx.paths.problem.write_text("Add two integers a and b.", encoding="utf-8")
    sb.use_provider(FakeProvider([fenced(GOOD)]))
    r = ag.run(ctx, force=True)
    bak = paths.agent_data_dir() / "replaced" / f"{pid}_before_solve.cpp"
    rec.check(r.ok and bak.is_file() and bak.read_text(encoding="utf-8") == PARTIAL,
              "force=True replaces existing work but backs it up first", r.message)
    sb.put(GOOD)


def t_debugger(rec: Recorder, sb: Sandbox) -> None:
    from .agents.debugger import DebuggerAgent
    from .agents.verifier import VerifierAgent
    ag, ver = DebuggerAgent(), VerifierAgent()
    pid = sb.pid

    r = ag.run(Context.for_problem(pid))
    rec.check(not r.ok, "refuses when nothing has been verified")

    ctx = sb.put(GOOD); ver.run(ctx)
    fake = sb.use_provider(FakeProvider([fenced(GOOD)]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("changed") is False and not fake.calls,
          "already passing -> nothing to debug, no model call")

    ctx = sb.put(WRONG); ver.run(ctx)
    sb.use_provider(FakeProvider(usable=False))
    rec.check(not ag.run(ctx).ok, "no provider -> refuses")

    fake = sb.use_provider(FakeProvider([fenced(GOOD)]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("changed"), "fixes a wrong-answer solution", r.message)
    p = fake.calls[0]["prompt"]
    rec.check("expected : 3" in p and "got      : -1" in p and "input    : 1 2" in p,
              "the prompt shows expected/actual/input for the failing case", p[-500:])
    rec.check(verify(pid, root=sb.root).all_passed, "the patched solution passes")
    bak = paths.agent_data_dir() / "replaced" / f"{pid}_before_debug.cpp"
    rec.check(bak.is_file() and bak.read_text(encoding="utf-8") == WRONG, "the broken version is backed up")
    rec.check(ctx.report is None, "stale verdict cleared")

    ctx = sb.put(NO_COMPILE); ver.run(ctx)
    fake = sb.use_provider(FakeProvider([fenced(GOOD)]))
    ag.run(ctx)
    rec.check("does not compile" in fake.calls[0]["prompt"] and "error" in fake.calls[0]["prompt"].lower(),
              "compile errors are described to the model")

    ctx = sb.put(SLOW); ver.run(ctx, timeout=1.0)
    fake = sb.use_provider(FakeProvider([fenced(GOOD)]))
    ag.run(ctx)
    rec.check("times out" in fake.calls[0]["prompt"], "timeouts are described as an algorithm problem")

    ctx = sb.put(WRONG); ver.run(ctx)
    sb.use_provider(FakeProvider([fenced(WRONG)]))
    r = ag.run(ctx, max_attempts=2)
    rec.check(not r.ok and sb.sol() == WRONG, "a 'fix' that still fails is not installed", r.message)
    fake = sb.use_provider(FakeProvider([fenced(WRONG), fenced(WRONG), fenced(WRONG), fenced(WRONG)]))
    ag.run(ctx, max_attempts=2)
    rec.check(len(fake.calls) == 2, "max_attempts caps the retry loop", f"{len(fake.calls)} calls")
    sb.put(GOOD)


def t_improver(rec: Recorder, sb: Sandbox) -> None:
    from .agents.improve import ImproverAgent
    ag = ImproverAgent()
    pid = sb.pid
    better = {"approach": "Bit tricks", "time": "O(1)", "why": "cheaper"}
    alt = GOOD.replace("a + b", "b + a")

    ctx = sb.put(GOOD)
    rec.check(not ag.run(ctx).ok, "refuses before anything is scored")
    ctx.score = {"components": []}
    rec.check(not ag.run(ctx).ok, "refuses when the scorer found no better approach")

    ctx.score = {"better": better}
    sb.use_provider(FakeProvider(usable=False))
    rec.check(not ag.run(ctx).ok, "no provider -> refuses")

    fake = sb.use_provider(FakeProvider([fenced(alt)]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data["installed"], "a verified candidate is installed", r.message)
    rec.check("b + a" in sb.sol() and sb.sol().startswith("// Link:"),
              "solution replaced, // Link: kept")
    rec.check("Suggested improvement" in sb.sol(), "installed code is labelled as a suggestion")
    bak = paths.agent_data_dir() / "replaced" / f"{pid}_before_improve.cpp"
    rec.check(bak.is_file() and bak.read_text(encoding="utf-8") == GOOD, "the previous solution is backed up")
    rec.check(ctx.report is None and ctx.score is None, "stale report/score cleared")
    rec.check("Bit tricks" in fake.calls[0]["prompt"], "the approach to implement is in the prompt")

    for label, bad in (("wrong answers", WRONG), ("does not compile", NO_COMPILE)):
        ctx = sb.put(GOOD); ctx.score = {"better": better}
        sb.use_provider(FakeProvider([fenced(bad)]))
        r = ag.run(ctx)
        rec.check(r.ok and not r.data["installed"] and sb.sol() == GOOD,
                  f"candidate that {label} is NOT installed; the solution is untouched", r.message)
        rec.check("VERIFICATION FAILED" in r.message, f"…and the failure is reported ({label})")

    ctx = sb.put(GOOD); ctx.score = {"better": better}
    sb.use_provider(FakeProvider(["I cannot help with that."]))
    rec.check(not ag.run(ctx).ok and sb.sol() == GOOD, "a reply with no code is rejected")

    ctx = sb.put(GOOD); ctx.score = {"better": better}
    sb.use_provider(FakeProvider([fenced(alt)]))
    r = ag.run(ctx, write_to_solution=False)
    rec.check(r.ok and not r.data["installed"] and sb.sol() == GOOD and Path(r.data["candidate"]).is_file(),
              "write_to_solution=False keeps the candidate aside")
    sb.put(GOOD)


def t_notes(rec: Recorder, sb: Sandbox) -> None:
    from .agents.notes import NotesAgent
    ag = NotesAgent()
    ds = notes_io.TARGETS["ds"]
    ctx = sb.put(GOOD)
    reply = (f"FILE: ds\nTITLE: zqxj sentinel container trick (LC {sb.pid})\nBODY:\n"
             "Reach for zqxj when a fixture needs a value.\n    int zqxj = 0;\n")

    sb.use_provider(FakeProvider(usable=False))
    rec.check(not ag.run(ctx).ok, "no provider -> refuses")
    sb.use_provider(FakeProvider([reply]))
    rec.check(not ag.run(ctx, target="bogus").ok, "unknown target -> refuses")
    rec.check(not ag.run(Context.for_problem("1")).ok, "no solution file -> refuses")

    h0 = _sha(ds.path)
    sb.use_provider(FakeProvider(["NONE"]))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("wrote") is False and _sha(ds.path) == h0,
              "'nothing worth noting' writes nothing", r.message)

    sb.use_provider(FakeProvider([reply]))
    r = ag.run(ctx, dry_run=True)
    rec.check(r.ok and r.data.get("wrote") is False and _sha(ds.path) == h0 and "zqxj" in r.data["preview"],
              "dry run previews the entry without touching the file", r.message)

    n0 = len(notes_io.entries(ds))
    r = ag.run(ctx)
    rec.check(r.ok and r.data.get("wrote"), "writes a new entry", r.message)
    rec.eq(len(notes_io.entries(ds)), n0 + 1, "exactly one entry was added")
    rec.check("zqxj" in ds.path.read_text(encoding="utf-8"), "entry text is in the file")
    rec.check(Path(r.data["backup"]).is_file() and _sha(Path(r.data["backup"])) == h0,
              "a backup of the previous file was taken")

    h1 = _sha(ds.path)
    r = ag.run(ctx)
    rec.check(not r.ok and _sha(ds.path) == h1, "the same entry again is caught as a duplicate", r.message)

    sb.use_provider(FakeProvider(["```\n" + reply + "\n```"]))
    rec.check(ag.run(ctx, dry_run=True, force=True).ok, "a reply wrapped in a code fence still parses")

    a0 = len(notes_io.entries(notes_io.TARGETS["algo"]))
    sb.use_provider(FakeProvider([f"FILE: algo\nTITLE: Zqxj's fixture algorithm (LC {sb.pid})"]))
    r = ag.run(ctx)
    rec.check(r.ok and len(notes_io.entries(notes_io.TARGETS["algo"])) == a0 + 1,
              "algo entries are a title only", r.message)


def t_reporter(rec: Recorder, sb: Sandbox) -> None:
    from .agents.reporter import ReporterAgent
    ag = ReporterAgent()
    s = tracker_io.stats()
    r = ag.run(None)
    rec.check(r.ok, "reads the tracker", r.message)
    rec.eq(r.data["count"], len(s["solved"]), "solved count equals the tracker's own count")
    rec.eq(sum(r.data["per_block"].values()), r.data["count"], "per-block counts add up to the total")
    rec.check(all(p in s["solved"] for p, _, _ in r.data["starred"]), "every starred id is a solved id")
    top = max(s["solved"])
    rec.check(all(b <= top and a >= 1 and n == b - a + 1 for a, b, n in r.data["gaps"]),
              "gaps are consistent and bounded by the highest solved id")
    rec.check(0 not in s["solved"], "problem 0 (the '0000' label row) is not counted")

    # marking one more problem must move the count by exactly one
    from .agents.tracker import TrackerAgent
    from .agents.verifier import VerifierAgent
    pid = str(int(sb.pid) - 1)
    if not tracker_io.read(pid).solved:
        ctx = Context.for_problem(pid)
        (sb.root / f"{pid}.cpp").write_text(GOOD, encoding="utf-8")
        (sb.root / f"{pid}_driver.cpp").write_text(DRIVER_TMPL.format(pid=pid, read=READ_OK), encoding="utf-8")
        (sb.root / f"{pid}_input.txt").write_text(INPUT, encoding="utf-8")
        (sb.root / f"{pid}_expected.txt").write_text(EXPECTED, encoding="utf-8")
        VerifierAgent().run(ctx)
        TrackerAgent().run(ctx, topic="Selftest")
        rec.eq(ag.run(None).data["count"], len(s["solved"]) + 1, "marking one problem raises the count by exactly 1")

    rec.check(ag.run(None, limit=1).ok and len(ag.run(None, limit=1).data["gaps"]) <= 1, "limit is honoured")
    saved = tracker_io.paths.tracker_xlsx
    tracker_io.paths.tracker_xlsx = lambda: sb.root / "does_not_exist.xlsx"
    try:
        r = ag.run(None)
    finally:
        tracker_io.paths.tracker_xlsx = saved
    rec.check(not r.ok, "a missing tracker fails cleanly instead of raising", r.message)
    for f in list(sb.root.glob(f"{pid}*")):
        f.unlink()


def t_master(rec: Recorder, sb: Sandbox) -> None:
    from .agents import master as M
    from .agents.base import Agent
    pid = sb.pid

    mas = M.MasterAgent()
    specialists = [mas.fetcher, mas.statement, mas.repairer, mas.verifier, mas.solver,
                   mas.debugger, mas.scorer, mas.improver, mas.classifier, mas.archiver,
                   mas.tracker, mas.committer, mas.notes, mas.reporter]
    everyone = specialists + [mas]
    rec.eq(len(everyone), 15, "the roster is fifteen agents")
    rec.eq(len({a.name for a in everyone}), 15, "every agent has a unique name")
    rec.check(all(isinstance(a, Agent) and a.role for a in everyone), "every agent has a role")
    rec.eq({a.name for a in everyone if a.requires_llm},
           {"driver-repair", "solver", "debugger", "improver", "notes"},
           "exactly the five model agents declare requires_llm")

    def cmd(m, line):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.dispatch(line)
        return buf.getvalue()

    rec.check("unknown command" in cmd(mas, "frobnicate"), "unknown command is reported, not raised")
    for c in ("help", "roster", "menu", "status"):
        try:
            cmd(mas, c)
            rec.check(True, f"`{c}` runs without an exception")
        except Exception as e:                                  # noqa: BLE001
            rec.check(False, f"`{c}` runs without an exception", repr(e))

    # run -> score, on a passing solution
    sb.use_provider(FakeProvider(usable=False))
    sb.put(GOOD)
    out = cmd(mas, f"run {pid}")
    rec.check(mas.ctx and mas.ctx.pid == pid and mas.ctx.report and mas.ctx.report.all_passed,
              "`run <id>` loads the problem and verifies it", out[-200:])
    rec.check(mas.ctx.score is not None, "a passing run flows on into scoring")

    # session persistence and exit codes
    mas2 = M.MasterAgent()
    with _quiet():
        code = mas2.one_shot(["run"])
    rec.check(mas2.ctx and mas2.ctx.pid == pid, "a new session resumes on the previous problem")
    rec.eq(code, 0, "one_shot exit code 0 when tests pass")
    sb.put(WRONG)
    with _quiet():
        code = M.MasterAgent().one_shot(["run"])
    rec.eq(code, 1, "one_shot exit code 1 when tests fail")

    # finish must not archive or record a failing solution
    nfin = len(list((paths.code_dirs()).glob("*")))
    tr0 = tracker_io.read(pid).solved
    cmd(mas, "finish")
    rec.check(len(list(paths.code_dirs().glob("*"))) == nfin and tracker_io.read(pid).solved == tr0,
              "`finish` on a failing solution archives and records nothing")

    # end to end: finish -> new (from archive) -> solve -> run -> finish --overwrite
    for f in (paths.code_dirs() / pid, paths.all_codes() / f"{pid}.cpp"):
        shutil.rmtree(f, ignore_errors=True) if f.is_dir() else f.unlink(missing_ok=True)
    sb.put(GOOD)
    sb.git("add", "-A"); sb.git("commit", "-q", "-m", "U5")
    log0 = sb.git("log", "--oneline").stdout
    out = cmd(mas, f"finish {pid}")
    rec.check((paths.code_dirs() / pid / f"{pid}.cpp").is_file() and (paths.all_codes() / f"{pid}.cpp").is_file(),
              "`finish` archives a passing solution", out[-300:])
    rec.check(tracker_io.read(pid).solved, "`finish` marks it solved in the tracker")
    rec.eq(sb.git("log", "--oneline").stdout, log0, "`finish` without --commit does not commit")

    for f in list(sb.root.glob(f"{pid}*")):
        f.unlink()
    cmd(mas, f"new {pid} --offline")
    rec.check(mas.ctx.paths.solution.is_file() and "a + b" not in sb.sol(),
              "`new --offline` scaffolds an empty stub from the archive")
    mas.ctx.paths.problem.write_text("Add two integers a and b.", encoding="utf-8")
    sb.use_provider(FakeProvider([fenced(GOOD)]))
    mas = M.MasterAgent(); mas.ctx = Context.for_problem(pid)
    cmd(mas, "solve")
    rec.check(sb.sol().count("a + b") == 1, "`solve` writes the solution")
    cmd(mas, "run")
    rec.check(mas.ctx.report and mas.ctx.report.all_passed, "the solved problem passes `run`")
    cmd(mas, "finish --overwrite")
    rec.check(tracker_io.read(pid).solved, "full workflow new -> solve -> run -> finish completes")


# ─── driver ──────────────────────────────────────────────────────────────────

# Order matters where noted in comments: archiver -> tracker/fetcher rely on the
# archive entry, and the reporter/master read the tracker copy the others wrote.
SUITES = [
    ("verifier", t_verifier), ("statement", t_statement), ("scorer", t_scorer),
    ("classifier", t_classifier), ("archiver", t_archiver), ("tracker", t_tracker),
    ("committer", t_committer), ("fetcher", t_fetcher), ("driver-repair", t_driver_repair),
    ("solver", t_solver), ("debugger", t_debugger), ("improver", t_improver),
    ("notes", t_notes), ("reporter", t_reporter), ("master", t_master),
]
# fetcher needs the archive the archiver test leaves behind
_NEEDS = {"fetcher": ["archiver"], "tracker": [], "reporter": []}


def main(argv: list[str]) -> int:
    verbose = "-v" in argv or "--verbose" in argv
    wanted = [a for a in argv if not a.startswith("-")]
    names = [n for n, _ in SUITES]
    unknown = [w for w in wanted if w not in names]
    if unknown:
        print(f"unknown agent(s): {', '.join(unknown)}\nchoose from: {', '.join(names)}")
        return 2
    run: list[str] = []
    for n in (wanted or names):
        for dep in _NEEDS.get(n, []):
            if dep not in run and dep not in wanted and wanted:
                run.append(dep)          # run silently-needed setup first
        if n not in run:
            run.append(n)
    silent = {d for w in wanted for d in _NEEDS.get(w, []) if d not in wanted}

    real_root = paths.repo_root()
    before = _real_state(real_root)
    sb = Sandbox(real_root)
    rec = Recorder(verbose)
    print(f"selftest: sandbox at {sb.tmp}")
    try:
        sb.build()
        print(f"selftest: using problem id {sb.pid}; model = scripted fake; network disabled")
        for name, fn in SUITES:
            if name not in run:
                continue
            rec.section(name)
            try:
                fn(rec, sb)
            except Exception as e:                              # noqa: BLE001
                rec.crashed(e)
            if name in silent:
                rec.results.pop(name, None)
        rec.section("isolation")
        after = _real_state(real_root)
        for k in before:
            rec.check(before[k] == after[k], f"real {k} unchanged by the test run",
                      f"before: {before[k]!r}\nafter:  {after[k]!r}")
    finally:
        sb.restore()
    return rec.report()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
