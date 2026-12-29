"""Review sentiment baseline and its link to late delivery. Writes docs/nlp_report.md."""
from __future__ import annotations

import logging
import math
import sys
from pathlib import Path

import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, confusion_matrix, f1_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from src.load_data import ROOT, ConfigError, load_config, make_engine, setup_logging
from src.nlp.text import is_delivery_related, preprocess

log = logging.getLogger("olist.nlp")

# Joins the cleaned review view back to the raw table only to fetch the comment text.
REVIEWS_SQL = """
SELECT v.order_id, v.review_score, r.review_comment_message AS comment,
       o.is_late, c.category
FROM v_reviews_clean v
JOIN (SELECT DISTINCT ON (order_id, review_id) order_id, review_id, review_comment_message
      FROM order_reviews ORDER BY order_id, review_id, review_answer_timestamp DESC) r
  ON r.order_id = v.order_id AND r.review_id = v.review_id
JOIN v_orders_clean o ON o.order_id = v.order_id
LEFT JOIN (SELECT DISTINCT ON (order_id) order_id, category FROM v_sales
           ORDER BY order_id, price DESC, order_item_id) c ON c.order_id = v.order_id
ORDER BY v.order_id
"""


def add_labels(df: pd.DataFrame) -> pd.DataFrame:
    """Keep rows with text and a score of 1-2 (negative=1) or 4-5 (negative=0)."""
    has_text = df["comment"].fillna("").str.strip().ne("")
    out = df[has_text & df["review_score"].isin([1, 2, 4, 5])].copy()
    out["negative"] = (out["review_score"] <= 2).astype(int)
    return out


def dedupe_for_model(df: pd.DataFrame, accents: bool, stopwords: frozenset[str]) -> pd.DataFrame:
    """One row per cleaned text, so the same comment cannot be in both train and test.

    Texts that appear with both labels are dropped.
    """
    out = df.assign(clean=df["comment"].map(lambda v: preprocess(v, accents, stopwords)))
    out = out[out["clean"] != ""]
    mixed = out.groupby("clean")["negative"].transform("nunique") > 1
    return out[~mixed].drop_duplicates("clean")


def build_pipeline(seed: int, min_df: int) -> Pipeline:
    return Pipeline([
        ("tfidf", TfidfVectorizer(ngram_range=(1, 2), min_df=min_df, sublinear_tf=True)),
        ("model", LogisticRegression(class_weight="balanced", max_iter=1000, random_state=seed)),
    ])


