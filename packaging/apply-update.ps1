# apply-update.ps1 — installs a Krevon Player update (2026-11-30).
#
# Run as SYSTEM by the "Krevon Player Update" task (register-tasks.ps1),
# which the player starts after it has downloaded an update into
# %ProgramData%\Krevon\updates (krevon\windows_update.py). That folder is
# the user's, so nothing in it is trusted:
#
#   1. pending.json there carries the update's manifest and its signature;
#      the signature is checked here with Krevon's release key, read from
#      this folder in Program Files (administrators only);
#   2. the installer the manifest names is copied into this folder's
#      work\ and its size and SHA-256 checked against the signed manifest,
#      then run from there;
#   3. the player is waited for (it closes itself), then the installer runs
#      silently, then the player is started again in the signed-in user's
#      session ("Krevon Player Start" task).
#
# Whatever happens, the player is started again at the end, and every step
# is written to update.log beside this script.
#
# This runs as SYSTEM and the stage folder is the user's (release review
# 2026-12-04), so here it is only read, never written or deleted in: a
# junction or link there could point a SYSTEM write or delete at any file.
# Links in it are refused, the log lives in this admin-only folder, and the
# player clears the stage folder itself, as the user. Only a build newer
# than the one installed is installed: an older signed one is a downgrade.

$ErrorActionPreference = "Stop"
$Here  = $PSScriptRoot
$Stage = Join-Path $env:ProgramData "Krevon\updates"
$Work  = Join-Path $Here "work"
$Log   = Join-Path $Here "update.log"
$BuildJson = Join-Path (Split-Path -Parent $Here) "_internal\krevon\windows_build.json"

