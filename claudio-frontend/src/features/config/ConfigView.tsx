import { useEffect, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Save, RotateCcw, Play, AlertTriangle, History, Cpu } from 'lucide-react'
import { api } from '../../api/client'
import type {
  AppConfig,
  ConfigHistoryEntry,
  LlmTestResult,
  ModelProfile,
  ModelProfileHealth,
  VersionResponse,
} from '../../api/types'
import ConnectionSection from './ConnectionSection'

type SetField = <K extends keyof AppConfig>(k: K, v: AppConfig[K]) => void
type TestMut = {
  mutate: (llm: AppConfig['llm']) => void
  isPending: boolean
  data?: LlmTestResult
}

// The MCP ``command`` is an argv list on the wire but a single editable string in
// the form. Normalize at both boundaries: join the list into a string on load,
// split the string back into a list on save.
const commandToString = (cmd: unknown): string =>
  Array.isArray(cmd) ? cmd.join(' ') : ((cmd as string | undefined) ?? '')

const stringToCommand = (s: string): string[] => s.split(/\s+/).filter(Boolean)

export default function ConfigView() {
  const [tab, setTab] = useState<'connection' | 'llm' | 'models' | 'agent' | 'mcp' | 'memory' | 'danger'>(
    'connection',
  )
  const [draft, setDraft] = useState<AppConfig | null>(null)
  const [restartNeeded, setRestartNeeded] = useState(false)
  const [message, setMessage] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null)
  const queryClient = useQueryClient()

  const configQ = useQuery({
    queryKey: ['config'],
    queryFn: () => api.get<{ config: AppConfig; generation: number }>('/config'),
  })

  useEffect(() => {
    if (configQ.data && !draft) {
      const cfg = configQ.data.config
      setDraft({
        ...cfg,
        model_profiles: cfg.model_profiles ?? {},
        roles: cfg.roles ?? { primary: null, worker: null, fast: null },
        agent: {
          ...cfg.agent,
          auto_routing_enabled: cfg.agent.auto_routing_enabled ?? false,
          subagent_approval_mode: cfg.agent.subagent_approval_mode ?? 'one_gate',
        },
        mcp: {
          ...cfg.mcp,
          servers: (cfg.mcp.servers ?? []).map((s) => ({
            ...s,
            command: commandToString(s.command),
          })),
        },
      })
    }
  }, [configQ.data, draft])

  const saveMut = useMutation({
    mutationFn: (cfg: AppConfig) => {
      const payload = {
        ...cfg,
        mcp: {
          ...cfg.mcp,
          servers: (cfg.mcp.servers ?? []).map((s) => ({
            ...s,
            command: stringToCommand(s.command ?? ''),
          })),
        },
      }
      return api.put<{ restart_required: string[]; changed_keys: string[]; warnings?: string[] }>(
        '/config',
        payload,
      )
    },
    onSuccess: (res) => {
      const needs = (res.restart_required ?? []).length > 0
      setRestartNeeded(needs)
      const warns = res.warnings ?? []
      const base = needs
        ? `Saved. Restart required for: ${(res.restart_required ?? []).join(', ')}`
        : 'Saved.'
      setMessage({
        kind: warns.length > 0 ? 'err' : 'ok',
        text:
          warns.length > 0
            ? `${base} Warnings: ${warns.join(' ')}`
            : base,
      })
      queryClient.invalidateQueries({ queryKey: ['config'] })
    },
    onError: (e: Error) => setMessage({ kind: 'err', text: e.message }),
  })

  const testMut = useMutation({
    mutationFn: (llm: AppConfig['llm']) =>
      api.post<LlmTestResult>('/config/llm/test', { llm }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['model-health'] }),
    onError: (e: Error) => setMessage({ kind: 'err', text: e.message }),
  })

  const historyQ = useQuery({
    queryKey: ['config-history'],
    queryFn: () => api.get<{ history: ConfigHistoryEntry[] }>('/config/history'),
  })

  const restoreMut = useMutation({
    mutationFn: (id: number) =>
      api.post<{ restart_required: string[] }>(`/config/restore`, { id }),
    onSuccess: (res) => {
      setDraft(null)
      setRestartNeeded((res.restart_required ?? []).length > 0)
      queryClient.invalidateQueries({ queryKey: ['config'] })
      setMessage({ kind: 'ok', text: 'Config restored.' })
    },
    onError: (e: Error) => setMessage({ kind: 'err', text: e.message }),
  })

  const restartMut = useMutation({
    mutationFn: () => api.post('/agent/restart'),
    onSuccess: () => {
      setRestartNeeded(false)
      setMessage({ kind: 'ok', text: 'Agent restarted.' })
      queryClient.invalidateQueries()
    },
    onError: (e: Error) => setMessage({ kind: 'err', text: e.message }),
  })

  const set = <K extends keyof AppConfig>(key: K, value: AppConfig[K]) =>
    setDraft((d) => (d ? { ...d, [key]: value } : d))

  return (
    <div className="flex h-full flex-col">
      <div className="border-b border-black/10 bg-white px-4 py-3">
        <div className="flex gap-1 overflow-x-auto">
          {(['connection', 'llm', 'models', 'agent', 'mcp', 'memory', 'danger'] as const).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={`rounded-lg px-3 py-1.5 text-sm font-medium capitalize ${
                tab === t ? 'bg-brand text-white' : 'text-black/60 hover:bg-black/5'
              }`}
            >
              {t === 'mcp'
                ? 'MCP Servers'
                : t === 'memory'
                  ? 'Self-Improvement'
                  : t === 'connection'
                    ? 'Connection'
                    : t}
            </button>
          ))}
        </div>
      </div>

      {message && (
        <div
          className={`px-4 py-2 text-sm ${
            message.kind === 'ok' ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700'
          }`}
        >
          {message.text}
        </div>
      )}
      {restartNeeded && (
        <div className="flex items-center gap-3 bg-amber-50 px-4 py-2 text-sm text-amber-800">
          <AlertTriangle size={16} />
          Changes require an agent restart.
          <button
            onClick={() => restartMut.mutate()}
            className="ml-auto rounded-lg bg-amber-600 px-3 py-1 text-xs font-semibold text-white"
          >
            Restart now
          </button>
        </div>
      )}

      <div className="scroll-thin flex-1 overflow-y-auto p-4">
        {tab === 'connection' && <ConnectionSection />}
        {tab !== 'connection' && !draft && (
          <div className="flex h-full items-center justify-center text-sm text-black/40">
            Loading configuration…
          </div>
        )}
        {tab === 'llm' && draft && (
          <LlmSection draft={draft} setDraft={set} testMut={testMut} />
        )}
        {tab === 'models' && draft && (
          <ModelsSection draft={draft} setDraft={set} />
        )}
        {tab === 'agent' && draft && <AgentSection draft={draft} setDraft={set} />}
        {tab === 'mcp' && draft && <McpSection draft={draft} setDraft={set} />}
        {tab === 'memory' && draft && <SelfImprovementSection draft={draft} setDraft={set} />}
        {tab === 'danger' && <DangerSection />}
      </div>

      {tab !== 'danger' && tab !== 'connection' && draft && (
        <div className="border-t border-black/10 bg-white p-3">
          <button
            onClick={() => saveMut.mutate(draft)}
            disabled={saveMut.isPending}
            className="flex w-full items-center justify-center gap-2 rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-white disabled:opacity-50 md:w-auto"
          >
            <Save size={16} /> Save configuration
          </button>
        </div>
      )}
    </div>
  )
}

