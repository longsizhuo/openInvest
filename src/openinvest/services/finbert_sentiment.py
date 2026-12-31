"""CPU inference for pinned English and Chinese financial sentiment checkpoints."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import lru_cache
import re

from openinvest.calc.news_reaction import SentimentProbabilities


@dataclass(frozen=True)
class ModelRevision:
    model_id: str
    revision: str
    training_cutoff_note: str


ENGLISH = ModelRevision(
    "ProsusAI/finbert",
    "0bc2ac10dda6929bcb1f77ccc43c7ec5c424f031",
    "Reuters TRC2 domain pretraining used 2008–2010 news. Financial PhraseBank was published in 2014. "
    "The original study was released in 2019. Exact corpus cutoff is unspecified; pinned safetensors added in 2026.",
)
CHINESE = ModelRevision(
    "bardsai/finance-sentiment-zh-base",
    "33595d152578da080c6e5c94b60eba15a769107f",
    "Chinese BERT fine-tuned on translated Financial PhraseBank (2014), first released in July 2023. "
    "Exact corpus cutoff is unspecified; pinned safetensors added in 2026.",
)
_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_LABELS = ("positive", "negative", "neutral")


@dataclass(frozen=True)
class NewsText:
    title: str
    summary: str
    published_by: datetime
    available_at: datetime


@dataclass(frozen=True)
class SentimentPrediction:
    model: ModelRevision
    probabilities: SentimentProbabilities

    def as_dict(self) -> dict:
        return {**asdict(self.model), "probabilities": asdict(self.probabilities),
                "polarity": self.probabilities.polarity, "confidence": self.probabilities.confidence}


@lru_cache(maxsize=2)
def _load_model(revision: ModelRevision, local_files_only: bool):
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    kwargs = {"revision": revision.revision, "local_files_only": local_files_only, "trust_remote_code": False}
    tokenizer = AutoTokenizer.from_pretrained(revision.model_id, **kwargs)
    model = AutoModelForSequenceClassification.from_pretrained(revision.model_id, use_safetensors=True, **kwargs)
    label_ids = {label.lower(): index for index, label in model.config.id2label.items()}
    if set(label_ids) != set(_LABELS) or model.config.num_labels != len(_LABELS):
        raise ValueError(f"unexpected sentiment labels for {revision.model_id}: {model.config.id2label}")
    return tokenizer, model.cpu().eval(), [label_ids[label] for label in _LABELS]


def score_news(
    items: Sequence[NewsText], *, as_of: datetime, local_files_only: bool = True, batch_size: int = 16,
) -> list[SentimentPrediction | None]:
    """Score visible titles and summaries in input order, with None for ineligible text.

    `published_by` is the publisher timestamp or a documented upper bound on
    publication. `available_at` includes acquisition and any event version used.
    The softmax maximum is a classifier confidence, with no market calibration.
    """
    if as_of.utcoffset() is None or batch_size < 1:
        raise ValueError("FinBERT requires an aware cutoff and a positive batch size")
    predictions: list[SentimentPrediction | None] = [None] * len(items)
    grouped: dict[ModelRevision, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for index, item in enumerate(items):
        if not item.published_by <= item.available_at <= as_of:
            continue
        title, summary = " ".join(item.title.split()), " ".join(item.summary.split())
        text = title if not summary or summary == title else "\n".join(filter(None, (title, summary)))
        if text:
            model = CHINESE if _HAN.search(text) else ENGLISH
            grouped[model][text].append(index)

    if not grouped:
        return predictions
    import torch

    for revision, texts in grouped.items():
        tokenizer, model, label_ids = _load_model(revision, local_files_only)
        ordered = sorted(texts, key=len)
        for start in range(0, len(ordered), batch_size):
            batch = ordered[start:start + batch_size]
            encoded = tokenizer(batch, padding=True, truncation=True, max_length=192, return_tensors="pt")
            with torch.inference_mode():
                probabilities = model(**encoded).logits.softmax(dim=-1)[:, label_ids].tolist()
            for text, distribution in zip(batch, probabilities, strict=True):
                prediction = SentimentPrediction(revision, SentimentProbabilities(*distribution))
                for index in texts[text]:
                    predictions[index] = prediction
    return predictions
