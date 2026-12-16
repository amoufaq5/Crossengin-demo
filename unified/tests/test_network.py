"""Internet drops on the S1 scripts (runpod_s1.sh, local_s1.sh): clone, fetch and push are retried, a failed
push loses nothing and is recorded, and an existing results branch is never rebuilt from the base ref.

A fake ``git`` on PATH fails the network commands (clone, fetch, ls-remote, push) a set number of times,
like a dropped connection, and hands every other call to the real git. No training runs here."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from test_amendment1 import (FAKE_TOKEN, GH_URL, SCRIPT, UNIFIED, _bare_remote, _bash, _git,
                             _home_with_store, needs_tools)

NET_CMDS = ("clone", "fetch", "ls-remote", "push")


def _fake_git(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A directory with a fake ``git``, its fail counter and its call log."""
    real = shutil.which("git")
    assert real
    d = tmp_path / "fakebin"
    d.mkdir()
    counter, log = tmp_path / "net_fail", tmp_path / "net_log"
    counter.write_text("0")
    log.write_text("")
    (d / "git").write_text(f"""#!/usr/bin/env bash
# skip git's global options to find the subcommand
a=("$@"); i=0
while [ $i -lt ${{#a[@]}} ]; do
  case "${{a[$i]}}" in -C|-c) i=$((i + 2)) ;; -*) i=$((i + 1)) ;; *) break ;; esac
done
sub="${{a[$i]:-}}"
case "$sub" in
  {'|'.join(NET_CMDS)})
    n=$(cat {counter})
    if [ "$n" -gt 0 ]; then
      echo $((n - 1)) > {counter}
      echo "$sub FAIL" >> {log}
      echo "fatal: unable to access 'https://github.com/': Could not resolve host: github.com" >&2
      exit 128
    fi
    echo "$sub ok" >> {log} ;;
esac
exec {real} "$@"
""")
    (d / "git").chmod(0o755)
    return d, counter, log


def _workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    ws = tmp_path / "ws"
    root = ws / "s1"
    res = root / "Crossengin-demo" / "unified" / "experiments" / "s1" / "results" / "study1"
    (res / "runs" / "A-s101" / "logs").mkdir(parents=True)
    (res / "manifest.json").write_text('{"study": true}\n')
    (res / "runs" / "A-s101" / "logs" / "train.jsonl").write_text('{"step": 50}\n')
    (root / "state").mkdir(parents=True)
    (root / "state" / "ref").write_text("main\n")
    return ws, root, res


def _env(tmp_path: Path, ws: Path, home: Path, fakebin: Path, waits: str = "0 0 0") -> dict:
    import os
    tmpd = tmp_path / "tmpd"
    tmpd.mkdir(exist_ok=True)
    return {"TMPDIR": str(tmpd), "UCM_WORKSPACE": str(ws), "GITHUB_TOKEN": FAKE_TOKEN, "UCM_PUSH_REMOTE": GH_URL, "HOME": str(home),
            "PATH": f"{fakebin}:{os.environ['PATH']}", "UCM_NET_WAITS": waits}


def _branch_head(bare: Path, branch: str) -> str:
    return _git("--git-dir", str(bare), "rev-parse", branch).strip()


@needs_tools
def test_a_push_that_fails_twice_is_retried_and_goes_through(tmp_path: Path):
    bare = _bare_remote(tmp_path)
    home = _home_with_store(tmp_path, bare)
    fakebin, counter, log = _fake_git(tmp_path)
    ws, root, _ = _workspace(tmp_path)
    counter.write_text("2")
    r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], _env(tmp_path, ws, home, fakebin))
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert out.count("did not go through") == 2 and "attempt 2" in out and "attempt 3" in out
    assert "pushed to s1-results-study1" in out and FAKE_TOKEN not in out
    assert "unified/experiments/s1/results/study1/manifest.json" in _git(
        "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "s1-results-study1")
    assert (root / "state" / "push-ok-study1").exists() and not (root / "state" / "push-pending-study1").exists()
    assert log.read_text().splitlines()[:2] == ["ls-remote FAIL", "ls-remote FAIL"]


@needs_tools
def test_no_network_loses_nothing_records_the_pending_push_and_never_rebuilds_the_branch(tmp_path: Path):
    bare = _bare_remote(tmp_path)
    home = _home_with_store(tmp_path, bare)
    fakebin, counter, log = _fake_git(tmp_path)
    ws, root, res = _workspace(tmp_path)
    env = _env(tmp_path, ws, home, fakebin)
    assert _bash([str(SCRIPT), "push-results", "--tag", "study1"], env).returncode == 0
    before = _branch_head(bare, "s1-results-study1")

    # the internet is down: every attempt of the first network call fails; nothing else is tried
    (res / "runs" / "A-s101" / "logs" / "eval.jsonl").write_text('{"done": true}\n')
    counter.write_text("99")
    log.write_text("")
    r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], env)
    out = r.stdout + r.stderr
    assert r.returncode == 2 and "Nothing is lost" in out and FAKE_TOKEN not in out
    assert "after 4 attempts" in out                                        # 1 + the three waits of "0 0 0"
    assert log.read_text().splitlines() == ["ls-remote FAIL"] * 4            # no fetch of the base, no push
    assert _branch_head(bare, "s1-results-study1") == before
    assert (res / "runs" / "A-s101" / "logs" / "eval.jsonl").exists()        # the study tree is untouched
    pending = root / "state" / "push-pending-study1"
    assert pending.exists()
    assert list((tmp_path / "tmpd").iterdir()) == []                        # no temporary clone left behind
    st = _bash([str(SCRIPT), "status", "--dry-run", "--tag", "study1"], env)
    assert "did not go through" in st.stdout and "Nothing is lost" in st.stdout

    # the internet is back: the next push sends everything and clears the record
    counter.write_text("0")
    r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], env)
    assert r.returncode == 0, r.stderr
    files = _git("--git-dir", str(bare), "ls-tree", "-r", "--name-only", "s1-results-study1")
    assert "unified/experiments/s1/results/study1/runs/A-s101/logs/eval.jsonl" in files
    assert _git("--git-dir", str(bare), "merge-base", "--is-ancestor", before, "s1-results-study1") == ""
    assert not pending.exists()
    st = _bash([str(SCRIPT), "status", "--dry-run", "--tag", "study1"], env)
    assert "results last pushed to s1-results-study1" in st.stdout and "did not go through" not in st.stdout


