param(
    [ValidateSet("configure", "status", "clear")]
    [string]$Action = "configure",
    [string]$BaseUrl = "https://api.tmapi.top",
    [string]$CredentialPath = "",
    [string]$PythonExe = "D:\Anaconda\Anaconda3\envs\ecommerce_agent\python.exe"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$env:PYTHONPATH = Join-Path $RepoRoot "src"
if ($CredentialPath) {
    $env:TMAPI_CREDENTIAL_PATH = $CredentialPath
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
    $secKey = Read-Host "Please enter TMAPI apikey (hidden input)" -AsSecureString
    $plainKey = ConvertFrom-SecureStringPlain $secKey
    try {
        if ([string]::IsNullOrWhiteSpace($plainKey)) {
            throw "apikey cannot be empty"
        }
        $payload = @{
            api_key = $plainKey.Trim()
            base_url = $BaseUrl.Trim()
        } | ConvertTo-Json -Compress

        $pyLines = @(
            "import json, sys"
            "from ecommerce_agent_platform.infrastructure.sourcing.tmapi_1688_client import save_tmapi_credentials, get_tmapi_status"
            "data = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))"
            "path = save_tmapi_credentials(data['api_key'], base_url=data['base_url'])"
            "status = get_tmapi_status(path=path)"
            "print('Saved TMAPI credential (DPAPI):', status['credential_path'])"
            "print('Status:', json.dumps(status, ensure_ascii=False))"
        ) -join "`n"

        $payload | & $PythonExe -X utf8 -c $pyLines
    } finally {
        $plainKey = $null
        Remove-Variable secKey -ErrorAction SilentlyContinue
    }
} elseif ($Action -eq "status") {
    & $PythonExe -X utf8 -c "import json; from ecommerce_agent_platform.infrastructure.sourcing.tmapi_1688_client import get_tmapi_status; print(json.dumps(get_tmapi_status(), ensure_ascii=False, indent=2))"
} elseif ($Action -eq "clear") {
    & $PythonExe -X utf8 -c "from ecommerce_agent_platform.infrastructure.sourcing.tmapi_1688_client import clear_tmapi_credentials; print('cleared' if clear_tmapi_credentials() else 'not_found')"
}
