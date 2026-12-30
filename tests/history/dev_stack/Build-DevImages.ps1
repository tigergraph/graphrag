param(
    [string]$Commit = 'HEAD'
)

$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')

$revision = git rev-parse --verify "$Commit^{commit}"
if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the source commit.' }
$revision = $revision.Trim()
$tag = 'dev-' + $revision.Substring(0, 12) + '-' + (Get-Date -Format yyyyMMddHHmmssfff)
$runtime = 'tests/history/dev_stack/runtime'
$source = "tests/history/dev_stack/source/$tag"
New-Item -ItemType Directory -Force $runtime, $source | Out-Null

git -c core.autocrlf=false -c core.eol=lf archive --format=tar "--output=$runtime/$tag.tar" $revision
if ($LASTEXITCODE -ne 0) { throw 'Could not archive tracked source.' }

# Dockerfiles copy the real source directories. Runtime config is mounted separately.
@'
import sys
import tarfile

with tarfile.open(sys.argv[1]) as archive:
    archive.extractall(
        sys.argv[2],
        members=(entry for entry in archive if entry.isfile() or entry.isdir()),
        filter="data",
    )
'@ | python - "$runtime/$tag.tar" $source
if ($LASTEXITCODE -ne 0) { throw 'Could not extract the build context. Use Python 3.12 or newer.' }

$env:PHASE15_REV = $revision
$env:PHASE15_TAG = $tag
$env:PHASE15_SOURCE = "./$source"
$compose = @('compose', '-p', 'tg-assignment-dev', '-f', 'docker-compose.yml', '-f', 'tests/history/dev_stack/compose.dev.yaml')
docker @compose config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Compose validation failed.' }
docker @compose build
if ($LASTEXITCODE -ne 0) { throw 'Image build failed.' }

@{ revision = $revision; tag = $tag; source = "./$source" } | ConvertTo-Json |
    Set-Content -Encoding Ascii "$runtime/build.json"
Write-Output "Built $tag from $revision"
