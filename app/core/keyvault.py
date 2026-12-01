import asyncio
import logging
import os
import time

from pydantic import BaseModel, SecretStr

from azure.identity.aio import DefaultAzureCredential
from azure.keyvault.secrets.aio import SecretClient
from azure.core.exceptions import (
    ServiceRequestError,
    ServiceResponseError,
    HttpResponseError,
)

from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.core.config import get_settings, get_local_secrets


logger = logging.getLogger(__name__)

SECRET_CACHE_TTL_SECONDS = int(
    os.getenv("SECRET_CACHE_TTL_SECONDS", "3600")
)


# Secrets required for the application's core services.
CORE_SECRET_FIELDS = frozenset({
    "postgres_url",
    "redis_host",
    "redis_port",
    "pinecone_api_key",
    "applicationinsights_connection_string",
    "foundry_openai_api_key",
    "foundry_openai_secondary_api_key",
})


SECRET_NAMES = {
    "postgres_url": "postgres-url",
    "redis_host": "redis-host",
    "redis_port": "redis-port",
    "pinecone_api_key": "pinecone-api-key",
    "applicationinsights_connection_string":
        "applicationinsights-connection-string",
    "marketing_api_key": "marketing-api-key",
    "foundry_openai_api_key": "foundry-openai-api-key",
    "foundry_openai_secondary_api_key":
        "foundry-openai-secondary-api-key",
    "inventory_client_id": "inventory-client-id",
    "inventory_client_secret": "inventory-client-secret",
    "inventory_test_cookie": "inventory-test-cookie",
    "currency_api_cookie": "currency-api-cookie",
    "osf_portfolio_api_key": "osf-portfolio-api-key",
    "google_maps_api_key": "google-maps-api-key",
    "how_to_videos_api_key": "how-to-videos-api-key",
}


# Stored only in application process memory.
_secret_cache: dict[str, tuple[str, float]] = {}
_secret_locks: dict[str, asyncio.Lock] = {}


class AppSecrets(BaseModel):
    postgres_url: SecretStr
    redis_host: str
    redis_port: int
    pinecone_api_key: SecretStr
    applicationinsights_connection_string: SecretStr

    foundry_openai_api_key: SecretStr
    foundry_openai_secondary_api_key: SecretStr

    # Feature-specific secrets are optional until needed.
    marketing_api_key: SecretStr = SecretStr("")
    inventory_client_id: SecretStr = SecretStr("")
    inventory_client_secret: SecretStr = SecretStr("")
    inventory_test_cookie: SecretStr = SecretStr("")
    currency_api_cookie: SecretStr = SecretStr("")
    osf_portfolio_api_key: SecretStr = SecretStr("")
    google_maps_api_key: SecretStr = SecretStr("")
    how_to_videos_api_key: SecretStr = SecretStr("")


def is_retryable_error(exc: BaseException) -> bool:

    if isinstance(
        exc,
        (ServiceRequestError, ServiceResponseError),
    ):
        return True

    if isinstance(exc, HttpResponseError):
        return exc.status_code in (
            408, 429, 500, 502, 503, 504
        )

    return False


class KeyVaultService:

    def __init__(self):

        settings = get_settings()

        if not settings.key_vault_url:
            raise ValueError(
                "KEY_VAULT_URL is not configured"
            )

        self.settings = settings
        self.credential = DefaultAzureCredential()

        self.client = SecretClient(
            vault_url=settings.key_vault_url,
            credential=self.credential,
            retry_total=0,
        )

    async def _fetch_secret(self, secret_name: str) -> str:

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(
                    self.settings.retry_attempts
                ),
                wait=wait_exponential(
                    multiplier=1,
                    min=self.settings.retry_min_wait_seconds,
                    max=self.settings.retry_max_wait_seconds,
                ),
                retry=retry_if_exception(
                    is_retryable_error
                ),
                reraise=True,
            ):
                with attempt:
                    secret = await self.client.get_secret(
                        secret_name
                    )

                    if secret.value is None:
                        raise ValueError(
                            f"Secret '{secret_name}' has no value"
                        )

                    return secret.value

        except Exception:
            logger.exception(
                "KEY_VAULT_FETCH_FAILED | secret=%s",
                secret_name,
            )
            raise

    async def get_secret(self, secret_name: str) -> str:

        cache_key = (
            f"{self.settings.key_vault_url}:{secret_name}"
        )

        cached = _secret_cache.get(cache_key)

        if cached and time.monotonic() < cached[1]:
            logger.debug(
                "KEY_VAULT_CACHE_HIT | secret=%s",
                secret_name,
            )
            return cached[0]

        lock = _secret_locks.setdefault(
            cache_key,
            asyncio.Lock(),
        )

        async with lock:
            cached = _secret_cache.get(cache_key)

            if cached and time.monotonic() < cached[1]:
                return cached[0]

            started = time.perf_counter()

            value = await self._fetch_secret(secret_name)

            if SECRET_CACHE_TTL_SECONDS > 0:
                _secret_cache[cache_key] = (
                    value,
                    time.monotonic()
                    + SECRET_CACHE_TTL_SECONDS,
                )

            logger.info(
                "KEY_VAULT_CACHE_REFRESH | "
                "secret=%s | latency_ms=%.2f",
                secret_name,
                (time.perf_counter() - started) * 1000,
            )

            return value

    async def close(self):
        await self.client.close()
        await self.credential.close()


async def load_application_secrets(
    *,
    feature_fields: set[str] | None = None,
) -> AppSecrets:
    """
    feature_fields=None:
        Load all secrets (backward compatible).

    feature_fields=set():
        Load core secrets only.

    feature_fields={"inventory_client_id", ...}:
        Load core secrets + selected feature secrets.
    """

    settings = get_settings()

    if feature_fields is None:
        required_fields = set(SECRET_NAMES)
    else:
        unknown = set(feature_fields) - set(SECRET_NAMES)

        if unknown:
            raise ValueError(
                f"Unknown secret fields: {sorted(unknown)}"
            )

        required_fields = (
            set(CORE_SECRET_FIELDS) | set(feature_fields)
        )

    # Preserve deterministic field order.
    fields = [
        field
        for field in SECRET_NAMES
        if field in required_fields
    ]

    if settings.environment == "local":
        local = get_local_secrets()

        values = {
            field: getattr(local, field)
            for field in fields
        }

        return AppSecrets.model_validate(values)

    vault_url = settings.key_vault_url

    if not vault_url:
        raise ValueError("KEY_VAULT_URL is not configured")

    # Avoid even constructing Azure SDK clients
    # when all required secrets are already cached.
    now = time.monotonic()

    all_cached = all(
        (cached := _secret_cache.get(
            f"{vault_url}:{SECRET_NAMES[field]}"
        )) is not None
        and now < cached[1]
        for field in fields
    )

    if all_cached:
        values = {
            field: _secret_cache[
                f"{vault_url}:{SECRET_NAMES[field]}"
            ][0]
            for field in fields
        }

        logger.debug(
            "APPLICATION_SECRETS_MEMORY_CACHE_HIT"
        )

    else:
        vault = KeyVaultService()

        try:
            # Concurrent fetching. Each secret has its own lock.
            results = await asyncio.gather(
                *[
                    vault.get_secret(SECRET_NAMES[field])
                    for field in fields
                ],
                return_exceptions=True,
            )

            for result in results:
                if isinstance(result, BaseException):
                    raise result

            values = dict(zip(fields, results))

        finally:
            await vault.close()

    return AppSecrets.model_validate(values)
