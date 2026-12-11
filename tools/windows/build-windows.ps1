# tools/windows/build-windows.ps1 -- build the ANetBBS Windows installer.
#
#   powershell -ExecutionPolicy Bypass -File tools\windows\build-windows.ps1 -Tarball ANetBBS-v1.2.3.tar.gz
#   powershell -ExecutionPolicy Bypass -File tools\windows\build-windows.ps1 -SourceDir C:\src\anetbbs   (test builds)
#
# The installer ships exactly the files of the Linux release tarball (built by
# build-release.sh from one clean commit), plus python.org's official
# relocatable Python (the "python" NuGet package) with ANetBBS's requirements
# installed into it. Nothing is downloaded at install time.
#
# Optional Authenticode signing: set ANETBBS_SIGN_PFX (path to a .pfx code-
# signing certificate) and ANETBBS_SIGN_PASSWORD, or ANETBBS_SIGN_THUMBPRINT
# for a certificate already in the Windows certificate store. Without them
# the installer is built unsigned and Windows SmartScreen will warn users.
param(
    [string]$Tarball,
    [string]$SourceDir,
    [string]$OutDir = (Join-Path (Get-Location) 'build\windows'),
    [string]$PythonVersion = '3.12.10',
    # SHA-256 of python.$PythonVersion.nupkg from nuget.org; the build stops if it differs.
    [string]$PythonSha256 = '',
    [switch]$NoInstaller
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Step($msg) { Write-Host "==> $msg" }

if (-not $Tarball -and -not $SourceDir) { throw 'Give -Tarball (a release) or -SourceDir (a test build).' }
$OutDir = [IO.Path]::GetFullPath($OutDir)
$work = Join-Path $OutDir 'work'
$stage = Join-Path $OutDir 'stage\ANetBBS'
$cache = Join-Path $OutDir 'cache'
New-Item -ItemType Directory -Force $OutDir, $cache | Out-Null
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
robocopy $src $stage /E /NFL /NDL /NJH /NJS /NP /XD (Join-Path $src 'data') (Join-Path $src 'doors') (Join-Path $src 'logs') (Join-Path $src 'venv') (Join-Path $src 'build') __pycache__ .git /XF $exclude | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE)" }
# data\ is never shipped: a release has nothing in it (setup creates the
# folders), and in a working copy it holds that board's own users and mail.
# Build releases from the release tarball (-Tarball); -SourceDir copies any
# other untracked files in the folder too, so use it only for test builds.
$version = (Get-Content (Join-Path $stage 'VERSION') -Raw).Trim().TrimStart('v')
Step "Version $version"

# 2. Python.
$nupkg = Join-Path $cache "python.$PythonVersion.nupkg"
if (-not (Test-Path $nupkg)) {
    Step "Downloading Python $PythonVersion (python.org NuGet package)"
    Invoke-WebRequest -UseBasicParsing "https://api.nuget.org/v3-flatcontainer/python/$PythonVersion/python.$PythonVersion.nupkg" -OutFile $nupkg
}
$sha = (Get-FileHash $nupkg -Algorithm SHA256).Hash.ToLower()
Step "python.$PythonVersion.nupkg SHA-256 $sha"
if ($PythonSha256 -and $sha -ne $PythonSha256.ToLower()) { throw "Python package hash mismatch: expected $PythonSha256" }
$pyzip = Join-Path $work 'python.zip'
Copy-Item $nupkg $pyzip
Expand-Archive $pyzip (Join-Path $work 'python') -Force
Move-Item (Join-Path $work 'python\tools') (Join-Path $stage 'python')
$py = Join-Path $stage 'python\python.exe'

Step 'Installing the requirements'
& $py -m pip install --disable-pip-version-check --no-warn-script-location --no-cache-dir --prefer-binary -r (Join-Path $stage 'requirements.txt')
if ($LASTEXITCODE) { throw 'pip install failed' }
# Make `python -m anetbbs...` work from anywhere: site-packages\..\..\.. is the install folder.
Set-Content -Encoding ascii (Join-Path $stage 'python\Lib\site-packages\anetbbs-install.pth') '..\..\..'
& $py -c "import anetbbs, mrc, eventlet, asyncssh, flask; print('imports ok:', anetbbs.__file__)"
if ($LASTEXITCODE) { throw 'import check failed' }
Get-ChildItem $stage -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force

# 3. Signing (optional).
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

# 4. The installer.
$iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw 'Inno Setup 6 (ISCC.exe) not found: https://jrsoftware.org/isdl.php' }
Step 'Building the installer'
& $iscc /Qp "/DAppVersion=$version" "/DStageDir=$stage" "/DOutDir=$OutDir" (Join-Path $PSScriptRoot 'installer.iss')
if ($LASTEXITCODE) { throw 'ISCC failed' }
$setup = Join-Path $OutDir "ANetBBS-v$version-win64-setup.exe"
if ($signing) { Step 'Signing'; Sign-File $setup } else { Write-Warning 'Not signed: set ANETBBS_SIGN_PFX or ANETBBS_SIGN_THUMBPRINT to sign.' }
$hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
Set-Content -Encoding ascii "$setup.sha256" "$hash  $(Split-Path $setup -Leaf)"
Step "Done: $setup"
Step "SHA-256 $hash"
