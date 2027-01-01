"""A policy that cannot do its job must refuse to load, not pass quietly.

Before this, a misspelled operator or trigger key was ignored: the policy
switched itself off and the artifact still reported full compliance.
"""

import json

import pytest

from metaxu import AssuranceSession, PolicyEngine
from metaxu.cli import main
from metaxu.drift import compare_cohorts
from metaxu.governance import aggregate_artifacts, render_text
from metaxu.policy import Policy, PolicyError, Requirement

GOOD_WHERE = {"path": "result_summary.total", "gte": 1}


def _doc(**overrides):
    policy = {
        "name": "search_returned_something",
        "trigger": {"always": True},
        "requires": [{"check": "search", "where": dict(GOOD_WHERE)}],
    }
    policy.update(overrides)
    return {"policies": [policy]}


def _session(engine=None, total=0):
    with AssuranceSession(question="q", policy_engine=engine) as session:
        session.record_tool_call(name="search", arguments={}, result={"total": total})
        session.set_answer("No matching documents.")
    return session.artifact


def test_well_formed_policy_still_loads_and_judges_the_value():
    engine = PolicyEngine.from_document(_doc())
    assert _session(engine, total=0).policy_checks[0]["passed"] is False
    assert _session(engine, total=3).policy_checks[0]["passed"] is True


@pytest.mark.parametrize(
    "overrides, complaint",
    [
        ({"trigger": {"alwys": True}}, "alwys"),
        ({"trigger": {"always": "false"}}, "always"),
        ({"trigger": {"always": False}}, "never"),
        ({"trigger": {"answer_mentions": []}}, "answer_mentions"),
        ({"trigger": {"answer_mentions": "warfarin"}}, "answer_mentions"),
        ({"trigger": {"answer_mentions": [""]}}, "answer_mentions"),
        ({"trigger": ["always"]}, "trigger"),
        ({"requires": []}, "requires"),
        ({"requires": "search"}, "requires"),
        ({"requires": [""]}, "check"),
        ({"requires": [{"chek": "search"}]}, "chek"),
        ({"requires": [{"where": GOOD_WHERE}]}, "check"),
        ({"requires": [{"check": "search", "within_hour": 4}]}, "within_hour"),
        ({"requires": [{"check": "search", "within_hours": "4"}]}, "within_hours"),
        ({"requires": [{"check": "search", "time_path": "a.b"}]}, "time_path"),
        ({"requires": [{"check": "search", "where": {"path": "a", "gtee": 1}}]}, "gtee"),
        ({"requires": [{"check": "search", "where": {"path": "a"}}]}, "operator"),
        ({"requires": [{"check": "search", "where": {}}]}, "path"),
        ({"requires": [{"check": "search", "where": {"gte": 1}}]}, "path"),
        ({"requires": [{"check": "search", "where": {"path": "a", "in": "final"}}]}, "in"),
        ({"requirs": ["search"]}, "requirs"),
        ({"name": ""}, "name"),
    ],
)
def test_malformed_policy_is_rejected_and_named(overrides, complaint):
    with pytest.raises(PolicyError, match=complaint):
        PolicyEngine.from_document(_doc(**overrides))


@pytest.mark.parametrize("document", [{}, {"polices": []}, {"policies": {}}, [], None])
def test_document_without_a_policy_list_is_rejected(document):
    with pytest.raises(PolicyError, match="policies"):
        PolicyEngine.from_document(document)


def test_error_says_which_policy_is_broken():
    with pytest.raises(PolicyError, match="search_returned_something"):
        PolicyEngine.from_document(_doc(trigger={"alwys": True}))


def test_direct_construction_is_validated_too():
    with pytest.raises(PolicyError):
        Policy(name="p", requires=["c"], trigger={"alwys": True})
    with pytest.raises(PolicyError):
        Requirement(check="c", where={"path": "a", "gtee": 1})
    assert Policy(name="p", requires=[Requirement(check="c")]).requires[0].check == "c"


def test_cli_reports_a_bad_policy_file_without_a_traceback(tmp_path, capsys):
    artifact = tmp_path / "a.json"
    _session().save(str(artifact))
    policies = tmp_path / "p.json"
    policies.write_text(json.dumps(_doc(trigger={"alwys": True})))
    code = main(
        ["merge", str(artifact), str(artifact), "-o", str(tmp_path / "m.json"),
         "--policies", str(policies)]
    )
    assert code != 0
    assert "alwys" in capsys.readouterr().err
    assert not (tmp_path / "m.json").exists()


UNTRIGGERED = PolicyEngine.from_document(_doc(trigger={"answer_mentions": ["warfarin"]}))


@pytest.mark.parametrize("engine", [None, UNTRIGGERED])
def test_no_applicable_policy_is_not_scored_as_compliance(engine):
    assert "policy_compliance" not in _session(engine).trust_scores


def test_inspect_says_not_checked(tmp_path, capsys):
    path = tmp_path / "a.json"
    _session(UNTRIGGERED).save(str(path))
    assert main(["inspect", str(path)]) == 0
    assert "policy_compliance: not checked" in capsys.readouterr().out


def test_report_counts_interactions_no_policy_judged():
    checked = _session(PolicyEngine.from_document(_doc()), total=3)
    report = aggregate_artifacts([checked, _session(UNTRIGGERED), _session()])
    assert report["policy_not_checked"] == 2
    assert report["trust"]["policy_compliance"]["mean"] == 1.0
    assert "2 of 3" in render_text(report)


def test_drift_still_flags_a_policy_that_starts_failing():
    """An unscored baseline must not hide a failure in the current cohort."""
    failing = _session(PolicyEngine.from_document(_doc()), total=0)
    report = compare_cohorts([_session(UNTRIGGERED)], [failing])
    assert any("search_returned_something" in flag for flag in report["flags"])


def test_unearned_score_in_older_artifacts_is_not_repeated(tmp_path, capsys):
    old = _session(UNTRIGGERED)
    old.trust_scores["policy_compliance"] = {"score": 1.0, "rationale": "none triggered"}
    path = tmp_path / "old.json"
    old.save(str(path))
    main(["inspect", str(path)])
    out = capsys.readouterr().out
    assert "policy_compliance: 1.00" not in out
    assert "policy_compliance: not checked" in out
    assert "policy_compliance" not in aggregate_artifacts([old])["trust"]


def test_dashboard_says_not_checked():
    from metaxu.dashboard import render_html

    assert "Policy not checked" in render_html(aggregate_artifacts([_session()]))
