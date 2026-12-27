#!/usr/bin/env python3
"""
set-railway-secrets.py — sign in to Railway, feed Inside Invoice credentials,
deploy the backend, generate its domain and verify the app is healthy.

Standalone. Python 3 stdlib only (no pip installs). Flow:

  1. Sign in        — asks for your Railway email + API token, hits the API to
                      verify the token works (cross-checks the email when the
                      token type allows it) and only then proceeds.
  2. GitHub repo    — asks which project to deploy; default is
                      https://github.com/insideinvoice/backend.git
  3. Rotate?        — optionally walks EVERY credential, shows the current
                      value, Enter keeps it / typing replaces it; for the DB
                      trio you can paste the FULL Neon connection string
                      once (postgresql://...) and DB_URL, DB_USERNAME and
                      DB_PASSWORD are all derived from it. The updated
                      values are saved back to railway-creds.env.
  4. Target         — finds the Railway service already connected to that repo,
                      or creates a new project + service for it.
  5. Variables      — upserts all credentials onto the service.
  6. Deploy         — triggers a deployment and polls until it is live.
  7. Domain         — generates a public domain if the service has none.
  8. Health check   — hits https://<domain>/api/heartbeat until the app
                      answers 200 {"status":"UP"}.
  9. Frontend sync  — points the UI repo's .env.production
                      (VITE_API_BASE_URL) at that domain, commits and
                      pushes; Netlify rebuilds the site automatically.

Usage:
  python3 set-railway-secrets.py                 # full interactive run
  python3 set-railway-secrets.py --dry-run       # show the plan, change nothing
  python3 set-railway-secrets.py --no-deploy     # set variables only
  python3 set-railway-secrets.py --yes           # skip confirmations
  python3 set-railway-secrets.py --file PATH     # use a different creds file
  python3 set-railway-secrets.py --skip-frontend # don't touch the UI repo
  python3 set-railway-secrets.py --frontend-repo URL  # other UI repo
  RAILWAY_TOKEN=... python3 set-railway-secrets.py   # skip sign-in prompts

Exit codes: 0 = success, 1 = Railway/API failure, 2 = config/validation error.
"""

import argparse
import getpass
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://backboard.railway.com/graphql/v2"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CREDS_FILE = os.path.join(HERE, "railway-creds.env")
DEFAULT_REPO_URL = "https://github.com/insideinvoice/backend.git"
APP_PORT = 8080  # Dockerfile EXPOSEs 8080; Spring default
HEALTH_PATH = "/api/heartbeat"  # HealthController -> 200 {"status":"UP"}
USER_AGENT = "inside-invoice-deploy/2.0"
# The UI reads its API base URL from the COMMITTED .env.production
# (src/config/api.js -> import.meta.env.VITE_API_BASE_URL) and Netlify
# rebuilds on every push, so updating that one line is the whole handoff.
DEFAULT_FRONTEND_REPO = "https://github.com/insideinvoice/ui.git"
FRONTEND_ENV_FILE = ".env.production"
FRONTEND_URL_KEY = "VITE_API_BASE_URL"


