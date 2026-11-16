// The Content-Type an audio upload is signed + PUT with (F-119). Pure: no network, no DOM.
//
// The server signs exactly the Content-Type the app asks for and refuses anything not on
// orchestrator.AUDIO_CONTENT_TYPES (S4). File pickers and Voice Memos sometimes give a
// supported file an empty or generic type ('' or 'application/octet-stream'), so when the
// browser's type is not on the list we resolve a canonical type from the file extension.
// The caller must use the SAME returned value for /consultation/upload-url and the R2 PUT.
// A file that is neither (e.g. notes.txt) keeps its own type and the server refuses it with
// a clear message. Keep AUDIO_CONTENT_TYPES equal to the server's list
// (test_upload_limits checks it).

export const AUDIO_CONTENT_TYPES = new Set([
  'audio/webm', 'audio/ogg', 'audio/opus',
  'audio/mp4', 'audio/m4a', 'audio/x-m4a', 'audio/aac', 'audio/x-aac', 'audio/aacp',
  'audio/mpeg', 'audio/mp3', 'audio/x-mp3', 'audio/mpeg3',
  'audio/wav', 'audio/x-wav', 'audio/wave', 'audio/vnd.wave',
  'audio/flac', 'audio/x-flac', 'audio/3gpp', 'audio/3gpp2', 'audio/amr', 'audio/x-caf',
  'video/webm',
])

// Extension -> canonical allowed type (the extensions the file picker offers, plus a few
// recorder/phone formats on the list above).
const BY_EXTENSION = {
  m4a: 'audio/mp4', mp4a: 'audio/mp4', aac: 'audio/aac',
  mp3: 'audio/mpeg', wav: 'audio/wav', wave: 'audio/wav',
  ogg: 'audio/ogg', oga: 'audio/ogg', opus: 'audio/ogg', webm: 'audio/webm',
  flac: 'audio/flac', caf: 'audio/x-caf', amr: 'audio/amr', '3gp': 'audio/3gpp',
}

// "audio/webm;codecs=opus" -> "audio/webm" (lower case); '' when missing.
export function baseType(ct) {
  return typeof ct === 'string' ? ct.split(';')[0].trim().toLowerCase() : ''
}

function extensionOf(name) {
  const m = /\.([a-z0-9]{1,5})$/i.exec(typeof name === 'string' ? name.trim() : '')
  return m ? m[1].toLowerCase() : ''
}

// The type to sign and PUT with. Allowed browser type -> that type (no codec params);
// else a known audio extension -> its canonical type; else the browser's base type, or
// 'application/octet-stream' when there is none (the server refuses both).
export function audioUploadType(blob) {
  const base = baseType(blob && blob.type)
  if (AUDIO_CONTENT_TYPES.has(base)) return base
  const fromName = BY_EXTENSION[extensionOf(blob && blob.name)]
  if (fromName) return fromName
  return base || 'application/octet-stream'
}
