# tools/windows/build-windows.ps1 -- build the ANetBBS Windows installer.
#
#   powershell -ExecutionPolicy Bypass -File tools\windows\build-windows.ps1 -Tarball ANetBBS-v1.2.3.tar.gz
#   powershell -ExecutionPolicy Bypass -File tools\windows\build-windows.ps1 -SourceDir C:\src\anetbbs   (test builds)
#
# The installer ships exactly the files of the Linux release tarball (built by
# build-release.sh from one clean commit) and nothing else: no Python, no
# libraries. This script picks the newest Python 3.14, Node.js LTS, DOSBox-X
# and ClamAV (plus SEXYZ 3.5 and Microsoft's Visual C++ runtime), downloads
# each, checks it against its publisher's hash or signature, and writes their
# URLs, versions and SHA-256 into runtime-pins.iss. The installer downloads
# exactly those files at install time and refuses any that differ; Setup
# itself does the downloading, then runs anetbbs\winsvc\runtime_install.py
# (Python's libraries come from PyPI through pip, as on Linux).
#
# -CheckRuntime installs those same downloads into a scratch copy of the
# stage with runtime_install.py and checks that ANetBBS imports, as CI does.
#
# Optional Authenticode signing: set ANETBBS_SIGN_PFX (path to a .pfx code-
# signing certificate) and ANETBBS_SIGN_PASSWORD, or ANETBBS_SIGN_THUMBPRINT
# for a certificate already in the Windows certificate store. Without them
# the installer is built unsigned and Windows SmartScreen will warn users.
param(
    [string]$Tarball,
    [string]$SourceDir,
    [string]$OutDir = (Join-Path (Get-Location) 'build\windows'),
    [switch]$CheckRuntime,
    [switch]$NoInstaller
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Step($msg) { Write-Host "==> $msg" }

if (-not $Tarball -and -not $SourceDir) { throw 'Give -Tarball (a release) or -SourceDir (a test build).' }
$OutDir = [IO.Path]::GetFullPath($OutDir)
$work = Join-Path $OutDir 'work'
$stage = Join-Path $OutDir 'stage\ANetBBS'
New-Item -ItemType Directory -Force $OutDir | Out-Null
foreach ($d in $work, (Join-Path $OutDir 'stage')) { if (Test-Path $d) { Remove-Item -Recurse -Force $d } }
New-Item -ItemType Directory -Force $work, $stage | Out-Null

# 1. The release files.
if ($Tarball) {
    Step "Unpacking $Tarball"
    tar -xzf $Tarball -C $work
    if ($LASTEXITCODE) { throw 'tar failed' }
    $top = @(Get-ChildItem $work -Directory)
    if ($top.Count -ne 1) { throw 'expected one top-level folder in the tarball' }
    $src = $top[0].FullName
} else {
    $src = (Resolve-Path $SourceDir).Path
}
Step "Copying the program files"
# Never ship local state: settings, databases, logs, door trees, caches.
$exclude = @('.env', '*.db', '*.db-wal', '*.db-shm', '*.log', '*.log.*', '__pycache__', '*.pyc', '.git')
# Also left out: a runtime from an earlier test install, and the bundled
# doors' Linux, FreeBSD and macOS builds (ANetSIMS has no Windows build
# and isn't shipped).
$exclude += @('anetdraw-x64', 'anetdraw-arm64', 'anetdraw-freebsd-x64', 'anetdraw-macos')
$skipDirs = @('data', 'doors', 'logs', 'venv', 'build', 'python', 'node', 'dosbox-x', 'vendor\games\anetsims') | ForEach-Object { Join-Path $src $_ }
robocopy $src $stage /E /NFL /NDL /NJH /NJS /NP /XD @skipDirs __pycache__ .git /XF $exclude | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE)" }
# data\ is never shipped: a release has nothing in it (setup creates the
# folders), and in a working copy it holds that board's own users and mail.
# Build releases from the release tarball (-Tarball); -SourceDir copies any
# other untracked files in the folder too, so use it only for test builds.
$version = (Get-Content (Join-Path $stage 'VERSION') -Raw).Trim().TrimStart('v')
Step "Version $version"

# 2. Pick and check the runtime downloads; pin them for the installer.
. (Join-Path $PSScriptRoot 'runtime-pins.ps1')
$downloads = Join-Path $OutDir 'downloads'
$pins = Get-RuntimePins -Downloads $downloads
$pinsFile = Join-Path $work 'runtime-pins.iss'
Write-RuntimePins $pins $pinsFile
foreach ($k in 'Python', 'Node', 'DosBox', 'Sexyz', 'ClamAV', 'VcRedist') { Step ("{0,-9} {1}  {2}" -f $k, $pins[$k].Version, $pins[$k].Sha256) }

