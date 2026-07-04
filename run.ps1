$ErrorActionPreference = "Stop"

if (-not $env:HOST) {
  $env:HOST = "0.0.0.0"
}

if (-not $env:PORT) {
  $env:PORT = "8000"
}

python .\app.py
