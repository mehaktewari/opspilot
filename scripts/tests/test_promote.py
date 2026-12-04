import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import promote  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "opspilot-app"

STAGING = """# Staging
image:
  prefix: ghcr.io/mehaktewari/opspilot-
  tag: main           # CI will pin this to a commit SHA once images are published
  pullPolicy: Always

services:
  inventory:
    tag: not-this-one
"""


def test_set_tag_changes_only_the_image_tag():
    out = promote.set_tag(STAGING, "sha-1a2b3c4")
    assert '  tag: "sha-1a2b3c4" ' in out
    assert "tag: not-this-one" in out                      # nested keys untouched
    assert out == STAGING.replace("  tag: main ", '  tag: "sha-1a2b3c4" ')
    assert promote.current_tag(out) == "sha-1a2b3c4"


def test_set_tag_keeps_other_comments():
    text = 'image:\n  tag: "1.0.0"  # prod release\n'
    assert promote.set_tag(text, "1.1.0") == 'image:\n  tag: "1.1.0"  # prod release\n'


def test_set_tag_is_idempotent():
    once = promote.set_tag(STAGING, "sha-1a2b3c4")
    assert promote.set_tag(once, "sha-1a2b3c4") == once


@pytest.mark.parametrize("tag", ["latest", "main", "sha-XYZ1234", "sha-123", "v1.0.0", "1.0", "01.2.3",
                                 "1.0.0-rc1", "sha-1a2b3c4\nimage: evil", ""])
def test_only_immutable_tags_are_accepted(tag):
    with pytest.raises(promote.PromotionError):
        promote.set_tag(STAGING, tag)


def test_missing_image_block_is_an_error():
    with pytest.raises(promote.PromotionError):
        promote.set_tag("replicas: 1\n", "1.0.0")


def test_real_values_files_can_be_promoted():
    for name in ("values-staging.yaml", "values-prod.yaml"):
        text = (CHART / name).read_text()
        out = promote.set_tag(text, "sha-abcdef1" if "staging" in name else "9.9.9")
        assert out.count("\n") == text.count("\n")
        assert promote.current_tag(out) in ("sha-abcdef1", "9.9.9")


LOG = '''diff --git a/v b/v
@@ -3 +3 @@
-  tag: "sha-1111111"
+  tag: "sha-2222222"
diff --git a/v b/v
@@ -3 +3 @@
-  tag: main
+  tag: "sha-1111111"
'''


def test_history_lists_every_staging_tag():
    assert promote.tags_in_history(LOG) == ["sha-2222222", "sha-1111111"]


@pytest.mark.parametrize("sha,expected", [("1111111", True), ("2222222abcdef", True), ("3333333", False),
                                          ("111111", False)])
def test_was_in_staging(sha, expected):
    if len(sha) < 7:
        with pytest.raises(promote.PromotionError):
            promote.was_in_staging(sha, LOG)
    else:
        assert promote.was_in_staging(sha, LOG) is expected


def test_was_in_staging_against_real_git(tmp_path, monkeypatch):
    def git(*a):
        return subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.invalid"); git("config", "user.name", "t")
    values = tmp_path / promote.STAGING_VALUES
    values.parent.mkdir(parents=True)
    values.write_text(STAGING)
    git("add", "-A"); git("commit", "-q", "-m", "base")
    assert promote.main(["set-tag", str(values), "sha-abc1234"]) == 0
    git("commit", "-qam", "deploy(staging)")
    monkeypatch.chdir(tmp_path)
    assert promote.main(["was-in-staging", "abc1234"]) == 0
    assert promote.main(["was-in-staging", "def5678"]) == 1