def _build_ssl_context():
    """Locate a working CA bundle.

    python.org Pythons on macOS ship WITHOUT a CA bundle, so urllib fails with
    'SSL: CERTIFICATE_VERIFY_FAILED'. Walk known bundle locations instead of
    assuming Python's own defaults work.
    """
    candidates = []
    try:
        import certifi  # pip-installed, preferred when present
        candidates.append(certifi.where())
    except ImportError:
        pass
    candidates += [
        "/etc/ssl/cert.pem",                     # macOS system trust bundle
        "/etc/ssl/certs/ca-certificates.crt",    # Debian / Ubuntu
        "/etc/pki/tls/certs/ca-bundle.crt",      # RHEL / Fedora / Amazon Linux
        "/opt/homebrew/etc/openssl@3/cert.pem",  # Homebrew (Apple Silicon)
        "/usr/local/etc/openssl/cert.pem",       # Homebrew (Intel) / old pythons
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.path.getsize(path) > 0:
            try:
                return ssl.create_default_context(cafile=path), path
            except (OSError, ssl.SSLError, ValueError):
                continue
    # Last resort: whatever Python's own defaults say (works on most Linux).
    return ssl.create_default_context(), None


SSL_CONTEXT, CA_SOURCE = _build_ssl_context()

# Every variable the sanitized application.yml / application-prod.yaml resolve.
REQUIRED_KEYS = [
    "DB_URL",
    "DB_USERNAME",
    "DB_PASSWORD",
    "JWT_SECRET",
    "RESEND_API_KEY",
    "GOOGLE_DRIVE_ROOT_FOLDER_ID",
    "GOOGLE_DRIVE_CLIENT_ID",
    "GOOGLE_DRIVE_CLIENT_SECRET",
    "GOOGLE_DRIVE_REFRESH_TOKEN",
    "BACKUP_ENCRYPTION_KEY",
]

PLACEHOLDER_RE = re.compile(r"change[-_]?me|your[-_]|placeholder|xxxxx|<.*>|\.\.\.$", re.I)
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# The DB trio can be derived from ONE pasted Neon connection string
# (postgresql://user:pass@host/db?...) instead of asked key by key.
DB_KEYS = ("DB_URL", "DB_USERNAME", "DB_PASSWORD")
# pgjdbc tuning the app relies on. Appended when deriving DB_URL from a
# pasted snippet so the derived value never drops them.
DB_URL_EXTRA_PARAMS = "socketTimeout=30&connectTimeout=10&tcpKeepAlive=true"

TERMINAL_OK = {"SUCCESS"}
TERMINAL_WARN = {"SUPERSEDED", "REMOVED"}
TERMINAL_BAD = {"FAILED", "CRASHED"}
IN_PROGRESS = {"", "QUEUED", "INITIALIZING", "BUILDING", "DEPLOYING", "PAUSED"}

# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #

IS_TTY = sys.stdout.isatty()


def _c(code, text):
    return f"\033[{code}m{text}\033[0m" if IS_TTY else text


def info(msg):
    print(f"  {msg}")


def step(msg):
    print(f"\n{_c('1;36', '==>')} {msg}")


def ok(msg):
    print(f"  {_c('32', 'OK')}   {msg}")


def warn(msg):
    print(f"  {_c('33', 'WARN')} {msg}")


def die(msg, code=2):
    print(f"\n{_c('31', 'ERROR:')} {msg}", file=sys.stderr)
    sys.exit(code)


# --------------------------------------------------------------------------- #
# GraphQL
# --------------------------------------------------------------------------- #

class RailwayClient:
    def __init__(self, token):
        self.token = token

    def gql(self, query, variables=None, retries=2, fatal=True):
        """Execute a GraphQL query. Returns the parsed JSON body.

        fatal=False -> return None instead of exiting (used by probes that
        are EXPECTED to fail, e.g. `me` on a workspace token).
        """
        payload = json.dumps({"query": query, "variables": variables or {}}).encode()
        last_err = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(
                API_URL,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": USER_AGENT,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30, context=SSL_CONTEXT) as resp:
                    body = json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    wait = int(e.headers.get("Retry-After") or 60)
                    warn(f"Railway rate limit hit — waiting {wait}s and retrying...")
                    time.sleep(wait)
                    last_err = "rate limited"
                    continue
                if e.code in (401, 403):
                    if fatal:
                        die("Railway rejected the token (HTTP "
                            f"{e.code}). Check it at https://railway.com/account/tokens", 1)
                    return None
                last_err = f"HTTP {e.code}"
                time.sleep(2)
                continue
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = str(e)
                time.sleep(2)
                continue

            # GraphQL-level errors (always inspect `errors`, even on HTTP 200)
            if body.get("errors"):
                msgs = "; ".join(
                    err.get("message", "unknown error") for err in body["errors"]
                )
                if "Not Authorized" in msgs or "Unauthorized" in msgs:
                    if fatal:
                        die("Railway says the token is not authorized for this query. "
                            "Use an account or workspace token from "
                            "https://railway.com/account/tokens", 1)
                    return None
                last_err = msgs
                # Validation errors won't fix themselves — don't retry.
                if any(err.get("extensions", {}).get("code") ==
                       "GRAPHQL_VALIDATION_FAILED" for err in body["errors"]):
                    if fatal:
                        die(f"Railway API rejected the query: {msgs}", 1)
                    return None
                time.sleep(2)
                continue
            return body
        if fatal:
            die(f"Railway API request failed: {last_err}", 1)
        return None

    # -- auth probes --------------------------------------------------------- #

    def probe_token(self):
        """Validate the token. Returns the workspace list, or None if rejected."""
        body = self.gql(
            "query { apiToken { workspaces { id name } } }",
            retries=1, fatal=False,
        )
        if body is None:
            return None
        data = (body.get("data") or {}).get("apiToken") or {}
        return data.get("workspaces") or []

    def me_email(self):
        """Account tokens expose `me { email }`; workspace tokens do not."""
        body = self.gql("query { me { email } }", retries=0, fatal=False)
        if body is None:
            return None
        return ((body.get("data") or {}).get("me") or {}).get("email")

    # -- reads --------------------------------------------------------------- #

    def project_details(self, project_id):
        body = self.gql(
            """
            query ($id: String!) {
              project(id: $id) {
                id name
                services { edges { node { id name } } }
                environments { edges { node { id name } } }
              }
            }
            """,
            {"id": project_id},
        )
        project = (body.get("data") or {}).get("project")
        if not project:
            die("Could not load that project (not visible to this token?).", 1)
        services = [e["node"] for e in (project.get("services") or {}).get("edges") or []]
        envs = [e["node"] for e in (project.get("environments") or {}).get("edges") or []]
        return project, services, envs

    def list_projects(self):
        body = self.gql(
            "query { projects(first: 100, includeDeleted: false) "
            "{ edges { node { id name } } } }"
        )
        edges = ((body.get("data") or {}).get("projects") or {}).get("edges") or []
        return [e["node"] for e in edges if e.get("node")]

    def service_instance(self, service_id, environment_id, fatal=True):
        body = self.gql(
            """
            query ($serviceId: String!, $environmentId: String!) {
              serviceInstance(serviceId: $serviceId, environmentId: $environmentId) {
                id environmentId
                source { repo image }
                latestDeployment { id status }
                domains { serviceDomains { domain } customDomains { domain } }
              }
            }
            """,
            {"serviceId": service_id, "environmentId": environment_id},
            fatal=fatal,
        )
        if body is None:
            return None
        return (body.get("data") or {}).get("serviceInstance")

    def find_repo_matches(self, repo):
        """Scan every project/service/environment for source.repo == repo.

        Returns (matches, services_visible). services_visible=False means the
        token could not see a SINGLE service anywhere — almost always a
        restricted-scope token, in which case an empty match list is a blind
        spot rather than proof the repo isn't deployed.
        """
        body = self.gql(
            """
            query {
              projects(first: 100, includeDeleted: false) {
                edges { node {
                  id name
                  environments { edges { node { id name } } }
                  services { edges { node { id name } } }
                } }
              }
            }
            """
        )
        projects = [e["node"] for e in
                    ((body.get("data") or {}).get("projects") or {}).get("edges") or []]
        matches = []
        services_visible = False
        for p in projects:
            envs = [e["node"] for e in (p.get("environments") or {}).get("edges") or []]
            services = [e["node"] for e in (p.get("services") or {}).get("edges") or []]
            if services:
                services_visible = True
            for s in services:
                for env in envs:
                    inst = self.service_instance(s["id"], env["id"], fatal=False)
                    if not inst:
                        continue
                    src = ((inst.get("source") or {}).get("repo") or "")
                    if _norm_repo(src) == repo:
                        matches.append({
                            "name": f"{p['name']} / {s['name']} / {env['name']}",
                            "project": {"id": p["id"], "name": p["name"]},
                            "service": {"id": s["id"], "name": s["name"]},
                            "env": {"id": env["id"], "name": env["name"]},
                            "instance": inst,
                        })
        return matches, services_visible

    # -- mutations ----------------------------------------------------------- #

    def create_project(self, name, workspace_id=None):
        input_obj = {"name": name, "defaultEnvironmentName": "production"}
        if workspace_id:
            input_obj["workspaceId"] = workspace_id
        body = self.gql(
            "mutation ($input: ProjectCreateInput!) { "
            "projectCreate(input: $input) { id name } }",
            {"input": input_obj},
        )
        project = (body.get("data") or {}).get("projectCreate")
        if not project:
            die("Railway did not return the created project.", 1)
        return project

    def create_service(self, project_id, name, environment_id, repo, variables=None):
        """Create a service from a GitHub repo. Tries with variables first (so
        the FIRST deployment already boots with credentials), falls back to
        creating without them (the upsert step right after covers it)."""
        input_obj = {
            "projectId": project_id,
            "name": name,
            "environmentId": environment_id,
            "source": {"repo": repo},
        }
        if variables:
            input_obj["variables"] = variables
        body = self.gql(
            "mutation ($input: ServiceCreateInput!) { "
            "serviceCreate(input: $input) { id name projectId } }",
            {"input": input_obj},
            fatal=False,
        )
        service = ((body or {}).get("data") or {}).get("serviceCreate") if body else None
        if service:
            return service, True
        # Fallback: no variables at create time (upserts apply them next).
        input_obj.pop("variables", None)
        body = self.gql(
            "mutation ($input: ServiceCreateInput!) { "
            "serviceCreate(input: $input) { id name projectId } }",
            {"input": input_obj},
        )
        service = (body.get("data") or {}).get("serviceCreate")
        if not service:
            die("Railway did not return the created service. If this is a new "
                "repo, make sure the Railway GitHub app is installed on it "
                "(https://railway.com/account/tokens / GitHub settings).", 1)
        return service, False

    def create_domain(self, environment_id, service_id):
        body = self.gql(
            "mutation ($input: ServiceDomainCreateInput!) { "
            "serviceDomainCreate(input: $input) { id domain } }",
            {"input": {
                "environmentId": environment_id,
                "serviceId": service_id,
                "targetPort": APP_PORT,
            }},
        )
        dom = (body.get("data") or {}).get("serviceDomainCreate")
        if not dom or not dom.get("domain"):
            die("Railway did not return a domain. Check Settings → Networking "
                "in the dashboard.", 1)
        return dom["domain"]

    def set_variable(self, project_id, service_id, env_id, name, value):
        """Upsert one variable. skipDeploys=true so N vars = 0 extra deploys."""
        body = self.gql(
            """
            mutation ($input: VariableUpsertInput!) {
              variableUpsert(input: $input)
            }
            """,
            {"input": {
                "projectId": project_id,
                "serviceId": service_id,
                "environmentId": env_id,
                "name": name,
                "value": value,
                "skipDeploys": True,
            }},
        )
        return bool((body.get("data") or {}).get("variableUpsert"))

    def trigger_deploy(self, service_id, env_id):
        """Start a new deployment. Returns a deployment id (best effort)."""
        try:
            body = self.gql(
                """
                mutation ($serviceId: String!, $environmentId: String!) {
                  serviceInstanceDeployV2(serviceId: $serviceId, environmentId: $environmentId)
                }
                """,
                {"serviceId": service_id, "environmentId": env_id},
                retries=1,
            )
            dep_id = (body.get("data") or {}).get("serviceInstanceDeployV2")
            if dep_id:
                return dep_id
        except SystemExit:
            pass
        # Fallback: plain redeploy, then find the newest deployment.
        self.gql(
            """
            mutation ($serviceId: String!, $environmentId: String!) {
              serviceInstanceRedeploy(serviceId: $serviceId, environmentId: $environmentId)
            }
            """,
            {"serviceId": service_id, "environmentId": env_id},
        )
        body = self.gql(
            """
            query ($serviceId: String!, $environmentId: String!) {
              deployments(first: 1, input: {serviceId: $serviceId, environmentId: $environmentId}) {
                edges { node { id } }
              }
            }
            """,
            {"serviceId": service_id, "environmentId": env_id},
        )
        edges = ((body.get("data") or {}).get("deployments") or {}).get("edges") or []
        return edges[0]["node"]["id"] if edges else None

    def deployment_status(self, dep_id):
        body = self.gql(
            "query ($id: String!) { deployment(id: $id) { status } }",
            {"id": dep_id},
            retries=1,
        )
        dep = (body.get("data") or {}).get("deployment")
        return (dep or {}).get("status") or ""


# --------------------------------------------------------------------------- #
# Creds file
# --------------------------------------------------------------------------- #

def _norm_repo(repo):
    """Normalize a repo reference to lowercase 'owner/name'."""
    repo = (repo or "").strip().lower().rstrip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    return repo


def load_creds_file(path):
    if not os.path.isfile(path):
        example = path + ".example" if not path.endswith(".env") else DEFAULT_CREDS_FILE + ".example"
        die(
            f"Creds file not found: {path}\n"
            f"  Create it from the template:\n"
            f"    cp {os.path.relpath(example, os.getcwd()) if os.path.isfile(example) else 'railway-creds.env.example'} railway-creds.env\n"
            f"  then fill in your rotated credentials."
        )
    values, seen = {}, {}
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                die(f"{path}:{lineno}: expected KEY=VALUE, got: {line!r}")
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key in values:
                die(f"{path}:{lineno}: duplicate key {key} (first seen at line {seen[key]})")
            values[key] = val
            seen[key] = lineno
    return values


def collect_creds_issues(values):
    """Return a list of validation problems (empty = all good).

    Each message carries a "where to get it" hint so a forgotten credential
    can be recovered without digging through docs.
    """
    hints = {
        "DB_URL": "get it from https://console.neon.tech (Connection details) "
                  "— or paste the full postgresql:// snippet when the script asks",
        "DB_USERNAME": "get it from https://console.neon.tech (Connection details) "
                       "— or paste the full postgresql:// snippet when the script asks",
        "DB_PASSWORD": "get it from https://console.neon.tech (reset it there if "
                       "forgotten) — or paste the full postgresql:// snippet when "
                       "the script asks",
        "JWT_SECRET": "generate locally: openssl rand -base64 48",
        "RESEND_API_KEY": "get it from https://resend.com/api-keys",
        "GOOGLE_DRIVE_ROOT_FOLDER_ID": "last part of the Drive folder URL: "
                                       "drive.google.com/drive/folders/<id>",
        "GOOGLE_DRIVE_CLIENT_ID": "get it from https://console.cloud.google.com/apis/credentials",
        "GOOGLE_DRIVE_CLIENT_SECRET": "get it from https://console.cloud.google.com/apis/credentials",
        "GOOGLE_DRIVE_REFRESH_TOKEN": "from the OAuth flow — easiest via "
                                      "https://developers.google.com/oauthplayground",
        "BACKUP_ENCRYPTION_KEY": "generate locally: openssl rand -hex 32",
    }
    errors = []
    for key in REQUIRED_KEYS:
        val = values.get(key, "")
        if not val:
            errors.append(f"{key} is missing or empty — {hints[key]}")
        elif PLACEHOLDER_RE.search(val):
            errors.append(f"{key} still holds a placeholder value — {hints[key]}")

    db_url = values.get("DB_URL", "")
    if db_url and not db_url.startswith("jdbc:postgresql://"):
        errors.append("DB_URL must start with jdbc:postgresql://")

    jwt = values.get("JWT_SECRET", "")
    if jwt and not PLACEHOLDER_RE.search(jwt):
        if len(jwt) < 32:
            errors.append(
                f"JWT_SECRET is only {len(jwt)} chars — jjwt needs >= 32 or the "
                "app refuses to boot (generate: openssl rand -base64 48)"
            )

    aes = values.get("BACKUP_ENCRYPTION_KEY", "")
    if aes and not PLACEHOLDER_RE.search(aes) and not HEX64_RE.match(aes):
        errors.append(
            "BACKUP_ENCRYPTION_KEY must be exactly 64 hex chars "
            "(generate: openssl rand -hex 32)"
        )
    return errors


def _print_creds_issues(errors, path):
    print(f"\n{_c('31', 'Creds file has problems')} ({os.path.basename(path)}):")
    for e in errors:
        print(f"  {_c('31', 'x')} {e}")


def validate_creds(values, path):
    errors = collect_creds_issues(values)
    resend = values.get("RESEND_API_KEY", "")
    if resend and not PLACEHOLDER_RE.search(resend) and not resend.startswith("re_"):
        warn("RESEND_API_KEY does not start with 're_' — the app also accepts "
             "its base64 form, continuing anyway.")
    if errors:
        _print_creds_issues(errors, path)
        sys.exit(2)


def write_creds_file(path, values):
    """Rewrite KEY=VALUE lines in place, preserving comments and ordering."""
    with open(path, "r", encoding="utf-8") as fh:
        lines = fh.readlines()
    written = set()
    out = []
    for line in lines:
        stripped = line.strip()
        key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k.startswith("export "):
                k = k[7:].strip()
            if k in values:
                key = k
        if key:
            out.append(f"{key}={values[key]}\n")
            written.add(key)
        else:
            out.append(line)
    for k in REQUIRED_KEYS:
        if k not in written and k in values:
            out.append(f"{k}={values[k]}\n")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.writelines(out)
    os.replace(tmp, path)


def parse_conn_str(text):
    """Parse a Neon/libpq connection string into the DB_* triple.

    Accepts postgresql://user:pass@host[:port]/db?params — also postgres://
    and a jdbc:postgresql:// prefix. Returns a dict with whichever keys it
    could determine (DB_URL whenever the host parses, DB_USERNAME and
    DB_PASSWORD when the paste carries them), or None when the text isn't
    a connection string at all.
    """
    text = (text or "").strip().strip("'\"")
    if text.lower().startswith("jdbc:"):
        text = text[5:]
    m = re.match(
        r"^(?:postgresql|postgres)://"
        r"(?:(?P<user>[^@:/\s]*)(?::(?P<pw>[^@/\s]*))?@)?"
        r"(?P<host>[^:/\s?]+)"
        r"(?::(?P<port>\d+))?"
        r"(?:/(?P<db>[^?\s]*))?"
        r"(?:\?(?P<query>.*))?$",
        text, re.I,
    )
    if not m:
        return None
    host = m.group("host")
    if "." not in host:  # "hello", "x://y" — not a real host
        return None
    params = [p for p in (m.group("query") or "").split("&") if p]
    have = {p.split("=", 1)[0] for p in params}
    for extra in DB_URL_EXTRA_PARAMS.split("&"):
        if extra.split("=", 1)[0] not in have:
            params.append(extra)
    jdbc = f"jdbc:postgresql://{host}"
    if m.group("port"):
        jdbc += f":{m.group('port')}"
    jdbc += "/" + (m.group("db") or "neondb")
    if params:
        jdbc += "?" + "&".join(params)
    out = {"DB_URL": jdbc}
    if m.group("user"):
        out["DB_USERNAME"] = urllib.parse.unquote(m.group("user"))
    if m.group("pw") is not None:
        out["DB_PASSWORD"] = urllib.parse.unquote(m.group("pw"))
    return out


def rotate_creds(values, path):
    """Walk every credential: show current, Enter keeps, typing replaces.

    For the DB trio, pasting the FULL Neon connection string at any of the
    three keys derives all of them in one shot — no key-by-key entry.
    """
    step("Rotate credentials")
    print("  The current value is shown for each key.")
    print("  Press Enter to keep it, or type a replacement then Enter.")
    print("  DB tip: paste the FULL Neon connection string (postgresql://...)"
          "\n  at any DB_* key to set DB_URL + DB_USERNAME + DB_PASSWORD at once.")
    updated = dict(values)
    derived = set()
    for key in REQUIRED_KEYS:
        if key in derived:
            print(f"\n  {key}: set from the pasted connection string")
            continue
        current = values.get(key, "")
        print(f"\n  {key}")
        print(f"    current: {current}")
        try:
            new = input("    new    : ").strip()
        except EOFError:
            new = ""
        if not new:
            print("    -> kept")
            continue
        parsed = parse_conn_str(new) if key in DB_KEYS else None
        if parsed:
            updated.update(parsed)
            derived.update(k for k in DB_KEYS if parsed.get(k))
            shown = ", ".join(k for k in DB_KEYS if k in derived)
            print(f"    -> connection string parsed — set {shown}")
            for k in DB_KEYS:
                if k in derived and k != key:
                    print(f"       {k} = {updated.get(k, '')}")
            continue
        if key in DB_KEYS and new.lower().startswith(("postgres", "jdbc")):
            warn("That looked like a connection string but didn't parse — "
                 "set this key to a plain value instead.")
        updated[key] = new
        print("    -> updated")
    write_creds_file(path, updated)
    ok(f"Saved to {os.path.basename(path)}")
    errors = collect_creds_issues(updated)
    if errors:
        _print_creds_issues(errors, path)
        die("The new values were saved to the file but are invalid — fix them "
            "there (or re-run and rotate again) before deploying.", 2)
    return updated


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #

def ask_email():
    for _ in range(3):
        try:
            email = input("  Railway account email: ").strip()
        except EOFError:
            die("No email given.", 2)
        if EMAIL_RE.match(email):
            return email
        warn("That doesn't look like an email address.")
    die("No valid email given.", 2)


def ask_token():
    env_token = os.environ.get("RAILWAY_TOKEN", "").strip()
    if env_token:
        info("Using Railway token from $RAILWAY_TOKEN")
        return env_token
    for _ in range(3):
        try:
            token = getpass.getpass("  Railway API token (hidden): ").strip()
        except (getpass.GetPassWarning, EOFError):
            try:
                token = input("  Railway API token: ").strip()
            except EOFError:
                token = ""
        if token:
            return token
        warn("Token cannot be empty.")
    die("No Railway token given.")


def authenticate(email):
    """Ask for the token until Railway accepts it. Returns (client, workspaces)."""
    for _ in range(3):
        token = ask_token()
        client = RailwayClient(token)
        workspaces = client.probe_token()
        if workspaces is None:
            # Maybe it's an account token that rejects `apiToken` — try `me`.
            owner = client.me_email()
            if owner is None:
                warn("Railway rejected that token — try again.")
                continue
            workspaces = []
        owner = client.me_email()
        if owner:
            if email and owner.lower() != email.lower():
                warn(f"This token actually belongs to {owner}, not {email}.")
                if not confirm("Continue with this token anyway?", default_yes=True):
                    die("Aborted by user.", 2)
            else:
                ok(f"Signed in as {owner}")
        elif email:
            info("Email can't be verified for this token type "
                 "(workspace/project token) — accepted.")
        if workspaces:
            ok(f"Workspace: {', '.join(w['name'] for w in workspaces)}")
        else:
            warn("Token is valid but reports no workspaces.")
        return client, workspaces
    die("Railway kept rejecting the token.", 1)


def ask_repo():
    for _ in range(3):
        try:
            raw = input(f"  GitHub repo URL [{DEFAULT_REPO_URL}]: ").strip()
        except EOFError:
            raw = ""
        if not raw:
            raw = DEFAULT_REPO_URL
        repo = _norm_repo(parse_repo(raw))
        if repo and "/" in repo:
            ok(f"Repo: {repo}")
            return repo
        warn("Couldn't parse a GitHub repo — expected https://github.com/owner/repo")
    die("No repo given.", 2)


def parse_repo(url):
    """Accepts https://github.com/o/r(.git), git@github.com:o/r, or o/r."""
    url = (url or "").strip()
    m = re.match(r"git@github\.com[:/](?P<repo>[^/\s]+/[^/\s]+)", url)
    if m:
        return m.group("repo")
    m = re.match(r"(?:https?://(?:www\.)?github\.com/)?(?P<repo>[^/\s]+/[^/\s]+)", url)
    if m:
        return m.group("repo")
    return None


def ask_choice(items, label, name_key="name"):
    """Numbered menu; accepts a number or a (case-insensitive) name."""
    if not items:
        die(f"No {label} found for this token.")
    print(f"\n  Choose a {label}:")
    for i, item in enumerate(items, 1):
        print(f"    [{i}] {item[name_key]}")
    while True:
        try:
            raw = input(f"  {label} (number or name, q to abort): ").strip()
        except EOFError:
            die("Aborted.", 2)
        if raw.lower() in ("q", "quit", "exit"):
            die("Aborted by user.", 2)
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return items[int(raw) - 1]
        matches = [it for it in items if it[name_key].lower() == raw.lower()]
        if len(matches) == 1:
            return matches[0]
        warn("Pick a valid number or exact name from the list.")


def confirm(question, default_yes=False):
    hint = "Y/n" if default_yes else "y/N"
    try:
        ans = input(f"\n  {question} [{hint}]: ").strip().lower()
    except EOFError:
        return default_yes
    if not ans:
        return default_yes
    return ans in ("y", "yes")


# --------------------------------------------------------------------------- #
# Deploy polling + health check
# --------------------------------------------------------------------------- #

def wait_for_deploy(client, dep_id, timeout_s=600):
    print(f"\n  Deployment {dep_id} — waiting for it to go live (timeout {timeout_s}s)")
    started = time.time()
    last_status, last_beat = "", 0.0
    while True:
        elapsed = int(time.time() - started)
        if elapsed > timeout_s:
            warn(f"Gave up after {timeout_s}s — check the Railway dashboard for "
                 f"deployment {dep_id}.")
            return None
        status = client.deployment_status(dep_id).upper()
        if status != last_status:
            print(f"    [{elapsed:>4}s] {_c('1;34', status or 'UNKNOWN')}")
            last_status = status
        if status in TERMINAL_OK:
            return status
        if status in TERMINAL_BAD:
            return status
        if status in TERMINAL_WARN:
            return status
        if elapsed - last_beat >= 30:
            print(f"    [{elapsed:>4}s] still {status or 'starting'}...")
            last_beat = elapsed
        time.sleep(5)


def check_health(domain, timeout_s=300):
    """Hit /api/heartbeat until the app answers 200. Returns (ok, detail)."""
    if not domain.startswith("http"):
        domain = "https://" + domain
    url = f"{domain}{HEALTH_PATH}"
    print(f"\n  Health check: GET {url}")
    started = time.time()
    last_beat, detail = 0.0, "connecting..."
    while True:
        elapsed = int(time.time() - started)
        if elapsed > timeout_s:
            return False, detail
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT}, method="GET"
            )
            with urllib.request.urlopen(req, timeout=15, context=SSL_CONTEXT) as resp:
                body = resp.read().decode(errors="replace")[:200]
                if resp.status == 200:
                    print(f"    [{elapsed:>4}s] {_c('1;32', '200 OK')}  {body}")
                    return True, body
                detail = f"HTTP {resp.status}"
        except urllib.error.HTTPError as e:
            detail = f"HTTP {e.code}"  # 404/502 while the edge/app is not ready
        except Exception as e:  # noqa: BLE001 — connection resets are expected
            detail = str(e)[:120]
        if elapsed - last_beat >= 15:
            print(f"    [{elapsed:>4}s] waiting for the app... ({detail})")
            last_beat = elapsed
        time.sleep(5)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Frontend sync — point the UI at whatever domain we just produced
