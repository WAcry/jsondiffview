// Highlight source text without converting numbers, sorting keys or changing escapes.
const tokens = /"(?:\\.|[^"\\])*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null/g
const ansi = /\x1b\[(0|31|32|33|36)m/g
const styles = { "+": "added", "-": "removed", "~": "modified", ">": "moved", "…": "omitted" }
const colors = { 31: "removed", 32: "added", 33: "modified", 36: "moved" }

function span(text, style) {
  const element = document.createElement("span")
  element.className = style
  element.textContent = text
  return element
}

function paintJSON(target, source) {
  const fragment = document.createDocumentFragment()
  let last = 0
  for (const token of source.matchAll(tokens)) {
    const text = token[0]
    const end = token.index + text.length
    const kind = text.startsWith('"')
      ? /^\s*:/.test(source.slice(end)) ? "key" : "string"
      : /^[-\d]/.test(text) ? "number" : "literal"
    fragment.append(source.slice(last, token.index), span(text, kind))
    last = end
  }
  fragment.append(source.slice(last))
  target.replaceChildren(fragment)
}

// Insert whitespace between JSON tokens. Never re-encode numbers or strings.
// Bound the result as well as the input, especially for deeply nested arrays.
function indent(source, limit) {
  const parts = []
  let length = 0
  let depth = 0
  let previous = ""
  for (const [token] of source.matchAll(/"(?:\\.|[^"\\])*"|[[\]{},:]|[^\s[\]{},:"]+/g)) {
    const open = previous === "{" || previous === "["
    const close = token === "}" || token === "]"
    if (close) depth--
    if (depth < 0 || depth > 256) return null
    let prefix = ""
    if (previous === ":") prefix = " "
    else if (previous === "," || open !== close) prefix = "\n" + "  ".repeat(depth)
    length += prefix.length + token.length
    if (length > limit) return null
    parts.push(prefix, token)
    if (token === "{" || token === "[") depth++
    previous = token
  }
  return parts.join("")
}

export const maxBytes = 1024 * 1024
export const exceedsLimit = text => new TextEncoder().encode(text).length > maxBytes

export function attachEditor(panel, onChange, copy, onFiles) {
  const input = panel.querySelector("textarea")
  const paint = panel.querySelector(".paint")
  const lines = panel.querySelector(".lines")
  const file = panel.querySelector("[type=file]")
  const filename = panel.querySelector(".filename")
  const error = panel.querySelector(".file-error")
  let name = ""
  let edited = false

  function scroll() {
    lines.scrollTop = paint.scrollTop = input.scrollTop
    paint.scrollLeft = input.scrollLeft
  }

  // Reserve only the native scrollbar space. Let CSS size the layers
  // together, including fractional column widths and live pane resizing.
  function sizeLayers() {
    paint.style.right = (input.offsetWidth - input.clientWidth) + "px"
    lines.style.bottom = paint.style.bottom = (input.offsetHeight - input.clientHeight) + "px"
    scroll()
  }
  new ResizeObserver(sizeLayers).observe(input)

  function refresh() {
    error.hidden = true
    filename.textContent = name && edited ? name + " *" : name
    filename.title = name && edited ? name + " (edited)" : name
    const text = input.value
    const count = (text.match(/\n/g)?.length ?? 0) + 1
    const raw = text.length > 32_768 || count > 2_000
    input.parentElement.classList.toggle("raw", raw)
    input.parentElement.classList.toggle("long", count > 999)
    if (raw) paint.replaceChildren()
    else paintJSON(paint, text)
    lines.textContent = count > 50_000 ? "" : Array.from({ length: count }, (_, i) => i + 1).join("\n")
    sizeLayers()
  }

  function set(text, original = "", changed = false) {
    input.value = text
    input.scrollTop = input.scrollLeft = 0
    name = original
    edited = changed
    refresh()
  }

  function warn(message) {
    error.textContent = message
    error.hidden = false
  }

  panel.querySelector(".format").onclick = () => {
    const source = input.value
    if (exceedsLimit(source)) return warn("Input exceeds 1 MiB.")
    try {
      // Syntax guard for the editor only. Discard the parsed value and
      // format the source tokens, keeping duplicate keys visible to jdv.
      JSON.parse(source)
    } catch {
      return warn("Fix the JSON syntax before formatting.")
    }
    const formatted = indent(source, maxBytes)
    if (formatted === null || exceedsLimit(formatted)) return warn("Formatted JSON is too large.")
    if (source !== formatted) {
      set(formatted, name, true)
      onChange()
    }
    input.focus()
  }
  const load = files => onFiles([...files], input.id)
  panel.querySelector(".copy").onclick = () => copy(input.value)
  panel.querySelector(".file").onclick = () => file.click()
  file.onchange = () => {
    load(file.files)
    file.value = ""
  }
  panel.ondragover = event => {
    if (!event.dataTransfer.types.includes("Files")) return
    event.preventDefault()
    panel.classList.add("drag")
  }
  panel.ondragleave = () => panel.classList.remove("drag")
  panel.ondrop = event => {
    if (!event.dataTransfer.files.length) return
    event.preventDefault()
    panel.classList.remove("drag")
    event.stopPropagation()
    load(event.dataTransfer.files)
  }
  input.onscroll = scroll
  input.oninput = () => {
    edited = true
    refresh()
    onChange()
  }
  return {
    input, set, warn,
    get: () => [input.value, name, edited],
    path: () => name && !edited && !/[\x00-\x1f\x7f]/.test(name) ? name : input.id + ".json"
  }
}

export function showCode(container, text, format) {
  const plain = text.replace(ansi, "")
  container.classList.add("plain")
  container.scrollTop = 0
  if (plain.length > 65_536) {
    container.textContent = plain
  } else if (format === "json") {
    const formatted = indent(text, 120_000)
    if (!formatted || formatted.length > 65_536) container.textContent = formatted || text
    else paintJSON(container, formatted)
  } else if (format === "stat") {
    container.textContent = plain
  } else {
    const fragment = document.createDocumentFragment()
    for (const line of text.split("\n")) {
      if (!line) continue
      const raw = line.replace(ansi, "")
      const role = styles[raw[0]] || ""
      const row = span("", "row " + role)
      if (role && role !== "omitted" && (raw[0] !== "~" || !/[{[]$/.test(raw))) {
        row.classList.add("highlight")
      }
      let last = 0
      let style
      for (const code of line.matchAll(ansi)) {
        const piece = line.slice(last, code.index)
        if (piece) row.append(style && style !== role ? span(piece, style) : piece)
        style = colors[code[1]]
        last = code.index + code[0].length
      }
      row.append(line.slice(last) + "\n")
      fragment.append(row)
    }
    container.classList.remove("plain")
    container.replaceChildren(fragment)
  }
  return plain
}
