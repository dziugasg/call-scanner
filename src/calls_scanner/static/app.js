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

  // Line colours: a small menu next to the row's colour dot.
  const menu = document.getElementById("color-menu");
  if (menu) {
    let owner = null; // the dot whose menu is open
    const close = (refocus) => {
      if (!owner) return;
      owner.removeAttribute("aria-expanded");
      if (refocus) owner.focus();
      owner = null;
      menu.hidden = true;
    };
    const paint = (row, color) => { if (color) row.dataset.color = color; else delete row.dataset.color; };
    document.addEventListener("click", async (e) => {
      const btn = e.target.closest(".color-btn"), swatch = e.target.closest("#color-menu .swatch");
      if (swatch && owner) {
        const row = owner.closest("tr"), before = row.dataset.color || "", color = swatch.dataset.color;
        close(true);
        paint(row, color);
        try {
          await post(`/api/calls/${row.dataset.id}/color?value=${color}`);
        } catch (err) {
          paint(row, before);
          alert("The colour was not saved. " + err.message);
        }
      } else if (btn && btn !== owner) {
        close();
        owner = btn;
        btn.setAttribute("aria-expanded", "true");
        const now = btn.closest("tr").dataset.color || "";
        menu.querySelectorAll(".swatch").forEach((s) => s.classList.toggle("on", !!now && s.dataset.color === now));
        menu.hidden = false;
        const b = btn.getBoundingClientRect();
        const below = b.bottom + 4 + menu.offsetHeight < window.innerHeight;
        menu.style.left = b.left + window.scrollX + "px";
        menu.style.top = (below ? b.bottom + 4 : b.top - 4 - menu.offsetHeight) + window.scrollY + "px";
        (menu.querySelector(".on") || menu.querySelector(".swatch")).focus({ preventScroll: true });
      } else if (!e.target.closest("#color-menu")) {
        close();
      }
    });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(true); });
  }

  // Manual order: drag a row by its handle (mouse or touch), or move it with the arrow keys.
  const list = document.querySelector("table.sortable tbody");
  if (list) {
    let saving = Promise.resolve();
    const save = (row, undo) => {
      const prev = row.previousElementSibling, next = row.nextElementSibling;
      if (!prev && !next) return;
      const anchor = prev ? `after=${prev.dataset.id}` : `before=${next.dataset.id}`;
      saving = saving.then(() => post(`/api/calls/${row.dataset.id}/move?${anchor}`)).catch((err) => {
        undo();
        alert("The new order was not saved. " + err.message);
      });
    };
    const putBack = (row, home) => list.insertBefore(row, home && home.parentNode === list ? home : null);
    const middle = (r) => { const b = r.getBoundingClientRect(); return b.top + b.height / 2; };

    list.addEventListener("pointerdown", (e) => {
      const handle = e.target.closest(".drag");
      if (!handle || e.button) return;
      e.preventDefault();
      const row = handle.closest("tr");
      const home = row.nextElementSibling;
      const undo = () => putBack(row, home);
      let y = e.clientY, frame = null;

      const place = () => {
        let r;
        while ((r = row.previousElementSibling) && y < middle(r)) list.insertBefore(row, r);
        while ((r = row.nextElementSibling) && y > middle(r)) list.insertBefore(r, row);
      };
      const tick = () => { // scroll the page when dragging near its top or bottom
        const top = document.querySelector("table.sortable th").getBoundingClientRect().bottom + 30;
        const bottom = window.innerHeight - 60;
        const step = y < top ? (y - top) / 4 : y > bottom ? (y - bottom) / 4 : 0;
        if (step) { window.scrollBy(0, Math.max(-22, Math.min(22, step))); place(); }
        frame = requestAnimationFrame(tick);
      };
      const move = (ev) => { if (ev.pointerId === e.pointerId) { y = ev.clientY; place(); } };
      const stop = (keep) => {
        cancelAnimationFrame(frame);
        document.removeEventListener("pointermove", move);
        document.removeEventListener("pointerup", up);
        document.removeEventListener("pointercancel", cancel);
        document.removeEventListener("keydown", key);
        row.classList.remove("dragging");
        document.body.classList.remove("is-dragging");
        if (!keep) undo();
        else if (row.nextElementSibling !== home) save(row, undo);
      };
      const up = (ev) => { if (ev.pointerId === e.pointerId) stop(true); };
      const cancel = () => stop(false);
      const key = (ev) => { if (ev.key === "Escape") stop(false); };

      row.classList.add("dragging");
      document.body.classList.add("is-dragging");
      document.addEventListener("pointermove", move);
      document.addEventListener("pointerup", up);
      document.addEventListener("pointercancel", cancel);
      document.addEventListener("keydown", key);
      frame = requestAnimationFrame(tick);
    });

    list.addEventListener("keydown", (e) => {
      const handle = e.target.closest(".drag");
      if (!handle || !["ArrowUp", "ArrowDown"].includes(e.key)) return;
      e.preventDefault();
      const row = handle.closest("tr"), home = row.nextElementSibling;
      const other = e.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling;
      if (!other) return;
      if (e.key === "ArrowUp") list.insertBefore(row, other); else list.insertBefore(other, row);
      handle.focus();
      save(row, () => putBack(row, home));
    });
  }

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
