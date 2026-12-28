"""
dashboard.py - Management Dashboard for ShortsUploader

Provides an interactive console dashboard and an optional local Web UI to manage:
- Pending, approved, server-side scheduled, and published YouTube Shorts.
- Single-session batch analysis with Gemini.
- Individual or bulk approvals.
- YouTube Data API v3 native status.publishAt scheduling timeline.
- Duplicate prevention logs and channel synchronization.
"""

import argparse
import http.server
import json
import os
import socketserver
import sys
import threading
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from database import (
    approve_all_queue_items,
    approve_queue_item,
    get_connection,
    list_queue,
    list_uploads,
    sync_published_state,
)
from logger import IST, logger
from scheduler import get_now_ist, utc_to_ist_str
from youtube_auth import get_authorized_channel, get_youtube_client

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_PENDING_DIR = Path(r"D:\YouTube\Pending")
DEFAULT_UPLOADED_DIR = Path(r"D:\YouTube\Uploaded")
DEFAULT_FAILED_DIR = Path(r"D:\YouTube\Failed")


def get_dashboard_data() -> Dict[str, Any]:
    """Aggregates all stats, queue items, and scheduled uploads."""
    sync_published_state()

    # Channel Info
    channel_info = {"channel_title": "Authorized Account", "channel_id": "Loading..."}
    try:
        yt = get_youtube_client()
        channel_info = get_authorized_channel(yt)
    except Exception as e:
        channel_info["channel_title"] = "OAuth Token Available"
        channel_info["channel_id"] = str(e)

    # Queue and upload items
    queued = list_queue()
    uploads = list_uploads()

    # Status counts
    counts = {
        "pending": sum(1 for q in queued if q["status"] == "pending"),
        "metadata_ready": sum(1 for q in queued if q["status"] == "metadata_ready"),
        "approved": sum(1 for q in queued if q["status"] == "approved"),
        "uploading": sum(1 for q in queued if q["status"] == "uploading"),
        "scheduled": sum(1 for u in uploads if u.get("status") == "scheduled"),
        "uploaded": sum(1 for u in uploads if u.get("status") == "uploaded"),
        "published": sum(1 for u in uploads if u.get("status") == "published"),
        "failed": sum(1 for q in queued if q["status"] == "failed"),
    }

    # Folder file counts
    folder_stats = {
        "pending": len(list(DEFAULT_PENDING_DIR.glob("*.mp4"))),
        "uploaded": len(list(DEFAULT_UPLOADED_DIR.glob("*.mp4"))),
        "failed": len(list(DEFAULT_FAILED_DIR.glob("*.mp4"))),
    }

    return {
        "now_ist": get_now_ist().strftime("%Y-%m-%d %H:%M:%S IST"),
        "channel": channel_info,
        "counts": counts,
        "folder_stats": folder_stats,
        "queue": queued,
        "uploads": uploads,
    }


