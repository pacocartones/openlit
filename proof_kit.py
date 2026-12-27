"""The checks of one proof part, run by proof-go.yml, proof-py.yml or proof-ts.yml inside a fork's CI, never on this PC.

    python3 proof_kit.py alone | suite-red | suite-green | cases      (working directory: the clone under test)

alone        red, green, revert (and mutation) in turn: the new test alone, REPEAT times each. A run counts as «fail» only
             if a test ran, failed and the output matches REASON; as «pass» only if a test ran and none failed. A
             selector that matches nothing, a cached Go result or a broken import is neither, and the leg is not ok.
             The revert must have the tree of the red, or fail on the same tests. The green must run as many tests as the
             red. Before any run, legs_problem() refuses legs that are not of one piece.
suite-<leg>  the repository's own command, once: it must fail on red, for REASON, and pass on green.
cases        the hunter's file on the base and on the green. It prints one «case<TAB>result» line per case. It is not ok
             when each case stops on the same error on both sides: then the file, not the code, is what failed.

REASON is looked for in evidence(): not in the names of the tests, nor in the source that a runner prints round a failure.
Each leg is checked out by sha, cleaned (ignored files stay) and set up again with SETUP, which must leave the commit and
the files of the change as they are. Every result is a line «PROOF {json}» in the log, which scripts/fork_proof.py reads,
and a row in the run's summary. Exit 1 when one is not ok.
"""
import json
import os
import re
import shutil
import subprocess
import sys

ANSI = re.compile(r"\x1b\[[0-9;]*m")
NAMES = {"go": r"^\s*--- FAIL: (\S+)", "py": r"^(?:FAILED|ERROR) (\S+::\S+)",
         "ts": r"^\s*(?:FAIL|✖|●)\s+(.+?)(?:\s+\(?[\d.]+ ?ms\)?)?$"}
NOISE = {  # lines, or the start of a line, that name a test or quote source
    "go": r"^[ \t]*(?:=== |--- |Test:\s).*",
    "py": r"^(?:>| {4}|::|_+ ).*|^(?:FAILED|ERROR) .*?(?: - |$)|^\S+::.*(?:PASSED|FAILED|ERROR).*",
    "ts": r"^[ \t]*(?:FAIL|PASS|[✓✔✖×✕●○❯↓])\s.*|^[ \t]*>?[ \t]*\d*[ \t]*\|.*|^(?:::|std(?:out|err) \| ).*"
          r"|^[ \t]*(?:# Subtest: |(?:not )?ok \d+ |\d+\) ).*"}
SUMMARY = re.compile(r"^FAIL\s+\S+\s+[\d.(]|\b\d+ (passed|failed|passing|failing)\b|^TOTAL\s|total coverage|"
                     r"^[ℹ#] (pass|fail) ", re.I)
CASES = {"go": ("pc_cases/main.go", "go run ./pc_cases"), "py": ("pc_cases.py", "python pc_cases.py"),
         "ts": ("pc-cases.ts", "npx --yes tsx pc-cases.ts"), "sh": ("pc-cases.sh", "bash pc-cases.sh")}
TEMP = re.compile(r"/tmp/tmp\w{8}\b")  # Python's tempfile: another name in each run
ANY_TEMP = re.compile(r"/tmp/[^/\s:'\"]+")  # Go's MkdirTemp, Node's mkdtemp, mktemp -d, a prefix: a name of any form
STOP = re.compile(r"[\w.$]*(?:Error|Exception)\b|(?:panic|error|fatal):")  # how a result that is an error starts
LIMIT = "600"  # seconds for one run of the new test, or of the cases


def plain(text):
    return ANSI.sub("", text).replace("\r", "")


def counts(kit, text):
    """(passed, failed) tests that ran, from the runner's own output; (0, 0) when nothing ran."""
    if kit == "go":
        return tuple(len(re.findall(rf"^\s*--- {w}:", text, re.M)) for w in ("PASS", "FAIL"))
    if kit == "py":
        line = ([x for x in text.splitlines() if re.search(r"\d+ \w+.* in [\d.]+s", x)] or [""])[-1]
        num = lambda w: sum(map(int, re.findall(rf"(\d+) {w}", line)))  # noqa: E731
        return num("passed"), num("failed")
    out = []
    for word in ("pass", "fail"):  # vitest and jest «Tests ...», node:test «# pass 3», mocha «3 passing»
        found = (re.findall(rf"^\s*Tests:?\s.*?(\d+) {word}ed", text, re.M) or re.findall(rf"^[ℹ#] {word} (\d+)", text, re.M)
                 or re.findall(rf"^\s*(\d+) {word}ing\b", text, re.M))
        out.append(int(found[-1]) if found else 0)
    return tuple(out)


