import threading

from tests.test_line_audio_recovery_browser import (
    TWO_TAB_BARRIER_TIMEOUT_SECONDS,
    _new_two_tab_shared_state,
    _reset_two_tab_state,
)


def test_reset_two_tab_state_clears_all_fields_and_increments_generation():
    shared_state = _new_two_tab_shared_state()
    state_lock = threading.Lock()
    ready = threading.Event()
    ready.set()

    old_barrier = shared_state["barrier"]
    shared_state["line_audio"] = {"status": "ready"}
    shared_state["regen_posts"].append({"line_index": 0})
    shared_state["post_responses"].append(200)
    shared_state["history_gets"].append("/api/chat/history")
    shared_state["audio_gets"].append("/audio/repair_browser.wav")
    shared_state["tab1_result"]["tab"] = 1
    shared_state["tab2_result"]["tab"] = 2

    _reset_two_tab_state(shared_state, state_lock, ready)

    assert TWO_TAB_BARRIER_TIMEOUT_SECONDS == 25
    assert shared_state["generation"] == 1
    assert shared_state["barrier"] is not old_barrier
    assert not shared_state["barrier"].is_set()
    assert old_barrier.is_set()
    assert shared_state["line_audio"] is None
    assert shared_state["regen_posts"] == []
    assert shared_state["post_responses"] == []
    assert shared_state["history_gets"] == []
    assert shared_state["audio_gets"] == []
    assert shared_state["tab1_result"] == {}
    assert shared_state["tab2_result"] == {}
    assert not ready.is_set()


def test_reset_two_tab_state_unblocks_stale_barrier_and_prevents_contamination():
    shared_state = _new_two_tab_shared_state()
    state_lock = threading.Lock()
    ready = threading.Event()

    entered_wait = threading.Event()
    stale_saw_mismatch = threading.Event()

    def stale_worker():
        with state_lock:
            my_gen = shared_state["generation"]
            my_barrier = shared_state["barrier"]
            shared_state["regen_posts"].append({"tab": 1})
        entered_wait.set()
        assert my_barrier.wait(timeout=5)
        with state_lock:
            if shared_state["generation"] != my_gen:
                stale_saw_mismatch.set()
                return
            shared_state["line_audio"] = {"status": "stale"}
            shared_state["post_responses"].append(200)

    thread = threading.Thread(target=stale_worker, daemon=True)
    thread.start()
    assert entered_wait.wait(timeout=5)

    _reset_two_tab_state(shared_state, state_lock, ready)
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert stale_saw_mismatch.is_set()

    with state_lock:
        assert shared_state["generation"] == 1
        assert shared_state["line_audio"] is None
        assert shared_state["regen_posts"] == []
        assert shared_state["post_responses"] == []
