/**
 * Self-contained syntax highlighting for the file viewer.
 *
 * Converts source text into highlighted HTML with zero third-party
 * dependencies: a small hand-rolled tokenizer driven by per-language rule
 * sets (keywords, strings, comments, numbers and a few language-specific
 * token kinds).
 *
 * Security: every piece of input text is HTML-escaped (see `escapeHtml`)
 * before it is wrapped in a `<span>`, so untrusted file content can never
 * inject markup (XSS). Unknown extensions fall back to escaped plain text.
 */

/** A single token rule: a sticky regex plus the token kind it produces. */
interface TokenRule {
  kind: string
  /** Regex built with the `y` (sticky) flag; matched at the current offset. */
  pattern: RegExp
}

/** A language is an ordered list of rules (first match at a position wins). */
interface LanguageDefinition {
  id: string
  rules: TokenRule[]
}

/**
 * Escape HTML special characters so raw file content can be embedded in
 * markup safely. Applied to every token and every plain-text run.
 */
export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

const sticky = (source: string, extraFlags = ''): RegExp =>
  new RegExp(source, `y${extraFlags}`)

const rule = (kind: string, source: string, extraFlags = ''): TokenRule => ({
  kind,
  pattern: sticky(source, extraFlags),
})

const keywordRule = (words: string): TokenRule =>
  rule('keyword', `\\b(?:${words})\\b`)

const booleanRule = (words: string): TokenRule =>
  rule('boolean', `\\b(?:${words})\\b`)

/** C-style line + block comments. */
const cComments: TokenRule[] = [
  rule('comment', String.raw`//.*`),
  rule('comment', String.raw`/\*[\s\S]*?\*/`),
]

/** Hash-style line comments (python, shell, yaml). */
const hashComment: TokenRule = rule('comment', String.raw`#.*`)

/** Double-quoted string with backslash escapes. */
const dqString: TokenRule = rule(
  'string',
  String.raw`"(?:[^"\\\n]|\\.)*"?`,
)

/** Single-quoted string with backslash escapes. */
const sqString: TokenRule = rule(
  'string',
  String.raw`'(?:[^'\\\n]|\\.)*'?`,
)

/** Integer / float / hex numbers with optional exponent. */
const numberRule: TokenRule = rule(
  'number',
  String.raw`\b0[xX][0-9a-fA-F]+\b|\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b`,
)

const JS_KEYWORDS =
  'break|case|catch|class|const|continue|debugger|default|delete|do|else|' +
  'export|extends|finally|for|from|function|get|if|import|in|instanceof|' +
  'let|new|of|return|set|static|super|switch|this|throw|try|typeof|var|' +
  'void|while|with|yield|async|await'

const TS_EXTRA_KEYWORDS =
  'abstract|as|declare|enum|implements|infer|interface|is|keyof|namespace|' +
  'private|protected|public|readonly|satisfies|type'

const JAVA_KEYWORDS =
  'abstract|assert|boolean|break|byte|case|catch|char|class|const|continue|' +
  'default|do|double|else|enum|extends|final|finally|float|for|goto|if|' +
  'implements|import|instanceof|int|interface|long|native|new|package|' +
  'private|protected|public|record|return|sealed|short|static|strictfp|' +
  'super|switch|synchronized|this|throw|throws|transient|try|var|void|' +
  'volatile|while|yield'

const PYTHON_KEYWORDS =
  'and|as|assert|async|await|break|class|continue|def|del|elif|else|except|' +
  'finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|' +
  'raise|return|try|while|with|yield'

const C_KEYWORDS =
  'auto|break|case|char|const|continue|default|do|double|else|enum|extern|' +
  'float|for|goto|if|inline|int|long|register|return|short|signed|sizeof|' +
  'static|struct|switch|typedef|union|unsigned|void|volatile|while'

const CPP_EXTRA_KEYWORDS =
  'alignas|alignof|and|asm|bool|catch|class|constexpr|decltype|delete|' +
  'dynamic_cast|explicit|export|friend|mutable|namespace|new|noexcept|' +
  'nullptr|operator|or|private|protected|public|reinterpret_cast|static_' +
  'cast|template|this|throw|try|typeid|typename|using|virtual|wchar_t|' +
  'override|final'

const GO_KEYWORDS =
  'break|case|chan|const|continue|default|defer|else|fallthrough|for|func|' +
  'go|goto|if|import|interface|map|package|range|return|select|struct|' +
  'switch|type|var|append|cap|close|delete|len|make|new|panic|recover'

const SHELL_KEYWORDS =
  'if|then|else|elif|fi|for|while|until|do|done|case|esac|esle|function|in|' +
  'select|time|return|break|continue|export|local|readonly|declare|' +
  'typeset|source|alias|set|shift|trap|eval|exec|echo|cd'

