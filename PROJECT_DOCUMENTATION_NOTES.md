# Experientia Project — Technical Documentation Notes

## 1. Project overview

Experientia is a web-based field campaign management and proof-of-execution platform. It allows campaign managers to create brands and campaigns, assign field executors and supervisors, generate geographically distributed tasks, collect photographic proof with GPS coordinates, monitor campaign progress on maps, and export campaign or task reports as PDF/ZIP files.

The application has separate experiences for:

- **Campaign managers** — create and manage campaigns, brands, team members, assignments, tasks, and reports.
- **Supervisors / brand viewers** — view campaigns for assigned brands and export reports.
- **Executors** — view assigned campaigns and tasks, capture required details and photos, and submit location-aware proof.

## 2. High-level architecture

```text
User browser / mobile browser
        |
        v
Amazon CloudFront
        |
        v
Amazon S3 (React static website files)
        |
        | HTTPS REST API requests
        v
Amazon ECS Express Mode (FastAPI container)
        |                   |
        v                   v
PostgreSQL database      Amazon S3 media storage
                            |
                            v
                    Proof photos and brand logos
```

External map services are used for OpenStreetMap tiles, pincode geocoding, and static map images.

## 3. Frontend technology stack

The frontend is maintained in the separate `experientia_frontend` repository.

| Technology | Version in project | Purpose |
|---|---:|---|
| React | 19.1 | Component-based web user interface |
| TypeScript | 5.8 | Static typing and safer frontend development |
| Vite | 7.0 | Development server and production build tool |
| React Router DOM | 7.7 | Client-side routing and protected application pages |
| Axios | 1.11 declared | REST API communication and request/response handling |
| date-fns | 4.1 | Date formatting and manipulation |
| Leaflet | 1.9 | Interactive maps |
| React Leaflet | 5.0 | React integration for Leaflet maps |
| Leaflet.markercluster | 1.5 | Clustering many task markers on campaign maps |
| CSS | Project stylesheet | Responsive application styling; no external UI framework is used |

### Frontend browser capabilities

- Browser camera/media APIs for capturing proof photos.
- Browser geolocation and permission handling for GPS-aware submissions.
- Local/session browser storage for the authentication token and permission state.
- Asynchronous upload queue to keep captured proofs visible while uploads finish.
- Responsive manager, supervisor, and executor interfaces.

### Frontend main modules

- Landing and OTP login pages.
- Manager dashboard and campaign search/filtering.
- Campaign creation, editing, deletion, and detail pages.
- Interactive campaign/task maps with radius display and marker clustering.
- Team, executor, supervisor, and brand management.
- Executor campaign and task workflows.
- Camera proof capture and proof preview.
- Background export queue and downloads page.

## 4. Frontend hosting and deployment

The frontend is hosted as a static single-page application on **Amazon S3**, delivered through **Amazon CloudFront**.

Deployment is automated using **GitHub Actions**:

1. A push to the `main` branch starts the frontend workflow.
2. GitHub Actions installs Node.js 22 dependencies with `npm ci`.
3. TypeScript and Vite create the production `dist/` build.
4. The build files are synchronized to the configured S3 frontend bucket.
5. `index.html` receives a short cache lifetime; versioned assets receive long-lived caching.
6. A CloudFront invalidation refreshes deployed content.

The frontend reads the production API address from the build-time `VITE_API_URL` GitHub secret.

> The repository confirms S3 + CloudFront hosting, but the exact public CloudFront URL and S3 bucket name are stored in GitHub secrets and are not present in source control.

## 5. Backend technology stack

