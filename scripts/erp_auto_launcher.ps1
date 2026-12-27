param(
    [ValidateSet("configure", "status", "clear", "disable", "enable", "start")]
    [string]$Action = "start",
    [string]$HostAddr = "127.0.0.1",
    [int]$Port = 8518,
    [string]$PythonExe = "D:\Anaconda\Anaconda3\envs\ecommerce_agent\python.exe",
    [string]$ProfilePath = "",
    [string]$SqlitePath = "",
    [string]$DemoSku = ""
)

$ErrorActionPreference = "Stop"
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$env:PYTHONPATH = Join-Path $RepoRoot "src"
$env:NO_PROXY = "localhost,127.0.0.1,::1"
if ($ProfilePath) { $env:ERP_CREDENTIAL_PROFILE_PATH = $ProfilePath }
if ($SqlitePath) {
    $env:ERP_DATA_SQLITE_PATH = $SqlitePath
} elseif (-not $env:ERP_DATA_SQLITE_PATH) {
    $env:ERP_DATA_SQLITE_PATH = Join-Path $env:LOCALAPPDATA "ecommerce_agent_platform\erp_cache.sqlite3"
}

function ConvertFrom-SecureStringPlain([Security.SecureString]$Sec) {
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Sec)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

if ($Action -eq "configure") {
    $baseUrl = Read-Host "请输入 ERP HTTPS 基础地址（须保留 /lingxing-erp 前缀，如 https://erp.example.com/lingxing-erp）"
    $tenantId = Read-Host "请输入租户标识 tenant_id（回车默认 default）"
    if ([string]::IsNullOrWhiteSpace($tenantId)) { $tenantId = "default" }
    $trustMode = Read-Host "证书信任模式 system_ca / ca_bundle / pinned_cert（回车默认 system_ca）"
    if ([string]::IsNullOrWhiteSpace($trustMode)) { $trustMode = "system_ca" }
    $caBundle = ""
    $certSha = ""
    if ($trustMode -eq "ca_bundle" -or $trustMode -eq "pinned_cert") {
        $caBundle = Read-Host "请输入可信 CA/证书文件本地路径（.pem/.crt）"
    }
    if ($trustMode -eq "pinned_cert") {
        $certSha = Read-Host "请输入老师独立确认的证书 SHA256 指纹（切勿自动照抄未确认的观测值）"
    }
    $ttlRaw = Read-Host "缓存时效秒数（回车默认 300）"
    $ttl = if ($ttlRaw -match '^\d+$') { [int]$ttlRaw } else { 300 }

    $secId = Read-Host "请输入 ERP AppId（隐藏输入）" -AsSecureString
    $secSecret = Read-Host "请输入 ERP AppSecret（隐藏输入）" -AsSecureString
    $plainId = ConvertFrom-SecureStringPlain $secId
    $plainSecret = ConvertFrom-SecureStringPlain $secSecret
    try {
        $payload = @{
            base_url = $baseUrl.Trim()
            app_id = $plainId
            app_secret = $plainSecret
            tenant_id = $tenantId.Trim()
            trust_mode = $trustMode.Trim()
            ca_bundle = if ([string]::IsNullOrWhiteSpace($caBundle)) { $null } else { $caBundle.Trim() }
            confirmed_cert_sha256 = if ([string]::IsNullOrWhiteSpace($certSha)) { $null } else { $certSha.Trim() }
            cache_ttl_seconds = $ttl
            demo_sku = $DemoSku
        } | ConvertTo-Json -Compress

        # 仅通过标准输入管道传给当前用户 DPAPI 加密，不落地明文、不进命令行参数与日志
        $payload | & $PythonExe -X utf8 -c @"
import json, sys
from ecommerce_agent_platform.infrastructure.erp.credential_store import ErpProfile, save_erp_profile
from ecommerce_agent_platform.infrastructure.erp.readonly_client import ErpReadOnlyClient
data = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
profile = ErpProfile(
    base_url=data['base_url'],
    app_id=data['app_id'],
    app_secret=data['app_secret'],
    tenant_id=data['tenant_id'],
    trust_mode=data['trust_mode'],
    ca_bundle=data['ca_bundle'],
    confirmed_cert_sha256=data['confirmed_cert_sha256'],
    cache_ttl_seconds=data['cache_ttl_seconds'],
    enabled=True,
)
path = save_erp_profile(profile)
print('已加密保存 ERP 配置（不含明文）：', path)
client = ErpReadOnlyClient(auth_config=profile.to_auth_config(), tenant_id=profile.tenant_id, account_id=profile.account_scope_id)
report = client.run_connection_probe(single_sku=(data.get('demo_sku') or None))
print(json.dumps(report, ensure_ascii=False, indent=2))
"@
    } finally {
        $plainId = $null
        $plainSecret = $null
        $payload = $null
        Remove-Variable secId, secSecret -ErrorAction SilentlyContinue
    }
    exit $LASTEXITCODE
}

if ($Action -eq "status") {
    & $PythonExe -X utf8 -c "import json; from ecommerce_agent_platform.infrastructure.erp.credential_store import load_erp_profile; p=load_erp_profile(); print(json.dumps(p.sanitized_summary() if p else {'configured':False}, ensure_ascii=False, indent=2))"
    exit $LASTEXITCODE
}

if ($Action -eq "clear") {
    & $PythonExe -X utf8 -c "from ecommerce_agent_platform.infrastructure.erp.credential_store import clear_erp_profile; print('已清除本机 ERP 凭据' if clear_erp_profile() else '未发现已保存的 ERP 凭据')"
    exit $LASTEXITCODE
}

if ($Action -eq "disable" -or $Action -eq "enable") {
    $flag = if ($Action -eq "enable") { "True" } else { "False" }
    & $PythonExe -X utf8 -c "import json; from ecommerce_agent_platform.infrastructure.erp.credential_store import update_erp_profile_enabled; p=update_erp_profile_enabled($flag); print(json.dumps(p.sanitized_summary() if p else {'configured':False}, ensure_ascii=False, indent=2))"
    exit $LASTEXITCODE
}

# start：自动加载 DPAPI 保存的 ERP 配置；保留当前终端已有的 DEEPSEEK_API_KEY
Write-Host "启动教学 ERP 自动接入 Web 服务：http://$HostAddr`:$Port/（独立端口，不停止既有服务；DeepSeek 密钥保持独立配置）"
Set-Location $RepoRoot
& $PythonExe -X utf8 (Join-Path $RepoRoot "run_web_demo.py") --host $HostAddr --port $Port