def evidence(kit, text):
    """The output without the names of the tests and the quoted source: what is left is what the failure says."""
    return re.sub(NOISE[kit], "", text, flags=re.M)


def verdict(kit, code, text, reason):
    """'pass', 'fail', or why the run is neither."""
    passed, failed = counts(kit, text)
    if kit == "go" and "(cached)" in text:
        return "cached result"
    if not passed + failed:
        return f"no test ran (exit {code})"
    if code == 0:
        return "pass" if not failed else "exit 0 with a failed test"
    if not failed:
        return f"exit {code} with no failed test"
    return "fail" if re.search(reason, evidence(kit, text), re.M) else "failed for another reason"


def names(kit, text):
    """The failing tests; of nested Go tests, only the innermost."""
    found = sorted(set(re.findall(NAMES[kit], text, re.M)))
    return [x for x in found if kit != "go" or not any(y.startswith(x + "/") for y in found)]


def failing(text, reason, limit=3):
    return list(dict.fromkeys(x.strip()[:300] for x in text.splitlines()
                              if reason and re.search(reason, x) and not x.startswith("::")))[:limit]


def parse_cases(text):
    out = {}
    for case, result in (x.split("\t", 1) for x in text.splitlines() if "\t" in x):
        while case in out:
            case += " (again)"
        out[case] = TEMP.sub("/tmp/TMP", result)
    return out


def case_rows(base, green):
    """[case, base, green] in the order printed; a case that one side never printed says so."""
    return [[c, base.get(c, "(not printed)"), green.get(c, "(not printed)")] for c in dict.fromkeys([*base, *green])]


def stopped(rows):
    """The cases that end in the same error on both sides, whatever each side's temporary folder is called (review-114). The
    table shows the names, and says «changed»: two paths under /tmp may also be two results."""
    return [c for c, b, g in rows if STOP.match(b) and ANY_TEMP.sub("/tmp/TMP", b) == ANY_TEMP.sub("/tmp/TMP", g)]


def cases_ok(rows, codes):
    return codes == [0, 0] and "(not printed)" not in sum(rows, []) and len(stopped(rows)) < len(rows)


def sh(cmd, limit=None):
    argv = (["timeout", "-k", "5", limit] if limit else []) + ["bash", "-eo", "pipefail", "-c", cmd]
    p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return p.returncode, plain(p.stdout.decode("utf-8", "replace"))


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def changed(a, b, *paths):
    """The files that differ between two commits, among `paths` when given."""
    out = subprocess.run(["git", "--literal-pathspecs", "diff", "--name-only", "--no-renames", "-z", a, b, "--", *paths],
                         check=True, capture_output=True, text=True, encoding="utf-8").stdout
    return [x for x in out.split("\0") if x]


def legs_problem(env):
    """Why these legs do not prove one piece, or None. What the red or the revert has beyond the base must be in the green
    too: else the red broke more than it tests, the green has another test, or the revert is of another green."""
    base, green = env["BASE"], env["GREEN"]
    for leg in [x for x in ("RED", "GREEN", "REVERT", "MUTATION") if env[x]]:
        if git("merge-base", base, env[leg]) != base:
            return f"{leg} {env[leg]} is not built on BASE {base}"
        if leg in ("RED", "REVERT"):
            files = changed(base, env[leg])
            other = changed(env[leg], green, *files) if files else ["(nothing: it is the base)"]
            if other:
                return f"{leg} {env[leg]} and GREEN do not have the same {', '.join(other)}"
    if env["MUTATION"]:
        other = changed(env["MUTATION"], green, *changed(base, env["RED"]))
        if other:
            return f"MUTATION {env['MUTATION']} changes the test: {', '.join(other)}"
        if not changed(env["MUTATION"], green):
            return f"MUTATION {env['MUTATION']} is equal to GREEN"
    return None


def switch(sha, own=()):
    """Check out and set up one commit; `own`: the files of the change, which SETUP must not touch."""
    if subprocess.run(["git", "cat-file", "-e", sha + "^{commit}"], capture_output=True).returncode:
        git("fetch", "--no-tags", "origin", sha)
    git("checkout", "--force", "--detach", sha)
    git("clean", "-fdq")
    code, out = sh(os.environ["SETUP"])
    if code:
        print(out)
        sys.exit(f"SETUP failed on {sha}: exit {code}")
    if git("rev-parse", "HEAD") != sha:
        sys.exit(f"SETUP left {sha} for another commit")
    if own and subprocess.run(["git", "--literal-pathspecs", "diff", "--quiet", "HEAD", "--", *own]).returncode:
        sys.exit(f"SETUP changed a file of the piece on {sha}")
    dirty = git("status", "--porcelain")
    print(f"HEAD is now at {sha}" + (f"\nSETUP changed the tree:\n{dirty}" if dirty else ""), flush=True)


