# Windows PowerShell 5.1. Desktop entry for the test master only.
[CmdletBinding()]
param(
    [switch] $Check,
    [ValidatePattern('^[0-9]{1,3}(\.[0-9]{1,3}){3}$')]
    [string] $IPv4
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$sshExe = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
$key = Join-Path $env:USERPROFILE '.ssh\imperiavpn'
$login = 'https://test.klac.website/admin'
$code = $null
$copied = $false
$exitStatus = 0
$stage = 'Не удалось подготовить окно входа.'

function Set-ImperiaEntryClipboard([string] $Value) {
    # Exclude this item from both Win+V history and cross-device sync.
    $winClipboard = [Windows.ApplicationModel.DataTransfer.Clipboard,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]
    $options = [Windows.ApplicationModel.DataTransfer.ClipboardContentOptions,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]::new()
    $options.IsAllowedInHistory = $false
    $options.IsRoamable = $false
    $item = [Windows.ApplicationModel.DataTransfer.DataPackage,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]::new()
    $item.SetText($Value)
    for ($i = 0; $i -lt 4; $i++) {
        if ($winClipboard::SetContentWithOptions($item,$options)) { return }
        Start-Sleep -Milliseconds 100
    }
    throw 'Clipboard unavailable'
}

function Clear-ImperiaEntryClipboard([string] $Value) {
    try {
        if ($Value -and ((Get-Clipboard -Raw) -ceq $Value)) {
            [Windows.ApplicationModel.DataTransfer.Clipboard,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]::Clear()
        }
    } catch { Write-Warning 'Не удалось очистить буфер обмена. Скопируйте другой текст.' }
}

try {
    if (!$Check) { $Host.UI.RawUI.WindowTitle = 'VPN Imperia | Вход в админку' }
    $stage = 'Проверьте наличие OpenSSH и ключа .ssh\imperiavpn.'
    if (!(Test-Path -LiteralPath $sshExe -PathType Leaf) -or !(Test-Path -LiteralPath $key -PathType Leaf)) { throw 'SSH' }
    $params = @('-F','NUL','-T','-o','BatchMode=yes','-o','IdentitiesOnly=yes',
        '-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=12','-o','ConnectionAttempts=1',
        '-o','ServerAliveInterval=10','-o','ServerAliveCountMax=3','-i',$key,
        '-p','2922','root@109.172.47.69','/usr/local/sbin/imperia-admin-entry','--json')
    if ($IPv4) {
        $stage = 'Введите один IPv4-адрес без маски.'
        if ([Net.IPAddress]::Parse($IPv4).ToString() -cne $IPv4) { throw 'IPv4' }
        $params += $IPv4
    }
    Write-Host 'VPN Imperia   /   Обновляю доступ по SSH...' -ForegroundColor Cyan
    $stage = 'Проверьте SSH, подтверждённый ключ хоста и доступность службы входа на Beget.'
    $raw = & $sshExe @params
    if ($LASTEXITCODE -ne 0) { throw 'SSH' }
    $stage = 'Ответ сервера не прошёл проверку.'
    $entry = $raw | ConvertFrom-Json
    $raw = $null
    if ($entry.code -cnotmatch '^IM-[A-Za-z0-9_-]{43}$' -or $entry.url -cne $login -or
        $entry.ip -notmatch '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' -or ($IPv4 -and $IPv4 -cne $entry.ip)) { throw 'Response' }
    $deadline = [DateTimeOffset]::FromUnixTimeSeconds([long]$entry.expires).ToLocalTime()
    $code = $entry.code
    Write-Host ("Разрешён {0}/32. Старые клиентские IP и подсети удалены." -f $entry.ip) -ForegroundColor Green
    $entry = $null
    if ($Check) {
        $stage = 'Не удалось подключить интерфейс защищённого буфера Windows.'
        $test = [Windows.ApplicationModel.DataTransfer.ClipboardContentOptions,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]::new()
        $test.IsAllowedInHistory = $false
        $test.IsRoamable = $false
        Write-Host 'SSH OK. Формат кода и адрес проверены. Браузер и буфер обмена не затронуты.'
    } else {
        Write-Host ''
        Write-Host ("Одноразовый код    {0}" -f $code) -ForegroundColor Yellow
        Write-Host ("Действует 5 минут, до {0:HH:mm:ss} по местному времени." -f $deadline)
        Write-Host $login
        try {
            Set-ImperiaEntryClipboard $code
            $copied = $true
            Write-Host 'Код скопирован. Вставьте его в поле входа (Ctrl+V) и нажмите «Войти».' -ForegroundColor Green
        } catch {
            Write-Warning 'Не удалось скопировать код автоматически. Скопируйте строку вручную.'
        }
        try { Start-Process -FilePath $login }
        catch { Write-Warning 'Откройте указанный адрес в браузере.' }
        Write-Host 'После входа нажмите Enter, чтобы очистить код из буфера и закрыть окно.'
        do {
            if ($copied -and [DateTimeOffset]::Now -ge $deadline) {
                Clear-ImperiaEntryClipboard $code
                $copied = $false
                Write-Host 'Время действия кода истекло. При необходимости запустите файл снова.'
            }
            Start-Sleep -Milliseconds 200
        } until ([Console]::KeyAvailable -and [Console]::ReadKey($true).Key -eq [ConsoleKey]::Enter)
    }
} catch {
    $exitStatus = 1
    Write-Host $stage -ForegroundColor Red
    if (!$Check) { [void](Read-Host 'Нажмите Enter для выхода') }
} finally {
    if ($copied) { Clear-ImperiaEntryClipboard $code }
    $raw = $null
    $entry = $null
    $code = $null
}
exit $exitStatus
