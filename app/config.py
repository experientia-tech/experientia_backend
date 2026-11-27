import os
from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


_ON_LAMBDA = bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Experientia"
    secret_key: str = Field(
        default="experientia-dev-secret-change-in-production",
        validation_alias=AliasChoices("SECRET_KEY", "secret_key"),
    )
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 7
    database_url: str = Field(
        default="sqlite:///./experientia.db",
        validation_alias=AliasChoices("DATABASE_URL", "database_url"),
    )
    # Lambda's filesystem is read-only except /tmp.
    upload_dir: str = Field(default_factory=lambda: "/tmp/uploads" if _ON_LAMBDA else "uploads")
    cors_origins: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        validation_alias=AliasChoices("CORS_ORIGINS", "cors_origins"),
    )
    public_base_url: str = Field(
        default="http://localhost:8000",
        validation_alias=AliasChoices("PUBLIC_BASE_URL", "public_base_url"),
    )
    # Demo login OTPs (replace with SMS later)
    manager_otp: str = Field(
        default="325476",
        validation_alias=AliasChoices("MANAGER_OTP", "manager_otp"),
    )
    executor_otp: str = Field(
        default="123456",
        validation_alias=AliasChoices("EXECUTOR_OTP", "executor_otp"),
    )
    # SQLAlchemy pool. A Lambda instance serves one request at a time, but many instances
    # run at once, so keep each one small or RDS runs out of connections.
    db_pool_size: int = Field(
        default=3 if _ON_LAMBDA else 10, validation_alias=AliasChoices("DB_POOL_SIZE")
    )
    db_max_overflow: int = Field(
        default=2 if _ON_LAMBDA else 20, validation_alias=AliasChoices("DB_MAX_OVERFLOW")
    )

    aws_access_key_id: str = Field(
        default="",
        validation_alias=AliasChoices("AWS_ACCESS_KEY_ID", "ACCESS_KEY_AWS_ID"),
    )
    aws_secret_access_key: str = Field(
        default="",
        validation_alias=AliasChoices("AWS_SECRET_ACCESS_KEY", "SECRET_KEY_AWS"),
    )
    aws_region: str = Field(
        default="ap-south-1",
        validation_alias=AliasChoices("AWS_REGION", "REGION_AWS"),
    )
    s3_bucket: str = Field(
        default="",
        validation_alias=AliasChoices("S3_BUCKET", "S3_BUCKET_NAME"),
    )
    s3_endpoint_url: str = ""
    # Direct browser → S3 PUT requires bucket CORS for your frontend origin.
    # Default false: upload via /api/uploads/local (server puts to S3).
    s3_browser_upload: bool = Field(
        default=False,
        validation_alias=AliasChoices("S3_BROWSER_UPLOAD", "s3_browser_upload"),
    )

    # Background jobs on Lambda run as separate async invocations of this function.
    # Each one stops after this many seconds and hands the rest to a fresh invocation,
    # so keep it a couple of minutes under the function timeout (15 min max).
    job_time_budget_seconds: int = 780
    # How long finished export files stay downloadable.
    export_ttl_hours: int = 12

    # Campaign report PDF (app/services/pdf.py). Contact lines left empty are omitted.
    report_brand_name: str = "Experientia"
    report_tagline: str = "Campaign execution and proof-of-work reporting"
    report_website: str = ""
    report_email: str = ""
    report_phone: str = ""
    # PNG/JPG logo drawn on every page. Empty → app/assets/experientia-logo.png if it
    # exists, otherwise a drawn "experientia" wordmark.
    report_logo_path: str = ""
    # Capture times, dates and sunrise/sunset are shown in this zone.
    report_timezone: str = "Asia/Kolkata"
    # Map tiles stitched into the report maps: {z}/{x}/{y}, optional {s} subdomain
    # (a-d) and {r} ("@2x" retina, 512px tiles). The default OpenStreetMap servers are
    # free but meant for light use (tiles are cached per process); for heavy export
    # volume point this at a paid provider and update the attribution to match.
    report_map_tiles: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    report_map_attribution: str = "© OpenStreetMap contributors"
    # Restyle tiles to the soft grey look of the report (pins stay in brand colour).
    report_map_greyscale: bool = True
    # Reverse-geocode task addresses via Nominatim (1 request/second). Addresses found
    # are saved on the task, so each location is only looked up once.
    report_geocode: bool = True
    report_geocode_budget_seconds: float = 90.0

    seed_demo: bool = False
    create_tables: bool = False

    # Creative campaigns (code-stamped images + scheduled proof verification)
    creative_max_tasks: int = 1000
    # When pending proofs are checked (cron). Empty string disables the scheduled job.
    # Currently unused: scheduled verification is commented out (see creative_jobs.py).
    creative_verify_cron: str = "0 * * * *"
    creative_verify_timezone: str = "Asia/Kolkata"
    creative_verify_batch_size: int = 50
    creative_verify_max_attempts: int = 3
    creative_ocr_min_confidence: float = 60.0
    creative_verify_on_upload: bool = False
    creative_ocr_provider: str = "tesseract"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def on_lambda(self) -> bool:
        return _ON_LAMBDA

    @property
    def lambda_function_name(self) -> str:
        return os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "")

    @property
    def use_s3(self) -> bool:
        # On Lambda, credentials come from the function's IAM role, not env keys.
        return bool(self.s3_bucket and (self.aws_access_key_id or _ON_LAMBDA))

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    return Settings()
