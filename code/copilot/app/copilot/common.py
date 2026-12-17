import asyncio
from collections.abc import Awaitable, Callable

from app.agents.actions import SuggestedActionsAgent
from app.copilot.scenarios import ScenarioHandler
from app.core.settings import settings
from app.files.downloads import FileDownloadError
from app.files.extraction import FileExtractionClient
from app.logs import setup_logging
from app.models.agents import SuggestedActionsAgentResponse, UserStateStoreItem
from app.models.attachments import DocumentExtractionResult
from azure.core.exceptions import AzureError
from microsoft_agents.activity.attachment import Attachment
from microsoft_agents.hosting.core import TurnContext

logger = setup_logging(__name__)


def configure_context(context: TurnContext):
    """
    Configure the TurnContext for streaming responses, etc..

    :param context: The TurnContext object for the current turn.
    :type context: TurnContext
    """
    # Configure streaming response
    context.streaming_response.set_feedback_loop(True)
    context.streaming_response.set_generated_by_ai_label(True)


async def end_stream(context: TurnContext) -> None:
    if not context.streaming_response._ended:
        await context.streaming_response.end_stream()


async def process_files(
    context: TurnContext,
    user_state: UserStateStoreItem,
    attachments: list[Attachment],
    download: Callable[[Attachment], Awaitable[bytes]],
) -> None:
    """Only add a file to the conversation after download and analysis succeed."""
    context.streaming_response.queue_informative_update(
        "Let me review file uploads... "
    )
    client = FileExtractionClient(
        api_key=settings.AZURE_CONTENT_UNDERSTANDING_API_KEY,
        endpoint=settings.AZURE_CONTENT_UNDERSTANDING_ENDPOINT,
        managed_identity_client_id=settings.MANAGED_IDENTITY_CLIENT_ID,
    )
    added = []
    for number, attachment in enumerate(attachments, start=1):
        name = attachment.name or f"File {number}"
        await stream_string_in_chunks(context, f"\n\nProcessing file `{name}` ... ")
        try:
            data = await download(attachment)
            await stream_string_in_chunks(context, "\nExtracting text from file ... ")
            extracted = await asyncio.to_thread(client.extract_data, data)
            if not extracted or not (extracted.markdown or "").strip():
                raise FileDownloadError("No readable text was found in this file.")
            cleaned, _ = await client.clean_extracted_data(
                data=extracted,
                keep_paragraphs=False,
                keep_tables=False,
                keep_figures=False,
                keep_hyperlinks=False,
                summarize_tables=False,
                api_key=settings.AZURE_OPENAI_API_KEY,
                endpoint=settings.AZURE_OPENAI_ENDPOINT,
                model_name=settings.AZURE_OPENAI_MODEL_SLM_NAME,
                instructions=settings.INSTRUCTIONS_TABLE_SUMMARY_AGENT,
            )
        except FileDownloadError as error:
            reason = str(error)
        except (AzureError, TimeoutError, ValueError):
            reason = "File analysis failed. Please try again."
        else:
            user_state.document_extraction_results.documents.append(
                DocumentExtractionResult(title=name, data=cleaned)
            )
            user_state.file_uploaded = True
            added.append(f"`{name}`")
            await stream_string_in_chunks(
                context, "\n(100%) File processing completed.\n"
            )
            continue

        logger.warning("File not added: %s", reason, extra={"code": "FILE_NOT_ADDED"})
        await stream_string_in_chunks(context, f"\nFile not added. {reason}\n")

    if added:
        await stream_string_in_chunks(
            context,
            f"\n\nAdded to the context: {', '.join(added)}. Send `/restart` to remove all files.\n\n",
        )
        await ScenarioHandler(scenario_definitions=settings.SCENARIO_DEFINITIONS).send(
            context=context
        )


def get_html_from_attachment(attachments: list[Attachment]) -> str:
    # Initialize variable to hold HTML message
    html_message = ""

    # Iterate through attachments and filter based on content type
    for attachment in attachments or []:
        match attachment.content_type:
            case "text/html":
                if isinstance(attachment.content, str):
                    html_message = attachment.content
                    return html_message
                else:
                    logger.warning(
                        "HTML attachment content is not a string.",
                        extra={"code": "HTML_ATTACHMENT_CONTENT_INVALID"},
                    )

    return html_message


async def get_suggested_actions_from_agent(
    user_input: str, agent_response: str, agent_instructions: str
) -> SuggestedActionsAgentResponse:
    """
    Get suggested actions from the SuggestedActionsAgent.

    :param user_input: The input string to be sent to the agent.
    :type user_input: str
    :param agent_response: The response string from the agent.
    :type agent_response: str
    :param agent_instructions: The instructions string for the agent.
    :type agent_instructions: str
    :return: A list of suggested actions.
    :rtype: list[str]
    """
    logger.info(
        "Generating suggested actions using SuggestedActionsAgent.",
        extra={"code": "SUGGESTED_ACTIONS_GENERATION_STARTED"},
    )

    # Define input for agent
    input = f"""
    # User Input:
    ```
    {user_input}
    ```

    # Agent Response:
    ```
    {agent_response}
    ```

    # Agent Instructions:
    ```
    {agent_instructions}
    ```
    """

    # Initialize SuggestedActionsAgent
    suggested_actions_agent = SuggestedActionsAgent(
        api_key=settings.AZURE_OPENAI_API_KEY,
        endpoint=settings.AZURE_OPENAI_ENDPOINT,
        model_name=settings.AZURE_OPENAI_MODEL_SLM_NAME,
        agent_name="Suggested Actions Agent",
        instructions=settings.INSTRUCTIONS_SUGGESTED_ACTIONS_AGENT,
        managed_identity_client_id=settings.MANAGED_IDENTITY_CLIENT_ID,
        reasoning_effort="low",
        output_guardrails=[],
    )

    # Get suggested actions from agent
    suggested_actions_response = await suggested_actions_agent.get_suggested_actions(
        input=input,
        last_response_id=None,
    )

    logger.info(
        f"Number of suggested actions generated: {len(suggested_actions_response.suggested_actions)}",
        extra={
            "code": "SUGGESTED_ACTIONS_GENERATION_COMPLETED",
            "num_suggested_actions": len(suggested_actions_response.suggested_actions),
        },
    )

    return suggested_actions_response


async def stream_string_in_chunks(context: TurnContext, text: str):
    """
    Stream a string in chunks to the client.

    :param context: The TurnContext object for the current turn.
    :type context: TurnContext
    :param text: The text which must be streamed.
    :type text: str
    """
    if context.streaming_response._ended or context.streaming_response._cancelled:
        logger.warning(
            "Attempted to stream response, but the streaming response has already ended or was cancelled.",
            extra={
                "code": "STREAMING_RESPONSE_ENDED_OR_CANCELLED",
                "streaming_response_ended": context.streaming_response._ended,
                "streaming_response_cancelled": context.streaming_response._cancelled,
            },
        )
        await context.send_activity(text)
    else:
        # Split string into words
        words = text.split(sep=" ")
        for word in words:
            # Stream each word as a chunk
            context.streaming_response.queue_text_chunk(f"{word} ")

            # Simulate delay for streaming effect
            await asyncio.sleep(0.1)
