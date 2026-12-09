<#
找盒子 —— 在局域网里找出工智助手盒子的 IP。

## 为什么需要这个脚本

盒子换一个网络，IP 就变；按名字找（`gongzhi.local` / `gongzhi`）靠 mDNS / LLMNR，
**两者都要组播**，而很多路由器会拦（小米路由器默认设置就拦）。
2026-09-27 实测：网线直连时 `gongzhi.local` 通，换成 Wi-Fi 路由器就不通，
**而单播一切正常**。所以「靠名字登录」不能当交付形态的主路径。

这个脚本走的是**不依赖任何现场配置**的路子：问本机所在的每个网段
「你是不是工智助手」（认 `GET /api/box` 返回的 `app` 字段）。

## ★ 名字通了也照样扫，别在第一颗命中上 exit

2026-09-27 踩到的：笔记本开着 ICS、盒子网线也插着的时候，`gongzhi.local`
会**解析成功**，解出来的是 ICS 那个地址（`192.168.137.x`）。第一版在这里
`exit 0`，于是**根本扫不到**盒子自己 Wi-Fi 上那个地址（`192.168.1.100`）。

两个地址当时都能用，但**耐久度差得远**：

- ICS 那个只在**这台笔记本**上有效，而且 ICS 一掉就没了（笔记本重启后
  `SharedAccess` 是手动启动、不会自己起来 —— 见 README）
- Wi-Fi 那个在同一网络里的任何设备上都能用，也不依赖笔记本

所以脚本**把所有确认过的地址都收齐再报**，并且把 ICS 网段单独标出来。

## 用法

双击 `find-box.bat` 就行。或者在 PowerShell 里：

    .\find-box.ps1                       # 自动扫本机所在的所有网段
    .\find-box.ps1 -Port 8000
    .\find-box.ps1 -Subnet 192.168.31.   # 指定网段（不指定就自动）

## 设计取舍

- **不用 ping 探活**：Windows 防火墙默认挡 ICMP，很多机器 ping 不通但端口开着。
  直接连 TCP 更准，而且 254 个连接是并发发出去的，几百毫秒就完事。
- **指纹认 `app` 字段，不认端口**：8000 上可能跑着别的东西。
- **兜底认 `/api/kb/status` 的 `capabilities`**：那是 2026-09-24 就有的接口，
  所以跑旧代码的盒子也认得出来。这里刻意选**纯 ASCII** 的特征字段 ——
  PowerShell 5.1 解码非 ASCII 响应体要看对方有没有声明 charset，靠不住。
#>
[CmdletBinding()]
param(
    [int]$Port = 8000,
    [string[]]$Subnet = @(),
    [int]$ConnectTimeoutMs = 400
)

$ErrorActionPreference = 'Continue'
$APP_ID = 'gongzhi-assistant'

# Windows 的 ICS（Internet 连接共享）固定用这个网段。
# 走它的地址**只在这台笔记本上有效**，而且笔记本一重启共享就可能不再起来。
$ICS_PREFIX = '192.168.137.'

function Say([string]$Text, [string]$Color = 'Gray') {
    Write-Host $Text -ForegroundColor $Color
}

function Head([string]$Text) {
    Write-Host ''
    Write-Host "== $Text" -ForegroundColor Cyan
}

function Is-Ics([string]$IP) { $IP.StartsWith($ICS_PREFIX) }

