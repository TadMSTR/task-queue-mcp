#!/usr/bin/env python3
"""Prove the secret-scanning gate can actually fail before believing it passes.

B14 asks for a secret scanner in CI. It does not ask whether the scanner is wired up
correctly, and "no leaks found" is what a working gate reports on a clean tree and what
a misconfigured one reports on any tree at all. Those two are indistinguishable from the
green tick alone, which is how gates ship inert.

So this runs the gate TWO-SIDED, after checking the two things it reads:

  inputs   secret-scan.yml must fetch every PR head and run exactly one scan
           command, EXPECTED_SCAN; .gitleaks.toml must hold only shapes check_config
           knows: the default rules, none disabled or redefined, and allowlists scoped to
           this repo's own rules or in one of two exact-value forms (a fixture under
           tests/, a rotated value in the commits that hold it); and the scanned tree must
           choose no suppression of its own: no inline allow marker in history, no
           .gitleaksignore (workflow_scan, check_config, check_suppressions). A path git
           diffs as binary (a -diff or binary attribute, a NUL byte) is a third one, closed
           in the scan itself: --text in EXPECTED_LOG_OPTS. A fourth is NOT closed: a path
           .gitattributes routes through Git LFS (filter=lfs) has only its LFS pointer in
           history, so neither the scan nor this probe reads its content, and nothing here
           refuses it. workflow_scan and check_config first run over a table of inputs each
           must reject (self_test), so one that stopped rejecting is seen. Outside the scan
           step, workflow_scan is a text check of plain spellings (see its docstring): it
           catches an accidental edit, not one made to get past it, which could as easily
           delete the probe step.
  planted  a synthetic credential is committed into a throwaway copy — gitleaks must
           exit with LEAK_EXIT specifically, NOT merely non-zero: gitleaks uses 1 for
           an operational error, so "non-zero" would accept a scan that broke before
           reading anything. This is the side that can actually fail. It runs once per
           place a config or option change could stop the scan looking (PLANTS below).
  clean    the real working tree — gitleaks must exit zero, so a gate that simply
           fails on everything is not mistaken for a working one.

THE COPY IS NOT INCIDENTAL. The planted secret is committed to git history, and history
is not undone by deleting the file — measured: after `git rm` + commit, gitleaks still
exits 1, which is the whole reason the scheduled scan uses fetch-depth: 0. Planting into
the real repo would therefore poison its history permanently. `tempfile.TemporaryDirectory`
also survives a `finally`-skipping SIGTERM better than an in-place mutate-and-restore,
which leaves the repo dirty if the runner is cancelled mid-step.

Ported from githost-mcp (d6f1221), with two gaps closed: --log-opts is compared exactly
rather than checked for -m (vikunja#1729), and the listed fixtures are checked against
.gitleaks.toml before anything is planted (vikunja#1728). Since then the whole scan
command is compared, not only --log-opts, and the config check accepts known shapes
instead of refusing known-bad ones.

Run locally with:  python tests/check_gitleaks_gate.py
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "secret-scan.yml"
CONFIG = REPO / ".gitleaks.toml"

# A synthetic GitHub PAT, assembled at runtime so that THIS FILE never contains a
# PAT-shaped string. The body below is not a credential and the `ghp_` prefix is only
# ever joined to it in memory, which is what keeps the clean-side scan honest: if the
# literal lived here, the real tree would scan dirty and the probe would be testing
# itself.
#
# THE BODY MUST HAVE REAL ENTROPY. gitleaks 8.28.0 and later apply an entropy floor to
# the github-pat rule: measured 2026-09-20 (loki-mcp), 'ghp_' + 'A'*36 scores 0.67 and is
# NOT reported, while the string below scores 5.22 and is. The forge host's own
# /usr/bin/gitleaks (`version is set by build process`) has no such floor, so a low-entropy
# value passed locally and the gate shipped inert there. Do not "simplify" this to a
# repeated character, and do not substitute a vendor's published example key: gitleaks
# allowlists several of those by default and the probe would pass for the wrong reason.
PLANTED = "ghp_" + "x9Kq2mVb7TzR4nJ8pLw3sYd6HgF5cQa1BeN0"

# --- Repo-specific -----------------------------------------------------------------------

# Values .gitleaks.toml exempts under tests/, each assembled at runtime like PLANTED.
# None here: the full history scans clean on the default rules with no fixture allowlist
# (2026-12-16). Adding a fixture allowlist means adding its values here; check_config
# fails until you do, and each one is then planted where it must NOT be exempt.
LISTED_FIXTURES: tuple[str, ...] = ()

# A credential that reached history is rotated first, then recorded in .gitleaks.toml as a
# rotated value: one [[allowlists]] entry with condition AND, regexTarget secret, the full
# SHAs of the commits that hold it, and one anchored literal regex, ^<re.escape(value)>$
# (a newline, tab or CR may be written \n, \t, \r, so a private key fits on one TOML line).
# Nothing is listed here for it: the probe reads the value back from the regex and plants
# it on a fresh commit, where it must still be reported.

# Cases for rules this repo adds to the defaults. It adds none.
EXTRA_PLANTS: list[tuple[str, str]] = []

# -----------------------------------------------------------------------------------------

# Directories that are large, regenerable, and not part of what the gate protects.
SKIP = shutil.ignore_patterns(
    ".git",
    ".venv",
    ".venv-*",
    "venv",
    "venv-*",
    "__pycache__",
    "*.egg-info",
    ".pytest_cache",
    ".ruff_cache",
    "htmlcov",
    "dist",
    "build",
    "mutants",
)


# A DISTINCT EXIT CODE FOR "FOUND SOMETHING", so it cannot be confused with "the
# scanner broke". gitleaks exits 1 for an operational error and, by default, ALSO 1
# for a finding — so an "any non-zero means it fired" check passes when the scan
# errored before reading anything, which is the exact false-green this probe exists
# to prevent. --exit-code moves findings off 1 and leaves 1 meaning error alone.
#
# MEASURED against 8.28.0 on 2026-09-20 (loki-mcp) and 8.30.1 since:
#   planted secret        -> 42
#   clean tree            -> 0
#   --source nonexistent  -> 1
#   malformed --config    -> 1
LEAK_EXIT = 42

# EXACTLY gitleaks' default history walk plus -m and --text. Anything else narrows the
# scan: --since, --max-count or --first-parent each leave history unread and still exit 0
# on it, and without -m git log prints no diff for a merge commit, so a line that exists
# only in a hand-resolved conflict is never scanned. Without --text, git prints "Binary
# files differ" for a path the checkout's .gitattributes marks -diff or binary, or a file
# holding a NUL byte, and gitleaks never sees its lines (measured with 8.30.1: each exits
# 0 without --text and 42 with it). Compared as a token list, not a substring or
# "contains -m" (vikunja#1729: the narrowing options above passed that).
EXPECTED_LOG_OPTS = ["--all", "--full-history", "-m", "--text"]

# The WHOLE scan command in secret-scan.yml's "Scan full history" step, as shlex reads it.
# Comparing only --log-opts proved the probe's own copy of everything else: --config,
# --baseline-path, -i/--gitleaks-ignore-path, --max-target-megabytes, --no-git or another
# --source each make CI scan less while the planted cases, run with this list, stay red.
EXPECTED_SCAN = [
    "gitleaks",
    "detect",
    "--source",
    ".",
    "--redact",
    "--no-banner",
    "--exit-code",
    str(LEAK_EXIT),
    f"--log-opts={' '.join(EXPECTED_LOG_OPTS)}",
]

# actions/checkout fetches branches and tags. A closed PR's head stays public under
# refs/pull/<n>/head after its branch is deleted, and only GitHub Support can remove it, so
# the scan fetches those too. Must appear, exactly, in a step before the scan.
PR_FETCH = "git fetch --no-tags origin '+refs/pull/*/head:refs/remotes/origin/pull/*'"

SCAN_STEP = "- name: Scan full history"
_STEP_START = re.compile(r"^\s*- (name|uses):")
# The scan step's whole body, stripped, not only its gitleaks line: the case statement is
# what turns exit 42 into a failed job, so an edit there (42 exiting 0) disarms the gate
# with the command unchanged.
SCAN_STEP_BODY = [
    "run: |",
    "set +e",
    "gitleaks detect --source . --redact --no-banner --exit-code 42 \\",
    '--log-opts="--all --full-history -m --text"',
    "code=$?",
    'case "$code" in',
    '0)  echo "clean: no secrets found in history" ;;',
    '42) echo "::error::gitleaks found secrets in history"; exit 1 ;;',
    '*)  echo "::error::gitleaks failed with exit $code \u2014 this is a SCANNER ERROR, '
    'not a clean result"; exit 1 ;;',
    "esac",
]
# Keys that let a step or job be skipped, or its failure ignored, or its script run by
# something other than bash. None is used in this workflow.
_SKIP_KEY = re.compile(r"^\s*(-\s*)?(if|continue-on-error|shell)\s*:")


def _code_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]


def workflow_scan(text: str) -> list[str]:
    """Problems with the workflow's scan. Empty means the scan step is exactly
    SCAN_STEP_BODY, a step before it fetches every PR head, and no line of the workflow
    uses one of the plain spellings below. It does not prove the scan's environment is
    clean, or that the step runs: see the spellings it does not see.

    gitleaks takes its config from GITLEAKS_CONFIG / GITLEAKS_CONFIG_TOML ahead of
    .gitleaks.toml (measured with 8.30.1: a GITLEAKS_CONFIG_TOML that disables a rule turns
    exit 42 into 0 with the command line unchanged). working-directory would move --source.

    The scan step's body is compared exactly. The rest of the workflow is checked as text,
    line by line, comment lines skipped: a line holding GITLEAKS_ or working-directory, or
    an if, continue-on-error or shell key at the start of a line, is refused. Spellings that
    are not plain text get past it: a quoted key ("if": false), a key in a flow mapping
    ({run: ..., if: false}, defaults: {run: {shell: ...}}), a variable name assembled in
    shell and written to $GITHUB_ENV, BASH_ENV, a $GITHUB_PATH entry, a GIT_* variable, a
    step between the probe and the scan. Each is a deliberate edit, by someone who could
    delete the probe step instead; the gate is not a required check (vikunja#988,
    vikunja#1102).
    """
    lines = _code_lines(text)
    problems = []
    if any("GITLEAKS_" in ln for ln in lines):
        problems.append("a GITLEAKS_* variable is set: gitleaks reads its config from those")
    if any("working-directory" in ln for ln in lines):
        problems.append("working-directory is set: it moves what --source . scans")
    if skips := sorted({m.group(2) for ln in lines if (m := _SKIP_KEY.match(ln))}):
        problems.append(f"{', '.join(skips)} set: a step could be skipped or its failure ignored")
    starts = [i for i, ln in enumerate(lines) if ln.strip() == SCAN_STEP]
    if len(starts) != 1:
        return [f"{WORKFLOW.name}: {p}" for p in problems] + [
            f"{WORKFLOW.name}: expected one step {SCAN_STEP[2:]!r}, found {len(starts)}"
        ]
    if not any(ln.strip() in (PR_FETCH, f"run: {PR_FETCH}") for ln in lines[: starts[0]]):
        problems.append(f"no step before the scan runs exactly: {PR_FETCH}")
    step = []
    for ln in lines[starts[0] + 1 :]:
        if _STEP_START.match(ln):
            break
        step.append(ln)
    if [ln.strip() for ln in step if ln.strip()] != SCAN_STEP_BODY:
        problems.append(f"the {SCAN_STEP[2:]!r} step is not exactly SCAN_STEP_BODY")
    # Join shell line continuations, then find the commands that run gitleaks.
    joined = re.sub(r"\\\n\s*", " ", "\n".join(step)).splitlines()
    calls = []
    for ln in joined:
        try:
            argv = shlex.split(ln)
        except ValueError:
            problems.append(f"unparseable line in the scan step: {ln.strip()!r}")
            continue
        if argv and argv[0].rsplit("/", 1)[-1] == "gitleaks":
            calls.append(argv)
    if len(calls) != 1:
        problems.append(f"the scan step runs gitleaks {len(calls)} time(s), not once")
    elif calls[0] != EXPECTED_SCAN:
        problems.append(f"the scan command is {calls[0]}, not {EXPECTED_SCAN}")
    return [f"{WORKFLOW.name}: {p}" for p in problems]


# The keys each table may hold, spelled as gitleaks spells them. gitleaks reads keys
# case-insensitively and tomllib does not, so [AllowList] or [[Allowlists]] is a key
# nothing below would look at while gitleaks applies it: any key not listed is refused.
TOP_KEYS = {"title", "extend", "rules", "allowlists"}
EXTEND_KEYS = {"useDefault"}  # not disabledRules, path or url
RULE_KEYS = {"id", "description", "regex", "secretGroup", "entropy", "keywords", "path", "tags"}
SCOPED_KEYS = {
    "description",
    "targetRules",
    "condition",
    "regexTarget",
    "regexes",
    "paths",
    "stopwords",
    "commits",
}
FIXTURE_KEYS = {"description", "condition", "regexTarget", "paths", "regexes"}
ROTATED_KEYS = {"description", "condition", "regexTarget", "commits", "regexes"}
_SHA = re.compile(r"[0-9a-f]{40}")


def _gitleaks_env() -> dict[str, str]:
    """This environment without GITLEAKS_*, so a variable in a local shell cannot change
    the probe's result. CI's scan step inherits the job's environment, which workflow_scan
    checks only as text: a GITLEAKS_* name it cannot see reaches the scan, not the probe."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")}


