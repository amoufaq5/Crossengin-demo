"""Internet drops on the S1 scripts (runpod_s1.sh, local_s1.sh): clone, fetch and push are retried, a failed
push loses nothing and is recorded, and an existing results branch is never rebuilt from the base ref.

A fake ``git`` on PATH fails the network commands (clone, fetch, ls-remote, push) a set number of times,
like a dropped connection, and hands every other call to the real git. No training runs here."""
from __future__ import annotations

import http.server
import json
import re
import shutil
import threading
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


# ------------------------------------------------------------------ check-token
GOOD = "github_pat_11ABCDEFG0secretSECRETsecretSECRETsecretSECRETsecretSECRETsecretSECRETsecretSECRET"


class _Api(http.server.BaseHTTPRequestHandler):
    """A stand-in for GET /repos/{slug}: the answer depends on the token it receives."""
    answers = {GOOD: (200, {"permissions": {"push": True}}),
               GOOD + "R": (200, {"permissions": {"push": False}}),
               GOOD + "N": (404, {"message": "Not Found"})}
    seen: list = []

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        tok = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
        _Api.seen.append((self.path, tok))
        code, body = self.answers.get(tok, (401, {"message": "Bad credentials"}))
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass



class _QuietServer(http.server.HTTPServer):
    """HTTPServer without its hostname lookup (socket.getfqdn), which can wait on DNS for half a minute."""

    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


@needs_tools
def test_check_token_reports_each_case_and_never_prints_the_token(tmp_path: Path):
    srv = _QuietServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    api = f"http://127.0.0.1:{srv.server_address[1]}"
    base = {"UCM_WORKSPACE": str(tmp_path / "ws"), "HOME": str(tmp_path), "UCM_GITHUB_API": api}
    script = UNIFIED / "scripts" / "local_s1.sh"
    try:
        cases = [(GOOD, 0, "token OK: GitHub accepts it and it can push to amoufaq5/Crossengin-demo"),
                 (GOOD + "R", 2, "cannot push to amoufaq5/Crossengin-demo"),
                 (GOOD + "N", 2, "does not let this token see"),
                 (GOOD + "X", 2, "bad credentials"),
                 ("", 2, "GITHUB_TOKEN is not set or empty")]
        for tok, rc, msg in cases:
            r = _bash([str(script), "check-token"], {**base, "GITHUB_TOKEN": tok})
            out = r.stdout + r.stderr
            assert r.returncode == rc and msg in out, (tok[-1:], out)
            assert tok[11:] == "" or tok[11:] not in out                          # only the 11-character prefix
            if tok:
                assert f"is {len(tok)} characters long" in out and "github_pat_..." in out
        assert _Api.seen and all(p == "/repos/amoufaq5/Crossengin-demo" for p, _ in _Api.seen)
        # a pasted control character is reported, and not echoed raw
        r = _bash([str(script), "check-token"], {**base, "GITHUB_TOKEN": "\x16" + GOOD})
        out = r.stdout + r.stderr
        assert "control characters" in out and "\x16" not in out and "?github_pat" in out
        # the token goes to the GitHub API only
        r = _bash([str(script), "check-token"], {**base, "GITHUB_TOKEN": GOOD, "UCM_GITHUB_API": "https://evil.example"})
        assert r.returncode == 2 and "sent nowhere else" in r.stderr
        n = len(_Api.seen)
        r = _bash([str(script), "check-token", "--dry-run"], {**base, "GITHUB_TOKEN": GOOD})
        assert r.returncode == 0 and "would ask" in r.stdout and len(_Api.seen) == n
    finally:
        srv.shutdown()
        srv.server_close()                                                    # nothing listens any more
    # no internet: nothing listens on the port any more
    r = _bash([str(script), "check-token"], {**base, "GITHUB_TOKEN": GOOD})
    assert r.returncode == 2 and "could not reach GitHub" in r.stderr


# ------------------------------------------------------------------ which Python runs the budget CLI
@needs_tools
def test_budget_cli_uses_the_venv_python_so_plan_works_without_numpy_in_the_system_python(tmp_path: Path):
    """Ubuntu's python3 has no numpy; only the venv that setup builds has it. The ledger (standard library only)
    must run with the system python3 before the venv exists, and plan (which reaches numpy through ucm.tune)
    must run with the venv's Python. Here 'python3' on PATH is the test interpreter started with -S (no
    site-packages, so no numpy), like the owner's PC; a stand-in nvidia-smi names the GPU."""
    import json as _json
    import sys

    from test_amendment1 import FAST, _probe

    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "python3").write_text(f'#!/bin/sh\nexec {sys.executable} -S "$@"\n')
    (bin_ / "nvidia-smi").write_text('#!/bin/sh\necho "NVIDIA GeForce RTX 2060 SUPER"\n')
    for f in ("python3", "nvidia-smi"):
        (bin_ / f).chmod(0o755)
    import os
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path), "UCM_WORKSPACE": str(tmp_path / "ws")}
    assert subprocess.run(["python3", "-c", "import numpy"], env={**os.environ, **env},
                          capture_output=True).returncode != 0          # the stand-in system python3 has no numpy
    root = tmp_path / "ws" / "s1"
    unified = root / "Crossengin-demo" / "unified"
    unified.mkdir(parents=True)
    (unified / "ucm").symlink_to(UNIFIED / "ucm")
    probe = root / "probes" / "dev-probe-nvidia-geforce-rtx-2060-super" / "probe.json"
    probe.parent.mkdir(parents=True)
    probe.write_text(_json.dumps(_probe("NVIDIA GeForce RTX 2060 SUPER", FAST)))
    script = UNIFIED / "scripts" / "local_s1.sh"

    # no venv yet: the ledger runs with the system python3 (as at the start of setup)
    r = _bash([str(script), "status", "--usd-per-hour", "0.075"], env)
    assert r.returncode == 0, r.stderr
    assert "numpy" not in r.stderr

    # without the venv, plan cannot import numpy (the bug the owner's setup tests found) ...
    r = _bash([str(script), "plan"], env)
    assert r.returncode != 0 and "No module named 'numpy'" in r.stderr
    # ... with the venv that setup builds, plan runs with the venv's Python
    venv_py = root / "venv-cu128" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.symlink_to(sys.executable)
    r = _bash([str(script), "plan"], env)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "chosen: NVIDIA GeForce RTX 2060 SUPER at 0.075 USD/h" in r.stdout
    assert (root / "plan.json").exists()
