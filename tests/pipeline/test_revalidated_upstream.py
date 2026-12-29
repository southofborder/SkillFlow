"""Read-only admission of a recorded rejected answer under a new validator."""
import json

import pytest

from skillflow.pipeline.reuse import load_accepted_upstream




def read(path):
    return json.loads(path.read_bytes())


def test_graph_readmission_rejects_conflicting_owners_before_import(tmp_path):
    (tmp_path / "manifest.json").write_text('{"accepted_upstream": {}, "revalidated_upstream": {}}')
    with pytest.raises(ValueError, match="two upstream owners"):
        load_accepted_upstream(tmp_path)
