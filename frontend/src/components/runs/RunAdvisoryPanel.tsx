import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { getRunAdvisory, type AdvisorySignal, type RunAdvisoryResponse } from '@/services/runAdvisoryService'
import { copyTextToClipboard } from '@/utils/clipboard'
import {
  advisoryBrief, advisorySignalFacts, dispositions, insufficientReasons, signalLabels, type Disposition,
} from './runAdvisoryBrief'

function signalKey(signal: AdvisorySignal) {
  return signal.kind + ':' + signal.source_id
}

export default function RunAdvisoryPanel({
  leftId, rightId, suiteName,
}: {
  leftId: string
  rightId: string
  suiteName?: string | null
}) {
  const [evidence, setEvidence] = useState<RunAdvisoryResponse | null>(null)
  const [selected, setSelected] = useState<AdvisorySignal | null>(null)
  const [disposition, setDisposition] = useState<Disposition | ''>('')
  const [pending, setPending] = useState(false)
  const [notice, setNotice] = useState('')
  const request = useRef<AbortController | null>(null)
  useEffect(() => () => request.current?.abort(), [])

  const brief = evidence && selected && disposition ? advisoryBrief(evidence, selected, disposition) : ''

  async function load(copy = false) {
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    setPending(true)
    setNotice('')
    try {
      const fresh = await getRunAdvisory(leftId, rightId, suiteName, controller.signal)
      if (controller.signal.aborted) return
      setEvidence(fresh)
      if (copy && selected && disposition) {
        const source = fresh.signals.find((signal) => signalKey(signal) === signalKey(selected))
        const freshBrief = fresh.state === 'ready' && source ? advisoryBrief(fresh, source, disposition) : ''
        // A completed review applies to the exact content it previewed.
        if (
          freshBrief && freshBrief === brief && source?.suite_name === selected.suite_name &&
          fresh.scope.suite_name === evidence?.scope.suite_name &&
          fresh.scope.branch === evidence?.scope.branch &&
          fresh.scope.environment === evidence?.scope.environment &&
          !controller.signal.aborted
        ) {
          const copied = await copyTextToClipboard(freshBrief)
          if (!controller.signal.aborted) {
            setNotice(copied ? 'Evidence brief copied.' : 'Clipboard unavailable. Try copying again.')
          }
          return
        }
        setNotice('Evidence changed. Review it again before copying.')
      }
      setSelected(null)
      setDisposition('')
    } catch {
      if (!controller.signal.aborted) {
        setEvidence(null)
        setSelected(null)
        setDisposition('')
        setNotice('Advisory evidence is unavailable. Check access or try again.')
      }
    } finally {
      if (!controller.signal.aborted) setPending(false)
    }
  }

  return (
    <section aria-label="Advisory test evidence" className="rounded-lg border border-[var(--color-border)] p-4 space-y-3">
      <h2 className="text-sm font-semibold m-0">Advisory test evidence</h2>
      <button type="button" className="btn-outline text-xs" disabled={pending} onClick={() => void load()}>
        {evidence ? 'Refresh advisory evidence' : 'Load advisory evidence'}
      </button>
      {pending && <p role="status" className="text-xs m-0">Checking advisory evidence.</p>}
      {notice && <p role="status" className="text-xs m-0">{notice}</p>}
      {evidence?.state === 'insufficient' && (
        <p className="text-xs m-0">Insufficient evidence. {evidence.reason && insufficientReasons[evidence.reason]}</p>
      )}
      {evidence?.denominators && (
        <p className="text-xs m-0">
          {evidence.denominators.baseline_tests} baseline tests, {evidence.denominators.target_tests} target tests,
          {' '}{evidence.denominators.matched_tests} matched.
        </p>
      )}
      {evidence?.state === 'no_signals' && (
        <p className="text-xs m-0">No advisory signals were observed in this scope.</p>
      )}
      {evidence?.state === 'ready' && (
        <>
          <p className="text-xs m-0">Showing {evidence.signals.length} of {evidence.total_signals} recorded signals.</p>
          <ul className="max-h-60 overflow-y-auto space-y-2 m-0 p-0 list-none">
            {evidence.signals.map((signal) => (
              <li key={signalKey(signal)}>
                <button
                  type="button"
                  className="btn-outline text-xs max-w-full break-words text-left"
                  disabled={pending}
                  aria-pressed={selected !== null && signalKey(selected) === signalKey(signal)}
                  onClick={() => {
                    setSelected(signal)
                    setDisposition('')
                    setNotice('')
                  }}
                >
                  {signalLabels[signal.kind].label} · {signal.suite_name}
                  {' · '}{(signal.target_test_id ?? signal.baseline_test_id ?? signal.source_id).slice(0, 8)}
                </button>
              </li>
            ))}
          </ul>
        </>
      )}
      {selected && (
        <div className="space-y-2 text-xs">
          <p className="m-0">{signalLabels[selected.kind].observed}</p>
          <dl className="space-y-1 m-0">
            {advisorySignalFacts(selected).map(([label, value]) => (
              <div key={label} className="flex flex-wrap gap-x-2">
                <dt className="font-medium">{label}</dt>
                <dd className="m-0 break-all">{value}</dd>
              </div>
            ))}
            <div className="space-y-1">
              <dt className="font-medium">Review check</dt>
              <dd className="m-0">{signalLabels[selected.kind].reviewCheck}</dd>
            </div>
          </dl>
          <div className="flex flex-wrap gap-3">
            {selected.baseline_test_id && (
              <Link className="underline" to={`/runs/${leftId}/tests/${selected.baseline_test_id}`}>
                {selected.kind === 'missing_suite' ? 'Open sample baseline result' : 'Open baseline result'}
              </Link>
            )}
            {selected.target_test_id && (
              <Link className="underline" to={`/runs/${rightId}/tests/${selected.target_test_id}`}>
                Open target result
              </Link>
            )}
          </div>
          <label className="block">
            Reviewer disposition
            <select
              className="ml-2 rounded border border-[var(--color-border)] bg-[var(--color-bg-input)]"
              value={disposition}
              disabled={pending}
              onChange={(event) => {
                setDisposition(event.target.value as Disposition | '')
                setNotice('')
              }}
            >
              <option value="">Choose a disposition</option>
              {Object.entries(dispositions).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          {brief && (
            <pre aria-label="Evidence brief preview" className="m-0 whitespace-pre-wrap break-words">{brief}</pre>
          )}
          <button type="button" className="btn-primary text-xs" disabled={!brief || pending} onClick={() => void load(true)}>
            Copy evidence brief
          </button>
        </div>
      )}
    </section>
  )
}
