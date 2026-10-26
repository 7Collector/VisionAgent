from __future__ import annotations

from visionagent.audit.impact import apply_impact, rank_key, score
from visionagent.audit.models import AuditFinding, FindingLocation, FindingSource, Screen
from visionagent.core.models import Rect, Severity

W, H = 1000, 2000
SCREENS = {
    "s001": Screen(id="s001", fingerprint="home", width=W, height=H, visits=16),
    "s002": Screen(id="s002", fingerprint="detail", width=W, height=H, visits=11),
    "s004": Screen(id="s004", fingerprint="settings", width=W, height=H, visits=2),
    "s007": Screen(id="s007", fingerprint="cities", width=W, height=H, visits=2),
}


def _contrast(ratio: float, *, screen: str = "s004", role: str = "text", rid: str = "text1",
              box: Rect | None = None, occurrences: int = 1, severity: Severity = Severity.MEDIUM) -> AuditFinding:
    f = AuditFinding(
        id="", source=FindingSource.DETERMINISTIC, severity=severity, title=f"Text contrast {ratio}:1",
        rule_id="BASE-CONTRAST-01", screen_id=screen, bbox=box or Rect(left=100, top=100, right=400, bottom=150),
        element_key=f"{role}|app:id/{rid}|x", metrics={"ratio": ratio, "limit": 4.5, "fg": "#777777", "bg": "#444444"},
        occurrences=occurrences,
    )
    f.locations = [FindingLocation(screen_id=screen, occurrences=occurrences)]
    return f


class TestScore:
    def test_further_below_threshold_scores_higher(self) -> None:
        far, _, _ = score(_contrast(2.3), SCREENS)
        near, _, _ = score(_contrast(4.3), SCREENS)
        assert far > near

    def test_prominent_elements_score_higher(self) -> None:
        button, _, _ = score(_contrast(3.5, role="button", rid="primary_cta",
                                       box=Rect(left=0, top=0, right=1000, bottom=300)), SCREENS)
        caption, why, _ = score(_contrast(3.5, rid="summary"), SCREENS)
        assert button > caption
        assert any("secondary text" in w for w in why)

    def test_reach_root_and_occurrences(self) -> None:
        root, why, _ = score(_contrast(3.5, screen="s001"), SCREENS, root_screen="s001")
        rare, _, _ = score(_contrast(3.5, screen="s004"), SCREENS, root_screen="s001")
        assert root > rare and any("root screen" in w for w in why)
        many = _contrast(3.5, occurrences=6)
        many.locations = [FindingLocation(screen_id="s004", occurrences=3), FindingLocation(screen_id="s007", occurrences=3)]
        spread, why, _ = score(many, SCREENS)
        assert spread > rare and any("6 places on 2 screens" in w for w in why)

    def test_model_confidence_discounts(self) -> None:
        def model(conf: float, verified: bool | None = None) -> AuditFinding:
            return AuditFinding(id="", source=FindingSource.MODEL, severity=Severity.MEDIUM, title="t",
                                screen_id="s002", confidence=conf, verified=verified)
        assert score(model(0.95), SCREENS)[0] > score(model(0.55), SCREENS)[0]
        assert score(model(0.55, verified=True), SCREENS)[0] > score(model(0.55), SCREENS)[0]

    def test_crash_is_always_top(self) -> None:
        crash = AuditFinding(id="", source=FindingSource.CRASH, severity=Severity.CRITICAL, title="Crash")
        assert score(crash, SCREENS)[0] >= 0.95


class TestApplyImpact:
    def test_marginal_miss_is_lowered_and_explained(self) -> None:
        f = _contrast(4.3)
        apply_impact([f], SCREENS)
        assert f.severity == Severity.LOW and f.base_severity == Severity.MEDIUM
        assert "just below" in f.impact_reason and "lowered to low" in f.impact_reason
        assert 0.0 <= (f.impact or 0) <= 1.0

    def test_high_impact_is_raised_one_level_but_never_to_critical(self) -> None:
        big = Rect(left=0, top=0, right=1000, bottom=600)
        f = _contrast(1.6, screen="s001", role="button", rid="cta", box=big, occurrences=8)
        f.locations = [FindingLocation(screen_id=s, occurrences=2) for s in ("s001", "s002", "s004", "s007")]
        apply_impact([f], SCREENS, root_screen="s001")
        assert f.severity == Severity.HIGH and f.base_severity == Severity.MEDIUM
        hi = _contrast(1.6, screen="s001", role="button", rid="cta", box=big, occurrences=8, severity=Severity.HIGH)
        hi.locations = f.locations
        apply_impact([hi], SCREENS, root_screen="s001")
        assert hi.severity == Severity.HIGH and hi.base_severity is None

    def test_critical_and_crashes_are_never_adjusted(self) -> None:
        crit = _contrast(4.4, severity=Severity.CRITICAL)
        crash = AuditFinding(id="", source=FindingSource.CRASH, severity=Severity.HIGH, title="ANR")
        apply_impact([crit, crash], SCREENS)
        assert crit.severity == Severity.CRITICAL and crash.severity == Severity.HIGH

    def test_idempotent(self) -> None:
        f = _contrast(4.3)
        apply_impact([f], SCREENS)
        first = (f.severity, f.base_severity, f.impact)
        apply_impact([f], SCREENS)
        assert (f.severity, f.base_severity, f.impact) == first

    def test_rank_key_orders_by_severity_then_impact(self) -> None:
        a, b, c = _contrast(2.0), _contrast(3.9), _contrast(2.0, severity=Severity.HIGH)
        apply_impact([a, b, c], SCREENS)
        ordered = sorted([b, a, c], key=rank_key)
        assert ordered[0] is c
        assert (ordered[1].impact or 0) >= (ordered[2].impact or 0)
