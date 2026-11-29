import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import clsx from 'clsx'
import { CheckCircle2, ScanSearch, Trash2, TriangleAlert, Undo2 } from 'lucide-react'
import { useState } from 'react'
import { api, type PhotoMode, type PhotoSettings, type QueueRow } from '../lib/api'
import { relative } from '../lib/format'
import { PeerLine } from './PeerBits'
import { usePhotoSettings, photoConfigured } from './PhotoBits'
import { useToast } from './Toast'
import { Badge, Button, Card, CardHeader, EmptyState, Field, Input, Segmented, Skeleton } from './ui'

/** Settings → Анализ фото: the service (URL + token), batch size and the auto mode for new sources. */
export function PhotoSettingsCard() {
  const qc = useQueryClient()
  const toast = useToast()
  const q = usePhotoSettings()
  const [url, setUrl] = useState<string | null>(null)
  const [token, setToken] = useState('')
  const [test, setTest] = useState<{ ok: boolean; text: string } | null>(null)

  const save = useMutation({
    mutationFn: (body: Record<string, unknown>) => api<PhotoSettings>('/photo/settings', { method: 'PUT', json: body }),
    onSuccess: (data) => {
      qc.setQueryData(['photo-settings'], data)
      setTest(null)
    },
    onError: (e) => toast(e.message, 'error'),
  })
  const check = useMutation({
    mutationFn: () => api<{ sample: { result: string; label_ru: string } }>('/photo/settings/test', { method: 'POST' }),
    onSuccess: (r) =>
      setTest({ ok: true, text: `Связь есть: сервис распознал тестовую картинку как «${r.sample.label_ru}»` }),
    onError: (e) => setTest({ ok: false, text: (e as Error).message }),
  })
  const s = q.data
  if (!s) return <Card className="p-5"><Skeleton className="h-64" /></Card>
  const configured = photoConfigured(s)

  return (
    <Card id="photo" className="scroll-mt-24">
      <CardHeader
        icon={<ScanSearch className="size-4" />}
        title="Анализ фото"
        description="Определение пола по аватаркам через внешний сервис: люди и каналы из базы, очередь пакетами"
      />
      <div className="flex flex-col gap-4 p-5">
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Адрес сервиса" htmlFor="photo-url" hint="Базовый URL, например http://127.0.0.1:8000 (без /predict)">
            <Input
              id="photo-url"
              placeholder="http://127.0.0.1:8000"
              value={url ?? s.api_url ?? ''}
              onChange={(e) => setUrl(e.target.value)}
              onBlur={() => url != null && url !== s.api_url && save.mutate({ api_url: url.trim() })}
            />
          </Field>
          <Field label="API-токен сервиса" htmlFor="photo-token"
            hint={s.api_token_set ? 'Токен сохранён (зашифрован). Введите новый, чтобы заменить; пусто — сбросить' : 'Тот же, что в API_TOKEN сервиса'}>
            <Input
              id="photo-token"
              type="password"
              autoComplete="off"
              value={token}
              placeholder={s.api_token_set ? '••••••••' : 'токен'}
              onChange={(e) => setToken(e.target.value)}
              onBlur={() => { if (token !== '') { save.mutate({ api_token: token }); setToken('') } }}
            />
          </Field>
        </div>

        <div className="grid gap-4 sm:grid-cols-3">
          <Field label="Пакет" htmlFor="photo-batch" hint="Сколько аватарок отправлять за раз при разборе очереди">
            <Input
              id="photo-batch"
              type="number"
              min={1}
              max={10000}
              value={s.batch_size}
              onChange={(e) => { const v = Math.max(1, Number(e.target.value) || 1); if (v !== s.batch_size) save.mutate({ batch_size: v }) }}
              className="font-mono"
            />
          </Field>
          <Field label="Параллельно" htmlFor="photo-conc" hint="Одновременных запросов внутри пакета">
            <Input
              id="photo-conc"
              type="number"
              min={1}
              max={32}
              value={s.concurrency}
              onChange={(e) => { const v = Math.max(1, Number(e.target.value) || 1); if (v !== s.concurrency) save.mutate({ concurrency: v }) }}
              className="font-mono"
            />
          </Field>
          <Field label="Пауза между пакетами, с" htmlFor="photo-pause" hint="Чтобы не нагружать сервис">
            <Input
              id="photo-pause"
              type="number"
              min={0}
              max={600}
              value={s.batch_pause}
              onChange={(e) => { const v = Math.max(0, Number(e.target.value) || 0); if (v !== s.batch_pause) save.mutate({ batch_pause: v }) }}
              className="font-mono"
            />
          </Field>
        </div>

        <div className="flex flex-col gap-2">
          <span className="text-sm font-medium">Новые источники</span>
          <Segmented
            label="Новые источники"
            value={s.auto_new_sources}
            onChange={(v) => save.mutate({ auto_new_sources: v as PhotoMode })}
            options={[
              { value: 'off', label: 'Не определять', hint: 'Отправлять в очередь вручную' },
              { value: 'queue', label: 'В очередь', hint: 'Аватарки собранных добавляются в общую очередь' },
              { value: 'now', label: 'Сразу', hint: 'То же, но с приоритетом — очередь разбирается вперёд остальных' },
            ]}
          />
          <p className="text-[12.5px] text-fg-subtle">
            Применяется после сбора источника: аватарки его участников и самого канала попадают в очередь. Можно переопределить при добавлении.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-3 border-t border-line pt-4">
          <Button variant="secondary" icon={<CheckCircle2 className="size-4" />} loading={check.isPending}
            disabled={!s.api_url}
            onClick={() => check.mutate()}>
            Проверить связь
          </Button>
          {test && (
            <span className={clsx('flex items-center gap-1.5 text-[13px]', test.ok ? 'text-success' : 'text-danger')}>
              {test.ok ? <CheckCircle2 className="size-3.5" aria-hidden /> : <TriangleAlert className="size-3.5" aria-hidden />}
              {test.text}
            </span>
          )}
          {!configured && s.api_url && <span className="text-[13px] text-warning">Токен не задан — очередь стоит</span>}
        </div>

        <QueueStatsCard settings={s} />
      </div>
    </Card>
  )
}

