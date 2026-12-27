#!/usr/bin/env python3
"""
set-railway-secrets.py — feed Inside Invoice credentials to Railway and restart.

Standalone. Python 3 stdlib only (no pip installs). Flow:

  1. Reads credentials from railway-creds.env  (the file YOU edit to change creds)
  2. Asks for your Railway API token           (hidden input, or RAILWAY_TOKEN env)
  3. Lists your projects -> asks which one this app is deployed to
  4. Picks the service + environment           (auto if there is only one)
  5. Upserts EVERY variable onto that service instance
  6. Triggers a deployment and polls until it is live

Usage:
  python3 set-railway-secrets.py                 # normal run
  python3 set-railway-secrets.py --dry-run       # show the plan, change nothing
  python3 set-railway-secrets.py --no-deploy     # set variables, don't restart
  python3 set-railway-secrets.py --yes           # skip the confirmation prompt
  python3 set-railway-secrets.py --file PATH     # use a different creds file

Exit codes: 0 = success, 1 = Railway/API failure, 2 = config/validation error.
"""

import argparse
import getpass
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request

API_URL = "https://backboard.railway.com/graphql/v2"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CREDS_FILE = os.path.join(HERE, "railway-creds.env")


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

    def gql(self, query, variables=None, retries=2):
        """Execute a GraphQL query. Returns the parsed JSON body."""
        payload = json.dumps({"query": query, "variables": variables or {}}).encode()
        last_err = None
        for attempt in range(retries + 1):
            req = urllib.request.Request(
                API_URL,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.token}",
                    "User-Agent": "inside-invoice-set-secrets/1.0",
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
                    die("Railway rejected the token (HTTP "
                        f"{e.code}). Check it at https://railway.com/account/tokens", 1)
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
                    die("Railway says the token is not authorized for this query. "
                        "Use an account or workspace token from "
                        "https://railway.com/account/tokens", 1)
                last_err = msgs
                # Validation errors won't fix themselves — don't retry.
                if any(err.get("extensions", {}).get("code") ==
                       "GRAPHQL_VALIDATION_FAILED" for err in body["errors"]):
                    die(f"Railway API rejected the query: {msgs}", 1)
                time.sleep(2)
                continue
            return body
        die(f"Railway API request failed: {last_err}", 1)

    # -- queries ------------------------------------------------------------ #

    def probe_token(self):
        """Validate the token. Returns workspace list (may be empty)."""
        body = self.gql("query { apiToken { workspaces { id name } } }")
        data = (body.get("data") or {}).get("apiToken") or {}
        return data.get("workspaces") or []

    def list_projects(self):
        body = self.gql(
            "query { projects(first: 100, includeDeleted: false) "
            "{ edges { node { id name } } } }"
        )
        edges = ((body.get("data") or {}).get("projects") or {}).get("edges") or []
        return [e["node"] for e in edges if e.get("node")]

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

    # -- mutations ---------------------------------------------------------- #

    def set_variable(self, project_id, service_id, env_id, name, value):
        """Upsert one variable. skipDeploys=true so N vars = 0 deploys."""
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


def validate_creds(values, path):
    errors = []
    for key in REQUIRED_KEYS:
        val = values.get(key, "")
        if not val:
            errors.append(f"{key} is missing or empty")
        elif PLACEHOLDER_RE.search(val):
            errors.append(f"{key} still holds a placeholder value")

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

    resend = values.get("RESEND_API_KEY", "")
    if resend and not PLACEHOLDER_RE.search(resend) and not resend.startswith("re_"):
        warn("RESEND_API_KEY does not start with 're_' — the app also accepts "
             "its base64 form, continuing anyway.")

    if errors:
        print(f"\n{_c('31', 'Creds file has problems')} ({os.path.basename(path)}):")
        for e in errors:
            print(f"  {_c('31', 'x')} {e}")
        sys.exit(2)


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #

def ask_token():
    env_token = os.environ.get("RAILWAY_TOKEN", "").strip()
    if env_token:
        info("Using Railway token from $RAILWAY_TOKEN")
        return env_token
    for _ in range(3):
        try:
            token = getpass.getpass("  Railway API token (hidden): ").strip()
        except (getpass.GetPassWarning, EOFError):
            token = input("  Railway API token: ").strip()
        if token:
            return token
        warn("Token cannot be empty.")
    die("No Railway token given.")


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


def confirm(question):
    try:
        ans = input(f"\n  {question} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes")


