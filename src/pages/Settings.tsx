import { A, Navigate, useParams } from "@solidjs/router";
import { createEffect, createMemo, createResource, createSignal, For, Match, on, onCleanup, onMount, Show, Switch } from "solid-js";
import { createStore, reconcile } from "solid-js/store";
import {
  activeServer, api, ApiError, appVersion, fmtClock, img, isTauri, refreshUser, serverVersion, upload, user,
  checkNarration, type Info, type Lib, type LibRow, type MetubeOverview, type NarrationConfig, type NarrationInputCheck, type PipeGraph, type Preset, type NarrationOverview, type ScanStatus, type UpscaleOverview, type UserRow, type OpenRouterModel, type OpenRouterState,
} from "../api";
import FolderPicker from "../components/FolderPicker";
import PipelineEditor from "../components/PipelineEditor";
import Select from "../components/Select";
import { applyUpdate, checkUpdate, updateAvailable, updateProgress } from "../update";

const msg = (e: unknown) => (e instanceof Error ? e.message : String(e));

/** Runs an action and shows its error (or a short confirmation) next to the button. */
function useAction() {
  const [note, setNote] = createSignal<{ ok: boolean; text: string } | null>(null);
  const run = async (f: () => Promise<unknown>, done?: string | (() => string)) => {
    setNote(null);
    try {
      await f();
      if (done) setNote({ ok: true, text: typeof done === "function" ? done() : done });
      return true;
    } catch (e) {
      setNote({ ok: false, text: msg(e) });
      return false;
    }
  };
  const Note = () => <Show when={note()}>{(n) => <p class={n().ok ? "ok" : "error"}>{n().text}</p>}</Show>;
  return { run, Note };
}

function pickFile(accept: string): Promise<File | null> {
  return new Promise((resolve) => {
    const input = document.createElement("input");
    input.type = "file";
    input.accept = accept;
    input.onchange = () => resolve(input.files?.[0] ?? null);
    input.click();
  });
}

// ---------- Profile ----------

