"""Rule-based incident diagnosis.

1. Which services are failing, and since when?
2. Which failing service is the root cause, and which fail only because they call it?
3. Did a deploy that touched the root cause land just before the failures started?
4. Propose the smallest safe action: revert that commit, or point a human at the right place.
"""
from __future__ import annotations

from dataclasses import dataclass

from .changes import deploy_services
from .models import Diagnosis, Evidence, Incident, ProposedAction, Series


@dataclass
class Settings:
    error_threshold: float = 0.05      # same 5% as the OpsPilotHighErrorRate alert
    sustain_points: int = 2            # consecutive points above threshold to count as "failing"
    min_request_rate: float = 0.1      # below this rps, a few errors are noise, not an incident
    deploy_lookback_s: float = 900     # deploys up to 15 min before onset are suspects
    deploy_slack_s: float = 60         # clocks differ a little; allow a deploy just after onset
    recent_deploy_s: float = 300       # within 5 min of onset: stronger suspicion


def _onset(series: Series, threshold: float, sustain: int) -> float | None:
    run = 0
    for i, (t, v) in enumerate(series):
        run = run + 1 if v > threshold else 0
        if run >= sustain:
            return series[i - sustain + 1][0]
    return None


def _peak(series: Series) -> float:
    return max((v for _, v in series), default=0.0)


def _restarts_between(series: Series, start: float, end: float) -> float:
    pts = [v for t, v in series if start <= t <= end]
    return (max(pts) - min(pts)) if len(pts) >= 2 else 0.0


