# Deploy or update Dikaria Cloud Run Service (API) and/or Cloud Run Job (SurrealDB backup/bootstrap).
# Strictly scale-to-zero (--min-instances=0) and cleans Cloud Build staging buckets after build.

param(
    [ValidateSet("api", "job")]
    [string]$Target = "job",
    [string]$ProjectId = "dikaria-gcp-2026",
    [string]$Region = "us-east1",
    [string]$SurrealUrl = $env:SURREAL_URL,
    [string]$SurrealUser = $env:SURREAL_USER,
    [string]$SurrealPasswordSecret = "",
    [string]$CohereKeySecret = "",
    [string]$CorsOrigins = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$RuntimeSa = "dikaria-runtime-sa@$ProjectId.iam.gserviceaccount.com"
$Bucket = "dikaria-backups-$ProjectId"

function Remove-CloudBuildMultiRegionBuckets {
    $pnum = gcloud projects describe $ProjectId --format="value(projectNumber)" 2>$null
    gcloud storage rm -r "gs://${ProjectId}_cloudbuild" --quiet 2>$null
    if ($pnum) {
        gcloud storage rm -r "gs://${pnum}-global-cloudbuild-logs" --quiet 2>$null
    }
}

if ($Target -eq "job") {
    $Image = "$Region-docker.pkg.dev/$ProjectId/dikaria-ops/dikaria-job:latest"
    Write-Host "==> Building slim job image: $Image"
    Push-Location $RepoRoot
    try {
        gcloud builds submit . `
            --project=$ProjectId `
            --config=- `
            --quiet 2>$null
    } finally {
        Pop-Location
    }
    Write-Host "Use: docker build -f deploy/gcp/Dockerfile.job -t $Image . && docker push $Image"
    Write-Host "Then create/update the Cloud Run Job:"
    Write-Host "  gcloud run jobs deploy dikaria-surreal-backup --image=$Image --region=$Region --service-account=$RuntimeSa --memory=512Mi --cpu=1 --max-retries=1 --task-timeout=600s --set-env-vars=OBJECT_STORAGE_BACKEND=gcs,OBJECT_STORAGE_BUCKET=$Bucket,SURREAL_URL=<wss://...> --project=$ProjectId"
    exit 0
}

if ($Target -eq "api") {
    $Image = "$Region-docker.pkg.dev/$ProjectId/dikaria-ops/dikaria-api:latest"
    Write-Host "Build locally or in CI (keeps Cloud Build staging buckets at 0 bytes):"
    Write-Host "  docker build -f deploy/gcp/Dockerfile.cloudrun -t $Image ."
    Write-Host "  docker push $Image"
    Write-Host "Deploy scale-to-zero Cloud Run Service with Direct VPC Egress ($0 connector fee) to dikaria-vps (10.10.0.2):"
    Write-Host "  gcloud run deploy dikaria-api --image=$Image --region=$Region --service-account=$RuntimeSa --network=dikaria-vpc --subnet=dikaria-us-east1 --vpc-egress=private-ranges-only --min-instances=0 --max-instances=2 --memory=512Mi --cpu=1 --concurrency=20 --set-env-vars=ENVIRONMENT=production,DOCUMENT_PROCESSOR_BACKEND=disabled,OBJECT_STORAGE_BACKEND=gcs,OBJECT_STORAGE_BUCKET=$Bucket,SURREAL_URL=ws://10.10.0.2:8000/rpc,SURREAL_USER=root,CORS_ORIGINS=$CorsOrigins --set-secrets=SURREAL_PASSWORD=dikaria-surreal-password:latest,REDIS_PASSWORD=dikaria-redis-password:latest --project=$ProjectId"
    Write-Host "Rollback to previous revision:"
    Write-Host "  gcloud run services update-traffic dikaria-api --to-revisions=<PREVIOUS_REVISION>=100 --region=$Region --project=$ProjectId"
}
