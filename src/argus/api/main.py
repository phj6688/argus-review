"""FastAPI layer over the Argus review engine.

Thin wrapper: POST /reviews kicks run_review off in a background task and returns
an id immediately with status running; the task persists the ReviewResult and
flips the row to done (or error). No review logic lives here.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

from .. import (
    acceptance, availability, diff, doctor, github, live, providers, publish, publish_access, risk_tier, rules, verdict,
)
from ..client import DEFAULT_MODEL, ping
from ..errors import HeadMoved
from ..diff import FileList, FilePatch, parse_unified_diff
from ..review import (
    DEFAULT_BUG_CAP, ReviewResult, fallback_chain, fallback_eligible, fallback_for, fallback_models,
    run_diff_review, run_review,
)
from ..forge import forge_for
from ..forge.keys import is_gitlab_key, parse_entry
from ..forge.skips import gitlab_configured
from ..gitlab import config as gitlab_config
from ..gitlab import entry as gitlab_entry, status as gitlab_status
from ..redact import redact
from ..repo_policy import RepoDenied, validate_repo, watch_owners
from . import benchmark, db, metrics, watch_config, watch_metrics, watcher

log = logging.getLogger("argus.api")

def _resolve_cr_threads_path() -> Path:
    """CR thread corpus path. Defaults to the repo-root data dir (parents[3] ==
    project dir, the same anchor db.py uses), correct when the package runs from a
    source checkout. ARGUS_CR_THREADS_PATH overrides it for the installed/container
    layout, where the package lives under site-packages and the computed parent is
    not the repo root."""
    override = os.environ.get("ARGUS_CR_THREADS_PATH")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "data" / "cr_threads.jsonl"


# Module-level so tests can monkeypatch the resolved value.
CR_THREADS_PATH = _resolve_cr_threads_path()

# Verdict-confidence floor surfaced to the console. The engine ranks on severity,
# not a hard confidence gate yet, so this is the documented default, not enforced.
MIN_CONFIDENCE = 0.55

# Public API base; deployments override the local development default.
API_BASE_URL = os.environ.get("ARGUS_PUBLIC_API_URL", "http://127.0.0.1:8350")

_REPORT_WINDOWS = {"daily": 1, "weekly": 7, "monthly": 30}


async def require_api_token(request: Request) -> None:
    if os.environ.get("ARGUS_AUTH_MODE", "token") == "proxy":
        return
    if request.method == "GET" and request.scope["route"].path == "/health":
        try:
            if int(request.query_params.get("deep", "0")) == 0:
                return
        except ValueError:
            pass
    token = os.environ.get("ARGUS_API_TOKEN", "")
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    if not (token and scheme.lower() == "bearer"
            and hmac.compare_digest(credentials.encode(), token.encode())):
        raise HTTPException(status_code=401, detail="Invalid or missing API token",
                            headers={"WWW-Authenticate": "Bearer"})


def configure_logging():
    logger = logging.getLogger("argus")
    logger.setLevel(logging.INFO)
    if not any(getattr(h, "_argus_stdout", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler._argus_stdout = True
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
    logger.propagate = False


def _log_gitlab_state() -> None:
    try:
        configured = gitlab_config.base_url()
    except gitlab_config.GitLabConfigError:
        log.warning("GitLab disabled: ARGUS_GITLAB_URL is invalid")
    else:
        if configured is None:
            log.info("GitLab disabled: ARGUS_GITLAB_URL not set")
        else:
            log.info("GitLab enabled: forge adapter active")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    auth_mode = os.environ.get("ARGUS_AUTH_MODE", "token")
    if auth_mode not in {"token", "proxy"}:
        raise RuntimeError("ARGUS_AUTH_MODE must be token or proxy")
    if auth_mode == "token" and len(os.environ.get("ARGUS_API_TOKEN", "")) < 32:
        raise RuntimeError(
            "ARGUS_API_TOKEN must be at least 32 characters when ARGUS_AUTH_MODE=token. "
            "Generate one with openssl rand -hex 32."
        )
    if auth_mode == "proxy":
        log.warning("ARGUS_AUTH_MODE=proxy: API authentication relies on an authenticating reverse proxy")
    db.init_db()
    # Any row still `running` at boot was owned by a process that is now gone (a
    # redeploy is the usual cause): retire it so it stops showing as a phantom
    # live review. Runs before the watcher so it only ever sees pre-existing rows.
    # Single-instance assumption: it retires every running row, so with multiple
    # replicas on one DB a booting instance would wrongly kill a peer's live runs.
    # True for this deploy (one fixed-name container); revisit before scaling out.
    reclaimed = db.reconcile_orphaned_running(None)
    if reclaimed:
        log.warning(
            "startup: reclaimed %d orphaned running review(s) to interrupted: %s",
            len(reclaimed), reclaimed,
        )
    _log_gitlab_state()
    watch_task: asyncio.Task | None = None
    if watcher.is_enabled():
        watch_task = asyncio.create_task(watcher.run_forever())
    else:
        log.info("PR watcher disabled (%s not set)", watcher.ENV_ENABLED)
    try:
        yield
    finally:
        if watch_task is not None:
            watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watch_task
        github.close_client()


app = FastAPI(title="Argus", version="0.1.0", lifespan=lifespan,
              dependencies=[Depends(require_api_token)])

# Built-in docs and schema routes bypass dependencies until registered as API routes.
for _route in list(app.routes):
    app.router.routes.remove(_route)
    app.add_api_route(_route.path, _route.endpoint, methods=sorted(_route.methods),
                      include_in_schema=False)

# The console runs as a browser SPA and may call this API cross-origin. Origins
# from ARGUS_CORS_ORIGINS (comma-separated); no wildcard since responses are
# read by credentialed-capable clients.
_cors_origins = [
    origin.strip()
    for origin in os.environ.get(
        "ARGUS_CORS_ORIGINS", "http://localhost:3000"
    ).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["*"],
)


def _validated_repo(value, *, extra_deny=None):
    if value is None:
        return value
    try:
        return validate_repo(value, extra_deny)
    except RepoDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _validated_review_repo(value):
    if is_gitlab_key(value):
        gitlab_entry.check_repo_syntax(value)
        return value
    return _validated_repo(value)


def _validated_diff_repo(value):
    if value is not None and is_gitlab_key(value):
        raise ValueError("review-diff supports GitHub repositories only")
    return _validated_repo(value)


class ReviewRequest(BaseModel):
    repo: str = Field(min_length=1, description="owner/name, e.g. example/app")
    pr: int = Field(ge=1)
    _repo_policy = field_validator("repo")(_validated_review_repo)


class RepoWatch(BaseModel):
    name: str = Field(min_length=1)
    watched: bool | None = None
    _repo_policy = field_validator("name")(lambda value: _validated_repo(value, extra_deny=[]))


class ConfigUpdate(BaseModel):
    """Operator-facing config. camelCase matches the web/lib/types.ts contract."""

    repos: list[RepoWatch] = Field(default_factory=list)
    deny: list[str] | None = None
    watch_mode: str | None = Field(default=None, pattern="^(auto|manual)$")

    @field_validator("deny")
    @classmethod
    def valid_deny(cls, values):
        if values is not None:
            for value in values:
                if ":" in value:
                    parse_entry(value)
                    continue
                try:
                    validate_repo(value if "/" in value else f"{value}/repo", [])
                except RepoDenied:
                    pass
        return values

    model: str = Field(min_length=1)
    bugCap: int = Field(ge=1, le=100)
    minConfidence: float = Field(ge=0.0, le=1.0)


class ReviewCreated(BaseModel):
    id: int
    status: str


_MAX_GRANTS_PER_REQUEST = 10


class PublishReposUpdate(BaseModel):
    repos: list[str] = Field(max_length=500)


class MarkRequest(BaseModel):
    """Operator label on a finding. mark is the ground-truth verdict; note is an
    optional one-liner (the bake-off requires a justification on a dismissal)."""

    mark: str = Field(description="one of: real, fp, stale, cant_locate, unsure")
    marker: str | None = Field(default=None, max_length=64,
                               description="provenance, e.g. 'automark:judge'; null = operator")
    note: str | None = Field(default=None, max_length=2000)


# Kept as module attributes: the watcher and tests reach the shared rule through here.
_fallback_for = fallback_for
_fallback_chain = fallback_chain


def run_one_review(
    path: str | None,
    review_id: int,
    repo: str,
    pr: int,
    runner: Callable[[], ReviewResult],
    *,
    fallback_runner: Callable[[], ReviewResult] | None = None,
    primary_model: str | None = None,
    fallback_model: str | None = None,
    fallbacks: Sequence[tuple[str, Callable[[], ReviewResult]]] | None = None,
) -> Exception | None:
    """Execute one review and persist the outcome; mark the row error on failure.

    runner is a zero-arg callable so the background path closes over run_review
    while tests inject a stub. fallbacks (or the single fallback_runner) are the
    operator's ARGUS_FALLBACK_MODEL chain: when a model fails, the next one runs,
    and the switch is recorded on the row (never silent). A model recently marked
    unavailable is skipped without a call, unless every model is marked, because
    then a call is the only way to learn that one came back.
    """
    chain = list(fallbacks) if fallbacks is not None else (
        [(fallback_model, fallback_runner)] if fallback_runner is not None else [])
    candidates = [(primary_model, runner), *chain]
    marked = {index for index, (model, _) in enumerate(candidates)
              if availability.is_marked_unavailable(model)}
    if len(marked) == len(candidates):
        marked = set()
    history: list[str] = []
    primary_reason = None
    for index, (model, run) in enumerate(candidates):
        role = "primary" if index == 0 else "fallback"
        if index in marked:
            log.warning("review %s: skipping %s model %s, marked unavailable",
                        review_id, role, model)
            history.append(f"{role} {model} skipped: marked unavailable")
            continue
        try:
            result = run()
        except HeadMoved as exc:
            log.info("review %s: PR head moved during the review; this review is superseded",
                     review_id)
            db.set_error(path, review_id, f"{type(exc).__name__}: {exc}", "HeadMoved")
            return exc
        except Exception as exc:  # noqa: BLE001 - any engine/transport failure -> next model or error
            reason = f"{type(exc).__name__}: {exc}"
            later = [m for i, (m, _) in enumerate(candidates) if i > index and i not in marked]
            if later and fallback_eligible(exc):
                log.warning("review %s: %s model %s failed (%s); trying fallback %s",
                            review_id, role, model, reason, later[0])
                if index == 0:
                    primary_reason = reason
                history.append(f"{role} {model} failed: {reason}")
                continue
            if index == 0:
                log.exception("review %s failed for %s#%s", review_id, repo, pr)
                db.set_error(path, review_id, reason, type(exc).__name__)
            else:
                log.exception("review %s failed on the fallback model too", review_id)
                db.set_error(path, review_id,
                             f"{reason} (fallback {model}; {'; '.join(history)})",
                             type(exc).__name__)
            return exc
        if index > 0:
            note = (primary_reason if len(history) == 1 and primary_reason is not None
                    else "; ".join(history))
            db.set_fallback(path, review_id, model, primary_model, note)
        db.save_result(path, review_id, result)
        _publish_completed_review(path, review_id, repo, pr)
        return None
    return None


def _publish_completed_review(path: str | None, review_id: int, repo: str, pr: int) -> None:
    if pr <= 0:
        return
    if is_gitlab_key(repo):
        try:
            if gitlab_config.publish_mode() == "0":
                return
        except gitlab_config.GitLabConfigError:
            return
    elif not publish.enabled_for(repo):
        return
    prior = None
    try:
        review = db.get_review(path, review_id)
        head = (review or {}).get("head_sha") or ""
        if not re.fullmatch(r"[0-9a-fA-F]{40}", head):
            log.info("review %s: publishing skipped for %s#%s: %s head SHA",
                     review_id, repo, pr, "invalid" if head else "missing")
            return
        if is_gitlab_key(repo):
            prior = {"status": review.get("publish_status"), "reason": review.get("publish_error")}
        forge = forge_for(repo)
        files = forge.change_files(repo, pr)
        document = verdict.document(review, db.get_findings(path, review_id),
                                    unverified=db.get_unverified_findings(path, review_id))
        if is_gitlab_key(repo):
            outcome = forge.publish(repo, pr, head, review_id, document, files,
                                    prior=prior)
        else:
            outcome = forge.publish(repo, pr, head, review_id, document, files)
    except Exception as error:  # noqa: BLE001 - publishing cannot invalidate a saved review
        outcome = publish.error_outcome(error)
    try:
        if (prior and prior["status"] == "error" and prior["reason"] == "partial_post"
                and outcome.status != "posted"
                and not (outcome.status == "error" and outcome.reason == "partial_post")):
            # An attempt without writes must not erase the missing summary obligation.
            log.info("review %s: kept partial GitLab publish record after %s: %s",
                     review_id, redact(outcome.status), redact(outcome.reason))
            return
        db.save_publish_outcome(path, review_id, outcome)
    except Exception as error:  # noqa: BLE001 - storage failure must not escape either
        publish.error_outcome(error)


ENV_HEALTH_TOKEN = "ARGUS_HEALTH_TOKEN"


def _deep_allowed(request: Request) -> bool:
    """deep=1 makes a real backend/LLM call, so it is gated off the public edge:
    only a loopback caller (in-container or on-host) or a request carrying the
    shared ARGUS_HEALTH_TOKEN may trigger it. After API authentication, callers
    without deep-health access get the shallow body to avoid backend calls."""
    client = request.client.host if request.client else ""
    if client in {"127.0.0.1", "::1", "localhost"}:
        return True
    token = os.environ.get(ENV_HEALTH_TOKEN)
    return bool(token) and hmac.compare_digest(
        request.headers.get("x-argus-health-token", "").encode(), token.encode())


@app.get("/health")
def health(request: Request, deep: int = 0) -> dict:
    """Shallow: report the model reviews will use (stored config, else the env
    default) and whether a model provider is configured, with no network call.
    The status stays ok when no provider is set, so a liveness probe does not
    flap; read provider_configured for that. deep=1 pings the backend, but only
    from loopback or with the ARGUS_HEALTH_TOKEN header, after any required API
    authentication."""
    stored = db.get_config(db.db_path())
    model = stored["model"] if stored else DEFAULT_MODEL
    provider = _provider_name(model)
    # Additive, public: shallow /health now says whether the review lane is
    # healthy, so a probe pointed here sees lane death instead of a static "ok".
    body: dict = {"status": "ok", "model": model, "provider": provider,
                  "provider_configured": doctor.configuration_problem(model) is None,
                  "reviews": metrics.review_health()}
    if deep and _deep_allowed(request):
        try:
            body["ping"] = ping(model)
        except Exception as error:  # noqa: BLE001 - liveness probe reports, never 500s
            body["status"] = "degraded"
            body["ping"] = None
            body["error"] = type(error).__name__
    return body


def require_provider(model: str, *, allow_fallback: bool = False) -> None:
    """Refuse to start a model run that cannot work. A review created without a
    provider only errors later, in the background, where nobody is looking.

    With allow_fallback, a primary that cannot start is accepted when the
    configured ARGUS_FALLBACK_MODEL can, because the run then switches to it and
    records the switch."""
    problem = doctor.configuration_problem(model)
    if not problem:
        return
    if allow_fallback and any(doctor.configuration_problem(fallback) is None
                              for fallback in fallback_models(model)):
        return
    raise HTTPException(status_code=503, detail=problem)


@app.post("/reviews", response_model=ReviewCreated, status_code=201)
def create_review(request: ReviewRequest, background: BackgroundTasks) -> ReviewCreated:
    repo = request.repo
    if is_gitlab_key(repo):
        try:
            repo = gitlab_entry.canonical_repo(repo)
            gitlab_entry.check_change(repo, request.pr)
        except gitlab_entry.EntryRefused as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        except gitlab_entry.EntryDenied:
            raise HTTPException(status_code=403, detail=f"repository denied: {repo}") from None
        except gitlab_entry.EntryUnavailable as error:
            raise HTTPException(status_code=502,
                                detail=f"gitlab lookup failed: {error.classification}") from None
    path = db.db_path()
    stored = db.get_config(path)
    model = stored["model"] if stored else DEFAULT_MODEL
    require_provider(model, allow_fallback=True)
    bug_cap = stored["bug_cap"] if stored else DEFAULT_BUG_CAP
    head_sha = None
    try:
        head_sha = forge_for(repo).head_sha(repo, request.pr)
    except Exception as error:
        log.info("PR head lookup failed for %s#%s (%s)",
                 repo, request.pr, type(error).__name__)
    review_id = db.create_review(path, repo, request.pr, model, head_sha=head_sha)
    fallbacks = _fallback_chain(
        model, lambda m: lambda: run_review(
            repo, request.pr, m, bug_cap, expected_head_sha=head_sha))
    background.add_task(
        run_one_review, path, review_id, repo, request.pr,
        lambda: run_review(repo, request.pr, model, bug_cap, expected_head_sha=head_sha),
        primary_model=model, fallbacks=fallbacks,
    )
    return ReviewCreated(id=review_id, status=db.STATUS_RUNNING)


class DiffReviewRequest(BaseModel):
    """A review of a change that need not belong to any GitHub PR.

    Exactly one source: `diff` (unified `git diff` text, reviewed as-is) or
    `base_sha`+`head_sha` with `repo` (fetched via the compare API). `repo` on a
    raw diff is optional context that unlocks house rules + full-fidelity probes.
    `baseline` carries fingerprints from a prior verdict so the response reports
    per-finding baseline_state and which baseline findings are resolved.
    """

    repo: str | None = Field(default=None, description="owner/name")
    _repo_policy = field_validator("repo")(_validated_diff_repo)
    diff: str | None = Field(default=None, max_length=2_000_000)
    base_sha: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{7,40}$")
    head_sha: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{7,40}$")
    title: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=20_000)
    mode: str = Field(default="full", pattern="^(fast|full)$")
    baseline: list[str] = Field(default_factory=list, max_length=1000)


# A real change never touches this many files; caps the per-file temp-tree
# fan-out of the probe scan lane (defence in depth behind the traversal fix).
MAX_DIFF_FILES = 2000


def _cap_files(files: list) -> list:
    if len(files) > MAX_DIFF_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"diff declares {len(files)} files (cap {MAX_DIFF_FILES})",
        )
    return files


GITHUB_COMPARE_FILES_CAP = 300


def _files_for_diff_request(request: DiffReviewRequest) -> FileList:
    if request.diff:
        files = parse_unified_diff(request.diff)
        if not files:
            raise HTTPException(status_code=422, detail="diff parsed to zero files")
        return _cap_files(files)
    if request.repo and request.base_sha and request.head_sha:
        response = github.get(
            f"/repos/{request.repo}/compare/{request.base_sha}...{request.head_sha}")
        if response.status_code != 200:
            raise HTTPException(status_code=422,
                                detail=f"compare fetch failed ({response.status_code})")
        listed = response.json().get("files", [])
        files = FileList(unseen=len(listed) >= GITHUB_COMPARE_FILES_CAP)
        for item in listed:
            previous = item.get("previous_filename")
            if not diff._safe_path(item["filename"]) or (previous and not diff._safe_path(previous)):
                files.unseen = True
                continue
            files.append(FilePatch(
                filename=item["filename"], status=item["status"], patch=item.get("patch"),
                additions=diff._count_or_none(item.get("additions")),
                deletions=diff._count_or_none(item.get("deletions")), previous_filename=previous,
            ))
        if not files:
            raise HTTPException(status_code=422, detail="diff parsed to zero files")
        return _cap_files(files)
    raise HTTPException(status_code=422,
                        detail="provide diff text, or repo + base_sha + head_sha")


@app.post("/review-diff", status_code=201)
def review_diff(request: DiffReviewRequest, background: BackgroundTasks) -> dict:
    """Pre-PR review surface for agents. mode=fast runs only the deterministic
    lanes synchronously (sub-10s, no LLM) and returns the full verdict document.
    mode=full behaves like POST /reviews: 201 {id, status} and the verdict lands
    at GET /reviews/{id}/verdict when the run completes."""
    files = _files_for_diff_request(request)
    path = db.db_path()
    stored = db.get_config(path)
    model = stored["model"] if stored else DEFAULT_MODEL
    if request.mode == "full":
        require_provider(model)
    bug_cap = stored["bug_cap"] if stored else DEFAULT_BUG_CAP
    diff_hash = hashlib.sha256(
        (request.diff or f"{request.base_sha}..{request.head_sha}").encode()
    ).hexdigest()[:32]
    review_id = db.create_review(
        path, request.repo or "", 0, model, request.head_sha, source_kind="diff",
        base_sha=request.base_sha, diff_hash=diff_hash,
        baseline_json=json.dumps(request.baseline) if request.baseline else None,
    )
    # Passed only when present, so callers built against the older signature keep working.
    context = {key: value for key, value in (("pr_title", request.title),
                                             ("pr_body", request.description),
                                             ("base_sha", request.base_sha)) if value}
    if request.mode == "fast":
        result = run_diff_review(files, request.repo, request.head_sha,
                                 model, bug_cap, fast=True, **context)
        db.save_result(path, review_id, result)
        review = db.get_review(path, review_id)
        return verdict.document(review, db.get_findings(path, review_id),
                                request.baseline)
    background.add_task(
        run_one_review, path, review_id, request.repo or "diff", 0,
        lambda: run_diff_review(files, request.repo, request.head_sha, model, bug_cap,
                               **context),
    )
    return {"id": review_id, "status": db.STATUS_RUNNING}


@app.get("/reviews/{review_id}/verdict")
def get_verdict(review_id: int) -> dict:
    """The machine-facing verdict document for any review (PR or diff): findings
    with fingerprints, lanes, judge opinions and evidence tiers, plus the derived
    decision. A still-running review returns its status so a poller can wait on
    this one endpoint."""
    path = db.db_path()
    review = db.get_review(path, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    if review["status"] == db.STATUS_RUNNING:
        return {"review_id": review_id, "status": db.STATUS_RUNNING}
    baseline = json.loads(review["baseline_json"]) if review.get("baseline_json") else []
    return verdict.document(review, db.get_findings(path, review_id), baseline)


@app.get("/reviews")
def list_reviews() -> dict:
    """Overview/reviews-screen feed: a LiveReview (the one running row, if any)
    plus the done/error rows as ReviewSummary objects. Matches the
    {live, reviews} shape web/lib/api.ts getReviews expects (web/lib/types.ts).
    Each summary includes the compact path and size risk tier when recorded."""
    path = db.db_path()
    rows = db.list_reviews(path)
    counts_by_review = db.severity_counts_by_review(path)
    labels = _review_labels(rows, path)
    now = datetime.now(timezone.utc)

    live = next(
        (_to_live_review(r, now, labels) for r in rows if r["status"] == db.STATUS_RUNNING),
        None,
    )
    summaries = [
        _to_review_summary(r, counts_by_review.get(r["id"], {}), now, labels)
        for r in rows
        if r["status"] != db.STATUS_RUNNING
    ]
    return {"live": live, "reviews": summaries}


@app.get("/reviews/{review_id}")
def get_review(review_id: int) -> dict:
    """One review as a ReviewDetail: findings split into bugs/nits (by is_bug),
    each a VerifiedFinding. branch, author and the diff stats appear when the run
    recorded them. model_used, fallback_from and fallback_reason say which model
    answered, and error carries the failure text of an errored run. The comment
    thread is not mirrored; see web/lib/types.ts.
    Includes the full path and size risk tier when recorded."""
    path = db.db_path()
    review = db.get_review(path, review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="review not found")
    findings = db.get_findings(path, review_id)
    marks = db.latest_marks_for_review(path, review_id)
    return _to_review_detail(review, findings, marks, _review_labels([review], path))


@app.post("/findings/{finding_id}/mark", status_code=201)
def mark_finding(finding_id: int, request: MarkRequest) -> dict:
    """Record the operator's ground-truth label on a finding (the only real
    precision signal; the engine's own verdict is not ground truth). Append-only:
    a re-label is a new row and the latest wins."""
    try:
        mark_id = db.add_mark(db.db_path(), finding_id, request.mark,
                              marker=request.marker, note=request.note)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except KeyError as error:
        raise HTTPException(status_code=404, detail="finding not found") from error
    live.invalidate_live_fps()
    return {"id": mark_id, "finding_id": finding_id, "mark": request.mark}


@app.delete("/findings/{finding_id}/mark")
def clear_finding_mark(finding_id: int) -> dict:
    """Take back the operator's label on a finding. Machine labels stay. Calling it
    on a finding without an operator label changes nothing and reports that."""
    path = db.db_path()
    try:
        cleared = db.clear_mark(path, finding_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="finding not found") from error
    live.invalidate_live_fps()
    return {"finding_id": finding_id, "cleared": cleared}


# --- DB row -> web view-model mappers (web/lib/types.ts) -------------------

# Decision the engine would post given a finding mix. Delegates to the verdict
# module so the console and the machine verdict endpoint can never disagree
# about what the engine would post. Matches the web Decision union.
def _decision_for(review: dict, findings: list[dict]) -> str:
    return verdict.decision(findings, verdict.coverage_of(review))


def _relative_age(created_at: str | None, now: datetime) -> str:
    """Compact age label (e.g. '3m', '2h', '5d') from an ISO timestamp."""
    parsed = metrics._parse(created_at) if created_at else None
    if parsed is None:
        return "—"
    seconds = max(0, int((now - parsed).total_seconds()))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _verified_finding(row: dict, mark: dict | None = None) -> dict:
    """One findings row -> the VerifiedFinding shape (finding + verdict + id + mark).

    id is exposed so the console can POST a label to /findings/{id}/mark. mark is
    the label in force (None when unlabeled), and its source says whether a person
    or an automatic labeller set it. lane names the producer, because a false
    positive label only silences the llm lane."""
    return {
        "id": row["id"],
        "finding": {
            "file": row["file"],
            "line": row["line"],
            "severity": row["severity"],
            "confidence": row["confidence"],
            "title": row["title"],
            "description": row["description"],
            "proposed_fix": row["proposed_fix"],
            "rule_id": row["rule_id"],
        },
        "verdict": {
            "is_real": bool(row["verdict_is_real"]),
            "confidence": row["verdict_confidence"],
            # The engine keeps no per-finding verdict prose, so reasoning is empty.
            "reasoning": "",
        },
        "lane": row["lane"],
        "mark": {"mark": mark["mark"], "marked_at": mark["marked_at"], "note": mark["note"],
                 "source": "operator" if mark["by_operator"] else "machine"}
        if mark else None,
    }


def _run_truth(row: dict) -> dict:
    """The model that ran and any fallback note. `model` on a row is what was
    configured; these fields say what happened, so a failed run never reads as if
    the configured model had answered."""
    facts = verdict.run_facts(row)
    return {key: facts[key] for key in ("model_used", "fallback_from", "fallback_reason")}


# publish_status written by db.save_publish_outcome -> the action the console shows.
# NULL (publishing never ran for the row) and "skipped" (off, repo not on the list,
# nothing new) both mean nothing reached GitHub.
_PUBLISH_ACTIONS = {"posted": "posted", "dry_run": "dry_run", "error": "post_failed"}


def _review_action(row: dict) -> str | None:
    """What happened on GitHub for this review, or None when the run itself failed."""
    if row["status"] == db.STATUS_ERROR:
        return None
    return _PUBLISH_ACTIONS.get(row.get("publish_status"), "not_posted")


def _review_labels(rows: list[dict], path: str | None = None) -> dict[str, str]:
    keys = {row["repo"] for row in rows if is_gitlab_key(row["repo"])}
    labels = {}
    if keys:
        with contextlib.closing(db.connect(path)) as conn:
            for key in keys:
                project = db.forge_project(conn, key)
                if project is not None:
                    labels[key] = project["path_with_namespace"]
    return labels


def _review_title(row: dict, labels: dict[str, str] | None = None) -> str:
    if labels is None:
        labels = _review_labels([row])
    return f"{labels.get(row['repo'], row['repo'])} #{row['pr']}"


def _to_review_summary(row: dict, counts: dict, now: datetime,
                       labels: dict[str, str] | None = None) -> dict:
    """reviews row -> ReviewSummary. counts is the severity tally for this row."""
    zero = {s: 0 for s in metrics.SEVERITIES}
    return {
        "id": str(row["id"]),
        "repo": row["repo"],
        "pr": row["pr"],
        # The engine has no PR title; fall back to a repo#pr label.
        "title": _review_title(row, labels),
        "model": row["model"],
        "status": row["status"],
        "risk": risk_tier.from_row(row, compact=True),
        **_run_truth(row),
        "counts": {**zero, **counts},
        "action": _review_action(row),
        "posted_comments": row.get("published_comments") or 0,
        "age": _relative_age(row.get("created_at"), now),
    }


def _to_live_review(row: dict, now: datetime, labels: dict[str, str] | None = None) -> dict:
    """A running reviews row -> LiveReview (the overview/reviews live strip)."""
    return {
        "repo": row["repo"],
        "pr": row["pr"],
        # No PR title persisted; show the repo#pr the run is on.
        "title": _review_title(row, labels),
        "model": row["model"],
        # The engine does not emit a per-stage signal mid-run.
        "stage": "deep review",
        "elapsed": _relative_age(row.get("created_at"), now),
    }


def _to_review_detail(
    review: dict, findings: list[dict], marks: dict[int, dict] | None = None,
    labels: dict[str, str] | None = None,
) -> dict:
    """reviews row + its findings -> ReviewDetail (bugs/nits split on is_bug)."""
    marks = marks or {}
    bugs = [_verified_finding(f, marks.get(f["id"])) for f in findings if f["is_bug"]]
    nits = [_verified_finding(f, marks.get(f["id"])) for f in findings if not f["is_bug"]]
    now = datetime.now(timezone.utc)
    facts = verdict.run_facts(review)
    # Header facts the run recorded. A value the source never supplied (rows from
    # before the columns existed, raw diffs) is left out, not shown as zero.
    header = {key: review[column] for key, column in (
        ("branch", "branch"), ("author", "author"), ("filesChanged", "files_changed"),
        ("added", "lines_added"), ("removed", "lines_removed"),
    ) if review.get(column) is not None}
    return {
        "id": str(review["id"]),
        "repo": review["repo"],
        "pr": review["pr"],
        "title": _review_title(review, labels),
        **header,
        "model": review["model"],
        "model_used": facts["model_used"],
        "fallback_from": facts["fallback_from"],
        "fallback_reason": facts["fallback_reason"],
        "error": facts["error"] if review["status"] == db.STATUS_ERROR else None,
        # The run's own lifecycle, independent of what it concluded. A poller must
        # be able to tell "finished" from "still going" without recognising the
        # decision vocabulary, or every value added to that vocabulary reads as
        # unfinished to any consumer that has not been taught the new value.
        "status": review["status"],
        "risk": risk_tier.from_row(review),
        "time": f"{_relative_age(review.get('created_at'), now)} ago",
        "decision": _decision_for(review, findings),
        "bugs": bugs,
        "nits": nits,
        # No PR comment thread is mirrored into the store yet.
        "thread": [],
    }


# --------------------------------------------------------------------------
# Console read endpoints (web/lib/types.ts contract). All GET, plain dict.
# Real numbers are DB/corpus-derived; fields with no source yet are documented
# placeholders, marked inline. See web/lib/fixtures.ts for the target shapes.
# --------------------------------------------------------------------------


@app.get("/stats")
def get_stats() -> dict:
    """Overview counters + 14-day trend series. prsReviewed/openFindings/bugVsNit/
    avgComments/trends are DB-computed; rate deltas need historical snapshots we
    do not keep yet."""
    done_reviews = metrics.done_review_count()
    prs = metrics.distinct_pr_count()
    severity = metrics.verified_severity_counts()
    split = metrics.verified_bug_split()
    verified = metrics.verified_finding_count()
    labels = metrics.mark_precision()
    reviews_series = metrics.daily_buckets("reviews", 14)
    findings_series = metrics.daily_buckets("findings", 14)

    # avgComments is per done review (the unit a reviewer sees), not per distinct PR.
    avg = round(verified / done_reviews, 1) if done_reviews else 0.0
    stored_cfg = db.get_config(db.db_path())
    stored_model = stored_cfg["model"] if stored_cfg else DEFAULT_MODEL
    return {
        # prsReviewed is now distinct PRs, not done-review count (the watcher
        # re-reviews each push). reviews is the raw run count, kept for context.
        # deltaPct compares to a prior window we do not retain -> 0 until snapshots exist.
        "prsReviewed": {"value": prs, "reviews": done_reviews, "deltaPct": 0},
        "openFindings": {"total": sum(severity.values()), **severity},
        "bugVsNit": {"bug": split["bug"], "nit": split["nit"]},
        # Ground-truth precision from operator labels: the only real precision number.
        # precision is None until findings are labeled (no self-grade substituted).
        "labeling": labels,
        # actionRate needs GitHub acted/merged signal (not wired) -> 0/0 placeholder.
        "actionRate": {"pct": 0, "prevPct": 0},
        # prev needs a prior-window snapshot we do not keep yet.
        "avgComments": {"value": avg, "prev": 0},
        "trends": {
            "reviewsPerDay": {
                "value": round(sum(reviews_series) / 14, 1),
                "deltaPct": 0,  # prior-window delta not instrumented
                "series": reviews_series,
            },
            "findingsPerDay": {
                "value": round(sum(findings_series) / 14, 1),
                "deltaPct": 0,  # prior-window delta not instrumented
                "series": findings_series,
            },
        },
        # Additive operational surface: what the watchdog and probe need in one
        # place instead of raw-DB spelunking. New keys only; nothing renamed.
        "ops": {
            "watch": watcher.stats(db.db_path()),
            "coverage": watch_metrics.stats(db.db_path()),
            "acceptance": acceptance.stats(db.db_path()),
            "reviews_24h": metrics.reviews_window(24),
            "last_error_class": metrics.top_error_class(24),
            "lanes": {
                "primary": stored_model,
                "last_error_class": metrics.top_error_class(6),
            },
            "corpus_loaded": len(rules.index()),
            "journal_mode": db.journal_mode(),
            "image_revision": os.environ.get("ARGUS_GIT_SHA", "unknown"),
            "judge_live": os.environ.get("ARGUS_JUDGE_LIVE", "").strip().lower()
            in {"1", "true", "yes", "on"},
        },
    }


_SEVERITY_LABELS = [
    ("Critical", "critical"), ("Major", "major"), ("Minor", "minor"), ("Nit", "nit"),
]


@app.get("/reports/{period}")
def get_report(period: str) -> dict:
    """daily/weekly/monthly rollup. reviews/findings/severity/topRepos/volume are
    DB-computed over the window; acted/merged/category need GitHub + labeling
    instrumentation that is not wired, so those are documented placeholders."""
    days = _REPORT_WINDOWS.get(period)
    if days is None:
        raise HTTPException(status_code=404, detail=f"unknown period: {period}")

    roll = metrics.window_rollup(days)
    sev = roll["severity_counts"]
    now = datetime.now(timezone.utc)

    title = {"daily": "Daily report", "weekly": "Weekly report",
             "monthly": "Monthly report"}[period]
    return {
        "period": period,
        "title": title,
        "range": _report_range(period, now),
        "reviews": roll["reviews"],
        "findings": roll["findings"],
        # acted/merged/actedPct need GitHub PR outcomes (not wired) -> 0 placeholders.
        "acted": 0,
        "merged": 0,
        "actedPct": 0,
        "severity": [
            {"label": label, "value": sev[key], "severity": key}
            for label, key in _SEVERITY_LABELS
        ],
        # category needs a finding-classifier/labels we do not persist -> empty until wired.
        "category": [],
        "volume": _volume_buckets(period, roll["review_timestamps"], now),
        "volumeLabel": {"daily": "per 3-hour block", "weekly": "per day",
                        "monthly": "per week"}[period],
        "topRepos": roll["top_repos"],
    }


@app.get("/benchmark")
def get_benchmark() -> dict:
    """Argus vs CodeRabbit. CR volume/action numbers from data/cr_threads.jsonl
    (falls back to documented baselines if absent); Argus numbers from the DB.
    perRepo is CodeRabbit's per-repo breakdown; argusEmpty flags a fresh DB with
    no runs so the board reads as explicitly one-sided. Recall/FP-rate stay
    pending until the scoring corpora exist."""
    cr = benchmark.coderabbit_side(CR_THREADS_PATH)
    split = metrics.verified_bug_split()
    done_reviews = metrics.done_review_count()
    verified = metrics.verified_finding_count()
    argus = benchmark.argus_side(
        verified_findings=verified,
        done_reviews=done_reviews,
        bug_findings=split["bug"],
    )
    gate = benchmark.build_gate(
        status_counts=metrics.review_status_counts(),
        first_review_at=metrics.first_review_at(),
        last_error_at=metrics.last_error_at(),
        verified_findings=verified,
        bug_findings=split["bug"],
        severity=metrics.verified_severity_counts(),
        repo_counts=metrics.review_repo_counts(),
        mark_count=metrics.mark_precision()["labeled"],
        error_kinds=metrics.error_reason_counts(),
    )
    return {
        "rows": benchmark.build_rows(cr, argus),
        "note": benchmark.NOTE,
        "perRepo": benchmark.per_repo_rows(CR_THREADS_PATH),
        "argusEmpty": done_reviews == 0,
        "gate": gate,
    }


ENV_MODEL_OPTIONS = "ARGUS_MODEL_OPTIONS"


def _model_options(current: str) -> list[str]:
    """Reviewer models the operator may pick, in display order.

    The list is env-owned (ARGUS_MODEL_OPTIONS, comma-separated: bare ids go to
    the configured provider, slash-prefixed ids to OpenRouter). The engine default and the
    currently-stored model are always present so the picker can never orphan the
    active configuration."""
    raw = os.environ.get(ENV_MODEL_OPTIONS, "")
    listed = [item.strip() for item in raw.split(",") if item.strip()]
    options: list[str] = []
    for candidate in [*listed, DEFAULT_MODEL, current]:
        if candidate and candidate not in options:
            options.append(candidate)
    return options


def _config_payload(
    *, repos: list[dict], model: str, bug_cap: int, min_confidence: float
) -> dict:
    """Build the /config response shape (web/lib/types.ts ConfigData).

    The pipeline is two passes over one model: a deep review then a skeptical
    verification. No triage stage, no second model -> both report `model`.
    """
    return {
        "repos": repos,
        "hiddenCount": 0,
        "totalRepos": len(repos),
        "models": [
            {"name": "Deep review", "caption": "reports every candidate",
             "model": model, "tier": "deep"},
            {"name": "Verification", "caption": "skeptical adjudicator, drops the unverifiable",
             "model": model, "tier": "deep"},
        ],
        "modelOptions": _model_options(model),
        "bugCap": bug_cap,
        "minConfidence": min_confidence,
    }


def _publish_payload(access_overrides: dict[str, dict] | None = None) -> dict:
    repos = sorted(publish.repo_allowlist())
    access = dict(access_overrides or {})
    unchecked = [name for name in repos if name not in access]
    if unchecked:
        with ThreadPoolExecutor(max_workers=min(8, len(unchecked))) as pool:
            access.update(zip(unchecked, pool.map(publish_access.check_access, unchecked)))
    return {
        "mode": publish.mode(),
        "source": publish.repo_allowlist_source(),
        "botLogin": os.environ.get("ARGUS_PUBLISH_BOT_LOGIN", "").strip() or None,
        "tokenConfigured": bool(os.environ.get("ARGUS_PUBLISH_TOKEN", "").strip()),
        "repos": [{"name": name, "access": access[name]} for name in repos],
    }


@app.get("/config")
def get_config() -> dict:
    """Return stored operator config when set, else the engine defaults
    (DEFAULT_MODEL, DEFAULT_BUG_CAP, MIN_CONFIDENCE, empty repo allowlist)."""
    stored = db.get_config(db.db_path()) or {
        "repos": [], "model": DEFAULT_MODEL, "bug_cap": DEFAULT_BUG_CAP,
        "min_confidence": MIN_CONFIDENCE,
    }
    return {**_config_payload(
        repos=watch_config.public_repos(stored), model=stored["model"],
        bug_cap=stored["bug_cap"], min_confidence=stored["min_confidence"],
    ), **watch_config.policy_payload(stored), "publish": _publish_payload()}


@app.put("/config/publish-repos")
def put_publish_repos(update: PublishReposUpdate) -> dict:
    """Replace the set of repositories Argus may post reviews to."""
    path = db.db_path()
    stored = db.get_config(path)
    deny = stored.get("deny", []) if stored else []
    repos = list(dict.fromkeys(name.strip().casefold() for name in update.repos))
    for name in repos:
        try:
            validate_repo(name, deny)
        except RepoDenied:
            raise HTTPException(status_code=422, detail=f"repository denied: {name}") from None
        except ValueError:
            raise HTTPException(status_code=422, detail=f"invalid repository name: {name}") from None
    old = publish.repo_allowlist()
    source = publish.repo_allowlist_source()
    if stored is None:
        db.save_config(path, repos=[], model=DEFAULT_MODEL, bug_cap=DEFAULT_BUG_CAP,
                       min_confidence=MIN_CONFIDENCE)
    db.set_publish_repos(path, repos)
    log.info("publish repos changed: %s -> %s (source %s->dashboard)", sorted(old), repos, source)
    added = [repo for repo in repos if repo not in old]
    # Bounded and parallel: each grant is up to four GitHub calls, and a request can carry
    # hundreds of names. Beyond the cap the repo is saved and only checked (cached, no invite).
    granted: dict[str, dict] = {}
    if added:
        with ThreadPoolExecutor(max_workers=min(8, len(added))) as pool:
            granted.update(zip(added[:_MAX_GRANTS_PER_REQUEST],
                               pool.map(publish_access.ensure_access, added[:_MAX_GRANTS_PER_REQUEST])))
    return _publish_payload(granted)


@app.put("/config")
def put_config(update: ConfigUpdate) -> dict:
    """Persist the operator config (singleton) and echo back the stored shape.

    The model must come from the options list (env-owned + current + default):
    a typo'd id would brick every subsequent review, so it is rejected here."""
    stored = db.get_config(db.db_path())
    current = stored["model"] if stored else DEFAULT_MODEL
    allowed = _model_options(current)
    if update.model not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"model {update.model!r} is not in ARGUS_MODEL_OPTIONS {allowed}",
        )
    repos = watch_config.console_update(stored, [r.model_dump() for r in update.repos])
    db.save_config(
        db.db_path(), repos=repos, model=update.model,
        bug_cap=update.bugCap, min_confidence=update.minConfidence,
        deny=update.deny, watch_mode=update.watch_mode,
    )
    return get_config()


