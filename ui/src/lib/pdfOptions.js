// Match the locally bundled PDF.js worker and resource versions in every viewer.
const resourceBase = `${import.meta.env.BASE_URL}pdfjs/`

export const PDF_OPTIONS = {
  cMapUrl: `${resourceBase}cmaps/`,
  cMapPacked: true,
  standardFontDataUrl: `${resourceBase}standard_fonts/`,
  wasmUrl: `${resourceBase}wasm/`,
}
