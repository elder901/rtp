<#
Instala ou atualiza o RTP numa máquina Windows que fica ligada 24 h (VM), publicada na internet pelo túnel da
Cloudflare: telas (Python) + calculadora oficial (Java 25). O banco é o do Supabase, o mesmo do PC do escritório.

No PowerShell aberto como administrador:
    powershell -ExecutionPolicy Bypass -File instalar-windows.ps1 -Endereco https://rtp.suaempresa.com.br

Na primeira vez ele prepara tudo e para pedindo dois arquivos do PC do escritório (.env e dados\chave.key); rode de
novo depois de copiá-los. Ele baixa o código, a calculadora nova (só quando a Receita publica versão nova e depois de
conferir com a calculadora pública) e cria a tarefa "RTP - atualizar": a cada 30 minutos ela confere o GitHub e, havendo
versão nova do código, roda este mesmo script com -Automatico (log em dados\logs\atualizacao.log). Uma versão que falhou
não é tentada de novo sozinha: rode o script à mão. Para desligar: Disable-ScheduledTask -TaskName "RTP - atualizar".

Não abre porta nenhuma: as telas atendem só em 127.0.0.1:8000, e quem leva a internet até elas é o túnel da Cloudflare,
instalado por quem tem a conta (o comando traz o token do túnel).
#>
param(
    [Parameter(Mandatory = $true)][string]$Endereco,   # endereço público, ex.: https://rtp.suaempresa.com.br
    [string]$Pasta = 'C:\RTP',
    [string]$Origem = '',                              # pasta com o código já copiado; vazio = baixa do GitHub
    [switch]$Automatico                                # uso da tarefa "RTP - atualizar": só age se há versão nova
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # a barra de progresso deixa os downloads muito lentos no PowerShell 5.1
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# Atenção: no PowerShell $UV e $uv são a MESMA variável; por isso as constantes têm nomes que não se repetem abaixo.
$URL_CODIGO = 'https://github.com/elder901/rtp/archive/refs/heads/master.zip'
$URL_CODIGO_DA_VERSAO = 'https://github.com/elder901/rtp/archive/{0}.zip'
$URL_VERSAO = 'https://api.github.com/repos/elder901/rtp/git/ref/heads/master'
$URL_UV = 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip'
$URL_JAVA = 'https://api.adoptium.net/v3/assets/latest/25/hotspot?architecture=x64&image_type=jre&os=windows&vendor=eclipse'
$VERSAO_PYTHON = '3.14'
$TAREFA = 'RTP - servidor'
$TAREFA_ATUALIZAR = 'RTP - atualizar'

trap {
    # Na atualização automática, a versão que falhou não é tentada de novo a cada 30 minutos (só rodando à mão).
    if ($Automatico -and $versao) { Set-Content -Path (Join-Path $Pasta 'dados\versao-falhou.txt') -Value $versao -Encoding ASCII }
    break
}

function Etapa([string]$texto) { Write-Host "`n== $texto" -ForegroundColor Cyan }

function Versao-No-GitHub {
    # Último commit do master (vazio se o GitHub não respondeu).
    try {
        $sha = (Invoke-RestMethod $URL_VERSAO -UserAgent 'rtp-instalador' -TimeoutSec 30).object.sha
        if ($sha -match '^[0-9a-f]{40}$') { return $sha }
    } catch { }
    return ''
}

function Ler-Arquivo([string]$arquivo) {
    if (Test-Path $arquivo) { return ([IO.File]::ReadAllText($arquivo)).Trim() }
    return ''
}

function Baixar-Conferido([string]$url, [string]$soma, [string]$arquivo) {
    Invoke-WebRequest $url -OutFile $arquivo -UseBasicParsing
    $obtida = (Get-FileHash $arquivo -Algorithm SHA256).Hash
    if ($obtida -ne $soma.Trim().ToUpper()) {
        Remove-Item $arquivo -Force
        throw "Soma SHA-256 não confere para $url (esperada $soma, obtida $obtida)."
    }
}

function Texto-Da-Web([string]$url) {
    $conteudo = (Invoke-WebRequest $url -UseBasicParsing).Content
    if ($conteudo -is [byte[]]) { $conteudo = [Text.Encoding]::ASCII.GetString($conteudo) }
    return $conteudo
}

function Definir-Variavel([string]$arquivo, [string]$nome, [string]$valor) {
    # Troca (ou acrescenta) NOME=valor no .env, sem mexer nas outras linhas; grava em UTF-8 sem BOM.
    $linhas = [Collections.Generic.List[string]]::new()
    if (Test-Path $arquivo) { $linhas.AddRange([IO.File]::ReadAllLines($arquivo, [Text.Encoding]::UTF8)) }
    $achou = $false
    for ($i = 0; $i -lt $linhas.Count; $i++) {
        if ($linhas[$i] -match "^\s*$([regex]::Escape($nome))\s*=") { $linhas[$i] = "$nome=$valor"; $achou = $true }
    }
    if (-not $achou) { $linhas.Add("$nome=$valor") }
    [IO.File]::WriteAllLines($arquivo, $linhas, (New-Object Text.UTF8Encoding $false))
}

function Valor-Da-Variavel([string]$arquivo, [string]$nome) {
    if (-not (Test-Path $arquivo)) { return '' }
    foreach ($linha in [IO.File]::ReadAllLines($arquivo, [Text.Encoding]::UTF8)) {
        if ($linha -match "^\s*$([regex]::Escape($nome))\s*=(.*)$") { return $Matches[1].Trim() }
    }
    return ''
}

function Parar-Servidor {
    # No Windows arquivo em uso não pode ser trocado: com o servidor no ar o uv não atualiza o Python nem as bibliotecas
    # do .venv. Parar antes de copiar também evita o servidor antigo, ainda no ar, ler as telas novas. A tarefa volta a
    # subir o servidor sozinha em até 5 minutos se esta instalação parar no meio.
    if (Get-ScheduledTask -TaskName $TAREFA -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName $TAREFA }
    $raiz = $Pasta.TrimEnd('\') + '\'
    $parados = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($raiz, [StringComparison]::OrdinalIgnoreCase) }
    foreach ($p in $parados) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    if ($parados) { Start-Sleep -Seconds 2 }
}

function Restringir([string]$arquivo) {
    # Só administradores e o sistema (que roda a tarefa) leem os segredos.
    icacls $arquivo /inheritance:r /grant:r '*S-1-5-32-544:F' '*S-1-5-18:F' | Out-Null
}

$identidade = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $identidade.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Abra o PowerShell como administrador (botão direito > Executar como administrador) e rode de novo.'
}
$Endereco = $Endereco.Trim().TrimEnd('/')
if ($Endereco -notmatch '^https://[a-z0-9.-]+$') { throw 'O endereço deve ser como https://rtp.suaempresa.com.br' }
$python = Join-Path $Pasta '.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
$arquivoVersao = Join-Path $Pasta 'dados\versao-codigo.txt'     # commit instalado
$arquivoFalhou = Join-Path $Pasta 'dados\versao-falhou.txt'     # commit cuja atualização automática falhou
$versao = if ($Origem) { '' } else { Versao-No-GitHub }
if ($Automatico) {
    # Sem versão nova (ou com a mesma que já falhou) não mexe em nada: nem para o servidor.
    if (-not $versao -or $versao -eq (Ler-Arquivo $arquivoVersao) -or $versao -eq (Ler-Arquivo $arquivoFalhou)) { exit 0 }
    $log = Join-Path $Pasta 'dados\logs\atualizacao.log'
    New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 5MB) { Move-Item $log "$log.old" -Force }
    Start-Transcript -Path $log -Append | Out-Null
    Write-Host "Atualização automática para a versão $versao em $(Get-Date -Format 'dd/MM/yyyy HH:mm')"
}

