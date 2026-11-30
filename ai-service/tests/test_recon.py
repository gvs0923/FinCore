import pytest

from app.llm import LlmUnavailable
from app.recon import ReconAggregates, ReconDelta, ReconSummarizer, template, ungrounded_numbers

from conftest import FakeLlm, run


def aggregates(**kw) -> ReconAggregates:
    base = dict(
        run_id="run-1", batch_id="batch-1", report_ref="settlement_demo-merchant_USD_2026-11-01.csv",
        currency="USD", item_count=10, matched=7, mismatched=2, missing_internal=1,
        missing_external=0, amount_only_mismatches=1, fee_only_mismatches=1,
        amount_and_fee_mismatches=0, currency_mismatches=0,
        net_amount_delta_minor=-450, net_fee_delta_minor=30,
        missing_internal_amount_minor=1299, missing_external_amount_minor=0,
        largest_deltas=[ReconDelta(processor_ref="cap_9", amount_delta_minor=-500, fee_delta_minor=0)],
    )
    base.update(kw)
    return ReconAggregates(**base)


class TestUngroundedNumbers:
    def test_aggregate_numbers_are_allowed(self):
        a = aggregates()
        text = "10 rows: 7 matched, 2 mismatched (1 amount only, 1 fee only). Net delta 450 minor units USD."
        assert ungrounded_numbers(text, a) == set()

    def test_invented_number_is_flagged(self):
        a = aggregates()
        assert ungrounded_numbers("10 rows but 3 duplicates and a 999999 minor unit hole.", a) == {3, 999999}

    def test_delta_row_numbers_and_signs_are_allowed(self):
        a = aggregates()
        # -500/0 from the largest-delta row and the 2026-11-01 inside report_ref all appear in AGGREGATES.
        assert ungrounded_numbers("cap_9 is off by 500 minor units (fee 0). Report 2026-11-01.", a) == set()

    def test_commas_and_negatives_normalise(self):
        a = aggregates(net_amount_delta_minor=-1234567)
        assert ungrounded_numbers("net amount delta is -1,234,567 minor units USD.", a) == set()
        assert ungrounded_numbers("net amount delta is -1,234,568 minor units USD.", a) == {1234568}


class TestSummarizer:
    def test_clean_run_never_calls_the_llm(self):
        llm = FakeLlm()
        out = run(ReconSummarizer(llm).summarize(aggregates(
            item_count=4, matched=4, mismatched=0, missing_internal=0,
            net_amount_delta_minor=0, net_fee_delta_minor=0,
            missing_internal_amount_minor=0, largest_deltas=[])))
        assert out.generator == "template"
        assert out.summary == "No breaks: all 4 rows matched."
        assert llm.calls == []

    def test_template_fallback_when_no_llm_configured(self, disabled_llm):
        out = run(ReconSummarizer(disabled_llm).summarize(aggregates()))
        assert out.generator == "template"
        assert out.fallback_reason == "llm_not_configured"
        assert "2 mismatched" in out.summary
        assert "-450 minor units USD" in out.summary
        assert "cap_9 (-500/+0)" in out.summary

    def test_grounded_llm_text_passes_through(self):
        llm = FakeLlm(completions=["7 of 10 rows matched; 2 mismatched, 1 row missing internally "
                                   "totalling 1299 minor units USD. Fee-only mismatch may indicate "
                                   "a fee-rate difference (hypothesis)."])
        out = run(ReconSummarizer(llm).summarize(aggregates()))
        assert out.generator == "fake-llm"
        assert "1299 minor units USD" in out.summary

    def test_llm_text_with_invented_number_is_rejected(self):
        llm = FakeLlm(completions=["2 mismatched rows worth about 5% of volume."])
        out = run(ReconSummarizer(llm).summarize(aggregates()))
        assert out.generator == "template"
        assert out.fallback_reason.startswith("rejected:ungrounded_numbers:[5]")

    def test_oversized_llm_text_is_rejected(self):
        llm = FakeLlm(completions=["7 " * 800])
        out = run(ReconSummarizer(llm).summarize(aggregates()))
        assert out.generator == "template"
        assert out.fallback_reason == "rejected:bad_length"

    def test_llm_unavailable_falls_back(self):
        llm = FakeLlm(completions=[LlmUnavailable("ConnectError")])
        out = run(ReconSummarizer(llm).summarize(aggregates()))
        assert out.generator == "template"
        assert out.fallback_reason == "llm_ConnectError"

    def test_template_omits_empty_sections(self):
        a = aggregates(mismatched=0, missing_internal=0, missing_external=0, item_count=8, matched=7,
                       net_amount_delta_minor=0, net_fee_delta_minor=0, missing_internal_amount_minor=0,
                       largest_deltas=[])
        out = template(a, None)
        assert "Net mismatch delta" not in out.summary
        assert "Largest deltas" not in out.summary
