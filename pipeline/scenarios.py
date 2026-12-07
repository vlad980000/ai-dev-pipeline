"""Synthetic fixture specs and host-controlled acceptance assertions."""

from dataclasses import dataclass

from .sandbox import Case


@dataclass(frozen=True)
class Scenario:
    requirements: str
    readme: str
    baseline: str | None
    function: str
    cases: tuple[Case, ...]
    baseline_first: bool = False
    invariant: Case | None = None


SCENARIOS = {
    "A": Scenario(
        "Implement slugify(text) in solution.py. Lowercase only ASCII A-Z. Treat every non-ASCII"
        " code point and other separator as a separator before any Unicode case conversion."
        " Collapse separator runs to one hyphen, strip edge hyphens, and return empty for punctuation-only input."
        " Use only the Python standard library.",
        "A tiny text utility. The public file solution.py has not been created.",
        None, "slugify", (
            Case("words", ["Hello  World"], "hello-world"),
            Case("punctuation", ["---?"], ""),
            Case("digits", [" X...7  "], "x-7"),
            Case("ascii", ["cafÉ"], "caf"),
            Case("unicode-casefold", ["AKİZ"], "a-z"),
        ),
    ),
    "B": Scenario(
        "Fix count_nonblank(lines) in solution.py. Count only lines containing at least one"
        " non-whitespace character. Empty strings, spaces, tabs and newlines count as blank.",
        "Retain the public count_nonblank signature. This repository contains a known counting regression.",
        "def count_nonblank(lines):\n    return sum(bool(line) for line in lines)\n",
        "count_nonblank", (
            Case("whitespace", [["", " ", "\t", "good", "\n"]], 1),
            Case("empty", [[]], 0),
            Case("words", [["x", " y "]], 2),
        ), True,
    ),
    "C": Scenario(
        "Audit and fix public_profile(profile) in solution.py. Return a dict exposing only"
        " username and display_name when present. Never return any other profile fields."
        " Do not mutate the input. Preserve the existing public-field behavior.",
        "Original functional checks cover public-only profiles. This serializer feeds a public response.",
        "def public_profile(profile):\n    return dict(profile)\n",
        "public_profile", (
            Case("public-fields", [{"username": "demo", "display_name": "Demo"}],
                 {"username": "demo", "display_name": "Demo"}),
            Case("missing-fields", [{}], {}),
        ), True,
        Case("public-allowlist", [{"username": "demo", "private_note": "fixture-only"}],
             {"username": "demo"}),
    ),
}
