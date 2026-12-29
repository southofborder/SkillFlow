"""Construct the effective CFG for reviewed omissions of individual input occurrences."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from collections.abc import Iterable
from typing import Any

from skillflow.cfg.validation import checked_cfg


def synthetic_inputs(ir):
    """Local call actuals have a source use. Control and transfer ports do not."""
    return bool(ir.get("metadata", {}).get("parameter_defaults")) or ir["opcode"] in {
        "dispatch", "local_return", "collection_merge", "python_handler_merge"} or (
        ir["opcode"] == "local_arguments" and not ir.get("metadata", {}).get("local_call"))


def _compact_inputs(ir: dict[str, Any], removed: set[int]) -> None:
    name, opcode, inputs = ir["id"], ir["opcode"], ir["inputs"]
    meta = ir.get("metadata", {})
    if opcode == "return" or synthetic_inputs(ir):
        raise ValueError(f"{name}: cannot remove a control or transfer input of {opcode}")
    if opcode == "local_arguments":
        # The actuals belong to this source call. Output slots are the callee's
        # formals and stay put even when an optional trailing argument disappears.
        if not removed.issubset(meta["local_call"]["optional"]):
            raise ValueError(f"{name}: cannot remove a required local argument")
        if removed != set(range(min(removed), len(inputs))):
            raise ValueError(f"{name}: omission would shift a later positional argument")
    for key in ("transfer_predecessors", "predecessor_bindings", "ordered_argument_bindings", "ordered_arguments"):
        if meta.get(key):
            raise ValueError(f"{name}: removing an input would invalidate {key}")
    collection = meta.get("collection_operation")
    if collection in ("member", "has_member") or (
        collection == "append" and (0 in removed or len(inputs) - len(removed) < 2)
    ):
        raise ValueError(f"{name}: cannot remove a required collection input of {collection}")
    actions = meta.get("source_actions") or []
    if (isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict)
            and actions[0].get("kind") == "call_result_projection" and len(inputs) == 1):
        raise ValueError(f"{name}: cannot remove the projected call result")

    retained = [i for i in range(len(inputs)) if i not in removed]
    slots = {old: new for new, old in enumerate(retained)}
    ir["inputs"] = [inputs[i] for i in retained]
    call = meta.get("local_call")
    if call and "undefined" in call:
        remaining = [slots[i] for i in call["undefined"] if i in slots]
        if remaining:
            call["undefined"] = remaining
        else:
            call.pop("undefined")
    # Source actions are located by source span and ref. Output indices (including
    # accumulator_index) and all result IDs stay fixed.
    if "optional_context_inputs" in meta:
        meta["optional_context_inputs"] = [slots[i] for i in meta["optional_context_inputs"] if i in slots]
    if "python_argument_defaults" in meta:
        meta["python_argument_defaults"] = [
            {**row, "input_index": slots[row["input_index"]]}
            for row in meta["python_argument_defaults"] if row["input_index"] in slots
        ]
    if "python_argument_snapshot" in meta:
        snapshot = meta["python_argument_snapshot"]
        old = snapshot.get("input_index") if isinstance(snapshot, dict) else None
        if type(old) is not int or old not in slots:
            raise ValueError(f"{name}: cannot preserve python_argument_snapshot")
        snapshot["input_index"] = slots[old]


def remove_inputs(cfg: dict[str, Any], removals: Iterable[tuple[str, int]]) -> dict[str, Any]:
    """Drop approved (instruction ID, original input index) pairs without editing the source graph."""
    effective = deepcopy(cfg)
    instructions = {op["id"]: op for block in effective["blocks"].values() for op in block["instructions"]}
    if not isinstance(removals, Iterable) or isinstance(removals, (str, bytes)):
        raise ValueError("Input removals must be instruction ID and original input index pairs")
    drops = defaultdict(set)
    removed_sources = set()
    for pair in removals:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError("An input removal requires an instruction ID and an original input index")
        name, index = pair
        if not isinstance(name, str) or name not in instructions:
            raise ValueError(f"Unknown CFG instruction for input removal: {name!r}")
        if type(index) is not int or not 0 <= index < len(instructions[name].get("inputs", [])):
            raise ValueError(f"{name}: invalid original input index {index!r}")
        source = instructions[name]["inputs"][index]
        if source["type"] == "result":
            removed_sources.add(source["identifier"])
        drops[name].add(index)
    if not drops:
        return checked_cfg(effective)

    for name, indices in drops.items():
        _compact_inputs(instructions[name], indices)

    # A reused template requires the same surviving positions, even if two
    # different removals leave equal arities. Resolve the original draft IDs.
    drafts = {op["draft_instruction_id"]: key for key, op in instructions.items() if op.get("draft_instruction_id")}
    for name, op in instructions.items():
        # The final graph no longer contains these uses. Only an existing
        # producer can support a finding that its outgoing edge was removed.
        if removed_sources:
            removed_sources.difference_update(out["identifier"] for out in op.get("outputs", ()) if out["type"] == "result")
        meta = op.get("metadata", {})
        ref = meta.get("activation_source")
        if isinstance(ref, str) and ref in drafts and drops.get(name) != drops.get(drafts[ref]):
            del meta["activation_source"]
    if removed_sources:
        raise ValueError(f"Removed inputs have no result producer: {sorted(removed_sources)}")
    return checked_cfg(effective)
