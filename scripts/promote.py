"""Promotion helpers used by .github/workflows/promote.yml (and testable on a laptop).

    python scripts/promote.py set-tag deploy/helm/opspilot-app/values-staging.yaml sha-1a2b3c4
    python scripts/promote.py current-tag deploy/helm/opspilot-app/values-prod.yaml
    python scripts/promote.py was-in-staging 1a2b3c4

GitOps: promoting = changing `image.tag` in an environment's values file and committing it.
Argo CD then rolls it out. Only the tag line changes; comments and layout are kept.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

STAGING_VALUES = "deploy/helm/opspilot-app/values-staging.yaml"

# Tags we are willing to deploy: an immutable commit tag (staging) or a release version (prod).
SHA_TAG = re.compile(r"^sha-[0-9a-f]{7,40}$")
VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")

# `tag:` directly inside the top-level `image:` block (2-space indent), with optional quotes/comment.
TAG_LINE = re.compile(r'^(  tag:[ \t]*)("[^"\n]*"|\'[^\'\n]*\'|[^\s#]+)?([ \t]*(#.*)?)$', re.M)


class PromotionError(Exception):
    pass


def _image_block(text: str) -> tuple[int, int]:
    m = re.search(r"^image:[ \t]*(#.*)?$", text, re.M)
    if not m:
        raise PromotionError("no top-level `image:` block")
    start = m.end()
    nxt = re.search(r"^\S", text[start + 1:], re.M)
    end = start + 1 + nxt.start() if nxt else len(text)
    return start, end


def current_tag(text: str) -> str:
    start, end = _image_block(text)
    m = TAG_LINE.search(text, start, end)
    if not m or not m.group(2):
        raise PromotionError("no `image.tag` line")
    return m.group(2).strip("\"'")


def set_tag(text: str, tag: str) -> str:
    if not (SHA_TAG.match(tag) or VERSION.match(tag)):
        raise PromotionError(f"refusing to deploy tag {tag!r}: use sha-<commit> or X.Y.Z")
    start, end = _image_block(text)
    m = TAG_LINE.search(text, start, end)
    if not m:
        raise PromotionError("no `image.tag` line")
    new = f'{m.group(1)}"{tag}"{m.group(3) or ""}'
    return text[:m.start()] + new + text[m.end():]


def tags_in_history(log_patch: str) -> list[str]:
    """Tags that were ever set for staging, from `git log -p` of its values file (newest first)."""
    return [t.strip("\"'") for t in re.findall(r'^\+  tag:[ \t]*("[^"\n]*"|\'[^\'\n]*\'|[^\s#]+)', log_patch, re.M)]


def was_in_staging(short_sha: str, log_patch: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{7,40}", short_sha):
        raise PromotionError(f"not a commit SHA: {short_sha!r}")
    # Image tags use the 7-character short SHA (docker/metadata-action type=sha).
    return any(SHA_TAG.match(t) and t[4:11] == short_sha[:7] for t in tags_in_history(log_patch))


def main(argv: list[str]) -> int:
    try:
        match argv:
            case ["set-tag", path, tag]:
                p = Path(path)
                old = p.read_text(encoding="utf-8")
                new = set_tag(old, tag)
                if new == old:
                    print("unchanged")
                else:
                    p.write_text(new, encoding="utf-8")
                    print(f"{current_tag(old)} -> {tag}")
            case ["current-tag", path]:
                print(current_tag(Path(path).read_text(encoding="utf-8")))
            case ["was-in-staging", sha]:
                log = subprocess.run(["git", "log", "-p", "--format=", "--", STAGING_VALUES],
                                     capture_output=True, text=True, check=True).stdout
                if not was_in_staging(sha, log):
                    print(f"commit {sha} was never deployed to staging", file=sys.stderr)
                    return 1
                print(f"commit {sha} was deployed to staging")
            case _:
                print(__doc__, file=sys.stderr)
                return 2
    except PromotionError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
