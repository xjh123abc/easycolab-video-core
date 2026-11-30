[CmdletBinding()]
param(
    [string]$PythonExe,
    [ValidateRange(1024, 65535)]
    [int]$CanvasPort = 8289,
    [string]$CanvasOutputDir,
    [switch]$SkipPythonInstall
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$venv = Join-Path $root '.venv'
# Some Qt wheels contain deeply nested paths. Keep their install outside long ZIP paths.
if ($root.Length -gt 60) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $hash = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($root))).Replace('-', '').Substring(0, 12)
    } finally {
        $sha.Dispose()
    }
    $venv = Join-Path $env:LOCALAPPDATA ("ECVideo-" + $hash)
}
$venvPointer = Join-Path $root '.venv-path'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$requirements = Join-Path $PSScriptRoot 'requirements-windows.txt'
$versionProbe = 'import struct,sys; sys.exit(0 if sys.version_info[:2]==(3,12) and struct.calcsize(chr(80))==8 else 1)'

function Test-Interpreter {
    param([string]$Command, [string[]]$LeadingArgs = @())
    if (-not $Command -or -not (Test-Path -LiteralPath $Command -PathType Leaf)) { return $false }
    & $Command @LeadingArgs -c $versionProbe 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Find-Interpreter {
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher -and (Test-Interpreter $launcher.Source @('-3.12'))) {
        return @{ Command = $launcher.Source; LeadingArgs = @('-3.12') }
    }
    $localPython = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
    if (Test-Interpreter $localPython) {
        return @{ Command = $localPython; LeadingArgs = @() }
    }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command -and $command.Source -notlike '*\WindowsApps\*' -and (Test-Interpreter $command.Source)) {
        return @{ Command = $command.Source; LeadingArgs = @() }
    }
    return $null
}

try {
    if (-not (Test-Interpreter $venvPython)) {
        if ($PythonExe) {
            $path = (Resolve-Path -LiteralPath $PythonExe).Path
            if (-not (Test-Interpreter $path)) { throw 'PythonExe must point to 64-bit Python 3.12.' }
            $python = @{ Command = $path; LeadingArgs = @() }
        } else {
            $python = Find-Interpreter
        }

        if (-not $python -and -not $SkipPythonInstall) {
            $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
            if ($winget) {
                Write-Host 'Installing Python 3.12 for this Windows user...'
                & $winget.Source install --id Python.Python.3.12 --exact --source winget --scope user --silent --disable-interactivity --accept-package-agreements --accept-source-agreements
                $python = Find-Interpreter
            }
        }

        if (-not $python) {
            throw '64-bit Python 3.12 is required. Install it, or rerun with -PythonExe pointing to python.exe.'
        }

        Write-Host 'Creating the EasyColab package environment...'
        $command = $python.Command
        $leadingArgs = $python.LeadingArgs
        & $command @leadingArgs -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the package environment.' }
    }

    Write-Host 'Installing the EasyColab client, canvas and sample dependencies...'
    & $venvPython -m pip --disable-pip-version-check install --requirement $requirements
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }

    & $venvPython -m pip --disable-pip-version-check check
    if ($LASTEXITCODE -ne 0) { throw 'The installed Python dependencies are incompatible.' }

    & $venvPython -B -c "from importlib import import_module; from importlib.resources import files; import imageio_ffmpeg, subprocess; assert (files('comfyui_frontend_package') / 'static' / 'index.html').is_file(); [import_module(name) for name in ('aiohttp', 'colab_cli', 'PySide6.QtMultimedia', 'PIL', 'websocket')]; subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-version'], capture_output=True, check=True)"
    if ($LASTEXITCODE -ne 0) { throw 'The installed components or bundled FFmpeg failed the startup check.' }

    $configArgs = @('--configure', '--port', $CanvasPort)
    if ($CanvasOutputDir) { $configArgs += @('--output-dir', $CanvasOutputDir) }
    if ($PSBoundParameters.ContainsKey('CanvasPort')) { $configArgs += '--update-port' }
    & $venvPython -B (Join-Path $PSScriptRoot 'canvas.py') @configArgs
    if ($LASTEXITCODE -ne 0) { throw 'Could not configure the local canvas.' }

    [IO.File]::WriteAllText($venvPointer, (Join-Path $venv 'Scripts') + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
    Write-Host 'Installed. Open 07-workbench.cmd.'
    exit 0
} catch {
    Write-Error $_.Exception.Message -ErrorAction Continue
    exit 1
}
