param(
    [Parameter(Mandatory = $true)]
    [string]$OutputZip,
    [ValidatePattern('^3\.13\.\d+$')]
    [string]$PythonVersion = '3.13.17',
    [switch]$TestService
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputZip)
if (Test-Path -LiteralPath $output) { throw "Output already exists: $output" }

Add-Type -AssemblyName System.IO.Compression.FileSystem
$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$temp = Join-Path $tempRoot ("alisdr-worker-" + [guid]::NewGuid().ToString('N'))
$bundle = Join-Path $temp 'bundle'
New-Item -ItemType Directory -Path $bundle -Force | Out-Null
try {
    $package = Join-Path $temp 'python.nupkg'
    Invoke-WebRequest -UseBasicParsing -Uri "https://api.nuget.org/v3-flatcontainer/python/$PythonVersion/python.$PythonVersion.nupkg" -OutFile $package
    [IO.Compression.ZipFile]::ExtractToDirectory($package, (Join-Path $temp 'python'))
    Move-Item -LiteralPath (Join-Path $temp 'python/tools') -Destination (Join-Path $bundle 'runtime')
    $python = Join-Path $bundle 'runtime/python.exe'
    & $python -I -m pip install --disable-pip-version-check --no-cache-dir 'tzdata>=2024.1' 'mutagen>=1.47'
    if ($LASTEXITCODE -ne 0) { throw 'Could not install the worker runtime dependency.' }

    # Keep NVIDIA's runtime wheels and their licence files with the portable
    # interpreter. pip can then reuse them when GPU transcription is enabled.
    $constraints = Join-Path $bundle 'runtime/alisdr-cuda-requirements.txt'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'alisdr-cuda-requirements.txt') -Destination $constraints
    & $python -I -m pip install --only-binary=:all: --disable-pip-version-check --no-cache-dir -r $constraints
    if ($LASTEXITCODE -ne 0) { throw 'Could not install the NVIDIA runtime wheels.' }

    $source = Join-Path $repo 'alisdr'
    Get-ChildItem -LiteralPath $source -Recurse -File | Where-Object {
        $_.Extension -ne '.pyc' -and $_.DirectoryName -notmatch '[\\/]__pycache__(?:[\\/]|$)'
    } | ForEach-Object {
        $target = Join-Path $bundle ('alisdr/' + $_.FullName.Substring($source.Length + 1))
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target)) | Out-Null
        [IO.File]::Copy($_.FullName, $target)
    }
    $wrapper = Join-Path $bundle 'AliSDRWorker.exe'
    Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW.NET4.exe' -OutFile $wrapper
    if ((Get-FileHash $wrapper -Algorithm SHA256).Hash -ne '923111C7142B3DC783A3C722B19B8A21BCB78222D7A136AC33F0CA8A29F4CB66') {
        throw 'WinSW download failed checksum verification.'
    }
    Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/winsw/winsw/v2.12.0/LICENSE.txt' -OutFile (Join-Path $bundle 'WinSW-LICENSE.txt')
    foreach ($name in @('Install-Service.ps1', 'AliSDRWorker.xml', 'launch.py', 'Start AliSDR Worker.cmd', 'Start Here.txt')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $bundle
    }
    Copy-Item -LiteralPath (Join-Path $repo 'LICENSE') -Destination $bundle
    Push-Location $bundle
    try {
        & $python -B -E -s -c "import ctypes; from alisdr.playback.transcription_engine import _preload_cuda_libs; _preload_cuda_libs(); [ctypes.WinDLL(name) for name in ('cudnn64_9.dll', 'cublas64_12.dll', 'cublasLt64_12.dll', 'nvrtc64_120_0.dll', 'cudart64_12.dll')]"
        if ($LASTEXITCODE -ne 0) { throw 'The worker could not load its CUDA runtime DLLs.' }
        & $python -B -E -s -m alisdr.worker --help
        if ($LASTEXITCODE -ne 0) { throw 'The bundled worker failed its startup check.' }
    } finally {
        Pop-Location
    }
    if ($TestService) {
        & $python (Join-Path $repo 'tests/smoke_worker_service.py') $bundle
        if ($LASTEXITCODE) { throw 'Windows service smoke test failed.' }
    }
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($output)) | Out-Null
    [IO.Compression.ZipFile]::CreateFromDirectory($bundle, $output)
    Write-Output "Built $output"
} finally {
    $resolved = (Resolve-Path -LiteralPath $temp).Path
    if ($resolved -eq $temp -and [IO.Path]::GetDirectoryName($resolved) -eq $tempRoot -and
        -not ((Get-Item -LiteralPath $resolved).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
