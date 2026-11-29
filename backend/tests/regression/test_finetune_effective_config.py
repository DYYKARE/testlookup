"""Fine-tuning must obey the fresh effective AI policy at every OpenAI call."""
from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from app.core.config import settings
from app.services.training.finetuner import FineTuningPipeline
from tests.ai_config_fakes import RecordingRedis, StoredConfigSession, install


pytestmark = pytest.mark.regression


class _UnavailableConfigSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def execute(self, _statement, *_args, **_kwargs):
        raise RuntimeError("settings database unavailable")


def _online_openai_environment(monkeypatch) -> None:
    monkeypatch.setattr(settings, "AI_OFFLINE_MODE", False)
    monkeypatch.setattr(settings, "FINETUNE_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "environment-key")


def _effective_openai_config(**overrides):
    config = {
        "finetune_enabled": True,
        "offline_mode": False,
        "provider": "openai",
        "model": "gpt-4o-mini",
        "openai_api_key": "effective-key",
    }
    config.update(overrides)
    return config


@pytest.mark.asyncio
async def test_stored_offline_override_blocks_openai_submission(monkeypatch):
    _online_openai_environment(monkeypatch)
    session = StoredConfigSession({
        "finetune_enabled": True,
        "ai_offline_mode": True,
        "llm_provider": "openai",
    })
    install(monkeypatch, redis=RecordingRedis(), fallback_session=session)
    storage = MagicMock()
    monkeypatch.setattr("app.db.storage.get_storage_provider", storage)

    with pytest.raises(RuntimeError, match="Effective AI offline mode"):
        await FineTuningPipeline.submit("classifier", "classifier/today.jsonl")

    storage.assert_not_called()


@pytest.mark.asyncio
async def test_unavailable_effective_policy_blocks_openai_submission(monkeypatch):
    _online_openai_environment(monkeypatch)
    install(
        monkeypatch,
        redis=RecordingRedis(),
        fallback_session=_UnavailableConfigSession(),
    )
    storage = MagicMock()
    monkeypatch.setattr("app.db.storage.get_storage_provider", storage)

    with pytest.raises(RuntimeError, match="configuration authority is unavailable"):
        await FineTuningPipeline.submit("classifier", "classifier/today.jsonl")

    storage.assert_not_called()


@pytest.mark.asyncio
async def test_policy_change_while_downloading_blocks_openai_upload(monkeypatch):
    policy = AsyncMock(side_effect=[
        _effective_openai_config(),
        _effective_openai_config(offline_mode=True),
    ])
    monkeypatch.setattr(FineTuningPipeline, "_effective_config", policy)
    storage = SimpleNamespace(get_object_content=AsyncMock(return_value=b'{"messages":[]}'))
    monkeypatch.setattr("app.db.storage.get_storage_provider", lambda: storage)
    client_factory = MagicMock()
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=client_factory))

    with pytest.raises(RuntimeError, match="Effective AI offline mode"):
        await FineTuningPipeline.submit("classifier", "classifier/today.jsonl")

    storage.get_object_content.assert_awaited_once()
    assert policy.await_count == 2
    client_factory.assert_not_called()


@pytest.mark.asyncio
async def test_consent_change_after_upload_blocks_openai_job_creation(monkeypatch):
    policy = AsyncMock(side_effect=[
        _effective_openai_config(),
        _effective_openai_config(),
        _effective_openai_config(finetune_enabled=False),
    ])
    monkeypatch.setattr(FineTuningPipeline, "_effective_config", policy)
    storage = SimpleNamespace(get_object_content=AsyncMock(return_value=b'{"messages":[]}'))
    monkeypatch.setattr("app.db.storage.get_storage_provider", lambda: storage)

    file_create = AsyncMock(return_value=SimpleNamespace(id="file-1"))
    job_create = AsyncMock()
    client = SimpleNamespace(
        files=SimpleNamespace(create=file_create),
        fine_tuning=SimpleNamespace(jobs=SimpleNamespace(create=job_create)),
    )
    client_factory = MagicMock(return_value=client)
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=client_factory))

    with pytest.raises(RuntimeError, match="fine-tuning consent is disabled"):
        await FineTuningPipeline.submit("classifier", "classifier/today.jsonl")

    file_create.assert_awaited_once()
    job_create.assert_not_awaited()
    assert policy.await_count == 3
    client_factory.assert_called_once_with(api_key="effective-key")


