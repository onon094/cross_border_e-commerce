param(
    [ValidateSet("configure", "status", "clear")]
    [string]$Action = "configure",
    [string]$ActorId = "zen-studio~1688-wholesale-scraper",
    [string]$CredentialPath = "",
    [string]$PythonExe = "D:\Anaconda\Anaconda3\envs\ecommerce_agent\python.exe"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$env:PYTHONPATH = Join-Path $RepoRoot "src"
if ($CredentialPath) {
    $env:APIFY_CREDENTIAL_PATH = $CredentialPath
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
    $secTok = Read-Host "Please enter Apify API Token (hidden input)" -AsSecureString
    $plainTok = ConvertFrom-SecureStringPlain $secTok
    try {
        if ([string]::IsNullOrWhiteSpace($plainTok)) {
            throw "API Token cannot be empty"
        }
        $payload = @{
            api_token = $plainTok.Trim()
            actor_id = $ActorId.Trim()
        } | ConvertTo-Json -Compress

        $pyLines = @(
            "import json, sys"
            "from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import save_apify_credentials, get_apify_status"
            "data = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))"
            "path = save_apify_credentials(data['api_token'], actor_id=data['actor_id'])"
            "status = get_apify_status(path=path)"
            "print('Saved Apify credential (DPAPI):', status['credential_path'])"
            "print('Status:', json.dumps(status, ensure_ascii=False))"
        ) -join "`n"

        $payload | & $PythonExe -X utf8 -c $pyLines
    } finally {
        $plainTok = $null
        Remove-Variable secTok -ErrorAction SilentlyContinue
    }
} elseif ($Action -eq "status") {
    & $PythonExe -X utf8 -c "import json; from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import get_apify_status; print(json.dumps(get_apify_status(), ensure_ascii=False, indent=2))"
} elseif ($Action -eq "clear") {
    & $PythonExe -X utf8 -c "from ecommerce_agent_platform.infrastructure.sourcing.apify_1688_client import clear_apify_credentials; print('cleared' if clear_apify_credentials() else 'not_found')"
}
