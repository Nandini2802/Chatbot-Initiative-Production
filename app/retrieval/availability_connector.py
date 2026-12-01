
import logging
from urllib.parse import urlparse

from curl_cffi.requests import AsyncSession
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import get_settings
from app.core.middleware_headers import build_middleware_headers

from app.utils.availability_filters import (
    AVAILABILITY_FILTER_KEYS,
)


logger = logging.getLogger(__name__)

# Add other approved hosts only after verifying
# the actual middleware response.
ALLOWED_REPORT_HOSTS = {
    "d39mr55n259x6c.cloudfront.net",
}


class AvailabilityAPIError(Exception):
    pass

class AvailabilityNotAvailableError(Exception):
    """The middleware confirms there is no availability to download."""
    pass

class AvailabilityReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    file_url: str
    file_name: str
    file_type: str
    total_records: int | None = Field(
        default=None,
        ge=0,
    )


class AvailabilityConnector:

    def __init__(self):
        self.settings = get_settings()

    async def download(
        self,
        *,
        project_id: str,
        currency: str,
        file_type: str,
        access_token: str,
        user_id: str,
        listing_filters: dict[str, list[str] | str] | None = None,
    ) -> AvailabilityReport:

        if not access_token or not user_id:
            raise AvailabilityAPIError(
                "Authenticated user details are missing."
            )

        headers = build_middleware_headers({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })

        if listing_filters is not None:

            if not listing_filters.get("projectName"):
                raise AvailabilityAPIError(
                    "Project name is missing from the listing."
                )

            if set(listing_filters) - AVAILABILITY_FILTER_KEYS:
                raise AvailabilityAPIError(
                    "Unsupported availability filter."
                )


            for filter_key, values in listing_filters.items():

                # Area filter accepts a string instead of a list.
                if filter_key == "Total_Saleable_Area_In_Sq_Ft__c":

                    if (
                        not isinstance(values, str)
                        or not values.strip()
                    ):
                        raise AvailabilityAPIError(
                            "Invalid availability area filter."
                        )

                    allowed_prefixes = (
                        "greater_then ",
                        "less_then ",
                        "range ",
                        "exact ",
                    )

                    if not values.startswith(allowed_prefixes):
                        raise AvailabilityAPIError(
                            "Unsupported availability area filter format."
                        )

                    continue

                # All other filters must remain lists of strings.
                if (
                    not isinstance(values, list)
                    or not values
                    or not all(
                        isinstance(value, str) and value.strip()
                        for value in values
                    )
                ):
                    raise AvailabilityAPIError(
                        f"Invalid availability filter values: {filter_key}"
                    )


            payload = {
                "currency_code": currency,
                "file_type": file_type,
                **listing_filters,
            }

        else:

            # Existing Overall Project Download Availability.
            payload = {
                "project_id": project_id,
                "currency_code": currency,
                "file_type": file_type,
            }

        logger.info(
            "AVAILABILITY_DOWNLOAD_PAYLOAD | mode=%s | payload=%s",
            "filtered" if listing_filters is not None else "standard",
            payload,
        )

        try:
            async with AsyncSession(
                impersonate="chrome",
                timeout=self.settings.availability_timeout_seconds,
                allow_redirects=False,
            ) as session:

                response = await session.post(
                    self.settings.availability_api_url,
                    headers=headers,
                    json=payload,
                )

                if response.status_code != 200:
                    logger.error(
                        "AVAILABILITY_API_HTTP_ERROR | "
                        "status_code=%s",
                        response.status_code,
                    )
                    raise AvailabilityAPIError(
                        "Availability middleware returned "
                        f"HTTP {response.status_code}."
                    )

                body = response.json()

        except AvailabilityAPIError:
            raise

        except Exception as exc:
            logger.exception(
                "AVAILABILITY_MIDDLEWARE_REQUEST_FAILED"
            )
            raise AvailabilityAPIError(
                "The availability middleware request failed."
            ) from exc

        metadata = body.get("metaData") or {}

        if (
            str(metadata.get("status")).upper() != "SUCCESS"
            or str(metadata.get("statusCode")) != "200"
        ):
            raise AvailabilityAPIError(
                "The availability API returned "
                "an unsuccessful result."
            )

        data = body.get("data") or {}

        file_url = data.get("file_url")
        file_name = data.get("file_name")
        total_records = data.get("total_records")

        if (
            total_records == 0
            and not file_url
            and not file_name
        ):
            logger.info(
                "AVAILABILITY_NO_DATA | project_id=%s | currency=%s | file_type=%s",
                project_id,
                currency,
                file_type,
            )

            raise AvailabilityNotAvailableError(
                "No availability report exists for the selected project."
            )

        try:
            report = AvailabilityReport.model_validate(data)
        except Exception as exc:
            raise AvailabilityAPIError(
                "Invalid availability file information."
            ) from exc

        parsed = urlparse(report.file_url)

        if (
            parsed.scheme != "https"
            or parsed.hostname not in ALLOWED_REPORT_HOSTS
            or parsed.username is not None
            or parsed.password is not None
        ):
            logger.error(
                "AVAILABILITY_FILE_HOST_REJECTED | host=%s",
                parsed.hostname,
            )
            raise AvailabilityAPIError(
                "The report service returned "
                "an unsupported download URL."
            )

        expected_extension = (
            ".pdf" if file_type == "pdf" else ".xlsx"
        )

        if not report.file_name.lower().endswith(
            expected_extension
        ):
            raise AvailabilityAPIError(
                "The returned filename does not match "
                "the requested format."
            )

        if report.file_type.lower() != file_type:
            raise AvailabilityAPIError(
                "The returned file format does not match "
                "the requested format."
            )

        return report
