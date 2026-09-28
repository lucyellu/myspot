// API base URL.
//
// Local dev: backend serves the frontend, so BASE = "" (same-origin).
// Netlify / static host: defaults to Oracle Cloud 24/7 backend,
// or window.MYSPOT_API_BASE, or localStorage, or ?api=URL for ad-hoc.
const _qs = new URLSearchParams(location.search);
const CLOUD_BACKEND = "https://independent-completely-precious-jewish.trycloudflare.com";

// If ?api= is provided, persist it so subsequent visits on mobile keep it
if (_qs.get("api") && typeof localStorage !== "undefined") {
  try {
    localStorage.setItem("myspot_api_base", _qs.get("api").replace(/\/$/, ""));
  } catch (_) {}
}

const _isLocalHost =
  typeof window !== "undefined" &&
  (window.location.hostname === "localhost" ||
   window.location.hostname === "127.0.0.1" ||
   window.location.hostname === "0.0.0.0" ||
   window.location.hostname === "");

const BASE =
  _qs.get("api") ||
  (typeof window !== "undefined" && window.MYSPOT_API_BASE) ||
  (typeof localStorage !== "undefined" && localStorage.getItem("myspot_api_base")) ||
  (!_isLocalHost ? CLOUD_BACKEND : "");

if (typeof window !== "undefined") {
  window.MYSPOT_API_BASE = BASE;
}


// First-failure flag — once any API call returns 404 (or fails to connect),
// show a banner so the user understands why nothing's loading.
let _backendOfflineNotified = false;
function notifyOffline(reason) {
  if (_backendOfflineNotified) return;
  _backendOfflineNotified = true;
  // Defer so the DOM is ready when the very first fetch fails.
  queueMicrotask(() => showOfflineBanner(reason));
}

function showOfflineBanner(reason) {
  if (document.getElementById("backend-offline-banner")) return;
  const div = document.createElement("div");
  div.id = "backend-offline-banner";
  div.className = "backend-offline-banner";
  const baseLabel = BASE ? `at <code>${BASE}</code>` : "(same-origin)";
  div.innerHTML = `
    <strong>Backend unreachable ${baseLabel}.</strong>
    <span>${reason}</span>
    <span class="muted small">
      The UI loads but no songs / channels / smart-tags can show without a
      backend. Run <code>python -m backend.app</code> locally, or set
      <code>window.MYSPOT_API_BASE</code> (or <code>?api=URL</code>) to a
      reachable backend (e.g. a Cloudflare tunnel).
    </span>
    <button type="button" id="backend-banner-close" aria-label="Close">×</button>
  `;
  document.body.append(div);
  div.querySelector("#backend-banner-close").onclick = () => div.remove();
}

async function req(path, opts = {}) {
  let r;
  try {
    r = await fetch(BASE + path, opts);
  } catch (e) {
    // Network error / DNS / CORS preflight failure — usually means backend
    // isn't running or its URL is wrong.
    notifyOffline(`Cannot connect (${e.message || "network error"}).`);
    throw e;
  }
  if (!r.ok) {
    if (r.status === 404 && path.startsWith("/api/")) {
      notifyOffline(`Returned 404 — backend isn't serving ${path}.`);
    }
    const text = await r.text().catch(() => "");
    throw new Error(`${r.status} ${r.statusText}: ${text || path}`);
  }
  if (r.status === 204) return null;
  const ct = r.headers.get("content-type") || "";
  return ct.includes("application/json") ? r.json() : r.text();
}

