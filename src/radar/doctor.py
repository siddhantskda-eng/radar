"""`radar doctor`: checks that the setup is complete and working.

Each check returns a `CheckResult`. Checks never print or return secret values. Network
checks (OpenAI key, email login, DNS, public URL) are skipped with `online=False`.
"""

from __future__ import annotations

import smtplib
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError
from sqlalchemy import func
from sqlmodel import Session, select

from radar.db.models import Source
from radar.db.session import current_revision, head_revision, make_engine
from radar.enums import SourceStatus
from radar.settings import Secrets, Settings, config_path

PLACEHOLDER_DOMAINS = {"your-domain.com", "example.com", "example.org"}
PROFILE_PLACEHOLDERS = ("[Feature 1]", "[One or two sentences")
MIN_LINK_SECRET_CHARS = 32
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}

TxtLookup = Callable[[str], list[str]]


class Status(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str


@dataclass
class DoctorContext:
    settings: Settings | None
    settings_error: str | None
    secrets: Secrets
    online: bool = True
    txt_lookup: TxtLookup | None = None
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=10))


def dns_txt_lookup(name: str) -> list[str]:
    """TXT records for a name; empty list when there are none."""
    import dns.exception
    import dns.resolver

    try:
        answer = dns.resolver.resolve(name, "TXT", lifetime=10)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except dns.exception.DNSException as exc:
        raise LookupError(f"DNS lookup for {name} failed: {exc.__class__.__name__}") from exc
    return [b"".join(r.strings).decode("utf-8", "replace") for r in answer]


# --- Checks --------------------------------------------------------------------------------


def check_python(_: DoctorContext) -> CheckResult:
    v = sys.version_info
    version = f"{v.major}.{v.minor}.{v.micro}"
    if (v.major, v.minor) >= (3, 12):
        return CheckResult("Python", Status.OK, version)
    return CheckResult("Python", Status.FAIL, f"{version}; Radar needs 3.12 or newer")


def check_config(ctx: DoctorContext) -> CheckResult:
    path = config_path()
    if ctx.settings is None:
        return CheckResult("Config", Status.FAIL, f"{path}: {ctx.settings_error}")
    if not path.exists():
        return CheckResult(
            "Config",
            Status.WARN,
            f"{path} not found; using defaults (cp config.example.yaml {path})",
        )
    return CheckResult("Config", Status.OK, str(path))


def check_data_dir(ctx: DoctorContext) -> CheckResult:
    if ctx.settings is None:
        return CheckResult("Data folder", Status.SKIP, "config did not load")
    data_dir = ctx.settings.data_dir
    if not data_dir.exists():
        return CheckResult(
            "Data folder", Status.FAIL, f"{data_dir} does not exist; run `radar init`"
        )
    try:
        with tempfile.NamedTemporaryFile(dir=data_dir):
            pass
    except OSError as exc:
        return CheckResult("Data folder", Status.FAIL, f"{data_dir} is not writable: {exc}")
    return CheckResult("Data folder", Status.OK, str(data_dir))


def check_database(ctx: DoctorContext) -> CheckResult:
    if ctx.settings is None:
        return CheckResult("Database", Status.SKIP, "config did not load")
    db_path = ctx.settings.db_path
    if not db_path.exists():
        return CheckResult("Database", Status.FAIL, f"{db_path} not found; run `radar init`")
    try:
        with sqlite3.connect(db_path) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        engine = make_engine(db_path)
        try:
            current, head = current_revision(engine), head_revision()
        finally:
            engine.dispose()
    except Exception as exc:
        return CheckResult("Database", Status.FAIL, f"{db_path}: {exc}")
    if integrity != "ok":
        return CheckResult("Database", Status.FAIL, f"integrity check failed: {integrity}")
    if current != head:
        return CheckResult(
            "Database",
            Status.FAIL,
            f"schema at {current or 'none'}, latest is {head}; run `radar init`",
        )
    if str(mode).lower() != "wal":
        return CheckResult("Database", Status.WARN, f"journal mode is {mode}, expected WAL")
    return CheckResult("Database", Status.OK, f"{db_path} (schema {current}, WAL)")


