export const MAX_IMPORT_TURNS = 500
export const MAX_IMPORT_BYTES = 64 * 1024 * 1024

export type ImportTurn = {
  source: 'codex' | 'generic'
  session_id: string
  turn_id: string
  occurred_at: number
  messages: [
    { role: 'user'; content: string },
    { role: 'assistant'; content: string },
  ]
}

const HOST_CONTEXT = [
  /^# AGENTS\.md instructions(?: for [^\r\n]+)?\r?\n\r?\n<INSTRUCTIONS>[\s\S]*?^<\/INSTRUCTIONS>\r?$/gm,
  /^<environment_context>\r?\n\s*<cwd>[^\r\n]*<\/cwd>[\s\S]*?^<\/environment_context>\r?$/gm,
  /^<recommended_plugins>\r?\nHere is a list of plugins that are available but not installed\.[\s\S]*?^<\/recommended_plugins>\r?$/gm,
]

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined
}

function text(value: unknown) {
  return typeof value === 'string' ? value.trim() : ''
}

function timestamp(value: unknown) {
  if (typeof value === 'number') return value
  const iso = text(value)
  if (
    !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(iso)
  )
    return NaN
  return Date.parse(iso) / 1000
}

export function parseImportTranscript(input: string, now = Date.now() / 1000) {
  const trimmed = input.trim()
  const asJson: unknown = trimmed.startsWith('[')
    ? JSON.parse(trimmed)
    : undefined
  const rows: unknown[] = Array.isArray(asJson)
    ? asJson
    : trimmed
        .split(/\r?\n/)
        .filter((line) => line.trim())
        .map((line) => JSON.parse(line))
  const metadata = rows.map(record).find((row) => row?.type === 'session_meta')
  const turns: ImportTurn[] = []
  let skipped = 0

  function add(
    source: ImportTurn['source'],
    session: unknown,
    id: unknown,
    date: unknown,
    user: string,
    assistant: string,
  ) {
    const session_id = text(session)
    const turn_id = text(id)
    const occurred_at = timestamp(date)
    if (
      !session_id ||
      session_id.length > 160 ||
      !turn_id ||
      turn_id.length > 200 ||
      !Number.isFinite(occurred_at) ||
      occurred_at <= 0 ||
      occurred_at > now ||
      !user ||
      !assistant
    ) {
      skipped += 1
      return
    }
    turns.push({
      source,
      session_id,
      turn_id,
      occurred_at,
      messages: [
        { role: 'user', content: user.slice(0, 4000) },
        { role: 'assistant', content: assistant.slice(0, 4000) },
      ],
    })
  }

  if (!metadata) {
    for (const value of rows) {
      const row = record(value)
      const messages = Array.isArray(row?.messages)
        ? row.messages.map(record)
        : []
      const user = messages
        .filter((message) => message?.role === 'user')
        .map((message) => text(message?.content))
        .filter(Boolean)
        .join('\n\n')
      const assistant = messages
        .filter((message) => message?.role === 'assistant')
        .map((message) => text(message?.content))
        .filter(Boolean)
        .join('\n\n')
      add(
        'generic',
        row?.session_id,
        row?.turn_id,
        row?.occurred_at,
        user,
        assistant,
      )
    }
    return { turns, skipped }
  }

  const session = record(metadata.payload)?.id
  let id = ''
  let date: unknown
  let user = ''
  let assistant = ''
  let final = false
  function flush() {
    if (user) add('codex', session, id, date, user, assistant)
    user = assistant = ''
    final = false
  }

  for (const [index, value] of rows.entries()) {
    const row = record(value)
    const item = record(row?.payload)
    if (!item) continue
    if (row?.type === 'event_msg' && item.type === 'task_started') {
      flush()
      id = text(item.turn_id)
    } else if (row?.type === 'turn_context' && text(item.turn_id)) {
      const contextId = text(item.turn_id)
      if (id && id !== contextId) flush()
      id = contextId
    } else if (row?.type === 'event_msg' && item.type === 'task_complete') {
      if (!final && text(item.last_agent_message))
        assistant = text(item.last_agent_message)
      flush()
      id = ''
    } else if (row?.type === 'event_msg' && item.type === 'turn_aborted') {
      if (user) skipped += 1
      user = assistant = id = ''
      final = false
    } else if (
      row?.type === 'event_msg' &&
      item.type === 'thread_rolled_back'
    ) {
      if (
        typeof item.num_turns === 'number' &&
        Number.isSafeInteger(item.num_turns) &&
        item.num_turns > 0
      ) {
        turns.splice(Math.max(0, turns.length - item.num_turns))
      }
    } else if (
      row?.type === 'response_item' &&
      item.type === 'message' &&
      Array.isArray(item.content)
    ) {
      if (item.role !== 'user' && item.role !== 'assistant') continue
      const content = item.content
        .map(record)
        .filter(
          (part) =>
            part?.type ===
            (item.role === 'user' ? 'input_text' : 'output_text'),
        )
        .map((part) => text(part?.text))
        .filter(Boolean)
        .join('\n\n')
      if (item.role === 'user') {
        const prompt = HOST_CONTEXT.reduce(
          (clean, pattern) => clean.replace(pattern, ''),
          content,
        ).trim()
        if (!prompt) continue
        if (assistant) {
          flush()
          id = ''
        }
        if (!user) {
          id ||= `line-${index + 1}`
          date = row.timestamp
        }
        user = user ? `${user}\n\n${prompt}` : prompt
      } else if (
        user &&
        content &&
        (item.phase === 'final_answer' || (!final && item.phase == null))
      ) {
        assistant = content
        final = item.phase === 'final_answer'
      }
    }
  }
  flush()
  return { turns, skipped }
}
