"""Program-owned graph stages and their finite correction interface."""
from copy import deepcopy

from skillflow.common.source.evidence import _json_object, resolve_pointer
from skillflow.common.validation import StructuralValidationError, structural_error

FACTS = "graph_facts_v1"
GRAPH_CORRECTIONS = 2
LOCAL_CALL_CORRECTION = "skillflow-graph-facts-correction-v7"
ROUTE_CONTRACT = "skillflow-graph-outcome-dispatch-v1"


def local_definition_step(manifest):
    return (manifest.get("kind") == FACTS and manifest.get("identity") == "skillflow-document-step-v21"
            and manifest.get("max_corrections") == GRAPH_CORRECTIONS)


def has_outcome_contract(manifest):
    if "graph_route_contract" not in manifest:
        return False
    if manifest["graph_route_contract"] != ROUTE_CONTRACT:
        raise ValueError("Unsupported graph outcome route contract")
    return True


def _repair_base(previous, files, *, require_local_definitions=False, defer_calls=False):
    from skillflow.cfg.construction.facts import assemble_graph_facts
    try:
        facts = _json_object(previous)
    except (ValueError, TypeError):
        return None
    blocks = facts.get("blocks")
    if not isinstance(facts.get("instructions"), list) and (not isinstance(blocks, list) or not any(isinstance(block, dict)
            and isinstance(block.get("ref"), str) and block["ref"].strip() for block in blocks)):
        return None
    try:
        return assemble_graph_facts(facts, files=files,
                                    require_local_definitions=require_local_definitions, defer_calls=defer_calls)
    except ValueError:
        return None


def _accepted(assembly, files):
    if assembly.cfg is None:
        from skillflow.cfg.construction.correction import plan_graph_repair
        gaps = plan_graph_repair(assembly, files=files)["gaps"]
        diagnostics = [*gaps, *assembly.patch_diagnostics]
        raise StructuralValidationError(diagnostics or [{
            "code": "graph_facts_incomplete", "path": "", "message": "Graph facts do not compile"}])
    return {"cfg": assembly.cfg, "assembly": assembly.to_receipt()}


def validate_graph(kind, value, context):
    from skillflow.cfg.construction.facts import assemble_graph_facts
    files = context["files"]
    if kind != FACTS:
        raise ValueError(f"Unknown graph stage: {kind}")
    try:
        strategy = context.get("graph_facts_strategy")
        assembly = strategy.merged_assembly(value) if strategy else None
        if assembly is None:
            assembly = assemble_graph_facts(value, files=files,
                                            require_local_definitions=context.get("require_local_definitions", False),
                                            defer_calls=context.get("defer_calls", False))
    except StructuralValidationError:
        raise
    except ValueError as error:
        raise structural_error("graph_facts", "", str(error)) from error
    if "instructions" in value and not assembly.cfg:
        # Keep author-facing diagnostics in the ordered source coordinates.
        from skillflow.cfg.construction.ordered import source_errors
        raise StructuralValidationError(source_errors(value, assembly))
    return _accepted(assembly, files)


def local_summary_fallback(candidate, files, *, defer_calls=False):
    """Retain unlinked declarations as coverage gaps and missing call bodies as summaries."""
    from skillflow.cfg.construction.facts import assemble_graph_facts
    base = _repair_base(candidate, files, require_local_definitions=True, defer_calls=defer_calls)
    if not base or not base.gaps or any(g["code"] not in {"missing_function_body", "missing_declaration"}
                                       for g in base.gaps):
        return None
    facts = deepcopy(base.facts)
    absent = [g for g in base.gaps if g["code"] == "missing_declaration"]
    if absent:
        entry = next((b for b in facts["blocks"] if b["ref"] == facts["entry"]), None)
        if entry is None:
            return None
        entry["exit"].setdefault("metadata", {})["local_definition_gaps"] = absent
    for gap in base.gaps:
        if gap["code"] == "missing_declaration":
            continue
        op = resolve_pointer(facts, gap["path"].removesuffix("/local_entry"))
        op.setdefault("metadata", {})["local_summary_gap"] = {
            "code": gap["code"], "local_entry": op.pop("local_entry"),
            "source": gap["source"], "reason": gap["message"]}
    result = assemble_graph_facts(facts, files=files, require_local_definitions=True, defer_calls=defer_calls)
    if result.cfg is not None:
        return _accepted(result, files), base.gaps
    return None


