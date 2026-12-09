import { describe, expect, it } from 'vitest'
import { parseImportTranscript } from './import-transcript'

const date = '2026-12-01T02:15:00.000Z'
const occurred = Date.parse(date) / 1000
const now = occurred + 60

describe('parseImportTranscript', () => {
  it('reads completed Codex turns and retains stable turn identity and the prompt time', () => {
    const event = (type: string, payload = {}) => ({
      timestamp: date,
      type: 'event_msg',
      payload: { type, ...payload },
    })
    const message = (
      role: 'user' | 'assistant',
      text: string,
      phase?: string,
    ) => ({
      timestamp: date,
      type: 'response_item',
      payload: {
        type: 'message',
        role,
        phase,
        content: [
          { type: role === 'user' ? 'input_text' : 'output_text', text },
        ],
      },
    })
    const session = [
      { type: 'session_meta', payload: { id: 'session-1' } },
      event('task_started', { turn_id: 'turn-1' }),
      message(
        'user',
        '# AGENTS.md instructions\n\n<INSTRUCTIONS>\nHost context\n</INSTRUCTIONS>',
      ),
      { type: 'turn_context', payload: { turn_id: 'turn-1' } },
      message('user', 'What is the project convention?'),
      {
        type: 'response_item',
        payload: { type: 'function_call_output', output: 'internal output' },
      },
      message('assistant', 'Still checking…', 'commentary'),
      message('assistant', 'Use the stable index.', 'final_answer'),
      event('task_complete', { turn_id: 'turn-1' }),
      event('task_started', { turn_id: 'turn-2' }),
      message('user', 'Interrupted turn'),
      event('turn_aborted'),
    ]
    expect(
      parseImportTranscript(
        session.map((row) => JSON.stringify(row)).join('\n'),
        now,
      ),
    ).toEqual({
      turns: [
        {
          source: 'codex',
          session_id: 'session-1',
          turn_id: 'turn-1',
          occurred_at: occurred,
          messages: [
            { role: 'user', content: 'What is the project convention?' },
            { role: 'assistant', content: 'Use the stable index.' },
          ],
        },
      ],
      skipped: 1,
    })
  })

  it('reads generic files and skips missing or future timestamps', () => {
    const row = {
      session_id: 'session-1',
      turn_id: 'turn-1',
      occurred_at: date,
      messages: [
        { role: 'user', content: 'What is the convention?' },
        { role: 'assistant', content: 'Use the stable index.' },
      ],
    }
    const { turns, skipped } = parseImportTranscript(
      JSON.stringify([
        row,
        { ...row, occurred_at: undefined },
        { ...row, occurred_at: now + 1 },
      ]),
      now,
    )
    expect(turns).toEqual([
      { ...row, source: 'generic', occurred_at: occurred },
    ])
    expect(skipped).toBe(2)
  })
})
