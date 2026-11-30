"""Pins the wire contract against the Java side (checkout-bff AiViews, risk-service ScoreRequest).

Every model forbids unknown fields, so a rename on either side must fail loudly here
rather than surface as a generic "AI service unavailable" 502 in the BFF.
"""

import pytest
from pydantic import ValidationError

from app.copilot import CopilotRequest, Record
from app.explain import RiskExplainRequest, RiskExplanation
from app.recon import AnomalySummary, ReconAggregates, ReconDelta
from app.scoring.model import ScoreRequest, ScoreResponse


def wire_names(model) -> set[str]:
    return {f.alias for f in model.model_fields.values()}


class TestExplainContract:
    # Mirrors AiViews.ExplainRequest.
    JAVA_PAYLOAD = {
        "decision": "BLOCK", "score": 75,
        "firedRules": ["high_amount", "card_velocity"],
        "signals": {"amountMinor": 1500000},
        "mlProbability": 0.91, "mlModelVersion": "risk_model_v1",
    }

    def test_wire_field_names(self):
        assert wire_names(RiskExplainRequest) == {
            "decision", "score", "firedRules", "signals", "mlProbability", "mlModelVersion"}

    def test_java_payload_accepted(self):
        req = RiskExplainRequest.model_validate(self.JAVA_PAYLOAD)
        assert req.fired_rules == ["high_amount", "card_velocity"]
        assert req.ml_probability == 0.91

    def test_ml_fields_optional(self):
        req = RiskExplainRequest.model_validate(
            {k: v for k, v in self.JAVA_PAYLOAD.items() if not k.startswith("ml")})
        assert req.ml_probability is None and req.ml_model_version is None

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            RiskExplainRequest.model_validate({**self.JAVA_PAYLOAD, "fired_rules_extra": []})

    def test_response_serializes_camel_case(self):
        out = RiskExplanation(summary="s", cited_rules=["a"], generator="g", fallback_reason="r")
        assert out.model_dump(by_alias=True) == {
            "summary": "s", "citedRules": ["a"], "generator": "g", "fallbackReason": "r"}


class TestReconContract:
    # Mirrors AiViews.ReconAggregates / ReconDelta.
    JAVA_PAYLOAD = {
        "runId": "r1", "batchId": "b1", "reportRef": "report.csv", "currency": "USD",
        "itemCount": 10, "matched": 8, "mismatched": 1, "missingInternal": 1,
        "missingExternal": 0, "amountOnlyMismatches": 1, "feeOnlyMismatches": 0,
        "amountAndFeeMismatches": 0, "currencyMismatches": 0,
        "netAmountDeltaMinor": -450, "netFeeDeltaMinor": 30,
        "missingInternalAmountMinor": 1299, "missingExternalAmountMinor": 0,
        "largestDeltas": [{"processorRef": "cap_9", "amountDeltaMinor": -500, "feeDeltaMinor": 0}],
    }

    def test_wire_field_names(self):
        assert wire_names(ReconAggregates) == {
            "runId", "batchId", "reportRef", "currency", "itemCount", "matched", "mismatched",
            "missingInternal", "missingExternal", "amountOnlyMismatches", "feeOnlyMismatches",
            "amountAndFeeMismatches", "currencyMismatches", "netAmountDeltaMinor",
            "netFeeDeltaMinor", "missingInternalAmountMinor", "missingExternalAmountMinor",
            "largestDeltas"}
        assert wire_names(ReconDelta) == {"processorRef", "amountDeltaMinor", "feeDeltaMinor"}

    def test_java_payload_accepted(self):
        a = ReconAggregates.model_validate(self.JAVA_PAYLOAD)
        assert a.largest_deltas[0].processor_ref == "cap_9"

    @pytest.mark.parametrize("missing", ["runId", "itemCount", "largestDeltas"])
    def test_missing_required_field_rejected(self, missing):
        with pytest.raises(ValidationError):
            ReconAggregates.model_validate({k: v for k, v in self.JAVA_PAYLOAD.items() if k != missing})

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            ReconAggregates.model_validate({**self.JAVA_PAYLOAD, "itemCountV2": 10})

    def test_response_serializes_camel_case(self):
        out = AnomalySummary(summary="s", generator="g", fallback_reason=None)
        assert out.model_dump(by_alias=True) == {
            "summary": "s", "generator": "g", "fallbackReason": None}


class TestCopilotContract:
    def test_bff_sends_question_only(self):
        # AiViews.CopilotQuestion has just `question`; records must stay optional.
        req = CopilotRequest.model_validate({"question": "what happened to this payment?"})
        assert req.records == []

    def test_wire_field_names(self):
        assert wire_names(CopilotRequest) == {"question", "records"}
        assert wire_names(Record) == {"kind", "ref", "content"}

    def test_record_kind_is_constrained(self):
        with pytest.raises(ValidationError):
            CopilotRequest.model_validate(
                {"question": "q ok?", "records": [{"kind": "admin", "ref": "x", "content": "y"}]})

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            CopilotRequest.model_validate({"question": "q ok?", "sessionId": "s"})


class TestScoreContract:
    def test_wire_field_names(self):
        assert wire_names(ScoreRequest) == {
            "amountMinor", "cardHits", "ipHits", "newDevice",
            "countryChanged", "timezoneChanged", "languageChanged"}
        assert wire_names(ScoreResponse) == {"probability", "modelVersion", "contributions"}

    def test_java_payload_accepted(self):
        req = ScoreRequest.model_validate({
            "amountMinor": 10000, "cardHits": 2, "ipHits": 3, "newDevice": True,
            "countryChanged": False, "timezoneChanged": True, "languageChanged": False})
        assert req.new_device is True

    def test_unknown_field_rejected(self):
        with pytest.raises(ValidationError):
            ScoreRequest.model_validate({
                "amountMinor": 1, "cardHits": 0, "ipHits": 0, "newDevice": False,
                "countryChanged": False, "timezoneChanged": False, "languageChanged": False,
                "deviceId": "abc"})