@pytest.mark.asyncio
async def test_offline_change_blocks_openai_polling(monkeypatch):
    _online_openai_environment(monkeypatch)
    session = StoredConfigSession({
        "finetune_enabled": True,
        "ai_offline_mode": False,
        "llm_provider": "openai",
    })
    install(monkeypatch, redis=RecordingRedis(), fallback_session=session)

    # The job was queued while online; the administrator turns offline mode on
    # before the next status request. poll_status must read the row again.
    session.row.value["ai_offline_mode"] = True

    with pytest.raises(RuntimeError, match="Effective AI offline mode"):
        await FineTuningPipeline.poll_status("ftjob-queued", "openai")


@pytest.mark.asyncio
async def test_queued_openai_job_stops_when_provider_changes(monkeypatch):
    from app.services.training.evaluator import ModelEvaluator
    from app.worker import training_tasks

    submitted = AsyncMock(return_value={
        "provider_job_id": "ftjob-queued",
        "model_name": "pending:ftjob-queued",
        "status": "running",
        "provider": "openai",
    })
    evaluator = AsyncMock()
    policy = AsyncMock(side_effect=[
        _effective_openai_config(),
        _effective_openai_config(provider="ollama"),
    ])
    job_retrieve = AsyncMock(
        return_value=SimpleNamespace(status="succeeded", fine_tuned_model="stored-model-ft")
    )
    client = SimpleNamespace(
        fine_tuning=SimpleNamespace(jobs=SimpleNamespace(retrieve=job_retrieve))
    )
    monkeypatch.setattr(FineTuningPipeline, "submit", submitted)
    monkeypatch.setattr(FineTuningPipeline, "_effective_config", policy)
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    monkeypatch.setattr(ModelEvaluator, "evaluate", evaluator)
    monkeypatch.setitem(
        sys.modules,
        "openai",
        SimpleNamespace(AsyncOpenAI=MagicMock(return_value=client)),
    )

    with pytest.raises(RuntimeError, match="provider no longer authorizes OpenAI"):
        await training_tasks._run_pipeline("classifier")

    submitted.assert_awaited_once()
    job_retrieve.assert_awaited_once_with("ftjob-queued")
    assert policy.await_count == 2
    evaluator.assert_not_awaited()


@pytest.mark.asyncio
async def test_stored_provider_controls_submission(monkeypatch):
    _online_openai_environment(monkeypatch)
    session = StoredConfigSession({
        "finetune_enabled": True,
        "ai_offline_mode": False,
        "llm_provider": "custom-provider",
        "llm_model": "custom-model",
    })
    install(monkeypatch, redis=RecordingRedis(), fallback_session=session)

    result = await FineTuningPipeline.submit("classifier", "classifier/today.jsonl")

    assert result["status"] == "manual_required"
    assert result["provider"] == "custom-provider"
    assert result["model_name"] == "custom-model"


@pytest.mark.asyncio
async def test_online_openai_uses_effective_key_for_submit_and_poll(monkeypatch):
    _online_openai_environment(monkeypatch)
    session = StoredConfigSession({
        "finetune_enabled": True,
        "ai_offline_mode": False,
        "llm_provider": "openai",
        "llm_model": "stored-model",
    })
    install(monkeypatch, redis=RecordingRedis(), fallback_session=session)

    async def _read_secret(_session, _scope, key_name):
        return "stored-key" if key_name == "openai_api_key" else None

    monkeypatch.setattr("app.services.secret_service.read_secret", _read_secret)
    storage = SimpleNamespace(get_object_content=AsyncMock(return_value=b'{"messages":[]}'))
    monkeypatch.setattr("app.db.storage.get_storage_provider", lambda: storage)

    file_create = AsyncMock(return_value=SimpleNamespace(id="file-1"))
    job_create = AsyncMock(return_value=SimpleNamespace(id="job-1"))
    job_retrieve = AsyncMock(
        return_value=SimpleNamespace(status="succeeded", fine_tuned_model="stored-model-ft")
    )
    client = SimpleNamespace(
        files=SimpleNamespace(create=file_create),
        fine_tuning=SimpleNamespace(
            jobs=SimpleNamespace(create=job_create, retrieve=job_retrieve)
        ),
    )
    client_factory = MagicMock(return_value=client)
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=client_factory))

    submitted = await FineTuningPipeline.submit("classifier", "classifier/today.jsonl")
    polled = await FineTuningPipeline.poll_status("job-1", submitted["provider"])

    assert client_factory.call_args_list == [call(api_key="stored-key")] * 3
    file_create.assert_awaited_once()
    job_create.assert_awaited_once_with(
        training_file="file-1",
        model="stored-model",
        suffix=f"{settings.FINETUNE_OPENAI_SUFFIX}-classifier",
        hyperparameters={"n_epochs": 3},
    )
    job_retrieve.assert_awaited_once_with("job-1")
    assert submitted["status"] == "running"
    assert submitted["provider"] == "openai"
    assert polled == {"status": "succeeded", "fine_tuned_model": "stored-model-ft"}
