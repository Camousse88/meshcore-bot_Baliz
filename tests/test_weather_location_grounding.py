"""Weather prose must keep the place returned by the weather capability."""

import json
from unittest.mock import AsyncMock

import pytest

from modules.assistant.catalog import parse_plan
from modules.assistant.dispatcher import AssistantDispatcher
from tests.conftest import mock_message
from tests.test_assistant_integration import setup_bot


def forecast_plan(question, location="", period="today"):
    return parse_plan(json.dumps({
        "route": "weather",
        "operation": "forecast",
        "args": {"location": location, "period": period},
    }), question, {"weather"})


async def weather_reply(bot, place, source, rendered, *, default=False, classifier_location=None):
    commands, _ = setup_bot(bot)
    bot.config.set("Weather", "default_city", "Bretagne")
    bot.config.set("Weather", "default_location_label", "En Bretagne")
    captured = []

    async def execute(message):
        captured.append(message.content)
        await commands["wx"].send_response(message, source)
        return True

    commands["wx"].execute = AsyncMock(side_effect=execute)
    commands["llm"].service.rephrase_tool_result = AsyncMock(return_value=rendered)
    question = "météo" if default else f"meteo {place}"
    location = classifier_location if classifier_location is not None else place
    plan = forecast_plan(question, location)
    dispatcher = commands["ask"].dispatcher
    result = await dispatcher._weather_tool(
        question, mock_message(content=question), plan.args
    )
    return result, captured, commands["llm"].service.rephrase_tool_result.await_args


@pytest.mark.asyncio
@pytest.mark.parametrize("place", ["Combrit", "Quimper", "Saint-Brieuc", "L'Haÿ-les-Roses"])
async def test_rejects_brest_replacing_the_provider_city(command_mock_bot, place):
    answer, called, prompt = await weather_reply(
        command_mock_bot,
        place,
        f"{place}, FR: Aujourd'hui: Couvert 13°C H:13°C L:6°C N19G31 69%RH",
        "À Brest aujourd'hui : ciel couvert, 13°C, de 6 à 13°C.",
    )
    assert called == ["wx " + place]
    assert place in answer
    assert "Brest" not in answer
    assert "Brest" not in prompt.kwargs["context"]


@pytest.mark.asyncio
async def test_short_weather_request_keeps_plestin_when_classifier_omits_it(command_mock_bot):
    answer, called, _ = await weather_reply(
        command_mock_bot,
        "plestin",
        "Plestin-les-Grèves, FR: Aujourd'hui: Couvert 13°C",
        None,
        classifier_location="",
    )
    assert called == ["wx plestin"]
    assert answer.startswith("Plestin-les-Grèves")


@pytest.mark.parametrize(("question", "period", "location"), [
    ("Quelle météo demain à Plestin-les-Grèves ?", "tomorrow", "Plestin-les-Grèves"),
    ("météo Saint-Brieuc ce soir s’il te plaît", "today", "Saint-Brieuc"),
    ("weather in London today?", "today", "London"),
    ("météo de demain", "tomorrow", ""),
    ("météo ici ce soir", "today", ""),
])
def test_short_forecast_recovery_preserves_place_and_period(question, period, location):
    assert forecast_plan(question, period=period).args == {"location": location, "period": period}


@pytest.mark.asyncio
async def test_baliz_short_forecast_keeps_plestin_without_model(command_mock_bot):
    commands, sent = setup_bot(command_mock_bot)
    router = commands['ask'].dispatcher.semantic_router
    router.enabled = False
    rephrase = commands['llm'].service.rephrase_tool_result = AsyncMock()

    async def execute(message):
        assert message.content == 'wx plestin les greves'
        await commands['wx'].send_response(message, "Plestin-les-Grèves, FR: Aujourd'hui: Couvert 10°C H:11°C L:6°C")

    commands['wx'].execute = AsyncMock(side_effect=execute)
    assert await commands['ask'].execute(mock_message(content='Baliz meteo plestin les greves'))
    assert len(sent) == 1 and sent[0][1].startswith('Plestin-les-Grèves')
    rephrase.assert_not_called()


@pytest.mark.asyncio
async def test_accepts_correct_city_in_a_natural_sentence(command_mock_bot):
    prose = "Aujourd'hui à Combrit, ciel couvert, 13°C, de 6 à 13°C."
    answer, _, _ = await weather_reply(
        command_mock_bot, "Combrit", "Combrit, FR: Aujourd'hui: Couvert 13°C H:13°C L:6°C", prose
    )
    assert answer == prose


@pytest.mark.asyncio
async def test_does_not_accept_city_only_in_the_body_after_a_wrong_heading(command_mock_bot):
    answer, _, _ = await weather_reply(
        command_mock_bot,
        "Combrit",
        "Combrit, FR: Aujourd'hui: Couvert 13°C",
        "À Brest aujourd'hui : ciel couvert comme à Combrit, 13°C.",
    )
    assert "Combrit" in answer and "Brest" not in answer


@pytest.mark.asyncio
async def test_missing_location_in_prose_falls_back_to_labelled_source(command_mock_bot):
    answer, _, _ = await weather_reply(
        command_mock_bot, "Combrit", "Combrit, FR: Aujourd'hui: Couvert 13°C", "Ciel couvert, 13°C."
    )
    assert answer.startswith("Combrit")


@pytest.mark.asyncio
async def test_region_default_is_not_replaced_with_a_city(command_mock_bot):
    answer, called, _ = await weather_reply(
        command_mock_bot,
        "",
        "Merléac, FR: Aujourd'hui: Couvert 13°C",
        "À Brest aujourd'hui : ciel couvert, 13°C.",
        default=True,
    )
    assert called == ["wx Bretagne"]
    assert answer.startswith("En Bretagne")
    assert "Brest" not in answer and "Merléac" not in answer


@pytest.mark.asyncio
async def test_correct_region_default_remains_natural(command_mock_bot):
    answer, _, _ = await weather_reply(
        command_mock_bot,
        "",
        "Merléac, FR: Aujourd'hui: Couvert 13°C",
        "En Bretagne aujourd'hui : ciel couvert, 13°C.",
        default=True,
    )
    assert answer == "En Bretagne aujourd'hui : ciel couvert, 13°C."


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Combrit, FR: Aujourd'hui: Couvert 13°C", "Combrit"),
        ("Brest demain : 16°C", "Brest"),
        ("Saint-Brieuc, FR: Demain: Couvert", "Saint-Brieuc"),
        ("En Bretagne: Aujourd'hui: Couvert", "En Bretagne"),
        ("Aujourd'hui: Couvert 13°C", ""),
        ("Demain: Couvert 13°C", ""),
        ("Aucune prévision disponible.", ""),
    ],
)
def test_source_location_is_metadata_not_an_example(source, expected):
    assert AssistantDispatcher._weather_source_location(source) == expected
