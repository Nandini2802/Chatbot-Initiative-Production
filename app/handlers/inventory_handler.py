import logging
import asyncio
import re

from app.schemas.handler_result import HandlerResult
from app.schemas.retrieval import InventorySnapshot
from app.services.inventory_filter_service import (
    InventoryFilterService,
    normalize_unit_identifier,
    norm,
)
from app.services.template_service import TemplateService
from app.handlers.payment_plan_handler import PaymentPlanHandler
from app.services.project_name_service import normalize_project_name
from app.services.unit_comparison_client import UnitComparisonClient
from app.services.unit_comparison_mapper import map_comparison
from app.handlers.payment_plan_handler import PaymentPlanHandler
from app.services.inventory_filter_service import as_decimal
from app.services.unit_comparison_resolver import (
    resolve_comparison_unit,
)

from app.retrieval.unit_layout_connector import (
    UnitLayoutConnector,
    UnitLayoutAPIError,
)

from app.retrieval.unit_details_connector import (
    UnitDetailsConnector,
    UnitDetailsAPIError,
)

from app.services.inventory_attribute_resolver import match_location

from app.retrieval.project_coordinates_connector import (
    ProjectCoordinatesConnector,
)

from app.retrieval.inventory_normalizer import (
    clean_project_image_url,
)

from app.utils.availability_filters import (
    build_listing_availability_filters,
    get_unsupported_availability_filters,
)

logger = logging.getLogger(__name__)


