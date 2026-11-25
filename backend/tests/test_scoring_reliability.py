"""风险评分可靠性回归测试: 规则主导, LLM 不得抬高分数或决定等级."""

from __future__ import annotations

import asyncio
import json

from app.agent.base import BaseAgent
from app.agent.state import AgentState, ExtractedClause
from app.agent.sub_agents.reviewer_agent import ReviewerAgent
from app.models.analysis import RiskCategory, RiskLevel
from app.skills.risk_scoring import calculate_safety_score, level_from_score


def test_score_and_level_always_consistent() -> None:
    assert calculate_safety_score([]) == 100
    assert calculate_safety_score(["non_compete", "probation_salary"]) == 75
    assert level_from_score(30) == "high"
    assert level_from_score(45) == "medium"
    assert level_from_score(75) == "low"
    assert level_from_score(100) == "safe"
    for score in range(101):
        assert level_from_score(score) in {"high", "medium", "low", "safe"}


def test_llm_self_score_ignored_and_high_risk_capped(monkeypatch) -> None:
    async def fake_invoke(self, user_message, **kwargs) -> str:
        return json.dumps(
            {
                "risks": [
                    {
                        "category": "non_compete",
                        "level": "high",
                        "title": "竞业补偿过低",
                        "original_clause": "离职后两年不得从事竞争业务。",
                        "explanation": "补偿约定不足。",
                        "legal_basis": "",
                        "score": 10,
                    }
                ],
                "overall_score": 95,
                "overall_level": "safe",
                "summary": "模型自评分不可信。",
            }
        )

    monkeypatch.setattr(BaseAgent, "invoke_llm", fake_invoke)

    state = AgentState(contract_id="test", raw_text="离职后两年不得从事竞争业务。")
    state.extracted_clauses = [
        ExtractedClause(
            clause_index=1,
            title="竞业限制",
            content="离职后两年不得从事竞争业务。",
            category=RiskCategory.NON_COMPETE,
        )
    ]

    result = asyncio.run(ReviewerAgent().run(state))

    assert result.overall_score == 50
    assert result.overall_level == RiskLevel.MEDIUM
    assert any("模型自评分" in issue for issue in result.quality_issues)
