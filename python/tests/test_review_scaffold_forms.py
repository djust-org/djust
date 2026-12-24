"""The two project generators save what their forms post (UI-23, UI-24).

Each test writes a real project or app, migrates it, and posts to the generated view.
"""

import json
import os
import subprocess
import sys

from djust.scaffolding import generator

SCHEMA = {
    "models": [
        {"name": "Author", "fields": [{"name": "name", "type": "string"}]},
        {
            "name": "Book",
            "fields": [
                {"name": "title", "type": "string"},
                {"name": "notes", "type": "text"},
                {"name": "pages", "type": "integer"},
                {"name": "copies", "type": "integer", "default": 3},
                {"name": "price", "type": "decimal"},
                {"name": "rating", "type": "float"},
                {"name": "in_print", "type": "boolean", "default": True},
                {"name": "released", "type": "date"},
                {"name": "seen", "type": "datetime", "null": True},
                {"name": "contact", "type": "email", "blank": True},
                {"name": "code", "type": "slug"},
                {"name": "author", "type": "foreignkey", "related_model": "Author"},
            ],
        },
    ]
}

HEAD = """
import json, os, re, django
os.environ["DJANGO_SETTINGS_MODULE"] = "child.settings"
django.setup()
from django.conf import settings
settings.ALLOWED_HOSTS = ["*"]
from django.core.management import call_command
call_command("migrate", run_syncdb=True, verbosity=0)
from djust.testing import LiveViewTestClient
"""

SCHEMA_PROBE = (
    HEAD
    + """
from child import models, views
out = {}
view = next(
    v for k, v in vars(views).items() if k.startswith("Book") and hasattr(v, "create")
)
author = models.Author.objects.create(name="Ann")
client = LiveViewTestClient(view)
client.mount()
out["inputs"] = re.findall(r'<input[^>]*? name="(\\w+)"', client.render())
post = dict(
    title="T", notes="", pages="12", copies="3", price="9.50", rating="4.5", in_print="",
    released="2026-01-02", seen="", contact="", code="t-1", author=str(author.pk),
)
bad = client.send_event("create", **dict(post, pages="", released=""))
out["bad_ok"] = bad["success"]
out["bad_rows"] = models.Book.objects.count()
out["errors"] = client.render().count('role="alert"')
good = client.send_event("create", **post)
out["good_ok"] = good["success"]
out["errors_after"] = client.render().count('role="alert"')
out["row"] = list(models.Book.objects.values_list(
    "title", "pages", "in_print", "released", "seen", "author_id"))
print("PROBE_JSON", json.dumps(out, default=str))
"""
)

GEN_LIVE_PROBE = (
    HEAD
    + """
from blog import models, views
out = {}
view = next(v for k, v in vars(views).items() if hasattr(v, "create") and k.endswith("View"))
tag = models.Tag.objects.create(name="x")
client = LiveViewTestClient(view)
client.mount()
post = dict(title="T", body="b", due="2026-01-02", count="4", done="1", tag=str(tag.pk))
assert client.send_event("create", **post)["success"]
row = models.Post.objects.get()
out["created"] = [row.title, row.body, row.due, row.count, row.done, row.tag_id]
client.send_event("show", item_id=row.pk)
out["inputs"] = sorted(set(re.findall(r'<(?:input|textarea)[^>]*? name="(\\w+)"', client.render())))
cleared = dict(post, item_id=row.pk, body="", due="", count="0", done="", tag="")
assert client.send_event("update", **cleared)["success"]
row.refresh_from_db()
out["cleared"] = [row.title, row.body, row.due, row.count, row.done, row.tag_id]
client.send_event("update", **dict(cleared, title=""))
row.refresh_from_db()
out["refused"] = [row.title, client.render().count('role="alert"')]
print("PROBE_JSON", json.dumps(out, default=str))
"""
)

BLOG_MODELS = """
from django.db import models


class Tag(models.Model):
    name = models.CharField(max_length=20)


class Post(models.Model):
    title = models.CharField(max_length=200)
    body = models.TextField(blank=True)
    due = models.DateField(null=True, blank=True)
    count = models.IntegerField(default=0)
    done = models.BooleanField(default=False)
    tag = models.ForeignKey(Tag, null=True, blank=True, on_delete=models.CASCADE)
    made = models.DateTimeField(auto_now_add=True)
"""


def _run(project, *args):
    env = dict(os.environ, DJANGO_SETTINGS_MODULE="child.settings")
    env["PYTHONPATH"] = os.pathsep.join([str(project), env.get("PYTHONPATH", "")])
    done = subprocess.run(
        [sys.executable, *args], cwd=project, env=env, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


def _probe(project, code):
    for line in _run(project, "-c", code).splitlines():
        if line.startswith("PROBE_JSON"):
            return json.loads(line.split(" ", 1)[1])
    raise AssertionError("no PROBE_JSON line")


def test_schema_project_creates_a_row_with_every_field_type(tmp_path):
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps(SCHEMA))
    project = generator.generate_project(
        "child", target_dir=str(tmp_path), auto_setup=False, from_schema=str(schema)
    )
    _run(project, "manage.py", "makemigrations", "child")
    out = _probe(project, SCHEMA_PROBE)

    assert set(out["inputs"]) >= {f["name"] for f in SCHEMA["models"][1]["fields"]}
    assert out["bad_ok"] and out["bad_rows"] == 0 and out["errors"] == 2
    assert out["good_ok"] and out["errors_after"] == 0
    assert out["row"] == [["T", 12, False, "2026-01-02", None, 1]]


def test_gen_live_update_can_clear_fields(tmp_path):
    project = generator.generate_project("child", target_dir=str(tmp_path), auto_setup=False)
    settings = project / "child" / "settings.py"
    settings.write_text(settings.read_text() + '\nINSTALLED_APPS = [*INSTALLED_APPS, "blog"]\n')
    blog = project / "blog"
    blog.mkdir()
    (blog / "__init__.py").write_text("")
    (blog / "models.py").write_text(BLOG_MODELS)
    # The generated page extends the base template the app already has.
    base = blog / "templates" / "blog" / "base.html"
    base.parent.mkdir(parents=True)
    base.write_text("{% block content %}{% endblock %}")
    _run(
        project, "manage.py", "djust_gen_live", "blog", "Post", "title:string", "body:text",
        "due:date", "count:integer", "done:boolean", "tag:fk:Tag", "made:datetime", "--force",
    )  # fmt: skip
    _run(project, "manage.py", "makemigrations", "blog")
    out = _probe(project, GEN_LIVE_PROBE)

    assert out["created"] == ["T", "b", "2026-01-02", 4, True, 1]
    assert {"title", "body", "due", "count", "done", "tag"} <= set(out["inputs"])
    assert out["cleared"] == ["T", "", None, 0, False, None]
    assert out["refused"] == ["T", 1]
