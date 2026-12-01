import time
import asyncio
import logging
import uuid
import json
import re
import os

from sqlalchemy.ext.asyncio import async_sessionmaker
from types import SimpleNamespace


from app.services.project_name_service import normalize_project_name
from app.core.config import get_settings
from app.core.clients import ServiceClients
from app.schemas.chat import (
    ChatResponse,
    BankAccountSelection,
)
from app.schemas.streaming import HTMLBlockEvent
from app.schemas.errors import ErrorResponse, ErrorDetail
from app.services.router_service import RouterService
from app.services.session_service import SessionService
from app.services.generation_service import GenerationService, build_marketing_generation_context
from app.utils.sse import format_sse
from app.services.project_catalog_service import ProjectCatalogService
from app.handlers.dispatcher import IntentDispatcher
from app.persistence.redis_store import RedisCacheKeys
from app.retrieval.salesforce_client import SalesforceClient
from app.retrieval.inventory_connector import InventoryConnector
from app.services.inventory_catalog_service import (
    InventoryCatalogService,
    InventoryCatalogs,
)
from app.schemas.retrieval import InventorySnapshot
from app.services.routing_catalog_cache_service import (
    RoutingCatalogCacheService,
)
from app.services.inventory_token_provider import get_inventory_token_service
from app.retrieval.project_name import resolve_project_name
from app.services.inventory_conversation_service import *
from app.core.keyvault import load_application_secrets
from app.services.sales_offer_state import SalesOfferState
from app.services.unit_comparison_state import UnitComparisonState
from app.services.unit_comparison_resolver import (
    extract_explicit_unit_references,
)
from app.services.walkthrough_access_service import WalkthroughEngine
from app.services.download_availability_state import DownloadAvailabilityState
from app.services.download_availability_access_service import DownloadAvailabilityAccessService
from app.observability.logger import audit_event, log_context
from app.services.payment_plan_selection_service import (
    interpret_payment_selection,
    PaymentSelectionDecision,
)

from app.utils.bank_debug import bank_debug
from app.schemas.routing import RoutingIntent, RoutingResult
from app.schemas.handler_result import HandlerResult
from app.handlers.payment_plan_handler import PaymentPlanHandler
from app.handlers.walkthrough_handler import WALKTHROUGH_FALLBACK
from app.services.router_service import RouterService
from app.services.inventory_extraction_service import InventoryExtractionService
from app.services.project_extraction_service import ProjectExtractionService
from app.services.project_resolution_service import ProjectResolution
from app.services.project_resolution_service import (
    resolve_project,
    match_project_reference,
    match_project_in_message,
    resolve_comparison_project,
    parse_comparison_references,
    format_project_comparison_clarification,
)
from app.services.project_codes import (
    build_project_code_map,
    codes_in_project_reference,
)
from app.services.project_context_service import (
    resolve_session_project,
    same_project,
    format_ambiguous_project_clarification,
)
from app.services.payment_plan_context_service import (
    load_pending_payment_selection,
    match_selected_plan,
    clear_pending_payment_selection,
    normalize_plan_name,
)
from app.services.availability_resolver import (
    resolve_availability_project,
    AvailabilityResolutionError,
)
from app.services.marketing_resolution import (
    resolve_marketing_query,
    extract_marketing_parts,
    resolve_marketing_project,
)
from app.services.marketing_llm_fallback import (
    resolve_marketing_with_llm,
)
from app.services.sales_offer_followup import (
    resolve_sales_offer_selection,
    extract_ordinal,
)

from app.services.sales_offer_resolver import (
    SalesOfferResolutionError,
    extract_explicit_sales_offer_unit_reference,
)

from app.services.project_name_service import (
    normalize_sales_offer_project,
)

from app.services.sales_offer_project_resolver import (
    resolve_sales_offer_project,
)

from app.services.bank_details_service import BankDetailsService
from app.services.template_service import TemplateService
from app.utils.currency_normalizer import (
    resolve_currency,
    extract_currency_and_format,
)
from app.core.middleware_headers import (
    set_middleware_context,
    reset_middleware_context,
)
from app.services.project_selection_service import *
from app.services.project_selection_state import (
    ProjectSelectionState,
)
from app.services.unit_selection_state import UnitSelectionState
from app.services.shared_unit_resolver import *

from app.services.inventory_sort_service import (
    detect_price_sort,
    is_sort_only_followup,
)


logger = logging.getLogger(__name__)
settings = get_settings()
real_llm_streaming = False
streamed_answer = ""

def is_general_inventory_unit_search(
    intent: RoutingIntent,
) -> bool:
    """
    Identify inventory unit searches that do not require project-name resolution.

    The Router LLM determines whether a project reference exists. Do not infer project names from inventory attributes when no project reference was detected.

    Preserve explicit project references, contextual follow-ups and identifier-based requests.
    """

    return (
        intent.intent == "inventory"
        and intent.inventory_operation == "unit_search"
        and intent.inventory_scope in (None, "units")
        and intent.project_reference_source == "none"
        and not any((
            intent.project_name,
            intent.project_family,
            intent.explicit_project_reference,
            intent.project_id,
            intent.project_number,
            intent.unit_id,
            intent.unit_name,
            intent.unit_number,
        ))
    )

def is_contextual_inventory_unit_search(
    intent: RoutingIntent,
) -> bool:
    """
    Identify inventory searches that inherit a project
    from the existing conversation.
    """

    return (
        intent.intent == "inventory"
        and intent.inventory_operation == "unit_search"
        and intent.inventory_scope in (None, "units")
        and intent.project_reference_source == "context"
        and not intent.explicit_project_reference
    )


def is_real_streaming_enabled() -> bool:
    return (
        os.getenv(
            "ENABLE_REAL_LLM_STREAMING", "false"
        ).strip().lower() == "true"
    )

GREETING_RESPONSE = """Hi, I can help you with:

- Marketing material for any project.
- Guidance on finding features in the App and how to use videos.
- Finding relevant inventory for your customers.
- Project information, including 3D links, bank details, map locations, FAQs, project details, and construction updates.
- Unit details, including layout plans and payment plans.
- Comparing units and projects.
- Downloading unit availability for a project and sales offers for a unit."""


GENERAL_CONVERSATION_RESPONSES = {
    "greeting": GREETING_RESPONSE,

    "thanks": (
        "You're very welcome! If there's anything else I can help you with, just let me know."
    ),

    "goodbye": (
        "Goodbye, and thanks for chatting! Come back any time you need project details, "
        "unit information or marketing materials."
    ),

    "acknowledgement": (
        "Got it! What would you like to do next?"
    ),

    "about_assistant": GREETING_RESPONSE.replace(
        "Hi, I can help you with:",
        "I'm the Danube One assistant, an automated assistant. "
        "I can help you with:",
        1,
    ),
}




async def persist_completed_chat(
    clients,
    session_id,
    user_id,
    user_message,
    assistant_message,
    intents,
    latency_ms,
    response_payload: dict | None = None,
    project_context_update: dict | None = None,
):

    save_started = time.perf_counter()

    audit_event(
        "POSTGRES_CHAT_SAVE_STARTED",
        status="started",
        session_id=str(session_id),
        intents=intents,
    )

    try:
        session_factory = async_sessionmaker(
            bind=clients.postgres,
            expire_on_commit=False,
            autoflush=False,
        )

        async with session_factory() as db:

            service = SessionService(db)

            saved_records = (
                await service.save_completed_exchange(
                    session_id=session_id,
                    user_id=user_id,
                    user_message=user_message,
                    assistant_message=assistant_message,
                    intents=intents,
                    latency_ms=latency_ms,
                    response_payload=response_payload,
                    project_context_update=project_context_update,
                )
            )

        audit_event(
            "POSTGRES_CHAT_SAVE_SUCCESS",
            status="success",
            session_id=str(session_id),
            latency_ms=round(
                (time.perf_counter() - save_started) * 1000,
                2,
            ),
        )

        return saved_records

    except Exception as exc:

        audit_event(
            "POSTGRES_CHAT_SAVE_FAILED",
            level="ERROR",
            status="failed",
            session_id=str(session_id),
            error_type=type(exc).__name__,
            latency_ms=round(
                (time.perf_counter() - save_started) * 1000,
                2,
            ),
        )

        raise

async def load_chat_history(
    clients,
    session_id,
    user_id,
    limit=10,
):
    """
    Retrieve recent conversation messages
    from PostgreSQL.
    """

    session_factory = async_sessionmaker(
        bind=clients.postgres,
        expire_on_commit=False,
        autoflush=False,
    )

    async with session_factory() as db:

        service = SessionService(db)

        history = await service.get_recent_context(
            session_id=session_id,
            user_id=user_id,
            message_limit=limit,
        )

        return history

async def load_session_project_context(
    clients,
    session_id,
    user_id,
) -> dict:

    session_factory = async_sessionmaker(
        bind=clients.postgres,
        expire_on_commit=False,
        autoflush=False,
    )

    async with session_factory() as db:

        service = SessionService(db)

        return await service.get_project_context(
            session_id=session_id,
            user_id=user_id,
        )

async def load_previous_inventory_context(
    clients,
    session_id,
    user_id,
):
    session_factory = async_sessionmaker(
        bind=clients.postgres,
        expire_on_commit=False,
        autoflush=False,
    )

    async with session_factory() as db:
        service = SessionService(db)

        return await service.get_latest_inventory_context(
            session_id=session_id,
            user_id=user_id,
        )


async def emit_global_project_reply(
    *, clients, session_id, user_id, correlation_id,
    message, reply, started_at, intent_name="project_selection",
):
    """Use the same persisted SSE contract as the regular chat."""

    response = ChatResponse(
        response=reply,
        session_id=session_id,
        correlation_id=correlation_id,
        followups=[],
        data={
            "files": [],
            "classification": {
                "intents": [{"intent": intent_name}],
                "requires_clarification": True,
            },
        },
    )

    # Stream response before PostgreSQL persistence.
    yield format_sse("token", {"text": reply})

    await persist_completed_chat(
        clients=clients,
        session_id=session_id,
        user_id=user_id,
        user_message=message,
        assistant_message=reply,
        intents=[intent_name],
        latency_ms=int(
            (time.perf_counter() - started_at) * 1000
        ),
        response_payload={
            "version": 1,
            "html_blocks": [],
            "files": [],
            "followups": [],
            "inventory_context": None,
        },
    )

    yield format_sse("followups", {"chips": []})
    yield format_sse("final", response.model_dump(mode="json"))
    yield format_sse("done", {"status": "completed"})


