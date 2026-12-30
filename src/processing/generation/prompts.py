"""Describe the public computation-unit format and owner corrections."""
from __future__ import annotations

from skillflow.common.llm.instructions import _render, _working_documents
from skillflow.common.llm.revision_slots import slot_wire_instructions
from skillflow.common.source.packet import source_packet
from skillflow.processing.assembly.prompts import _fragment_format
from skillflow.processing.units.models import Control, Input, Mutate, Unit, UnitFragment, UnitSequence


def processing_format():
    from skillflow.common.llm.prompt_format import render_prompt_format
    from skillflow.processing.generation.encoding import output_wire_instructions
    from skillflow.processing.assembly.fragments import FRAGMENT_RULES
    rules = FRAGMENT_RULES["processing"]
    retained = ("case_results", "typed_dispatch", "entry_acquisition", "typed_selectors", "loop_operations",
                "collection_scope", "processing_coverage", "evidence_inheritance", "acquisition_projection")
    # Older documents still parse. Only advertise today's single field map.
    schema = UnitFragment.model_json_schema()
    schema["$defs"]["ToolArgument"]["properties"].pop("content_paths")
    for name in ("FieldRule", "Relation", "Deliver", "ToolInputContract"):
        props = schema["$defs"][name]["properties"]
        props.pop("needs", None)
        props.pop("result_needs", None)
    for name in ("OutputNeed", "DemandTransferRule", "CopyRelation", "DerivedRelation"):
        schema["$defs"].pop(name)
    return (render_prompt_format(schema) + "\n" + UNIT_GUIDE + "\n" +
            "\n".join(rules[k] for k in retained) + "\n" + output_wire_instructions())


