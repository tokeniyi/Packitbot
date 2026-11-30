"""Regression tests for feedback comment length validation."""

from unittest.mock import AsyncMock, MagicMock

from bot.core.constants.limits import MAX_FEEDBACK_COMMENT_LENGTH
from bot.student.handlers.feedback import process_feedback_comment_message


async def test_feedback_comment_over_limit_is_rejected_without_clearing_state():
    message = MagicMock()
    message.text = "x" * (MAX_FEEDBACK_COMMENT_LENGTH + 1)
    message.answer = AsyncMock()
    state = AsyncMock()

    await process_feedback_comment_message(message, state, session=None)

    message.answer.assert_awaited_once()
    assert str(MAX_FEEDBACK_COMMENT_LENGTH) in message.answer.call_args.args[0]
    state.clear.assert_not_awaited()
    state.get_data.assert_not_awaited()
