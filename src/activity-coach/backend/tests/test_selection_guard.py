"""코칭의 확인 질문이 대기 중일 때 방금 받지 않은 후보를 고르는 판단은 실행하지 않고 되묻습니다.

번호 답이 질문의 답인지 후보 선택인지 가를 수 없고, 선택하면 진행 중인 문제가 끊긴다(2026-12-01 사용자 결정).
"""

import asyncio
import copy

import pytest

from app import agent
from app.action_executors import SELECTION_CHECK_TEXT, execute
from scripts.evaluate_agent import OLD_CANDIDATES, SELECTED_ACTIVITY, build_sessions, make_turn
from test_api import app_factory  # noqa: F401


class SelectsSecond:
    """어떤 말에도 2번 후보 선택을 고르는 가짜 모델."""
    configured = True

    async def choose_action(self, text: str, context: dict) -> dict:
        return {"decision": {"action": "select_candidate", "number": 2}, "status": "planned", "llm_calls": 1,
                "usage": {}}


@pytest.fixture
def coach(app_factory):  # noqa: F811
    coach = app_factory().state.coach
    coach.llm = SelectsSecond()
    return coach


def decide_and_run(coach, session: dict, text: str):
    turn = make_turn(coach, session, text)
    action = asyncio.run(agent.decide(coach, turn))
    asyncio.run(execute(coach, turn, action))
    return action, turn


def test_selection_while_a_question_waits_is_asked_back(coach):
    session = build_sessions(coach)["question_pending_candidates"]
    before = copy.deepcopy(session)
    action, turn = decide_and_run(coach, session, "두 번째 거로 할게요")
    assert (action.action, action.kind) == ("ask_user", "answer_or_candidate")
    assert (turn.response["mode"], turn.response["text"]) == ("clarify", SELECTION_CHECK_TEXT)
    assert turn.response["diagnostics"]["agent_guard"] == "select_while_question_pending"
    # 선택한 활동과 대기 질문이 그대로다. 다음 답을 코칭이 이어받는다.
    assert session["selected_activity_id"] == SELECTED_ACTIVITY
    assert session["dialogue"] == before["dialogue"]


def test_candidates_just_shown_are_still_selected(coach):
    session = build_sessions(coach)["candidates"]
    second = session["candidate_ids"][1]
    action, turn = decide_and_run(coach, session, "2번으로 갈게")
    assert action.action == "select_candidate" and session["selected_activity_id"] == second
    assert "agent_guard" not in turn.response["diagnostics"]


def test_selection_goes_through_right_after_the_check(coach):
    session = build_sessions(coach)["question_pending_candidates"]
    session["messages"] = [{"message_id": "u1", "role": "user", "text": "두 번째 거로 할게요"},
                           {"message_id": "a1", "role": "assistant", "text": SELECTION_CHECK_TEXT}]
    action, _ = decide_and_run(coach, session, "샐러드 활동으로 바꿀게요")
    assert action.action == "select_candidate" and session["selected_activity_id"] == OLD_CANDIDATES[1]