@app.get("/integrations")
def get_integrations() -> dict:
    """Integration status from the running config: credentials are reported as set or missing.

    Never returns a credential value. api.baseUrl, the endpoint list and the
    MCP tool names come from the app itself."""
    stored = db.get_config(db.db_path())
    model = stored["model"] if stored else DEFAULT_MODEL
    github_token = bool(os.environ.get("GITHUB_TOKEN", "").strip())
    auth_mode = _auth_mode()
    provider = _provider_name(model)
    watcher_facts = {
        "enabled": watcher.is_enabled(),
        "owners": sorted(watch_owners()),
        "intervalSeconds": watcher.poll_interval(),
        "watchedRepos": len(watch_config.effective(stored)),
    }
    publishing = {
        "mode": publish.mode(),
        "repoCount": len(publish.repo_allowlist()),
        "tokenConfigured": bool(os.environ.get("ARGUS_PUBLISH_TOKEN", "").strip()),
        "source": publish.repo_allowlist_source(),
        "autoInvite": publish_access.auto_invite_enabled(),
    }
    result = {
        "health": [
            {"label": "GitHub token",
             "status": "configured" if github_token else "missing",
             "state": "ok" if github_token else "warn"},
            {"label": "PR watcher", "status": _watcher_status(watcher_facts),
             "state": "ok" if watcher_facts["enabled"] else "warn"},
            {"label": "Publishing", "status": _publishing_status(publishing),
             "state": _publishing_state(publishing)},
            {"label": "Model provider",
             "status": f"{provider} · {model}" if provider else "not configured",
             "state": "ok" if provider else "warn"},
            {"label": "REST API", "status": "healthy", "state": "ok"},
            {"label": "Auth", "status": auth_mode, "state": "ok"},
        ],
        "warning": None,
        "github": {
            "token": "configured" if github_token else "missing",
            "watcher": watcher_facts,
            "publishing": publishing,
        },
        "api": {
            "baseUrl": _safe_url(API_BASE_URL),
            "auth": auth_mode,
            "endpoints": _real_endpoints(),
        },
        "mcp": {
            # The real server is stdio, launched by the MCP client; the tool list
            # is imported from the server module so this page cannot drift from
            # what it exposes.
            "status": "stdio",
            "config": MCP_CONTAINER_CONFIG,
            "tools": list(_mcp_tool_names()),
            "resources": [],
        },
    }
    if gitlab_configured():
        result["gitlab"] = gitlab_status.integration_status()
        if (unknown := result["gitlab"]["trustUnknown"]) > 0:
            result["health"].append({
                "label": "GitLab trust", "status": f"{unknown} merge requests skipped, membership unknown",
                "state": "warn",
            })
        if result["gitlab"]["watch"]["lastError"]:
            result["health"].append({
                "label": "GitLab watcher", "status": "last poll failed", "state": "warn",
            })
        if (refused := result["gitlab"]["replyLoop"]["resolveForbidden"]) > 0:
            result["health"].append({
                "label": "GitLab replies", "status": f"{refused} resolves refused, raise the bot role to Developer",
                "state": "warn",
            })
    return result


