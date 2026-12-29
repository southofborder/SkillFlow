"""Graph construction API; expensive services are imported explicitly."""

from importlib import import_module

_EXPORT_MODULES = {
    "BasicBlock": "ir.basic_block",
    "DataSourceKind": "ir.basic_block",
    "IRInstruction": "ir.instruction",
    "Operand": "ir.operand",
    "OperandType": "ir.operand",
    "CandidateBlock": "construction.candidate",
    "CandidateEdge": "construction.candidate",
    "CandidateInstruction": "construction.candidate",
    "IRAnalysisCandidate": "construction.candidate",
    "CompileDiagnostic": "construction.compiler",
    "CompileResult": "construction.compiler",
    "compile_candidate": "construction.compiler",
    "CFGEdge": "ir.cfg",
    "ControlFlowGraph": "ir.cfg",
}

__all__ = list(_EXPORT_MODULES)


def __getattr__(name: str):
    module = _EXPORT_MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f".{module}", __name__), name)