def report(row):
    print("PROOF " + json.dumps(row), flush=True)
    cell = lambda x: str(x).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
        if "rows" in row:
            f.write("| Case | Base | Green | |\n|---|---|---|---|\n")
            for c, b, g in row["rows"]:
                f.write(f"| {cell(c)} | {cell(b)} | {cell(g)} | {'same' if b == g else '**changed**'} |\n")
        else:
            f.write(f"- **{row['part']} {row['leg']}** `{row['sha']}`: {row['result']}{'' if row['ok'] else ' **NOT OK**'}\n")
            f.writelines(f"  - `{x}`\n" for x in row["lines"])
    return row["ok"]


def alone(kit, env):
    problem = legs_problem(env)
    if problem:
        return report({"part": "alone", "leg": "none ran", "sha": env["GREEN"], "ok": False, "result": problem, "tests": [], "lines": []})
    for leg in ("RED", "GREEN", "REVERT"):
        print(f"{leg} against the base:\n{git('diff', '--stat', env['BASE'], env[leg])}")
    want = {"RED": "fail", "GREEN": "pass", "REVERT": "fail", "MUTATION": "fail"}
    cmd, n, ok, red = f"{env['RUNNER']} {env['TEST']}", int(env["REPEAT"]), True, None
    own = changed(env["BASE"], env["GREEN"])
    print("$ " + cmd)
    for leg in [x for x in want if env[x]]:
        switch(env[leg], own)
        reason, got, ran = "" if leg == "MUTATION" else env["REASON"], [], []
        for i in range(n):
            code, out = sh(cmd, LIMIT)
            got.append(verdict(kit, code, out, reason))
            ran.append(sum(counts(kit, out)))
            if i == 0:
                print(out)
                failed, lines = names(kit, out), failing(evidence(kit, out), env["REASON"])
        tree = git("rev-parse", "HEAD^{tree}")
        good = got == [want[leg]] * n
        result = ", ".join(f"{got.count(v)}/{n} {v}" for v in dict.fromkeys(got))
        if leg == "RED":
            red = tree, failed, max(ran)
        if leg == "GREEN" and min(ran) < red[2]:
            good, result = False, f"{result}; ran {min(ran)} tests and the red {red[2]}: which one is skipped?"
        if leg == "REVERT":
            same = bool(failed) and failed == red[1]
            result += "; tree equal to red" if tree == red[0] else f"; another tree, {'the same' if same else 'OTHER'} failing tests"
            good &= tree == red[0] or same
        ok &= report({"part": "alone", "leg": leg.lower(), "sha": env[leg], "ok": good, "result": result, "tests": failed,
                      "lines": [] if leg == "GREEN" else lines})
    return ok


def suite(kit, env, leg):
    sha = env[leg.upper()]
    switch(sha, changed(env["BASE"], env["GREEN"]))
    print("$ " + env["SUITE"], flush=True)
    code, out = sh(env["SUITE"])
    print(out)
    hit = bool(re.search(env["REASON"], evidence(kit, out), re.M))
    good = code == 0 if leg == "green" else code != 0 and hit
    result = f"exit {code}" + ("" if leg == "green" else ", for the reason given" if hit else ", REASON not in the output")
    if kit == "go":
        result += f", {len(re.findall(r'^ok ', out, re.M))} packages ok"
    return report({"part": "suite", "leg": leg, "sha": sha, "ok": good, "result": result,
                   "tests": names(kit, out) if code else [],
                   "lines": [x.strip()[:200] for x in out.splitlines() if SUMMARY.search(x.strip())][-8:]})


def cases(env):
    target, cmd = CASES[env["CASES"].rsplit(".", 1)[-1]]
    sides, codes = [], []
    for leg in ("BASE", "GREEN"):
        switch(env[leg], changed(env["BASE"], env["GREEN"]))
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        shutil.copy(f"{env['GITHUB_WORKSPACE']}/kit/{env['CASES']}", target)
        code, out = sh(cmd, LIMIT)
        print(f"{leg} {env[leg]}: exit {code}\n{out}", flush=True)
        sides.append(parse_cases(out))
        codes.append(code)
    rows = case_rows(*sides)
    return report({"part": "cases", "leg": "base, green", "sha": f"{env['BASE']} {env['GREEN']}", "rows": rows, "codes": codes,
                   "stopped": stopped(rows), "ok": cases_ok(rows, codes)})


if __name__ == "__main__":
    part, e = sys.argv[1], os.environ
    done = alone(e["KIT"], e) if part == "alone" else cases(e) if part == "cases" else suite(e["KIT"], e, part.split("-")[1])
    sys.exit(0 if done else 1)
