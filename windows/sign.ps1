# sign.ps1 — sign Krevon's Windows programs (2026-12-03).
#
#   powershell -ExecutionPolicy Bypass -File sign.ps1 -Path <file or folder>[,...] [-Required]
#
# Signs every .exe, .dll and .pyd under each folder, and each file named,
# that does not already carry a valid signature (files their makers
# signed, such as Microsoft's, keep theirs). Signing goes through Azure
# Artifact Signing with Krevon's certificate, timestamped so the signature
# stays good after the certificate's three days. Windows 11's Smart App
# Control checks every program file it loads, not only the installer, and
# blocks an unsigned one it knows nothing about, so the whole app is
# signed, not just Setup.
#
# The build machine's settings are in %USERPROFILE%\.krevon-signing\signing.json
# (windows/signing-setup.ps1 writes it; never in the repository). If there
# are none, nothing is signed: with -Required (a release) the build stops;
# otherwise it says so and goes on.
#
# signing.json:
#   "mode":       "azure", or "test" (a throwaway certificate on this
#                 machine, to try the builds before the real one exists)
#   "signtool":   signtool.exe (x64)
#   azure: "dlib" (Azure.CodeSigning.Dlib.dll, x64), "endpoint",
#          "account", "profile", "tenant_id", "client_id",
#          "client_secret_file" (the service principal's secret, encrypted
#          for this machine; an SSH session can't use the user's own key
#          store), and optional "publisher" (text the signer's name must
#          contain)
#   test:  "thumbprint" (the certificate in LocalMachine\My)
param(
    [Parameter(Mandatory = $true)][string[]]$Path,
    [switch]$Required,
    [string]$Config = "$env:USERPROFILE\.krevon-signing\signing.json"
)
$ErrorActionPreference = "Stop"
$Timestamp = "http://timestamp.acs.microsoft.com"

if (-not (Test-Path $Config)) {
    if ($Required) { throw "signing is not set up on this machine ($Config); a release must be signed" }
    "not signed: signing is not set up on this machine"
    exit 0
}
$cfg = Get-Content $Config -Raw | ConvertFrom-Json
if (-not (Test-Path $cfg.signtool)) { throw "signtool not found: $($cfg.signtool)" }

$files = foreach ($p in $Path) {
    if (Test-Path $p -PathType Container) {
        Get-ChildItem $p -Recurse -File -Include *.exe, *.dll, *.pyd
    } elseif (Test-Path $p -PathType Leaf) {
        Get-Item $p
    } else {
        throw "nothing to sign at $p"
    }
}
$todo = @()
$theirs = 0
foreach ($f in $files) {
    if ((Get-AuthenticodeSignature $f.FullName).Status -eq "Valid") { $theirs++ } else { $todo += $f.FullName }
}
if ($todo.Count -eq 0) { "nothing to sign ($theirs already signed by their makers)"; exit 0 }

$signArgs = @("sign", "/fd", "SHA256", "/tr", $Timestamp, "/td", "SHA256")
$work = Join-Path ([IO.Path]::GetTempPath()) ("krevon-sign-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory $work | Out-Null
try {
    if ($cfg.mode -eq "azure") {
        if (-not (Test-Path $cfg.dlib)) { throw "Artifact Signing dlib not found: $($cfg.dlib)" }
        $metadata = Join-Path $work "metadata.json"
        @{
            Endpoint               = $cfg.endpoint
            CodeSigningAccountName = $cfg.account
            CertificateProfileName = $cfg.profile
            # Only the service principal below: no browser, no cached sign-in.
            ExcludeCredentials     = @("ManagedIdentityCredential", "WorkloadIdentityCredential",
                                       "SharedTokenCacheCredential", "VisualStudioCredential",
                                       "VisualStudioCodeCredential", "AzureCliCredential",
                                       "AzurePowerShellCredential", "AzureDeveloperCliCredential",
                                       "InteractiveBrowserCredential")
        } | ConvertTo-Json | Set-Content -Encoding ASCII $metadata
        Add-Type -AssemblyName System.Security
        $sealed = [Convert]::FromBase64String((Get-Content $cfg.client_secret_file -Raw).Trim())
        $secret = [Text.Encoding]::UTF8.GetString(
            [Security.Cryptography.ProtectedData]::Unprotect($sealed, $null, "LocalMachine"))
        $env:AZURE_TENANT_ID = $cfg.tenant_id
        $env:AZURE_CLIENT_ID = $cfg.client_id
        $env:AZURE_CLIENT_SECRET = $secret
        $signArgs += @("/dlib", $cfg.dlib, "/dmdf", $metadata)
    } elseif ($cfg.mode -eq "test") {
        $signArgs += @("/sm", "/s", "My", "/sha1", $cfg.thumbprint)
    } else {
        throw "unknown signing mode '$($cfg.mode)' in $Config"
    }

    # A few dozen files per signtool run: one run for all of them would
    # pass the command line's length limit.
    for ($i = 0; $i -lt $todo.Count; $i += 25) {
        $batch = $todo[$i..([Math]::Min($i + 24, $todo.Count - 1))]
        # signtool's exit code decides, not its stderr: under "Stop" any
        # line on stderr would end the script (as pip's did in build.ps1).
        $ErrorActionPreference = "Continue"
        $out = & $cfg.signtool @signArgs @batch 2>&1
        $ErrorActionPreference = "Stop"
        if ($LASTEXITCODE -ne 0) {
            $out | Select-Object -Last 15
            throw "signtool failed (exit $LASTEXITCODE)"
        }
    }
} finally {
    Remove-Item Env:AZURE_CLIENT_SECRET -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}

# Every file now signed by us and timestamped. A test certificate is not
# trusted by Windows (and is never made so), so in test mode its
# thumbprint is checked instead of Windows' verdict.
$signer = $null
foreach ($f in $todo) {
    $sig = Get-AuthenticodeSignature $f
    if (-not $sig.SignerCertificate) { throw "not signed after signing: $f" }
    if (-not $sig.TimeStamperCertificate) { throw "signed without a timestamp: $f" }
    if ($cfg.mode -eq "azure") {
        if ($sig.Status -ne "Valid") { throw "signature not valid ($($sig.Status)): $f" }
        if ($cfg.publisher -and $sig.SignerCertificate.Subject -notlike "*$($cfg.publisher)*") {
            throw "signed by $($sig.SignerCertificate.Subject), not $($cfg.publisher): $f"
        }
    } elseif ($sig.SignerCertificate.Thumbprint -ne $cfg.thumbprint) {
        throw "signed with another certificate: $f"
    }
    $signer = $sig.SignerCertificate.Subject
}
"signed {0} files ({1} already signed by their makers) as {2}{3}" -f $todo.Count, $theirs, $signer,
    $(if ($cfg.mode -eq "test") { " [TEST CERTIFICATE]" } else { "" })