const MARKDOWN_RULES: TokenRule[] = [
  rule('code', '```[\\s\\S]*?```'),
  rule('code', '`[^`\\n]+`'),
  rule('heading', String.raw`^#{1,6}[^\n]*`, 'm'),
  rule('comment', String.raw`^>[^\n]*`, 'm'),
  rule('emphasis', String.raw`\*\*[^*\n]+\*\*|__[^_\n]+__`),
  rule('emphasis', String.raw`\*[^*\n]+\*|\b_[^_\n]+_`),
  rule('link', String.raw`\[[^\]\n]*\]\([^)\n]*\)`),
  rule('keyword', String.raw`^\s*(?:[-*+]|\d+\.)(?=\s)`, 'm'),
]

const HTML_RULES: TokenRule[] = [
  rule('comment', String.raw`<!--[\s\S]*?-->`),
  rule('keyword', String.raw`<!DOCTYPE[^>]*>`, 'i'),
  rule('tag', String.raw`</?[a-zA-Z][a-zA-Z0-9-]*`),
  rule('tag', String.raw`/?>`),
  rule('attr', String.raw`[a-zA-Z_:@][a-zA-Z0-9:._-]*(?=\s*=)`),
  dqString,
  sqString,
  rule('keyword', String.raw`&[a-zA-Z][a-zA-Z0-9]*;|&#[0-9]{1,5};`),
]

const JAVA_RULES: TokenRule[] = [
  ...cComments,
  dqString,
  sqString,
  numberRule,
  booleanRule('true|false|null'),
  keywordRule(JAVA_KEYWORDS),
]

const PYTHON_RULES: TokenRule[] = [
  hashComment,
  rule('string', String.raw`"""[\s\S]*?"""|'''[\s\S]*?'''`),
  dqString,
  sqString,
  rule('attr', String.raw`@[A-Za-z_][\w.]*`),
  numberRule,
  booleanRule('True|False|None'),
  keywordRule(PYTHON_KEYWORDS),
  keywordRule('self|cls'),
]

const C_RULES: TokenRule[] = [
  ...cComments,
  dqString,
  sqString,
  numberRule,
  keywordRule(C_KEYWORDS),
]

const CPP_RULES: TokenRule[] = [
  ...cComments,
  dqString,
  sqString,
  numberRule,
  booleanRule('true|false|nullptr'),
  keywordRule(`${C_KEYWORDS}|${CPP_EXTRA_KEYWORDS}`),
]

const GO_RULES: TokenRule[] = [
  ...cComments,
  dqString,
  rule('string', '`[^`]*`?'),
  sqString,
  numberRule,
  booleanRule('true|false|nil|iota'),
  keywordRule(GO_KEYWORDS),
]

const JAVASCRIPT_RULES: TokenRule[] = [
  ...cComments,
  rule('string', '`(?:[^`\\\\]|\\\\.|\\$\\{[^}]*\\})*`?'),
  dqString,
  sqString,
  numberRule,
  booleanRule('true|false|null|undefined|NaN|Infinity'),
  keywordRule(JS_KEYWORDS),
]

const TYPESCRIPT_RULES: TokenRule[] = [
  ...cComments,
  rule('string', '`(?:[^`\\\\]|\\\\.|\\$\\{[^}]*\\})*`?'),
  dqString,
  sqString,
  numberRule,
  booleanRule('true|false|null|undefined'),
  keywordRule(`${JS_KEYWORDS}|${TS_EXTRA_KEYWORDS}`),
]

const JSON_RULES: TokenRule[] = [
  rule('key', String.raw`"(?:[^"\\]|\\.)*"(?=\s*:)`),
  dqString,
  numberRule,
  booleanRule('true|false|null'),
]

const CSS_RULES: TokenRule[] = [
  rule('comment', String.raw`/\*[\s\S]*?\*/`),
  dqString,
  sqString,
  rule('keyword', String.raw`@[\w-]+`),
  rule('property', String.raw`[a-zA-Z-]+(?=\s*:)`),
  rule('number', String.raw`#[0-9a-fA-F]{3,8}\b`),
  rule(
    'number',
    String.raw`\b\d+(?:\.\d+)?(?:px|em|rem|ex|ch|vw|vh|vmin|vmax|%|s|ms|deg|fr|pt|pc|in|cm|mm)?\b`,
  ),
  rule('attr', String.raw`::?[a-zA-Z-]+`),
  rule('keyword', String.raw`!important`),
]

const YAML_RULES: TokenRule[] = [
  rule('comment', String.raw`(^|(?<=\s))#.*`),
  rule('key', String.raw`^[ \t]*[A-Za-z_][A-Za-z0-9_. -]*(?=\s*:(?:\s|$))`, 'm'),
  rule('keyword', String.raw`^\s*-(?=\s)`, 'm'),
  rule('string', String.raw`"(?:[^"\\]|\\.)*"?`),
  rule('string', String.raw`'(?:[^'\\]|'')*'?`),
  numberRule,
  booleanRule('true|false|null|yes|no|on|off'),
  rule('attr', String.raw`[&*][A-Za-z_][\w-]*`),
]

