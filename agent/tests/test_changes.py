from opspilot_agent.changes import services_touched
from opspilot_agent.models import FileChange

ALL = {"inventory", "orders"}
VALUES = "deploy/helm/opspilot-app/values.yaml"

FULL_CONTEXT_BUGGY = """@@ -30,9 +30,9 @@ services:
 services:
   inventory:
     enabled: true
     nodePort: 30001
     env:
-      BUGGY: "false"
+      BUGGY: "true"
   orders:
     enabled: true
"""


def touched(path, diff=""):
    return sorted(services_touched(FileChange(path, diff), ALL))


def test_values_change_in_inventory_block_blames_only_inventory():
    assert touched(VALUES, FULL_CONTEXT_BUGGY) == ["inventory"]


def test_values_change_without_enough_context_assumes_everything():
    short = '@@ -35,3 +35,3 @@ services:\n     env:\n-      BUGGY: "false"\n+      BUGGY: "true"\n'
    assert touched(VALUES, short) == ["inventory", "orders"]


def test_global_values_change_affects_everything():
    assert touched(VALUES, "@@ -10,2 +10,2 @@\n-replicas: 1\n+replicas: 2\n") == ["inventory", "orders"]


def test_comment_only_change_affects_nothing():
    assert touched(VALUES, "@@ -1,2 +1,2 @@\n-# old comment\n+# new comment\n") == []


def test_paths():
    assert touched("services/orders/app.py") == ["orders"]
    assert touched("deploy/helm/opspilot-app/templates/deployment.yaml") == ["inventory", "orders"]
    assert touched("deploy/helm/opspilot-app/values-prod.yaml", "x") == []
    assert touched("README.md") == []
    assert touched(".github/workflows/ci.yml") == []