class GraphFactsCorrection:
    identity = "skillflow-graph-facts-correction-v6"

    def __init__(self, files, *, require_local_definitions=False, defer_calls=False):
        self.files = files
        self.require_local_definitions = require_local_definitions
        self.defer_calls = defer_calls
        if require_local_definitions:
            self.identity = LOCAL_CALL_CORRECTION
        self._merged = self._draft = self._material = None
        self._applied_plan = None

    def merged_assembly(self, candidate):
        if self._merged is not None and self._merged.facts == candidate:
            return self._merged
        return None

    def _plan(self, candidate):
        # Admission, prompt construction and merge share one program-owned draft.
        if self._material is None or self._material["previous"] != candidate:
            self._draft = self.merged_assembly(candidate) or _repair_base(
                candidate, self.files, require_local_definitions=self.require_local_definitions,
                defer_calls=self.defer_calls)
            from skillflow.cfg.construction.correction import plan_graph_repair
            self._material = ({"previous": candidate, "plan": plan_graph_repair(self._draft, files=self.files)}
                              if self._draft else None)
        return self._material

    def can_correct(self, candidate, diagnostics):
        if _ordered(candidate):
            return True
        material = self._plan(candidate)
        if not material or not material["plan"]["slots"]:
            self.stop_reason = "No editable graph slots are available."
            return False
        plan = material["plan"]
        if plan["plan_sha256"] == self._applied_plan and not self._missing(plan):
            self.stop_reason = "The graph correction scope is unchanged and no new repair is available."
            return False
        return True

    @staticmethod
    def _missing(plan):
        # A bare unresolved call without a source declaration can already be summarized.
        return [g for g in plan["gaps"] if g.get("slot_id") in plan["slots"] and
                (g["code"] in {"missing", "missing_declaration", "missing_function_exit"} or
                 g["code"] == "missing_function_body" and "name" in g)]

    def build_prompt(self, base_prompt, candidate, diagnostics):
        if ordered := _ordered(candidate):
            from skillflow.common.llm.instructions import fit_correction
            from skillflow.common.llm.prompt_format import compact_json
            prompt = (base_prompt + "\nCORRECTION ONLY. Previous entry " + compact_json(ordered.get("entry"))
                + ". Numbered rows [index,row]\n" + compact_json(list(enumerate(ordered["instructions"])))
                + "\nDiagnostics\n" + compact_json(diagnostics)
                + '\nReturn only {"edits":[{"index":2,"rows":[...]}],"append":[]}. '
                "Each edit replaces exactly one ORIGINAL index with zero or more complete rows. "
                "Change only the reported faults and their direct dependencies. Preserve unchanged rows by omission. "
                "Append missing definitions in append. If the entry label itself is invalid also supply entry.")
            return fit_correction(prompt, self.files)
        from skillflow.cfg.construction.prompts import build_graph_updates_prompt
        plan = self._plan(candidate)["plan"]
        prompt = build_graph_updates_prompt(files=self.files, plan=plan, revision_slots=False)
        if plan["plan_sha256"] == self._applied_plan:
            prompt += ("\nThe previous update left required graph facts unchanged. Supply these missing slots. "
                       "For a return with no value, explicitly give the empty values array.\n"
                       + "\n".join(dict.fromkeys(f"{g['slot_id']} {g['path']} {g['message']}" for g in self._missing(plan))))
        return prompt

    def merge(self, candidate, response):
        if ordered := _ordered(candidate):
            from skillflow.cfg.construction.ordered import edit_rows
            return edit_rows(ordered, _json_object(response))
        from skillflow.cfg.construction.correction import apply_graph_updates
        plan = self._plan(candidate)["plan"]
        try:
            self._merged = apply_graph_updates(self._draft, plan, _json_object(response), files=self.files)
            if self.require_local_definitions:
                self._applied_plan = plan["plan_sha256"]
            self._draft = self._material = None
            return self._merged.facts
        except StructuralValidationError:
            raise
        except ValueError as error:
            raise structural_error("graph_updates", "", str(error)) from error


def _ordered(candidate):
    try:
        value = _json_object(candidate) if isinstance(candidate, str) else candidate
    except ValueError:
        return None
    if isinstance(value, dict) and isinstance(value.get("instructions"), list):
        return value