def check_openai_key(ctx: DoctorContext) -> CheckResult:
    key = ctx.secrets.openai_api_key
    if key is None:
        return CheckResult("OpenAI API key", Status.FAIL, "OPENAI_API_KEY is not set (.env)")
    if not ctx.online:
        return CheckResult("OpenAI API key", Status.OK, "set (not verified: offline)")
    try:
        resp = ctx.http.get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
        )
    except httpx.HTTPError as exc:
        return CheckResult(
            "OpenAI API key", Status.WARN, f"could not reach OpenAI: {exc.__class__.__name__}"
        )
    if resp.status_code == 200:
        return CheckResult("OpenAI API key", Status.OK, "valid")
    if resp.status_code in (401, 403):
        return CheckResult(
            "OpenAI API key", Status.FAIL, f"rejected by OpenAI (HTTP {resp.status_code})"
        )
    return CheckResult(
        "OpenAI API key", Status.WARN, f"unexpected HTTP {resp.status_code} from OpenAI"
    )


def check_models(ctx: DoctorContext) -> CheckResult:
    if ctx.settings is None:
        return CheckResult("Models", Status.SKIP, "config did not load")
    models = ctx.settings.models
    tiers = {"small": models.small, "balanced": models.balanced, "embedding": models.embedding}
    missing = [tier for tier, model in tiers.items() if not model]
    if missing:
        return CheckResult(
            "Models", Status.WARN, f"models.{', models.'.join(missing)} not set in config.yaml"
        )
    unpriced = sorted(
        {m for m in tiers.values() if m and m not in ctx.settings.prices_usd_per_1m_tokens}
    )
    if unpriced:
        return CheckResult(
            "Models", Status.WARN, f"no price in prices_usd_per_1m_tokens for {', '.join(unpriced)}"
        )
    return CheckResult("Models", Status.OK, ", ".join(f"{t}={m}" for t, m in tiers.items()))


def check_link_secret(ctx: DoctorContext) -> CheckResult:
    secret = ctx.secrets.link_secret
    if secret is None:
        return CheckResult(
            "Link secret", Status.FAIL, "LINK_SECRET is not set (.env); use `openssl rand -hex 32`"
        )
    if len(secret.get_secret_value()) < MIN_LINK_SECRET_CHARS:
        return CheckResult(
            "Link secret",
            Status.FAIL,
            f"LINK_SECRET is shorter than {MIN_LINK_SECRET_CHARS} characters; "
            "use `openssl rand -hex 32`",
        )
    return CheckResult("Link secret", Status.OK, "set")


def check_email_transport(ctx: DoctorContext) -> CheckResult:
    if ctx.settings is None:
        return CheckResult("Email transport", Status.SKIP, "config did not load")
    email = ctx.settings.email
    if email.transport == "resend":
        return _check_resend(ctx)
    smtp = email.smtp
    if not smtp.host or "your-provider" in smtp.host:
        return CheckResult(
            "Email transport", Status.FAIL, "email.smtp.host is not set in config.yaml"
        )
    if ctx.secrets.smtp_password is None:
        return CheckResult("Email transport", Status.FAIL, "SMTP_PASSWORD is not set (.env)")
    target = f"SMTP {smtp.host}:{smtp.port}"
    if not ctx.online:
        return CheckResult("Email transport", Status.OK, f"{target} (login not tested: offline)")
    try:
        client: smtplib.SMTP
        if smtp.port == 465:
            client = smtplib.SMTP_SSL(smtp.host, smtp.port, timeout=15)
        else:
            client = smtplib.SMTP(smtp.host, smtp.port, timeout=15)
        with client:
            if smtp.port != 465 and smtp.starttls:
                client.starttls()
            client.login(smtp.username, ctx.secrets.smtp_password.get_secret_value())
    except smtplib.SMTPAuthenticationError:
        return CheckResult("Email transport", Status.FAIL, f"{target}: login rejected")
    except (OSError, smtplib.SMTPException) as exc:
        return CheckResult(
            "Email transport", Status.FAIL, f"{target}: {exc.__class__.__name__}: {exc}"
        )
    return CheckResult("Email transport", Status.OK, f"{target}, login OK")