# --------------------------------------------------------------------------- #
# Deploy polling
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


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main():
    parser = argparse.ArgumentParser(
        description="Feed credentials from railway-creds.env to the Railway "
                    "service and restart it."
    )
    parser.add_argument("--file", default=DEFAULT_CREDS_FILE,
                        help="path to creds file (default: railway-creds.env next to this script)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate + show the plan, change nothing")
    parser.add_argument("--yes", action="store_true",
                        help="skip the confirmation prompt")
    parser.add_argument("--no-deploy", action="store_true",
                        help="set variables but do not trigger a deployment")
    args = parser.parse_args()

    print(_c("1;35", "Inside Invoice → Railway credential feeder"))
    if CA_SOURCE:
        info(f"TLS CA bundle: {CA_SOURCE}")
    else:
        warn("No CA bundle found — using Python defaults. If you see "
             "'CERTIFICATE_VERIFY_FAILED', run: pip3 install certifi")

    # 1) Creds file -------------------------------------------------------- #
    step("Reading credentials file")
    values = load_creds_file(args.file)
    validate_creds(values, args.file)
    ok(f"{os.path.basename(args.file)} — all {len(REQUIRED_KEYS)} required "
       f"variables present (values never printed)")

    # 2) Token ------------------------------------------------------------- #
    step("Railway API token")
    token = ask_token()
    client = RailwayClient(token)
    workspaces = client.probe_token()
    if workspaces:
        ok(f"Token valid — workspace: {', '.join(w['name'] for w in workspaces)}")
    else:
        ok("Token valid")

    # 3) Project ----------------------------------------------------------- #
    step("Which project is this app deployed to?")
    projects = client.list_projects()
    if not projects:
        die("This token can see no projects. Use an account/workspace token "
            "that has access to the project.", 1)
    project = ask_choice(projects, "project")
    ok(f"Project: {project['name']}")

    # 4) Service + environment --------------------------------------------- #
    step("Service and environment")
    proj, services, envs = client.project_details(project["id"])
    if not services:
        die(f"Project '{project['name']}' has no services.", 1)
    if not envs:
        die(f"Project '{project['name']}' has no environments.", 1)

    if len(services) == 1:
        service = services[0]
        info(f"Service (only one): {service['name']}")
    else:
        service = ask_choice(services, "service")

    if len(envs) == 1:
        env = envs[0]
        info(f"Environment (only one): {env['name']}")
    else:
        env = ask_choice(envs, "environment")
    ok(f"Target: {project['name']} / {service['name']} / {env['name']}")

    # 5) Plan + confirm ----------------------------------------------------- #
    step("Plan")
    print(f"  Project     : {project['name']}")
    print(f"  Service     : {service['name']}")
    print(f"  Environment : {env['name']}")
    print(f"  Variables   : {len(REQUIRED_KEYS)} to upsert")
    for k in REQUIRED_KEYS:
        v = values.get(k, "")
        print(f"    - {k:<30} ({len(v)} chars)")
    action = "DRY RUN — nothing will be changed" if args.dry_run else (
        "set variables only (--no-deploy)" if args.no_deploy
        else "set variables, then deploy (restart)")
    print(f"  Action      : {action}")

    if args.dry_run:
        print(f"\n{_c('32', 'Dry run complete — no changes made.')}")
        return 0

    if not args.yes and not confirm("Proceed?"):
        die("Aborted by user.", 2)

    # 6) Upsert variables ---------------------------------------------------- #
    step("Setting variables on the service")
    failures = []
    for key in REQUIRED_KEYS:
        try:
            success = client.set_variable(
                project["id"], service["id"], env["id"], key, values[key]
            )
        except SystemExit as e:
            failures.append(key)
            warn(f"{key}: aborted ({e})")
            break
        if success:
            ok(f"{key}")
        else:
            failures.append(key)
            warn(f"{key}: Railway returned false")
        time.sleep(0.2)  # stay well under the rate limit

    if failures:
        die(
            "NOT restarting — these variables were not applied: "
            + ", ".join(failures)
            + "\n  Fix the file/token permissions and re-run. The service keeps "
              "its previous variables.",
            1,
        )
    ok(f"All {len(REQUIRED_KEYS)} variables applied")

    if args.no_deploy:
        print(f"\n{_c('32', 'Done — variables set, deployment skipped (--no-deploy).')}")
        print("  Restart the service from the Railway dashboard when ready.")
        return 0

    # 7) Deploy + poll -------------------------------------------------------- #
    step("Restarting the service")
    dep_id = client.trigger_deploy(service["id"], env["id"])
    if not dep_id:
        warn("Could not determine a deployment id — check the Railway dashboard.")
        return 1
    status = wait_for_deploy(client, dep_id)
    if status in TERMINAL_OK:
        print(f"\n{_c('1;32', 'SUCCESS')} — deployment {dep_id} is live. "
              "All credentials are now active.")
        return 0
    if status in TERMINAL_WARN:
        print(f"\n{_c('33', status)} — deployment {dep_id} was {status.lower()} "
              "(a newer deployment may have taken over). Variables are set.")
        return 0
    print(f"\n{_c('31', 'FAILED')} — deployment {dep_id} ended as "
          f"{status or 'unknown'}.")
    print("  Variables ARE set; the build likely failed. Open the Railway "
          "dashboard → deployment logs.")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAborted.")
        sys.exit(130)