async def _stream_chat_response_impl(
    message: str,
    session_id: uuid.UUID,
    correlation_id: str,
    user_id: str,
    role: str,
    source: str,
    employee_type: str,
    clients: ServiceClients,
    access_token: str,
    walkthrough_engine: WalkthroughEngine,
    key_features: str,
    selected_payment_plan_names: list[str] | None = None,
    selected_payment_plan: str | None = None,
    action: BankAccountSelection | None = None,
):

    started_at = time.perf_counter()

    status = "failed"

    logger.info(
        "Chat stream started | correlation_id=%s | session_id=%s",
        correlation_id,
        session_id,
    )

    try:
        # 1. SESSION EVENT

        yield format_sse(
            "session",
            {
                "session_id": str(session_id),
                "correlation_id": correlation_id,
            },
        )

        # 2. CLASSIFY USER QUERY

        settings = get_settings()

        router_service = RouterService(
            client=clients.foundry_openai,
            model=settings.foundry_openai_model,
        )

        history = await load_chat_history(
            clients=clients,
            session_id=session_id,
            user_id=user_id,
            limit=10,
        )

        sales_offer_state = SalesOfferState(
            clients.redis
        )

        pending_so = await sales_offer_state.load(
            user_id=user_id,
            session_id=str(session_id),
        )

        logger.info(
            "SALES_OFFER_PENDING_CONTEXT | "
            "session_id=%s | stage=%s | unit=%s",
            session_id,
            (
                pending_so.get("stage")
                if pending_so else None
            ),
            (
                pending_so.get("unit_name")
                if pending_so else None
            ),
        )

        session_project_context = (
            await load_session_project_context(
                clients=clients,
                session_id=session_id,
                user_id=user_id,
            )
        )

        active_project_name = (
            session_project_context
            .get("active_project", {})
            .get("name")
            if isinstance(
                session_project_context.get("active_project"),
                dict,
            )
            else None
        )

        # GLOBAL PROJECT FOLLOW-UP: runs before payment, availability or
        # sales-offer follow-up interpreters. All saved routes are user/session scoped.
        project_selection_state = ProjectSelectionState(clients.redis)
        pending_project_choice = await project_selection_state.load(
            user_id=user_id, session_id=str(session_id),
        )
        project_choice = None
        project_choice_projects = ()
        project_choice_original_message = None
        project_queue_active = False
        project_queue_position = 0
        project_queue_projects = ()

        # UI callbacks (selected_payment_plan) also need to know that a
        # sequential Both request is in progress, even though they bypass
        # normal free-text reply interpretation.
        if pending_project_choice and pending_project_choice.get("phase") == "multi_queue":
            project_queue_active = True
            project_queue_position = pending_project_choice.get("queue_position", 0)
            project_queue_projects = tuple(pending_project_choice["selected_projects"])

        if (
            pending_project_choice
            and action is None
            and selected_payment_plan_names is None
            and selected_payment_plan is None
        ):
            phase = pending_project_choice.get("phase", "choose_project")
            if phase == "multi_queue":
                project_queue_active = True
                project_queue_position = pending_project_choice.get("queue_position", 0)
                project_queue_projects = tuple(pending_project_choice["selected_projects"])
                normalized_next = message.strip().casefold()
                if normalized_next in {"cancel all", "cancel both projects"}:
                    await project_selection_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    await SalesOfferState(clients.redis).clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    await clear_pending_payment_selection(
                        redis_client=clients.redis,
                        user_id=user_id, session_id=str(session_id),
                    )
                    async for event in emit_global_project_reply(
                        clients=clients, session_id=session_id, user_id=user_id,
                        correlation_id=correlation_id, message=message,
                        reply="Cancelled the remaining projects in this request.",
                        started_at=started_at,
                    ):
                        yield event
                    return
                if normalized_next in {"next", "next project", "continue next", "continue with next project"}:
                    has_sales_pending = await SalesOfferState(clients.redis).load(
                        user_id=user_id, session_id=str(session_id),
                    )
                    has_payment_pending = await load_pending_payment_selection(
                        redis_client=clients.redis,
                        user_id=user_id, session_id=str(session_id),
                    )
                    if has_sales_pending or has_payment_pending:
                        async for event in emit_global_project_reply(
                            clients=clients, session_id=session_id, user_id=user_id,
                            correlation_id=correlation_id, message=message,
                            reply="Please finish or cancel the current project's selection before moving to the next project.",
                            started_at=started_at,
                        ):
                            yield event
                        return
                    if project_queue_position + 1 >= len(project_queue_projects):
                        await project_selection_state.clear(
                            user_id=user_id, session_id=str(session_id),
                        )
                        async for event in emit_global_project_reply(
                            clients=clients, session_id=session_id, user_id=user_id,
                            correlation_id=correlation_id, message=message,
                            reply="There are no more projects in this request.",
                            started_at=started_at,
                        ):
                            yield event
                        return
                    project_queue_position += 1
                    project_choice = pending_project_choice
                    project_choice_projects = (project_queue_projects[project_queue_position],)
                    project_choice_original_message = pending_project_choice["original_message"]
                    await project_selection_state.save(
                        user_id=user_id, session_id=str(session_id),
                        original_message=pending_project_choice["original_message"],
                        candidates=pending_project_choice["candidates"],
                        intent_type=pending_project_choice["intent_type"],
                        routing_result=pending_project_choice["routing_result"],
                        intent_index=pending_project_choice["intent_index"],
                        slot=pending_project_choice["slot"],
                        slot_index=pending_project_choice.get("slot_index"),
                        phase="multi_queue",
                        selected_projects=list(project_queue_projects),
                        queue_position=project_queue_position,
                    )
                # Other replies continue the native selection; here 'first'
                # means first unit or plan, not first project.
            elif phase == "availability_parameters":
                if message.strip().casefold() in {
                    "cancel", "stop", "never mind", "nevermind",
                }:
                    await project_selection_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    async for event in emit_global_project_reply(
                        clients=clients, session_id=session_id, user_id=user_id,
                        correlation_id=correlation_id, message=message,
                        reply="Cancelled the project selection.",
                        started_at=started_at,
                    ):
                        yield event
                    return
                selected = tuple(pending_project_choice["selected_projects"])
                detected_currency, detected_format = extract_currency_and_format(message)
                restored = pending_project_choice["routing_result"]
                stored_intent = restored["intents"][pending_project_choice["intent_index"]]
                if detected_currency:
                    stored_intent["currency"] = detected_currency
                if detected_format:
                    stored_intent["file_format"] = detected_format
                if not stored_intent.get("currency") or not stored_intent.get("file_format"):
                    await project_selection_state.save(
                        user_id=user_id, session_id=str(session_id),
                        original_message=pending_project_choice["original_message"],
                        candidates=pending_project_choice["candidates"],
                        intent_type=pending_project_choice["intent_type"],
                        routing_result=restored,
                        intent_index=pending_project_choice["intent_index"],
                        slot=pending_project_choice["slot"],
                        slot_index=pending_project_choice.get("slot_index"),
                        phase="availability_parameters",
                        selected_projects=list(selected),
                    )
                    missing = []
                    if not stored_intent.get("currency"):
                        missing.append("currency (for example AED or USD)")
                    if not stored_intent.get("file_format"):
                        missing.append("file format (PDF or Excel)")
                    reply = "For both projects, please provide " + " and ".join(missing) + "."
                    async for event in emit_global_project_reply(
                        clients=clients, session_id=session_id, user_id=user_id,
                        correlation_id=correlation_id, message=message,
                        reply=reply, started_at=started_at,
                    ):
                        yield event
                    return
                project_choice = pending_project_choice
                project_choice_projects = selected
                project_choice_original_message = pending_project_choice["original_message"]
            else:
                interpretation = interpret_project_selection(
                    message, pending_project_choice["candidates"],
                )
                
                pending_intent = pending_project_choice[
                    "routing_result"
                ]["intents"][
                    pending_project_choice["intent_index"]
                ]

                single_project_only = (
                    pending_intent.get("intent") == "sales_offer"
                    or (
                        pending_intent.get("intent") == "inventory"
                        and pending_intent.get("inventory_operation")
                        == "payment_plan"
                    )
                )

                if (
                    single_project_only
                    and interpretation.status == "selected"
                    and len(interpretation.projects) > 1
                ):
                    reply = project_selection_question(
                        pending_project_choice["candidates"],
                        allow_both=False,
                    )

                    async for event in emit_global_project_reply(
                        clients=clients,
                        session_id=session_id,
                        user_id=user_id,
                        correlation_id=correlation_id,
                        message=message,
                        reply=reply,
                        started_at=started_at,
                    ):
                        yield event

                    return

                if interpretation.status == "cancelled":
                    await project_selection_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    async for event in emit_global_project_reply(
                        clients=clients, session_id=session_id, user_id=user_id,
                        correlation_id=correlation_id, message=message,
                        reply="Cancelled the project selection.",
                        started_at=started_at,
                    ):
                        yield event
                    return
                if interpretation.status == "selected":
                    project_choice = pending_project_choice
                    project_choice_projects = interpretation.projects
                    project_choice_original_message = pending_project_choice["original_message"]
                elif looks_like_project_selection(message):
                    reply = project_selection_question(
                        pending_project_choice["candidates"],
                        allow_both=not single_project_only,
                    )
                    async for event in emit_global_project_reply(
                        clients=clients, session_id=session_id, user_id=user_id,
                        correlation_id=correlation_id, message=message,
                        reply=reply, started_at=started_at,
                    ):
                        yield event
                    return
                else:
                    # A new, non-selection request supersedes the pending choice.
                    await project_selection_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    pending_project_choice = None

        pending_payment_selection = await load_pending_payment_selection(
            redis_client=clients.redis,
            user_id=user_id,
            session_id=str(session_id),
        )

        selected_payment_plan_record = None
        payment_selection_decision = None


        if selected_payment_plan is not None:
            if not pending_payment_selection:
                raise ValueError(
                    "There's no payment plan selection in progress. "
                    "Would you like me to show the payment plans for a unit?"
                )

            matched_plans = [
                plan
                for plan in pending_payment_selection["plans"]
                if normalize_plan_name(plan["name"])
                == normalize_plan_name(selected_payment_plan)
            ]

            if len(matched_plans) == 1:
                selected_payment_plan_record = matched_plans[0]
                payment_selection_decision = PaymentSelectionDecision(
                    status="selected",
                    plan=selected_payment_plan_record,
                )
            else:
                payment_selection_decision = PaymentSelectionDecision(
                    status="clarify",
                    message=(
                        "That payment plan isn't available for this unit. "
                        "Please choose one of the plans shown above."
                    ),
                )

        elif pending_payment_selection and not project_choice:
            payment_selection_decision = (
                await interpret_payment_selection(
                    message=message,
                    plans=pending_payment_selection["plans"],
                    llm_client=clients.foundry_openai,
                    model=settings.foundry_openai_model,
                )
            )

        if payment_selection_decision is not None:
            if payment_selection_decision.status == "selected":
                selected_payment_plan_record = (
                    payment_selection_decision.plan
                )

            logger.info(
                "PAYMENT_PLAN_FOLLOWUP | session_id=%s | "
                "status=%s",
                session_id,
                payment_selection_decision.status,
            )



        # Download Availability pending selection (scoped to authenticated user/session).
        availability_state = DownloadAvailabilityState(clients.redis)

        listing_state_session_id = (
            f"{session_id}:unit-listing"
        )

        latest_listing_availability = await availability_state.load(
            user_id=user_id,
            session_id=listing_state_session_id,
        )

        pending_availability = await availability_state.load(
            user_id=user_id, session_id=str(session_id),
        )

        availability_followup = False
        routing_message = message

        listing_download_requested = (
            message.strip().casefold().rstrip(".")
            == "download availability for listed units"
        )

        if listing_download_requested:

            await availability_state.clear(
                user_id=user_id,
                session_id=str(session_id),
            )

            pending_availability = None

            if latest_listing_availability:

                listing_filters = (
                    latest_listing_availability.get("filters") or {}
                )

                project_names = listing_filters.get(
                    "projectName",
                    [],
                )

                pending_availability = {
                    "intent": "download_availability",
                    "project_id": None,
                    "project_name": (
                        project_names[0]
                        if len(project_names) == 1
                        else None
                    ),
                    "currency": None,
                    "file_format": None,
                    "listing_availability_filters": listing_filters,
                    "listing_unsupported_filters": (
                        latest_listing_availability.get(
                            "unsupported_filters",
                            [],
                        )
                    ),
                }

                await availability_state.save(
                    user_id=user_id,
                    session_id=str(session_id),
                    state=pending_availability,
                )

        if pending_availability:
            normalized_reply = message.strip().lower().lstrip(".")

            if normalized_reply in {
                "cancel",
                "never mind",
                "nevermind",
                "stop",
            }:
                await availability_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )
                pending_availability = None

            else:
                detected_currency, detected_format = (
                    extract_currency_and_format(message)
                )

                is_parameter_reply = (
                    bool(detected_currency or detected_format)
                    and len(message.split()) <= 10
                    and not re.search(
                        r"\b(?:download|generate|create|get|show)\s+"
                        r"(?:availability|sales\s+offer|brochure|"
                        r"payment\s+plan)\b",
                        message,
                        flags=re.IGNORECASE,
                    )
                )

                # After a "no report" result the request is kept only so a
                # very short reply ("Excel", "in USD") can retry it; longer
                # messages go through normal routing.
                if (
                    is_parameter_reply
                    and pending_availability.get("after_no_report")
                    and (
                        len(message.split()) > 3
                        or re.search(r"\d", message)
                    )
                ):
                    is_parameter_reply = False

                if is_parameter_reply:
                    availability_followup = True

                    project_reference = (
                        pending_availability.get("project_name")
                        or pending_availability.get("project_id")
                        or "the project"
                    )

                    routing_message = (
                        "Continue my pending "
                        "download_availability request "
                        f"for {project_reference}. "
                        "My answer to the pending "
                        f"clarification is: {message}. "
                    )

                    if detected_currency:
                        routing_message += (
                            "Selected currency code: "
                            f"{detected_currency}. "
                        )

                    if detected_format:
                        routing_message += (
                            "Selected file format: "
                            f"{detected_format}. "
                        )

        # Load official project names from Redis
        project_catalog_service = ProjectCatalogService(
            redis_client=clients.redis,
        )

        # secrets = await load_application_secrets()

        # inventory_client = SalesforceClient(
        #     secrets=secrets
        # )
        # inventory_connector = InventoryConnector(
        #     salesforce_client=inventory_client
        # )

        # inventory_token_service = get_inventory_token_service(secrets=secrets)

        # inventory_token = await inventory_token_service.get_token()

        # inventory_snapshot = (
        #     await inventory_connector.fetch_inventory(
        #         token=inventory_token,
        #         user_id=user_id,
        #     )
        # )

        routing_catalog_cache = (
            RoutingCatalogCacheService(
                clients.redis
            )
        )

        inventory_snapshot = InventorySnapshot()
        inventory_client = None
        inventory_token = None
        inventory_loaded = False

        async def ensure_inventory_loaded():
            nonlocal inventory_snapshot
            nonlocal inventory_client
            nonlocal inventory_token
            nonlocal inventory_loaded

            if inventory_loaded:
                return inventory_snapshot

            fetch_started = time.perf_counter()

            feature_fields = {
                "inventory_client_id",
                "inventory_client_secret",
            }

            if settings.environment == "local":
                feature_fields.add(
                    "inventory_test_cookie"
                )

            secrets = await load_application_secrets(
                feature_fields=feature_fields
            )

            inventory_client = SalesforceClient(
                secrets=secrets
            )

            inventory_connector = InventoryConnector(
                salesforce_client=inventory_client
            )

            inventory_token_service = (
                get_inventory_token_service(
                    secrets=secrets
                )
            )

            inventory_token = (
                await inventory_token_service.get_token()
            )

            snapshot = (
                await inventory_connector.fetch_inventory(
                    token=inventory_token,
                    user_id=user_id,
                )
            )

            # Assign only after a successful fetch.
            inventory_snapshot = snapshot
            inventory_loaded = True

            logger.info(
                "INVENTORY_LOADED_ON_DEMAND | "
                "latency_ms=%.2f",
                (
                    time.perf_counter() - fetch_started
                ) * 1000,
            )

            return inventory_snapshot

        # -----------------------------------------
        # INVENTORY ROUTING CATALOG FROM REDIS
        # -----------------------------------------

        routing_catalog = (
            await routing_catalog_cache.get(
                user_id=user_id,
                role=role,
                employee_type=employee_type,
                access_token=access_token,
            )
        )

        if routing_catalog is None:

            # First request, cache expiry, or cache failure.
            # Build catalog from authorized live inventory.
            await ensure_inventory_loaded()

            routing_catalog = (
                await routing_catalog_cache.save(
                    user_id=user_id,
                    role=role,
                    employee_type=employee_type,
                    access_token=access_token,
                    snapshot=inventory_snapshot,
                )
            )

        inventory_catalogs = InventoryCatalogs(
            active_projects=(
                routing_catalog["active_projects"]
            ),
            unit_projects=(
                routing_catalog["unit_projects"]
            ),
        )

        active_project_names = (
            routing_catalog["active_project_names"]
        )

        # Restore original tuple-based project-code map.
        project_codes = {
            code: tuple(names)
            for code, names in (
                routing_catalog["project_codes"].items()
            )
        }

        logger.info(
            "ROUTING_CATALOG_READY | "
            "active=%s | unit_projects=%s | "
            "live_inventory_loaded=%s",
            len(inventory_catalogs.active_projects),
            len(inventory_catalogs.unit_projects),
            inventory_loaded,
        )





        shared_unit_state = UnitSelectionState(
            clients.redis
        )

        pending_unit_choice = (
            await shared_unit_state.load(
                user_id=user_id,
                session_id=str(session_id),
            )
        )

        shared_unit_resumption = None

        if (
            pending_unit_choice
            and action is None
            and selected_payment_plan is None
            and selected_payment_plan_names is None
        ):
            normalized_reply = message.strip().casefold()

            if normalized_reply in {
                "cancel",
                "cancel selection",
                "stop",
                "never mind",
                "nevermind",
            }:
                await shared_unit_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )

                async for event in emit_global_project_reply(
                    clients=clients,
                    session_id=session_id,
                    user_id=user_id,
                    correlation_id=correlation_id,
                    message=message,
                    reply="Unit selection cancelled.",
                    started_at=started_at,
                    intent_name="unit_selection",
                ):
                    yield event

                return

            if normalized_reply not in {
                "cancel",
                "cancel selection",
                "stop",
                "never mind",
                "nevermind",
            }:
                await ensure_inventory_loaded()

            allowed_ids = set(
                pending_unit_choice.get(
                    "candidate_ids", []
                )
            )

            candidates = [
                unit
                for unit in inventory_snapshot.units
                if unit.unit_id
                and str(unit.unit_id) in allowed_ids
            ]

            # Revalidate every candidate against
            # the current authenticated inventory.
            if len({
                str(unit.unit_id)
                for unit in candidates
            }) != len(allowed_ids):

                await shared_unit_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )

                async for event in emit_global_project_reply(
                    clients=clients,
                    session_id=session_id,
                    user_id=user_id,
                    correlation_id=correlation_id,
                    message=message,
                    reply=(
                        "The available units have changed. "
                        "Please start the request again."
                    ),
                    started_at=started_at,
                    intent_name="unit_selection",
                ):
                    yield event

                return

            selection = select_candidate(
                message,
                candidates,
            )

            if selection.status == "matched":
                selected_unit = selection.units[0]

                shared_unit_resumption = (
                    RoutingResult.model_validate(
                        pending_unit_choice["routing_result"]
                    )
                )

                selected_intent = (
                    shared_unit_resumption.intents[
                        pending_unit_choice["intent_index"]
                    ]
                )

                apply_selected_unit(
                    selected_intent,
                    selected_unit,
                    pending_unit_choice.get("slot_index"),
                )

                shared_unit_resumption.requires_clarification = any(
                    item.requires_clarification
                    for item in shared_unit_resumption.intents
                )

                await shared_unit_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )

                logger.info(
                    "SHARED_UNIT_SELECTED | "
                    "unit_id=%s | operation=%s",
                    selected_unit.unit_id,
                    selected_intent.inventory_operation
                    or selected_intent.intent,
                )

            elif selection.status == "ambiguous":

                await shared_unit_state.save(
                    user_id=user_id,
                    session_id=str(session_id),
                    routing_result=(
                        pending_unit_choice["routing_result"]
                    ),
                    intent_index=(
                        pending_unit_choice["intent_index"]
                    ),
                    slot_index=(
                        pending_unit_choice.get("slot_index")
                    ),
                    candidate_ids=[
                        str(unit.unit_id)
                        for unit in selection.units
                    ],
                    reference=(
                        pending_unit_choice.get("reference")
                    ),
                )

                reply = format_unit_choices(
                    selection.units,
                    pending_unit_choice.get("reference"),
                )

                async for event in emit_global_project_reply(
                    clients=clients,
                    session_id=session_id,
                    user_id=user_id,
                    correlation_id=correlation_id,
                    message=message,
                    reply=reply,
                    started_at=started_at,
                    intent_name="unit_selection",
                ):
                    yield event

                return

            elif looks_like_unit_selection(message):

                reply = (
                    "I couldn't identify that selection "
                    "among the available units.\n\n"
                    + format_unit_choices(
                        candidates,
                        pending_unit_choice.get("reference"),
                    )
                )

                async for event in emit_global_project_reply(
                    clients=clients,
                    session_id=session_id,
                    user_id=user_id,
                    correlation_id=correlation_id,
                    message=message,
                    reply=reply,
                    started_at=started_at,
                    intent_name="unit_selection",
                ):
                    yield event

                return

            else:
                # A new unrelated request supersedes
                # the pending selection.
                await shared_unit_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )

        # Short project codes (GRZ, DMZ, ...) from this user's units.

        if (
            action is not None
            and action.type == "bank_account_selection"
        ):
            await ensure_inventory_loaded()

            bank_service = BankDetailsService()


        if (
            action is not None
            and action.type == "bank_account_selection"
        ):
            bank_service = BankDetailsService()

            logger.info(
                "BANK_ACCOUNT_CLICK_RECEIVED | "
                "project_id=%s | account_type=%s | "
                "account_index=%s",
                action.project_id,
                action.account_type,
                action.account_index,
            )

            # 1. Validate project against user's inventory.

            matching_projects = [
                project
                for project in inventory_snapshot.projects
                if (
                    project.project_id is not None
                    and str(project.project_id)
                    == action.project_id
                )
            ]

            selected_account = None
            selected_project = None

            # 2. Fetch and filter bank accounts.

            if len(matching_projects) == 1:

                selected_project = matching_projects[0]

                accounts = await bank_service.get_accounts(
                    project_id=action.project_id,
                    access_token=access_token,
                    user_id=user_id,
                    account_types=[
                        action.account_type.lower()
                    ],
                    account_index=action.account_index,
                )

                # Only accept exactly one matching account.
                if len(accounts) == 1:
                    selected_account = accounts[0]

                else:
                    logger.warning(
                        "BANK_ACCOUNT_CLICK_NO_UNIQUE_MATCH | "
                        "project_id=%s | account_type=%s | "
                        "account_index=%s | matches=%s",
                        action.project_id,
                        action.account_type,
                        action.account_index,
                        len(accounts),
                    )

            else:
                logger.warning(
                    "BANK_ACCOUNT_CLICK_PROJECT_NOT_ACCESSIBLE | "
                    "project_id=%s | matches=%s",
                    action.project_id,
                    len(matching_projects),
                )

            # 3. Render single-account HTML.

            html_blocks = []

            if selected_account is not None:

                project_name = (
                    selected_project.project_name
                    or "the selected project"
                )

                account_data = selected_account.model_dump()

                account_data["projectName"] = project_name

                account_data["displayBankType"] = (
                    bank_service.format_account_type(
                        selected_account.bankType
                    )
                )

                html = TemplateService().render(
                    "bank_details_single.html.j2",
                    project=project_name,
                    account=account_data,
                )

                html_blocks = [
                    HTMLBlockEvent(
                        card_type="bank_details",
                        html=html,
                    ).model_dump(mode="json")
                ]

                response_text = (
                    f"Here are the details for "
                    f"{account_data['displayBankType']} "
                    f"of {project_name}."
                )

                logger.info(
                    "BANK_ACCOUNT_CLICK_SUCCESS | "
                    "project_id=%s | account_type=%s | "
                    "account_index=%s",
                    action.project_id,
                    action.account_type,
                    action.account_index,
                )

            else:

                response_text = (
                    "The selected bank account could not "
                    "be found for this project."
                )

            # 4. Prepare response payload.

            response_payload = {
                "version": 1,
                "html_blocks": html_blocks,
                "files": [],
                "followups": [],
                "inventory_context": None,
            }

            final_response = ChatResponse(
                response=response_text,
                session_id=session_id,
                correlation_id=correlation_id,
                followups=[],
                data={
                    "files": [],
                    "html_blocks": html_blocks,
                    "classification": {
                        "intents": [
                            {
                                "intent": "bank_details"
                            }
                        ],
                    },
                },
            )

            # 5. Save conversation to PostgreSQL.

            latency_ms = int(
                (time.perf_counter() - started_at) * 1000
            )

            # 5.1. Stream response text immediately.
            yield format_sse(
                "token",
                {
                    "text": response_text
                },
            )

            # 6. Stream response using existing SSE format.

            await persist_completed_chat(
                clients=clients,
                session_id=session_id,
                user_id=user_id,
                user_message=message,
                assistant_message=response_text,
                intents=["bank_details"],
                latency_ms=latency_ms,
                response_payload=response_payload,
            )

            for block in html_blocks:

                yield format_sse(
                    "html_block",
                    block,
                )

            yield format_sse(
                "followups",
                {
                    "chips": []
                },
            )

            yield format_sse(
                "final",
                final_response.model_dump(mode="json"),
            )

            yield format_sse(
                "done",
                {
                    "status": "completed"
                },
            )

            # Stop further LLM processing.
            return

        # PAYMENT PLAN FOLLOW-UP: exact selection bypasses LLM routing.
        # Reuse the existing handler, HTML renderer, persistence, and SSE format.
        if selected_payment_plan_record is not None:

            await ensure_inventory_loaded()

            payment_handler = PaymentPlanHandler(
                snapshot=inventory_snapshot,
                salesforce_client=inventory_client,
                token=access_token,
                user_id=user_id,
                redis_client=clients.redis,
                session_id=str(session_id),
            )

            selected_intent = SimpleNamespace(
                unit_number=pending_payment_selection["unit_id"],
                project_name=None,
                project_number=None,
            )
            selection_result = await payment_handler.handle(
                selected_intent,
                selected_plan_id=selected_payment_plan_record["id"],
            )

            selection_html = [
                HTMLBlockEvent(
                    card_type=block["card_type"],
                    html=block["html"],
                ).model_dump(mode="json")
                for block in selection_result.html_blocks
            ]
            selection_succeeded = (
                selection_result.has_data and bool(selection_html)
            )
            selection_text = (
                f"Here is the selected payment plan - "
                f"{selected_payment_plan_record['name']}."
                if selection_succeeded
                else " ".join(selection_result.messages)
                or "The selected payment plan could not be displayed."
            )
            if project_queue_active and selection_succeeded:
                if project_queue_position + 1 < len(project_queue_projects):
                    selection_text += (
                        " Reply 'next' to continue with the next selected project."
                    )
                else:
                    await project_selection_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )

            selection_payload = {
                "version": 1,
                "html_blocks": selection_html,
                "files": selection_result.files,
                "followups": [],
                "inventory_context": None,
            }
            selection_response = ChatResponse(
                response=selection_text,
                session_id=session_id,
                correlation_id=correlation_id,
                followups=[],
                data={
                    "files": selection_result.files,
                    "classification": {
                        "intents": [{
                            "intent": "inventory",
                            "inventory_operation": "payment_plan",
                        }],
                        "payment_plan_followup": True,
                    },
                },
            )
            yield format_sse(
                "token",
                {"text": selection_text},
            )

            # Persist the conversation.
            await persist_completed_chat(
                clients=clients,
                session_id=session_id,
                user_id=user_id,
                user_message=message,
                assistant_message=selection_text,
                intents=["inventory"],
                latency_ms=int(
                    (time.perf_counter() - started_at) * 1000
                ),
                response_payload=selection_payload,
            )

            # Clear pending state only after successful persistence.
            if selection_succeeded:
                await clear_pending_payment_selection(
                    redis_client=clients.redis,
                    user_id=user_id,
                    session_id=str(session_id),
                )



            for block in selection_html:
                yield format_sse("html_block", block)            
            yield format_sse("followups", {"chips": []})
            yield format_sse(
                "final",
                selection_response.model_dump(mode="json"),
            )
            status = "completed"
            yield format_sse("done", {"status": status})
            return

        
        if (
            payment_selection_decision is not None
            and payment_selection_decision.status == "clarify"
        ):
            clarification_text = (
                payment_selection_decision.message
                or "Please select one payment plan."
            )

            clarification_payload = {
                "version": 1,
                "html_blocks": [],
                "files": [],
                "followups": [],
                "inventory_context": None,
            }

            clarification_response = ChatResponse(
                response=clarification_text,
                session_id=session_id,
                correlation_id=correlation_id,
                followups=[],
                data={
                    "files": [],
                    "classification": {
                        "intents": [{
                            "intent": "inventory",
                            "inventory_operation": "payment_plan",
                        }],
                        "payment_plan_followup": True,
                        "requires_clarification": True,
                    },
                },
            )

            yield format_sse(
                "token",
                {"text": clarification_text},
            )

            # Persist clarification before completion.
            await persist_completed_chat(
                clients=clients,
                session_id=session_id,
                user_id=user_id,
                user_message=message,
                assistant_message=clarification_text,
                intents=["inventory"],
                latency_ms=int(
                    (time.perf_counter() - started_at) * 1000
                ),
                response_payload=clarification_payload,
            )


            yield format_sse(
                "followups",
                {"chips": []},
            )
            yield format_sse(
                "final",
                clarification_response.model_dump(mode="json"),
            )
            yield format_sse(
                "done",
                {"status": "completed"},
            )
            return

        if (
            payment_selection_decision is not None
            and payment_selection_decision.status == "new_request"
        ):
            await clear_pending_payment_selection(
                redis_client=clients.redis,
                user_id=user_id,
                session_id=str(session_id),
            )



        previous_inventory_context = await load_previous_inventory_context(
            clients=clients,
            session_id=session_id,
            user_id=user_id,
        )

        if previous_inventory_context:
            await ensure_inventory_loaded()

        # Preserve complete inventory context for backend-only reuse.
        # Never pass this object directly to any LLM.
        previous_inventory_backend_context = (
            previous_inventory_context or {}
        )

        requested_price_sort = detect_price_sort(message)

        sort_only_followup = is_sort_only_followup(message)

        previous_search_intent = (
            previous_inventory_backend_context.get("search_intent")
            if previous_inventory_backend_context.get("operation")
                == "unit_search"
            else None
        )

        reuse_previous_inventory_search = (
            sort_only_followup
            and requested_price_sort is not None
            and isinstance(previous_search_intent, dict)
        )

        previous_authorized_units = resolve_authorized_units(
            previous_inventory_context,
            inventory_snapshot,
        )

        previous_inventory_context = (
            {
                "project_name": previous_inventory_context.get("project_name"),
                "operation": previous_inventory_context.get("operation"),
                "unit_numbers": [
                    unit.unit_name
                    for unit in previous_authorized_units
                    if unit.unit_name
                ],
                "total_matches": len(previous_authorized_units),
            }
            if previous_inventory_context
            else None
        )


        available_projects = (
            await project_catalog_service.get_project_names()
        )

        if not available_projects:
            raise RuntimeError(
                "Project catalog is unavailable or empty"
            )

        active_project_names = active_project_names or []

        walkthrough_features = [
            guide.name
            for guide in walkthrough_engine.guides.values()
        ]
        
        # A choice never goes through the LLM router as a new request.
        # Revalidate names against CURRENT service-specific catalogs.
        confirmed_project_names = {}
        project_choice_is_both = len(project_choice_projects) > 1
        selected_unit_comparison_projects = ()

        if shared_unit_resumption is not None:
            routing_result = shared_unit_resumption

        elif project_choice:
            route_data = project_choice["routing_result"]
            route = RoutingResult.model_validate(route_data)
            old_index = project_choice["intent_index"]
            old_intent = route.intents[old_index]
            service = old_intent.intent
            if service == "marketing":
                authorized_names = available_projects
            elif service == "bank_details":
                authorized_names = inventory_catalogs.active_projects
            else:
                authorized_names = list(dict.fromkeys(
                    inventory_catalogs.active_projects
                    + inventory_catalogs.unit_projects
                ))

            validated = []
            for chosen in project_choice_projects:
                exact = [
                    name for name in authorized_names
                    if str(name).strip().casefold() == str(chosen).strip().casefold()
                ]
                if len(exact) != 1:
                    await project_selection_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    async for event in emit_global_project_reply(
                        clients=clients, session_id=session_id, user_id=user_id,
                        correlation_id=correlation_id, message=message,
                        reply="The chosen project is no longer available in your current project catalog. Please start the request again.",
                        started_at=started_at,
                    ):
                        yield event
                    return
                validated.append(exact[0])

            # A comparison of two selected projects still needs two specific
            # units. Enter the existing unit-comparison follow-up state rather
            # than guessing the unit from either project.
            if (
                old_intent.intent == "inventory"
                and old_intent.inventory_operation == "unit_comparison"
                and len(validated) > 1
                and len(old_intent.compare_unit_numbers or []) < 2
            ):
                await UnitComparisonState(clients.redis).save(
                    user_id=user_id, session_id=str(session_id),
                    unit_ids=[],
                )
                await project_selection_state.clear(
                    user_id=user_id, session_id=str(session_id),
                )
                reply = (
                    "You selected " + " and ".join(validated) + ". "
                    "Please provide one exact, visible unit ID from each "
                    "project to compare them."
                )
                async for event in emit_global_project_reply(
                    clients=clients, session_id=session_id, user_id=user_id,
                    correlation_id=correlation_id, message=message,
                    reply=reply, started_at=started_at,
                ):
                    yield event
                return

            # Sales offers and payment plans have one pending selection per
            # session. Process Both sequentially, not as competing cards.
            is_sequential_workflow = (
                len(validated) > 1
                and (
                    old_intent.intent == "sales_offer"
                    or (
                        old_intent.intent == "inventory"
                        and old_intent.inventory_operation == "payment_plan"
                    )
                )
            )
            if is_sequential_workflow:
                project_queue_active = True
                project_queue_position = 0
                project_queue_projects = tuple(validated)
                await project_selection_state.save(
                    user_id=user_id, session_id=str(session_id),
                    original_message=project_choice_original_message or message,
                    candidates=project_choice["candidates"],
                    intent_type=project_choice["intent_type"],
                    routing_result=route_data,
                    intent_index=old_index,
                    slot=project_choice["slot"],
                    slot_index=project_choice.get("slot_index"),
                    phase="multi_queue",
                    selected_projects=list(validated),
                    queue_position=0,
                )
                validated = [validated[0]]
                project_choice_is_both = False

            if (
                old_intent.intent == "download_availability"
                and len(validated) > 1
                and (not old_intent.currency or not old_intent.file_format)
            ):
                missing = []
                if not old_intent.currency:
                    missing.append("currency (for example AED or USD)")
                if not old_intent.file_format:
                    missing.append("file format (PDF or Excel)")
                await project_selection_state.save(
                    user_id=user_id, session_id=str(session_id),
                    original_message=project_choice_original_message or message,
                    candidates=project_choice["candidates"],
                    intent_type=project_choice["intent_type"],
                    routing_result=route_data,
                    intent_index=old_index,
                    slot=project_choice["slot"],
                    slot_index=project_choice.get("slot_index"),
                    phase="availability_parameters",
                    selected_projects=validated,
                )
                async for event in emit_global_project_reply(
                    clients=clients, session_id=session_id, user_id=user_id,
                    correlation_id=correlation_id, message=message,
                    reply=(
                        "For both projects, please provide "
                        + " and ".join(missing) + "."
                    ),
                    started_at=started_at,
                ):
                    yield event
                return

            # Project comparison chooses projects INTO the comparison, not
            # separate requests for project 1 and project 2.
            if (
                old_intent.intent == "inventory"
                and old_intent.inventory_operation == "project_comparison"
            ):
                names = list(old_intent.compare_project_names or [])
                if project_choice["slot"] == "compare_project_names":
                    slot = project_choice["slot_index"]
                    if slot is None or slot < 0 or slot >= len(names):
                        raise ValueError("Invalid saved comparison selection")
                    if len(validated) > 1 and len(names) > 1:
                        reply = "Please choose only one project for that comparison position (option 1 or 2)."
                        async for event in emit_global_project_reply(
                            clients=clients, session_id=session_id, user_id=user_id,
                            correlation_id=correlation_id, message=message,
                            reply=reply, started_at=started_at,
                        ):
                            yield event
                        return
                    names[slot:slot + 1] = validated
                else:
                    names = validated
                old_intent.compare_project_names = names
                old_intent.project_name = None
                old_intent.explicit_project_reference = None
                old_intent.project_reference_source = "none"
                old_intent.missing_fields = [
                    x for x in old_intent.missing_fields
                    if x not in {"project_name", "project_identifier", "compare_project_names"}
                ]
                old_intent.requires_clarification = bool(old_intent.missing_fields)
                routing_result = route
            elif (
                old_intent.intent == "inventory"
                and old_intent.inventory_operation == "unit_comparison"
                and len(validated) > 1
            ):
                selected_unit_comparison_projects = tuple(validated)
                routing_result = route
            else:
                intents = []
                for idx, route_intent in enumerate(route.intents):
                    if idx != old_index:
                        intents.append(route_intent)
                        continue
                    for name in validated:
                        clone = route_intent.model_copy(deep=True)
                        clone.project_name = name
                        clone.explicit_project_reference = name
                        clone.project_reference_source = "explicit"
                        # Do not use an LLM-generated project ID from the
                        # original ambiguous user reference.
                        clone.project_id = None
                        clone.project_number = None
                        clone.missing_fields = [
                            x for x in clone.missing_fields
                            if x not in {
                                "project_name", "project_identifier",
                                "project_or_unit_identifier",
                            }
                        ]
                        clone.requires_clarification = bool(clone.missing_fields)
                        confirmed_project_names[len(intents)] = name
                        intents.append(clone)
                route.intents = intents
                routing_result = route
            routing_result.requires_clarification = any(
                item.requires_clarification for item in routing_result.intents
            )
            if not project_queue_active:
                await project_selection_state.clear(
                    user_id=user_id, session_id=str(session_id),
                )
        elif sort_only_followup:
            if reuse_previous_inventory_search:

                restored_intent = RoutingIntent.model_validate(
                    previous_search_intent
                )

                restored_intent = restored_intent.model_copy(
                    deep=True
                )

                restored_intent.intent = "inventory"
                restored_intent.inventory_scope = "units"
                restored_intent.inventory_operation = "unit_search"

                restored_intent.original_query = message
                restored_intent.expanded_query = message

                restored_intent.project_reference_source = (
                    "context"
                    if restored_intent.project_name
                    else "none"
                )

                restored_intent.explicit_project_reference = None

                restored_intent.sort_by = requested_price_sort
                restored_intent.price_selection = None

                restored_intent.requires_clarification = False
                restored_intent.missing_fields = []

                routing_result = RoutingResult(
                    language="en",
                    intents=[restored_intent],
                    requires_clarification=False,
                )

                logger.info(
                    "INVENTORY_SORT_FOLLOWUP_RESTORED | "
                    "session_id=%s | sort_by=%s",
                    session_id,
                    requested_price_sort,
                )

            else:

                # No previous valid listing is available.
                # Do not execute an unrestricted inventory search.
                clarification_intent = RoutingIntent(
                    intent="inventory",
                    original_query=message,
                    expanded_query=message,
                    action="search",
                    project_name=None,
                    unit_number=None,
                    bedrooms=None,
                    currency=None,
                    file_format=None,
                    bank_account_types=[],
                    marketing_assets=[],
                    missing_fields=["previous_inventory_search"],
                    requires_clarification=True,
                    inventory_scope="units",
                    inventory_operation="unit_search",
                    sort_by=requested_price_sort,
                )

                routing_result = RoutingResult(
                    language="en",
                    intents=[clarification_intent],
                    requires_clarification=True,
                )

        else:
            routing_result = await router_service.classify(
                message=routing_message,
                history=history,
                available_projects=available_projects,
                inventory_active_projects=inventory_catalogs.active_projects,
                inventory_unit_projects=inventory_catalogs.unit_projects,
                active_project_names=active_project_names,
                previous_inventory_context=previous_inventory_context,
                walkthrough_features=walkthrough_features,
                active_project_context=session_project_context,
                project_codes=project_codes,
                pending_sales_offer=(
                    pending_so
                    if selected_payment_plan_names is None
                    else None
                ),
            )
        
        NO_LIVE_INVENTORY_INTENTS = {
            "marketing",
            "excel_walkthrough",
            "greeting",
            "thanks",
            "goodbye",
            "acknowledgement",
            "about_assistant",
            "out_of_scope",
        }

        needs_live_inventory = any(
            intent.intent not in NO_LIVE_INVENTORY_INTENTS
            for intent in routing_result.intents
        )

        if pending_so:
            needs_live_inventory = True

        if needs_live_inventory:

            await ensure_inventory_loaded()

        else:

            logger.info(
                "INVENTORY_API_SKIPPED | intents=%s",
                [
                    intent.intent
                    for intent in routing_result.intents
                ],
            )

        
        print("\n========== ROUTER LLM OUTPUT ==========")
        print("USER MESSAGE:", message)

        for intent in routing_result.intents:
            print("Intent:", intent.intent)
            print("Inventory Operation:", intent.inventory_operation)
            print("Project Name:", intent.project_name)
            print("Project Family:", intent.project_family)
            print("Explicit Project Reference:", intent.explicit_project_reference)
            print("Project Reference Source:", intent.project_reference_source)
            print("Inventory Scope:", intent.inventory_scope)
            print(
                "General Unit Search:",
                is_general_inventory_unit_search(intent),
            )
            print("Compare Unit Numbers:", intent.compare_unit_numbers)
            print("Original Query:", intent.original_query)

        print("=======================================\n")

        # Preserve explicit project-unit pairs only for comparison requests.
        # The resolver validates project names against visible inventory and
        # allows only confident typo matches; unit numbers remain exact.
        has_unit_comparison_intent = any(
            intent.intent == "inventory"
            and intent.inventory_operation == "unit_comparison"
            for intent in routing_result.intents
        )
        explicit_unit_references = (
            extract_explicit_unit_references(message, inventory_snapshot.units)
            if has_unit_comparison_intent
            else None
        )

        if explicit_unit_references:

            for intent in routing_result.intents:

                if not (
                    intent.intent == "inventory"
                    and intent.inventory_operation == "unit_comparison"
                ):
                    continue

                logger.info(
                    "UNIT_COMPARISON_ROUTER_OUTPUT | units=%s",
                    intent.compare_unit_numbers,
                )


                intent.compare_unit_numbers = list(
                    explicit_unit_references
                )

                # Each unit reference now includes its own project.
                intent.project_name = None

                # Remove unnecessary clarification fields.
                intent.missing_fields = [
                    field
                    for field in intent.missing_fields
                    if field not in {
                        "compare_unit_numbers",
                        "project_name",
                        "project_identifier",
                        "project_or_unit_identifier",
                    }
                ]

                intent.requires_clarification = bool(
                    intent.missing_fields
                )

                logger.info(
                    "UNIT_COMPARISON_RESOLVED_INPUT | units=%s",
                    intent.compare_unit_numbers,
                )

            routing_result.requires_clarification = any(
                intent.requires_clarification
                for intent in routing_result.intents
            )



        for intent in routing_result.intents:
            is_payment_plan = (
                intent.intent == "inventory"
                and intent.inventory_operation == "payment_plan"
            )
            is_sales_offer = (
                intent.intent == "sales_offer"
            )

            if not (is_payment_plan or is_sales_offer):
                continue

            has_unit = any(
                getattr(intent, field, None)
                for field in (
                    "unit_id",
                    "unit_name",
                    "unit_number",
                )
            )

            has_project = any(
                getattr(intent, field, None)
                for field in (
                    "project_id",
                    "project_name",
                    "project_number",
                )
            )

            if has_project and not has_unit:
                intent.missing_fields = [
                    field
                    for field in intent.missing_fields
                    if field not in {
                        "unit_id",
                        "unit_name",
                        "unit_number",
                        "unit_identifier",
                    }
                ]

                intent.requires_clarification = bool(
                    intent.missing_fields
                )

        routing_result.requires_clarification = any(
            intent.requires_clarification
            for intent in routing_result.intents
        )


        for intent in routing_result.intents:
            if (
                intent.intent == "inventory"
                and intent.inventory_operation == "project_comparison"
            ):
                logger.info(
                    "PROJECT_COMPARISON_FROM_LLM1 | "
                    "message=%s | projects=%s",
                    message,
                    intent.compare_project_names,
                )     
        comparison_state = UnitComparisonState(clients.redis)
        comparison_override = False
        comparison_prompt = None

        pending_comparison = await comparison_state.load(
            user_id=user_id,
            session_id=str(session_id),
        )

        # A new comparison without unit numbers.
        starts_empty_comparison = any(
            intent.intent == "inventory"
            and intent.inventory_scope == "units"
            and intent.inventory_operation == "unit_comparison"
            and len(intent.compare_unit_numbers or []) == 0
            for intent in routing_result.intents
        )

        cancel_comparison = message.strip().casefold() in {
            "cancel",
            "cancel comparison",
            "stop comparison",
            "never mind",
            "nevermind",
        }

        if pending_comparison and not cancel_comparison:
            await ensure_inventory_loaded()

        def make_comparison_intent(unit_names, *, incomplete):
            return RoutingIntent(
                intent="inventory",
                original_query=message,
                expanded_query=message,
                action="compare",
                project_name=None,
                unit_number=None,
                bedrooms=None,
                currency=None,
                file_format=None,
                bank_account_types=[],
                marketing_assets=[],
                inventory_scope="units",
                inventory_operation="unit_comparison",
                compare_unit_numbers=unit_names,
                missing_fields=(
                    ["compare_unit_numbers"] if incomplete else []
                ),
                requires_clarification=incomplete,
                project_reference_source="none",
            )

        if starts_empty_comparison:
            # Start afresh even if an older comparison was pending.
            await comparison_state.save(
                user_id=user_id,
                session_id=str(session_id),
                unit_ids=[],
            )

            comparison_override = True
            comparison_prompt = (
                "Sure, which two units would you like to compare?"
            )

            routing_result.intents = [
                make_comparison_intent([], incomplete=True)
            ]

        elif pending_comparison and cancel_comparison:
            await comparison_state.clear(
                user_id=user_id,
                session_id=str(session_id),
            )

            # Leave cancellation to the normal conversation flow.
            pending_comparison = None

        elif pending_comparison:
            # Revalidate every stored unit against current visible
            # inventory. Redis is conversation state, not authorization.
            saved_ids = pending_comparison.get("unit_ids", [])

            selected = []

            for saved_id in saved_ids:
                matches = [
                    unit
                    for unit in inventory_snapshot.units
                    if unit.unit_id
                    and str(unit.unit_id) == saved_id
                ]

                if len(matches) != 1:
                    selected = []
                    break

                selected.append(matches[0])

            if len(selected) != len(saved_ids):
                await comparison_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )
                pending_comparison = None

            else:
                # Accept standalone unit identifiers, including
                # variants with spaces, hyphens, or underscores.
                
                candidate = message.strip()

                # Support either one unit or two units in a
                # single follow-up message.
                unit_inputs = [
                    part.strip()
                    for part in re.split(
                        r"\s*(?:,|\band\b|&)\s*",
                        candidate,
                        flags=re.IGNORECASE,
                    )
                    if part.strip()
                ]

                def normalize_identifier(value):
                    return re.sub(
                        r"[^a-z0-9]",
                        "",
                        str(value or "").casefold(),
                    )

                looks_like_units = (
                    1 <= len(unit_inputs) <= 2
                    and all(
                        re.fullmatch(
                            r"[A-Za-z0-9][A-Za-z0-9 _-]*",
                            value,
                        )
                        and re.search(r"\d", value)
                        for value in unit_inputs
                    )
                )

                if looks_like_units:
                    comparison_override = True

                    for unit_input in unit_inputs:
                        requested = normalize_identifier(unit_input)

                        matches = [
                            unit
                            for unit in inventory_snapshot.units
                            if requested
                            and any(
                                normalize_identifier(value) == requested
                                for value in (
                                    unit.unit_name,
                                    unit.unit_code,
                                    unit.unit_id,
                                )
                                if value
                            )
                        ]

                        if len(matches) != 1:
                            comparison_prompt = (
                                f"Could not uniquely identify unit "
                                f"{unit_input} in your visible inventory. "
                                "Please check the unit number."
                            )
                            break

                        matched_unit = matches[0]

                        if any(
                            str(unit.unit_id)
                            == str(matched_unit.unit_id)
                            for unit in selected
                        ):
                            comparison_prompt = (
                                f"You've already selected "
                                f"{matched_unit.unit_name}. "
                                "Please choose a different unit."
                            )
                            break

                        if len(selected) >= 2:
                            comparison_prompt = (
                                "You already selected two units."
                            )
                            break

                        selected.append(matched_unit)

                    # Persist valid selections if comparison
                    # is still incomplete.
                    if len(selected) < 2:
                        await comparison_state.save(
                            user_id=user_id,
                            session_id=str(session_id),
                            unit_ids=[
                                str(unit.unit_id)
                                for unit in selected
                            ],
                        )

                        if comparison_prompt is None:
                            if len(selected) == 1:
                                comparison_prompt = (
                                    f"Got it, {selected[0].unit_name}. "
                                    "Which unit would you like to "
                                    "compare it with?"
                                )
                            else:
                                comparison_prompt = (
                                    "Sure, which two units would "
                                    "you like to compare?"
                                )

                    incomplete = len(selected) != 2

                    routing_result.intents = [
                        make_comparison_intent(
                            [unit.unit_name for unit in selected],
                            incomplete=incomplete,
                        )
                    ]

                    routing_result.requires_clarification = incomplete

                else:
                    # An explicit new request may interrupt the
                    # unfinished comparison.
                    await comparison_state.clear(
                        user_id=user_id,
                        session_id=str(session_id),
                    )

        # Ensure the top-level router flag agrees with the
        # replacement intent.
        if comparison_override:
            routing_result.requires_clarification = any(
                item.requires_clarification
                for item in routing_result.intents
            )


        if comparison_override and pending_so:
            await sales_offer_state.clear(
                user_id=user_id,
                session_id=str(session_id),
            )
            pending_so = None

        normalized_message = message.strip().casefold()

        sales_offer_decision = None

        sales_offer_intents = [
            intent
            for intent in routing_result.intents
            if intent.intent == "sales_offer"
        ]

        if sales_offer_intents:
            sales_offer_decision = (
                sales_offer_intents[0].sales_offer_request_type
            )

        logger.info(
            "SALES_OFFER_REQUEST_CLASSIFICATION | "
            "session_id=%s | decision=%s | "
            "pending_stage=%s",
            session_id,
            sales_offer_decision,
            pending_so.get("stage") if pending_so else None,
        )

        if selected_payment_plan_names is not None:
            sales_offer_decision = "continuation"

        if (
            pending_so
            and sales_offer_decision == "new_request"
        ):
            logger.info(
                "SALES_OFFER_NEW_REQUEST | "
                "session_id=%s | old_stage=%s | "
                "old_unit=%s",
                session_id,
                pending_so.get("stage"),
                pending_so.get("unit_name"),
            )

            await sales_offer_state.clear(
                user_id=user_id,
                session_id=str(session_id),
            )

            pending_so = None

        elif (
            pending_so
            and sales_offer_decision == "cancellation"
        ):
            logger.info(
                "SALES_OFFER_CANCELLED | session_id=%s",
                session_id,
            )

            await sales_offer_state.clear(
                user_id=user_id,
                session_id=str(session_id),
            )

            pending_so = None

            # Preserve the existing routing path.
            # The response is handled by the cancellation
            # block added in Step 4.5.

        elif (
            pending_so
            and sales_offer_decision == "continuation"
        ):
            logger.info(
                "SALES_OFFER_CONTINUATION | "
                "session_id=%s | stage=%s",
                session_id,
                pending_so.get("stage"),
            )

        if selected_payment_plan_names is not None:
            if (
                not pending_so
                or pending_so.get("stage")
                != "payment_plan_selection"
            ):
                raise ValueError(
                    "There's no payment plan selection in progress. "
                    "Would you like me to show the payment plans for a unit?"
                )

        if (
            sales_offer_decision == "cancellation"
            and selected_payment_plan_names is None
        ):
            async for event in emit_global_project_reply(
                clients=clients,
                session_id=session_id,
                user_id=user_id,
                correlation_id=correlation_id,
                message=message,
                reply="Your pending Sales Offer has been cancelled.",
                started_at=started_at,
                intent_name="sales_offer",
            ):
                yield event

            return

        if (
            pending_so
            and sales_offer_decision == "uncertain"
            and selected_payment_plan_names is None
        ):
            async for event in emit_global_project_reply(
                clients=clients,
                session_id=session_id,
                user_id=user_id,
                correlation_id=correlation_id,
                message=message,
                reply=(
                    "Would you like to continue the current "
                    "Sales Offer or start a new one?"
                ),
                started_at=started_at,
                intent_name="sales_offer",
            ):
                yield event

            return


        if pending_so:

            pending_stage = pending_so.get("stage")

            routed_intents = routing_result.intents
            inventory_switch = any(
                intent.intent == "inventory"
                and (
                    intent.inventory_operation
                    in {
                        "unit_search",
                        "unit_comparison",
                        "project_comparison",
                        "project_info",
                    }
                )
                and (
                    intent.min_price is not None
                    or intent.max_price is not None
                    or intent.bedrooms is not None
                    or intent.min_area_sqft is not None
                    or intent.max_area_sqft is not None
                    or intent.unit_type is not None
                    or intent.sort_by is not None
                    or intent.inventory_operation
                    in {
                        "unit_comparison",
                        "project_comparison",
                    }
                )
                for intent in routed_intents
            )

            # A unit-selection message should continue
            # the Sales Offer only if it resolves against
            # the current authorized candidate list.
            selection_followup = False

            if (
                pending_stage == "unit_selection"
                and not inventory_switch
            ):
                try:
                    selection = resolve_sales_offer_selection(
                        message=message,
                        pending=pending_so,
                        snapshot=inventory_snapshot,
                    )

                    selection_followup = (
                        selection is not None
                    )

                except SalesOfferResolutionError:
                    selection_followup = (
                        extract_ordinal(message) is not None
                        or bool(
                            re.fullmatch(
                                r"(?:(?:this one|select|choose|"
                                r"pick|unit number|unit|number)"
                                r"\s+)?"
                                r"[a-z0-9_-]+"
                                r"(?:\s+[a-z0-9_-]+)*"
                                r"(?:\s+unit)?",
                                message.strip(),
                                flags=re.IGNORECASE,
                            )
                        )
                    )


            classified_as_new_request = any(
                intent.intent not in {
                    "sales_offer",
                    "unknown",
                    "clarification",
                    "greeting",
                    "thanks",
                    "goodbye",
                    "acknowledgement",
                    "about_assistant",
                }
                for intent in routed_intents
            )

            explicit_other_feature = any(
                intent.intent not in {
                    "sales_offer",
                    "inventory",
                    "unknown",
                    "clarification",
                    "greeting",
                    "thanks",
                    "goodbye",
                    "acknowledgement",
                    "about_assistant",
                }
                for intent in routed_intents
            )


            if selection_followup and not explicit_other_feature:

                logger.info(
                    "SALES_OFFER_CONTINUATION | "
                    "session_id=%s | stage=%s",
                    session_id,
                    pending_stage,
                )

            elif (
                inventory_switch
                or classified_as_new_request
            ):

                logger.info(
                    "SALES_OFFER_INTENT_SWITCH | "
                    "session_id=%s | from_stage=%s | "
                    "to_intents=%s",
                    session_id,
                    pending_stage,
                    [
                        intent.intent
                        for intent in routed_intents
                    ],
                )

                await sales_offer_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )

                pending_so = None


        if pending_so and not (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent
            in GENERAL_CONVERSATION_RESPONSES
        ):
            continuation = RoutingIntent(
                intent="sales_offer",
                original_query=message,
                expanded_query=message,
                action="continue",
                project_name=None,
                unit_number=None,
                bedrooms=None,
                currency=None,
                file_format=None,
                bank_account_types=[],
                marketing_assets=[],
                missing_fields=[],
                requires_clarification=False,
            )

            routing_result.intents = [continuation]
            routing_result.requires_clarification = False

        sales_offer_unit_indices = set()
    
        for sales_index, sales_intent in enumerate(
            routing_result.intents
        ):

            if sales_intent.intent != "sales_offer":
                continue

            if pending_so:
                continue

            explicit_unit_reference = (
                extract_explicit_sales_offer_unit_reference(
                    message,
                    inventory_snapshot,
                )
            )

            if explicit_unit_reference:

                sales_offer_unit_indices.add(sales_index)

                logger.info(
                    "SALES_OFFER_UNIT_REFERENCE | "
                    "reference=%s",
                    explicit_unit_reference,
                )

                sales_intent.unit_id = None
                sales_intent.unit_name = (
                    explicit_unit_reference
                )
                sales_intent.unit_number = None

                sales_intent.project_id = None
                sales_intent.project_name = None
                sales_intent.project_number = None

                sales_intent.project_reference_source = (
                    "none"
                )
                sales_intent.explicit_project_reference = (
                    None
                )

                sales_intent.missing_fields = [
                    field
                    for field in sales_intent.missing_fields
                    if field not in {
                        "project_name",
                        "project_identifier",
                        "project_or_unit_identifier",
                        "unit_number",
                        "unit_name",
                        "unit_id",
                    }
                ]

                sales_intent.requires_clarification = (
                    bool(sales_intent.missing_fields)
                )

                routing_result.requires_clarification = any(
                    item.requires_clarification
                    for item in routing_result.intents
                )

                # Skip the project-only override below.
                continue

            reference_match = re.search(
                r"\bsales\s+offer\s+for\s+(.+?)\s*$",
                message,
                flags=re.IGNORECASE,
            )

            if not reference_match:
                continue

            reference = reference_match.group(1).strip()
            normalized_reference = normalize_project_name(
                reference
            )

            matching_projects = [
                project
                for project in inventory_snapshot.projects
                if (
                    project.project_id
                    and project.project_id.casefold()
                    == reference.casefold()
                )
                or (
                    project.project_name
                    and normalize_sales_offer_project(
                        project.project_name
                    ) == normalize_sales_offer_project(
                        reference
                    )
                )
                or (
                    project.project_number
                    and str(
                        project.project_number
                    ).casefold() == reference.casefold()
                )
            ]

            if len(matching_projects) == 1:
                project = matching_projects[0]

                sales_intent.project_id = project.project_id
                sales_intent.project_name = project.project_name

                sales_intent.unit_id = None
                sales_intent.unit_name = None
                sales_intent.unit_number = None

                sales_intent.missing_fields = []
                sales_intent.requires_clarification = False

                routing_result.requires_clarification = False

        audit_event(
            "LLM1_COMPLETED",
            correlation_id=correlation_id,
            session_id=str(session_id),
            llm1_response=(
                routing_result.model_dump_json()
                if hasattr(routing_result, "model_dump_json")
                else str(routing_result)
            ),
        )

        logger.info(
            "WALKTHROUGH_ROUTER_RESULT | features=%s",
            [
                intent.feature_name
                for intent in routing_result.intents
                if intent.intent == "excel_walkthrough"
            ],
        )

        
        if pending_availability and availability_followup:
            has_availability_intent = any(
                item.intent == "download_availability"
                for item in routing_result.intents
            )

            if not has_availability_intent:
                continuation = RoutingIntent(
                    intent="download_availability",
                    original_query=message,
                    expanded_query=routing_message,
                    action="download",
                    project_id=pending_availability.get("project_id"),
                    project_name=pending_availability.get("project_name"),
                    currency=None,
                    file_format=None,
                    missing_fields=[],
                    requires_clarification=False,
                )

                routing_result.intents = [continuation]
                routing_result.requires_clarification = False


        # Never accept internal listing context from LLM output.
        for item in routing_result.intents:
            item.listing_availability_filters = None


        # Deterministically handle the Unit Listing download chip.
        if listing_download_requested:

            if not pending_availability:
                listing_error = (
                    "The unit listing has expired. "
                    "Please run the unit listing again."
                )

            elif pending_availability.get(
                "listing_unsupported_filters"
            ):
                listing_error = (
                    "The availability report API does not support "
                    "all filters used in this unit listing."
                )

            elif not pending_availability.get("project_name"):
                listing_error = (
                    "Please run a unit listing for one specific "
                    "project before downloading availability."
                )

            else:
                listing_error = None

            if listing_error:

                await availability_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )

                yield format_sse(
                    "token",
                    {"text": listing_error},
                )

                yield format_sse(
                    "followups",
                    {"chips": []},
                )

                error_response = ChatResponse(
                    response=listing_error,
                    session_id=session_id,
                    correlation_id=correlation_id,
                    followups=[],
                    data={"files": []},
                )

                yield format_sse(
                    "final",
                    error_response.model_dump(mode="json"),
                )

                yield format_sse(
                    "done",
                    {"status": "completed"},
                )

                return

            availability_followup = True

            routing_message = (
                "Download availability for "
                f"{pending_availability['project_name']}"
            )

            routing_result.intents = [
                RoutingIntent(
                    intent="download_availability",
                    original_query=message,
                    expanded_query=routing_message,
                    action="download",
                    project_name=pending_availability["project_name"],
                    project_id=None,
                    unit_number=None,
                    bedrooms=None,
                    currency=None,
                    file_format=None,
                    bank_account_types=[],
                    marketing_assets=[],
                    missing_fields=[
                        "currency",
                        "file_format",
                    ],
                    requires_clarification=True,
                    project_reference_source="explicit",
                    explicit_project_reference=(
                        pending_availability["project_name"]
                    ),
                )
            ]

            routing_result.requires_clarification = True

        # Merge pending parameters after LLM 1; do not let LLM defaults
        # overwrite a previously explicit user selection.
        availability_intents = [
            item for item in routing_result.intents
            if item.intent == "download_availability"
        ]

        if pending_availability and availability_followup and not availability_intents:
            # Do not execute an unrelated intent on an ambiguous continuation.
            logger.warning("AVAILABILITY_FOLLOWUP_NOT_CLASSIFIED | session_id=%s", session_id)

        if pending_availability and availability_intents and availability_followup:
            for item in availability_intents:

                saved_listing_filters = (
                    pending_availability.get(
                        "listing_availability_filters"
                    )
                )

                if saved_listing_filters is not None:

                    # Always preserve the original listing scope.
                    item.listing_availability_filters = (
                        saved_listing_filters
                    )

                    item.project_name = (
                        pending_availability.get("project_name")
                    )

                    item.project_id = (
                        pending_availability.get("project_id")
                    )

                    item.project_number = None
                    item.unit_id = None
                    item.unit_name = None
                    item.unit_number = None

                    item.project_reference_source = "explicit"
                    item.explicit_project_reference = (
                        item.project_name
                    )

                    # Only use explicitly selected currency/format.
                    item.currency = pending_availability.get(
                        "currency"
                    )

                    item.file_format = pending_availability.get(
                        "file_format"
                    )

                    item.missing_fields = [
                        "currency",
                        "file_format",
                    ]

                if not any((item.project_id, item.project_name, item.project_number,
                            item.unit_id, item.unit_name, item.unit_number)):
                    item.project_id = pending_availability.get("project_id")
                    item.project_name = pending_availability.get("project_name")
                if not item.currency:
                    item.currency = pending_availability.get("currency")
                if not item.file_format:
                    item.file_format = pending_availability.get("file_format")

                # For short follow-ups, explicitly prioritize the new value.

                detected_currency, detected_format = (
                    extract_currency_and_format(message)
                )

                if detected_currency:
                    item.currency = detected_currency

                if detected_format:
                    item.file_format = detected_format


                missing = set(item.missing_fields)
                if item.project_id or item.project_name:
                    missing -= {"project_name", "project_identifier"}
                if item.currency:
                    missing.discard("currency")
                if item.file_format:
                    missing.discard("file_format")
                item.missing_fields = sorted(missing)
                item.requires_clarification = bool(missing)


        elif pending_availability and not availability_followup:
            # A new availability request while one is pending (e.g. the
            # user corrects the project: "I asked for greenz", or the last
            # attempt found no report): keep the currency and format the
            # user already gave, unless the new request states its own.
            # (A pending request only exists until a report is produced.)
            for item in routing_result.intents:
                if item.intent != "download_availability":
                    continue

                carried = []

                if not item.currency and pending_availability.get("currency"):
                    item.currency = pending_availability["currency"]
                    carried.append("currency")

                if not item.file_format and pending_availability.get("file_format"):
                    item.file_format = pending_availability["file_format"]
                    carried.append("file_format")

                if carried:
                    item.missing_fields = [
                        field
                        for field in item.missing_fields
                        if field not in carried
                    ]
                    item.requires_clarification = bool(
                        item.missing_fields
                    )

                    logger.info(
                        "AVAILABILITY_ANSWERS_CARRIED | fields=%s | "
                        "from_project=%s | to_project=%s",
                        carried,
                        pending_availability.get("project_name"),
                        item.project_name,
                    )

            # A distinct request supersedes the pending download.
            await availability_state.clear(user_id=user_id, session_id=str(session_id))
            pending_availability = None


        for intent in routing_result.intents:
            if comparison_override:
                continue

            if intent.intent != "inventory":
                continue

            if not previous_inventory_context:
                continue

            if intent.inventory_scope != "units":
                continue

            if intent.inventory_operation == "unit_comparison":

                previous_unit_numbers = previous_inventory_context.get(
                    "unit_numbers", []
                )

                if (
                    len(intent.compare_unit_numbers or []) < 2
                    and len(previous_unit_numbers) == 2
                ):

                    intent.compare_unit_numbers = list(
                        previous_unit_numbers
                    )

                    if not intent.project_name:
                        intent.project_name = (
                            previous_inventory_context.get("project_name")
                        )

                    resolved_fields = {"compare_unit_numbers"}

                    if intent.project_name:
                        resolved_fields.add("project_name")

                    intent.missing_fields = [
                        field
                        for field in intent.missing_fields
                        if field not in resolved_fields
                    ]

                    intent.requires_clarification = bool(
                        intent.missing_fields
                    )
                    

        for intent in routing_result.intents:

            if intent.intent != "inventory":
                continue

            if intent.inventory_operation != "payment_plan":
                continue

            if not previous_inventory_context:
                continue

            previous_project = (
                previous_inventory_context.get("project_name")
            )

            if intent.project_reference_source in {
                "explicit",
                "uncertain",
            }:
                continue

            if (
                intent.project_name
                and previous_project
                and normalize_project_name(intent.project_name)
                != normalize_project_name(previous_project)
            ):
                continue

            resolved_unit = resolve_unit_from_previous_context(
                requested_unit=intent.unit_number,
                previous_context=previous_inventory_context,
            )

            if not resolved_unit:
                continue

            logger.info(
                "PAYMENT_PLAN_CONTEXT_RESOLVED | unit=%s",
                resolved_unit,
            )

            intent.unit_number = resolved_unit
            intent.inventory_scope = "units"

            if not intent.project_name and previous_project:
                intent.project_name = previous_project

            intent.missing_fields = [
                field
                for field in intent.missing_fields
                if field not in {
                    "unit_number",
                    "unit_identifier",
                }
            ]

            intent.requires_clarification = bool(
                intent.missing_fields
            )


        marketing_names = set(available_projects)

        inventory_active_names = set(
            inventory_catalogs.active_projects
        )

        inventory_unit_names = set(
            inventory_catalogs.unit_projects
        )

        availability_denied = set()
        availability_access = DownloadAvailabilityAccessService()
        blocked_intents = set()
        sales_offer_project_errors = {}
        ambiguous_project_clarifications = {}
        comparison_clarifications: dict[int, str] = {}
        forced_ambiguous_intents = set()
        saved_pending_project_choice = False
        untouched_routing_result = routing_result.model_dump(mode="json")

        project_selection_intents = {
            "marketing", "inventory", "download_availability",
            "bank_details", "project_information", "sales_offer",
        }

        for index, intent in enumerate(routing_result.intents):
            if intent.intent not in project_selection_intents:
                continue

            if intent.intent == "download_availability":
                allowed, _reason = availability_access.check(key_features=key_features)
                if not allowed:
                    availability_denied.add(index)
                    blocked_intents.add(index)
                    await availability_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    continue

            # Restored choices are verified against the live catalog above;
            # preserve their explicit chosen name and avoid reinterpreting 'Both'.
            if index in confirmed_project_names:
                selected_name = confirmed_project_names[index]
                matches = [
                    project for project in inventory_snapshot.projects
                    if project.project_name
                    and project.project_name.casefold() == selected_name.casefold()
                    and project.project_id
                ]
                visible_unit_project = any(
                    unit.project_name
                    and unit.project_name.casefold() == selected_name.casefold()
                    for unit in inventory_snapshot.units
                )
                requires_active_project = intent.intent in {
                    "bank_details", "download_availability", "sales_offer",
                }
                missing_authorization = (
                    (requires_active_project and len(matches) != 1)
                    or (
                        intent.intent in {"inventory", "project_information"}
                        and len(matches) != 1
                        and not visible_unit_project
                    )
                )
                if missing_authorization:
                    blocked_intents.add(index)
                    intent.requires_clarification = True
                    ambiguous_project_clarifications[index] = (
                        f"{selected_name} is no longer uniquely available to your account. "
                        "Please start a new request."
                    )
                    continue

                intent.project_name = selected_name
                if len(matches) == 1:
                    project = matches[0]
                    intent.project_id = str(project.project_id)
                    intent.project_number = project.project_number
                intent.explicit_project_reference = selected_name
                intent.project_reference_source = "explicit"
                intent.missing_fields = [
                    field for field in intent.missing_fields
                    if field not in {
                        "project_name", "project_identifier",
                        "project_or_unit_identifier",
                    }
                ]

                if intent.intent == "marketing":
                    if not intent.marketing_assets:
                        _, found_assets = extract_marketing_parts(
                            project_choice_original_message or message
                        )
                        intent.marketing_assets = list(found_assets)
                    # MarketingHandler itself asks which assets when unspecified.
                    intent.missing_fields = [
                        field for field in intent.missing_fields
                        if field != "marketing_assets"
                    ]

                if intent.intent == "download_availability":
                    required = set(intent.missing_fields)
                    if not intent.currency:
                        required.add("currency")
                    else:
                        required.discard("currency")
                    if not intent.file_format:
                        required.add("file_format")
                    else:
                        required.discard("file_format")
                    intent.missing_fields = sorted(required)
                    if required:
                        blocked_intents.add(index)
                        # A one-project request can use the existing availability
                        # follow-up flow. A Both request is collected earlier.
                        await availability_state.save(
                            user_id=user_id, session_id=str(session_id),
                            state={
                                "intent": "download_availability",
                                "project_id": intent.project_id,
                                "project_name": selected_name,
                                "currency": intent.currency,
                                "file_format": intent.file_format,
                                "listing_availability_filters": (
                                    intent.listing_availability_filters
                                ),
                            },
                        )
                intent.requires_clarification = bool(intent.missing_fields)
                continue

            # Unit IDs are more specific than project family names; do not
            # break existing unit comparison, sales offer, or unit card flows.
            if any((intent.unit_id, intent.unit_name, intent.unit_number)):
                continue
            if (
                is_general_inventory_unit_search(intent)
                or is_contextual_inventory_unit_search(intent)
            ):

                logger.info(
                    "PROJECT_AMBIGUITY_SKIPPED | "
                    "intent=%s | operation=%s | "
                    "reference_source=%s | project=%s",
                    intent.intent,
                    intent.inventory_operation,
                    intent.project_reference_source,
                    intent.project_name,
                )

                continue
            if intent.intent == "marketing" and intent.action == "company_profile":
                continue
            if intent.intent == "project_information" and intent.project_operation in {
                "latest",
                "list",
                "location_search",
                "filter",
            }:
                continue

            if intent.intent == "inventory" and intent.inventory_operation == "project_comparison":
                if not project_choice:
                    extracted = parse_comparison_references(message)

                    if extracted and len(extracted) == 2:
                        intent.compare_project_names = list(extracted)

                refs = list(intent.compare_project_names or [])
                candidate_data = None
                for slot, ref in enumerate(refs):
                    matches = find_project_candidates(ref, inventory_active_names)
                    if matches:
                        candidate_data = (matches, "compare_project_names", slot)
                        break
                if candidate_data is None and not refs:
                    ref = intent.explicit_project_reference or intent.project_name
                    matches = find_project_candidates(ref, inventory_active_names)
                    if not matches:
                        _found, matches = project_mention_candidates(
                            project_choice_original_message or message,
                            inventory_active_names,
                        )
                    if matches:
                        candidate_data = (matches, "project_name", None)
            else:
                if intent.intent == "marketing":
                    catalog = marketing_names
                elif intent.intent in {"bank_details", "download_availability", "sales_offer"}:
                    catalog = inventory_active_names
                else:
                    catalog = inventory_active_names | inventory_unit_names

                raw_reference = (
                    intent.explicit_project_reference or ""
                ).strip()

                candidates = []

                if (
                    intent.intent == "inventory"
                    and intent.project_reference_source == "explicit"
                    and raw_reference
                ):
                    candidates = find_project_candidates(
                        raw_reference,
                        catalog,
                    )

                    if not candidates:
                        reference_resolution = match_project_reference(
                            raw_reference,
                            catalog,
                        )

                        if reference_resolution.status == "ambiguous":
                            candidates = list(
                                reference_resolution.candidates
                            )

                        elif reference_resolution.status == "matched":
                            logger.info(
                                "EXPLICIT_PROJECT_REFERENCE_RESOLVED | "
                                "reference=%s | resolved=%s | method=%s",
                                raw_reference,
                                reference_resolution.name,
                                reference_resolution.method,
                            )

                else:
                    # Preserve existing behavior for other functionalities.
                    mentioned, candidates = project_mention_candidates(
                        project_choice_original_message or message,
                        catalog,
                    )

                    if not mentioned:
                        reference = (
                            intent.explicit_project_reference
                            or intent.project_name
                        )

                        candidates = find_project_candidates(
                            reference,
                            catalog,
                        )

                    if not candidates:
                        resolution = match_project_in_message(
                            project_choice_original_message or message,
                            catalog,
                        )

                        if resolution.status == "ambiguous":
                            candidates = list(
                                resolution.candidates
                            )

                raw_reference = (
                    intent.explicit_project_reference or ""
                ).strip()

                reference_words = raw_reference.split()

                if (
                    not candidates
                    and intent.project_reference_source == "explicit"
                    and intent.project_family
                    and not intent.project_name
                    and len(reference_words) == 1
                    and len(raw_reference) >= 4
                    and not any(char.isdigit() for char in raw_reference)
                ):
                    family_matches = projects_in_router_family(
                        intent.project_family,
                        catalog,
                    )

                    if len(family_matches) > 1:
                        candidates = family_matches

                        logger.info(
                            "ROUTER_PROJECT_FAMILY_AMBIGUOUS | "
                            "reference=%s | family=%s | "
                            "candidates=%s",
                            raw_reference,
                            intent.project_family,
                            family_matches,
                        )

                candidate_data = (
                    (candidates, "project_name", None)
                    if len(candidates) > 1
                    else None
                )

            if not candidate_data:
                continue

            candidates, slot_name, slot_index = candidate_data
            single_project_only = (
                intent.intent == "sales_offer"
                or (
                    intent.intent == "inventory"
                    and intent.inventory_operation == "payment_plan"
                )
            )
            if not saved_pending_project_choice:
                await project_selection_state.save(
                    user_id=user_id, session_id=str(session_id),
                    original_message=project_choice_original_message or message,
                    candidates=list(candidates), intent_type=intent.intent,
                    routing_result=untouched_routing_result,
                    intent_index=index, slot=slot_name, slot_index=slot_index,
                )
                saved_pending_project_choice = True
                ambiguous_project_clarifications[index] = (
                    project_selection_question(
                        list(candidates),
                        allow_both=not single_project_only,
                    )
                )
            else:
                # Only prompt for the first ambiguous intent this turn; the
                # remaining ones will be resolved after it is selected.
                ambiguous_project_clarifications[index] = ""
            forced_ambiguous_intents.add(index)
            blocked_intents.add(index)
            intent.project_name = None
            intent.requires_clarification = True
            if "project_name" not in intent.missing_fields:
                intent.missing_fields.append("project_name")



        def resolve_visible_unit_project(user_message: str):
            matches = []

            for unit in inventory_snapshot.units:
                identifiers = [
                    unit.unit_id,
                    unit.unit_name,
                ]

                for identifier in identifiers:
                    if not identifier:
                        continue

                    pattern = (
                        r"(?<![A-Za-z0-9])"
                        + re.escape(str(identifier))
                        + r"(?![A-Za-z0-9])"
                    )

                    if re.search(
                        pattern,
                        user_message,
                        flags=re.IGNORECASE,
                    ):
                        matches.append(unit)
                        break

            unique_projects = {
                normalize_project_name(unit.project_name)
                for unit in matches
                if unit.project_name
            }

            if len(unique_projects) != 1:
                return None

            return matches[0].project_name

        project_context_decisions: dict[int, str] = {}
        project_context_has_unresolved_explicit = False

        for index, intent in enumerate(routing_result.intents):
            if intent.intent == "download_availability":
                allowed, reason = availability_access.check(
                    key_features=key_features,
                )
                if not allowed:
                    availability_denied.add(index)
                    blocked_intents.add(index)
                    await availability_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )
                    logger.info(
                        "AVAILABILITY_ACCESS_DENIED | reason=%s | correlation_id=%s",
                        reason, correlation_id,
                    )

        for index, intent in enumerate(routing_result.intents):

            if index in availability_denied:
                continue

            # A deterministic global decision takes precedence over any
            # later per-handler fuzzy resolution or LLM tiebreak.
            if index in forced_ambiguous_intents:
                continue
            if index in confirmed_project_names:
                continue

            if (
                intent.intent == "sales_offer"
                and index in sales_offer_unit_indices
            ):
                intent.requires_clarification = bool(
                    intent.missing_fields
                )

                if intent.requires_clarification:
                    blocked_intents.add(index)
                else:
                    blocked_intents.discard(index)

                continue

            if (
                intent.intent == "sales_offer"
                and not pending_so
                and not any([
                    intent.unit_id,
                    intent.unit_name,
                    intent.unit_number,
                ])
            ):
                # Prefer the actual user-entered name
                # over the LLM-expanded project name.
                reference_match = re.search(
                    r"\b(?:generate\s+)?sales\s+offer"
                    r"\s+(?:for|of)\s+(.+?)\s*$",
                    message,
                    flags=re.IGNORECASE,
                )

                reference = (
                    reference_match.group(1).strip()
                    if reference_match
                    else (
                        intent.explicit_project_reference
                        or intent.project_name
                        or ""
                    )
                )

                # Short project code ("sales offer for GRZ").
                coded_projects = codes_in_project_reference(
                    reference,
                    project_codes,
                )

                if len(coded_projects) > 1:
                    sales_offer_project_errors[index] = (
                        "Multiple projects match your "
                        f"request. Please specify one: "
                        f"{', '.join(coded_projects)}."
                    )
                    intent.requires_clarification = True
                    blocked_intents.add(index)
                    continue

                if len(coded_projects) == 1:
                    logger.info(
                        "SALES_OFFER_PROJECT_CODE | code_reference=%s | "
                        "project=%s",
                        reference,
                        coded_projects[0],
                    )
                    reference = coded_projects[0]

                resolution = resolve_sales_offer_project(
                    reference,
                    inventory_snapshot,
                )

                logger.info(
                    "SALES_OFFER_PROJECT_RESOLUTION | "
                    "requested=%s | status=%s | "
                    "candidates=%s",
                    reference,
                    resolution.status,
                    resolution.candidates,
                )

                if resolution.status == "matched":
                    project = resolution.project

                    intent.project_id = project.project_id
                    intent.project_name = project.project_name
                    intent.project_number = (
                        project.project_number
                    )

                    # Clear only project-resolution
                    # missing fields.
                    intent.missing_fields = [
                        field
                        for field in intent.missing_fields
                        if field not in {
                            "project_name",
                            "project_identifier",
                            "project_or_unit_identifier",
                        }
                    ]

                    intent.requires_clarification = bool(
                        intent.missing_fields
                    )

                    if intent.requires_clarification:
                        blocked_intents.add(index)
                    else:
                        blocked_intents.discard(index)

                    # Avoid revalidating this project
                    # against the Marketing catalog.
                    continue

                if resolution.status == "ambiguous":
                    options = ", ".join(
                        resolution.candidates
                    )

                    sales_offer_project_errors[index] = (
                        "Multiple projects match your "
                        f"request. Please specify one: "
                        f"{options}."
                    )

                else:
                    sales_offer_project_errors[index] = (
                        "I couldn't find that project "
                        "in the current inventory "
                        "project catalog. Please check "
                        "the project name."
                    )

                intent.requires_clarification = True
                blocked_intents.add(index)

                # Do not continue into generic
                # project-name validation.
                continue



            
            if (
                intent.intent == "marketing"
                and intent.action != "company_profile"
            ):
                reference_source = (
                    intent.project_reference_source
                )

                unit_project = resolve_visible_unit_project(
                    message
                )

                # 1. Select project reference

                if reference_source in {
                    "explicit",
                    "uncertain",
                }:
                    project_reference = (
                        intent.explicit_project_reference
                        or intent.project_name
                    )

                elif unit_project:
                    project_reference = unit_project

                elif reference_source == "context":
                    project_reference = (
                        active_project_name
                        or intent.project_name
                    )

                elif reference_source == "none":
                    project_reference = active_project_name

                else:
                    project_reference = None

                allow_message_project_fallback = (
                    reference_source in {
                        "explicit",
                        "uncertain",
                    }
                    or (
                        reference_source == "none"
                        and not active_project_name
                        and not unit_project
                    )
                )

                resolution_message = (
                    message
                    if allow_message_project_fallback
                    else ""
                )

                # 2. Existing deterministic resolver

                
                extracted_project, extracted_assets = (
                    extract_marketing_parts(message)
                )

                if (
                    allow_message_project_fallback
                    and extracted_project
                ):
                    explicit_match = (
                        resolve_marketing_project(
                            extracted_project,
                            list(marketing_names),
                        )
                    )

                    if (
                        explicit_match.status == "matched"
                        and explicit_match.method in {
                            "exact",
                            "approved_family",
                        }
                    ):
                        project_reference = extracted_project

                    elif (
                        reference_source in {"explicit", "uncertain"}
                        and any(
                            word in extracted_project.split()
                            for word in {
                                "residence",
                                "residences",
                                "residnces",
                            }
                        )
                        and not any(
                            word in (project_reference or "").casefold().split()
                            for word in {
                                "residence",
                                "residences",
                                "residnces",
                            }
                        )
                    ):
                        project_reference = (
                            extracted_project
                        )

                router_assets = list(
                    intent.marketing_assets or []
                )

                # Recover a missing material from
                # the original message.
                if (
                    not router_assets
                    and extracted_assets
                ):
                    router_assets = (
                        extracted_assets
                    )

                resolved = resolve_marketing_query(
                    message=resolution_message,
                    marketing_projects=list(
                        marketing_names
                    ),
                    router_project=project_reference,
                    router_assets=router_assets,
                )

                logger.info(
                    "MARKETING_DETERMINISTIC_RESULT | "
                    "query=%r | status=%s | "
                    "project=%r | assets=%r | "
                    "unresolved_assets=%r",
                    message,
                    resolved.project.status,
                    resolved.project.name,
                    resolved.assets,
                    resolved.unresolved_assets,
                )

                # 3. LLM fallback only if incomplete

                needs_llm_fallback = (
                    resolved.project.status != "matched"
                    or bool(resolved.unresolved_assets)
                    or not resolved.assets
                )

                if needs_llm_fallback:

                    logger.info(
                        "MARKETING_LLM_FALLBACK_TRIGGERED | "
                        "query=%r",
                        message,
                    )

                    resolved = await resolve_marketing_with_llm(
                        message=message,
                        marketing_projects=list(
                            marketing_names
                        ),
                        current_resolution=resolved,
                        client=clients.foundry_openai,
                        model=settings.foundry_openai_model,
                        project_reference=(
                            project_reference
                            if project_reference
                            else None
                        ),
                        allow_project_recovery=(
                            allow_message_project_fallback
                            or bool(project_reference)
                        ),
                    )

                # 4. Final marketing assets

                intent.marketing_assets = list(
                    resolved.assets
                )

                if (
                    not intent.marketing_assets
                    and not resolution_message
                ):
                    _, extracted_assets = (
                        extract_marketing_parts(message)
                    )

                    intent.marketing_assets = (
                        extracted_assets
                    )

                # 5. Final marketing project

                project_match = resolved.project

                if project_match.status == "matched":

                    intent.project_name = (
                        project_match.name
                    )

                    intent.missing_fields = [
                        field
                        for field in intent.missing_fields
                        if field not in {
                            "project_name",
                            "project_identifier",
                        }
                    ]

                    if (
                        reference_source == "explicit"
                        or unit_project
                    ):
                        project_context_decisions[index] = (
                            project_match.name
                        )

                    logger.info(
                        "MARKETING_PROJECT_RESOLVED | "
                        "method=%s | project=%s",
                        project_match.method,
                        project_match.name,
                    )

                else:

                    intent.project_name = None

                    if (
                        "project_name"
                        not in intent.missing_fields
                    ):
                        intent.missing_fields.append(
                            "project_name"
                        )

                    if reference_source in {
                        "explicit",
                        "uncertain",
                    }:
                        project_context_has_unresolved_explicit = True

                    logger.info(
                        "MARKETING_PROJECT_UNRESOLVED | "
                        "status=%s | candidates=%s",
                        project_match.status,
                        project_match.candidates,
                    )

                # 6. Recalculate missing asset fields

                if resolved.unresolved_assets:

                    if (
                        "marketing_assets"
                        not in intent.missing_fields
                    ):
                        intent.missing_fields.append(
                            "marketing_assets"
                        )

                else:

                    intent.missing_fields = [
                        field
                        for field in intent.missing_fields
                        if field != "marketing_assets"
                    ]


                intent.requires_clarification = bool(
                    intent.missing_fields
                )

            
                # 7. Final blocking decision
            

                if intent.requires_clarification:
                    blocked_intents.add(index)

                else:
                    blocked_intents.discard(index)

                logger.info(
                    "MARKETING_RESOLUTION_FINAL | "
                    "query=%r | project=%r | "
                    "assets=%r | missing=%r | "
                    "clarification=%s | blocked=%s",
                    message,
                    intent.project_name,
                    intent.marketing_assets,
                    intent.missing_fields,
                    intent.requires_clarification,
                    index in blocked_intents,
                )

            
            if (
                intent.intent == "inventory"
                and intent.inventory_operation == "unit_comparison"
            ):
                intent.inventory_scope = "units"
                intent.project_name = None
                intent.project_reference_source = "none"
                intent.explicit_project_reference = None

                missing = set(intent.missing_fields)

                missing.discard("project_name")
                missing.discard("project_identifier")
                missing.discard("project_or_unit_identifier")

                if len(intent.compare_unit_numbers or []) != 2:
                    missing.add("compare_unit_numbers")
                else:
                    missing.discard("compare_unit_numbers")

                intent.missing_fields = sorted(missing)
                intent.requires_clarification = bool(missing)

                if intent.requires_clarification:
                    blocked_intents.add(index)

                continue

            if (
                intent.intent == "sales_offer"
                and index in sales_offer_unit_indices
            ):
                intent.requires_clarification = bool(
                    intent.missing_fields
                )

                if intent.requires_clarification:
                    blocked_intents.add(index)
                else:
                    blocked_intents.discard(index)

                continue


            # CENTRAL_PROJECT_RESOLUTION: catalog-scoped, zero extra LLM calls.
            # Only project-name matching is corrected. Feature-specific IDs,
            # account filters, and user permissions remain unchanged.
            is_general_unit_search = (
                is_general_inventory_unit_search(intent)
            )

            if is_general_unit_search:
                logger.info(
                    "PROJECT_RESOLUTION_SKIPPED | "
                    "intent=%s | operation=%s | "
                    "reason=general_inventory_unit_search",
                    intent.intent,
                    intent.inventory_operation,
                )

            if is_general_unit_search:
                intent.project_name = None

                intent.missing_fields = [
                    field
                    for field in intent.missing_fields
                    if field not in {
                        "project_name",
                        "project_identifier",
                        "project_or_unit_identifier",
                    }
                ]

                intent.requires_clarification = bool(
                    intent.missing_fields
                )
            
            if intent.intent in {
                "bank_details", "inventory",
                "download_availability", "project_information", "sales_offer",
            } and not is_general_unit_search and not (
                intent.intent == "inventory"
                and intent.inventory_operation == "project_comparison"
            ) and not (
                intent.intent == "project_information"
                and intent.project_operation in {"latest", "list", "location_search", "filter"}
            ) and not (
                intent.intent == "marketing" and intent.action == "company_profile"
            ):
                if intent.intent == "marketing":
                    allowed_projects = marketing_names
                elif intent.intent == "bank_details":
                    allowed_projects = inventory_active_names
                    logger.info(
                        "BANK_CATALOG_DEBUG | active_project=%s | "
                        "catalog_contains_project=%s",
                        active_project_name,
                        any(
                            normalize_project_name(name)
                            == normalize_project_name(active_project_name)
                            for name in inventory_active_names
                        ) if active_project_name else False,
                    )
                    
                elif intent.intent == "inventory":
                    allowed_projects = (
                        inventory_active_names
                        if intent.inventory_scope == "projects"
                        else inventory_active_names | inventory_unit_names
                    )
                else:
                    allowed_projects = inventory_active_names | inventory_unit_names

                skip_project_inheritance = (
                    (
                        intent.intent == "inventory"
                        and intent.inventory_operation == "project_comparison"
                    )
                    or (
                        intent.intent == "project_information"
                        and intent.project_operation in {
                            "latest",
                            "list",
                            "location_search",
                            "filter",
                        }
                    )
                    or (
                        intent.intent == "marketing"
                        and intent.action == "company_profile"
                    )
                )

                # Preserve explicit identifier-based requests.
                has_explicit_identifier = any([
                    intent.project_id,
                    intent.project_number,
                    intent.unit_id,
                    intent.unit_name,
                    intent.unit_number,
                ])

                # Availability follow-up ("Uae", "Pdf"): the reply names no
                # project, so check the continuation text (which names the
                # pending project) and treat the pending project as active.
                # Otherwise the conversation's older active project would
                # replace it. A project named in the reply itself still wins.
                check_message = message
                check_active_project = active_project_name

                pending_project = (
                    (pending_availability or {}).get("project_name")
                    if intent.intent == "download_availability"
                    and availability_followup
                    else None
                )

                if (
                    pending_project
                    and match_project_in_message(
                        message,
                        allowed_projects,
                    ).status == "not_found"
                ):
                    check_message = routing_message
                    check_active_project = pending_project

                    logger.info(
                        "AVAILABILITY_FOLLOWUP_PROJECT | pending_project=%s | "
                        "active_project=%s",
                        pending_project,
                        active_project_name,
                    )

                decision = resolve_session_project(
                    message=(
                        ""
                        if is_contextual_inventory_unit_search(intent)
                        else (
                            intent.explicit_project_reference.strip()
                            if (
                                intent.intent == "inventory"
                                and intent.project_reference_source == "explicit"
                                and intent.explicit_project_reference
                            )
                            else check_message
                        )
                    ),
                    router_project=intent.project_name,
                    active_project=check_active_project,
                    allowed_projects=allowed_projects,
                    project_reference_source=(
                        intent.project_reference_source
                    ),
                    explicit_project_reference=(
                        intent.explicit_project_reference
                    ),
                    inherit=(
                        not any([
                            intent.project_id,
                            intent.project_number,
                            intent.unit_id,
                            intent.unit_name,
                            intent.unit_number,
                        ])
                    ),
                    allow_router_tiebreak=False,
                    project_codes=(
                        None
                        if intent.intent == "bank_details"
                        else project_codes
                    ),
                )

                logger.info(
                    "BANK_CONTEXT_DEBUG | intent=%s | "
                    "active_project=%s | status=%s | "
                    "resolved_project=%s | source=%s | "
                    "missing=%s",
                    intent.intent,
                    active_project_name,
                    decision.status,
                    decision.project_name,
                    decision.source,
                    intent.missing_fields,
                )

                if (
                    decision.status == "matched"
                    and decision.source == "explicit"
                    and decision.should_update_session
                    and decision.project_name
                ):
                    project_context_decisions[index] = decision.project_name

                elif decision.status in {
                    "ambiguous",
                    "unresolved_explicit",
                }:
                    project_context_has_unresolved_explicit = True

                match = ProjectResolution(
                    status=decision.status,
                    name=decision.project_name,
                    method=decision.source,
                )

                original_llm_project = intent.project_name


                if match.status == "matched":
                    intent.project_name = match.name
                    intent.missing_fields = [
                        field for field in intent.missing_fields
                        if field not in {"project_name", "project_identifier"}
                    ]
                    intent.requires_clarification = bool(intent.missing_fields)
                    logger.info(
                        "PROJECT_RESOLUTION | intent=%s | method=%s",
                        intent.intent, match.method,
                    )
                elif match.status in {
                    "ambiguous",
                    "unresolved_explicit",
                }:
                    intent.project_name = None
                    intent.requires_clarification = True
                    if "project_name" not in intent.missing_fields:
                        intent.missing_fields.append("project_name")
                    blocked_intents.add(index)

                    if match.status == "ambiguous":
                        ambiguous_question = (
                            format_ambiguous_project_clarification(
                                decision.candidates
                            )
                        )

                        if ambiguous_question:
                            ambiguous_project_clarifications[
                                index
                            ] = ambiguous_question

                            logger.info(
                                "PROJECT_AMBIGUOUS_CLARIFICATION | "
                                "intent=%s | candidates=%s",
                                intent.intent,
                                list(decision.candidates),
                            )
                elif intent.intent == "bank_details":
                    # A unit ID or LLM guess alone is insufficient for bank details.
                    intent.project_name = None
                    intent.requires_clarification = True
                    if "project_name" not in intent.missing_fields:
                        intent.missing_fields.append("project_name")
                    blocked_intents.add(index)

            if intent.intent == "marketing":
                valid_names = marketing_names

            elif intent.intent == "inventory":
                
                if intent.inventory_operation == "project_comparison":

                    requested_names = [
                        name.strip()
                        for name in (intent.compare_project_names or [])
                        if isinstance(name, str) and name.strip()
                    ]

                    logger.warning(
                        "COMPARISON_DEBUG_LLM1 | "
                        "message=%s | "
                        "requested_names=%s",
                        message,
                        requested_names,
                    )

                    logger.info(
                        "PROJECT_COMPARISON_LLM1_REFERENCES | "
                        "requested_names=%s | count=%s",
                        requested_names,
                        len(requested_names),
                    )

                    resolved_names = []
                    resolutions = []

                    # Backend verifies the names using the
                    for requested_name in requested_names:

                        comparison_match = resolve_comparison_project(
                            requested_name,
                            inventory_active_names,
                        )

                        resolutions.append(comparison_match)

                        logger.info(
                            "PROJECT_COMPARISON_RESOLUTION | "
                            "requested=%s | status=%s | "
                            "matched=%s | candidates=%s",
                            requested_name,
                            comparison_match.status,
                            comparison_match.name,
                            comparison_match.candidates,
                        )

                        if (
                            comparison_match.status == "matched"
                            and comparison_match.name
                        ):
                            resolved_names.append(
                                comparison_match.name
                            )

                    logger.warning(
                        "COMPARISON_DEBUG_RESOLUTION | "
                        "requested_names=%s | "
                        "resolved_names=%s | "
                        "resolutions=%s",
                        requested_names,
                        resolved_names,
                        [
                            {
                                "status": result.status,
                                "name": result.name,
                                "candidates": result.candidates,
                            }
                            for result in resolutions
                        ],
                    )
                    
                    # Only verified project names reach
                    # the inventory comparison handler.
                    intent.compare_project_names = resolved_names

                    intent.missing_fields = [
                        field
                        for field in intent.missing_fields
                        if field not in {
                            "project_name",
                            "project_identifier",
                            "compare_project_names",
                            "compare_unit_numbers",
                        }
                    ]

                    comparison_is_valid = (
                        len(requested_names) == 2
                        and len(resolved_names) == 2
                        and len(set(resolved_names)) == 2
                        and all(
                            result.status == "matched"
                            for result in resolutions
                        )
                    )

                    if not comparison_is_valid:

                        intent.missing_fields.append(
                            "compare_project_names"
                        )

                        # No project names supplied.
                        if len(requested_names) == 0:
                            comparison_clarifications[index] = (
                                "Which two Danube projects "
                                "would you like to compare?"
                            )

                        # One project supplied.
                        elif len(requested_names) == 1:
                            comparison_clarifications[index] = (
                                "Which other Danube project "
                                "would you like to compare with "
                                f"{requested_names[0]}?"
                            )

                        # Too many projects supplied.
                        elif len(requested_names) > 2:
                            comparison_clarifications[index] = (
                                "Please specify which two "
                                "Danube projects you would "
                                "like to compare."
                            )

                        # Both references resolve to same project.
                        elif (
                            len(resolved_names) == 2
                            and len(set(resolved_names)) == 1
                        ):
                            comparison_clarifications[index] = (
                                "Please select two different "
                                "Danube projects to compare."
                            )

                        # Two references, at least one unresolved.
                        else:
                            comparison_clarifications[index] = (
                                format_project_comparison_clarification(
                                    requested_names,
                                    resolutions,
                                )
                            )

                    intent.requires_clarification = bool(
                        intent.missing_fields
                    )

                    if intent.requires_clarification:
                        blocked_intents.add(index)

                    continue


                if intent.inventory_scope == "projects":
                    valid_names = inventory_active_names

                elif intent.inventory_scope == "units":
                    valid_names = (
                        inventory_active_names
                        | inventory_unit_names
                    )

                else:
                    intent.requires_clarification = True
                    blocked_intents.add(index)
                    continue

            elif intent.intent == "project_information":
                valid_names = set()

                if intent.project_operation in {
                    "latest",
                    "list",
                    "location_search",
                    "filter",
                }:
                    intent.missing_fields = [
                        field
                        for field in intent.missing_fields
                        if field not in {
                            "project_name",
                            "project_identifier",
                        }
                    ]

                    intent.requires_clarification = bool(
                        intent.missing_fields
                    )

                # Resolve identifiers in ProjectInformationHandler.
                # Skip the old marketing-name validation.
                if intent.requires_clarification:
                    blocked_intents.add(index)

                continue


            elif intent.intent == "bank_details":
                valid_names = inventory_active_names

            elif intent.intent == "download_availability":
                valid_names = (
                    inventory_active_names
                    | inventory_unit_names
                )
            elif intent.intent == "sales_offer":
                valid_names = (
                    inventory_active_names
                    | inventory_unit_names
                )

            else:
                valid_names = marketing_names

            if intent.project_name is not None:

                normalized_requested = normalize_project_name(
                    intent.project_name
                )

                matches = [
                    name
                    for name in valid_names
                    if normalize_project_name(name)
                    == normalized_requested
                ]

                if len(matches) == 1:
                    intent.project_name = matches[0]

                    intent.missing_fields = [
                        field
                        for field in intent.missing_fields
                        if field not in {
                            "project_name",
                            "project_identifier",
                        }
                    ]

                    intent.requires_clarification = bool(
                        intent.missing_fields
                    )

                elif len(matches) == 0:
                    intent.requires_clarification = True
                    blocked_intents.add(index)

                    if "project_name" not in intent.missing_fields:
                        intent.missing_fields.append("project_name")

                else:
                    # Multiple catalog entries match the same normalized name.
                    # Do not guess which project was intended.
                    intent.requires_clarification = True
                    blocked_intents.add(index)

                    if "project_name" not in intent.missing_fields:
                        intent.missing_fields.append("project_name")

            if intent.intent == "download_availability":

                if index not in blocked_intents:

                    try:
                        resolved = resolve_availability_project(
                            intent=intent,
                            snapshot=inventory_snapshot,
                        )

                        intent.project_id = resolved.project_id
                        intent.project_name = resolved.project_name

                        intent.missing_fields = [
                            field
                            for field in intent.missing_fields
                            if field not in {
                                "project_name",
                                "project_identifier",
                            }
                        ]

                        intent.requires_clarification = bool(
                            intent.missing_fields
                        )

                    except AvailabilityResolutionError as exc:

                        intent.requires_clarification = True
                        blocked_intents.add(index)

                        logger.info(
                            "AVAILABILITY_RESOLUTION_FAILED | "
                            "reason=%s | correlation_id=%s",
                            str(exc),
                            correlation_id,
                        )


            if intent.intent == "download_availability" and index not in availability_denied:
                # Ensure all required fields are checked after project resolution.
                missing = set(intent.missing_fields)
                if not intent.project_id:
                    missing.add("project_identifier")
                else:
                    missing -= {"project_identifier", "project_name"}
                if not intent.currency:
                    missing.add("currency")
                else:
                    missing.discard("currency")
                if not intent.file_format:
                    missing.add("file_format")
                else:
                    missing.discard("file_format")
                intent.missing_fields = sorted(missing)
                intent.requires_clarification = bool(missing)
                if intent.requires_clarification:
                    await availability_state.save(
                        user_id=user_id,
                        session_id=str(session_id),
                        state={
                            "intent": "download_availability",
                            "project_id": intent.project_id,
                            "project_name": intent.project_name,
                            "currency": intent.currency,
                            "file_format": intent.file_format,
                            "listing_availability_filters": (
                                intent.listing_availability_filters
                            ),
                        },
                    )

            # Block ambiguous or incomplete requests.
            if intent.requires_clarification:
                blocked_intents.add(index)

        for index, intent in enumerate(routing_result.intents):
            is_payment_plan = (
                intent.intent == "inventory"
                and intent.inventory_operation == "payment_plan"
            )
            is_sales_offer = intent.intent == "sales_offer"

            if not (is_payment_plan or is_sales_offer):
                continue

            has_project = any(
                getattr(intent, field, None)
                for field in (
                    "project_id",
                    "project_name",
                    "project_number",
                )
            )

            has_unit = any(
                getattr(intent, field, None)
                for field in (
                    "unit_id",
                    "unit_name",
                    "unit_number",
                )
            )

            if not has_project or has_unit:
                continue

            intent.missing_fields = [
                field
                for field in intent.missing_fields
                if field not in {
                    "unit_id",
                    "unit_name",
                    "unit_number",
                    "unit_identifier",
                }
            ]

            intent.requires_clarification = bool(
                intent.missing_fields
            )

            if (
                not intent.requires_clarification
                and index not in sales_offer_project_errors
                and index not in availability_denied
            ):
                blocked_intents.discard(index)


        # Reassert global unresolved ambiguities after all legacy
        # handlers have had their chance to mutate blocked_intents.
        blocked_intents.update(forced_ambiguous_intents)
        for index in forced_ambiguous_intents:
            routing_result.intents[index].requires_clarification = True
        routing_result.requires_clarification = any(
            item.requires_clarification
            for item in routing_result.intents
        )

        for index, intent in enumerate(routing_result.intents):

            references = get_unit_references(
                intent,
                intent.original_query or message,
            )

            if (
                intent.intent == "inventory"
                and intent.inventory_operation == "unit_comparison"
                and len(intent.compare_unit_numbers or []) != 2
                and len(references) == 2
            ):
                intent.compare_unit_numbers = [
                    reference
                    for _, reference in references
                ]

                intent.missing_fields = [
                    field
                    for field in intent.missing_fields
                    if field != "compare_unit_numbers"
                ]
                intent.requires_clarification = bool(
                    intent.missing_fields
                )

            if not references:
                continue

            for slot_index, reference in references:

                project_hint = getattr(
                    intent, "project_name", None
                )

                # Comparison references can each have a
                # different explicit project.
                # The resolver handles this independently.
                resolution = resolve_units(
                    identifier=reference,
                    units=inventory_snapshot.units,
                    project_hint=project_hint,
                )

                logger.info(
                    "SHARED_UNIT_RESOLUTION | "
                    "intent=%s | operation=%s | "
                    "reference=%s | status=%s | count=%s",
                    intent.intent,
                    intent.inventory_operation,
                    reference,
                    resolution.status,
                    len(resolution.units),
                )

                if resolution.status == "ambiguous":

                    await shared_unit_state.save(
                        user_id=user_id,
                        session_id=str(session_id),
                        routing_result=(
                            routing_result.model_dump(
                                mode="json"
                            )
                        ),
                        intent_index=index,
                        slot_index=slot_index,
                        candidate_ids=[
                            str(unit.unit_id)
                            for unit in resolution.units
                        ],
                        reference=reference,
                    )

                    reply = format_unit_choices(
                        resolution.units,
                        reference,
                    )

                    async for event in emit_global_project_reply(
                        clients=clients,
                        session_id=session_id,
                        user_id=user_id,
                        correlation_id=correlation_id,
                        message=message,
                        reply=reply,
                        started_at=started_at,
                        intent_name="unit_selection",
                    ):
                        yield event

                    return

                if resolution.status == "matched":

                    selected_unit = resolution.units[0]

                    apply_selected_unit(
                        intent,
                        selected_unit,
                        slot_index,
                    )

                    if not intent.requires_clarification:
                        blocked_intents.discard(index)
                        forced_ambiguous_intents.discard(index)

                        ambiguous_project_clarifications.pop(
                            index, None
                        )
                        sales_offer_project_errors.pop(
                            index, None
                        )

                    logger.info(
                        "SHARED_UNIT_CONFIRMED | "
                        "unit_id=%s | unit_name=%s | "
                        "operation=%s",
                        selected_unit.unit_id,
                        selected_unit.unit_name,
                        intent.inventory_operation
                        or intent.intent,
                    )

                # For not_found, preserve existing
                # handler fallback behavior.

        routing_result.requires_clarification = any(
            item.requires_clarification
            for item in routing_result.intents
        )


        detected_intents = [
            item.intent
            for item in routing_result.intents
        ]

        generation_service = GenerationService(
            client=clients.foundry_openai,
            model=(
                settings.generation_openai_model
                or settings.foundry_openai_model
            ),
        )


        # GREETING INTENT — return fixed response without LLM 2

        if (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent
            in GENERAL_CONVERSATION_RESPONSES
            and not routing_result.requires_clarification
        ):
            general_intent = routing_result.intents[0].intent

            general_response_text = (
                GENERAL_CONVERSATION_RESPONSES[general_intent]
            )

            general_response = ChatResponse(
                response=general_response_text,
                session_id=session_id,
                correlation_id=correlation_id,
                followups=[],
                data={
                    "files": [],
                    "classification": (
                        routing_result.model_dump(mode="json")
                    ),
                },
            )

            response_payload = {
                "version": 1,
                "html_blocks": [],
                "files": [],
                "followups": [],
                "inventory_context": None,
            }

            yield format_sse(
                "token",
                {"text": general_response_text},
            )

            await persist_completed_chat(
                clients=clients,
                session_id=session_id,
                user_id=user_id,
                user_message=message,
                assistant_message=general_response_text,
                intents=[general_intent],
                latency_ms=int(
                    (time.perf_counter() - started_at) * 1000
                ),
                response_payload=response_payload,
            )

            yield format_sse(
                "followups",
                {"chips": []},
            )

            yield format_sse(
                "final",
                general_response.model_dump(mode="json"),
            )

            status = "completed"

            yield format_sse(
                "done",
                {"status": status},
            )

            return


        # 3. INITIALIZE INTENT DISPATCHER

        sales_offer_session_factory = async_sessionmaker(
            bind=clients.postgres,
            expire_on_commit=False,
            autoflush=False,
        )

        async with sales_offer_session_factory() as db_session:

            dispatcher = IntentDispatcher(
                redis_client=clients.redis,
                inventory_snapshot=inventory_snapshot,
                payment_client=inventory_client,
                payment_token=access_token,
                user_id=user_id,
                session_id=str(session_id),
                access_token=access_token,
                inventory_token=inventory_token,
                message=message,
                walkthrough_engine=walkthrough_engine,
                role=role,
                source=source,
                employee_type=employee_type,
                key_features=key_features,
                selected_payment_plan_names=selected_payment_plan_names,
                db_session=db_session,
                foundry_client=clients.foundry_openai,
                foundry_model=settings.foundry_openai_model,
            )

            handler_results = []
            project_handler_results = {}
            clarification_messages = []

        # 4. PROCESS CLASSIFIED INTENTS

        # PROJECT EXTRACTION — dedicated LLM call.

        for index, intent in enumerate(
            routing_result.intents
        ):

            if index in blocked_intents:
                continue

            if intent.intent != "project_information":
                continue

            if intent.project_operation != "filter":
                continue

            try:

                project_extractor = ProjectExtractionService(
                    client=clients.foundry_openai,
                    model=settings.foundry_openai_model,
                )

                extracted = await project_extractor.extract(
                    message=(
                        intent.original_query or message
                    ),
                    snapshot=inventory_snapshot,
                    history=history,
                )

                intent.project_filter_result = extracted

                logger.info(
                    "PROJECT_EXTRACTION_APPLIED | "
                    "session_id=%s | filters=%s",
                    session_id,
                    extracted.model_dump(
                        exclude_none=True,
                    ),
                )

            except Exception:

                logger.exception(
                    "PROJECT_EXTRACTION_FAILED | "
                    "session_id=%s",
                    session_id,
                )

                intent.project_filter_result = None

        # INVENTORY EXTRACTION — dedicated LLM call.

        inventory_extractor = InventoryExtractionService(
            client=clients.foundry_openai,
            model=settings.foundry_openai_model,
        )

        for index, intent in enumerate(routing_result.intents):
            if (
                intent.intent == "sales_offer"
                and index in sales_offer_project_errors
            ):
                clarification_messages.append(
                    sales_offer_project_errors[index]
                )
                continue


            if index in blocked_intents:
                continue

            if intent.intent != "inventory":
                continue

            if intent.inventory_scope != "units":
                continue

            if intent.inventory_operation != "unit_search":
                continue

            # Handle sorting-only requests without an extraction LLM.
            if sort_only_followup:

                if not reuse_previous_inventory_search:

                    blocked_intents.add(index)

                    intent.requires_clarification = True

                    if "previous_inventory_search" not in intent.missing_fields:
                        intent.missing_fields.append(
                            "previous_inventory_search"
                        )

                    continue

                restored_filters = (
                    previous_inventory_backend_context.get(
                        "search_filters"
                    ) or {}
                )

                for field, value in restored_filters.items():
                    if field in RoutingIntent.model_fields:
                        setattr(intent, field, value)

                intent.sort_by = requested_price_sort

                intent.price_selection = None

                logger.info(
                    "INVENTORY_SORT_EXTRACTION_SKIPPED | "
                    "session_id=%s | sort_by=%s",
                    session_id,
                    intent.sort_by,
                )

                continue

            try:
                extracted = await inventory_extractor.extract(
                    message=intent.original_query or message,
                    snapshot=inventory_snapshot,
                    history=history,
                    resolved_project_name=intent.project_name,
                )

                if extracted.unresolved_terms:
                    raise ValueError(
                        "Unresolved inventory filters: "
                        + ", ".join(extracted.unresolved_terms)
                    )

                filter_fields = (
                    "project_location",
                    "series",
                    "view",
                    "typology",
                    "unit_type",
                    "category",
                    "status",
                    "handover_status",
                    "construction_status",
                    "bedrooms",
                    "min_price",
                    "max_price",
                    "min_area_sqft",
                    "max_area_sqft",
                    "currency",
                    "sort_by",
                    "price_selection",
                    "requires_pool",
                    "requires_duplex",
                    "floor_number",
                    "min_floor",
                    "max_floor",
                    "min_floor_inclusive",
                    "max_floor_inclusive",
                )

                for field in filter_fields:
                    setattr(
                        intent,
                        field,
                        getattr(extracted, field),
                    )
                
                # Explicit price sorting takes priority over
                # the LLM's interpretation of sorting.
                explicit_price_sort = detect_price_sort(
                    intent.original_query or message
                )

                if explicit_price_sort is not None:

                    intent.sort_by = explicit_price_sort

                    # Sorting means listing all matching units,
                    # not selecting only the minimum/maximum.
                    intent.price_selection = None

                    logger.info(
                        "INVENTORY_EXPLICIT_SORT_APPLIED | "
                        "session_id=%s | sort_by=%s",
                        session_id,
                        intent.sort_by,
                    )

                if (
                    intent.currency
                    and intent.currency.upper() != "AED"
                ):
                    raise ValueError(
                        "Inventory search currency "
                        "is not supported without conversion"
                    )

                if (
                    intent.currency is None
                    and (
                        intent.min_price is not None
                        or intent.max_price is not None
                    )
                ):
                    intent.currency = "AED"

                logger.info(
                    "INVENTORY_EXTRACTION_APPLIED | "
                    "session_id=%s | filters=%s",
                    session_id,
                    extracted.model_dump(
                        exclude_none=True,
                    ),
                )

            except Exception:
                logger.exception(
                    "INVENTORY_EXTRACTION_FAILED | "
                    "session_id=%s",
                    session_id,
                )

                # Never fall back to broad, unfiltered results.
                blocked_intents.add(index)

                intent.requires_clarification = True

                if "inventory_filter_extraction" not in intent.missing_fields:
                    intent.missing_fields.append(
                        "inventory_filter_extraction"
                    )

        routing_result.requires_clarification = any(
            item.requires_clarification
            for item in routing_result.intents
        )


        for index, intent in enumerate(routing_result.intents):

            if index in blocked_intents:
                if "previous_inventory_search" in intent.missing_fields:
                    clarification_messages.append(
                        "Please search for units first, and then "
                        "I can sort them by price from highest "
                        "to lowest or lowest to highest."
                    )

                    continue

                if index in availability_denied:
                    clarification_messages.append(
                        "Download Availability is not available "
                        "for your account."
                    )
                    continue

                if index in forced_ambiguous_intents:
                    question = ambiguous_project_clarifications.get(index)
                    if question:
                        clarification_messages.append(question)
                    continue

                if (
                    index in ambiguous_project_clarifications
                    and intent.intent in {
                        "marketing", "inventory", "download_availability",
                        "bank_details", "project_information", "sales_offer",
                    }
                ):
                    clarification_messages.append(
                        ambiguous_project_clarifications[index]
                    )
                    continue

                if (
                    intent.intent == "inventory"
                    and intent.inventory_operation == "unit_comparison"
                    and "compare_unit_numbers" in intent.missing_fields
                ):
                    clarification_messages.append(
                        comparison_prompt
                        or "Sure, which two units would you like to compare?"
                    )
                    continue

                if intent.intent == "download_availability":
                    missing = set(intent.missing_fields)

                    if (
                        "project_identifier" in missing
                        or "project_name" in missing
                    ):
                        # Ambiguous name (e.g. "Bayz") -> "Did you mean
                        # BAYZ 101 or BAYZ 102?"; otherwise unchanged.
                        clarification_messages.append(
                            ambiguous_project_clarifications.get(
                                index,
                                "Sure! Which Danube project would you like "
                                "the availability report for?",
                            )
                        )

                    elif "currency" in missing:
                        clarification_messages.append(
                            "Which currency would you like the report in? "
                            "For example: AED, USD or INR."
                        )

                    elif "file_format" in missing:
                        clarification_messages.append(
                            "Which format would you prefer for the report: "
                            "PDF or Excel?"
                        )

                    else:
                        clarification_messages.append(
                            "Please clarify the availability "
                            "report details."
                        )

                    continue

                if intent.intent == "bank_details":
                    clarification_messages.append(
                        ambiguous_project_clarifications.get(
                            index,
                            "Could you please tell me the project name "
                            "so I can share the bank details?",
                        )
                    )
                    continue

                if (
                    intent.intent == "inventory"
                    and "inventory_filter_extraction"
                    in intent.missing_fields
                ):
                    clarification_messages.append(
                        "I couldn't reliably apply all your "
                        "inventory search filters. Please try "
                        "rephrasing your request."
                    )
                    continue
                
                elif (
                    intent.intent == "inventory"
                    and intent.inventory_operation
                    == "project_comparison"
                ):
                    clarification_messages.append(
                        comparison_clarifications.get(
                            index,
                            "Please provide two valid Danube "
                            "project names to compare.",
                        )
                    )

                else:
                    if (
                        intent.intent == "sales_offer"
                        and index in sales_offer_project_errors
                    ):
                        continue

                    # A "how to" question about a feature we have no
                    # walkthrough for: not a project question.
                    if intent.intent == "excel_walkthrough":
                        clarification_messages.append(
                            WALKTHROUGH_FALLBACK
                        )
                        continue

                    clarification_messages.append(
                        ambiguous_project_clarifications.get(
                            index,
                            "Could you please provide a little more detail about your project "
                            "so I can help you with the right information?",
                        )
                    )

                continue

            result = await dispatcher.execute(
                intent,
                confirmed_project_name=confirmed_project_names.get(index),
            )
            if (
                intent.intent == "inventory"
                and intent.inventory_operation == "unit_comparison"
                and result.has_data
                and any(
                    block.get("card_type") == "inventory_comparison"
                    for block in result.html_blocks
                )
            ):
                await comparison_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )


            if (
                intent.intent == "download_availability"
                and result.has_data
            ):
                await availability_state.clear(
                    user_id=user_id,
                    session_id=str(session_id),
                )

            elif intent.intent == "download_availability":
                # No report produced: remember the full request so a
                # correction ("I asked for greenz") or another format
                # ("Excel") can reuse the answers already given.
                await availability_state.save(
                    user_id=user_id,
                    session_id=str(session_id),
                    state={
                        "intent": "download_availability",
                        "project_id": intent.project_id,
                        "project_name": intent.project_name,
                        "currency": intent.currency,
                        "file_format": intent.file_format,
                        "listing_availability_filters": (
                            intent.listing_availability_filters
                        ),
                        # Only very short replies may continue it
                        # (see follow-up detection).
                        "after_no_report": True,
                    },
                )

            handler_results.append(result)
            project_handler_results[index] = result

            logger.info(
                "INTENT_EXECUTED | "
                "correlation_id=%s | "
                "intent=%s | "
                "has_data=%s | "
                "html_blocks=%s",
                correlation_id,
                intent.intent,
                result.has_data,
                len(result.html_blocks),
            )


        if project_queue_active and handler_results:
            completed_current_project = any(
                result.generation_context.get("generated") is True
                for result in handler_results
                if result.intent == "sales_offer"
            )
            if not completed_current_project and any(
                intent.intent == "inventory"
                and intent.inventory_operation == "payment_plan"
                for intent in routing_result.intents
            ):
                pending_plans = await load_pending_payment_selection(
                    redis_client=clients.redis,
                    user_id=user_id,
                    session_id=str(session_id),
                )
                completed_current_project = (
                    not pending_plans
                    and any(result.has_data for result in handler_results)
                )
            if completed_current_project:
                if project_queue_position + 1 < len(project_queue_projects):
                    handler_results[-1].messages.append(
                        "Reply 'next' to continue with the next selected project."
                    )
                else:
                    await project_selection_state.clear(
                        user_id=user_id, session_id=str(session_id),
                    )

        # 4A. COMBINE HANDLER RESULTS

        all_html_blocks = []
        all_files = []
        response_messages = list(clarification_messages)
        generation_contexts = []

        for result in handler_results:

            all_html_blocks.extend(
                result.html_blocks
            )

            all_files.extend(
                result.files
            )

            response_messages.extend(
                result.messages
            )

            if result.has_data:
                generation_contexts.append(
                    result.generation_context
                )
                logger.info(
                    "GENERATION_CONTEXT_READY | "
                    "service=%s | operation=%s | match_status=%s",
                    result.generation_context.get("service"),
                    result.generation_context.get("operation"),
                    result.generation_context.get("match_status"),
                )


        # 5. BUILD RESPONSE USING LLM 2

        unit_details_html_only = (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent == "inventory"
            and routing_result.intents[0].inventory_operation
                == "unit_details"
            and len(handler_results) == 1
            and handler_results[0].has_data
            and not clarification_messages
            and any(
                block.get("card_type") == "unit_details"
                for block in all_html_blocks
            )
        )

        project_details_html_only = (
            len(routing_result.intents) == 1
            and len(handler_results) == 1
            and handler_results[0].intent == "project_information"
            and handler_results[0].has_data
            and handler_results[0].generation_context.get("operation")
                == "details"
            and not clarification_messages
            and any(
                block.get("card_type") == "project_details"
                for block in all_html_blocks
            )
        )

        # Specific project facts: the handler's fixed sentence is the
        # answer (no LLM), shown live and saved to history.
        project_fields_only = (
            len(routing_result.intents) == 1
            and len(handler_results) == 1
            and handler_results[0].intent == "project_information"
            and handler_results[0].has_data
            and handler_results[0].generation_context.get("operation")
                == "field"
            and bool(handler_results[0].messages)
            and not clarification_messages
        )

        inventory_html_only = (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent == "inventory"
            and routing_result.intents[0].inventory_operation
                in {"unit_search", "unit_comparison", "project_comparison"}
            and not clarification_messages
            and any(
                block.get("card_type") in {
                    "inventory_listing",
                    "inventory_comparison",
                }
                for block in all_html_blocks
            )
            and all(
                context.get("match_status") not in {
                    "partial",
                    "none",
                    "no_exact_matches",
                }
                for context in generation_contexts
            )
        )

        price_sort_response_only = (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent == "inventory"
            and routing_result.intents[0].inventory_operation
                == "unit_search"
            and (
                sort_only_followup
                or routing_result.intents[0].sort_by
                in {"price_asc", "price_desc"}
            )
        )

        llm2_used = False
        real_llm_streaming = False
        streamed_answer = ""

        availability_success_only = (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent == "download_availability"
            and len(handler_results) == 1
            and handler_results[0].has_data
            and handler_results[0].generation_context.get(
                "report_generated"
            ) is True
            and not clarification_messages
        )

        sales_offer_success_only = (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent == "sales_offer"
            and len(handler_results) == 1
            and handler_results[0].generation_context.get("generated") is True
            and not clarification_messages
        )

        payment_plan_selection_only = (
            len(routing_result.intents) == 1
            and routing_result.intents[0].intent == "inventory"
            and len(handler_results) == 1
            and any(
                block.get("card_type") == "payment_plan_selection"
                for block in handler_results[0].html_blocks
            )
        )

        if payment_plan_selection_only:
            response_text = " ".join(
                handler_results[0].messages
            ).strip()
            followup_chips = []
            real_llm_streaming = False

        elif availability_success_only:
            availability = handler_results[0].generation_context

            project_name = (
                availability.get("project_name")
                or "the selected project"
            )

            currency = (
                availability.get("currency")
                or "AED"
            ).upper()

            exchange_rate_text = availability.get(
                "exchange_rate_text"
            )

            response_text = (
                f"I got the confirmation, I have generated "
                f"the availability for {project_name} in {currency}"
            )

            if exchange_rate_text:
                response_text += (
                    f" (based on {exchange_rate_text})"
                )

            response_text += " as you requested."

            followup_chips = []
            real_llm_streaming = False

        elif sales_offer_success_only:
            offer = handler_results[0].generation_context

            unit_name = (
                offer.get("unit_name") or "the selected unit"
            )
            project_name = offer.get("project_name")
            currency_code = offer.get("currency") or "AED"
            exchange_rate = offer.get("exchange_rate")
            document_names = offer.get("document_names") or []

            response_text = (
                f"I have generated the sales offer for "
                f"unit {unit_name}"
            )

            if project_name:
                response_text += f" in {project_name}"

            response_text += f" in {currency_code}"

            if currency_code != "AED" and exchange_rate is not None:
                response_text += (
                    f" (based on today's conversion rate: "
                    f"AED 1 = {currency_code} {exchange_rate})"
                )

            response_text += ", as requested."

            followup_chips = []
            real_llm_streaming = False

        elif project_details_html_only:
            response_text = ""
            followup_chips = []
            real_llm_streaming = False

        elif unit_details_html_only:
            response_text = ""
            followup_chips = []
            real_llm_streaming = False

        elif project_fields_only:
            response_text = " ".join(
                handler_results[0].messages
            ).strip()
            followup_chips = []
            real_llm_streaming = False
        
        elif price_sort_response_only:

            sort_intent = routing_result.intents[0]

            has_listing = any(
                block.get("card_type") == "inventory_listing"
                for block in all_html_blocks
            )

            if clarification_messages:

                response_text = " ".join(
                    clarification_messages
                ).strip()

            elif has_listing:

                direction = (
                    "highest to lowest"
                    if sort_intent.sort_by == "price_desc"
                    else "lowest to highest"
                )

                response_text = (
                    "Here are the matching units, sorted "
                    f"by price from {direction}."
                )

            elif response_messages:

                response_text = " ".join(
                    response_messages
                ).strip()

            else:

                response_text = (
                    "No matching units were found."
                )

            followup_chips = []
            real_llm_streaming = False


        elif generation_contexts:

            # Preserve the existing single-intent context.
            if len(generation_contexts) == 1:
                generation_context = generation_contexts[0]
            else:
                # Supports multiple successful intents.
                generation_context = {
                    "service": "multi_intent",
                    "results": generation_contexts,
                }

            # LLM 2 still runs for dynamic follow-up chips.
                        # Keep the original approved Excel steps as a safe fallback.
            walkthrough_only = (
                len(routing_result.intents) == 1
                and routing_result.intents[0].intent == "excel_walkthrough"
                and generation_context.get("service") == "excel_walkthrough"
            )

            try:
                
                real_llm_streaming = (
                    is_real_streaming_enabled()
                    and bool(generation_contexts)
                    and not clarification_messages
                )

                if real_llm_streaming:
                    generation_result = None

                    async for event_type, value in (
                        generation_service.generate_stream(
                            message=message,
                            language=routing_result.language,
                            intents=detected_intents,
                            service_results=generation_context,
                            history=history,
                        )
                    ):
                        if event_type == "token":
                            streamed_answer += value

                            yield format_sse(
                                "token",
                                {"text": value},
                            )

                        elif event_type == "result":
                            generation_result = value

                    if generation_result is None:
                        raise ValueError(
                            "Streaming returned no final result"
                        )

                else:
                    generation_result = (
                        await generation_service.generate(
                            message=message,
                            language=routing_result.language,
                            intents=detected_intents,
                            service_results=generation_context,
                            history=history,
                        )
                    )

                llm2_used = True
                followup_chips = generation_result.followups
                
                response_text = (
                    generation_result.response or ""
                ).strip()

            except Exception:
                if not walkthrough_only:
                    raise

                # If partial text is already visible, do not
                # append a completely different fallback answer.
                if streamed_answer:
                    raise

                logger.exception(
                    "WALKTHROUGH_GENERATION_FALLBACK | "
                    "correlation_id=%s",
                    correlation_id,
                )

                response_text = generation_context["approved_steps"]
                followup_chips = []
                real_llm_streaming = False


            # Preserve clarification and other messages.
            if response_messages:
                response_text = " ".join(
                    [response_text, *response_messages]
                ).strip()
            if real_llm_streaming:
                remaining_text = response_text[len(streamed_answer):]

                if not response_text.startswith(streamed_answer):
                    raise ValueError(
                        "Final response differs from streamed response"
                    )

                if remaining_text:
                    yield format_sse(
                        "token",
                        {"text": remaining_text},
                    )
                    streamed_answer += remaining_text

        else:

            if response_messages:
                response_text = " ".join(response_messages)
            else:
                response_text = (
                    "I couldn't find the requested "
                    "information. Please try specifying "
                    "a Danube project and what you need."
                )

            followup_chips = []

        followup_chips = [
            chip
            for chip in (followup_chips or [])
            if chip.strip().casefold().rstrip(".")
            != "download availability for listed units"
        ]
            
        listing_results = [
            result
            for result in handler_results
            if result.has_data
            and any(
                block.get("card_type") == "inventory_listing"
                for block in result.html_blocks
            )
        ]

        if listing_results:

            # A new listing supersedes the previous listing context.
            await availability_state.clear(
                user_id=user_id,
                session_id=listing_state_session_id,
            )

            availability_allowed, _ = (
                DownloadAvailabilityAccessService().check(
                    key_features=key_features,
                )
            )

            if availability_allowed and len(listing_results) == 1:

                listing_context = (
                    listing_results[0].generation_context.get(
                        "listing_availability_context"
                    )
                )

                if listing_context:

                    listing_filters = (
                        listing_context.get("filters") or {}
                    )

                    project_names = listing_filters.get(
                        "projectName",
                        [],
                    )

                    if len(project_names) == 1:

                        # Save the original listing filters.
                        await availability_state.save(
                            user_id=user_id,
                            session_id=listing_state_session_id,
                            state=listing_context,
                        )

                        mandatory_chip = (
                            "Download Availability for listed units"
                        )

                        # Remove duplicate availability chips.
                        existing_chips = [
                            chip
                            for chip in (followup_chips or [])
                            if "download availability"
                            not in chip.casefold()
                        ]

                        # Mandatory first chip + two existing chips.
                        followup_chips = [
                            mandatory_chip,
                            *existing_chips[:2],
                        ]

            elif not availability_allowed:

                followup_chips = [
                    chip
                    for chip in (followup_chips or [])
                    if "download availability"
                    not in chip.casefold()
                ]


        # 5A. PREPARE TEXT FOR DATABASE PERSISTENCE

        display_response_text = response_text.strip()

        if project_details_html_only or unit_details_html_only:
            display_response_text = ""

        # Ensure that the assistant message is never empty.
        elif not display_response_text:
            if all_html_blocks:
                display_response_text = (
                    "I found the requested information. "
                    "You can view the details below."
                )
            else:
                display_response_text = (
                    "I couldn't find the requested information."
                )

        if project_details_html_only or unit_details_html_only:

            if unit_details_html_only:
                persist_response_text = (
                    "Unit details displayed in HTML card."
                )
            else:
                persist_response_text = (
                    "Project details displayed in HTML card."
                )

            response_text = ""
            display_response_text = ""

        else:
            persist_response_text = display_response_text
            response_text = display_response_text

        if real_llm_streaming:
            if not response_text.startswith(streamed_answer):
                raise ValueError(
                    "Final response does not match streamed text"
                )

            remaining_text = response_text[len(streamed_answer):]

            if remaining_text:
                yield format_sse(
                    "token",
                    {"text": remaining_text},
                )

                streamed_answer += remaining_text

        # 6. BUILD FINAL RESPONSE

        final_response = ChatResponse(
            response=display_response_text,
            session_id=session_id,
            correlation_id=correlation_id,
            followups=followup_chips,
            data={
                "files": all_files,
                "classification": (
                    routing_result.model_dump(mode="json")
                ),
            },
        )

        # 7. SAVE TO POSTGRESQL FIRST

        saved_html_blocks = [
            HTMLBlockEvent(
                card_type=block["card_type"],
                html=block["html"],
            ).model_dump(mode="json")
            for block in all_html_blocks
        ]

        project_context_candidate = None

        explicit_project_keys = {
            normalize_project_name(project)
            for project in project_context_decisions.values()
            if project
        }

        # A message mentioning multiple different projects
        # must not arbitrarily replace the active project.
        if (
            not project_context_has_unresolved_explicit
            and len(explicit_project_keys) == 1
        ):
            successful_projects = {}

            for index, project in project_context_decisions.items():
                if index in blocked_intents:
                    continue

                result = project_handler_results.get(index)

                if result is None or not result.has_data:
                    continue

                context = result.generation_context or {}

                if context.get("match_status") in {
                    "partial",
                    "none",
                    "no_exact_matches",
                }:
                    continue

                # A generated report or sales offer must have
                # completed successfully.
                if (
                    routing_result.intents[index].intent
                    == "download_availability"
                    and context.get("report_generated") is not True
                ):
                    continue

                if (
                    routing_result.intents[index].intent
                    == "sales_offer"
                    and context.get("generated") is not True
                ):
                    continue

                successful_projects[
                    normalize_project_name(project)
                ] = project

            if len(successful_projects) == 1:
                project_context_candidate = next(
                    iter(successful_projects.values())
                )

        new_inventory_context = None
        for intent, result in zip(
            [
                intent
                for index, intent in enumerate(routing_result.intents)
                if index not in blocked_intents
            ],
            handler_results,
        ):
            candidate = build_inventory_context(
                intent=intent,
                handler_result=result,
                inventory_snapshot=inventory_snapshot,
            )

            if candidate:
                new_inventory_context = candidate

        eligible_projects = []

        for index, intent in enumerate(routing_result.intents):

            if index in blocked_intents:
                continue

            if intent.requires_clarification:
                continue

            if not intent.project_name:
                continue

            if (
                intent.intent == "inventory"
                and intent.inventory_operation == "project_comparison"
            ):
                continue

            if (
                intent.intent == "project_information"
                and intent.project_operation in {
                    "latest",
                    "list",
                    "location_search",
                    "filter",
                }
            ):
                continue

            if intent.intent not in {
                "marketing",
                "inventory",
                "bank_details",
                "download_availability",
                "project_information",
                "sales_offer",
            }:
                continue

            eligible_projects.append(intent.project_name)

        unique_projects = {}

        for name in eligible_projects:
            unique_projects[
                normalize_project_name(name)
            ] = name

        if len(unique_projects) == 1:
            project_context_candidate = next(
                iter(unique_projects.values())
            )

        response_payload = {
            "version": 1,
            "html_blocks": saved_html_blocks,
            "files": final_response.model_dump(mode="json")["data"]["files"],
            "followups": final_response.model_dump(mode="json")["followups"],
            "inventory_context": new_inventory_context,

        }

        
        latency_ms = int(
            (time.perf_counter() - started_at) * 1000
        )

        project_context_update = None

        if project_context_candidate:
            project_context_update = {
                "active_project": {
                    "name": project_context_candidate,
                    "source": "verified_selection",
                }
            }

        # 8. STREAM GENERATED RESPONSE TEXT

        if not real_llm_streaming and response_text.strip():
            yield format_sse(
                "token",
                {"text": response_text},
            )

        # Persist the completed conversation before sending
        # HTML blocks, followups, final and done events.
        saved_records = await persist_completed_chat(
            clients=clients,
            session_id=session_id,
            user_id=user_id,
            user_message=message,
            assistant_message=persist_response_text,
            intents=detected_intents,
            latency_ms=latency_ms,
            response_payload=response_payload,
            project_context_update=project_context_update,
        )



        # 9. STREAM HTML BLOCKS


        for block in all_html_blocks:

            html_event = HTMLBlockEvent(
                card_type=block["card_type"],
                html=block["html"],
            )

            yield format_sse(
                "html_block",
                html_event.model_dump(mode="json"),
            )

        # 10. FOLLOW-UP CHIPS

    
        yield format_sse(
            "followups",
            {"chips": followup_chips},
        )

        # 11. FINAL RESPONSE EVENT

        final_payload = final_response.model_dump(
            mode="json"
        )
        yield format_sse(
            "final",
            final_payload,
        )

        status = "completed"

        audit_event(
            "CHAT_COMPLETED",
            status="completed",
            latency_ms=round(
                (time.perf_counter() - started_at) * 1000,
                2,
            ),
        )

    except asyncio.CancelledError:
        raise


    except Exception as exc:

        logger.exception(
            "CHAT_PROCESSING_EXCEPTION | correlation_id=%s | session_id=%s",
            correlation_id,
            session_id,
        )

        import traceback

        from app.core.exceptions import AppException

        if isinstance(exc, AppException):
            error_code = exc.error_code
        else:
            error_code = "INTERNAL_SERVER_ERROR"

        audit_event(
            "CHAT_FAILED",
            level="ERROR",
            status="failed",
            error_type=type(exc).__name__,
            latency_ms=round(
                (time.perf_counter() - started_at) * 1000,
                2,
            ),
        )
        if error_code == "INVENTORY_SESSION_INVALID":
            response_code = "SESSION EXPIRED OR INVALID"
            user_message = (
                "We couldn't retrieve the property information "
                "from Danube's service right now. "
                "Please try again later."
            )
            retryable = True

        elif error_code == "INVENTORY_RATE_LIMITED":
            response_code = "INVENTORY_RATE_LIMITED"
            user_message = (
                "The property information service is "
                "currently busy. Please try again shortly."
            )
            retryable = True

        elif error_code in {
            "AUTHENTICATION_ERROR",
            "INVENTORY_ACCESS_ERROR",
        }:
            response_code = "AUTHENTICATION_ERROR"
            user_message = (
                "Your session could not be authenticated "
                "for property information. Please sign in "
                "again or contact support if the issue continues."
            )
            retryable = False

        elif error_code in {
            "INVENTORY_UPSTREAM_ERROR",
            "INVENTORY_RESPONSE_ERROR",
        }:
            response_code = "UPSTREAM_SERVICE_ERROR"
            user_message = (
                "We couldn't retrieve the property information "
                "from Danube's service right now. "
                "Please try again later."
            )
            retryable = True

        elif error_code == "INVENTORY_CONFIGURATION_ERROR":
            response_code = "SERVICE_CONFIGURATION_ERROR"
            user_message = (
                "The property information service is "
                "not configured correctly. Please contact support."
            )
            retryable = False

        else:
            response_code = "INTERNAL_SERVER_ERROR"
            user_message = (
                "An unexpected error occurred while processing "
                "your request. Please try again later."
            )
            retryable = False

        error_response = ErrorResponse(
            error=ErrorDetail(
                code=response_code,
                message=user_message,
                session_id=str(session_id),
                correlation_id=correlation_id,
                retryable=retryable,
            )
        )

        yield format_sse(
            "error",
            error_response.model_dump(mode="json"),
        )

    # 12. DONE EVENT

    yield format_sse(
        "done",
        {
            "status": status,
        },
    )

