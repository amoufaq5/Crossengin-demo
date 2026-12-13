<#
.SYNOPSIS
  S1 learning-rule study on a CUDA GPU under Windows (e.g. RTX 2060 Super, fp16). Idempotent and
  resumable: rerun the same command after an interruption and it continues where it stopped.

.DESCRIPTION
  Steps: venv -> torch (CUDA wheel from download.pytorch.org) + numpy pyarrow pyyaml pytest -> test
  suite -> data (python -m ucm.data.prepare; full set for the study, --small for dev) ->
  python -m ucm.experiments_s1 (fp16 autocast, never bf16) -> prints where the results are.
  No secrets are read or written. Downloads use the tools' own default clients.
  The venv remembers the wheel index and torch spec it was set up with (.ucm-s1-torch-index); a
  different -CudaTag / -TorchIndex / -TorchSpec reinstalls torch from the new index. A venv whose
  pip does not work (failed or interrupted creation) is recreated. A relative -Venv or -Data is
  relative to the directory the script is run from.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File unified\scripts\run_s1_gpu.ps1
  # the registered study (needs experiments\s1\FREEZE.md and a clean git tree)

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File unified\scripts\run_s1_gpu.ps1 -Mode dev
  # dev/smoke check of the GPU pipeline (smoke preset, small data, dev seeds 900-902; not study)
#>
param(
  [ValidateSet("study", "dev")][string]$Mode = "study",
  [string]$Python = "python",                                   # Python 3.11+ used to create the venv
  [string]$Venv = "$env:USERPROFILE\.venvs\ucm-s1",             # outside the repository (clean git tree);
                                                                # a relative path is relative to the caller's directory
  [string]$CudaTag = "cu126",                                   # cu121, cu124, cu126, cu128, ...
  [string]$TorchIndex = "",                                     # default https://download.pytorch.org/whl/<CudaTag>
  [string]$TorchSpec = "torch",                                 # e.g. "torch==2.5.1"
  [string]$Data = "",                                           # default data_cache\s1 (dev: data_cache\dev) under
                                                                # unified\; a given path is relative to the caller's directory
  [string]$Tag = "",                                            # default study1 (dev: gpu)
  [switch]$SkipTests
)
$ErrorActionPreference = "Stop"

function Say([string]$msg) { Write-Host "[run_s1_gpu $Mode] $msg" }
function Run([string]$exe, [string[]]$argv) {
  & $exe @argv
  if ($LASTEXITCODE -ne 0) { throw "command exited with code ${LASTEXITCODE}: $exe $($argv -join ' ')" }
}
# Inline Python goes through a temp file: Windows PowerShell 5.1 does not escape quotes in native arguments.
function RunPy([string]$py, [string]$code, [string[]]$rest = @()) {
  $tmp = Join-Path ([System.IO.Path]::GetTempPath()) "ucm_s1_$([guid]::NewGuid().ToString('N')).py"
  Set-Content -Path $tmp -Value $code -Encoding ASCII
  try { Run $py (@($tmp) + $rest) } finally { Remove-Item $tmp -ErrorAction SilentlyContinue }
}

$Unified = Split-Path -Parent $PSScriptRoot
# a relative -Venv or -Data is relative to the caller's directory (resolved before Set-Location below)
$Venv = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Venv)
if ($Data) { $Data = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Data) }
if (-not $TorchIndex) { $TorchIndex = "https://download.pytorch.org/whl/$CudaTag" }
if ($Mode -eq "study") {
  if (-not $Data) { $Data = "data_cache\s1" }
  if (-not $Tag) { $Tag = "study1" }
  $Out = "experiments\s1\results\$Tag"
} else {
  if (-not $Data) { $Data = "data_cache\dev" }
  if (-not $Tag) { $Tag = "gpu" }
  $Out = "runs\dev-s1-$Tag"
}
Set-Location $Unified

# 1. virtual environment (created once; a venv without a working pip, e.g. after a failed or
#    interrupted "python -m venv", is recreated)
$Py = Join-Path $Venv "Scripts\python.exe"
function PipWorks {
  if (-not (Test-Path $Py)) { return $false }
  $old = $ErrorActionPreference
  $ErrorActionPreference = "Continue"            # native stderr must not become a terminating error here
  try { & $Py -m pip --version *> $null; return ($LASTEXITCODE -eq 0) }
  catch { return $false }
  finally { $ErrorActionPreference = $old }
}
if (-not (PipWorks)) {
  try { RunPy $Python "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" }
  catch { throw "Python 3.11 or newer is needed (-Python $Python)" }
  if ((Test-Path $Venv) -and -not (Test-Path (Join-Path $Venv "pyvenv.cfg")) -and
      (Get-ChildItem -Force $Venv | Select-Object -First 1)) {
    throw "$Venv exists and is not a venv; pass -Venv with a new directory"
  }
  Say "creating venv $Venv"
  try { Run $Python @("-m", "venv", "--clear", $Venv) }
  catch { throw "creating the venv failed ($_). Repair the Python installation, then rerun (the script recreates the venv)" }
  if (-not (PipWorks)) { throw "the new venv $Venv has no pip; repair the Python installation (ensurepip) and rerun" }
}