Etapa 'Parando o servidor (se estiver no ar)'
Parar-Servidor

Etapa "Código em $Pasta"
New-Item -ItemType Directory -Force (Join-Path $Pasta 'dados\logs'), (Join-Path $Pasta 'ferramentas') | Out-Null
if (-not $Origem) {
    $zip = Join-Path $env:TEMP 'rtp-codigo.zip'
    $temporaria = Join-Path $env:TEMP 'rtp-codigo'
    # pela versão conferida acima, para o registro em versao-codigo.txt corresponder ao código copiado
    Invoke-WebRequest $(if ($versao) { $URL_CODIGO_DA_VERSAO -f $versao } else { $URL_CODIGO }) -OutFile $zip -UseBasicParsing
    if (Test-Path $temporaria) { Remove-Item $temporaria -Recurse -Force }
    Expand-Archive $zip $temporaria
    $Origem = (Get-ChildItem $temporaria -Directory | Select-Object -First 1).FullName
}
# Sem /MIR de propósito: dados, .env e o Python/Java instalados ficam intocados. As pastas excluídas vão com o caminho
# completo: um nome solto no /XD vale para qualquer nível (e "relatorios" pegaria app\relatorios, que é código).
$excluir = '.git', '.venv', 'dados', 'ferramentas', 'relatorios', 'calculadora-rtc' | ForEach-Object { Join-Path $Origem $_ }
robocopy $Origem $Pasta /E /XD @excluir __pycache__ /XF (Join-Path $Origem '.env') /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "Falha ao copiar o código (robocopy, código $LASTEXITCODE)." }