# 问一个 IP / 一台主机「你是不是工智助手」。是就返回信息，不是就返回 $null。
function Get-BoxAt([string]$IP) {
    # 首选：盒子自报身份（2026-09-27 起）
    #
    # ⚠️ 这里**不能**在认不出就 `return $null`。踩过：盒子跑的是旧代码时，
    #    `/api/box` 会落到 SPA 兜底路由上，**返回 200 + index.html 而不是 404**，
    #    于是 `Invoke-RestMethod` 不报错、返回一个字符串，`$r.app` 是 $null ——
    #    如果这时候 return，兜底那一步就永远走不到了。
    try {
        $r = Invoke-RestMethod -Uri "http://${IP}:$Port/api/box" -TimeoutSec 3 -ErrorAction Stop
        if ($r.app -eq $APP_ID) {
            return [pscustomobject]@{
                IP = $IP; Hostname = $r.hostname; Version = $r.version; Exact = $true
            }
        }
    } catch { }

    # 兜底：更早的版本没有 /api/box。`capabilities` 是纯 ASCII，解码不会出岔子。
    try {
        $k = Invoke-RestMethod -Uri "http://${IP}:$Port/api/kb/status" -TimeoutSec 3 -ErrorAction Stop
        if ($k.capabilities -and ($k.capabilities -contains 'ingest')) {
            return [pscustomobject]@{
                IP = $IP; Hostname = '(旧版本，无 /api/box)'; Version = '(未知)'; Exact = $false
            }
        }
    } catch { }
    return $null
}

$found = [System.Collections.Generic.List[object]]::new()

function Add-Box($Info) {
    if ($null -eq $Info) { return }
    if ($found | Where-Object { $_.IP -eq $Info.IP }) { return }
    $found.Add($Info)
}

# ── 1. 先试名字（快，且有些现场只剩这条路）──────────────────────
# 但**不在这里收工**：名字解出来的很可能是 ICS 那个地址。见文件头的说明。
Head '先试名字解析（组播通的话这条路能命中，但不一定是最耐久的那个）'
$named = @()
foreach ($name in @('gongzhi.local', 'gongzhi')) {
    try {
        $addrs = @([System.Net.Dns]::GetHostAddresses($name) |
                   Where-Object { $_.AddressFamily -eq 'InterNetwork' })
        if ($addrs.Count -gt 0) {
            foreach ($a in $addrs) {
                Say "  $name -> $($a.IPAddressToString)"
                $named += $a.IPAddressToString
            }
        } else {
            Say "  $name 解析不到 IPv4（可能只有 IPv6 链路本地，那个跨不了路由器）"
        }
    } catch {
        Say "  $name 解析不了（现场拦了组播，正常，往下扫网段）"
    }
}

foreach ($ip in ($named | Select-Object -Unique)) {
    Add-Box (Get-BoxAt $ip)
}

# ── 2. 定出要扫的网段 ──────────────────────────────────────────
$mine = @()
if ($Subnet.Count -gt 0) {
    $prefixes = $Subnet
} else {
    Head '本机在哪些网段'
    $prefixes = @()
    foreach ($a in (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue)) {
        $ip = $a.IPAddress
        # 排掉回环和 169.254.*（那是 DHCP 没拿到地址时的自分配，扫了也没用）
        if ($ip -like '127.*' -or $ip -like '169.254.*') { continue }
        # 排掉 /31 和 /32：那是点对点链路（Tailscale、VPN 隧道），
        # 网段里只有它自己，扫了纯属浪费。
        if ($a.PrefixLength -ge 31) { continue }
        $mine += $ip
        # ⚠️ 掩码小于 /24 的（比如 /16）不能整段扫 —— 六万多个地址会跑到天荒地老。
        #    退化成「该 IP 所在的 /24」，这是能找到盒子的最小范围。
        $octets = $ip.Split('.')
        $prefix = "$($octets[0]).$($octets[1]).$($octets[2])."
        if ($a.PrefixLength -lt 24) {
            Say "  $ip/$($a.PrefixLength) —— 网段太大，只扫 ${prefix}0/24"
        } else {
            Say "  $ip/$($a.PrefixLength)"
        }
        $prefixes += $prefix
    }
    $prefixes = @($prefixes | Select-Object -Unique)
    if ($prefixes.Count -eq 0) {
        Say '  没有可用的 IPv4 网段 —— 这台机器的网络可能没起来。' 'Red'
        exit 1
    }
    Say "  本机地址：$($mine -join ', ')"
}

# ── 3. 并发扫：把所有 TCP 连接一起发出去，再统一等 ──────────────
# 不用 ping：Windows 防火墙默认挡 ICMP，会漏掉活着的机器。
Head "扫描 $($prefixes -join ' ')（端口 $Port）"

