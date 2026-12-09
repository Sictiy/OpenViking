import { getOvResult, ovClient } from '#/shared/api/ov-client/index'
import { ErrorMessage } from '#/shared/components/error-message'
import { Button } from '#/shared/ui/button'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

type TurnRef = { project: string; thread: string; turn: string; revision: number }
type Turn = TurnRef & {
  created: boolean
  reversed: boolean
  can_reverse: boolean
  evidence: { time?: number; occurred_at?: number; source?: 'codex' | 'generic'; checks?: string[]; verification?: string }
}
type History = {
  turns: Turn[]
  events: (TurnRef & { kind: string; active: boolean; created: number; source?: string; tier?: string; score?: number })[]
  links: { id: string; title: string; relation: string; direction: string }[]
}

export function MemoryHistory({ id, project, stale, scopeKey }: {
  id: string; project: string; stale: boolean; scopeKey: string
}) {
  const { t, i18n } = useTranslation('superMemory')
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const url = `/api/v1/super-memory/memories/${encodeURIComponent(id)}`
  const history = useQuery({
    queryKey: ['super-memory', scopeKey, 'history', project, id],
    queryFn: ({ signal }) => getOvResult<History>(ovClient.client.get({ url: `${url}/history`, query: { project }, signal })),
    enabled: open,
    retry: false,
  })
  const change = useMutation({
    mutationFn: (action: TurnRef | 'helpful' | 'outdated') => {
      if (typeof action === 'string') {
        return getOvResult(ovClient.client.post({ url: `${url}/feedback`, body: { project, kind: action } }))
      }
      const { thread, turn, revision } = action
      return getOvResult(ovClient.client.post({ url: `${url}/reverse`, body: { project, thread, turn, revision } }))
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['super-memory', scopeKey] }),
  })
  const date = new Intl.DateTimeFormat(i18n.resolvedLanguage, { dateStyle: 'medium', timeStyle: 'short' })
  const score = new Intl.NumberFormat(i18n.resolvedLanguage, { style: 'percent', maximumFractionDigits: 0 })
  const data = history.data

  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)} className="text-sm">
      <summary className="w-fit cursor-pointer text-primary">{t('history.title')}</summary>
      {open && (
        <div className="mt-2 grid gap-3 border-t pt-3">
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" disabled={change.isPending || stale} onClick={() => change.mutate('helpful')}>
              {t('history.helpful')}
            </Button>
            <Button size="sm" variant="outline" disabled={change.isPending || stale} onClick={() => {
              if (window.confirm(t('history.outdatedConfirm'))) change.mutate('outdated')
            }}>
              {t('history.outdated')}
            </Button>
          </div>
          {change.isSuccess && <p role="status" className="text-muted-foreground">{t('history.saved')}</p>}
          {change.error && <ErrorMessage error={change.error} />}
          {history.isLoading && <p role="status">{t('history.loading')}</p>}
          {history.error && <ErrorMessage error={history.error} />}
          {data && (
            <>
              {!data.turns.length && <p className="text-muted-foreground">{t('history.noTurns')}</p>}
              {!!data.turns.length && <ul aria-label={t('history.turns')} className="grid gap-2">
                {data.turns.map((entry) => (
                  <li key={JSON.stringify([entry.thread, entry.turn, entry.revision])} className="grid gap-1 rounded-md border p-2">
                    <p>{t(entry.created ? 'history.created' : 'history.updated')}{' · '}{t('history.revision', { number: entry.revision })}
                      {entry.reversed ? ` · ${t('history.reversed')}` : ''}
                      {entry.evidence.time == null ? '' : ` · ${date.format(entry.evidence.time * 1000)}`}
                    </p>
                    {entry.evidence.source && entry.evidence.occurred_at != null && (
                      <p className="text-xs text-muted-foreground">
                        {t(`imports.sources.${entry.evidence.source}`, { date: date.format(entry.evidence.occurred_at * 1000) })}
                      </p>
                    )}
                    <p className="wrap-anywhere text-xs text-muted-foreground">{entry.thread} / {entry.turn}</p>
                    {!!entry.evidence.checks?.length && (
                      <div className="text-xs">
                        <p>{t(`history.verdicts.${entry.evidence.verification}`, { defaultValue: entry.evidence.verification })}</p>
                        <ul className="ml-4 list-disc">
                          {entry.evidence.checks.map((check, index) => <li key={`${index}-${check}`} className="wrap-anywhere">{check}</li>)}
                        </ul>
                      </div>
                    )}
                    {entry.can_reverse && (
                      <Button size="sm" variant="outline" className="w-fit" disabled={change.isPending} onClick={() => {
                        if (window.confirm(t('history.reverseConfirm'))) change.mutate(entry)
                      }}>
                        {t('history.reverse')}
                      </Button>
                    )}
                  </li>
                ))}
              </ul>}
              {!!data.links.length && <section aria-label={t('history.links')}>
                <h3 className="font-medium">{t('history.links')}</h3>
                <ul className="mt-1 grid gap-1">
                  {data.links.map((link) => <li key={`${link.id}-${link.direction}-${link.relation}`} className="wrap-anywhere">
                    {t(`history.relations.${link.relation}.${link.direction}`, { defaultValue: link.relation })}{' · '}{link.title}
                  </li>)}
                </ul>
              </section>}
              {!!data.events.length && <section aria-label={t('history.events')}>
                <h3 className="font-medium">{t('history.events')}</h3>
                <ul className="mt-1 grid gap-1 text-xs text-muted-foreground">
                  {data.events.map((event) => <li key={JSON.stringify([event.project, event.thread, event.turn, event.revision, event.kind])}>
                    {date.format(event.created * 1000)}{' · '}
                    {t(`history.eventKinds.${event.kind}`, { defaultValue: event.kind })}
                    {event.source ? ` · ${t(`history.sources.${event.source}`, { defaultValue: event.source })}` : ''}
                    {event.tier ? ` · ${event.tier.toUpperCase()}` : ''}
                    {event.score == null ? '' : ` · ${score.format(event.score)}`}
                    {event.active ? '' : ` · ${t('history.reversed')}`}
                  </li>)}
                </ul>
              </section>}
            </>
          )}
        </div>
      )}
    </details>
  )
}