def default_rule_ids(ids: set[str]) -> set[str]:
    """The ids in `ids` that name one of the pinned gitleaks' default rules.

    Asked of the binary, not a copied list: --enable-rule refuses an id the loaded config
    does not have ("not found in rules", exit 1), so with a defaults-only config exit 0
    means the id is a default rule (measured with 8.30.1). A [[rules]] entry with that id
    is merged into the default rule, and can replace its regex or carry an allowlist for it.
    """
    found = set()
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "defaults.toml"
        cfg.write_text("[extend]\nuseDefault = true\n")
        empty = Path(tmp) / "empty"
        empty.mkdir()
        for rule_id in sorted(ids):
            argv = ["gitleaks", "dir", str(empty), "-c", str(cfg), "--enable-rule", rule_id]
            r = subprocess.run(
                [*argv, "--no-banner", "-l", "warn"],
                capture_output=True,
                text=True,
                env=_gitleaks_env(),
            )
            if r.returncode == 0:
                found.add(rule_id)
            elif "not found in rules" not in r.stdout + r.stderr:
                raise RuntimeError(f"gitleaks --enable-rule {rule_id!r} exited {r.returncode}")
    return found


def _anchored(regexes: object) -> bool:
    return (
        isinstance(regexes, list)
        and bool(regexes)
        and all(isinstance(r, str) and r.startswith("^") and r.endswith("$") for r in regexes)
    )


