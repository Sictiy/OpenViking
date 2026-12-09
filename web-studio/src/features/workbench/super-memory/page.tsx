import { useAppConnection } from '#/features/connection/hooks/use-app-connection'
import {
  getOvResult,
  isOvClientError,
  ovClient,
} from '#/shared/api/ov-client/index'
import { ErrorMessage } from '#/shared/components/error-message'
import { Badge } from '#/shared/ui/badge'
import { Button } from '#/shared/ui/button'
import { Card, CardContent, CardFooter, CardHeader } from '#/shared/ui/card'
import { Checkbox } from '#/shared/ui/checkbox'
import { Input } from '#/shared/ui/input'
import { Textarea } from '#/shared/ui/textarea'
import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { RefreshCwIcon, SearchIcon } from 'lucide-react'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { MemoryHistory } from './memory-history'
import { MemoryImport } from './memory-import'

const PAGE_SIZE = 20
const MEMORIES_URL = '/api/v1/super-memory/memories'
const KINDS = [
  'memory',
  'skill',
  'resource',
  'trajectory',
  'experience',
] as const
const PRIORITIES = ['P0', 'P1', 'P2'] as const
const STATES = ['active', 'dormant', 'stale'] as const
const VLM_PROVIDERS = ['openai', 'azure', 'volcengine', 'kimi', 'glm', 'litellm'] as const
const FILTER_OPTIONS = [
  { name: 'kind', values: KINDS },
  { name: 'priority', values: PRIORITIES },
  { name: 'state', values: STATES },
] as const
const SELECT_CLASS =
  'h-9 max-w-full rounded-md border border-input bg-background px-3 text-sm focus-visible:ring-2 focus-visible:ring-ring'

type MemoryCard = {
  id: string
  project: string | null
  l0: string
  l1: string
  l2: string
  kind: (typeof KINDS)[number]
  priority: (typeof PRIORITIES)[number]
  resident: boolean
  state: (typeof STATES)[number]
  updated_at: number
  expires_at?: number | null
  utility?: number
  tags?: string[]
  paths?: string[]
  invalidated_reason?: string
  superseded_by?: string
}

type MemoryPage = { items: MemoryCard[]; projects: string[]; total: number }

type SuperMemoryStatus = {
  model_extraction: boolean
  semantic_backend: 'local' | 'provider' | 'lexical'
  semantic_model: string | null
  queue_pending: number
  queue_failed: number
  codex_history_scan?: boolean
}

type VlmSettings = {
  provider: string
  model: string
  api_base: string
  api_key_configured: boolean
  extra_headers: Record<string, string>
}

type VlmSettingsForm = {
  provider: string
  model: string
  api_base: string
  api_key: string
  clear_api_key: boolean
  extra_headers: Record<string, string>
}

const VLM_SETTINGS_URL = '/api/v1/super-memory/settings/vlm'

export function SuperMemoryPage() {
  const { identityScopeKey } = useAppConnection()
  return <MemoryLibrary key={identityScopeKey} scopeKey={identityScopeKey} />
}

