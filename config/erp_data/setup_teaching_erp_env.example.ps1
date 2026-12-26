# 教学 ERP 只读联调｜本地 PowerShell 安全配置模板（仅当前终端有效）
#
# 安全规则：
# 1. 不要把真实 AppId、AppSecret 或 Token 写入本文件、源码或 Git 仓库。
# 2. 不要关闭 HTTPS 证书与主机名校验，也不要导入系统全局信任库。
# 3. 仅在老师独立确认证书指纹或提供可信 CA 文件后，才填写 ERP_CA_BUNDLE。
#
# 用法（在需要执行联调的 PowerShell 窗口中逐行运行或点选执行）：
#   . .\config\erp_data\setup_teaching_erp_env.example.ps1

Set-StrictMode -Version Latest

# 1. 基础地址（必须 https:// 且保留 /lingxing-erp 前缀）
$inputBaseUrl = Read-Host "请输入 ERP_BASE_URL（示例：https://erp.example.invalid/lingxing-erp）"
if (-not $inputBaseUrl.StartsWith("https://")) {
    throw "ERP_BASE_URL 必须使用 https:// 协议"
}
$env:ERP_BASE_URL = $inputBaseUrl.Trim().TrimEnd("/")

# 2. 凭据安全输入（不回显、不写入磁盘或命令历史）
$secAppId = Read-Host "请输入 ERP_APP_ID" -AsSecureString
$env:ERP_APP_ID = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secAppId)
)
Remove-Variable secAppId

$secAppSecret = Read-Host "请输入 ERP_APP_SECRET" -AsSecureString
$env:ERP_APP_SECRET = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secAppSecret)
)
Remove-Variable secAppSecret

# 3. 可选：老师已确认的可信 CA/服务端 PEM 证书路径（不修改系统信任库）
$inputCa = Read-Host "请输入已确认的 ERP_CA_BUNDLE 文件路径（受公共 CA 信任域名可留空）"
if ($inputCa.Trim()) {
    $resolvedCa = Resolve-Path -LiteralPath $inputCa.Trim() -ErrorAction Stop
    if (-not (Test-Path -LiteralPath $resolvedCa.Path -PathType Leaf)) {
        throw "ERP_CA_BUNDLE 不是有效的可读文件"
    }
    $env:ERP_CA_BUNDLE = $resolvedCa.Path
} else {
    Remove-Item Env:ERP_CA_BUNDLE -ErrorAction SilentlyContinue
}

# 4. 确认可用于精确单 SKU 只读联调的商品编号
$inputSku = Read-Host "请输入老师确认的精确 ERP_DEMO_SKU"
if ($inputSku.Trim()) {
    $env:ERP_DEMO_SKU = $inputSku.Trim()
}

# 5. 仅输出存在性与长度核对，绝不回显凭据值
Write-Host "=== ERP 环境变量检查（不打印值）==="
foreach ($name in @("ERP_BASE_URL", "ERP_APP_ID", "ERP_APP_SECRET", "ERP_CA_BUNDLE", "ERP_DEMO_SKU")) {
    $val = [Environment]::GetEnvironmentVariable($name, "Process")
    if ($val) {
        Write-Host "  $name : 已配置（len=$($val.Length)）"
    } else {
        Write-Host "  $name : 未配置"
    }
}
