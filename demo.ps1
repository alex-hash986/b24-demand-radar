$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    uv venv --allow-existing --python 3.11
    if ($LASTEXITCODE -ne 0) { throw 'Could not prepare Python environment' }
    uv pip install --python .venv/Scripts/python.exe -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'Could not install dependencies' }

    $database = "build/demo-$([guid]::NewGuid().ToString('N')).sqlite3"
    Write-Host "Demo database: $database"
    function Invoke-DemoStep {
        & .venv/Scripts/python.exe -m src --db $database @args
        if ($LASTEXITCODE -ne 0) { throw 'Demo step failed' }
    }

    Invoke-DemoStep init-db
    Invoke-DemoStep mock-avito
    Invoke-DemoStep analyze --mode deterministic
    Invoke-DemoStep override --account avito_1 --thread mock-04 --field budget --value 4200
    Invoke-DemoStep mock-avito --followup
    Invoke-DemoStep analyze --mode deterministic
    Invoke-DemoStep b24-sync --dry-run
    Invoke-DemoStep export-excel --fallback-category-price 3500
}
finally {
    Pop-Location
}
