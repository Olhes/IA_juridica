# Idempotent incremental GCP infrastructure script for Dikaria (Always Free, S/ 0 additional).
# Reuses existing resources in dikaria-gcp-2026 without recreating them from scratch.

param(
    [string]$ProjectId = "dikaria-gcp-2026",
    [string]$Region = "us-east1",
    [string]$Zone = "us-east1-b"
)

$ErrorActionPreference = "Stop"
$Bucket = "gs://dikaria-backups-$ProjectId"
$RuntimeSa = "dikaria-runtime-sa@$ProjectId.iam.gserviceaccount.com"
$PolicyDir = Join-Path $PSScriptRoot "policies"
$LifecycleFile = Join-Path $PolicyDir "gcs-lifecycle.json"
$ArPolicyFile = Join-Path $PolicyDir "ar-cleanup-policy.json"

Write-Host "==> Verifying project $ProjectId"
gcloud config set project $ProjectId --quiet
gcloud config set billing/quota_project $ProjectId --quiet
gcloud services enable cloudresourcemanager.googleapis.com --project=$ProjectId --quiet

Write-Host "==> Ensuring least-privilege Cloud Run / Jobs runtime service account"
$existingSa = gcloud iam service-accounts list --project=$ProjectId --filter="email=$RuntimeSa" --format="value(email)"
if (-not $existingSa) {
    gcloud iam service-accounts create dikaria-runtime-sa `
        --display-name="Dikaria Cloud Run & Jobs Runtime SA" `
        --project=$ProjectId --quiet
}

# Scoped bucket access (backups/artifacts only)
gcloud storage buckets add-iam-policy-binding $Bucket `
    --member="serviceAccount:$RuntimeSa" `
    --role="roles/storage.objectAdmin" --quiet | Out-Null

# Secret Manager read-only access (when secrets are stored)
gcloud projects add-iam-policy-binding $ProjectId `
    --member="serviceAccount:$RuntimeSa" `
    --role="roles/secretmanager.secretAccessor" --quiet | Out-Null

Write-Host "==> Ensuring internal VPC firewall for Cloud Run Direct VPC Egress -> SurrealDB & Redis"
$existingFw = gcloud compute firewall-rules list --project=$ProjectId --filter="name=dikaria-allow-internal-data" --format="value(name)"
if (-not $existingFw) {
    gcloud compute firewall-rules create dikaria-allow-internal-data `
        --network=dikaria-vpc `
        --direction=INGRESS `
        --action=ALLOW `
        --rules="tcp:8000,tcp:6379" `
        --source-ranges="10.10.0.0/24" `
        --target-tags=dikaria-vps `
        --description="Allow Cloud Run Direct VPC Egress in dikaria-us-east1 to reach SurrealDB and Redis" `
        --project=$ProjectId --quiet | Out-Null
}

Write-Host "==> Re-applying GCS lifecycle and Artifact Registry cleanup policies"
gcloud storage buckets update $Bucket `
    "--lifecycle-file=$LifecycleFile" `
    --soft-delete-duration=0d `
    --project=$ProjectId --quiet | Out-Null

gcloud artifacts repositories set-cleanup-policies dikaria-ops `
    --location=$Region `
    "--policy=$ArPolicyFile" `
    --project=$ProjectId --quiet | Out-Null

Write-Host "==> Done. All Always Free resources verified in $ProjectId ($Region)."
