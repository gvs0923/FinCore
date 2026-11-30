import json

import pytest

from app.explain import RiskExplainer, RiskExplainRequest, _validate
from app.llm import LlmUnavailable

from conftest import FakeLlm, run


def req(fired=("high_amount", "card_velocity"), decision="BLOCK", score=75, **kw) -> RiskExplainRequest:
    return RiskExplainRequest(decision=decision, score=score, fired_rules=list(fired),
                              signals={"amountMinor": 1500000, "cardHits": 4}, **kw)


def good_llm_json(fired=("high_amount", "card_velocity"), decision="BLOCK") -> str:
    return json.dumps({
        "summary": f"Decision {decision}: `high_amount` and `card_velocity` fired on this payment.",
        "citedRules": list(fired),
    })


class TestValidate:
    def test_accepts_exact_fired_rule_citations(self):
        out = _validate(req(), good_llm_json(), "fake-llm")
        assert out.generator == "fake-llm"
        assert out.cited_rules == ["card_velocity", "high_amount"]  # sorted

    def test_rejects_missing_citation(self):
        raw = json.dumps({"summary": "Decision BLOCK: `high_amount` fired.",
                          "citedRules": ["high_amount"]})
        with pytest.raises(ValueError, match="citations_do_not_match_fired_rules"):
            _validate(req(), raw, "fake-llm")

    def test_rejects_citation_of_unfired_rule(self):
        raw = json.dumps({"summary": "Decision BLOCK: `high_amount` and `card_velocity` fired.",
                          "citedRules": ["high_amount", "card_velocity", "ip_velocity"]})
        with pytest.raises(ValueError, match="citations_do_not_match_fired_rules"):
            _validate(req(), raw, "fake-llm")

    def test_rejects_summary_naming_a_rule_that_did_not_fire(self):
        # citedRules matches, but the prose still names ip_velocity.
        raw = json.dumps({"summary": "Decision BLOCK: `high_amount` and `card_velocity` fired; "
                                     "`ip_velocity` did not matter.",
                          "citedRules": ["high_amount", "card_velocity"]})
        with pytest.raises(ValueError, match="mentions_unfired_rule"):
            _validate(req(), raw, "fake-llm")

    def test_rejects_wrong_decision_word(self):
        with pytest.raises(ValueError, match="wrong_or_missing_decision"):
            _validate(req(decision="BLOCK"), good_llm_json(decision="REVIEW"), "fake-llm")

    def test_rejects_missing_decision_word(self):
        raw = json.dumps({"summary": "`high_amount` and `card_velocity` fired.",
                          "citedRules": ["high_amount", "card_velocity"]})
        with pytest.raises(ValueError, match="wrong_or_missing_decision"):
            _validate(req(), raw, "fake-llm")

    def test_rejects_non_json(self):
        with pytest.raises(ValueError, match="not_json"):
            _validate(req(), "sure, here is the explanation...", "fake-llm")

    def test_rejects_empty_and_oversized_summary(self):
        for bad_summary in ("   ", "x" * 1201):
            raw = json.dumps({"summary": bad_summary, "citedRules": ["high_amount", "card_velocity"]})
            with pytest.raises(ValueError, match="bad_summary"):
                _validate(req(), raw, "fake-llm")

    def test_accepts_empty_fired_rules(self):
        r = req(fired=(), decision="ALLOW", score=5)
        raw = json.dumps({"summary": "Decision ALLOW: no rules fired.", "citedRules": []})
        out = _validate(r, raw, "fake-llm")
        assert out.cited_rules == []


class TestExplainer:
    def test_template_fallback_when_no_llm_configured(self, disabled_llm):
        out = run(RiskExplainer(disabled_llm).explain(req()))
        assert out.generator == "template"
        assert out.fallback_reason == "llm_not_configured"
        assert out.cited_rules == ["high_amount", "card_velocity"]
        assert "BLOCK" in out.summary
        assert "`high_amount`" in out.summary and "`card_velocity`" in out.summary
        assert "ip_velocity" not in out.summary

    def test_llm_answer_used_when_valid(self):
        llm = FakeLlm(completions=[good_llm_json()])
        out = run(RiskExplainer(llm).explain(req()))
        assert out.generator == "fake-llm"
        assert out.fallback_reason is None
        assert "Decision BLOCK" in out.summary
        # The prompt carries facts only: no identifiers, and rules are named by id.
        prompt = llm.calls[0][1]["content"]
        assert "high_amount" in prompt and "1500000" in prompt

    def test_invalid_llm_answer_falls_back_with_reason(self):
        llm = FakeLlm(completions=[json.dumps({"summary": "Decision REVIEW ...",
                                               "citedRules": ["high_amount", "card_velocity"]})])
        out = run(RiskExplainer(llm).explain(req(decision="BLOCK")))
        assert out.generator == "template"
        assert out.fallback_reason.startswith("rejected:")
        assert "BLOCK" in out.summary

    def test_llm_unavailable_falls_back(self):
        llm = FakeLlm(completions=[LlmUnavailable("timeout")])
        out = run(RiskExplainer(llm).explain(req()))
        assert out.generator == "template"
        assert out.fallback_reason == "llm_timeout"

    def test_identical_request_is_cached(self):
        llm = FakeLlm(completions=[good_llm_json()])
        explainer = RiskExplainer(llm)
        first = run(explainer.explain(req()))
        second = run(explainer.explain(req()))
        assert second == first
        assert len(llm.calls) == 1