function Field({
  label,
  children,
  hint,
}: {
  label: string
  children: React.ReactNode
  hint?: string
}) {
  return (
    <label className="block mb-3">
      <span className="mb-1 block text-xs font-medium text-black/60">{label}</span>
      {children}
      {hint && <span className="mt-0.5 block text-[11px] text-black/40">{hint}</span>}
    </label>
  )
}

const inputCls =
  'w-full rounded-lg border border-black/15 bg-white px-3 py-2 text-sm outline-none focus:border-brand'

function LlmSection({
  draft,
  setDraft,
  testMut,
}: {
  draft: AppConfig
  setDraft: SetField
  testMut: TestMut
}) {
  const llm = draft.llm
  const upd = (patch: Partial<AppConfig['llm']>) => setDraft('llm', { ...llm, ...patch })

  return (
    <div className="max-w-xl">
      <div className="grid grid-cols-1 gap-x-4 sm:grid-cols-2">
        <Field label="Model">
          <input
            className={inputCls}
            value={llm.model}
            onChange={(e) => upd({ model: e.target.value })}
          />
        </Field>
        <Field label="Base URL">
          <input
            className={inputCls}
            value={llm.base_url}
            onChange={(e) => upd({ base_url: e.target.value })}
          />
        </Field>
        <Field label="API key" hint="Stored locally; never returned by the API.">
          <input
            className={inputCls}
            type="password"
            value={llm.api_key}
            onChange={(e) => upd({ api_key: e.target.value })}
          />
        </Field>
        <Field label="Fallback model">
          <input
            className={inputCls}
            value={llm.fallback_model ?? ''}
            onChange={(e) => upd({ fallback_model: e.target.value || null })}
          />
        </Field>
        <Field label="Temperature">
          <input
            className={inputCls}
            type="number"
            step="0.1"
            value={llm.temperature}
            onChange={(e) => upd({ temperature: Number(e.target.value) })}
          />
        </Field>
        <Field label="Max tokens">
          <input
            className={inputCls}
            type="number"
            value={llm.max_tokens}
            onChange={(e) => upd({ max_tokens: Number(e.target.value) })}
          />
        </Field>
        <Field
          label="Context window"
          hint="Total tokens the model can hold (input + output). Set to your server's real limit; requests are kept under it automatically."
        >
          <input
            className={inputCls}
            type="number"
            value={llm.context_window ?? draft.agent.context_window}
            onChange={(e) => upd({ context_window: Number(e.target.value) })}
          />
        </Field>
        <Field label="Timeout (s)">
          <input
            className={inputCls}
            type="number"
            value={llm.timeout_seconds}
            onChange={(e) => upd({ timeout_seconds: Number(e.target.value) })}
          />
        </Field>
        <Field label="Retry attempts">
          <input
            className={inputCls}
            type="number"
            value={llm.retry_attempts}
            onChange={(e) => upd({ retry_attempts: Number(e.target.value) })}
          />
        </Field>
        <Field label="Price input / Mtok (USD)">
          <input
            className={inputCls}
            type="number"
            step="0.01"
            value={llm.price_input_per_mtok}
            onChange={(e) => upd({ price_input_per_mtok: Number(e.target.value) })}
          />
        </Field>
        <Field label="Price output / Mtok (USD)">
          <input
            className={inputCls}
            type="number"
            step="0.01"
            value={llm.price_output_per_mtok}
            onChange={(e) => upd({ price_output_per_mtok: Number(e.target.value) })}
          />
        </Field>
      </div>

      <button
        onClick={() => testMut.mutate(llm)}
        disabled={testMut.isPending}
        className="mt-2 flex items-center gap-2 rounded-lg border border-brand px-4 py-2 text-sm font-semibold text-brand disabled:opacity-50"
      >
        <Play size={16} /> Test connection
      </button>
      {testMut.data && (
        <div
          className={`mt-2 text-sm ${
            (testMut.data as LlmTestResult).ok ? 'text-green-700' : 'text-red-600'
          }`}
        >
          {(testMut.data as LlmTestResult).ok
            ? `OK — ${(testMut.data as LlmTestResult).latency_ms} ms`
            : `Failed: ${(testMut.data as LlmTestResult).error}`}
        </div>
      )}
    </div>
  )
}

