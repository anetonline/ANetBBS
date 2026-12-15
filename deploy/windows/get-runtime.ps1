# deploy/windows/get-runtime.ps1 -- download what ANetBBS runs on, on Windows.
#
# The installer carries only ANetBBS itself. This script, run by setup (and by
# the CI build), fetches the newest release of each runtime from its publisher
# and checks it against the hash that publisher lists:
#
#   Python      python.org's relocatable build (NuGet package "python"),
#               newest patch of $PythonSeries; SHA-512 from NuGet's catalog
#   libraries   requirements.txt from PyPI (pip checks PyPI's hashes)
#   Node.js     newest LTS from nodejs.org (Synchronet JS doors); SHA-256 from
#               the release's SHASUMS256.txt
#   DOSBox-X    newest release from GitHub (DOS doors, optional); SHA-256 from
#               GitHub's asset digest
#   SEXYZ       Synchronet's ZMODEM/YMODEM/XMODEM program (terminal file
#               transfers, optional) from synchro.net. Synchronet publishes no
#               checksum, so the SHA-256 of the exact version is pinned below.
#               It is a 32-bit program and needs Microsoft's x86 Visual C++
#               runtime; if Windows lacks it, Microsoft's redistributable is
#               downloaded, its Microsoft signature checked, and installed.
#
# Each runtime goes into <dir>.new first and replaces <dir> only once it is
# complete, so a failed download leaves an existing install as it was.
#
# Exit codes: 0 all done; 1 Python or its libraries failed (setup stops);
# 2 Python is ready but Node.js, DOSBox-X or SEXYZ failed (the BBS still runs).
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File get-runtime.ps1 -InstallDir C:\ANetBBS -Requirements requirements.txt [-Node] [-DosBox] [-Sexyz]
param(
    [Parameter(Mandatory = $true)][string]$InstallDir,
    [Parameter(Mandatory = $true)][string]$Requirements,
    [switch]$Node,
    [switch]$DosBox,
    [switch]$Sexyz,
    # The Python series ANetBBS is tested on for Windows. Raise it only after
    # the Windows tests pass on the new series.
    [string]$PythonSeries = '3.14',
    [string]$StatusFile = '',
    [string]$LogFile = ''
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with a progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$InstallDir = [IO.Path]::GetFullPath($InstallDir)
$Requirements = [IO.Path]::GetFullPath($Requirements)
$work = Join-Path ([IO.Path]::GetTempPath()) ("anetbbs-runtime-" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force $work, $InstallDir | Out-Null

function Say($msg) {
    $line = "{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $msg
    Write-Host $line
    if ($LogFile) { Add-Content -Encoding utf8 $LogFile $line }
    if ($StatusFile) { Set-Content -Encoding utf8 $StatusFile $msg }
}

function Get-Json($url) { Invoke-RestMethod -UseBasicParsing -Uri $url -Headers @{ 'User-Agent' = 'ANetBBS-setup' } }

function Get-File($url, $path) {
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $path -Headers @{ 'User-Agent' = 'ANetBBS-setup' }
}

function Assert-Hash($path, $algorithm, $expectedHex, $what) {
    $actual = (Get-FileHash $path -Algorithm $algorithm).Hash.ToLower()
    if ($actual -ne $expectedHex.ToLower()) {
        throw "$what failed its $algorithm check (expected $expectedHex, got $actual). Not installing it."
    }
}

function Stop-Runtime($dir) {
    # The tray app and any leftover program from this runtime keep its files
    # open; the service itself is stopped before this script runs.
    $prefix = (Join-Path $InstallDir $dir).TrimEnd('\') + '\'
    Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) } |
        ForEach-Object { Say "Closing $($_.Name) (pid $($_.ProcessId))"; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 500
}

function Swap-In($dir) {
    # <dir>.new is complete: put it in place of <dir>.
    $final = Join-Path $InstallDir $dir
    $new = "$final.new"
    $old = "$final.old"
    if (Test-Path $old) { Remove-Item -Recurse -Force $old }
    if (Test-Path $final) {
        Stop-Runtime $dir
        Rename-Item $final (Split-Path $old -Leaf)
    }
    try { Rename-Item $new (Split-Path $final -Leaf) }
    catch { if (Test-Path $old) { Rename-Item $old (Split-Path $final -Leaf) }; throw }
    if (Test-Path $old) { Remove-Item -Recurse -Force $old -ErrorAction SilentlyContinue }
}

function Clear-New($dir) {
    $new = Join-Path $InstallDir "$dir.new"
    if (Test-Path $new) { Remove-Item -Recurse -Force $new }
    return $new
}

try {
    # ── Python ─────────────────────────────────────────────────────────────
    Say "Looking up the newest Python $PythonSeries"
    $pattern = '^' + [regex]::Escape($PythonSeries) + '\.(\d+)$'
    $versions = @((Get-Json 'https://api.nuget.org/v3-flatcontainer/python/index.json').versions | Where-Object { $_ -match $pattern })
    if (-not $versions) { throw "NuGet lists no Python $PythonSeries release" }
    $pyver = $versions | Sort-Object { [int]($_ -replace $pattern, '$1') } | Select-Object -Last 1
    $entry = Get-Json (Get-Json "https://api.nuget.org/v3/registration5-semver1/python/$pyver.json").catalogEntry
    if ($entry.packageHashAlgorithm -ne 'SHA512') { throw "unexpected NuGet hash algorithm $($entry.packageHashAlgorithm)" }
    $pyhash = ([BitConverter]::ToString([Convert]::FromBase64String($entry.packageHash)) -replace '-', '')
    Say "Downloading Python $pyver"
    $nupkg = Join-Path $work "python.$pyver.zip"
    Get-File "https://api.nuget.org/v3-flatcontainer/python/$pyver/python.$pyver.nupkg" $nupkg
    Assert-Hash $nupkg SHA512 $pyhash "Python $pyver"
    $new = Clear-New 'python'
    Expand-Archive $nupkg (Join-Path $work 'python') -Force
    Move-Item (Join-Path $work 'python\tools') $new
    $py = Join-Path $new 'python.exe'

    Say 'Installing the Python libraries ANetBBS uses (this takes a few minutes)'
    $pipLog = Join-Path $work 'pip.log'
    & $py -m pip install --disable-pip-version-check --no-warn-script-location --no-cache-dir --prefer-binary --upgrade pip setuptools wheel *>> $pipLog
    if ($LASTEXITCODE) { if ($LogFile) { Get-Content $pipLog | Add-Content $LogFile }; throw 'updating pip failed' }
    & $py -m pip install --disable-pip-version-check --no-warn-script-location --no-cache-dir --prefer-binary -r $Requirements *>> $pipLog
    if ($LASTEXITCODE) { if ($LogFile) { Get-Content $pipLog | Add-Content $LogFile }; throw 'installing the libraries failed' }
    if ($LogFile) { Get-Content $pipLog | Add-Content $LogFile }
    # `python -m anetbbs...` from anywhere: site-packages\..\..\.. is the install folder.
    Set-Content -Encoding ascii (Join-Path $new 'Lib\site-packages\anetbbs-install.pth') '..\..\..'
    & $py -c "import eventlet, asyncssh, flask, sqlalchemy; print('libraries ok')"
    if ($LASTEXITCODE) { throw 'the new Python cannot load its libraries' }
    Swap-In 'python'
    Say "Python $pyver ready"

    $warnings = @()
    # ── Node.js ────────────────────────────────────────────────────────────
    if ($Node) { try {
        Say 'Looking up the newest Node.js LTS'
        $rel = (Get-Json 'https://nodejs.org/dist/index.json') | Where-Object { $_.lts -and ($_.files -contains 'win-x64-zip') } | Select-Object -First 1
        if (-not $rel) { throw 'nodejs.org lists no LTS release for Windows x64' }
        $nv = $rel.version
        $name = "node-$nv-win-x64.zip"
        Say "Downloading Node.js $nv"
        $zip = Join-Path $work $name
        Get-File "https://nodejs.org/dist/$nv/$name" $zip
        $sums = (Invoke-WebRequest -UseBasicParsing "https://nodejs.org/dist/$nv/SHASUMS256.txt").Content -split "`n"
        $line = $sums | Where-Object { $_ -match ('\s' + [regex]::Escape($name) + '\s*$') } | Select-Object -First 1
        if (-not $line) { throw "SHASUMS256.txt for Node.js $nv does not list $name" }
        Assert-Hash $zip SHA256 ($line -split '\s+')[0] "Node.js $nv"
        $new = Clear-New 'node'
        Expand-Archive $zip (Join-Path $work 'node') -Force
        Move-Item (Join-Path $work "node\node-$nv-win-x64") $new
        Swap-In 'node'
        Say "Node.js $nv ready"
    } catch { $warnings += "Node.js: $($_.Exception.Message)"; Say "WARNING: Node.js not installed: $($_.Exception.Message)" } }

    # ── DOSBox-X ───────────────────────────────────────────────────────────
    if ($DosBox) { try {
        Say 'Looking up the newest DOSBox-X'
        $rel = Get-Json 'https://api.github.com/repos/joncampbell123/dosbox-x/releases/latest'
        $asset = $rel.assets | Where-Object { $_.name -match '^dosbox-x-vsbuild-win64-.*-portable\.zip$' } | Select-Object -First 1
        if (-not $asset) { throw "DOSBox-X $($rel.tag_name) has no 64-bit portable build" }
        if (-not ($asset.PSObject.Properties.Name -contains 'digest') -or $asset.digest -notmatch '^sha256:([0-9a-f]{64})$') {
            throw "GitHub lists no SHA-256 digest for $($asset.name)"
        }
        $digest = $Matches[1]
        Say "Downloading DOSBox-X $($rel.tag_name)"
        $zip = Join-Path $work $asset.name
        Get-File $asset.browser_download_url $zip
        Assert-Hash $zip SHA256 $digest "DOSBox-X $($rel.tag_name)"
        Expand-Archive $zip (Join-Path $work 'dosbox') -Force
        $exe = Get-ChildItem (Join-Path $work 'dosbox') -Recurse -Filter dosbox-x.exe | Where-Object { $_.FullName -match '\\x64\\' } | Select-Object -First 1
        if (-not $exe) { $exe = Get-ChildItem (Join-Path $work 'dosbox') -Recurse -Filter dosbox-x.exe | Select-Object -First 1 }
        if (-not $exe) { throw 'dosbox-x.exe not found in the download' }
        $new = Clear-New 'dosbox-x'
        Move-Item $exe.Directory.FullName $new
        Swap-In 'dosbox-x'
        Say "DOSBox-X $($rel.tag_name) ready"
    } catch { $warnings += "DOSBox-X: $($_.Exception.Message)"; Say "WARNING: DOSBox-X not installed: $($_.Exception.Message)" } }
    # ── SEXYZ ──────────────────────────────────────────────────────────────
    if ($Sexyz) { try {
        # Raise these together when Synchronet releases a new archive.
        $sexyzVersion = '3.5'
        $sexyzUrl = 'https://synchro.net/Synchronet/sexyz35.zip'
        $sexyzSha256 = '1b354683b7344cfa679ac83260be0e9207113b3725f264e5e80317e2d94b6f44'
        Say "Downloading SEXYZ $sexyzVersion"
        $zip = Join-Path $work 'sexyz.zip'
        Get-File $sexyzUrl $zip
        Assert-Hash $zip SHA256 $sexyzSha256 "SEXYZ $sexyzVersion"
        $new = Clear-New 'sexyz'
        Expand-Archive $zip $new -Force
        if (-not (Test-Path (Join-Path $new 'sexyz.exe'))) { throw 'sexyz.exe not found in the download' }

        $vcrt = Join-Path $env:SystemRoot 'SysWOW64\vcruntime140.dll'
        if (-not (Test-Path $vcrt)) {
            Say 'Downloading the Microsoft Visual C++ runtime (x86) that SEXYZ needs'
            $redist = Join-Path $work 'vc_redist.x86.exe'
            Get-File 'https://aka.ms/vs/17/release/vc_redist.x86.exe' $redist
            $sig = Get-AuthenticodeSignature $redist
            if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') {
                throw "the Visual C++ runtime download is not signed by Microsoft ($($sig.Status)). Not installing it."
            }
            $p = Start-Process $redist -ArgumentList '/install', '/quiet', '/norestart' -Wait -PassThru
            # 1638: a newer version is already installed; 3010: needs a restart.
            if ($p.ExitCode -notin 0, 1638, 3010) { throw "the Visual C++ runtime installer failed (exit $($p.ExitCode))" }
        }
        Swap-In 'sexyz'
        Say "SEXYZ $sexyzVersion ready"
    } catch { $warnings += "SEXYZ: $($_.Exception.Message)"; Say "WARNING: SEXYZ not installed: $($_.Exception.Message)" } }
    if ($warnings) {
        Say ("Not downloaded: " + ($warnings -join '; ') + ". The BBS runs without them; run Setup again later to retry.")
        exit 2
    }
    Say 'Done'
    exit 0
}
catch {
    Say "ERROR: $($_.Exception.Message)"
    foreach ($d in 'python', 'node', 'dosbox-x', 'sexyz') {
        $n = Join-Path $InstallDir "$d.new"
        if (Test-Path $n) { Remove-Item -Recurse -Force $n -ErrorAction SilentlyContinue }
    }
    exit 1
}
finally {
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}
