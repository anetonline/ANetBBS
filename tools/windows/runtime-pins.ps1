# tools/windows/runtime-pins.ps1 -- pick the runtime the Windows installer downloads.
#
# Dot-sourced by build-windows.ps1. Get-RuntimePins looks up the newest Python
# 3.14 (NuGet), Node.js LTS (nodejs.org), DOSBox-X and ClamAV (GitHub
# releases), takes SEXYZ 3.5 (synchro.net) and Microsoft's Visual C++ x86
# runtime, downloads each into -Downloads and checks it against what its
# publisher states: NuGet's SHA-512, nodejs.org's SHASUMS256.txt, GitHub's
# asset digest, SEXYZ's known SHA-256, Microsoft's Authenticode signature.
# Write-RuntimePins writes the URL, version and SHA-256 of each into an
# Inno Setup include; the installer downloads exactly those files and Setup
# refuses any that differ. This runs at build time only: the installer
# itself runs no PowerShell.

# The Python series ANetBBS is tested on for Windows. Raise it only after the
# Windows tests pass on the new series.
$PythonSeries = '3.14'
# Raise these together when Synchronet releases a new archive.
$SexyzVersion = '3.5'
$SexyzUrl = 'https://synchro.net/Synchronet/sexyz35.zip'
$SexyzSha256 = '1b354683b7344cfa679ac83260be0e9207113b3725f264e5e80317e2d94b6f44'

