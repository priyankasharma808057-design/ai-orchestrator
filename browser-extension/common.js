// Shared by the panel and the options page.
export const DEFAULT_PORT = 47821;
export const KEY_HEADER = "X-Sutra-Bridge-Key";

export async function loadConfig() {
  const { port = DEFAULT_PORT, key = "" } = await chrome.storage.local.get(["port", "key"]);
  return { port: Number(port) || DEFAULT_PORT, key: String(key) };
}

export async function saveConfig(port, key) {
  await chrome.storage.local.set({ port: Number(port) || DEFAULT_PORT, key: String(key).trim() });
}

/** Talks only to Sutra on this computer. */
export async function sutra(path, { method = "GET", body } = {}) {
  const { port, key } = await loadConfig();
  if (!key) throw new Error("Paste the pairing key from Sutra's Settings into this extension's options first.");
  let res;
  try {
    res = await fetch(`http://127.0.0.1:${port}${path}`, {
      method,
      headers: { [KEY_HEADER]: key, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error(`Sutra is not listening on port ${port}. Open Sutra and turn on the browser bridge in Settings.`);
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Sutra answered ${res.status}`);
  return data;
}
