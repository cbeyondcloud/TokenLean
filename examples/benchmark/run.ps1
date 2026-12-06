# One-command token-savings benchmark (Windows / PowerShell).
#
# Self-contained: checks prerequisites, creates config + a proxy key if missing,
# starts (and can rebuild) the local stack, then runs the benchmark. Depends only
# on the repo's docker-compose.yml + config template - not on scripts/.
#
#   .\examples\benchmark\run.ps1                  # run (starts stack if needed; the proxy image
#                                                 #   is always rebuilt from your checkout - a
#                                                 #   cached no-op when nothing changed)
#   .\examples\benchmark\run.ps1 --rebuild        # rebuild EVERY image, not just the proxy
#   .\examples\benchmark\run.ps1 --quality-check  # also assert each answer's curated facts
#                                                 #   (proves the savings did not hurt quality)
#   .\examples\benchmark\run.ps1 --limit 5        # pass-through args go to run_benchmark.py
#   .\examples\benchmark\run.ps1 --no-pin-config  # measure the LIVE config as-is (see run.sh)
#   .\examples\benchmark\run.ps1 --restore        # put back a config left pinned by a killed run
#   .\examples\benchmark\run.ps1 --showcase --quick  # each step on traffic built for it, any
#                                                 #   provider key in .env; ends with report.html
#   .\examples\benchmark\run.ps1 --showcase        # the same on every measure request
#
# Same behaviour as run.sh, including the config pin (examples/benchmark/pin_config.py). Until
# 2026-09-18 this launcher had no pin, so the README's Windows quick-start measured whatever
# config.yaml held - on a fresh clone, one whose G01 sidecar URL does not resolve locally.
#
# Exit status is the runner's: 0 = complete (gate passed if asked), 1 = nothing measured,
# 2 = quality gate failed, 3 = INCOMPLETE (a request failed - not a result).
# With --ab: 2 = fact regression, 3 = spend cap, 4 = asked-for lever never fired, 5 = incomplete.
# It used to exit 0 whatever the runner returned.

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = (Resolve-Path (Join-Path $here "..\..")).Path
Set-Location $repo

function Info($m) { Write-Host "[benchmark] $m" -ForegroundColor Cyan }
function Die($m)  { Write-Host "[benchmark] ERROR: $m" -ForegroundColor Red; exit 1 }

# Separate launcher-only flags from the runner's pass-through args.
#   --ab  run the true A/B harness (run_ab.py: proxy vs direct-to-provider on
#         provider-billed tokens) instead of the single-arm counterfactual.
$rebuild = $false; $keepCache = $false; $runAb = $false; $pinConfig = $true; $restoreOnly = $false
$passArgs = @()
# --steps: savings per proxy step and blended (run_ab.py --workload steps), one tenant per arm.
# --quick = two sessions per scenario; --calibrate = the calibration stage.
$pinProfile = ""; $stepArgs = @()
# --showcase: each step on traffic built for it (run_ab.py --workload showcase). With --quick,
# a few requests per step. Any provider key in .env works; --model picks the model.
$showcase = $false; $quick = $false
foreach ($a in $args) { if ($a -eq "--showcase") { $showcase = $true } }
foreach ($a in $args) {
    if     ($a -eq "--rebuild")       { $rebuild = $true }
    elseif ($a -eq "--keep-cache")    { $keepCache = $true }
    elseif ($a -eq "--ab")            { $runAb = $true }
    elseif ($a -eq "--no-pin-config") { $pinConfig = $false }
    elseif ($a -eq "--restore")       { $restoreOnly = $true }
    elseif ($a -eq "--steps")         { $runAb = $true; $pinProfile = "steps" }
    elseif ($a -eq "--showcase")      { $runAb = $true; $pinProfile = "showcase" }
    elseif ($a -eq "--quick" -and $showcase) { $quick = $true }
    elseif ($a -eq "--quick")         { $runAb = $true; $pinProfile = "steps"; $stepArgs += @("--stage", "quick") }
    elseif ($a -eq "--calibrate")     { $runAb = $true; $pinProfile = "steps"; $stepArgs += @("--stage", "calibrate") }
    else   { $passArgs += $a }
}

