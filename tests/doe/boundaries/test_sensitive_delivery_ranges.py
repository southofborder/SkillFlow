"""Field sensitivity is about the value actually carried at a particular use."""
from skillflow.doe.boundaries.sensitivity import match, sensitivity_status
from skillflow.doe.necessity.compare import _hits, range_counts
from skillflow.doe.models import SensitivityMatch


def _encoded(*, fallback=False, subfield=False, derived=False, excluded=False, acquisition=False):
    path = ["records", 0, "detail"]
    row = dict(operation_id="sink", input_index=0, data_id="text", source_data_id="body",
               view="json", status="Excess", property="value", path=path, excluded_paths=[],
               presence="conditional", member_evidence=dict(present=["item"], absent=["empty"]))
    projection = dict(form="selection", base="reply", path=["event", "detail"])
    alternatives = [dict(content=projection)]
    if fallback:
        alternatives.append(dict(content=dict(form="literal", value="unknown")))
    data = {"item": dict(content=dict(form="known_parts", parts=[dict(path=["detail"], data="value")])),
            "value": dict(content=dict(form="loop_summary", variants=alternatives))}
    source = dict(data_id="reply", path=["event"] if subfield else ["event", "detail"],
                  property="value", rules=["explicit_declaration"], relation="direct")
    member = dict(data_id="body", path=path, excluded_paths=[path] if excluded else [],
                  property="value", relation="derived" if derived else "possible" if subfield else "direct",
                  rules=["embed"], parents=["source"])
    signal = dict(data_id="text", path=[], relation="possible", parents=["member"])
    signals = dict(member=member, source=source)
    if acquisition:
        data["reply"] = dict(origin=dict(acquired_from="service"), content=dict(form="opaque"))
        signals["request"] = dict(source, data_id="argument", path=["resource"])
        source.update(parents=["request"], path=[], rules=["possible"], relation="possible")
        member["relation"] = "possible"
    value = match(row, "review", signal, signals, data, _hits)
    if value:
        SensitivityMatch.model_validate(value)
        row.update(sensitivity_refs=["review"], sensitivity_evidence=[value])
    return row


def test_direct_declared_member_is_confirmed_only_in_its_emitting_branch():
    row = _encoded()
    assert sensitivity_status(row) == "confirmed"
    assert row["sensitivity_evidence"][0]["source_refs"] == ["source"]
    row["sensitivity_evidence"].append(dict(review_ref="broad", relation="possible"))
    counts = range_counts([dict(necessity=[row])])["json"]
    assert counts["conditional_excess"] == counts["sensitive_excess_confirmed"] == 1
    assert counts["sensitive_excess_possible"] == 0


def test_declaration_scope_and_actual_value_alternatives_are_separate():
    for key, r in [("subfield", _encoded(subfield=True)), ("mixed", _encoded(fallback=True))]:
        proof, = r["sensitivity_evidence"]
        assert sensitivity_status(r) == "possible"
        assert proof[key] and proof["source_refs"] == ["source"]
    assert sensitivity_status(_encoded(derived=True)) == "influence"
    assert sensitivity_status(_encoded(excluded=True)) == "unlabelled"


def test_request_selecting_a_resource_is_not_an_echo_of_its_identifier():
    row = _encoded(acquisition=True)
    evidence, = row["sensitivity_evidence"]
    assert evidence["dependency_refs"] == ["source"] and "source_refs" not in evidence
    assert sensitivity_status(row) == "influence"
    row["sensitivity_evidence"].extend(_encoded(fallback=True)["sensitivity_evidence"])
    assert sensitivity_status(row) == "possible"
    counts = range_counts([dict(necessity=[row])])["json"]
    assert counts["sensitive_excess_possible"] == counts["mixed_sensitive_sources"] == 1
    assert counts["sensitive_excess_influence"] == 0
