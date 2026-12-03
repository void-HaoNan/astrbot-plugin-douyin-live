# 安装 AstrBot 插件（大肥鱼直播控制台交付包专用）
# 用法：
#   .\install_astrbot_plugins.ps1 -List                      # 只看有哪些插件、什么版本
#   .\install_astrbot_plugins.ps1                            # 全部装（默认）
#   .\install_astrbot_plugins.ps1 -Plugins douyin_live       # 只装直播适配
#   .\install_astrbot_plugins.ps1 -Plugins douyin_live,stt_compat
#   .\install_astrbot_plugins.ps1 -Hub "D:\大肥鱼直播控制台"   # 指定主包目录
#   .\install_astrbot_plugins.ps1 -SkipMiddleware            # 装翻唱但不动中间层
#
# 做五件事：
#   1) 只复制你选中的插件到 %USERPROFILE%\data\plugins\
#   2) 旧目录先挪到插件目录**外面**备份（带时间戳），安装失败可回滚
#      —— 不能放在 plugins\ 里：AstrBot 会把 astrbot_plugin_xxx.bak-* 也当插件加载，
#         启动就报 ModuleNotFoundError（2026-11-13 实机踩过）。
#   3) 在每个插件目录写 hub_dir.txt（内容是主包根目录），供插件找 data
#   4) 装了翻唱插件时，把 chorus-mw 放到 <主包>\_deps\chorus-mw，并把路径写进插件配置
#   5) 打印版本核对结果（版本从各插件 metadata.yaml 现读，不写死）

[CmdletBinding()]
param(
    [string]$Hub = "",
    [string]$PluginsRoot = "$env:USERPROFILE\data\plugins",
    [string[]]$Plugins = @(),
    [switch]$List,
    [switch]$SkipMiddleware
)

$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path

# 插件目录名 → 好记的短名（-Plugins 里用短名）
$ShortNames = @{
    "astrbot_plugin_douyin_live"    = "douyin_live"
    "astrbot_plugin_stt_compat"     = "stt_compat"
    "astrbot_plugin_chorus_cover"   = "chorus_cover"
}
$Descriptions = @{
    "astrbot_plugin_douyin_live"  = "直播适配：弹幕/麦克风/点歌/气泡（必装）"
    "astrbot_plugin_stt_compat"   = "语音识别兼容：腾讯云/豆包/讯飞接成 STT 提供商"
    "astrbot_plugin_chorus_cover" = "RVC 翻唱：点歌后切副歌、变声、混音（需要中间层）"
}

function Find-Hub {
    $candidates = @(
        "D:\大肥鱼直播控制台",
        "C:\大肥鱼直播控制台",
        "D:\live",
        (Join-Path $env:USERPROFILE "大肥鱼直播控制台")
    )
    foreach ($c in $candidates) {
        if (Test-Path (Join-Path $c "hub.py")) { return $c }
    }
    return ""
}

function Read-PluginVersion($dir) {
    $meta = Join-Path $dir "metadata.yaml"
    if (-not (Test-Path $meta)) { return "未知" }
    $line = Select-String -Path $meta -Pattern '^version:\s*(.+)$' | Select-Object -First 1
    if ($line) { return $line.Matches[0].Groups[1].Value.Trim() }
    return "未知"
}

# 目录里有哪些插件（同时支持目录形态和旧 zip 形态）
$pluginDirs = @(Get-ChildItem $Here -Directory | Where-Object { $_.Name -like "astrbot_plugin_*" })
if (-not $pluginDirs) {
    $zip = Get-ChildItem $Here -File -Filter "AstrBot插件-交付-*.zip" |
           Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($zip) {
        $temp = Join-Path $env:TEMP ("astrbot-plugins-" + (Get-Date -Format "HHmmss"))
        Write-Host ("当前目录没有解压好的插件，自动解包：{0}" -f $zip.Name) -ForegroundColor DarkGray
        Expand-Archive -Path $zip.FullName -DestinationPath $temp -Force
        $Here = $temp
        $pluginDirs = @(Get-ChildItem $Here -Directory | Where-Object { $_.Name -like "astrbot_plugin_*" })
    }
}
if (-not $pluginDirs) {
    Write-Host "这个目录里没有插件（找不到 astrbot_plugin_*）" -ForegroundColor Red
    exit 1
}

