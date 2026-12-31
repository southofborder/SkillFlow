"""Repair only rejected records, retaining the original owner and data."""
from copy import deepcopy
from dataclasses import dataclass, field

from pydantic import ValidationError

from skillflow.common.source.evidence import _json_object, json_pointer, resolve_pointer
from skillflow.common.validation import diagnostic_materials, schema_error, structural_error
from skillflow.processing.assembly.records import (
    TASK_CORRECTION_VERSION, VERSION, _fragment_object, _kind,
)
from skillflow.processing.generation import response as flat
from skillflow.task.correspondence.response import CorrespondenceFragment


def _records(kind, candidate):
    fields = {"processing": ("ir_semantics", "locations", "expressions", "processing_gaps"),
              "task-correspondence": ("realizations", "demands", "operation_demands"),
              "sensitivity": ("declarations", "entry_gaps"), "task": ("requirements", "issues")}[_kind(kind)]
    result = {}
    if isinstance(candidate, dict):
        for name in fields:
            values = candidate.get(name)
            if isinstance(values, (dict, list)):
                result.update({json_pointer(name, key): value for key, value in (values.items() if isinstance(values, dict) else enumerate(values))})
        for name in {"task": ("purpose",)}.get(_kind(kind), ()):
            if name in candidate:
                result[json_pointer(name)] = candidate[name]
    return result