# The server runs inside the API container, so the client starts it through
# compose by service name. That works for any project name or container name.
# -T drops the TTY and keeps stdin attached, which a stdio MCP server needs.
MCP_CONTAINER_CONFIG = (
    '{\n  "mcpServers": {\n    "argus": {\n      "command": "docker",\n'
    '      "args": ["compose", "-f", "/path/to/argus/docker-compose.yml",\n'
    '               "exec", "-T", "-e", "ARGUS_API=http://127.0.0.1:8000",\n'
    '               "argus-api", "/opt/venv/bin/argus-mcp"]\n    }\n  }\n}'
)


def _auth_mode() -> str:
    return "proxy" if os.environ.get("ARGUS_AUTH_MODE", "token") == "proxy" else "token"


def _provider_name(model: str) -> str | None:
    try:
        return providers.resolve(model)
    except providers.BackendNotConfigured:
        return None


def _watcher_status(facts: dict) -> str:
    if not facts["enabled"]:
        return "off"
    owners = len(facts["owners"])
    return f"on · {owners} owner{'' if owners == 1 else 's'} · every {facts['intervalSeconds']}s"


def _publishing_status(facts: dict) -> str:
    if facts["mode"] == "off":
        return "off"
    repos = facts["repoCount"]
    return f"{facts['mode']} · {repos} repo{'' if repos == 1 else 's'}"


