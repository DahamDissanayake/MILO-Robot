// Software card: installed and latest version, and the Update button.
// Polls /api/update, so it also rides out the bridge restarting during an
// update and sends the user to the login page once the new process is up
// (sessions do not survive a restart).
const BUSY_POLL_MS = 2000;
const IDLE_POLL_MS = 10000;
const IN_PROGRESS = ["preparing", "switching", "testing_rollback"];

const REFUSALS = {
  "not-controlling": "Take control first.",
  "safe-mode-updating": "An update is already running.",
  "update-running": "An update is already running.",
  "no-update": "Milo already has the latest version.",
  "updater-not-installed": "The updater is not installed on this robot.",
};

const RESULTS = {
  succeeded: "Last update worked",
  rolled_back: "Last update was undone",
  rollback_failed: "Last update failed, and the previous version is not healthy",
  failed: "Last update failed",
  interrupted: "Last update was interrupted",
  rollback_test_passed: "Rollback test passed",
};

function progressText(data) {
  const state = data.last && data.last.state;
  if (data.phase === "lying_down") return "Milo is lying down…";
  if (state === "switching") return "Restarting into the new version and checking it…";
  if (data.safe_mode) return "Downloading and preparing the update. This can take several minutes.";
  if (IN_PROGRESS.includes(state)) return "An update is running…";
  return "";
}

export default {
  id: "update", title: "Software",
  mount(el, { bus }) {
    el.innerHTML = `
      <div>Installed: <b data-f="installed">…</b></div>
      <div>Latest: <b data-f="latest">…</b></div>
      <p data-f="state" class="update-state" role="status"></p>
      <button class="btn" data-f="button" disabled>Update</button>
      <div data-f="hint" class="muted update-note"></div>
      <div data-f="result" class="update-note"></div>`;
    const field = (name) => el.querySelector(`[data-f="${name}"]`);
    const button = field("button");

    let data = null;
    let reachable = true;
    let notice = "";  // why the last press was refused
    let timer = null;
    let stopped = false;

    function busy() {
      return !!data && (!!progressText(data) || !reachable);
    }

    function render() {
      if (!data) {
        field("state").textContent = reachable ? "Checking…" : "Cannot reach Milo. Retrying…";
        return;
      }
      field("installed").textContent = data.installed || "unknown";
      field("latest").textContent = data.latest || "unknown";

      const progress = progressText(data);
      let state = progress;
      if (!reachable) state = "Milo is restarting or out of reach. Reconnecting…";
      else if (!state && !data.updater_installed) state = REFUSALS["updater-not-installed"];
      else if (!state && data.check_error) state = `${data.check_error}.`;
      else if (!state) state = data.available ? "An update is available." : "Milo is up to date.";
      field("state").textContent = state;
      field("state").classList.toggle("available", reachable && !progress && data.available);

      const offer = reachable && !progress && data.available && data.updater_installed;
      button.hidden = !offer;
      button.disabled = !bus.controlled;
      let hint = "";
      if (notice) hint = notice;
      else if (data.safe_mode) hint = "Safe mode: Milo cannot be moved. STOP still works.";
      else if (offer && !bus.controlled) hint = "Take control to update.";
      field("hint").textContent = hint;

      // textContent only: the message can quote a command's output.
      const lines = [];
      if (data.error) lines.push(data.error);
      const last = data.last;
      if (!progress && last && RESULTS[last.state]) {
        const detail = last.message ? `: ${last.message}` : "";
        lines.push(`${RESULTS[last.state]} (${last.version || "unknown version"})${detail}`);
      }
      field("result").textContent = lines.join("\n");
    }

    async function refresh() {
      clearTimeout(timer);
      try {
        const res = await fetch("/api/update");
        if (res.status === 401) { location.href = "/login"; return; }
        if (!res.ok) throw new Error(res.statusText);
        data = await res.json();
        reachable = true;
      } catch {
        reachable = false;
      }
      if (stopped) return;
      render();
      clearTimeout(timer);  // two refreshes may overlap; keep one timer
      timer = setTimeout(refresh, busy() ? BUSY_POLL_MS : IDLE_POLL_MS);
    }

    button.onclick = async () => {
      if (!confirm(`Update Milo to ${data.latest}?\n\nMilo will lie down, stay still and restart. ` +
                   "It can take several minutes. Keep it powered.")) return;
      button.disabled = true;
      notice = "";
      try {
        const res = await fetch("/api/update/start", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ client: bus.clientId, confirm: true }),
        });
        const reply = await res.json();
        if (reply.error) notice = REFUSALS[reply.error] || reply.error;
      } catch {
        notice = "Could not reach Milo.";
      }
      refresh();
    };

    const offs = [
      bus.on("control", () => { notice = ""; refresh(); }),
      bus.on("_close", () => { render(); refresh(); }),
      bus.on("_open", refresh),
    ];
    refresh();

    return () => { stopped = true; clearTimeout(timer); offs.forEach((off) => off()); };
  },
};