[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Get-PinJson($url) {
    $h = @{ 'User-Agent' = 'ANetBBS-build' }
    if ($url -like 'https://api.github.com/*' -and $env:GITHUB_TOKEN) { $h['Authorization'] = "Bearer $env:GITHUB_TOKEN" }
    Invoke-RestMethod -UseBasicParsing -Uri $url -Headers $h
}

function Get-PinFile($url, $path) {
    if (Test-Path $path) { return }   # checked again by the caller either way
    $tmp = "$path.part"
    $old = $ProgressPreference; $ProgressPreference = 'SilentlyContinue'
    try { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $tmp -Headers @{ 'User-Agent' = 'ANetBBS-build' } }
    finally { $ProgressPreference = $old }
    Move-Item -Force $tmp $path
}

function Assert-PinHash($path, $algorithm, $expectedHex, $what) {
    $actual = (Get-FileHash $path -Algorithm $algorithm).Hash.ToLower()
    if ($actual -ne $expectedHex.ToLower()) {
        Remove-Item -Force $path
        throw "$what failed its $algorithm check (expected $expectedHex, got $actual)"
    }
}

function New-Pin($version, $url, $file) {
    [pscustomobject]@{ Version = $version; Url = $url; File = $file; Sha256 = (Get-FileHash $file -Algorithm SHA256).Hash.ToLower() }
}

# aka.ms links move to each new build: follow them to the versioned file.
function Resolve-Redirects($url) {
    for ($i = 0; $i -lt 5; $i++) {
        $req = [Net.HttpWebRequest]::Create($url)
        $req.Method = 'HEAD'; $req.AllowAutoRedirect = $false; $req.UserAgent = 'ANetBBS-build'
        $resp = $req.GetResponse()
        try {
            $code = [int]$resp.StatusCode
            if ($code -ge 300 -and $code -lt 400) { $url = [Uri]::new([Uri]$url, $resp.Headers['Location']).AbsoluteUri } else { return $url }
        } finally { $resp.Close() }
    }
    throw "too many redirects for $url"
}

function Get-GitHubPin($repo, $pattern, $what, $dir) {
    $rel = Get-PinJson "https://api.github.com/repos/$repo/releases/latest"
    $asset = $rel.assets | Where-Object { $_.name -match $pattern } | Select-Object -First 1
    if (-not $asset) { throw "$what $($rel.tag_name) has no asset matching $pattern" }
    if (-not ($asset.PSObject.Properties.Name -contains 'digest') -or $asset.digest -notmatch '^sha256:([0-9a-f]{64})$') {
        throw "GitHub lists no SHA-256 digest for $($asset.name)"
    }
    $digest = $Matches[1]
    $file = Join-Path $dir $asset.name
    Get-PinFile $asset.browser_download_url $file
    Assert-PinHash $file SHA256 $digest "$what $($rel.tag_name)"
    New-Pin ($rel.tag_name -replace '^(dosbox-x-v|clamav-|v)', '') $asset.browser_download_url $file
}

function Get-RuntimePins([string]$Downloads) {
    New-Item -ItemType Directory -Force $Downloads | Out-Null
    $pins = @{}

    # Python: NuGet's package, checked against NuGet's SHA-512.
    $pattern = '^' + [regex]::Escape($PythonSeries) + '\.(\d+)$'
    $versions = @((Get-PinJson 'https://api.nuget.org/v3-flatcontainer/python/index.json').versions | Where-Object { $_ -match $pattern })
    if (-not $versions) { throw "NuGet lists no Python $PythonSeries release" }
    $pyver = $versions | Sort-Object { [int]($_ -replace $pattern, '$1') } | Select-Object -Last 1
    $entry = Get-PinJson (Get-PinJson "https://api.nuget.org/v3/registration5-semver1/python/$pyver.json").catalogEntry
    if ($entry.packageHashAlgorithm -ne 'SHA512') { throw "unexpected NuGet hash algorithm $($entry.packageHashAlgorithm)" }
    $pyhash = ([BitConverter]::ToString([Convert]::FromBase64String($entry.packageHash)) -replace '-', '')
    $url = "https://api.nuget.org/v3-flatcontainer/python/$pyver/python.$pyver.nupkg"
    $file = Join-Path $Downloads "python.$pyver.zip"
    Get-PinFile $url $file
    Assert-PinHash $file SHA512 $pyhash "Python $pyver"
    $pins.Python = New-Pin $pyver $url $file

    # Node.js: the newest LTS, checked against nodejs.org's SHASUMS256.txt.
    $rel = (Get-PinJson 'https://nodejs.org/dist/index.json') | Where-Object { $_.lts -and ($_.files -contains 'win-x64-zip') } | Select-Object -First 1
    if (-not $rel) { throw 'nodejs.org lists no LTS release for Windows x64' }
    $nv = $rel.version
    $name = "node-$nv-win-x64.zip"
    $sums = (Invoke-WebRequest -UseBasicParsing "https://nodejs.org/dist/$nv/SHASUMS256.txt").Content -split "`n"
    $line = $sums | Where-Object { $_ -match ('\s' + [regex]::Escape($name) + '\s*$') } | Select-Object -First 1
    if (-not $line) { throw "SHASUMS256.txt for Node.js $nv does not list $name" }
    $url = "https://nodejs.org/dist/$nv/$name"
    $file = Join-Path $Downloads $name
    Get-PinFile $url $file
    Assert-PinHash $file SHA256 ($line -split '\s+')[0] "Node.js $nv"
    $pins.Node = New-Pin $nv $url $file

    # DOSBox-X and ClamAV: GitHub releases, checked against GitHub's digest.
    $pins.DosBox = Get-GitHubPin 'joncampbell123/dosbox-x' '^dosbox-x-vsbuild-win64-.*-portable\.zip$' 'DOSBox-X' $Downloads
    $pins.ClamAV = Get-GitHubPin 'Cisco-Talos/clamav' '^clamav-[0-9.]+\.win\.x64\.zip$' 'ClamAV' $Downloads

    # SEXYZ: its publisher lists no checksum; the one this script expects.
    $file = Join-Path $Downloads "sexyz$($SexyzVersion -replace '\.', '').zip"
    Get-PinFile $SexyzUrl $file
    Assert-PinHash $file SHA256 $SexyzSha256 "SEXYZ $SexyzVersion"
    $pins.Sexyz = New-Pin $SexyzVersion $SexyzUrl $file

    # Visual C++ runtime (x86) for SEXYZ: signed by Microsoft.
    $url = Resolve-Redirects 'https://aka.ms/vs/17/release/vc_redist.x86.exe'
    $file = Join-Path $Downloads ('vc_redist.x86.' + (($url -split '/')[-2]).Substring(0, 12) + '.exe')
    Get-PinFile $url $file
    $sig = Get-AuthenticodeSignature $file
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') {
        Remove-Item -Force $file
        throw "the Visual C++ runtime download is not signed by Microsoft ($($sig.Status))"
    }
    $pins.VcRedist = New-Pin ((Get-Item $file).VersionInfo.ProductVersion) $url $file
    return $pins
}

function Write-RuntimePins($pins, [string]$Path) {
    $lines = @('; Written by tools/windows/runtime-pins.ps1 at build time; do not edit.')
    foreach ($k in 'Python', 'Node', 'DosBox', 'Sexyz', 'ClamAV', 'VcRedist') {
        $p = $pins[$k]
        foreach ($v in $p.Version, $p.Url, $p.Sha256) {
            if ($v -match '["\r\n]') { throw "unexpected character in the $k pin: $v" }
        }
        $lines += "#define ${k}Version `"$($p.Version)`""
        $lines += "#define ${k}Url `"$($p.Url)`""
        $lines += "#define ${k}Sha256 `"$($p.Sha256)`""
    }
    Set-Content -Encoding ascii $Path $lines
}
