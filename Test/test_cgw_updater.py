"""fork layer: lib/updater.py keeps the kiln's config.py across updates"""

import os
import subprocess

import pytest

import updater


def git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"] + list(args),
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "config.py").write_text("a = 1\nb = 2\n\n\n\nc = 3\n")
    git(r, "add", "config.py")
    git(r, "commit", "-q", "-m", "base")
    return r


def test_local_settings_kept_and_new_settings_arrive(repo):
    u = updater.Updater(repo_dir=str(repo), state_file=str(repo / "u.json"))
    (repo / "config.py").write_text("a = 10\nb = 2\n\n\n\nc = 3\n")  # the kiln's change
    mine, base = u._read_config()
    # the new version adds a setting far from the kiln's change
    (repo / "config.py").write_text("a = 1\nb = 2\n\n\n\nc = 3\nd = 4\n")
    assert u.merge_config(mine, base) is True
    assert (repo / "config.py").read_text() == "a = 10\nb = 2\n\n\n\nc = 3\nd = 4\n"


def test_conflict_refuses_the_update(repo):
    u = updater.Updater(repo_dir=str(repo), state_file=str(repo / "u.json"))
    (repo / "config.py").write_text("a = 10\nb = 2\n\n\n\nc = 3\n")
    mine, base = u._read_config()
    (repo / "config.py").write_text("a = 99\nb = 2\n\n\n\nc = 3\n")
    with pytest.raises(updater.UpdateError):
        u.merge_config(mine, base)


def test_unchanged_config_is_left_alone(repo):
    u = updater.Updater(repo_dir=str(repo), state_file=str(repo / "u.json"))
    mine, base = u._read_config()
    assert u.merge_config(mine, base) is False


def test_config_is_not_a_local_change(repo):
    u = updater.Updater(repo_dir=str(repo), state_file=str(repo / "u.json"))
    (repo / "config.py").write_text("a = 10\n")
    assert u.version()["local_changes"] == []


def test_validate():
    updater.validate("https://github.com/ColumbiaGadgetWorks/kiln-controller", "main")
    for url, branch in (
        ("http://example.com/x", "main"),
        ("https://github.com/x/y", "../main"),
        ("file:///etc", "main"),
    ):
        with pytest.raises(updater.UpdateError):
            updater.validate(url, branch)


def test_install_with_a_kiln_config_end_to_end(tmp_path):
    """a real update from a local 'remote': config.py merged, state saved"""
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-q", "-b", "main")
    os.makedirs(remote / "lib")
    (remote / "lib" / "x.py").write_text("X = 1\n")
    (remote / "kiln-controller.py").write_text("print('hi')\n")
    (remote / "config.py").write_text("a = 1\n\n\n\nb = 2\n")
    git(remote, "add", ".")
    git(remote, "commit", "-q", "-m", "v1")
    kiln = tmp_path / "kiln"
    subprocess.run(["git", "clone", "-q", str(remote), str(kiln)], check=True)
    (kiln / "config.py").write_text("a = 5\n\n\n\nb = 2\n")
    (remote / "config.py").write_text("a = 1\n\n\n\nb = 2\nc = 3\n")
    git(remote, "commit", "-q", "-am", "v2")

    u = updater.Updater(repo_dir=str(kiln), state_file=str(tmp_path / "u.json"))
    restarted = []
    u.restart = lambda: restarted.append(1)
    # validate() wants https; call the worker directly with the local remote
    u._install(str(remote), "main", force=False)
    assert (kiln / "config.py").read_text() == "a = 5\n\n\n\nb = 2\nc = 3\n"
    assert restarted == [1]
    assert "previous" in u.read_state()