# Backups live INSIDE the directory config/.config.yaml.prepin/, one PID-named file per run so
# overlapping runs never share one. The directory is what .gitignore excludes; a sibling FILE
# named `.config.yaml.prepin.<pid>` is not, and checkin-push.sh stages the public repo with
# `git add -A` - so a leftover backup of the operator's live config would have been pushed.
# Any leftover backup (a run killed before its finally block ran) is recovered BEFORE a new
# one is taken, so a stranded pin can never be mistaken for the operator's original config.
$backupDir = "config/.config.yaml.prepin"
$origBackup = "$backupDir/$PID.yaml"
function Get-StrandedBackup {
    $found = @()
    if (Test-Path $backupDir -PathType Container) {
        $found += @(Get-ChildItem -Path $backupDir -Filter "*.yaml" -File -Force -ErrorAction SilentlyContinue)
    }
    $found += @(Get-ChildItem -Path "config" -Filter ".config.yaml.prepin.*" -File -Force -ErrorAction SilentlyContinue)
    if (Test-Path $backupDir -PathType Leaf) { $found += @(Get-Item $backupDir -Force) }   # pre-2026-09-17 layout
    return ($found | Select-Object -First 1)
}
function Remove-EmptyBackupDir {
    if ((Test-Path $backupDir -PathType Container) -and -not (Get-ChildItem $backupDir -Force)) {
        Remove-Item $backupDir -Force
    }
}
function Restore-Stranded {
    $b = Get-StrandedBackup
    if ($b) {
        Info "found $($b.FullName) - a previous run did not restore; recovering your config first"
        Move-Item -Force $b.FullName "config/config.yaml"
        Remove-EmptyBackupDir
        return $true
    }
    return $false
}

if ($restoreOnly) {
    if (Restore-Stranded) {
        docker compose restart proxy *> $null
        Info "config restored."
    } else {
        Info "nothing to restore - no leftover backup under $backupDir/."
    }
    exit 0
}

# The A/B target provider(s), so the pin can route them within their own family.
$abProviders = "openai"
for ($i = 0; $i -lt $passArgs.Count; $i++) {
    if ($passArgs[$i] -eq "--providers" -and ($i + 1) -lt $passArgs.Count) { $abProviders = $passArgs[$i + 1] }
    elseif ($passArgs[$i] -like "--providers=*") { $abProviders = $passArgs[$i].Substring(12) }
}

$dryRun = [bool]($pinProfile -and ($passArgs -contains "--dry-run-cost"))

# 1. Docker present + running ---------------------------------------------------
if (-not $dryRun) {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Die "Docker not found. Install Docker Desktop and retry." }
    docker info *> $null
    if ($LASTEXITCODE -ne 0) { Die "Docker daemon not running. Start Docker Desktop and retry." }
}

# The compose files the running proxy was started from. `up`/`build` with the base file
# alone would replace a commercial-stack proxy (docker-compose.commercial.yml) with the
# OSS image. `restart` and `exec` need no files: they act on the running containers.
$ComposeFiles = @('-f', 'docker-compose.yml')
# Read as JSON: Windows PowerShell strips the inner double quotes of a --format template
# on the way to docker, so `index .Config.Labels "..."` would never match.
$runningFiles = ''
$labelsJson = if ($dryRun) { '' } else { (docker inspect token-opt-proxy --format '{{json .Config.Labels}}' 2>$null) -join '' }
if ($LASTEXITCODE -eq 0 -and $labelsJson) {
    $runningFiles = [string](($labelsJson | ConvertFrom-Json).'com.docker.compose.project.config_files')
}
if ($runningFiles -match 'docker-compose\.commercial\.yml' -and (Test-Path 'docker-compose.commercial.yml')) {
    $ComposeFiles += @('-f', 'docker-compose.commercial.yml')
    Info "the running stack is the commercial one; keeping it (docker-compose.commercial.yml)"
}

# 2. Proxy config - create from template on first run --------------------------
if (-not (Test-Path "config/config.yaml")) {
    if (-not (Test-Path "config/config.yaml.template")) { Die "config/config.yaml.template is missing." }
    Copy-Item "config/config.yaml.template" "config/config.yaml"
    Info "created config/config.yaml from template"
}

