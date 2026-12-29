from __future__ import annotations

import pandas as pd
import pytest
from sqlalchemy import text

from src.nlp import review_nlp as nlp
from src.nlp.text import is_delivery_related, preprocess


def test_preprocess_cleans_and_keeps_negation():
    out = preprocess("Não GOSTEI!! 😡 http://x.com 123 do produto",
                     stopwords=frozenset({"não", "do"}))
    assert out == "nao gostei produto"
    assert preprocess("ótimo", accents=True) == "ótimo"
    assert preprocess(None) == ""


def test_delivery_keywords_match_whole_words():
    keywords = ["prazo", "nao recebi"]
    assert is_delivery_related("Não recebi o pedido", keywords)
    assert not is_delivery_related("aprazível", keywords)


def test_labels_drop_score_three_and_empty_text():
    df = pd.DataFrame({"review_score": [1, 3, 5, 2], "comment": ["ruim", "ok", "bom", "  "]})
    assert nlp.add_labels(df)["negative"].tolist() == [1, 0]


def test_duplicates_and_conflicting_labels_are_removed():
    df = pd.DataFrame({"comment": ["bom", "Bom!", "ok", "ok"], "negative": [0, 0, 0, 1]})
    assert nlp.dedupe_for_model(df, False, frozenset())["clean"].tolist() == ["bom"]


def test_model_uses_text_only():
    words = ["mesa", "copo", "livro", "fone", "bola", "faca", "rede", "sofa", "cama", "vaso"]
    rows = [(f"pessimo quebrado {w}", 1) for w in words]
    rows += [(f"excelente perfeito {w}", 0) for w in words]
    df = pd.DataFrame(rows, columns=["clean", "negative"])
    result = nlp.evaluate(df.assign(review_score=99), seed=1, test_size=0.3, min_df=1)
    assert result["macro_f1"] == 1.0


def test_wilson_and_tagger_metrics():
    low, high = nlp.wilson(5, 10)
    assert low == pytest.approx(0.2366, abs=1e-3) and high == pytest.approx(0.7634, abs=1e-3)
    labels = pd.DataFrame({"sample": ["tagged", "tagged", "random", "random"],
                           "tagged": [True, True, True, False], "human": [1, 0, 1, 1]})
    result = nlp.check_tagger(labels)
    assert result["precision"] == 0.5 and result["recall"] == 0.5
    assert nlp.check_tagger(labels.assign(human=float("nan"))) == {}


def test_reviews_query_runs_and_keeps_one_row_per_order(db):
    with db.connect() as conn:
        df = pd.read_sql_query(text(nlp.REVIEWS_SQL), conn)
    assert df["order_id"].is_unique and len(df) == 3