async def stream_chat_response(
    message: str,
    session_id: uuid.UUID,
    correlation_id: str,
    user_id: str,
    role: str,
    source: str,
    employee_type: str,
    clients: ServiceClients,
    access_token: str,
    walkthrough_engine: WalkthroughEngine,
    key_features: str,
    selected_payment_plan_names: list[str] | None = None,
    selected_payment_plan: str | None = None,
    action: BankAccountSelection | None = None,
):
    started_at = time.perf_counter()

    log_token = log_context.set({
        "correlation_id": correlation_id,
        "session_id": str(session_id),
    })

    middleware_tokens = set_middleware_context(
        user_id=user_id,
        salesforce_token=access_token,
    )

    status = "failed"

    try:
        async for event in _stream_chat_response_impl(
            message=message,
            session_id=session_id,
            correlation_id=correlation_id,
            user_id=user_id,
            role=role,
            source=source,
            employee_type=employee_type,
            clients=clients,
            access_token=access_token,
            walkthrough_engine=walkthrough_engine,
            key_features=key_features,
            selected_payment_plan_names=selected_payment_plan_names,
            selected_payment_plan=selected_payment_plan,
            action=action,
        ):
            if event.startswith("event: done\n"):
                if '"completed"' in event:
                    status = "completed"

            yield event

    except asyncio.CancelledError:
        status = "cancelled"
        raise

    except Exception as exc:
        audit_event(
            "CHAT_STREAM_WRAPPER_FAILED",
            level="ERROR",
            status="failed",
            error_type=type(exc).__name__,
        )
        raise

    finally:
        try:
            audit_event(
                "CHAT_PROCESSING_COMPLETED",
                status=status,
                latency_ms=round(
                    (time.perf_counter() - started_at) * 1000,
                    2,
                ),
            )
        finally:
            reset_middleware_context(middleware_tokens)
            log_context.reset(log_token)