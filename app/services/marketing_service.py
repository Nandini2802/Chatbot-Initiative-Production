import re
from urllib.parse import urlparse

from app.services.api_cache_service import (
    get_cached_marketing_data,
)
from app.schemas.marketing import (
    MarketingAsset,
    MarketingFile,
)



FOLDER_ALIASES = {
    # Brochures
    "brochure": "brochures",
    "brochures": "brochures",

    # Videos
    "video": "videos",
    "videos": "videos",

    # Walkthrough
    "walkthrough": "walkthrough",
    "walkthroughs": "walkthrough",
    "walkthrough video": "walkthrough",
    "walkthrough videos": "walkthrough",

    # Floor plans
    "floor plan": "floor-plans",
    "floor plans": "floor-plans",
    "floor_plan": "floor-plans",
    "floor_plans": "floor-plans",
    "floor-plan": "floor-plans",
    "floor-plans": "floor-plans",
    "floorplan": "floor-plans",
    "floorplans": "floor-plans",

    # Interiors
    "gallery": "interiors",
    "interior": "interiors",
    "interiors": "interiors",
    "interior image": "interiors",
    "interior images": "interiors",
    "interior photo": "interiors",
    "interior photos": "interiors",
    "interior pictures": "interiors",

    # Exteriors
    "exterior": "exteriors",
    "exteriors": "exteriors",
    "exterior image": "exteriors",
    "exterior images": "exteriors",
    "exterior photo": "exteriors",
    "exterior photos": "exteriors",
    "exterior pictures": "exteriors",

    # Amenities
    "amenity": "amenities",
    "amenities": "amenities",
    "amenity images": "amenities",
    "amenities images": "amenities",
    "amenity photos": "amenities",

    # Social media
    "social media": "social-media",
    "social-media": "social-media",
    "social_media": "social-media",
    "social media posts": "social-media",
    "social media images": "social-media",

    # Brokers social media
    "broker social media": "brokers-social-media",
    "brokers social media": "brokers-social-media",
    "broker-social-media": "brokers-social-media",
    "brokers-social-media": "brokers-social-media",
    "broker_social_media": "brokers-social-media",
    "brokers_social_media": "brokers-social-media",

    # Factsheets
    "factsheet": "factsheet",
    "factsheets": "factsheet",
    "fact sheet": "factsheet",
    "fact sheets": "factsheet",
    "fact-sheet": "factsheet",
    "fact-sheets": "factsheet",
    "fact_sheet": "factsheet",
    "fact_sheets": "factsheet",

    # PPT
    "ppt": "ppt",
    "ppts": "ppt",
    "pptx": "ppt",
    "presentation": "ppt",
    "presentations": "ppt",
    "powerpoint": "ppt",

    # Renders
    "render": "renders",
    "renders": "renders",
    "rendering": "renders",
    "renderings": "renders",
    "render images": "renders",
    "3d render": "renders",
    "3d renders": "renders",

    # Price
    "price": "price",
    "prices": "price",
    "price list": "price",
    "price lists": "price",
    "price-list": "price",
    "price-lists": "price",
    "price_list": "price",
    "price_lists": "price",
    "price sheet": "price",
    "price sheets": "price",

    # Other
    "other": "other",
    "others": "other",
    "other materials": "other",

    # All marketing materials
    "all": "all",
    "all materials": "all",
    "all marketing materials": "all",
    "all marketing collateral": "all",
}


INDIVIDUAL_FILE_FOLDERS = {
    "brochures",
    "videos",
    "walkthrough",
}

ALLOWED_FILE_HOSTS = {
    "d39mr55n259x6c.cloudfront.net",
    "middleware.danubeproperties.com"
}

ALLOWED_ZIP_HOSTS = {
    "middleware.danubeproperties.com",
    "middleware-uat.danubeproperties.com"
}


def normalize_project_name(name: str) -> str:
    value = name.casefold().strip()

    value = re.sub(
        r"\bby\s+danube\b",
        "",
        value,
    )

    return re.sub(r"[^a-z0-9]", "", value)


