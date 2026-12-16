"""Check hard errors in changed Python files and lint their changed lines."""

import json
import os
import re
import subprocess
from pathlib import Path

RUFF = ["ruff", "check", "--isolated", "--no-cache", "--ignore-noqa"]
HARD_ERRORS = "E9,F63,F7,F82"


def git(*args, check=True):
    return subprocess.run(["git", *args], capture_output=True, check=check)


def comparison_base(event_name, event, head):
    if event_name not in {"pull_request", "push"}:
        raise SystemExit(f"Unsupported GitHub event: {event_name}")
    pull_request = event_name == "pull_request"
    sha = event.get("pull_request", {}).get("base", {}).get("sha", "") if pull_request else event.get("before", "")
    if pull_request or sha != "0" * len(head):
        commit = git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{sha}^{{commit}}", check=False)
        if commit.returncode:
            raise SystemExit(f"{event_name} base commit is unavailable: {sha or '(missing SHA)'}")
        return commit.stdout.decode().strip()

    default = event["repository"]["default_branch"]
    ref = f"refs/remotes/origin/{default}"
    if git("show-ref", "--verify", "--quiet", ref, check=False).returncode:
        ref = f"refs/heads/{default}"
    fork = git("merge-base", ref, head, check=False)
    if fork.returncode == 0:
        return fork.stdout.decode().strip()
    if (git("rev-parse", "--is-shallow-repository").stdout.strip() == b"false"
            and git("rev-list", "--all", "--max-count=2", head).stdout.splitlines() == [head.encode()]):
        print("No comparison base for the repository's only root commit. Checking hard errors only.", flush=True)
        return None
    raise SystemExit(f"Cannot find a merge base between {ref} and the pushed commit.")


def changed_python_lines(base, head):
    raw = git(
        "diff", "--raw", "--no-abbrev", "-z", "-M", "--no-ext-diff", "--diff-filter=AMRT",
        base, head, "--").stdout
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
        patch = git("diff", "-U0", "--inter-hunk-context=0", "--no-ext-diff", "-M",
                    "--no-color", "--no-textconv", "--text", "--diff-algorithm=myers",
                    "--no-indent-heuristic", old_blob.decode(), new_blob.decode(), "--").stdout
        lines = set()
        for start, count in re.findall(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", patch, re.MULTILINE):
            lines.update(range(int(start), int(start) + int(count or 1)))
        changed[path] = lines
    return changed


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    event_name = os.environ["GITHUB_EVENT_NAME"]
    head = git("rev-parse", "HEAD").stdout.decode("ascii").strip()
    if event_name == "push" and event["after"] != head:
        raise SystemExit("Checked-out HEAD does not match the push after SHA.")
    base = comparison_base(event_name, event, head)
    if base is None:
        return subprocess.call([*RUFF, "--select", HARD_ERRORS, "."])
    changed = changed_python_lines(base, head)
    if not changed:
        return 0
    hard_errors = subprocess.call([*RUFF, "--select", HARD_ERRORS, "--", *changed])
    if hard_errors:
        return hard_errors
    result = subprocess.run([*RUFF, "--output-format", "json", "--", *changed], stdout=subprocess.PIPE, check=False)
    if result.returncode not in (0, 1):
        return result.returncode
    found = False
    for issue in json.loads(result.stdout):
        path = os.path.relpath(issue["filename"])
        row = issue["location"]["row"]
        end_row = issue["end_location"]["row"]
        lines = changed[path]
        if lines is None or not lines.isdisjoint(range(row, end_row + 1)):
            found = True
            print(f"{path!r}:{row}:{issue['location']['column']}: {issue['code']} {issue['message']}")
    return int(found)


if __name__ == "__main__":
    raise SystemExit(main())
