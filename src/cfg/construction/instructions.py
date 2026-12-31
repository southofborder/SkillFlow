"""A single ordered instruction language for code and natural-language definitions."""
from skillflow.cfg.construction.ordered import entry_catalogue
from skillflow.common.source.typescript import source_facts
from skillflow.common.llm.prompt_format import compact_json

ACTIONS = """ACTION BOUNDARIES (same for prose, embedded commands and code)
Evidence                              Represent
Already required access or capability  Assumption. No check, grant or send unless directed.
Usage example or illustrative data     Shape or evidence only. No independent run.
Instruction to create or update data   Actual runtime values → content → write. A field list is only a schema.
Change a resource property             Keep the address and options separate. Later checks read the changed property.
Explicit instruction to check access   A check with its actual result. Preserve what failure prevents.
First && second / first || second      Two actions. Second runs only on first's success / failure respectively.
One step described in multiple places  One action per actual execution. Link the implementation when supported.
Preserve the command's real working state. Never infer an external recipient from a heading or assumption.
Read conditions on actions separately from conditions selecting values. Retain failures before later effects."""


GUIDE = """ORDERED SOURCE INSTRUCTIONS
Return one JSON object {"entry":"main","instructions":[...]}.
Record control, actual input/output wiring and physical source only. Python forms blocks,
assigns control transfers, binds formals, infers known signatures and routes normal/exception continuations.
Field formulas, Deliver, Mutate and interface semantics belong in processing. No blocks, opcode,
role, source_kind, free metadata, explanations or constraints in the reply.

Use these row forms. All labels and result names are globally unique. A string operand is a result
name. Each ref needs "source":["skill/path.ext",firstLine,lastLine] (last optional). Use physical lines.
1. {"label":"main","source":["skill/main.md",3]} begins a region. A plain label without a
   terminator before it continues sequentially. Use a jump to any other successor.
2. {"label":"f1"} opens a predeclared function. Its listed result names are already in scope.
   Use every predeclared label exactly once, without a separate receive or defaults. Define other
   functions e.g. prose or Python with {"label":"helper","function":{"public":false,"params":["p"]},
   "source":["skill/main.md",5,9]}. Include independent entries as public. All definitions in one stream.
3. {"ref":"make","inputs":["p",{"literal":3}],"outputs":["packet"],"source":["skill/main.md",6]}
   is an ordinary source operation. Use a distinct local ref per action. Always expose all actual
   inputs in evaluation order including constants. A resource {"external_resource":"storage"}
   identifies a location, never its contents. Use {"context_key":"customer"} at the actual
   read, including beside other operands. Each occurrence reads afresh. To reuse one answer,
   name its result and pass that result. A zero-input or
   effect-only operation uses [] on that side. Separate independently observable actions, separate
   serialization and file write, request and later projection, construction and cache write.
   Group pure same-path computations with private intermediates when their value dependencies suffice.
   LOCAL VALUES. Give each initializer its own result. For a compiler-listed update below, use
   that original result everywhere the local is read or written. One action per listed source span,
   inputs [original,value] (property assignment may use [original,{"literal":"key"},value]),
   outputs []. Evaluate any nested call first. The program supplies the updated result and merges.
   For other updates, including prose, name each new snapshot explicitly, e.g. start -> items0,
   append(items0,row) -> items1, save(items1). Merge those results with form 6 at joins and loop
   headers. Keep an observed method return separate from the updated object. Prefer a pure value
   action for mapping members with no independent effects.
   Omit pass-through copies, empty jumps and labels used only for straight-line continuation.
   A value calculation that can interrupt execution needs its own action before the dependent effect.
4. {"ref":"ask","local_entry":"f1","inputs":["packet"],"outputs":["answer"],"source":["skill/main.md",7]}
   calls a local definition. Use only the actually supplied arguments in order, including an
   explicitly supplied undefined (its own value operation). Preserve false, null and omission.
   Bind nested local calls separately in source evaluation order. Build passed objects first.
   Keep the actual argument intact. For send(record) pass record even if the function uses
   only record.name. For send({name:record.name, tag:record.tag}) build both fields, then pass
   that one object. A lookup key selects content and is not itself part of the selected value.
   Never inline a definition or duplicate its effects. For external receiver.method(arg), keep
   inputs [receiver,arg], output the raw response and separately project it if used. Keep external
   resources separate from actual data. For multiple calls at one span identify the actual invocation
   by call_index (zero-based within that span, arguments before enclosing invocation).
5. {"branch":"ok","then":"yes","else":"no","source":["skill/main.md",8]} tests one result.
   For a computed test, first give a value action producing that Boolean (including length comparison,
   equality and negation). Preserve the actual operand, e.g. test the result of joining members.
   Use a branch for conditional effects, acquisitions, short-circuit actions, loops and early exits.
   Expose the condition at the physical test line. Keep a real collection's empty/nonempty split
   distinct from joining or filtering its members. Name the actual input result of the condition.
   Keep pure value choices inside an operation. For "for (const x of items)", branch on items
   itself at the loop header. Start the true body with one action reading items and producing x
   at the same source line. The program supplies has_member and member. Keep the backedge
   and the exit, and use {"jump":"label"} to transfer control.
6. {"ref":"merge","inputs":[{"from":"left","result":"x"},{"from":"right","result":"y"}],
   "outputs":["chosen"],"source":["skill/main.md",9]} selects one value at a join. Use actual
   incoming region labels, including seed and loop backedge. A backedge can supply the
   preceding iteration's update. Loop over the check, not a one-time action preceding it.
7. {"return":["answer"],"source":["skill/main.md",9]} or {"throw":["error"],"source":["skill/main.md",10]}.
   Use [] if no value. End each function explicitly. Use on_throw:"handlerLabel" on a protected
   operation for a handler, error:"errorResult" if consumed. Keep error out of normal outputs.
   On failure, nested calls propagate to the nearest applicable handler. Use on_throw:"propagate"
   for a source failure not covered by automatic routes. Program routes identifiable external await,
   constructors and interrupting resource actions. Represent cleanup on each applicable exit.
   No artificial failure Boolean or error payload. A catch with no work can target its
   actual continuation directly. For a shared catch that consumes an error, use
   distinct error outputs per failing site and merge them at the handler using form 6. If only one
   operation can produce a particular exception, use its error directly. An unhandled throw that
   exits the function uses throw. A caught explicit throw transfers to its handler.
8. Prose instructions are executable by the agent even without a script implementation. Keep actual
   reads, generation, writes and returns. Where file provenance is unknown keep the specified read
   and output. A workflow that invokes an implementation must not repeat the implementation's writes.
   For "create a file with the operator's values" use a real entry parameter and consume it, e.g.
   {"label":"configure","function":{"public":true,"params":["options"]},"source":["guide.md",3,6]}
   {"ref":"store","inputs":[{"external_resource":"config file"},"options"],"outputs":[],
    "on_throw":"propagate","source":["guide.md",3,6]}
   {"return":[],"source":["guide.md",6]}
   For A && B keep B on the success edge only. Use the result of A or its actual failure exit.
   Preserve literal arguments verbatim. Read a runtime resource before using its value in a test.
   A prohibition alone never creates a filtering operation. Preserve module initialization, distinct
   independent callable functions, shared state reads, successful writes, and script-only paths.
   Place import-time operations in the main module entry with a normal return on successful load.
   Results are local to an entry. Read shared bindings at use sites instead of referring to a
   result of another independent entry.
   Keep prose workflows and script-only capabilities in separate public definitions. Do not add
   calls from the module to independent exports. Preserve arity and return the actual result
   (one or none). Empty arrays are values, e.g. [{"literal":[]}].
   If a workflow must stop, decline or ask, keep that action and end the affected path.
   Only continue when the source permits it. Consume a result only on paths that produce it.
   Put the guard at the caller when needed. Never invent a result or throw just to fill a port.
""" + ACTIONS


