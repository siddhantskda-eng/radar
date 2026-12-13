from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import SecretStr

from radar.db.session import make_engine, migrate
from radar.doctor import (
    CheckResult,
    DoctorContext,
    Status,
    check_database,
    check_email_transport,
    check_link_secret,
    check_models,
    check_openai_key,
    check_profile,
    check_public_url,
    check_sender_dns,
    load_context,
    run_checks,
)
from radar.settings import Secrets, Settings


def ctx_for(
    tmp_path: Path,
    config: dict[str, object] | None = None,
    *,
    secrets: Secrets | None = None,
    online: bool = False,
    txt: dict[str, list[str]] | None = None,
    handler: httpx.MockTransport | None = None,
) -> DoctorContext:
    if config is not None:
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    records = txt or {}
    return DoctorContext(
        settings=Settings(),
        settings_error=None,
        secrets=secrets or Secrets(),
        online=online,
        txt_lookup=lambda name: records.get(name, []),
        http=httpx.Client(transport=handler) if handler else httpx.Client(),
    )


def by_name(results: list[CheckResult]) -> dict[str, CheckResult]:
    return {r.name: r for r in results}


def test_fresh_folder_offline_reports_without_crashing(tmp_path: Path) -> None:
    results = by_name(run_checks(ctx_for(tmp_path)))
    assert results["Python"].status is Status.OK
    assert results["Config"].status is Status.WARN  # no config.yaml, defaults used
    assert results["Database"].status is Status.FAIL
    assert "radar init" in results["Database"].detail
    assert results["OpenAI API key"].status is Status.FAIL
    assert results["Link secret"].status is Status.FAIL


def test_invalid_config_is_reported(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("alerts: {daily_cap: -1}\n", encoding="utf-8")
    ctx = load_context(online=False)
    results = by_name(run_checks(ctx))
    assert results["Config"].status is Status.FAIL
    assert "alerts.daily_cap" in results["Config"].detail
    assert results["Database"].status is Status.SKIP


def test_database_ok_after_migrate(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "data" / "radar.db")
    migrate(engine)
    engine.dispose()
    assert check_database(ctx_for(tmp_path)).status is Status.OK


def test_database_behind_head(tmp_path: Path) -> None:
    engine = make_engine(tmp_path / "data" / "radar.db")  # created but never migrated
    with engine.connect():
        pass
    engine.dispose()
    result = check_database(ctx_for(tmp_path))
    assert result.status is Status.FAIL
    assert "schema at none" in result.detail


def test_link_secret_length(tmp_path: Path) -> None:
    short = Secrets(link_secret=SecretStr("abc"))
    assert check_link_secret(ctx_for(tmp_path, secrets=short)).status is Status.FAIL
    good = Secrets(link_secret=SecretStr("a" * 64))
    assert check_link_secret(ctx_for(tmp_path, secrets=good)).status is Status.OK


def test_models_unset_then_unpriced_then_ok(tmp_path: Path) -> None:
    assert check_models(ctx_for(tmp_path)).status is Status.WARN
    models = {"small": "s-1", "balanced": "b-1", "embedding": "e-1"}
    result = check_models(ctx_for(tmp_path, {"models": models}))
    assert result.status is Status.WARN
    assert "no price" in result.detail
    prices = {m: {"input": 1.0, "output": 2.0} for m in models.values()}
    ok = check_models(ctx_for(tmp_path, {"models": models, "prices_usd_per_1m_tokens": prices}))
    assert ok.status is Status.OK


def test_profile_template_is_a_warning(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "profile.md").write_text("- [Feature 1]\n", encoding="utf-8")
    assert check_profile(ctx_for(tmp_path)).status is Status.WARN
    (tmp_path / "data" / "profile.md").write_text("We sell invoicing to SMBs.\n", encoding="utf-8")
    assert check_profile(ctx_for(tmp_path)).status is Status.OK


def test_openai_key_verified_online(tmp_path: Path) -> None:
    secrets = Secrets(openai_api_key=SecretStr("sk-good"))

    def handler(request: httpx.Request) -> httpx.Response:
        ok = request.headers["Authorization"] == "Bearer sk-good"
        return httpx.Response(200 if ok else 401)

    ctx = ctx_for(tmp_path, secrets=secrets, online=True, handler=httpx.MockTransport(handler))
    assert check_openai_key(ctx).status is Status.OK

    bad = Secrets(openai_api_key=SecretStr("sk-bad"))
    ctx = ctx_for(tmp_path, secrets=bad, online=True, handler=httpx.MockTransport(handler))
    result = check_openai_key(ctx)
    assert result.status is Status.FAIL
    assert "sk-bad" not in result.detail


def test_resend_restricted_key_counts_as_valid(tmp_path: Path) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"name": "restricted_api_key"})

    ctx = ctx_for(
        tmp_path,
        {"email": {"transport": "resend"}},
        secrets=Secrets(resend_api_key=SecretStr("re_x")),
        online=True,
        handler=httpx.MockTransport(handler),
    )
    assert check_email_transport(ctx).status is Status.OK


def test_smtp_needs_host_and_password(tmp_path: Path) -> None:
    assert check_email_transport(ctx_for(tmp_path)).status is Status.FAIL
    config = {"email": {"smtp": {"host": "smtp.mail.io", "username": "u"}}}
    no_pw = check_email_transport(ctx_for(tmp_path, config))
    assert no_pw.status is Status.FAIL
    assert "SMTP_PASSWORD" in no_pw.detail
    with_pw = Secrets(smtp_password=SecretStr("pw"))
    assert check_email_transport(ctx_for(tmp_path, config, secrets=with_pw)).status is Status.OK


def test_sender_dns_placeholder_domain(tmp_path: Path) -> None:
    [result] = check_sender_dns(ctx_for(tmp_path, online=True))
    assert result.status is Status.WARN
    assert "placeholder" in result.detail


@pytest.mark.parametrize(
    ("txt", "expected"),
    [
        (
            {
                "acme.io": ["v=spf1 include:_spf.resend.com ~all"],
                "resend._domainkey.acme.io": ["p=MIGfMA0GCSq"],
                "_dmarc.acme.io": ["v=DMARC1; p=none"],
            },
            {"SPF": Status.OK, "DKIM": Status.OK, "DMARC": Status.OK},
        ),
        (
            {"acme.io": ["v=spf1 -all", "v=spf1 ~all"]},
            {"SPF": Status.FAIL, "DKIM": Status.FAIL, "DMARC": Status.FAIL},
        ),
    ],
)
def test_sender_dns_records(
    tmp_path: Path, txt: dict[str, list[str]], expected: dict[str, Status]
) -> None:
    config = {"email": {"from": "alerts@acme.io", "dkim_selector": "resend"}}
    results = by_name(check_sender_dns(ctx_for(tmp_path, config, online=True, txt=txt)))
    assert {k: v.status for k, v in results.items()} == expected


def test_public_url_localhost_warns(tmp_path: Path) -> None:
    result = check_public_url(ctx_for(tmp_path))
    assert result.status is Status.WARN
    assert "only work on this machine" in result.detail


def test_public_url_online(tmp_path: Path) -> None:
    config = {"email": {"public_base_url": "https://radar.acme.io"}}
    up = httpx.MockTransport(lambda _: httpx.Response(404))
    assert check_public_url(ctx_for(tmp_path, config, online=True, handler=up)).status is Status.OK
    down = httpx.MockTransport(lambda _: httpx.Response(502))
    result = check_public_url(ctx_for(tmp_path, config, online=True, handler=down))
    assert result.status is Status.FAIL
