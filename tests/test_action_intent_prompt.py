import pytest

from freefall.brain.prompt import system_prompt


@pytest.mark.parametrize("draw", [True, False])
@pytest.mark.parametrize("space", ["pixels", "norm1000"])
def test_mac_planner_asks_for_missing_intent_before_any_action(space, draw):
    prompt = system_prompt(space=space, platform="macos", app_client=True, draw=draw)
    assert "ask only for the missing detail" in prompt
    assert "before any input" in prompt
    assert "never counts as authorization" in prompt
    assert "do not ask for routine permission" in prompt
    assert "ask only for the missing detail" not in system_prompt(platform="macos", app_client=False)
