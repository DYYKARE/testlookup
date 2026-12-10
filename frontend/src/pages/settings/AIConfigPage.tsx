import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { AlertTriangle, CheckCircle2, RefreshCw, Save, WifiOff, XCircle } from 'lucide-react'
import toast from 'react-hot-toast'
import PageHeader from '@/components/ui/PageHeader'
import LoadingSpinner from '@/components/ui/LoadingSpinner'
import {
  appSettingsService,
  type AIConfigRead,
  type AIConfigUpdate,
  type AIModelStatusRead,
  type FallbackChainEntry,
  type RagFaithfulnessEvaluator,
} from '@/services/appSettingsService'
import { usePermissions } from '@/hooks/usePermissions'
import { activeTier, useAIModelStatus, useMLStatus } from '@/hooks/useAIConfig'
import { useEmbeddingIndex } from '@/hooks/useEmbeddingIndex'
import { appMutate } from '@/utils/swrCacheMutate'
import Field from '@/components/ui/Field'
import { helpTopicParam } from '@/components/help/helpTopics'
import ConfigSourceHint from '@/components/settings/ConfigSourceHint'
import MLTrainingCard from '@/components/settings/MLTrainingCard'
import EmbeddingIndexStatus from '@/components/settings/EmbeddingIndexStatus'
import {
  DEFAULT_EMBEDDING_MODEL,
  EMBEDDING_MODEL_PLACEHOLDER,
  embedderChanged,
  modelForProvider,
  normaliseProvider,
  providerOptions,
  providerValue,
  refusalSentence,
} from '@/components/settings/embeddingIndexModel'

const HELP_TOPIC = helpTopicParam('/settings/ai')

// MUST stay in step with the LLM_PROVIDER Literal in backend/app/core/config.py.
// A provider the backend accepts but this list omits is unreachable from the UI:
// `anthropic` was supported by the backend and missing here, so it could only be
// selected by editing the database by hand. Guarded by
// backend/tests/regression/test_llm_provider_vocabulary.py.
const LLM_PROVIDERS = [
  'ollama', 'lmstudio', 'localai', 'vllm',
  'openai', 'gemini', 'anthropic', 'openrouter',
]

// Descriptions state what each engine *is*. Availability is never asserted
// here — it comes from the live fallback chain below (US-13.2). The old
// hardcoded "LLM if available" strings claimed a runtime fact the page had
// never actually checked.
const ANALYSIS_MODES = [
  { value: 'auto', label: 'Auto', desc: 'Resolved per run: first available tier of ML → LLM → Rules' },
  { value: 'llm', label: 'LLM (AI Agent)', desc: 'Full LangChain ReAct agent against the configured model' },
  { value: 'ml', label: 'Machine Learning', desc: 'Trained ML classifier — no LLM needed' },
  { value: 'rules', label: 'Rules-Based', desc: 'Pattern matching + statistics — zero dependencies' },
] as const

/**
 * Shown whenever the backend reports `ai_offline_mode_env_pinned`. Names the
 * exact lever (an environment variable, not a UI setting) and the exact remedy,
 * because the operator who needs this string is usually the one wondering why
 * their click did nothing.
 */
const OFFLINE_PINNED_REASON =
  'Pinned by AI_OFFLINE_MODE in this deployment’s environment — offline mode cannot be ' +
  'turned off from this page. Set AI_OFFLINE_MODE=false in the backend environment and ' +
  'restart to permit cloud LLM egress.'

// When each Settings › AI value takes effect (W04 AIC-01/02/03). The runtime now
// obeys the stored value; these say how soon, beside "Set here" / "Server default".
export const DEEP_TOGGLE_NOTE = 'Applies within a minute.'
export const THRESHOLD_NOTE = 'Applies to new pipelines.'
export const TIMEOUT_NOTE =
  'Applies to every LLM call; an agent may set a lower limit. Applies to new pipelines; a running pipeline keeps its value.'
/** The Timeout floor (`AIConfigUpdate.ai_timeout_seconds` is `ge=5, le=1800` since W04 AIC-02). */
export const TIMEOUT_MIN_SECONDS = 5

/**
 * The RAG faithfulness gate's two strategies (rag_faithfulness_service). Each
 * description says what the strategy IS; whether it runs on this deployment
 * comes from the API (`rag_faithfulness_evaluator_effective` and `_reason`).
 */
const FAITHFULNESS_EVALUATORS: { value: RagFaithfulnessEvaluator; label: string; desc: string }[] = [
  {
    value: 'ollama',
    label: 'Single-prompt judge',
    desc: 'Asks the configured LLM provider whether the citations support the case. Works offline.',
  },
  {
    value: 'ragas',
    label: 'Ragas',
    desc:
      'The Ragas faithfulness metric, judged by the configured LLM provider. It makes several calls ' +
      'per case, each counted against the project’s LLM cost cap. Needs offline mode off and the ' +
      'ragas package (an image built with INSTALL_RAGAS=1).',
  },
]

/**
 * Why the single-prompt judge runs although Ragas is chosen, or null. Offline
 * mode is read from the form, so the note follows the toggle before a save;
 * a missing package is known only from the saved state the API reports.
 */
