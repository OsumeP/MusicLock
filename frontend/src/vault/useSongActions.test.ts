import { describe, expect, it } from 'vitest'

import type { Plan } from '../api/auth'
import { downloadLimitMessage } from './useSongActions'

const plan = (maxMonthlyDownloads: number | null): Plan => ({
  code: 'free',
  name: 'Free',
  maxStorageBytes: 0,
  maxFileSizeBytes: 0,
  maxMonthlyDownloads,
  maxSharedRecipients: 5,
})

describe('downloadLimitMessage', () => {
  it('usa el límite configurado en el plan, no un valor fijo', () => {
    expect(downloadLimitMessage(plan(3))).toBe(
      'Alcanzaste las 3 descargas originales que permite el plan Free este mes. Podrás volver a descargar el próximo mes.',
    )
  })

  it('sin límite conocido no inventa una cifra', () => {
    expect(downloadLimitMessage(plan(null))).not.toMatch(/\d/)
  })
})
