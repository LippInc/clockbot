# Create the dedicated WSL2 distro "clockbot-bed" (Ubuntu 24.04) with systemd on.
# Safe to run again: each step is skipped when it is already done.
#
# It only ever names the distro "clockbot-bed". It never touches other distros and never
# runs "wsl --shutdown", "wsl --update" or "wsl --unregister".
#
# Usage (Windows PowerShell):  powershell -ExecutionPolicy Bypass -File tools\hostbed\setup-wsl.ps1
param(
    [string]$Root = "C:\Users\marti\Dev\Clockbot\wsl"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$Distro  = "clockbot-bed"
$Release = "ubuntu-24.04.5-wsl-amd64.wsl"
$BaseUrl = "https://releases.ubuntu.com/noble"
$DlDir   = Join-Path $Root "dl"
$InstDir = Join-Path $Root $Distro
$Tar     = Join-Path $DlDir $Release
$Started = Get-Date

function Wsl-Root {
    # Run a command in the bed as root, return its output lines. Never throws on a non-zero exit.
    $out = & wsl.exe -d $Distro -u root -- @args 2>&1
    return ($out | ForEach-Object { "$_" -replace "`0", "" })
}

function Distro-Exists {
    $names = & wsl.exe -l -q 2>$null | ForEach-Object { ("$_" -replace "`0", "").Trim() }
    return ($names -contains $Distro)
}

New-Item -ItemType Directory -Force -Path $DlDir | Out-Null

if (Distro-Exists) {
    Write-Host "distro $Distro already exists: skipping download and import"
} else {
    # 1. Which sha256 does Ubuntu publish for this file, on the same site?
    $sums = (Invoke-WebRequest -UseBasicParsing "$BaseUrl/SHA256SUMS").Content
    if ($sums -is [byte[]]) { $sums = [System.Text.Encoding]::UTF8.GetString($sums) }
    $want = $null
    foreach ($line in ($sums -split "`n")) {
        # Ubuntu writes "hash *name" (binary mode); sha256sum's text mode writes "hash  name".
        if ($line -match "^([0-9a-f]{64})\s+\*?$([regex]::Escape($Release))\s*$") { $want = $Matches[1] }
    }
    if (-not $want) { throw "SHA256SUMS at $BaseUrl lists no line for $Release" }

    # 2. Download unless a file with the right hash is already there.
    $have = $null
    if (Test-Path $Tar) { $have = (Get-FileHash -Algorithm SHA256 $Tar).Hash.ToLower() }
    if ($have -ne $want) {
        Write-Host "downloading $Release"
        $part = "$Tar.part"
        Invoke-WebRequest -UseBasicParsing "$BaseUrl/$Release" -OutFile $part
        Move-Item -Force $part $Tar
        $have = (Get-FileHash -Algorithm SHA256 $Tar).Hash.ToLower()
    }
    if ($have -ne $want) {
        throw "sha256 mismatch for ${Release}: got $have, Ubuntu publishes $want. Not importing."
    }
    Write-Host "sha256 ok: $have"

    # 3. Import as a new WSL2 distro.
    New-Item -ItemType Directory -Force -Path $InstDir | Out-Null
    & wsl.exe --import $Distro $InstDir $Tar --version 2
    if ($LASTEXITCODE -ne 0) { throw "wsl --import failed with exit code $LASTEXITCODE" }
}

# 4. systemd on. Other wsl.conf settings are kept (comments in it are not); only add what is missing.
$conf = (Wsl-Root bash -c "cat /etc/wsl.conf 2>/dev/null; true") -join "`n"
if ($conf -match "(?ms)^\[boot\][^\[]*^\s*systemd\s*=\s*true\s*$") {
    Write-Host "wsl.conf already has systemd=true"
} else {
    Wsl-Root python3 -c "import configparser as c; p=c.ConfigParser(); p.read('/etc/wsl.conf'); p.has_section('boot') or p.add_section('boot'); p['boot']['systemd']='true'; p.write(open('/etc/wsl.conf','w'))" | Out-Null
    $conf = (Wsl-Root cat /etc/wsl.conf) -join "`n"
    if ($conf -notmatch "systemd\s*=\s*true") { throw "could not write systemd=true into /etc/wsl.conf" }
    Write-Host "wrote systemd=true into /etc/wsl.conf"
    # The setting is read only at start-up of the distro.
    & wsl.exe --terminate $Distro
}

# 5. Start it and wait for systemd to answer (running or degraded).
$state = ""
for ($i = 0; $i -lt 30; $i++) {
    $state = ((Wsl-Root systemctl is-system-running) | Select-Object -Last 1).Trim()
    if ($state -eq "running" -or $state -eq "degraded") { break }
    Start-Sleep -Seconds 2
}
if ($state -ne "running" -and $state -ne "degraded") {
    # systemd may have been off when the distro was last started: restart once.
    & wsl.exe --terminate $Distro
    Start-Sleep -Seconds 3
    for ($i = 0; $i -lt 30; $i++) {
        $state = ((Wsl-Root systemctl is-system-running) | Select-Object -Last 1).Trim()
        if ($state -eq "running" -or $state -eq "degraded") { break }
        Start-Sleep -Seconds 2
    }
}
if ($state -ne "running" -and $state -ne "degraded") {
    throw "systemctl is-system-running answered '$state' (wanted running or degraded)"
}

$ver  = ((Wsl-Root grep ^PRETTY_NAME= /etc/os-release) | Select-Object -Last 1) -replace '^PRETTY_NAME=', '' -replace '"', ''
$secs = [int]((Get-Date) - $Started).TotalSeconds
Write-Host "distro:  $Distro"
Write-Host "ubuntu:  $ver"
Write-Host "systemd: $state"
Write-Host "seconds: $secs"