def render_cli_dashboard():
    """Renders the management dashboard in terminal."""
    data = get_dashboard_data()
    now_ist = data["now_ist"]
    channel = data["channel"]
    counts = data["counts"]
    folders = data["folder_stats"]

    print("\n" + "=" * 75)
    print("      🚀 SHORTSUPLOADER - YOUTUBE MANAGEMENT DASHBOARD 🚀")
    print(f"      Current Time: {now_ist}")
    print("=" * 75)
    print(f"  Channel:    {channel.get('channel_title')} ({channel.get('channel_id')})")
    print("-" * 75)
    print("  📁 FOLDERS:")
    print(f"     Pending:  {folders['pending']} files (in {DEFAULT_PENDING_DIR})")
    print(f"     Uploaded: {folders['uploaded']} files (in {DEFAULT_UPLOADED_DIR})")
    print(f"     Failed:   {folders['failed']} files (in {DEFAULT_FAILED_DIR})")
    print("-" * 75)
    print("  📊 LIFECYCLE STATUS BREAKDOWN:")
    print(f"     🟡 Ready for Review:        {counts['metadata_ready']} clip(s)")
    print(f"     🟢 Approved (Ready to Send):{counts['approved']} clip(s)")
    print(f"     ☁️ Scheduled on YouTube:   {counts['scheduled']} clip(s)  [Server-Side publishAt]")
    print(f"     ✅ Live / Published:        {counts['published']} clip(s)")
    print(f"     🔒 Uploaded (Private):      {counts['uploaded']} clip(s)")
    print(f"     ❌ Failed Retries:          {counts['failed']} clip(s)")
    print("=" * 75)

    # Display Active Server-Side Scheduled Uploads
    scheduled_clips = [u for u in data["uploads"] if u.get("status") == "scheduled"]
    if scheduled_clips:
        print("\n  ☁️ YOUTUBE SERVER-SIDE SCHEDULE TIMELINE (Auto-Releases when PC is off):")
        print("  " + "-" * 71)
        for s in scheduled_clips:
            pub_ist = utc_to_ist_str(s.get("publish_at", ""))
            print(f"  • {s['file_name']}")
            print(f"      Title:        {s.get('title')}")
            print(f"      Release IST:  {pub_ist}")
            print(f"      PublishAt:    {s.get('publish_at')}")
            print(f"      Watch URL:    https://youtu.be/{s['video_id']}")
        print("  " + "-" * 71)

    # Display Ready for Review clips
    review_clips = [q for q in data["queue"] if q["status"] in ("metadata_ready", "approved")]
    if review_clips:
        print("\n  📋 QUEUED CLIPS REQUIRING APPROVAL OR SCHEDULED:")
        print("  " + "-" * 71)
        for q in review_clips:
            status_icon = "🟢 APPROVED" if q["status"] == "approved" else "🟡 AWAITING APPROVAL"
            print(f"  [{q['id']}] {q['file_name']}  ({status_icon})")
            print(f"      Title:         {q.get('title')}")
            print(f"      Proposed Slot: {q.get('scheduled_time')} (UTC: {q.get('publish_at')})")
            if q.get("hashtags"):
                print(f"      Hashtags:      {' '.join(json.loads(q['hashtags']))}")
        print("  " + "-" * 71)

    print("\n  QUICK COMMANDS:")
    print("  1. Prepare pending clips:   python batch_scheduler.py --prepare")
    print("  2. Bulk approve all clips:  python batch_scheduler.py --approve-all")
    print("  3. Test dry-run upload:     python batch_scheduler.py --upload")
    print("  4. Execute live uploads:    python batch_scheduler.py --upload --live")
    print("  5. Sync published status:   python batch_scheduler.py --sync")
    print("=" * 75 + "\n")


