param(
    [Parameter(Mandatory = $true)][string]$PythonExe,
    [Parameter(Mandatory = $true)][string]$ConfigPath
)

$ErrorActionPreference = 'Stop'
$bridge = Join-Path $PSScriptRoot 'green_bridge.py'
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw 'Python executable was not found.'
}
if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
    throw 'Green service configuration was not found.'
}
$apiProfile = [System.IO.Path]::ChangeExtension($ConfigPath, 'api.json')
$bundledProfile = Join-Path $PSScriptRoot 'green.api.json'
if (Test-Path -LiteralPath $bundledProfile) {
    if ((Test-Path -LiteralPath $apiProfile) -and ($apiProfile -ne $bundledProfile)) {
        throw 'Ambiguous API profile. Keep only the configuration-side profile.'
    }
    $apiProfile = $bundledProfile
}
if (Test-Path -LiteralPath $apiProfile -PathType Leaf) {
    & $PythonExe -E -s -B (Join-Path $PSScriptRoot 'api_service.py') --config $ConfigPath --profile $apiProfile
} else {
    & $PythonExe $bridge --config $ConfigPath serve
}
exit $LASTEXITCODE
