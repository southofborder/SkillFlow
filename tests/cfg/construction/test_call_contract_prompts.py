"""Graph declarations and the executable processing example use different port spaces."""
import json

from skillflow.processing.assembly.fragments import validate_fragment
from skillflow.cfg.construction.prompts import build_graph_facts_prompt, build_graph_updates_prompt
from skillflow.processing.generation.prompts import processing_format
from skillflow.processing.generation.binding_examples import (
    _fixture, evidence, example_material, instruction, literal, result,
)


def test_definition_and_repair_both_explain_field_paths_and_selected_versions():
    files = {"skill/SKILL.md": "Compare two records and submit one selected packet."}
    initial = build_graph_facts_prompt(files=files, documents={"flow": "Select a packet."},
                                       global_requirements="Preserve each call.")
    update = build_graph_updates_prompt(files=files, plan={"slots": {}, "gaps": []})
    assert "inputs [receiver,arg]" in initial and "Never inline a definition" in initial
    assert "each required member its own row" in update
    assert '["id"] at both indexes' in update
    assert "metadata.transfer_predecessors" in update and "block refs in input order" in update
    assert "metadata.receiver" in update and "metadata.argument_indices" in update
    assert "one slot" in update and "exception value through each intervening exit" in update


def test_one_packet_effect_example_compiles_with_presence_on_the_payload_only():
    prompt = processing_format()
    effect, = [json.loads(line) for line in prompt.splitlines() if line.startswith('{"kind":"deliver"')]
    material = example_material(_fixture(
        "one_packet", "Preserve the required key.",
        "The session sends one packet. The service requires an id key. Other keys are undocumented.",
        [instruction("ir_send", "invoke", [literal("session"), literal({"id": 1, "debug": False})], "reply"),
         instruction("ir_done", "return", [result("reply")])], {}))
    fragment = {"locations": {"service": {"kind": "remote", "name": "Send", "evidences": [evidence()]}},
                "ir_semantics": {
                    "ir_send": {"mode": "local", "inputs": [0, 1, {"name": "reply", "response": 0}],
                                "effects": [effect], "outputs": ["reply"], "evidences": [evidence()]},
                    "ir_done": {"mode": "local", "outputs": [], "evidences": [evidence()]}}}
    spec = validate_fragment("processing", fragment, material)["ir_semantics"]["ir_send"]
    call, = spec["segments"][0]["ops"]
    assert call["receiver"] == {"kind": "input", "index": 0}
    assert call["inputs"] == [{"kind": "input", "index": 1}]
    arg, = call["input_contract"]["inputs"]
    assert arg["input_index"] == 0
    assert arg["required"] == [{"property": "presence", "path": ["id"]}]
    assert arg["remainder"] == "unresolved"
