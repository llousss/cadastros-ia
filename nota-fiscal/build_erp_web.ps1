# Gera o pacote ERP web em dist\erp-web\CADASTRO-NFT (PyInstaller --onedir).
# .env, empresa.env e credenciais.json NÃO entram no pacote: no ERP web eles ficam na
# pasta comum, acima das pastas de versão (ver README). Este script falha se algum aparecer em dist.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onedir --windowed --name CADASTRO-NFT --distpath dist\erp-web --workpath build\erp-web --specpath build --add-data "$PSScriptRoot\templates;templates" --add-data "$PSScriptRoot\static;static" erp_web_launcher.py
if ($LASTEXITCODE -ne 0) { throw 'Falha ao gerar o executável ERP.' }
$relatorio = Join-Path $env:TEMP 'cadastro-nft-smoke.json'
Remove-Item $relatorio -ErrorAction SilentlyContinue
# O .exe é --windowed: sem Start-Process -Wait o PowerShell não espera nem recebe o código de saída
$teste = Start-Process -FilePath '.\dist\erp-web\CADASTRO-NFT\CADASTRO-NFT.exe' -ArgumentList '--smoke-test', "`"$relatorio`"" -Wait -PassThru
if ($teste.ExitCode -ne 0 -or -not (Test-Path $relatorio)) {
    if (Test-Path $relatorio) { Get-Content $relatorio }
    throw 'O teste rápido do executável falhou.'
}
# Segredos nunca no pacote: .env (e cópias .env.*), qualquer *.env (ex.: empresa.env) e credenciais*.json.
$segredos = @(Get-ChildItem 'dist' -Recurse -File -Force | Where-Object {
    $n = $_.Name.ToLowerInvariant()
    -not $n.EndsWith('.env.example') -and
        ($n.StartsWith('.env') -or $n.EndsWith('.env') -or $n.Contains('.env.') -or $n -like 'credenciais*.json')
})
if ($segredos.Count -gt 0) {
    throw "Configuração ou credencial dentro de dist (não pode ir no pacote): $(($segredos | ForEach-Object { $_.FullName }) -join ', ')"
}
$config = (Get-Content $relatorio -Raw -Encoding UTF8 | ConvertFrom-Json).configuracao_usada
Write-Host "Teste rápido ok. Configuração vista pelo exe: $(if ($config.arquivos) { $config.arquivos -join ', ' } else { 'nenhum arquivo' })."
Write-Host 'Pacote gerado em dist\erp-web\CADASTRO-NFT (sem .env, empresa.env e credenciais.json).'
