// pages/Replay.tsx — "is it safe to switch models?"
import { useState, useCallback, useEffect, useRef } from "react"
import type { AppContext } from "../App"
import { apiFetch, apiPost } from "../lib/api"
import { useToast } from "../components/Toast"

interface Worst { span_id: string; input: string; original_output: string; candidate_output: string; orig: number; cand: number }
interface Report {
  summary: { n: number; avg_orig: number; avg_cand: number; mean_diff: number; ci_low: number | null; ci_high: number | null
             pass_rate_orig: number; pass_rate_cand: number; better: number; worse: number; same: number }
  verdict: { status: "better" | "safe" | "worse" | "inconclusive" | "too_few"; text: string }
  cost: { candidate_per_1k: number | null; original_per_1k: number | null; saving_pct: number | null; candidate_price_known: boolean }
  latency_ms: { original_avg: number | null; candidate_avg: number | null }
  worst: Worst[]; errors: number; first_error: string | null; notes: string[]
}
interface Replay { replay_id: string; status: "running" | "completed" | "failed"; model: string
                   progress: { done: number | null; total: number | null }; report: Report | null; error: string | null }

const PRESETS = ["groq/openai/gpt-oss-20b", "groq/openai/gpt-oss-120b", "anthropic/claude-haiku-5-5", "openai/gpt-4o-mini"]
const COLOR: Record<string, string> = { better: "var(--p0)", safe: "var(--p0)", worse: "var(--r0)", inconclusive: "var(--a0)", too_few: "var(--a0)" }
const TITLE: Record<string, string> = { better: "LOOKS BETTER", safe: "SAFE TO SWITCH", worse: "DO NOT SWITCH", inconclusive: "NOT CLEAR YET", too_few: "TOO FEW TRACES" }

const pct = (x: number) => `${Math.round(x * 100)}%`
const money = (x: number | null) => (x === null ? "unknown" : `$${x.toFixed(x < 1 ? 3 : 2)}`)

function Stat({ label, from, to }: { label: string; from: string; to: string }) {
  return (
    <div style={{ background: "var(--base)", border: "1px solid var(--b1)", borderRadius: "var(--r1)", padding: "10px 12px" }}>
      <div style={{ fontFamily: "var(--f-mono)", fontSize: "8px", color: "var(--t3)", letterSpacing: "0.14em", marginBottom: 6 }}>{label}</div>
      <div style={{ fontFamily: "var(--f-mono)", fontSize: "15px", color: "var(--t0)" }}>
        {from} <span style={{ color: "var(--t3)" }}>→</span> {to}
      </div>
    </div>
  )
}

