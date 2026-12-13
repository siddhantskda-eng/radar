"""Display names for enums, shared by the UI and emails."""

from radar.enums import EventType, SourceLabel

TYPE_LABELS = {t: t.value.capitalize() for t in EventType}
# Badge background and text colours (DESIGN.md, "Event type badges").
TYPE_COLORS = {
    EventType.FEATURE: ("#E0E7FF", "#3730A3"),
    EventType.PARTNERSHIP: ("#DCFCE7", "#166534"),
    EventType.PRICING: ("#FEF3C7", "#92400E"),
    EventType.CAMPAIGN: ("#FCE7F3", "#9D174D"),
    EventType.EXPANSION: ("#E0F2FE", "#075985"),
    EventType.FUNDING: ("#EDE9FE", "#5B21B6"),
    EventType.HIRING: ("#F1F5F9", "#334155"),
    EventType.OTHER: ("#F3F4F6", "#4B5563"),
}

LABEL_NAMES = {
    SourceLabel.CHANGELOG: "Changelog",
    SourceLabel.BLOG: "Blog",
    SourceLabel.PRICING: "Pricing",
    SourceLabel.HOMEPAGE: "Homepage",
    SourceLabel.NEWSROOM: "Newsroom",
    SourceLabel.PARTNERS: "Partners",
    SourceLabel.INTEGRATIONS: "Integrations",
    SourceLabel.DOCS: "Docs",
    SourceLabel.JOB_BOARD: "Job board",
    SourceLabel.NEWS_SEARCH: "News search",
    SourceLabel.NEWSLETTER: "Newsletter",
    SourceLabel.OTHER: "Other",
}