if ($List) {
    Write-Host ""
    Write-Host "可选插件：" -ForegroundColor Cyan
    foreach ($dir in $pluginDirs) {
        $short = $ShortNames[$dir.Name]
        if (-not $short) { $short = $dir.Name }
        $desc = $Descriptions[$dir.Name]
        if (-not $desc) { $desc = "" }
        Write-Host ("  {0,-14} {1,-10} {2}" -f $short, (Read-PluginVersion $dir.FullName), $desc)
    }
    if (Test-Path (Join-Path $Here "chorus-mw")) {
        Write-Host ("  {0,-14} {1,-10} {2}" -f "chorus-mw", "(中间层)", "翻唱要用；装了 chorus_cover 会自动放到主包 _deps")
    }
    Write-Host ""
    Write-Host "用法：-Plugins douyin_live,stt_compat   不写就是全装" -ForegroundColor DarkGray
    exit 0
}

if (-not $Hub) {
    $Hub = Find-Hub
    if (-not $Hub) {
        Write-Host "找不到主包目录，请用 -Hub 指定，例如：" -ForegroundColor Yellow
        Write-Host '  .\install_astrbot_plugins.ps1 -Hub "D:\大肥鱼直播控制台"'
        exit 1
    }
}

$Hub = (Resolve-Path $Hub).Path
if (-not (Test-Path (Join-Path $Hub "hub.py"))) {
    Write-Host "这不是主包目录（缺少 hub.py）：$Hub" -ForegroundColor Red
    exit 1
}

# 按 -Plugins 过滤
$selected = @()
if ($Plugins.Count -eq 0) {
    $selected = $pluginDirs
} else {
    foreach ($wanted in $Plugins) {
        # -File 调用时 "a,b" 不会被拆成数组，这里自己按逗号分
        foreach ($piece in ($wanted -split ',')) {
            $key = $piece.Trim()
            $hit = $pluginDirs | Where-Object {
                $_.Name -eq $key -or $_.Name -eq ("astrbot_plugin_" + $key) -or $ShortNames[$_.Name] -eq $key
            }
            if (-not $hit) {
                Write-Host ("不认识这个插件：{0}（用 -List 看可选项）" -f $key) -ForegroundColor Red
                exit 1
            }
            foreach ($item in $hit) { if ($selected -notcontains $item) { $selected += $item } }
        }
    }
}

Write-Host "主包：$Hub"
Write-Host "插件目录：$PluginsRoot"
Write-Host ("本次安装：{0}" -f (($selected | ForEach-Object { $ShortNames[$_.Name] }) -join ", "))

if (-not (Test-Path $PluginsRoot)) {
    New-Item -ItemType Directory -Force -Path $PluginsRoot | Out-Null
}

# 备份放到插件目录外面：AstrBot 会扫描 plugins\ 下所有目录，.bak-* 会被当成插件加载
$BackupRoot = Join-Path (Split-Path $PluginsRoot -Parent) "plugin-backups"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$installed = @{}

foreach ($dir in $selected) {
    $target = Join-Path $PluginsRoot $dir.Name
    if (Test-Path $target) {
        if (-not (Test-Path $BackupRoot)) { New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null }
        $backup = Join-Path $BackupRoot ("{0}-{1}" -f $dir.Name, $stamp)
        Move-Item $target $backup
        Write-Host ("旧版本已备份到插件目录外：{0}" -f (Split-Path $backup -Leaf)) -ForegroundColor DarkGray
    }
    Copy-Item $dir.FullName $target -Recurse -Force
    Set-Content -Path (Join-Path $target "hub_dir.txt") -Value $Hub -Encoding UTF8 -NoNewline
    $version = Read-PluginVersion $target
    $installed[$dir.Name] = $version
    Write-Host ("已安装 {0}（版本 {1}）" -f $dir.Name, $version) -ForegroundColor Green
}