function ModelsSection({
  draft,
  setDraft,
}: {
  draft: AppConfig
  setDraft: SetField
}) {
  const queryClient = useQueryClient()
  const profiles = draft.model_profiles ?? {}
  const roles = draft.roles ?? { primary: null, worker: null, fast: null }
  const [testResults, setTestResults] = useState<Record<string, LlmTestResult>>({})
  const [testing, setTesting] = useState<string | null>(null)
  const healthQ = useQuery({
    queryKey: ['model-health'],
    queryFn: () =>
      api.get<{ profiles: Record<string, ModelProfileHealth> }>('/config/models/health'),
  })
  const primaryHealth = healthQ.data?.profiles.llm

  const profileNames = Object.keys(profiles)

  const setProfiles = (p: Record<string, ModelProfile>) => setDraft('model_profiles', p)

  const patchProfile = (name: string, patch: Partial<ModelProfile>) =>
    setProfiles({ ...profiles, [name]: { ...profiles[name], ...patch } })

  const removeProfile = (name: string) => {
    const next: Record<string, ModelProfile> = {}
    for (const k of Object.keys(profiles)) if (k !== name) next[k] = profiles[k]
    setProfiles(next)
    // Drop any role that pointed at the removed profile so it falls back to llm.
    const cleared = { ...roles }
    ;(['primary', 'worker', 'fast'] as const).forEach((r) => {
      if (cleared[r] === name) cleared[r] = null
    })
    setDraft('roles', cleared)
  }

  const addProfile = () => {
    let name = 'profile'
    let i = 1
    while (name in profiles) {
      i += 1
      name = `profile-${i}`
    }
    setProfiles({
      ...profiles,
      [name]: {
        label: name,
        provider: 'openai',
        model: '',
        base_url: '',
        api_key: 'local',
        temperature: 0.2,
        max_tokens: 8192,
        context_window: 32768,
        price_input_per_mtok: 0,
        price_output_per_mtok: 0,
        timeout_seconds: 120,
      },
    })
  }

  const testProfile = async (name: string) => {
    const p = profiles[name]
    setTesting(name)
    try {
      const res = await api.post<LlmTestResult>('/config/llm/test', {
        profile: name,
        llm: { base_url: p.base_url, model: p.model, api_key: p.api_key },
      })
      setTestResults((prev) => ({ ...prev, [name]: res }))
      queryClient.invalidateQueries({ queryKey: ['model-health'] })
    } catch (e) {
      setTestResults((prev) => ({
        ...prev,
        [name]: { ok: false, error: (e as Error).message },
      }))
      queryClient.invalidateQueries({ queryKey: ['model-health'] })
    } finally {
      setTesting(null)
    }
  }

  const setRole = (role: 'primary' | 'worker' | 'fast', value: string) =>
    setDraft('roles', { ...roles, [role]: value || null })

  const badRoles = (['primary', 'worker', 'fast'] as const).filter(
    (r) => roles[r] && !(roles[r] as string in profiles),
  )

  const roleOptions = (current: string | null) => (
    <>
      <option value="">(fall back to llm section)</option>
      {profileNames.map((n) => (
        <option key={n} value={n}>
          {profiles[n]?.label || n}
        </option>
      ))}
      {current && !(current in profiles) && <option value={current}>{current} (missing)</option>}
    </>
  )

  return (
    <div className="max-w-3xl">
      {primaryHealth && (
        <div className="mb-3 rounded-lg border border-black/10 px-3 py-2 text-sm">
          Primary model health: <strong>{primaryHealth.status}</strong>
          {primaryHealth.latency_ms != null ? ` · ${primaryHealth.latency_ms} ms` : ''}
          {primaryHealth.error_code ? ` · ${primaryHealth.error_code}` : ''}
        </div>
      )}
      <div className="mb-4 rounded-lg border border-black/10 bg-black/[0.02] p-3">
        <div className="mb-2 text-sm font-semibold text-black/70">Roles</div>
        <p className="mb-3 text-xs text-black/50">
          Assign a configured profile to each role. A role left on the fallback
          uses the <code>llm</code> section, so a single-model setup needs none
          of these.
        </p>
        <div className="grid grid-cols-1 gap-x-4 sm:grid-cols-3">
          <Field label="Primary">
            <select
              className={inputCls}
              value={roles.primary ?? ''}
              onChange={(e) => setRole('primary', e.target.value)}
            >
              {roleOptions(roles.primary)}
            </select>
          </Field>
          <Field label="Worker">
            <select
              className={inputCls}
              value={roles.worker ?? ''}
              onChange={(e) => setRole('worker', e.target.value)}
            >
              {roleOptions(roles.worker)}
            </select>
          </Field>
          <Field label="Fast">
            <select
              className={inputCls}
              value={roles.fast ?? ''}
              onChange={(e) => setRole('fast', e.target.value)}
            >
              {roleOptions(roles.fast)}
            </select>
          </Field>
        </div>
        {badRoles.length > 0 && (
          <div className="mt-2 flex items-center gap-2 text-xs text-amber-700">
            <AlertTriangle size={14} />
            Role(s) point at a profile that is not defined:{' '}
            {badRoles.map((r) => roles[r]).join(', ')}
          </div>
        )}
      </div>

      {profileNames.length === 0 && (
        <div className="mb-3 text-sm text-black/40">
          No extra model profiles configured. The primary model is the{' '}
          <code>llm</code> section.
        </div>
      )}

      {profileNames.map((name) => {
        const p = profiles[name]
        const res = testResults[name]
        return (
          <div key={name} className="mb-3 rounded-lg border border-black/10 p-3">
            <div className="mb-2 flex items-center justify-between">
              <span className="font-mono text-sm font-semibold text-black/70">{name}</span>
              <button
                onClick={() => removeProfile(name)}
                className="text-xs text-red-500 hover:underline"
              >
                Remove
              </button>
            </div>
            <div className="grid grid-cols-1 gap-x-4 sm:grid-cols-2">
              <Field label="Label">
                <input
                  className={inputCls}
                  value={p.label}
                  onChange={(e) => patchProfile(name, { label: e.target.value })}
                />
              </Field>
              <Field label="Provider">
                <input
                  className={inputCls}
                  value={p.provider}
                  onChange={(e) => patchProfile(name, { provider: e.target.value })}
                />
              </Field>
              <Field label="Model">
                <input
                  className={inputCls}
                  value={p.model}
                  onChange={(e) => patchProfile(name, { model: e.target.value })}
                />
              </Field>
              <Field label="Base URL">
                <input
                  className={inputCls}
                  value={p.base_url ?? ''}
                  onChange={(e) => patchProfile(name, { base_url: e.target.value })}
                />
              </Field>
              <Field label="API key" hint="Stored locally; never returned by the API.">
                <input
                  className={inputCls}
                  type="password"
                  value={p.api_key}
                  onChange={(e) => patchProfile(name, { api_key: e.target.value })}
                />
              </Field>
              <Field label="Context window">
                <input
                  className={inputCls}
                  type="number"
                  value={p.context_window}
                  onChange={(e) => patchProfile(name, { context_window: Number(e.target.value) })}
                />
              </Field>
              <Field label="Temperature">
                <input
                  className={inputCls}
                  type="number"
                  step="0.1"
                  value={p.temperature}
                  onChange={(e) => patchProfile(name, { temperature: Number(e.target.value) })}
                />
              </Field>
              <Field label="Max tokens">
                <input
                  className={inputCls}
                  type="number"
                  value={p.max_tokens}
                  onChange={(e) => patchProfile(name, { max_tokens: Number(e.target.value) })}
                />
              </Field>
              <Field label="Timeout (s)">
                <input
                  className={inputCls}
                  type="number"
                  value={p.timeout_seconds}
                  onChange={(e) => patchProfile(name, { timeout_seconds: Number(e.target.value) })}
                />
              </Field>
              <Field label="Price input / Mtok (USD)">
                <input
                  className={inputCls}
                  type="number"
                  step="0.01"
                  value={p.price_input_per_mtok}
                  onChange={(e) =>
                    patchProfile(name, { price_input_per_mtok: Number(e.target.value) })
                  }
                />
              </Field>
              <Field label="Price output / Mtok (USD)">
                <input
                  className={inputCls}
                  type="number"
                  step="0.01"
                  value={p.price_output_per_mtok}
                  onChange={(e) =>
                    patchProfile(name, { price_output_per_mtok: Number(e.target.value) })
                  }
                />
              </Field>
            </div>
            <button
              onClick={() => testProfile(name)}
              disabled={testing === name}
              className="mt-2 flex items-center gap-2 rounded-lg border border-brand px-4 py-2 text-sm font-semibold text-brand disabled:opacity-50"
            >
              <Play size={16} /> Test this profile
            </button>
            {res && (
              <div
                className={`mt-2 text-sm ${res.ok ? 'text-green-700' : 'text-red-600'}`}
              >
                {res.ok
                  ? `OK — ${res.latency_ms} ms`
                  : `Failed: ${res.error}`}
              </div>
            )}
            {healthQ.data?.profiles[name] && (
              <div className="mt-1 text-xs text-black/50">
                Runtime health: {healthQ.data.profiles[name].status}
                {healthQ.data.profiles[name].latency_ms != null
                  ? ` · ${healthQ.data.profiles[name].latency_ms} ms`
                  : ''}
                {healthQ.data.profiles[name].error_code
                  ? ` · ${healthQ.data.profiles[name].error_code}`
                  : ''}
              </div>
            )}
          </div>
        )
      })}

      <button
        onClick={addProfile}
        className="rounded-lg border border-brand px-4 py-2 text-sm font-semibold text-brand"
      >
        Add model profile
      </button>
    </div>
  )
}

