"""The production settings dialog must follow startup without manual refresh."""

import pytest

from test_home_layout_browser import production_page, render_page, sized_frame


SCRIPT = """
import {initGlobalSettings,openGlobalSettings} from '/frontend/src/controllers/global_settings.js';
import {openModal,closeModal} from '/frontend/src/settings_ui.js';
let reads=0;
globalThis.fetch=async (url,options={})=>{
  if(options.method && options.method!=='GET') throw new Error('Unexpected write');
  return new Response(JSON.stringify(url.endsWith('/engine-status') ? {
    state:++reads===1?'starting':'ready',ready:reads>1,
    message:reads===1?'引擎正在加载模型，请稍候；文字聊天可继续使用。':'语音引擎已就绪。'
  } : url.endsWith('/system/status') ? {
    gpt_sovits:{status:reads>1?'reachable':'unreachable',base_url:'http://127.0.0.1:19872'}
  } : {}));
};
const ids=['globalModal','gDashSovitsBadge','gDashSovitsStatus','gDashSovitsUrl'];
const dom=Object.fromEntries(ids.map(id=>[id,document.getElementById(id)]));
initGlobalSettings(dom,{openModal,closeModal});
openGlobalSettings();
await new Promise(resolve=>setTimeout(resolve,100));
const initial={badge:dom.gDashSovitsBadge.textContent,message:dom.gDashSovitsStatus.textContent};
await new Promise(resolve=>setTimeout(resolve,5500));
const online={badge:dom.gDashSovitsBadge.textContent,message:dom.gDashSovitsStatus.textContent,reads};
closeModal(dom.globalModal);
await new Promise(resolve=>setTimeout(resolve,5500));
const closedReads=reads;
openGlobalSettings();
await new Promise(resolve=>setTimeout(resolve,100));
const card=dom.gDashSovitsBadge.closest('.status-card-box');
const rect=card.getBoundingClientRect();
const output=document.createElement('pre');output.id='engine-result';output.hidden=true;
output.textContent=JSON.stringify({initial,online,closedReads,reopenedReads:reads,
  overflow:card.scrollWidth-card.clientWidth,left:rect.left,right:rect.right,viewport:innerWidth});
parent.document.body.append(output);
"""


def render_engine_case(tmp_path, width, height, script, virtual_ms=14000, browser_args=(), ready=None):
    """Runs `script` in the app's own page. With `ready`, waits for the script itself instead of virtual time."""
    hold = '<img src="/hold-image" hidden>' if ready else ""
    clock = () if ready else (f"--virtual-time-budget={virtual_ms}",)
    data = render_page(tmp_path, f"--window-size={max(width + 100, 600)},{height + 100}", *clock, *browser_args,
                       ready=ready, page=sized_frame(width, height, hold), case_page=production_page(),
                       script=script.encode())
    assert data["viewport"] == width
    assert data["overflow"] <= 1 and data["left"] >= 0 and data["right"] <= width, data
    return data


@pytest.mark.requires_piped_subprocess
def test_settings_follow_startup_and_stop_refreshing_when_closed(tmp_path):
    data = render_engine_case(tmp_path, 1280, 900, SCRIPT)
    assert data["initial"]["badge"] == "启动中"
    assert data["online"]["badge"] == "在线"
    assert data["online"]["message"] == "语音引擎已就绪。"
    assert data["online"]["reads"] == 2
    assert data["closedReads"] == 2
    assert data["reopenedReads"] == 3
