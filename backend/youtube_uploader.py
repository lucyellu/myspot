"""
YouTube Upload Integration Module for myspot.
Provides YouTube Data API v3 direct upload, OAuth channel connection,
metadata generation, and 1-click YouTube Studio web launcher with file reveal.
Adapted and enhanced from NoteForge Studio (L:/Projects/piano).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("myspot.youtube")

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
TOKEN_FILE = PROJECT_ROOT / "data" / "youtube_token.json"
SECRETS_DIR = PROJECT_ROOT / "secrets"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.readonly",
]


def find_client_secrets() -> Optional[Path]:
    """Finds client_secrets.json or client_secret*.json in project or nearby directories."""
    search_dirs = [
        BASE_DIR,
        PROJECT_ROOT,
        SECRETS_DIR,
        Path("L:/Projects/piano"),
        Path("L:/Projects/youtube"),
        Path("L:/DOWNLOADS/0_downloads_nested/YouTube"),
        Path("L:/Media/Data"),
        Path("L:/Projects/full-feed"),
    ]
    for d in search_dirs:
        if not d.exists():
            continue
        for name in ["client_secrets.json", "client_secret.json"]:
            p = d / name
            if p.exists():
                return p
        matches = sorted(d.glob("client_secret*.json"))
        if matches:
            return matches[0]
    return None


def save_client_secrets_json(content: str | dict) -> Path:
    """Saves or updates client_secrets.json in secrets directory."""
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    target = SECRETS_DIR / "client_secrets.json"
    if isinstance(content, dict):
        text = json.dumps(content, indent=2)
    else:
        parsed = json.loads(content)
        text = json.dumps(parsed, indent=2)
    target.write_text(text, encoding="utf-8")
    return target


def get_stored_credentials():
    """Loads stored Google OAuth credentials if available and refreshes if expired."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials

        # Search for token file in data/ or secrets/ or piano
        token_candidates = [
            TOKEN_FILE,
            SECRETS_DIR / "youtube_token.json",
            Path("L:/Projects/piano/youtube_token.json"),
        ]
        target_token = None
        for cand in token_candidates:
            if cand.exists():
                target_token = cand
                break

        if target_token and target_token.exists():
            creds = Credentials.from_authorized_user_file(str(target_token), SCOPES)
            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
                    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
                except Exception as e:
                    logger.warning(f"Error refreshing YouTube token: {e}")
                    return None
            if creds and creds.valid:
                return creds
    except Exception as e:
        logger.warning(f"Failed loading stored YouTube credentials: {e}")
    return None


def get_authenticated_service():
    """Builds and returns an authenticated YouTube API client service, or None."""
    creds = get_stored_credentials()
    if not creds:
        return None
    try:
        from googleapiclient.discovery import build
        return build("youtube", "v3", credentials=creds)
    except Exception as e:
        logger.warning(f"Failed to build YouTube service: {e}")
        return None


def get_youtube_status() -> Dict[str, Any]:
    """Returns the current connection status and channel metadata."""
    secrets_path = find_client_secrets()
    creds = get_stored_credentials()

    status: Dict[str, Any] = {
        "authenticated": False,
        "has_client_secrets": bool(secrets_path),
        "client_secrets_filename": secrets_path.name if secrets_path else None,
        "channel_title": None,
        "channel_id": None,
        "channel_thumb": None,
    }

    if creds:
        try:
            service = get_authenticated_service()
            if service:
                resp = service.channels().list(mine=True, part="snippet,id").execute()
                items = resp.get("items", [])
                if items:
                    channel = items[0]
                    status["authenticated"] = True
                    status["channel_title"] = channel["snippet"].get("title")
                    status["channel_id"] = channel.get("id")
                    status["channel_thumb"] = channel["snippet"].get("thumbnails", {}).get("default", {}).get("url")
        except Exception as e:
            logger.warning(f"Error querying YouTube channel: {e}")
            status["authenticated"] = False

    return status