Etapa "Python $VERSAO_PYTHON e dependências (uv, conferido pela soma SHA-256)"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $Pasta 'ferramentas\python'
$env:UV_CACHE_DIR = Join-Path $Pasta 'ferramentas\cache'
$env:UV_PYTHON_PREFERENCE = 'only-managed'   # o Python fica dentro de C:\RTP, longe de perfis de usuário
$uv = Join-Path $Pasta 'ferramentas\uv\uv.exe'
if (-not (Test-Path $uv)) {
    $zip = Join-Path $env:TEMP 'uv.zip'
    Baixar-Conferido $URL_UV ((Texto-Da-Web "$URL_UV.sha256") -split '\s+')[0] $zip
    Expand-Archive $zip (Join-Path $Pasta 'ferramentas\uv') -Force
    Remove-Item $zip
}
& $uv venv -q --allow-existing --python $VERSAO_PYTHON (Join-Path $Pasta '.venv')
if ($LASTEXITCODE -ne 0) { throw 'Falha ao criar o ambiente Python.' }
& $uv pip install -q --python $python -r (Join-Path $Pasta 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Falha ao instalar as dependências do Python.' }

Etapa 'Java 25 portátil para a calculadora (Eclipse Temurin, conferido pela soma SHA-256)'
$jre = Join-Path $Pasta 'dados\calculadora\jre'
if (-not (Get-ChildItem (Join-Path $jre 'jdk-25*\bin\java.exe') -ErrorAction SilentlyContinue)) {
    $pacote = @(Invoke-RestMethod $URL_JAVA)[0].binary.package
    $zip = Join-Path $env:TEMP $pacote.name
    Baixar-Conferido $pacote.link $pacote.checksum $zip
    Expand-Archive $zip $jre -Force
    Remove-Item $zip
}

Etapa 'Configuração (.env) e chave do certificado A1'
$arquivoEnv = Join-Path $Pasta '.env'
$arquivoChave = Join-Path $Pasta 'dados\chave.key'
$faltam = @()
if ((Valor-Da-Variavel $arquivoEnv 'RTP_DATABASE_URL') -notmatch '^postgresql://') {
    $faltam += "o arquivo .env do PC do escritório (é ele que tem o endereço do banco no Supabase), em $arquivoEnv"
}
# Sem a MESMA chave do PC, o sistema criaria uma nova e o certificado A1 guardado no banco ficaria ilegível. No Windows
# ela vem do arquivo (RTP_CHAVE_CRIPTO só vale como variável de ambiente do sistema, não dentro do .env).
if (-not $env:RTP_CHAVE_CRIPTO -and -not (Test-Path $arquivoChave)) {
    $faltam += "o arquivo dados\chave.key do PC do escritório, em $arquivoChave"
}
if ($faltam.Count -gt 0) {
    Write-Host "`nFalta copiar do PC do escritório (pendrive ou pasta da rede; nunca por e-mail ou chat):" -ForegroundColor Yellow
    $faltam | ForEach-Object { Write-Host "  - $_" -ForegroundColor Yellow }
    Write-Host 'Depois rode este script de novo, com o mesmo comando.' -ForegroundColor Yellow
    exit 1
}
Definir-Variavel $arquivoEnv 'RTP_URL_PUBLICA' $Endereco
Definir-Variavel $arquivoEnv 'RTP_CALCULADORA_URL' 'http://localhost:8080/api'
Definir-Variavel $arquivoEnv 'RTP_DATABASE_URL_DESTINO' ''
Restringir $arquivoEnv
if (Test-Path $arquivoChave) { Restringir $arquivoChave }

Etapa 'Calculadora oficial (baixa o pacote da Receita só quando há versão nova e confere com a calculadora pública)'
Parar-Servidor   # de novo: a repetição da tarefa pode tê-lo subido se as etapas acima demoraram mais de 5 minutos
Push-Location $Pasta
try {
    & $python -m app.cli calculadora atualizar
    $atualizou = $LASTEXITCODE
    # a atualização deixa a calculadora no ar; quem a mantém daqui em diante é o servidor, que a inicia ao subir
    & $python -m app.cli calculadora parar
} finally { Pop-Location }
if (-not (Test-Path (Join-Path $Pasta 'dados\calculadora\atual.json'))) {
    throw 'A calculadora oficial não foi instalada (veja as mensagens acima). Sem ela não há cálculo; rode de novo.'
}
if ($atualizou -ne 0) { Write-Host 'Aviso: a atualização da calculadora falhou; segue a versão já instalada.' -ForegroundColor Yellow }

Etapa "Tarefa ""$TAREFA"" (liga junto com a máquina, sem precisar de login, e volta sozinha se cair)"
$acao = New-ScheduledTaskAction -Execute (Join-Path $Pasta '.venv\Scripts\pythonw.exe') `
    -Argument "`"$(Join-Path $Pasta 'scripts\servidor.py')`" --host 127.0.0.1" -WorkingDirectory $Pasta
# Ao ligar, e a cada 5 minutos: se o servidor caiu, a repetição o sobe de novo (IgnoreNew evita duas cópias).
$gatilhos = @((New-ScheduledTaskTrigger -AtStartup),
              (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)))
