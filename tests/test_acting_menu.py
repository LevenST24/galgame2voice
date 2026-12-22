"""Acting menu construction and per-line act sanitization."""

import logging

import pytest

from galgame2voice.services.chat_pipelines.acting_menu import (
    FACE_LIMIT,
    build_acting_menu,
    pick_face_labels,
    sanitize_act,
)
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES

LOGGER_NAME = "galgame2voice.services.chat_pipelines.acting_menu"


def portrait_payload() -> dict:
    return {
        "enabled": True,
        "default_costume": "uniform",
        "costumes": [{"id": "uniform", "name": "制服"}, {"id": "casual", "name": "便服"}],
        "sprites": {
            "uniform": {
                "smile": {"file": "smile.png"},
                "smile_alt": {"file": "smile_alt.png"},
                "blush_smile": {"file": "blush.png"},
                "angry": {"file": "angry.png"},
                "unlabeled": {"file": "unlabeled.png"},
            },
            "casual": {
                "smile": {"file": "smile.png"},
                "blush_smile": {"file": "blush.png"},
                "casual_face": {"file": "casual.png"},
            },
        },
        "faces": {
            "smile": {"label": "微笑", "blush": "blush_smile"},
            "smile_alt": {"label": "微笑", "blush": None},
            "blush_smile": {"label": "脸红微笑", "blush": None},
            "angry": {"label": "生气", "blush": None},
            "unlabeled": {"label": "", "blush": None},
            "casual_face": {"label": "便服脸", "blush": None},
        },
    }


def _single_outfit(labels: dict) -> dict:
    return {
        "default_costume": "only",
        "costumes": [{"id": "only"}],
        "sprites": {"only": {face_id: {} for face_id in labels}},
        "faces": {face_id: {"label": label, "blush": None} for face_id, label in labels.items()},
    }


MENU = {
    "outfit": "uniform",
    "faces": ["微笑", "生气"],
    "face_ids": {"微笑": ["smile", "smile_alt"], "生气": ["angry"]},
    "poses": ["a", "b"],
    "blush": True,
    "motions": list(MOTIONS),
    "fx": list(FX),
}