# --------------------------------------------------------------------------- #

def set_frontend_url(text, url):
    """Return text with VITE_API_BASE_URL=url (comments and order kept)."""
    replacement = f"{FRONTEND_URL_KEY}={url}"
    out, found = [], False
    for line in text.splitlines():
        if line.lstrip().startswith(FRONTEND_URL_KEY + "="):
            out.append(replacement)
            found = True
        else:
            out.append(line)
    if not found:
        if out and out[-1].strip():
            out.append("")
        out.append(replacement)
    return "\n".join(out) + "\n"


def _git(args, cwd=None):
    return subprocess.run(["git"] + args, cwd=cwd,
                          capture_output=True, text=True)


def _clone_urls(repo_url):
    """The URL as given, plus its https/ssh twin — a fresh machine usually
    has only one of credential helper / ssh key configured."""
    repo = _norm_repo(parse_repo(repo_url))
    urls = [repo_url]
    if repo:
        for alt in (f"https://github.com/{repo}.git",
                    f"git@github.com:{repo}.git"):
            if alt not in urls:
                urls.append(alt)
    return urls


def sync_frontend(api_url, repo_url, push=True):
    """Clone the UI repo, set VITE_API_BASE_URL to api_url, commit, push.

    Returns "updated" | "unchanged" | "failed". Environment problems (no
    git, clone/push rejected) become warnings, not exceptions: a healthy
    backend must never be reported as a failure just because the UI sync
    could not run.
    """
    tmp = tempfile.mkdtemp(prefix="ii-frontend-")
    try:
        clone_dir = os.path.join(tmp, "ui")
        last_err = ""
        for url in _clone_urls(repo_url):
            if os.path.isdir(clone_dir):
                shutil.rmtree(clone_dir, ignore_errors=True)
            proc = _git(["clone", "--depth", "1", url, clone_dir])
            if proc.returncode == 0:
                break
            last_err = (proc.stderr or proc.stdout or "").strip()
        else:
            tail = last_err.splitlines()[-1] if last_err else "unknown git error"
            warn(f"Could not clone the frontend repo — {tail}")
            warn(f"Frontend NOT updated. Set {FRONTEND_URL_KEY}={api_url} "
                 "in the UI repo, commit and push manually.")
            return "failed"

        env_path = os.path.join(clone_dir, FRONTEND_ENV_FILE)
        if not os.path.isfile(env_path):
            warn(f"{FRONTEND_ENV_FILE} not found in {repo_url} — "
                 "frontend NOT updated.")
            return "failed"

        with open(env_path, encoding="utf-8") as fh:
            current_text = fh.read()
        m = re.search(rf"^{re.escape(FRONTEND_URL_KEY)}=(.*)$",
                      current_text, re.M)
        current = m.group(1).strip() if m else ""
        if current == api_url:
            info(f"{FRONTEND_ENV_FILE} already points at {api_url}")
            return "unchanged"

        with open(env_path, "w", encoding="utf-8") as fh:
            fh.write(set_frontend_url(current_text, api_url))

        branch = _git(["rev-parse", "--abbrev-ref", "HEAD"],
                      cwd=clone_dir).stdout.strip()
        _git(["add", FRONTEND_ENV_FILE], cwd=clone_dir)
        msg = f"chore(api): point {FRONTEND_URL_KEY} at {api_url}"
        commit = _git(["commit", "-m", msg], cwd=clone_dir)
        if commit.returncode != 0:
            err = (commit.stderr or commit.stdout or "").strip()
            if "nothing to commit" in err:
                info(f"{FRONTEND_ENV_FILE} already correct — nothing to push.")
                return "unchanged"
            # No git identity configured (fresh machine) — retry with a
            # deterministic one so the run still completes.
            commit = _git(["-c", "user.name=Inside Invoice Deploy",
                           "-c", "user.email=deploy@insideinvoice.com",
                           "commit", "-m", msg], cwd=clone_dir)
            if commit.returncode != 0:
                err = (commit.stderr or commit.stdout or "").strip()
                tail = err.splitlines()[-1] if err else "unknown git error"
                warn(f"git commit failed — {tail}")
                warn(f"Frontend NOT updated. Set {FRONTEND_URL_KEY}={api_url} "
                     "manually and push.")
                return "failed"

        if not push:
            info("Push disabled — change is only in the temp clone.")
            return "updated"

        # Push may need a different scheme than the clone did: HTTPS clones
        # work anonymously on public repos but 403 on push, while the ssh
        # twin works when a key is configured (and vice versa).
        tried, push_err = [], ""
        for url in _clone_urls(repo_url):
            if url in tried:
                continue
            tried.append(url)
            pushed = _git(["push", url, f"HEAD:refs/heads/{branch}"],
                          cwd=clone_dir)
            if pushed.returncode == 0:
                ok(f"{FRONTEND_ENV_FILE}: {current or '(unset)'} -> {api_url}")
                info(f"Pushed to {url} ({branch}) — Netlify rebuilds "
                     "automatically.")
                return "updated"
            push_err = (pushed.stderr or pushed.stdout or "").strip()

        tail = push_err.splitlines()[-1] if push_err else "unknown git error"
        warn(f"git push failed — {tail}")
        warn(f"The commit exists only in a temp clone; set "
             f"{FRONTEND_URL_KEY}={api_url} in the UI repo and push "
             "manually.")
        return "failed"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(
        description="Sign in to Railway, feed credentials from railway-creds.env, "
                    "deploy the backend, generate its domain and health-check it."
    )
    parser.add_argument("--file", default=DEFAULT_CREDS_FILE,
                        help="path to creds file (default: railway-creds.env next to this script)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate + show the plan, change nothing")
    parser.add_argument("--yes", action="store_true",
                        help="skip confirmation prompts (and the rotation question)")
    parser.add_argument("--no-deploy", action="store_true",
                        help="set variables only — no deploy/domain/health "
                             "(a brand-new service still starts its first build)")
    parser.add_argument("--skip-frontend", action="store_true",
                        help="don't update the UI repo's .env.production "
                             "after the health check")
    parser.add_argument("--frontend-repo", default=DEFAULT_FRONTEND_REPO,
                        help="UI repo to point at the new domain "
                             "(default: insideinvoice/ui)")
    args = parser.parse_args()

    print(_c("1;35", "Inside Invoice → Railway deployer"))
    if CA_SOURCE:
        info(f"TLS CA bundle: {CA_SOURCE}")
    else:
        warn("No CA bundle found — using Python defaults. If you see "
             "'CERTIFICATE_VERIFY_FAILED', run: pip3 install certifi")

    # 1) Sign in ------------------------------------------------------------- #
    step("Railway sign-in")
    email = None
    if not os.environ.get("RAILWAY_TOKEN", "").strip():
        email = ask_email()
    client, workspaces = authenticate(email)

    # 2) GitHub repo ---------------------------------------------------------- #
    step("Which GitHub project should be deployed?")
    repo = ask_repo()

    # 3) Credentials: load + optional rotation -------------------------------- #
    step("Reading credentials file")
    values = load_creds_file(args.file)
    issues = collect_creds_issues(values)

    rotate = False
    if args.dry_run:
        if issues:
            _print_creds_issues(issues, args.file)
            sys.exit(2)
        ok(f"{os.path.basename(args.file)} — all {len(REQUIRED_KEYS)} required "
           f"variables present (values never printed)")
        info("Dry run: skipping the rotation prompt.")
    else:
        if issues:
            warn(f"{len(issues)} problem(s) in {os.path.basename(args.file)}:")
            for e in issues:
                print(f"      {_c('31', 'x')} {e}")
            info("Answer Yes below to fix them interactively, key by key.")
        if args.yes:
            info("--yes: skipping the rotation prompt.")
        else:
            rotate = confirm("Rotate any credentials now?")
        if rotate:
            values = rotate_creds(values, args.file)
        else:
            validate_creds(values, args.file)
        ok(f"{os.path.basename(args.file)} — {len(REQUIRED_KEYS)} variables ready "
           f"(values never printed)")

    # 4) Find or plan the Railway target -------------------------------------- #
    step("Looking for an existing Railway service for this repo")
    matches, services_visible = client.find_repo_matches(repo)
    target, is_new = None, False
    project_name = repo.split("/")[-1]

    if matches:
        if args.dry_run:
            target = matches[0]
            info(f"Found: {target['name']}")
        elif len(matches) == 1:
            m = matches[0]
            info(f"Found: {m['name']}")
            if args.yes or confirm("Deploy to this existing service?", default_yes=True):
                target = m
        else:
            info(f"Found {len(matches)} services built from this repo.")
            target = ask_choice(matches, "service")
    else:
        if not services_visible:
            info("Note: no services are visible in any project — if this repo "
                 "is already deployed, check that this token can see it.")
        info("No Railway service is connected to this repo yet.")

    if not target:
        step("Where should the service be created?")
        ws = None
        if len(workspaces) > 1:
            ws = ask_choice(workspaces, "workspace")
        elif workspaces:
            ws = workspaces[0]
            info(f"Workspace: {ws['name']}")

        # Offer existing projects first — recreating inside the original
        # project keeps its environment, history and settings together.
        existing = client.list_projects()
        picked = None
        if existing and not args.yes:
            print("\n  Add the service to an existing project, or create a fresh one:")
            picked = ask_choice(
                existing + [{"name": "Create a NEW project", "id": None}],
                "option",
            )
        if picked and picked.get("id"):
            _, _, envs = client.project_details(picked["id"])
            if not envs:
                die(f"Project '{picked['name']}' has no environment.", 1)
            env = envs[0] if len(envs) == 1 else ask_choice(envs, "environment")
            verb = "Would add" if args.dry_run else "Will add"
            info(f"{verb} a '{project_name}' service (from {repo}) to project "
                 f"'{picked['name']}', environment '{env['name']}'")
            target = {
                "name": f"{picked['name']} / {project_name} / {env['name']} (NEW)",
                "project": {"id": picked["id"], "name": picked["name"]},
                "service": {"id": None, "name": project_name},
                "env": {"id": env["id"], "name": env["name"]},
            }
        else:
            try:
                raw_name = input(f"  Project name [{project_name}]: ").strip()
            except EOFError:
                raw_name = ""
            new_project_name = raw_name or project_name
            verb = "Would create" if args.dry_run else "Will create"
            info(f"{verb} project '{new_project_name}' with a service "
                 f"'{new_project_name}' from {repo}")
            # Plan-only placeholders: project/service id=None tells step 6 to
            # actually create them after the confirmation. Without this the Plan
            # section below crashes on target['name'] for non-dry runs.
            target = {
                "name": f"{new_project_name} / {new_project_name} / production (NEW)",
                "project": {"id": None, "name": new_project_name},
                "service": {"id": None, "name": new_project_name},
                "env": {"id": None, "name": "production"},
            }

    # 5) Plan ----------------------------------------------------------------- #
    step("Plan")
    print(f"  Repo       : {repo}")
    print(f"  Target     : {target['name']}")
    print(f"  Variables  : {len(REQUIRED_KEYS)} to upsert")
    for k in REQUIRED_KEYS:
        v = values.get(k, "")
        print(f"    - {k:<30} ({len(v)} chars)")
    actions = ["set variables"]
    if args.no_deploy:
        actions.append("STOP before deploy (--no-deploy)")
    else:
        actions += ["deploy", "generate domain (if missing)", "health check",
                    "update frontend URL + push"]
    print(f"  Action     : {' -> '.join(actions)}")

    if args.dry_run:
        print(f"\n{_c('32', 'Dry run complete — no changes made.')}")
        return 0

    if not args.yes and not confirm("Proceed?"):
        die("Aborted by user.", 2)

    # 6) Create target if needed ---------------------------------------------- #
    if target["project"]["id"] is None:
        step("Creating the project")
        project = client.create_project(target["project"]["name"],
                                        (ws or {}).get("id"))
        ok(f"Project created: {project['name']} ({project['id']})")
        target["project"]["id"] = project["id"]
        _, _, envs = client.project_details(project["id"])
        if not envs:
            die("New project has no environment — check the Railway dashboard.", 1)
        target["env"] = {"id": envs[0]["id"], "name": envs[0]["name"]}

    proj_id = target["project"]["id"]
    env_id = target["env"]["id"]

    if target["service"]["id"] is None:
        step("Creating the service from the repo")
        service, vars_at_create = client.create_service(
            proj_id, target["service"]["name"], env_id, repo,
            {k: values[k] for k in REQUIRED_KEYS},
        )
        ok(f"Service created: {service['name']} ({service['id']})"
           + ("" if vars_at_create else " — variables will be set next"))
        target["service"]["id"] = service["id"]
        target["name"] = (f"{target['project']['name']} / {service['name']} / "
                          f"{target['env']['name']}")
        is_new = True

    svc_id = target["service"]["id"]

    # 7) Upsert variables ------------------------------------------------------ #
    step("Setting variables on the service")
    failures = []
    for key in REQUIRED_KEYS:
        try:
            success = client.set_variable(proj_id, svc_id, env_id, key, values[key])
        except SystemExit:
            failures.append(key)
            warn(f"{key}: aborted")
            break
        if success:
            ok(f"{key}")
        else:
            failures.append(key)
            warn(f"{key}: Railway returned false")
        time.sleep(0.2)  # stay well under the rate limit

    if failures:
        die(
            "NOT deploying — these variables were not applied: "
            + ", ".join(failures)
            + "\n  Fix the file/token permissions and re-run. The service keeps "
              "its previous variables.",
            1,
        )
    ok(f"All {len(REQUIRED_KEYS)} variables applied")

    if args.no_deploy:
        print(f"\n{_c('32', 'Done — variables set, deployment skipped (--no-deploy).')}")
        print("  Run without --no-deploy to deploy, generate the domain and "
              "health-check the app.")
        return 0

    # 8) Deploy ---------------------------------------------------------------- #
    step("Deploying")
    dep_id, status = None, None
    if is_new:
        inst = client.service_instance(svc_id, env_id)
        latest = (inst or {}).get("latestDeployment")
        latest_status = (latest or {}).get("status", "").upper()
        if latest and latest_status == "SUCCESS" and vars_at_create:
            dep_id, status = latest["id"], "SUCCESS"
            ok("First deployment is already live (variables were set at creation).")
        elif latest and latest_status in IN_PROGRESS and latest_status != "":
            dep_id = latest["id"]
            info(f"First deployment {dep_id[:8]} is {latest_status} — waiting...")
            status = wait_for_deploy(client, dep_id)
            if status not in TERMINAL_OK:
                info("Triggering a fresh deployment with the variables applied...")
                dep_id = client.trigger_deploy(svc_id, env_id)
                status = wait_for_deploy(client, dep_id) if dep_id else None
        else:
            dep_id = client.trigger_deploy(svc_id, env_id)
            status = wait_for_deploy(client, dep_id) if dep_id else None
    else:
        dep_id = client.trigger_deploy(svc_id, env_id)
        status = wait_for_deploy(client, dep_id) if dep_id else None

    if status in TERMINAL_BAD or status is None:
        print(f"\n{_c('31', 'FAILED')} — deployment "
              f"{dep_id or '(unknown)'} ended as {status or 'unknown'}.")
        print("  Variables ARE set; open the Railway dashboard → deployment logs.")
        return 1
    if status in TERMINAL_WARN:
        warn(f"Deployment {dep_id} was {status.lower()} — a newer one may have "
             "taken over. Continuing to the domain step.")

    # 9) Domain ---------------------------------------------------------------- #
    step("Domain")
    inst = client.service_instance(svc_id, env_id)
    dom_obj = (inst or {}).get("domains") or {}
    existing = (dom_obj.get("serviceDomains") or []) + (dom_obj.get("customDomains") or [])
    domain = existing[0].get("domain") if existing else None
    if domain:
        info(f"Already has a domain: {domain}")
    else:
        domain = client.create_domain(env_id, svc_id)
        ok(f"Generated: {domain}")

    # 10) Health check ---------------------------------------------------------- #
    healthy, detail = check_health(domain)
    if not healthy:
        print(f"\n{_c('31', 'UNHEALTHY')} — {domain} did not answer "
              f"{HEALTH_PATH} in time (last: {detail}).")
        print("  The domain and variables ARE set; check the deployment logs "
              "in the Railway dashboard.")
        return 1

    # 11) Frontend sync -------------------------------------------------------- #
    api_url = (domain if domain.startswith("http") else "https://" + domain) + "/api"
    frontend = "skipped"
    if args.skip_frontend:
        info("Skipping the frontend URL sync (--skip-frontend).")
    else:
        step("Pointing the frontend at the new backend URL")
        if args.yes or confirm("Update the frontend's .env.production and push?",
                               default_yes=True):
            frontend = sync_frontend(api_url, args.frontend_repo, push=True)
        else:
            info("Frontend left untouched.")

    # 12) Summary ---------------------------------------------------------------- #
    print(f"\n{_c('1;32', 'SUCCESS')} — everything is live.")
    print(f"  Repo      : {repo}")
    print(f"  Target    : {target['name']}")
    print(f"  Domain    : {domain if domain.startswith('http') else 'https://' + domain}")
    print(f"  Health    : 200 {detail}")
    print(f"  Variables : {len(REQUIRED_KEYS)} set from {os.path.basename(args.file)}")
    fe_line = {
        "updated":   f"pushed — {api_url}",
        "unchanged": f"already correct — {api_url}",
        "failed":    "NOT updated — see warnings above",
        "skipped":   "skipped",
    }[frontend]
    print(f"  Frontend  : {fe_line}")
    if frontend != "failed":
        print("\n  Reminder: rotate the leaked credentials, edit "
              f"{os.path.basename(args.file)}, then re-run this script.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAborted.")
        sys.exit(130)
