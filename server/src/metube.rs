//! YouTube downloads through MeTube (yt-dlp with a web UI): Kellyfin sends the request, MeTube downloads into a folder
//! Kellyfin also sees, and once MeTube has nothing left for that folder its library is scanned (new videos are then
//! narrated with the library's pipeline, see scan.rs).
use crate::{
    admin,
    auth::Admin,
    error::{ApiError, ApiResult},
    settings, util, AppState,
};
use anyhow::Context;
use axum::{body::Bytes, extract::State, http::StatusCode, Json};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    path::{Component, Path, PathBuf},
    time::Duration,
};

const URL_KEY: &str = "metube.url";
const DIR_KEY: &str = "metube.dir";
const QUALITIES: &[&str] = &["best", "2160", "1440", "1080", "720", "480", "360", "240", "worst"];
const CODECS: &[&str] = &["auto", "h264", "h265", "av1", "vp9"];
const SUB_MODES: &[&str] = &["prefer_manual", "prefer_auto", "manual_only", "auto_only"];

fn bad(msg: impl Into<String>) -> ApiError {
    ApiError::new(StatusCode::BAD_REQUEST, msg)
}

/// MeTube's address and its download folder as Kellyfin sees it; None until both are set.
async fn conf(db: &sqlx::SqlitePool) -> Option<(String, String)> {
    let url = settings::get(db, URL_KEY).await.filter(|s| !s.is_empty())?;
    let dir = settings::get(db, DIR_KEY).await.filter(|s| !s.is_empty())?;
    Some((url, dir))
}

async fn need_conf(st: &AppState) -> ApiResult<(String, String)> {
    conf(&st.db).await.ok_or_else(|| bad("set the MeTube address and folder first"))
}

/// GET (no body) or POST a MeTube endpoint; MeTube's own error text comes back in the error.
async fn call(base: &str, path: &str, body: Option<Value>, timeout: u64) -> anyhow::Result<Value> {
    let client = reqwest::Client::builder().timeout(Duration::from_secs(timeout)).build()?;
    let url = format!("{base}/{path}");
    let req = match body {
        Some(b) => client.post(&url).json(&b),
        None => client.get(&url),
    };
    let resp = req.send().await.context("MeTube does not answer")?;
    let status = resp.status();
    let text = resp.text().await?;
    if !status.is_success() {
        anyhow::bail!("MeTube {path}: HTTP {status} {}", text.chars().take(300).collect::<String>());
    }
    let v: Value = serde_json::from_str(&text).unwrap_or(Value::Null);
    if v["status"] == "error" {
        anyhow::bail!("MeTube: {}", v["msg"].as_str().unwrap_or("error"));
    }
    Ok(v)
}

/// "a/b/" -> "a/b"; refuses absolute paths, `..` and hidden folders (MeTube keeps its state in `.metube`).
fn clean_folder(folder: &str) -> ApiResult<String> {
    let f = folder.trim().trim_matches('/');
    let ok = Path::new(f).components().all(|c| matches!(c, Component::Normal(n) if !n.to_string_lossy().starts_with('.')));
    if !ok {
        return Err(bad("the folder must be a plain name or path inside the MeTube folder"));
    }
    Ok(f.to_owned())
}

#[derive(Serialize)]
pub struct Overview {
    url: String,
    dir: String,
    /// Why MeTube could not be asked (not set, down, ...); None when it answered.
    error: Option<String>,
    has_cookies: Option<bool>,
    /// Sub-folders of the MeTube folder (relative), for the folder picker.
    folders: Vec<String>,
    downloads: Vec<Value>,
}

