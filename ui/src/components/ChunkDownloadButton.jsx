import React, { useRef, useState } from 'react'
import { Download, Loader2 } from 'lucide-react'
import { Button } from './ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from './ui/dropdown-menu'
import { downloadFile } from '../lib/pipelineUi'
import CsvTransferHelp from './CsvTransferHelp'

export default function ChunkDownloadButton({ path, label = 'Download chunks', disabled = false }) {
  const [downloading, setDownloading] = useState(false)
  const [error, setError] = useState(null)
  const inFlight = useRef(false)

  async function download(format) {
    if (disabled || inFlight.current) return
    inFlight.current = true
    setDownloading(true)
    setError(null)
    try {
      const separator = path.includes('?') ? '&' : '?'
      const contentType = format === 'json' ? 'application/json' : 'text/csv'
      await downloadFile(`${path}${separator}format=${format}`, `chunks.${format}`, contentType)
    } catch (failure) {
      setError({ path, message: failure?.message || 'Unable to download chunks.' })
    } finally {
      inFlight.current = false
      setDownloading(false)
    }
  }

  return (
    <div className="flex max-w-full flex-col items-end gap-1">
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button variant="outline" size="sm" disabled={disabled || downloading}>
            {downloading ? <Loader2 className="h-4 w-4 mr-2 animate-spin" /> : <Download className="h-4 w-4 mr-2" />}
            {downloading ? 'Downloading…' : label}
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          <p className="max-w-60 px-2 py-1.5 text-xs text-muted-foreground">JSON is recommended for exact transfer. Spreadsheet apps may change CSV values.</p>
          <DropdownMenuItem disabled={disabled || downloading} onSelect={() => download('json')}>JSON</DropdownMenuItem>
          <DropdownMenuItem disabled={disabled || downloading} onSelect={() => download('csv')}>CSV</DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      <CsvTransferHelp />
      {error?.path === path && <p role="alert" className="text-xs text-destructive max-w-full break-words sm:max-w-sm">{error.message}</p>}
    </div>
  )
}
