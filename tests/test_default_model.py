from selkie.llm import client


def test_default_anthropic_model_is_not_retired():
    assert client._DEFAULT_MODELS["anthropic"] != "claude-sonnet-4-20250514"
