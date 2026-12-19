"""Measure time-to-first-audio on a real GPT-SoVITS engine (T07).

Two subcommands, every path and port on the command line:

* ``engine``: drives the engine's HTTP API directly and compares three lead-line
  strategies, interleaved per sentence (A whole line, B two clauses via
  ``split_lead_voice_clauses``, C ``streaming_mode``). Payloads come from the app's
  own option/payload code (``StreamingParser.get_dynamic_tts_options``,
  ``TtsService._sanitize_dynamic_voice_options``, ``build_tts_payload``).
* ``e2e``: starts the stand-in LLM (fixed replies), the app and headless Chrome
  against an already running engine and records when the browser really starts
  playing the first line (AudioContext clock), next to the app's own timeline.
"""

from __future__ import annotations

import argparse
from array import array
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Sequence
import urllib.request
import wave

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.capture_visual_scenes import _eval_js, _http_json, _wait_ready, allocate_ephemeral_ports, validate_port  # noqa: E402
from scripts.smoke_windows_ui import find_browser, make_cdp_client, stop_browser_process, wait_for_initial_navigation  # noqa: E402

# 12 lead lines: 4 short (8-15 chars), 4 medium (20-35), 4 long (40-70); (ja, zh, emotion).
LEAD_LINES: tuple[tuple[str, str, str], ...] = (
    ("いらっしゃいませ、先輩。", "欢迎光临，前辈。", "cool"),
    ("別に、待ってないから。", "我才没有在等你。", "tsundere"),
    ("その砂糖、全部入れて。", "那些糖，全部放进去。", "gentle"),
    ("今日は静かな夜だね。", "今天是个安静的夜晚呢。", "gentle"),
    ("今日のケーキ、少しだけ甘さを控えめにしてみたんだけど、どうかな。", "今天的蛋糕我试着稍微减了点甜度，怎么样？", "gentle"),
    ("閉店後の片付け、手伝ってくれるなら少しは感謝してあげる。", "关店后的收拾，你肯帮忙的话，我也可以稍微感谢你一下。", "tsundere"),
    ("先輩、そんなにじっと見られると仕事に集中できないんだけど。", "前辈，被你那样盯着看，我没法专心工作。", "shy"),
    ("雨が止むまで、もう少しここで話していかない？", "雨停之前，要不要在这里再聊一会儿？", "happy"),
    ("昨日のことなら忘れてって言ったでしょ、あれは少し酔ってただけで、本心とかそういうのじゃないから。",
     "昨天的事不是说了让你忘掉吗，那只是我有点醉了，才不是什么真心话。", "shy"),
    ("お店のために大学を辞めてもいいって本気で思ってたけど、今はみんなと一緒に続けたいって思ってる。",
     "我曾真心觉得为了店可以从大学退学，但现在我想和大家一起继续下去。", "gentle"),
    ("苦いのは本当に無理なの、だからミルクと砂糖をたっぷり入れて、甘くしないと飲めないんだってば。",
     "苦的我是真的不行，所以要加很多牛奶和糖，不弄甜我根本喝不下去。", "angry"),
    ("子どもの頃はずっと病院の窓から外を見てたから、こうして誰かと夜道を歩けるのが少しだけ嬉しいの。",
     "小时候我一直从医院窗户往外看，所以像这样能和谁一起走夜路，我有点开心。", "sad"),
)
LENGTH_CLASS = ("short",) * 4 + ("medium",) * 4 + ("long",) * 4
FOLLOW_LINES: tuple[tuple[str, str, str], ...] = (
    ("ふふ、冗談だよ。", "呵呵，开玩笑的啦。", "happy"),
    ("コーヒー、もう一杯いれようか。", "再给你倒一杯咖啡吧。", "gentle"),
    ("早く仕事に戻って。", "快回去工作。", "cool"),
)
SILENCE_DBFS = -45.0
JUMP_LIMIT = 0.1


def pct(values: Sequence[float], q: float) -> float | None:
    data = sorted(v for v in values if v is not None)
    if not data:
        return None
    k = (len(data) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(data) - 1)
    return data[lo] + (data[hi] - data[lo]) * (k - lo)


def summarize(values: Sequence[float | None]) -> dict[str, Any]:
    data = [v for v in values if v is not None]
    if not data:
        return {"n": 0}
    return {"n": len(data), "p50": round(pct(data, 0.5), 1), "p90": round(pct(data, 0.9), 1),
            "min": round(min(data), 1), "max": round(max(data), 1)}