_CONTROL = {"n": "\n", "t": "\t", "r": "\r"}


def _literal(regex: str) -> str:
    """The value an anchored, regex-escaped literal matches: ^<re.escape(value)>$, with
    \\n, \\t and \\r read as the characters they stand for."""
    return re.sub(r"\\(.)", lambda m: _CONTROL.get(m[1], m[1]), regex[1:-1], flags=re.S)


def _is_literal(regex: str) -> bool:
    """True if `regex` is exactly ^<value>$ for one value, escaped as re.escape escapes it
    (newline, tab and CR either as re.escape leaves them or written \\n, \\t, \\r)."""
    escaped = re.escape(_literal(regex))
    one_line = re.sub(r"\\([\n\t\r])", lambda m: "\\" + "ntr"["\n\t\r".index(m[1])], escaped)
    return regex[1:-1] in (escaped, one_line)


def rotated_values(cfg: dict) -> list[str]:
    """The exact values the rotated-value allowlists name, read back from their regexes."""
    return [
        _literal(regex)
        for al in cfg.get("allowlists", [])
        if "targetRules" not in al and "commits" in al and _anchored(al.get("regexes"))
        for regex in al["regexes"]
    ]


def check_config(text: str, listed: tuple[str, ...] = LISTED_FIXTURES) -> list[str]:
    """Problems with .gitleaks.toml that would let a default-rule finding through.

    The shapes it accepts, not a list of bad ones: a blocklist missed disabledRules, a
    [[rules]] entry reusing a default id, and case variants of the allowlist tables. The
    default rules load, none is disabled or redefined, no rule carries its own allowlist,
    and every [[allowlists]] entry is one of three forms: scoped by targetRules to this
    repo's own rules; an exact fixture value under tests/; or an exact rotated value in the
    commits that hold it.
    """
    cfg = tomllib.loads(text)
    problems = []
    for key in sorted(set(cfg) - TOP_KEYS):
        if key.lower() == "allowlist":
            problems.append(f"a global [{key}] table exempts findings from every rule")
        else:
            problems.append(f"top-level key {key!r} is refused (gitleaks ignores key case)")
    extend = cfg.get("extend", {})
    # Zero rules: an allowlist-only config replaces the defaults instead of adding to them.
    if extend.get("useDefault") is not True:
        problems.append("[extend] useDefault = true is missing: the default rules are not loaded")
    for key in sorted(set(extend) - EXTEND_KEYS):
        problems.append(f"[extend] {key} is refused: only useDefault is allowed")
    rules = cfg.get("rules", [])
    ids = set()
    for i, rule in enumerate(rules):
        for key in sorted(set(rule) - RULE_KEYS):
            problems.append(f"[[rules]] #{i + 1} key {key!r} is refused")
        if not isinstance(rule.get("id"), str) or not isinstance(rule.get("regex"), str):
            problems.append(f"[[rules]] #{i + 1} needs a string id and regex")
        elif rule["id"] in ids:
            problems.append(f"[[rules]] id {rule['id']!r} repeats")
        else:
            ids.add(rule["id"])
    for rule_id in sorted(default_rule_ids(ids)):
        problems.append(f"[[rules]] id {rule_id!r} is a default rule: this entry would change it")
    fixtures = []
    for i, al in enumerate(cfg.get("allowlists", [])):
        where = f"[[allowlists]] #{i + 1}"
        regexes = al.get("regexes")
        if "targetRules" in al:
            # Scoped to this repo's own rules, it cannot excuse a default-rule credential.
            targets = al["targetRules"]
            stray = sorted(set(targets) - ids)
            if not targets or stray:
                problems.append(f"{where} targetRules names non-custom rules: {stray or targets}")
            if extra := sorted(set(al) - SCOPED_KEYS):
                problems.append(f"{where} keys {extra} are refused")
            continue
        # Unscoped, it covers the default rules: only the two exact-value forms.
        exact = al.get("condition") == "AND" and al.get("regexTarget") == "secret"
        if "commits" in al:
            commits = al["commits"]
            if not (
                exact
                and set(al) <= ROTATED_KEYS
                and isinstance(commits, list)
                and commits
                and all(isinstance(c, str) and _SHA.fullmatch(c) for c in commits)
                and _anchored(regexes)
            ):
                problems.append(
                    f"{where} is not the rotated-value form (condition AND, regexTarget "
                    "secret, full 40-hex commits, anchored literal regexes, nothing else)"
                )
            elif not all(_is_literal(r) for r in regexes):
                problems.append(f"{where} regexes must each be one exact value, regex-escaped")
            continue
        if not (
            exact
            and set(al) <= FIXTURE_KEYS
            and al.get("paths") == ["^tests/"]
            and _anchored(regexes)
        ):
            problems.append(
                f"{where} covers the default rules and is not the exact-fixture form "
                "(condition AND, regexTarget secret, paths ['^tests/'], anchored regexes)"
            )
            continue
        # A pattern that matches the listed value would exempt every token it matches.
        if not all(_is_literal(r) for r in regexes):
            problems.append(f"{where} regexes must each be one exact value, regex-escaped")
            continue
        fixtures.extend(regexes)
    # vikunja#1728: a LISTED_FIXTURES value the config no longer lists is planted, found,
    # and reported as "not exempt outside tests/", which proves nothing about the scoping.
    for value in listed:
        if not any(re.fullmatch(r, value) for r in fixtures):
            problems.append(f"listed fixture {value[:8]}... matches no fixture regex in the config")
    for regex in fixtures:
        if not any(re.fullmatch(regex, v) for v in listed):
            problems.append(f"fixture regex {regex[:12]}... has no LISTED_FIXTURES value")
    return [f"{CONFIG.name}: {p}" for p in problems]