| Technology | Version constraint | Purpose |
|---|---:|---|
| Python | 3.12 container runtime | Backend programming language |
| FastAPI | 0.115+ | REST API framework and automatic OpenAPI documentation |
| Uvicorn | 0.32+ | ASGI production server |
| SQLAlchemy | 2.0+ | ORM and database access |
| PostgreSQL | Deployment database | Persistent relational data store |
| psycopg2-binary | 2.9+ | PostgreSQL driver |
| Pydantic | 2.10+ | Request/response validation and DTOs |
| pydantic-settings | 2.6+ | Environment-based configuration |
| python-jose | 3.3+ | JWT creation and validation |
| Passlib / bcrypt | 1.7+ / below 4.1 | Authentication-related cryptographic support |
| boto3 | 1.35+ | Amazon S3 integration |
| ReportLab | 4.2+ | PDF report generation |
| Pillow | 11.0+ | Proof-image processing for reports |
| python-multipart | 0.0.17+ | Form and file upload handling |
| aiofiles | 24.1+ | Asynchronous file support |
| email-validator | 2.2+ | Pydantic-compatible validation support |
| python-dotenv | 1.0+ | Local environment configuration |

SQLite is available as a local-development fallback, but the deployment configuration is designed for PostgreSQL.

## 6. Backend hosting and deployment

The current deployment workflow hosts the API on **Amazon ECS Express Mode** in the AWS Mumbai region (`ap-south-1`).

Backend delivery pipeline:

1. A push to `main` starts the backend GitHub Actions workflow.
2. A Docker image is built from `python:3.12-slim`.
3. The image is tagged with the Git commit SHA and `latest`.
4. Both tags are pushed to **Amazon Elastic Container Registry (ECR)**.
5. GitHub Actions deploys the image to the `experientia-api` ECS Express service in the `experientia` cluster.
6. ECS checks `/api/health` to determine service health.

Configured service resources:

- Region: `ap-south-1`
- Container port: `8000`
- CPU: 2048 units
- Memory: 4096 MiB
- Minimum tasks: 1
- Maximum tasks: 2
- Autoscaling target: 70% average CPU
- Uvicorn workers per container: 1

The application intentionally uses one Uvicorn worker because the PDF export queue and job registry currently live in process memory. Moving export jobs to shared storage or a managed queue is required before safely using multiple workers or fully independent replicas for job polling.

> Some older comments and `.env.example` text mention AWS App Runner. The active GitHub workflow deploys to ECS Express Mode, so ECS is the current documented backend host. The exact production API endpoint is generated by ECS and is not committed to the repository.

## 7. AWS and DevOps tools

| Service/tool | Use in the project |
|---|---|
| Amazon S3 | Frontend static assets, proof photos, and brand images |
| Amazon CloudFront | CDN and HTTPS delivery for the React frontend |
| Amazon ECS Express Mode | Runs the backend container |
| Amazon ECR | Stores versioned backend Docker images |
| AWS IAM | Deployment roles and application credentials |
| GitHub | Source-code hosting for separate frontend and backend repositories |
| GitHub Actions | Automated frontend and backend CI/CD |
| Docker | Reproducible backend packaging and runtime |

Repositories:

- Frontend: `https://github.com/experientia-tech/experientia_frontend`
- Backend: `https://github.com/experientia-tech/experientia_backend`

## 8. Database design

The SQLAlchemy data model contains these main entities:

- **Organization** — top-level tenant that owns users, brands, and campaigns.
- **User** — manager, supervisor, or executor identity associated with an organization.
- **Brand** — customer/brand information and optional logo.
- **BrandMember** — assigns supervisors/viewers to brands.
- **Campaign** — campaign details, service type, brand, dates, map center, and geofence radius.
- **CampaignMember** — campaign membership and roles such as campaign manager, supervisor, executor, or brand viewer.
- **Task** — executor assignment, status, proof metadata, GPS information, notes, and service-specific details.

UUIDs are used as primary identifiers. PostgreSQL `JSONB` is used for flexible task metadata such as proof images, captured locations, driver details, gym details, and generated target points.

## 9. Core backend modules

- `app/main.py` — application startup, CORS, static uploads, health check, and API router registration.
- `app/config.py` — environment-driven configuration.
- `app/database.py` — SQLAlchemy engine, connection pool, and database sessions.
- `app/models.py` — database entities and relationships.
- `app/schemas.py` — validated API request and response models.
- `app/auth.py` — JWT authentication, user roles, and authorization checks.
- `app/serializers.py` — conversion of database entities into API response objects.
- `app/media_rules.py` — proof-photo requirements for each campaign service type.
- `app/routers/` — REST endpoints grouped by feature.
- `app/services/storage.py` — S3 and local-storage abstraction.
- `app/services/geo.py` — distance, radius, and random task-point calculations.
- `app/services/pdf.py` — PDF/ZIP campaign and task report creation.
- `app/services/pdf_jobs.py` — background export job queue.

