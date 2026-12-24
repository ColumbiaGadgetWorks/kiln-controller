"""fork layer: public/assets/js/cgw-controls.js (Stop and Run confirmed by the
controller) and its hooks in the page. The script runs in quickjs against a
small stand-in for the page; skipped if quickjs is not installed."""

import json
import os
from types import SimpleNamespace

import pytest

quickjs = pytest.importorskip("quickjs")

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CONTROLS = os.path.join(ROOT, "public", "assets", "js", "cgw-controls.js")

# just enough page: elements by id, a clock and timers moved by hand, and a
# list of the requests made. answer(...) replies to the oldest open one.
PAGE = """
var elements = {}, timers = [], now = 100000, requests = [], open = [], toasts = [];
function element(tag) {
    return {
        tag: tag, style: {}, attrs: {}, textContent: "", disabled: false, clicks: [],
        classList: { add: function () {}, remove: function () {} },
        setAttribute: function (k, v) {
            this.attrs[k] = v;
            if (k === "id") { elements[v] = this; }
            if (k === "style" && v === "display:none") { this.style.display = "none"; }
        },
        appendChild: function (c) { c.parentNode = this; },
        insertBefore: function (c) { c.parentNode = this; },
        addEventListener: function (name, f) { this.clicks.push(f); }
    };
}
var run_button = element("button");
run_button.classList.toggle = function (name, on) { run_button.attrs[name] = on; };
var nav = element("nav"), tabs = element("ul");
nav.parentNode = element("body");
tabs.parentNode = nav;
["btn_tuner_start", "btn_tuner_stop", "tuner_status", "overview_grid"].forEach(function (id) {
    elements[id] = element("div");
});
elements.btn_tuner_stop.style.display = "none";
elements.tuner_status.style.display = "none";
var document = {
    body: element("body"),
    createElement: element,
    getElementById: function (id) { return elements[id] || null; },
    querySelectorAll: function () { return [run_button]; },
    querySelector: function (q) { return q === "nav.navbar" ? nav : tabs; }
};
var Date = { now: function () { return now; } };
function setTimeout(f, ms) { timers.push({ at: now + ms, f: f }); return timers.length; }
function setInterval() { return 0; }
function clearTimeout() {}
function clearInterval() {}
function later(ms) {
    now += ms;
    var due = timers.filter(function (t) { return t.at <= now; });
    timers = timers.filter(function (t) { return t.at > now; });
    due.forEach(function (t) { t.f(); });
}
var modal_open = false;
var bootstrap = { Modal: { getOrCreateInstance: function () {
    return { show: function () { modal_open = true; }, hide: function () { modal_open = false; } };
} } };
var state = "IDLE", temp_scale_display = "F", selected_profile = 0, polls = 0;
var profiles = [{ name: "glaze", data: [[0, 70], [3600, 2232]] }];
function formatDuration(s) { return s + "s"; }
var window = {
    tuner_poll_timer: null,
    tuner_poll: function () { polls++; },
    showGrowl: function (html, kind) { toasts.push(kind + ": " + html); }
};
function visible(id) { return elements[id].style.display !== "none"; }
function text(id) { return elements[id].textContent; }
function tick(s, reason) {
    window.cgwControls.status({ state: s, time_step: 2, end_reason: reason });
}
function answer(error, response) { open.shift()(error, response); }
"""

FAKE_SEND = """
window.cgwControls.send = function (body, timeout, done) { requests.push(body); open.push(done); };
"""


@pytest.fixture
def page():
    context = quickjs.Context()
    context.eval(PAGE)
    with open(CONTROLS, encoding="utf-8") as f:
        context.eval(f.read())
    context.eval(FAKE_SEND)

    return SimpleNamespace(
        do=lambda js: context.eval(js + "; 0"),
        get=lambda js: json.loads(context.eval("JSON.stringify(%s)" % js)),
    )


def test_stop_button_follows_the_controller(page):
    assert page.get('visible("cgw_stop")') is False
    for state, label in (
        ("RUNNING", "Stop firing"),
        ("PAUSED", "Stop firing"),
        ("TUNING", "Stop autotune"),
    ):
        page.do('tick("%s")' % state)
        assert page.get('visible("cgw_stop")') is True
        assert page.get('text("cgw_stop_label")') == label
    page.do('tick("IDLE")')
    assert page.get('visible("cgw_stop")') is False


def test_every_stop_control_uses_the_confirmed_stop(page):
    """upstream's row button calls abortTask, the tuner's calls stopTuner"""
    for control in ("abortTask", "stopTuner"):
        page.do('requests = []; tick("RUNNING"); window.%s()' % control)
        assert page.get("requests") == [{"cmd": "stop"}]
        page.do("answer(null, {success: true})")
    assert page.get('toasts[0].indexOf("confirmed the stop") > 0') is True


