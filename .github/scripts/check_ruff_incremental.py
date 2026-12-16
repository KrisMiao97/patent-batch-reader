"""Report Ruff diagnostics on lines introduced by a GitHub Actions event."""

import json
import os
import re
import subprocess
from pathlib import Path


def git(*args, check=True, input_bytes=None):
    return subprocess.run(
        ["git", *args], input=input_bytes, capture_output=True, check=check
    )


def comparison_base(event_name, event):
    if event_name == "pull_request":
        # Checkout uses the synthetic merge commit, whose first parent is the base.
        return "HEAD^1"
    if event_name != "push":
        raise SystemExit(f"Unsupported GitHub event: {event_name}")
    before = event["before"]
    if before.strip("0") and git("cat-file", "-e", f"{before}^{{commit}}", check=False).returncode == 0:
        return before

    # A new or force-pushed branch may have no usable before commit.
    default = event["repository"]["default_branch"]
    if event["ref"] != f"refs/heads/{default}":
        fork = git("merge-base", f"refs/remotes/origin/{default}", "HEAD", check=False)
        if fork.returncode == 0:
            print("Push base unavailable. Comparing with the default-branch merge base.")
            return fork.stdout.decode("ascii").strip()
    print("Push base unavailable. Comparing with the empty tree.")
    return git("hash-object", "-w", "-t", "tree", "--stdin", input_bytes=b"").stdout.decode("ascii").strip()


def changed_python_lines(base, head):
    raw = git(
        "diff", "--raw", "--no-abbrev", "-z", "--find-renames", "--diff-filter=AMRT",
        base, head, "--",
    ).stdout
    records = iter(raw.split(b"\0")[:-1])
    changed = {}
    regular = {b"100644", b"100755"}
    # Raw diff records carry old/new blob IDs and preserve unusual file names.
    for header in records:
        old_mode, new_mode, old_blob, new_blob, status = header[1:].split()
        old_path = next(records)
        path = os.fsdecode(next(records) if status.startswith(b"R") else old_path)
        if not path.endswith(".py") or new_mode not in regular:
            continue
        if old_mode not in regular or not old_path.endswith(b".py"):
            changed[path] = None  # Every line in a new Python file is in scope.
            continue
        if old_blob == new_blob:
            continue
        patch = git(
            "diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--text",
            "--diff-algorithm=myers", "--no-indent-heuristic",
            old_blob.decode("ascii"), new_blob.decode("ascii"), "--",
        ).stdout
        lines = set()
        for start, count in re.findall(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", patch, re.MULTILINE):
            lines.update(range(int(start), int(start) + (int(count) if count else 1)))
        if lines:
            changed[path] = lines
    return changed


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    event_name = os.environ["GITHUB_EVENT_NAME"]
    head = git("rev-parse", "HEAD").stdout.decode("ascii").strip()
    if event_name == "push" and event["after"] != head:
        raise SystemExit("Checked-out HEAD does not match the push after SHA.")
    changed = changed_python_lines(comparison_base(event_name, event), head)
    if not changed:
        print("No added or modified Python lines.")
        return 0

    result = subprocess.run(
        ["ruff", "check", "--isolated", "--no-cache", "--ignore-noqa",
         "--output-format", "json", "--", *changed],
        stdout=subprocess.PIPE, encoding="utf-8", check=False,
    )
    if result.returncode not in (0, 1):
        return result.returncode
    found = False
    for issue in json.loads(result.stdout):
        path = os.path.relpath(issue["filename"])
        row = issue["location"]["row"]
        if changed[path] is None or row in changed[path]:
            found = True
            column = issue["location"]["column"]
            print(f"{path!r}:{row}:{column}: {issue['code']} {issue['message']}")
    return int(found)


if __name__ == "__main__":
    raise SystemExit(main())
