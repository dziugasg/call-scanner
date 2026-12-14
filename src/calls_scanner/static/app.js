// Save / dismiss / restore / re-analyse without page reloads, plus a live "scanning…" indicator.
(function () {
  async function post(url) {
    const r = await fetch(url, { method: "POST" });
    if (!r.ok) throw new Error("Request failed: " + r.status);
    return r.json();
  }

  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    const holder = btn.closest("[data-id]");
    if (!holder) return;
    e.preventDefault();
    const id = holder.dataset.id;
    const action = btn.dataset.action;
    btn.disabled = true;
    try {
      const res = await post(`${holder.dataset.api || "/api/calls"}/${id}/${action}`);
      if (action === "save" || action === "unsave") {
        const on = action === "save";
        btn.dataset.action = on ? "unsave" : "save";
        btn.classList.toggle("on", on);
        if (btn.classList.contains("star-btn")) btn.textContent = on ? "★ Saved" : "☆ Save";
      } else if (action === "dismiss" || action === "restore") {
        if (holder.tagName === "TR" || holder.classList.contains("removable")) {
          holder.style.transition = "opacity .2s";
          holder.style.opacity = "0";
          setTimeout(() => holder.remove(), 200);
        } else {
          location.reload();
        }
      } else if (action === "refresh") {
        btn.textContent = res.queued ? "Queued — reload in a minute" : "Already queued";
        pollStatus();
      }
    } catch (err) {
      alert(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  const el = document.getElementById("job-status");
  let timer = null;
  async function pollStatus() {
    clearTimeout(timer);
    try {
      const r = await fetch("/api/status");
      const s = await r.json();
      if (s.busy) {
        el.hidden = false;
        el.textContent = s.label + (s.pending ? ` (+${s.pending} queued)` : "");
        timer = setTimeout(pollStatus, 4000);
      } else {
        el.hidden = true;
        timer = setTimeout(pollStatus, 30000);
      }
    } catch (_) {
      timer = setTimeout(pollStatus, 30000);
    }
  }
  if (el) pollStatus();
})();
