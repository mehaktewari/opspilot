from conftest import REPO
from opspilot_agent.topology import dependencies_from_services, load_dependencies


def test_real_helm_values():
    deps = load_dependencies(REPO / "deploy/helm/opspilot-app/values.yaml")
    assert deps == {"inventory": [], "orders": ["inventory"]}


def test_url_parsing():
    services = {
        "a": {"env": {"B_URL": "http://b:8000", "NOT_A_LINK": "http://c", "SELF_URL": "http://a"}},
        "b": {"env": {"C_URL": "https://c.ns.svc.cluster.local/x"}},
        "c": {},
    }
    assert dependencies_from_services(services) == {"a": ["b"], "b": ["c"], "c": []}