def _publishing_state(facts: dict) -> str:
    if facts["mode"] == "on" and not (facts["repoCount"] and facts["tokenConfigured"]):
        return "warn"
    return "ok"


def _safe_url(url: str) -> str:
    """Drop userinfo, query and fragment so a URL that carries credentials is
    never echoed."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return ""
    if ":" in host:
        host = f"[{host}]"
    if not (parts.scheme and host):
        return ""
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _first_sentence(doc: str) -> str:
    """First sentence of a docstring's opening paragraph, line wraps joined."""
    paragraph = " ".join((re.split(r"\n\s*\n", doc.strip(), maxsplit=1)[0]).split())
    return re.split(r"(?<=[.!?])\s+(?=[A-Z])", paragraph, maxsplit=1)[0]


def _real_endpoints() -> list[dict]:
    """The API's actual routes (method + path + first docstring sentence), derived
    from the app so the page can never advertise a route that does not exist."""
    from fastapi.routing import APIRoute

    out: list[dict] = []
    for route in app.routes:
        if isinstance(route, APIRoute):
            description = _first_sentence(route.endpoint.__doc__ or "")
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                out.append({"method": method, "path": route.path,
                            "description": description})
    return sorted(out, key=lambda entry: (entry["path"], entry["method"]))


def _mcp_tool_names() -> tuple[str, ...]:
    """The real MCP tool names, imported from the server (single source of truth).
    Falls back to the known set if the mcp package is not installed in this env."""
    try:
        from ..mcp_server import TOOL_NAMES
        return TOOL_NAMES
    except Exception:  # noqa: BLE001 - mcp optional in some envs; use the known set
        return ("review_diff", "review_pr", "get_verdict", "mark_finding")


def _report_range(period: str, now: datetime) -> str:
    """Human label for the window, e.g. 'Jun 10 - Jun 16, 2026'."""
    if period == "daily":
        return f"Today · {now:%b} {now.day}, {now.year}"
    span = {"weekly": 6, "monthly": 29}[period]
    start = now - timedelta(days=span)
    return f"{start:%b} {start.day} – {now:%b} {now.day}, {now.year}"


def _volume_buckets(period: str, timestamps: list[str], now: datetime) -> list[dict]:
    """Bucket reviews into the period's natural slots (daily=3h, weekly=day,
    monthly=week), oldest first, zero-filled."""
    if period == "daily":
        slots, width = 8, timedelta(hours=3)
        start = now - timedelta(hours=24)
    elif period == "weekly":
        slots, width = 7, timedelta(days=1)
        start = now - timedelta(days=7)
    else:
        slots, width = 4, timedelta(days=7)
        start = now - timedelta(days=28)

    buckets = [0] * slots
    for ts in timestamps:
        parsed = metrics._parse(ts)
        if parsed is None:
            continue
        idx = int((parsed - start) / width)
        if 0 <= idx < slots:
            buckets[idx] += 1
    return [{"label": str(i), "value": v} for i, v in enumerate(buckets)]
