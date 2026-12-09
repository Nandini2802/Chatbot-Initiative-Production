
import json
from typing import Any

from app.schemas.streaming import FollowupsEvent


HIGHLIGHTED_FOLLOWUP_CHIPS = {
    "download availability for listed units",
}


def build_followups_payload(
    chips: list[str],
) -> dict[str, Any]:

    highlighted_chips = [
        chip
        for chip in chips
        if chip.strip().casefold().rstrip(".")
        in HIGHLIGHTED_FOLLOWUP_CHIPS
    ]

    return FollowupsEvent(
        chips=chips,
        highlighted_chips=highlighted_chips,
    ).model_dump(mode="json")


def format_sse(event: str, data: Any) -> str:

    # Add highlighting metadata to follow-up events.
    if event == "followups" and isinstance(data, dict):

        data = {
            **data,
            **build_followups_payload(
                data.get("chips", [])
            ),
        }

    # Keep the final response consistent with the
    # followups SSE event.
    elif event == "final" and isinstance(data, dict):

        followups = data.get("followups", [])

        if isinstance(followups, list):

            data = {
                **data,
                "followups": build_followups_payload(
                    followups
                ),
            }

        elif isinstance(followups, dict):

            data = {
                **data,
                "followups": {
                    **followups,
                    **build_followups_payload(
                        followups.get("chips", [])
                    ),
                },
            }

    return (
        f"event: {event}\n"
        f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
    )


def session_event(data: dict) -> str:
    return format_sse("session", data)


def token_event(text: str) -> str:
    return format_sse("token", {"text": text})


def final_event(data: dict) -> str:
    return format_sse("final", data)


def error_event(code: str, message: str) -> str:
    return format_sse(
        "error",
        {"code": code, "message": message},
    )


def done_event() -> str:
    return format_sse(
        "done",
        {"status": "completed"},
    )
