import { getOvResult, ovClient } from '#/shared/api/ov-client/index'
import { Button } from '#/shared/ui/button'
import { Card, CardContent } from '#/shared/ui/card'
import { Input } from '#/shared/ui/input'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  MAX_IMPORT_BYTES,
  MAX_IMPORT_TURNS,
  parseImportTranscript,
} from './import-transcript'
import type { ImportTurn } from './import-transcript'

const IMPORT_URL = '/api/v1/super-memory/imports'
type TurnRef = Pick<ImportTurn, 'source' | 'session_id' | 'turn_id'>
type Group = { target: string; accepted: TurnRef[] }
type CodexScan = {
  files: number
  skippedFiles: number
  eligible: number
  projects: number
  batchSize: number
  groups: Group[]
  rejected: number
}
type Result = {
  status:
    | 'queued'
    | 'pending'
    | 'running'
    | 'completed'
    | 'failed'
    | 'cancelled'
    | 'reversed'
    | 'missing'
  ids: string[]
  expired?: number
  expired_turn?: boolean
}
const pending = (result: Result) =>
  ['queued', 'pending', 'running'].includes(result.status)

export function MemoryImport({
  project,
  projects,
  scopeKey,
  scanCodex,
}: {
  project?: string
  projects: string[]
  scopeKey: string
  scanCodex: boolean
}) {
  const { t } = useTranslation('superMemory')
  const queryClient = useQueryClient()
  const projectList = useId()
  const [progress, setProgress] = useState<{ done: number; total: number }>()
  const [lastScan, setLastScan] = useState<{
    target?: string
    result: CodexScan
  }>()
  const preview =
    lastScan?.target === (project || undefined) ? lastScan?.result : undefined
  const controller = useRef<AbortController>(null)
  useEffect(() => () => controller.current?.abort(), [])

  const submission = useMutation({
    mutationFn: async ({
      mode,
      files = [],
      target,
    }: {
      mode: 'files' | 'scan' | 'codex'
      files?: File[]
      target?: string
    }) => {
      const abort = new AbortController()
      controller.current = abort
      setProgress(undefined)
      setLastScan(undefined)
      if (mode !== 'files') {
        const scan = await getOvResult<CodexScan>(
          ovClient.client.post({
            url: `${IMPORT_URL}/codex`,
            body: { project: target || undefined, submit: mode === 'codex' },
            signal: abort.signal,
          }),
        )
        setLastScan({ target: target || undefined, result: scan })
        if (mode === 'scan') return undefined
        return {
          groups: scan.groups,
          rejected: scan.rejected,
          skipped: 0,
          invalidFiles: 0,
        }
      }
      if (
        files.reduce((bytes, file) => bytes + file.size, 0) > MAX_IMPORT_BYTES
      )
        throw new Error(t('imports.size'))
      const turns = new Map<string, ImportTurn>()
      let skipped = 0
      let invalidFiles = 0
      for (const file of files) {
        abort.signal.throwIfAborted()
        try {
          const parsed = parseImportTranscript(await file.text())
          skipped += parsed.skipped
          for (const turn of parsed.turns) {
            turns.set(
              JSON.stringify([turn.source, turn.session_id, turn.turn_id]),
              turn,
            )
          }
        } catch {
          invalidFiles += 1
        }
        if (turns.size > MAX_IMPORT_TURNS) throw new Error(t('imports.limit'))
      }
      if (!turns.size && !skipped) throw new Error(t('imports.empty'))

      const accepted: TurnRef[] = []
      let rejected = 0
      let done = 0
      setProgress({ done, total: turns.size })
      for (const turn of [...turns.values()].sort(
        (a, b) => a.occurred_at - b.occurred_at,
      )) {
        abort.signal.throwIfAborted()
        try {
          await getOvResult<Result>(
            ovClient.client.post({
              url: `${IMPORT_URL}/turns/complete`,
              body: { ...turn, project: target },
              signal: abort.signal,
            }),
          )
          const { source, session_id, turn_id } = turn
          accepted.push({ source, session_id, turn_id })
        } catch {
          rejected += 1
        }
        setProgress({ done: ++done, total: turns.size })
      }
      return {
        groups: accepted.length && target ? [{ target, accepted }] : [],
        rejected,
        skipped,
        invalidFiles,
      }
    },
  })

  const batch = submission.data
  const status = useQuery({
    queryKey: ['super-memory-import', scopeKey, submission.submittedAt],
    queryFn: async ({ signal }) =>
      (
        await Promise.all(
          (batch?.groups ?? []).map(({ target, accepted }) =>
            getOvResult<Result[]>(
              ovClient.client.post({
                url: `${IMPORT_URL}/status`,
                body: { project: target, turns: accepted },
                signal,
              }),
            ),
          ),
        )
      ).flat(),
    enabled: !!batch?.groups.length && !submission.isPending,
    refetchInterval: (query) =>
      query.state.data?.some(pending) ? 2000 : false,
    retry: 2,
  })
  const complete = !!status.data && !status.data.some(pending)
  useEffect(() => {
    if (complete) {
      void queryClient.invalidateQueries({
        queryKey: ['super-memory', scopeKey],
      })
      void queryClient.invalidateQueries({
        queryKey: ['super-memory-status', scopeKey],
      })
    }
  }, [complete, queryClient, scopeKey])
  const finished =
    status.data?.filter((item) => item.status === 'completed') ?? []

  return (
    <Card size="sm">
      <CardContent className="grid gap-3">
        {scanCodex && (
          <div className="grid gap-2 border-b pb-3 text-sm">
            <p className="text-muted-foreground">
              {t(project ? 'imports.codexProject' : 'imports.codexDescription')}
            </p>
            <div className="flex flex-wrap gap-2">
              <Button
                type="button"
                variant="outline"
                disabled={submission.isPending}
                onClick={() =>
                  submission.mutate({ mode: 'scan', target: project })
                }
              >
                {t('imports.codexScan')}
              </Button>
              {preview && preview.eligible > 0 && !batch && (
                <Button
                  type="button"
                  disabled={submission.isPending}
                  onClick={() =>
                    submission.mutate({ mode: 'codex', target: project })
                  }
                >
                  {t('imports.codexSubmit', {
                    count: Math.min(preview.eligible, preview.batchSize),
                  })}
                </Button>
              )}
            </div>
            {preview && !batch && (
              <p role="status">{t('imports.codexPreview', preview)}</p>
            )}
          </div>
        )}
        <p className="text-sm text-muted-foreground">
          {t('imports.description')}
        </p>
        <form
          onSubmit={(event) => {
            event.preventDefault()
            const fields = new FormData(event.currentTarget)
            const target = String(fields.get('project') ?? '').trim()
            const files = fields
              .getAll('history')
              .filter(
                (file): file is File => file instanceof File && !!file.name,
              )
            if (target && files.length && !submission.isPending)
              submission.mutate({ mode: 'files', target, files })
          }}
        >
          <fieldset
            disabled={submission.isPending}
            className="grid min-w-0 gap-3"
          >
            <label className="grid gap-1.5 text-sm">
              {t('imports.project')}
              <Input
                name="project"
                list={projectList}
                key={project}
                defaultValue={project || ''}
                required
                maxLength={200}
                pattern={String.raw`.*\S.*`}
              />
              <datalist id={projectList}>
                {projects.map((name) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
            </label>
            <label className="grid gap-1.5 text-sm">
              {t('imports.files')}
              <Input
                name="history"
                type="file"
                accept=".json,.jsonl"
                multiple
                required
              />
            </label>
            <Button className="w-fit" type="submit">
              {t('imports.start')}
            </Button>
          </fieldset>
        </form>
        {submission.isPending && (
          <p role="status" className="text-sm">
            {progress
              ? t('imports.submitting', progress)
              : t('imports.reading')}
          </p>
        )}
        {submission.error && (
          <p role="alert" className="text-sm text-destructive">
            {submission.error.message}
          </p>
        )}
        {batch && (
          <div className="grid gap-2 text-sm" role="status">
            {!!batch.groups.length && !status.data && !status.isError && (
              <p>{t('imports.checking')}</p>
            )}
            {!status.isError && (status.data || !batch.groups.length) && (
              <p>
                {t('imports.result', {
                  pending: status.data?.filter(pending).length ?? 0,
                  completed: finished.filter((item) => !item.expired_turn)
                    .length,
                  expiredTurns: finished.filter((item) => item.expired_turn)
                    .length,
                  expired: finished.reduce(
                    (total, item) => total + (item.expired ?? 0),
                    0,
                  ),
                  memories: new Set(finished.flatMap((item) => item.ids)).size,
                  failed:
                    batch.rejected +
                    (status.data?.filter((item) =>
                      ['failed', 'missing'].includes(item.status),
                    ).length ?? 0),
                  reversed:
                    status.data?.filter((item) =>
                      ['reversed', 'cancelled'].includes(item.status),
                    ).length ?? 0,
                })}
              </p>
            )}
            {(batch.skipped > 0 || batch.invalidFiles > 0) && (
              <p>{t('imports.invalid', batch)}</p>
            )}
            {status.isError && (
              <div className="flex flex-wrap items-center gap-2">
                <p>{t('imports.statusFailed')}</p>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => void status.refetch()}
                >
                  {t('refresh')}
                </Button>
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
