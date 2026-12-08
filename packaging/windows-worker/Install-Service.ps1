#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory)][uri]$Receiver,
    [switch]$AskPassword
)
$ErrorActionPreference = 'Stop'
if (-not $Receiver.IsAbsoluteUri -or $Receiver.Scheme -notin 'http','https' -or
    $Receiver.UserInfo -or $Receiver.Query -or $Receiver.Fragment -or $Receiver.AbsolutePath -ne '/') {
    throw 'Supply the receiver base URL, for example http://192.168.1.10:2424.'
}
$root = Join-Path $env:ProgramFiles 'AliSDR Worker Service'
if ((Test-Path -LiteralPath $root) -or (Get-Service AliSDRWorker -ErrorAction SilentlyContinue)) {
    throw "AliSDR Worker Service already exists. See Start Here.txt for removal instructions."
}
# Create a protected location before writing the receiver credential.
New-Item -ItemType Directory -Path $root | Out-Null
& icacls.exe $root /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-19:(OI)(CI)RX' | Out-Null
if ($LASTEXITCODE) { throw 'Could not protect the service installation.' }
foreach ($name in 'data','logs','worker') {
    $dir = New-Item -ItemType Directory -Path (Join-Path $root $name)
    & icacls.exe $dir.FullName /grant:r '*S-1-5-19:(OI)(CI)M' | Out-Null
    if ($LASTEXITCODE) { throw "Could not grant LocalService access to $dir." }
}
foreach ($name in 'alisdr','runtime') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination (Join-Path $root 'worker') -Recurse
}
foreach ($name in 'AliSDRWorker.exe','AliSDRWorker.xml','WinSW-LICENSE.txt','LICENSE') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $root
}
$password = ''
if ($AskPassword) {
    $secret = Read-Host 'Receiver password' -AsSecureString
    $password = [Net.NetworkCredential]::new('', $secret).Password
}
[IO.File]::WriteAllLines((Join-Path $root 'connection.txt'), [string[]]@($Receiver.AbsoluteUri, $password), [Text.UTF8Encoding]::new($false))
$wrapper = Join-Path $root 'AliSDRWorker.exe'
& $wrapper install
if ($LASTEXITCODE) { throw 'Service registration failed.' }
Start-Service AliSDRWorker
Get-Service AliSDRWorker