function QueueStatsCard({ settings }: { settings: PhotoSettings }) {
  const qc = useQueryClient()
  const toast = useToast()
  const { queued, running, done, failed } = settings.queue
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ['photo-settings'] })
    qc.invalidateQueries({ queryKey: ['photo-queue'] })
  }
  const retry = useMutation({
    mutationFn: () => api<{ requeued: number }>('/photo/queue/retry-failed', { method: 'POST' }),
    onSuccess: (r) => toast(`Возвращено в очередь: ${r.requeued}`, 'success'),
    onSettled: refresh,
  })
  const clear = useMutation({
    mutationFn: () => api<{ cleared: number }>('/photo/queue/clear', { method: 'POST' }),
    onSuccess: (r) => toast(`Очищено из очереди: ${r.cleared}`, 'success'),
    onSettled: refresh,
  })
  const tiles: [string, number][] = [
    ['В очереди', queued], ['Определяется', running], ['Определено', done], ['Ошибки', failed],
  ]
  return (
    <div className="flex flex-col gap-3 border-t border-line pt-4">
      <dl className="grid grid-cols-2 gap-2 text-[13px] sm:grid-cols-4">
        {tiles.map(([label, n]) => (
          <div key={label} className="rounded-lg border border-line bg-surface px-3 py-2">
            <dt className="text-[11.5px] text-fg-subtle">{label}</dt>
            <dd className="font-mono">{n}</dd>
          </div>
        ))}
      </dl>
      {(settings.worker.last_error || settings.worker.last_run_at) && (
        <p className="text-[12.5px] text-fg-subtle">
          {settings.worker.last_error
            ? <span className="text-danger">Последняя ошибка воркера: {settings.worker.last_error}</span>
            : <>Последний пакет: {relative(settings.worker.last_run_at)} · {settings.worker.last_batch} шт.</>}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="ghost" icon={<Undo2 className="size-3.5" />} disabled={!failed} loading={retry.isPending} onClick={() => retry.mutate()}>
          Повторить ошибки
        </Button>
        <Button size="sm" variant="ghost" icon={<Trash2 className="size-3.5" />} disabled={!queued} loading={clear.isPending} onClick={() => clear.mutate()}>
          Очистить очередь
        </Button>
        <Badge tone={queued + running > 0 ? 'accent' : 'neutral'}>{queued + running > 0 ? 'обработка идёт' : 'очередь пуста'}</Badge>
      </div>
      <QueuePreview />
    </div>
  )
}

/** The last few queue rows, so it is clear who is waiting and what came out. */
function QueuePreview() {
  const q = useQuery({
    queryKey: ['photo-queue'],
    queryFn: () => api<QueueRow[]>('/photo/queue?limit=8'),
    refetchInterval: 10_000,
  })
  if (!q.data?.length) return <EmptyState icon={<ScanSearch className="size-5" />} title="Очередь пуста" description="Отправьте аватарки на анализ из списка людей или профиля" />
  return (
    <ul className="divide-y divide-line/70 rounded-xl border border-line">
      {q.data.map((r) => (
        <li key={r.id} className="flex items-center gap-3 px-3 py-2 text-[13px]">
          <div className="min-w-0 flex-1">{r.peer ? <PeerLine p={r.peer} size={24} /> : <span className="text-fg-subtle">фото {r.photo_id}</span>}</div>
          {r.status === 'done' && r.result
            ? <Badge tone={r.result === 'girl' || r.result === 'man' ? 'accent' : 'neutral'}>{r.label_ru ?? r.result}</Badge>
            : r.status === 'failed'
              ? <Badge tone="danger">ошибка</Badge>
              : <Badge tone="accent">{r.status === 'running' ? 'определяется' : 'в очереди'}</Badge>}
        </li>
      ))}
    </ul>
  )
}
