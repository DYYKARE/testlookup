/**
 * D-93 (2026-11-21): the in-app guide had no drop-folder section. The
 * repository guide (user-guide/getting-results-in.md) covered it; the in-app
 * one now does too, including the principal-isolation boundary.
 */
import { describe, expect, it } from 'vitest'

import { anchorIds } from './slug'
import { DOC_SOURCES } from './sources'

describe('in-app guide — Getting results in: drop folder (D-93)', () => {
  const page = DOC_SOURCES['ingestion'] ?? ''

  it('has a "Drop folder" section with a linkable anchor', () => {
    expect(anchorIds(page)).toContain('drop-folder-external-policy-capable-object-store')
  })

  it('requires external principal isolation and keeps the bundled store unsupported', () => {
    expect(page).toContain('<project>/runs/<build>/')
    expect(page).toContain('upload_complete.json')
    expect(page).toContain('DROP_FOLDER_PRINCIPAL_ISOLATION=true')
    expect(page).toContain('drop_folder_watcher')
    expect(page).toContain('feature flag is off by default')
    expect(page).toContain('bundled S3 store has one root account')
    expect(page).toContain('does **not** support direct CI uploads')
  })
})