def test_one_stop_at_a_time(page):
    page.do('tick("RUNNING"); window.abortTask(); window.abortTask()')
    assert page.get("requests.length") == 1
    assert page.get('elements["cgw_stop"].disabled') is True


def test_unanswered_stop_is_retried_and_then_reported(page):
    page.do('tick("RUNNING"); window.abortTask(); answer("no answer")')
    assert page.get('visible("cgw_notice")') is True
    assert "not confirmed" in page.get('text("cgw_notice_text")')
    assert "breaker" in page.get('text("cgw_notice_text")')  # from the first try on
    for _ in range(4):
        page.do('later(2000); answer("HTTP 500")')
    assert page.get("requests.length") == 5
    assert page.get('text("cgw_notice_text")').startswith("STOP NOT CONFIRMED")
    # and Stop can be pressed again
    assert page.get('elements["cgw_stop"].disabled') is False
    page.do("window.abortTask()")
    assert page.get("requests.length") == 6


def test_an_answer_that_is_not_success_does_not_confirm(page):
    page.do('tick("RUNNING"); window.abortTask(); answer(null, {success: false})')
    assert page.get("toasts") == []
    assert page.get('visible("cgw_notice")') is True


def test_status_message_confirms_a_stop_whose_answer_was_lost(page):
    page.do('tick("RUNNING"); window.abortTask(); answer("no answer"); tick("IDLE", "stopped")')
    assert page.get('visible("cgw_notice")') is False
    page.do("later(2000)")  # the retry that was waiting must not go out
    assert page.get("requests.length") == 1


def test_run_asks_first_and_runs_the_saved_schedule(page):
    page.do('tick("IDLE"); window.runTask()')
    assert page.get("modal_open") is True
    assert page.get("requests") == []
    assert "2232" in page.get('text("cgw_run_info")')
    page.do("window.cgwControls.startRun(); window.cgwControls.startRun()")
    assert page.get("requests") == [{"cmd": "run", "profile": "glaze"}]


def test_second_click_on_stop_does_not_start_a_firing(page):
    """the row's Stop button turns into Run as soon as the firing ends"""
    page.do('tick("RUNNING"); window.abortTask(); answer(null, {success: true}); tick("IDLE")')
    page.do("window.runTask()")
    assert page.get("modal_open") is False
    page.do('later(6000); tick("IDLE"); window.runTask()')
    assert page.get("modal_open") is True


def test_run_is_gray_for_three_seconds_after_a_firing(page):
    page.do('tick("RUNNING")')
    assert page.get("run_button.disabled") is False
    page.do('tick("IDLE", "completed"); later(2900); window.cgwControls.runButtons()')
    assert page.get("run_button.disabled") is True
    assert page.get('run_button.attrs["btn-secondary"]') is True
    page.do("later(200)")  # comes back by itself
    assert page.get("run_button.disabled") is False
    assert page.get('run_button.attrs["btn-success"]') is True


def test_run_pause_counts_from_when_stop_turns_into_run(page):
    """the row changes with the status message, which can be long after the answer"""
    page.do('tick("RUNNING"); window.abortTask(); answer(null, {success: true}); later(10000)')
    assert page.get("run_button.disabled") is True
    page.do('tick("IDLE", "stopped"); later(2900); window.cgwControls.runButtons()')
    assert page.get("run_button.disabled") is True
    page.do("later(200)")
    assert page.get("run_button.disabled") is False


@pytest.mark.parametrize(
    "setup",
    ['tick("RUNNING")', 'tick("TUNING")', "", 'tick("IDLE"); state = "EDIT"'],
    ids=["firing", "tuning", "no status yet", "editing"],
)
def test_run_is_refused(page, setup):
    page.do(setup + "; window.runTask()")
    assert page.get("modal_open") is False
    assert page.get("toasts.length") == 1


def test_run_that_is_refused_or_unanswered_says_so(page):
    start = 'tick("IDLE"); window.runTask(); window.cgwControls.startRun(); '
    page.do(start + 'answer(null, {success: false, error: "oven is busy"})')
    assert "oven is busy" in page.get('text("cgw_notice_text")')
    page.do(start + 'answer("no answer")')
    assert "may have started anyway" in page.get('text("cgw_notice_text")')