def _check_resend(ctx: DoctorContext) -> CheckResult:
    key = ctx.secrets.resend_api_key
    if key is None:
        return CheckResult("Email transport", Status.FAIL, "RESEND_API_KEY is not set (.env)")
    if not ctx.online:
        return CheckResult("Email transport", Status.OK, "Resend key set (not verified: offline)")
    try:
        resp = ctx.http.get(
            "https://api.resend.com/domains",
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
        )
    except httpx.HTTPError as exc:
        return CheckResult(
            "Email transport", Status.WARN, f"could not reach Resend: {exc.__class__.__name__}"
        )
    if resp.status_code == 200:
        return CheckResult("Email transport", Status.OK, "Resend key valid")
    if resp.status_code == 401 and "restricted_api_key" in resp.text:
        # A sending-only key cannot list domains, which proves it is a real key.
        return CheckResult("Email transport", Status.OK, "Resend sending-only key valid")
    return CheckResult(
        "Email transport", Status.FAIL, f"Resend rejected the key (HTTP {resp.status_code})"
    )


def check_sender_dns(ctx: DoctorContext) -> list[CheckResult]:
    """SPF, DKIM and DMARC on the sender domain (Gmail and Yahoo bulk-sender rules)."""
    if ctx.settings is None:
        return [CheckResult("Sender DNS", Status.SKIP, "config did not load")]
    email = ctx.settings.email
    domain = email.sender_domain
    if domain in PLACEHOLDER_DOMAINS:
        return [CheckResult("Sender DNS", Status.WARN, f"email.from uses the placeholder {domain}")]
    if not ctx.online:
        return [CheckResult("Sender DNS", Status.SKIP, "offline")]
    lookup = ctx.txt_lookup or dns_txt_lookup
    results: list[CheckResult] = []

    try:
        spf = [r for r in lookup(domain) if r.lower().startswith("v=spf1")]
        if not spf:
            results.append(CheckResult("SPF", Status.FAIL, f"no SPF record on {domain}"))
        elif len(spf) > 1:
            results.append(
                CheckResult("SPF", Status.FAIL, f"{len(spf)} SPF records on {domain}; must be one")
            )
        else:
            results.append(CheckResult("SPF", Status.OK, spf[0]))
    except LookupError as exc:
        results.append(CheckResult("SPF", Status.WARN, str(exc)))

    if email.dkim_selector:
        name = f"{email.dkim_selector}._domainkey.{domain}"
        try:
            records = lookup(name)
            if any("p=" in r and "p=;" not in r.replace(" ", "") for r in records):
                results.append(CheckResult("DKIM", Status.OK, name))
            else:
                results.append(CheckResult("DKIM", Status.FAIL, f"no DKIM key at {name}"))
        except LookupError as exc:
            results.append(CheckResult("DKIM", Status.WARN, str(exc)))
    else:
        results.append(
            CheckResult("DKIM", Status.WARN, "set email.dkim_selector in config.yaml to check DKIM")
        )

    try:
        dmarc = [r for r in lookup(f"_dmarc.{domain}") if r.lower().startswith("v=dmarc1")]
        if not dmarc:
            results.append(CheckResult("DMARC", Status.FAIL, f"no DMARC record at _dmarc.{domain}"))
        else:
            results.append(CheckResult("DMARC", Status.OK, dmarc[0]))
    except LookupError as exc:
        results.append(CheckResult("DMARC", Status.WARN, str(exc)))
    return results