# 翻唱插件：把中间层放到 <主包>\_deps\chorus-mw
$chorusInstalled = $installed.ContainsKey("astrbot_plugin_chorus_cover")
$mwSrc = Join-Path $Here "chorus-mw"
if ($chorusInstalled -and -not $SkipMiddleware) {
    if (-not (Test-Path $mwSrc)) {
        Write-Host "包里没有 chorus-mw，翻唱会起不来（可在插件设置里指到已有的中间层目录）" -ForegroundColor Yellow
    } else {
        $mwTarget = Join-Path $Hub "_deps\chorus-mw"
        if (Test-Path $mwTarget) {
            $mwBackup = Join-Path $BackupRoot ("chorus-mw-" + $stamp)
            if (-not (Test-Path $BackupRoot)) { New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null }
            Move-Item $mwTarget $mwBackup
            Write-Host ("旧中间层已备份：{0}" -f (Split-Path $mwBackup -Leaf)) -ForegroundColor DarkGray
        }
        New-Item -ItemType Directory -Force -Path (Split-Path $mwTarget -Parent) | Out-Null
        Copy-Item $mwSrc $mwTarget -Recurse -Force
        Write-Host ("中间层已放到：{0}" -f $mwTarget) -ForegroundColor Green

        # 把路径写进插件配置（AstrBot 停着的时候写才有效，运行中会被它内存里的配置覆盖）
        $cfgPath = Join-Path $env:USERPROFILE "data\config\astrbot_plugin_chorus_cover_config.json"
        $astrBotUp = $false
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $client.Connect("127.0.0.1", 6186)
            $astrBotUp = $true
            $client.Close()
        } catch { }
        if ($astrBotUp) {
            Write-Host "AstrBot 正在运行，配置写入会被它覆盖；请在插件设置里把「中间层目录」改成上面这个路径" -ForegroundColor Yellow
        } elseif (Test-Path $cfgPath) {
            try {
                $cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $cfg | Add-Member -NotePropertyName chorus_dir -NotePropertyValue $mwTarget -Force
                $cfg | ConvertTo-Json -Depth 20 | Set-Content $cfgPath -Encoding UTF8
                Write-Host "已把中间层目录写进插件配置（重启 AstrBot 生效）" -ForegroundColor Green
            } catch {
                Write-Host ("写插件配置失败，请在插件设置里手动填：{0}" -f $_.Exception.Message) -ForegroundColor Yellow
            }
        } else {
            Write-Host "还没生成翻唱插件配置，启动 AstrBot 后在插件设置里把「中间层目录」指到上面的路径" -ForegroundColor DarkGray
        }
    }
}

$liveVersion = $installed["astrbot_plugin_douyin_live"]
Write-Host ""
Write-Host "下一步：重启 AstrBot，然后看 http://127.0.0.1:8897/health 的 plugin 字段"
if ($liveVersion) {
    Write-Host ("  version 应为 {0}（本次装的就是这个版本），ok 应为 true" -f $liveVersion)
} else {
    Write-Host "  version 应等于刚装上的 astrbot_plugin_douyin_live 版本，ok 应为 true"
}
Write-Host ("  旧版本备份目录：{0}" -f $BackupRoot)

# ---- 顺手把第三方依赖路径写进设置（省得用户去设置页手填两项）----
# 交付目录结构：<交付>\third_party\gpt-sovits、<交付>\third_party\AstrBot\astrbot-run.cmd
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$third = Join-Path $ScriptDir "third_party"
$ttsDir = Join-Path $third "gpt-sovits"
$astBot = Join-Path $third "AstrBot\astrbot-run.cmd"
$hasTts = Test-Path (Join-Path $ttsDir "api_v2.py")
$hasAst = Test-Path $astBot
if ($hasTts -or $hasAst) {
    $py = Join-Path $Hub "runtime\python.exe"
    if (-not (Test-Path $py)) {
        Write-Host "找不到主包运行时，跳过依赖路径写入（可在设置页手填）" -ForegroundColor Yellow
    } else {
        $lines = @("import sys", ("sys.path.insert(0, r'" + $Hub + "')"),
                   "from lib import settings")
        if ($hasTts) { $lines += ("settings.set('path.tts_dir', r'" + $ttsDir + "')") }
        if ($hasAst) { $lines += ("settings.set('path.astrbot_exe', r'" + $astBot + "')") }
        $code = $lines -join "; "
        $env:PYMSS_DATA_DIR = Join-Path $Hub "data"
        try {
            & $py -X utf8 -c $code 2>&1 | Out-Null
            Write-Host "已写入依赖路径（设置页可见，重启控制台后生效）：" -ForegroundColor Green
            if ($hasTts) { Write-Host ("  path.tts_dir     = {0}" -f $ttsDir) }
            if ($hasAst) { Write-Host ("  path.astrbot_exe = {0}" -f $astBot) }
        } catch {
            Write-Host ("写依赖路径失败（可在设置页手填）：{0}" -f $_.Exception.Message) -ForegroundColor Yellow
        }
    }
}
