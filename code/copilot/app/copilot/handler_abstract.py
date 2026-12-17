from abc import ABC, abstractmethod
from typing import Tuple

from agents.exceptions import ModelBehaviorError
from app.copilot.common import stream_string_in_chunks
from app.logs import setup_logging
from app.models.agents import UserConversationStoreItem, UserStateStoreItem
from microsoft_agents.hosting.core import TurnContext
from openai import APIError

logger = setup_logging(__name__)


class AbstractHandler(ABC):
    """
    Abstract base class for handling different types of messages and events.
    """

    @staticmethod
    @abstractmethod
    async def handle_attachments(
        context: TurnContext, user_state_store_item: UserStateStoreItem
    ) -> UserStateStoreItem:
        pass

    @staticmethod
    @abstractmethod
    async def handle_agent_response(
        context: TurnContext,
        user_state_store_item: UserStateStoreItem,
        user_conversation_store_item: UserConversationStoreItem,
    ) -> Tuple[UserStateStoreItem, UserConversationStoreItem, str]:
        pass

    @staticmethod
    async def handle_default_response(context: TurnContext) -> UserStateStoreItem:
        """
        Handle default response when no file has been uploaded.

        :param context: The TurnContext object for the current turn.
        :type context: TurnContext
        :return: None
        :rtype: None
        """
        await stream_string_in_chunks(
            context, "Please upload a PDF file before we proceed."
        )

    @staticmethod
    async def handle_error_response(context: TurnContext, error: Exception) -> None:
        """
        Handle error response when an exception occurs.

        :param context: The TurnContext object for the current turn.
        :type context: TurnContext
        :param error: The Exception object representing the error that occurred.
        :type error: Exception
        :return: None
        :rtype: None
        """
        logger.error(
            "Agent request failed.",
            extra={"code": "HANDLE_ERROR_RESPONSE", "error_type": type(error).__name__},
        )
        if isinstance(error, APIError) and error.code == "string_above_max_length":
            message = "The document is too large for me to process. Please restart the conversation by sending `/restart` to me."
        elif isinstance(error, ModelBehaviorError):
            message = "I couldn't process your request. Please resend your question."
        else:
            message = "I couldn't process your request. Please try again later. If the issue persists, send `/restart` and reupload the document."
        await stream_string_in_chunks(context, message)

    @staticmethod
    @abstractmethod
    async def handle_commands(
        context: TurnContext,
        user_state_store_item: UserStateStoreItem,
        user_conversation_store_item: UserConversationStoreItem,
    ) -> Tuple[UserStateStoreItem, UserConversationStoreItem, bool]:
        pass