def exemptions(cfg: dict) -> list[str]:
    """One line per [[allowlists]] entry that check_config accepts, so a green run shows
    what it excused. A value is described by its length, never printed."""
    lines = []
    for i, al in enumerate(cfg.get("allowlists", [])):
        regexes = al.get("regexes", [])
        if "targetRules" in al:
            what = f"scoped to this repo's rules {al['targetRules']}, {len(regexes)} pattern(s)"
            if "commits" in al:
                what += f", in commit(s) {', '.join(c[:12] for c in al['commits'])}"
        else:
            where = (
                f"in commit(s) {', '.join(c[:12] for c in al['commits'])}"
                if "commits" in al
                else "under tests/"
            )
            sizes = ", ".join(f"{len(_literal(r))} chars" for r in regexes)
            form = "rotated" if "commits" in al else "fixture"
            what = f"{form} value(s) {where}; values: {sizes}"
        lines.append(f"[[allowlists]] #{i + 1}: {what}")
    return lines


# Inputs each check must reject. Most are configs gitleaks 8.30.1 loads and then reports
# less under; the rest pin a branch of check_config that one of those depends on. A check
# that stopped rejecting one would pass configs it exists to stop, and nothing else would
# notice, so they run before the real files.
_BASE = "[extend]\nuseDefault = true\n"
_OWN = '[[rules]]\nid = "probe-own-rule"\nregex = "probe-own"\n'
_EXACT = "[[allowlists]]\ncondition = 'AND'\nregexTarget = 'secret'\n"
_SHA_X = "0" * 40
BAD_CONFIGS: list[tuple[str, str]] = [
    ("no [extend]", "title = 'x'\n"),
    ("useDefault false", "[extend]\nuseDefault = false\n"),
    ("disabledRules", _BASE + "disabledRules = ['private-key']\n"),
    ("extend path", _BASE + "path = 'other.toml'\n"),
    ("rule reusing a default id", _BASE + "[[rules]]\nid = 'private-key'\nregex = 'zz'\n"),
    ("rule-level allowlist", _BASE + _OWN + "[rules.allowlist]\nregexes = ['.*']\n"),
    ("[allowlist]", _BASE + "[allowlist]\nregexes = ['.*']\n"),
    ("[AllowList]", _BASE + "[AllowList]\nregexes = ['.*']\n"),
    ("[[Allowlists]]", _BASE + "[[Allowlists]]\nregexes = ['.*']\n"),
    ("[Extend] beside [extend]", _BASE + "[Extend]\ndisabledRules = ['private-key']\n"),
    ("unscoped [[allowlists]]", _BASE + "[[allowlists]]\nregexes = ['.*']\n"),
    (
        "targetRules naming a default rule",
        _BASE + "[[allowlists]]\ntargetRules = ['private-key']\nregexes = ['.*']\n",
    ),
    (
        "TargetRules spelling",
        _BASE + _OWN + "[[allowlists]]\nTargetRules = ['probe-own-rule']\nregexes = ['.*']\n",
    ),
    ("fixture form outside tests/", _BASE + _EXACT + "paths = ['^src/']\nregexes = ['^x$']\n"),
    ("rotated form, short sha", _BASE + _EXACT + "commits = ['abc123']\nregexes = ['^x$']\n"),
    ("rotated form, unanchored", _BASE + _EXACT + f"commits = ['{_SHA_X}']\nregexes = ['x']\n"),
    (
        "rotated form, a pattern not a value",
        _BASE + _EXACT + f"commits = ['{_SHA_X}']\nregexes = ['^ghp_.*$']\n",
    ),
    (
        "rotated form, with paths",
        _BASE + _EXACT + f"commits = ['{_SHA_X}']\npaths = ['.*']\nregexes = ['^x$']\n",
    ),
    ("useDefault a string", "[extend]\nuseDefault = 'false'\n"),
    (
        "scoped form, TargetRules beside targetRules",
        _BASE
        + _OWN
        + "[[allowlists]]\ntargetRules = ['probe-own-rule']\nTargetRules = ['private-key']\n"
        + "regexes = ['.*']\n",
    ),
    (
        "rotated form, condition OR (exempts the whole commit)",
        _BASE + "[[allowlists]]\ncondition = 'OR'\nregexTarget = 'secret'\n"
        f"commits = ['{_SHA_X}']\nregexes = ['^x$']\n",
    ),
    (
        "rotated form, regexTarget match",
        _BASE + "[[allowlists]]\ncondition = 'AND'\nregexTarget = 'match'\n"
        f"commits = ['{_SHA_X}']\nregexes = ['^x$']\n",
    ),
    ("rotated form, 41-hex sha", _BASE + _EXACT + f"commits = ['{'0' * 41}']\nregexes = ['^x$']\n"),
    (
        "rotated form, an escape that is not a value",
        _BASE + _EXACT + f"commits = ['{_SHA_X}']\nregexes = ['^a\\d$']\n",
    ),
]

