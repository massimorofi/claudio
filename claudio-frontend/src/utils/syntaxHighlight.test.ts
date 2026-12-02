import { describe, expect, it } from 'vitest'
import {
  EXTENSION_MAP,
  LANGUAGES,
  escapeHtml,
  getLanguageId,
  highlightCode,
} from './syntaxHighlight'

describe('escapeHtml', () => {
  it('escapes all HTML special characters', () => {
    expect(escapeHtml(`<script>alert("x&y")</script>`)).toBe(
      '&lt;script&gt;alert(&quot;x&amp;y&quot;)&lt;/script&gt;',
    )
    expect(escapeHtml("it's")).toBe('it&#39;s')
  })
})

describe('getLanguageId', () => {
  it('maps extensions with or without a leading dot, and filenames', () => {
    expect(getLanguageId('.py')).toBe('python')
    expect(getLanguageId('ts')).toBe('typescript')
    expect(getLanguageId('main.rs')).toBeNull()
    expect(getLanguageId('Dockerfile')).toBeNull()
  })

  it('covers every required language', () => {
    for (const id of [
      'markdown',
      'html',
      'java',
      'python',
      'c',
      'cpp',
      'go',
      'javascript',
      'typescript',
      'json',
      'css',
      'yaml',
      'shell',
    ]) {
      expect(LANGUAGES[id], id).toBeDefined()
    }
    expect(Object.values(EXTENSION_MAP).every((id) => LANGUAGES[id])).toBe(true)
  })
})

describe('highlightCode', () => {
  it('escapes dangerous input instead of emitting raw markup', () => {
    const html = highlightCode('<img src=x onerror="alert(1)">', 'js')
    expect(html).not.toContain('<img')
    expect(html).toContain('&lt;img')
    expect(html).toContain('&quot;')
  })

  it('wraps keywords, strings, comments and numbers in spans', () => {
    const html = highlightCode('const x = 42 // hi\nlet s = "ok"', 'js')
    expect(html).toContain('tok--keyword')
    expect(html).toContain('tok--number')
    expect(html).toContain('tok--comment')
    expect(html).toContain('tok--string')
  })

  it('tokenizes python triple-quoted strings and decorators', () => {
    const html = highlightCode('@app.route\ndef f():\n    """doc"""\n    return 1', 'py')
    expect(html).toContain('tok--attr')
    expect(html).toContain('tok--string')
    expect(html).toContain('tok--keyword')
  })

  it('tokenizes json keys separately from string values', () => {
    const html = highlightCode('{"a": "b", "n": 3}', 'json')
    expect(html).toContain('tok--key')
    expect(html).toContain('tok--string')
    expect(html).toContain('tok--number')
  })

  it('falls back to escaped plain text for unknown extensions', () => {
    const html = highlightCode('<b>&</b>', 'weird')
    expect(html).toContain('syntax-highlight--plaintext')
    expect(html).toBe(
      '<pre class="syntax-highlight syntax-highlight--plaintext"><code>' +
        '&lt;b&gt;&amp;&lt;/b&gt;</code></pre>',
    )
  })

  it('returns the plaintext fallback when no extension is given', () => {
    expect(highlightCode('hello')).toContain('syntax-highlight--plaintext')
  })
})
