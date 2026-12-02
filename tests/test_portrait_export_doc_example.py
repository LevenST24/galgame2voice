"""The v2 expressions.json example in PORTRAIT_EXPORT.md must load as written.

The loader drops a whole v2 index without a word when `faces` or
`expression_sets` is missing, so an author copying a wrong example sees no portrait.
"""

import json
import re
from pathlib import Path

from galgame2voice.services.portrait_manifest import load_portrait_manifest

DOC = Path(__file__).resolve().parents[1] / "docs" / "development" / "PORTRAIT_EXPORT.md"


def _expressions_example() -> dict:
    blocks = re.findall(r"```json\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    examples = [json.loads(block) for block in blocks if '"expression_sets"' in block]
    assert len(examples) == 1, "PORTRAIT_EXPORT.md should hold one expressions.json example"
    return examples[0]


def test_doc_expressions_json_example_loads(tmp_path):
    data = _expressions_example()
    portrait = tmp_path / "portrait"
    for costume_id, costume in data["costumes"].items():
        (portrait / costume_id).mkdir(parents=True)
        for sprite in costume["sprites"].values():
            (portrait / costume_id / sprite["file"]).write_bytes(b"\x89PNG")
    (portrait / "expressions.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    loaded = load_portrait_manifest(portrait)

    assert loaded is not None
    assert set(loaded["faces"]) == set(data["faces"])
    assert {e: [x["id"] for x in pool] for e, pool in loaded["expression_sets"].items()} == {
        e: [x["id"] for x in pool] for e, pool in data["expression_sets"].items()}
