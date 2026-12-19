"""Checks for the galgame-style choice demo on site/index.html."""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE_DIR = ROOT / "site"
INDEX_HTML = SITE_DIR / "index.html"


def _load_demo_tree(html: str) -> dict:
    marker = "const DEMO_TREE = "
    start = html.find(marker)
    assert start != -1, "DEMO_TREE definition not found in site/index.html"
    brace_start = html.find("{", start + len(marker))
    assert brace_start != -1, "DEMO_TREE opening brace not found"
    depth = 0
    in_str = False
    escape = False
    for idx in range(brace_start, len(html)):
        ch = html[idx]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[brace_start : idx + 1])
    raise AssertionError("Unterminated DEMO_TREE object in site/index.html")


def test_site_demo_tree_voices_exist_and_all_clips_reachable() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    tree = _load_demo_tree(html)
    nodes: dict[str, dict] = tree["nodes"]
    start_id = str(tree["start"])
    assert start_id in nodes

    for node_id, node in nodes.items():
        voice_rel = node["voice"]
        voice_path = SITE_DIR / voice_rel
        assert voice_path.is_file(), f"Missing voice file for node {node_id}: {voice_rel}"
        if node.get("end"):
            assert node["choices"] == []
        else:
            choices = node["choices"]
            assert 2 <= len(choices) <= 4, f"Node {node_id} should offer 2-4 choices"
            for choice in choices:
                assert choice["label"].strip()
                assert str(choice["next"]) in nodes

    # BFS from the opening node must reach every clip 00..07.
    seen: set[str] = {start_id}
    queue: deque[str] = deque([start_id])
    while queue:
        cur = queue.popleft()
        for choice in nodes[cur]["choices"]:
            nxt = str(choice["next"])
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)

    expected_nodes = {str(i) for i in range(8)}
    assert seen == expected_nodes, f"Unreachable nodes: {expected_nodes - seen}"
    reached_voices = {nodes[n]["voice"] for n in seen}
    assert reached_voices == {f"voice/0{i}.mp3" for i in range(8)}

    # Clip 04 ("害羞了？") must only follow clip 03 ("一直看着她").
    parents_of_4 = [
        node_id
        for node_id, node in nodes.items()
        if any(str(c["next"]) == "4" for c in node["choices"])
    ]
    assert parents_of_4 == ["3"], f"Expected node 4 to only follow node 3, got {parents_of_4}"


def test_site_demo_has_no_fake_input_or_send_button_and_keeps_attribution() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")

    assert not re.search(r"<(input|textarea)\b", html, re.IGNORECASE)
    for forbidden in ('id="send"', 'id="typed"', 'class="caret"', 'class="input"', "按 Enter 发送"):
        assert forbidden not in html, f"Found leftover input UI artifact: {forbidden}"

    assert "つくよみちゃんコーパス" in html
    assert "不适用 MIT" in html
    assert "site/voice/LICENSE.txt" in html
