# Dikaria on Google Cloud (Always Free, S/ 0 Additional Budget)

Reproducible, portable GCP architecture for Dikaria (`dikaria-gcp-2026`, project number `353254922092`, region `us-east1`).

## Architecture Decision: SurrealDB Earth Free vs `e2-micro` VPS

| Factor | `dikaria-vps` (`e2-micro`, 964 MiB RAM, 30 GB `pd-standard`) | **SurrealDB Earth Free** (Serverless) |
|---|---|---|
| Monthly cost | S/ 0.00 (Always Free) | S/ 0.00 (Free plan — auto-pauses on limit, zero overage charges) |
| Memory & burst | 964 MiB total RAM (~600 MiB free) + 2 GB swap; risk of OOM under concurrent graph/vector queries | Scale-to-zero (~300 ms cold start), 100 active DB hours/mo, 3M requests/mo, 100 concurrent clients |
| Storage | 30 GB HDD (`pd-standard`, low IOPS) | **10 GB** managed storage, unlimited egress |
| Vector & Graph | HNSW constrained by 1 GB RAM | Native **HNSW** vector indexes + full graph/document/relational ACID engine (DiskANN not supported on Earth) |
| Portability | Standard `ws://`/`wss://` RPC | Standard `wss://.../rpc` + HTTP `/import` & `/export` JWT Bearer (zero code lock-in) |

**Decision**:
1. **Primary database & cache on `dikaria-vps` (`e2-micro`, Debian 13, 964 MiB RAM + 2 GiB swap)**: Runs **SurrealDB v4.1.0** (`systemd`, `MemoryMax=512M`, `surrealkv:///var/lib/dikaria/surreal.db`) and **Redis 8.0.2** (`maxmemory 96mb`, `allkeys-lru`, `appendonly yes`) natively without Docker overhead. Gives full operational control, zero 100-hour active cap, and private low-latency access inside `dikaria-vpc` (`10.10.0.2:8000` and `10.10.0.2:6379`). SurrealDB Earth Free remains a drop-in fallback by changing only `SURREAL_URL`, `SURREAL_USER`, and `SURREAL_PASSWORD`.
2. **Online API on Cloud Run (Direct VPC Egress)**: Uses [Dockerfile.cloudrun](Dockerfile.cloudrun) (without local Docling/PyTorch via `DOCUMENT_PROCESSOR_BACKEND=disabled`) connected privately via `--network=dikaria-vpc --subnet=dikaria-us-east1 --vpc-egress=private-ranges-only` ($0 VPC connector fee; internal firewall `dikaria-allow-internal-data` restricts ports `8000` and `6379` to `10.10.0.0/24`).
3. **Document ingestion (Docling/PyTorch)**: Stays local as an offline/CLI process (tunneling to `10.10.0.2:8000` over IAP when publishing corpus updates) rather than a premature remote microservice.
4. **Cloud Run Jobs**: [Dockerfile.job](Dockerfile.job) supports on-demand `bootstrap_sat_corpus.py` and [scripts/backup_surreal.py](scripts/backup_surreal.py) against `gs://dikaria-backups-dikaria-gcp-2026`.

## Portability & Low Coupling

Business logic never imports GCP SDKs directly:
- **Database**: [surreal_connection.py](../../backend/database/surreal_connection.py) switches between local SurrealDB, `e2-micro`, and SurrealDB Earth via `SURREAL_URL`, `SURREAL_USER`, `SURREAL_PASSWORD`.
- **Object Storage**: [object_store.py](../../backend/storage/object_store.py) exposes the `ObjectStore` protocol (`local` default, `gcs` via standard HTTPS JSON API without `google-cloud-storage`, extensible to S3/R2).
- **Document Processing**: [processor_adapter.py](../../backend/ingestion/processor_adapter.py) isolates local Docling behind `DOCUMENT_PROCESSOR_BACKEND=docling|disabled` so slim containers start cleanly without PyTorch and future OCR providers can be plugged in without changing routers.
- **Containers**: Standard OCI Dockerfiles (`Dockerfile.cloudrun`, `Dockerfile.job`) deploy identically to Cloud Run, Fly.io, Railway, Azure Container Apps, or any Docker host.

