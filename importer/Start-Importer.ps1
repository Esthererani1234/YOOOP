param(
    [Parameter(Mandatory=$true)][string]$Database,
    [Parameter(Mandatory=$true)][string]$Config,
    [string]$Credentials = (Join-Path $env:USERPROFILE 'Downloads\YOOT-Choice-Only\credentials.json'),
    [switch]$ClearAuthBlock
)
$ErrorActionPreference = 'Stop'
$env:PYTHONPATH = $PSScriptRoot
if (!(Test-Path -LiteralPath $Database)) { throw 'The consolidated catalog database is required.' }
if (!(Test-Path -LiteralPath $Config)) { throw 'The importer configuration is required.' }
if (!(Test-Path -LiteralPath $Credentials)) { throw 'Current AliExpress credentials are required.' }
$arguments = @('-3','-m','yoot_importer','--db',$Database,'run','--config',$Config,'--credentials',$Credentials)
if ($ClearAuthBlock) { $arguments += '--clear-auth-block' }
& py @arguments
if ($LASTEXITCODE -ne 0) { throw "Importer exited with code $LASTEXITCODE. Saved progress is preserved." }
