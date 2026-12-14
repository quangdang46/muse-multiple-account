import { bytes } from "./format"
import type { ExportChatResult, ExportFormat } from "./protocol"

export const EXPORT_FORMATS: ExportFormat[] = ["md", "json", "html"]

export const EXPORT_USAGE = "/export [tên] [--format md|json|html]"

/** What `/export …` asks the bridge for. Absent name = the bridge
 *  generates one; absent format = the bridge's default. */
export type ExportRequest = { name?: string; format?: ExportFormat }

export type ExportParse =
  | { ok: true; value: ExportRequest }
  | { ok: false; error: string }

const isFormat = (s: string): s is ExportFormat =>
  (EXPORT_FORMATS as string[]).includes(s.toLowerCase())

/** Format implied by a file name's extension ("report.JSON" → "json"),
 *  or null when the name carries no export extension. */
export function exportFormatFromName(name: string): ExportFormat | null {
  const m = name.match(/\.(md|json|html)$/i)
  return m ? (m[1]!.toLowerCase() as ExportFormat) : null
}

const fail = (error: string): ExportParse => ({ ok: false, error })

/**
 * Parse the argument of `/export [tên] [--format md|json|html]`.
 * The name is one token (no spaces); `--format` may come before or
 * after it, as `--format json` or `--format=json`. A name ending in
 * .md/.json/.html implies that format and the extension is stripped
 * before sending, so the bridge never doubles it ("report.json.json").
 * Anything else — unknown format/flag, a second name, a format that
 * disagrees with the extension — is an error the caller toasts
 * instead of sending a request the bridge would have to guess at.
 */
export function parseExportArg(arg: string): ExportParse {
  const tokens = arg.trim().split(/\s+/).filter(Boolean)
  let name: string | undefined
  let format: ExportFormat | undefined

  for (let i = 0; i < tokens.length; i++) {
    const token = tokens[i]!
    if (token === "--format" || token.startsWith("--format=")) {
      if (format) return fail(`--format bị lặp lại. Dùng: ${EXPORT_USAGE}`)
      const value = token === "--format" ? tokens[++i] : token.slice("--format=".length)
      if (!value) return fail(`--format thiếu giá trị (md, json hoặc html). Dùng: ${EXPORT_USAGE}`)
      if (!isFormat(value))
        return fail(`Format "${value}" không hỗ trợ — chỉ md, json hoặc html. Dùng: ${EXPORT_USAGE}`)
      format = value.toLowerCase() as ExportFormat
    } else if (token.startsWith("-")) {
      return fail(`Flag "${token}" không hỗ trợ. Dùng: ${EXPORT_USAGE}`)
    } else if (name !== undefined) {
      return fail(`Thừa "${token}" — tên file chỉ một từ, không khoảng trắng. Dùng: ${EXPORT_USAGE}`)
    } else {
      name = token
    }
  }

  if (name !== undefined) {
    const implied = exportFormatFromName(name)
    if (implied) {
      const base = name.slice(0, name.length - implied.length - 1)
      if (!base) return fail(`Tên file trống trước đuôi .${implied}. Dùng: ${EXPORT_USAGE}`)
      if (format && format !== implied)
        return fail(`Tên "${name}" là .${implied} nhưng --format ${format} — bỏ một trong hai. Dùng: ${EXPORT_USAGE}`)
      name = base
      format = implied
    }
  }

  return {
    ok: true,
    value: {
      ...(name !== undefined ? { name } : {}),
      ...(format !== undefined ? { format } : {}),
    },
  }
}

/** Success toast: absolute path first-class, then what landed in it. */
export function exportDoneText(res: ExportChatResult): string {
  const counts = `${res.messages} message · ${res.attachments} attachment`
  const size = res.bytes > 0 ? ` · ${bytes(res.bytes)}` : ""
  return `Đã export ${counts}${size} → ${res.path}`
}

/** The folder to offer opening: the bridge's `dir`, else the path's parent. */
export function exportDir(res: ExportChatResult): string | null {
  if (res.dir) return res.dir
  const cut = Math.max(res.path.lastIndexOf("/"), res.path.lastIndexOf("\\"))
  return cut > 0 ? res.path.slice(0, cut) : null
}
