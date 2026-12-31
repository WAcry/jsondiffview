import { focusPane } from "./layout.js"
import { samples, preview } from "./examples.js"
import { attachEditor, exceedsLimit, maxBytes, showCode } from "./code.js"

const $ = id => document.getElementById(id)
const tabs = document.querySelectorAll("[data-format]")
const paging = document.querySelector(".paging")
const pageSize = 50
const defaults = { mode: "match", keys: [], at: "", ignore: [] }
let settings = defaults
let format = "text"
let offset = 0
let plain = ""
let fileRange = ""
let revision = 0
let toastTimer

function notify(message) {
  $("toast").textContent = message
  $("toast").hidden = false
  clearTimeout(toastTimer)
  toastTimer = setTimeout(() => { $("toast").hidden = true }, 3000)
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text)
    notify("Copied to clipboard")
  } catch {
    notify("Clipboard unavailable. Select the text and copy it manually.")
  }
}

const before = attachEditor($("before-panel"), edited, copy, loadFiles)
const after = attachEditor($("after-panel"), edited, copy, loadFiles)

async function loadFiles(files, side) {
  if (!files.length) return
  const first = side === "before" ? before : after
  if (files.length > 2) return first.warn("Choose one file or a pair.")
  const ticket = ++revision
  const destinations = files.length === 2 ? [before, after] : [first]
  // Read both before changing either document. A partial load could leave
  // the user comparing a real file with the other half of an example.
  const inputs = await Promise.all(files.map(async file => {
    if (file.size > maxBytes) return { error: "File exceeds 1 MiB." }
    try {
      const bytes = await file.arrayBuffer()
      const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes)
      return { text, name: file.name }
    } catch {
      return { error: "Cannot read UTF-8." }
    }
  }))
  if (ticket !== revision) return
  const failure = inputs.findIndex(input => input.error)
  if (failure !== -1) {
    first.warn(files[failure].name + " — " + inputs[failure].error + " Inputs unchanged.")
    return
  }
  inputs.forEach((input, i) => destinations[i].set(input.text, input.name))
  if (files.length === 2) focusPane("before-panel")
  edited()
}

document.ondragover = event => {
  if (event.dataTransfer.types.includes("Files")) event.preventDefault()
}
document.ondrop = event => {
  if (!event.dataTransfer.files.length) return
  event.preventDefault()
  loadFiles([...event.dataTransfer.files], "before")
}

function request() {
  return {
    before: before.input.value,
    after: after.input.value,
    ...settings,
    format,
    view: $("view").value,
    values: $("values").checked,
    offset,
    limit: format === "json" || format === "paths" ? pageSize : null
  }
}

function command(options) {
  const quote = text => /^[A-Za-z0-9_./~:-]+$/.test(text) ? text : "'" + text.replaceAll("'", "'\\''") + "'"
  const args = ["jdv"]
  if (format !== "text") args.push("-f", format)
  if (format === "text" && options.view !== "review") args.push("-v", options.view)
  if (options.mode === "index") args.push("--array-mode", "index")
  for (const key of options.keys) args.push("-k", quote(key))
  if (options.at) args.push("--at", quote(options.at))
  for (const field of options.ignore) args.push("--ignore", quote(field))
  if (format === "json" && !options.values) args.push("--no-values")
  if (options.offset) args.push("--offset", options.offset)
  if (options.limit) args.push("--limit", options.limit)
  for (const file of [before.path(), after.path()]) args.push(quote(file.startsWith("-") ? "./" + file : file))
  return args.join(" ")
}

function clearOutput(label, message = "") {
  $("counts").textContent = label
  $("output").replaceChildren()
  $("message").textContent = message
  $("message").hidden = !message
  $("copy-result").disabled = $("download-result").disabled = true
  paging.hidden = true
  plain = ""
}

