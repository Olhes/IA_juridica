# Deploy Dikaria Next.js 16 frontend to AWS Amplify Gen 3 (Basic plan: $0/month, overages off by default).
# Prerequisite: run `aws login` once in a browser to authenticate your AWS CLI session.

param(
    [string]$AppName = "dikaria",
    [string]$AwsRegion = "us-east-1",
    [string]$EnvName = "production",
    [string]$BackendUrl = "https://dikaria-api-eozbm6hjma-ue.a.run.app",
    [string]$GcpProjectId = "dikaria-gcp-2026",
    [string]$GcpRegion = "us-east1"
)

$ErrorActionPreference = "Stop"
$FrontendDir = Resolve-Path (Join-Path $PSScriptRoot "..\..\frontend")

Write-Host "==> Verifying AWS credentials"
aws sts get-caller-identity --output text | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "No active AWS session. Run 'aws login' first, then re-run this script."
}

Push-Location $FrontendDir
try {
    Write-Host "==> Ensuring Amplify Gen 3 app '$AppName' in $AwsRegion"
    aws amplifygen3 create --name $AppName --region $AwsRegion --yes 2>&1 | Out-Host

    Write-Host "==> Configuring environment variables in preview and production"
    aws amplifygen3 var set NEXT_PUBLIC_API_URL /api --app $AppName --env production --env preview --region $AwsRegion
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    aws amplifygen3 var set BACKEND_URL $BackendUrl --app $AppName --env production --env preview --region $AwsRegion
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "==> Deploying frontend to Amplify Gen 3 ($EnvName)"
    aws amplifygen3 deploy --app $AppName --env $EnvName --region $AwsRegion --yes
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "==> Inspecting deployed Amplify environment URL"
    $envInfo = aws amplifygen3 env get --app $AppName --env $EnvName --region $AwsRegion --output json | ConvertFrom-Json
    $amplifyUrl = $envInfo.url
    if ($amplifyUrl) {
        $origin = $amplifyUrl.TrimEnd("/")
        Write-Host "==> Deployed URL: $origin"
        Write-Host "==> Updating CORS_ORIGINS on Cloud Run ($GcpProjectId/$GcpRegion)"
        $tmpYaml = [System.IO.Path]::GetTempFileName()
        try {
            [System.IO.File]::WriteAllText($tmpYaml, "CORS_ORIGINS: '[`"$origin`"]'`n", [System.Text.UTF8Encoding]::new($false))
            gcloud run services update dikaria-api --region=$GcpRegion --project=$GcpProjectId "--update-env-vars=CORS_ORIGINS=[`"$origin`"]" --quiet 2>$null
            if ($LASTEXITCODE -ne 0) {
                Write-Host "Update CORS_ORIGINS manually with: gcloud run services update dikaria-api --region=$GcpRegion --project=$GcpProjectId --env-vars-file=<yaml>"
            }
        } finally {
            Remove-Item -Force $tmpYaml -ErrorAction SilentlyContinue
        }
    }
} finally {
    Pop-Location
}
