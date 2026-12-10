"""Text is redacted before it is sent to a hosted embedding provider.

Was: test and suite names, defect titles, knowledge chunks and search queries
went to the configured embedder as written. Chat prompts pass
``sanitize_for_llm`` inside ``BudgetedLLM``; embedding requests never reached
that boundary, so with OpenAI embeddings selected a secret or an e-mail
address in a document left the deployment.

Now the hosted embedder every collection uses is built from a redacting
subclass (``embedding_function.get_chroma_embedding_function``). The bundled
and Ollama embedders are unchanged: they run inside the deployment.
"""
from __future__ import annotations

import warnings
from typing import Any

import pytest

from app.services import embedding_function as ef

# Built by concatenation so the repository's secret scan does not read a token-shaped literal here.
SECRET = "ghp_" + "Sentinel" * 5
EMAIL = "pat.example@customer.example"
DOCUMENTS = [
    f"test_login fails with token={SECRET}",
    f"owner {EMAIL} reported a timeout at 10:15:30",
    "plain text stays as it is",
]


class _Recorder:
    """Stands in for a hosted embedding function: records what it was asked to embed."""

    seen: list[Any] = []

    def __call__(self, input: Any) -> Any:  # noqa: A002
        type(self).seen.append(list(input))
        return [[0.0] for _ in input]

    @staticmethod
    def name() -> str:
        return "recorder"


def test_no_secret_or_address_reaches_the_hosted_embedder() -> None:
    _Recorder.seen = []
    function = ef.redacting(_Recorder)()
    assert function(DOCUMENTS) == [[0.0], [0.0], [0.0]]
    (sent,) = _Recorder.seen
    assert SECRET not in " ".join(sent) and EMAIL not in " ".join(sent)
    assert sent[2] == "plain text stays as it is"
    assert "10:15:30" in sent[1]                                  # diagnostic values survive the pass
    assert len(sent) == len(DOCUMENTS)                            # one vector per document, in order


def test_the_subclass_keeps_the_identity_chromadb_stores() -> None:
    """ChromaDB refuses a collection opened with a different embedding function name or configuration."""
    redacting = ef.redacting(_Recorder)
    assert issubclass(redacting, _Recorder) and redacting.name() == "recorder"
    assert (redacting.__name__, redacting.__qualname__) == (_Recorder.__name__, _Recorder.__qualname__)
    assert ef.redacting(_Recorder) is redacting                   # one class per base, not one per call


def test_a_value_that_is_not_text_is_left_alone() -> None:
    assert ef.redact_for_embedding(None) is None and ef.redact_for_embedding("") == ""
    assert ef.redact_for_embedding(7) == 7


def test_the_openai_function_the_factory_builds_is_the_redacting_one() -> None:
    chromadb_openai = pytest.importorskip("chromadb.utils.embedding_functions.openai_embedding_function")
    pytest.importorskip("openai")
    ef.clear_embedding_function_cache()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        built = ef.get_chroma_embedding_function(
            ef.EmbedderSpec(provider="openai", model="text-embedding-3-small"), offline=False,
            ollama_base_url=None, openai_api_key="sk-test-not-a-real-key",
        )
    try:
        assert isinstance(built, chromadb_openai.OpenAIEmbeddingFunction)
        assert type(built) is ef.redacting(chromadb_openai.OpenAIEmbeddingFunction)
        assert built.name() == chromadb_openai.OpenAIEmbeddingFunction.name()

        sent: list[Any] = []

        class _Embeddings:
            def create(self, **kwargs: Any) -> Any:
                sent.append(kwargs["input"])
                raise RuntimeError("stop before the network")

        built.client = type("_Client", (), {"embeddings": _Embeddings()})()
        with pytest.raises(RuntimeError, match="stop before the network"):
            built(DOCUMENTS)
        assert sent and SECRET not in str(sent) and EMAIL not in str(sent)
    finally:
        ef.clear_embedding_function_cache()