function show({ text, counts, error }) {
  clearOutput("")
  if (error) {
    const label = error.startsWith("old:") ? "Before" : error.startsWith("new:") ? "After" : "Comparison"
    clearOutput(label, error.replace(/^(old|new): /, ""))
    return
  }
  const title = document.createElement("strong")
  title.textContent = counts.total === 1 ? "1 change" : counts.total + " changes"
  $("counts").append(title)
  for (const [kind, symbol] of Object.entries({ added: "+", removed: "−", modified: "~", moved: "↗" })) {
    if (!counts[kind]) continue
    const item = document.createElement("span")
    item.className = kind
    item.textContent = symbol + counts[kind]
    item.title = counts[kind] + " " + kind
    item.setAttribute("aria-label", item.title)
    $("counts").append(item)
  }

  if (text) {
    plain = showCode($("output"), text, format)
    $("copy-result").disabled = $("download-result").disabled = false
  } else {
    $("output").classList.add("plain")
    $("output").textContent = "No semantic differences."
  }
  fileRange = ""
  if ((format === "json" || format === "paths") && counts.total > pageSize) {
    paging.hidden = false
    const end = Math.min(offset + pageSize, counts.total)
    fileRange = "-" + (offset + 1) + "-" + end
    $("page").textContent = (offset + 1) + "–" + end + " of " + counts.total
    $("previous").disabled = !offset
    $("next").disabled = offset + pageSize >= counts.total
  }
  const scope = fileRange ? "this page (" + $("page").textContent + ")" : "output"
  for (const action of ["copy", "download"]) {
    const button = $(action + "-result")
    button.title = (action === "copy" ? "Copy " : "Download ") + scope
    button.setAttribute("aria-label", button.title)
  }
}

// Send only the latest edit after a comparison completes. An older reply
// must never overwrite results for new inputs or a different output tab.
let worker
let ready = false
let busy = false
let id = 0
let pending
let timer
let watchdog

function status(message, style = "") {
  $("runtime").textContent = message
  $("runtime").className = style
}

function failed() {
  worker?.terminate()
  clearTimeout(watchdog)
  busy = ready = false
  status("Engine unavailable", "error")
  $("retry").hidden = false
  if (pending || !plain) clearOutput("Offline", "Could not run the comparison. Retry or use the CLI below.")
}

function send() {
  if (!ready || busy || !pending) return
  busy = true
  status("Comparing…")
  worker.postMessage(pending)
  pending = undefined
  watchdog = setTimeout(failed, 20000)
}

function start() {
  $("retry").hidden = true
  status("Loading…")
  try {
    worker = new Worker(new URL("./worker.js", import.meta.url), { type: "module" })
  } catch {
    failed()
    return
  }
  worker.onerror = failed
  watchdog = setTimeout(failed, 90000)
  worker.onmessage = ({ data }) => {
    clearTimeout(watchdog)
    if (data.failed) return failed()
    if (data.ready) ready = true
    else if (data.id === id) show(data.result)
    busy = false
    status("Local", "ready")
    send()
  }
}

function update({ delay = 0, keepPage = false, initial = false } = {}) {
  clearTimeout(timer)
  pending = undefined
  id++
  if (!keepPage) offset = 0
  const options = request()
  $("command").textContent = command(options)
  if (!options.before.trim() || !options.after.trim()) {
    clearOutput("Waiting for input")
    $("output").classList.add("plain")
    $("output").textContent = "Enter a JSON document on each side to compare."
    return
  }
  if ([options.before, options.after].some(exceedsLimit)) {
    clearOutput("Input too large", "Use the CLI for files over 1 MiB.")
    return
  }
  if (initial) show(preview)
  else if (!$("retry").hidden) clearOutput("Offline", "Retry loading the comparison engine.")
  else clearOutput(ready ? "Comparing…" : "Loading…")
  timer = setTimeout(() => {
    pending = { id, request: options }
    send()
  }, delay)
}

function edited() {
  revision++
  $("sample").value = ""
  update({ delay: 300 })
}

function run() {
  if (!$("retry").hidden) start()
  update()
  focusPane("result")
}

