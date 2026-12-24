// ColumbiaGadgetWorks fork layer (see FORK.md): Stop and Run that are
// confirmed by the controller.
//
// upstream sends both over a websocket and never hears back: with the
// connection down, Stop did nothing and said nothing. Here they go through
// POST /api, which answers, and the page says so when it does not.
//
// - a Stop button in the top bar on every tab while a firing or an autotune
//   is active, also after a reload or on another device
// - Run asks first, and not in the seconds after a firing ended, when the
//   Stop button under the pointer has just turned into Run: the Run buttons
//   are gray until then
// - a warning when the readings on the page are old
// - says how a firing ended, instead of always "Run completed"
// - says when the current sensor finds the kiln switched off, with a button to
//   check again and one to fire anyway (lib/cgw_current.py)
//
// Replaces upstream's abortTask, runTask and stopTuner. kiln-controller.js
// calls cgwControls.status() with every status message.
(function () {
  "use strict";

  var STOP_TRIES = 5;
  var STOP_TIMEOUT = 6000;
  var STOP_RETRY = 2000;
  var RUN_TIMEOUT = 10000;
  var RUN_PAUSE = 3000; // no Run this long after a firing ended
  var STALE_AFTER = 15000;

  var oven = null; // last state the controller reported
  var last_tick = Date.now();
  var stale_after = STALE_AFTER;
  var stale = false;
  var stopping = false;
  var stop_tries = 0;
  var ended_at = -Infinity;
  var awaiting_idle = false; // stop confirmed, but no status message shows it yet
  var run_name = null;

  function byId(id) { return document.getElementById(id); }

  function el(tag, attrs, children) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "text") { e.textContent = attrs[k]; } else { e.setAttribute(k, attrs[k]); }
    });
    (children || []).forEach(function (c) { e.appendChild(c); });
    return e;
  }

  function shown(id, yes) {
    var e = byId(id);
    if (e) { e.style.display = yes ? "" : "none"; }
  }

  // showGrowl takes html
  function toast(message, kind) {
    var safe = String(message).replace(/&/g, "&amp;").replace(/</g, "&lt;");
    window.showGrowl(safe, kind, 8000);
  }

  // stays on the page until it is dismissed or replaced; "" removes it
  function notice(message) {
    byId("cgw_notice_text").textContent = message;
    shown("cgw_notice", message !== "");
  }

  function isFiring(s) { return s === "RUNNING" || s === "PAUSED"; }
  function isActive(s) { return isFiring(s) || s === "TUNING"; }

  // done(error, response): error is set when there was no usable answer
  function send(body, timeout, done, url) {
    var finished = false;
    var abort = window.AbortController ? new AbortController() : null;
    function finish(error, response) {
      if (finished) { return; }
      finished = true;
      clearTimeout(timer);
      done(error, response);
    }
    var timer = setTimeout(function () {
      finish("no answer");
      if (abort) { abort.abort(); }
    }, timeout);
    fetch(url || "/api", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: abort ? abort.signal : undefined
    }).then(function (r) {
      if (!r.ok) { throw new Error("HTTP " + r.status); }
      return r.json();
    }).then(
      function (response) { finish(null, response); },
      function (error) { finish(String((error && error.message) || error)); }
    );
  }

  function runPaused() { return awaiting_idle || Date.now() - ended_at < RUN_PAUSE; }

  // the schedule list is redrawn often, so kiln-controller.js calls this too
  function runButtons() {
    var paused = runPaused();
    document.querySelectorAll('#profiles_list button[onclick^="selectProfile("][onclick$=", true)"]').forEach(function (b) {
      b.disabled = paused;
      b.classList.toggle("btn-secondary", paused);
      b.classList.toggle("btn-success", !paused);
    });
  }

  function pauseRun() {
    ended_at = Date.now();
    setTimeout(runButtons, RUN_PAUSE + 50);
  }

  function render() {
    runButtons();
    var button = byId("cgw_stop");
    if (!button) { return; }
    // with no word from the controller yet, offer Stop rather than hide it
    shown("cgw_stop", stopping || isActive(oven) || (oven === null && stale));
    button.disabled = stopping;
    byId("cgw_stop_label").textContent = stopping ? "Stopping..."
      : oven === "TUNING" ? "Stop autotune"
      : isFiring(oven) ? "Stop firing" : "Stop kiln";
    shown("cgw_stale", stale);
    if (stale) {
      byId("cgw_stale").textContent = "No data from the controller for "
        + Math.round((Date.now() - last_tick) / 1000)
        + " seconds. The temperatures and state on this page are old.";
    }
    var overview = byId("overview_grid");
    if (overview) { overview.style.opacity = stale ? "0.45" : ""; }
  }

  // -------------------------------------------------------------------
  // Stop

  function stopKiln() {
    if (stopping) { return; }
    stopping = true;
    stop_tries = 0;
    render();
    tryStop();
  }

  function tryStop() {
    if (!stopping) { return; } // a status message confirmed it meanwhile
    stop_tries += 1;
    controls.send({ cmd: "stop" }, STOP_TIMEOUT, function (error, response) {
      if (!stopping) { return; }
      if (!error && response && response.success) { stopConfirmed(); return; }
      if (stop_tries < STOP_TRIES) {
        notice("The controller has not confirmed the stop yet. The kiln may still be heating. Trying again, but if you can, switch it off at the breaker now.");
        setTimeout(tryStop, STOP_RETRY);
        return;
      }
      stopping = false;
      notice("STOP NOT CONFIRMED. The kiln may still be heating. Switch it off at the breaker.");
      render();
    });
  }

  function stopConfirmed() {
    stopping = false;
    // the row's Stop turns into Run only with the next status message, so
    // the pause is counted from there
    awaiting_idle = isActive(oven);
    pauseRun();
    if (oven === "TUNING") { tunerEnded(); }
    oven = "IDLE";
    notice("");
    toast("The controller confirmed the stop.", "success");
    render();
  }

  // -------------------------------------------------------------------
  // Run

  function askToRun() {
    var profile = profiles[selected_profile];
    if (!profile) { return; }
    if (stale || oven === null) {
      toast("Not started: there is no current data from the controller.", "error");
      return;
    }
    if (stopping || isActive(oven)) {
      toast("Not started: the kiln is already in use.", "error");
      return;
    }
    if (runPaused()) {
      toast("Not started: the kiln has only just stopped. Wait a few seconds.", "error");
      return;
    }
    if (state === "EDIT") {
      toast("Not started: save or close the schedule you are editing first.", "error");
      return;
    }
    run_name = profile.name;
    var peak = Math.max.apply(null, profile.data.map(function (p) { return p[1]; }));
    byId("cgw_run_name").textContent = run_name;
    byId("cgw_run_info").textContent = "Peak " + Math.round(peak) + "\u00b0" + temp_scale_display
      + ", " + formatDuration(profile.data[profile.data.length - 1][0]) + " (h:mm:ss) if the kiln keeps up.";
    bootstrap.Modal.getOrCreateInstance(byId("cgw_run_modal")).show();
  }

  function startRun() {
    if (run_name === null) { return; } // a second click
    var name = run_name;
    run_name = null;
    bootstrap.Modal.getOrCreateInstance(byId("cgw_run_modal")).hide();
    // by name: the controller runs the saved schedule, not this page's copy
    controls.send({ cmd: "run", profile: name }, RUN_TIMEOUT, function (error, response) {
      if (error) {
        notice("The controller did not answer (" + error + "). " + name
          + " may have started anyway. Check the state before you try again.");
      } else if (!response || !response.success) {
        notice(name + " was not started: " + ((response && response.error) || "unknown error"));
      } else {
        notice("");
        toast("Started " + name + ".", "success");
      }
    });
  }

  // -------------------------------------------------------------------
  // Autotune: upstream shows its Stop button only in the page that started
  // the tune

  function tunerActive() {
    shown("btn_tuner_start", false);
    shown("btn_tuner_stop", true);
    shown("tuner_status", true);
    // the page that started it polls on its own timer
    if (window.tuner_poll_timer === null) { window.tuner_poll(); }
  }

  function tunerEnded() {
    var status = byId("tuner_status");
    var waiting = status && status.style.display !== "none";
    if (window.tuner_poll_timer !== null) {
      clearInterval(window.tuner_poll_timer);
      window.tuner_poll_timer = null;
    }
    shown("btn_tuner_stop", false);
    shown("btn_tuner_start", true);
    shown("tuner_status", false);
    if (waiting) { window.tuner_poll(); } // shows the result or the error
  }

  // -------------------------------------------------------------------
  // the current sensor found the kiln switched off

  function power(problem) {
    shown("cgw_power", !!problem);
    if (!problem) { return; }
    var unread = problem.reason === "sensor";
    var next = "";
    if (problem.waiting) {
      next = " The firing is waiting. Switch the kiln on, then press Check again.";
    } else if (!unread) {
      next = " A scheduled firing will wait at its start if the kiln is still off.";
    }
    byId("cgw_power_text").textContent = problem.message + next;
    byId("cgw_power_ignore").textContent = problem.waiting ? "Fire anyway" : "Dismiss";
    shown("cgw_power_retry", !unread);
    byId("cgw_power_retry").disabled = !!problem.checking;
    byId("cgw_power_retry").textContent = problem.checking ? "Checking..." : "Check again";
  }

  function answerPower(action) {
    controls.send({ action: action }, RUN_TIMEOUT, function (error, response) {
      if (error || !response || !response.success) {
        toast("Not done: " + (error || (response && response.error) || "unknown error"), "error");
      } else if (action === "retry") {
        byId("cgw_power_retry").disabled = true; // until the next status message
      } else {
        shown("cgw_power", false);
      }
    }, "/api/cgw/power");
  }

  // -------------------------------------------------------------------
  // status messages

  function firingEnded(reason) {
    if (reason === "completed") {
      toast("Firing completed.", "success");
    } else if (!reason || reason === "stopped") {
      toast(reason ? "Firing stopped." : "Firing ended.", "info");
    } else {
      notice("The firing ended early: " + reason + ".");
    }
  }

  function status(x) {
    if (!x || !x.state) { return; } // the backlog message has no state
    var before = oven;
    oven = x.state;
    last_tick = Date.now();
    stale_after = Math.max(STALE_AFTER, 3000 * (x.time_step || 0));
    stale = false;
    // a notice about the previous firing, or a stop that has now happened
    if (before !== null && isActive(before) !== isActive(oven)) { notice(""); }
    if (isActive(before) && !isActive(oven)) {
      pauseRun();
      if (stopping) {
        stopConfirmed();
      } else if (isFiring(before)) {
        firingEnded(x.end_reason);
      }
    }
    if (awaiting_idle && !isActive(oven)) {
      awaiting_idle = false;
      pauseRun();
    }
    if (oven === "TUNING") {
      tunerActive();
    } else if (before === "TUNING") {
      tunerEnded();
    }
    power(x.power_check);
    render();
  }

  function checkStale() {
    stale = Date.now() - last_tick > stale_after;
    render();
  }

  // -------------------------------------------------------------------

  function build() {
    var nav = document.querySelector("nav.navbar");
    var tabs = document.querySelector("nav.navbar .navbar-nav");
    if (!nav || !tabs || byId("cgw_stop")) { return; }

    var stop = el("button", { id: "cgw_stop", type: "button", class: "btn btn-danger btn-sm ms-2 text-nowrap", style: "display:none" }, [
      el("i", { class: "bi bi-stop-fill" }),
      el("span", { id: "cgw_stop_label", text: "Stop kiln" })
    ]);
    stop.addEventListener("click", stopKiln);
    tabs.parentNode.insertBefore(stop, tabs);

    var dismiss = el("button", { type: "button", class: "btn-close", "aria-label": "Close" });
    dismiss.addEventListener("click", function () { notice(""); });
    var retry = el("button", { id: "cgw_power_retry", type: "button", class: "btn btn-dark btn-sm ms-2", text: "Check again" });
    retry.addEventListener("click", function () { answerPower("retry"); });
    var ignore = el("button", { id: "cgw_power_ignore", type: "button", class: "btn btn-outline-dark btn-sm ms-2", text: "Fire anyway" });
    ignore.addEventListener("click", function () { answerPower("ignore"); });
    var messages = el("div", { class: "sticky-top", role: "alert" }, [
      el("div", { id: "cgw_power", class: "alert alert-danger rounded-0 mb-0 fw-bold", style: "display:none" }, [
        el("span", { id: "cgw_power_text" }), retry, ignore
      ]),
      el("div", { id: "cgw_notice", class: "alert alert-danger alert-dismissible rounded-0 mb-0 fw-bold", style: "display:none" }, [
        el("span", { id: "cgw_notice_text" }), dismiss
      ]),
      el("div", { id: "cgw_stale", class: "alert alert-warning rounded-0 mb-0", style: "display:none" })
    ]);
    nav.parentNode.insertBefore(messages, nav.nextSibling);

    var start = el("button", { type: "button", class: "btn btn-success", text: "Start firing" });
    start.addEventListener("click", startRun);
    document.body.appendChild(
      el("div", { id: "cgw_run_modal", class: "modal fade", tabindex: "-1", "aria-hidden": "true" }, [
        el("div", { class: "modal-dialog" }, [
          el("div", { class: "modal-content" }, [
            el("div", { class: "modal-header" }, [el("h3", { class: "modal-title", text: "Start this firing?" })]),
            el("div", { class: "modal-body" }, [
              el("p", { class: "fw-bold mb-1", id: "cgw_run_name" }),
              el("p", { class: "mb-0", id: "cgw_run_info" })
            ]),
            el("div", { class: "modal-footer" }, [
              el("button", { type: "button", class: "btn btn-outline-secondary", "data-bs-dismiss": "modal", text: "Cancel" }),
              start
            ])
          ])
        ])
      ])
    );
    // messages popped up over the top bar, and on a phone over Stop
    var toasts = byId("toastContainer");
    if (toasts) {
      toasts.classList.remove("top-0");
      toasts.classList.add("bottom-0");
    }
    setInterval(checkStale, 1000);
  }

  var controls = { status: status, send: send, checkStale: checkStale, startRun: startRun, runButtons: runButtons };
  window.cgwControls = controls;
  window.abortTask = stopKiln;
  window.stopTuner = stopKiln;
  window.runTask = askToRun;
  build();
})();
