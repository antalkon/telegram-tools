import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import clsx from 'clsx'
import { CheckCircle2, HelpCircle, Loader2, RefreshCw, ScanSearch, TriangleAlert, UserRoundX } from 'lucide-react'
import { api, GENDER_LABELS, type EnqueueStats, type GenderInfo, type PhotoSettings, type PhotoTask } from '../lib/api'
import { pct } from './PeerBits'
import { useToast } from './Toast'
import { Badge, Button, EmptyState } from './ui'

/** Panel-wide photo-analysis settings; the UI adapts to whether the service is configured. */
export function usePhotoSettings() {
  return useQuery({
    queryKey: ['photo-settings'],
    queryFn: () => api<PhotoSettings>('/photo/settings'),
    refetchInterval: (q) => (q.state.data?.queue.queued || q.state.data?.queue.running ? 5000 : 30_000),
  })
}

export const photoConfigured = (s: PhotoSettings | undefined) => !!s?.api_url && s.api_token_set

const STATUS_TEXT: Record<GenderInfo['status'], string> = {
  queued: 'в очереди',
  running: 'определяется…',
  done: 'определено',
  failed: 'ошибка',
}

const TONE = { girl: 'accent', man: 'accent', undeterminable: 'neutral', not_human: 'neutral' } as const

/** Compact avatar verdict for tables and cards: hidden while there is nothing to show. */
export function GenderBadge({ g, className }: { g: GenderInfo | null | undefined; className?: string }) {
  if (!g) return null
  if (g.result)
    return (
      <Badge tone={TONE[g.result]} className={className} title={`По аватарке: ${GENDER_LABELS[g.result]} · уверенность ${pct(g.confidence!)}`}>
        {GENDER_LABELS[g.result]}
      </Badge>
    )
  const running = g.status === 'running' || g.status === 'queued'
  return (
    <span
      className={clsx('inline-flex h-5 items-center gap-1 rounded-md px-1.5 text-[11.5px] font-medium whitespace-nowrap', running ? 'bg-muted text-fg-muted' : 'bg-danger-soft text-danger', className)}
      title={g.status === 'failed' ? 'Анализ не удался — можно отправить повторно' : 'Аватарка в очереди анализа'}
    >
      {running ? <Loader2 className="size-3 animate-spin" aria-hidden /> : <TriangleAlert className="size-3" aria-hidden />}
      {STATUS_TEXT[g.status]}
    </span>
  )
}

/** Send peers' avatars to the analysis queue; invalidates the affected queries. */
export function useAnalyzePeers() {
  const qc = useQueryClient()
  const toast = useToast()
  return useMutation({
    mutationFn: ({ peer_ids, mode = 'queue', force = false }: { peer_ids: number[]; mode?: 'queue' | 'now'; force?: boolean }) =>
      api<EnqueueStats>('/photo/analyze', { method: 'POST', json: { peer_ids, mode, force } }),
    onSuccess: (r, { force }) => {
      for (const k of ['users', 'user', 'photo-settings', 'photo-queue']) qc.invalidateQueries({ queryKey: [k] })
      if (r.queued) toast(`Отправлено в очередь анализа: ${r.queued}`, 'success')
      else if (r.done) toast(force ? 'Отправлено на повторный анализ' : 'У этих аватарок пол уже определён', 'info')
      else if (r.no_avatar) toast('Нет скачанных аватарок у выбранных — сначала соберите их', 'error')
    },
    onError: (e) => toast(e.message, 'error'),
  })
}

const VERDICT_ICON = { girl: CheckCircle2, man: CheckCircle2, undeterminable: HelpCircle, not_human: UserRoundX } as const

/** Profile card: the verdict on this peer's avatar with a one-click re-run. */
export function PhotoCard({ peerId, task, name, photoId }: { peerId: number; task: PhotoTask | null; name: string; photoId: string | null }) {
  const settings = usePhotoSettings()
  const configured = photoConfigured(settings.data)
  const analyze = useAnalyzePeers()
  if (!photoId) return null
  const done = task?.status === 'done' && task.result
  const pending = task?.status === 'queued' || task?.status === 'running'
  const failed = task?.status === 'failed'
  const Icon = done ? VERDICT_ICON[task.result!] : TriangleAlert
  return (
    <section className="flex flex-col gap-4 rounded-[var(--radius-card)] border border-line bg-card">
      <div className="flex items-start justify-between gap-3 p-5 pb-0">
        <div>
          <div className="text-sm font-semibold">Пол по аватарке</div>
          <div className="text-[12.5px] text-fg-subtle">Внешний сервис оценивает уже скачанную аватарку</div>
        </div>
        <ScanSearch className="mt-0.5 size-4 shrink-0 text-fg-subtle" aria-hidden />
      </div>
      <div className="flex flex-col gap-3 px-5 pb-5">
        {!configured ? (
          <EmptyState
            icon={<ScanSearch className="size-5" />}
            title="Сервис не настроен"
            description="Укажите адрес и токен в «Настройки → Анализ фото»"
            action={<Button size="sm" variant="secondary" icon={<ScanSearch className="size-3.5" />} onClick={() => location.assign('/settings#photo')}>Настроить</Button>}
          />
        ) : (
          <div className="flex flex-col gap-3">
            {task ? (
              <div className="flex items-center gap-3">
                <span
                  className={clsx(
                    'flex size-11 items-center justify-center rounded-full text-white',
                    done ? (task.result === 'girl' || task.result === 'man' ? 'bg-success' : 'bg-muted text-fg-muted')
                      : failed ? 'bg-danger' : 'bg-muted text-fg-muted',
                  )}
                >
                  {pending ? <Loader2 className="size-5 animate-spin" aria-hidden /> : <Icon className="size-5" aria-hidden />}
                </span>
                <div className="min-w-0">
                  <div className="font-semibold">
                    {done ? GENDER_LABELS[task.result!] : failed ? 'Ошибка анализа' : 'Определяется…'}
                    {done && <span className="ml-2 font-mono text-[12.5px] text-fg-subtle tabular">{pct(task.confidence!)}</span>}
                  </div>
                  <div className="truncate text-[12.5px] text-fg-subtle">
                    {done ? `лиц найдено: ${task.faces_detected}` : failed ? task.error : 'ожидает очереди'}
                  </div>
                </div>
              </div>
            ) : (
              <p className="text-[13px] text-fg-muted">Аватарка ещё не анализировалась.</p>
            )}
            {done && task.faces_detected! > 1 && (
              <ul className="flex flex-col gap-1 rounded-xl border border-line bg-surface p-2.5 text-[12.5px]">
                {task.faces!.map((f, i) => (
                  <li key={i} className="flex items-center justify-between">
                    <span className="text-fg-muted">Лицо {i + 1} · {GENDER_LABELS[f.result]}</span>
                    <span className="font-mono tabular text-fg-subtle">{pct(f.confidence)}</span>
                  </li>
                ))}
              </ul>
            )}
            <div>
              <Button
                size="sm"
                variant="secondary"
                icon={<RefreshCw className="size-3.5" />}
                loading={analyze.isPending}
                onClick={() => analyze.mutate({ peer_ids: [peerId], force: true })}
              >
                {done ? 'Пересчитать' : 'Определить пол'}
              </Button>
            </div>
          </div>
        )}
        <p className="text-[12px] text-fg-subtle">Сервис получает только файл аватарки «{name}»; Telegram не участвует.</p>
      </div>
    </section>
  )
}
