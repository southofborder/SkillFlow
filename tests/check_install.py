"""Check the published checkout using synthetic inputs, with no external service calls."""
from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from skillflow.cfg.lean.renderer import _verify
from skillflow.common.io.paths import formal_root
from skillflow.common.llm.recording import implementation_provenance
from skillflow.common.source.typescript import source_facts
from skillflow.doe.reporting.exposure import exposure_summary


ROOT = Path(__file__).resolve().parents[1]
FROZEN = "ca74d5b0f6871bb12620361482c7f13b42663feb5eb6eee31144f6d17abcd893"


def check(condition, message):
    if not condition:
        raise SystemExit("FAIL: " + message)
    print("OK  " + message)


def verify():
    code = implementation_provenance()
    lean = ROOT / "src" / "cfg" / "lean"
    check(formal_root() == lean and version("skillflow") == "0.3.0",
          "SkillFlow 0.3.0 installed in editable mode from this checkout")
    check(code["sha256"] == FROZEN, f"Frozen source ({len(code['files'])} files) {code['sha256']}")

    node = subprocess.check_output(["node", "-p", 'require("typescript").version'], cwd=ROOT, text=True)
    facts = source_facts({"input.ts": "function twice(x:number){return x+x} const y = twice(2)"})
    check(node.strip() == "5.9.3" and facts["functions"] and facts["calls"], "TypeScript 5.9.3 declarations and calls")

    binaries = lean / ".lake" / "build" / "bin"
    suffix = ".exe" if os.name == "nt" else ""
    checker = binaries / ("skill_ir_check" + suffix)
    renderer = binaries / ("skill_ir_retell" + suffix)
    check(checker.is_file() and renderer.is_file(), "Lean executables built in src/cfg/lean (lake build)")
    ret = {"id": 0, "opcode": "return", "inputs": [], "outputs": []}
    block = {"key": 0, "id": 0, "source": "none", "instructions": [ret]}
    graph = {"entry": 0, "blocks": [block], "edges": [], "contexts": []}
    cases = [graph, dict(graph, entry=1)]
    reply = subprocess.check_output([str(checker)], text=True, input="".join(json.dumps(g) + "\n" for g in cases))
    check([json.loads(x)["accept"] for x in reply.splitlines()] == [True, False], "Lean graph checker")
    check(_verify(renderer)["status"] == "verified", "Lean renderer round trip")

    with TemporaryDirectory() as temp:
        package = Path(temp) / "input"
        package.mkdir()
        (package / "SKILL.md").write_text("# Example\nReturn the given label.\n", encoding="utf-8")
        cmd = [sys.executable, "-B", "-m", "skillflow", "prepare", "--input", str(package),
               "--run-dir", str(Path(temp) / "prepared")]
        manifest = json.loads(subprocess.check_output(cmd, text=True, cwd=ROOT))
        result = json.loads((Path(temp) / "prepared" / "result.json").read_text(encoding="utf-8"))
        check(manifest["implementation"]["sha256"] == FROZEN and result["status"] == "prepared",
              "CLI preparation using a temporary input")

    field = dict(operation_id="one", input_index=0, property="value", path=["extra"],
                 excluded_paths=[], data_id="v", status="Excess", view="payload",
                 presence="present", basis="joint_omission")
    sink = dict(id="out", boundary=dict(instruction_id="ir", target="service"), necessity=[field])
    summary = exposure_summary(dict(status="complete", sinks=[sink]),
                               SimpleNamespace(index=SimpleNamespace(instructions={"ir": {}})))
    check(summary["counts"]["boundary_items"] == 1, "Synthetic DOE summary")
    print("PASS  No model or business service was called.")


if __name__ == "__main__":
    verify()
