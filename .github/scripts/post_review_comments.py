#!/usr/bin/env python3
"""Post parsed review findings as inline comments on a pull request's diff.

Reads the PR's unified diff and the findings.json produced by
gwdg_pr_review.py, and anchors each finding as a GitHub review comment on the
corresponding line of the diff (REST API: path + line + side=RIGHT). Findings
whose location is not part of the diff are skipped; the summary comment posted
by the workflow always contains the full review.

Configuration (all via environment):
  GH_TOKEN             required, token with pull-requests: write permission
  GITHUB_REPOSITORY    owner/repo
  PR_NUMBER            pull request number
  DIFF_PATH            unified diff of the PR
  FINDINGS_PATH        findings.json from gwdg_pr_review.py
  MAX_INLINE_COMMENTS  cap on inline comments per run, to avoid spam (default 20)
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
PR_NUMBER = os.environ.get("PR_NUMBER", "")
DIFF_PATH = os.environ.get("DIFF_PATH", "pr.diff")
FINDINGS_PATH = os.environ.get("FINDINGS_PATH", "findings.json")

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def fail(message):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def env_int(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return int(raw)
    except ValueError:
        fail(f"{name} must be an integer, got {raw!r}")


def parse_diff(diff):
    """Map each file in the diff to the set of new-side line numbers that are
    part of a hunk (context and added lines). Those are the lines a review
    comment can be anchored to with side=RIGHT."""
    commentable = {}
    current = None
    submodule = False
    new_line = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current = None
            submodule = False
        elif line.startswith("index ") and line.rstrip().endswith("160000"):
            submodule = True  # gitlink/submodule pointer: not commentable
        elif line.startswith("+++ ") and not submodule:
            path = line[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
            current = None if path == "/dev/null" else path
            if current is not None:
                commentable.setdefault(current, set())
        elif line.startswith("@@"):
            match = HUNK_RE.match(line)
            if match and current is not None:
                new_line = int(match.group(1))
        elif current is not None:
            if line.startswith("+"):
                commentable[current].add(new_line)
                new_line += 1
            elif line.startswith(" "):
                commentable[current].add(new_line)
                new_line += 1
            elif line.startswith("-") or line.startswith("\\"):
                pass  # old-side-only line / "\ No newline at end of file"
    return commentable


def clamp_range(lines, start, end):
    """Return the largest contiguous run of commentable lines starting at
    `start` and not extending past `end`.

    GitHub rejects a multi-line comment when any line in the range is not part
    of the diff, so a range reported by the model is clipped to lines that are
    actually commentable. Returns (start, hi) or None if `start` itself is not
    commentable."""
    if start not in lines:
        return None
    hi = start
    if end and end > start:
        while hi + 1 <= end and (hi + 1) in lines:
            hi += 1
    return start, hi


def github_api(token, method, path, payload=None):
    request = urllib.request.Request(
        f"{GITHUB_API}{path}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method=method,
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def main():
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        fail("GH_TOKEN is not set")
    if not REPO or not PR_NUMBER:
        fail("GITHUB_REPOSITORY and PR_NUMBER must be set")
    max_inline = env_int("MAX_INLINE_COMMENTS", 20)

    try:
        with open(DIFF_PATH, encoding="utf-8", errors="replace") as handle:
            commentable = parse_diff(handle.read())
    except OSError as exc:
        fail(f"cannot read diff at {DIFF_PATH}: {exc}")

    try:
        with open(FINDINGS_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"cannot read findings at {FINDINGS_PATH}: {exc}")

    findings = data.get("findings", [])
    if not findings:
        print("no findings to post inline")
        return 0

    try:
        pull = github_api(token, "GET", f"/repos/{REPO}/pulls/{PR_NUMBER}")
        commit_id = pull["head"]["sha"]
    except (urllib.error.URLError, KeyError, json.JSONDecodeError) as exc:
        warn(f"cannot fetch PR head sha, skipping inline comments: {exc}")
        return 0

    model = data.get("model", "unknown")

    # group findings that point at the same line (range) into one comment
    groups = {}
    order = []
    for finding in findings:
        key = (finding.get("path", ""), finding.get("line"), finding.get("end_line"))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(finding)

    posted = skipped = 0
    for key in order[:max_inline]:
        path, line, end_line = key
        lines = commentable.get(path)
        span = clamp_range(lines, line, end_line) if lines else None
        if span is None:
            skipped += len(groups[key])
            print(f"skip (line not in diff): {path}:{line}")
            continue
        start, line = span

        bullets = "\n".join(
            f"- **{f.get('severity', 'medium')}** — {f.get('text', '')}"
            for f in groups[key]
        )
        body = (
            f"{bullets}\n\n"
            f"<sub>Automated review by `{model}` via GWDG AcademicCloud — "
            "see the summary comment for the full review.</sub>"
        )
        payload = {
            "body": body,
            "commit_id": commit_id,
            "path": path,
            "line": line,
            "side": "RIGHT",
        }
        if line != start:
            payload["start_line"] = start
            payload["start_side"] = "RIGHT"

        try:
            github_api(
                token,
                "POST",
                f"/repos/{REPO}/pulls/{PR_NUMBER}/comments",
                payload,
            )
            posted += 1
            print(
                f"posted inline comment: {path}:{start}"
                + (f"-{line}" if line != start else "")
            )
        except urllib.error.HTTPError as exc:
            skipped += len(groups[key])
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            warn(f"could not comment on {path}:{line}: HTTP {exc.code}: {detail}")
        except urllib.error.URLError as exc:
            warn(f"could not reach GitHub API: {exc}")
            break

    if len(order) > max_inline:
        skipped += sum(len(groups[k]) for k in order[max_inline:])
        warn(f"only the first {max_inline} locations were posted inline")
    print(f"posted {posted} inline comments, skipped {skipped} findings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
