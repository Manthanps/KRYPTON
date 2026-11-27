"""TF-IDF cosine-similarity proxy for the semantic embedding stage (C).

This is NOT the sentence-transformers model described in the paper
(all-MiniLM-L6-v2). It exists only because the development sandbox used
to run this ablation has no network route to Hugging Face and no cached
model, so the real embedding model cannot be loaded here. This proxy lets
us still measure a real, non-fabricated question -- "does adding *any*
independent semantic signal to the structural signal improve
classification over structural signals alone?" -- without being able to
measure the specific contribution of the sentence-transformer model
itself. The paper reports this distinction explicitly; treat any
per-tier numbers produced with this proxy as a lower/rougher bound, not
as validation of the shipped embedding model.
"""

from __future__ import annotations

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity


class ProxyEmbeddingScorer:
    def __init__(self, risky_examples: list[str], normal_examples: list[str]):
        self.risky_examples = risky_examples
        self.normal_examples = normal_examples
        corpus = risky_examples + normal_examples
        self.vectorizer = TfidfVectorizer().fit(corpus)
        self.risky_vecs = self.vectorizer.transform(risky_examples)
        self.normal_vecs = self.vectorizer.transform(normal_examples)

    def score(self, description: str) -> float:
        if not description:
            return 0.0
        vec = self.vectorizer.transform([description])
        risky_sim = float(cosine_similarity(vec, self.risky_vecs).max())
        normal_sim = float(cosine_similarity(vec, self.normal_vecs).max())
        return max(0.0, min(1.0, (risky_sim - normal_sim + 1.0) / 2.0))
