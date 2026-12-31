// Load all dependencies from this deployment before accepting comparisons.
import { loadPyodide } from "./pyodide.mjs"

async function start() {
  const wheels = ["@WHEELS@"]
  const base = new URL("./", import.meta.url)
  const [python, bridge] = await Promise.all([
    loadPyodide({ indexURL: base.href }),
    fetch(new URL("bridge.py", base)).then(response => {
      if (!response.ok) throw new Error("Cannot load the comparison module")
      return response.text()
    })
  ])
  await python.loadPackage(wheels.map(name => new URL(name, base).href))
  python.runPython(bridge)
  const compare = python.globals.get("run")
  self.onmessage = ({ data: { id, request } }) => {
    try {
      self.postMessage({ id, result: JSON.parse(compare(JSON.stringify(request))) })
    } catch {
      self.postMessage({ id, result: { error: "This input exceeds the browser runtime limits. Try the CLI." } })
    }
  }
  self.postMessage({ ready: true })
}

start().catch(() => self.postMessage({ failed: true }))