# 3. .env + the provider key the proxy uses (LLM_KEY_<PROVIDER>) ---------------
if (-not (Test-Path ".env")) {
    if (Test-Path ".env.template") {
        Copy-Item ".env.template" ".env"
        Die "created .env from .env.template. Put your provider key in it (for example LLM_KEY_OPENAI=sk-..., LLM_KEY_ANTHROPIC=..., LLM_KEY_OPENROUTER=...) and run again."
    }
    Die ".env not found at repo root. Create it with your provider key, e.g. LLM_KEY_OPENAI=sk-..."
}
$envtext = Get-Content ".env" -Raw
$openai = [regex]::Match($envtext, '(?m)^\s*LLM_KEY_OPENAI=(.+)$').Groups[1].Value.Trim()
if ($showcase) {
    # Any provider: the first LLM_KEY_<PROVIDER> with a value, or the provider of --model.
    if (-not [regex]::IsMatch($envtext, '(?m)^\s*(?:export\s+)?LLM_KEY_[A-Z0-9_]+=\s*\S+')) {
        Die "no provider key in .env. Set one, for example LLM_KEY_OPENAI=sk-... or LLM_KEY_ANTHROPIC=... or LLM_KEY_OPENROUTER=..."
    }
    python -c "import httpx, litellm, yaml" 2>$null
    if ($LASTEXITCODE -ne 0) { Die "missing Python packages. Run: pip install -r examples/benchmark/requirements.txt" }
} elseif (-not $openai) { Die "LLM_KEY_OPENAI is empty in .env - the proxy needs it for real OpenAI calls. Set LLM_KEY_OPENAI=sk-... (you can reuse your OPENAI_API_KEY value)." }

# The showcase's model under test: --model, else the first provider key in .env.
if ($showcase) {
    foreach ($line in (Get-Content ".env")) {
        if ($line -match '^\s*(?:export\s+)?(LLM_KEY_[A-Z0-9_]+)\s*=\s*(.*)$') {
            Set-Item -Path "Env:$($matches[1])" -Value $matches[2].Trim().Trim('"').Trim("'")
        }
    }
    $modelArg = @(); $rest = @()
    for ($i = 0; $i -lt $passArgs.Count; $i++) {
        if ($passArgs[$i] -eq "--model" -and ($i + 1) -lt $passArgs.Count) { $modelArg = @("--model", $passArgs[$i + 1]); $i++ }
        else { $rest += $passArgs[$i] }
    }
    $passArgs = $rest
    $showModel = (python examples/benchmark/showcase.py which-model @modelArg)
    if ($LASTEXITCODE -ne 0 -or -not $showModel) { Die "could not choose a model: $showModel" }
    Info "model under test: $showModel"
    $stage = if ($quick) { "quick" } else { "measure" }
    $stepArgs = @("--workload", "showcase", "--showcase-stage", $stage, "--model", $showModel, "--max-spend", "3") + $stepArgs
} elseif ($pinProfile) { $stepArgs = @("--workload", "steps") + $stepArgs }

# A cost preview sends nothing, so it needs no Docker, no stack and no proxy key.
if ($dryRun) {
    python examples/benchmark/run_ab.py @stepArgs @passArgs
    exit $LASTEXITCODE
}

# The local stack's own logins: a fresh clone's .env has none and compose will not start.
python examples/benchmark/fill_logins.py .env
if ($LASTEXITCODE -ne 0) { Die "could not write the local stack passwords into .env" }