export default function ReplayPage({ apiKey, apiUrl }: AppContext) {
  const toast = useToast()
  const [model, setModel]     = useState(PRESETS[0])
  const [samples, setSamples] = useState(30)
  const [hours, setHours]     = useState(168)
  const [system, setSystem]   = useState("")
  const [run, setRun]         = useState<Replay | null>(null)
  const [busy, setBusy]       = useState(false)
  const timer = useRef<number | undefined>(undefined)

  useEffect(() => () => window.clearTimeout(timer.current), [])

  const poll = useCallback((id: string) => {
    timer.current = window.setTimeout(async () => {
      try {
        const d = await apiFetch<Replay>(`${apiUrl}/api/replay/${id}`, apiKey)
        setRun(d)
        if (d.status === "running") poll(id)
        else setBusy(false)
      } catch (e) {
        setBusy(false)
        toast.show(`Lost the replay: ${e instanceof Error ? e.message : "unknown error"}`, "error")
      }
    }, 2500)
  }, [apiUrl, apiKey, toast])

  const start = useCallback(async () => {
    setBusy(true); setRun(null)
    try {
      const r = await apiPost<{ replay_id: string; total: number }>(`${apiUrl}/api/replay/run`, apiKey,
        { model, samples, since_hours: hours, system })
      setRun({ replay_id: r.replay_id, status: "running", model, progress: { done: 0, total: r.total }, report: null, error: null })
      poll(r.replay_id)
    } catch (e) {
      setBusy(false)
      toast.show(e instanceof Error ? e.message : "Could not start the replay", "error")
    }
  }, [apiUrl, apiKey, model, samples, hours, system, poll, toast])

  const rep = run?.report
  const s = rep?.summary

  return (
    <div style={{ padding: "18px 20px", maxWidth: 980 }}>
      <h1 style={{ fontFamily: "var(--f-display)", fontSize: "18px", fontWeight: 700, color: "var(--t0)", margin: "0 0 2px" }}>Replay</h1>
      <p style={{ fontFamily: "var(--f-mono)", fontSize: "9px", color: "var(--t3)", letterSpacing: "0.08em", margin: "0 0 16px" }}>
        [RPL] RE-RUN REAL TRAFFIC ON ANOTHER MODEL BEFORE YOU SWITCH
      </p>

      <div className="panel" style={{ padding: 14, marginBottom: 14 }}>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 10 }}>
          <input className="field" style={{ flex: "2 1 260px" }} list="replay-models" value={model}
                 onChange={e => setModel(e.target.value)} placeholder="provider/model"/>
          <datalist id="replay-models">{PRESETS.map(p => <option key={p} value={p}/>)}</datalist>
          <label style={{ fontFamily: "var(--f-mono)", fontSize: 10, color: "var(--t3)" }}>TRACES
            <input className="field" type="number" min={5} max={50} value={samples} style={{ width: 80, marginLeft: 6 }}
                   onChange={e => setSamples(Math.max(1, Math.min(50, +e.target.value || 1)))}/>
          </label>
          <label style={{ fontFamily: "var(--f-mono)", fontSize: 10, color: "var(--t3)" }}>LAST
            <select className="field" value={hours} style={{ width: "auto", marginLeft: 6 }} onChange={e => setHours(+e.target.value)}>
              <option value={24}>24 hours</option><option value={168}>7 days</option><option value={720}>30 days</option>
            </select>
          </label>
          <button className="btn btn-p" onClick={start} disabled={busy || !model.includes("/")} style={{ padding: "6px 16px" }}>
            {busy ? "REPLAYING…" : "▶ REPLAY"}
          </button>
        </div>
        <textarea className="field" rows={2} value={system} onChange={e => setSystem(e.target.value)}
                  placeholder="Optional: overrides the system prompt recorded by the SDK (capture_messages). Leave empty to use the recorded one, or none if traces have no recorded conversation" style={{ width: "100%", resize: "vertical" }}/>
        <p style={{ fontFamily: "var(--f-mono)", fontSize: 9, color: "var(--t3)", margin: "8px 0 0" }}>
          Sends the sampled inputs and outputs to the candidate's provider and the judge. The server needs that provider's API key.
        </p>
      </div>

      {run?.status === "running" && (
        <div className="panel" style={{ padding: 14, fontFamily: "var(--f-mono)", fontSize: 11, color: "var(--t1)" }}>
          Replaying on {run.model}… {run.progress.done ?? 0}/{run.progress.total ?? "?"}
        </div>
      )}
      {run?.status === "failed" && (
        <div className="panel" style={{ padding: 14, color: "var(--r0)", fontFamily: "var(--f-mono)", fontSize: 11 }}>
          Replay failed: {run.error}
        </div>
      )}

      {rep && s && (
        <>
          <div className="panel" style={{ padding: 16, marginBottom: 12, borderLeft: `3px solid ${COLOR[rep.verdict.status]}` }}>
            <div style={{ fontFamily: "var(--f-mono)", fontSize: 12, fontWeight: 700, color: COLOR[rep.verdict.status], letterSpacing: "0.12em" }}>
              {TITLE[rep.verdict.status]}
            </div>
            <p style={{ fontFamily: "var(--f-data)", fontSize: 13, color: "var(--t0)", margin: "6px 0 0", lineHeight: 1.5 }}>{rep.verdict.text}</p>
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))", gap: 8, marginBottom: 12 }}>
            <Stat label="AVERAGE SCORE" from={s.avg_orig.toFixed(1)} to={s.avg_cand.toFixed(1)}/>
            <Stat label="PASS RATE" from={pct(s.pass_rate_orig)} to={pct(s.pass_rate_cand)}/>
            <Stat label="COST PER 1,000 (ESTIMATE)" from={money(rep.cost.original_per_1k)} to={money(rep.cost.candidate_per_1k)}/>
            <Stat label="LATENCY" from={rep.latency_ms.original_avg ? `${Math.round(rep.latency_ms.original_avg)}ms` : "—"}
                  to={rep.latency_ms.candidate_avg ? `${Math.round(rep.latency_ms.candidate_avg)}ms` : "—"}/>
          </div>
          <p style={{ fontFamily: "var(--f-mono)", fontSize: 10, color: "var(--t2)", margin: "0 0 12px" }}>
            {s.n} traces: {s.better} better · {s.same} about the same · {s.worse} worse
            {rep.errors > 0 && ` · ${rep.errors} could not be replayed (${rep.first_error})`}
            {!rep.cost.candidate_price_known && " · no price known for this model, set MODEL_PRICES_JSON"}
          </p>

          {rep.worst.length > 0 && (
            <div className="panel" style={{ padding: 0, marginBottom: 12 }}>
              <div className="panel-accent"/>
              <div className="panel-header"><span className="panel-label">WHERE IT GOT WORSE</span></div>
              {rep.worst.map(w => (
                <div key={w.span_id} style={{ padding: "12px 14px", borderBottom: "1px solid var(--b1)" }}>
                  <div style={{ fontFamily: "var(--f-mono)", fontSize: 10, color: "var(--r0)", marginBottom: 6 }}>
                    {w.orig.toFixed(0)} → {w.cand.toFixed(0)} · {w.input}
                  </div>
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8, fontFamily: "var(--f-data)", fontSize: 11, color: "var(--t1)" }}>
                    <div><b style={{ color: "var(--t3)" }}>NOW</b><br/>{w.original_output}</div>
                    <div><b style={{ color: "var(--t3)" }}>CANDIDATE</b><br/>{w.candidate_output}</div>
                  </div>
                </div>
              ))}
            </div>
          )}
          <ul style={{ fontFamily: "var(--f-mono)", fontSize: 9, color: "var(--t3)", lineHeight: 1.7, paddingLeft: 16 }}>
            {rep.notes.map(n => <li key={n}>{n}</li>)}
          </ul>
        </>
      )}
    </div>
  )
}
