param(
    [string]$City = "hyderabad",
    [int]$Limit = 10,
    [string]$Cookie = ""
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

# Export venue_code|url pairs from SQLite
$theatres = python -c "import sqlite3; c=sqlite3.connect('data/monitor.db'); [print(f'{r[0]}|{r[1]}') for r in c.execute('SELECT venue_code, url FROM catalog_theatres WHERE city=? ORDER BY name LIMIT ?', ('$City'.lower(), $Limit))]"

if (-not $theatres) {
    Write-Host "No theatres found in data/monitor.db for city '$City'. Click 'Sync City Data' first." -ForegroundColor Yellow
    exit 1
}

$headers = @{
    "User-Agent"      = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    "Accept"          = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    "Accept-Language" = "en-IN,en-US;q=0.9,en;q=0.8"
}
if ($Cookie) {
    $headers["Cookie"] = $Cookie
}

$outMap = @{}
if (Test-Path "data\theatre_screens.json") {
    try {
        $existing = Get-Content "data\theatre_screens.json" -Raw | ConvertFrom-Json
        foreach ($prop in $existing.PSObject.Properties) {
            $outMap[$prop.Name] = @($prop.Value)
        }
    } catch {}
}

foreach ($line in $theatres) {
    $parts = $line -split "\|", 2
    $vCode = $parts[0].Trim()
    $url = $parts[1].Trim()
    Write-Host "Fetching $vCode ($url)..." -NoNewline

    try {
        $resp = Invoke-WebRequest -Uri $url -Headers $headers -TimeoutSec 20 -UseBasicParsing
        $html = $resp.Content
        if ($html -match "Attention Required! \| Cloudflare" -or $html -match "Sorry, you have been blocked") {
            Write-Host " BLOCKED (Cloudflare)" -ForegroundColor Red
        } else {
            $tmpFile = [System.IO.Path]::GetTempFileName()
            [System.IO.File]::WriteAllText($tmpFile, $html, [System.Text.Encoding]::UTF8)
            $screensJson = python -c "import json, sys; from bms_parser import parse_bms_response; txt=open(sys.argv[1], encoding='utf-8').read(); res=parse_bms_response('text/html', txt, sys.argv[2], 'cinema'); print(json.dumps(sorted({s.screen for s in res.showtimes if s.screen})))" $tmpFile $url
            Remove-Item $tmpFile -ErrorAction SilentlyContinue
            $screens = $screensJson | ConvertFrom-Json
            if ($screens.Count -gt 0) {
                $outMap[$vCode] = @($screens)
                Write-Host " OK ($($screens.Count) screens: $($screens -join ', '))" -ForegroundColor Green
            } else {
                Write-Host " OK (0 active screens found)" -ForegroundColor Yellow
            }
        }
    } catch {
        Write-Host " ERROR ($($_.Exception.Message))" -ForegroundColor Red
    }

    Start-Sleep -Milliseconds 1500
}

$outMap | ConvertTo-Json -Depth 4 | Set-Content -Path "data\theatre_screens.json" -Encoding UTF8
Write-Host "`nSaved results to data\theatre_screens.json" -ForegroundColor Cyan
