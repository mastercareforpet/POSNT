# Deploy POS len Cloudflare cho 1 tiem.
#   .\deploy.ps1 mcare   -> pos-mcare  tai https://mcare.mastercareforpet.com
#   .\deploy.ps1 petnt   -> pos-petnt  tai https://petnt.mastercareforpet.com
# Khoa bi mat lay tu secrets-<tiem>.txt (KEY=VALUE), chi gui len Cloudflare, khong in ra man hinh.
param([Parameter(Mandatory = $true)][ValidateSet("mcare", "petnt")][string]$Shop)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$secretsTxt = Join-Path $PSScriptRoot "secrets-$Shop.txt"
if (-not (Test-Path $secretsTxt)) { throw "Thieu file $secretsTxt" }

$h = @{}
Get-Content $secretsTxt | Where-Object { $_ -match '^[A-Z_]+=' } | ForEach-Object {
    $k, $v = $_ -split '=', 2
    $h[$k] = $v.Trim()
}
$tmp = Join-Path ([IO.Path]::GetTempPath()) ("pos-secrets-" + [guid]::NewGuid() + ".json")
[IO.File]::WriteAllText($tmp, ($h | ConvertTo-Json))
try {
    & npx.cmd --yes wrangler@4 deploy --name "pos-$Shop" --domain "$Shop.mastercareforpet.com" --secrets-file $tmp
    if ($LASTEXITCODE -ne 0) { throw "Deploy pos-$Shop that bai (ma $LASTEXITCODE)" }
}
finally {
    Remove-Item $tmp -ErrorAction SilentlyContinue
}