pub async fn overview(State(st): State<AppState>, _a: Admin) -> ApiResult<Json<Overview>> {
    let url = settings::get(&st.db, URL_KEY).await.unwrap_or_default();
    let dir = settings::get(&st.db, DIR_KEY).await.unwrap_or_default();
    let mut ov = Overview { url: url.clone(), dir: dir.clone(), error: None, has_cookies: None, folders: Vec::new(), downloads: Vec::new() };
    if url.is_empty() || dir.is_empty() {
        ov.error = Some("not set up".into());
        return Ok(Json(ov));
    }
    let root = PathBuf::from(&dir);
    ov.folders = tokio::task::spawn_blocking(move || {
        let mut v: Vec<String> = walkdir::WalkDir::new(&root)
            .min_depth(1)
            .max_depth(3)
            .into_iter()
            .filter_entry(|e| !e.file_name().to_string_lossy().starts_with('.'))
            .flatten()
            .filter(|e| e.file_type().is_dir())
            .filter_map(|e| e.path().strip_prefix(&root).ok().and_then(|p| p.to_str()).map(str::to_owned))
            .collect();
        v.sort();
        v
    })
    .await
    .unwrap_or_default();
    match tokio::try_join!(call(&url, "cookie-status", None, 10), call(&url, "history", None, 20)) {
        Ok((cookies, history)) => {
            ov.has_cookies = cookies["has_cookies"].as_bool();
            for (state, list) in [("downloading", &history["queue"]), ("waiting", &history["pending"]), ("done", &history["done"])] {
                let mut rows: Vec<Value> = list
                    .as_array()
                    .into_iter()
                    .flatten()
                    .map(|d| {
                        json!({
                            "id": d["id"], "url": d["url"], "title": d["title"], "folder": d["folder"],
                            "type": d["download_type"], "lang": d["subtitle_language"], "quality": d["quality"],
                            "status": d["status"], "percent": d["percent"], "msg": d["msg"], "error": d["error"],
                            "filename": d["filename"], "timestamp": d["timestamp"], "state": state,
                        })
                    })
                    .collect();
                rows.sort_by_key(|r| std::cmp::Reverse(r["timestamp"].as_i64().unwrap_or(0)));
                ov.downloads.extend(rows.into_iter().take(300));
            }
        }
        Err(e) => ov.error = Some(format!("{e:#}")),
    }
    Ok(Json(ov))
}

#[derive(Deserialize)]
pub struct ConfigBody {
    url: String,
    dir: String,
}

pub async fn save_config(State(st): State<AppState>, _a: Admin, Json(c): Json<ConfigBody>) -> ApiResult<StatusCode> {
    let url = c.url.trim().trim_end_matches('/');
    let dir = c.dir.trim().trim_end_matches('/');
    if !(url.starts_with("http://") || url.starts_with("https://")) {
        return Err(bad("the MeTube address starts with http:// or https://"));
    }
    if !admin::valid_root(dir) || !Path::new(dir).is_dir() {
        return Err(bad("the MeTube folder must be an existing absolute folder on this server"));
    }
    for (k, v) in [(URL_KEY, url), (DIR_KEY, dir)] {
        sqlx::query("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value")
            .bind(k)
            .bind(v)
            .execute(&st.db)
            .await?;
    }
    Ok(StatusCode::NO_CONTENT)
}

/// A cookies.txt (Netscape format) for yt-dlp, stored by MeTube for every download.
pub async fn upload_cookies(State(st): State<AppState>, _a: Admin, body: Bytes) -> ApiResult<StatusCode> {
    let (url, _) = need_conf(&st).await?;
    if body.is_empty() || body.len() > 1_000_000 {
        return Err(bad("the cookies file must be between 1 byte and 1 MB"));
    }
    let form = reqwest::multipart::Form::new()
        .part("cookies", reqwest::multipart::Part::bytes(body.to_vec()).file_name("cookies.txt"));
    let resp = reqwest::Client::new()
        .post(format!("{url}/upload-cookies"))
        .multipart(form)
        .timeout(Duration::from_secs(20))
        .send()
        .await
        .map_err(|e| ApiError::new(StatusCode::BAD_GATEWAY, format!("MeTube does not answer: {e}")))?;
    if !resp.status().is_success() {
        let text = resp.text().await.unwrap_or_default();
        return Err(ApiError::new(StatusCode::BAD_GATEWAY, format!("MeTube refused the cookies: {text}")));
    }
    Ok(StatusCode::NO_CONTENT)
}

pub async fn delete_cookies(State(st): State<AppState>, _a: Admin) -> ApiResult<StatusCode> {
    let (url, _) = need_conf(&st).await?;
    call(&url, "delete-cookies", Some(json!({})), 20).await.map_err(|e| ApiError::new(StatusCode::BAD_GATEWAY, format!("{e:#}")))?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Deserialize)]
