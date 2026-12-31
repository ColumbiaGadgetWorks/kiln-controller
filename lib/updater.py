"""Software updates from the web UI. Fork layer, see FORK.md.

Fetches a branch of a git repository (any fork), checks it out, keeps the
kiln's own config.py (three-way merged with the new version, so settings
upstream adds arrive with their defaults), reinstalls the Python packages
if pyproject.toml or uv.lock changed, checks the new code at least compiles
and then restarts the controller. The commit that was running before is
remembered so it can be rolled back.

Everything runs as the controller's own user, so system-level changes (the
systemd unit, apt packages) still need tools/install-fork-service.sh over
SSH. The update reports when those files changed.
"""

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

log = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STORAGE_DIR = os.path.join(BASE_DIR, "storage")
STATE_FILE = os.path.join(STORAGE_DIR, "update.json")
URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9._~/-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")
# the kiln's own settings: kept across updates by a three-way merge
CONFIG_FILE = "config.py"
DEPENDENCY_FILES = ("pyproject.toml", "uv.lock")
SYSTEM_FILES = (
    "lib/init/kiln-controller.service",
    "lib/init/kiln-controller.service.d/cgw-fork.conf",
    "tools/install-fork-service.sh",
)


class UpdateError(Exception):
    pass


def atomic_write_json(path, data, **kw):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, **kw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_text(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def validate(repo_url, branch):
    repo_url = (repo_url or "").strip()
    branch = (branch or "").strip()
    if not URL_RE.match(repo_url):
        raise UpdateError(
            "repository must be an https:// git URL, "
            "e.g. https://github.com/ColumbiaGadgetWorks/kiln-controller"
        )
    if (
        not BRANCH_RE.match(branch)
        or ".." in branch
        or branch.startswith(("-", "/"))
        or branch.endswith((".lock", "/"))
    ):
        raise UpdateError("invalid branch name")
    return repo_url, branch


def file_hash(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


class Updater(object):
    def __init__(
        self, repo_dir=BASE_DIR, state_file=STATE_FILE, python=sys.executable, restart=None
    ):
        self.repo_dir = repo_dir
        self.state_file = state_file
        self.python = python
        self.restart = restart  # called after a successful update
        self.lock = threading.Lock()
        self.busy = False
        self.status = "idle"  # idle, checking, checked, updating, done, error
        self.message = ""
        self.log_lines = []
        self.check_result = None

    # ------------------------------------------------------------------
    def git(self, *args, check=True, timeout=300):
        cmd = ["git", "-C", self.repo_dir] + list(args)
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except FileNotFoundError:
            raise UpdateError("git is not installed")
        except subprocess.TimeoutExpired:
            raise UpdateError("git %s timed out" % args[0])
        if check and p.returncode != 0:
            raise UpdateError(
                "git %s failed: %s" % (args[0], (p.stderr or p.stdout).strip()[-500:])
            )
        return p.stdout.rstrip()

    def say(self, line):
        log.info("update: %s" % line)
        self.log_lines.append("%s  %s" % (time.strftime("%H:%M:%S"), line))
        self.log_lines = self.log_lines[-200:]

    def run_logged(self, cmd, timeout=3600):
        """run a long command, streaming its output into the log"""
        self.say("$ " + " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd)))
        p = subprocess.Popen(
            cmd, cwd=self.repo_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        start = time.time()
        for line in p.stdout:
            line = line.rstrip()
            if line:
                self.say(line[-300:])
            if time.time() - start > timeout:
                p.kill()
                raise UpdateError("%s took too long" % os.path.basename(cmd[0]))
        if p.wait() != 0:
            raise UpdateError("%s failed (exit %d)" % (" ".join(cmd[:3]), p.returncode))

    def read_state(self):
        try:
            with open(self.state_file) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def version(self):
        """what is running now"""
        try:
            sha = self.git("rev-parse", "HEAD")
            info = self.git("log", "-1", "--format=%h%x00%cs%x00%s").split("\x00")
            branch = self.git("rev-parse", "--abbrev-ref", "HEAD", check=False)
            remote = self.git("remote", "get-url", "origin", check=False)
            dirty = [
                line[3:]
                for line in self.git("status", "--porcelain", "--untracked-files=no").splitlines()
                if line[3:] != CONFIG_FILE  # the kiln's settings, merged on update
            ]
        except UpdateError as e:
            return {"error": str(e)}
        return {
            "commit": sha,
            "short": info[0],
            "date": info[1] if len(info) > 1 else "",
            "subject": info[2] if len(info) > 2 else "",
            "branch": branch,
            "remote": remote,
            "local_changes": dirty,
        }

    def info(self):
        state = self.read_state()
        return {
            "version": self.version(),
            "status": self.status,
            "message": self.message,
            "busy": self.busy,
            "log": self.log_lines[-60:],
            "check": self.check_result,
            "previous": state.get("previous"),
            "last_update": state.get("last_update"),
        }

    # ------------------------------------------------------------------
    def _start(self, status, fn, *args):
        with self.lock:
            if self.busy:
                raise UpdateError("an update is already running")
            self.busy = True
            self.status = status
            self.message = ""
            self.log_lines = []
        t = threading.Thread(target=self._run, args=(fn,) + args)
        t.daemon = True
        t.start()

    def _run(self, fn, *args):
        try:
            fn(*args)
        except UpdateError as e:
            self.status, self.message = "error", str(e)
            self.say("ERROR: %s" % e)
        except Exception as e:
            log.exception("update failed")
            self.status, self.message = "error", "unexpected error: %r" % (e,)
            self.say("ERROR: %r" % (e,))
        finally:
            self.busy = False

    def check(self, repo_url, branch, wait=False):
        repo_url, branch = validate(repo_url, branch)
        if wait:
            self._check(repo_url, branch)
            return self.check_result
        self._start("checking", self._check, repo_url, branch)

    def _check(self, repo_url, branch):
        self.check_result = None
        self.say("fetching %s %s" % (repo_url, branch))
        self.git("fetch", "--quiet", repo_url, "+refs/heads/%s" % branch, timeout=600)
        new = self.git("rev-parse", "FETCH_HEAD")
        head = self.git("rev-parse", "HEAD")
        commits = []
        if new != head:
            out = self.git(
                "log", "--format=%h%x00%cs%x00%s", "-n", "30", "HEAD..FETCH_HEAD", check=False
            )
            commits = [
                dict(zip(("short", "date", "subject"), l.split("\x00")))
                for l in out.splitlines()
                if l
            ]
        try:
            self.git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD")
            fast_forward = True
        except UpdateError:
            fast_forward = False
        self.check_result = {
            "repo_url": repo_url,
            "branch": branch,
            "commit": new,
            "short": new[:7],
            "up_to_date": new == head,
            "commits": commits,
            "fast_forward": fast_forward,
            "time": time.time(),
        }
        try:
            self.git("merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD")
            behind = new != head
        except UpdateError:
            behind = False
        self.check_result["older"] = behind
        if new == head:
            self.message = "Already running the latest %s." % branch
        elif behind:
            self.message = (
                "What is running is newer than %s. Installing would go back to an older version."
                % branch
            )
        elif fast_forward:
            self.message = "%d new change(s) available." % len(commits)
        else:
            self.message = "This branch is not a newer version of what is running (different history). Installing switches to it."
        self.status = "checked"
        self.say(self.message)

    def install(self, repo_url, branch, force=False, wait=False):
        repo_url, branch = validate(repo_url, branch)
        if wait:
            self._install(repo_url, branch, force)
            return
        self._start("updating", self._install, repo_url, branch, force)

    def rollback(self, wait=False):
        prev = self.read_state().get("previous")
        if not prev:
            raise UpdateError("nothing to roll back to")
        if wait:
            self._rollback(prev)
            return
        self._start("updating", self._rollback, prev)

    # ------------------------------------------------------------------
    def _snapshot(self):
        files = DEPENDENCY_FILES + SYSTEM_FILES
        return {f: file_hash(os.path.join(self.repo_dir, f)) for f in files}

    def _read_config(self):
        """the kiln's config.py and the committed version it started from"""
        try:
            with open(os.path.join(self.repo_dir, CONFIG_FILE), encoding="utf-8") as f:
                mine = f.read()
        except OSError:
            mine = None
        # not self.git(): that strips the trailing newline, and the merge
        # would then see the last line changed on both sides
        p = subprocess.run(
            ["git", "-C", self.repo_dir, "show", "HEAD:%s" % CONFIG_FILE],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        base = p.stdout if p.returncode == 0 else None
        return mine, base

    def _restore_config(self, mine):
        if mine is not None:
            atomic_write_text(os.path.join(self.repo_dir, CONFIG_FILE), mine)

    def merge_config(self, mine, base):
        """three-way merge of the kiln's config.py into the checked-out
        one: local settings are kept, settings the new version adds come
        with their defaults. raises UpdateError on a conflict."""
        path = os.path.join(self.repo_dir, CONFIG_FILE)
        with open(path, encoding="utf-8") as f:
            theirs = f.read()
        if mine is None or mine == base or mine == theirs:
            return False
        with tempfile.TemporaryDirectory() as tmp:
            names = {}
            for name, text in (("mine", mine), ("base", base or ""), ("theirs", theirs)):
                names[name] = os.path.join(tmp, name)
                with open(names[name], "w", encoding="utf-8", newline="") as f:
                    f.write(text)
            p = subprocess.run(
                ["git", "merge-file", "-p", names["mine"], names["base"], names["theirs"]],
                cwd=tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
        if p.returncode != 0:
            raise UpdateError(
                "your config.py and the other version both changed the same lines; "
                "switch versions over SSH and merge config.py by hand"
            )
        atomic_write_text(path, p.stdout)
        return True

    def _install(self, repo_url, branch, force):
        dirty = self.version().get("local_changes") or []
        if dirty and not force:
            raise UpdateError(
                "these files were changed on the kiln and would be overwritten: %s. "
                "Tick 'overwrite local changes' to update anyway." % ", ".join(dirty)
            )
        old_sha = self.git("rev-parse", "HEAD")
        old_branch = self.git("rev-parse", "--abbrev-ref", "HEAD", check=False)
        old_remote = self.git("remote", "get-url", "origin", check=False)
        before = self._snapshot()
        mine, base = self._read_config()

        self.say("fetching %s %s" % (repo_url, branch))
        if old_remote:
            self.git("remote", "set-url", "origin", repo_url)
        else:
            self.git("remote", "add", "origin", repo_url)
        try:
            self.git(
                "fetch",
                "--quiet",
                "origin",
                "+refs/heads/%s:refs/remotes/origin/%s" % (branch, branch),
                timeout=600,
            )
        except UpdateError:
            if old_remote:
                self.git("remote", "set-url", "origin", old_remote, check=False)
            raise
        new_sha = self.git("rev-parse", "refs/remotes/origin/%s" % branch)
        if dirty:
            self.say("discarding local changes: %s" % ", ".join(dirty))
        # config.py is set aside above and merged back below
        self.git("reset", "--hard", "--quiet")
        self.say("switching to %s (%s)" % (branch, new_sha[:7]))
        try:
            self.git("checkout", "--quiet", "-B", branch, "refs/remotes/origin/%s" % branch)
            self.git(
                "branch", "--quiet", "--set-upstream-to=origin/%s" % branch, branch, check=False
            )
            if self.merge_config(mine, base):
                self.say("kept your config.py settings (merged with the new version)")
            self._finish(before, old_sha)
        except UpdateError as e:
            self.say("update failed, going back to %s" % old_sha[:7])
            self.git("reset", "--hard", "--quiet", check=False)
            self.git(
                "checkout",
                "--quiet",
                "-B",
                old_branch if old_branch not in ("", "HEAD") else branch,
                old_sha,
                check=False,
            )
            self._restore_config(mine)
            if old_remote:
                self.git("remote", "set-url", "origin", old_remote, check=False)
            raise UpdateError("%s. Nothing was changed." % e)

        atomic_write_json(
            self.state_file,
            {
                "previous": {
                    "commit": old_sha,
                    "branch": old_branch,
                    "remote": old_remote,
                    "config": mine,
                },
                "last_update": {
                    "commit": new_sha,
                    "branch": branch,
                    "remote": repo_url,
                    "time": time.time(),
                },
            },
        )
        self._done(before, new_sha)

    def _rollback(self, prev):
        before = self._snapshot()
        cur = self.git("rev-parse", "HEAD")
        branch = prev.get("branch") or "main"
        if branch == "HEAD":
            branch = "main"
        self.say("rolling back to %s" % prev["commit"][:7])
        # settings changed since the update (a new thermocouple type, tuned PID
        # values, pins) have to survive, so the kiln's current config.py is
        # merged into the older version, the same way an update does it.
        mine, base = self._read_config()
        cur_branch = self.git("rev-parse", "--abbrev-ref", "HEAD", check=False)
        cur_remote = self.git("remote", "get-url", "origin", check=False)
        if prev.get("remote"):
            self.git("remote", "set-url", "origin", prev["remote"], check=False)
        try:
            self.git("reset", "--hard", "--quiet")
            self.git("checkout", "--quiet", "-B", branch, prev["commit"])
            if mine is None:
                self._restore_config(prev.get("config"))
            elif self.merge_config(mine, base):
                self.say("kept your config.py settings (merged with the older version)")
            self._finish(before, cur)
        except UpdateError as e:
            self.say("roll back failed, staying on %s" % cur[:7])
            self.git("reset", "--hard", "--quiet", check=False)
            self.git(
                "checkout",
                "--quiet",
                "-B",
                cur_branch if cur_branch not in ("", "HEAD") else branch,
                cur,
                check=False,
            )
            self._restore_config(mine)
            if cur_remote:
                self.git("remote", "set-url", "origin", cur_remote, check=False)
            raise UpdateError("%s. Nothing was changed." % e)
        atomic_write_json(
            self.state_file,
            {
                "previous": None,
                "last_update": {
                    "commit": prev["commit"],
                    "branch": branch,
                    "remote": prev.get("remote"),
                    "time": time.time(),
                    "rollback": True,
                },
            },
        )
        self._done(before, prev["commit"])

    def _finish(self, before, old_sha):
        """reinstall the packages if they changed and make sure the code
        and config.py compile"""
        after = self._snapshot()
        if any(after[f] != before[f] for f in DEPENDENCY_FILES):
            self.say(
                "pyproject.toml or uv.lock changed, installing Python packages (slow on a Pi Zero)"
            )
            self.run_logged([self.python, "-m", "pip", "install", "-e", "."])
        self.say("checking the new code")
        lib = os.path.join(self.repo_dir, "lib")
        files = ["kiln-controller.py", CONFIG_FILE] + [
            os.path.join("lib", f) for f in sorted(os.listdir(lib)) if f.endswith(".py")
        ]
        p = subprocess.run(
            [self.python, "-m", "py_compile"] + files,
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
        )
        if p.returncode != 0:
            raise UpdateError(
                "the new code does not compile: %s" % (p.stderr or p.stdout).strip()[-400:]
            )

    def _done(self, before, sha):
        after = self._snapshot()
        changed = [f for f in SYSTEM_FILES if after.get(f) != before.get(f)]
        self.status = "done"
        self.message = "Updated to %s. Restarting the controller." % sha[:7]
        if changed:
            self.message += (
                " System files changed (%s): run tools/install-fork-service.sh over SSH "
                "once to apply those." % ", ".join(changed)
            )
        self.say(self.message)
        if self.restart:
            self.restart()