def test_old_readings_are_marked(page):
    page.do('tick("RUNNING"); now += 14000; window.cgwControls.checkStale()')
    assert page.get('visible("cgw_stale")') is False
    page.do("now += 2000; window.cgwControls.checkStale()")
    assert page.get('visible("cgw_stale")') is True
    assert page.get('visible("cgw_stop")') is True  # Stop stays
    page.do('tick("RUNNING")')
    assert page.get('visible("cgw_stale")') is False


def test_slow_duty_cycles_are_not_old_readings(page):
    page.do('window.cgwControls.status({state: "RUNNING", time_step: 30})')
    page.do("now += 60000; window.cgwControls.checkStale()")
    assert page.get('visible("cgw_stale")') is False


def test_stop_is_offered_when_nothing_was_ever_heard(page):
    page.do("now += 20000; window.cgwControls.checkStale()")
    assert page.get('visible("cgw_stop")') is True


def test_how_a_firing_ended(page):
    page.do('tick("RUNNING"); tick("IDLE", "completed")')
    assert page.get("toasts") == ["success: Firing completed."]
    page.do('tick("RUNNING"); tick("IDLE", "kiln not heating")')
    assert page.get('text("cgw_notice_text")') == "The firing ended early: kiln not heating."
    page.do('tick("RUNNING")')  # gone with the next firing
    assert page.get('visible("cgw_notice")') is False


def test_backlog_message_does_not_end_a_firing(page):
    """it is the first message after a reconnect and carries no state"""
    page.do('tick("RUNNING"); window.cgwControls.status({type: "backlog"})')
    assert page.get("toasts") == []
    assert page.get('visible("cgw_stop")') is True


def test_tuner_stop_shows_in_a_page_that_did_not_start_it(page):
    page.do('tick("TUNING")')
    assert page.get('visible("btn_tuner_stop")') is True
    assert page.get('visible("btn_tuner_start")') is False
    assert page.get("polls") == 1
    page.do('tick("IDLE")')
    assert page.get('visible("btn_tuner_stop")') is False
    assert page.get('visible("btn_tuner_start")') is True
    assert page.get("polls") == 2  # once more for the result


def test_page_hooks_are_in_place():
    with open(os.path.join(ROOT, "public", "index.html"), encoding="utf-8") as f:
        html = f.read()
    # after kiln-controller.js, whose functions it replaces
    assert html.index("assets/js/kiln-controller.js") < html.index("assets/js/cgw-controls.js")
    with open(os.path.join(ROOT, "public/assets/js/kiln-controller.js"), encoding="utf-8") as f:
        js = f.read()
    assert "window.cgwControls.status(x)" in js
    for name in ("abortTask", "runTask", "stopTuner"):
        assert "function %s(" % name in js


def test_state_reports_how_the_last_firing_ended():
    from lib.oven import Oven

    oven = Oven()
    assert oven.get_state()["end_reason"] is None
    oven.end_reasons = {3: "kiln not heating"}
    oven.ended_run_sequence = 3
    assert oven.get_state()["end_reason"] == "kiln not heating"


NO_POWER = '{state: "%s", time_step: 2, power_check: {reason: "%s", message: "No current.", waiting: %s, checking: %s}}'


def test_kiln_not_switched_on(page):
    page.do("window.cgwControls.status(%s)" % (NO_POWER % ("RUNNING", "no_power", "true", "false")))
    assert page.get('visible("cgw_power")') is True
    assert "Switch the kiln on" in page.get('text("cgw_power_text")')
    assert page.get('text("cgw_power_ignore")') == "Fire anyway"
    page.do("elements.cgw_power_retry.clicks[0]()")
    assert page.get("requests") == [{"action": "retry"}]
    page.do("answer(null, {success: true})")
    assert page.get("elements.cgw_power_retry.disabled") is True
    page.do("window.cgwControls.status(%s)" % (NO_POWER % ("RUNNING", "no_power", "true", "true")))
    assert page.get('text("cgw_power_retry")') == "Checking..."
    page.do('tick("RUNNING")')
    assert page.get('visible("cgw_power")') is False


def test_kiln_not_switched_on_for_a_scheduled_firing(page):
    page.do("window.cgwControls.status(%s)" % (NO_POWER % ("IDLE", "no_power", "false", "false")))
    assert "scheduled firing will wait" in page.get('text("cgw_power_text")')
    assert page.get('text("cgw_power_ignore")') == "Dismiss"


def test_unreadable_current_sensor_can_only_be_dismissed(page):
    page.do("window.cgwControls.status(%s)" % (NO_POWER % ("RUNNING", "sensor", "false", "false")))
    assert page.get('visible("cgw_power_retry")') is False
    page.do("elements.cgw_power_ignore.clicks[0](); answer(null, {success: true})")
    assert page.get('visible("cgw_power")') is False
