"""CFG evidence follows the operation through compaction and each invocation."""
from copy import deepcopy

import pytest

from skillflow.cfg.construction.facts import assemble_graph_facts
from skillflow.cfg.ir.references import cfg_instructions, resolve_cfg_target
from skillflow.common.validation import StructuralValidationError
from skillflow.processing.assembly.fragments import validate_fragment
from skillflow.processing.binding import definition_scope, deferred_ports, execution_processing
from skillflow.processing.compiler.controls import program_processing_controls
from skillflow.processing.units.evidence import bind_evidence


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("called", [True, False])
def test_address_keeps_only_instantiated_reads_even_on_the_same_source_line(called, shared):
    name = "skill/demo.md"
    text = "Choose a folder.\nLook up notes in that folder.\nReturn the result."
    rows = [dict(label="main", source=[name, 1]),
            dict(ref="folder", inputs=[dict(literal="here")], outputs=["folder"], source=[name, 1]),
            dict(ref="outer", inputs=["folder"], outputs=["base"], source=[name, 2])]
    if called:
        rows.append(dict(ref="extra", local_entry="lookup", inputs=["folder"], outputs=["more"], source=[name, 2]))
    rows += [{"return": ["more" if called else "base"], "source": [name, 3]},
             dict(label="lookup", function=dict(public=False, params=["q"]), source=[name, 1]),
             dict(ref="inner", inputs=["q"], outputs=["out"], source=[name, 2]),
             {"return": ["out"], "source": [name, 3]}]
    graph = assemble_graph_facts(dict(entry="main", instructions=rows), files={name: text},
                                 require_local_definitions=True, defer_calls=True)
    before = graph.cfg
    material = dict(cfg=before, source=dict(files=[dict(path="demo.md", content=text)]),
                    require_processing_records=True)
    rules, locations = {}, {}
    instructions = cfg_instructions(before)
    authored = instructions.keys() - program_processing_controls(before, {name: text}).keys() - deferred_ports(before)
    for ir in sorted(authored):
        origin = instructions[ir]["metadata"]["origin_ref"]
        if origin.endswith("/folder"):
            rules[ir] = dict(mode="local", outputs=["f"], relations=[dict(output="f", copy_from={"input_index": 0})])
            continue
        key = "private" if not shared and origin.endswith("/inner") else "notes"
        address = locations.setdefault(key, dict(kind="storage", name=key, operand_refs=[],
            evidences=[dict(file=name, start_line=2, end_line=2, reason="The folder supplies the notes.")]))
        address["operand_refs"].append(dict(instruction_id=ir, side="input", index=0))
        rules[ir] = dict(inputs=[0, dict(source=key, name="content")], outputs=["content"])
    raw = dict(ir_semantics=rules, locations=locations)
    selected = validate_fragment("processing", raw, material, validation_gaps=definition_scope(before))
    after, bound, gaps = execution_processing(before, graph.facts, selected, material["source"])
    assert not gaps
    actual = cfg_instructions(after)
    assert set(bound["locations"]) == ({"notes", "private"} if called and not shared else {"notes"})
    refs = [r for loc in bound["locations"].values() for r in loc["operand_refs"]]
    assert [actual[r["instruction_id"]]["metadata"]["origin_ref"].rsplit("/", 1)[1] for r in refs] == (
        ["outer", "inner"] if called else ["outer"])


def test_a_prohibition_follows_a_unique_acquisition_not_a_sibling_or_an_ambiguous_name():
    from skillflow.processing.generation.response import _constraint_value
    ref = dict(kind="local", name="content")
    current = dict(kind="local", name="branch__content")
    other = dict(kind="local", name="other__content")
    spec = {"events": [{"kind": "processing", "events": [{"atomic_ops": [{"output": current["name"]}]}]}]}
    names = {("segments", 0, "cases", 0): {"content": current},
             ("segments", 1, "body", 0, "cases", 0): {"content": other}}
    assert _constraint_value(ref, spec, [], [], {}, names) == current
    names[("segments", 0, "cases", 1)] = {"content": other}
    assert _constraint_value(ref, spec, [], [], {}, names) == ref
    spec["events"][0]["events"][0]["atomic_ops"].append(dict(output="content"))
    del names[("segments", 0, "cases", 1)]
    assert _constraint_value(ref, spec, [], [], {}, names) == ref


