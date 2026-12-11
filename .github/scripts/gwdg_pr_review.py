#!/usr/bin/env python3
"""Generate a code review for a diff using the GWDG AcademicCloud (SAIA) API.

Reads a unified diff, asks an LLM hosted at GWDG to review it, and writes the
review to a markdown file for the workflow to post as a PR comment. Findings
are additionally parsed into a JSON file (FINDINGS_PATH) so that
post_review_comments.py can anchor them as inline comments on the diff lines.

Configuration (all via environment):
  ACADEMICCLOUD_API_KEY  required, the SAIA API key
  GWDG_MODEL             model id, see https://chat-ai.academiccloud.de/v1/models
  GWDG_API_URL           chat completions endpoint
  GWDG_MAX_TOKENS        max completion tokens (reasoning models can otherwise
                         burn the whole budget on reasoning and return no content)
  GWDG_REASONING_EFFORT  reasoning effort for thinking models; "none" disables
                         chain-of-thought so the review lands in "content".
                         Set to "" to omit the parameter entirely (some models
                         reject it).
  GWDG_REVIEW_CONTEXT    repository-specific review instructions appended to
                         the system prompt (stack, focus areas, conventions)
  GWDG_ALLOW_SKIP        when "1", a missing API key prints a warning and exits
                         0 instead of failing; for public repositories where
                         pull requests from forks do not receive secrets
  DIFF_PATH              input diff file
  REVIEW_PATH            output markdown file
  FINDINGS_PATH          output JSON file with parsed findings
  MAX_DIFF_CHARS         diff is truncated beyond this, to stay within context
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request


def fail(message):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def env_int(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return int(raw)
    except ValueError:
        fail(f"{name} must be an integer, got {raw!r}")


API_URL = os.environ.get(
    "GWDG_API_URL", "https://chat-ai.academiccloud.de/v1/chat/completions"
)
MODEL = os.environ.get("GWDG_MODEL", "deepseek-v4.1-flash-1017")
MAX_TOKENS = env_int("GWDG_MAX_TOKENS", 8192)
REASONING_EFFORT = os.environ.get("GWDG_REASONING_EFFORT", "none")
DIFF_PATH = os.environ.get("DIFF_PATH", "pr.diff")
REVIEW_PATH = os.environ.get("REVIEW_PATH", "review.md")
FINDINGS_PATH = os.environ.get("FINDINGS_PATH", "findings.json")
MAX_DIFF_CHARS = env_int("MAX_DIFF_CHARS", 60000)
TIMEOUT = env_int("GWDG_TIMEOUT", 300)

BASE_SYSTEM_PROMPT = """\
You are reviewing a pull request.

Report only findings that matter:
  - correctness bugs, including broken error handling, off-by-one mistakes and
    wrong API semantics
  - security problems, exposed secrets, permissions that are too broad
  - things that will break at runtime or during deployment
  - backward-compatibility breaks in public APIs, CLIs, config formats or data
    migrations
  - missing tests for changed behaviour, where the repository has a test suite

Do not report style preferences, formatting, or trivia. Do not restate what the
diff does. If a change looks fine, say so briefly instead of inventing issues.

Format your answer as markdown:
  - one short paragraph summarising the change
  - then a `## Findings` section with one bullet per finding. Each bullet MUST
    start with the location in backticks, exactly `path:line` (or `path:start-end`
    for a range), relative to the repository root, followed by the severity in
    bold, e.g.:
      - `path/to/file.py:42` **medium** — what is wrong. Fix: the concrete fix.
    Use a line that is part of this diff (a changed or added line), so the
    finding can be anchored as an inline comment.
  - if there is nothing worth reporting, write `No blocking issues found.`

