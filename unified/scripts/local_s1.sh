#!/usr/bin/env bash
# S1 learning-rule study on the owner's own NVIDIA GPU (Windows 11 + WSL2 Ubuntu, or Linux): PREREG.md
# Amendment 2; step-by-step guide: experiments/s1/LOCAL_WSL.md.
#
#   bash local_s1.sh <phase> [options]
#
# A thin wrapper: it runs runpod_s1.sh in local mode (UCM_LOCAL=1) with the workspace in the Linux home
# directory (UCM_WORKSPACE, default $HOME/ucm-s1). Same phases, options and resumability as runpod_s1.sh
# (bash local_s1.sh --help); the differences of local mode are listed there. In short, in order:
#
#   setup --ref BRANCH --usd-per-hour X   venv, GPU check, tests, data (X = electricity cost per hour)
#   probe                                 timing probe on this GPU (timing probe, not study; K2 retries)
#   probe --arms D                        re-time only arm D into that probe, keeping the other arms (Amendment 6)
#   plan                                  the plan of this machine: projected hours (no time or budget limit
#                                         on the local path, PREREG.md Amendment 4)
#   bench-read                            memory-read benchmark, exact vs fp16 pre-search (dev benchmark,
#                                         not study; Amendment 4)
#   tune, then push-tune                  tuning (dev/smoke, not study), pushed for the owner
#   setup, then study                     after the owner committed FREEZE.md (inside tmux)
#   status, push-results                  progress; the results to GitHub
#   check-gpu                             only the PyTorch-on-this-GPU check
#
# GITHUB_TOKEN is read only from the environment of this terminal (read -rs GITHUB_TOKEN; export GITHUB_TOKEN)
# and used only to push; it is never written to a file, a log or the git configuration.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export UCM_LOCAL=1
export UCM_WORKSPACE="${UCM_WORKSPACE:-$HOME/ucm-s1}"
exec bash "$HERE/runpod_s1.sh" "$@"