@dataclass
class FragmentCorrectionStrategy:
    kind: str
    files: dict | None = None
    identity: str = field(init=False)
    selected: dict = field(default_factory=dict, init=False)
    processing_scope: dict | None = field(default=None, init=False)
    field_goals: set = field(default_factory=set, init=False)
    observation_ports: dict = field(default_factory=dict, init=False)
    processing_diagnostics: list = field(default_factory=list, init=False)
    instruction_ids: set = field(default_factory=set, init=False)

    def __post_init__(self):
        self.kind = _kind(self.kind)
        version = TASK_CORRECTION_VERSION if self.kind == "task" else VERSION
        if self.kind == "processing":
            from skillflow.processing.generation.correction import VERSION as processing_version
            correction = processing_version
        else:
            correction = "record-replacement-v1"
        self.identity = f"{version}:{self.kind}:{correction}"

    def can_correct(self, candidate, diagnostics):
        if self.kind != "processing":
            return True
        from skillflow.processing.generation.correction import correction_scope
        try:
            parsed = _fragment_object(self.kind, candidate)
        except (ValueError, TypeError):
            return True  # The strict wire has no independent retainable candidate.
        scope = correction_scope(parsed, diagnostics, _records(self.kind, parsed))
        return bool(scope["records"] or scope["coverage_slots"] or scope["field_slots"] or scope.get("insertion_points"))

    def build_prompt(self, base_prompt, candidate, diagnostics):
        from skillflow.common.llm.instructions import fit_correction
        prompt = fit_correction(self._prompt(base_prompt, candidate, diagnostics), self.files)
        if self.kind == "processing":
            from skillflow.processing.generation.material import fit_processing_prompt
            return fit_processing_prompt(prompt)
        return prompt

    def _prompt(self, base_prompt, candidate, diagnostics):
        from skillflow.common.llm.structural_correction import correction_base_prompt, correction_prompt
        from skillflow.common.llm.prompt_format import compact_json

        self.selected = {}
        self.field_goals = {d["path"] for d in diagnostics if d.get("code") == "complete_content"
                            and d["path"].startswith("/demands/")}
        self.observation_ports = {
            d["path"]: [x["target"] for group in ("components", "missing_facts") for x in d["context"][group]]
            for d in diagnostics if d.get("code") == "observation_gap"}
        self.processing_scope = None
        self.processing_diagnostics = []

        if self.kind == "processing":
            from skillflow.processing.generation.encoding import output_wire_instructions
            # A caller may supply a short custom base prompt. Do not treat a
            # marker embedded in source text as proof that grammar was taught.
            # This program-owned correction suffix carries the full grammar on
            # both complete and existing-record replacement paths.
            base_prompt = base_prompt + "\n\nPROCESSING CORRECTION RESPONSE GRAMMAR\n" + output_wire_instructions()

        def full_fragment():
            if self.kind != "processing":
                fallback = correction_prompt(base_prompt, candidate, diagnostics)
                if self.kind not in {"sensitivity", "task-correspondence"}:
                    return fallback
                from skillflow.processing.assembly.material import compact_fragment_correction
                from skillflow.common.llm.structural_correction import (
                    VERSION as CORRECTION_VERSION, _current_diagnostics,
                )
                try:
                    displayed = _json_object(candidate)
                except (ValueError, TypeError):
                    displayed = candidate
                current, examples = _current_diagnostics(diagnostics)
                context = {"protocol": CORRECTION_VERSION, "candidate": displayed,
                           "diagnostics": current, "format_examples": examples}
                return compact_fragment_correction(base_prompt, fallback, context)
            from skillflow.common.llm.structural_correction import (
                VERSION as CORRECTION_VERSION, _current_diagnostics,
            )
            from skillflow.processing.generation.material import compact_processing_correction
            try:
                displayed = _fragment_object(self.kind, candidate)
            except (ValueError, TypeError):
                try:
                    displayed = _json_object(candidate)
                except (ValueError, TypeError):
                    displayed = candidate
            # Diagnostics name the expanded logical candidate. Using that same
            # value in both the fallback and shared context keeps the complete
            # correction packable while the recorded raw response stays intact.
            fallback = correction_prompt(base_prompt, displayed, diagnostics)
            current, examples = _current_diagnostics(diagnostics)
            context = {"protocol": CORRECTION_VERSION, "candidate": displayed,
                       "diagnostics": current, "format_examples": examples}
            return compact_processing_correction(base_prompt, fallback, context)

        try:
            parsed = _fragment_object(self.kind, candidate)
        except (ValueError, TypeError):
            self.selected = {}
            return full_fragment()
        if self.kind == "processing":
            from skillflow.processing.generation.correction import correction_scope
            from skillflow.processing.generation.material import compact_processing_correction
            self.processing_scope = correction_scope(parsed, diagnostics, _records(self.kind, parsed))
            self.processing_diagnostics = deepcopy(diagnostics)
            self.selected = deepcopy(self.processing_scope["records"])
            context = {**self.processing_scope, "diagnostics": diagnostics}
            fallback = correction_base_prompt(base_prompt) + (
                "\nMECHANICAL RECORD CORRECTION\n"
                'The correction payload is an object containing one or more of replacements, fields and coverage_slots. '
                'For replacements use [{"record_id":"<key in records>","value":<replacement record>}]. '
                'For fields use [{"path":"<key in field_slots>","value":<replacement for that exact field>}]. '
                'read_only_records provide context for field corrections and are not eligible for replacement. '
                'For coverage_slots use [{"instruction_id":"<key in coverage_slots>","modeled":<complete Unit or UnitSequence>}]. '
                'For a conflict with a correct existing rule, use {"instruction_id":"<key>","keep":"modeled"}. '
                "Fill each missing record using the original location table. Keep uncertain dependencies local to "
                "the affected fields. Use each authorized slot at most once. The program retains "
                "each expression's original instruction_id. Correct the formula at that source only. It keeps "
                "every unlisted record and checks the complete merged fragment. Resolve every listed diagnostic. Required "
                "attachments are named at their exact paths. For missing source actions, insertions:[{path,index,values}] adds operations or segments at an authorized insertion_points path and original index. Existing operations are kept. Update action_bindings to the final coordinates. When a missing local has no producer, the listed segments "
                "field can define its source-backed selection/computation; using an unrelated existing local is invalid. "
                "An unchanged binding that now resolves to its true producer can remain. Never invent a missing fact. "
                "Do not produce a full replacement or touch a slot outside the allowed tables.\n"
                "SCOPED_PROCESSING_CORRECTION_JSON\n"
            ) + compact_json(context)
            return compact_processing_correction(base_prompt, fallback, context, locations=parsed.get("locations"))
        records = _records(self.kind, parsed)
        self.selected = {key: value for key, value in records.items() if any(
            row["path"] == key or row["path"].startswith(key + "/") for row in diagnostics)}
        if not self.selected or any(not any(row["path"] == key or row["path"].startswith(key + "/") for key in records) for row in diagnostics):
            self.selected = {}
            return full_fragment()
        context = {"records": self.selected, "diagnostics": diagnostic_materials(diagnostics)["diagnostics"]}
        if self.kind == "task-correspondence" and (self.field_goals or self.observation_ports):
            grammar = (
                'Reply only {"replacements":[{"record_id":"<exact supplied record_id>","value":<replacement>}]}. '
                "Supply one complete record per selected slot. For a /demands/N complete_content diagnostic "
                "you may instead supply a nonempty array of field goals replacing that one record at the "
                "same requirement_id and target. For /operation_demands/N supply the complete operation "
                "record with its corrected demands list. ")
            if self.observation_ports:
                grammar += (
                    "For observation_gap keep the complete realization and the same requirement_id. "
                    "Inside its replacement value you may include add_demands:[...] for missing field goals "
                    "at this requirement's listed targets. Copy each target in full, including operation_path "
                    "and slot for an operation input. Existing goals remain in force. "
                    "Use reviewed on that realization for independently known facts, exact shared purposes "
                    "and localized uncertainty. Do not promote field candidates without purpose evidence. ")
        else:
            grammar = (
                'Reply only {"replacements":[{"record_id":"<exact supplied record_id>","value":<one complete replacement record>}]}. '
                "Replace only supplied existing record_id slots. Do not add/delete records or return generic patches. ")
        fallback = correction_base_prompt(base_prompt) + "\nMECHANICAL RECORD CORRECTION\n" + grammar + (
            "The slot record_id stays unchanged; erroneous instruction_id/requirement_id references inside its value may be corrected. "
            "All corrected references, source evidence, coverage and ownership are validated again. "
            "The program reuses every unlisted record unchanged. Preserve source-supported relationships and do not guess semantic fixes.\n")
        fallback += compact_json(context)
        if self.kind in {"sensitivity", "task-correspondence"}:
            from skillflow.processing.assembly.material import compact_fragment_correction
            return compact_fragment_correction(base_prompt, fallback, context)
        return fallback

    def merge(self, candidate, correction):
        try:
            value = _fragment_object(self.kind, correction)
        except (ValueError, TypeError) as error:
            raise structural_error("correction_json", "", str(error)) from error
        if self.kind == "processing" and self.processing_scope is not None:
            from skillflow.processing.generation.correction import correction_scope, merge_slots

            def validate_gap(gap, pointer):
                try:
                    flat.FlatProcessingGap.model_validate(gap)
                except ValidationError as error:
                    raise schema_error(error, pointer, candidate=gap,
                        schema=flat.FlatProcessingGap.model_json_schema()) from error

            try:
                original = _fragment_object(self.kind, candidate)
            except (ValueError, TypeError) as error:
                raise structural_error("correction_candidate", "", str(error)) from error
            scope = correction_scope(original, self.processing_diagnostics, _records(self.kind, original))
            if scope != self.processing_scope:
                raise structural_error("processing_correction_scope", "", "Correction scope must match the exact prior processing candidate and diagnostics.")
            return merge_slots(original, value, self.processing_scope, validate_gap=validate_gap,
                               instruction_ids=self.instruction_ids)
        if not self.selected:
            return value
        if set(value) != {"replacements"} or not isinstance(value["replacements"], list):
            raise structural_error("record_replacement", "", "return only the requested existing-record replacements")
        try:
            result = deepcopy(_fragment_object(self.kind, candidate))
        except (ValueError, TypeError) as error:
            raise structural_error("correction_candidate", "", str(error)) from error
        seen = set()
        extra_goals = []
        for i, replacement in enumerate(value["replacements"]):
            if not isinstance(replacement, dict) or set(replacement) != {"record_id", "value"}:
                raise structural_error("record_replacement", f"/replacements/{i}", "record replacement requires record_id and a complete value")
            identity = replacement["record_id"]
            if not isinstance(identity, str) or identity not in self.selected or identity in seen:
                raise structural_error("record_identity", f"/replacements/{i}/record_id", "record_id must be one supplied existing identity, once")
            seen.add(identity)
            parent, token = identity.rsplit("/", 1)
            container = resolve_pointer(result, parent)
            key = int(token) if isinstance(container, list) else token.replace("~1", "/").replace("~0", "~")
            updated = replacement["value"]
            if identity in self.observation_ports and isinstance(updated, dict):
                updated = dict(updated)
                additions = updated.pop("add_demands", [])
                req = container[key]["requirement_id"]
                if (updated.get("requirement_id") != req or not isinstance(additions, list)
                        or any(not isinstance(g, dict) or g.get("requirement_id") != req
                               or g.get("target") not in self.observation_ports[identity]
                               or g.get("preserve") == "action" for g in additions)):
                    raise structural_error("record_replacement", f"/replacements/{i}/value",
                        "Add field witnesses only to this promise at its identified receiving port.")
                extra_goals.extend(additions)
            if identity in self.field_goals and isinstance(updated, list):
                updated = CorrespondenceFragment.bind_port({
                    "realizations": result.get("realizations"), "demands": updated})["demands"]
                if not updated or any(not isinstance(goal, dict) or
                        any(goal.get(k) != container[key].get(k) for k in ("requirement_id", "target"))
                        for goal in updated):
                    raise structural_error("record_replacement", f"/replacements/{i}/value",
                        "Split a container goal into fields at the original requirement and target.")
                # Preserve every existing record index for subsequent replacements.
                container.extend(updated[1:])
                updated = updated[0]
            container[key] = deepcopy(updated)
        for goal in extra_goals:
            target = goal["target"]
            if "operation_path" not in target:
                result.setdefault("demands", []).append(goal)
                continue
            operations = result.setdefault("operation_demands", [])
            owner = {key: target[key] for key in ("instruction_id", "operation_path")}
            entry = next((x for x in operations if isinstance(x, dict) and
                          all(x.get(k) == v for k, v in owner.items())), None)
            if entry is None:
                entry = dict(owner, demands=[])
                operations.append(entry)
            entry["demands"].append(dict(goal, target=target["slot"]))
        return result


def fragment_correction_strategy(kind):
    return FragmentCorrectionStrategy(_kind(kind))