You are reviewing a diff only, without access to the rest of the repository, so \
do not speculate about code you cannot see. Flag uncertainty explicitly.\
"""

REVIEW_CONTEXT = os.environ.get("GWDG_REVIEW_CONTEXT", "").strip()
SYSTEM_PROMPT = BASE_SYSTEM_PROMPT + (
    f"\n\nRepository context:\n{REVIEW_CONTEXT}" if REVIEW_CONTEXT else ""
)
ALLOW_SKIP = os.environ.get("GWDG_ALLOW_SKIP") == "1"


LOCATION_RE = re.compile(r"`([^`]+):(\d+)(?:-(\d+))?`")
SEVERITY_RE = re.compile(r"\*\*(high|medium|low)\*\*", re.IGNORECASE)
BULLET_RE = re.compile(r"^\s*[-*+]\s+")
FINDINGS_HEADING_RE = re.compile(r"^#{2,3}\s+findings\b", re.IGNORECASE)


def parse_findings(review):
    """Extract findings from the markdown review into a JSON-serialisable list.

    Expects a `## Findings` section whose bullets start with a `path:line`
    location in backticks followed by a **severity** marker. Bullets without a
    parseable location are skipped (they can still appear in the summary
    comment, just not as inline comments).
    """
    findings = []
    in_findings = False
    bullet = None

    def flush():
        nonlocal bullet
        if bullet is None:
            return
        text, raw = bullet
        bullet = None
        match = LOCATION_RE.search(raw)
        if not match:
            return
        severity = SEVERITY_RE.search(raw)
        # strip the location and severity markers from the text so it can be
        # reused verbatim in an inline comment body
        clean = LOCATION_RE.sub("", text)
        clean = SEVERITY_RE.sub("", clean)
        clean = re.sub(r"\s+", " ", clean).strip(" —-")
        findings.append(
            {
                "path": match.group(1).strip(),
                "line": int(match.group(2)),
                "end_line": int(match.group(3)) if match.group(3) else None,
                "severity": severity.group(1).lower() if severity else "medium",
                "text": clean,
            }
        )

    for line in review.splitlines():
        if line.startswith("#"):
            flush()
            in_findings = bool(FINDINGS_HEADING_RE.match(line))
            continue
        if not in_findings:
            continue
        match = BULLET_RE.match(line)
        if match:
            flush()
            text = line[match.end() :].strip()
            bullet = [text, text]
        elif bullet is not None and line.strip():
            # continuation of the previous bullet, whatever the indentation
            bullet[0] += " " + line.strip()
            bullet[1] += " " + line.strip()
    flush()
    return findings


def main():
    api_key = os.environ.get("ACADEMICCLOUD_API_KEY")
    if not api_key:
        if ALLOW_SKIP:
            print(
                "::warning::ACADEMICCLOUD_API_KEY is not available (pull "
                "requests from forks do not receive repository secrets); "
                "skipping the automated review"
            )
            return 0
        fail("ACADEMICCLOUD_API_KEY is not set")

    try:
        with open(DIFF_PATH, encoding="utf-8", errors="replace") as handle:
            diff = handle.read()
    except OSError as exc:
        fail(f"cannot read diff at {DIFF_PATH}: {exc}")

    if not diff.strip():
        print("diff is empty, nothing to review")
        return 0

    note = ""
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS]
        note = (
            f"\n\n_Note: the diff was truncated to {MAX_DIFF_CHARS} characters, "
            "so later files in this pull request were not reviewed._"
        )
        print(f"diff truncated to {MAX_DIFF_CHARS} chars", file=sys.stderr)

    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Review this diff:\n\n```diff\n{diff}\n```"},
        ],
        "temperature": 0.1,
        "max_tokens": MAX_TOKENS,
    }
    if REASONING_EFFORT:
        payload["reasoning_effort"] = REASONING_EFFORT

    request = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:2000]
        fail(f"API returned HTTP {exc.code}: {detail}")
    except (urllib.error.URLError, TimeoutError) as exc:
        fail(f"could not reach {API_URL}: {exc}")
    except json.JSONDecodeError as exc:
        fail(f"API response was not JSON: {exc}")

    try:
        # reasoning models may put everything in "reasoning" and leave "content"
        # null when the token budget runs out; treat that as an empty review
        review = (body["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, AttributeError):
        fail(f"unexpected API response shape: {json.dumps(body)[:2000]}")

    if not review:
        fail(
            f"model {MODEL} returned an empty review (reasoning-only response); "
            f"increase GWDG_MAX_TOKENS (currently {MAX_TOKENS})"
        )

    usage = body.get("usage", {})
    footer = (
        f"\n\n<sub>Reviewed by `{MODEL}` via "
        "[GWDG AcademicCloud](https://docs.hpc.gwdg.de/services/ai-services/saia/index.html). "
        f"Tokens: {usage.get('prompt_tokens', '?')} in / "
        f"{usage.get('completion_tokens', '?')} out. "
        "Automated review, not a substitute for human review.</sub>"
    )

    with open(REVIEW_PATH, "w", encoding="utf-8") as handle:
        handle.write(review + note + footer + "\n")

    findings = parse_findings(review)
    with open(FINDINGS_PATH, "w", encoding="utf-8") as handle:
        json.dump({"model": MODEL, "findings": findings}, handle, indent=2)
        handle.write("\n")

    print(f"wrote review to {REVIEW_PATH} ({len(review)} chars)")
    print(f"wrote {len(findings)} parsed findings to {FINDINGS_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