# 3. Optional: install those downloads into a scratch copy and check it loads.
if ($CheckRuntime) {
    $check = Join-Path $work 'runtime-check'
    Step 'Checking the runtime install (runtime_install.py)'
    robocopy $stage $check /E /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE)" }
    # What Setup does: unpack Python's package, run the helper on it.
    $unpack = Join-Path $check 'python.unpack'
    Expand-Archive $pins.Python.File $unpack -Force
    Move-Item (Join-Path $unpack 'tools') (Join-Path $check 'python')
    Remove-Item -Recurse -Force $unpack
    $helper = Join-Path $check 'anetbbs\winsvc\runtime_install.py'
    & (Join-Path $check 'python\python.exe') -I $helper python --install-dir $check --requirements (Join-Path $check 'requirements.txt')
    if ($LASTEXITCODE) { throw "runtime_install.py python failed ($LASTEXITCODE)" }
    & (Join-Path $check 'python\python.exe') -I $helper tools --install-dir $check --node $pins.Node.File --dosbox $pins.DosBox.File --sexyz $pins.Sexyz.File --vcredist $pins.VcRedist.File --clamav $pins.ClamAV.File
    if ($LASTEXITCODE) { throw "runtime_install.py tools failed ($LASTEXITCODE)" }
    & (Join-Path $check 'python\python.exe') -c "import anetbbs.winsvc.tray, anetbbs.winsvc.scm, anetbbs.web_app, mrc; print('imports ok')"
    if ($LASTEXITCODE) { throw 'import check failed' }
    & (Join-Path $check 'node\node.exe') --version
    if ($LASTEXITCODE) { throw 'node check failed' }
    if (-not (Test-Path (Join-Path $check 'dosbox-x\dosbox-x.exe'))) { throw 'dosbox-x.exe missing' }
    # 'v' prints the version and exits; it fails if the VC++ runtime is missing.
    & (Join-Path $check 'sexyz\sexyz.exe') v
    if ($LASTEXITCODE) { throw 'sexyz check failed' }
    & (Join-Path $check 'clamav\clamscan.exe') --version
    if ($LASTEXITCODE) { throw 'clamscan check failed' }
}

# 4. Signing (optional).
function Sign-File($path) {
    $signtool = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" -ErrorAction SilentlyContinue | Sort-Object FullName | Select-Object -Last 1
    if (-not $signtool) { throw 'signtool.exe not found (install the Windows SDK)' }
    $signArgs = @('sign', '/fd', 'sha256', '/tr', 'http://timestamp.digicert.com', '/td', 'sha256')
    if ($env:ANETBBS_SIGN_THUMBPRINT) { $signArgs += @('/sha1', $env:ANETBBS_SIGN_THUMBPRINT) }
    else { $signArgs += @('/f', $env:ANETBBS_SIGN_PFX, '/p', $env:ANETBBS_SIGN_PASSWORD) }
    & $signtool.FullName @signArgs $path
    if ($LASTEXITCODE) { throw "signing $path failed" }
}
$signing = [bool]($env:ANETBBS_SIGN_THUMBPRINT -or $env:ANETBBS_SIGN_PFX)

if ($NoInstaller) { Step "Stage ready: $stage"; return }

# 5. The installer.
$iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw 'Inno Setup 6 (ISCC.exe) not found: https://jrsoftware.org/isdl.php' }
Step 'Building the installer'
& $iscc /Qp "/DAppVersion=$version" "/DStageDir=$stage" "/DOutDir=$OutDir" "/DPinsFile=$pinsFile" (Join-Path $PSScriptRoot 'installer.iss')
if ($LASTEXITCODE) { throw 'ISCC failed' }
$setup = Join-Path $OutDir "ANetBBS-v$version-win64-setup.exe"
if ($signing) { Step 'Signing'; Sign-File $setup } else { Write-Warning 'Not signed: set ANETBBS_SIGN_PFX or ANETBBS_SIGN_THUMBPRINT to sign.' }
$hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
Set-Content -Encoding ascii "$setup.sha256" "$hash  $(Split-Path $setup -Leaf)"
Step "Done: $setup"
Step "SHA-256 $hash"
