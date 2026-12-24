"""The conversation log and the chat list stay reachable in a real browser, on a desktop and on a phone."""

import pytest

from test_engine_status_browser import render_engine_case
from test_settings_navigation_browser import SCRIPT as NAVIGATION_SCRIPT


HISTORY_SCRIPT = NAVIGATION_SCRIPT.split("const state={};")[0] + """
const state={left:0,right:innerWidth,viewport:innerWidth,overflow:0};
const until=async pred=>{for(let i=0;i<20&&!pred();i++){await wait();settle();}};
const ready=sel=>{
  const el=document.querySelector(sel);if(!el||el.disabled||el.closest('[inert]'))return false;
  const r=el.getBoundingClientRect();if(r.width<=0||r.height<=0)return false;
  const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
  return Boolean(el.contains(hit));
};
try {
  await until(()=>ready('.home-continue'));
  click('.home-continue');
  await until(()=>ready('.adv-qm-btn-log'));
  click('.adv-qm-btn-log');
  await until(()=>document.querySelector('.adv-log-overlay') && ready('.adv-log-close-btn'));
  const panel=document.querySelector('.adv-log-overlay'),r=panel.getBoundingClientRect();
  state.title=panel.querySelector('.adv-log-title').textContent;
  state.entries=[...panel.querySelectorAll('.adv-log-entry')].map(e=>e.textContent);
  state.textWidths=[...panel.querySelectorAll('.adv-log-text-wrap')].map(e=>e.getBoundingClientRect().width);
  state.panelWidth=r.width;state.panelVisible=r.left>=0 && r.right<=innerWidth && r.top>=0 && r.bottom<=innerHeight;
  click('.adv-log-close-btn');
  await until(()=>!document.querySelector('.adv-log-overlay'));
  state.closed=!document.querySelector('.adv-log-overlay');
  const stage=document.querySelector('.adv-stage'),tall=document.createElement('div');
  tall.style.cssText='position:absolute;top:0;width:1px;height:300%';stage.append(tall);
  stage.scrollTop=200;state.stageScroll=stage.scrollTop;tall.remove();
  state.overflow=document.documentElement.scrollWidth-innerWidth;
} catch(error) {state.error=String(error.stack||error);}
const output=document.createElement('pre');output.id='engine-result';output.hidden=true;
output.textContent=JSON.stringify(state);parent.document.body.append(output);
"""


@pytest.mark.requires_piped_subprocess
# Without a flag Chrome follows the OS animation setting, so pin both modes.
@pytest.mark.parametrize("motion", ["--force-prefers-no-reduced-motion", "--force-prefers-reduced-motion"])
def test_history_is_readable_and_can_be_closed(tmp_path, motion):
    state = render_engine_case(tmp_path, 1280, 900, HISTORY_SCRIPT, 7000, (motion,))
    assert "error" not in state, state["error"]
    assert state["title"] == "对话记录"
    assert len(state["entries"]) == 2
    assert state["panelVisible"] and state["closed"] and state["overflow"] == 0
    assert state["stageScroll"] == 0, "a sprite taller than the stage must not let the stage scroll away"
    assert len(state["textWidths"]) == 2 and all(0 < w <= 840 for w in state["textWidths"])


@pytest.mark.requires_piped_subprocess
def test_touch_session_delete_button_is_visible(tmp_path):
    script = NAVIGATION_SCRIPT.split("const state={};")[0] + """
const state={left:0,right:innerWidth,viewport:innerWidth,overflow:0};
try {
  await wait();await wait();
  settle();click('.home-continue');click('[data-action="sessions"]');await wait();
  const d=document.querySelector('.si-del');
  state.delOpacity=d?parseFloat(getComputedStyle(d).opacity):0;
  state.overflow=document.documentElement.scrollWidth-innerWidth;
} catch(error) {state.error=String(error.stack||error);}
const output=document.createElement('pre');output.id='engine-result';output.hidden=true;
output.textContent=JSON.stringify(state);parent.document.body.append(output);
"""
    touch_args = ("--blink-settings=primaryPointerType=2,primaryHoverType=1",)
    state = render_engine_case(tmp_path, 375, 812, script, 7000, touch_args)
    assert "error" not in state, state["error"]
    assert state["delOpacity"] > 0, state