# 4. Proxy API key: env -> .env ROI_PROXY_API_KEY_* -> generate (first run) -----
$key = $env:PROXY_API_KEY
# Set PROXY_API_KEY=tok-... in .env to run with a fixed key and pass nothing at the CLI.
if (-not $key) { $key = [regex]::Match($envtext, '(?m)^\s*(?:export\s+)?PROXY_API_KEY=(.+)$').Groups[1].Value.Trim().Trim('"').Trim("'") }
if (-not $key) { $key = [regex]::Match($envtext, '(?m)^\s*(?:export\s+)?ROI_PROXY_API_KEY_\w+=(tok-\S+)\s*$').Groups[1].Value }
# The showcase and per-step runs select a tenant per arm, which needs an ADMIN key. Use the
# benchmark's own admin key, creating it (and adding it to config/local-keys.json, keeping the
# keys already there) when there is none - an existing key file no longer blocks a first run.
if ($showcase) {
    $key = [regex]::Match($envtext, '(?m)^\s*(?:export\s+)?BENCHMARK_ADMIN_KEY=(.+)$').Groups[1].Value.Trim().Trim('"').Trim("'")
    if (-not $key) {
        $bytes = New-Object 'System.Byte[]' 24
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        $key = "tok-" + (($bytes | ForEach-Object { $_.ToString("x2") }) -join "")
        python examples/benchmark/showcase.py add-admin-key $key config/local-keys.json
        if ($LASTEXITCODE -ne 0) { Die "could not add the benchmark admin key to config/local-keys.json" }
        Add-Content -Path ".env" -Value "`n# Added by examples/benchmark/run.ps1: the benchmark's admin key (local stack only)`nBENCHMARK_ADMIN_KEY=$key"
        Info "created a benchmark admin key (saved as BENCHMARK_ADMIN_KEY in .env)"
        $envtext = Get-Content ".env" -Raw
        $rebuild = $true   # the proxy reads its key file on start
    }
}
if ((-not $key) -and (-not (Test-Path "config/local-keys.json"))) {
    Info "no proxy key found - generating a local one"
    $bytes = New-Object 'System.Byte[]' 24
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $key = "tok-" + (($bytes | ForEach-Object { $_.ToString("x2") }) -join "")
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $hash = (($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($key)) | ForEach-Object { $_.ToString("x2") }) -join "")
    # New-format admin key: admin scope lets run_benchmark.py select the tenant via
    # the X-Tenant-ID header (post key-authoritative tenancy). A legacy
    # {"hash":"admin"} string key would resolve to "default" and break the
    # benchmark's t:<tenant>: namespacing + clear-cache cleanup.
    "{`"$hash`": {`"tenant_id`": `"bench`", `"tier`": `"enterprise`", `"admin`": true}}" | Set-Content -Path "config/local-keys.json" -Encoding ascii
    Info "wrote config/local-keys.json (proxy loads it on start)"
    $rebuild = $true   # force a (re)start so the proxy picks up the new key
}
if (-not $key) { Die "No proxy key found and config/local-keys.json already exists (hashes are one-way). Set `$env:PROXY_API_KEY, add ROI_PROXY_API_KEY_* to .env, or run: bash scripts/local/deploy-local.sh" }

function Test-ProxyHealthy {
    try { return (Invoke-WebRequest -Uri "http://localhost:4000/health" -TimeoutSec 3 -UseBasicParsing).StatusCode -eq 200 }
    catch { return $false }
}
function Wait-ProxyHealthy($tries) {
    for ($i = 0; $i -lt $tries; $i++) { if (Test-ProxyHealthy) { return $true }; Start-Sleep -Seconds 3 }
    return $false
}
function Get-ProxyStartedAt {
    $s = docker inspect -f '{{.State.StartedAt}}' token-opt-proxy 2>$null
    if ($LASTEXITCODE -eq 0 -and $s) { return "$s".Trim() }
    return ""
}