def safe_url(value: str | None, hosts: set[str]) -> str | None:
    if not isinstance(value, str):
        return None

    parsed = urlparse(value.strip())

    if (
        parsed.scheme != "https"
        or parsed.hostname not in hosts
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None

    return value.strip()



def get_marketing_file_metadata(groups, folder=None):
    """
    Return file count, total source size, and
    latest upload timestamp from Marketing API.

    If any matching file has an unknown size,
    total_size_bytes remains None.

    The result is not the compressed ZIP size.
    """
    count = 0
    total_size = 0
    missing_size = False
    latest_upload = None

    for group in groups or []:
        if not isinstance(group, list):
            continue

        for item in group:
            if not isinstance(item, dict):
                continue

            if folder is not None:
                if item.get("folder_key") != folder:
                    continue

            count += 1

            size = item.get("size")

            if type(size) is int and size >= 0:
                total_size += size
            else:
                missing_size = True

            uploaded_at = item.get("uploaded_at")

            if isinstance(uploaded_at, str):
                uploaded_at = uploaded_at.strip()

                if uploaded_at:
                    if (
                        latest_upload is None
                        or uploaded_at > latest_upload
                    ):
                        latest_upload = uploaded_at

    return {
        "total_files": count,
        "total_size_bytes": (
            None if missing_size or count == 0
            else total_size
        ),
        "updated_at": latest_upload,
    }


class MarketingService:

    def __init__(self, redis_client):
        self.redis = redis_client

    async def get_assets(
        self,
        project_name: str,
        asset_types: list[str],
        language: str | None = None,
    ) -> list[MarketingAsset]:

        response = await get_cached_marketing_data(
            self.redis
        )

        if not isinstance(response, dict):
            raise RuntimeError(
                "Marketing catalog is unavailable"
            )

        # Existing cache helper returns the outer
        # response["data"], which contains another
        # "data" object in your current cache.
        payload = response.get("data", response)

        if not isinstance(payload, dict):
            raise RuntimeError(
                "Invalid marketing catalog structure"
            )

        projects = payload.get("marketingCollateral", [])

        if not isinstance(projects, list):
            raise RuntimeError(
                "Invalid marketing project list"
            )

        requested_name = normalize_project_name(
            project_name
        )

        project = next(
            (
                item
                for item in projects
                if isinstance(item, dict)
                and normalize_project_name(
                    str(item.get("project_title", ""))
                ) == requested_name
            ),
            None,
        )

        if project is None:
            return []

        result = []

        for requested_type in dict.fromkeys(asset_types):

            folder = FOLDER_ALIASES.get(
                requested_type.casefold().strip()
            )

            if folder is None:
                continue

            download_urls = project.get(
                "download_urls", {}
            ) or {}

            
            if folder == "all":
                zip_url = safe_url(
                    (
                        download_urls.get(
                            "download_all", {}
                        ) or {}
                    ).get("url"),
                    ALLOWED_ZIP_HOSTS,
                )

                if zip_url:
                    metadata = get_marketing_file_metadata(
                        project.get(
                            "marketing_collateral_row_assets",
                            [],
                        )
                    )

                    result.append(
                        MarketingAsset(
                            project=project["project_title"],
                            asset_type="all",
                            zip_url=zip_url,
                            total_files=metadata["total_files"],
                            total_size_bytes=metadata[
                                "total_size_bytes"
                            ],
                            updated_at=metadata["updated_at"],
                        )
                    )

                continue


            files = []

            # API returns nested lists of files
            for group in project.get(
                "marketing_collateral_row_assets", []
            ) or []:

                if not isinstance(group, list):
                    continue

                for item in group:

                    if not isinstance(item, dict):
                        continue

                    if item.get("folder_key") != folder:
                        continue

                    url = safe_url(
                        item.get("download_url"),
                        ALLOWED_FILE_HOSTS,
                    )

                    if not url:
                        continue

                    name = str(
                        item.get("original_name")
                        or item.get("file_name")
                        or "Download"
                    )

                    
                    files.append(
                        MarketingFile(
                            name=name,
                            download_url=url,
                            file_size_bytes=(
                                item.get("size")
                                if (
                                    type(item.get("size")) is int
                                    and item["size"] >= 0
                                )
                                else None
                            ),
                            updated_at=(
                                item.get("uploaded_at")
                                if isinstance(
                                    item.get("uploaded_at"),
                                    str,
                                )
                                else None
                            ),
                        )
                    )


            # Explicit language filtering requires
            # verified language metadata. The API
            # sample has filenames, not a language field.
            if language:
                # Do not guess language from arbitrary
                # filename fragments.
                pass

            folder_info = (
                download_urls.get("folders", {}) or {}
            ).get(folder, {}) or {}

            zip_url = safe_url(
                folder_info.get("url"),
                ALLOWED_ZIP_HOSTS,
            )

            metadata = get_marketing_file_metadata(
                project.get(
                    "marketing_collateral_row_assets",
                    [],
                ),
                folder=folder,
            )

            if folder in INDIVIDUAL_FILE_FOLDERS:
                # Individual brochure/video links
                if not files:
                    continue

                result.append(
                    MarketingAsset(
                        project=project["project_title"],
                        asset_type=folder,
                        files=files,
                        total_files=len(files),
                    )
                )

            
            else:
                # Other assets use ZIP downloads
                if not zip_url:
                    continue

                result.append(
                    MarketingAsset(
                        project=project["project_title"],
                        asset_type=folder,
                        zip_url=zip_url,
                        total_files=metadata["total_files"],
                        total_size_bytes=metadata[
                            "total_size_bytes"
                        ],
                        updated_at=metadata["updated_at"],
                    )
                )

        return result