$config = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable
$quem = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $TAREFA -Action $acao -Trigger $gatilhos -Settings $config -Principal $quem -Force |
    Out-Null
Start-ScheduledTask -TaskName $TAREFA

if (-not $Automatico) {   # a tarefa não se recria enquanto roda; mudanças nela valem na próxima instalação à mão
    Etapa "Tarefa ""$TAREFA_ATUALIZAR"" (a cada 30 minutos confere o GitHub; havendo versão nova, atualiza sozinha)"
    $scriptAtualizar = Join-Path $Pasta 'deploy\instalar-windows.ps1'
    $acaoAtualizar = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$scriptAtualizar`" -Endereco $Endereco -Pasta `"$Pasta`" -Automatico" `
        -WorkingDirectory $Pasta
    $gatilhoAtualizar = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(10) `
        -RepetitionInterval (New-TimeSpan -Minutes 30)
    $configAtualizar = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
    Register-ScheduledTask -TaskName $TAREFA_ATUALIZAR -Action $acaoAtualizar -Trigger $gatilhoAtualizar `
        -Settings $configAtualizar -Principal $quem -Force | Out-Null
}

Etapa 'Conferindo (a primeira subida inicia a calculadora e pode levar alguns minutos)'
$respondeu = $false
for ($i = 0; $i -lt 60 -and -not $respondeu; $i++) {
    Start-Sleep -Seconds 5
    try { $respondeu = (Invoke-WebRequest 'http://127.0.0.1:8000/login' -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200 }
    catch { }
}
if (-not $respondeu) {
    throw "O sistema não respondeu em 127.0.0.1:8000. Veja $(Join-Path $Pasta 'dados\logs\servidor.log')."
}
if ($versao) { Set-Content -Path $arquivoVersao -Value $versao -Encoding ASCII }
if (Test-Path $arquivoFalhou) { Remove-Item $arquivoFalhou -Force }
if ($Automatico) {
    Write-Host "Atualizado para a versão $versao em $(Get-Date -Format 'dd/MM/yyyy HH:mm')." -ForegroundColor Green
    exit 0
}

$hostPublico = $Endereco -replace '^https://', ''
Write-Host "`nPronto nesta máquina: http://127.0.0.1:8000 (só daqui)." -ForegroundColor Green
Write-Host @"

Falta o túnel da Cloudflare, feito por quem tem a conta (uma vez só):
  1. Cloudflare > Networking > Tunnels > Create a tunnel (https://dash.cloudflare.com/?to=/:account/tunnels).
  2. Escolha Windows, instale o cloudflared que ela oferece e rode AQUI, num terminal de administrador novo, o
     comando que ela mostra (cloudflared.exe service install ...). Ele traz o token do túnel: não compartilhe.
  3. Routes > Add route > Published application: $hostPublico  ->  Service URL http://127.0.0.1:8000
Depois disso: $Endereco

Logs: $(Join-Path $Pasta 'dados\logs\servidor.log')
Atualização: automática, pela tarefa "$TAREFA_ATUALIZAR" (log em $(Join-Path $Pasta 'dados\logs\atualizacao.log')).
Se uma versão falhar ao atualizar sozinha, rode este script de novo, com o mesmo comando.
"@