# 2. packages. The venv is pinned to one wheel index and torch spec (written to $Pin after a
#    successful install); a different one reinstalls torch from the new index (--force-reinstall,
#    since pip otherwise keeps an installed torch build whatever the index), then its dependencies.
$Pin = Join-Path $Venv ".ucm-s1-torch-index"
$Want = "$TorchIndex $TorchSpec"
$Have = ""
if (Test-Path $Pin) { $Have = ("" + (Get-Content -Raw $Pin)).Trim() }
if ($Have -ne $Want) {
  if ($Have) { Say "venv was set up with '$Have'; reinstalling torch for '$Want'" }
  Say "installing $TorchSpec from $TorchIndex, then numpy pyarrow pyyaml pytest"
  Remove-Item $Pin -ErrorAction SilentlyContinue
  Run $Py @("-m", "pip", "install", "--upgrade", "pip")
  Run $Py @("-m", "pip", "install", "--force-reinstall", "--no-deps", "--index-url", $TorchIndex, $TorchSpec)
  Run $Py @("-m", "pip", "install", "--index-url", $TorchIndex, $TorchSpec)
  Run $Py @("-m", "pip", "install", "numpy", "pyarrow", "pyyaml", "pytest")
  Set-Content -Path $Pin -Value $Want -Encoding ASCII
} else {
  Say "packages already installed in $Venv ($Want)"
}
$check = @'
import sys, torch
if not torch.cuda.is_available():
    print("CUDA is not available to torch %s (built for CUDA %s). Check the NVIDIA driver (nvidia-smi shows the "
          "highest CUDA version it supports) and rerun with a wheel tag it supports, e.g. -CudaTag cu118: the "
          "script then reinstalls torch from that index. If that does not help, delete %s and rerun."
          % (torch.__version__, torch.version.cuda, sys.argv[1]), file=sys.stderr)
    sys.exit(3)
cap = torch.cuda.get_device_capability(0)
print("[run_s1_gpu] torch %s, CUDA %s, GPU %s (compute %d.%d); precision fp16 autocast (bf16 never used)"
      % (torch.__version__, torch.version.cuda, torch.cuda.get_device_name(0), cap[0], cap[1]))
'@
RunPy $Py $check @($Venv)

# 3. test suite (CPU, a few minutes)
if (-not $SkipTests) {
  Say "running the test suite"
  Run $Py @("-m", "pytest", "-q", "tests")
}

# 4. data (cached: a finished data directory is reused)
if (Test-Path (Join-Path $Data "manifest.json")) {
  Say "data already prepared in $Data"
} elseif ($Mode -eq "study") {
  Say "preparing the full Stage 1 data set in $Data (downloads once, then cached)"
  Run $Py @("-m", "ucm.data.prepare", "--out", $Data)
} else {
  Say "preparing the small dev data set in $Data"
  Run $Py @("-m", "ucm.data.prepare", "--out", $Data, "--small")
}
$dataCheck = @'
import json, sys
man = json.load(open(sys.argv[1] + "/manifest.json"))
small = bool(man.get("small"))
leak = (man.get("steps") or {}).get("leakage_ok", man.get("leakage_ok"))
print("[run_s1_gpu] data: small=%s leakage_ok=%s" % (small, leak))
if sys.argv[2] == "study" and small:
    sys.exit("the study needs the full data set (small: false); remove %s or pass -Data" % sys.argv[1])
'@
RunPy $Py $dataCheck @($Data, $Mode)

# 5. the comparison (resumable: finished arm/seed pairs are skipped)
if ($Mode -eq "study") {
  if (-not (Test-Path "experiments\s1\FREEZE.md")) {
    Say "experiments\s1\FREEZE.md is missing: tune on dev seeds, commit FREEZE.md (PREREG.md section 9), then rerun"
    exit 4
  }
  $harness = @("-m", "ucm.experiments_s1", "--config", "s1", "--study", "--data", $Data, "--out", $Out,
            "--arms", "A,B,C,D", "--seeds", "101,102,103", "--device", "cuda", "--amp")
} else {
  $harness = @("-m", "ucm.experiments_s1", "--config", "smoke", "--data", $Data, "--out", $Out,
            "--arms", "A,B,C,D", "--seeds", "900,901,902", "--device", "cuda", "--amp")
}
Say "python $($harness -join ' ')"
& $Py @harness
$rc = $LASTEXITCODE
$full = Join-Path $Unified $Out
if ($rc -eq 0) {
  Say "done. Results: $full (results.tsv, stats.tsv, gates.tsv, compute.tsv, decision.json, manifest.json)"
} elseif ($rc -eq 130) {
  Say "interrupted; rerun the same command to resume. Partial results: $full"
} else {
  Say "the harness stopped with exit code $rc (see the message above). Output so far: $full"
}
exit $rc