function AgentSection({
  draft,
  setDraft,
}: {
  draft: AppConfig
  setDraft: SetField
}) {
  const agent = draft.agent
  const upd = (patch: Partial<AppConfig['agent']>) => setDraft('agent', { ...agent, ...patch })
  const versionQ = useQuery({
    queryKey: ['version'],
    queryFn: () => api.get<VersionResponse>('/version'),
    staleTime: 30_000,
  })
  const allTools = [
    'read_file',
    'write_file',
    'edit_file',
    'list_dir',
    'run_command',
    'web_fetch',
    'web_search',
    'todo_write',
    'rewind_files',
    'delegate_task',
  ]

  const toggleTool = (name: string) => {
    const enabled = agent.tools.enabled.includes(name)
      ? agent.tools.enabled.filter((t) => t !== name)
      : [...agent.tools.enabled, name]
    upd({ tools: { ...agent.tools, enabled } })
  }

  return (
    <div className="max-w-xl">
      <div className="mb-4 rounded-lg border border-black/10 bg-black/[0.02] p-3">
        <div className="mb-2 flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-black/45">
          <Cpu size={13} /> Engine
        </div>
        {versionQ.isLoading && <div className="text-sm text-black/40">Loading engine info…</div>}
        {versionQ.isError && (
          <div className="text-sm text-red-700">
            {(versionQ.error as Error).message || 'Could not load engine info.'}
          </div>
        )}
        {versionQ.data && (
          <>
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
              <dt className="text-black/50">Backend</dt>
              <dd className="font-mono text-xs">{versionQ.data.backend || 'unknown'}</dd>
              <dt className="text-black/50">Engine</dt>
              <dd className="font-mono text-xs">{versionQ.data.engine || 'unknown'}</dd>
              <dt className="text-black/50">Engine version</dt>
              <dd className="font-mono text-xs">
                {versionQ.data.engine_error ? 'failed to start' : versionQ.data.engine_version || 'unknown'}
              </dd>
              <dt className="text-black/50">Protocol</dt>
              <dd className="font-mono text-xs">{versionQ.data.protocol ?? 'unknown'}</dd>
            </dl>
            {versionQ.data.engine_error && (
              <div className="mt-2 rounded-md border border-red-200 bg-red-50 px-2.5 py-2 text-xs text-red-800">
                <div className="font-semibold">Engine failed to start</div>
                <div className="mt-0.5 whitespace-pre-wrap">{versionQ.data.engine_error}</div>
              </div>
            )}
            {Object.keys(versionQ.data.engine_capabilities ?? {}).length > 0 && (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {Object.entries(versionQ.data.engine_capabilities).map(([name, enabled]) => (
                  <span
                    key={name}
                    className={`rounded-full px-2 py-0.5 text-[11px] ${
                      enabled ? 'bg-green-100 text-green-800' : 'bg-black/5 text-black/40'
                    }`}
                  >
                    {enabled ? '✓' : '✕'} {name.replace(/_/g, ' ')}
                  </span>
                ))}
              </div>
            )}
          </>
        )}
      </div>
      <div className="grid grid-cols-1 gap-x-4 sm:grid-cols-2">
        <Field label="Agent name">
          <input
            className={inputCls}
            value={agent.name}
            onChange={(e) => upd({ name: e.target.value })}
          />
        </Field>
        <Field label="Approval mode">
          <select
            className={inputCls}
            value={agent.approval_mode}
            onChange={(e) =>
              upd({ approval_mode: e.target.value as AppConfig['agent']['approval_mode'] })
            }
          >
            <option value="on_request">On request</option>
            <option value="always">Always ask</option>
            <option value="off">Off</option>
          </select>
        </Field>
        <Field
          label="Delegated worker approvals"
          hint="Passthrough pauses the worker on each approval-requiring action. One gate asks once before delegation."
        >
          <select
            className={inputCls}
            value={agent.subagent_approval_mode}
            onChange={(e) =>
              upd({
                subagent_approval_mode:
                  e.target.value as AppConfig['agent']['subagent_approval_mode'],
              })
            }
          >
            <option value="one_gate">One gate per delegation</option>
            <option value="passthrough">Passthrough each worker approval</option>
          </select>
        </Field>
        <label className="flex items-center gap-2 text-sm sm:col-span-2">
          <input
            type="checkbox"
            checked={agent.auto_routing_enabled}
            onChange={(e) => upd({ auto_routing_enabled: e.target.checked })}
          />
          <span>
            Route simple, no-tool requests with the fast model
            <span className="ml-1 text-xs text-black/45">
              (requires a fast role; uncertain requests stay on primary)
            </span>
          </span>
        </label>
        <Field label="Max turns">
          <input
            className={inputCls}
            type="number"
            value={agent.max_turns}
            onChange={(e) => upd({ max_turns: Number(e.target.value) })}
          />
        </Field>
        <Field label="Max budget (USD)">
          <input
            className={inputCls}
            type="number"
            step="0.5"
            value={agent.max_budget_usd}
            onChange={(e) => upd({ max_budget_usd: Number(e.target.value) })}
          />
        </Field>
        <Field label="Context window">
          <input
            className={inputCls}
            type="number"
            value={agent.context_window}
            onChange={(e) => upd({ context_window: Number(e.target.value) })}
          />
        </Field>
        <Field label="Compaction reserve">
          <input
            className={inputCls}
            type="number"
            value={agent.compaction_reserve}
            onChange={(e) => upd({ compaction_reserve: Number(e.target.value) })}
          />
        </Field>
        <Field label="Max output chars">
          <input
            className={inputCls}
            type="number"
            value={agent.max_output_chars}
            onChange={(e) => upd({ max_output_chars: Number(e.target.value) })}
          />
        </Field>
        <Field
          label="Default workspace dir"
          hint="Used for new sessions started without an explicit workspace. Each session keeps its own workspace once created."
        >
          <input
            className={inputCls}
            value={agent.default_workspace_dir}
            onChange={(e) => upd({ default_workspace_dir: e.target.value })}
          />
        </Field>
        <Field
          label="Allowed workspace roots"
          hint="Comma-separated. A workspace must fall inside one of these. Empty disables the check."
        >
          <input
            className={inputCls}
            value={(agent.workspace_allowed_roots ?? []).join(', ')}
            onChange={(e) =>
              upd({
                workspace_allowed_roots: e.target.value
                  .split(',')
                  .map((s) => s.trim())
                  .filter(Boolean),
              })
            }
          />
        </Field>
        <Field
          label="Skills dir"
          hint="Folder of Agent Skills (each a directory with a SKILL.md)."
        >
          <input
            className={inputCls}
            value={agent.skills_dir}
            onChange={(e) => upd({ skills_dir: e.target.value })}
          />
        </Field>
      </div>

      <label className="mt-1 flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={agent.skills_enabled}
          onChange={(e) => upd({ skills_enabled: e.target.checked })}
        />
        <span>Enable Agent Skills (adds list_skills / load_skill / read_skill_resource)</span>
      </label>

      <div className="mt-2">
        <div className="mb-1 text-xs font-medium text-black/60">Enabled tools</div>
        <div className="grid grid-cols-2 gap-1 sm:grid-cols-3">
          {allTools.map((t) => (
            <label key={t} className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={agent.tools.enabled.includes(t)}
                onChange={() => toggleTool(t)}
              />
              <span className="font-mono text-xs">{t}</span>
            </label>
          ))}
        </div>
      </div>
    </div>
  )
}

