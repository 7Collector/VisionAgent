from __future__ import annotations

import random

from visionagent.audit.grouping import absorb, group_findings, title_similarity
from visionagent.audit.models import AuditFinding, FindingSource, Screen
from visionagent.core.diagnostics import DeviceCondition
from visionagent.core.models import Rect, Severity

# Shapes mirror a real audit (Xiaomi Weather): six contrast findings on one
# settings screen that are really two text styles, the same learned outlier
# on two near-identical home screens, two wordings of one model complaint.


def _contrast(screen: str, label: str, rid: str, fg: str, bg: str, ratio: float, top: int,
              *, metrics: bool = True, cond: DeviceCondition = DeviceCondition.DEFAULT) -> AuditFinding:
    box = Rect(left=456, top=top, right=1679, bottom=top + 90)
    return AuditFinding(
        id="",
        source=FindingSource.DETERMINISTIC,
        severity=Severity.MEDIUM,
        title=f"Text contrast {ratio:.1f}:1 is below 4.5:1",
        detail=(
            f'Text "{label}" (id: {rid}) at [{box.left},{box.top}]-[{box.right},{box.bottom}]px: text colour '
            f"≈{fg} on background ≈{bg} measures {ratio:.2f}:1 (colours estimated from the screenshot). "
            "WCAG AA requires 4.5:1 for normal-size text."
        ),
        rule_id="BASE-CONTRAST-01",
        screen_id=screen,
        bbox=box,
        evidence=[f"screens/{screen}.jpg"],
        condition=cond,
        element_key=f"text|android:id/{rid}|{label}",
        metrics={"ratio": ratio, "limit": 4.5, "fg": fg, "bg": bg, "role": "text"} if metrics else {},
    )


def _settings_screen_findings() -> list[AuditFinding]:
    return [
        _contrast("s004", "Units", "title", "#7A7D91", "#242424", 3.82, 965),
        _contrast("s004", "°C", "text1", "#A0A0A0", "#434343", 3.78, 1104),
        _contrast("s004", "Kilometres per hour (km/h)", "text1", "#A0A0A0", "#434343", 3.78, 1228),
        _contrast("s004", "Millibar (mbar)", "text1", "#A1A1A1", "#434343", 3.83, 1394),
        _contrast("s004", "Other settings", "title", "#7A7E91", "#242424", 3.86, 1522),
        _contrast("s004", "Update weather info", "summary", "#A0A0A0", "#434343", 3.78, 1708),
    ]


class TestContrastGrouping:
    def test_one_finding_per_text_style(self) -> None:
        grouped = group_findings(_settings_screen_findings())
        assert len(grouped) == 2
        by_occ = sorted(grouped, key=lambda f: f.occurrences)
        assert [f.occurrences for f in by_occ] == [2, 4]
        titles = by_occ[0]
        assert {loc.label for loc in titles.locations} == {"Units", "Other settings"}
        assert "≈#7A7D91 on ≈#242424" in titles.detail
        assert all(f.group_key.startswith("contrast|BASE-CONTRAST-01") for f in grouped)

    def test_primary_is_the_worst_occurrence(self) -> None:
        grouped = group_findings(_settings_screen_findings())
        [secondary] = [f for f in grouped if f.occurrences == 4]
        assert secondary.metrics["ratio"] == 3.78
        assert secondary.locations[0].bbox == secondary.bbox
        assert secondary.locations[0].detail == "3.78:1"
        assert secondary.evidence == ["screens/s004.jpg"]

    def test_same_style_across_screens_and_conditions(self) -> None:
        findings = [
            _contrast("s002", "7.4km/h", "wind_power", "#7A7A7A", "#434343", 2.30, 1852),
            _contrast("s005", "Enter location", "input", "#7B7B7B", "#434343", 2.34, 955,
                      cond=DeviceCondition.DARK_MODE),
        ]
        [f] = group_findings(findings)
        assert f.occurrences == 2
        assert {(loc.screen_id, loc.condition) for loc in f.locations} == {
            ("s002", DeviceCondition.DEFAULT), ("s005", DeviceCondition.DARK_MODE),
        }

    def test_different_colours_stay_separate(self) -> None:
        findings = [
            _contrast("s002", "7.4km/h", "wind_power", "#7A7A7A", "#434343", 2.30, 1852),
            _contrast("s002", "9.3km/h", "wind_power", "#B6B6B6", "#4B4B4B", 4.30, 1852),
        ]
        assert len(group_findings(findings)) == 2

    def test_older_reports_without_metrics_are_parsed_from_detail(self) -> None:
        findings = [
            _contrast("s004", "°C", "text1", "#A0A0A0", "#434343", 3.78, 1104, metrics=False),
            _contrast("s004", "Millibar", "text1", "#A1A1A1", "#434343", 3.83, 1394, metrics=False),
        ]
        [f] = group_findings(findings)
        assert f.occurrences == 2


def _touch(screen: str, rid: str, label: str, fp_top: int = 100, occ: int = 1,
           cond: DeviceCondition = DeviceCondition.DEFAULT) -> AuditFinding:
    return AuditFinding(
        id="", source=FindingSource.DETERMINISTIC, severity=Severity.MEDIUM,
        title="Touch target 23×24dp is below 48dp", detail="", rule_id="BASE-TOUCH-01",
        screen_id=screen, bbox=Rect(left=10, top=fp_top, right=72, bottom=fp_top + 65),
        evidence=[f"screens/{screen}.jpg"], condition=cond, occurrences=occ,
        element_key=f"image|com.app:id/{rid}|{label}", metrics={"w_dp": 22.5, "h_dp": 23.6, "min_dp": 48},
    )