$pinned = $false
$rc = 0
try {
    # 5. Pin the config, THEN bring the stack up (see run.sh step 5 for why the order matters:
    #    a cold stack then starts once, on the pinned config, instead of twice).
    if ($pinConfig) {
        if (-not (Test-Path "config/config.yaml.template")) { Die "config/config.yaml.template missing - cannot pin benchmark config (use --no-pin-config to skip)." }
        Restore-Stranded | Out-Null
        if (Test-Path "config/config.yaml") {
            try {
                New-Item -ItemType Directory -Force $backupDir -ErrorAction Stop | Out-Null
                Copy-Item "config/config.yaml" $origBackup -ErrorAction Stop
            }
            catch { Die "could not write $origBackup - refusing to pin without a recoverable backup." }
        }
        Info "pinning benchmark config (enabling G01/G05/G06/G08/G19/G22; disabling G28 CCR)..."
        $pinned = $true   # before the write: a half-written pin must still be restored
        $profileArgs = @(); if ($pinProfile) { $profileArgs = @("--profile", $pinProfile) }
        if ($showcase) { $profileArgs += @("--model", $showModel) }
        python examples/benchmark/pin_config.py --operator-config $origBackup --providers $abProviders @profileArgs
        if ($LASTEXITCODE -ne 0) { Die "failed to generate pinned benchmark config." }
    }

    # The proxy image is rebuilt from the checkout on every run (a cached no-op when unchanged),
    # so a stack built before a `git pull` cannot keep measuring the old code unannounced.
    $before = Get-ProxyStartedAt
    if ($rebuild) {
        Info "building + (re)starting stack (docker compose up -d --build)..."
        docker compose @ComposeFiles up -d --build
        if ($LASTEXITCODE -ne 0) { Die "docker compose up failed. Try: bash scripts/local/deploy-local.sh" }
    } else {
        Info "building the proxy image from your checkout (cached no-op if unchanged)..."
        docker compose @ComposeFiles build --quiet proxy
        if ($LASTEXITCODE -ne 0) { Info "WARNING: proxy image build failed - measuring the EXISTING image, which may not match your checkout." }
        Info "starting stack (docker compose up -d)..."
        docker compose @ComposeFiles up -d
        if ($LASTEXITCODE -ne 0) { Die "docker compose up failed. Try: bash scripts/local/deploy-local.sh" }
    }
    Info "waiting for proxy health..."
    if (-not (Wait-ProxyHealthy 40)) { Die "proxy did not become healthy in ~2min. Check: docker compose logs proxy" }
    $after = Get-ProxyStartedAt
    if ($pinned -and $before -and ($before -eq $after)) {
        # Same process as before the pin: it is still running the operator's config.
        Info "reloading the already-running proxy to load the pinned config..."
        docker compose restart proxy *> $null
        if ($LASTEXITCODE -ne 0) { Die "proxy restart failed while pinning config." }
        if (-not (Wait-ProxyHealthy 40)) { Die "proxy did not become healthy after pinning config. Check: docker compose logs proxy" }
    }
    if ($pinned) { Info "proxy healthy (pinned benchmark config active)" } else { Info "proxy healthy" }
    # The compression sidecar loads its model before it serves, so /health answers only when it
    # is ready; a new volume downloads the model first. Without this wait the first steps run
    # with compression refused (#246).
    Info "waiting for the compression sidecar (loads its model on first start)..."
    $sidecarOk = $false
    for ($i = 0; $i -lt 100 -and -not $sidecarOk; $i++) {
        try { $sidecarOk = (Invoke-WebRequest -Uri "http://localhost:8080/health" -TimeoutSec 3 -UseBasicParsing).StatusCode -eq 200 } catch { Start-Sleep -Seconds 3 }
    }
    if (-not $sidecarOk) { Die "compression sidecar not ready in ~5min. Check: docker compose logs llmlingua" }

    # 6. Clear the RUN's tenant prior-run keys (only its own data) -----------------
    # Flush the tenant the run ACTUALLY executes under, not the X-Tenant-ID label. An
    # admin key honours our X-Tenant-ID (= $benchTenant); a non-admin key (e.g. a real
    # business tenant's tok- key set as PROXY_API_KEY) IGNORES it and runs under the
    # key's OWN tenant, so flushing $benchTenant would leave that namespace un-cleared
    # and cold mode would read stale cache hits. Resolve the effective tenant from the
    # key hash against whichever store is live: OSS blob or commercial Postgres.
    $benchTenant = if ($env:BENCHMARK_TENANT) { $env:BENCHMARK_TENANT } else { "bench" }
    function Resolve-EffectiveTenant($k, $fb) {
        $sha = [System.Security.Cryptography.SHA256]::Create()
        $h = (($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($k)) | ForEach-Object { $_.ToString("x2") }) -join "")
        # 1. OSS blob store. admin key -> our X-Tenant-ID (=fallback) wins; else its tenant.
        if (Test-Path "config/local-keys.json") {
            try {
                $store = Get-Content "config/local-keys.json" -Raw | ConvertFrom-Json
                $e = $store.$h
                if ($e) {
                    if ($e -is [string]) { return $e }
                    if ($e.admin) { return $fb } else { if ($e.tenant_id) { return $e.tenant_id } else { return $fb } }
                }
            } catch { }
        }
        # 2. Commercial Postgres proxy_keys store (same service/creds as clear-cache.ps1).
        $row = (docker compose exec -T postgres psql -U token_opt -d token_opt -tAF'|' -c "SELECT tenant_id, admin FROM proxy_keys WHERE key_hash = '$h';" 2>$null | Select-Object -First 1)
        if ($LASTEXITCODE -eq 0 -and $row) {
            $parts = ($row -replace '\s', '').Split('|')
            if ($parts.Count -ge 2) {
                if ($parts[1] -eq 't') { return $fb } else { return $parts[0] }
            }
        }
        # 3. Unknown key store -> fall back to the label (prior behaviour).
        return $fb
    }
    $flushTenant = Resolve-EffectiveTenant $key $benchTenant
    if (-not $keepCache) {
        if ($flushTenant -ne $benchTenant) {
            Info "proxy key runs under tenant '$flushTenant' (not '$benchTenant') - flushing its namespace so cold mode is genuinely cold"
        }
        & (Join-Path $here "clear-cache.ps1") $flushTenant
    } else {
        Info "keeping existing cache (--keep-cache)"
    }

    # 7. Run (under the dedicated benchmark tenant) --------------------------------
    # --sidecar-url precedes the pass-through args, so a --sidecar-url of your own wins.
    if ($runAb) {
        # The A/B direct arm (arm A) calls providers via litellm, which reads keys from
        # the process environment. Load EVERY provider credential in .env so
        # `--ab --providers all` can reach each provider's direct arm - not just OpenAI.
        #   LLM_KEY_<PROVIDER> -> run_ab.py mirrors these to native litellm vars
        #   AZURE_/AWS_ extras -> passed through (azure endpoint, bedrock region)
        foreach ($line in (Get-Content ".env")) {
            if ($line -match '^\s*(?:export\s+)?(LLM_KEY_[A-Z0-9_]+|AZURE_API_BASE|AZURE_API_VERSION|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_REGION_NAME|AWS_SESSION_TOKEN)\s*=\s*(.*)$') {
                $n = $matches[1]; $v = $matches[2].Trim().Trim('"').Trim("'")
                Set-Item -Path "Env:$n" -Value $v
            }
        }
        # Mirror the proxy's LLM_KEY_OPENAI to OPENAI_API_KEY so arm A can authenticate.
        if (-not $env:OPENAI_API_KEY) { $env:OPENAI_API_KEY = $openai }
        Info "running A/B benchmark (proxy vs direct)..."
        python examples/benchmark/run_ab.py --api-key $key --tenant $benchTenant --sidecar-url "http://localhost:8080/compress" @stepArgs @passArgs
    } else {
        Info "running benchmark..."
        python examples/benchmark/run_benchmark.py --api-key $key --tenant $benchTenant --sidecar-url "http://localhost:8080/compress" @passArgs
    }
    $rc = $LASTEXITCODE
    if ($rc -ne 0) { Info "run finished with exit status $rc (see the runner's output above)" }
    if ($showcase) {
        $report = Get-ChildItem "examples/benchmark/temp/showcase_run" -Recurse -Filter "report.html" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($report) { Info "report: $($report.FullName)"; Start-Process $report.FullName }
    }
} finally {
    # Runs on success, on failure, on Die (exit), and on Ctrl+C.
    if ($pinned) {
        Info "restoring original proxy config + reloading proxy..."
        if (Test-Path $origBackup) { Move-Item -Force $origBackup "config/config.yaml"; Remove-EmptyBackupDir }
        else { Info "no pre-existing config.yaml - leaving benchmark config in place (matches first-run)" }
        docker compose restart proxy *> $null
        for ($i = 0; $i -lt 30; $i++) { if (Test-ProxyHealthy) { break }; Start-Sleep -Seconds 2 }
    }
}
exit $rc
