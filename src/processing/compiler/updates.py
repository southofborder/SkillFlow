"""Convert a local update to an explicit new value version."""



def update_transfer(ir):
    """Lower a proved local change to its normal value, with no global write."""
    from skillflow.processing.compiler.outcomes import complete_outcomes
    from skillflow.processing.compiler.records import _input, _row

    meta = ir["metadata"]
    update = meta.get("local_transfer") or meta["local_update"]
    op = dict(op=update["op"], output="updated")
    if op["op"] == "update_fields":
        op.update(input=_input(), updates=[dict(path=[update["field"]], value=_input(len(ir["inputs"])-1))])
    elif op["op"] == "append":
        op.update(input=_input(), mode="item", value=_input(1))
    else:
        op.update(inputs=[_input(), _input(1)], reason="Compute the local value from the receiver and supplied operand.",
                  fields=[dict(path=[], property="value", depends=[
                      dict(property="value", input_index=i, path=[]) for i in range(2)])])
    result = _row(ir, [op], [{"kind": "local", "name": op["output"]}])
    complete_outcomes(ir, result, {})
    return result
