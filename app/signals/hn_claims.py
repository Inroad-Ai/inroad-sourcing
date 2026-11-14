"""What a Hacker News hiring post becomes in the signal model (DESIGN.md
section 19): a source item, the company it mentions, and - only once that
mention is resolved to a domain - a hiring claim about that domain. Pure.

Two kinds of post, each with its own rule version so neither ever retires
the other's claims: a "Who is hiring?" thread post, dated by the month its
thread names, and a job story, whose title ("Acme Is Hiring ...") is a
present-tense statement dated by when it was posted."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.domain.signal_identity import Mention, MentionLink, Resolution, ResolutionStatus
from app.domain.signals import (
    DatePrecision,
    EventDate,
    EventDateBasis,
    EvidenceExcerpt,
    EvidenceKind,
    IdentityAssessment,
    ParticipantBasis,
    PublishedAt,
    PublishedAtSource,
    PublisherRelation,
    SignalCandidate,
    SignalProvider,
    SignalType,
    SourceItem,
    SourceKind,
    site_key,
)
from app.signals.hn import HN_SITE_HOST, HnPost, HnThread


@dataclass(frozen=True)
class ClaimRule:
    """`version` is stored on every signal the rule makes; only a revision
    read under the same version can retire one (DESIGN.md section 9).
    `rule` is stored with the evidence: what makes the text a claim."""

    version: str
    rule: str


# v2: the claim is dated by its thread's month (`thread_month`).
HIRING_CLAIM_VERSION = "hn-header-v2"
HIRING_POST_RULE = "hn.hiring_thread.post_header"
THREAD_POST = ClaimRule(HIRING_CLAIM_VERSION, HIRING_POST_RULE)
JOB_STORY = ClaimRule("hn-job-v1", "hn.job_story.title")


def post_url(item_id: int) -> str:
    return f"https://{HN_SITE_HOST}/item?id={item_id}"


def source_of(post: HnPost, *, observed_at: datetime) -> SourceItem | None:
    """The post as a source item, titled by its header; None for a post whose
    first line has no text to stand as a title."""
    if not post.header.strip():
        return None
    url = post_url(post.item_id)
    return SourceItem(
        provider=SignalProvider.HN_HIRING,
        kind=SourceKind.COMMUNITY_POST,
        url=url,
        normalized_url=url,
        publisher_host=HN_SITE_HOST,
        title=post.header,
        observed_at=observed_at,
        revision_hash=post.revision_hash,
        published_at=(
            PublishedAt(post.posted_at, PublishedAtSource.PROVIDER_ITEM_TIME)
            if post.posted_at
            else None
        ),
    )


def mention_of(post: HnPost) -> Mention | None:
    """The company a parsed post names, with its links; None when the post
    names no company."""
    if post.company_name is None:
        return None
    return Mention(
        name=post.company_name,
        links=tuple(
            MentionLink(
                url=link.url,
                host=link.host,
                board_provider=link.board.provider.value if link.board else None,
                board_token=link.board.token if link.board else None,
            )
            for link in post.links
        ),
    )


def thread_event_date(post: HnPost, thread: HnThread) -> EventDate:
    """A thread post's date: the month its own thread is for. Raises
    ValueError for a post of another thread."""
    if post.thread_id != thread.item.id or thread.item.title is None:
        raise ValueError("a hiring claim is dated by the post's own thread")
    return EventDate(
        start=thread.month,
        precision=DatePrecision.MONTH,
        basis=EventDateBasis.THREAD_MONTH,
        evidence=thread.item.title,
    )


def job_event_date(post: HnPost) -> EventDate | None:
    """A job story's date: the day it was posted, since "is hiring" is said
    of then. None when the API gave no time."""
    if post.posted_at is None:
        return None
    return EventDate(
        start=post.posted_at.date(),
        precision=DatePrecision.DAY,
        basis=EventDateBasis.RELATIVE_TO_PUBLICATION,
        evidence=post.header,
    )


def hiring_claim(
    post: HnPost,
    event_date: EventDate,
    rule: ClaimRule,
    source: SourceItem,
    resolution: Resolution,
) -> SignalCandidate:
    """The post's claim that the company it names is hiring, about the domain
    `resolution` resolved that name to. Raises ValueError for any decision
    other than a resolution: a name alone never becomes a domain."""
    if resolution.status is not ResolutionStatus.RESOLVED or resolution.domain is None:
        raise ValueError("a hiring claim needs a resolved domain")
    if post.company_name is None:
        raise ValueError("a hiring claim needs the company the post names")
    return SignalCandidate(
        domain=resolution.domain,
        signal_type=SignalType.HIRING_ANNOUNCEMENT,
        identity=IdentityAssessment(
            domain=resolution.domain,
            publisher_relation=PublisherRelation.THIRD_PARTY,
            participant_basis=ParticipantBasis.NAMED_SUBJECT,
            matched_alias=post.company_name,
            company_site=site_key(resolution.domain),
        ),
        source=source,
        title=post.header,
        classifier_version=rule.version,
        event_date=event_date,
        evidence=(
            EvidenceExcerpt(
                text=post.header,
                kind=EvidenceKind.BODY_TEXT,
                matched_rule=rule.rule,
                revision_hash=source.revision_hash,
            ),
        ),
    )