function McpSection({
  draft,
  setDraft,
}: {
  draft: AppConfig
  setDraft: SetField
}) {
  const servers = draft.mcp.servers
  const upd = (list: AppConfig['mcp']['servers']) => setDraft('mcp', { servers: list })

  const add = () =>
    upd([
      ...servers,
      { id: `server-${servers.length + 1}`, transport: 'stdio', command: '', enabled: false },
    ])

  const patch = (i: number, p: Partial<AppConfig['mcp']['servers'][number]>) =>
    upd(servers.map((s, idx) => (idx === i ? { ...s, ...p } : s)))

  const remove = (i: number) => upd(servers.filter((_, idx) => idx !== i))

  return (
    <div className="max-w-2xl">
      {servers.length === 0 && (
        <div className="mb-3 text-sm text-black/40">No MCP servers configured.</div>
      )}
      {servers.map((s, i) => (
        <div key={i} className="mb-3 rounded-lg border border-black/10 p-3">
          <div className="grid grid-cols-1 gap-x-4 sm:grid-cols-2">
            <Field label="ID">
              <input className={inputCls} value={s.id} onChange={(e) => patch(i, { id: e.target.value })} />
            </Field>
            <Field label="Transport">
              <select
                className={inputCls}
                value={s.transport}
                onChange={(e) =>
                  patch(i, { transport: e.target.value as AppConfig['mcp']['servers'][number]['transport'] })
                }
              >
                <option value="stdio">stdio</option>
                <option value="sse">sse</option>
                <option value="streamable_http">streamable_http</option>
              </select>
            </Field>
            {s.transport === 'stdio' ? (
              <Field label="Command">
                <input
                  className={inputCls}
                  value={s.command ?? ''}
                  onChange={(e) => patch(i, { command: e.target.value })}
                />
              </Field>
            ) : (
              <Field label="URL">
                <input
                  className={inputCls}
                  value={s.url ?? ''}
                  onChange={(e) => patch(i, { url: e.target.value })}
                />
              </Field>
            )}
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={s.enabled}
                onChange={(e) => patch(i, { enabled: e.target.checked })}
              />
              Enabled
            </label>
          </div>
          <button
            onClick={() => remove(i)}
            className="mt-2 text-xs text-red-500 hover:underline"
          >
            Remove
          </button>
        </div>
      ))}
      <button
        onClick={add}
        className="rounded-lg border border-brand px-4 py-2 text-sm font-semibold text-brand"
      >
        Add MCP server
      </button>
    </div>
  )
}