@pytest.fixture
def log(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    return caplog


def _sanitize(act, menu=MENU, line_index=0, character="测试"):
    return sanitize_act(act, menu, line_index=line_index, character=character)


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_menu_shape_is_unchanged(version):
    portrait = portrait_payload()
    portrait["version"] = version
    assert build_acting_menu(portrait) == {
        "outfit": "uniform",
        "faces": ["微笑", "生气"],
        "face_ids": {"微笑": ["smile", "smile_alt"], "生气": ["angry"]},
        "poses": [],
        "blush": True,
        "motions": list(MOTIONS),
        "moves": list(MOVES),
        "fx": list(FX),
    }


def test_face_order_follows_first_face_id_not_alphabetical_label():
    payload = _single_outfit({"z_face": "Zeta", "a_face": "Alpha", "b_face": "Beta"})
    assert build_acting_menu(payload)["faces"] == ["Zeta", "Alpha", "Beta"]


def test_requested_outfit_wins_then_default_then_first():
    payload = portrait_payload()
    assert build_acting_menu(payload, "casual")["outfit"] == "casual"
    assert build_acting_menu(payload, "missing")["outfit"] == "uniform"
    del payload["default_costume"]
    assert build_acting_menu(payload, "missing")["outfit"] == "uniform"
    payload["default_costume"] = "does-not-exist"
    assert build_acting_menu(payload)["outfit"] == "uniform"


def test_casual_outfit_reports_its_own_faces():
    menu = build_acting_menu(portrait_payload(), "casual")
    assert menu["faces"] == ["微笑", "便服脸"]
    assert menu["face_ids"] == {"微笑": ["smile"], "便服脸": ["casual_face"]}
    assert menu["blush"] is True


@pytest.mark.parametrize("outfit,requested", [("uniform", None), ("casual", "casual")])
def test_blush_is_false_when_the_resolved_outfit_lacks_the_variant(outfit, requested):
    payload = portrait_payload()
    del payload["sprites"][outfit]["blush_smile"]
    menu = build_acting_menu(payload) if requested is None else build_acting_menu(payload, requested)
    assert menu["blush"] is False


def test_menu_is_capped_at_forty_labels():
    payload = _single_outfit({f"face-{i}": f"标签{i}" for i in range(FACE_LIMIT + 5)})
    for i in range(FACE_LIMIT + 5):
        payload["sprites"]["only"][f"face-{i}"] = {"file": f"{i}.png"}
    menu = build_acting_menu(payload)
    assert len(menu["faces"]) == FACE_LIMIT
    assert menu["faces"][0] == "标签0"
    assert menu["faces"][-1] == f"标签{FACE_LIMIT - 1}"
    assert f"标签{FACE_LIMIT}" not in menu["face_ids"]


def test_repeated_label_after_the_cap_does_not_grow_the_list():
    payload = _single_outfit({f"face-{i}": f"标签{i}" for i in range(FACE_LIMIT)} | {"overflow": "标签0"})
    menu = build_acting_menu(payload)
    assert len(menu["faces"]) == FACE_LIMIT
    assert menu["face_ids"]["标签0"] == ["face-0", "overflow"]


def test_a_long_face_list_keeps_plain_expressions_before_overlays():
    labels = ["微笑", "阴影·微笑", "泪眼·微笑", "闭眼微笑", "惊讶轻语", "生气", "无高光·生气", "害羞"]
    assert pick_face_labels(labels, 3) == ["微笑", "生气", "害羞"]
    assert pick_face_labels(labels, 6) == ["微笑", "泪眼·微笑", "闭眼微笑", "惊讶轻语", "生气", "害羞"]
    assert pick_face_labels(labels, 8) == labels


def test_no_portrait_returns_none():
    assert build_acting_menu(None) is None
    assert build_acting_menu(None, "uniform") is None


@pytest.mark.parametrize("act,menu", [
    ({"face": "微笑", "pose": "a", "motion": "nod", "blush": True, "fx": "heart"}, MENU),
    ({"motion": None, "fx": None}, MENU),
    ({"blush": False}, {**MENU, "blush": False}),
])
def test_valid_acts_survive_unchanged(act, menu):
    assert _sanitize(act, menu) == act


def test_each_invalid_field_is_dropped_and_logged_while_valid_ones_survive(log):
    act = {"face": "不存在", "pose": "c", "motion": "laugh", "blush": "yes", "fx": "flash", "outfit": "casual", "extra": 1}
    assert _sanitize(act, line_index=7, character="测试角色") == {}
    text = log.text
    for field, value in act.items():
        assert field in text
        assert repr(value)[:40] in text
    assert "测试角色" in text
    assert "line 7" in text
    assert text.count("unsupported act key") == 2


def test_valid_fields_survive_alongside_dropped_ones(log):
    act = {"face": "微笑", "motion": "laugh", "blush": True, "fx": "heart"}
    assert _sanitize(act, line_index=3) == {"face": "微笑", "blush": True, "fx": "heart"}
    assert "motion not allowed" in log.text


def test_wrong_types_are_dropped(log):
    assert _sanitize({"face": 1, "blush": 1}) == {}
    assert "face must be a string" in log.text
    assert "blush must be a boolean" in log.text


@pytest.mark.parametrize("menu", [{**MENU, "blush": False}, None])
def test_blush_true_requires_menu_capability(log, menu):
    assert _sanitize({"blush": True}, menu) == {}
    assert "blush not available" in log.text


def test_no_menu_drops_face_and_pose_but_keeps_other_fields(log):
    act = {"face": "微笑", "pose": "a", "motion": "nod", "blush": False, "fx": "heart"}
    assert _sanitize(act, None, line_index=2) == {"motion": "nod", "blush": False, "fx": "heart"}
    assert log.text.count("no acting menu") == 2
    assert "face" in log.text
    assert "pose" in log.text


def test_non_dict_becomes_empty_and_is_logged(log):
    assert _sanitize(["face"], line_index=4) == {}
    assert "act is not a dict" in log.text
    assert "line 4" in log.text


@pytest.mark.parametrize("field,value", [
    *(("motion", v) for v in ["nod", "bounce", "startle", "sigh", "fidget", "head-shake", "lean-in", "step-back"]),
    *(("fx", v) for v in ["sweat", "anger", "heart", "sparkle", "question", "exclamation"]),
])
def test_every_motion_and_fx_is_accepted(field, value):
    assert _sanitize({field: value}) == {field: value}


def test_moves_are_advertised_scanned_and_sanitized():
    from galgame2voice.services.chat_pipelines.line_scanner import validate_line
    from galgame2voice.services.chat_pipelines.reply_contract import render_lines_contract

    menu = build_acting_menu(portrait_payload())
    assert menu["moves"] == list(MOVES)
    assert "只在人物真的移动时使用" in render_lines_contract(menu)
    for move in MOVES:
        line, _ = validate_line({"zh": "你好", "emotion": "happy", "act": {"move": move}})
        assert sanitize_act(line.act, menu, line_index=0, character="test")["move"] == move
    line, issues = validate_line({"zh": "你好", "emotion": "happy", "act": {"move": "fly"}})
    assert "move" not in line.act and issues
    assert sanitize_act({"move": []}, menu, line_index=0, character="test") == {}