function setOptions(next) {
  settings = { ...defaults, ...next }
  const count = Number(settings.mode !== "match") + Number(!!settings.at) + settings.ignore.length + settings.keys.length
  $("option-count").hidden = !count
  $("option-count").textContent = count
}

function fillOptions(options) {
  $("at").value = options.at
  $("mode").value = options.mode
  $("keys").value = options.keys.join(", ")
  $("keys").disabled = options.mode === "index"
  $("ignore").value = options.ignore.join("\n")
}

$("configure").onclick = () => {
  fillOptions(settings)
  $("options").showModal()
}
$("cancel").onclick = () => $("options").close()
$("defaults").onclick = () => fillOptions(defaults)
$("mode").onchange = () => { $("keys").disabled = $("mode").value === "index" }
$("options").querySelector("form").onsubmit = event => {
  event.preventDefault()
  setOptions({
    mode: $("mode").value,
    keys: $("keys").disabled ? [] : $("keys").value.split(",").map(key => key.trim()).filter(Boolean),
    at: $("at").value,
    ignore: $("ignore").value.split("\n").filter(Boolean)
  })
  $("options").close()
  update()
}

function selectFormat(next) {
  format = next
  for (const tab of tabs) tab.setAttribute("aria-pressed", tab.dataset.format === format)
  $("context").hidden = format !== "text"
  $("with-values").hidden = format !== "json"
}

function sample(initial = false) {
  revision++
  const example = samples[Number($("sample").value)]
  before.set(example.before, example.stem + "-before.json")
  after.set(example.after, example.stem + "-after.json")
  setOptions({ keys: example.keys || [] })
  if (initial) selectFormat("text")
  update({ initial })
}

const placeholder = new Option("Examples", "")
placeholder.disabled = true
$("sample").add(placeholder)
for (const [index, example] of samples.entries()) $("sample").add(new Option(example.title, index))
$("sample").value = "0"
$("sample").onchange = () => sample()
$("restore").onclick = () => {
  if (!$("sample").value) $("sample").value = "0"
  $("view").value = "review"
  $("values").checked = true
  selectFormat("text")
  sample()
}
$("clear").onclick = () => {
  revision++
  $("sample").value = ""
  before.set("")
  after.set("")
  focusPane("before-panel")
  before.input.focus()
  update()
}
$("swap-inputs").onclick = () => {
  revision++
  const old = before.get()
  before.set(...after.get())
  after.set(...old)
  update()
}
$("compare").onclick = $("retry").onclick = run
document.onkeydown = event => {
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter" && !$("options").open) {
    event.preventDefault()
    run()
  }
}
if (/Mac|iPhone|iPad/.test(navigator.platform)) $("compare").title = "Compare (⌘ + Enter)"
for (const tab of tabs) {
  tab.onclick = () => {
    selectFormat(tab.dataset.format)
    update()
  }
}
$("view").onchange = () => update()
$("values").onchange = () => update({ keepPage: true })
$("previous").onclick = () => { offset -= pageSize; update({ keepPage: true }) }
$("next").onclick = () => { offset += pageSize; update({ keepPage: true }) }
$("copy-result").onclick = () => copy(plain)
$("copy-command").onclick = () => copy($("command").textContent)
$("download-result").onclick = () => {
  const json = format === "json"
  const url = URL.createObjectURL(new Blob([plain], { type: json ? "application/json" : "text/plain" }))
  const link = document.createElement("a")
  link.download = "jdv-" + format + fileRange + (json ? ".json" : ".txt")
  link.href = url
  link.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function theme(dark) {
  document.documentElement.dataset.theme = dark ? "dark" : "light"
  $("theme").querySelector("use").setAttribute("href", dark ? "#sun" : "#moon")
}
$("theme").onclick = () => theme(document.documentElement.dataset.theme !== "dark")
theme(matchMedia("(prefers-color-scheme: dark)").matches)
sample(true)
start()