@needs_tools
def test_a_drop_after_the_branch_check_stops_without_pushing(tmp_path: Path):
    bare = _bare_remote(tmp_path)
    home = _home_with_store(tmp_path, bare)
    fakebin, counter, log = _fake_git(tmp_path)
    ws, root, res = _workspace(tmp_path)
    env = _env(tmp_path, ws, home, fakebin, waits="0")
    assert _bash([str(SCRIPT), "push-results", "--tag", "study1"], env).returncode == 0
    before = _branch_head(bare, "s1-results-study1")
    (res / "x.json").write_text("{}")
    # the branch check goes through, then every later network call fails
    fail_after_first = fakebin / "git"
    text = fail_after_first.read_text().replace('n=$(cat', 'grep -q "ls-remote ok" ' + str(log) + ' || { echo "$sub ok" >> '
                                                + str(log) + '; exec ' + shutil.which("git") + ' "$@"; }\n    n=$(cat')
    fail_after_first.write_text(text)
    counter.write_text("99")
    log.write_text("")
    r = _bash([str(SCRIPT), "push-results", "--tag", "study1"], env)
    assert r.returncode == 2 and "Nothing is lost" in r.stdout + r.stderr
    assert log.read_text().splitlines() == ["ls-remote ok", "fetch FAIL", "fetch FAIL"]
    assert _branch_head(bare, "s1-results-study1") == before
    assert (root / "state" / "push-pending-study1").exists()


def _functions(names: tuple[str, ...]) -> str:
    """The text of the named shell functions of runpod_s1.sh."""
    src = SCRIPT.read_text()
    out = []
    for n in names:
        m = re.search(rf"^{n}\(\) \{{.*?^\}}$", src, re.S | re.M)
        if m is None:
            m = re.search(rf"^{n}\(\) \{{.*?\}}$", src, re.M)
        assert m, n
        out.append(m.group(0))
    return "\n".join(out)


@needs_tools
def test_net_try_retries_with_the_given_waits_and_reports_the_last_code(tmp_path: Path):
    body = _functions(("say", "warn", "run", "net_try"))
    flaky = tmp_path / "n"
    flaky.write_text("2")
    script = f"""set -euo pipefail
NAME=t; PHASE=p; DRY_RUN=0; NET_WAITS="0 0 0"
{body}
flaky() {{ n=$(cat {flaky}); if [ "$n" -gt 0 ]; then echo $((n - 1)) > {flaky}; return 7; fi; echo ok; }}
net_try "flaky thing" flaky
rc=0; net_try "always down" false || rc=$?
echo "rc=$rc"
DRY_RUN=1; net_try "dry" echo would-not-run
"""
    r = _bash(["-c", script], {})
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines()[0] == "ok" and "rc=1" in r.stdout
    assert r.stderr.count("flaky thing did not go through (exit code 7") == 2
    assert "always down did not go through after 4 attempts" in r.stderr
    assert "+ echo would-not-run" in r.stdout


def test_stalled_transfers_abort_and_pip_retries():
    s = SCRIPT.read_text()
    assert 'GIT_HTTP_LOW_SPEED_LIMIT="${GIT_HTTP_LOW_SPEED_LIMIT:-1000}"' in s
    assert 'GIT_HTTP_LOW_SPEED_TIME="${GIT_HTTP_LOW_SPEED_TIME:-60}"' in s
    assert 'net_try "cloning' in s and 'net_try "fetching $REF"' in s
    g = (UNIFIED / "scripts" / "run_s1_gpu.sh").read_text()
    installs = [ln for ln in g.splitlines() if '"$PY" -m pip install' in ln]
    assert len(installs) == 4 and all("--retries 10 --timeout 60" in ln for ln in installs)


@needs_tools
def test_the_push_after_each_run_uses_short_waits(tmp_path: Path):
    env = {"UCM_WORKSPACE": str(tmp_path / "ws"), "GITHUB_TOKEN": FAKE_TOKEN, "UCM_CUDA_TAG": ""}
    r = _bash([str(SCRIPT), "study", "--dry-run", "--usd-per-hour", "0.69"], env)
    assert r.returncode == 0, r.stderr
    assert re.search(r"UCM_NET_WAITS=10\\+ 30", r.stdout) and "push-results" in r.stdout and FAKE_TOKEN not in r.stdout
    r = _bash([str(SCRIPT), "study", "--dry-run", "--usd-per-hour", "0.69"],
              {**env, "UCM_AFTER_RUN_NET_WAITS": "5"})
    assert "UCM_NET_WAITS=5" in r.stdout