function evaluatorOverrideNote(form: AIConfigUpdate, config: AIConfigRead): string | null {
  if ((form.rag_faithfulness_evaluator ?? config.rag_faithfulness_evaluator) !== 'ragas') return null
  if (form.ai_offline_mode ?? config.ai_offline_mode) {
    return config.ai_offline_mode_env_pinned
      ? 'Offline mode is pinned on by AI_OFFLINE_MODE, so the single-prompt judge runs: Ragas stays off offline.'
      : 'With offline mode on, the single-prompt judge runs: Ragas stays off offline. Ragas applies once offline mode is off.'
  }
  if (config.rag_faithfulness_evaluator_reason === 'ragas_not_installed') {
    return (
      'The ragas package is not installed in this deployment’s backend, so the single-prompt judge runs. ' +
      'Build the backend image with INSTALL_RAGAS=1 to add it.'
    )
  }
  return null
}

const TIER_LABELS: Record<string, string> = {
  ml: 'Machine Learning',
  llm: 'LLM (AI Agent)',
  rules: 'Rules-Based',
}

const OK_CLS = 'bg-[var(--status-passed-bg)] text-[var(--ui-success-ink)] border-[var(--status-passed-bd)]'
const BAD_CLS = 'bg-[var(--status-failed-bg)] text-[var(--ui-danger-ink)] border-[var(--status-failed-bd)]'
const WARN_CLS = 'bg-[var(--status-broken-bg)] text-[var(--ui-warning-ink)] border-[var(--status-broken-bd)]'

/**
 * Short badge for an unavailable LLM tier.
 *
 * Reads the backend's `reason_code` — which is the component that actually
 * determined the cause — instead of re-deriving it here. This badge used to
 * show 'Unreachable' when Ollama was down and 'Model Missing' otherwise, so
 * every cloud-provider failure was reported as a missing model: an unset
 * OpenRouter API key told the operator to go install one (reference K3s install 2026-08-16).
 *
 * Falls back to the old Ollama-derived guess only when talking to a backend too
 * old to send a code, and to a neutral 'Unavailable' for a code this build does
 * not recognise — never to a specific claim we cannot support.
 */
const LLM_TIER_BADGES: Record<string, string> = {
  unreachable: 'Unreachable',
  model_missing: 'Model Missing',
  no_api_key: 'No API Key',
  offline_blocked: 'Blocked Offline',
  unknown_provider: 'Unknown Provider',
  unverifiable: 'Unverified',
}

export function llmTierBadge(
  tier: FallbackChainEntry,
  status: AIModelStatusRead | undefined,
): string {
  const code = tier.reason_code
  if (!code) return status?.ollama_reachable === false ? 'Unreachable' : 'Model Missing'
  return LLM_TIER_BADGES[code] ?? 'Unavailable'
}

