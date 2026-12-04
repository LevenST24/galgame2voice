"""The minute setting only governs temporary voice clips; the voice cache and
regenerated lines are kept CACHE_RETENTION_DAYS so the LOG can replay them.
The settings label, the 运行状态 card and the README must not promise otherwise."""

import re
from pathlib import Path

from galgame2voice.routers.config import _SETTING_LABELS
from galgame2voice.services.audio_cleaner import CACHE_RETENTION_DAYS

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
SETTINGS_JS = (ROOT / "frontend" / "src" / "controllers" / "global_settings.js").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


def test_minute_setting_is_labelled_as_temporary_voice():
    field = re.search(r'<div class="field">((?:(?!</div>).)*id="gAudioRetention".*?)</div>', INDEX, re.S)
    assert field, "retention field not found"
    assert "临时语音保留时间（分钟）" in field.group(1)
    assert f"保留 {CACHE_RETENTION_DAYS} 天" in field.group(1)
    assert _SETTING_LABELS["audio_retention_minutes"] == "临时语音保留时间（分钟）"
    for text in (INDEX, SETTINGS_JS, README):
        assert "音频缓存保留时间" not in text


def test_cache_card_does_not_show_minute_retention():
    card = re.search(r'id="gDashRetentionVal">([^<]*)<', INDEX)
    assert card and "分钟" not in card.group(1)
    assert f"{CACHE_RETENTION_DAYS} 天" in card.group(1)
    assert "gDashRetentionVal.textContent" not in SETTINGS_JS
