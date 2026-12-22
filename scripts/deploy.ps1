# Deploy the help desk to AWS: ECR + DynamoDB + S3 + Cognito + SNS + Secrets Manager + Lambda (deploy/terraform).
#
#   aws login                         # or any AWS credentials; check with: aws sts get-caller-identity
#   copy deploy\terraform\terraform.tfvars.example deploy\terraform\terraform.tfvars   # then set gateway_url etc.
#   .\scripts\deploy.ps1
#
# Steps: (1) create the registry, tables, bucket, user pool, topic and secret; (2) build and push the image tagged
# with the git SHA; (3) create the function and its URL. Re-running is safe. Afterwards: put the gateway and RAG
# keys in the secret (scripts/set_service_keys.py) and add staff to the user pool (scripts/add_staff.py).
param([string]$Region = "us-east-2")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$tfDir = Join-Path $root "deploy\terraform"
if (-not (Test-Path (Join-Path $tfDir "terraform.tfvars"))) {
    throw "Create deploy\terraform\terraform.tfvars from terraform.tfvars.example first (gateway_url is required)."
}
if (-not (Get-Command terraform -ErrorAction SilentlyContinue)) {
    $wg = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\Hashicorp.Terraform*\terraform.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $wg) { throw "terraform not found: install it (winget install Hashicorp.Terraform)" }
    Set-Alias terraform $wg.FullName -Scope Script
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    $dd = "C:\Program Files\Docker\Docker\resources\bin"
    if (-not (Test-Path "$dd\docker.exe")) { throw "docker not found: install and start Docker Desktop" }
    $env:PATH = "$dd;$env:PATH"
}

function Invoke-Checked([string]$what, [scriptblock]$cmd) {
    & $cmd
    if ($LASTEXITCODE -ne 0) { throw "$what failed (exit $LASTEXITCODE)" }
}

$sha = (git -C $root rev-parse --short=12 HEAD).Trim()
if (git -C $root status --porcelain) { $sha = "$sha-dirty-$(Get-Date -Format yyyyMMddHHmmss)" }
$tfVars = @("-var=region=$Region", "-var=image_tag=$sha")

Push-Location $tfDir
try {
    Invoke-Checked "terraform init" { terraform init -input=false }
    Write-Host "== 1/3 registry, tables, bucket, user pool, topic, secret"
    Invoke-Checked "terraform apply (base)" { terraform apply -input=false -auto-approve @tfVars "-var=create_function=false" }
    $repo = (terraform output -raw ecr_repository_url)
} finally { Pop-Location }

Write-Host "== 2/3 image $repo`:$sha"
$registry = $repo.Split("/")[0]
Invoke-Checked "ecr login" { aws ecr get-login-password --region $Region | docker login --username AWS --password-stdin $registry }
# Lambda needs a single-platform image manifest: no provenance attestation, linux/amd64 to match the function.
Invoke-Checked "docker build" { docker build --provenance=false --platform linux/amd64 -t "$repo`:$sha" $root }
Invoke-Checked "docker push" { docker push "$repo`:$sha" }

Write-Host "== 3/3 function + URL"
Push-Location $tfDir
try {
    Invoke-Checked "terraform apply" { terraform apply -input=false -auto-approve @tfVars "-var=create_function=true" }
    $url = terraform output -raw function_url
    $secret = terraform output -raw service_keys_secret_arn
    $pool = terraform output -raw user_pool_id
    $client = terraform output -raw app_client_id
} finally { Pop-Location }
Write-Host "`nHelp desk API: $url"
Write-Host "1. Service keys:  python scripts/set_service_keys.py --secret-arn $secret --region $Region"
Write-Host "2. Staff:         python scripts/add_staff.py --user-pool $pool --region $Region --user u-alex --email <their email>"
Write-Host "3. Sign in:       python scripts/sign_in.py --client-id $client --region $Region --user u-alex"
Write-Host "Try:  curl.exe -s ${url}healthz"
