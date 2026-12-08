"""Regressions: situations where a check reported success it hadn't earned."""

import json

from metaxu import AssuranceSession, PolicyEngine
from metaxu.adapters.cdshooks import assured_cds_service
from metaxu.adapters.llm_gateway import record_exchange
from metaxu.adapters.mcp import MCPProxy
from metaxu.artifact import AssuranceArtifact
from metaxu.cli import main


def engine(requirement):
    return PolicyEngine.from_document(
        {
            "policies": [
                {
                    "name": "anticoag",
                    "trigger": {"answer_mentions": ["warfarin"]},
                    "requires": [requirement],
                }
            ]
        }
    )


def test_proposed_but_unexecuted_tool_satisfies_nothing():
    artifact = record_exchange(
        {"model": "m", "messages": [{"role": "user", "content": "q"}]},
        {
            "content": [
                {"type": "text", "text": "Start warfarin."},
                {"type": "tool_use", "id": "t", "name": "get_allergies", "input": {}},
            ],
            "stop_reason": "tool_use",
        },
        policy_engine=engine("allergy_check"),
        tag_map={"get_allergies": ["allergy_check"]},
    )
    assert artifact.policy_checks[0]["missing"] == ["allergy_check"]


def run_hook(cards, prefetch=None):
    @assured_cds_service(policy_engine=engine("platelet_count"))
    def service(request, session):
        return cards

    request = {"hook": "order-sign", "hookInstance": "h", "context": {}, "prefetch": prefetch}
    return service(request)["extension"]["dev.metaxu"]["failed_policies"]


def test_cds_policy_sees_card_detail_and_suggestions():
    assert run_hook([{"summary": "ok", "detail": "Proceed with warfarin"}]) == ["anticoag"]
    assert run_hook([{"summary": "ok", "suggestions": [{"label": "Add warfarin"}]}]) == [
        "anticoag"
    ]


def test_cds_operation_outcome_is_not_a_retrieval():
    error = {"resourceType": "OperationOutcome", "issue": [{"severity": "error"}]}
    bundle = {"resourceType": "Bundle", "entry": [{"resource": error}]}
    for value in (error, bundle):
        assert run_hook([{"summary": "warfarin"}], {"platelet_count": value}) == ["anticoag"]


def check_age(result):
    requirement = {
        "check": "platelet_count",
        "within_hours": 48,
        "time_path": "result_summary.effectiveDateTime",
    }
    with AssuranceSession(question="q", policy_engine=engine(requirement)) as s:
        s.record_tool_call("platelet_count", {}, result)
        s.set_answer("warfarin")
    return s.artifact.policy_checks[0]["passed"]


def test_time_path_measures_the_age_of_the_data():
    from metaxu.events import utcnow

    assert check_age({"effectiveDateTime": utcnow()})
    assert not check_age({"effectiveDateTime": "2019-01-01"})
    assert not check_age({})  # no clinical time: unverifiable, so unmet


def test_evidence_link_must_reach_retrieved_data():
    with AssuranceSession(question="q") as s:
        empty = s.record_claim("empty")
        s.link_evidence(empty, [])
        a, b = s.record_claim("a"), s.record_claim("b")
        s.link_evidence(a, [b])
        s.link_evidence(b, [a])  # circular
        s.set_answer("x")
    assert s.artifact.trust_scores["provenance_coverage"]["score"] == 0.0
    unsupported = [f for f in s.artifact.safety_checks if f["check"] == "unsupported_claims"]
    assert len(unsupported) == 3


def test_server_request_does_not_consume_a_pending_call():
    proxy = MCPProxy(["srv"])
    proxy.observe_client_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "t"}}
    )
    proxy.observe_server_message({"jsonrpc": "2.0", "id": 1, "method": "elicitation/create"})
    proxy.observe_server_message(
        {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": []}}
    )
    assert proxy.finalize().tool_trace[0]["payload"]["error"]


def test_removing_the_hash_does_not_pass_verification(tmp_path):
    with AssuranceSession(question="q") as s:
        s.set_answer("a")
    path = tmp_path / "a.json"
    s.artifact.save(str(path))
    data = json.loads(path.read_text())
    data["answer"] = "tampered"
    del data["artifact_hash"]
    path.write_text(json.dumps(data))
    assert not AssuranceArtifact.load(str(path)).verify_integrity()
    assert main(["verify", str(path)]) != 0


def test_reporting_data_missing_does_not_satisfy_the_check():
    with AssuranceSession(question="q", policy_engine=engine("platelet_count")) as s:
        s.record_missing_data("platelet_count", "lab unavailable")
        s.set_answer("warfarin")
    assert s.artifact.policy_checks[0]["missing"] == ["platelet_count"]
