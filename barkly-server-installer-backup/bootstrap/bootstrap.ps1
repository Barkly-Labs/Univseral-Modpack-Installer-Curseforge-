#requires -Version 5.1
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Python = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $Python) {
    $Python = Get-Command py.exe -ErrorAction SilentlyContinue
}
if (-not $Python) {
    $Installer = Join-Path $env:TEMP "python-barkly-bootstrap.exe"
    $Url = "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe"
    Write-Host "Python is missing. Downloading the official Python 3.12 installer..."
    Invoke-WebRequest -Uri $Url -OutFile $Installer -UseBasicParsing
    if ((Get-FileHash $Installer -Algorithm SHA256).Hash.Length -ne 64) {
        throw "Downloaded Python installer could not be verified."
    }
    Start-Process -FilePath $Installer -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_pip=1" -Wait
    $Python = Get-Command python.exe -ErrorAction SilentlyContinue
}
if (-not $Python) { throw "Python was not detected after installation." }
& $Python.Source (Join-Path $Root "bootstrap\bootstrap.py")
exit $LASTEXITCODE