function Profile() {
  const [cur, setCur] = createSignal("");
  const [pw, setPw] = createSignal("");
  const [pw2, setPw2] = createSignal("");
  const pwAct = useAction();
  const upAct = useAction();
  const avAct = useAction();

  const orAct = useAction();
  const [orState, { refetch: refetchOr }] = createResource(() => api<OpenRouterState>("/me/openrouter"));
  const [orKey, setOrKey] = createSignal("");
  const [orClear, setOrClear] = createSignal(false);
  const [orPrimary, setOrPrimary] = createSignal("");
  const [orFallback, setOrFallback] = createSignal("");
  let filledOr = false;
  createEffect(on(() => orState(), (s) => {
    if (s && !filledOr) {
      filledOr = true;
      setOrPrimary(s.primary_model);
      setOrFallback(s.fallback_model);
    }
  }));
  // (source, fetcher): re-runs whenever key_set flips — a fresh page or a just-saved key re-loads the list.
  const [orModels, { refetch: refetchOrModels }] = createResource(
    () => orState()?.key_set ?? false,
    (keyed) => (keyed ? api<OpenRouterModel[]>("/me/openrouter/models") : Promise.resolve<OpenRouterModel[]>([])),
  );
  const saveOr = (e: Event) => {
    e.preventDefault();
    orAct.run(async () => {
      const body: Record<string, unknown> = {};
      if (orClear()) body.clear_key = true;
      else if (orKey().trim()) body.key = orKey().trim();
      body.primary_model = orPrimary();
      body.fallback_model = orFallback();
      await api("/me/openrouter", { method: "PUT", body: JSON.stringify(body) });
      setOrKey("");
      setOrClear(false);
      filledOr = false; // re-fill from server defaults
      refetchOr();
      refetchOrModels();
    }, "Saved");
  };
  const changeAvatar = async () => {
    const f = await pickFile("image/*");
    if (f) avAct.run(async () => { await upload("/me/avatar", f); await refreshUser(); });
  };
  const savePw = (e: Event) => {
    e.preventDefault();
    pwAct.run(async () => {
      if (pw() !== pw2()) throw new Error("New passwords do not match");
      await api("/me/password", { method: "POST", body: JSON.stringify({ current: cur(), new: pw() }) });
      setCur(""); setPw(""); setPw2("");
    }, "Password changed");
  };
  return (
    <>
      <section class="panel profile">
        <div class="avatar-big">
          <Show when={user()?.img} fallback={<span>{user()?.name.slice(0, 1).toUpperCase()}</span>}>
            <img src={img({ img: user()!.img!, imgv: user()!.imgv ?? 0 }, "s")} alt="" />
          </Show>
        </div>
        <div>
          <h2>{user()?.name}</h2>
          <div class="row-btns">
            <button class="btn" onClick={changeAvatar}>Change picture</button>
            <Show when={user()?.img}>
              <button class="btn" onClick={() => avAct.run(async () => { await api("/me/avatar", { method: "DELETE" }); await refreshUser(); })}>Remove</button>
            </Show>
          </div>
          <avAct.Note />
        </div>
      </section>
      <section class="panel">
        <h2>OpenRouter OCR</h2>
        <p class="muted small">Your API key powers the OpenRouter OCR engine (free vision models) for videos without subtitles. Each user sets their own key; it is encrypted on the server before being stored and never leaves it in clear text. Only free models are listed.</p>
        <Show when={!orState()}><p class="muted small">Loading…</p></Show>
        <Show when={orState()}>
          <Show when={!orState()!.enabled}><p class="error small">The server does not have <code>KELLYFIN_OPENROUTER_SECRET</code> set; your admin needs to add it to the server .env first.</p></Show>
          <Show when={orState()!.enabled}>
            <Show when={orState()!.key_set} fallback={<p class="muted small">No API key set yet — paste yours below to enable OpenRouter OCR.</p>}><p class="muted small">A key is stored (encrypted).</p></Show>
            <form class="form" onSubmit={saveOr}>
              <label>API key
                <input type="password" value={orKey()} onInput={(e) => setOrKey(e.currentTarget.value)} placeholder="sk-or-v1-…" autocomplete="off" />
              </label>
              <label class="check"><input type="checkbox" checked={orClear()} onChange={(e) => setOrClear(e.currentTarget.checked)} disabled={!orState()!.key_set} />Remove stored key</label>
              <label>Primary model
                <Show when={orModels.loading} fallback={
                  <Show when={orModels() && orModels()!.length} fallback={
                    <select class="sel"><option>{orModels.error ? "Could not load the free models — see the server log" : "No models loaded yet (needs a stored key)"}</option></select>
                  }>
                    <Select value={orPrimary()} onChange={setOrPrimary} options={orModels()!.map((m) => ({ value: m.id, label: m.name }))} />
                  </Show>
                }><select class="sel"><option>Loading the free models…</option></select></Show>
              </label>
              <label>Fallback model
                <Show when={orModels.loading} fallback={
                  <Show when={orModels() && orModels()!.length} fallback={<select class="sel"><option>—</option></select>}>
                    <Select value={orFallback()} onChange={setOrFallback} options={orModels()!.map((m) => ({ value: m.id, label: m.name }))} />
                  </Show>
                }><select class="sel"><option>Loading…</option></select></Show>
              </label>
              <p class="muted small">Embeddings and paid models are hidden. The claim re-checks the primary and fallback are free before the worker starts — if either has stopped being free, the job fails with a clear error instead of charging you.</p>
              <div class="row-btns"><button type="submit" class="btn primary">Save</button></div>
            </form>
            <orAct.Note />
          </Show>
        </Show>
      </section>
      <section class="panel">
        <h2>About</h2>
        <dl class="about">
          <dt>App</dt><dd>Kellyfin {appVersion}</dd>
          <dt>Server</dt><dd>{serverVersion() ? `Kellyfin ${serverVersion()}` : "…"}</dd>
          <dt>Address</dt><dd>{activeServer()?.url ?? location.origin}</dd>
        </dl>
        <Show when={isTauri}>
          <div class="row-btns update-row">
            <button class="btn small" onClick={() => upAct.run(async () => { if (!(await checkUpdate())) throw new Error("Kellyfin is up to date"); })}>Check for updates</button>
            <Show when={updateAvailable()}>
              {(u) => (
                <Show when={u().action !== "none"} fallback={<span class="muted">{u().version} is available; your Mac's re-sign job installs it.</span>}>
                  <button class="btn small primary" disabled={updateProgress() !== null} onClick={() => upAct.run(applyUpdate)}>
                    {updateProgress() !== null ? `Installing… ${Math.round(updateProgress()! * 100)}%` : `${u().action === "install" ? "Update to" : "Download"} ${u().version}`}
                  </button>
                </Show>
              )}
            </Show>
          </div>
          <upAct.Note />
        </Show>
      </section>
      <form class="panel form" onSubmit={savePw}>
        <h2>Password</h2>
        <label>Current password<input type="password" value={cur()} onInput={(e) => setCur(e.currentTarget.value)} autocomplete="current-password" /></label>
        <label>New password<input type="password" value={pw()} onInput={(e) => setPw(e.currentTarget.value)} autocomplete="new-password" /></label>
        <label>Confirm new password<input type="password" value={pw2()} onInput={(e) => setPw2(e.currentTarget.value)} autocomplete="new-password" /></label>
        <button class="btn primary">Save password</button>
        <pwAct.Note />
      </form>
    </>
  );
}

// ---------- Dashboard ----------

function Dashboard() {
  const [info, { refetch: reInfo }] = createResource(() => api<Info>("/admin/info"));
  const [scan, { refetch: reScan }] = createResource(() => api<ScanStatus>("/admin/scan"));
  const act = useAction();
  const timer = setInterval(() => { reInfo(); if (scan()?.running) reScan(); }, 3000);
  const fast = setInterval(() => scan()?.running && reScan(), 1000);
  onCleanup(() => { clearInterval(timer); clearInterval(fast); });

  const startScan = () =>
    act.run(async () => {
      try {
        await api("/admin/scan", { method: "POST", body: JSON.stringify({}) });
      } catch (e) {
        if (!(e instanceof ApiError && e.status === 409)) throw e;
      }
      reScan();
    });
  const power = (what: "restart" | "shutdown") => {
    const extra = what === "shutdown" && info()?.in_docker ? "\n\nRunning in Docker: the restart policy will start it again. Use `docker compose stop` to keep it off." : "";
    if (!confirm(`${what === "restart" ? "Restart" : "Shut down"} the Kellyfin server?${extra}`)) return;
    act.run(() => api(`/admin/${what}`, { method: "POST" }), what === "restart" ? "Restarting… reload in a few seconds." : "Shutting down…");
  };
  const exportJson = () =>
    act.run(async () => {
      const m = await api<unknown>("/admin/export");
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([JSON.stringify(m, null, 2)], { type: "application/json" }));
      a.download = `kellyfin-export-${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(a.href);
    });
  const importJson = async () => {
    const f = await pickFile("application/json,.json");
    if (!f) return;
    act.run(async () => {
      await api("/admin/import", { method: "POST", body: await f.text() });
      reScan();
    }, "Imported. A scan is running to pick up the files.");
  };

  return (
    <>
      <section class="stats">
        <div><b>{info()?.libraries ?? "–"}</b><span>Libraries</span></div>
        <div><b>{info()?.items ?? "–"}</b><span>Videos</span></div>
        <div><b>{info()?.users ?? "–"}</b><span>Users</span></div>
        <div><b>{info() ? (info()!.hw_device?.split(" ")[0] ?? "CPU") : "–"}</b><span>Transcoding</span></div>
      </section>
      <section class="panel">
        <h2>Server</h2>
        <p class="muted">Kellyfin {info()?.version}</p>
        <div class="row-btns">
          <button class="btn primary" onClick={startScan} disabled={scan()?.running}>Scan All Libraries</button>
          <button class="btn" onClick={() => power("restart")}>Restart</button>
          <button class="btn danger" onClick={() => power("shutdown")}>Shutdown</button>
        </div>
        <Show when={scan()}>
          {(s) => (
            <p class="muted">
              <Show when={s().running} fallback={s().finished_at ? `Last scan finished ${new Date(s().finished_at! * 1000).toLocaleString()}` : "No scan since the server started"}>
                Scanning — {s().phase} {s().done}/{s().total}
              </Show>
            </p>
          )}
        </Show>
        <Show when={scan()?.error}><p class="error">{scan()!.error}</p></Show>
        <act.Note />
      </section>
      <section class="panel">
        <h2>Now playing</h2>
        <For each={info()?.sessions} fallback={<p class="muted">Nobody is watching.</p>}>
          {(s) => {
            const job = () => info()?.transcodes.find((t) => t.item_id === s.item_id);
            return (
              <div class="session">
                <A href={`/item/${s.item_id}`}><strong>{s.title}</strong></A>
                <span class="muted">
                  {s.user} · {fmtClock(s.position)}{s.duration ? ` / ${fmtClock(s.duration)}` : ""} · {s.mode || "?"}
                  {job() ? ` · ${job()!.p}p ${job()!.encoder}${job()!.paused ? " (throttled)" : ""}` : ""}
                </span>
              </div>
            );
          }}
        </For>
      </section>
      <Repair />
      <section class="panel">
        <h2>Import / export</h2>
        <p class="muted">Libraries, folders, titles and watch progress as JSON. Images are kept on the server (use <code>kellyfin export DIR</code> to include them).</p>
        <div class="row-btns">
          <button class="btn" onClick={exportJson}>Export JSON</button>
          <button class="btn" onClick={importJson}>Import JSON</button>
        </div>
      </section>
    </>
  );
}

type Suspect = { id: number; path: string; title: string; library: string };
type RepairReport = { applied: boolean; wrong: Suspect[]; review: Suspect[] };

/** Titles/images of another film (Jellyfin's online matching of names like "TẬP 5.3"): fix the sure ones, review the rest. */
function Repair() {
  const [report, setReport] = createSignal<RepairReport | null>(null);
  const [busy, setBusy] = createSignal(false);
  const act = useAction();
  const run = (apply: boolean) => {
    setBusy(true);
    act
      .run(async () => setReport(await api<RepairReport>(`/admin/repair?apply=${apply}`, { method: "POST" })), apply ? "Fixed" : undefined)
      .finally(() => setBusy(false));
  };
  const useFileName = (s: Suspect) =>
    act.run(async () => {
      await api(`/admin/items/${s.id}`, { method: "PATCH", body: JSON.stringify({ title: null }) });
      await api(`/admin/items/${s.id}/image`, { method: "DELETE" });
      setReport({ ...report()!, review: report()!.review.filter((x) => x.id !== s.id) });
    });
  const Line = (p: { s: Suspect; action?: boolean }) => (
    <div class="suspect">
      <div>
        <A href={`/item/${p.s.id}`}>{p.s.title}</A>
        <div class="muted small">{p.s.library} · {p.s.path.split("/").pop()}</div>
      </div>
      <Show when={p.action}><button class="btn small" onClick={() => useFileName(p.s)}>Use file name</button></Show>
    </div>
  );
  return (
    <section class="panel">
      <h2>Wrong titles and thumbnails</h2>
      <p class="muted">Jellyfin matched some files to unrelated films online (e.g. "TẬP 5.3" became a Dragon Ball movie) and Kellyfin imported those names and posters.</p>
      <div class="row-btns">
        <button class="btn" disabled={busy()} onClick={() => run(false)}>{busy() ? "Checking…" : "Check"}</button>
        <Show when={report() && !report()!.applied && report()!.wrong.length}>
          <button class="btn primary" disabled={busy()} onClick={() => run(true)}>Fix {report()!.wrong.length} wrong</button>
        </Show>
      </div>
      <act.Note />
      <Show when={report()}>
        {(r) => (
          <>
            <h3 class="sub-title">{r().applied ? "Fixed" : "Certainly wrong"} ({r().wrong.length})</h3>
            <p class="muted small">Episode-style file names carrying a film's title; fixing restores the file name and a frame from the video.</p>
            <div class="suspects"><For each={r().wrong}>{(s) => <Line s={s} />}</For></div>
            <h3 class="sub-title">Check yourself ({r().review.length})</h3>
            <p class="muted small">The title shares no word with the file name: usually a correct translation, sometimes another film.</p>
            <div class="suspects"><For each={r().review}>{(s) => <Line s={s} action />}</For></div>
          </>
        )}
      </Show>
    </section>
  );
}

// ---------- Users ----------

function Users() {
  const [users, { refetch }] = createResource(() => api<UserRow[]>("/admin/users"));
  const [name, setName] = createSignal("");
  const [pw, setPw] = createSignal("");
  const [admin, setAdmin] = createSignal(false);
  const act = useAction();
  const add = (e: Event) => {
    e.preventDefault();
    act.run(async () => {
      await api("/admin/users", { method: "POST", body: JSON.stringify({ name: name(), password: pw(), is_admin: admin() }) });
      setName(""); setPw(""); setAdmin(false);
      refetch();
    }, "User added");
  };
  const patch = (u: UserRow, body: object, done?: string) =>
    act.run(async () => { await api(`/admin/users/${u.id}`, { method: "PATCH", body: JSON.stringify(body) }); refetch(); }, done);
  return (
    <>
      <section class="panel">
        <h2>Users</h2>
        <table class="table">
          <tbody>
            <For each={users()}>
              {(u) => (
                <tr>
                  <td>
                    <strong>{u.name}</strong>
                    <Show when={!u.has_password}><span class="tag warn">no password</span></Show>
                  </td>
                  <td>
                    <label class="check">
                      <input type="checkbox" checked={u.is_admin} disabled={u.id === user()?.id} onChange={(e) => patch(u, { is_admin: e.currentTarget.checked })} />
                      Admin
                    </label>
                  </td>
                  <td class="row-btns end">
                    <button class="btn small" onClick={() => {
                      const p = prompt(`New password for ${u.name}`);
                      if (p) patch(u, { password: p }, `Password set for ${u.name}`);
                    }}>Set password</button>
                    <Show when={u.id !== user()?.id}>
                      <button class="btn small danger" onClick={() => {
                        if (confirm(`Delete ${u.name} and their watch history?`))
                          act.run(async () => { await api(`/admin/users/${u.id}`, { method: "DELETE" }); refetch(); });
                      }}>Delete</button>
                    </Show>
                  </td>
                </tr>
              )}
            </For>
          </tbody>
        </table>
        <act.Note />
      </section>
      <form class="panel form" onSubmit={add}>
        <h2>Add user</h2>
        <label>Name<input value={name()} onInput={(e) => setName(e.currentTarget.value)} autocapitalize="off" /></label>
        <label>Password<input type="password" value={pw()} onInput={(e) => setPw(e.currentTarget.value)} autocomplete="new-password" /></label>
        <label class="check"><input type="checkbox" checked={admin()} onChange={(e) => setAdmin(e.currentTarget.checked)} /> Administrator</label>
        <button class="btn primary">Add user</button>
      </form>
    </>
  );
}

// ---------- Libraries ----------

const QUEUE_PLACES = [{ value: "end", label: "End — after the waiting jobs" }, { value: "top", label: "Top — before the waiting jobs" }];

/** "" = no pipeline; the options for a library's narration of new videos. */
function presetOptions(presets?: Preset[]) {
  return [{ value: "", label: "None" }, ...(presets ?? []).map((p) => ({ value: p.id, label: p.name }))];
}

function LibraryEditor(props: { lib?: LibRow; onDone: () => void }) {
  const [name, setName] = createSignal(props.lib?.name ?? "");
  const [paths, setPaths] = createSignal<string[]>(props.lib?.paths ?? []);
  const [presets] = createResource(() => api<Preset[]>("/admin/narration/presets"));
  const [preset, setPreset] = createSignal(props.lib?.narration_preset ?? "");
  const [top, setTop] = createSignal(props.lib?.narration_top ?? false);
  const [picking, setPicking] = createSignal(false);
  const [saving, setSaving] = createSignal(false);
  const act = useAction();
  const save = (e: Event) => {
    e.preventDefault();
    if (saving()) return; // the server can take a while: ignore double clicks
    setSaving(true);
    act.run(async () => {
      try {
        const body = JSON.stringify({ name: name(), paths: paths(), narration_preset: preset(), narration_top: top() });
        if (props.lib) await api(`/admin/libraries/${props.lib.id}`, { method: "PATCH", body });
        else await api("/admin/libraries", { method: "POST", body });
      } catch (err) {
        // The first click may already have created it while the server was
        // slow (the retry then 409s): go back to the list instead of sticking
        // on this dialog with "a library with that name exists".
        if (!props.lib) {
          try {
            const rows = await api<LibRow[]>("/admin/libraries");
            if (rows.some((l) => l.name === name())) {
              props.onDone();
              return;
            }
          } catch {
            /* fall through to the original error */
          }
        }
        throw err;
      } finally {
        setSaving(false);
      }
      props.onDone();
    });
  };
  return (
    <form class="panel form" onSubmit={save}>
      <h2>{props.lib ? `Edit ${props.lib.name}` : "Add library"}</h2>
      <label>Name<input value={name()} onInput={(e) => setName(e.currentTarget.value)} /></label>
      <div class="paths">
        <span class="muted">Folders</span>
        <For each={paths()} fallback={<p class="muted">No folder yet.</p>}>
          {(p) => (
            <div class="path-row">
              <code>{p}</code>
              <button type="button" class="btn small" onClick={() => setPaths(paths().filter((x) => x !== p))}>Remove</button>
            </div>
          )}
        </For>
        <button type="button" class="btn small" onClick={() => setPicking(true)}>+ Add folder</button>
      </div>
      <label>Narration pipeline for new videos
        <Select value={preset()} onChange={setPreset} options={presetOptions(presets())} />
      </label>
      <Show when={preset()}>
        <label>Place in the narration queue<Select value={top() ? "top" : "end"} onChange={(v) => setTop(v === "top")} options={QUEUE_PLACES} /></label>
      </Show>
      <p class="muted small">Every video a scan finds new in this library is queued with it ({props.lib ? "videos already in the library are not; use Narration on the library's page for them" : "on adding, that is every video in the folders"}).</p>
      <div class="row-btns">
        <button class="btn primary" disabled={saving()}>{props.lib ? "Save" : saving() ? "Adding…" : "Add and scan"}</button>
        <button type="button" class="btn" onClick={props.onDone}>Cancel</button>
      </div>
      <act.Note />
      <Show when={picking()}>
        <FolderPicker
          start={paths()[paths().length - 1]?.replace(/\/[^/]*$/, "") || "/"}
          onClose={() => setPicking(false)}
          onPick={(p) => { setPaths([...new Set([...paths(), p])]); setPicking(false); }}
        />
      </Show>
    </form>
  );
}

function Libraries() {
  const [libs, { refetch: reRows }] = createResource(() => api<LibRow[]>("/admin/libraries"));
  const [cards, { refetch: reCards }] = createResource(() => api<Lib[]>("/libraries"));
  const refetch = () => { reRows(); reCards(); };
  const card = (id: number) => cards()?.find((c) => c.id === id);
  const [editing, setEditing] = createSignal<LibRow | "new" | null>(null);
  const [filter, setFilter] = createSignal("");
  const act = useAction();
  const shown = () => {
    const f = filter().toLowerCase();
    return (libs() ?? []).filter((l) => !f || l.name.toLowerCase().includes(f) || l.paths.some((p) => p.toLowerCase().includes(f)));
  };
  const done = () => { setEditing(null); refetch(); };
  const [progress, setProgress] = createSignal<string | null>(null);
  let alive = true;
  onCleanup(() => (alive = false));
  // Follow a scan to its end, then reload rows and thumbnails. Progress lives
  // on the server, so this also resumes after an F5 in the middle of a scan.
  const followScan = async (label: string) => {
    try {
      while (alive) {
        const s = await api<ScanStatus>("/admin/scan");
        if (!s.running) {
          if (s.error) throw new Error(s.error);
          break;
        }
        setProgress(`${label} — ${s.phase} ${s.done}/${s.total}${s.queued ? ` (+${s.queued} queued)` : ""}`);
        await new Promise((r) => setTimeout(r, 1000));
      }
    } finally {
      setProgress(null);
    }
    refetch();
  };
  onMount(() => {
    api<ScanStatus>("/admin/scan")
      .then((s) => {
        if (s.running && alive) act.run(() => followScan("Scanning"));
      })
      .catch(() => {});
  });
  const scanLib = (l: LibRow) =>
    act.run(async () => {
      await api("/admin/scan", { method: "POST", body: JSON.stringify({ library_id: l.id }) });
      await followScan(`Scanned ${l.name}`);
    }, `Scanned ${l.name}`);
  const setImage = async (l: LibRow) => {
    const f = await pickFile("image/*");
    if (f) act.run(async () => { await upload(`/admin/libraries/${l.id}/image`, f); refetch(); }, `Image set for ${l.name}`);
  };
  return (
    <Switch>
      <Match when={editing() === "new"}><LibraryEditor onDone={done} /></Match>
      <Match when={editing()}>{(l) => <LibraryEditor lib={l() as LibRow} onDone={done} />}</Match>
      <Match when={true}>
        <section class="panel">
          <div class="panel-head">
            <h2>Libraries</h2>
            <input type="search" placeholder="Filter" value={filter()} onInput={(e) => setFilter(e.currentTarget.value)} />
            <button class="btn primary small" onClick={() => setEditing("new")}>+ Add library</button>
          </div>
          <Show when={progress()}><p class="muted">{progress()}</p></Show>
          <act.Note />
          <div class="lib-list">
            <For each={shown()}>
              {(l) => (
                <div class="lib-row">
                  <div class="lib-thumb" style={{ "background-color": card(l.id)?.color ?? undefined }}>
                    <Show when={card(l.id) && img(card(l.id)!, "s")}>{(src) => <img src={src()} alt="" loading="lazy" />}</Show>
                  </div>
                  <div class="lib-info">
                    <A href={`/library/${l.id}`}><strong>{l.name}</strong></A> <span class="muted">· {l.count} videos</span>
                    <For each={l.paths}>{(p) => <div class="muted small"><code>{p}</code></div>}</For>
                  </div>
                  <div class="row-btns end">
                    <button class="btn small" onClick={() => scanLib(l)}>Scan</button>
                    <button class="btn small" onClick={() => setEditing(l)}>Edit</button>
                    <button class="btn small" onClick={() => setImage(l)}>Image</button>
                    <Show when={l.has_image}>
                      <button class="btn small" title="Use the first video's thumbnail" onClick={() => act.run(async () => { await api(`/admin/libraries/${l.id}/image`, { method: "DELETE" }); refetch(); })}>Auto image</button>
                    </Show>
                    <button class="btn small danger" onClick={() => {
                      if (confirm(`Remove library "${l.name}" from Kellyfin? Files on disk are not touched.`))
                        act.run(async () => { await api(`/admin/libraries/${l.id}`, { method: "DELETE" }); refetch(); });
                    }}>Remove</button>
                  </div>
                </div>
              )}
            </For>
          </div>
        </section>
      </Match>
    </Switch>
  );
}

// ---------- Playback ----------

function Playback() {
  const [settings, { refetch }] = createResource(() => api<Record<string, string>>("/admin/settings"));
  const [info] = createResource(() => api<Info>("/admin/info"));
  const act = useAction();
  const save = (e: Event) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget as HTMLFormElement);
    act.run(async () => {
      await api("/admin/settings", { method: "PUT", body: JSON.stringify(Object.fromEntries(f)) });
      refetch();
    }, "Saved");
  };
  return (
    <form class="panel form" onSubmit={save}>
      <h2>Transcoding</h2>
      <p class="muted">
        Used when a video cannot play as-is (HEVC/AV1 on some devices) or a lower quality is picked.
        Currently: {info() ? (info()!.hw_device ?? "software (x264)") : "…"}
      </p>
      <Show when={settings()}>
        <label>Hardware acceleration
          {(() => {
            const [hw, setHw] = createSignal(settings()!["transcode.hwaccel"] ?? "auto");
            return (
              <Select name="transcode.hwaccel" value={hw()} onChange={setHw} options={[
                { value: "auto", label: "Auto — NVIDIA, else AMD/Intel, else CPU" },
                { value: "nvenc", label: "NVENC (NVIDIA GPU)" },
                { value: "vaapi", label: "VAAPI (AMD / Intel GPU)" },
                { value: "none", label: "None — encode on the CPU" },
              ]} />
            );
          })()}
        </label>
        <label>VAAPI device (AMD / Intel)<input name="transcode.device" value={settings()!["transcode.device"] ?? "/dev/dri/renderD128"} /></label>
      </Show>
      <button class="btn primary">Save</button>
      <act.Note />
    </form>
  );
}

// ---------- AI upscale (experimental) ----------

function Upscale() {
  const [ov, { refetch }] = createResource(() => api<UpscaleOverview>("/admin/upscale"));
  const [libs] = createResource(() => api<Lib[]>("/libraries"));
  const [model, setModel] = createSignal("");
  const [lib, setLib] = createSignal("");
  const act = useAction();
  const timer = setInterval(() => refetch(), 4000);
  onCleanup(() => clearInterval(timer));
  const models = () => [...new Map((ov()?.workers ?? []).flatMap((w) => w.models).map((m) => [m.name, m])).values()];
  const queue = (e: Event) => {
    e.preventDefault();
    act.run(async () => {
      const n = await api<number>("/admin/upscale/jobs", { method: "POST", body: JSON.stringify({ model: model() || models()[0]?.name, library_id: Number(lib()) }) });
      refetch();
      return n;
    }, "Queued");
  };
  return (
    <>
      <section class="panel">
        <h2>AI upscale <span class="tag">experimental</span></h2>
        <p class="muted">
          GPU workers (the <code>upscaler/</code> folder, e.g. on the RTX 3060 PC) take jobs from here and upload an upscaled
          copy, which shows up as an extra quality in the player. Start one with this server's URL and token:
        </p>
        <pre class="snippet">{`KELLYFIN_URL=${location.origin} KELLYFIN_UPSCALER_TOKEN=${ov()?.token ?? "…"} docker compose up -d`}</pre>
        <div class="row-btns">
          <button class="btn small" onClick={() => { if (confirm("New token? Running workers stop until restarted with it.")) act.run(async () => { await api("/admin/upscale/token", { method: "POST" }); refetch(); }); }}>New token</button>
        </div>
        <h3 class="sub-title">Workers online</h3>
        <For each={ov()?.workers} fallback={<p class="muted">No worker has checked in during the last 2 minutes.</p>}>
          {(w) => <p><b>{w.name}</b> <span class="muted">· {w.models.map((m) => m.name).join(", ")} · {w.seen_secs_ago}s ago</span></p>}
        </For>
      </section>
      <form class="panel form" onSubmit={queue}>
        <h2>Upscale a library</h2>
        <label>Model
          <Select value={model() || models()[0]?.name || ""} onChange={setModel} placeholder="(start a worker first)"
            options={models().map((m) => ({ value: m.name, label: `${m.name} — ${m.description}` }))} />
        </label>
        <label>Library
          <Select value={lib()} onChange={setLib} options={(libs() ?? []).map((l) => ({ value: String(l.id), label: `${l.name} (${l.count})` }))} />
        </label>
        <button class="btn primary" disabled={!lib() || !models().length}>Queue</button>
        <p class="muted small">Single episodes: the “AI upscale” button on a video's page.</p>
        <act.Note />
      </form>
      <section class="panel">
        <h2>Jobs</h2>
        <act.Note />
        <For each={ov()?.jobs} fallback={<p class="muted">No jobs yet.</p>}>
          {(j) => (
            <div class="suspect">
              <div>
                <A href={`/item/${j.item_id}`}>{j.title}</A>
                <div class="muted small">
                  {j.library} · {j.model} · {j.status}
                  {j.status === "running" ? ` ${Math.round(j.progress * 100)}% on ${j.worker}` : ""}
                  {j.status === "done" && j.height ? ` · ${j.height}p` : ""}
                  {j.error ? ` · ${j.error.slice(0, 120)}` : ""}
                </div>
              </div>
              <div class="row-btns">
                <Show when={j.status === "queued" || j.status === "paused"}>
                  <button class="btn small" title="Work on this one next" onClick={() => act.run(async () => { await api(`/admin/narration/jobs/${j.id}/top`, { method: "POST" }); refetch(); })}>Top</button>
                </Show>
                <Show when={j.status === "queued" || j.status === "running"}>
                  <button class="btn small" title={j.status === "running" ? "Stops it now; it starts over when resumed" : undefined} onClick={() => act.run(async () => { await api("/admin/narration/jobs/pause", { method: "POST", body: JSON.stringify({ ids: [j.id] }) }); refetch(); })}>Pause</button>
                </Show>
                <Show when={j.status === "paused"}>
                  <button class="btn small" onClick={() => act.run(async () => { await api("/admin/narration/jobs/resume", { method: "POST", body: JSON.stringify({ ids: [j.id] }) }); refetch(); })}>Resume</button>
                </Show>
                <Show when={j.status === "failed"}>
                  <button class="btn small" onClick={() => act.run(async () => { await api("/admin/upscale/jobs", { method: "POST", body: JSON.stringify({ model: j.model, item_ids: [j.item_id] }) }); refetch(); })}>Retry</button>
                </Show>
                <button class="btn small danger" onClick={() => act.run(async () => { await api(`/admin/upscale/jobs/${j.id}`, { method: "DELETE" }); refetch(); })}>Delete</button>
              </div>
            </div>
          )}
        </For>
      </section>
    </>
  );
}

// ---------- Narration (thuyết minh) ----------

const STAGES = ["Subtitles", "Translate", "Voice (TTS)", "Mux (Kellyfin server)"];

/** Built-in and saved pipelines; built-in edits are saved under the built-in id. */
function Pipelines(props: { voices: string[]; edgeVoices: string[]; onSaved: () => void }) {
  const [presets, { refetch }] = createResource(() => api<Preset[]>("/admin/narration/presets"));
  const [sel, setSel] = createSignal("whisper");
  const [draft, setDraft] = createSignal<{ name: string; graph: PipeGraph } | null>(null);
  const current = () => presets()?.find((p) => p.id === sel());
  createEffect(on([sel, presets], () => {
    const p = current();
    if (p) setDraft({ name: p.name, graph: structuredClone(p.graph) });
  }));
  const act = useAction();
  const reload = async (id?: string) => {
    await refetch();
    if (id) setSel(id);
    props.onSaved();
  };
  const duplicate = () =>
    act.run(async () => {
      const name = prompt("Name of the new pipeline", `${draft()!.name} (copy)`);
      if (!name) return;
      const id = await api<string>("/admin/narration/presets", { method: "POST", body: JSON.stringify({ name, graph: draft()!.graph }) });
      await reload(id);
    }, "Created");
  const save = () =>
    act.run(async () => {
      await api(`/admin/narration/presets/${sel()}`, { method: "PUT", body: JSON.stringify(draft()) });
      await reload();
    }, "Saved");
  const remove = () => {
    if (!confirm(`Delete the pipeline "${draft()!.name}"? Queued jobs keep their copy.`)) return;
    act.run(async () => {
      await api(`/admin/narration/presets/${sel()}`, { method: "DELETE" });
      await reload("whisper");
    });
  };
  const reset = () => {
    if (!confirm(`Put "${draft()!.name}" back to its default? Queued jobs keep their copy.`)) return;
    act.run(async () => {
      await api(`/admin/narration/presets/${sel()}`, { method: "DELETE" });
      await reload();
    }, "Reset");
  };
  return (
    <section class="panel">
      <h2>Pipelines</h2>
      <p class="muted small">
        How a video gets its subtitles and voices. Sources (Whisper, OCR of burned-in subtitles, the video's own) feed
        translations and voices; voices feed the mux. Drag a node by its title, drag from a node's right dot to another's
        left dot to wire them, click a wire to remove it. A language the video already has subtitles in is reused.
      </p>
      <div class="row-btns">
        <Select value={sel()} onChange={setSel} options={(presets() ?? []).map((p) => ({ value: p.id, label: `${p.name}${p.builtin ? " (built-in)" : ""}` }))} />
        <button type="button" class="btn small" onClick={duplicate} disabled={!draft()}>Duplicate</button>
        <Show when={current()}>
          <button type="button" class="btn small primary" onClick={save}>Save</button>
        </Show>
        <Show when={current() && !current()!.builtin}>
          <button type="button" class="btn small danger" onClick={remove}>Delete</button>
        </Show>
        <Show when={current()?.edited}>
          <button type="button" class="btn small" onClick={reset}>Reset to default</button>
        </Show>
      </div>
      <Show when={current() && draft()}>
        <label class="pipe-name">Name <input value={draft()!.name} onInput={(e) => setDraft({ ...draft()!, name: e.currentTarget.value })} /></label>
      </Show>
      <act.Note />
      <Show when={draft()}>
        {(d) => (
          <PipelineEditor
            graph={d().graph}
            voices={props.voices}
            edgeVoices={props.edgeVoices}
            onChange={(graph) => setDraft({ ...d(), graph })}
          />
        )}
      </Show>
      <Show when={current()?.builtin}><p class="muted small">Built-in: press Save to change it for every new queue; queued jobs keep their copy.</p></Show>
    </section>
  );
}
const busy = (status: string) => status === "running" || status === "muxing";

function Stages(props: { status: string; stage: number }) {
  const state = (i: number) =>
    props.status === "done" || i + 1 < props.stage ? "done" : i + 1 === props.stage ? (props.status === "failed" ? "failed" : busy(props.status) ? "now" : "") : "";
  return (
    <div class="stages">
      <For each={STAGES}>{(s, i) => <span class={state(i())}>{s}</span>}</For>
    </div>
  );
}

function Narration() {
  const [ov, { refetch }] = createResource(() => api<NarrationOverview>("/admin/narration"));
  const [libs] = createResource(() => api<Lib[]>("/libraries"));
  // The whole queue is shown: reconciled by id so a refresh updates rows in place instead of rebuilding thousands.
  const [jobs, setJobs] = createStore<NarrationOverview["jobs"]>([]);
  createEffect(() => setJobs(reconcile(ov()?.jobs ?? [], { key: "id" })));
  const [cfg, setCfg] = createSignal<NarrationConfig>({ voice_vi: "", voice_zh: "", lessons: "", jobs: "1" });
  // Fill the form once: the overview refreshes every few seconds and must not overwrite what is being typed.
  let filled = false;
  createEffect(on(() => ov()?.config, (c) => {
    if (c && !filled) {
      filled = true;
      setCfg(c);
    }
  }));
  const [lib, setLib] = createSignal("");
  const [presets, { refetch: rePresets }] = createResource(() => api<Preset[]>("/admin/narration/presets"));
  const [preset, setPreset] = createSignal("whisper");
  // A pipeline whose only source is subtitles can only read subtitle files (it cannot transcribe the picture or the speech).
  const subtitleOnly = (g?: PipeGraph) => !!g && g.nodes.some((n) => n.type === "subtitle") && !g.nodes.some((n) => n.type === "whisper" || n.type === "ocr");
  const [check, setCheck] = createSignal<NarrationInputCheck | null>(null);
  createEffect(on([lib, preset, presets], () => {
    setCheck(null);
    const graph = (presets() ?? []).find((p) => p.id === preset())?.graph;
    const id = lib();
    if (!id || !subtitleOnly(graph)) return;
    api<NarrationInputCheck>("/admin/narration/input-check", { method: "POST", body: JSON.stringify({ library_id: Number(id), preset: preset() }) })
      .then((r) => id === lib() && setCheck(r))
      .catch(() => {});
  }));
  const act = useAction();
  const timer = setInterval(() => refetch(), 4000);
  onCleanup(() => clearInterval(timer));
  const set = (k: keyof NarrationConfig, v: string) => setCfg({ ...cfg(), [k]: v });
  const save = (e: Event) => {
    e.preventDefault();
    act.run(async () => { await api("/admin/narration/config", { method: "PUT", body: JSON.stringify(cfg()) }); refetch(); }, "Saved");
  };
  const voices = () => [...new Set((ov()?.workers ?? []).flatMap((w) => w.voices))];
  const queue = (e: Event) => {
    e.preventDefault();
    let msg = "Queued";
    act.run(async () => {
      await checkNarration((presets() ?? []).find((p) => p.id === preset())?.graph);
      const r = await api<{ queued: number; skipped: number }>("/admin/narration/jobs", { method: "POST", body: JSON.stringify({ library_id: Number(lib()), preset: preset() }) });
      msg = r.skipped ? `Queued ${r.queued}, skipped ${r.skipped} (none of the input subtitles)` : `Queued ${r.queued}`;
      refetch();
    }, () => msg);
  };
  const snippet = () => `KELLYFIN_URL=${location.origin}\nKELLYFIN_NARRATOR_TOKEN=${ov()?.token ?? "…"}`;
  return (
    <>
      <form class="panel form" onSubmit={save}>
        <h2>Narration <span class="tag">thuyết minh</span></h2>
        <p class="muted">
          A worker next to the film-sub services makes subtitles in the spoken language (Whisper) when a video has none,
          translates them into English, Vietnamese and Chinese (Argos) and reads them out (VieNeu for Vietnamese, edge-tts
          for Chinese); this server then mixes each voice over the original sound and muxes it into the video file as an
          extra language-tagged audio track (the video is copied, not re-encoded), with the subtitles written next to the
          video — while the worker takes the next video. The media folders must be writable. The worker connects to
          Kellyfin by itself and reports whether the services answer. Setup: <code>narrator/README.md</code>.
        </p>
        <label>Vietnamese voice (VieNeu)
          <Show
            when={voices().length}
            fallback={<input value={cfg().voice_vi} onInput={(e) => set("voice_vi", e.currentTarget.value)} placeholder="Ngọc Huyền (the list comes from a running worker)" />}
          >
            <Select value={cfg().voice_vi} onChange={(v) => set("voice_vi", v)} options={voices().map((v) => ({ value: v, label: v }))} />
          </Show>
        </label>
        <label>Chinese voice (edge-tts)
          <input value={cfg().voice_zh} onInput={(e) => set("voice_zh", e.currentTarget.value)} placeholder="zh-CN-XiaoxiaoNeural" />
        </label>
        <label class="check">
          <input type="checkbox" checked={cfg().lessons === "1"} onChange={(e) => set("lessons", e.currentTarget.checked ? "1" : "0")} />
          Subtitle files without a video or audio file are lessons (narrate them into an mp3; applies at the next scan)
        </label>
        <label>Videos at once
          <Select value={cfg().jobs} onChange={(v) => set("jobs", v)} options={[{ value: "1", label: "Sequential — one at a time" }, { value: "3", label: "Parallel — three at a time" }]} />
        </label>
        <div class="row-btns">
          <button class="btn primary">Save</button>
        </div>
        <act.Note />
      </form>
      <section class="panel">
        <h2>Worker</h2>
        <p class="muted">
          The <code>kellyfin-narrator</code> service of <code>narrator/docker-compose.yml</code> (on the GPU machine) only connects
          out. Put this in that folder's <code>.env</code> — with a Kellyfin address the GPU machine can reach — then run
          <code>docker compose up -d</code>:
        </p>
        <pre class="snippet">{snippet()}</pre>
        <div class="row-btns">
          <button class="btn small" onClick={() => { if (confirm("New token? The running worker stops until restarted with it.")) act.run(async () => { await api("/admin/narration/token", { method: "POST" }); refetch(); }); }}>New token</button>
        </div>
        <h3 class="sub-title">Workers online</h3>
        <For each={ov()?.workers} fallback={<p class="muted">No worker has checked in during the last 2 minutes.</p>}>
          {(w) => (
            <>
              <p><b>{w.name}</b> <span class="muted">· last seen {w.seen_secs_ago}s ago</span></p>
              <For each={w.checks} fallback={<p class="muted small">No service report yet.</p>}>
                {(x) => <p class={x.ok ? "ok" : "error"}>{x.ok ? "✓" : "✗"} {x.name} <span class="muted small">· {x.detail.slice(0, 160)}</span></p>}
              </For>
            </>
          )}
        </For>
      </section>
      <Pipelines voices={voices()} edgeVoices={[...new Set((ov()?.workers ?? []).flatMap((w) => w.edge_voices ?? []))]} onSaved={rePresets} />
      <form class="panel form" onSubmit={queue}>
        <h2>Narrate a library</h2>
        <label>Library
          <Select value={lib()} onChange={setLib} options={(libs() ?? []).map((l) => ({ value: String(l.id), label: `${l.name} (${l.count})` }))} />
        </label>
        <label>Pipeline
          <Select value={preset()} onChange={setPreset} options={(presets() ?? []).map((p) => ({ value: p.id, label: p.name }))} />
        </label>
        <Show when={check() && (check()!.videos_without_input.length > 0 || check()!.subtitles_without_video.length > 0)}>
          <div class="input-notes">
            <Show when={check()!.videos_without_input.length}>
              <div class="input-note skip">
                <b>{check()!.videos_without_input.length} videos in this folder have no input subtitles — they will be skipped:</b>
                <ul>
                  <For each={check()!.videos_without_input.slice(0, 8)}>{(n) => <li title={n}>{n}</li>}</For>
                  <Show when={check()!.videos_without_input.length > 8}><li class="muted">…and {check()!.videos_without_input.length - 8} more</li></Show>
                </ul>
              </div>
            </Show>
            <Show when={check()!.subtitles_without_video.length}>
              <div class="input-note lesson">
                <b>{check()!.subtitles_without_video.length} subtitle files have no video — these are lessons (audio only):</b>
                <ul>
                  <For each={check()!.subtitles_without_video.slice(0, 8)}>{(n) => <li title={n}>{n}</li>}</For>
                  <Show when={check()!.subtitles_without_video.length > 8}><li class="muted">…and {check()!.subtitles_without_video.length - 8} more</li></Show>
                </ul>
                <Show when={cfg().lessons !== "1"}><p class="muted small">To narrate them, turn on “Subtitle files without a video or audio file are lessons” above, then rescan this library.</p></Show>
              </div>
            </Show>
          </div>
        </Show>
        <button class="btn primary" disabled={!lib()}>Check server and queue</button>
        <act.Note />
        <p class="muted small">Single videos: the “Narration” button on a video's page; a whole library: also on its page.</p>
      </form>
      <section class="panel">
        <div class="panel-head">
          <h2>Queue</h2>
          <For each={[["pause", "queued", "Pause waiting"], ["resume", "paused", "Resume paused"]] as const}>
            {([what, status, label]) => (
              <Show when={(ov()?.jobs ?? []).some((j) => j.status === status)}>
                <button type="button" class="btn small" onClick={() => act.run(async () => {
                  await api(`/admin/narration/jobs/${what}`, { method: "POST", body: JSON.stringify({ ids: [] }) });
                  refetch();
                })}>{label}</button>
              </Show>
            )}
          </For>
          <For each={[["done", "Clear finished"], ["failed", "Clear failed"], ["paused", "Clear paused"]] as const}>
            {([status, label]) => (
              <Show when={(ov()?.jobs ?? []).some((j) => j.status === status)}>
                <button type="button" class="btn small" onClick={() => act.run(async () => {
                  if (status === "paused" && !confirm(`Delete every paused job (${(ov()?.jobs ?? []).filter((j) => j.status === "paused").length})? Tracks and subtitles already added to the videos stay in their folders.`)) return;
                  await api("/admin/narration/jobs/clear", { method: "POST", body: JSON.stringify({ status }) });
                  refetch();
                })}>{label}</button>
              </Show>
            )}
          </For>
        </div>
        <p class="muted small">
          {(ov()?.jobs ?? []).filter((j) => j.status === "running").length} running ·{" "}
          {(ov()?.jobs ?? []).filter((j) => j.status === "muxing").length} muxing ·{" "}
          {(ov()?.jobs ?? []).filter((j) => j.status === "queued").length} waiting ·{" "}
          {(ov()?.jobs ?? []).filter((j) => j.status === "paused").length} paused ·{" "}
          {(ov()?.jobs ?? []).filter((j) => j.status === "done").length} done ·{" "}
          {(ov()?.jobs ?? []).filter((j) => j.status === "failed").length} failed
        </p>
        <For each={jobs} fallback={<p class="muted">No jobs yet.</p>}>
          {(j) => (
            <div class="suspect" classList={{ running: busy(j.status) }}>
              <div>
                <A href={`/item/${j.item_id}`}>{j.title}</A>
                <div class="muted small">
                  {j.library} · {j.preset ?? "Default · Whisper"} · {j.source} · voice {j.langs} · {j.status}
                  {j.status === "running" ? ` ${Math.round(j.progress * 100)}% on ${j.worker}` : ""}
                  {j.status === "muxing" ? " on the Kellyfin server" : ""}
                </div>
                <Show when={j.status !== "queued" && j.status !== "paused"}><Stages status={j.status} stage={j.stage} /></Show>
                <Show when={busy(j.status) && j.step}><div class="small">{j.step}</div></Show>
                <Show when={j.error}><div class="error small">{j.error!.slice(0, 300)}</div></Show>
              </div>
              <div class="row-btns">
                <Show when={j.status === "failed"}>
                  <button class="btn small" onClick={() => act.run(async () => { await checkNarration(); await api(`/admin/narration/jobs/${j.id}/retry`, { method: "POST" }); refetch(); })}>Retry</button>
                </Show>
                <button class="btn small danger" onClick={() => { if (confirm(`Delete this job? Tracks and subtitles already added to "${j.title}" stay in its folder.`)) act.run(async () => { await api(`/admin/narration/jobs/${j.id}`, { method: "DELETE" }); refetch(); }); }}>Delete</button>
              </div>
            </div>
          )}
        </For>
      </section>
    </>
  );
}

// ---------- YouTube (MeTube) ----------

const QUALITIES = ["best", "2160", "1440", "1080", "720", "480", "360"].map((q) => ({ value: q, label: q === "best" ? "Best" : `${q}p` }));
const CODECS = [["auto", "Auto"], ["h264", "H.264 (plays everywhere)"], ["h265", "H.265 (HEVC)"], ["av1", "AV1"], ["vp9", "VP9"]].map(([value, label]) => ({ value, label }));
const SUB_MODES = [["prefer_manual", "Prefer manual (else auto)"], ["prefer_auto", "Prefer auto"], ["manual_only", "Manual only"], ["auto_only", "Auto only"]].map(([value, label]) => ({ value, label }));
const NEW = "\u0000new";

function YouTube() {
  const [ov, { refetch }] = createResource(() => api<MetubeOverview>("/admin/metube"));
  const [libs, { refetch: reLibs }] = createResource(() => api<LibRow[]>("/admin/libraries"));
  const [presets] = createResource(() => api<Preset[]>("/admin/narration/presets"));
  const timer = setInterval(() => refetch(), 3000);
  onCleanup(() => clearInterval(timer));
  const [conf, setConf] = createSignal({ url: "", dir: "" });
  let filled = false;
  createEffect(on(ov, (o) => {
    if (o && !filled) {
      filled = true;
      setConf({ url: o.url, dir: o.dir });
    }
  }));
  const [picking, setPicking] = createSignal(false);
  const cfgAct = useAction();
  const saveConf = (e: Event) => {
    e.preventDefault();
    cfgAct.run(async () => { await api("/admin/metube", { method: "PUT", body: JSON.stringify(conf()) }); refetch(); }, "Saved");
  };
  const cookies = async () => {
    const f = await pickFile(".txt,text/plain");
    if (f) cfgAct.run(async () => { await upload("/admin/metube/cookies", f); refetch(); }, "Cookies uploaded");
  };

  const [url, setUrl] = createSignal("");
  const [quality, setQuality] = createSignal("1080");
  const [codec, setCodec] = createSignal("h264");
  const [folder, setFolder] = createSignal(NEW);
  const [newFolder, setNewFolder] = createSignal("");
  const [lib, setLib] = createSignal(NEW);
  const [libName, setLibName] = createSignal("");
  const [preset, setPreset] = createSignal("");
  const [top, setTop] = createSignal(false);
  const [subs, setSubs] = createSignal("");
  const [subMode, setSubMode] = createSignal("prefer_manual");
  const [thumb, setThumb] = createSignal(true);
  const target = () => (folder() === NEW ? newFolder().trim().replace(/^\/+|\/+$/g, "") : folder());
  // The library already holding the folder is picked for it; else a new one named after the folder.
  // A memo: the overview refreshes every 3 s and must not reset the library picked by hand.
  const dir = createMemo(() => ov()?.dir);
  createEffect(on([folder, newFolder, libs, dir], () => {
    const d = dir();
    if (!d) return;
    const full = target() ? `${d}/${target()}` : d;
    const owner = (libs() ?? []).find((l) => l.paths.some((p) => full === p || full.startsWith(`${p}/`)));
    setLib(owner ? String(owner.id) : NEW);
    if (!owner) setLibName(target().split("/").pop() || "YouTube");
  }));
  // The pipeline shown is the library's own; changing it changes the library's.
  createEffect(on(lib, (id) => {
    const l = (libs() ?? []).find((l) => String(l.id) === id);
    setPreset(l?.narration_preset ?? "");
    setTop(l?.narration_top ?? false);
  }));
  // A playlist link names the new folder after the playlist (MeTube still adds its own sub-folder inside).
  let asked = "";
  createEffect(on(url, (u) => {
    const link = u.trim();
    if (!/^https?:\/\//.test(link) || link === asked) return;
    asked = link;
    api<string | null>("/admin/metube/link", { method: "POST", body: JSON.stringify({ url: link }) })
      .then((title) => {
        if (!title || url().trim() !== link) return;
        setFolder(NEW);
        setNewFolder(title.replace(/[\/\\:*?"<>|]+/g, " ").replace(/\s+/g, " ").trim());
      })
      .catch(() => {});
  }));
  const dlAct = useAction();
  const [sending, setSending] = createSignal(false);
  const download = (e: Event) => {
    e.preventDefault();
    if (sending()) return;
    setSending(true);
    dlAct.run(async () => {
      try {
        await api("/admin/metube/download", {
          method: "POST",
          body: JSON.stringify({
            url: url().trim(), quality: quality(), codec: codec(), folder: target(),
            library_id: lib() === NEW ? null : Number(lib()), library_name: lib() === NEW ? libName().trim() : null,
            preset: preset(), top: top(), subs: subs().split(/[\s,]+/).filter(Boolean), sub_mode: subMode(), thumbnail: thumb(),
          }),
        });
        setUrl("");
        reLibs();
        refetch();
      } finally {
        setSending(false);
      }
    }, "Sent to MeTube — the library is scanned when the folder's downloads finish");
  };
  return (
    <>
      <form class="panel form" onSubmit={saveConf}>
        <h2>YouTube <span class="tag">MeTube</span></h2>
        <p class="muted">
          Videos and playlists are downloaded by MeTube into its folder, which this server must also see; when MeTube has
          nothing left for the chosen folder, the library is scanned and its new videos are narrated with the library's pipeline.
        </p>
        <label>MeTube address<input value={conf().url} placeholder="http://192.168.1.15:8022" onInput={(e) => setConf({ ...conf(), url: e.currentTarget.value })} /></label>
        <label>MeTube's download folder, as this server sees it
          <div class="path-row">
            <input value={conf().dir} placeholder="/metube_volume" onInput={(e) => setConf({ ...conf(), dir: e.currentTarget.value })} />
            <button type="button" class="btn small" onClick={() => setPicking(true)}>Browse</button>
          </div>
        </label>
        <div class="row-btns">
          <button class="btn primary">Save</button>
          <Show when={ov()?.url}>
            <button type="button" class="btn" onClick={cookies}>Upload cookies.txt</button>
            <Show when={ov()?.has_cookies}>
              <button type="button" class="btn" onClick={() => cfgAct.run(async () => { await api("/admin/metube/cookies", { method: "DELETE" }); refetch(); }, "Cookies removed")}>Remove cookies</button>
            </Show>
          </Show>
        </div>
        <Show when={ov()}>
          {(o) => (
            <p class={o().error ? "error" : "ok"}>
              {o().error ? `MeTube: ${o().error}` : `✓ MeTube answers · ${o().has_cookies ? "cookies set" : "no cookies (age-restricted or members-only videos need them)"}`}
            </p>
          )}
        </Show>
        <cfgAct.Note />
        <Show when={picking()}>
          <FolderPicker start={conf().dir || "/"} onClose={() => setPicking(false)} onPick={(p) => { setConf({ ...conf(), dir: p }); setPicking(false); }} />
        </Show>
      </form>
      <form class="panel form" onSubmit={download}>
        <h2>Download</h2>
        <label>Video or playlist link<input value={url()} placeholder="https://www.youtube.com/watch?v=… or …/playlist?list=…" onInput={(e) => setUrl(e.currentTarget.value)} /></label>
        <label>Resolution<Select value={quality()} onChange={setQuality} options={QUALITIES} /></label>
        <label>Codec<Select value={codec()} onChange={setCodec} options={CODECS} /></label>
        <label>Folder
          <Select value={folder()} onChange={setFolder} options={[...(ov()?.folders ?? []).map((f) => ({ value: f, label: f })), { value: NEW, label: "+ New folder…" }]} />
        </label>
        <Show when={folder() === NEW}>
          <label>New folder name<input value={newFolder()} placeholder="Channel name/Playlist" onInput={(e) => setNewFolder(e.currentTarget.value)} /></label>
        </Show>
        <label>Library
          <Select value={lib()} onChange={setLib} options={[{ value: NEW, label: "+ New library from this folder" }, ...(libs() ?? []).map((l) => ({ value: String(l.id), label: l.name }))]} />
        </label>
        <Show when={lib() === NEW}>
          <label>New library name<input value={libName()} onInput={(e) => setLibName(e.currentTarget.value)} /></label>
        </Show>
        <label>Narration pipeline for the library's new videos
          <Select value={preset()} onChange={setPreset} options={presetOptions(presets())} />
        </label>
        <Show when={preset()}>
          <label>Place in the narration queue<Select value={top() ? "top" : "end"} onChange={(v) => setTop(v === "top")} options={QUEUE_PLACES} /></label>
        </Show>
        <label>Subtitles to download (language codes)<input value={subs()} placeholder="en, vi, zh-Hans — empty for none" onInput={(e) => setSubs(e.currentTarget.value)} /></label>
        <Show when={subs().trim()}>
          <label>Subtitle kind<Select value={subMode()} onChange={setSubMode} options={SUB_MODES} /></label>
        </Show>
        <label class="check">
          <input type="checkbox" checked={thumb()} onChange={(e) => setThumb(e.currentTarget.checked)} />
          YouTube thumbnail as the video's image
        </label>
        <p class="muted small">A playlist goes into a sub-folder named after it. Auto subtitles are YouTube's speech recognition (or its machine translation).</p>
        <button class="btn primary" disabled={sending() || !url().trim() || !ov() || !!ov()!.error}>{sending() ? "Sending…" : "Download"}</button>
        <dlAct.Note />
      </form>
      <section class="panel">
        <h2>MeTube downloads</h2>
        <div class="dl-list">
          <For each={ov()?.downloads} fallback={<p class="muted">Nothing yet.</p>}>
            {(d) => {
              const failed = () => d.state === "done" && d.status !== "finished";
              const kind = () => (d.type === "captions" ? `Subtitles ${d.lang}` : d.type === "thumbnail" ? "Thumbnail" : d.type === "video" ? (d.quality === "best" ? "Best" : `${d.quality}p`) : d.type);
              return (
                <div class="dl-row" classList={{ failed: failed() }}>
                  <div class="dl-main">
                    <div class="dl-title" title={d.title || d.url}>{d.title || d.url}</div>
                    <div class="dl-meta">
                      <span class="dl-chip">{kind()}</span>
                      <span class="dl-folder" title={d.folder || "/"}>📁 {d.folder || "/"}</span>
                    </div>
                    <Show when={failed() && (d.error || d.msg)}>
                      <div class="dl-error" title={d.error || d.msg || ""}>{d.error || d.msg}</div>
                    </Show>
                    <Show when={d.state === "downloading"}>
                      <div class="dl-bar"><div style={{ width: `${d.percent ?? 0}%` }} /></div>
                    </Show>
                  </div>
                  <span class={`dl-status ${failed() ? "bad" : d.state === "done" ? "good" : ""}`}>
                    {failed() ? "Failed" : d.state === "done" ? "Done" : d.state === "waiting" ? "Waiting" : d.percent != null ? `${Math.round(d.percent)}%` : d.status || "Starting"}
                  </span>
                </div>
              );
            }}
          </For>
        </div>
      </section>
    </>
  );
}

const TABS = [
  { id: "profile", label: "Profile", admin: false, view: Profile },
  { id: "dashboard", label: "Dashboard", admin: true, view: Dashboard },
  { id: "users", label: "Users", admin: true, view: Users },
  { id: "libraries", label: "Libraries", admin: true, view: Libraries },
  { id: "playback", label: "Playback", admin: true, view: Playback },
  { id: "upscale", label: "AI upscale", admin: true, view: Upscale },
  { id: "narration", label: "Narration", admin: true, view: Narration },
  { id: "youtube", label: "YouTube", admin: true, view: YouTube },
];

export default function Settings() {
  const params = useParams();
  if (!user()) return <Navigate href="/login" />;
  const tabs = () => TABS.filter((t) => !t.admin || user()?.is_admin);
  const tab = () => tabs().find((t) => t.id === params.tab) ?? tabs()[0];
  return (
    <div class="settings">
      <nav class="tabs">
        <For each={tabs()}>{(t) => <A href={`/settings/${t.id}`} classList={{ active: tab().id === t.id }}>{t.label}</A>}</For>
      </nav>
      <div class="tab-body">
        <Show when={tab()} keyed>{(t) => <t.view />}</Show>
      </div>
    </div>
  );
}