pub struct Download {
    url: String,
    quality: String,
    codec: String,
    /// Relative to the MeTube folder; created when missing.
    folder: String,
    /// The library to add the video(s) to, or `library_name` for a new one made from the folder.
    library_id: Option<i64>,
    library_name: Option<String>,
    /// The library's narration pipeline for new videos (a preset id, "" for none); absent leaves it as it is.
    preset: Option<String>,
    /// Those narration jobs go to the head of the queue.
    #[serde(default)]
    top: bool,
    /// Subtitle languages to fetch beside the video (one MeTube "captions" download each).
    #[serde(default)]
    subs: Vec<String>,
    #[serde(default)]
    sub_mode: String,
    /// YouTube's thumbnail beside each video ("<name>.jpg"), used by the scan as the video's image.
    #[serde(default)]
    thumbnail: bool,
}

#[derive(Deserialize)]
pub struct Link {
    url: String,
}

/// The playlist's title for a playlist link; None for a single video (or when MeTube cannot tell).
pub async fn link_info(State(st): State<AppState>, _a: Admin, Json(l): Json<Link>) -> ApiResult<Json<Option<String>>> {
    let (url, _) = need_conf(&st).await?;
    let title = match call(&url, "browse", Some(serde_json::json!({ "url": l.url.trim() })), 60).await {
        Ok(v) => v["title"].as_str().map(str::to_owned),
        Err(_) => None,
    };
    Ok(Json(title))
}

pub async fn download(State(st): State<AppState>, a: Admin, Json(d): Json<Download>) -> ApiResult<Json<i64>> {
    let (url, dir) = need_conf(&st).await?;
    let link = d.url.trim();
    if !(link.starts_with("http://") || link.starts_with("https://")) {
        return Err(bad("paste a video or playlist link (http/https)"));
    }
    if !QUALITIES.contains(&d.quality.as_str()) || !CODECS.contains(&d.codec.as_str()) {
        return Err(bad("unknown quality or codec"));
    }
    let sub_mode = if d.sub_mode.is_empty() { "prefer_manual" } else { d.sub_mode.as_str() };
    if !SUB_MODES.contains(&sub_mode) {
        return Err(bad("unknown subtitle mode"));
    }
    let subs: Vec<&str> = d.subs.iter().map(|s| s.trim()).filter(|s| !s.is_empty()).collect();
    let tag_ok = |s: &&str| s.len() <= 35 && s.chars().all(|c| c.is_ascii_alphanumeric() || c == '-') && !s.starts_with('-');
    if !subs.iter().all(tag_ok) {
        return Err(bad("subtitle languages are codes such as en, vi, zh-Hans"));
    }
    let folder = clean_folder(&d.folder)?;
    if folder.is_empty() {
        return Err(bad("pick or create a folder: a library on the whole MeTube folder would take every video in it"));
    }
    let full = Path::new(&dir).join(&folder);
    tokio::fs::create_dir_all(&full).await.with_context(|| format!("create {}", full.display()))?;
    let full = full.to_string_lossy().trim_end_matches('/').to_owned();

    let lib = match (d.library_id, d.library_name.as_deref().map(str::trim).filter(|n| !n.is_empty())) {
        (_, Some(name)) => admin::new_library(&st, name, std::slice::from_ref(&full), d.preset.as_deref().unwrap_or(""), d.top, a.0.id).await?,
        (Some(id), None) => {
            let roots: Vec<String> = sqlx::query_scalar("SELECT path FROM library_paths WHERE library_id = ?").bind(id).fetch_all(&st.db).await?;
            if roots.is_empty() && sqlx::query_scalar::<_, i64>("SELECT id FROM libraries WHERE id = ?").bind(id).fetch_optional(&st.db).await?.is_none() {
                return Err(ApiError::new(StatusCode::NOT_FOUND, "no such library"));
            }
            if !roots.iter().any(|r| Path::new(&full).starts_with(r)) {
                if !admin::valid_root(&full) {
                    return Err(bad("that folder cannot be a library folder"));
                }
                sqlx::query("INSERT OR IGNORE INTO library_paths (library_id, path) VALUES (?, ?)").bind(id).bind(&full).execute(&st.db).await?;
            }
            if let Some(p) = d.preset.as_deref() {
                admin::set_narration_preset(&st, id, p, d.top, a.0.id).await?;
            }
            id
        }
        (None, None) => return Err(bad("pick a library or name a new one")),
    };

    // Subtitles first: a pipeline that reads subtitle files finds them when the video's scan queues it.
    let mut steps: Vec<Value> = subs
        .iter()
        .map(|lang| {
            json!({
                "url": link, "download_type": "captions", "format": "srt", "quality": "best",
                "subtitle_language": lang, "subtitle_mode": sub_mode, "folder": folder, "auto_start": true,
            })
        })
        .collect();
    if d.thumbnail {
        steps.push(json!({ "url": link, "download_type": "thumbnail", "format": "jpg", "quality": "best", "folder": folder, "auto_start": true }));
    }
    steps.push(json!({
        "url": link, "download_type": "video", "codec": d.codec, "format": "mp4", "quality": d.quality,
        "folder": folder, "auto_start": true,
    }));
    let first = steps.remove(0);
    send(&url, &first).await.map_err(|e| ApiError::new(StatusCode::BAD_GATEWAY, format!("{e:#}")))?;
    let now = util::now();
    sqlx::query("INSERT INTO metube_downloads (url, folder, library_id, pending, sent_at, created_at) VALUES (?, ?, ?, ?, ?, ?)")
        .bind(link)
        .bind(&folder)
        .bind(lib)
        .bind(Value::from(steps).to_string())
        .bind(now)
        .bind(now)
        .execute(&st.db)
        .await?;
    Ok(Json(lib))
}