def evaluate(df: pd.DataFrame, seed: int, test_size: float, min_df: int) -> dict:
    """Fit on a stratified train split and score the test split. Text is the only input."""
    if df["negative"].nunique() != 2 or df["negative"].value_counts().min() < 5:
        raise ValueError("Need at least 5 comments of each class")
    x_train, x_test, y_train, y_test = train_test_split(
        df["clean"], df["negative"], test_size=test_size, stratify=df["negative"],
        random_state=seed)
    model = build_pipeline(seed, min_df).fit(x_train, y_train)
    proba = model.predict_proba(x_test)[:, 1]
    pred = (proba >= 0.5).astype(int)
    terms = model["tfidf"].get_feature_names_out()
    order = model["model"].coef_[0].argsort()
    wrong = pd.DataFrame({"index": x_test.index, "truth": y_test.to_numpy(), "proba": proba})
    wrong = wrong[y_test.to_numpy() != pred]
    wrong = wrong.assign(gap=(wrong["proba"] - 0.5).abs()).nlargest(5, "gap")
    return {
        "train_rows": len(x_train), "test_rows": len(x_test),
        "macro_f1": f1_score(y_test, pred, average="macro"),
        "pr_auc_negative": average_precision_score(y_test, proba),
        "negative_share": float(y_test.mean()),
        "confusion": confusion_matrix(y_test, pred, labels=[0, 1]).tolist(),
        "top_negative": terms[order[::-1][:20]].tolist(),
        "top_positive": terms[order[:20]].tolist(),
        "errors": [(int(r["index"]), int(r["truth"]), float(r["proba"]))
                   for r in wrong.to_dict("records")],
    }


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a proportion."""
    if n == 0:
        return (math.nan, math.nan)
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def delivery_share(negatives: pd.DataFrame, min_n: int) -> pd.DataFrame:
    """Share of negative comments that mention delivery, late vs on time."""
    known = negatives[negatives["is_late"].notna()]
    groups = [("all categories", known)]
    groups += sorted(known.groupby("category"), key=lambda g: -len(g[1]))
    rows = []
    for name, group in groups:
        late = group["is_late"].astype(bool)
        if name != "all categories" and min(late.sum(), (~late).sum()) < min_n:
            continue
        for label, part in (("late", group[late]), ("on time", group[~late])):
            n, hits = len(part), int(part["delivery"].sum())
            low, high = wilson(hits, n)
            rows.append({"category": name, "delivery_status": label, "n": n,
                         "share": hits / n if n else math.nan, "ci_low": low, "ci_high": high})
    return pd.DataFrame(rows)


def check_tagger(labels: pd.DataFrame) -> dict[str, float]:
    """Precision (from the 'tagged' sample) and recall (from the 'random' sample).

    `labels` has columns sample, tagged (True/False) and human (1 = about delivery, 0 = not).
    """
    done = labels.dropna(subset=["human"])
    if not done["human"].isin([0, 1]).all():
        raise ValueError("The 'human' column must contain only 0, 1 or blank")
    tagged = done[done["sample"] == "tagged"]
    positives = done[(done["sample"] == "random") & (done["human"] == 1)]
    result = {}
    if len(tagged):
        result["precision"] = float(tagged["human"].mean())
        result["precision_n"] = len(tagged)
    if len(positives):
        result["recall"] = float(positives["tagged"].astype(bool).mean())
        result["recall_n"] = len(positives)
    return result


def sample_for_labelling(negatives: pd.DataFrame, path: Path, n_tagged: int, n_random: int,
                         seed: int) -> None:
    """Write the hand-check file once. Never overwrites your labels."""
    if path.exists():
        return
    hits = negatives[negatives["delivery"]]
    parts = [
        hits.sample(min(n_tagged, len(hits)), random_state=seed).assign(sample="tagged"),
        negatives.sample(min(n_random, len(negatives)), random_state=seed).assign(sample="random"),
    ]
    out = pd.concat(parts)[["sample", "order_id", "comment", "delivery"]]
    path.parent.mkdir(parents=True, exist_ok=True)
    out.rename(columns={"delivery": "tagged"}).assign(human="").to_csv(
        path, index=False, encoding="utf-8-sig")


def load_stopwords() -> frozenset[str]:
    """NLTK Portuguese stopwords, downloaded on first use."""
    import nltk
    from nltk.corpus import stopwords

    try:
        return frozenset(stopwords.words("portuguese"))
    except LookupError:
        nltk.download("stopwords", quiet=True)
        try:
            return frozenset(stopwords.words("portuguese"))
        except LookupError as exc:
            raise ConfigError("Could not download NLTK stopwords. Check your network") from exc


def render(total: int, with_text: int, results: dict, shares: pd.DataFrame,
           tagger: dict, comments: pd.Series) -> str:
    lines = ["# Review text analysis", "", "Generated by `make nlp`. Do not edit by hand.", "",
             f"{with_text:,} of {total:,} reviewed orders have comment text "
             f"({with_text / total:.1%}). Scores of 3 are excluded from the model.", "",
             "## Baseline: TF-IDF + logistic regression", "",
             "Positive class = negative review. Duplicate texts are removed before the split.", "",
             "| Text variant | Train | Test | Macro-F1 | PR-AUC (negative) | Negative share |",
             "|---|---|---|---|---|---|"]
    for name, r in results.items():
        lines.append(f"| {name} | {r['train_rows']} | {r['test_rows']} | {r['macro_f1']:.3f} | "
                     f"{r['pr_auc_negative']:.3f} | {r['negative_share']:.3f} |")
    main_result = results["accents removed"]
    (tn, fp), (fn, tp) = main_result["confusion"]
    lines += ["", "Details below use the accents-removed variant.", "",
              f"Confusion matrix: TN {tn}, FP {fp}, FN {fn}, TP {tp}.", "",
              "Top negative terms: " + ", ".join(main_result["top_negative"]), "",
              "Top positive terms: " + ", ".join(main_result["top_positive"]), "",
              "## Most confident mistakes", ""]
    for index, truth, proba in main_result["errors"]:
        quote = " ".join(str(comments[index]).split())[:200]
        lines.append(f"- true={'negative' if truth else 'positive'}, "
                     f"P(negative)={proba:.2f}: {quote}")
    lines += ["", "## Delivery complaints among negative reviews", ""]
    if "precision" in tagger:
        lines.append(f"Keyword tagger precision: {tagger['precision']:.1%} "
                     f"(n={tagger['precision_n']}).")
    if "recall" in tagger:
        lines.append(f"Keyword tagger recall: {tagger['recall']:.1%} (n={tagger['recall_n']}).")
    if not tagger:
        lines.append("**The keyword tagger has not been hand-checked yet. "
                     "Do not quote these shares until it is.**")
    lines += ["", "| Category | Delivery | n | Share | 95% CI |", "|---|---|---|---|---|"]
    for r in shares.itertuples():
        lines.append(f"| {r.category} | {r.delivery_status} | {r.n} | {r.share:.1%} | "
                     f"{r.ci_low:.1%} to {r.ci_high:.1%} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    try:
        cfg = load_config()
        setup_logging(ROOT / cfg["paths"]["log_file"])
        settings, seed = cfg["nlp"], int(cfg["seed"])
        with make_engine().connect() as conn:
            reviews = pd.read_sql_query(text(REVIEWS_SQL), conn)
        if reviews.empty:
            raise ValueError("No reviews found. Run the pipeline first")
        with_text = int(reviews["comment"].fillna("").str.strip().ne("").sum())
        labelled = add_labels(reviews)
        stop = load_stopwords()
        results = {
            name: evaluate(dedupe_for_model(labelled, keep, stop), seed,
                           float(settings["test_size"]), int(settings["min_df"]))
            for name, keep in (("accents removed", False), ("accents kept", True))
        }
        negatives = labelled[labelled["negative"] == 1].copy()
        negatives["delivery"] = negatives["comment"].map(
            lambda v: is_delivery_related(v, settings["delivery_keywords"]))
        labels_path = ROOT / settings["labels_file"]
        sample_for_labelling(negatives, labels_path, int(settings["sample_tagged"]),
                             int(settings["sample_random"]), seed)
        tagger = check_tagger(pd.read_csv(labels_path, encoding="utf-8-sig"))
        shares = delivery_share(negatives, int(cfg["analysis"]["min_sample_size"]))
        report = ROOT / settings["report"]
        report.write_text(render(len(reviews), with_text, results, shares, tagger,
                                 labelled["comment"]), encoding="utf-8")
    except (ConfigError, KeyError, ValueError, OSError, SQLAlchemyError) as exc:
        log.error("NLP run failed: %s", exc)
        return 1
    log.info("Wrote %s", report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
