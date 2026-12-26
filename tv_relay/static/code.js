const RETRY_DELAY_MS = 3000;
const TICK_MS = 1000;

const $ = (id) => document.getElementById(id);

/**
 * Show a short URL for the channel in a dialog when `button` is clicked. It plays
 * audio only if `isAudioOnly()` is true at the time.
 */
export function init({ button, slug, isAudioOnly }) {
  const dialog = $("code");
  let timer;
  let loading = false;
  let shown = false;
  let refreshAt = 0;

  function show(url, suffix = "") {
    const split = url.lastIndexOf("/") + 1;
    $("code-base").textContent = url.slice(0, split);
    $("code-digits").textContent = url.slice(split);
    $("code-suffix").textContent = suffix;
    shown = url !== "";
  }

  async function refresh() {
    loading = true;
    $("code-status").textContent = "Getting a code...";
    try {
      const response = await fetch(`/channels/${slug}/code`, { method: "POST" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const { url, audio_url, rotates_in } = await response.json();
      show(url, isAudioOnly() ? audio_url.slice(url.length) : "");
      refreshAt = Date.now() + rotates_in * 1000;
    } catch {
      show("");
      refreshAt = Date.now() + RETRY_DELAY_MS;
    }
    loading = false;
    update();
  }

  function update() {
    if (loading) return;
    const remaining = Math.ceil((refreshAt - Date.now()) / 1000);
    if (remaining <= 0) {
      if (dialog.open) refresh();
      return;
    }
    $("code-status").textContent = shown
      ? `New code in ${remaining} s`
      : "Couldn't get a code. Retrying...";
  }

  button.addEventListener("click", () => {
    show("");
    refreshAt = 0;
    dialog.showModal();
    clearInterval(timer);
    timer = setInterval(update, TICK_MS);
    update();
  });
  dialog.addEventListener("close", () => clearInterval(timer));
}
