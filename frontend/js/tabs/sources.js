import { el, clear, toast } from "../util.js";
import { api, mediaUrl } from "../api.js";

export function renderSources(body, song) {
  clear(body);

  // ── Local Sources on PC ─────────────────────────────────────────
  const localPaths = [
    { type: "Audio (MP3)", path: song.mp3_path, icon: "🎵", url: mediaUrl.audio(song.id) },
    { type: "Video (MP4)", path: song.video_path, icon: "🎬", url: mediaUrl.video(song.id) },
    { type: "Cover Art", path: song.jpg_path, icon: "🖼", url: mediaUrl.cover(song.id) },
    { type: "Lyrics Text", path: song.txt_path, icon: "📄", url: null },
    { type: "WAV Audio", path: song.wav_path, icon: "🔊", url: null },
    { type: "MIDI Data", path: song.mid_path, icon: "🎹", url: null },
  ].filter((item) => Boolean(item.path));

  if (localPaths.length > 0) {
    const grp = el("div", { class: "derivative-group local-source-group" });
    grp.append(el("h4", {}, `Local Sources (${localPaths.length})`));

    for (const item of localPaths) {
      const card = el("div", { class: "local-source-card" });
      const top = el("div", { class: "local-source-top" });
      const typeWrap = el("div", { class: "local-source-type-wrap" });
      typeWrap.append(el("span", { class: "local-source-icon" }, item.icon));
      typeWrap.append(el("span", { class: "local-source-type" }, item.type));
      top.append(typeWrap);

      const actions = el("div", { class: "local-source-actions" });

      const revealBtn = el("button", {
        type: "button",
        class: "btn compact",
        title: `Reveal ${item.type} in Explorer`,
      }, "📂 Reveal");
      revealBtn.onclick = async () => {
        revealBtn.disabled = true;
        try {
          await api.revealSong(song.id, item.path);
          toast("Opened in Explorer");
        } catch (e) {
          toast("Reveal: " + e.message);
        }
        revealBtn.disabled = false;
      };
      actions.append(revealBtn);

      const copyBtn = el("button", {
        type: "button",
        class: "btn compact",
        title: "Copy path",
      }, "📋 Copy");
      copyBtn.onclick = async () => {
        try {
          await navigator.clipboard.writeText(item.path);
          toast("Copied path");
        } catch {
          toast("Could not copy path");
        }
      };
      actions.append(copyBtn);

      if (item.url) {
        const streamLink = el("a", {
          href: item.url,
          target: "_blank",
          class: "btn compact",
          title: "Direct stream link",
        }, "↗ Stream");
        actions.append(streamLink);
      }

      top.append(actions);
      card.append(top);

      const pathEl = el("div", { class: "local-source-path", title: item.path }, item.path);
      card.append(pathEl);

      grp.append(card);
    }
    body.append(grp);
  }

  // ── YouTube Section ─────────────────────────────────────────────
  renderYouTubeSection(body, song);

  const hasSources = song.sources && song.sources.length;
  const hasDerivs = song.derivatives && song.derivatives.length;

  // External source: link to this song on Suno
  if (song.suno_id) {
    const grp = el("div", { class: "derivative-group" });
    grp.append(el("h4", {}, "External"));
    const link = el("a", {
      href: `https://suno.com/song/${song.suno_id}`,
      target: "_blank",
      class: "deriv-external-link",
      style: "display:flex;align-items:center;gap:8px;padding:6px 8px;color:var(--accent-3);text-decoration:none;font-size:13px",
    }, "🎵 Open on Suno ↗");
    grp.append(link);
    body.append(grp);
  }

  if (!hasSources && !hasDerivs) {
    body.append(el("div", { class: "empty-state", style: "margin-top:12px;" },
      "No related sibling versions found (v2, v3)."));
    return;
  }

  const seen = new Set([song.id]);

  if (hasSources) {
    const grp = el("div", { class: "derivative-group" });
    grp.append(el("h4", {}, "Source / parent"));
    for (const s of song.sources) grp.append(derivRow(s, 0, seen));
    body.append(grp);
  }

  if (hasDerivs) {
    const grp = el("div", { class: "derivative-group" });
    grp.append(el("h4", {}, `Derivatives (${song.derivatives.length})`));
    for (const d of song.derivatives) grp.append(derivRow(d, 0, seen));
    body.append(grp);
  }
}