# ---------------------------------------------------------------- audio helpers
def pcm_from_wav(data: bytes) -> tuple[array, int]:
    with wave.open(io.BytesIO(data)) as wav:
        rate, frames = wav.getframerate(), wav.readframes(wav.getnframes())
    pcm = array("h")
    pcm.frombytes(frames[: len(frames) // 2 * 2])
    if sys.byteorder != "little":
        pcm.byteswap()
    return pcm, rate


def write_wav(path: Path, pcm: array, rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())


def rms(pcm: array) -> float:
    if not pcm:
        return 0.0
    return (sum(s * s for s in pcm) / len(pcm)) ** 0.5 / 32768.0


def silent_run(pcm: array, rate: int, *, from_end: bool) -> float:
    """Milliseconds of audio below SILENCE_DBFS at one edge (5 ms windows)."""
    win, limit = max(1, rate // 200), 32768.0 * 10 ** (SILENCE_DBFS / 20)
    count, n = 0, len(pcm)
    while count < n:
        seg = pcm[n - count - win: n - count] if from_end else pcm[count: count + win]
        if not seg or max(abs(s) for s in seg) > limit:
            break
        count += len(seg)
    return count * 1000.0 / rate


def seams(pieces: Sequence[array], rate: int) -> list[dict[str, float]]:
    out = []
    for left, right in zip(pieces, pieces[1:], strict=False):
        if not left or not right:
            continue
        gap = silent_run(left, rate, from_end=True) + silent_run(right, rate, from_end=False)
        jump = abs(left[-1] - right[0]) / 32768.0
        out.append({"gap_ms": round(gap, 1), "jump": round(jump, 4)})
    return out


# ---------------------------------------------------------------- payloads
def load_voice_refs(character_dir: Path) -> dict[str, dict[str, str]]:
    manifest = json.loads((character_dir / "manifest.json").read_text(encoding="utf-8"))
    return {emo: {"ref_audio_path": str((character_dir / spec["audio"]).resolve()), "prompt_text": spec["text"],
                  "prompt_lang": spec.get("lang", "ja")}
            for emo, spec in manifest["emotions"].items()}


def build_payload(text: str, emotion: str, refs: dict[str, dict[str, str]], *, streaming: bool = False,
                  split_method: str | None = None) -> dict[str, Any]:
    """Same option chain as a chat line: parser prosody -> chunk options -> TtsService sanitize -> build_tts_payload."""
    from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
    from galgame2voice.services.gpt_sovits_payload import build_tts_payload
    from galgame2voice.services.streaming_parser import StreamingBilingualParser
    from galgame2voice.services.tts_service import TtsService

    opts = StreamingBilingualParser().get_dynamic_tts_options(base_options={}, adaptive_enabled=True, sentence_text=text,
                                                     emotion_override=emotion)
    opts["emotion"] = emotion
    normalized = TtsStreamPipeline.normalize_vocal_sentence(text) or text
    opts = TtsStreamPipeline(None, "t07").prepare_chunk_options(opts, None, 0, text, normalized_text=normalized,
                                                                is_lead_line=True)
    opts.update(refs[emotion], text_lang="ja", _profile_prompt_resolved=True, ai_adaptive_voice=True)
    opts = TtsService._sanitize_dynamic_voice_options(None, opts, text=text)  # type: ignore[arg-type]
    opts["streaming_mode"] = streaming
    payload = build_tts_payload(opts["_normalized_text"], opts)
    if split_method:
        payload["text_split_method"] = split_method
    return payload


# ---------------------------------------------------------------- engine strategies
def post_whole(client: Any, url: str, payload: dict[str, Any], t0: float) -> tuple[float, bytes]:
    resp = client.post(url, json=payload)
    resp.raise_for_status()
    return (time.perf_counter() - t0) * 1000.0, resp.content


def post_stream(client: Any, url: str, payload: dict[str, Any], t0: float) -> tuple[list[dict[str, float]], array, int, list[array]]:
    arrivals, buf, rate, pieces = [], bytearray(), 32000, []
    with client.stream("POST", url, json=payload) as resp:
        resp.raise_for_status()
        header_done = False
        for chunk in resp.iter_raw():
            now = (time.perf_counter() - t0) * 1000.0
            if not header_done:
                buf.extend(chunk)
                if len(buf) < 44:
                    continue
                rate = int.from_bytes(buf[24:28], "little")
                chunk, header_done = bytes(buf[44:]), True
                buf = bytearray()
                if not chunk:
                    continue
            piece = array("h")
            data = bytes(buf) + chunk  # carry an odd trailing byte over to the next read
            usable = len(data) // 2 * 2
            buf = bytearray(data[usable:])
            if not usable:
                continue
            piece.frombytes(data[:usable])
            pieces.append(piece)
            arrivals.append({"t_ms": round(now, 1), "dur_ms": round(len(piece) * 1000.0 / rate, 1)})
    pcm = array("h")
    for piece in pieces:
        pcm.extend(piece)
    return arrivals, pcm, rate, pieces


def merge_fragments(arrivals: list[dict[str, float]], pieces: list[array], gap_ms: float = 30.0) -> tuple[list[dict[str, float]], list[array]]:
    """Group TCP reads that arrive together into engine fragments (for seam analysis)."""
    groups: list[dict[str, float]] = []
    merged: list[array] = []
    for item, piece in zip(arrivals, pieces, strict=True):
        if groups and item["t_ms"] - groups[-1]["t_last"] <= gap_ms:
            groups[-1]["dur_ms"] += item["dur_ms"]
            groups[-1]["t_last"] = item["t_ms"]
            merged[-1].extend(piece)
        else:
            groups.append({"t_ms": item["t_ms"], "t_last": item["t_ms"], "dur_ms": item["dur_ms"]})
            merged.append(array("h", piece))
    return [{"t_ms": g["t_ms"], "dur_ms": round(g["dur_ms"], 1)} for g in groups], merged


def earliest_no_stall(chunks: list[dict[str, float]]) -> float:
    start, played = 0.0, 0.0
    for chunk in chunks:
        start = max(start, chunk["t_ms"] - played)
        played += chunk["dur_ms"]
    return start


def run_engine(args: argparse.Namespace) -> int:
    import httpx

    from galgame2voice.utils.text_splitter import split_lead_voice_clauses

    refs = load_voice_refs(args.character_dir)
    url = f"http://127.0.0.1:{args.engine_port}/tts"
    audio_dir = args.out_dir / "audio"
    rows: list[dict[str, Any]] = []
    keep = {0, 5, 9}  # representative sentences (short / medium / long) saved as wav in round 0
    with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0), trust_env=False) as client:
        for idx in (0, 4, 8):  # warm every reference audio path used below
            post_whole(client, url, build_payload(LEAD_LINES[idx][0], LEAD_LINES[idx][2], refs), time.perf_counter())
        for emo in {e for _, _, e in LEAD_LINES}:
            post_whole(client, url, build_payload("よろしくね。", emo, refs), time.perf_counter())
        for rnd in range(args.rounds):
            for idx, (ja, _zh, emo) in enumerate(LEAD_LINES):
                clauses = split_lead_voice_clauses(ja)
                order = ["A", "B", "C1", "C2"] if (rnd + idx) % 2 == 0 else ["C2", "C1", "B", "A"]
                order = [s for s in order if s in args.only.split(",")]
                row: dict[str, Any] = {"round": rnd, "sentence": idx, "class": LENGTH_CLASS[idx], "chars": len(ja),
                                       "order": order, "clauses": clauses}
                for strat in order:
                    if strat == "A":
                        payload = build_payload(ja, emo, refs)
                        t0 = time.perf_counter()
                        t_done, data = post_whole(client, url, payload, t0)
                        pcm, rate = pcm_from_wav(data)
                        row["A"] = {"ready_ms": round(t_done, 1), "dur_ms": round(len(pcm) * 1000 / rate, 1),
                                    "rms": round(rms(pcm), 5), "payload": {k: v for k, v in payload.items() if k != "ref_audio_path"}}
                        if rnd == 0 and idx in keep:
                            write_wav(audio_dir / f"A_s{idx:02d}_whole.wav", pcm, rate)
                    elif strat == "B":
                        if len(clauses) != 2:
                            row["B"] = None
                            continue
                        t0 = time.perf_counter()
                        t_head, head = post_whole(client, url, build_payload(clauses[0], emo, refs), t0)
                        t_tail, tail = post_whole(client, url, build_payload(clauses[1], emo, refs), t0)
                        hp, rate = pcm_from_wav(head)
                        tp, _ = pcm_from_wav(tail)
                        d_head = len(hp) * 1000 / rate
                        chunks = [{"t_ms": t_head, "dur_ms": d_head}, {"t_ms": t_tail, "dur_ms": len(tp) * 1000 / rate}]
                        joined = array("h", hp)
                        joined.extend(tp)
                        row["B"] = {"head_ready_ms": round(t_head, 1), "tail_ready_ms": round(t_tail, 1),
                                    "head_dur_ms": round(d_head, 1), "dur_ms": round(len(joined) * 1000 / rate, 1),
                                    "earliest_no_stall_ms": round(earliest_no_stall(chunks), 1),
                                    "rule_start_ms": round(t_head, 1), "rule_stall": t_head + d_head < t_tail,
                                    "rms": round(rms(joined), 5), "seams": seams([hp, tp], rate)}
                        if rnd == 0 and idx in keep | {8, 10, 11}:
                            write_wav(audio_dir / f"B_s{idx:02d}_head_tail.wav", joined, rate)
                    else:
                        payload = build_payload(ja, emo, refs, streaming=True, split_method=None if strat == "C1" else "cut5")
                        t0 = time.perf_counter()
                        arrivals, pcm, rate, pieces = post_stream(client, url, payload, t0)
                        frags, merged = merge_fragments(arrivals, pieces)
                        first = frags[0]["t_ms"] if frags else None
                        stall = any(f["t_ms"] > first + sum(g["dur_ms"] for g in frags[:i]) for i, f in enumerate(frags)) if frags else True
                        row[strat] = {"split_method": payload["text_split_method"], "first_chunk_ms": first,
                                      "done_ms": frags[-1]["t_ms"] if frags else None, "fragments": frags,
                                      "earliest_no_stall_ms": round(earliest_no_stall(frags), 1) if frags else None,
                                      "rule_start_ms": first, "rule_stall": stall, "dur_ms": round(len(pcm) * 1000 / rate, 1),
                                      "rms": round(rms(pcm), 5), "seams": seams(merged, rate)}
                        if rnd == 0 and idx in keep:
                            write_wav(audio_dir / f"{strat}_s{idx:02d}_stream.wav", pcm, rate)
                if "A" not in row:
                    row["A"] = None
                rows.append(row)
                print(json.dumps({k: row[k] for k in ("round", "sentence")} | {s: (row.get(s) or {}).get("ready_ms", (row.get(s) or {}).get("rule_start_ms")) for s in ("A", "B", "C1", "C2")}), flush=True)
                out = args.out_dir / args.output_name
                out.write_text(json.dumps({"rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


# ---------------------------------------------------------------- e2e
PAGE_HOOK_JS = r"""(() => {
  const T = window.__t07 = { starts: [], sse: [], streams: 0 };
  const origStart = AudioBufferSourceNode.prototype.start;
  AudioBufferSourceNode.prototype.start = function (when = 0, ...rest) {
    const ctx = this.context, now = performance.now();
    T.starts.push({ called: now, at: now + Math.max(0, (when - ctx.currentTime) * 1000), state: ctx.state,
                    dur: this.buffer ? this.buffer.duration : null });
    return origStart.call(this, when, ...rest);
  };
  const origFetch = window.fetch;
  window.fetch = async (input, init) => {
    const url = String((input && input.url) || input);
    const res = await origFetch(input, init);
    if (!url.includes('/api/chat/stream') || !res.body) return res;
    const [a, b] = res.body.tee();
    (async () => {
      const reader = b.getReader(), dec = new TextDecoder(); let buf = '';
      for (;;) {
        const { value, done } = await reader.read(); if (done) break;
        buf += dec.decode(value, { stream: true });
        let i; while ((i = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, i); buf = buf.slice(i + 2);
          const ev = (block.match(/^event: ?(.*)$/m) || [])[1] || 'message';
          const data = (block.match(/^data: ?(.*)$/m) || [])[1] || '';
          let line = null, status = null; try { const d = JSON.parse(data); line = d.line ?? null; status = d.status ?? null; } catch {}
          T.sse.push({ t: performance.now(), ev, line, status });
        }
      }
    })();
    return new Response(a, { status: res.status, statusText: res.statusText, headers: res.headers });
  };
})();"""

SEND_JS = r"""(async (text) => {
  const T = window.__t07; T.starts.length = 0; T.sse.length = 0; performance.clearResourceTimings();
  if (document.querySelector('.adv-player-input-wrap.is-hidden')) document.querySelector('[data-action="input"]').click();
  for (let i = 0; i < 200 && !document.querySelector('.adv-player-textarea'); i++) await new Promise(r => setTimeout(r, 30));
  const ta = document.querySelector('.adv-player-textarea'); ta.value = text; ta.dispatchEvent(new Event('input', { bubbles: true }));
  T.sendAt = performance.now(); document.querySelector('.adv-player-send-btn').click(); return T.sendAt;
})(%s)"""

COLLECT_JS = r"""(() => {
  const T = window.__t07, done = T.sse.find(e => e.ev === 'done');
  const firstStart = T.starts[0] || null;
  const res = performance.getEntriesByType('resource').filter(e => /\.(wav|mp3|ogg)|\/audio\//.test(e.name))
    .map(e => ({ start: e.startTime, end: e.responseEnd }));
  const la = T.sse.find(e => e.ev === 'line_audio' && e.status === 'ready');
  const firstLine = T.sse.find(e => e.ev === 'line');
  const summary = (document.querySelector('#g-dash-perf-summary') || {}).textContent || '';
  const ctxState = T.starts.length ? T.starts[0].state : null;
  const inputReady = !!document.querySelector('.adv-player-send-btn') && !document.querySelector('.adv-player-input-wrap.is-hidden');
  return { sendAt: T.sendAt, done: done ? done.t - T.sendAt : null, firstLine: firstLine ? firstLine.t - T.sendAt : null,
           lineAudio: la ? la.t - T.sendAt : null, play: firstStart ? firstStart.at - T.sendAt : null, ctxState,
           audioFetch: res.length ? { start: res[0].start - T.sendAt, end: res[0].end - T.sendAt } : null,
           starts: T.starts.length, summary: summary.split('\n')[0] || '', inputReady };
})()"""


WAIT_IDLE_JS = r"""(async () => { const s = ms => new Promise(r => setTimeout(r, ms)), T = window.__t07;
  for (let i = 0; i < 1200; i++) {
    const end = Math.max(0, ...T.starts.map(x => x.at + (x.dur || 0) * 1000));
    if (T.sse.some(e => e.ev === 'done') && performance.now() > end + 300) break;
    await s(100);
  }
  await s(800); })()"""


def parse_summary(text: str) -> dict[str, Any]:
    import re

    keys = {"首字": "llm_first_token_ms", "首句切出": "first_sentence_parsed_ms", "首音就绪": "first_tts_ready_ms",
            "首音播放": "first_audio_play_ms", "语音排队": "first_tts_queue_wait_ms", "语音生成": "first_tts_synth_ms",
            "下载解码": "first_audio_fetch_decode_ms"}
    out: dict[str, Any] = {"first_tts_cached": True if "(缓存)" in text else False if "(合成)" in text else None}
    for label, key in keys.items():
        m = re.search(label + r": (\d+)ms", text)
        out[key] = int(m.group(1)) if m else None
    m = re.match(r"#(\d+)", text)
    out["turn_seq"] = int(m.group(1)) if m else None
    return out


def make_reply(idx: int) -> str:
    lines = [LEAD_LINES[idx]] + [FOLLOW_LINES[(idx + k) % len(FOLLOW_LINES)] for k in range(1 + idx % 2)]
    return json.dumps({"lines": [{"zh": zh, "ja": ja, "emotion": emo} for ja, zh, emo in lines]}, ensure_ascii=False)


class FixedReplies:
    """Stand-in reply source: the harness queues the exact reply text for the next turn."""

    queue: list[str] = []

    def __init__(self, options: Any) -> None:
        self.turn = 0

    def next(self) -> str:
        self.turn += 1
        return FixedReplies.queue.pop(0)


def start_standin_llm(port: int) -> Any:
    import uvicorn

    from scripts import dev_standins

    dev_standins.Replies = FixedReplies  # type: ignore[misc,assignment]
    app = dev_standins.create_llm_app(dev_standins.Options(llm_port=port, first_token_ms=800, tokens_per_sec=35, seed=7))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    return server


def run_e2e(args: argparse.Namespace) -> int:
    work = args.out_dir.resolve()
    app_port, llm_port, cdp_port = args.app_port, args.llm_port, args.cdp_port
    browser = args.browser or find_browser()
    if browser is None:
        raise SystemExit("未找到 Chrome / Edge，请用 --browser 指定")
    app_root = work / "app"
    env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT), "GALGAME2VOICE_PROJECT_ROOT": str(PROJECT_ROOT),
           "DATA_DIR_NAME": str(app_root / "data"), "AUDIO_DIR_NAME": str(app_root / "audio"),
           "LOGS_DIR_NAME": str(app_root / "logs"), "GALGAME2VOICE_DB_PATH": str(app_root / "data" / "galgame2voice.db"),
           "GALGAME2VOICE_HOST": "127.0.0.1", "GALGAME2VOICE_PORT": str(app_port), "GALGAME2VOICE_AUTH_DISABLED": "1",
           "GALGAME2VOICE_RATE_LIMIT_DISABLED": "1", "GALGAME2VOICE_GPT_SOVITS_BASE_URL": f"http://127.0.0.1:{args.engine_port}",
           "NO_PROXY": "127.0.0.1,localhost"}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    procs: list[subprocess.Popen[Any]] = []
    client = None
    results: list[dict[str, Any]] = []
    out_file = work / f"e2e_{args.tag}.json"
    start_standin_llm(llm_port)
    try:
        app_root.mkdir(parents=True, exist_ok=True)
        log = open(app_root / "app_stdout.log", "ab")  # noqa: SIM115 - closed with the process
        procs.append(subprocess.Popen([sys.executable, "-m", "galgame2voice.main"], cwd=str(PROJECT_ROOT), env=env,
                                      stdout=log, stderr=subprocess.STDOUT, creationflags=flags))
        _wait_ready(f"http://127.0.0.1:{app_port}/api/health", procs[-1], timeout=60.0)
        procs.append(subprocess.Popen([str(browser), "--headless=new", "--no-sandbox", "--disable-gpu", "--no-first-run",
                                       "--disable-sync", "--no-proxy-server", "--disable-background-networking",
                                       "--disable-extensions", "--autoplay-policy=no-user-gesture-required", "--mute-audio",
                                       "--window-size=1920,1080", f"--remote-debugging-port={cdp_port}", "--remote-allow-origins=*",
                                       f"--user-data-dir={work / 'chrome_profile'}", "about:blank"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags))
        _wait_ready(f"http://127.0.0.1:{cdp_port}/json/version", procs[-1], timeout=30.0)
        (work / "pids.json").write_text(json.dumps({"app": procs[0].pid, "chrome": procs[1].pid, "harness": os.getpid()}))
        base = f"http://127.0.0.1:{app_port}"
        _http_json("POST", f"{base}/api/config", {"allow_private_llm_endpoints": True})
        _http_json("POST", f"{base}/api/providers", {"id": "openai", "api_base_url": f"http://127.0.0.1:{llm_port}/v1",
                                                     "chat_model": "standin", "api_key": "standin", "is_active": True})
        _http_json("POST", f"{base}/api/providers/openai/activate", {})
        chars = _http_json("GET", f"{base}/api/characters")["characters"]
        pid = next((c["id"] for c in chars if args.character in (c.get("id"), c.get("name"))), None)
        if pid is None:
            raise SystemExit(f"角色 {args.character} 不在程序的角色列表里")
        _http_json("POST", f"{base}/api/characters/switch", {"character_id": pid, "force": True})
        _http_json("POST", f"{base}/api/chat/sessions", {"id": "s_t07", "title": "T07 测量", "voice_profile_id": pid,
                                                        "settings": {"voiceProfileId": pid}})
        with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=5) as res:
            ws_url = next(t["webSocketDebuggerUrl"] for t in json.load(res) if t.get("type") == "page")
        client = make_cdp_client(ws_url, timeout=120.0)
        client.send_command("Page.enable")
        client.send_command("Page.addScriptToEvaluateOnNewDocument", {"source": PAGE_HOOK_JS})
        client.send_command("Emulation.setDeviceMetricsOverride", {"width": 1920, "height": 1080, "deviceScaleFactor": 1, "mobile": False})
        wait_for_initial_navigation(client, f"{base}/", timeout=30.0)
        _eval_js(client, """(async () => { const s = ms => new Promise(r => setTimeout(r, ms));
          for (let i = 0; i < 400 && !document.querySelector('[data-session="s_t07"], .home-continue'); i++) await s(50);
          document.querySelector('[data-session="s_t07"], .home-continue').click();
          for (let i = 0; i < 400 && !document.querySelector('.adv-stage:not(.is-home)'); i++) await s(50); })()""")
        plan = [(scen, idx) for scen in args.scenarios.split(",") for idx in scenario_plan(scen, args)]
        for scen, idx in plan:
            if scen in ("miss", "weak") and args.clear_cache:
                _http_json("POST", f"{base}/api/cache/clear", {})
            if scen == "weak":
                client.send_command("Network.enable")
                client.send_command("Network.emulateNetworkConditions", {"offline": False, "latency": 150,
                                    "downloadThroughput": 187500, "uploadThroughput": 187500})
            FixedReplies.queue.append(make_reply(idx))
            _eval_js(client, SEND_JS % json.dumps("（T07 测量）继续说吧。"))
            deadline, rec = time.monotonic() + 180, {}
            while time.monotonic() < deadline:
                time.sleep(0.25)
                rec = _eval_js(client, COLLECT_JS)
                if rec.get("done") is not None and rec.get("play") is not None and rec.get("summary"):
                    break
            time.sleep(0.5)
            rec = _eval_js(client, COLLECT_JS)
            row = {"scenario": scen, "sentence": idx, "class": LENGTH_CLASS[idx], **rec, **parse_summary(rec.get("summary", ""))}
            results.append(row)
            print(json.dumps({k: row.get(k) for k in ("scenario", "sentence", "play", "first_audio_play_ms", "first_tts_cached",
                                                      "first_tts_synth_ms", "ctxState")}, ensure_ascii=False), flush=True)
            out_file.write_text(json.dumps({"rows": results}, ensure_ascii=False, indent=1), encoding="utf-8")
            if scen == "weak":
                client.send_command("Network.emulateNetworkConditions", {"offline": False, "latency": 0,
                                    "downloadThroughput": -1, "uploadThroughput": -1})
            # Wait until the whole reply has finished speaking before the next turn.
            _eval_js(client, WAIT_IDLE_JS)
    finally:
        if client is not None:
            client.close()
        for proc in reversed(procs):
            stop_browser_process(proc)
    return 0


def scenario_plan(name: str, args: argparse.Namespace) -> list[int]:
    if args.sentences:
        return [int(x) for x in args.sentences.split(",")]
    if name == "miss":
        return [i for _ in range(args.passes) for i in range(len(LEAD_LINES))]
    if name in ("warm", "hit"):
        return list(range(6))
    if name == "weak":
        return list(range(0, len(LEAD_LINES), 2))
    raise ValueError(f"unknown scenario {name}")


def analyze_engine(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Paired (same sentence, same round) comparison and the fixed T07 verdict rule."""
    a_all = [r["A"]["ready_ms"] for r in rows]
    out: dict[str, Any] = {"A_ready": summarize(a_all), "by_class": {}}
    for cls in ("short", "medium", "long"):
        out["by_class"][cls] = {"A": summarize([r["A"]["ready_ms"] for r in rows if r["class"] == cls])}
    verdict_candidates = {}
    for cand in ("B", "C1", "C2"):
        starts, diffs, stalls, earliest, gaps, jumps, dur_ratio, rms_ratio = [], [], [], [], [], [], [], []
        for r in rows:
            info = r.get(cand)
            if not info:  # B on a line split_lead_voice_clauses keeps whole: same as A
                start, stall, early = r["A"]["ready_ms"], False, r["A"]["ready_ms"]
            else:
                start, stall, early = info["rule_start_ms"], info["rule_stall"], info["earliest_no_stall_ms"]
                gaps += [s["gap_ms"] for s in info["seams"]]
                jumps += [s["jump"] for s in info["seams"]]
                dur_ratio.append(info["dur_ms"] / r["A"]["dur_ms"])
                rms_ratio.append(info["rms"] / r["A"]["rms"] if r["A"]["rms"] else None)
            starts.append(start)
            earliest.append(early)
            stalls.append(stall)
            diffs.append(r["A"]["ready_ms"] - start)
            out["by_class"].setdefault(r["class"], {}).setdefault(cand, []).append(start)
        med_a, med_c = pct(a_all, 0.5), pct(starts, 0.5)
        speedup = med_a - med_c
        stall_p = sum(stalls) / len(stalls)
        ok = (speedup >= 0.25 * med_a and speedup >= 400 and stall_p <= 0.05
              and (max(gaps) if gaps else 0) <= 120 and (max(jumps) if jumps else 0) <= JUMP_LIMIT)
        verdict_candidates[cand] = ok
        out[cand] = {"rule_start": summarize(starts), "earliest_no_stall": summarize(earliest),
                     "paired_diff_A_minus_cand": summarize(diffs), "speedup_of_medians_ms": round(speedup, 1),
                     "speedup_pct": round(100 * speedup / med_a, 1), "stall_prob": round(stall_p, 3),
                     "participating": sum(1 for r in rows if r.get(cand)), "seam_gap_ms": summarize(gaps),
                     "seam_jump": summarize(jumps), "dur_ratio_vs_A": summarize(dur_ratio),
                     "rms_ratio_vs_A": summarize([x for x in rms_ratio if x is not None]), "qualifies": ok}
    for data in out["by_class"].values():
        for cand in ("B", "C1", "C2"):
            if isinstance(data.get(cand), list):
                data[cand] = summarize(data[cand])
    passing = [c for c, ok in verdict_candidates.items() if ok]
    best = max(passing, key=lambda c: out[c]["speedup_of_medians_ms"]) if passing else None
    out["verdict"] = "KEEP" if best is None else f"ADOPT {best[0]}"
    return out


def analyze_e2e(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for scen in sorted({r["scenario"] for r in rows}):
        sel = [r for r in rows if r["scenario"] == scen and r.get("play") is not None]
        seg = {
            "llm_first_token": [r["llm_first_token_ms"] for r in sel],
            "first_token_to_first_line": [_sub(r["first_sentence_parsed_ms"], r["llm_first_token_ms"]) for r in sel],
            "queue_wait": [r["first_tts_queue_wait_ms"] for r in sel],
            "synth": [r["first_tts_synth_ms"] for r in sel],
            "ready_to_browser_line_audio": [_sub(r["lineAudio"], r["first_tts_ready_ms"]) for r in sel],
            "fetch_decode": [r["first_audio_fetch_decode_ms"] for r in sel],
            "decode_to_play": [_sub(_sub(r["play"], r["lineAudio"]), r["first_audio_fetch_decode_ms"]) for r in sel],
        }
        out[scen] = {"first_audio_play_ms_hook": summarize([r["play"] for r in sel]),
                     "first_audio_play_ms_app": summarize([r["first_audio_play_ms"] for r in sel]),
                     "first_tts_ready_ms": summarize([r["first_tts_ready_ms"] for r in sel]),
                     "cached": [r["first_tts_cached"] for r in sel], "ctx_states": sorted({str(r["ctxState"]) for r in sel}),
                     "segments_p50": {k: summarize(v).get("p50") for k, v in seg.items()},
                     "by_class": {c: summarize([r["play"] for r in sel if r["class"] == c]) for c in ("short", "medium", "long")}}
    return out


def _sub(a: float | None, b: float | None) -> float | None:
    return None if a is None or b is None else a - b


def run_analyze(args: argparse.Namespace) -> int:
    report: dict[str, Any] = {}
    eng = args.out_dir / "engine_strategies.json"
    if eng.is_file():
        report["engine"] = analyze_engine(json.loads(eng.read_text(encoding="utf-8"))["rows"])
    rows = []
    for path in sorted(args.out_dir.glob("e2e_*.json")):
        rows += json.loads(path.read_text(encoding="utf-8"))["rows"]
    if rows:
        report["e2e"] = analyze_e2e(rows)
    (args.out_dir / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("engine", "e2e"):
        p = sub.add_parser(name)
        p.add_argument("--out-dir", type=Path, required=True)
        p.add_argument("--engine-port", type=int, required=True)
        p.add_argument("--character-dir", type=Path, required=True)
    eng = sub.choices["engine"]
    eng.add_argument("--rounds", type=int, default=3)
    eng.add_argument("--only", default="A,B,C1,C2", help="subset of strategies to run")
    eng.add_argument("--output-name", default="engine_strategies.json")
    e2e = sub.choices["e2e"]
    e2e.add_argument("--scenarios", default="miss", help="comma list of miss,warm,hit,weak,cold")
    e2e.add_argument("--sentences", help="comma list of lead-line indices (overrides the scenario plan)")
    e2e.add_argument("--passes", type=int, default=1)
    e2e.add_argument("--clear-cache", action="store_true")
    e2e.add_argument("--tag", default="run")
    e2e.add_argument("--character", required=True, help="id or name of the character to talk to, as the app lists it")
    e2e.add_argument("--browser", type=Path)
    for flag in ("--app-port", "--llm-port", "--cdp-port"):
        e2e.add_argument(flag, type=int)
    sub.add_parser("analyze").add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(list(argv) if argv is not None else None)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    if args.command == "analyze":
        return run_analyze(args)
    validate_port(args.engine_port)
    if args.command == "engine":
        return run_engine(args)
    explicit = [p for p in (args.app_port, args.llm_port, args.cdp_port) if p is not None]
    auto = iter(allocate_ephemeral_ports(3 - len(explicit), exclude=[*explicit, args.engine_port]))
    args.app_port, args.llm_port, args.cdp_port = (validate_port(p) if p is not None else next(auto)
                                                   for p in (args.app_port, args.llm_port, args.cdp_port))
    return run_e2e(args)


if __name__ == "__main__":
    raise SystemExit(main())

