// ColumbiaGadgetWorks fork layer (see FORK.md): a Maintenance panel at the
// end of the Config tab with backup, restore and software update.
// Talks to /api/cgw/* (lib/cgw_layer.py). Self-contained: removing this
// file and its <script> line in index.html removes the panel.
(function () {
  "use strict";

  function el(tag, attrs, children) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "text") { e.textContent = attrs[k]; } else { e.setAttribute(k, attrs[k]); }
    });
    (children || []).forEach(function (c) { e.appendChild(c); });
    return e;
  }

  function show(box, kind, message) {
    box.className = "alert alert-" + kind + " mt-2 mb-0";
    box.textContent = message;
    box.style.display = "";
  }

  function api(method, url, body) {
    var opts = { method: method, credentials: "same-origin" };
    if (body instanceof FormData) {
      opts.body = body;
    } else if (body !== undefined) {
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function () { return { success: false, error: "HTTP " + r.status }; });
    });
  }

  function build() {
    var section = document.getElementById("tab-config");
    if (!section || document.getElementById("cgw_maintenance")) { return; }

    var backupMsg = el("div", { style: "display:none" });
    var file = el("input", { type: "file", accept: ".tar.gz,.tgz,application/gzip", class: "form-control form-control-sm", style: "max-width:22rem" });
    var restoreBtn = el("button", { type: "button", class: "btn btn-outline-danger btn-sm", text: "Restore" });
    restoreBtn.addEventListener("click", function () {
      if (!file.files.length) { show(backupMsg, "warning", "Choose a backup file first."); return; }
      if (!window.confirm("Replace config.py, alerts, scheduled runs, schedules with the same name and the firing history with the backup, then restart the controller?")) { return; }
      var form = new FormData();
      form.append("backup", file.files[0]);
      restoreBtn.disabled = true;
      api("POST", "/api/cgw/restore", form).then(function (d) {
        restoreBtn.disabled = false;
        show(backupMsg, d.success ? "success" : "danger", d.success ? d.message : d.error);
      });
    });

    var version = el("div", { class: "text-muted mb-2", text: "Loading version..." });
    var updateMsg = el("div", { style: "display:none" });
    var log = el("pre", { class: "mt-2 mb-0", style: "display:none; max-height:16rem; overflow:auto; font-size:11px" });
    var force = el("input", { type: "checkbox", class: "form-check-input", id: "cgw_force" });
    var checkBtn = el("button", { type: "button", class: "btn btn-outline-secondary btn-sm", text: "Check for updates" });
    var installBtn = el("button", { type: "button", class: "btn btn-success btn-sm", text: "Install update" });
    var rollbackBtn = el("button", { type: "button", class: "btn btn-outline-warning btn-sm", text: "Roll back" });

    function refresh() {
      api("GET", "/api/cgw/update").then(function (d) {
        var v = d.version || {};
        version.textContent = v.error ? v.error :
          "Running " + (v.short || "?") + " (" + (v.date || "") + ") " + (v.subject || "") +
          " - updates from " + (d.repo_url || "?") + " " + (d.branch || "");
        if (d.message) { show(updateMsg, d.status === "error" ? "danger" : "info", d.message); }
        rollbackBtn.style.display = d.previous ? "" : "none";
        if (d.log && d.log.length) { log.textContent = d.log.join("\n"); log.style.display = ""; }
        if (d.busy) { setTimeout(refresh, 2000); }
      });
    }

    function action(name, confirmText) {
      return function () {
        if (confirmText && !window.confirm(confirmText)) { return; }
        api("POST", "/api/cgw/update", { action: name, force: force.checked }).then(function (d) {
          if (!d.success) { show(updateMsg, "danger", d.error); return; }
          setTimeout(refresh, 1000);
        });
      };
    }
    checkBtn.addEventListener("click", action("check"));
    installBtn.addEventListener("click", action("install", "Install the update and restart the controller? The kiln must be idle."));
    rollbackBtn.addEventListener("click", action("rollback", "Go back to the version that ran before the last update, and restart? Your settings in config.py are kept."));

    var panel = el("div", { class: "panel panel-default mt-3", id: "cgw_maintenance" }, [
      el("div", { class: "panel-heading" }, [el("strong", { text: "Maintenance" })]),
      el("div", { class: "panel-body" }, [
        el("p", { class: "text-muted mb-2", text: "Backup: config.py, alerts, scheduled runs, schedules and firing history in one file. Works from the local network only." }),
        el("div", { class: "d-flex flex-wrap align-items-center gap-2" }, [
          el("a", { class: "btn btn-outline-secondary btn-sm", href: "/api/cgw/backup", text: "Download backup" }),
          file, restoreBtn
        ]),
        backupMsg,
        el("hr", {}),
        version,
        el("div", { class: "d-flex flex-wrap align-items-center gap-2" }, [
          checkBtn, installBtn, rollbackBtn,
          el("div", { class: "form-check ms-2" }, [
            force, el("label", { class: "form-check-label", for: "cgw_force", text: "overwrite local changes" })
          ])
        ]),
        updateMsg, log
      ])
    ]);
    section.appendChild(panel);
    refresh();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", build);
  } else {
    build();
  }
})();