function MemoryLibrary({ scopeKey }: { scopeKey: string }) {
  const { t, i18n } = useTranslation('superMemory')
  const queryClient = useQueryClient()
  const [draft, setDraft] = useState('')
  const [keyword, setKeyword] = useState('')
  const [scope, setScope] = useState('all')
  const [filters, setFilters] = useState({ kind: '', priority: '', state: '' })
  const [pinnedOnly, setPinnedOnly] = useState(false)
  const [offset, setOffset] = useState(0)
  const [showCreate, setShowCreate] = useState(false)
  const [showImport, setShowImport] = useState(false)
  const [showVlmSettings, setShowVlmSettings] = useState(false)
  const [clearApiKey, setClearApiKey] = useState(false)
  const [apiKey, setApiKey] = useState('')
  const [vlmFormError, setVlmFormError] = useState('')
  const project = scope === 'all' ? undefined : scope.slice(1)
  const query = {
    project,
    query: keyword,
    kind: filters.kind || undefined,
    priority: filters.priority || undefined,
    state: filters.state || undefined,
    resident: pinnedOnly ? true : undefined,
    offset,
    limit: PAGE_SIZE,
  }
  const memories = useQuery({
    queryKey: ['super-memory', scopeKey, query],
    queryFn: ({ signal }) =>
      getOvResult<MemoryPage>(
        ovClient.client.get({ url: MEMORIES_URL, query, signal }),
      ),
    placeholderData: keepPreviousData,
    retry: false,
  })
  const status = useQuery({
    queryKey: ['super-memory-status', scopeKey],
    queryFn: ({ signal }) =>
      getOvResult<SuperMemoryStatus>(
        ovClient.client.get({ url: '/api/v1/super-memory/status', signal }),
      ),
    retry: false,
  })
  const invalidateMemories = () =>
    queryClient.invalidateQueries({ queryKey: ['super-memory'] })
  const createMemory = useMutation({
    mutationFn: (fields: FormData) => {
      const l0 = String(fields.get('l0')).trim()
      const l1 = String(fields.get('l1')).trim() || l0
      return getOvResult(
        ovClient.client.post({
          url: MEMORIES_URL,
          body: {
            l0,
            l1,
            l2: String(fields.get('l2')).trim() || l1,
            project: fields.get('project') || null,
            kind: fields.get('kind'),
            priority: fields.get('priority'),
          },
        }),
      )
    },
    onSuccess: () => {
      setShowCreate(false)
      return invalidateMemories()
    },
  })
  const vlmSettings = useQuery({
    queryKey: ['super-memory-vlm-settings', scopeKey],
    queryFn: ({ signal }) =>
      getOvResult<VlmSettings>(
        ovClient.client.get({ url: VLM_SETTINGS_URL, signal }),
      ),
    enabled: showVlmSettings,
    retry: false,
  })
  const updateVlmSettings = useMutation({
    mutationFn: (form: VlmSettingsForm) =>
      getOvResult<VlmSettings>(
        ovClient.client.put({ url: VLM_SETTINGS_URL, body: form }),
      ),
    onSuccess: async () => {
      setApiKey('')
      setClearApiKey(false)
      setVlmFormError('')
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['super-memory-vlm-settings'] }),
        status.refetch(),
      ])
    },
  })
  const testVlmSettings = useMutation({
    mutationFn: (form: VlmSettingsForm) =>
      getOvResult<{ connected: boolean }>(
        ovClient.client.post({ url: `${VLM_SETTINGS_URL}/test`, body: form }),
      ),
  })
  const changeMemory = useMutation({
    mutationFn: ({
      item,
      action,
    }: {
      item: MemoryCard
      action: 'pin' | 'delete'
    }) => {
      const url = `${MEMORIES_URL}/${encodeURIComponent(item.id)}`
      const itemProject = item.project ?? ''
      return getOvResult(
        action === 'pin'
          ? ovClient.client.put({
              url: `${url}/resident`,
              body: { project: itemProject, pinned: !item.resident },
            })
          : ovClient.client.delete({ url, query: { project: itemProject } }),
      )
    },
    onSuccess: invalidateMemories,
  })
  const loading = memories.isPending || memories.isPlaceholderData
  const data = loading ? undefined : memories.data
  const runtime = status.isSuccess ? status.data : undefined
  const projects = Array.from(
    new Set([
      ...(memories.data?.projects ?? []),
      ...(project ? [project] : []),
    ]),
  )
  const formatter = new Intl.DateTimeFormat(i18n.resolvedLanguage, {
    dateStyle: 'medium',
    timeStyle: 'short',
  })
  const utilityFormatter = new Intl.NumberFormat(i18n.resolvedLanguage, {
    signDisplay: 'always',
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })
  const readVlmForm = (form: HTMLFormElement): VlmSettingsForm | undefined => {
    try {
      const fields = new FormData(form)
      const provider = String(fields.get('provider'))
      if (clearApiKey && provider !== 'litellm') {
        setVlmFormError(t('vlm.clearApiKeyRequiresLitellm'))
        return undefined
      }
      const extraHeaders = JSON.parse(
        String(fields.get('extra_headers') || '{}'),
      )
      if (
        !extraHeaders ||
        Array.isArray(extraHeaders) ||
        typeof extraHeaders !== 'object' ||
        Object.values(extraHeaders).some((value) => typeof value !== 'string')
      ) {
        throw new Error()
      }
      setVlmFormError('')
      return {
        provider,
        model: String(fields.get('model')),
        api_base: String(fields.get('api_base')),
        api_key: apiKey,
        clear_api_key: clearApiKey,
        extra_headers: extraHeaders,
      }
    } catch {
      setVlmFormError(t('vlm.invalidHeaders'))
      return undefined
    }
  }

  return (
    <section className="mx-auto grid w-full min-w-0 max-w-5xl gap-5">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-semibold">{t('title')}</h1>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="outline"
            disabled={memories.isFetching}
            onClick={() => {
              if (offset) setOffset(0)
              else void memories.refetch()
              void status.refetch()
            }}
          >
            <RefreshCwIcon />
            {t('refresh')}
          </Button>
          <Button
            variant="outline"
            aria-expanded={showImport}
            onClick={() => setShowImport(!showImport)}
          >
            {t('imports.title')}
          </Button>
          <Button
            aria-expanded={showCreate}
            disabled={createMemory.isPending}
            onClick={() => {
              createMemory.reset()
              setShowCreate(!showCreate)
            }}
          >
            {t('newMemory')}
          </Button>
        </div>
      </header>
      <div hidden={!showImport}>
        <MemoryImport
          project={project}
          projects={projects}
          scopeKey={scopeKey}
          scanCodex={runtime?.codex_history_scan === true}
        />
      </div>
      {runtime && (
        <div className="grid gap-3">
          <div role="status" className="flex flex-wrap items-center gap-2">
            <Badge variant="outline">
              {t(
                runtime.model_extraction
                  ? 'status.autoExtraction'
                  : 'status.explicitOnly',
              )}
            </Badge>
            <Badge
              variant="outline"
              className="h-auto min-h-5 max-w-full whitespace-normal"
            >
              <span className="wrap-anywhere">
                {t(`status.recall.${runtime.semantic_backend}`)}
                {runtime.semantic_model && ` · ${runtime.semantic_model}`}
              </span>
            </Badge>
            {(runtime.queue_pending > 0 || runtime.queue_failed > 0) && (
              <span className="text-xs text-muted-foreground">
                {t('status.queue', {
                  pending: runtime.queue_pending,
                  failed: runtime.queue_failed,
                })}
              </span>
            )}
            <Button
              size="sm"
              variant="outline"
              aria-expanded={showVlmSettings}
              onClick={() => {
                updateVlmSettings.reset()
                testVlmSettings.reset()
                setShowVlmSettings(!showVlmSettings)
              }}
            >
              {t('vlm.openSettings')}
            </Button>
          </div>
          {showVlmSettings && (
            <Card size="sm">
              <CardContent>
                {vlmSettings.isPending && (
                  <p role="status" className="text-sm text-muted-foreground">
                    {t('loading')}
                  </p>
                )}
                {vlmSettings.isError && <ErrorMessage error={vlmSettings.error} />}
                {vlmSettings.data && (
                  <form
                    className="grid gap-3"
                    onSubmit={(event) => {
                      event.preventDefault()
                      const settings = readVlmForm(event.currentTarget)
                      if (settings) updateVlmSettings.mutate(settings)
                    }}
                  >
                    <div className="grid gap-3 sm:grid-cols-3">
                      <label className="grid gap-1.5 text-sm">
                        {t('vlm.provider')}
                        <select
                          name="provider"
                          defaultValue={vlmSettings.data.provider}
                          className={SELECT_CLASS}
                        >
                          {VLM_PROVIDERS.map((provider) => (
                            <option key={provider} value={provider}>{t(`vlm.providers.${provider}`)}</option>
                          ))}
                        </select>
                      </label>
                      <label className="grid gap-1.5 text-sm">
                        {t('vlm.model')}
                        <Input name="model" required maxLength={200} defaultValue={vlmSettings.data.model} />
                      </label>
                      <label className="grid gap-1.5 text-sm sm:col-span-3">
                        {t('vlm.apiBase')}
                        <Input name="api_base" type="url" required maxLength={1000} defaultValue={vlmSettings.data.api_base} />
                      </label>
                      <label className="grid gap-1.5 text-sm sm:col-span-3">
                        {t(vlmSettings.data.api_key_configured ? 'vlm.apiKeyReplace' : 'vlm.apiKey')}
                        <Input
                          name="api_key"
                          type="password"
                          autoComplete="new-password"
                          maxLength={4000}
                          value={apiKey}
                          onChange={(event) => setApiKey(event.target.value)}
                        />
                      </label>
                      {vlmSettings.data.api_key_configured && (
                        <label className="flex items-center gap-2 text-sm sm:col-span-3">
                          <Checkbox
                            checked={clearApiKey}
                            onCheckedChange={(checked) => setClearApiKey(checked === true)}
                          />
                          {t('vlm.clearApiKey')}
                        </label>
                      )}
                      <label className="grid gap-1.5 text-sm sm:col-span-3">
                        {t('vlm.extraHeaders')}
                        <Textarea
                          name="extra_headers"
                          rows={3}
                          defaultValue={JSON.stringify(vlmSettings.data.extra_headers, null, 2)}
                          spellCheck={false}
                        />
                      </label>
                    </div>
                    {vlmFormError && <p role="alert" className="text-sm text-destructive">{vlmFormError}</p>}
                    {updateVlmSettings.error && <ErrorMessage error={updateVlmSettings.error} />}
                    {testVlmSettings.error && <ErrorMessage error={testVlmSettings.error} />}
                    {testVlmSettings.isSuccess && <p role="status" className="text-sm text-muted-foreground">{t('vlm.testSucceeded')}</p>}
                    <div className="flex flex-wrap justify-end gap-2">
                      <Button
                        type="button"
                        variant="outline"
                        disabled={testVlmSettings.isPending || updateVlmSettings.isPending}
                        onClick={(event) => {
                          const settings = readVlmForm(event.currentTarget.form!)
                          if (settings) testVlmSettings.mutate(settings)
                        }}
                      >
                        {t(testVlmSettings.isPending ? 'vlm.testing' : 'vlm.test')}
                      </Button>
                      <Button type="submit" disabled={updateVlmSettings.isPending || testVlmSettings.isPending}>
                        {t(updateVlmSettings.isPending ? 'vlm.saving' : 'vlm.save')}
                      </Button>
                    </div>
                  </form>
                )}
              </CardContent>
            </Card>
          )}
        </div>
      )}
      {showCreate && (
        <Card size="sm">
          <CardContent>
            <form
              onSubmit={(event) => {
                event.preventDefault()
                if (!createMemory.isPending) {
                  createMemory.mutate(new FormData(event.currentTarget))
                }
              }}
            >
              <fieldset
                disabled={createMemory.isPending}
                className="grid min-w-0 gap-3"
              >
                <label className="grid gap-1.5">
                  {t('memoryTitle')}
                  <Input
                    name="l0"
                    required
                    pattern={String.raw`.*\S.*`}
                    maxLength={200}
                  />
                </label>
                <label className="grid gap-1.5">
                  {t('optionalSummary')}
                  <Textarea name="l1" maxLength={1000} />
                </label>
                <label className="grid gap-1.5">
                  {t('optionalDetail')}
                  <Textarea name="l2" maxLength={8000} />
                </label>
                <div className="grid gap-3 sm:grid-cols-3">
                  <label className="grid min-w-0 gap-1.5">
                    {t('project')}
                    <select
                      name="project"
                      defaultValue={project ?? ''}
                      className={SELECT_CLASS}
                    >
                      <option value="">{t('global')}</option>
                      {projects.map((name) => (
                        <option key={name} value={name}>
                          {name}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="grid gap-1.5">
                    {t('filter.kind')}
                    <select
                      name="kind"
                      defaultValue="memory"
                      className={SELECT_CLASS}
                    >
                      {KINDS.map((kind) => (
                        <option key={kind} value={kind}>
                          {t(`kind.${kind}`)}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="grid gap-1.5">
                    {t('filter.priority')}
                    <select
                      name="priority"
                      defaultValue="P1"
                      className={SELECT_CLASS}
                    >
                      {PRIORITIES.map((priority) => (
                        <option key={priority} value={priority}>
                          {priority}
                        </option>
                      ))}
                    </select>
                  </label>
                </div>
                {createMemory.error && (
                  <ErrorMessage error={createMemory.error} />
                )}
                <div className="flex justify-end gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    onClick={() => setShowCreate(false)}
                  >
                    {t('cancel')}
                  </Button>
                  <Button type="submit" disabled={createMemory.isPending}>
                    {t(createMemory.isPending ? 'creating' : 'create')}
                  </Button>
                </div>
              </fieldset>
            </form>
          </CardContent>
        </Card>
      )}
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(event) => {
          event.preventDefault()
          const nextKeyword = draft.trim()
          if (nextKeyword === keyword && offset === 0) void memories.refetch()
          setKeyword(nextKeyword)
          setOffset(0)
        }}
      >
        <Input
          type="search"
          value={draft}
          aria-label={t('keyword')}
          placeholder={t('keyword')}
          maxLength={3000}
          className="w-auto min-w-32 flex-1"
          onChange={(event) => setDraft(event.target.value)}
        />
        <Button type="submit">
          <SearchIcon />
          {t('search')}
        </Button>
        <select
          aria-label={t('project')}
          className={`${SELECT_CLASS} sm:max-w-72`}
          value={scope}
          onChange={(event) => {
            setScope(event.target.value)
            setOffset(0)
          }}
        >
          <option value="all">{t('allProjects')}</option>
          <option value=":">{t('global')}</option>
          {projects.map((name) => (
            <option key={name} value={`:${name}`}>
              {name}
            </option>
          ))}
        </select>
        {FILTER_OPTIONS.map(({ name, values }) => (
          <select
            key={name}
            aria-label={t(`filter.${name}`)}
            className={SELECT_CLASS}
            value={filters[name]}
            onChange={(event) => {
              setFilters({ ...filters, [name]: event.target.value })
              setOffset(0)
            }}
          >
            <option value="">{t(`filter.all.${name}`)}</option>
            {values.map((value) => (
              <option key={value} value={value}>
                {name === 'priority' ? value : t(`${name}.${value}`)}
              </option>
            ))}
          </select>
        ))}
        <label className="flex h-9 items-center gap-2 px-2 text-sm">
          <Checkbox
            checked={pinnedOnly}
            onCheckedChange={(checked) => {
              setPinnedOnly(checked)
              setOffset(0)
            }}
          />
          {t('pinnedOnly')}
        </label>
      </form>
      {loading && (
        <p role="status" className="text-sm text-muted-foreground">
          {t('loading')}
        </p>
      )}
      {memories.isError && (
        <ErrorMessage
          error={
            isOvClientError(memories.error) && memories.error.statusCode === 404
              ? t('unavailable')
              : memories.error
          }
        />
      )}
      {data && !memories.isError && (
        <>
          <p role="status" className="text-sm text-muted-foreground">
            {data.items.length
              ? t('range', {
                  first: offset + 1,
                  last: offset + data.items.length,
                  total: data.total,
                })
              : t('count', { total: data.total })}
          </p>
          {!data.total && (
            <div className="rounded-lg border border-dashed px-5 py-10 text-center text-sm text-muted-foreground">
              {t(
                keyword ||
                  filters.kind ||
                  filters.priority ||
                  filters.state ||
                  pinnedOnly
                  ? 'noMatches'
                  : 'empty',
              )}
            </div>
          )}
          <ul className="grid gap-3">
            {data.items.map((item) => (
              <li key={item.id} className="min-w-0">
                <Card size="sm" className="gap-3">
                  <CardHeader>
                    <h2 className="text-base font-medium wrap-anywhere">
                      {item.l0}
                    </h2>
                    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                      <Badge variant="secondary">
                        {t(`kind.${item.kind}`)}
                      </Badge>
                      <Badge variant="outline">{item.priority}</Badge>
                      {item.state === 'stale' ? (
                        <Badge variant="destructive">{t('state.stale')}</Badge>
                      ) : (
                        <span>{t(`state.${item.state}`)}</span>
                      )}
                      {item.resident && <span>{t('resident')}</span>}
                      <span className="wrap-anywhere">
                        {item.project || t('global')}
                      </span>
                      <time
                        dateTime={new Date(
                          item.updated_at * 1000,
                        ).toISOString()}
                      >
                        {formatter.format(item.updated_at * 1000)}
                      </time>
                      {item.expires_at != null && (
                        <time
                          dateTime={new Date(
                            item.expires_at * 1000,
                          ).toISOString()}
                        >
                          {t('expires', {
                            date: formatter.format(item.expires_at * 1000),
                          })}
                        </time>
                      )}
                      {item.utility != null && item.utility !== 0 && (
                        <span>
                          {t('utility', {
                            score: utilityFormatter.format(item.utility),
                          })}
                        </span>
                      )}
                    </div>
                  </CardHeader>
                  <CardContent className="grid gap-2">
                    {item.state === 'stale' && item.invalidated_reason && (
                      <p className="whitespace-pre-wrap wrap-anywhere text-destructive">
                        {item.invalidated_reason}
                      </p>
                    )}
                    {item.l1 !== item.l0 && (
                      <p className="whitespace-pre-wrap wrap-anywhere">
                        {item.l1}
                      </p>
                    )}
                    {!!item.tags?.length && (
                      <p className="wrap-anywhere text-xs text-muted-foreground">
                        {t('tags', { tags: item.tags.join(', ') })}
                      </p>
                    )}
                    {!!item.paths?.length && (
                      <p className="wrap-anywhere text-xs text-muted-foreground">
                        {t('paths', { paths: item.paths.join(', ') })}
                      </p>
                    )}
                    <details className="text-sm">
                      <summary className="w-fit cursor-pointer text-primary">
                        {t('details')}
                      </summary>
                      <div className="mt-2 border-t pt-2 whitespace-pre-wrap wrap-anywhere">
                        {item.l2}
                      </div>
                    </details>
                    <MemoryHistory id={item.id} project={item.project ?? ''} stale={item.state === 'stale'} scopeKey={scopeKey} />
                    {changeMemory.variables?.item.id === item.id &&
                      changeMemory.error && (
                        <ErrorMessage error={changeMemory.error} />
                      )}
                  </CardContent>
                  <CardFooter className="justify-end gap-2">
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={changeMemory.isPending}
                      onClick={() =>
                        changeMemory.mutate({ item, action: 'pin' })
                      }
                    >
                      {t(item.resident ? 'unpin' : 'pin')}
                    </Button>
                    <Button
                      size="sm"
                      variant="destructive"
                      disabled={changeMemory.isPending}
                      onClick={() => {
                        if (
                          window.confirm(t('deleteConfirm', { title: item.l0 }))
                        ) {
                          changeMemory.mutate({ item, action: 'delete' })
                        }
                      }}
                    >
                      {t('delete')}
                    </Button>
                  </CardFooter>
                </Card>
              </li>
            ))}
          </ul>
          {(offset > 0 || data.total > PAGE_SIZE) && (
            <div className="flex justify-end gap-2">
              <Button
                variant="outline"
                disabled={!offset}
                onClick={() => setOffset(offset - PAGE_SIZE)}
              >
                {t('previous')}
              </Button>
              <Button
                variant="outline"
                disabled={offset + PAGE_SIZE >= data.total}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                {t('next')}
              </Button>
            </div>
          )}
        </>
      )}
    </section>
  )
}
