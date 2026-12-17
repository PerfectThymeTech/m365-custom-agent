from typing import Tuple

from app.agents.document import DocumentAgent
from app.copilot.common import process_files, stream_string_in_chunks
from app.copilot.handler_abstract import AbstractHandler
from app.core.settings import settings
from app.files.downloads import FileDownloadError, download_webchat_file
from app.logs import setup_logging
from app.models.agents import UserConversationStoreItem, UserStateStoreItem
from app.models.attachments import DocumentExtractionResults
from microsoft_agents.activity.attachment import Attachment
from microsoft_agents.hosting.core import TurnContext

logger = setup_logging(__name__)


SUPPORTED_CONTENT_TYPES = [
    "application/pdf",
    "application/vnd.ms-excel.sheet.macroenabled.12",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "image/jpg",
    "image/jpeg",
    "image/png",
    "image/bmp",
    "image/tiff",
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


class WebchatHandler(AbstractHandler):
    """
    Handler for Webchat specific message and event handling.
    """

    @staticmethod
    async def handle_commands(
        context: TurnContext,
        user_state_store_item: UserStateStoreItem,
        user_conversation_store_item: UserConversationStoreItem,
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
        user_prompt = context.activity.text if context.activity.text else ""

        match user_prompt.lower().strip():
            case "/restart":
                logger.info(
                    "Restart ('/restart') command detected.",
                    extra={
                        "code": "HANDLE_COMMAND_DETECTED_RESTART",
                        "channel_id": "webchat",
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
                user_state_store_item.suggested_actions = {}
                user_conversation_store_item.conversation_history = []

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
                        "channel_id": "webchat",
                    },
                )

                # Update command variable
                command = False

        return (user_state_store_item, user_conversation_store_item, command)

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
                raise FileDownloadError(
                    f"Unsupported file type. Supported types: {', '.join(SUPPORTED_FILE_TYPES)}."
                )
            return await download_webchat_file(attachment.content_url)

        await process_files(
            context, user_state_store_item, context.activity.attachments or [], download
        )
        return user_state_store_item

    @staticmethod
    async def handle_agent_response(
        context: TurnContext,
        user_state_store_item: UserStateStoreItem,
        user_conversation_store_item: UserConversationStoreItem,
    ) -> Tuple[UserStateStoreItem, UserConversationStoreItem, str]:
        """
        Handle agent response based on user prompt and previous state.

        :param context: The TurnContext object for the current turn.
        :type context: TurnContext
        :param user_state_store_item: The UserStateStoreItem object for the current user.
        :type user_state_store_item: UserStateStoreItem
        :param user_conversation_store_item: The UserConversationStoreItem object for the current user's conversation history.
        :type user_conversation_store_item: UserConversationStoreItem
        :return: The updated UserStateStoreItem object after processing the agent response and the string response.
        :rtype: Tuple[UserStateStoreItem, UserConversationStoreItem, str]
        """
        # Send informative update to user
        context.streaming_response.queue_informative_update(
            "Let me think about that... "
        )

        # Define instructions before creating the agent
        file_names = [
            document.title
            for document in user_state_store_item.document_extraction_results.documents
        ]
        file_names_joined = ", ".join(file_names)
        instructions = (
            settings.INSTRUCTIONS_DOCUMENT_AGENT
            + "\n\n### Files in context\n"
            + "["
            + file_names_joined
            + "]"
        )

        # Create agent
        agent = DocumentAgent(
            api_key=settings.AZURE_OPENAI_API_KEY,
            endpoint=settings.AZURE_OPENAI_ENDPOINT,
            model_name=settings.AZURE_OPENAI_MODEL_NAME,
            agent_name="Document Agent",
            instructions=instructions,
            managed_identity_client_id=settings.MANAGED_IDENTITY_CLIENT_ID,
            reasoning_effort="none",
        )

        # Define user prompt
        user_prompt = context.activity.text if context.activity.text else ""

        # Check for suggested action prompt scenarios
        logger.info(
            "Checking for suggested action prompt scenarios.",
            extra={
                "code": "HANDLE_AGENT_RESPONSE_SUGGESTED_ACTION_PROMPT_CHECK_STARTED",
                "channel_id": "webchat",
            },
        )
        if user_prompt in user_state_store_item.suggested_actions.keys():
            user_prompt = user_state_store_item.suggested_actions[user_prompt]
            logger.info(
                f"User prompt matches a suggested action. Using corresponding prompt.",
                extra={
                    "code": "HANDLE_AGENT_RESPONSE_SUGGESTED_ACTION_PROMPT_MATCHED",
                    "channel_id": "webchat",
                },
            )
        else:
            logger.info(
                f"User prompt does not match any suggested action. Proceeding with default instructions.",
                extra={
                    "code": "HANDLE_AGENT_RESPONSE_SUGGESTED_ACTION_PROMPT_NOT_MATCHED",
                    "channel_id": "webchat",
                },
            )

        # Check for pre-defined prompt scenario
        logger.info(
            "Checking for pre-defined prompt scenario.",
            extra={
                "code": "HANDLE_AGENT_RESPONSE_CHECK_PREDEFINED_PROMPT_SCENARIOS",
                "channel_id": "webchat",
            },
        )
        for scenario in settings.SCENARIO_DEFINITIONS.scenarios:
            if user_prompt == scenario.title:
                user_prompt = scenario.prompt
                logger.info(
                    f"User prompt matches predefined scenario '{scenario.title}'. Using corresponding prompt.",
                    extra={
                        "code": "HANDLE_AGENT_RESPONSE_PREDEFINED_PROMPT_SCENARIO_MATCHED",
                        "channel_id": "webchat",
                        "scenario_title": scenario.title,
                    },
                )
                break

        # Stream agent response
        logger.info(
            "Streaming agent response with document context.",
            extra={
                "code": "HANDLE_AGENT_RESPONSE_STREAMING_STARTED",
                "channel_id": "webchat",
                "file_count": len(file_names),
            },
        )
        response, conversation_history = await agent.stream_response(
            input=user_prompt,
            conversation_history=user_conversation_store_item.conversation_history,
            document_extraction_results=user_state_store_item.document_extraction_results,
            context=context,
        )

        # Update store item
        user_conversation_store_item.conversation_history = conversation_history

        return (user_state_store_item, user_conversation_store_item, response)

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