function DangerSection() {
  const [confirm, setConfirm] = useState(false)
  const clearMut = useMutation<{ ok: boolean }, Error>({
    mutationFn: () => api.post<{ ok: boolean }>('/sessions/clear'),
    onSuccess: () => {
      setConfirm(false)
    },
  })
  return (
    <div className="max-w-xl">
      <div className="rounded-lg border border-red-200 bg-red-50 p-4">
        <div className="flex items-center gap-2 text-sm font-semibold text-red-700">
          <AlertTriangle size={16} /> Danger zone
        </div>
        <p className="mt-1 text-sm text-red-600">
          This permanently deletes all chat sessions and their history.
        </p>
        {confirm ? (
          <div className="mt-3 flex gap-2">
            <button
              onClick={() => clearMut.mutate()}
              className="rounded-lg bg-red-600 px-4 py-2 text-sm font-semibold text-white"
            >
              Yes, delete everything
            </button>
            <button
              onClick={() => setConfirm(false)}
              className="rounded-lg border border-black/15 px-4 py-2 text-sm"
            >
              Cancel
            </button>
          </div>
        ) : (
          <button
            onClick={() => setConfirm(true)}
            className="mt-3 rounded-lg border border-red-300 px-4 py-2 text-sm font-semibold text-red-600"
          >
            Clear all sessions
          </button>
        )}
        {clearMut.data && (
          <div className="mt-2 text-xs text-green-700">All sessions cleared.</div>
        )}
      </div>
    </div>
  )
}