class InventoryHandler:

    MAX_DISPLAY_UNITS = 10

    def __init__(
        self,
        snapshot: InventorySnapshot,
        payment_client=None,
        payment_token: str | None = None,
        user_id: str | None = None,
    ):
        self.snapshot = snapshot
        self.payment_client = payment_client
        self.payment_token = payment_token
        self.user_id = user_id
        self.filter_service = InventoryFilterService()
        self.template_service = TemplateService()
        self.unit_comparison_client = UnitComparisonClient()
        self.unit_layout_connector = UnitLayoutConnector()
        self.unit_details_connector = UnitDetailsConnector()
        self.project_details_connector = ProjectCoordinatesConnector()


    @staticmethod
    def _get_distinct_unit_types(units) -> list[str]:
        """
        Return unique full unit-type descriptions
        from the matching authorized inventory units.

        Preserve type codes and convertible-bedroom
        information exactly as supplied.
        """
        unique_types = {}

        for unit in units:
            raw_type = unit.unit_type

            if not isinstance(raw_type, str):
                continue

            # Remove extra whitespace without
            # changing the actual description.
            unit_type = " ".join(raw_type.split())

            if not unit_type:
                continue

            if unit_type.casefold() in {
                "none", "null", "n/a", "na", "-"
            }:
                continue

            # Case-insensitive deduplication.
            key = unit_type.casefold()

            if key not in unique_types:
                unique_types[key] = unit_type

        return list(unique_types.values())

    async def handle(self, intent) -> HandlerResult:

        result = HandlerResult(intent="inventory")

        operation = intent.inventory_operation

        if operation == "unit_layout_plan":
            return await self._handle_unit_layout_plan(
                intent,
                result,
            )

        if operation == "project_comparison":
            return await self._handle_project_comparison(
                intent,
                result,
            )

        # Project-level inventory
        if (
            intent.intent == "project_information"
            or intent.inventory_scope == "projects"
        ):
            return self._handle_projects(intent, result)

        if intent.inventory_scope != "units":
            result.messages.append(
                "Just to make sure I get this right, "
                "are you looking for project information "
                " or details about a specific unit?"
            )
            return result

        # Unit comparison
        if operation == "unit_comparison":
            return await self._handle_comparison(intent, result)

        # Unit search / details
        if operation == "unit_details" and intent.unit_number:

            requested = normalize_unit_identifier(
                intent.unit_number
            )

            matches = [
                unit
                for unit in self.snapshot.units
                if requested
                and requested in {
                    normalize_unit_identifier(unit.unit_name),
                    normalize_unit_identifier(unit.unit_code),
                    normalize_unit_identifier(unit.unit_id),
                }
                and (
                    not intent.project_name
                    or normalize_project_name(unit.project_name or "")
                    == normalize_project_name(intent.project_name)
                )
            ]


        else:
            matches = self.filter_service.filter_units(
                units=self.snapshot.units,
                intent=intent,
            )

            logger.info(
                "INVENTORY_FILTER_AUDIT | "
                "view=%r | location=%r | status=%r | "
                "min_price=%r | max_price=%r | "
                "total_visible=%d | filtered_matches=%d",
                intent.view,
                intent.project_location,
                intent.status,
                intent.min_price,
                intent.max_price,
                len(self.snapshot.units),
                len(matches),
            )

        if not matches:

            result.generation_context = {
                "service": "inventory",
                "operation": operation or "unit_search",
                "match_status": "no_exact_matches",
                "requested_project": intent.project_name,
                "total_matches": 0,
                "exact_matches": [],
                "related_units": [],
                "related_units_are_not_exact_matches": True,
                "applied_filters": {
                    "project_name": intent.project_name,
                    "project_location": intent.project_location,
                    "view": intent.view,
                    "typology": intent.typology,
                    "unit_type": intent.unit_type,
                    "category": intent.category,
                    "status": intent.status,
                    "handover_status": intent.handover_status,
                    "construction_status": intent.construction_status,
                    "bedrooms": intent.bedrooms,
                    "min_price": intent.min_price,
                    "max_price": intent.max_price,
                    "currency": intent.currency,
                },
            }

            result.has_data = True
            return result

        # Unit details require exactly one match.
        if operation == "unit_details" and len(matches) != 1:
            result.messages.append(
                "I found more than one unit with that number. "
                "Could you tell me the project name and the exact unit you mean?"
            )
            return result

        price_selection = getattr(
            intent,
            "price_selection",
            None,
        )

        is_extreme_price_search = (
            price_selection in {
                "cheapest",
                "most_expensive",
            }
        )

        sort_by = getattr(intent, "sort_by", None)

        descending = sort_by == "price_desc"

        def price_sort_key(unit):
            price = as_decimal(unit.price)

            return (
                price is None,
                (
                    -price if descending else price
                ) if price is not None else 0,
            )

        price_sorted_matches = sorted(
            matches,
            key=price_sort_key,
        )

        displayed = (
            price_sorted_matches
            if is_extreme_price_search
            else price_sorted_matches[:self.MAX_DISPLAY_UNITS]
        )


        safe_units = [
            self._unit_data(unit)
            for unit in displayed
        ]

        if operation == "unit_details" and len(matches) == 1:

            selected_unit = matches[0]

            safe_units[0]["area_sqft"] = None
            safe_units[0]["internal_saleable_area"] = None
            safe_units[0]["balcony_area_sqm"] = None

            if selected_unit.unit_id:

                try:
                    areas = await (
                        self.unit_details_connector.get_unit_areas(
                            unit_id=str(selected_unit.unit_id),
                        )
                    )

                    safe_units[0].update(areas)

                    logger.info(
                        "UNIT_DETAILS_AREA_FETCH_SUCCESS | unit=%s",
                        selected_unit.unit_name,
                    )

                except UnitDetailsAPIError:
                    logger.warning(
                        "UNIT_DETAILS_AREA_FETCH_FAILED | unit=%s",
                        selected_unit.unit_name,
                    )

            else:
                logger.warning(
                    "UNIT_DETAILS_MISSING_SALESFORCE_ID"
                )

        show_unit_type_summary = (
            intent.request_unit_type_summary
            and operation in (None, "unit_search")
        )

        distinct_unit_types = (
            self._get_distinct_unit_types(matches)
            if show_unit_type_summary
            else []
        )

        logger.info(
            "INVENTORY_UNIT_TYPE_SUMMARY | "
            "enabled=%s | distinct_count=%d",
            show_unit_type_summary,
            len(distinct_unit_types),
        )

        # STEP 2: Enrich unit details using Active Projects API data.
        if operation == "unit_details" and len(matches) == 1:

            unit = matches[0]

            # Match the project using Salesforce project ID.
            project = next(
                (
                    p for p in self.snapshot.projects
                    if (
                        unit.project_id
                        and p.project_id == unit.project_id
                    )
                ),
                None,
            )

            # Fall back to project-name matching.
            if project is None:
                project = next(
                    (
                        p for p in self.snapshot.projects
                        if normalize_project_name(p.project_name)
                        == normalize_project_name(unit.project_name or "")
                    ),
                    None,
                )

            # Enrich the unit using its matched Active Projects record.
            safe_units[0]["project_information"] = (
                self._project_data(project) if project else None
            )

            logger.debug(
                "INVENTORY_CROSS_API_MATCH | unit=%s | matched=%s",
                unit.unit_name,
                project.project_name if project else None,
            )

        result.generation_context = {
            "service": "inventory",
            "operation": operation or "unit_search",
            "project": intent.project_name,
            "total_matches": len(matches),
            "displayed_count": len(displayed),
            "units": safe_units,
            "price_selection": (
                price_selection
                if is_extreme_price_search
                else None
            ),
            "selected_price": (
                str(matches[0].price)
                if is_extreme_price_search and matches
                else None
            ),
            "price_tie_count": (
                len(matches)
                if is_extreme_price_search
                else 0
            ),
            "show_unit_type_summary": show_unit_type_summary,
            "distinct_unit_types": distinct_unit_types,
            "unit_type_count": len(distinct_unit_types),
            "applied_filters": {
                "project_name": intent.project_name,
                "project_location": intent.project_location,
                "view": intent.view,
                "typology": intent.typology,
                "unit_type": intent.unit_type,
                "category": intent.category,
                "status": intent.status,
                "handover_status": intent.handover_status,
                "construction_status": intent.construction_status,
                "bedrooms": intent.bedrooms,
                "min_price": intent.min_price,
                "max_price": intent.max_price,
                "currency": intent.currency,
                "requires_pool": intent.requires_pool,
                "requires_duplex": intent.requires_duplex,
            },
        }

        
        # Individual unit details: render the same
        # structured HTML style as project details.
        if operation == "unit_details" and len(matches) == 1:

            unit_data = safe_units[0]

            project_data = unit_data.get(
                "project_information"
            )

            result.html_blocks.append({
                "card_type": "unit_details",
                "html": self.template_service.render(
                    "unit_details.html.j2",
                    unit=unit_data,
                    project=project_data,
                ),
            })

        elif operation != "unit_details":

            html_units = [
                self._unit_data(unit)
                for unit in price_sorted_matches
            ]

            result.html_blocks.append({
                "card_type": "inventory_listing",
                "html": self.template_service.render(
                    "listing 2.html.j2",
                    units=html_units,
                    total_matches=len(matches),
                ),
            })

            # Preserve actual Unit Listing filters.
            availability_filters = (
                build_listing_availability_filters(
                    intent=intent,
                    displayed_units=price_sorted_matches,
                )
            )

            unsupported_filters = (
                get_unsupported_availability_filters(intent)
            )


            # Ensure requested filters were successfully mapped
            # before allowing a filtered availability download.

            if getattr(intent, "series", None) is not None:
                if not availability_filters.get("SERIES_VALUE"):
                    unsupported_filters.append(
                        "series_mapping_missing"
                    )

            if (
                getattr(intent, "min_area_sqft", None) is not None
                or getattr(intent, "max_area_sqft", None) is not None
            ):
                if not availability_filters.get(
                    "Total_Saleable_Area_In_Sq_Ft__c"
                ):
                    unsupported_filters.append(
                        "area_mapping_missing"
                    )

            if (
                getattr(intent, "floor_number", None) is not None
                or getattr(intent, "min_floor", None) is not None
                or getattr(intent, "max_floor", None) is not None
            ):
                if not availability_filters.get("FloorNumber__c"):
                    unsupported_filters.append(
                        "floor_mapping_missing"
                    )


            result.generation_context[
                "listing_availability_context"
            ] = {
                "filters": availability_filters,
                "unsupported_filters": unsupported_filters,
                "total_matches": len(matches),
            }


        result.has_data = True

        return result

    
    async def _handle_unit_layout_plan(
        self,
        intent,
        result: HandlerResult,
    ) -> HandlerResult:

        # 1. Get the unit reference supplied by the router.
        identifier = (
            getattr(intent, "unit_number", None)
            or getattr(intent, "unit_name", None)
            or getattr(intent, "unit_id", None)
        )

        if not identifier:
            result.messages.append(
                "Please provide the unit name or number "
                "to get its layout plan."
            )
            return result

        # 2. Resolve the unit using the existing
        # authorized inventory matching logic.
        unit, match_status = resolve_comparison_unit(
            identifier=identifier,
            units=self.snapshot.units,
            project_hint=getattr(
                intent,
                "project_name",
                None,
            ),
        )

        if match_status == "ambiguous":
            result.messages.append(
                f"Multiple units match '{identifier}'. "
                "Please provide the full unit name "
                "or project to identify the correct unit."
            )
            return result

        if match_status != "matched" or unit is None:
            result.messages.append(
                f"I couldn't find unit '{identifier}' "
                "in your visible inventory. "
                "Please check the unit name or number."
            )
            return result

        # 3. Salesforce unit ID is required for API.
        if not unit.unit_id:
            result.messages.append(
                "The selected unit does not have a valid "
                "unit ID. Unable to retrieve its layout plan."
            )
            return result

        # 4. Check authentication.
        if not self.payment_token or not self.user_id:
            result.messages.append(
                "Authentication is required to "
                "retrieve the unit layout plan."
            )
            return result

        # 5. Call the new Unit Data API.
        try:
            files = (
                await self.unit_layout_connector.get_layout_plans(
                    unit_id=str(unit.unit_id),
                    access_token=self.payment_token,
                    user_id=self.user_id,
                )
            )

        except UnitLayoutAPIError:
            logger.exception(
                "UNIT_LAYOUT_PLAN_API_FAILED"
            )
            result.messages.append(
                "Unable to retrieve the layout plan "
                "right now. Please try again."
            )
            return result

        # 6. Handle empty floorPlanFiles.
        if not files:
            result.messages.append(
                f"No layout plan is currently available "
                f"for {unit.unit_name or identifier}."
            )
            return result

        # 7. Render HTML using the new template.
        unit_name = (
            unit.unit_name
            or unit.unit_code
            or str(identifier)
        )

        html = self.template_service.render_unit_layout_plan(
            unit_name=unit_name,
            files=files,
        )

        result.html_blocks.append({
            "card_type": "unit_layout_plan",
            "html": html,
        })

        # 8. Add structured file metadata.
        for file in files:
            result.files.append({
                "name": file["name"],
                "type": "unit_layout_plan",
                "download_url": file["download_url"],
                "file_size_bytes": file["file_size_bytes"],
                "file_size_display": (
                    self.template_service.format_file_size(
                        file["file_size_bytes"]
                    )
                ),
                "unit_id": str(unit.unit_id),
                "unit_name": unit_name,
            })

        # 9. Verified context for generation LLM.
        result.generation_context = {
            "service": "inventory",
            "operation": "unit_layout_plan",
            "unit_id": str(unit.unit_id),
            "unit_name": unit_name,
            "project_name": unit.project_name,
            "layout_plan_available": True,
            "file_count": len(files),
            "file_names": [
                file["name"] for file in files
            ],
        }

        result.has_data = True

        return result

    def _handle_projects(self, intent, result):
        projects = self.snapshot.projects

        # Filter by exact resolved project name.
        if intent.project_name:
            requested = normalize_project_name(
                intent.project_name
            )

            projects = [
                project
                for project in projects
                if normalize_project_name(
                    project.project_name or ""
                ) == requested
            ]

        # Filter by location, including approved aliases.
        if intent.project_location:
            projects = [
                project
                for project in projects
                if match_location(
                    intent.project_location,
                    project.location,
                )
            ]

        logger.info(
            "INVENTORY_PROJECT_LOCATION_FILTER | "
            "location=%r | matches=%d",
            intent.project_location,
            len(projects),
        )

        if not projects:
            result.messages.append(
                "Sorry, I couldn't find an active project matching your request. Could you check the project name and try again?"
            )
            return result

        safe_projects = [
            self._project_data(project)
            for project in projects[:20]
        ]

        result.generation_context = {
            "service": "inventory",
            "operation": "project_info",
            "projects": safe_projects,
            "total_matches": len(projects),
        }

        result.has_data = True

        return result

    async def _handle_comparison(self, intent, result):

        identifiers = intent.compare_unit_numbers or []

        if len(identifiers) != 2:
            result.messages.append(
                "To compare units, please share exactly two unit numbers, "
                "for example Unit 1203 and Unit 1507."
            )
            return result

        selected = []
        selected_keys = set()

        for identifier in identifiers:

            unit, match_status = resolve_comparison_unit(
                identifier=identifier,
                units=self.snapshot.units,
                project_hint=intent.project_name,
            )

            if match_status == "ambiguous":
                result.messages.append(
                    f"Multiple units match '{identifier}' "
                    "in your visible inventory. "
                    "Please provide the full unit name "
                    "or floor to identify the correct unit."
                )
                return result

            if match_status == "not_found":
                result.messages.append(
                    f"Could not identify unit '{identifier}' "
                    "in your visible inventory. "
                    "Please check the project and unit number."
                )
                return result

            key = (
                norm(unit.project_name),
                norm(unit.unit_id or unit.unit_name),
            )

            if key in selected_keys:
                result.messages.append(
                    "Looks like you've selected the same unit twice. "
                    "Please choose two different units to compare."
                )
                return result

            selected_keys.add(key)
            selected.append(unit)

        if not self.payment_token or not self.user_id:
            result.messages.append(
                "Please sign in to compare units."
            )
            return result

        if not all(
            unit.unit_id and unit.project_id
            for unit in selected
        ):
            result.messages.append(
                "Unable to identify the selected units."
            )
            return result

        try:
            api_data = await self.unit_comparison_client.compare_units(
                token=self.payment_token,
                user_id=self.user_id,
                project_ids=[
                    unit.project_id for unit in selected
                ],
                unit_ids=[
                    unit.unit_id for unit in selected
                ],
            )

        except Exception:
            logger.exception("UNIT_COMPARISON_API_ERROR")
            result.messages.append(
                "Sorry, I'm unable to compare these units right now. "
                "Please try again in a few moments."
            )
            return result

        # Map each returned unit to its parent project.
        api_units = {}

        for project in api_data:
            if not isinstance(project, dict):
                continue

            project_id = project.get("Id")

            records = (
                (project.get("UnitsProject__r") or {})
                .get("records") or []
            )

            for record in records:
                if not isinstance(record, dict):
                    continue

                unit_id = record.get("Id")

                if not unit_id:
                    continue

                # Ensure each returned unit belongs to its
                # declared project.
                if record.get("Project__c") != project_id:
                    continue

                api_units[unit_id] = {
                    "project": project,
                    "unit": record,
                }

        comparisons = []

        for selected_unit in selected:

            matched = api_units.get(selected_unit.unit_id)

            if not matched:
                result.messages.append(
                    "Sorry, comparison details aren't available for one "
                    "or both of the selected units."
                    "Please try different units or check back later."
                )
                return result

            if (
                matched["project"].get("Id")
                != selected_unit.project_id
            ):
                result.messages.append(
                    "Sorry, the project details don't match the selected unit "
                    "Please double-check the unit and project and try again."
                )
                return result

            comparisons.append(
                map_comparison(
                    matched["project"],
                    matched["unit"],
                )
            )

            if self.payment_client and self.payment_token and self.user_id:

                async def fetch_payment_schedules(unit):
                    try:
                        return await self.payment_client.get_payment_plans(
                            token=self.payment_token,
                            user_id=self.user_id,
                            unit_id=unit.unit_id,
                        )
                    except Exception:
                        logger.exception(
                            "COMPARISON_PAYMENT_SCHEDULE_FETCH_FAILED"
                        )
                        return None

                payment_results = await asyncio.gather(
                    *(
                        fetch_payment_schedules(unit)
                        for unit in selected
                    )
                )

                for index, payment_result in enumerate(payment_results):

                    if index >= len(comparisons):
                        logger.warning(
                            "PAYMENT_RESULT_SKIPPED | index=%s | comparisons=%s",
                            index,
                            len(comparisons),
                        )
                        continue

                    comparison = comparisons[index]
                    selected_unit = selected[index]

                    for plan in comparison["payment_plans"]:

                        plan["schedule"] = None

                        matched_plan = next(
                            (
                                item
                                for item in payment_result
                                if isinstance(item, dict)
                                and str(item.get("Name", "")).strip().casefold()
                                == str(plan["name"]).strip().casefold()
                            ),
                            None,
                        )

                        if not matched_plan:
                            continue

                        try:
                            plan["schedule"] = (
                                PaymentPlanHandler._normalize_installments(
                                    matched_plan,
                                    selected_unit,
                                )
                            )

                        except ValueError:
                            logger.warning(
                                "COMPARISON_INSTALLMENT_NORMALIZATION_FAILED"
                            )


        # -----------------------------------------
        # Additional unit comparison dynamic data
        # View, Floor and Layout Plan images
        # -----------------------------------------

        async def fetch_comparison_extras(unit):

            async def fetch_unit_details():
                try:
                    return await self.unit_details_connector.get_unit_areas(
                        unit_id=str(unit.unit_id)
                    )
                except Exception:
                    logger.exception(
                        "COMPARISON_UNIT_DETAILS_FETCH_FAILED"
                    )
                    return {}

            async def fetch_layout_plans():
                if not self.payment_token or not self.user_id:
                    return []

                try:
                    return await self.unit_layout_connector.get_layout_plans(
                        unit_id=str(unit.unit_id),
                        access_token=self.payment_token,
                        user_id=self.user_id,
                    )
                except Exception:
                    logger.exception(
                        "COMPARISON_LAYOUT_PLAN_FETCH_FAILED"
                    )
                    return []

            details, layout_plans = await asyncio.gather(
                fetch_unit_details(),
                fetch_layout_plans(),
            )

            return {
                "details": details,
                "layout_plans": layout_plans,
            }

        extra_results = await asyncio.gather(
            *(
                fetch_comparison_extras(unit)
                for unit in selected
            )
        )

        for comparison, extra in zip(
            comparisons,
            extra_results,
        ):
            details = extra["details"]

            view = details.get("view")
            floor = details.get("floor")

            comparison["unit"]["view"] = (
                view if view is not None and str(view).strip()
                else "--"
            )

            comparison["unit"]["floor"] = (
                floor if floor is not None and str(floor).strip()
                else "--"
            )

            comparison["layout_plans"] = extra["layout_plans"]


        result.generation_context = {
            "service": "inventory",
            "operation": "unit_comparison",
            "comparisons": [
                {
                    "unit": item["unit"],
                    "payment_plan_count": len(
                        item["payment_plans"]
                    ),
                }
                for item in comparisons
            ],
        }

        result.html_blocks.append({
            "card_type": "inventory_comparison",
            "html": self.template_service.render(
                "compare 2.html.j2",
                comparisons=comparisons,
                comparison_mode="units",
            ),
        })

        result.has_data = True
        return result

    @staticmethod
    def _map_project_comparison_details(data: dict) -> dict:
        """
        Map Project Details API fields to the existing
        project comparison HTML and generation context.

        Preserve null and zero values from the API.
        """

        return {
            "project_image": clean_project_image_url(
                data.get("Project_Image__c")
            ),

            "project_name": data.get(
                "Name"
            ),

            "location": data.get(
                "Location_Name_Mob__c"
            ),

            "starting_price": data.get(
                "Starting_Price_mob__c"
            ),

            "completion_date": data.get(
                "Completion_Date_Mob__c"
            ),

            "bedrooms_categories": data.get(
                "Bedrooms_Mob__c"
            ),

            "project_number": data.get(
                "Project_Number__c"
            ),

            "project_configuration": data.get(
                "Project_Configuration__c"
            ),

            "total_units": data.get(
                "Total_Units__c"
            ),

            "total_available_units": data.get(
                "Total_Available_Unit__c"
            ),

            "construction_status": data.get(
                "Construction_Status__c"
            ),

            "construction_completion_percentage": data.get(
                "latest_project_construction_percentage__c"
            ),

            "handover_date": data.get(
                "Anticipated_Handover_Date__c"
            ),

            "payment_plan": data.get(
                "Payment_Plan_Mob__c"
            ),
        }


    async def _handle_project_comparison(
        self,
        intent,
        result,
    ):
        """
        Compare exactly two projects.

        Active Projects API:
            Project identification and Salesforce IDs.

        Project Details API:
            Latest project comparison UI fields.

        Visible Units API:
            Existing user-specific inventory context.
        """

        requested_names = intent.compare_project_names or []

        if len(requested_names) != 2:
            result.messages.append(
                "To compare projects, please share exactly two project names, for example Project A and Project B. "
            )
            return result

        selected_projects = []
        selected_keys = set()

        for name in requested_names:

            normalized_name = normalize_project_name(name)

            matches = [
                project
                for project in self.snapshot.projects
                if normalize_project_name(
                    project.project_name or ""
                ) == normalized_name
            ]

            if len(matches) != 1:
                result.messages.append(
                    f"I found more than one project matching '{name}'. "
                    "Could you share the exact project name?"
                )
                return result

            if normalized_name in selected_keys:
                result.messages.append(
                    "Please select two different projects to compare."
                )
                return result

            selected_projects.append(matches[0])
            selected_keys.add(normalized_name)

        project_ids = []

        for project in selected_projects:

            if (
                not project.project_id
                or not str(project.project_id).strip()
            ):
                logger.warning(
                    "PROJECT_COMPARISON_ID_MISSING | project=%s",
                    project.project_name,
                )

                result.messages.append(
                    f"Project details are currently unavailable "
                    f"for {project.project_name}."
                )

                return result

            project_ids.append(
                str(project.project_id).strip()
            )

        if len(set(project_ids)) != 2:
            result.messages.append(
                "Please select two different projects to compare."
            )
            return result

        logger.info(
            "PROJECT_COMPARISON_SELECTED_PROJECTS | "
            "projects=%s | project_ids=%s",
            [
                project.project_name
                for project in selected_projects
            ],
            project_ids,
        )

        project_details = await asyncio.gather(
            *[
                self.project_details_connector.fetch_project_details(
                    project_id=project_id,
                )
                for project_id in project_ids
            ],
            return_exceptions=True,
        )

        # Validate both responses before comparison.

        for index, details in enumerate(project_details):

            if isinstance(details, asyncio.CancelledError):
                raise details

            if isinstance(details, BaseException):

                if not isinstance(details, Exception):
                    raise details

                logger.warning(
                    "PROJECT_COMPARISON_DETAILS_FAILED | "
                    "project=%s | error_type=%s",
                    selected_projects[index].project_name,
                    type(details).__name__,
                )

                result.messages.append(
                    "Unable to retrieve the latest project details "
                    f"for {selected_projects[index].project_name}. "
                    "Please try again."
                )

                return result

        comparisons = []

        for project, details in zip(
            selected_projects,
            project_details,
        ):

            project_data = self._project_data(project)

            project_data.update(
                self._map_project_comparison_details(
                    details
                )
            )

            # Existing user-specific visible inventory.

            visible_units = [
                unit
                for unit in self.snapshot.units
                if (
                    unit.project_id
                    and project.project_id
                    and str(unit.project_id)
                        == str(project.project_id)
                )
                or (
                    normalize_project_name(
                        unit.project_name or ""
                    ) == normalize_project_name(
                        project.project_name or ""
                    )
                )
            ]

            unit_types = sorted({
                str(unit.unit_type)
                for unit in visible_units
                if unit.unit_type is not None
                and str(unit.unit_type).strip()
            })

            bedroom_types = sorted({
                str(unit.bedrooms)
                for unit in visible_units
                if unit.bedrooms is not None
            })

            raw_amenities = project.amenities

            if isinstance(raw_amenities, list):
                amenities = [
                    value.strip()
                    for value in raw_amenities
                    if isinstance(value, str)
                    and value.strip()
                ]

            elif isinstance(raw_amenities, str):
                amenities = (
                    [raw_amenities.strip()]
                    if raw_amenities.strip()
                    else []
                )

            else:
                amenities = []

            comparisons.append({
                "project": project_data,

                "inventory": {
                    "visible_unit_count": len(visible_units),
                    "unit_types": unit_types,
                    "bedroom_types": bedroom_types,
                },

                "amenities": amenities,
            })

            logger.info(
                "PROJECT_COMPARISON_DATA_READY | "
                "project=%s | project_id=%s | "
                "construction_completion_percentage=%s",
                project_data.get("project_name"),
                project.project_id,
                project_data.get(
                    "construction_completion_percentage"
                ),
            )

        result.generation_context = {
            "service": "inventory",
            "operation": "project_comparison",
            "comparisons": comparisons,
        }

        result.html_blocks.append({
            "card_type": "inventory_comparison",

            "html": self.template_service.render(
                "compare-projects.html.j2",
                comparisons=comparisons,
                comparison_mode="projects",
            ),
        })

        result.has_data = True

        logger.info(
            "PROJECT_COMPARISON_COMPLETED | projects=%s",
            [
                item["project"].get("project_name")
                for item in comparisons
            ],
        )

        return result

    @staticmethod
    def _unit_data(unit):
        return {
            "project_name": unit.project_name,
            "project_code": unit.project_code,
            "project_location": unit.project_location,
            "unit_name": unit.unit_name,
            "unit_code": unit.unit_code,

            "building_name": unit.building_name,
            "building_code": unit.building_code,
            "floor_number": unit.floor_number,
            "floor_code": unit.floor_code,

            "category": unit.category,
            "typology": unit.typology,
            "unit_type": unit.unit_type,

            "bedrooms": unit.bedrooms,
            "bathrooms": unit.bathrooms,
            "parking_spaces": unit.parking_spaces,
            "internal_saleable_area": unit.internal_saleable_area,
            "area_sqft": unit.area_sqft,
            "balcony_area_sqm": unit.balcony_area_sqm,
            "plot_area": unit.plot_area,
            "view": unit.view,

            "price": unit.price,
            "currency": unit.currency,
            "status": unit.status,
            "handover_status": unit.handover_status,
            "construction_status": unit.construction_status,
            "is_show_villa": unit.is_show_villa,
        }

    @staticmethod
    def _project_data(project):
        """Verified business-facing fields from the Active Projects API.

        Preserve null, zero and false as supplied. Do not expose internal
        Salesforce IDs, feature flags, or potentially authenticated file URLs
        directly to the generation model.
        """
        return {
            "project_name": project.project_name,
            "project_number": project.project_number,
            "project_configuration": project.project_configuration,
            "project_web_id": project.project_web_id,
            "project_sequence": project.project_sequence,
            "location": project.location,
            "construction_status": project.construction_status,
            "handover_date": project.handover_date,
            "completion_date": project.completion_date,
            "service_charge": project.service_charge,
            "payment_plan": project.payment_plan,
            "starting_price": project.starting_price,
            "bedrooms_categories": project.bedrooms_categories,
            "apartments": project.apartments,
            "project_image": project.project_image,
            "unit_of_measurement": project.unit_of_measurement,
            "total_units": project.total_units,
            "total_sold_units": project.total_sold_units,
            "total_selling_price": project.total_selling_price,
            "total_saleable_area": project.total_saleable_area,
            "total_residential_units": project.total_residential_units,
            "total_other_units": project.total_other_units,
            "total_new_units": project.total_new_units,
            "total_floors": project.total_floors,
            "total_commercial_units": project.total_commercial_units,
            "total_buildings": project.total_buildings,
            "total_booked_units": project.total_booked_units,
            "total_bua_sqft": project.total_bua_sqft,
            "total_available_units": project.total_available_units,
            "total_available_residential_units": (
                project.total_available_residential_units
            ),
            "total_available_commercial_units": (
                project.total_available_commercial_units
            ),
            "plot_size_sqft": project.plot_size_sqft,
            "places_nearby": project.places_nearby,
            "building_type": project.building_type,
            "amenities": project.amenities,
            "eoi_active": project.eoi_active,
        }