## 10. Main API groups

FastAPI automatically exposes interactive API documentation at `/docs` and the OpenAPI schema at `/openapi.json` unless those defaults are disabled at deployment infrastructure level.

| API group | Base path | Main responsibilities |
|---|---|---|
| Authentication | `/api/auth` | OTP login, JWT issue, current-user details |
| Campaigns | `/api/campaigns` | List, create, read, update, delete, assign team, add tasks, export |
| Tasks | `/api/tasks`, `/api/my` | Task details, service details, proof submission, executor work queues |
| Team and brands | `/api/team`, `/api/users`, `/api/brands` | Team records, role lists, brand management |
| Uploads | `/api/uploads` | Proof/logo upload URLs, server uploads, private-object viewing |
| Exports | `/api/exports` | User export-job list and downloads |
| Geocoding | `/api/geo` | Indian pincode lookup through Nominatim |
| Health | `/api/health` | Runtime, database, and storage health summary |

## 11. Authentication and authorization

- Users log in using a phone number and OTP.
- A successful login returns an HS256 JWT bearer token.
- The default token lifetime is seven days.
- Protected requests send `Authorization: Bearer <token>`.
- Organization checks and role checks restrict access to records.
- Managers have full management access within their organization.
- Supervisors have view/export access based on assigned brands or campaign membership.
- Executors can access and update their assigned tasks.

Current OTP values are configured through `MANAGER_OTP` and `EXECUTOR_OTP`. This is a demo/shared-code mechanism; production SMS delivery and per-login, expiring OTP records are not implemented in this repository.

## 12. Campaign and proof workflow

1. A manager creates a brand and campaign.
2. The campaign includes a service type, date range, total task count, center coordinates, and geofence radius.
3. The backend generates task coordinates uniformly within the campaign radius.
4. Executors and supervisors are assigned.
5. The executor opens a task and supplies any service-specific information.
6. The browser captures proof images and GPS coordinates.
7. The backend checks location distance with the Haversine formula and records whether proof falls within the campaign radius.
8. The task is completed when required details and required proof-photo slots are present.
9. Managers/supervisors monitor progress and download reports.

Supported service types and current proof requirements:

| Service type | Required photos | Additional details |
|---|---:|---|
| Auto Hood | 3 | Driver name, phone, and vehicle number |
| Gym | 2 | Gym name and location |
| No Parking Boards | 1 | None |
| Pole Boards | 1 | None |
| Shop Branding | 1 | None |
| Other | 3 | None |

## 13. Maps and geolocation tools

- **OpenStreetMap** supplies standard map tiles.
- **CARTO basemaps** are used for the clustered campaign overview.
- **Leaflet / React Leaflet** render the interactive frontend maps.
- **Leaflet.markercluster** groups dense task markers.
- **Nominatim** converts six-digit Indian pincodes into latitude and longitude.
- **staticmap.openstreetmap.de** supplies report and task-card static map images.
- The backend uses the Haversine formula for geographic distance checks.
- A 50-metre tolerance is added to radius validation.

These are external services and should be reviewed for production usage policies, attribution, rate limits, and availability requirements.

## 14. File storage and media handling

- Production proof images and brand logos are stored in Amazon S3.
- The standard upload route sends files through the API and then to S3.
- Optional direct browser-to-S3 uploads are supported through presigned URLs when `S3_BROWSER_UPLOAD=true` and bucket CORS is configured.
- Private S3 images can be streamed through an API view endpoint.
- Upload size is limited to 25 MiB in the API upload route.
- Local filesystem storage is available for development when S3 is not configured.

## 15. PDF and export functionality

- Individual tasks can be exported as PDF reports.
- Entire campaigns can be exported in the background.
- ReportLab creates A4 PDF layouts.
- Pillow resizes and compresses photographs for reports.
- Reports include campaign information, task details, photos, map/location information, and links to Google Maps.
- Large campaigns are divided into chunks; exports above the configured threshold can be delivered as a ZIP archive.
- Completed export files and job records expire after 12 hours.