class TestElementGrouping:
    def test_same_element_across_screens_collapses(self) -> None:
        findings = [_touch("s001", "close", "Close"), _touch("s003", "close", "Close", fp_top=300, occ=2)]
        [f] = group_findings(findings)
        assert f.occurrences == 3
        assert [(loc.screen_id, loc.occurrences) for loc in f.locations] == [("s001", 1), ("s003", 2)]
        assert f.locations[0].detail == "22×24dp"

    def test_different_elements_on_one_screen_stay_separate(self) -> None:
        findings = [_touch("s007", "delete", "Delete"), _touch("s007", "cancel", "Cancel", fp_top=400)]
        assert len(group_findings(findings)) == 2

    def test_unlabelled_elements_without_id_only_merge_on_the_same_layout(self) -> None:
        a = _touch("s001", "", "")
        b = _touch("s002", "", "")
        a.element_key = b.element_key = "button||"
        screens = {
            "s001": Screen(id="s001", fingerprint="home"),
            "s002": Screen(id="s002", fingerprint="other"),
        }
        assert len(group_findings([a, b], screens)) == 2
        screens["s002"] = Screen(id="s002", fingerprint="home")
        assert len(group_findings([a, b], screens)) == 1


def _learned(screen: str) -> AuditFinding:
    return AuditFinding(
        id="", source=FindingSource.LEARNED, severity=Severity.LOW,
        title="Breaks app convention: 10 of 12 wide buttons have 112dp side margins",
        detail="Button (id: daily_forecast) has 93dp side margins; 10 of 12 wide buttons in this app use 112dp.",
        rule_id="LRN-02", screen_id=screen, bbox=Rect(left=256, top=1133, right=1880, bottom=1853),
        evidence=[f"screens/{screen}.jpg"],
        dedupe_key=f"LRN-02|fp-{screen}|button|com.miui.weather2:id/daily_forecast||default",
    )


def _model(screen: str, title: str, *, key: str = "view|cl_wind|northeast#.#",
           box: Rect | None = None, confidence: float = 0.9) -> AuditFinding:
    return AuditFinding(
        id="", source=FindingSource.MODEL, severity=Severity.MEDIUM, title=title, screen_id=screen,
        bbox=box or Rect(left=256, top=2923, right=1878, bottom=3200), evidence=[f"screens/{screen}.jpg"],
        element_key=key, confidence=confidence,
    )


class TestOtherSources:
    def test_identical_learned_findings_never_appear_twice(self) -> None:
        # dedupe_key only (an audit.json written before element_key existed)
        [f] = group_findings([_learned("s001"), _learned("s006")])
        assert f.occurrences == 2
        assert [loc.screen_id for loc in f.locations] == ["s001", "s006"]

    def test_model_rewordings_of_one_problem_merge(self) -> None:
        a = _model("s001", "Black bar overlays the lower detail cards", confidence=0.91)
        b = _model("s006", "Gesture bar overlaps the bottom detail cards", confidence=0.7)
        [f] = group_findings([a, b])
        assert f.occurrences == 2 and f.confidence == 0.91

    def test_unrelated_model_findings_on_the_same_element_stay_separate(self) -> None:
        a = _model("s001", "Black bar overlays the lower detail cards")
        b = _model("s006", "Wind speed uses the wrong unit")
        assert len(group_findings([a, b])) == 2

    def test_same_model_title_merges_across_screens(self) -> None:
        a = _model("s001", "Placeholder text 'lorem ipsum'", key="", box=Rect(left=0, top=0, right=5, bottom=5))
        b = _model("s009", "Placeholder text 'Lorem ipsum'", key="", box=Rect(left=50, top=50, right=90, bottom=90))
        assert len(group_findings([a, b])) == 1

    def test_crash_across_conditions(self) -> None:
        def crash(cond: DeviceCondition) -> AuditFinding:
            return AuditFinding(
                id="", source=FindingSource.CRASH, severity=Severity.CRITICAL, title="Crash: NPE",
                condition=cond, dedupe_key=f"crash|crash|NPE|{cond.value}",
            )

        [f] = group_findings([crash(DeviceCondition.DEFAULT), crash(DeviceCondition.DARK_MODE)])
        assert f.occurrences == 2
        assert f.severity == Severity.CRITICAL


class TestDeterminism:
    def test_order_does_not_matter(self) -> None:
        base = [*_settings_screen_findings(), _learned("s001"), _learned("s006"),
                _touch("s007", "delete", "Delete"), _touch("s007", "cancel", "Cancel", fp_top=400)]
        expected = [(f.group_key, f.occurrences, f.title) for f in group_findings(base)]
        for seed in range(5):
            shuffled = base[:]
            random.Random(seed).shuffle(shuffled)
            assert [(f.group_key, f.occurrences, f.title) for f in group_findings(shuffled)] == expected

    def test_inputs_are_not_mutated(self) -> None:
        findings = _settings_screen_findings()
        group_findings(findings)
        assert all(f.locations == [] and f.occurrences == 1 for f in findings)

    def test_singletons_get_one_location(self) -> None:
        [f] = group_findings([_touch("s007", "delete", "Delete")])
        assert len(f.locations) == 1 and f.locations[0].screen_id == "s007"
        assert f.detail == ""  # no grouping summary for a single place


def test_absorb_counts_repeat_visits_of_the_same_place() -> None:
    a, b = _touch("s001", "close", "Close"), _touch("s001", "close", "Close")
    absorb(a, b)
    assert a.occurrences == 2 and len(a.locations) == 1 and a.locations[0].occurrences == 2


def test_title_similarity() -> None:
    assert title_similarity("Black bar overlays the lower detail cards",
                            "Gesture bar overlaps the bottom detail cards") >= 0.3
    assert title_similarity("Popular cities list is missing", "Wind speed uses the wrong unit") == 0.0
