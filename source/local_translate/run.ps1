param(
    [ValidateSet('Verify','Launch','Plan','PrepareOCR')][string]$Action = 'Plan',
    [string]$OutputPath = 'work/local-translate'
)
$ErrorActionPreference = 'Stop'
$project = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
if ([IO.Path]::IsPathRooted($OutputPath)) { throw 'OutputPath must be project-relative.' }
$work = [IO.Path]::GetFullPath((Join-Path $project $OutputPath))
$prefix = (Join-Path $project 'work') + [IO.Path]::DirectorySeparatorChar
if (-not $work.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'OutputPath must stay inside project work/.'
}
$script = if ($Action -eq 'Launch') { Join-Path $PSScriptRoot 'app.py' } else { Join-Path $PSScriptRoot 'verify.py' }
$arguments = @('-3.12','-B',$script,$work)
if ($Action -eq 'PrepareOCR') {
    $runtime = Join-Path $work 'ocr-runtime'
    if (Test-Path -LiteralPath $runtime) { throw "OCR runtime already exists: $runtime" }
    $staging = Join-Path $work 'ocr-runtime-staging'
    if (Test-Path -LiteralPath $staging) { throw "Unresolved previous OCR preparation: $staging" }
    $wheels = Join-Path $project 'inputs/local-translate/ocr-wheels'
    $requirements = Join-Path $PSScriptRoot 'requirements-ocr.txt'
    $arguments = @('-3.12','-B','-m','pip','--disable-pip-version-check','--no-cache-dir',
        'install','--no-index','--only-binary=:all:','--no-deps','--require-hashes',
        '--find-links',$wheels,'--target',$staging,'-r',$requirements)
}
Write-Output "Working directory: $project"
Write-Output "Command: py $($arguments -join ' ')"
Write-Output "Output: $work"
if ($Action -eq 'Plan') { exit 0 }
New-Item -ItemType Directory -Path $work,(Join-Path $work 'tmp') -Force | Out-Null
$log = Join-Path $work ("{0}-{1}.log" -f $Action, (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
$previous = @{}
foreach ($name in @('TEMP','TMP','PYTHONUTF8','PYTHONDONTWRITEBYTECODE')) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
$env:TEMP = $env:TMP = Join-Path $work 'tmp'
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
Push-Location -LiteralPath $project
try {
    $before = @(git status --porcelain --untracked-files=all -- . ':(exclude)work')
    & py @arguments *> $log
    $result = $LASTEXITCODE
    if ($Action -eq 'PrepareOCR' -and $result -eq 0) {
        $resolvedWork = (Resolve-Path -LiteralPath $work).Path
        $resolvedStaging = (Resolve-Path -LiteralPath $staging).Path
        if ((Split-Path -Parent $resolvedStaging) -ne $resolvedWork -or
            (Split-Path -Parent $runtime) -ne $resolvedWork -or
            -not $resolvedWork.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            throw 'OCR preparation paths escaped project work/.'
        }
        Move-Item -LiteralPath $resolvedStaging -Destination $runtime
    }
    Get-Content -LiteralPath $log -Encoding utf8
    Write-Output "Exit status: $result"
    Write-Output "Log: $log"
    $after = @(git status --porcelain --untracked-files=all -- . ':(exclude)work')
    $unexpected = @($after | Where-Object { $_ -notin $before })
    if ($unexpected.Count) { Write-Warning "New status entries outside work/: $($unexpected -join ', ')" }
    Write-Output 'Output check covers Git status outside work; it is not an OS filesystem sandbox.'
} finally {
    Pop-Location
    foreach ($name in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
}
exit $result