def _upstream_closure(service: str, deps: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(deps.get(service, []))
    while stack:
        s = stack.pop()
        if s not in seen:
            seen.add(s)
            stack.extend(deps.get(s, []))
    return seen


def _fmt_t(t: float, ref: float) -> str:
    d = int(round(t - ref))
    return f"{abs(d)}s {'before' if d < 0 else 'after'} onset" if d else "at onset"


def _after(dt: float) -> str:
    """Describe how long after a deploy the failures began (dt = onset - deploy time)."""
    d = int(round(dt))
    if d > 0:
        return f"{d}s after"
    if d < 0:
        return f"{-d}s before (clock skew between Git and the cluster)"
    return "right as"


def diagnose(incident: Incident, settings: Settings | None = None) -> Diagnosis:
    s = settings or Settings()
    evidence: list[Evidence] = []
    services = incident.services
    all_names = set(services)

    # 1. Failing services and when each started failing.
    onsets: dict[str, float] = {}
    for name, sig in services.items():
        t = _onset(sig.error_rate, s.error_threshold, s.sustain_points)
        if t is not None:
            onsets[name] = t
            evidence.append(Evidence("metric",
                f"{name}: error rate above {s.error_threshold:.0%} from t={int(t)} "
                f"(peak {_peak(sig.error_rate):.0%}, peak traffic {_peak(sig.request_rate):.2f} rps)"))

    real = {n: t for n, t in onsets.items() if _peak(services[n].request_rate) >= s.min_request_rate}
    if not real:
        why = ("error rate never stayed above the threshold" if not onsets
               else "errors came from a handful of requests on almost no traffic")
        evidence.append(Evidence("metric", f"No sustained failure with real traffic: {why}."))
        return Diagnosis(
            verdict="false_alarm",
            summary=f"No action needed: {why}. The {incident.alert.name} alert for "
                    f"{incident.alert.service} looks like noise.",
            root_cause_service=None, collateral_services=[], suspect_commit=None,
            confidence=0.7, evidence=evidence,
            action=ProposedAction("none", reason="no sustained, real-traffic failure"))

    # 2. Root cause = failing service none of whose upstream dependencies are failing.
    deps = incident.dependencies
    roots = [n for n in real if not (_upstream_closure(n, deps) & set(real))]
    root = min(roots, key=lambda n: (real[n], n)) if roots else min(real, key=lambda n: (real[n], n))
    collateral = sorted(n for n in real if n != root)
    onset = real[root]
    for c in collateral:
        if root in _upstream_closure(c, deps):
            evidence.append(Evidence("topology",
                f"{c} calls {root} (directly or indirectly), so its errors are a side effect."))

    # 3. Restarts on the root service around the incident.
    restarts = _restarts_between(services[root].restarts, onset - 300, onset + 600)
    if restarts:
        evidence.append(Evidence("restarts", f"{root} containers restarted {int(restarts)} time(s) around onset."))

    # 4. Deploys that landed shortly before onset and touched the root service.
    suspects = []
    for d in sorted(incident.deploys, key=lambda d: d.time):
        dt = onset - d.time
        if not (-s.deploy_slack_s <= dt <= s.deploy_lookback_s):
            continue
        touched = deploy_services(d, all_names)
        when = _fmt_t(d.time, onset)
        if root in touched:
            suspects.append((d, touched))
            evidence.append(Evidence("deploy", f"{d.commit} \"{d.message}\" ({when}) changed {root}."))
        else:
            what = ", ".join(sorted(touched)) if touched else "no running service"
            evidence.append(Evidence("deploy", f"{d.commit} \"{d.message}\" ({when}) ruled out: it touches {what}."))

    if suspects:
        d, touched = suspects[-1]               # the latest suspect before onset
        dt = onset - d.time
        conf = 0.6 + (0.2 if touched == {root} else 0.0) + (0.1 if dt <= s.recent_deploy_s else 0.0)
        if len(suspects) > 1:
            conf -= 0.1
        side = f" {', '.join(collateral)} {'is' if len(collateral) == 1 else 'are'} failing only because {'it calls' if len(collateral) == 1 else 'they call'} {root}." if collateral else ""
        return Diagnosis(
            verdict="bad_deploy",
            summary=f"{root} started failing {_after(dt)} commit {d.commit} (\"{d.message}\") was deployed."
                    f"{side} Reverting {d.commit} should restore service.",
            root_cause_service=root, collateral_services=collateral, suspect_commit=d.commit,
            confidence=round(min(conf, 0.95), 2), evidence=evidence,
            action=ProposedAction("git_revert", d.commit,
                                  f"latest change to {root} before errors began; revert through Git so Argo CD rolls it back"))

    if restarts:
        return Diagnosis(
            verdict="resource_pressure",
            summary=f"{root} is failing and its pods keep restarting, with no recent deploy to blame. "
                    f"Likely out of memory or killed by probes on a busy node.",
            root_cause_service=root, collateral_services=collateral, suspect_commit=None,
            confidence=0.6, evidence=evidence,
            action=ProposedAction("investigate", root,
                                  "check pod events, memory limits and node pressure (kubectl describe pod, docker stats)"))

    alerted = incident.alert.service
    if root != alerted and root not in _upstream_closure(alerted, deps):
        # The alerted service isn't failing and doesn't call the one that is: don't invent a link.
        return Diagnosis(
            verdict="unknown",
            summary=f"The alert is for {alerted}, but {alerted}'s own error rate looks normal. "
                    f"The service actually failing is {root}, which {alerted} does not depend on. "
                    f"Check the alert's labels, and investigate {root}.",
            root_cause_service=root, collateral_services=collateral, suspect_commit=None,
            confidence=0.3, evidence=evidence,
            action=ProposedAction("investigate", root,
                                  f"{root} is failing with no recent deploy or restart to explain it"))

    if root != alerted:
        return Diagnosis(
            verdict="dependency_failure",
            summary=f"The alert is for {incident.alert.service}, but the problem is upstream in {root}, "
                    f"which it depends on. No recent deploy explains {root} failing.",
            root_cause_service=root, collateral_services=collateral, suspect_commit=None,
            confidence=0.5, evidence=evidence,
            action=ProposedAction("investigate", root, f"look at {root}'s logs and its own dependencies"))

    return Diagnosis(
        verdict="unknown",
        summary=f"{root} is failing, but no recent deploy or restart explains it. Needs a human.",
        root_cause_service=root, collateral_services=collateral, suspect_commit=None,
        confidence=0.3, evidence=evidence,
        action=ProposedAction("investigate", root, "check logs and recent config changes outside Git"))
