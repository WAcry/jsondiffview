const workspace = document.getElementById("workspace")
const panes = workspace.querySelectorAll(".panel")
const dividers = workspace.querySelectorAll(".split")
const switcher = document.querySelectorAll("[data-panel]")
const mobile = matchMedia("(max-width: 700px)")

export function focusPane(id) {
  for (const panel of panes) panel.classList.toggle("current", id === panel.id)
  for (const button of switcher) button.setAttribute("aria-pressed", button.dataset.panel === id)
  if (workspace.dataset.expanded && workspace.dataset.expanded !== id) expand(null)
}

function expand(active) {
  if (active) workspace.dataset.expanded = active.id
  else delete workspace.dataset.expanded
  for (const panel of panes) {
    const expanded = active === panel
    panel.classList.toggle("expanded", expanded)
    const button = panel.querySelector(".expand")
    button.title = expanded ? "Restore (Esc)" : "Expand"
    button.setAttribute("aria-label", (expanded ? "Restore " : "Expand ") + panel.id.split("-")[0])
    button.querySelector("use").setAttribute("href", expanded ? "#shrink" : "#expand")
  }
}

for (const pane of panes) {
  pane.querySelector(".expand").onclick = () => {
    focusPane(pane.id)
    expand(pane.classList.contains("expanded") ? null : pane)
    pane.querySelector("textarea, #output").focus()
  }
}
for (const button of switcher) button.onclick = () => focusPane(button.dataset.panel)
mobile.addEventListener("change", () => expand(null))
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !document.querySelector("dialog[open]")) expand(null)
})
focusPane("before-panel")

// Each handle controls one boundary. Clamp against its neighbor so the
// editors, output actions and keyboard targets always remain reachable.
function measure() {
  if (!dividers[0].offsetWidth) return
  const min = 100 * 296 / workspace.clientWidth
  const end = Array.from(dividers, divider => 100 * divider.offsetLeft / workspace.clientWidth)
  for (const [i, divider] of dividers.entries()) {
    divider.setAttribute("aria-valuemin", Math.round(i ? end[0] + min : min))
    divider.setAttribute("aria-valuemax", Math.round(i ? 100 - min : end[1] - min))
    divider.setAttribute("aria-valuenow", Math.round(end[i]))
  }
}

function reset() {
  workspace.style.removeProperty("--first")
  workspace.style.removeProperty("--second")
  measure()
}

for (const [i, divider] of dividers.entries()) {
  const move = value => {
    const max = Number(divider.getAttribute("aria-valuemax"))
    const min = Number(divider.getAttribute("aria-valuemin"))
    const position = Math.max(min, Math.min(max, value))
    workspace.style.setProperty(i ? "--second" : "--first", position + "%")
    measure()
  }
  divider.ondblclick = reset
  divider.onpointerdown = event => {
    divider.setPointerCapture(event.pointerId)
    divider.classList.add("moving")
  }
  divider.onpointermove = event => {
    if (divider.hasPointerCapture(event.pointerId)) {
      move(100 * (event.clientX - workspace.getBoundingClientRect().left) / workspace.clientWidth)
    }
  }
  divider.onlostpointercapture = () => divider.classList.remove("moving")
  divider.onkeydown = event => {
    if (event.key === "Enter") reset()
    if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return
    event.preventDefault()
    move(Number(divider.getAttribute("aria-valuenow")) + (event.key === "ArrowLeft" ? -2 : 2))
  }
}
new ResizeObserver(() => {
  if (!dividers[0].offsetWidth) return
  if (Array.from(panes).some(pane => pane.clientWidth < 280)) reset()
  else measure()
}).observe(workspace)
