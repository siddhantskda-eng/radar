"""Discover stage: find a competitor's sources and store them as `proposed`, each with a
one-line reason, for the user to approve (only approved sources are fetched).

It runs only for the competitors a run names (`pipeline.discover`: on adding a
competitor, "Find more sources", `radar discover`), never on a schedule. The run id is
part of the item key, so asking again runs discovery again. URLs the competitor already
has, in any status (a rejected source stays rejected), are not proposed again.
"""

from __future__ import annotations

import structlog
from sqlmodel import Session, select

from radar.db import repo
from radar.db.models import Competitor, Run, Source
from radar.enums import SourceStatus
from radar.llm.discovery_agent import discover
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)


class DiscoverStage:
    name = "discover"
    version = "1"
    needs_llm = False  # works without a model: candidates are proposed by rule
    uses_llm = True  # the agent, when a model is configured
    needs_mailer = False

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        ids = [int(i) for i in ctx.params.get("discover_ids") or []]
        return [f"competitor:{cid}:{run.id}" for cid in ids]

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        competitor_id = int(item_key.split(":")[1])
        with Session(ctx.engine) as session:
            competitor = session.get(Competitor, competitor_id)
            if competitor is None:
                return StageResult(detail="competitor removed")
            name, domain = competitor.name, competitor.domain

        found = await discover(
            ctx.fetcher, ctx.llm, name=name, domain=domain, settings=ctx.settings, stage=self.name
        )
        added = 0
        with Session(ctx.engine) as session:
            known = {
                u.lower()
                for u in session.exec(
                    select(Source.url).where(Source.competitor_id == competitor_id)
                ).all()
            }
            for p in found.proposals:
                try:
                    url = repo.normalize_url(p.url)
                except repo.RepoError:
                    continue
                if url.lower() in known:
                    continue
                known.add(url.lower())
                repo.add_source(
                    session,
                    competitor_id=competitor_id,
                    url=url,
                    kind=p.kind,
                    method=p.method,
                    label=p.label,
                    status=SourceStatus.PROPOSED,
                    reason=p.reason,
                )
                added += 1
        how = "agent" if found.used_agent else "rules"
        log.info("discovered", competitor_id=competitor_id, proposed=added, by=how,
                 notes=found.notes)  # fmt: skip
        detail = f"{added} sources proposed (by {how})"
        if found.notes:
            detail += "; " + "; ".join(found.notes)
        return StageResult(detail=detail, counts={"proposed": added})
