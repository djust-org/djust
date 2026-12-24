- **Command-line tools, system checks and theme generators** (from a full code review):
  - `djust_check --fix` no longer breaks a file whose last import spans several lines or sits
    inside a function, and it fixes every finding in a file rather than only the first.
  - `djust.T018` and `djust_typecheck` no longer report names bound with `as`, `{{ _("text") }}`,
    or anything inside a comment or `{% verbatim %}`.
  - `check`, `migrate` and `runserver` no longer stop on a dangling `.py` symlink (such as an Emacs
    lock file) or an unreadable file, and the scanners stay out of nested `node_modules`, `.venv`,
    `tests` and `migrations`.
  - `djust.C004` and `djust.A106` accept an app installed by its AppConfig path.
  - `djust deploy-dir` exits with status 1 when the deployment failed, was cancelled or timed out.
    It also uploads files committed under a directory named `logs`, `media`, `build` or `dist`, and
    lists the directories it leaves out.
  - `djust_doctor` reports a missing template directory given as a `Path` instead of crashing, and
    `djust_setup_css tailwind` works with the npx command.
  - `djust_theme tailwind-config` writes valid JavaScript, `shadcn-import` reads `oklch()`, `hsl()`
    and hex colours and `px` radii (and refuses what it can't read), and `create-package` generates
    a package that registers its theme.
