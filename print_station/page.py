"""Yori's page, shared by the LAN station ("home") and the away-from-home server ("away").

ui/index.html marks what belongs to one of them: <!--home-->...<!--/home--> and <!--away-->...<!--/away-->.
The other server's parts are removed before sending, so the away page never carries printer controls.
"""
import os
import re

UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
SHARED = {"yori.css", "yori.js", "frame.svg"}


def render(view, configured=True):
    with open(os.path.join(UI, "index.html"), encoding="utf-8") as f:
        html = f.read()
    html = re.sub(r"<!--(home|away)-->(.*?)<!--/\1-->", lambda m: m[2] if m[1] == view else "", html, flags=re.S)
    version = max(int(os.path.getmtime(os.path.join(UI, name))) for name in os.listdir(UI))
    if not configured:
        html = html.replace('data-tab="settings">Settings', 'data-tab="settings">Set up printer', 1)
    return html.replace("{{v}}", str(version)).replace("{{class}}", view + ("" if configured else " needs-setup"))


def asset(view, name):
    """Folder to serve ui/<name> from, or None if this server doesn't offer it."""
    return UI if name in SHARED | {view + ".js"} else None