def check_public_url(ctx: DoctorContext) -> CheckResult:
    if ctx.settings is None:
        return CheckResult("Public URL", Status.SKIP, "config did not load")
    url = ctx.settings.email.public_base_url
    host = urlparse(url).hostname or ""
    if host in LOCAL_HOSTS:
        return CheckResult(
            "Public URL",
            Status.WARN,
            f"{url} is local: links in emails only work on this machine; give feedback in the UI",
        )
    if not url.startswith("https://"):
        return CheckResult("Public URL", Status.WARN, f"{url} is not HTTPS")
    if not ctx.online:
        return CheckResult("Public URL", Status.SKIP, "offline")
    try:
        resp = ctx.http.get(url, follow_redirects=True)
    except httpx.HTTPError as exc:
        return CheckResult(
            "Public URL", Status.FAIL, f"{url} unreachable: {exc.__class__.__name__}"
        )
    if resp.status_code >= 500:
        return CheckResult("Public URL", Status.FAIL, f"{url} answered HTTP {resp.status_code}")
    return CheckResult("Public URL", Status.OK, f"{url} reachable")


def check_profile(ctx: DoctorContext) -> CheckResult:
    if ctx.settings is None:
        return CheckResult("Profile", Status.SKIP, "config did not load")
    path = ctx.settings.profile_path
    if not path.exists():
        return CheckResult("Profile", Status.FAIL, f"{path} not found; run `radar init`")
    text = path.read_text(encoding="utf-8")
    if any(p in text for p in PROFILE_PLACEHOLDERS):
        return CheckResult(
            "Profile", Status.WARN, f"{path} still has template placeholders; describe your product"
        )
    return CheckResult("Profile", Status.OK, str(path))


def check_sources(ctx: DoctorContext) -> CheckResult:
    if ctx.settings is None or not ctx.settings.db_path.exists():
        return CheckResult("Sources", Status.SKIP, "no database")
    engine = make_engine(ctx.settings.db_path)
    try:
        with Session(engine) as session:
            approved = session.exec(
                select(func.count())
                .select_from(Source)
                .where(Source.status == SourceStatus.APPROVED)
            ).one()
            broken = session.exec(
                select(func.count()).select_from(Source).where(Source.status == SourceStatus.BROKEN)
            ).one()
    except Exception as exc:
        return CheckResult(
            "Sources", Status.SKIP, f"could not read sources: {exc.__class__.__name__}"
        )
    finally:
        engine.dispose()
    if approved == 0:
        return CheckResult("Sources", Status.WARN, "no approved sources yet")
    if broken:
        return CheckResult("Sources", Status.WARN, f"{approved} approved, {broken} broken")
    # Fetching each source needs the shared fetcher, which arrives in build step 2.
    return CheckResult(
        "Sources", Status.OK, f"{approved} approved (live fetch check not available yet)"
    )


def run_checks(ctx: DoctorContext) -> list[CheckResult]:
    results = [
        check_python(ctx),
        check_config(ctx),
        check_data_dir(ctx),
        check_database(ctx),
        check_profile(ctx),
        check_openai_key(ctx),
        check_models(ctx),
        check_link_secret(ctx),
        check_email_transport(ctx),
        *check_sender_dns(ctx),
        check_public_url(ctx),
        check_sources(ctx),
    ]
    return results


def load_context(*, online: bool) -> DoctorContext:
    settings: Settings | None
    error: str | None = None
    try:
        settings = Settings()
    except ValidationError as exc:
        settings = None
        error = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
    except Exception as exc:  # e.g. YAML syntax error
        settings = None
        error = f"{exc.__class__.__name__}: {exc}"
    return DoctorContext(settings=settings, settings_error=error, secrets=Secrets(), online=online)