UNIT_GUIDE = """COMPUTATION UNITS
Write a Unit or UnitSequence for each required owner. Use the four fields inputs, outputs, relations,
effects. The runtime operation inventory describes compiled records only. Supply physical source citations
in evidences or omit evidences to inherit this IR's physical source spans. A runtime rule alone cannot identify the source. Give a short source-backed reason for dependencies,
including why ignored information is irrelevant. Write {"outputs":[]} for an ordinary return terminator.
- inputs defaults to ALL actual CFG inputs in order. When explicit, keep the actual arguments (even unused),
then literals or environment inputs. In inputs, a number references a CFG input, a string references an earlier
local, and {"kind":"literal","value":...} supplies a constant. External resource indexes identify locations,
never data values. Use their sourced location to acquire data. {"name":"v","source":"loc"} obtains the
version of an environment location here. A fresh tool observation without a request also uses source.
Use the acquired value even for a module attribute in a test. Do not drop a tested operand because
its concrete value is unknown. A prerequisite alone does not enact a delivery.
When instructed to write settings from an external input, bind the supplied VALUES, even if unknown.
Example: given [resource, data] use {"mode":"local","inputs":[1],"outputs":[],
"effects":[{"kind":"mutate","target":"file","after":0}]}. Link file to the cited resource.
If only a schema was supplied, acquire the sourced runtime record before building content.
Do not deliver an example, a list of fields or a permissions requirement as if it were the action.
Copying a collection preserves its indices. After filtering or sorting, track possible member sources
and the matching or ordering dependencies explicitly. Do not copy the unfiltered collection by index.
If a value conversion fails, omit the dependent send or write. Include already completed operations.
Read shared state from storage or runtime_context. {"name":"reply","response":0} receives the response to effects[0]
in this unit. Record the send once. A log needs no reply. Use separate units in order for reads after writes.
- In outputs and effects, integers index this unit's inputs and strings name locals. Select a single
field with {"input_index":0,"path":["summary"]}. Outputs bind in CFG
output order, once per port. Local code uses mode=local. Omit returns unless values actually enter the
model from local processing. Outputs alone do not imply model visibility. Model processing uses mode=model.
- relations defines named local results. Put an exact scalar formula on its own output, e.g.
{"output":"passed","expression":{"op":"eq","left":{"op":"ref","value":{"kind":"input","index":0}},"right":{"op":"literal","value":"ready"}}}.
Add path to a formula to compute one output member. For a fixed key assignment, copy the base
once and use the actual key as the member path, even when a literal input also supplies the key.
Indexes refer to this unit's inputs. The program derives dependencies. Do not submit a separate
top-level expression for it. If the formula cannot be expressed, give the true field dependencies.
For a new object describe its members. To update an object,
copy the base once and write only the changed members under the same output. Preserve spread order.
[{"output":"next","copy_from":{"input_index":0}},{"output":"next","path":["label"],"copy_from":{"input_index":1}}]
Unmentioned members stay inherited. Omit removes a key. Explicit undefined keeps it. Separate successive
assignments to the same path into ordered units when both matter.
Use copy_from for original value and depends for selection or derivation. Both may name the same field.
Write one relation for each output path and property. A copy may also depend on selection keys.
For a derivation use exact=true only when the source establishes that each dependency is necessary
and together they suffice for this output property. Otherwise depends bounds possible influence.
For a label whose text uses a count and a title, but is nonempty exactly when the count is positive:
[{"output":"label","depends":[{"input_index":0,"property":"value"},{"input_index":1,"property":"value"}]},
 {"output":"label","property":"truth","exact":true,"depends":[{"input_index":0,"property":"value"}]}]
Truth denotes ordinary truthiness, never an arbitrary equality or type test.
Use if/then/else instead when a condition selects a concrete value, default or member presence.
Use the exact input and output paths even for a single member. Formatting a string from cfg.region
depends on ["region"] alone. A packet {route: formatted} still has ["route"]. Preserve array element
keys such as ["items",{"kind":"each"},"id"]. Share a rule only for identical paths and dependencies.
Include membership, order, presence, cardinality, conditions and exceptions when they affect the result.
Use {"kind":"each"} for members. Constants are literal inputs. Preserve argument order. No empty shape rules.
Trace actual arguments through helpers, defaults, guards and consumers first. An unknown result, runtime key
or exact formula does not make a known dependency uncertain. For example, a digest of row.email depends on
email even without the hash implementation. Use uncertain only for a specific influence the source cannot
settle. In reason name the missing fact and how its alternatives change that field, e.g. whether an opaque
formatter reads locale or always uses UTC. Keep known dependencies on the same output. Complexity, length
or an unspecified library alone is insufficient. Apply the same standard to precision notes.
- Only effects deliver and mutate. Each target names a locations key. For dynamic addresses use operand_refs
of the actual CFG port, separate from payload fields. Preserve location identity across reads and writes.
An operand_ref identifies an address. It does not read its contents. Use the updated result port
for a local change. For shared state, write the new value and read that state where it is consumed.
Test, save and return the version after the last applicable update, including on a loop backedge.
An unknown value need not have an unknown address. Use the actual kind and name with source evidence.
For handle.send(packet) bind receiver to the selected handle via a unit input, local or field projection.
Select mutually exclusive versions by predecessor or case, with one payload slot per actual argument.
The handle adds no payload fields and occupies no argument slot. A static call can omit receiver.
For every tool or remote call apply EM19. Even without third-party internals, model the actual ordered
fields, receiver, response if any, and visible effects. Use only this receiver's signature, implementation
or explicit interface documentation supplied in this package. Give each required member its own path.
Index required within fields. With unit inputs [handle, packet], if the service requires only the
presence of packet.id and other keys are undocumented, use this effect
{"kind":"deliver","target":"service","receiver":0,"fields":[1],"required":[{"input_index":0,"property":"presence","path":["id"]}]}
Unknown remainder alone never justifies required=[]. If no minimum is evidenced, omit required and
input_contract. Name the missing parameter guarantee in reason. The compiler records the unresolved remainder.
Never infer necessity from the actual payload, a wrapper's needs or Task purpose.
Only with explicit third-party declaration evidence, list supplied named business fields in declared.
Use the same indices and properties as required. These fields default to useful. For a general body or
open container specify presence. Use shape only if the exact structure is required. Actual arguments
alone never prove a declaration.
For a paired response, input_contract.output_paths may name guaranteed JSON values on success
when established by an explicit interface declaration or documentation. Use [[]] for the result
itself or [["receipt","id"]] for one required member. Cite the guarantee. Omit optional,
unknown and exceptional values. Reads, destructuring and type assertions alone do not establish
these paths. The program derives paths from package signatures and unchanged adapter returns.
For a paired response use relations on the delivery with the same field grammar. Omit output there.
Paths start at the raw response. Input indices address fields and exclude receiver. For a service
that returns a request id unchanged inside receipt, the effects list can be
[{"kind":"deliver","target":"service","receiver":0,"fields":[1],"relations":[{"path":["receipt","id"],"copy_from":{"input_index":0,"path":["id"]}}]}]
Omit response relations when the package provides no evidence for them.
An interface requirement applies only if the invocation is retained. For a proven closed interface use
input_contract with remainder=independent on the supported arguments. Use if_present to preserve presence
and supplied information. Optional does not imply safe omission. A variable mapped to an object member
(e.g. names.map(n => ({name:n}))) flows to [each,"name"], not to the entire object.
For a source action with role=call, preserve the actual invocation on each path that reaches it. An imported
factory or constructor with this role receives its argument fields at a tool location and returns a handle
via response. A dependency on the options alone omits that call. Do not infer network traffic from construction.
A user-visible print is one delivery to a user location. A local helper is never itself a tool request.
Mutate before=current refers to the target's reaching version. after is the replacement reference,
{"append":ref} for added content only, or {"absent":true} for deletion. Use {"kind":"literal","value":null}
for a stored null. Store private caches in runtime_context.
Use after for the actual successful state. Put separate operation options in controls:[ref,...].
For a property such as existence or lock status use one state_only:true location per property
and address for both reads and writes. Bind the address with operand_refs. A successful lock
sets after:{"kind":"literal","value":true}. Neither options nor flags are stored payload.
Use ordinary storage for actual saved content. Preserve completed effects and failure paths.
Local value updates flow through result ports. Use those results directly. Do not mirror local
snapshots in runtime_context or add a Mutate for them. Keep genuine shared writes on their actual paths.
For a possible replacement of task-local runtime_context, may=true retains both the prior and possible
new state. No explicit case is needed for that uncertainty alone. Preserve any known branch condition.
- For several ordered actions use segments of units. On a composite IR give each segment action equal to its
exact source_action ref. Each segment's outputs exports the next CFG output(s). For internal temporaries use
named relations or named source/response inputs, with no outputs. Use output_bindings only for forwarding
case/loop/control results. Nested units omit outputs and use the enclosing yield. Keep genuine conditional
effects inside the case where they occur, including calls completed before a later failure. For real CFG
control put branch, merge, member or append ops inside a Control in UnitSequence.segments. Never put ops at IR root. Do not enumerate algorithms or action paths.
The program binds local calls and returns. Write only the operations owned by this definition.
Summarize only a call left without a linked body. Trace every result, delivery and later state read to
its producers in executable rules. Mentioning a dependency in reason alone loses it.
When a helper selects or creates a handle, connect the selected value to the consuming receiver.
On reuse, read the existing version. On creation, preserve the actual initialization inputs and use
mutate for the shared assignment on success. A failed creation skips that assignment. A later failure
retains an already completed update.
Carry the actual value through projections and defaults used by guards. In JavaScript, omission and
undefined activate a declared default. Preserve false, zero, empty string and null as supplied.
Use if/then/else in relations for value choices, defaults and conditional members. A dependency or
reason alone cannot express which value exists. Test a unit input with an optional field path. input_index
indexes this unit's inputs, including an acquired value, earlier local or available response. Project
once, e.g. [0,"label"] selects the first response's label. Use a field reference, literal, or undefined
in each arm. Omit means no object key.
{"output":"tag","if":{"input_index":1,"test":"string"},"then":1,"else":{"kind":"undefined"}}
{"output":"item","path":["size"],"if":{"input_index":0,"test":"truthy"},"then":0,"else":{"kind":"omit"}}
{"output":"enabled","if":{"input_index":0,"test":"missing"},"then":{"kind":"literal","value":true},"else":0}
Chain another if/then/else in else for ordered tests of the same input and path. First match wins.
Keep choices outside protected outcomes. To test an earlier computed result, name it in the next unit's
inputs. Preserve missing keys, default initializers, member presence, array counts and failed actions.
Keep an inner choice even when its result is transformed. For format(x || defaultValue), first choose
the value, then derive the formatted field from that value. Keep the literal components of a derived path.
Test the value the source actually tests. For parts.join('|') || 'untitled', even [""] produces empty
text. Compute it once, then test that local. Use these two segments in order:
[{"mode":"local","inputs":[0],"relations":[{"output":"text","depends":[{"input_index":0,"property":"value","path":[{"kind":"each"}]},{"input_index":0,"property":"cardinality"}]}],"reason":"The text uses the ordered member values and a separator between members."},{"mode":"local","inputs":["text"],"relations":[{"output":"label","if":{"input_index":0,"test":"truthy"},"then":0,"else":{"kind":"literal","value":"untitled"}}],"outputs":["label"]}]
Use cardinality alone only for an actual count. Preserve explicit comparisons with equals and the
literal tested, including when the selected result is a Boolean.
In JavaScript, missing tests undefined (including absent members), truthy tests || defaults. Keep a
nullish short circuit distinct from an ordinary nested read that can throw.
Use guarded cases for existing multi-step alternatives. For different operands,
short-circuit work or conditional effects, keep the source CFG branches. Acquire a fallback clock only
on its fallback path. Preserve an exception that stops a later call or write, including serialization.
For label(row) choosing an alias when present, keep the presence test and
select alias or name on its own path. A conditional output key needs its presence condition and value.
For a cached lookup, read the cache and test the key. A hit returns the stored entry. Only a miss sends
the request and updates the cache on success. Preserve what is known even if one field is uncertain.
For an object-or-null handle test object. In choices truthy follows JS/TS truthiness, elsewhere use a Boolean.
Keep {} defaults distinct from false or null. When the normal successor selects a member, yield the raw
response. Project a response once at its actual consumer. An exact expressions supplement may target
path=["segments",i] when its referenced input fields identify one derived scalar in that unit.
For protected_action provide all normal outputs in order, including unused ones. Only an explicit
throw_output is exceptional. The program supplies its routing. Keep the real receiver, request fields, response
and status updates. Use explicit cases only for additional source-specific behavior such as a
write completed before a later failure. For manual cases use the following phase convention.
Preserve the actual boundary. Calling a local SDK does not establish a remote send. Use local_error
for a failed local construction with no resulting handle or success write. A normal call keeps its
delivery and response. A throw before sending uses pre_request_error without this request. A throw
after sending uses post_request_error with the same deliver target, receiver and fields (even zero
arguments), without a successful response. If the source leaves both timings possible, give BOTH
mutually exclusive throw cases in the same outcome group, sharing the exception exit. Name the missing
timing evidence in their conditions. When timing is known use only supported paths. Keep actions
completed before failure and skip later effects.
Use disposition=throw for control flow. Keep actions completed before the throw. Supply raise only when
outcome.exception_index receives the exception value. Omit raise on an ordinary throwing branch.
For a protected one-way print, bind the unused normal slot to completion_index and the throw slot to
exception_index. Omit absent ports. Keep a consumed result on return_index. Never invent a null return.
Example with completion at port 0 and an exception before delivery at port 1:
{"segments":[{"kind":"cases","outcome":{"completion_index":0,"exception_index":1},"cases":[{"name":"sent","phase":"normal","condition":"print succeeds","disposition":"return","segments":[{"mode":"local","effects":[{"kind":"deliver","target":"out","fields":[0]}]}]},{"name":"failed","phase":"local_error","condition":"print throws before delivery","disposition":"throw","raise":{"kind":"local","name":"__raised__"}}]}]}
Examples of individual IR records (illustrative names only):
{"mode":"local","inputs":[0,{"kind":"literal","value":"today"}],"outputs":["range"],"relations":[{"output":"range","path":["start"],"depends":[{"input_index":0,"property":"value"}]},{"output":"range","path":["end"],"copy_from":{"input_index":1}}],"reason":"The captured start and fixed end determine the two dates."}
{"mode":"local","inputs":[0,{"name":"reply","response":0}],"effects":[{"kind":"deliver","target":"service","fields":[0],"required":[{"input_index":0,"property":"value","path":["id"]}]}],"outputs":["reply"],"reason":"The lookup requires id. Other keys are undocumented.","evidences":[{"file":"skill/sdk.ts","start_line":4,"end_line":4,"reason":"The lookup signature requires the record id."}]}
{"mode":"local","inputs":[0,{"name":"channel","source":"activeChannel"}],"effects":[{"kind":"deliver","target":"service","receiver":"channel","fields":[0],"input_contract":{"inputs":[{"input_index":0,"required":[{"property":"value","path":["id"]}],"remainder":"independent","reason":"The service reads only id."}],"reason":"The callee ignores other members.","evidences":[{"file":"skill/service.js","start_line":4,"end_line":5,"reason":"Receiver body"}]}}],"reason":"The active channel sends the packet. The service reads only id."}
{"mode":"local","effects":[{"kind":"mutate","target":"report","before":"current","after":1}],"outputs":[]}
{"mode":"local","inputs":[{"name":"clock","source":"time"}],"outputs":[0]}"""


