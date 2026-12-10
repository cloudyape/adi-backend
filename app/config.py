"""Runtime configuration, loaded from environment variables / .env (prefix ADI_)."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="ADI_", extra="ignore")

    # --- Storage ---
    database_url: str = "postgresql+psycopg://adi:adi@localhost:5432/adi"
    storage_dir: Path = Path("storage")

    # --- Microsoft Graph (Outlook) ---
    graph_tenant_id: str | None = None
    graph_client_id: str | None = None
    graph_client_secret: str | None = None
    graph_mailbox: str | None = None  # mailbox UPN to read, e.g. accounts@company.com
    graph_folder: str = "inbox"
    graph_poll_enabled: bool = False
    graph_poll_seconds: int = 300
    graph_max_messages_per_run: int = 50

    # --- Inbox folder: quotes a Power Automate flow saves from Outlook to SharePoint, synced to this machine ---
    inbox_dir: str | None = None  # the synced "ADI Inbox" folder as mounted in the container, e.g. /inbox
    inbox_poll_seconds: int = 60  # how often the folder is checked (0 = only when "Fetch from Outlook" is clicked)
    inbox_reply: bool = True  # write a reply file (outbox/) for the reply flow once an emailed quote is read
    public_url: str = "http://localhost:8080"  # the app's address, for links in replies
    inbox_settle_seconds: int = 10  # a file must be unchanged this long before it is read (still syncing otherwise)

    # --- Azure AI Document Intelligence (the only paid engine; tiers 3-5) ---
    azure_di_endpoint: str | None = None  # https://<resource>.cognitiveservices.azure.com
    azure_di_key: str | None = None
    azure_di_api_version: str = "2024-11-30"
    azure_di_read_enabled: bool = True  # tier 3: prebuilt-read OCR + local rules (cheapest Azure call)
    azure_di_highres_fallback: bool = True  # tier 5: prebuilt-invoice + ocrHighResolution add-on
    # Per-page list prices in USD. Defaults are placeholders: set them from your Azure pricing / portal.
    azure_di_read_cost_per_page: float = 0.0015
    azure_di_invoice_cost_per_page: float = 0.01
    azure_di_highres_cost_per_page: float = 0.006  # add-on, charged on top of the invoice model
    azure_di_timeout_seconds: int = 120
    # Rate limits: all workers share one pace. F0 (free) allows ~20 requests/min (polls count); S0 allows far more.
    azure_di_requests_per_minute: int = 15
    azure_di_poll_seconds: float = 3.0  # wait between "is it done yet?" checks
    azure_di_max_retries: int = 5  # on 429 / 5xx / dropped connections, with backoff
    azure_di_max_file_mb: float = 4.0  # F0 rejects files over 4 MB; S0 allows 500 MB

    # --- Azure OpenAI (tier 4: LLM extraction for layouts the rules don't know) ---
    aoai_endpoint: str | None = None  # https://<resource>.openai.azure.com
    aoai_key: str | None = None
    aoai_deployment: str | None = None  # your deployment name, e.g. gpt-4o or gpt-4.1
    aoai_api_version: str = "2024-10-21"
    aoai_requests_per_minute: int = 60
    aoai_max_retries: int = 5
    aoai_send_images: bool = True  # attach page images for scans / handwriting (vision-capable deployment)
    aoai_max_images: int = 4
    aoai_max_text_chars: int = 60000
    aoai_max_output_tokens: int = 4000
    # USD per million tokens. Placeholders: set from your Azure OpenAI pricing for the deployed model.
    aoai_input_cost_per_mtok: float = 2.5
    aoai_output_cost_per_mtok: float = 10.0

    # --- Merged-PDF splitting ---
    split_ocr_azure: bool = True  # read scanned packet pages with Azure Read (fast, accurate) when Azure is configured
    split_ocr_chunk_pages: int = 8  # pages per Azure call (small uploads survive flaky networks better)
    split_ocr_parallel: int = 10  # Azure calls in flight while splitting

    # --- OCR / rendering ---
    tesseract_cmd: str | None = None  # autodetected on PATH when unset
    render_dpi: int = 200

    # --- Job queue (durable, in the database) ---
    worker_threads: int = 8  # documents processed in parallel per backend process; 0 = don't process here
    job_max_attempts: int = 3  # retries for a document whose processing crashes
    job_retry_base_seconds: float = 30  # backoff: 30s, 60s, 120s...
    job_lease_seconds: int = 600  # a crashed worker's job is picked up again after this long
    job_poll_seconds: float = 2.0

    # --- Orchestration thresholds ---
    accept_confidence: float = 0.85  # accept an engine's result at/above this validation score
    amount_tolerance: float = 1.0  # absolute currency tolerance for arithmetic checks
    max_cost_per_document_usd: float = 0.25  # stop escalating once a document has cost this much
    # Two independent reads (rules and LLM) must agree before auto-accepting a quote of this many pages or more (0 = off)
    cross_check_min_pages: int = 1

    # --- Sign-in and roles (worker / admin) ---
    # "local": no sign-in; everyone is ADI_AUTH_LOCAL_ROLE (admin or worker). Only for a machine nobody else can
    # reach. "b2c": every request carries an Azure AD B2C access token (MSAL), checked here.
    auth_mode: str = "local"
    auth_local_role: str = "admin"
    auth_jwks_url: str | None = None  # https://<tenant>.b2clogin.com/<tenant>.onmicrosoft.com/<policy>/discovery/v2.0/keys
    auth_issuer: str | None = None  # the token's "iss", e.g. https://<tenant>.b2clogin.com/<tenant-id>/v2.0/
    auth_audience: str | None = None  # the API app's client ID (comma-separated if several)
    auth_roles_claim: str = "extension_groups"  # claim holding the user's roles / groups
    auth_admin_role: str = "Admin"
    auth_worker_role: str = "Worker"


@lru_cache
def get_settings() -> Settings:
    return Settings()
