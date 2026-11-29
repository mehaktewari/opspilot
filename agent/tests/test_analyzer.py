"""Edge cases for the diagnosis rules, built from small hand-made incidents."""
from opspilot_agent.analyzer import Settings, diagnose
from opspilot_agent.models import Alert, Deploy, FileChange, Incident, ServiceSignals

DEPS = {"inventory": [], "orders": ["inventory"]}


def flat(v, until=1200):
    return [(float(t), v) for t in range(0, until + 1, 15)]


def stepped(before, after, at, until=1200):
    return [(float(t), after if t >= at else before) for t in range(0, until + 1, 15)]


def incident(services, deploys=(), alert_service="inventory"):
    return Incident(Alert("OpsPilotHighErrorRate", alert_service, 600), services, list(deploys), DEPS)


def healthy():
    return ServiceSignals(flat(0.0), flat(3.0), flat(0))


def code_change(sha, t, svc):
    return Deploy(sha, t, f"change {svc}", changes=[FileChange(f"services/{svc}/app.py", "+x")])


def test_single_blip_is_not_an_incident():
    sig = ServiceSignals([(0, 0.0), (15, 0.9), (30, 0.0), (45, 0.0)], flat(3.0), flat(0))
    d = diagnose(incident({"inventory": sig, "orders": healthy()}))
    assert d.verdict == "false_alarm"


def test_deploy_long_before_onset_is_not_blamed():
    # Onset at t=1050, deploy at t=0: 17.5 minutes earlier, outside the 15-minute window.
    inv = ServiceSignals(stepped(0, 0.5, 1050), flat(3.0), flat(0))
    d = diagnose(incident({"inventory": inv, "orders": healthy()}, [code_change("old1234", 0, "inventory")]))
    assert d.suspect_commit is None and d.verdict == "unknown"


def test_latest_of_two_suspects_wins_with_lower_confidence():
    inv = ServiceSignals(stepped(0, 0.5, 600), flat(3.0), flat(0))
    deploys = [code_change("first11", 400, "inventory"), code_change("second2", 540, "inventory")]
    d = diagnose(incident({"inventory": inv, "orders": healthy()}, deploys))
    assert d.suspect_commit == "second2"
    single = diagnose(incident({"inventory": inv, "orders": healthy()}, deploys[1:]))
    assert d.confidence < single.confidence


def test_deploy_to_the_other_service_is_ruled_out():
    inv = ServiceSignals(stepped(0, 0.5, 600), flat(3.0), flat(0))
    d = diagnose(incident({"inventory": inv, "orders": healthy()}, [code_change("ord0001", 550, "orders")]))
    assert d.suspect_commit is None
    assert any("ruled out" in e.detail and "ord0001" in e.detail for e in d.evidence)


def test_threshold_is_configurable():
    inv = ServiceSignals(stepped(0, 0.04, 600), flat(3.0), flat(0))
    assert diagnose(incident({"inventory": inv, "orders": healthy()})).verdict == "false_alarm"
    strict = diagnose(incident({"inventory": inv, "orders": healthy()}), Settings(error_threshold=0.02))
    assert strict.verdict == "unknown" and strict.root_cause_service == "inventory"


def test_topology_beats_timing_when_downstream_looks_first():
    """Scrape timing can make orders' errors show up a few seconds before inventory's.
    The dependency map, not the clock, must decide that inventory is the root cause."""
    inv = ServiceSignals(stepped(0, 0.5, 615), flat(3.0), flat(0))
    orders = ServiceSignals(stepped(0, 0.3, 600), flat(2.0), flat(0))
    d = diagnose(incident({"inventory": inv, "orders": orders}, alert_service="orders"))
    assert d.root_cause_service == "inventory"
    assert d.collateral_services == ["orders"]
    assert d.verdict == "dependency_failure"


def test_no_made_up_dependency_when_alerted_service_is_healthy():
    """Alert on inventory, but only orders is failing. inventory does not call orders, so the
    agent must not claim orders is 'upstream' of inventory."""
    orders = ServiceSignals(stepped(0, 0.5, 600), flat(2.0), flat(0))
    d = diagnose(incident({"inventory": healthy(), "orders": orders}, alert_service="inventory"))
    assert d.verdict != "dependency_failure"
    assert d.root_cause_service == "orders"
    assert "does not depend on" in d.summary
