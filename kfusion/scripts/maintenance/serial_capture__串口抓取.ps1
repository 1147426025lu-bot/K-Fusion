<#
serial_capture.ps1 - read the Pi serial console (USB-TTL on COMx) and log it.

Why ASCII-only: PowerShell 5.1 decodes a BOM-less .ps1 as ANSI (GBK on zh-CN),
so UTF-8 Chinese literals would turn into mojibake. Keep everything ASCII.

Usage:
  # passive capture 30 s, hammer Enter so an alive console prints a prompt
  .\serial_capture.ps1 -Port COM11 -Seconds 30

  # when the box looks hung: send serial BREAK + SysRq key
  .\serial_capture.ps1 -Port COM11 -SysRq w -Seconds 30   # blocked tasks
  .\serial_capture.ps1 -Port COM11 -SysRq t -Seconds 30   # all tasks
  .\serial_capture.ps1 -Port COM11 -SysRq h -Seconds 10   # SysRq help

Verdict guide:
  login: / pi@raspberrypi / $  -> box alive, problem is only networking
  Killed / hung task / Oops / Unable to handle -> we caught the actual fault
  0 bytes                     -> kernel is not printing (UART off, or board dead)
#>
param(
    [string]$Port = "COM11",
    [int]$Baud = 115200,
    [int]$Seconds = 30,
    [string]$Out = "",
    [string]$SysRq = ""
)

$ErrorActionPreference = "Stop"

if (-not $Out) {
    $root = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path))
    $dir = Join-Path $root "results\serial"
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $Out = Join-Path $dir ("serial_" + (Get-Date -Format "yyyyMMdd_HHmmss") + ".log")
}

$sp = New-Object System.IO.Ports.SerialPort $Port, $Baud, "None", 8, "One"
$sp.ReadTimeout = 200
$sp.WriteTimeout = 800
$sp.DtrEnable = $true
$sp.RtsEnable = $true
$sp.NewLine = "`r"

try {
    $sp.Open()
} catch {
    "OPEN FAILED on $Port : " + $_.Exception.Message
    "  - Code 45 / phantom device  -> USB-TTL adapter is not plugged in"
    "  - Access denied            -> another program (PuTTY etc.) holds the port"
    exit 2
}

"port=$Port baud=$Baud seconds=$Seconds out=$Out"
if ($sp.IsOpen) { "opened OK" }

$sb = New-Object System.Text.StringBuilder
$started = Get-Date
$log  = New-Object System.Collections.Generic.List[string]
$log.Add("# serial capture  port=$Port baud=$Baud start=" + $started.ToString("yyyy-MM-dd HH:mm:ss"))
if ($SysRq) { $log.Add("# sysrq key requested: $SysRq") }

# ---- SysRq over serial: BREAK (>250 ms) then the magic key ----
if ($SysRq) {
    try {
        $sp.BreakState = $true
        Start-Sleep -Milliseconds 450
        $sp.BreakState = $false
        Start-Sleep -Milliseconds 120
        $sp.Write($SysRq)
        $log.Add("# BREAK + '" + $SysRq + "' sent at " + (Get-Date).ToString("HH:mm:ss"))
        "sent BREAK + SysRq '$SysRq'"
    } catch {
        "sysrq send failed: " + $_.Exception.Message
    }
}

# ---- drain whatever the kernel already buffered / is printing now ----
function Drain {
    param($port, $builder, $lines, $stamp)
    $n = $port.BytesToRead
    if ($n -le 0) { return 0 }
    $buf = New-Object byte[] $n
    $got = $port.Read($buf, 0, $n)
    $txt = [System.Text.Encoding]::ASCII.GetString($buf, 0, $got)
    [void]$builder.Append($txt)
    $lines.Add("[" + $stamp.ToString("HH:mm:ss.fff") + "] " + $txt.Replace("`r", "").TrimEnd("`n"))
    return $got
}

$pokeAt = @(1, 6, 12, 20)
$poked = 0
$total = 0

while (((Get-Date) - $started).TotalSeconds -lt $Seconds) {
    $elapsed = ((Get-Date) - $started).TotalSeconds
    if ($poked -lt $pokeAt.Count -and $elapsed -ge $pokeAt[$poked]) {
        try { $sp.Write("`r") } catch { }
        $poked++
    }
    try {
        $total += (Drain -port $sp -builder $sb -lines $log -stamp (Get-Date))
    } catch {
        $log.Add("# read error: " + $_.Exception.Message)
    }
    Start-Sleep -Milliseconds 120
}

# final drain
try { $total += (Drain -port $sp -builder $sb -lines $log -stamp (Get-Date)) } catch { }
try { $sp.Close() } catch { }

$log.Add("# total bytes=$total")
Set-Content -Path $Out -Value $log -Encoding UTF8

""
"=== captured $total bytes -> $Out ==="
$log | Where-Object { $_ -notmatch "^#" } | ForEach-Object { $_ }

$flat = $sb.ToString()
""
"=== verdict ==="
if ($total -eq 0) {
    "NO OUTPUT at all. UART console is silent: either not wired to the right pins,"
    "or the board is not running (PWR LED). Try -SysRq h to rule out a quiet idle kernel."
} elseif ($flat -match "login:|Password:|pi@raspberrypi|^\\$ " -or $flat -match "\]\s*\$") {
    "CONSOLE ALIVE - got a shell/login prompt. Networking is the only broken part."
} elseif ($flat -match "Kernel panic|Internal error|Unable to handle|Oops|hung task|BUG:|watchdog|Call trace|rcu_sched") {
    "FAULT CAPTURED - see the lines above. That is where it is stuck."
} else {
    "Output seen but nothing decisive; paste the log or re-run with -SysRq w."
}