function derivRow(s, depth, seen) {
  const wrap = el("div", { class: "deriv-wrap" });
  wrap.style.marginLeft = depth * 16 + "px";

  const row = el("div", { class: "derivative-row" });
  const hasCover = Boolean(s.jpg_path || s.video_only);
  const img = el("img", {
    src: hasCover ? mediaUrl.cover(s.id) : "",
    alt: "",
    style: hasCover ? "" : "display:none;background:var(--bg)",
  });
  if (hasCover) img.onerror = () => { img.style.display = "none"; };
  row.append(img);


  const info = el("div", { class: "deriv-info" });
  info.append(el("div", { class: "title" }, s.title));
  if (s.kind) info.append(el("div", { class: "kind" }, s.kind));
  row.append(info);

  const nav = el("a", { class: "deriv-nav", href: `#/song/${s.id}`, title: "Open song" }, "↗");
  row.append(nav);

  if (seen.has(s.id)) {
    row.append(el("span", { class: "deriv-sublabel", style: "font-size:10px;opacity:0.5" }, "already shown"));
    wrap.append(row);
    return wrap;
  }

  const toggle = el("button", { class: "deriv-toggle", type: "button" }, "▶");
  row.insertBefore(toggle, nav);
  wrap.append(row);

  const children = el("div", { class: "deriv-children" });
  children.hidden = true;
  let loaded = false;
  wrap.append(children);

  toggle.onclick = async () => {
    const open = children.hidden;
    children.hidden = !open;
    toggle.textContent = open ? "▼" : "▶";
    if (open && !loaded) {
      loaded = true;
      children.textContent = "Loading…";
      try {
        const data = await api.song(s.id);
        children.textContent = "";
        const hasSrc = data.sources && data.sources.length;
        const hasDrv = data.derivatives && data.derivatives.length;
        if (!hasSrc && !hasDrv) {
          children.append(el("div", { class: "deriv-sublabel" }, "No further versions."));
        } else {
          const childSeen = new Set([...seen, s.id]);
          if (hasSrc) {
            children.append(el("div", { class: "deriv-sublabel" }, "SOURCES"));
            for (const src of data.sources) children.append(derivRow(src, depth + 1, childSeen));
          }
          if (hasDrv) {
            children.append(el("div", { class: "deriv-sublabel" }, "DERIVATIVES"));
            for (const drv of data.derivatives) children.append(derivRow(drv, depth + 1, childSeen));
          }
        }
      } catch {
        children.textContent = "Failed to load.";
      }
    }
  };

  return wrap;
}

function playCompletionChime() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.frequency.setValueAtTime(587.33, ctx.currentTime);
    osc.frequency.setValueAtTime(880, ctx.currentTime + 0.15);
    gain.gain.setValueAtTime(0.2, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.4);
    osc.start();
    osc.stop(ctx.currentTime + 0.4);
  } catch (_) {}
}