## 16. Environment variables

### Frontend

| Variable | Purpose |
|---|---|
| `VITE_API_URL` | Public origin of the deployed backend API; empty locally because Vite proxies API requests to port 8000 |

### Backend

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `SECRET_KEY` | JWT signing secret |
| `MANAGER_OTP` | Configured manager login code |
| `EXECUTOR_OTP` | Configured executor login code |
| `AWS_REGION` | AWS region, currently `ap-south-1` |
| `AWS_ACCESS_KEY_ID` | Application AWS credential |
| `AWS_SECRET_ACCESS_KEY` | Application AWS secret |
| `S3_BUCKET` | Bucket used for proof and brand media |
| `S3_BROWSER_UPLOAD` | Enables direct browser-to-S3 PUT uploads |
| `PUBLIC_BASE_URL` | Public backend origin used to build absolute media/API URLs |
| `CORS_ORIGINS` | Comma-separated permitted frontend origins |
| `DB_POOL_SIZE` | Base SQLAlchemy connection pool size |
| `DB_MAX_OVERFLOW` | Temporary connections permitted above the base pool |
| `CREATE_TABLES` | Legacy/configuration flag; deployment sets it to false |
| `SEED_DEMO` | Demo seed-data flag; deployment sets it to false |

Secrets must remain in GitHub Actions secrets or an AWS secret-management service and must never be committed to either repository.

## 17. Local development

### Backend

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```

The default configuration can use local SQLite, but a schema-compatible database is required. The checked-in deployment expects an existing PostgreSQL schema; there is currently no migration framework in the repository.

### Frontend

```bash
npm ci
npm run dev
```

The frontend development server runs on port `5173` and proxies `/api` and `/uploads` to `http://127.0.0.1:8000`.

Production frontend build:

```bash
npm run build
```

## 18. Security controls currently present

- JWT bearer authentication for protected endpoints.
- Role- and organization-based authorization.
- Environment-based secrets excluded from Git.
- Explicit CORS origin configuration.
- Private S3 read proxy and time-limited presigned URL support.
- Upload key/path validation.
- Image-only validation for brand logo upload requests.
- Upload size limit.
- Non-root user inside the backend Docker container.
- PostgreSQL SSL mode enabled by the application connection configuration.

## 19. Known limitations and recommended improvements

- Replace shared static OTPs with per-user, expiring OTPs delivered by an SMS provider.
- Store AWS credentials and application secrets in AWS Secrets Manager or use ECS task roles instead of long-lived application access keys.
- Add a migration tool such as Alembic; startup currently contains limited schema-adjustment SQL.
- Move PDF jobs and results to durable shared services such as SQS, Redis, a database, and S3 so jobs survive restarts and scale across replicas.
- Add automated backend and frontend test suites; no project tests are currently checked in.
- Add rate limiting to login, geocoding, and upload endpoints.
- Add structured application logging, error monitoring, metrics, alarms, and tracing.
- Review public map/geocoding provider usage limits and introduce caching or paid/managed alternatives if traffic grows.
- Remove or update stale App Runner references in configuration comments so all deployment documentation consistently says ECS Express Mode.
- Confirm the final public frontend URL, production API URL, database provider, backup policy, and disaster-recovery policy with the AWS account administrator because those values are not stored in the repositories.

## 20. Short submission summary

Experientia uses a **React 19 + TypeScript + Vite** frontend hosted on **Amazon S3 and CloudFront**. The frontend uses **Axios** for API calls, **React Router** for routing, and **Leaflet/OpenStreetMap** for campaign and task maps. The backend is a **Python FastAPI** REST API running as a **Docker container on Amazon ECS Express Mode**, with images stored in **Amazon ECR**. **PostgreSQL** stores application data, while **Amazon S3** stores proof photos and brand images. Authentication uses phone/OTP login and JWT bearer tokens. PDF and ZIP reports are generated with **ReportLab** and **Pillow**. Both repositories deploy automatically from the `main` branch using **GitHub Actions** in AWS region `ap-south-1`.
