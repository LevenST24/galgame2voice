"""The offline demo and the website's choice demo ship with every picture and voice they play."""

import json
from pathlib import Path

from galgame2voice.services.emotion_classifier import VALID_EMOTIONS

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "galgame2voice" / "static" / "demo"


def test_shipped_offline_demo_is_complete_and_under_2_mb():
    script = json.loads((DEMO / "script.json").read_text(encoding="utf-8"))
    sprites = script["portrait"]["sprites"]["cardigan"]
    used = {*script["background"]["variants"].values(), *(sprite["file"] for sprite in sprites.values())}
    for number, line in enumerate(script["lines"]):
        assert line["index"] == number and line["zh"].strip() and line["emotion"] in set(sprites) & VALID_EMOTIONS
        [chunk] = line["audio"]["chunks"]
        assert chunk["sentence"] == line["ja"]
        used.add(chunk["audio_url"])
    assert len(used) == 14

    files = {f"/static/demo/{path.relative_to(DEMO).as_posix()}": path for path in DEMO.rglob("*") if path.is_file()}
    assert set(files) == {*used, "/static/demo/script.json", "/static/demo/ATTRIBUTION.txt"}
    assert all(files[url].stat().st_size > 5_000 for url in used)
    assert sum(path.stat().st_size for path in files.values()) <= 2 * 1024 * 1024
    assert "creativecommons.org/licenses/by/3.0" in files["/static/demo/ATTRIBUTION.txt"].read_text(encoding="utf-8")


def test_every_choice_in_the_website_demo_leads_to_a_voiced_line():
    page = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    tree, _ = json.JSONDecoder().raw_decode(page.split("const DEMO_TREE = ", 1)[1])
    reached, waiting = set(), [str(tree["start"])]
    while waiting:
        name = waiting.pop()
        if name in reached:
            continue
        reached.add(name)
        node = tree["nodes"][name]
        assert (ROOT / "site" / node["voice"]).is_file(), node["voice"]
        assert bool(node["choices"]) != bool(node.get("end")), name
        waiting += [str(choice["next"]) for choice in node["choices"]]
    assert reached == set(tree["nodes"])