function renderYouTubeSection(body, song) {
  const grp = el("div", { class: "derivative-group yt-source-group" });
  grp.append(el("h4", {}, "YouTube"));

  const card = el("div", { class: "local-source-card yt-source-card" });
  grp.append(card);
  body.append(grp);

  const draw = () => {
    card.innerHTML = "";
    if (song.youtube_url) {
      renderUploadedView();
    } else {
      renderUploadActionView();
    }
  };

  const renderUploadedView = () => {
    const top = el("div", { class: "local-source-top" });
    const typeWrap = el("div", { class: "local-source-type-wrap" });
    typeWrap.append(el("span", { class: "local-source-icon" }, "🔴"));
    typeWrap.append(el("span", { class: "local-source-type", style: "color:#ef4444" }, "YouTube (Uploaded)"));
    top.append(typeWrap);

    const actions = el("div", { class: "local-source-actions" });

    const watchBtn = el("a", {
      href: song.youtube_url,
      target: "_blank",
      class: "btn compact",
      style: "background:#ef4444; color:#fff; border-color:#ef4444; font-weight:600;",
      title: "Watch on YouTube",
    }, "▶ Watch ↗");
    actions.append(watchBtn);

    const copyBtn = el("button", {
      type: "button",
      class: "btn compact",
      title: "Copy YouTube link",
    }, "📋 Copy");
    copyBtn.onclick = async () => {
      try {
        await navigator.clipboard.writeText(song.youtube_url);
        toast("Copied YouTube link");
      } catch {
        toast("Could not copy link");
      }
    };
    actions.append(copyBtn);

    const editBtn = el("button", {
      type: "button",
      class: "btn compact",
      title: "Edit link or re-upload",
    }, "✎ Edit");
    editBtn.onclick = () => renderUploadActionView(true);
    actions.append(editBtn);

    top.append(actions);
    card.append(top);

    const linkEl = el("div", { class: "local-source-path", title: song.youtube_url }, song.youtube_url);
    card.append(linkEl);

    if (song.youtube_id) {
      const thumbWrap = el("a", {
        href: song.youtube_url,
        target: "_blank",
        class: "yt-thumb-preview",
        title: "Watch video on YouTube",
      });
      const img = el("img", {
        src: `https://img.youtube.com/vi/${song.youtube_id}/mqdefault.jpg`,
        alt: song.title,
        loading: "lazy",
      });
      img.onerror = () => { thumbWrap.style.display = "none"; };
      thumbWrap.append(img);
      const playIcon = el("span", { class: "yt-play-icon" }, "▶");
      thumbWrap.append(playIcon);
      card.append(thumbWrap);
    }
  };

  const renderUploadActionView = (editing = false) => {
    let showOptions = editing;

    const renderPrompt = () => {
      card.innerHTML = "";
      const top = el("div", { class: "local-source-top" });
      const typeWrap = el("div", { class: "local-source-type-wrap" });
      typeWrap.append(el("span", { class: "local-source-icon" }, "🔴"));
      typeWrap.append(el("span", { class: "local-source-type" }, "YouTube"));
      top.append(typeWrap);

      const actions = el("div", { class: "local-source-actions" });
      const uploadBtn = el("button", {
        type: "button",
        class: "btn compact",
        style: "background:#ef4444; color:#fff; border-color:#ef4444; font-weight:600;",
      }, "🔴 Upload to YouTube");
      uploadBtn.onclick = () => {
        showOptions = true;
        renderOptions();
      };
      actions.append(uploadBtn);

      const linkBtn = el("button", {
        type: "button",
        class: "btn compact",
        title: "Link already uploaded video",
      }, "🔗 Paste Link");
      linkBtn.onclick = () => {
        showOptions = true;
        renderOptions(true);
      };
      actions.append(linkBtn);

      top.append(actions);
      card.append(top);

      const desc = el("div", {
        style: "font-family:var(--font-mono);font-size:11px;color:var(--ink-mute);margin-top:4px;",
      }, "Not uploaded yet. Click upload to publish directly or via 1-Click YouTube Studio.");
      card.append(desc);
    };

    const renderOptions = async (focusLink = false) => {
      card.innerHTML = "";
      const head = el("div", { class: "local-source-top" });
      const titleWrap = el("div", { class: "local-source-type-wrap" });
      titleWrap.append(el("span", { class: "local-source-icon" }, "🔴"));
      titleWrap.append(el("span", { class: "local-source-type" }, "YouTube Publisher"));
      head.append(titleWrap);

      const cancelBtn = el("button", {
        type: "button",
        class: "btn compact",
        title: "Close upload options",
      }, "✕ Close");
      cancelBtn.onclick = () => {
        if (song.youtube_url) renderUploadedView();
        else renderPrompt();
      };
      head.append(cancelBtn);
      card.append(head);

      // Status indicator row
      const statusBox = el("div", {
        style: "display:flex;align-items:center;justify-content:space-between;padding:6px 8px;margin:8px 0;background:rgba(0,0,0,0.3);border-radius:var(--radius-sm);font-family:var(--font-mono);font-size:11px;",
      });
      statusBox.textContent = "Checking YouTube API connection...";
      card.append(statusBox);

      // Direct Upload Form Box
      const directBox = el("div", { style: "display:flex;flex-direction:column;gap:8px;margin-bottom:10px;" });

      const titleInput = el("input", {
        type: "text",
        class: "yt-input",
        value: `${song.title} — ${song.account || "myspot"}${song.bpm ? ` [${song.bpm} BPM]` : ""}`,
        placeholder: "Video Title",
        style: "width:100%;box-sizing:border-box;padding:5px 8px;background:var(--bg);border:1px solid var(--border);color:var(--ink);border-radius:var(--radius-sm);font-family:var(--font-mono);font-size:11px;",
      });
      directBox.append(titleInput);

      const privacyRow = el("div", { style: "display:flex;gap:8px;align-items:center;flex-wrap:wrap;" });
      const privacySelect = el("select", {
        class: "yt-input",
        style: "padding:4px 6px;background:var(--bg);border:1px solid var(--border);color:var(--ink);border-radius:var(--radius-sm);font-family:var(--font-mono);font-size:11px;",
      });
      privacySelect.append(el("option", { value: "unlisted" }, "Visibility: Unlisted"));
      privacySelect.append(el("option", { value: "public" }, "Visibility: Public"));
      privacySelect.append(el("option", { value: "private" }, "Visibility: Private"));
      privacyRow.append(privacySelect);

      const directUploadBtn = el("button", {
        type: "button",
        class: "btn compact",
        style: "background:#ef4444;color:#fff;border-color:#ef4444;font-weight:600;padding:5px 12px;",
        disabled: true,
      }, "🔴 Upload Directly via API");
      privacyRow.append(directUploadBtn);
      directBox.append(privacyRow);

      // Progress bar container
      const progressWrap = el("div", {
        style: "display:none;margin-top:6px;background:rgba(0,0,0,0.4);border-radius:4px;overflow:hidden;padding:4px;",
      });
      const progressBar = el("div", {
        style: "height:6px;width:5%;background:#ef4444;border-radius:2px;transition:width 0.3s;",
      });
      progressWrap.append(progressBar);
      const stageText = el("div", {
        style: "font-family:var(--font-mono);font-size:10px;color:var(--accent);margin-top:4px;",
      }, "Starting upload...");
      progressWrap.append(stageText);
      directBox.append(progressWrap);

      card.append(directBox);

      // 1-Click Fast Studio Upload section
      const studioDivider = el("div", {
        style: "border-top:1px dashed var(--border);margin:10px 0 8px;padding-top:8px;display:flex;flex-direction:column;gap:6px;",
      });
      const studioDesc = el("div", {
        style: "font-family:var(--font-mono);font-size:10px;color:var(--ink-mute);",
      }, "⚡ 1-Click Studio: Copies metadata & reveals video file in Explorer, then opens YouTube Studio upload.");
      studioDivider.append(studioDesc);

      const studioBtn = el("button", {
        type: "button",
        class: "btn",
        style: "align-self:flex-start;font-size:11px;padding:4px 10px;",
      }, "⚡ Open in YouTube Studio");
      studioBtn.onclick = async () => {
        try {
          studioBtn.disabled = true;
          const r = await api.youtubeOpenStudio({ song_id: song.id });
          if (r.metadata && r.metadata.title) {
            const clip = `${r.metadata.title}\n\n${r.metadata.description || ""}\n\nTags: ${(r.metadata.tags || []).join(", ")}`;
            try { await navigator.clipboard.writeText(clip); } catch (_) {}
          }
          toast("📋 Copied Title & Description! Drag video into YouTube Studio.");
        } catch (e) {
          toast("Studio upload error: " + e.message);
        } finally {
          studioBtn.disabled = false;
        }
      };
      studioDivider.append(studioBtn);
      card.append(studioDivider);

      // Paste Link Section
      const linkDivider = el("div", {
        style: "border-top:1px dashed var(--border);margin:10px 0 8px;padding-top:8px;",
      });
      const linkRow = el("div", { style: "display:flex;gap:6px;align-items:center;" });
      const linkInput = el("input", {
        type: "text",
        placeholder: "Paste YouTube URL (https://youtu.be/...)",
        value: song.youtube_url || "",
        style: "flex:1;padding:4px 6px;background:var(--bg);border:1px solid var(--border);color:var(--ink);border-radius:var(--radius-sm);font-family:var(--font-mono);font-size:11px;",
      });
      const saveLinkBtn = el("button", {
        type: "button",
        class: "btn compact",
      }, "Save Link");
      saveLinkBtn.onclick = async () => {
        const val = linkInput.value.trim();
        try {
          const res = await api.updateSongYoutube(song.id, { youtube_url: val });
          song.youtube_url = res.youtube_url;
          song.youtube_id = res.youtube_id;
          toast(val ? "Linked YouTube video!" : "Unlinked YouTube video");
          draw();
        } catch (e) {
          toast("Failed to save link: " + e.message);
        }
      };
      linkRow.append(linkInput, saveLinkBtn);
      linkDivider.append(linkRow);
      card.append(linkDivider);

      if (focusLink) {
        linkInput.focus();
      }

      // Check YouTube Auth Status and update statusBox + directUploadBtn
      const refreshStatus = async () => {
        try {
          const st = await api.youtubeStatus();
          statusBox.innerHTML = "";
          if (st.authenticated) {
            statusBox.style.color = "#10b981";
            statusBox.innerHTML = `<span>🟢 Connected: <b>${st.channel_title || "YouTube Channel"}</b></span>`;
            directUploadBtn.disabled = false;
          } else if (st.has_client_secrets) {
            statusBox.style.color = "#f59e0b";
            statusBox.innerHTML = `<span>🟡 OAuth detected · Connect your channel</span>`;
            const connectBtn = el("button", {
              type: "button",
              class: "btn compact",
              style: "font-size:10px;background:#0284c7;color:#fff;border-color:#0284c7;margin-left:8px;",
            }, "🔗 Connect");
            connectBtn.onclick = async () => {
              try {
                const u = await api.youtubeAuthUrl();
                if (u.auth_url) {
                  window.open(u.auth_url, "_blank", "width=600,height=700");
                  toast("Opened Google OAuth window");
                  const listener = (ev) => {
                    if (ev.data && ev.data.type === "youtube_connected") {
                      window.removeEventListener("message", listener);
                      toast("🎉 YouTube Channel Connected!");
                      refreshStatus();
                    }
                  };
                  window.addEventListener("message", listener);
                  let checks = 0;
                  const poll = setInterval(async () => {
                    checks++;
                    if (checks > 40) clearInterval(poll);
                    const cur = await api.youtubeStatus().catch(() => ({}));
                    if (cur.authenticated) {
                      clearInterval(poll);
                      window.removeEventListener("message", listener);
                      toast("🎉 YouTube Channel Connected!");
                      refreshStatus();
                    }
                  }, 2000);
                }
              } catch (err) {
                toast("OAuth error: " + err.message);
              }
            };
            statusBox.append(connectBtn);
          } else {
            statusBox.style.color = "var(--ink-mute)";
            statusBox.textContent = "API direct upload not configured. Use 1-Click Studio upload below.";
          }
        } catch (_) {
          statusBox.textContent = "Could not check YouTube API.";
        }
      };

      await refreshStatus();

      // Direct upload click handler
      directUploadBtn.onclick = async () => {
        directUploadBtn.disabled = true;
        progressWrap.style.display = "block";
        progressBar.style.width = "5%";
        stageText.textContent = "Initiating upload...";

        try {
          const r = await api.youtubeUpload({
            song_id: song.id,
            title: titleInput.value.trim() || song.title,
            privacy: privacySelect.value,
          });
          const jobId = r.job_id;

          const pollJob = setInterval(async () => {
            try {
              const job = await api.youtubeJobStatus(jobId);
              const pct = Math.round((job.progress || 0) * 100);
              progressBar.style.width = `${Math.max(5, pct)}%`;
              stageText.textContent = job.stage || `Uploading (${pct}%)...`;

              if (job.status === "completed") {
                clearInterval(pollJob);
                playCompletionChime();
                toast("🎉 Uploaded to YouTube!");
                song.youtube_url = job.video_url;
                song.youtube_id = job.video_id;
                draw();
              } else if (job.status === "error") {
                clearInterval(pollJob);
                stageText.style.color = "#ef4444";
                stageText.textContent = "Failed: " + (job.error || "Unknown error");
                toast("Upload failed: " + (job.error || "Unknown error"));
                directUploadBtn.disabled = false;
              }
            } catch (err) {
              clearInterval(pollJob);
              stageText.textContent = "Polling error: " + err.message;
              directUploadBtn.disabled = false;
            }
          }, 1200);
        } catch (e) {
          progressWrap.style.display = "none";
          directUploadBtn.disabled = false;
          toast("Upload failed: " + e.message);
        }
      };
    };

    if (showOptions) {
      renderOptions();
    } else {
      renderPrompt();
    }
  };

  draw();
}
