from typing import Any

import app.copilot.activities_default as activities_default  # noqa: F401
import app.copilot.activities_msteams as activities_msteams  # noqa: F401
import app.copilot.activities_webchat as activities_webchat  # noqa: F401
from app.copilot.activity_shape import activity_shape
from app.copilot.copilot import copilot_apps
from app.core.globals import BACKGROUND_TASKS_DICT
from app.logs import setup_logging
from fastapi import APIRouter, BackgroundTasks, Request
from microsoft_agents.hosting.fastapi import start_agent_process

logger = setup_logging(__name__)

router = APIRouter()


@router.post(
    "/message",
    response_model=Any,
    name="message",
)
async def post_message(request: Request, background_tasks: BackgroundTasks) -> Any:
    """
    Pass an incoming activity to the channel's agent.
    """
    logger.info(f"Received message", extra={"code": "MESSAGE_ENDPOINT_TRIGGERED"})

    # Get payload
    payload = await request.json()

    # Get properties from payload
    activity_id = payload.get("id", id(request))
    channel_id = payload.get("channelId")
    if (
        channel_id in ("msteams", "msteams:COPILOT")
        and payload.get("type") == "message"
    ):
        logger.info(
            "Incoming Teams or Copilot message shape.",
            extra={"code": "COPILOT_MESSAGE_SHAPE", **activity_shape(payload)},
        )

    # Add background tasks to global dict
    BACKGROUND_TASKS_DICT[activity_id] = background_tasks

    # Start agent process
    result = await start_agent_process(
        request=request,
        agent_application=copilot_apps[channel_id],
        adapter=copilot_apps[channel_id].adapter,
    )

    # Remove background tasks from global dict
    _ = BACKGROUND_TASKS_DICT.pop(activity_id, None)

    return result
