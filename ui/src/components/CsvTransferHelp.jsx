import React from 'react'

export default function CsvTransferHelp() {
  return (
    <details className="max-w-sm text-left text-xs text-muted-foreground">
      <summary className="cursor-pointer">CSV editing limits</summary>
      <div className="mt-2 space-y-2">
        <p>Use JSON for exact transfer. Saving CSV in a spreadsheet can change IDs, line breaks or long text.</p>
        <p>Open CSV as UTF-8 with a comma separator. Keep text columns as Text. In Sheets, use File → Import and turn off “Convert text to numbers, dates, and formulas”; in Calc, enable “Format quoted field as text”. Save as UTF-8 CSV.</p>
        <p>For pipeline exports, keep all columns, the csv_encoding marker and existing leading backslashes. They preserve special text and empty values.</p>
        <p>Cell limits: Excel 32,767; Sheets 50,000; tested Calc versions 65,535 characters. Use JSON for longer values. Check saved text before importing: validation cannot detect or undo every spreadsheet change.</p>
      </div>
    </details>
  )
}
