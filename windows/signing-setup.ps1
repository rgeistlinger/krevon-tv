# signing-setup.ps1 — set up a Windows build machine to sign Krevon's
# programs with windows/sign.ps1 (2026-12-03). Run as an administrator.
#
#   Try the builds with a throwaway certificate (Windows does not trust it,
#   and nothing here makes it trusted):
#     powershell -ExecutionPolicy Bypass -File signing-setup.ps1 -Test
#
#   Krevon's real certificate, through Azure Artifact Signing. The service
#   principal's secret comes on standard input, never as an argument, and
#   is stored encrypted for this machine:
#     <secret> | powershell -ExecutionPolicy Bypass -File signing-setup.ps1 -Azure `
#         -TenantId <id> -ClientId <id> -Publisher "<name on the certificate>"
#
#   Take the test certificate away again:
#     powershell -ExecutionPolicy Bypass -File signing-setup.ps1 -RemoveTest
#
# Both fetch signtool (Microsoft.Windows.SDK.BuildTools) and the Artifact
# Signing dlib (Microsoft.ArtifactSigning.Client) from nuget.org into
# -ToolsDir, and write %USERPROFILE%\.krevon-signing\signing.json.
param(
    [switch]$Test,
    [switch]$Azure,
    [switch]$RemoveTest,
    [string]$TenantId,
    [string]$ClientId,
    [string]$Publisher,
    [string]$Account = "krevonsigning",
    [string]$CertificateProfile = "KrevonPublic",
    [string]$Endpoint = "https://eus.codesigning.azure.net",
    [string]$ToolsDir = "C:\krevon-tools\signing"
)
$ErrorActionPreference = "Stop"
$dir = "$env:USERPROFILE\.krevon-signing"
$config = "$dir\signing.json"
$TestSubject = "CN=Krevon TEST signing - not trusted"

function Get-TestCerts { @(Get-ChildItem Cert:\LocalMachine\My | Where-Object Subject -eq $TestSubject) }

if ($RemoveTest) {
    Get-TestCerts | ForEach-Object { Remove-Item $_.PSPath; "removed test certificate " + $_.Thumbprint }
    if ((Test-Path $config) -and (Get-Content $config -Raw | ConvertFrom-Json).mode -eq "test") {
        Remove-Item $config; "removed $config"
    }
    exit 0
}
if ($Test -eq $Azure) { throw "say -Test or -Azure" }

# The tools, from nuget.org: a NuGet package is a zip file.
function Get-NuGetTool([string]$Package, [string]$File) {
    $dest = Join-Path $ToolsDir $Package
    if (-not (Test-Path $dest)) {
        New-Item -ItemType Directory -Force $ToolsDir | Out-Null
        $zip = Join-Path $ToolsDir "$Package.zip"
        Invoke-WebRequest "https://www.nuget.org/api/v2/package/$Package" -OutFile $zip -UseBasicParsing
        Expand-Archive $zip $dest
        Remove-Item $zip
    }
    $found = Get-ChildItem $dest -Recurse -File -Filter $File | Where-Object FullName -match "\\x64\\" | Select-Object -First 1
    if (-not $found) { throw "$File (x64) not found in $Package" }
    $version = ([xml](Get-Content (Get-ChildItem $dest -Filter *.nuspec | Select-Object -First 1).FullName)).package.metadata.version
    "$Package $version"
    return $found.FullName
}

New-Item -ItemType Directory -Force $dir | Out-Null
$st = Get-NuGetTool "Microsoft.Windows.SDK.BuildTools" "signtool.exe"
$signtool = $st[-1]; $st[0]

if ($Test) {
    $cert = Get-TestCerts | Select-Object -First 1
    if (-not $cert) {
        # In the machine's store: a build over SSH can't open keys kept in
        # the user's own store.
        $cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject $TestSubject `
            -CertStoreLocation Cert:\LocalMachine\My -KeyExportPolicy NonExportable `
            -NotAfter (Get-Date).AddDays(60)
    }
    @{ mode = "test"; signtool = $signtool; thumbprint = $cert.Thumbprint } |
        ConvertTo-Json | Set-Content -Encoding ASCII $config
    "test signing set up: certificate $($cert.Thumbprint) ($TestSubject)"
    exit 0
}

if (-not ($TenantId -and $ClientId -and $Publisher)) { throw "-Azure needs -TenantId, -ClientId and -Publisher" }
$dl = Get-NuGetTool "Microsoft.ArtifactSigning.Client" "Azure.CodeSigning.Dlib.dll"
$dlib = $dl[-1]; $dl[0]
# The dlib runs on .NET (10, its README says; its runtimeconfig.json names
# the version). Microsoft's runtime installer, checked to be signed by
# Microsoft before it runs.
$need = ((Get-Content ($dlib -replace "\.dll$", ".runtimeconfig.json") -Raw | ConvertFrom-Json).runtimeOptions.framework.version -split "\.")[0]
if (-not (Test-Path "$env:ProgramFiles\dotnet\shared\Microsoft.NETCore.App\$need.*")) {
    $exe = Join-Path $env:TEMP "dotnet-runtime-$need-win-x64.exe"
    Invoke-WebRequest "https://aka.ms/dotnet/$need.0/dotnet-runtime-win-x64.exe" -OutFile $exe -UseBasicParsing
    $sig = Get-AuthenticodeSignature $exe
    if ($sig.Status -ne "Valid" -or $sig.SignerCertificate.Subject -notmatch "O=Microsoft Corporation") {
        Remove-Item $exe; throw "the .NET runtime download is not signed by Microsoft"
    }
    $p = Start-Process $exe -ArgumentList "/install", "/quiet", "/norestart" -Wait -PassThru
    Remove-Item $exe
    if ($p.ExitCode -ne 0 -and $p.ExitCode -ne 3010) { throw ".NET runtime install failed (exit $($p.ExitCode))" }
    if (-not (Test-Path "$env:ProgramFiles\dotnet\shared\Microsoft.NETCore.App\$need.*")) { throw ".NET $need runtime still missing" }
}
".NET runtime: " + ((Get-ChildItem "$env:ProgramFiles\dotnet\shared\Microsoft.NETCore.App" -Directory | Where-Object Name -like "$need.*" | Select-Object -Last 1).Name)
$secret = [Console]::In.ReadToEnd().Trim()
if (-not $secret) { throw "no secret on standard input" }
# Encrypted for this machine, not the user: an SSH session (key sign-in)
# can't open what is encrypted for the user. The file is readable by this
# user and administrators only.
Add-Type -AssemblyName System.Security
$sealed = [Security.Cryptography.ProtectedData]::Protect(
    [Text.Encoding]::UTF8.GetBytes($secret), $null, "LocalMachine")
$secretFile = "$dir\client-secret.bin"
[Convert]::ToBase64String($sealed) | Set-Content -Encoding ASCII $secretFile
& icacls $secretFile /inheritance:r /grant:r "${env:USERNAME}:F" "Administrators:F" "SYSTEM:F" | Out-Null
@{
    mode = "azure"; signtool = $signtool; dlib = $dlib
    endpoint = $Endpoint; account = $Account; profile = $CertificateProfile
    tenant_id = $TenantId; client_id = $ClientId
    client_secret_file = $secretFile; publisher = $Publisher
} | ConvertTo-Json | Set-Content -Encoding ASCII $config
"Azure signing set up: account $Account, profile $CertificateProfile, publisher '$Publisher'"
