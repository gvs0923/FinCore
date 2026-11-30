import json
import math

import pytest

from app.scoring.model import FEATURES, MODEL_PATH, LogisticModel, ScoreRequest, feature_vector


def req(**kw) -> ScoreRequest:
    base = dict(amount_minor=10000, card_hits=2, ip_hits=3, new_device=True,
                country_changed=False, timezone_changed=True, language_changed=False)
    base.update(kw)
    return ScoreRequest(**base)


class TestFeatureVector:
    def test_order_and_transformations(self):
        v = feature_vector(req())
        assert len(v) == len(FEATURES)
        assert v[0] == math.log1p(10000)          # log_amount
        assert v[1] == 2.0                        # card_hits
        assert v[2] == 3.0                        # ip_hits
        assert v[3:] == [1.0, 0.0, 1.0, 0.0]      # bools as floats, in FEATURES order

    def test_velocity_counters_capped(self):
        v = feature_vector(req(card_hits=10_000, ip_hits=10_000))
        assert v[1] == 50.0 and v[2] == 50.0


class TestLogisticModel:
    def test_shipped_model_scores(self):
        model = LogisticModel()
        out = model.score(req())
        assert 0.0 <= out.probability <= 1.0
        assert out.model_version == model.version
        assert tuple(out.contributions.keys()) == FEATURES

    def test_more_risk_signals_raise_probability(self):
        model = LogisticModel()
        calm = model.score(req(amount_minor=100, card_hits=0, ip_hits=0, new_device=False,
                               timezone_changed=False))
        risky = model.score(req(amount_minor=9_000_000, card_hits=10, ip_hits=10,
                                country_changed=True, language_changed=True))
        assert risky.probability > calm.probability

    def test_feature_order_mismatch_rejected(self, tmp_path):
        spec = json.loads(MODEL_PATH.read_text())
        spec["features"] = list(reversed(spec["features"]))
        bad = tmp_path / "bad_model.json"
        bad.write_text(json.dumps(spec))
        with pytest.raises(RuntimeError, match="features"):
            LogisticModel(bad)

    def test_length_mismatch_rejected(self, tmp_path):
        spec = json.loads(MODEL_PATH.read_text())
        spec["weights"] = spec["weights"][:-1]
        bad = tmp_path / "bad_model.json"
        bad.write_text(json.dumps(spec))
        with pytest.raises(RuntimeError, match="length mismatch"):
            LogisticModel(bad)