def create_oauth_flow(redirect_uri: str = "http://localhost:7777/api/youtube/auth/callback"):
    """Creates a Google OAuth Flow supporting both Installed Application and Web Application client secrets."""
    secrets_path = find_client_secrets()
    if not secrets_path:
        raise FileNotFoundError(
            "client_secrets.json not found. Please provide your Google OAuth Client ID credentials."
        )

    with open(secrets_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if "web" in data:
        from google_auth_oauthlib.flow import Flow
        flow = Flow.from_client_secrets_file(
            str(secrets_path),
            scopes=SCOPES,
            redirect_uri=redirect_uri,
        )
    else:
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(
            str(secrets_path),
            scopes=SCOPES,
            redirect_uri=redirect_uri,
        )
    return flow


_PENDING_OAUTH_FLOWS: dict[str, dict] = {}


def get_authorization_url(redirect_uri: str = "http://localhost:7777/api/youtube/auth/callback") -> tuple[str, str]:
    """
    Creates an OAuth flow, generates authorization URL and state,
    and stores the flow and PKCE code_verifier for exchange on callback.
    """
    flow = create_oauth_flow(redirect_uri=redirect_uri)
    auth_url, state = flow.authorization_url(prompt="consent", access_type="offline")

    _PENDING_OAUTH_FLOWS[state] = {
        "flow": flow,
        "code_verifier": getattr(flow, "code_verifier", None),
        "created_at": time.time(),
        "redirect_uri": redirect_uri,
    }

    # Clean up any pending flows older than 15 minutes
    cutoff = time.time() - 900
    for s in list(_PENDING_OAUTH_FLOWS.keys()):
        if _PENDING_OAUTH_FLOWS[s].get("created_at", 0) < cutoff:
            _PENDING_OAUTH_FLOWS.pop(s, None)

    return auth_url, state


def save_credentials_from_code(
    code: str,
    redirect_uri: str = "http://localhost:7777/api/youtube/auth/callback",
    state: Optional[str] = None,
):
    """Exchanges an authorization code for tokens using the matching PKCE code_verifier."""
    flow = None
    code_verifier = None

    if state and state in _PENDING_OAUTH_FLOWS:
        item = _PENDING_OAUTH_FLOWS.pop(state)
        flow = item.get("flow")
        code_verifier = item.get("code_verifier")
    elif _PENDING_OAUTH_FLOWS:
        # Fallback to the latest pending flow if state was omitted
        latest_key = max(
            _PENDING_OAUTH_FLOWS.keys(),
            key=lambda k: _PENDING_OAUTH_FLOWS[k].get("created_at", 0),
        )
        item = _PENDING_OAUTH_FLOWS.pop(latest_key)
        flow = item.get("flow")
        code_verifier = item.get("code_verifier")

    if not flow:
        flow = create_oauth_flow(redirect_uri=redirect_uri)

    if code_verifier and not getattr(flow, "code_verifier", None):
        flow.code_verifier = code_verifier

    flow.fetch_token(code=code)
    creds = flow.credentials
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return creds


def upload_video_to_youtube(
    video_path: Path | str,
    title: str,
    description: str,
    tags: Optional[List[str]] = None,
    privacy_status: str = "unlisted",
    made_for_kids: bool = False,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Directly uploads a video to YouTube using YouTube Data API v3 resumable chunked upload."""
    v_path = Path(video_path).resolve()
    if not v_path.exists():
        raise FileNotFoundError(f"Video file not found at: {v_path}")

    service = get_authenticated_service()
    if not service:
        raise PermissionError(
            "Not authenticated with YouTube. Please connect your YouTube account first."
        )

    from googleapiclient.http import MediaFileUpload

    clean_tags = [t.strip() for t in (tags or []) if t.strip()]
    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": clean_tags[:50],
            "categoryId": "10",  # Music
        },
        "status": {
            "privacyStatus": privacy_status.lower(),
            "selfDeclaredMadeForKids": made_for_kids,
        },
    }

    logger.info(f"Initiating YouTube upload for: {v_path.name} ('{title}')")
    if progress_callback:
        progress_callback(0.02, "Initiating YouTube resumable upload...")

    # Chunked resumable media upload (2MB chunks)
    media = MediaFileUpload(
        str(v_path),
        mimetype="video/mp4",
        chunksize=2 * 1024 * 1024,
        resumable=True,
    )

    request = service.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        if cancel_check and cancel_check():
            raise RuntimeError("YouTube upload cancelled by user")

        status, response = request.next_chunk()
        if status:
            pct = status.progress()
            if progress_callback:
                progress_callback(pct, f"Uploading to YouTube ({int(pct * 100)}%)...")

    video_id = response.get("id")
    video_url = f"https://youtu.be/{video_id}"
    logger.info(f"YouTube upload successful! ID: {video_id} ({video_url})")

    if progress_callback:
        progress_callback(1.0, "YouTube upload complete!")

    return {
        "video_id": video_id,
        "url": video_url,
        "title": title,
        "privacy": privacy_status,
    }


def reveal_in_windows_explorer(file_path: Path | str) -> bool:
    """Highlights and selects the video file in Windows Explorer for easy drag-and-drop."""
    p = Path(file_path).resolve()
    if not p.exists():
        return False
    try:
        subprocess.Popen(f'explorer.exe /select,"{str(p)}"')
        return True
    except Exception as e:
        logger.warning(f"Could not open explorer: {e}")
        return False


def open_youtube_studio_upload(video_url: str = "") -> bool:
    """Opens YouTube Studio upload dialog in the user's default browser."""
    try:
        upload_url = "https://www.youtube.com/upload"
        webbrowser.open(upload_url)
        return True
    except Exception as e:
        logger.warning(f"Could not open browser: {e}")
        return False
