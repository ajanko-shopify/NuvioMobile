#!/usr/bin/env python3
"""Summarise Gradle JUnit XML reports as Markdown, and fail if a required test did not pass."""
import argparse
import glob
import os
import sys
import xml.etree.ElementTree as ET


def load_cases(results_dir):
    cases = []
    pattern = os.path.join(results_dir, "**", "TEST-*.xml")
    for path in sorted(glob.glob(pattern, recursive=True)):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as err:
            print(f"cannot parse {path}: {err}", file=sys.stderr)
            continue
        suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
        for suite in suites:
            for case in suite.findall("testcase"):
                if case.find("failure") is not None:
                    status = "failed"
                elif case.find("error") is not None:
                    status = "error"
                elif case.find("skipped") is not None:
                    status = "skipped"
                else:
                    status = "passed"
                cases.append({
                    "class": case.get("classname") or suite.get("name") or "",
                    "name": case.get("name") or "",
                    "status": status,
                })
    return cases


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--results", required=True, help="directory that holds the TEST-*.xml reports")
    parser.add_argument("--title", required=True)
    parser.add_argument("--out", help="also write the Markdown to this file")
    parser.add_argument("--require", action="append", default=[], help="test name (substring) that must have passed")
    parser.add_argument("--focus", action="append", default=[], help="class name substring to list in detail")
    args = parser.parse_args()

    cases = load_cases(args.results)
    counts = {key: sum(1 for c in cases if c["status"] == key) for key in ("passed", "failed", "error", "skipped")}

    lines = [f"### {args.title}", ""]
    if not cases:
        lines += ["No JUnit reports were found, so no tests ran.", ""]
    else:
        lines += [
            "| Total | Passed | Failed | Errors | Skipped |",
            "|---|---|---|---|---|",
            f"| {len(cases)} | {counts['passed']} | {counts['failed']} | {counts['error']} | {counts['skipped']} |",
            "",
        ]

    missing = []
    if args.require:
        lines += ["| Required test | Result |", "|---|---|"]
        for needle in args.require:
            hits = [c for c in cases if needle in c["name"]]
            if not hits:
                result = "NOT FOUND"
            elif all(c["status"] == "passed" for c in hits):
                result = "passed"
            else:
                result = ", ".join(sorted({c["status"] for c in hits if c["status"] != "passed"}))
            if result != "passed":
                missing.append(needle)
            where = hits[0]["class"] if hits else ""
            lines.append(f"| `{needle}` ({where}) | {result} |")
        lines.append("")

    focus = [c for c in cases if any(f in c["class"] for f in args.focus)]
    if focus:
        lines += ["| Class | Test | Result |", "|---|---|---|"]
        for c in focus:
            lines.append(f"| {c['class'].rsplit('.', 1)[-1]} | `{c['name']}` | {c['status']} |")
        lines.append("")

    bad = [c for c in cases if c["status"] in ("failed", "error")]
    if bad:
        lines += ["Failing tests:", ""]
        lines += [f"- `{c['class']}.{c['name']}` ({c['status']})" for c in bad[:50]]
        lines.append("")

    text = "\n".join(lines) + "\n"
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)

    if missing:
        print(f"required tests that did not pass: {missing}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