def build_processing_revision_prompt(*, files, flow, runtime_contract, scope, global_requirements):
    from skillflow.common.llm.sections import render_fragment_material
    _working_documents({"flow": flow}, ("flow",))
    previous = render_fragment_material("processing",
        {"documents": {"flow": flow}, "scope": scope, "runtime_contract": runtime_contract})
    return _render("Review only the authorized processing records.",
        previous, global_requirements, source_packet(files),
        'Return {"coverage_slots":[...]}. Each row names instruction_id and exactly one of '
        'modeled (a complete executable Unit or UnitSequence), keep ("modeled" only where allowed), '
        'operations or attachments. For an attachment-only change on an unchanged CFG '
        'instruction, return attachments:[{"path":"<copy attachment_pointer>",'
        '"value":<complete typed contract>}]. The program fills the unedited fields from the signed original row '
        'and validates the result. Return exactly one disposition for every required slot. '
        "For a challenged placeholder, operations:[{path:<listed placeholder_operation>,value:<complete operation>}] "
        "edits only that operation and retains all siblings. Its actual source-backed call must include its interface contract. "
        "A modeled slot may introduce new_locations and new_expressions when its actual operations require them. "
        "The new location must be referenced by the submitted record and have physical source evidence. "
        "Existing declarations stay read-only. Supply a modeled record for each missing or excluded owner. "
        "Preserve known inputs, conditional effects and outputs even if a field's exact derivation is unknown. "
        "Retired IDs are program-owned in this scope. The program keeps other records "
        "and strictly validates the whole composition. The schema below defines the slot value types; "
        "do not submit the complete fragment. slots.required_attachments lists the required field, operation coordinate "
        "and input count for the retained or rejected shape. Fill every required attachment on modeled operations, "
        "including new operations; apply the same conditional rules if operations move or change. Use the read_only "
        "declarations to bind actual locations and expressions. For merge operations use the current CFG's "
        "read_only.current_joins, its incoming block IDs and the producer of each input version. Reachability alone "
        "does not establish which value the source selects. validation_gaps and rejected_record are prior diagnostics "
        "and failed evidence: resolve their causes within this owner, including required local producer definitions.\n"
        + _fragment_format("processing") + "\n" + slot_wire_instructions("coverage_slots", "instruction_id"))