const SHELL_RULES: TokenRule[] = [
  hashComment,
  dqString,
  rule('string', String.raw`'[^']*'?`),
  rule('attr', String.raw`\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\$[0-9@*#?$!-]`),
  numberRule,
  keywordRule(SHELL_KEYWORDS),
]

/** All supported languages, keyed by canonical language id. */
export const LANGUAGES: Record<string, LanguageDefinition> = {
  markdown: { id: 'markdown', rules: MARKDOWN_RULES },
  html: { id: 'html', rules: HTML_RULES },
  java: { id: 'java', rules: JAVA_RULES },
  python: { id: 'python', rules: PYTHON_RULES },
  c: { id: 'c', rules: C_RULES },
  cpp: { id: 'cpp', rules: CPP_RULES },
  go: { id: 'go', rules: GO_RULES },
  javascript: { id: 'javascript', rules: JAVASCRIPT_RULES },
  typescript: { id: 'typescript', rules: TYPESCRIPT_RULES },
  json: { id: 'json', rules: JSON_RULES },
  css: { id: 'css', rules: CSS_RULES },
  yaml: { id: 'yaml', rules: YAML_RULES },
  shell: { id: 'shell', rules: SHELL_RULES },
}

/** Maps a lowercase file extension (no dot) to a language id. */
export const EXTENSION_MAP: Record<string, string> = {
  md: 'markdown',
  markdown: 'markdown',
  mdown: 'markdown',
  mdx: 'markdown',
  html: 'html',
  htm: 'html',
  xhtml: 'html',
  java: 'java',
  py: 'python',
  pyi: 'python',
  pyw: 'python',
  python: 'python',
  c: 'c',
  h: 'c',
  cpp: 'cpp',
  cc: 'cpp',
  cxx: 'cpp',
  hpp: 'cpp',
  hh: 'cpp',
  hxx: 'cpp',
  go: 'go',
  js: 'javascript',
  jsx: 'javascript',
  mjs: 'javascript',
  cjs: 'javascript',
  javascript: 'javascript',
  ts: 'typescript',
  tsx: 'typescript',
  typescript: 'typescript',
  json: 'json',
  jsonc: 'json',
  css: 'css',
  scss: 'css',
  less: 'css',
  yaml: 'yaml',
  yml: 'yaml',
  sh: 'shell',
  bash: 'shell',
  zsh: 'shell',
  ksh: 'shell',
  shell: 'shell',
}

/**
 * Resolve a file extension (with or without a leading dot) or a full
 * filename to a language id, or `null` when the language is unknown.
 */
export function getLanguageId(extensionOrFilename: string): string | null {
  const raw = extensionOrFilename.trim().toLowerCase()
  if (!raw) return null
  const ext = raw.includes('.') ? raw.slice(raw.lastIndexOf('.') + 1) : raw
  const id = EXTENSION_MAP[ext]
  return id && LANGUAGES[id] ? id : null
}

/**
 * Tokenize `code` with the given rule set, HTML-escaping every run of text
 * (token or plain) before wrapping tokens in `<span>` elements.
 */
function tokenize(code: string, rules: TokenRule[]): string {
  let out = ''
  let plain = ''
  let i = 0
  outer: while (i < code.length) {
    for (const r of rules) {
      r.pattern.lastIndex = i
      const m = r.pattern.exec(code)
      if (m && m.index === i && m[0].length > 0) {
        if (plain) {
          out += escapeHtml(plain)
          plain = ''
        }
        out += `<span class="tok tok--${r.kind}">${escapeHtml(m[0])}</span>`
        i += m[0].length
        continue outer
      }
    }
    plain += code[i]
    i += 1
  }
  if (plain) out += escapeHtml(plain)
  return out
}

/**
 * Convert source text to highlighted HTML.
 *
 * @param code raw (untrusted) source text
 * @param extension file extension (".py", "py" or "main.py" all work);
 * unknown or missing extensions fall back to escaped plain text.
 */
export function highlightCode(code: string, extension?: string): string {
  const text = typeof code === 'string' ? code : ''
  const languageId = extension ? getLanguageId(extension) : null
  if (!languageId) {
    return (
      '<pre class="syntax-highlight syntax-highlight--plaintext"><code>' +
      `${escapeHtml(text)}</code></pre>`
    )
  }
  const body = tokenize(text, LANGUAGES[languageId].rules)
  return (
    `<pre class="syntax-highlight" data-language="${languageId}"><code>` +
    `${body}</code></pre>`
  )
}

export default highlightCode
