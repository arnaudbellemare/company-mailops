$ErrorActionPreference = "Stop"
$ScriptPath = $MyInvocation.MyCommand.Path
$ScriptDir = if ($ScriptPath) { Split-Path -Parent $ScriptPath } else { (Get-Location).Path }
$PyLauncher = Get-Command py -ErrorAction SilentlyContinue
$SourceInstaller = Join-Path $ScriptDir "install.py"
$SourceProject = Join-Path $ScriptDir "pyproject.toml"
if ((Test-Path $SourceInstaller) -and (Test-Path $SourceProject)) {
  if ($PyLauncher) {
    & py -3 $SourceInstaller @args
  } else {
    & python $SourceInstaller @args
  }
  exit $LASTEXITCODE
}

if ($env:MAILOPS_HOME) {
  $DataHome = $env:MAILOPS_HOME
} elseif ($env:LOCALAPPDATA) {
  $DataHome = Join-Path $env:LOCALAPPDATA "CompanyMailOps"
} elseif ($env:APPDATA) {
  $DataHome = Join-Path $env:APPDATA "CompanyMailOps"
} else {
  $DataHome = Join-Path $HOME "CompanyMailOps"
}
$Runtime = Join-Path $DataHome "runtime"
if ($PyLauncher) {
  & py -3 -m venv $Runtime
} else {
  & python -m venv $Runtime
}
$RuntimePython = Join-Path $Runtime "Scripts\python.exe"
$Package = if ($env:MAILOPS_PACKAGE) { $env:MAILOPS_PACKAGE } else { "velora-mailops" }
& $RuntimePython -m pip install --upgrade $Package
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $RuntimePython -m velora_mailops.installation install @args
exit $LASTEXITCODE