function StatusChip({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return (
    <span className={`text-2xs font-medium px-1.5 py-0.5 rounded border ${ok ? OK_CLS : BAD_CLS}`}>
      {children}
    </span>
  )
}

/** One tier of the live fallback chain. */
function ChainRow({ entry, isActive }: { entry: FallbackChainEntry; isActive: boolean }) {
  const Icon = entry.available ? CheckCircle2 : XCircle
  return (
    <li className="flex items-start gap-2 py-1.5" data-testid={`chain-${entry.mode}`}>
      <Icon
        className={`mt-0.5 h-4 w-4 flex-shrink-0 ${entry.available ? 'text-[var(--status-passed)]' : 'text-[var(--status-failed)]'}`}
        aria-hidden="true"
      />
      <div className="min-w-0">
        <span className="text-sm text-[var(--color-text)]">{TIER_LABELS[entry.mode] ?? entry.mode}</span>
        <span className="ml-2 text-xs text-[var(--color-text-muted)]">
          {entry.available ? 'available' : 'unavailable'}
        </span>
        {isActive && (
          <span className={`ml-2 text-2xs font-medium px-1.5 py-0.5 rounded border ${OK_CLS}`}>
            Active
          </span>
        )}
        {entry.reason && (
          <p className="text-xs text-[var(--color-text-muted)] mt-0.5 break-words">{entry.reason}</p>
        )}
      </div>
    </li>
  )
}

/**
 * Live model presence + fallback chain (US-13.2).
 *
 * The three states this card exists to keep apart:
 *   1. backend unreachable → we know nothing, and say so;
 *   2. Ollama unreachable → connectivity problem, no pull recipe offered;
 *   3. Ollama up but a model is missing → model-pack import problem, with
 *      the exact remedy for this runtime.
 */
/** The server's probe code (backend model_status_service.PROBE_*). */
const OLLAMA_NOT_USED = 'not_used'
const OLLAMA_PROBE_SENTENCES: Record<string, string> = {
  refused_by_policy: 'This address is not allowed by the provider policy while offline mode is on.',
  unreachable: 'No answer from the Ollama server (connection, time limit or TLS).',
  unexpected_status: 'The server answered, but not as Ollama does.',
  invalid_response: 'The server answered with something other than an Ollama model list.',
}

/** D-23: a sentence for the probe's code; never the code, nor an older server's raw error text. */
function ollamaProbeSentence(code: string | null | undefined): string {
  return (code && OLLAMA_PROBE_SENTENCES[code]) || 'No detail reported.'
}

function ModelStatusCard({
  status,
  loading,
  failed,
  onRefresh,
  isAdmin,
}: {
  status: AIModelStatusRead | undefined
  loading: boolean
  failed: boolean
  onRefresh: () => void
  isAdmin: boolean
}) {
  const active = activeTier(status)

  return (
    <div className="card space-y-4">
      <div className="flex items-start justify-between gap-4">
        <div>
          <h3 className="text-sm font-semibold text-[var(--color-text)]">Model Availability &amp; Fallback Chain</h3>
          <p className="text-xs text-[var(--color-text-muted)] mt-0.5">
            Live check of the configured backend — what is installed right now, and which
            analysis tier will actually run.
          </p>
        </div>
        <button
          type="button"
          onClick={onRefresh}
          className="btn-secondary text-xs flex items-center gap-1.5 flex-shrink-0"
        >
          <RefreshCw className="h-3.5 w-3.5" /> Re-check
        </button>
      </div>

      {loading && !status && <p className="text-xs text-[var(--color-text-muted)]">Checking model backend…</p>}

      {failed && (
        <div className={`flex items-start gap-2 px-3 py-2 rounded-lg border text-xs ${WARN_CLS}`}>
          <AlertTriangle className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />
          <span>
            Could not read model status from the API. This says nothing about your models —
            only that this page could not check them.
          </span>
        </div>
      )}

      {status && (
        <>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <StatusChip ok={status.offline_mode}>
              {status.offline_mode ? 'Offline mode: on (local models only)' : 'Offline mode: off (cloud allowed)'}
            </StatusChip>
            <span className="text-[var(--color-text-muted)]">
              Provider <span className="text-[var(--color-text)]">{status.llm_provider || 'none'}</span>
            </span>
            <span className="text-[var(--color-text-muted)]">
              Mode <span className="text-[var(--color-text)]">{status.analysis_mode}</span>
            </span>
          </div>

          {/* Reachability — kept strictly separate from model presence.
              D-23: the server's code becomes a sentence; the internal address is shown to admins only. */}
          {status.ollama_reachable ? (
            <p className="text-xs text-[var(--color-text-muted)] flex items-start gap-1.5">
              <CheckCircle2 className="mt-px h-3.5 w-3.5 flex-shrink-0 text-[var(--status-passed)]" aria-hidden="true" />
              {/* One text run: in a half-width card (P5) bare flex text nodes wrapped as columns. */}
              <span className="min-w-0 break-words">
                Ollama reachable{isAdmin && status.ollama_base_url ? <> at <code className="text-[var(--color-text)]">{status.ollama_base_url}</code></> : null} —{' '}
                {status.installed_models.length} model{status.installed_models.length === 1 ? '' : 's'} installed
              </span>
            </p>
          ) : status.ollama_error === OLLAMA_NOT_USED ? (
            <p className="text-xs text-[var(--color-text-muted)]" data-testid="ollama-not-used">
              Ollama is not used: the provider is {status.llm_provider || 'not set'}.
            </p>
          ) : (
            <div className={`flex items-start gap-2 px-3 py-2 rounded-lg border text-xs ${BAD_CLS}`}>
              <WifiOff className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />
              <div>
                <span className="font-medium">
                  Ollama unreachable{isAdmin && status.ollama_base_url ? ` at ${status.ollama_base_url}` : ''}.
                </span>{' '}
                <span className="text-[var(--color-text-muted)]">
                  {ollamaProbeSentence(status.ollama_error)} This is a connectivity problem —
                  it does not tell you whether your models are installed.
                </span>
              </div>
            </div>
          )}

          {/* Required models */}
          {status.required.length > 0 && (
            <div className="space-y-2">
              <h4 className="text-xs font-semibold text-[var(--color-text-secondary)]">Required models</h4>
              <ul className="space-y-1.5">
                {status.required.map(m => (
                  <li key={`${m.purpose}-${m.name}`} className="text-xs" data-testid={`required-${m.purpose}`}>
                    <div className="flex flex-wrap items-center gap-2">
                      <code className="text-[var(--color-text)]">{m.name}</code>
                      <span className="text-[var(--color-text-muted)]">{m.purpose}</span>
                      <StatusChip ok={m.present}>{m.present ? 'Installed' : 'Missing'}</StatusChip>
                    </div>
                    {m.remedy && (
                      <p className="text-[var(--color-text-muted)] mt-0.5 break-words">{m.remedy}</p>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {/* Fallback chain */}
          <div className="space-y-1">
            <h4 className="text-xs font-semibold text-[var(--color-text-secondary)]">Fallback chain</h4>
            <ul className="divide-y divide-[var(--color-border)]">
              {status.fallback_chain.map(entry => (
                <ChainRow key={entry.mode} entry={entry} isActive={active?.mode === entry.mode} />
              ))}
            </ul>
            <p className="text-xs text-[var(--color-text-muted)]">
              Rules is the terminal fallback — analysis never stops, it degrades. Air-gapped
              installs side-load models with the offline model pack procedure
              (<code>user-guide/offline-model-pack.md</code>).
            </p>
          </div>
        </>
      )}
    </div>
  )
}

export default function AIConfigPage() {
  const { isAdmin } = usePermissions()
  const {
    data: modelStatus,
    error: modelStatusError,
    isLoading: modelStatusLoading,
    mutate: refreshModelStatus,
  } = useAIModelStatus()
  const { data: mlStatus, mutate: refreshMLStatus } = useMLStatus()
  const [config, setConfig] = useState<AIConfigRead | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [form, setForm] = useState<AIConfigUpdate>({})
  // W12 SRCH-02: `embedding_index` rides GET /settings/ai; the hook polls only while a re-embed builds.
  const embedding = useEmbeddingIndex(config?.embedding_index)
  const [embeddingRefusal, setEmbeddingRefusal] = useState<string | null>(null)

  useEffect(() => {
    appSettingsService.getAIConfig()
      .then(cfg => {
        setConfig(cfg)
        setForm({
          llm_provider: cfg.llm_provider,
          llm_model: cfg.llm_model,
          llm_temperature: cfg.llm_temperature,
          llm_max_tokens: cfg.llm_max_tokens,
          ai_offline_mode: cfg.ai_offline_mode,
          embedding_provider: cfg.embedding_provider,
          embedding_model: cfg.embedding_model,
          ai_confidence_threshold: cfg.ai_confidence_threshold,
          ai_timeout_seconds: cfg.ai_timeout_seconds,
          deep_investigation_enabled: cfg.deep_investigation_enabled,
          // STRAT-10 / D37: no control shows this any more (fine-tuning is an operator
          // path, docs/operations/fine-tuning.md), but it stays in the form so a Save
          // sends the value GET returned: a save never flips what an operator set.
          finetune_enabled: cfg.finetune_enabled,
          analysis_mode: cfg.analysis_mode,
          knowledge_rag_enabled: cfg.knowledge_rag_enabled,
          rag_faithfulness_evaluator: cfg.rag_faithfulness_evaluator,
        })
      })
      .catch(() => setError('Could not load AI configuration'))
      .finally(() => setLoading(false))
  }, [])

  async function handleSave(e: React.FormEvent) {
    e.preventDefault()
    // A changed embedder is validated by the server (offline + OpenAI, a missing model, …): its 422 sentence
    // shows under the Embedding card, so this one request raises no global toast (every other save: as before).
    const reembeds = config !== null && embedderChanged(
      { provider: form.embedding_provider, model: form.embedding_model },
      { provider: config.embedding_provider, model: config.embedding_model },
    )
    setEmbeddingRefusal(null)
    setSaving(true)
    try {
      const updated = await appSettingsService.updateAIConfig(form, reembeds ? { suppressToast: true } : undefined)
      setConfig(updated)
      void embedding.show(updated.embedding_index)
      // This page keeps its own useState copy, loaded by a raw useEffect above
      // that predates the frontend.swr-only-fetching convention. Everything
      // ELSE reads the mode ('settings/ai-mode') through useAIConfig — Sidebar,
      // ChatPage, ReleaseGatePage, AgentStatusPage, the run's Evidence tab — and the
      // active-tier panel on THIS screen reads useAIModelStatus. Neither was
      // invalidated, so a saved change sat behind a 60s / 15s poll while the
      // form showed the new value.
      //
      // Converting the page to useAIConfig is the convention-correct fix and a
      // larger refactor of this form; invalidating is what stops the surfaces
      // disagreeing today.
      await Promise.all([appMutate('settings/ai-mode'), refreshModelStatus(), refreshMLStatus()])
      toast.success('AI configuration saved')
    } catch (err) {
      const refusal = reembeds ? refusalSentence(err) : null
      const detail = (err as { response?: { data?: { detail?: unknown } } } | null)?.response?.data?.detail
      if (refusal) setEmbeddingRefusal(refusal)
      else if (reembeds && typeof detail === 'string' && detail) toast.error(`Failed to save AI configuration: ${detail}`)
      else toast.error('Failed to save AI configuration')
    } finally {
      setSaving(false)
    }
  }

  function upd(field: keyof AIConfigUpdate, value: unknown) {
    setForm(prev => ({ ...prev, [field]: value }))
  }

  /** A provider change also puts its model in the form (the bundled one, the saved one, or none). */
  function updEmbedding(field: 'embedding_provider' | 'embedding_model', value: string) {
    setEmbeddingRefusal(null)
    if (field === 'embedding_model') return upd('embedding_model', value)
    const saved = { provider: config?.embedding_provider, model: config?.embedding_model }
    setForm(prev => ({ ...prev, embedding_provider: value, embedding_model: modelForProvider(value, saved) }))
  }

  if (loading) return <div className="flex justify-center py-16"><LoadingSpinner size="lg" /></div>
  if (error) return <div className="card text-[var(--status-failed)] text-sm">{error}</div>
  if (!config) return null

  const llmTier = modelStatus?.fallback_chain.find(e => e.mode === 'llm')
  const offlinePinned = config.ai_offline_mode_env_pinned === true
  // The Embedding card (W12 SRCH-02): OpenAI is refused while offline (the form's toggle, under the env ceiling);
  // the bundled embedder's model is fixed; an edited embedder warns that Save re-embeds.
  const embeddingOffline = offlinePinned || (form.ai_offline_mode ?? config.ai_offline_mode)
  const bundledEmbedder = normaliseProvider(form.embedding_provider) === 'default'
  const embedderEdited = embedderChanged(
    { provider: form.embedding_provider, model: form.embedding_model },
    { provider: config.embedding_provider, model: config.embedding_model },
  )
  // The ML card's live status wins over the page-load snapshot of GET
  // /settings/ai: after "Train now" the radio badge and the bootstrap caveat
  // must agree with the card, not keep saying "Not Trained" until a reload.
  const mlAvailable = mlStatus ? mlStatus.model_available : config.ml_model_available
  const mlAccuracy = mlStatus ? mlStatus.accuracy : config.ml_model_accuracy
  const mlMaturity = mlStatus ? mlStatus.maturity : config.ml_maturity
  const mlHumanLabels = mlStatus ? mlStatus.human_labels : config.ml_human_label_count
  const mlHumanFloor = mlStatus ? mlStatus.human_label_floor : config.ml_human_label_floor
  const evaluatorNote = evaluatorOverrideNote(form, config)
  const evaluatorInUse = FAITHFULNESS_EVALUATORS.find(
    (e) => e.value === config.rag_faithfulness_evaluator_effective,
  )

  return (
    <div className="space-y-4">
      <PageHeader
        compact
        title="AI Configuration"
        subtitle="LLM provider, model selection, and AI pipeline settings"
        helpTopic={HELP_TOPIC}
      />
      <form onSubmit={handleSave} className="space-y-4">
        {/* Two columns at >= 1280 px (UX redesign P5): the cards pair up row by
            row, related ones side by side; the API keys take the full width. */}
        <div data-settings-form-grid="" className="grid grid-cols-1 gap-4 xl:grid-cols-2">
          {/* Analysis Engine Mode */}
          <div className="card space-y-4">
            <h3 className="text-sm font-semibold text-[var(--color-text)]">Analysis Engine</h3>
            <p className="text-xs text-[var(--color-text-muted)]">
              Choose how test failures are classified and summarized.
              Non-LLM modes work without any external AI service.
            </p>
            <div className="space-y-2">
              {ANALYSIS_MODES.map(mode => (
                <label
                  key={mode.value}
                  className={`flex items-start gap-3 p-3 rounded-lg border cursor-pointer transition-colors ${
                    form.analysis_mode === mode.value
                      ? 'border-[var(--color-ring)] bg-[var(--color-ring)]/5'
                      : 'border-[var(--color-border)] hover:border-[var(--color-border-light)]'
                  } ${!isAdmin ? 'opacity-50 cursor-not-allowed' : ''}`}
                >
                  <input
                    type="radio"
                    name="analysis_mode"
                    value={mode.value}
                    checked={form.analysis_mode === mode.value}
                    onChange={() => upd('analysis_mode', mode.value)}
                    disabled={!isAdmin}
                    className="mt-0.5"
                  />
                  <div>
                    <span className="text-sm font-medium text-[var(--color-text)]">{mode.label}</span>
                    {/* Live LLM-tier state, straight from the probe — the page
                        used to assert "requires running LLM" and never look. */}
                    {mode.value === 'llm' && llmTier && !llmTier.available && (
                      <span
                        className={`ml-2 text-2xs font-medium px-1.5 py-0.5 rounded border ${BAD_CLS}`}
                        title={llmTier.reason ?? undefined}
                      >
                        {llmTierBadge(llmTier, modelStatus)}
                      </span>
                    )}
                    {mode.value === 'llm' && llmTier?.available && (
                      <span className={`ml-2 text-2xs font-medium px-1.5 py-0.5 rounded border ${OK_CLS}`}>
                        Ready
                      </span>
                    )}
                    {mode.value === 'ml' && !mlAvailable && (
                      <span className="ml-2 text-2xs font-medium px-1.5 py-0.5 rounded bg-[var(--status-broken-bg)]/20 text-[var(--ui-warning-ink)]">
                        Not Trained
                      </span>
                    )}
                    {mode.value === 'ml' && mlAvailable && (
                      <span className="ml-2 text-2xs font-medium px-1.5 py-0.5 rounded bg-[var(--status-passed-bg)]/20 text-[var(--ui-success-ink)]">
                        Ready ({((mlAccuracy ?? 0) * 100).toFixed(0)}% accuracy)
                      </span>
                    )}
                    {mode.value === 'ml' && mlAvailable && mlMaturity !== 'human_calibrated' && (
                      <span className="ml-2 text-2xs font-medium px-1.5 py-0.5 rounded bg-[var(--status-broken-bg)]/20 text-[var(--ui-warning-ink)]">
                        Bootstrap (LLM-imitating)
                      </span>
                    )}
                    <p className="text-xs text-[var(--color-text-muted)] mt-0.5">{mode.desc}</p>
                  </div>
                </label>
              ))}
            </div>
            {/* D-58 (owner decision 2026-11-28): the engine choice does not stop the writing
                buttons; say so, and name the switch that keeps them on a local model. */}
            <p data-analysis-mode-scope="" className="text-xs text-[var(--color-text-muted)]">
              Machine Learning and Rules-Based change how failures are analysed and turn off Ask AI.
              Buttons that write with a model, such as AI Create Plan and AI Generate Test Cases, still use
              the configured model. To keep those on a local model, turn on offline mode.
            </p>
            <ConfigSourceHint configKey="analysis_mode" source={config.analysis_mode_source} />
            {/* AIC-05: samples against the floor, the model in service, Train now.
                Replaces a banner that hard-coded "/ 200" and implied a model
                would train by itself (nothing ever called the trainer). */}
            <MLTrainingCard isAdmin={isAdmin} />
            {/* AI-F1 honesty caveat: below the human-label floor, ML mode imitates
                the LLM's own labels — do not claim it learns from corrections. */}
            {(form.analysis_mode === 'ml' || form.analysis_mode === 'auto') &&
              mlAvailable && mlMaturity !== 'human_calibrated' && (
              <div className="flex flex-col gap-1 px-3 py-2 rounded-lg bg-[var(--status-broken-bg)]/10 border border-[var(--status-broken-bd)]/20 text-xs text-[var(--ui-warning-ink)]">
                <span className="font-medium">ML classifier is in bootstrap mode (LLM-imitating).</span>
                <span className="text-[var(--color-text-muted)]">
                  The current model was trained mostly on the LLM&apos;s own high-confidence
                  verdicts, not on human-verified labels
                  ({mlHumanLabels} of {mlHumanFloor} human
                  labels needed). Until your team confirms or corrects more verdicts,
                  ML mode largely reproduces the LLM&apos;s behavior rather than learning
                  from your corrections. Label composition is tracked per model on the
                  AI Evaluation dashboard.
                </span>
              </div>
            )}
          </div>

          <ModelStatusCard
            status={modelStatus}
            loading={modelStatusLoading}
            failed={Boolean(modelStatusError)}
            onRefresh={() => { void refreshModelStatus() }}
            isAdmin={isAdmin}
          />

          {/* LLM Provider */}
          <div className="card space-y-4">
            <h3 className="text-sm font-semibold text-[var(--color-text)]">LLM Provider</h3>
            <div className="grid grid-cols-2 gap-4">
              <div>
                <Field label="Provider" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <select id={id} value={form.llm_provider ?? ''} onChange={e => upd('llm_provider', e.target.value)} disabled={!isAdmin}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50">
                      {LLM_PROVIDERS.map(p => <option key={p} value={p}>{p}</option>)}
                    </select>
                  )}
                </Field>
              </div>
              <div>
                <Field label="Model" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <input id={id} value={form.llm_model ?? ''} onChange={e => upd('llm_model', e.target.value)} disabled={!isAdmin}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50"
                      placeholder="e.g. qwen2.5:7b" />
                  )}
                </Field>
              </div>
              <div>
                <Field label="Temperature (0.0 - 2.0)" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <input id={id} type="number" step="0.1" min="0" max="2" value={form.llm_temperature ?? 0.1} disabled={!isAdmin}
                      onChange={e => upd('llm_temperature', parseFloat(e.target.value))}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
                  )}
                </Field>
              </div>
              <div>
                <Field label="Max Tokens" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <input id={id} type="number" min="256" max="32768" value={form.llm_max_tokens ?? 4096} disabled={!isAdmin}
                      onChange={e => upd('llm_max_tokens', parseInt(e.target.value))}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
                  )}
                </Field>
              </div>
            </div>
          </div>

          {/* Embedding (W12 SRCH-02): the embedder of every Chroma collection. A change re-embeds into new
              collections while search keeps the generation in use; the block under the fields says which is in
              use, what is configured, and a build's progress (contract §2.4). The heading stays verbatim:
              settings-two-column-forms.spec.ts pairs it with LLM Provider. */}
          <div className="card space-y-4">
            <h3 className="text-sm font-semibold text-[var(--color-text)]">Embedding</h3>
            <div className="grid grid-cols-2 gap-4">
              <div>
                <Field label="Provider" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <select id={id} value={providerValue(form.embedding_provider)} onChange={e => updEmbedding('embedding_provider', e.target.value)} disabled={!isAdmin}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50">
                      {providerOptions(form.embedding_provider, embeddingOffline).map(o => (
                        <option key={o.value} value={o.value} disabled={o.disabled} title={o.title}>{o.label}</option>
                      ))}
                    </select>
                  )}
                </Field>
              </div>
              {/* The model takes the card's full width: at half width (≈ 190 px of text at 1280 on DejaVu) a
                  name like nomic-embed-text:v1.5 was cut off. The title carries the whole name as well. */}
              <div className="col-span-2" data-embedding-model-field="">
                <Field label="Model" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <input id={id} value={bundledEmbedder ? DEFAULT_EMBEDDING_MODEL : (form.embedding_model ?? '')} readOnly={bundledEmbedder}
                      onChange={e => updEmbedding('embedding_model', e.target.value)} disabled={!isAdmin}
                      title={bundledEmbedder ? DEFAULT_EMBEDDING_MODEL : (form.embedding_model || undefined)}
                      placeholder={bundledEmbedder ? undefined : EMBEDDING_MODEL_PLACEHOLDER}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50 read-only:text-[var(--color-text-muted)]" />
                  )}
                </Field>
              </div>
            </div>
            <EmbeddingIndexStatus
              index={embedding.index}
              pollFailed={Boolean(embedding.error)}
              isAdmin={isAdmin}
              warning={embedderEdited}
              saveRefusal={embeddingRefusal}
              onIndex={next => { setEmbeddingRefusal(null); void embedding.show(next) }}
            />
          </div>

          {/* Pipeline Settings */}
          <div className="card space-y-4">
            <h3 className="text-sm font-semibold text-[var(--color-text)]">Pipeline Settings</h3>
            {/* items-end: in a half-width card (P5) a wrapped label keeps the inputs level.
                The source hints sit in their own row (self-start), so a long hint
                under one input cannot push the other input out of line. */}
            <div className="grid grid-cols-2 items-end gap-x-4 gap-y-1">
              <div>
                <Field label="Confidence Threshold (0-100)" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <input id={id} type="number" min="0" max="100" value={form.ai_confidence_threshold ?? 80} disabled={!isAdmin}
                      onChange={e => upd('ai_confidence_threshold', parseInt(e.target.value))}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
                  )}
                </Field>
              </div>
              <div>
                <Field label="Timeout (seconds)" labelClassName="block text-xs text-[var(--color-text-muted)] mb-1">
                  {id => (
                    <input id={id} type="number" min={String(TIMEOUT_MIN_SECONDS)} max="1800" value={form.ai_timeout_seconds ?? 300} disabled={!isAdmin}
                      onChange={e => upd('ai_timeout_seconds', parseInt(e.target.value))}
                      className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
                  )}
                </Field>
              </div>
              <div className="self-start">
                <ConfigSourceHint
                  configKey="ai_confidence_threshold"
                  source={config.ai_confidence_threshold_source}
                  note={THRESHOLD_NOTE}
                />
              </div>
              <div className="self-start">
                <ConfigSourceHint
                  configKey="ai_timeout_seconds"
                  source={config.ai_timeout_seconds_source}
                  note={TIMEOUT_NOTE}
                  testId="timeout-hint"
                />
              </div>
            </div>
            <div className="flex flex-wrap items-start gap-6">
              {/* AI_OFFLINE_MODE in the environment is a hard ceiling on outbound
                  LLM egress: this toggle can tighten it, never loosen it. When the
                  env pins it on, the control is disabled and says why — silently
                  accepting a click the backend will refuse (409) is how an operator
                  ends up believing cloud LLM is enabled when it is not. */}
              <label
                className={`flex items-center gap-2 text-sm text-[var(--color-text-secondary)] ${
                  offlinePinned ? 'cursor-not-allowed' : 'cursor-pointer'
                }`}
                title={offlinePinned ? OFFLINE_PINNED_REASON : undefined}
              >
                <input type="checkbox" checked={form.ai_offline_mode ?? true} disabled={!isAdmin || offlinePinned}
                  onChange={e => upd('ai_offline_mode', e.target.checked)}
                  className="rounded bg-[var(--color-bg-secondary)] border-[var(--color-border-light)]" />
                Offline Mode (air-gapped, Ollama only)
                {offlinePinned && (
                  <span className={`text-2xs font-medium px-1.5 py-0.5 rounded border ${OK_CLS}`}>
                    Pinned by environment
                  </span>
                )}
              </label>
              <div className="max-w-xs">
                <label className="flex items-center gap-2 text-sm text-[var(--color-text-secondary)] cursor-pointer">
                  <input type="checkbox" checked={form.deep_investigation_enabled ?? true} disabled={!isAdmin}
                    onChange={e => upd('deep_investigation_enabled', e.target.checked)}
                    className="rounded bg-[var(--color-bg-secondary)] border-[var(--color-border-light)]" />
                  Deep Investigation
                </label>
                <ConfigSourceHint
                  configKey="deep_investigation_enabled"
                  source={config.deep_investigation_enabled_source}
                  note={DEEP_TOGGLE_NOTE}
                />
              </div>
            </div>
            {offlinePinned && (
              <p
                className="text-xs text-[var(--color-text-muted)]"
                data-testid="offline-mode-pinned-note"
              >
                {OFFLINE_PINNED_REASON}
              </p>
            )}
          </div>

          {/* Knowledge RAG */}
          <div className="card space-y-4">
            <h3 className="text-sm font-semibold text-[var(--color-text)]">Knowledge-Grounded Generation</h3>
            <p className="text-xs text-[var(--color-text-muted)]">
              Enable RAG-based test case generation from Jira stories, Confluence pages, uploaded documents, and approved URLs.
            </p>
            <label className={`flex items-start gap-3 p-3 rounded-lg border cursor-pointer transition-colors ${
              form.knowledge_rag_enabled
                ? 'border-[var(--color-ring)] bg-[var(--color-ring)]/5'
                : 'border-[var(--color-border)] hover:border-[var(--color-border-light)]'
            } ${!isAdmin ? 'opacity-50 cursor-not-allowed' : ''}`}>
              <input
                type="checkbox"
                checked={form.knowledge_rag_enabled ?? false}
                onChange={e => upd('knowledge_rag_enabled', e.target.checked)}
                disabled={!isAdmin}
                className="mt-0.5 rounded bg-[var(--color-bg-secondary)] border-[var(--color-border-light)]"
              />
              <div>
                <span className="text-sm font-medium text-[var(--color-text)]">Enable Knowledge RAG</span>
                {config.knowledge_rag_enabled ? (
                  <span className="ml-2 text-2xs font-medium px-1.5 py-0.5 rounded bg-[var(--status-passed-bg)]/20 text-[var(--ui-success-ink)]">Active</span>
                ) : (
                  <span className="ml-2 text-2xs font-medium px-1.5 py-0.5 rounded bg-[var(--color-bg-hover)]/20 text-[var(--color-text-secondary)]">Disabled</span>
                )}
                <p className="text-xs text-[var(--color-text-muted)] mt-0.5">
                  When enabled, QA engineers can generate test cases from synced requirement sources
                  under Test cases &gt; More &gt; Knowledge. Feature flags can limit it to listed projects.
                </p>
              </div>
            </label>

            {/* The evaluator matters only while the rag_faithfulness_gate flag
                scores cases; with it off, say so instead of offering a choice
                that does nothing. */}
            <div className="space-y-2 border-t border-[var(--color-border)] pt-3" data-testid="faithfulness-evaluator">
              <div className="flex flex-wrap items-center gap-2">
                <h4 className="text-xs font-semibold text-[var(--color-text-secondary)]">Faithfulness evaluator</h4>
                {config.rag_faithfulness_gate_enabled && evaluatorInUse && (
                  <span
                    className={`text-2xs font-medium px-1.5 py-0.5 rounded border ${OK_CLS}`}
                    data-testid="faithfulness-evaluator-in-use"
                  >
                    In use: {evaluatorInUse.label}
                  </span>
                )}
              </div>
              {config.rag_faithfulness_gate_enabled ? (
                <>
                  <p className="text-xs text-[var(--color-text-muted)]">
                    Scores each knowledge-generated case against its citations. A case that scores
                    too low waits for review instead of being auto-accepted.
                  </p>
                  {FAITHFULNESS_EVALUATORS.map(ev => (
                    <label
                      key={ev.value}
                      className={`flex items-start gap-3 p-3 rounded-lg border cursor-pointer transition-colors ${
                        (form.rag_faithfulness_evaluator ?? 'ollama') === ev.value
                          ? 'border-[var(--color-ring)] bg-[var(--color-ring)]/5'
                          : 'border-[var(--color-border)] hover:border-[var(--color-border-light)]'
                      } ${!isAdmin ? 'opacity-50 cursor-not-allowed' : ''}`}
                    >
                      <input
                        type="radio"
                        name="rag_faithfulness_evaluator"
                        value={ev.value}
                        checked={(form.rag_faithfulness_evaluator ?? 'ollama') === ev.value}
                        onChange={() => upd('rag_faithfulness_evaluator', ev.value)}
                        disabled={!isAdmin}
                        className="mt-0.5"
                      />
                      <div>
                        <span className="text-sm font-medium text-[var(--color-text)]">{ev.label}</span>
                        <p className="text-xs text-[var(--color-text-muted)] mt-0.5">{ev.desc}</p>
                      </div>
                    </label>
                  ))}
                  {evaluatorNote && (
                    <div
                      className={`flex items-start gap-2 px-3 py-2 rounded-lg border text-xs ${WARN_CLS}`}
                      data-testid="faithfulness-evaluator-note"
                    >
                      <AlertTriangle className="mt-0.5 h-4 w-4 flex-shrink-0" aria-hidden="true" />
                      <span>{evaluatorNote}</span>
                    </div>
                  )}
                </>
              ) : (
                <p className="text-xs text-[var(--color-text-muted)]" data-testid="faithfulness-gate-off">
                  Not in use: the <code>rag_faithfulness_gate</code> feature flag is off, so generated
                  cases are not scored. Turn it on in{' '}
                  <Link to="/settings/feature-flags" className="text-[var(--color-accent)] hover:underline">
                    Feature Flags
                  </Link>{' '}
                  to choose the evaluator.
                </p>
              )}
            </div>
          </div>

          {/* API Keys */}
          <div className="card space-y-4 xl:col-span-2">
            <h3 className="text-sm font-semibold text-[var(--color-text)]">Cloud API Keys</h3>
            <div className="grid grid-cols-2 gap-4">
              <div>
                <label htmlFor="ai-secret-0" className="block text-xs text-[var(--color-text-muted)] mb-1">OpenAI API Key {config.openai_key_set && <span className="text-[var(--status-passed)]">(set)</span>}</label>
                <input id="ai-secret-0" type="password" placeholder={config.openai_key_set ? '••••••••' : 'sk-...'} disabled={!isAdmin}
                  onChange={e => upd('openai_api_key', e.target.value || undefined)}
                  className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
              </div>
              <div>
                <label htmlFor="ai-secret-1" className="block text-xs text-[var(--color-text-muted)] mb-1">Google API Key {config.google_key_set && <span className="text-[var(--status-passed)]">(set)</span>}</label>
                <input id="ai-secret-1" type="password" placeholder={config.google_key_set ? '••••••••' : 'AIza...'} disabled={!isAdmin}
                  onChange={e => upd('google_api_key', e.target.value || undefined)}
                  className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
              </div>
              <div>
                <label htmlFor="ai-secret-2" className="block text-xs text-[var(--color-text-muted)] mb-1">Anthropic API Key {config.anthropic_key_set && <span className="text-[var(--status-passed)]">(set)</span>}</label>
                <input id="ai-secret-2" type="password" placeholder={config.anthropic_key_set ? '••••••••' : 'sk-ant-...'} disabled={!isAdmin}
                  onChange={e => upd('anthropic_api_key', e.target.value || undefined)}
                  className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
              </div>
              <div>
                <label htmlFor="ai-secret-3" className="block text-xs text-[var(--color-text-muted)] mb-1">OpenRouter API Key {config.openrouter_key_set && <span className="text-[var(--status-passed)]">(set)</span>}</label>
                <input id="ai-secret-3" type="password" placeholder={config.openrouter_key_set ? '••••••••' : 'sk-or-v1-...'} disabled={!isAdmin}
                  onChange={e => upd('openrouter_api_key', e.target.value || undefined)}
                  className="w-full bg-[var(--color-bg-card)] border border-[var(--color-border)] text-[var(--color-text)] text-sm rounded px-3 py-2 disabled:opacity-50" />
              </div>
            </div>
            <p className="text-xs text-[var(--color-text-muted)]">API keys are stored securely and never returned in responses.</p>
          </div>
        </div>

        {isAdmin && (
          <button type="submit" disabled={saving}
            className="btn-primary flex items-center gap-2">
            <Save className="h-4 w-4" /> {saving ? 'Saving…' : 'Save Configuration'}
          </button>
        )}
      </form>
    </div>
  )
}
