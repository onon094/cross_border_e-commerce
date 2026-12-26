# 教学 ERP 只读联调｜本地 PowerShell 安全配置模板（仅当前终端有效）
#
# 安全规则：
# 1. 不要把真实 AppId、AppSecret 或 Token 写入本文件、源码或 Git 仓库。
# 2. 不要关闭 HTTPS 证书与主机名校验，也不要导入系统全局信任库。
# 3. 仅在老师独立确认证书指纹或提供可信 CA 文件后，才填写 ERP_CA_BUNDLE。
# 4. 全部输入先校验通过后再一次性写入当前进程环境变量；任何校验失败均保留原配置不变。
#
# 交互用法（在需要执行联调的 PowerShell 窗口执行）：
#   . .\config\erp_data\setup_teaching_erp_env.example.ps1
#
# 自动化/离线测试用法（仅传虚构值，不会回显或落盘）：
#   . .\config\erp_data\setup_teaching_erp_env.example.ps1 -BaseUrl "https://erp.example.invalid/lingxing-erp" -AppId $secId -AppSecret $secSecret -CaBundle "" -DemoSku "" -NonInteractive

param(
    [string]$BaseUrl,
    [SecureString]$AppId,
    [SecureString]$AppSecret,
    [string]$CaBundle,
    [string]$DemoSku,
    [switch]$NonInteractive
)

Set-StrictMode -Version Latest

function ConvertFrom-SecureStringSafe {
    param([Parameter(Mandatory = $true)][SecureString]$SecureValue)
    $bstr = [IntPtr]::Zero
    try {
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecureValue)
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        if ($bstr -ne [IntPtr]::Zero) {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
        }
    }
}

# 1. 收集并校验全部输入（此阶段严禁修改任何 $env:ERP_*）
if (-not $PSBoundParameters.ContainsKey("BaseUrl")) {
    if ($NonInteractive) { throw "缺少 BaseUrl 参数" }
    $BaseUrl = Read-Host "请输入 ERP_BASE_URL（示例：https://erp.example.invalid/lingxing-erp）"
}
$pendingBaseUrl = if ($null -ne $BaseUrl) { $BaseUrl.Trim().TrimEnd("/") } else { "" }
if (-not $pendingBaseUrl) {
    throw "ERP_BASE_URL 不能为空（原环境变量未改动）"
}
$parsedUri = $null
if (-not [Uri]::TryCreate($pendingBaseUrl, [UriKind]::Absolute, [ref]$parsedUri)) {
    throw "ERP_BASE_URL 不是有效地址（原环境变量未改动）"
}
if ($parsedUri.Scheme.ToLowerInvariant() -ne "https") {
    throw "ERP_BASE_URL 必须使用 https:// 协议（原环境变量未改动）"
}
if ($parsedUri.UserInfo -or $parsedUri.Query -or $parsedUri.Fragment) {
    throw "ERP_BASE_URL 禁止包含内嵌账号、查询参数或片段（原环境变量未改动）"
}

if (-not $PSBoundParameters.ContainsKey("AppId")) {
    if ($NonInteractive) { throw "缺少 AppId 参数" }
    $AppId = Read-Host "请输入 ERP_APP_ID" -AsSecureString
}
$pendingAppId = if ($null -ne $AppId) { ConvertFrom-SecureStringSafe -SecureValue $AppId } else { "" }
if (-not $pendingAppId.Trim()) {
    throw "ERP_APP_ID 不能为空（原环境变量未改动）"
}

if (-not $PSBoundParameters.ContainsKey("AppSecret")) {
    if ($NonInteractive) { throw "缺少 AppSecret 参数" }
    $AppSecret = Read-Host "请输入 ERP_APP_SECRET" -AsSecureString
}
$pendingAppSecret = if ($null -ne $AppSecret) { ConvertFrom-SecureStringSafe -SecureValue $AppSecret } else { "" }
if (-not $pendingAppSecret.Trim()) {
    throw "ERP_APP_SECRET 不能为空（原环境变量未改动）"
}

if (-not $PSBoundParameters.ContainsKey("CaBundle")) {
    if ($NonInteractive) {
        $CaBundle = ""
    } else {
        $CaBundle = Read-Host "请输入已确认的 ERP_CA_BUNDLE 文件路径（受公共 CA 信任域名可留空）"
    }
}
$pendingCa = $null
$rawCa = if ($null -ne $CaBundle) { $CaBundle.Trim() } else { "" }
if ($rawCa) {
    $resolved = Resolve-Path -LiteralPath $rawCa -ErrorAction SilentlyContinue
    if ($null -eq $resolved -or -not (Test-Path -LiteralPath $resolved.Path -PathType Leaf)) {
        throw "ERP_CA_BUNDLE 指定的文件不存在或不可读（原环境变量未改动）"
    }
    try {
        $stream = [System.IO.File]::Open($resolved.Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        $stream.Dispose()
    } catch {
        throw "ERP_CA_BUNDLE 指定的文件无法读取（原环境变量未改动）"
    }
    $pendingCa = $resolved.Path
}

if (-not $PSBoundParameters.ContainsKey("DemoSku")) {
    if ($NonInteractive) {
        $DemoSku = ""
    } else {
        $DemoSku = Read-Host "请输入老师确认的精确 ERP_DEMO_SKU（留空将清除旧值）"
    }
}
$rawSku = if ($null -ne $DemoSku) { $DemoSku.Trim() } else { "" }
$pendingSku = if ($rawSku) { $rawSku } else { $null }

# 2. 全部校验通过后，一次性应用至当前进程环境变量（留空的 CA / SKU 显式清除旧值）
$env:ERP_BASE_URL = $pendingBaseUrl
$env:ERP_APP_ID = $pendingAppId
$env:ERP_APP_SECRET = $pendingAppSecret
if ($null -ne $pendingCa) {
    $env:ERP_CA_BUNDLE = $pendingCa
} else {
    Remove-Item Env:ERP_CA_BUNDLE -ErrorAction SilentlyContinue
}
if ($null -ne $pendingSku) {
    $env:ERP_DEMO_SKU = $pendingSku
} else {
    Remove-Item Env:ERP_DEMO_SKU -ErrorAction SilentlyContinue
}

Remove-Variable pendingAppId, pendingAppSecret -ErrorAction SilentlyContinue

# 3. 仅输出是否配置（绝不输出凭据值或长度）
Write-Host "=== ERP 环境变量检查（仅显示状态，不打印值或长度）==="
foreach ($name in @("ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET", "ERP_CA_BUNDLE", "ERP_DEMO_SKU")) {
    $val = [Environment]::GetEnvironmentVariable($name, "Process")
    if ($val) {
        Write-Host "  $name : 已配置"
    } else {
        Write-Host "  $name : 未配置"
    }
}
