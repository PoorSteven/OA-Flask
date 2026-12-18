# 本地改完 → 一条命令上传 + 重启
# 前置：本机能免密 ssh 到服务器（配置步骤见 README.md 末尾）
#   .\deploy.ps1              上传并重启
#   .\deploy.ps1 -DryRun      只列出会传哪些文件，不动服务器
param(
    [string]$Server     = "192.168.70.49",
    [string]$User       = "root",
    [string]$RemotePath = "/www/wwwroot/OA-Flask",
    [string]$Py         = "D:\Python\python.exe",
    # 留空 = 让服务器自己挑（systemd → supervisor → start.sh）
    [string]$RestartCmd = "",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
# BatchMode=yes：没配免密就直接失败，不会卡在输入框等密码
$SSH_OPT = @("-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8")
$TARGET  = "${User}@${Server}"

# 1. 上传前本地编译检查：有语法错就不传，免得把线上搞挂
& $Py -m compileall -q . 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "本地编译未通过，已中止（先修语法：$Py -m compileall .）" -ForegroundColor Red
    exit 1
}

# 2. 不传的：缓存、编辑器目录、git、服务器自己的 .env、已生成的页面、日志、本地压缩包
#    .env 里是服务器数据库密码，本地不许覆盖它
#    参数数组直接传给 tar，不走 shell，中文/通配符都不会被转码
$excl = @(
    "--exclude=__pycache__", "--exclude=*.pyc", "--exclude=.git", "--exclude=.idea",
    "--exclude=.workbuddy", "--exclude=.env", "--exclude=venv", "--exclude=data",
    "--exclude=logs", "--exclude=*.log", "--exclude=*.zip",
    "--exclude=deploy.ps1", "--exclude=app copy.py", "--exclude=app*证*.py"
)

# 1.5 R-09 版本与发布记录：构建时写 version.json（版本 + git 短提交号），随包上传
$verFile = Join-Path $PSScriptRoot "version.json"
$ver = if ($env:APP_VERSION) { $env:APP_VERSION.Trim() } else { "1.0.0" }
$commit = "unknown"
try {
    $g = (& git rev-parse --short HEAD 2>$null)
    if ($LASTEXITCODE -eq 0 -and $g) { $commit = ("$g").Trim() }
} catch {}
if (-not $DryRun) {
    @{ version = $ver; commit = $commit; built_at = (Get-Date -Format "yyyy-MM-dd HH:mm:ss") } |
        ConvertTo-Json -Compress | Set-Content -Encoding utf8 $verFile
    Write-Host "version.json -> v$ver ($commit)" -ForegroundColor DarkGray
}

$tmp = Join-Path $env:TEMP "oa-deploy.tgz"
try {
    # 3. 本地打包（不用管道，避开 Windows 下二进制流被转码的问题）
    tar -czf $tmp @excl . 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "打包失败" }

    if ($DryRun) {
        Write-Host "DryRun — 将上传：" -ForegroundColor Cyan
        (& tar -tzf $tmp) -replace "`r", "" | Out-Host
        exit 0
    }

    # 4. 先验免密，避免打包白做、也避免 ssh 卡在密码提示
    ssh @SSH_OPT -n $TARGET "echo ok" 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "无法免密登录 $TARGET — 按 README.md「改完怎么上线」配置密钥后重试"
    }

    # 5. 传包 → 远端解包 → 重启（分两步，第二步 stdin 空闲才能后台拉起进程）
    scp @SSH_OPT $tmp "${TARGET}:/tmp/oa-deploy.tgz"
    if ($LASTEXITCODE -ne 0) { throw "上传失败" }

    $restart = if ($RestartCmd) { $RestartCmd } else {
        "systemctl restart oa-permit-api 2>/dev/null || supervisorctl restart oa-permit-api 2>/dev/null || (pkill -f gunicorn.app:app; sleep 1; nohup bash start.sh >/dev/null 2>&1 </dev/null &)"
    }
    # 远端重启后写一条发布记录（R-09）：用服务器上的 python3 读取已落盘的 version.json
    $rec = "python3 config.py record-deploy '$env:USERNAME' 2>/dev/null || true"
    $remote = "mkdir -p $RemotePath && cd $RemotePath && tar -xzf /tmp/oa-deploy.tgz && rm -f /tmp/oa-deploy.tgz && $restart && $rec"
    ssh @SSH_OPT -n $TARGET $remote 2>&1 |
        Where-Object { $_ -notmatch 'post-quantum|store now|openssh.com/pq' } | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "远端解包或重启失败" }

    Write-Host "OK 已同步到 $TARGET`:$RemotePath 并重启" -ForegroundColor Green
    Write-Host "验证： curl -s -o /dev/null -w '%{http_code}\n' http://$Server/" -ForegroundColor DarkGray
}
catch {
    Write-Host "✘ $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "  排查： ssh ${User}@${Server}" -ForegroundColor Yellow
    Write-Host "         systemctl status oa-permit-api; journalctl -u oa-permit-api -n 50 --no-pager" -ForegroundColor Yellow
    exit 1
}
finally {
    Remove-Item $tmp -ErrorAction SilentlyContinue
}

# ponytail: tar 是覆盖式同步，本地删掉的文件服务器上会残留；哪天要干净同步换 rsync --delete
