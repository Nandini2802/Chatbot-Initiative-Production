
import hashlib
import json
import logging
import os

from app.services.inventory_catalog_service import (
    InventoryCatalogService,
)

from app.services.project_codes import (
    build_project_code_map,
)


logger = logging.getLogger(__name__)

CATALOG_TTL_SECONDS = int(
    os.getenv(
        "PROJECT_CATALOG_TTL_SECONDS",
        "21600",
    )
)


class RoutingCatalogCacheService:

    def __init__(self, redis_client):
        self.redis = redis_client

    @staticmethod
    def cache_key(
        user_id: str,
        role: str,
        employee_type: str,
        access_token: str,
    ) -> str:
        # Scope cache to the current user's authorization.
        # Do not store the access token itself.
        scope = json.dumps(
            [
                user_id,
                role,
                employee_type,
                access_token,
            ],
            separators=(",", ":"),
        )

        digest = hashlib.sha256(
            scope.encode("utf-8")
        ).hexdigest()

        return (
            "danube:routing:inventory_catalog:v1:"
            + digest
        )

    async def get(
        self,
        *,
        user_id: str,
        role: str,
        employee_type: str,
        access_token: str,
    ) -> dict | None:

        key = self.cache_key(
            user_id,
            role,
            employee_type,
            access_token,
        )

        try:
            raw = await self.redis.get(key)

            if raw is None:
                logger.info(
                    "ROUTING_CATALOG_CACHE_MISS"
                )
                return None

            data = json.loads(raw)

            if not isinstance(data, dict):
                return None

            required = (
                "active_projects",
                "unit_projects",
                "active_project_names",
            )

            if not all(
                isinstance(data.get(name), list)
                for name in required
            ):
                return None

            if not isinstance(
                data.get("project_codes"),
                dict,
            ):
                return None

            logger.info(
                "ROUTING_CATALOG_CACHE_HIT | "
                "active=%s | visible=%s",
                len(data["active_projects"]),
                len(data["unit_projects"]),
            )

            return data

        except Exception:
            logger.exception(
                "ROUTING_CATALOG_CACHE_READ_FAILED"
            )
            return None

    async def save(
        self,
        *,
        user_id: str,
        role: str,
        employee_type: str,
        access_token: str,
        snapshot,
    ) -> dict:

        catalogs = InventoryCatalogService.build(
            snapshot
        )

        # Preserve the ordering used by streaming_service.
        active_project_names = list(
            dict.fromkeys(
                project.project_name
                for project in snapshot.projects
                if project.project_name
            )
        )

        project_codes = build_project_code_map(
            getattr(snapshot, "units", None) or [],
            project_names=active_project_names,
        )

        # JSON converts tuples to lists.
        # We restore tuples when reading the cache.
        data = {
            "active_projects": catalogs.active_projects,
            "unit_projects": catalogs.unit_projects,
            "active_project_names": active_project_names,
            "project_codes": {
                code: list(names)
                for code, names in project_codes.items()
            },
        }

        key = self.cache_key(
            user_id,
            role,
            employee_type,
            access_token,
        )

        try:
            await self.redis.set(
                key,
                json.dumps(
                    data,
                    ensure_ascii=False,
                ),
                ex=CATALOG_TTL_SECONDS,
            )

            logger.info(
                "ROUTING_CATALOG_CACHE_SAVED | "
                "active=%s | visible=%s | ttl=%s",
                len(catalogs.active_projects),
                len(catalogs.unit_projects),
                CATALOG_TTL_SECONDS,
            )

        except Exception:
            # Live inventory can still serve the request.
            logger.exception(
                "ROUTING_CATALOG_CACHE_WRITE_FAILED"
            )

        return data