export const api = {
  stats: () => req("/api/stats"),
  channels: () => req("/api/channels"),
  renameChannel: (account, displayName) =>
    req(`/api/channels/${encodeURIComponent(account)}/name`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ display_name: displayName }),
    }),
  songs: ({ account = null, q = null, tag = null, has_video = null, playlist_id = null, limit = 60, offset = 0, sort = "recent", dir = "desc" } = {}) => {
    // sort ∈ recent | title | version | popular | liked | gens | recent_played | playlist_order
    const u = new URLSearchParams();
    if (account) u.set("account", account);
    if (q) u.set("q", q);
    if (tag) u.set("tag", tag);
    if (playlist_id != null) u.set("playlist_id", playlist_id);
    if (has_video !== null && has_video !== undefined) u.set("has_video", has_video ? "true" : "false");
    u.set("limit", limit);
    u.set("offset", offset);
    u.set("sort", sort);
    u.set("dir", dir);
    return req(`/api/songs?${u}`);
  },
  playlists: () => req("/api/playlists"),
  createPlaylist: (name) =>
    req("/api/playlists", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    }),
  playlist: (id) => req(`/api/playlists/${id}`),
  addPlaylistSong: (playlistId, songId) =>
    req(`/api/playlists/${playlistId}/songs`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ song_id: songId }),
    }),
  removePlaylistSong: (playlistId, songId) =>
    req(`/api/playlists/${playlistId}/songs/${songId}`, { method: "DELETE" }),
  renamePlaylist: (id, name) =>
    req(`/api/playlists/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    }),
  deletePlaylist: (id) =>
    req(`/api/playlists/${id}`, { method: "DELETE" }),
  generateMonthlyPlaylists: (allMonths = false) =>
    req("/api/playlists/generate-monthly", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ all_months: allMonths }),
    }),
  smartTags: () => req("/api/smart-tags"),
  topSongs: ({ by = "popular", limit = 20, account = null } = {}) => {
    const u = new URLSearchParams({ by, limit });
    if (account) u.set("account", account);
    return req(`/api/top-songs?${u}`);
  },
  toggleLike: (songId) =>
    req(`/api/songs/${songId}/like`, { method: "POST" }),
  recordPlay: (songId, msPlayed = null) =>
    req(`/api/songs/${songId}/play`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ms_played: msPlayed }),
    }),
  songPlays: (songId) => req(`/api/songs/${songId}/plays`),
  song: (id) => req(`/api/songs/${id}`),
  revealSong: (id, path = null) =>
    req(`/api/songs/${id}/reveal${path ? `?path=${encodeURIComponent(path)}` : ""}`, { method: "POST" }),
  related: (id, limit = 20) => req(`/api/songs/${id}/related?limit=${limit}`),
  putNote: (id, body) =>
    req(`/api/songs/${id}/notes`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ body }),
    }),
  prompts: ({ q = null, category = null } = {}) => {
    const u = new URLSearchParams();
    if (q) u.set("q", q);
    if (category) u.set("category", category);
    const qs = u.toString();
    return req(`/api/prompts${qs ? "?" + qs : ""}`);
  },
  promptCategories: () => req("/api/prompts/categories"),
  promptTags: () => req("/api/prompt-tags"),
  savePrompt: (data) =>
    req("/api/prompts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    }),
  markPromptUsed: (id) => req(`/api/prompts/${id}/used`, { method: "POST" }),
  deletePrompt: (id) => req(`/api/prompts/${id}`, { method: "DELETE" }),
  songGens: (id) => req(`/api/songs/${id}/gens`),
  uploadGen: async (songId, file, { tool = "manual", kind = "image", prompt = "" } = {}) => {
    const fd = new FormData();
    fd.append("file", file);
    const u = new URLSearchParams({ tool, kind, prompt });
    return req(`/api/songs/${songId}/gens/upload?${u}`, { method: "POST", body: fd });
  },
  generateGen: (songId, tool, prompt, aspect = "square") =>
    req(`/api/songs/${songId}/gens/generate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool, prompt, aspect }),
    }),
  enqueueGen: (songId, tool) =>
    req(`/api/songs/${songId}/gens/enqueue`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool }),
    }),
  enhancePrompt: (songId, { model = "deepseek", seed = "", image_prompt = "" } = {}) =>
    req(`/api/songs/${songId}/enhance-prompt`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model, seed, image_prompt }),
    }),
  inspireFromUrl: (songId, url, seed = "") =>
    req(`/api/songs/${songId}/inspire/url`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, seed }),
    }),
  inspireFromUpload: async (songId, file, seed = "") => {
    const fd = new FormData();
    fd.append("file", file);
    const u = new URLSearchParams({ seed });
    return req(`/api/songs/${songId}/inspire/upload?${u}`, { method: "POST", body: fd });
  },
  inspireFromAsset: (assetId, songId = null, seed = "") =>
    req(`/api/inspire/asset/${assetId}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ song_id: songId, seed }),
    }),
  batchFill: (tool, account = null, limit = 50) =>
    req("/api/batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool, account, limit }),
    }),
  jobs: (status = null, limit = 60) => {
    const u = new URLSearchParams({ limit });
    if (status) u.set("status", status);
    return req(`/api/jobs?${u}`);
  },
  clearCompletedJobs: () => req("/api/jobs", { method: "DELETE" }),
  animateGen: (genId, tool = "hf-ltx-video", prompt = "") =>
    req(`/api/gens/${genId}/animate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool, prompt }),
    }),
  autoPipeline: (songId, { count = 4, animate = false, seed = "" } = {}) =>
    req(`/api/songs/${songId}/auto`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ count, animate, seed }),
    }),
  exportSong: (songId) => req(`/api/songs/${songId}/export`, { method: "POST" }),
  exportLyrics: (songId) => req(`/api/songs/${songId}/lyrics/export`, { method: "POST" }),
  attachAsset: (songId, assetId) =>
    req(`/api/songs/${songId}/gens/from_asset/${assetId}`, { method: "POST" }),
  health: () => req("/api/health"),
  reloadEnv: () => req("/api/reload-env", { method: "POST" }),
  setExtensionCurrentSong: (songId) =>
    req("/api/extension/current-song-set", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ song_id: songId }),
    }),
  deleteGen: (id) => req(`/api/gens/${id}`, { method: "DELETE" }),
  assets: ({ folder = null, kind = null, limit = 120, offset = 0 } = {}) => {
    const u = new URLSearchParams();
    if (folder) u.set("folder", folder);
    if (kind) u.set("kind", kind);
    u.set("limit", limit);
    u.set("offset", offset);
    return req(`/api/assets?${u}`);
  },
  assetFolders: () => req("/api/asset_folders"),
  mediaRoots: () => req("/api/media_roots"),
  djContext: ({ place = "Vancouver", latitude = null, longitude = null } = {}) => {
    const u = new URLSearchParams();
    if (place) u.set("place", place);
    if (latitude != null) u.set("latitude", latitude);
    if (longitude != null) u.set("longitude", longitude);
    return req(`/api/dj/context?${u}`);
  },
  radioShows: (limit = 30) => req(`/api/radio/shows?limit=${limit}`),
  radioLive: ({ place = "Vancouver" } = {}) => {
    const u = new URLSearchParams();
    if (place) u.set("place", place);
    return req(`/api/radio/live?${u}`);
  },
  radioDayparts: () => req("/api/radio/dayparts"),
  radioShow: (id) => req(`/api/radio/shows/${encodeURIComponent(id)}`),
  radioToday: ({ date = null } = {}) => {
    const u = new URLSearchParams();
    if (date) u.set("show_date", date);
    const qs = u.toString();
    return req(`/api/radio/shows/today${qs ? "?" + qs : ""}`);
  },
  buildWeekdayMorningShow: ({ date = null, place = "Vancouver", targetHours = 1, airTime = "06:00", force = false } = {}) =>
    req("/api/radio/shows/weekday-morning", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ date, place, targetHours, airTime, force }),
    }),
  buildDaypartShow: ({ date = null, daypart = "morning", place = "Vancouver", targetHours = null, airTime = null, force = false, renderVoice = true } = {}) =>
    req("/api/radio/shows/daypart", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ date, daypart, place, targetHours, airTime, force, renderVoice }),
    }),
  liveBoards: ({ q = "" } = {}) => {
    const u = new URLSearchParams();
    if (q) u.set("q", q);
    const qs = u.toString();
    return req(`/api/live_boards${qs ? "?" + qs : ""}`);
  },
  liveBoard: (id) => req(`/api/live_boards/${encodeURIComponent(id)}`),
  gensBrowse: ({ limit = 120, offset = 0 } = {}) => {
    const u = new URLSearchParams({ limit, offset });
    return req(`/api/gens_browse?${u}`);
  },
  reindex: () => req("/api/reindex", { method: "POST" }),
  reindexStatus: () => req("/api/reindex/status"),
  fingerprintAll: () => req("/api/fingerprint-all", { method: "POST" }),
  youtubeStatus: () => req("/api/youtube/status"),
  youtubeAuthUrl: (port = 7777) => req(`/api/youtube/auth/url?port=${port}`),
  youtubeAuthCode: (code, redirectUri = null) =>
    req("/api/youtube/auth/code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, redirect_uri: redirectUri }),
    }),
  youtubeOpenStudio: ({ song_id = null, video_path = null } = {}) =>
    req("/api/youtube/open-studio", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ song_id, video_path }),
    }),
  youtubeUpload: ({ song_id, video_path = null, title = null, description = null, tags = null, privacy = "unlisted", made_for_kids = false } = {}) =>
    req("/api/youtube/upload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ song_id, video_path, title, description, tags, privacy, made_for_kids }),
    }),
  youtubeJobStatus: (jobId) => req(`/api/youtube/jobs/${encodeURIComponent(jobId)}`),
  updateSongYoutube: (songId, { youtube_url = "", youtube_id = "" } = {}) =>
    req(`/api/songs/${songId}/youtube`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ youtube_url, youtube_id }),
    }),
  saveYoutubeSecrets: (secretsJson) =>
    req("/api/youtube/save-secrets", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ secrets_json: secretsJson }),
    }),
};

export const mediaUrl = {
  audio: (id) => `${BASE}/media/audio/${id}`,
  video: (id) => `${BASE}/media/video/${id}`,
  cover: (id) => `${BASE}/media/cover/${id}`,
  asset: (id) => `${BASE}/media/asset/${id}`,
  gen: (id) => `${BASE}/media/gen/${id}`,
  export: (id) => `${BASE}/media/export/${id}`,
  lyricExport: (id) => `${BASE}/media/lyrics-export/${id}`,
  liveBoardRef: (id, idx) => `${BASE}/media/live_board/${encodeURIComponent(id)}/ref/${idx}`,
  radioVoice: (showId, filename) => `${BASE}/media/radio_voice/${encodeURIComponent(showId)}/${encodeURIComponent(filename)}`,
};
