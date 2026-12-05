$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$desktop = [Environment]::GetFolderPath('Desktop')
$shortcutPath = Join-Path $desktop "MediBook.lnk"

$exeDist = Join-Path $repoRoot "dist\MediBook\MediBook.exe"
$pythonw = (Get-Command pythonw -ErrorAction SilentlyContinue).Source

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.WorkingDirectory = $repoRoot
$shortcut.Description = "MediBook Offline Medical Assistance & Billing"

if (Test-Path $exeDist) {
    $shortcut.TargetPath = $exeDist
} elseif ($pythonw) {
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = "`"$repoRoot\MediBook.pyw`""
} else {
    $shortcut.TargetPath = Join-Path $repoRoot "start_medibook.bat"
}

$shortcut.Save()
Write-Host "Desktop shortcut created at: $shortcutPath"
