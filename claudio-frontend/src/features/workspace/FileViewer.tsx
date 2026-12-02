import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, FileText, X } from 'lucide-react'
import { downloadApi } from '../../api/client'
import { highlightCode } from '../../utils/syntaxHighlight'

/**
 * Side panel that previews a workspace file next to the file list.
 *
 * Content is fetched through the same `/workspace/files/download` endpoint
 * the workspace tab already uses, then rendered through the self-contained
 * highlighter (`syntaxHighlight`) as escaped HTML with token spans.
 */

// Files above this size are not previewed (the download endpoint streams
// the whole body into memory, so we keep the preview bounded).
const MAX_PREVIEW_BYTES = 512 * 1024

export interface FileViewerProps {
  path: string
  name: string
  sessionId: string | null
  onClose: () => void
}

interface FileContent {
  tooLarge: boolean
  size: number
  text: string
}

export default function FileViewer({
  path,
  name,
  sessionId,
  onClose,
}: FileViewerProps) {
  const contentQ = useQuery({
    queryKey: ['workspace-file-content', sessionId, path],
    queryFn: async (): Promise<FileContent> => {
      const blob = await downloadApi.get(
        `/workspace/files/download?path=${encodeURIComponent(path)}${
          sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ''
        }`,
      )
      if (blob.size > MAX_PREVIEW_BYTES) {
        return { tooLarge: true, size: blob.size, text: '' }
      }
      return { tooLarge: false, size: blob.size, text: await blob.text() }
    },
  })

  const html = contentQ.data
    ? highlightCode(contentQ.data.text, name)
    : ''

  return (
    <div className="flex h-full min-w-0 flex-col bg-white">
      <div className="flex items-center gap-2 border-b border-black/10 bg-black/[0.02] px-4 py-2">
        <FileText size={15} className="shrink-0 text-brand" />
        <span
          className="min-w-0 flex-1 truncate font-mono text-xs font-medium text-black/80"
          title={path}
        >
          {name}
        </span>
        <span className="shrink-0 text-[11px] text-black/40">{path}</span>
        <button
          onClick={onClose}
          title="Close preview"
          className="shrink-0 rounded p-1 text-black/50 hover:bg-black/5 hover:text-black/80"
        >
          <X size={15} />
        </button>
      </div>

      <div className="scroll-thin file-viewer-body min-h-0 flex-1 overflow-auto">
        {contentQ.isLoading ? (
          <div className="flex h-full items-center justify-center text-sm text-black/40">
            Loading file…
          </div>
        ) : contentQ.isError ? (
          <div className="flex items-center gap-2 p-4 text-sm text-red-600">
            <AlertTriangle size={15} />
            Could not load file: {String(contentQ.error)}
          </div>
        ) : contentQ.data?.tooLarge ? (
          <div className="p-4 text-sm text-black/50">
            File is too large to preview ({contentQ.data.size} bytes). Use
            download instead.
          </div>
        ) : (
          // highlightCode HTML-escapes every run of text before wrapping it
          // in token spans, so untrusted file content cannot inject markup.
          // eslint-disable-next-line react/no-danger
          <div dangerouslySetInnerHTML={{ __html: html }} />
        )}
      </div>
    </div>
  )
}
