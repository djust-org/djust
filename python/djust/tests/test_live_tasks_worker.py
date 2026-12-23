"""Live tasks with a real queue and a real worker process (django-tasks-db).

A page in one process starts two tasks; ``manage.py db_worker`` runs them in
another. The page sees the first one's progress, cancels it mid-run and gets
the second one's result. The database is all the two processes share.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import djust

pytest.importorskip("django_tasks_db")

SETTINGS = """
from pathlib import Path
SECRET_KEY = "x" * 50
INSTALLED_APPS = [
    "django.contrib.contenttypes", "django.contrib.auth", "djust", "django_tasks_db",
]
DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": Path(__file__).parent / "db.sqlite3",
    "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"},
}}
TASKS = {"default": {"BACKEND": "django_tasks_db.DatabaseBackend"}}
USE_TZ = True
ASGI_APPLICATION = "none.application"
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
"""

JOBS = """
import time
from djust.live_tasks import live_task

@live_task
def endless(run):
    for n in range(1, 3000):
        run.progress(n, 3000)
        time.sleep(0.02)

@live_task
def add(run, a, b):
    return a + b
"""

PAGE = """
import json, subprocess, sys, time
import django
django.setup()
from types import SimpleNamespace
from django.core.management import call_command
from djust import LiveView
from djust.live_tasks import LiveTaskMixin
import jobs

class Page(LiveTaskMixin, LiveView):
    template = "<div></div>"

def page():
    view = Page()
    view.request = SimpleNamespace(
        path="/", user=None, session=SimpleNamespace(session_key="s"))
    return view

def wait_for(what):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        tasks = page().live_tasks  # a fresh page each time, as after a reload
        if what(tasks):
            return tasks
        time.sleep(0.05)
    raise SystemExit("timed out: %r" % (page().live_tasks,))

call_command("migrate", verbosity=0)
page().start_task(jobs.endless)
page().start_task(jobs.add, 2, b=3)
worker = subprocess.Popen(
    [sys.executable, "-m", "django", "db_worker", "--batch", "--no-startup-delay"])
try:
    running = wait_for(lambda t: t["endless"].current > 0)
    page().cancel_task("endless")
    done = wait_for(lambda t: not any(x.active for x in t.values()))
    code = worker.wait(60)
finally:
    worker.kill()
print(json.dumps({
    "worker": code,
    "running": [running["endless"].status, running["add"].status],
    "done": [done["endless"].status, done["add"].status, done["add"].result],
}))
"""


def test_progress_cancel_and_result_across_processes(tmp_path):
    (tmp_path / "settings.py").write_text(SETTINGS)
    (tmp_path / "jobs.py").write_text(JOBS)
    (tmp_path / "page.py").write_text(PAGE)
    source = Path(djust.__file__).parents[1]
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "settings",
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(source)]),
    }
    done = subprocess.run(
        [sys.executable, "page.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == {
        "worker": 0,
        "running": ["running", "queued"],
        "done": ["cancelled", "succeeded", 5],
    }