# The fixture form is judged against the listed values, so its rows run with one listed:
# a synthetic PAT-shaped value, assembled like PLANTED and different from it.
_FIXTURE = "ghp_" + "F7wQ2kVz9TbR4mJ8nLx3sYc6HgD5pQa1BeM0"
_FIX = _EXACT + "paths = ['^tests/']\n"
BAD_FIXTURE_CONFIGS: list[tuple[str, str]] = [
    # Matches the listed value and not PLANTED, so the plant under tests/ still goes red.
    ("fixture form, a pattern not a value", _BASE + _FIX + "regexes = ['^ghp_[A-Za-w].*$']\n"),
    (
        "fixture form, condition OR",
        _BASE + "[[allowlists]]\ncondition = 'OR'\nregexTarget = 'secret'\n"
        f"paths = ['^tests/']\nregexes = ['^{_FIXTURE}$']\n",
    ),
    ("fixture form, no listed value", _BASE + _FIX + "regexes = ['^ghp_other$']\n"),
]

# Inputs each check must accept: a check that refused them would force a weaker config.
# A rotated private key spans lines, so the one-line \n spelling and re.escape's own are
# both accepted (gitleaks 8.30.1 exempts the key in its listed commit under each).
_MULTI = "probe-line-one\nprobe line two"
_MULTI_ONE_LINE = re.escape(_MULTI).replace("\\\n", "\\n")
GOOD_CONFIGS: list[tuple[str, str, tuple[str, ...]]] = [
    (
        "scoped to this repo's rule",
        _BASE + _OWN + "[[allowlists]]\ntargetRules = ['probe-own-rule']\nregexes = ['.*']\n",
        (),
    ),
    ("rotated, one line", _BASE + _EXACT + f"commits = ['{_SHA_X}']\nregexes = ['^x$']\n", ()),
    (
        "rotated, multi-line written \\n",
        _BASE + _EXACT + f"commits = ['{_SHA_X}']\nregexes = ['^{_MULTI_ONE_LINE}$']\n",
        (),
    ),
    (
        "rotated, multi-line as re.escape leaves it",
        _BASE + _EXACT + f"commits = ['{_SHA_X}']\nregexes = ['''^{re.escape(_MULTI)}$''']\n",
        (),
    ),
    ("fixture, the listed value", _BASE + _FIX + f"regexes = ['^{_FIXTURE}$']\n", (_FIXTURE,)),
]