/// One /add request; a subtitle language fails with its name in the message.
async fn send(base: &str, body: &Value) -> anyhow::Result<()> {
    let what = match (body["download_type"].as_str(), body["subtitle_language"].as_str()) {
        (Some("captions"), Some(lang)) => format!("subtitles {lang}"),
        (Some(kind), _) => kind.to_owned(),
        _ => "video".to_owned(),
    };
    call(base, "add", Some(body.clone()), 300).await.with_context(|| what)?;
    Ok(())
}

/// Every 5 s while downloads are tracked: once MeTube has nothing queued for a folder (and the last request is 10 s
/// old), the next request goes out, or, when none is left, the folder's library is scanned.
pub async fn watch(st: AppState) {
    loop {
        tokio::time::sleep(Duration::from_secs(5)).await;
        let rows: Vec<(i64, String, i64, String, i64)> = match sqlx::query_as(
            "SELECT id, folder, library_id, pending, sent_at FROM metube_downloads WHERE done_at IS NULL ORDER BY id",
        )
        .fetch_all(&st.db)
        .await
        {
            Ok(r) => r,
            Err(e) => {
                tracing::warn!("metube watch: {e:#}");
                continue;
            }
        };
        if rows.is_empty() {
            continue;
        }
        let Some((url, _)) = conf(&st.db).await else { continue };
        let history = match call(&url, "history", None, 20).await {
            Ok(h) => h,
            Err(e) => {
                tracing::warn!("metube watch: {e:#}");
                continue;
            }
        };
        let mut busy: HashSet<String> = ["queue", "pending"]
            .iter()
            .flat_map(|k| history[*k].as_array().cloned().unwrap_or_default())
            .map(|d| d["folder"].as_str().unwrap_or("").trim_matches('/').to_owned())
            .collect();
        let now = util::now();
        for (id, folder, lib, pending, sent_at) in rows {
            if busy.contains(&folder) || now - sent_at < 10 {
                continue;
            }
            let mut steps: Vec<Value> = serde_json::from_str(&pending).unwrap_or_default();
            if steps.is_empty() {
                let _ = sqlx::query("UPDATE metube_downloads SET done_at = ? WHERE id = ?").bind(now).bind(id).execute(&st.db).await;
                tracing::info!("metube: folder {folder:?} finished, scanning library {lib}");
                st.scanner.start(st.db.clone(), st.images.clone(), Some(lib));
                continue;
            }
            let next = steps.remove(0);
            if let Err(e) = send(&url, &next).await {
                tracing::warn!("metube: {folder:?}: {e:#}");
                // Unreachable: try the same request again later. Refused (an unknown language...): go on with the next.
                if e.chain().any(|c| c.downcast_ref::<reqwest::Error>().is_some()) {
                    continue;
                }
            }
            busy.insert(folder);
            let _ = sqlx::query("UPDATE metube_downloads SET pending = ?, sent_at = ? WHERE id = ?")
                .bind(Value::from(steps).to_string())
                .bind(now)
                .bind(id)
                .execute(&st.db)
                .await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn folders_stay_inside() {
        assert_eq!(clean_folder(" /Kênh A/Playlist 1/ ").ok().as_deref(), Some("Kênh A/Playlist 1"));
        assert_eq!(clean_folder("").ok().as_deref(), Some(""));
        for f in ["../x", "a/../../b", ".metube", "a/.hidden"] {
            assert!(clean_folder(f).is_err(), "{f}");
        }
    }
}