def example(repeat, paired=False):
    name = "skill/plan.md"
    text = "Receive a query.\nClean it.\nAsk a service.\nFormat its reply.\nReturn it."
    rows = [
        dict(label="lookup", function=dict(public=not repeat, params=["q"]), source=[name, 1]),
        dict(ref="clean", inputs=["q"], outputs=["x"], source=[name, 2]),
        dict(jump="service"), dict(label="service", source=[name, 3]),
        dict(ref="ask", inputs=["x"], outputs=["reply"], source=[name, 3], on_throw="propagate"),
        dict(ref="format", inputs=["reply"], outputs=["formatted"], source=[name, 4]),
        {"return": ["formatted"], "source": [name, 5]},
    ]
    if paired:
        # Splitting one source block creates distinct dispatches with the same exit reference.
        text = text.replace("Format its reply.", "Ask a service to format its reply.")
        rows[-2]["on_throw"] = "propagate"
    if repeat:
        text += "\nLook up A and B, then return the second reply."
        rows = [dict(label="main", source=[name, 6]),
                dict(ref="one", local_entry="lookup", inputs=[dict(literal="A")], outputs=["a"], source=[name, 6]),
                dict(ref="two", local_entry="lookup", inputs=[dict(literal="B")], outputs=["b"], source=[name, 6]),
                {"return": ["b"], "source": [name, 6]}, *rows]
    graph = assemble_graph_facts(dict(entry=rows[0]["label"], instructions=rows), files={name: text},
                                 require_local_definitions=True, defer_calls=True)
    assert graph.cfg, graph.gaps
    instructions = cfg_instructions(graph.cfg)
    dispatches = {row["metadata"]["outcome_dispatch"]["producer"]: k for k, row in instructions.items()
                  if row["metadata"].get("outcome_dispatch")}
    cite = dict(file=name, start_line=3, end_line=3, reason="Send the query.")
    authored = instructions.keys() - program_processing_controls(graph.cfg, {name: text}).keys() - deferred_ports(graph.cfg)
    rules = {k: dict(mode="model", outputs=["v"], relations=[
        dict(output="v", depends=[dict(input_index=0, property="value")])]) for k in authored}
    for call, dispatch in dispatches.items():
        evidence = [dict(**instructions[call]["metadata"]["source_span"], reason="Service request."),
                    dict(target=dict(instruction_id=call, side="output", index=0), reason="Reply."),
                    dict(target=dict(instruction_id=dispatch, path=["metadata", "outcome_dispatch"]),
                         reason="Select successful or exceptional completion.")]
        rules[call] = dict(mode="local", inputs=[0, dict(name="v", response=0)], outputs=["v"],
                           effects=[dict(kind="deliver", target="remote", fields=[0])], evidences=evidence)
    raw = dict(ir_semantics=rules, locations=dict(remote=dict(kind="remote", name="service", evidences=[cite])))
    material = dict(cfg=graph.cfg, source={"files": [dict(path="plan.md", content=text)]}, require_processing_records=True)
    return graph.facts, material, raw, next(iter(dispatches))


@pytest.mark.parametrize("repeat,paired", [(False, False), (True, False), (False, True), (True, True)],
                         ids=["False", "True", "paired", "paired-repeated"])
def test_citations_follow_output_and_neighboring_dispatch(repeat, paired):
    facts, material, raw, owner = example(repeat, paired)
    before = material["cfg"]
    selected = validate_fragment("processing", raw, material, validation_gaps=definition_scope(before))
    original = deepcopy(selected)
    after, bound, gaps = execution_processing(before, facts, selected, material["source"])
    assert not gaps and selected == original
    instructions = cfg_instructions(after)
    calls = {v["metadata"]["outcome_dispatch"]["producer"]: k for k, v in instructions.items()
             if v["metadata"].get("outcome_dispatch")}
    assert len(calls) == (2 if repeat else 1) * (2 if paired else 1)
    if paired:
        exits = [instructions[k]["metadata"] for k in calls.values()]
        assert len({m.get("origin_ref") or m["source_instruction"] for m in exits}) == 1
    else:
        assert owner not in calls
    for call, dispatch in calls.items():
        citations = bound["ir_semantics"][call]["evidences"]
        port, branch = [e["target"] for e in citations if "target" in e]
        assert port == dict(instruction_id=call, side="output", index=0)
        assert branch["instruction_id"] == dispatch
        assert resolve_cfg_target(branch, after)["value"]["producer"] == call


def test_incorrect_original_port_still_fails_definition_validation():
    _, material, raw, owner = example(False)
    raw["ir_semantics"][owner]["evidences"][1]["target"]["index"] = 9
    with pytest.raises(StructuralValidationError) as error:
        validate_fragment("processing", raw, material, validation_gaps=definition_scope(material["cfg"]))
    assert any(d["code"] == "evidence_target" for d in error.value.diagnostics)


def test_shared_citation_moves_once_and_literal_payload_is_opaque():
    cite = dict(target=dict(instruction_id="old", path=[]))
    payload = dict(evidences=[deepcopy(cite)])
    row = dict(evidences=[cite], segments=[dict(evidences=[cite])], value=dict(kind="literal", value=payload))
    bind_evidence(row, {"old": "next", "next": "last"})
    assert cite["target"]["instruction_id"] == "next"
    assert payload["evidences"][0]["target"]["instruction_id"] == "old"


def test_one_gap_can_bind_distinct_data_entries_at_the_same_instruction():
    from skillflow.common.llm.recording import canonical_sha256
    from skillflow.processing.assembly.revision import SENSITIVITY_IDENTITY
    from skillflow.processing.sensitivity.revision import merge_sensitivity_revision

    gap = dict(instruction_id="read", missing_entry="Service result")
    prior = dict(entry_gaps=[gap])
    catalogue = {name: dict(accesses=[dict(instruction_id=owner)]) for name, owner in
                 (("ok", "read"), ("after_send", "read"), ("unrelated", "next"))}
    scope = dict(identity=SENSITIVITY_IDENTITY, candidate_sha256=canonical_sha256(prior),
                 slots=dict(read=dict(prior_entry_gaps=[gap])), entry_catalogue=catalogue,
                 removed_instruction_ids=[], unmodeled_declaration_owners=[])
    scope["scope_sha256"] = canonical_sha256(scope)
    links = [dict(gap_sha256=canonical_sha256(gap), entry_id=name, reason="Result on " + name)
             for name in ("ok", "after_send")]
    row = dict(instruction_id="read", declarations=[], resolved_entry_gaps=links)
    assert merge_sensitivity_revision(prior, scope, dict(slots=[row]))["entry_gaps"] == []
    assert prior["entry_gaps"] == [gap]
    with pytest.raises(StructuralValidationError):
        merge_sensitivity_revision(prior, scope, dict(slots=[dict(row, entry_gaps=[gap])]))
    links[-1]["entry_id"] = "unrelated"
    with pytest.raises(StructuralValidationError):
        merge_sensitivity_revision(prior, scope, dict(slots=[row]))
