# Windows owner access to the private VPN Imperia stand.
[CmdletBinding()]
param([switch]$Check)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$target = 'test.klac.website'
$url = "https://$target/admin/bridge"
$key = Join-Path $env:USERPROFILE '.ssh\imperiavpn'
$ssh = Join-Path $env:WINDIR 'System32\OpenSSH\ssh.exe'
$chrome = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $chrome -or -not (Test-Path -LiteralPath $key -PathType Leaf)) {
    throw 'Нужны Chrome или Edge и ключ .ssh\imperiavpn.'
}
$connection = @('-F','NUL','-o','IdentitiesOnly=yes','-o','BatchMode=yes',
    '-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=12','-o','ServerAliveInterval=20',
    '-o','ServerAliveCountMax=3','-i',$key,'-p','2922','root@109.172.47.69')
$forward = @('-N','-o','ExitOnForwardFailure=yes','-L','127.0.0.1:18443:127.0.0.1:443') + $connection
$forward = $forward | ForEach-Object { '"' + $_ + '"' }
$tunnel = Start-Process -FilePath $ssh -ArgumentList $forward -WindowStyle Hidden -PassThru
$password = $null
function Clear-ImperiaClipboard {
    if ($password -and ((Get-Clipboard -Raw) -ceq $password)) { [Windows.ApplicationModel.DataTransfer.Clipboard]::Clear() }
}
try {
    Write-Host 'Подключение к VPN Imperia…'
    $ready = $false
    for ($i=0; $i -lt 12; $i++) {
        Start-Sleep -Milliseconds 500
        if ($tunnel.HasExited) { throw 'Проверьте доступ по SSH и закройте предыдущий сеанс на порту 18443.' }
        $socket = [Net.Sockets.TcpClient]::new()
        try {
            $socket.Connect('127.0.0.1',18443)
            $ready = $true
            break
        } catch [Net.Sockets.SocketException] { continue } finally { $socket.Dispose() }
    }
    if (-not $ready -or $tunnel.HasExited) { throw 'Нет подключения к админке.' }
    $code = & curl.exe -q --noproxy '*' --connect-to "${target}:443:127.0.0.1:18443" --max-time 30 -sS -o NUL -w '%{http_code}' $url
    if ($LASTEXITCODE -ne 0 -or $code -ne '200' -or $tunnel.HasExited) { throw 'Не удалось проверить HTTPS.' }
    $profile = Join-Path $env:LOCALAPPDATA 'VPN-Imperia\AdminBrowser'
    $browserArgs = @('--incognito','--no-first-run','--no-default-browser-check','--no-proxy-server',
        '--disable-background-networking','--disable-sync', ('--user-data-dir="' + $profile + '"'),
        ('--host-resolver-rules="MAP ' + $target + ':443 127.0.0.1:18443"'), $url)
    if ($chrome.EndsWith('msedge.exe')) { $browserArgs[0] = '--inprivate' }
    $options = [Windows.ApplicationModel.DataTransfer.ClipboardContentOptions,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]::new()
    $options.IsAllowedInHistory = $false
    $options.IsRoamable = $false
    $data = [Windows.ApplicationModel.DataTransfer.DataPackage,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]::new()
    $clipboard = [Windows.ApplicationModel.DataTransfer.Clipboard,Windows.ApplicationModel.DataTransfer,ContentType=WindowsRuntime]
    if ($Check) {
        Write-Host 'SSH + HTTPS OK'
        return
    }
    $reply = & $ssh @connection '/usr/local/sbin/imperia-owner'
    if ($LASTEXITCODE -ne 0) { throw 'Проверьте доступ по SSH и белый список IP.' }
    $entry = $reply | ConvertFrom-Json
    $reply = $null
    if ($entry.link -cnotmatch '^[A-Za-z0-9_-]{43}$') { throw 'Не удалось создать защищённую ссылку.' }
    $browserArgs[-1] = $url + '#' + $entry.link
    $password = $entry.password
    $entry = $null
    if ($password) {
        if ($password -cnotmatch '^[a-f0-9]{64}$') { throw 'Неверный формат одноразового пароля.' }
        $data.SetText($password)
        if (-not $clipboard::SetContentWithOptions($data, $options)) { throw 'Буфер обмена недоступен.' }
        Write-Host 'Первый вход. Нажмите Ctrl+V в течение 90 секунд и создайте постоянный пароль.'
    } else {
        Write-Host 'Введите свой постоянный пароль.'
    }
    $data = $null
    $browser = Start-Process -FilePath $chrome -ArgumentList $browserArgs -PassThru
    Write-Host 'Оставьте это окно открытым. Чтобы завершить работу, выйдите из админки и закройте отдельное окно браузера.'
    if (-not $browser.WaitForExit(90000)) {
        Clear-ImperiaClipboard
        $password = $null
        $browser.WaitForExit()
    }
} finally {
    if (-not $tunnel.HasExited) { $tunnel.Kill(); $tunnel.WaitForExit() }
    Clear-ImperiaClipboard
    $password = $null
}