def generate_html_dashboard() -> str:
    """Generates a modern, clean HTML dashboard string."""
    data = get_dashboard_data()
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>ShortsUploader Management Dashboard</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    :root {{
      --bg: #0f172a;
      --card-bg: #1e293b;
      --border: #334155;
      --text: #f8fafc;
      --text-muted: #94a3b8;
      --accent: #38bdf8;
      --success: #22c55e;
      --warning: #f59e0b;
      --danger: #ef4444;
    }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      margin: 0;
      padding: 24px;
    }}
    .container {{
      max-width: 1100px;
      margin: 0 auto;
    }}
    header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 20px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 24px;
    }}
    h1 {{ margin: 0; font-size: 24px; color: var(--accent); }}
    .time {{ color: var(--text-muted); font-size: 14px; }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 16px;
      margin-bottom: 24px;
    }}
    .card {{
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px;
    }}
    .card h3 {{ margin: 0 0 8px 0; font-size: 13px; color: var(--text-muted); text-transform: uppercase; }}
    .card .value {{ font-size: 28px; font-weight: bold; color: var(--text); }}
    .card.accent .value {{ color: var(--accent); }}
    .card.success .value {{ color: var(--success); }}
    .card.warning .value {{ color: var(--warning); }}
    .section {{
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 20px;
      margin-bottom: 24px;
    }}
    .section h2 {{ margin-top: 0; font-size: 18px; border-bottom: 1px solid var(--border); padding-bottom: 10px; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 14px; }}
    th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); }}
    th {{ color: var(--text-muted); font-size: 12px; text-transform: uppercase; }}
    .badge {{
      display: inline-block;
      padding: 3px 8px;
      border-radius: 4px;
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
    }}
    .badge-approved {{ background: rgba(34, 197, 94, 0.2); color: var(--success); }}
    .badge-ready {{ background: rgba(245, 158, 11, 0.2); color: var(--warning); }}
    .badge-scheduled {{ background: rgba(56, 189, 248, 0.2); color: var(--accent); }}
    .badge-published {{ background: rgba(34, 197, 94, 0.3); color: #86efac; }}
    code {{ background: #090d16; padding: 2px 6px; border-radius: 4px; font-family: monospace; font-size: 12px; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>ShortsUploader Dashboard</h1>
        <div class="time">Authorized Channel: <strong>{data['channel'].get('channel_title')}</strong> ({data['channel'].get('channel_id')})</div>
      </div>
      <div class="time">{data['now_ist']}</div>
    </header>

    <div class="grid">
      <div class="card warning">
        <h3>Awaiting Approval</h3>
        <div class="value">{data['counts']['metadata_ready']}</div>
      </div>
      <div class="card success">
        <h3>Approved for Upload</h3>
        <div class="value">{data['counts']['approved']}</div>
      </div>
      <div class="card accent">
        <h3>Server-Side Scheduled</h3>
        <div class="value">{data['counts']['scheduled']}</div>
      </div>
      <div class="card">
        <h3>Published / Live</h3>
        <div class="value">{data['counts']['published']}</div>
      </div>
    </div>

    <div class="section">
      <h2>Server-Side Scheduled Releases (YouTube Native publishAt)</h2>
      <p style="color:var(--text-muted); font-size:13px; margin:0 0 12px 0;">
        These videos are stored on YouTube servers as private videos and will publish automatically to public at the scheduled time even if your computer is completely shut down.
      </p>
      <table>
        <thead>
          <tr>
            <th>Video Title</th>
            <th>Scheduled Release (IST)</th>
            <th>PublishAt (UTC)</th>
            <th>Video ID</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {"".join(f'''
          <tr>
            <td><strong>{u.get("title")}</strong><br><small style="color:var(--text-muted)">{u.get("file_name")}</small></td>
            <td>{utc_to_ist_str(u.get("publish_at", ""))}</td>
            <td><code>{u.get("publish_at")}</code></td>
            <td><a href="https://youtu.be/{u.get("video_id")}" target="_blank" style="color:var(--accent); text-decoration:none;">{u.get("video_id")} ↗</a></td>
            <td><span class="badge badge-scheduled">SCHEDULED</span></td>
          </tr>
          ''' for u in data["uploads"] if u.get("status") == "scheduled") or '<tr><td colspan="5" style="text-align:center; color:var(--text-muted);">No videos currently scheduled on YouTube.</td></tr>'}
        </tbody>
      </table>
    </div>

    <div class="section">
      <h2>Batch Preparation & Queue Pipeline</h2>
      <table>
        <thead>
          <tr>
            <th>Clip File</th>
            <th>Title & Metadata</th>
            <th>Scheduled Slot (IST)</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {"".join(f'''
          <tr>
            <td><code>{q.get("file_name")}</code></td>
            <td><strong>{q.get("title") or "Pending Gemini Analysis"}</strong></td>
            <td>{q.get("scheduled_time") or "Pending Slot"}</td>
            <td><span class="badge badge-{'approved' if q.get('status') == 'approved' else 'ready'}">{q.get('status')}</span></td>
          </tr>
          ''' for q in data["queue"]) or '<tr><td colspan="4" style="text-align:center; color:var(--text-muted);">Queue is empty. Place clips in D:\\YouTube\\Pending and run batch_scheduler.py --prepare.</td></tr>'}
        </tbody>
      </table>
    </div>
  </div>
</body>
</html>
"""


class DashboardHTTPHandler(http.server.BaseHTTPRequestHandler):
    """Serves the dashboard HTML and simple JSON API."""

    def do_GET(self):
        if self.path in ("/", "/dashboard"):
            html_content = generate_html_dashboard().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_content)))
            self.end_headers()
            self.wfile.write(html_content)
        elif self.path == "/api/data":
            data = get_dashboard_data()
            json_bytes = json.dumps(data, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(json_bytes)))
            self.end_headers()
            self.wfile.write(json_bytes)
        else:
            self.send_response(404)
            self.end_headers()


def start_web_server(port: int = 8080):
    """Starts the lightweight web dashboard server."""
    with socketserver.TCPServer(("127.0.0.1", port), DashboardHTTPHandler) as httpd:
        print(f"\n[DASHBOARD WEB SERVER ACTIVE]")
        print(f"Open in your browser: http://127.0.0.1:{port}/")
        print("Press Ctrl+C to stop the dashboard server.\n")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nDashboard server stopped.")


def main():
    parser = argparse.ArgumentParser(description="ShortsUploader Management Dashboard")
    parser.add_argument("--web", action="store_true", help="Start local web dashboard server (http://127.0.0.1:8080)")
    parser.add_argument("--port", type=int, default=8080, help="Web dashboard server port (default: 8080)")
    args = parser.parse_args()

    if args.web:
        start_web_server(port=args.port)
    else:
        render_cli_dashboard()


if __name__ == "__main__":
    main()