function SelfImprovementSection({
  draft,
  setDraft,
}: {
  draft: AppConfig
  setDraft: SetField
}) {
  const si = draft.self_improvement
  const upd = (patch: Partial<AppConfig['self_improvement']>) =>
    setDraft('self_improvement', { ...si, ...patch })

  return (
    <div className="max-w-xl">
      <p className="mb-3 text-sm text-black/50">
        Claudio can learn from its own runs: capture a lesson after each session,
        then periodically distill recurring lessons into skills. Off by default.
      </p>

      <label className="mb-3 flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={si.enabled}
          onChange={(e) => upd({ enabled: e.target.checked })}
        />
        <span>Enable self-improvement (master switch)</span>
      </label>

      <label className="mb-3 flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={si.capture_enabled}
          onChange={(e) => upd({ capture_enabled: e.target.checked })}
        />
        <span>Capture learnings after each run</span>
      </label>

      <label className="mb-3 flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={si.auto_promote}
          onChange={(e) => upd({ auto_promote: e.target.checked })}
        />
        <span>Auto-promote distilled skills without approval</span>
      </label>
      {si.auto_promote && (
        <div className="mb-3 flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-800">
          <AlertTriangle size={14} className="mt-0.5 shrink-0" />
          Auto-promote writes model-generated content into the live skill catalog
          without review. Only enable this on a trusted host.
        </div>
      )}

      <div className="grid grid-cols-1 gap-x-4 sm:grid-cols-2">
        <Field label="Consolidation schedule" hint="cron, evaluated in UTC">
          <input
            className={inputCls}
            value={si.consolidation_schedule}
            onChange={(e) => upd({ consolidation_schedule: e.target.value })}
          />
        </Field>
        <Field label="Promotion threshold" hint="recurrence count needed to promote">
          <input
            className={inputCls}
            type="number"
            min={1}
            value={si.promotion_threshold}
            onChange={(e) => upd({ promotion_threshold: Number(e.target.value) })}
          />
        </Field>
        <Field label="Max learnings" hint="episodic store cap (prune oldest)">
          <input
            className={inputCls}
            type="number"
            min={1}
            value={si.max_learnings}
            onChange={(e) => upd({ max_learnings: Number(e.target.value) })}
          />
        </Field>
        <Field label="Retention days" hint="prune raw learnings older than this">
          <input
            className={inputCls}
            type="number"
            min={1}
            value={si.retention_days}
            onChange={(e) => upd({ retention_days: Number(e.target.value) })}
          />
        </Field>
        <Field label="Max auto-generated skills" hint="bloat guard for the skill catalog">
          <input
            className={inputCls}
            type="number"
            min={0}
            value={si.max_auto_skills}
            onChange={(e) => upd({ max_auto_skills: Number(e.target.value) })}
          />
        </Field>
      </div>
    </div>
  )
}
