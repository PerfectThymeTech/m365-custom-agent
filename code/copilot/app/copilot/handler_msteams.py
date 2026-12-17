from typing import Tuple

from app.agents.document import DocumentAgent
from app.copilot.common import (
    get_html_from_attachment,
    process_files,
    stream_string_in_chunks,
)
from app.copilot.handler_abstract import AbstractHandler
from app.core.settings import settings
from app.files.downloads import FileDownloadError, download_teams_file
from app.logs import setup_logging
from app.models.agents import UserStateStoreItem
from app.models.attachments import AttachmentContent, DocumentExtractionResults
from microsoft_agents.activity.attachment import Attachment
from microsoft_agents.hosting.core import TurnContext
from pydantic import ValidationError

logger = setup_logging(__name__)


SUPPORTED_CONTENT_TYPES = [
    "application/vnd.microsoft.teams.file.download.info",
]
SUPPORTED_FILE_TYPES = [
    "pdf",
    "xlsx",
    "pptx",
    "docx",
    "png",
    "jpg",
    "jpeg",
    "bmp",
    "tiff",
]
IGNORED_CONTENT_TYPES = [
    "text/html",
]


class MSTeamsHandler(AbstractHandler):
    """
    Handler for Microsoft Teams specific message and event handling.
    """

    @staticmethod
    async def handle_commands(
        context: TurnContext, user_state_store_item: UserStateStoreItem
    ):
        """
        Handle default commands.

        :param context: The TurnContext object for the current turn.
        :type context: TurnContext
        :param user_state_store_item: The UserStateStoreItem object for the current user.
        :type user_state_store_item: UserStateStoreItem
        :return: The updated UserStateStoreItem object after processing the agent response and a string specifying whether a pre-defined command was processed.
        :rtype: Tuple[UserStateStoreItem, bool]
        """
        # Define variable
        command = False

        # Define user prompt
        user_prompt = (
            context.activity.text
            if context.activity.text
            else get_html_from_attachment(attachments=context.activity.attachments)
        )

        match user_prompt.lower().strip():
            case "/restart":
                logger.info(
                    "Restart ('/restart') command detected.",
                    extra={
                        "code": "HANDLE_COMMAND_DETECTED_RESTART",
                        "channel_id": "msteams",
                    },
                )

                # Send informative update to user
                context.streaming_response.queue_informative_update(
                    "Restarting conversation and resetting context... "
                )

                # Reset user state
                user_state_store_item.file_uploaded = False
                user_state_store_item.document_extraction_results = (
                    DocumentExtractionResults()
                )
                user_state_store_item.last_response_id = None
                user_state_store_item.suggested_actions = {}

                # Update user that we have
                await stream_string_in_chunks(
                    context=context,
                    text=f"Your conversation has been reset. You can start fresh now! Please upload a new file when you are ready to reason over the file. Supported file types are: {', '.join(SUPPORTED_FILE_TYPES)}. ",
                )

                # Update command variable
                command = True
            case _:
                logger.info(
                    "No command detected.",
                    extra={
                        "code": "HANDLE_COMMAND_DETECTED_NONE",
                        "channel_id": "msteams",
                    },
                )

                # Update command variable
                command = False

        return (user_state_store_item, command)

    @staticmethod
    async def handle_attachments(
        context: TurnContext, user_state_store_item: UserStateStoreItem
    ) -> UserStateStoreItem:
        """
        Handle attachments in the TurnContext for document processing.

        :param context: The TurnContext object for the current turn.
        :type context: TurnContext
        :param user_state_store_item: The UserStateStoreItem object for the current user.
        :type user_state_store_item: UserStateStoreItem
        :return: The updated UserStateStoreItem object after processing attachments.
        :rtype: UserStateStoreItem
        """

        async def download(attachment: Attachment) -> bytes:
            if attachment.content_type not in SUPPORTED_CONTENT_TYPES:
                raise FileDownloadError("Unsupported attachment type.")
            try:
                content = AttachmentContent.model_validate(attachment.content)
            except ValidationError:
                raise FileDownloadError(
                    "Incomplete Teams file information. Please attach the file again."
                ) from None
            if content.file_type.lower() not in SUPPORTED_FILE_TYPES:
                raise FileDownloadError(
                    f"Unsupported file type. Supported types: {', '.join(SUPPORTED_FILE_TYPES)}."
                )
            return await download_teams_file(content, context.activity.channel_data)

        files = [
            attachment
            for attachment in context.activity.attachments or []
            if attachment.content_type not in IGNORED_CONTENT_TYPES
        ]
        if files:
            await process_files(context, user_state_store_item, files, download)
        return user_state_store_item

    @staticmethod
    async def handle_agent_response(
        context: TurnContext, user_state_store_item: UserStateStoreItem
    ) -> Tuple[UserStateStoreItem, str]:
        """
        Handle agent response based on user prompt and previous state.

        :param context: The TurnContext object for the current turn.
        :type context: TurnContext
        :param user_state_store_item: The UserStateStoreItem object for the current user.
        :type user_state_store_item: UserStateStoreItem
        :return: The updated UserStateStoreItem object after processing the agent response and the string response.
        :rtype: Tuple[UserStateStoreItem, string]
        """
        # Send informative update to user
        context.streaming_response.queue_informative_update(
            "Let me think about that... "
        )

        # Define instructions before creating the agent
        instructions = (
            settings.INSTRUCTIONS_DOCUMENT_AGENT
            + "\n\n"
            + user_state_store_item.document_extraction_results.model_dump_json(
                indent=None
            )
        )

        # Create agent
        agent = DocumentAgent(
            api_key=settings.AZURE_OPENAI_API_KEY,
            endpoint=settings.AZURE_OPENAI_ENDPOINT,
            model_name=settings.AZURE_OPENAI_MODEL_NAME,
            agent_name="Document Reasoning Agent",
            instructions=instructions,
            output_guardrails=[],
            managed_identity_client_id=settings.MANAGED_IDENTITY_CLIENT_ID,
            reasoning_effort="none",
        )

        # Define user prompt
        user_prompt = (
            context.activity.text
            if context.activity.text
            else get_html_from_attachment(attachments=context.activity.attachments)
        )

        # Check for suggested action prompt scenarios
        logger.info(
            "Checking for suggested action prompt scenarios.",
            extra={
                "code": "HANDLE_AGENT_RESPONSE_SUGGESTED_ACTION_PROMPT_CHECK_STARTED",
                "channel_id": "msteams",
            },
        )
        if user_prompt in user_state_store_item.suggested_actions.keys():
            user_prompt = user_state_store_item.suggested_actions[user_prompt]
            logger.info(
                f"User prompt matches a suggested action. Using corresponding prompt.",
                extra={
                    "code": "HANDLE_AGENT_RESPONSE_SUGGESTED_ACTION_PROMPT_MATCHED",
                    "channel_id": "msteams",
                },
            )
        else:
            logger.info(
                f"User prompt does not match any suggested action. Proceeding with default instructions.",
                extra={
                    "code": "HANDLE_AGENT_RESPONSE_SUGGESTED_ACTION_PROMPT_NOT_MATCHED",
                    "channel_id": "msteams",
                },
            )

        # Check for pre-defined prompt scenario
        logger.info(
            "Checking for pre-defined prompt scenario.",
            extra={
                "code": "HANDLE_AGENT_RESPONSE_CHECK_PREDEFINED_PROMPT_SCENARIOS",
                "channel_id": "msteams",
            },
        )
        for scenario in settings.SCENARIO_DEFINITIONS.scenarios:
            if user_prompt == scenario.title:
                user_prompt = scenario.prompt
                logger.info(
                    f"User prompt matches predefined scenario '{scenario.title}'. Using corresponding prompt.",
                    extra={
                        "code": "HANDLE_AGENT_RESPONSE_PREDEFINED_PROMPT_SCENARIO_MATCHED",
                        "channel_id": "msteams",
                        "scenario_title": scenario.title,
                    },
                )
                break

        # Stream agent response
        logger.info(
            f"Streaming agent response with previous response id '{user_state_store_item.last_response_id}'.",
            extra={
                "code": "HANDLE_AGENT_RESPONSE_STREAMING_STARTED",
                "channel_id": "msteams",
            },
        )
        last_response_id, response = await agent.stream_response(
            input=user_prompt,
            last_response_id=user_state_store_item.last_response_id,
            context=context,
        )

        # Update store item
        user_state_store_item.last_response_id = last_response_id

        return user_state_store_item, response

    @staticmethod
    async def handle_default_response(context: TurnContext) -> None:
        """
        Handle default response when no file has been uploaded.

        :param context: The TurnContext object for the current turn.
        :type context: TurnContext
        :return: None
        :rtype: None
        """
        await stream_string_in_chunks(
            context, "Please upload a PDF file before we proceed. \n\n"
        )