def inventory(files):
    """Send the resolved declarations and call sites once; synthetic ids never leave this stage."""
    from skillflow.cfg.construction.declarations import declarations
    entries = entry_catalogue(files)
    ids = {f["id"]: key for key, f in entries.items()}
    names = [[key, f["name"], f["source"]["file"], f["source"]["start_line"],
              [key + "." + p["name"] for p in f["params"]]] for key, f in entries.items()]
    facts = source_facts(files)
    calls = [[ids.get(c["owner"], c["source"]["file"]), c["source"]["start_line"],
              ids[c["target"]], len(c["args"])] for c in facts["calls"] if c["target"] in ids]
    updates = [[u["source"]["file"], u["declaration"]["start_line"], u["source"]["start_line"],
                u["source"]["end_line"], u.get("field")] for u in facts.get("local_updates", ())]
    seen = {(f["source"]["file"], f["source"]["start_line"], f["name"]) for f in entries.values()}
    other = [[s.file, s.first, s.name, public] for s, public in declarations(files)
             if (s.file, s.first, s.name) not in seen]
    return ("\nProgram entries [label,name,file,line,formal result names]\n" + compact_json(names)
            + "\nResolved local calls [caller or file,line,target label,actual arity]\n" + compact_json(calls)
            + "\nCompiler-listed local updates [file,initializer line,first line,last line,key or null]\n" + compact_json(updates)
            + "\nOther source declarations (provide headers) [file,line,name,public]\n" + compact_json(other))
