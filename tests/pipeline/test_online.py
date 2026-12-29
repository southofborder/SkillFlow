from copy import deepcopy

import pytest

from skillflow.pipeline.stages import load_step, prepare_step, run_step


class Client:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), 0

    def complete(self, prompt):
        self.calls += 1
        return deepcopy(self.responses.pop(0))


def test_document_and_dependencies_are_sealed(tmp_path):
    source = tmp_path / "source.md"
    source.write_text("Original source")
    directory = tmp_path / "step"
    prepare_step(directory, "Source-only understanding", kind="document", dependencies=[source])
    assert run_step(directory, client=Client("# Flow\nPreserve source relationships."))
    assert load_step(directory).startswith("# Flow")
    source.write_text("Changed source")
    with pytest.raises(ValueError, match="changed"):
        load_step(directory)