# Edits to the real workflow, each of which makes CI scan less than the probe proves.
BAD_WORKFLOW_EDITS: list[tuple[str, str, str]] = [
    ("--config", "--source .", "--config other.toml --source ."),
    ("--baseline-path", "--source .", "--baseline-path b.json --source ."),
    ("-i", "--source .", "-i /tmp --source ."),
    ("--max-target-megabytes", "--source .", "--max-target-megabytes 1 --source ."),
    ("--no-git", "--source .", "--no-git --source ."),
    ("another --source", "--source .", "--source src"),
    ("-m dropped", "--full-history -m", "--full-history"),
    ("--text dropped", "-m --text", "-m"),
    ("GITLEAKS_CONFIG_TOML", "set +e", "set +e\n          export GITLEAKS_CONFIG_TOML=x"),
    ("working-directory", SCAN_STEP, f"{SCAN_STEP}\n        working-directory: src"),
    ("PR heads not fetched", PR_FETCH, "true"),
    ("a second scan", "code=$?", "code=$?\n          gitleaks detect --no-git"),
    ("a finding exits 0", 'history"; exit 1 ;;', 'history"; exit 0 ;;'),
    ("if: on the scan step", SCAN_STEP, f"{SCAN_STEP}\n        if: false"),
    ("continue-on-error", SCAN_STEP, f"{SCAN_STEP}\n        continue-on-error: true"),
    ("shell:", SCAN_STEP, f"{SCAN_STEP}\n        shell: sh"),
]


def self_test(workflow: str) -> list[str]:
    """Each check run over inputs it must reject. Empty means every one was rejected."""
    problems = []
    for label, text in BAD_CONFIGS:
        if not check_config(text):
            problems.append(f"self-test: check_config accepted a bad config: {label}")
    for label, text in BAD_FIXTURE_CONFIGS:
        if not check_config(text, (_FIXTURE,)):
            problems.append(f"self-test: check_config accepted a bad config: {label}")
    for label, text, listed in GOOD_CONFIGS:
        if refused := check_config(text, listed):
            problems.append(f"self-test: check_config refused a good config: {label}: {refused[0]}")
    for label, old, new in BAD_WORKFLOW_EDITS:
        edited = workflow.replace(old, new, 1)
        if edited == workflow:
            problems.append(f"self-test: edit {label!r} no longer applies to {WORKFLOW.name}")
        elif not workflow_scan(edited):
            problems.append(f"self-test: workflow_scan accepted a bad workflow: {label}")
    return problems


# gitleaks' inline allow marker, assembled so that this file never holds it: a line that
# does is exempt from the scan, and would be counted by check_suppressions below.
ALLOW_MARKER = "gitleaks" + ":allow"


def check_suppressions() -> list[str]:
    """Suppressions the scanned tree chooses for itself, which no config check sees.

    gitleaks skips a finding on a line that carries its inline allow marker, and one whose
    fingerprint is in a root .gitleaksignore, read with no flag (both measured with 8.30.1).
    Either is written into the content the gate scans, so a PR could silence its own
    finding. Neither is used here today, so any is a failure: one added later is seen and
    reviewed, instead of suppressing quietly (KB SC-68; githost-mcp F-01, #1728).

    A .gitattributes that makes git diff a path as binary is not refused here: --text in
    the scan reads those paths anyway, and a plant under each attribute proves it. The
    history search below runs with the same options, so it sees the marker there too.
    A filter=lfs attribute is not refused either, and --text does not reach it: the
    content is in LFS, not in git, and history holds only the pointer. It is outside
    the scan.
    """
    problems = []
    if (REPO / ".gitleaksignore").exists():
        problems.append("a root .gitleaksignore exists: its fingerprints suppress findings")
    # The marker anywhere in the history the scan reads, with the scan's own options: a
    # line that held it once still suppresses the finding in that commit.
    log = subprocess.run(
        ["git", "-C", str(REPO), "log", *EXPECTED_LOG_OPTS, "--format=%H", "-G", ALLOW_MARKER],
        capture_output=True,
        text=True,
    )
    if log.returncode != 0:
        problems.append(f"git log for the inline allow marker failed: {log.stderr.strip()}")
    elif commits := sorted(set(log.stdout.split())):
        problems.append(
            f"{len(commits)} commit(s) add or remove a line holding gitleaks' inline allow "
            f"marker, first {commits[0][:12]}: that line is exempt from the scan"
        )
    return problems