$targets = @()
foreach ($p in $prefixes) {
    foreach ($n in 1..254) { $targets += "$p$n" }
}
$targets = @($targets | Where-Object { $mine -notcontains $_ } | Select-Object -Unique)
Say "  共 $($targets.Count) 个地址"

$pending = @()
foreach ($ip in $targets) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($ip, $Port)
        $pending += [pscustomobject]@{ IP = $ip; Client = $client; Task = $task }
    } catch {
        $client.Dispose()
    }
}

# 连接已经全部并发发出去了。现在按一个总时限收结果：谁先回来算谁。
$deadline = (Get-Date).AddMilliseconds($ConnectTimeoutMs * 3 + 1500)
$live = @()
foreach ($p in $pending) {
    $left = [int]($deadline - (Get-Date)).TotalMilliseconds
    if ($left -lt 1) { $left = 1 }
    $ok = $false
    try { $ok = $p.Task.Wait($left) -and $p.Client.Connected } catch { $ok = $false }
    if ($ok) { $live += $p.IP }
    $p.Client.Dispose()
}

Say "  端口开着的主机：$(if ($live.Count) { $live -join ', ' } else { '（无）' })"

# ── 4. 逐个确认身份 ────────────────────────────────────────────
if ($live.Count -gt 0) { Head '确认哪个是工智助手' }
foreach ($ip in $live) {
    $box = Get-BoxAt $ip
    if ($box) { Add-Box $box } else { Say "  $ip 端口是开的，但不是工智助手" }
}

# ── 5. 报告 ────────────────────────────────────────────────────
if ($found.Count -eq 0) {
    Head '没找到'
    Say '按可能性从高到低排查：' 'Yellow'
    Say '  1. 盒子和这台电脑在不在同一个网络？（连的是同一个 Wi-Fi 吗）'
    Say '  2. 路由器的「AP 隔离 / 客户端隔离」有没有开着？开着的话同一 Wi-Fi 下也互相看不见。'
    Say '  3. 盒子是不是没开机？（看盒子上的电源灯）'
    Say '  4. 服务在不在跑？盒子接了显示器的话，本机敲：systemctl status gongzhi-web'
    Say '  5. 换过端口的话：.\find-box.ps1 -Port <端口>'
    Say '  6. 知道网段就直接指定：.\find-box.ps1 -Subnet 192.168.31.'
    exit 1
}

Write-Host ''
Write-Host '  ╔══════════════════════════════════════════╗' -ForegroundColor Green
Write-Host '  ║            找 到 盒 子 了                ║' -ForegroundColor Green
Write-Host '  ╚══════════════════════════════════════════╝' -ForegroundColor Green

# 排序：**不走 ICS 的排前面**。ICS 那个只在这台笔记本上有效，
# 而且笔记本重启后共享可能不再自动起来——优先给老师一个耐久点的地址。
$ranked = @($found | Sort-Object @{ Expression = { Is-Ics $_.IP } })

foreach ($b in $ranked) {
    Write-Host ''
    Say "  地址：    http://$($b.IP):$Port" $(if (Is-Ics $b.IP) { 'Yellow' } else { 'Green' })
    Say "  主机名：  $($b.Hostname)"
    Say "  版本：    $($b.Version)"
    Say "  打开：    http://$($b.IP):$Port/knowledge" 'White'
    if (Is-Ics $b.IP) {
        Say '  ⚠️ 这是笔记本共享（ICS）出来的网段，只有在这台笔记本上、' 'Yellow'
        Say '     且共享开着的时候才能用。笔记本一重启共享就可能不再起来。' 'Yellow'
    }
    if (-not $b.Exact) {
        Say '  ⚠️ 这个盒子跑的是旧版本代码（没有 /api/box），建议重新部署一次。' 'Yellow'
    }
}

if ($found.Count -gt 1) {
    Write-Host ''
    Say '  ⚠️ 找到了多个地址——这说明盒子同时挂在两条线上。' 'Yellow'
    Say '     优先用**不带上面那条 ICS 警告**的那个：换台设备、' 'Yellow'
    Say '     或者笔记本重启之后，它还能用。' 'Yellow'
}

Write-Host ''