## Active Production Stack (`dikaria-gcp-2026` + AWS Amplify Gen 3)

- **Frontend (AWS Amplify Gen 3, `us-east-1`, Basic $0/mo plan)**:
  - Production: `https://dikaria.amplify.app` ([frontend/amplify.jsonc](../../frontend/amplify.jsonc), [deploy/aws/deploy-amplify.ps1](../aws/deploy-amplify.ps1)).
  - Preview: `https://preview-shd6--dikaria.amplify.app`.
  - Proxies `/api/*` server-side to `BACKEND_URL` so session and OAuth cookies stay first-party.
- **API (Cloud Run `us-east1`, scale-to-zero `min=0, max=2`, 1 GiB)**:
  - Endpoint: `https://dikaria-api-eozbm6hjma-ue.a.run.app` (Direct VPC Egress `$0` connector fee to `dikaria-vpc` / `dikaria-us-east1`).
  - Secret Manager (`6 / 6` Always Free active versions): `dikaria-surreal-password`, `dikaria-cohere-api-key`, `dikaria-redis-url`, `dikaria-session-secret`, `dikaria-voyage-api-key`, `dikaria-google-client-secret`.
- **Compute**: `dikaria-vps` (`us-east1-b`, `e2-micro`, Debian 13, 30 GB `pd-standard`, 2 GiB swap, `STANDARD` Network Tier, external IPv6 `2600:1902:230:5f6::`, no external IPv4, Shielded VM, OS Login, IAP-only SSH). Runs native SurrealDB `v4.1.0` (`10.10.0.2:8000`, unit [vps/surrealdb.service](vps/surrealdb.service) with `EnvironmentFile=/etc/dikaria/surreal.env`) and Redis `8.0.2` (`10.10.0.2:6379`).
- **Storage**: `gs://dikaria-backups-dikaria-gcp-2026` (`us-east1`, Standard, Soft Delete `0s`, 14-day lifecycle delete, uniform access, public access prevention).
- **Artifact Registry**: `us-east1-docker.pkg.dev/dikaria-gcp-2026/dikaria-ops` (auto-cleanup keeps 1 latest version per image; total ~232.5 MB < 0.5 GiB Always Free).
- **IAM (least privilege)**:
  - `dikaria-vps-sa`: `roles/storage.objectCreator` on backup bucket only.
  - `dikaria-runtime-sa`: `roles/storage.objectAdmin` on backup bucket + `roles/secretmanager.secretAccessor`.
  - `dikaria-killswitch-sa`: `roles/compute.instanceAdmin.v1` + `roles/billing.projectManager` scoped to `dikaria-gcp-2026` only.
- **Cost Controls**:
  - Budget 1 (`1 PEN` net, `INCLUDE_ALL_CREDITS`) -> Pub/Sub `dikaria-billing-alerts` -> Cloud Run `dikaria-billing-killswitch` (stops `dikaria-vps` and unlinks billing on `dikaria-gcp-2026` only).
  - Budget 2 (`35 PEN` gross ~ USD 10, `EXCLUDE_ALL_CREDITS`) email early warning.
  - Unused paid APIs (`documentai`, `vision`, `cloudtasks`, `cloudscheduler`, `aiplatform`, `generativelanguage`) kept **disabled**.

## Operations & Rollback

```powershell
# Secure SSH via IAP (no public port 22)
gcloud compute ssh dikaria-vps --zone=us-east1-b --project=dikaria-gcp-2026 --tunnel-through-iap

# Re-apply idempotent GCP policies & IAM
.\deploy\gcp\provision.ps1

# Instant Cloud Run rollback (traffic shift to previous revision)
gcloud run services update-traffic dikaria-api --to-revisions=<PREVIOUS_REVISION>=100 --region=us-east1 --project=dikaria-gcp-2026

# Emergency manual stop (zero compute/network spend)
gcloud compute instances stop dikaria-vps --zone=us-east1-b --project=dikaria-gcp-2026
```