def run_gitleaks(source: Path) -> int:
    """Exit code: 0 clean, LEAK_EXIT findings, anything else a scanner error. The command
    is CI's, EXPECTED_SCAN, with only --source changed."""
    argv = list(EXPECTED_SCAN)
    argv[argv.index("--source") + 1] = str(source)
    return subprocess.run(argv, capture_output=True, text=True, env=_gitleaks_env()).returncode


def _git(work: Path) -> list[str]:
    return ["git", "-C", str(work), "-c", "user.email=gate@test", "-c", "user.name=gate"]


def _commit_then_remove(work: Path, rel: str, line: str) -> None:
    """Commit the planted file, then delete it, so the secret exists only in history."""
    git = _git(work)
    target = work / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(line + "\n")
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", "planted"], check=True, capture_output=True)
    # A detection then proves the scan reads history, which is what the scheduled
    # full-history job relies on. Left in the tree, a working-tree-only scan would pass too.
    subprocess.run([*git, "rm", "-q", rel], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", "removed"], check=True, capture_output=True)


def _token(value: str) -> str:
    return f'GITHUB_TOKEN = "{value}"'


def _plant_in_merge_resolution(work: Path) -> None:
    """Put the secret only in a hand-resolved merge conflict, then remove it.

    Neither parent ever holds the planted line, so only a merge diff (-m) shows it.
    """
    git = _git(work)
    rel = "merge_target.py"

    def commit(text: str, msg: str) -> None:
        (work / rel).write_text(text)
        subprocess.run([*git, "add", rel], check=True, capture_output=True)
        subprocess.run([*git, "commit", "-qm", msg], check=True, capture_output=True)

    commit('TOKEN = "base"\n', "base")
    subprocess.run([*git, "checkout", "-qb", "side"], check=True, capture_output=True)
    commit('TOKEN = "side"\n', "side")
    subprocess.run([*git, "checkout", "-q", "main"], check=True, capture_output=True)
    commit('TOKEN = "main"\n', "main")
    # Exits non-zero on the conflict, which is the point.
    merge = subprocess.run([*git, "merge", "-q", "side"], capture_output=True, text=True)
    if merge.returncode == 0:
        raise RuntimeError("the merge did not conflict; the case is invalid")
    commit(_token(PLANTED) + "\n", "resolve")
    commit('TOKEN = "resolved"\n', "removed")


def _plant(rel: str, line: str) -> Callable[[Path], None]:
    return lambda w: _commit_then_remove(w, rel, line)


def _plant_under_attribute(attribute: str) -> Callable[[Path], None]:
    """Commit a .gitattributes that marks the planted path, and keep it in the tree: git
    applies the checkout's attributes to every commit's diff, old ones included."""

    def plant(work: Path) -> None:
        rel = "planted_attr.json"
        (work / ".gitattributes").write_text(f"{rel} {attribute}\n")
        subprocess.run([*_git(work), "add", ".gitattributes"], check=True, capture_output=True)
        subprocess.run([*_git(work), "commit", "-qm", "attrs"], check=True, capture_output=True)
        _commit_then_remove(work, rel, _token(PLANTED))

    return plant


# Each case must go red. They cover what a config or option change could quietly stop
# the scan reading, not only "is the scanner on". Each is (label, plant, planted line).
# The whole line, not the value, is what must be gone from the working tree afterwards:
# a listed fixture value also appears in .gitleaks.toml's own regex.
PLANTS: list[tuple[str, Callable[[Path], None], str]] = [
    ("repo root, in history only", _plant("planted_secret.py", _token(PLANTED)), _token(PLANTED)),
    # A fixture allowlist, if one is added, exempts exact values under tests/, not the
    # directory, and is anchored to the repo root.
    (
        "tests/, a value that is not a listed fixture",
        _plant("tests/planted_secret.py", _token(PLANTED)),
        _token(PLANTED),
    ),
    ("a nested x/tests/", _plant("x/tests/planted_secret.py", _token(PLANTED)), _token(PLANTED)),
    # Without -m in --log-opts, git log prints no diff for a merge commit.
    ("only in a merge conflict resolution", _plant_in_merge_resolution, _token(PLANTED)),
    # Without --text in --log-opts, git prints "Binary files differ" for each of these.
    ("a path .gitattributes marks -diff", _plant_under_attribute("-diff"), _token(PLANTED)),
    ("a path .gitattributes marks binary", _plant_under_attribute("binary"), _token(PLANTED)),
    (
        "a file holding a NUL byte",
        _plant("planted_nul.py", _token(PLANTED) + "\n\0"),
        _token(PLANTED),
    ),
]
# A listed fixture value is exempt only under tests/: not at the root, not in a sibling.
for _value in LISTED_FIXTURES:
    PLANTS += [
        (
            "a listed fixture value at the repo root",
            _plant("planted_fixture.py", _token(_value)),
            _token(_value),
        ),
        (
            "a listed fixture value under tests2/",
            _plant("tests2/planted_fixture.py", _token(_value)),
            _token(_value),
        ),
    ]
# A rotated value is exempt only in the commits listed for it; on a fresh commit it is
# reported. Read from the config, so the value is never written into this file.
for _value in rotated_values(tomllib.loads(CONFIG.read_text()) if CONFIG.exists() else {}):
    PLANTS.append(
        (
            "a rotated value on a commit not listed for it",
            _plant("planted_rotated.py", _token(_value)),
            _token(_value),
        )
    )
for _label, _line in EXTRA_PLANTS:
    PLANTS.append((_label, _plant("planted_extra.py", _line), _line))


def check_planted_fails() -> bool:
    for label, plant, text in PLANTS:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "repo"
            shutil.copytree(REPO, work, ignore=SKIP)
            # The copy carries the real .gitleaks.toml, so each case is judged by the
            # config CI uses.
            git = _git(work)
            subprocess.run(
                ["git", "init", "-q", "-b", "main", str(work)], check=True, capture_output=True
            )
            subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
            subprocess.run([*git, "commit", "-qm", "copy"], check=True, capture_output=True)
            plant(work)
            if text in "".join(
                f.read_text(errors="replace")
                for f in work.rglob("*")
                if f.is_file() and ".git" not in f.parts
            ):
                print(
                    f"FAIL  [{label}] the planted value is still in the working tree; "
                    "the probe is invalid"
                )
                return False

            code = run_gitleaks(work)
            if code == 0:
                print(
                    f"FAIL  [{label}] planted secret was NOT detected — the gate cannot "
                    "fail there, so its green result on the real tree means nothing."
                )
                return False
            if code != LEAK_EXIT:
                print(
                    f"FAIL  [{label}] gitleaks exited {code}, not {LEAK_EXIT}. That is a "
                    "scanner ERROR, not a detection — the planted secret may never have "
                    "been read. Accepting any non-zero here would report a broken scan "
                    "as a working gate."
                )
                return False
            print(f"ok    [{label}] planted secret detected (gitleaks exit {code})")
    return True


def check_clean_passes() -> bool:
    code = run_gitleaks(REPO)
    if code == LEAK_EXIT:
        print(
            f"FAIL  the real tree scans dirty (gitleaks exit {code}) — there is a "
            "genuine finding to fix."
        )
        return False
    if code != 0:
        print(
            f"FAIL  gitleaks exited {code} on the real tree. That is a scanner error, "
            "not a clean result — do not read it as one."
        )
        return False
    print("ok    real tree scans clean")
    return True


def main() -> int:
    if shutil.which("gitleaks") is None:
        print(
            "FAIL  gitleaks is not on PATH. This probe must not be skipped: a skip "
            "here is indistinguishable from a pass, and the gate it guards is the "
            "one that keeps credentials out of a PUBLIC repo."
        )
        return 1

    # Print the version. The failure this probe was written against was a VERSION SKEW
    # between the host binary and the pinned one, and a result with no version beside it
    # cannot be compared to CI's.
    version = subprocess.run(["gitleaks", "version"], capture_output=True, text=True).stdout.strip()
    print(f"gitleaks version: {version or 'unknown'}")

    if not CONFIG.exists():
        print(f"FAIL  {CONFIG.name} is missing")
        return 1
    workflow = WORKFLOW.read_text()
    try:
        problems = self_test(workflow) + workflow_scan(workflow)
        problems += check_config(CONFIG.read_text())
    except (RuntimeError, tomllib.TOMLDecodeError) as exc:
        problems = [f"{type(exc).__name__}: {exc}"]
    problems += check_suppressions()
    for problem in problems:
        print(f"FAIL  {problem}")
    if problems:
        return 1
    bad = len(BAD_CONFIGS) + len(BAD_FIXTURE_CONFIGS)
    print(
        f"ok    self-test: {bad} bad configs and {len(BAD_WORKFLOW_EDITS)} bad workflow "
        f"edits all rejected; {len(GOOD_CONFIGS)} good configs accepted"
    )
    print(
        f"ok    the scan step runs {shlex.join(EXPECTED_SCAN)!r} after fetching PR heads; "
        f"{CONFIG.name} loads the default rules, none disabled or redefined; no inline "
        "allow marker in history and no .gitleaksignore"
    )
    for line in exemptions(tomllib.loads(CONFIG.read_text())) or ["none"]:
        print(f"ok    {CONFIG.name} exemption: {line}")

    # Planted first, and RETURN before the clean check rather than collecting both
    # results. The list form evaluated BOTH, so a run where the planted secret went
    # undetected still printed `ok  real tree scans clean` underneath the failure —
    # reassurance from a gate that had just reported it cannot fail.
    if not check_planted_fails():
        return 1
    if not check_clean_passes():
        return 1
    print(
        "gitleaks gate verified two-sided: it fails on a planted secret and passes "
        "on the real tree."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
