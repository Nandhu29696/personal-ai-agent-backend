"""Rule-based email triage. Works without a model; uses the mailbox's own sorting first
(Gmail category labels, Outlook's Focused/Other)."""

import re

CATEGORIES = ("needs_reply", "bills", "updates", "low_priority", "other")

_BILL = re.compile(
    r"\b(invoice|bill|billing|payment (is )?due|amount due|statement|direct debit|"
    r"receipt|renewal|overdue|balance)\b", re.I)
_AUTOMATED = re.compile(
    r"(no-?reply|do-?not-?reply|notifications?|mailer|newsletter|news@|info@|updates?@|"
    r"alerts?@|support@|billing@|accounts?@|team@|hello@)", re.I)
_REQUEST = re.compile(
    r"(\?|\bcan you\b|\bcould you\b|\bplease\b|\blet me know\b|\bby (mon|tues|wednes|thurs|"
    r"fri|satur|sun)day\b|\bdeadline\b|\bwhen can\b|\bare you (free|able)\b)", re.I)
_LOW_LABELS = {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS", "SPAM"}
# Automated mail: Gmail's Updates tab, or Outlook's "Other" (not Focused) inbox.
_AUTOMATED_LABELS = {"CATEGORY_UPDATES", "OUTLOOK_OTHER"}


def categorize(from_addr: str | None, subject: str, snippet: str, label_ids: list[str]) -> str:
    labels = set(label_ids)
    text = f"{subject} {snippet}"
    sender = from_addr or ""
    if labels & _LOW_LABELS:
        return "low_priority"
    if _BILL.search(text):
        return "bills"
    automated = bool(_AUTOMATED.search(sender)) or bool(labels & _AUTOMATED_LABELS)
    if automated:
        return "updates"
    if _REQUEST.search(text):
        return "needs_reply"
    return "other"
