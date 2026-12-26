[Console]::OutputEncoding=$OutputEncoding=[System.Text.UTF8Encoding]::new($false)
$ErrorActionPreference='Stop'
$installer=Join-Path $PSScriptRoot 'install.py'
$options = @(foreach ($arg in $args) {
    if ($arg -eq '-Antigravity') { '--host'; 'antigravity' }
    elseif ($arg -eq '-RollbackAntigravity') { '--rollback-antigravity' }
    else { $arg }
})
if (Get-Command py.exe -ErrorAction SilentlyContinue) {
    & py.exe -3 -X utf8 $installer @options
} else {
    & python.exe -X utf8 $installer @options
}
exit $LASTEXITCODE
