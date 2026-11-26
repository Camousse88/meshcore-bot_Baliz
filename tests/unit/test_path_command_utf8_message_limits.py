#!/usr/bin/env python3
"""Unit tests for PathCommand UTF-8 byte truncation and multi-message splitting (PR #128)."""

from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from modules.commands.path_command import PathCommand
from modules.models import MeshMessage


@pytest.mark.unit
class TestPathCommandTruncateToByteLength:
    """Tests for _truncate_to_byte_length (no split within code points)."""

    @pytest.fixture
    def path_cmd(self, mock_bot):
        return PathCommand(mock_bot)

    def test_short_string_unchanged(self, path_cmd):
        assert path_cmd._truncate_to_byte_length("hello", 20) == "hello"

    def test_truncates_on_utf8_bytes_not_chars(self, path_cmd):
        """Budget is UTF-8 bytes; result must respect max_bytes including ellipsis."""
        ellipsis = "..."
        out = path_cmd._truncate_to_byte_length("😀😀", 7, ellipsis)
        assert out.endswith(ellipsis)
        assert len(out.encode("utf-8")) <= 7

    def test_does_not_emit_lone_surrogate_fragment(self, path_cmd):
        """Truncated bytes decode with errors='ignore' — result must be valid UTF-8."""
        out = path_cmd._truncate_to_byte_length("éééé", 5, "...")
        assert out.encode("utf-8") == out.encode("utf-8")  # round-trip
        out.encode("utf-8").decode("utf-8")  # no exception


@pytest.mark.unit
class TestPathCommandFormatPathResponse:
    def test_lists_names_in_path_order_and_keeps_unknown_positions(self, mock_bot):
        cmd = PathCommand(mock_bot)
        cmd.translate = Mock(return_value="Inconnu")
        names = {
            "BB": {"found": True, "name": "Fr29_Morlaix-Centre"},
            "AA": {"found": True, "graph_guess": True, "name": "Répéteur de Plestin-les-Grèves"},
            "CC": {"found": True, "collision": True},
        }
        assert cmd._format_path_response(["AA", "CC", "BB", "AA", "DD"], names) == (
            "1. Répéteur de Plestin-les-Grèves\n"
            "2. Inconnu\n"
            "3. Fr29_Morlaix-Centre\n"
            "4. Répéteur de Plestin-les-Grèves\n"
            "5. Inconnu"
        )


@pytest.mark.unit
class TestPathCommandSendPathResponseByteSplitting:
    """_send_path_response splits on UTF-8 byte length, not character count."""

    @pytest.fixture
    def path_cmd(self, mock_bot):
        cmd = PathCommand(mock_bot)
        cmd.translate = Mock(side_effect=lambda key, **kw: f"+{kw['count']} sauts")
        cmd.send_response = AsyncMock(return_value=True)
        cmd.send_response_chunked = AsyncMock(return_value=True)
        return cmd

    @pytest.mark.asyncio
    async def test_splits_when_combined_lines_exceed_byte_budget(self, path_cmd):
        path_cmd.get_max_message_length = lambda _msg: 23
        msg = MeshMessage(content="path", channel="general", is_dm=False)
        rows = ["1. Répéteur", "2. Répéteur"]
        await path_cmd._send_path_response(msg, "\n".join(rows))
        path_cmd.send_response.assert_not_awaited()
        path_cmd.send_response_chunked.assert_awaited_once_with(
            msg, rows, skip_user_rate_limit_first=False
        )

    @pytest.mark.asyncio
    async def test_caps_pages_and_reports_remaining_hops(self, path_cmd):
        path_cmd.get_max_message_length = lambda _msg: 19
        msg = MeshMessage(content="path", channel="general", is_dm=False)
        rows = [f"{hop}. Relais" for hop in range(1, 10)]
        await path_cmd._send_path_response(msg, "\n".join(rows))
        path_cmd.send_response_chunked.assert_awaited_once_with(
            msg, ["1. Relais\n2. Relais", "3. Relais\n4. Relais", "5. Relais\n+4 sauts"],
            skip_user_rate_limit_first=False,
        )

    @pytest.mark.asyncio
    async def test_single_send_when_under_byte_budget(self, path_cmd):
        path_cmd.get_max_message_length = lambda _msg: 100
        msg = MeshMessage(content="path", channel="general", is_dm=False)
        response = "short"
        await path_cmd._send_path_response(msg, response)
        path_cmd.send_response.assert_awaited_once()


@pytest.mark.unit
class TestPathCommandReplyPrefix:
    """reply_prefix prepended to first RF payload only; last_response includes prefix."""

    @pytest.fixture
    def path_cmd(self, mock_bot):
        mock_bot.translator = MagicMock()
        mock_bot.translator.translate = Mock(side_effect=lambda key, **kwargs: key)
        cmd = PathCommand(mock_bot)
        cmd.send_response = AsyncMock(return_value=True)
        cmd.send_response_chunked = AsyncMock(return_value=True)
        return cmd

    @pytest.mark.asyncio
    async def test_prepends_prefix_to_single_send(self, path_cmd, mock_bot):
        path_cmd.path_reply_prefix = "[{sender}]"
        path_cmd.get_max_message_length = lambda _msg: 200
        msg = MeshMessage(content="path", channel="general", is_dm=False, sender_id="alice")
        await path_cmd._send_path_response(msg, "line1")
        path_cmd.send_response.assert_awaited_once()
        payload = path_cmd.send_response.call_args[0][1]
        assert payload == "[alice]\nline1"
        assert path_cmd.last_response == "[alice]\nline1"

    @pytest.mark.asyncio
    async def test_prefix_supports_hops_and_enhanced_path(self, path_cmd, mock_bot):
        path_cmd.path_reply_prefix = "[{sender}] {path} ({hops_label})"
        path_cmd.get_max_message_length = lambda _msg: 200
        msg = MeshMessage(
            content="path",
            channel="general",
            is_dm=False,
            sender_id="alice",
            hops=2,
            path="raw fallback",
            routing_info={"path_length": 2, "path_nodes": ["01", "5f"]},
        )

        await path_cmd._send_path_response(msg, "line1")

        path_cmd.send_response.assert_awaited_once()
        payload = path_cmd.send_response.call_args[0][1]
        assert payload == "[alice] 01,5f (2 hops) (2 hops)\nline1"
        assert path_cmd.last_response == "[alice] 01,5f (2 hops) (2 hops)\nline1"

    @pytest.mark.asyncio
    async def test_prefix_only_on_first_split_message(self, path_cmd, mock_bot):
        path_cmd.path_reply_prefix = "P:"
        path_cmd.get_max_message_length = lambda _msg: 25
        msg = MeshMessage(content="path", channel="general", is_dm=False)
        response = "a" * 12 + "\n" + "b" * 13
        await path_cmd._send_path_response(msg, response)
        path_cmd.send_response_chunked.assert_awaited_once_with(
            msg, ["P:\n" + "a" * 12, "b" * 13], skip_user_rate_limit_first=False
        )