function Write-Log([string]$Message) {
    try { Add-Content -Path $Log -Value ("{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $Message) } catch { }
}

function Get-Unsigned32([byte[]]$Bytes) {
    # An ASN.1 INTEGER's bytes as exactly 32 (drop a leading zero, pad left).
    $b = $Bytes
    while ($b.Length -gt 32 -and $b[0] -eq 0) { $b = $b[1..($b.Length - 1)] }
    if ($b.Length -gt 32) { throw "signature number too long" }
    return ([byte[]](@(0) * (32 - $b.Length)) + $b)
}

function Test-ReleaseSignature([byte[]]$Data, [byte[]]$DerSignature, [string]$PemPath) {
    $pem = Get-Content -Path $PemPath -Raw
    $m = [regex]::Match($pem, "-----BEGIN PUBLIC KEY-----(.+?)-----END PUBLIC KEY-----", "Singleline")
    if (-not $m.Success) { throw "no public key in $PemPath" }
    $der = [Convert]::FromBase64String(($m.Groups[1].Value -replace "\s", ""))
    if ($der[$der.Length - 65] -ne 4) { throw "not an uncompressed P-256 key" }
    $xy = $der[($der.Length - 64)..($der.Length - 1)]
    # BCRYPT_ECCKEY_BLOB: "ECS1" (P-256 public), key length 32, then X and Y.
    $blob = [byte[]](0x45, 0x43, 0x53, 0x31, 0x20, 0x00, 0x00, 0x00) + [byte[]]$xy
    $key = [System.Security.Cryptography.CngKey]::Import($blob, [System.Security.Cryptography.CngKeyBlobFormat]::EccPublicBlob)
    $ecdsa = New-Object System.Security.Cryptography.ECDsaCng($key)
    # openssl writes DER: SEQUENCE { INTEGER r, INTEGER s }; .NET wants r||s.
    $s = $DerSignature
    if ($s[0] -ne 0x30 -or $s[1] -ne ($s.Length - 2)) { throw "bad signature" }
    $i = 2
    if ($s[$i] -ne 0x02) { throw "bad signature" }
    $lr = $s[$i + 1]; $r = $s[($i + 2)..($i + 1 + $lr)]; $i = $i + 2 + $lr
    if ($s[$i] -ne 0x02) { throw "bad signature" }
    $ls = $s[$i + 1]; $sv = $s[($i + 2)..($i + 1 + $ls)]
    $raw = (Get-Unsigned32 ([byte[]]$r)) + (Get-Unsigned32 ([byte[]]$sv))
    return $ecdsa.VerifyData($Data, [byte[]]$raw, [System.Security.Cryptography.HashAlgorithmName]::SHA256)
}

function Assert-NoLink([string]$Path) {
    # The path and each folder above it up to %ProgramData%: no junctions,
    # symbolic links or other reparse points.
    $p = $Path
    while ($p -and $p.Length -gt $env:ProgramData.Length) {
        if (Test-Path -LiteralPath $p) {
            $item = Get-Item -LiteralPath $p -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "a link in the update folder: $p" }
        }
        $p = Split-Path -Parent $p
    }
}

function Get-InstalledBuild {
    # 0 when the installed build can't be read (file missing or damaged).
    try { return [int](Get-Content -Path $BuildJson -Raw | ConvertFrom-Json).number } catch { return 0 }
}

function Start-Player {
    try {
        & schtasks.exe /Run /TN "Krevon Player Start" | Out-Null
        if ($LASTEXITCODE -eq 0) {
            Write-Log "player started again"
        } else {
            Write-Log ("could not start the player (schtasks exit {0})" -f $LASTEXITCODE)
        }
    } catch { Write-Log "could not start the player: $_" }
}

try {
    Write-Log "update requested"
    $pendingPath = Join-Path $Stage "pending.json"
    Assert-NoLink $pendingPath
    try { $pending = Get-Content -LiteralPath $pendingPath -Raw | ConvertFrom-Json }
    catch { throw "pending.json is not an update offer" }
    $manifestText = [string]$pending.manifest
    $signature = [Convert]::FromBase64String([string]$pending.signature)
    if (-not (Test-ReleaseSignature ([Text.Encoding]::UTF8.GetBytes($manifestText)) $signature (Join-Path $Here "release-signing-key.pem"))) {
        throw "the update's signature is not Krevon's"
    }
    $manifest = $manifestText | ConvertFrom-Json
    if ($manifest.product -ne "krevon-windows-player") { throw "not a Windows player update" }
    $name = [string]$manifest.file
    if ($name -notmatch '^[A-Za-z0-9._-]+\.exe$') { throw "bad installer name" }
    $installed = Get-InstalledBuild
    # An unreadable build number would make every signed build look newer,
    # older ones included (a downgrade): install nothing until it reads.
    if ($installed -le 0) {
        throw "the installed build number can't be read ($BuildJson)"
    }
    if ([int]$manifest.number -le $installed) {
        throw ("build {0} is not newer than the installed build {1}" -f $manifest.number, $installed)
    }
    Assert-NoLink (Join-Path $Stage $name)
    if (Test-Path $Work) { Remove-Item -Recurse -Force $Work }
    New-Item -ItemType Directory -Path $Work | Out-Null
    $exe = Join-Path $Work $name
    Copy-Item -LiteralPath (Join-Path $Stage $name) -Destination $exe
    $hash = (Get-FileHash -Path $exe -Algorithm SHA256).Hash.ToLower()
    if ($hash -ne [string]$manifest.sha256 -or (Get-Item $exe).Length -ne [int64]$manifest.size) {
        throw "the installer is not the one the signed manifest names"
    }
    Write-Log ("verified {0} (build {1})" -f $name, $manifest.number)

    # The Keep Running task must not start the old player again while the
    # update installs (the installer switches it off too; it is on again
    # below, and register-tasks.ps1 registers it on).
    Disable-ScheduledTask -TaskName "Krevon Player Keep Running" -ErrorAction SilentlyContinue | Out-Null

    # The player closes itself after starting this task; wait for it.
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Process -Name KrevonPlayer -ErrorAction SilentlyContinue) -and (Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
    }
    if (Get-Process -Name KrevonPlayer -ErrorAction SilentlyContinue) {
        Write-Log "the player did not close in 60 s; stopping it"
        Stop-Process -Name KrevonPlayer -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }

    $p = Start-Process -FilePath $exe -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOCANCEL" -Wait -PassThru
    Write-Log ("installer finished (exit {0})" -f $p.ExitCode)
} catch {
    Write-Log "update not installed: $_"
} finally {
    if (Test-Path $Work) { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $Work }
    Enable-ScheduledTask -TaskName "Krevon Player Keep Running" -ErrorAction SilentlyContinue | Out-Null
    Start-Player
}
