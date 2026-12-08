"""DALYN entry point.

One pass over the source folder of every enabled mailbox, up to a batch per
mailbox. Reads, OCRs, classifies, takes each email as far into STAC as the
stac switches allow, and logs. With mailbox_actions.tag_enabled it also puts
"DALYN: ..." Outlook categories on each email: red while DALYN has it and
when filed, green when a person needs to look. With move_enabled, filed mail
moves to the done folder and everything else stays where it is.

Two outputs per run:
    logs/dalyn.log                   what happened, for Nick
    logs/decisions_<run stamp>.csv   one row per attachment, for the reviewer

Subject and body are read in memory for UCN extraction and, on Highlands and
Hardee cases, for finding STAC's defendant by name. They are never written to
either output because they carry defendant names.
"""

import argparse
import base64
import binascii
import csv
import shutil
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from typing import NamedTuple

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

# src/ modules import each other flat (from exceptions import ...), so the
# path insert above has to run before any of these.
import classifier  # noqa: E402
from alert import report_failure, report_success  # noqa: E402
import ocr  # noqa: E402
import ucn  # noqa: E402
from config_loader import load_config  # noqa: E402
from exceptions import DocumentProblem, GraphAuthError, MessageGone, ServiceUnreachable, SystemProblem  # noqa: E402
from graph_client import GraphClient  # noqa: E402
from logger import get_logger, setup_logging  # noqa: E402
from models import EmailDecision, Outcome, ReviewTag, StacResult  # noqa: E402
from tagging import (  # noqa: E402
    mark_processing,
    mark_queued,
    mark_saving,
    move_email,
    needs_handling,
    tag_email,
    was_interrupted,
)
from recheck import is_waiting, latest_slot, received_local, should_wait  # noqa: E402
from stac import CaseNotFound, PartiallyEntered, SaveMayHaveHappened, StacRunner  # noqa: E402

logger = get_logger("main")

# Reviewer CSV, one row per attachment. The reviewer joins to STAC on ucn.
# Nothing in these columns may come from subject or body text except the
# UCNs themselves. ucn_body and ucn_document can hold several UCNs,
# space separated, when the text names more than one case. matched_line is deliberately left out: title lines can
# carry party names, and diag.py shows the line when someone needs it.
CSV_COLUMNS = (
    "mailbox",
    "message_id",
    "received_utc",
    "email_number",
    "email_type",
    "attachment",
    "email_decision",
    "email_reason",
    "attachment_name",
    "size_bytes",
    "ucn",
    "ucn_source",
    "ucn_subject",
    "ucn_body",
    "ucn_document",
    "ucn_conflict",
    "text_source",
    "ocr_retry",
    "char_count",
    "classified_type",
    "classified_subtype",
    "match",
    "matched_phrase",
    "rule_row",
    "outcome",
    "reason",
    "stac_result",
    "stac_reason",
)

# A real PDF starts with %PDF-. The spec tolerates junk before the header,
# so look in the first KB rather than at byte 0. Content-Type from Graph is
# not trusted: senders' mail clients label PDFs as octet-stream constantly.
PDF_MAGIC = b"%PDF-"
PDF_HEADER_WINDOW = 1024

# Counties this office files in. ucn.py reads Highlands and Hardee in their
# own AXMX long form and their short forms, so a case number from any other
# county is a cited case or a misread, and goes to a person.
#   53 Polk, 25 Hardee, 28 Highlands
SUPPORTED_COUNTY_CODES = frozenset({"53", "25", "28"})

# Where any attachment goes that has a usable case number but matched no
# rule. Cover letters and similar one-off correspondence vary too much to
# write rules for, so they are entered on the case and sorted out inside STAC
# rather than handed back to a person in Outlook.
#
# Both halves are the string "PLS RVW", read off STAC's matrix dialog on
# 1 Oct 2026. It is one Type whose Subtype has the same name, not Type PLS
# with Subtype RVW. _apply_review_pair can override both from config, and
# config_loader will not let an override reach live STAC.
PLS_RVW_TYPE = "PLS RVW"
PLS_RVW_SUBTYPE = "PLS RVW"


def _apply_review_pair(config: dict) -> None:
    """Point the no-rule Type/Subtype at whatever this instance actually has.

    Module-level rather than threaded through every caller on purpose. Five
    functions reference this pair for one line of text each, and passing
    config into all of them to carry two strings is a worse trade than two
    globals written once before any message is read.
    """
    global PLS_RVW_TYPE, PLS_RVW_SUBTYPE
    stac = config.get("stac", {})
    PLS_RVW_TYPE = stac.get("review_type") or PLS_RVW_TYPE
    PLS_RVW_SUBTYPE = stac.get("review_subtype") or PLS_RVW_SUBTYPE

# Anything bigger is skipped rather than OCR'd. Arbitrary; revisit once the
# dry run shows what real filings weigh.
MAX_PDF_BYTES = 25 * 1024 * 1024


class EmailType:
    SINGLE = "SINGLE"
    MULTIPLE = "MULTIPLE"
    NONE = "NONE"


class TextSource:
    EMBEDDED = "embedded"
    OCR = "ocr"


EXIT_OK = 0
EXIT_SYSTEM_PROBLEM = 1
EXIT_CONFIG_PROBLEM = 2

# How many emails in a row may fail inside STAC before the pass gives up.
# One email with an odd page should not end a run; STAC being down should.
# Reset by any email that gets through.
MAX_CONSECUTIVE_STAC_FAILURES = 5

# --watch: stop after this many passes in a row fail with a SystemProblem.
# One Graph hiccup should not end a watch; three in a row means something
# is actually down.
MAX_CONSECUTIVE_FAILURES = 3
MIN_WATCH_SECONDS = 10

# --watch outside working hours: the longest single sleep. Waking every ten
# minutes to check the clock again means a clock change, or the PC waking
# from sleep, is noticed within that long instead of after a stale sleep.
MAX_IDLE_SLEEP = 600


class WorkingHours(NamedTuple):
    """When --watch may start a pass: weekdays, from start up to end.

    A pass that starts before end is left to finish, even if it runs past.
    """

    start: clock_time
    end: clock_time


def _parse_hours(text: str) -> WorkingHours:
    """Read --hours, such as 07:00-17:00.

    Raises:
        argparse.ArgumentTypeError: If it is not two HH:MM times, start first.
    """
    try:
        start_text, end_text = text.split("-")
        start = datetime.strptime(start_text.strip(), "%H:%M").time()
        end = datetime.strptime(end_text.strip(), "%H:%M").time()
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected HH:MM-HH:MM, such as 07:00-17:00, not {text!r}")
    if start >= end:
        raise argparse.ArgumentTypeError(f"the start must be before the end, not {text!r}")
    return WorkingHours(start, end)


def _next_working_time(now: datetime, hours: WorkingHours) -> datetime | None:
    """Return when the next pass may start, or None if one may start now.

    Weekends are off. Before start waits for start the same day; from end
    on waits for start the next day, and a Saturday or Sunday that lands
    on moves on to Monday.
    """
    if now.weekday() < 5 and hours.start <= now.time() < hours.end:
        return None
    day = now.date() if now.weekday() < 5 and now.time() < hours.start else now.date() + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, hours.start)


def _wait_for_working_hours(hours: WorkingHours | None) -> None:
    """Sleep until a pass may start. Returns at once when it already may.

    Logs once when the wait begins, not every time it wakes to check.
    """
    if hours is None:
        return
    announced = False
    while (resume := _next_working_time(datetime.now(), hours)) is not None:
        if not announced:
            logger.info("Outside working hours, next pass at %s", resume.strftime("%a %H:%M"))
            announced = True
        remaining = (resume - datetime.now()).total_seconds()
        time.sleep(min(MAX_IDLE_SLEEP, max(1.0, remaining)))


def _is_pdf(data: bytes) -> bool:
    return PDF_MAGIC in data[:PDF_HEADER_WINDOW]


def _read_and_classify(pdf_bytes: bytes, label: str, rules: list):
    """Read and classify as _first_reads does, then one last try if nothing matched.

    The last try OCRs the first pages with the underline cleanup off and is
    kept only if it matches a rule. Otherwise everything _first_reads
    returned is returned unchanged, so a document that matched before, or
    went to Manual Review before, still does. See ocr.ocr_without_cleanup
    for the document that needed it.

    UCNs the last try finds go after the earlier ones: its text is rougher,
    so it does not get first say on the case number.

    Returns and raises as _first_reads. retried is also True when the last
    try is what matched.
    """
    text, source, result, retried, document_ucns, document_refs = _first_reads(pdf_bytes, label, rules)
    if result.matched_phrase:
        return text, source, result, retried, document_ucns, document_refs

    try:
        raw_text = ocr.ocr_without_cleanup(pdf_bytes, label)
    except DocumentProblem as error:
        logger.info("%s: OCR without the underline cleanup failed, keeping the earlier result (%s)", label, error)
        return text, source, result, retried, document_ucns, document_refs

    raw_result = classifier.classify(rules, raw_text)
    if not raw_result.matched_phrase:
        logger.info("%s: no rule matched without the underline cleanup either", label)
        return text, source, result, retried, document_ucns, document_refs

    logger.info("%s: matched rules row %s only with the underline cleanup off", label, raw_result.rule_row)
    raw_ucns = ucn.find_all(raw_text)
    document_ucns = list(dict.fromkeys(document_ucns + raw_ucns))
    document_refs = list(dict.fromkeys(document_refs + ucn.find_document_refs(raw_text, raw_ucns)))
    return raw_text, TextSource.OCR, raw_result, True, document_ucns, document_refs


def _first_reads(pdf_bytes: bytes, label: str, rules: list):
    """Extract text, classify, and find the document UCN. Mirrors review_batch.py.

    If the embedded text matched no rule at all, retry once through forced
    OCR and keep that result. Safety-net hits are not retried, because the
    batch 10 numbers were measured without that.

    label names the attachment in OCR's log lines and errors. It is a
    position such as "attachment 1 of 2", never the filename: senders name
    files after the defendant.

    Document UCNs are collected from both the embedded text and, if it ran,
    the OCR retry, since forced OCR reads only the first FORCE_OCR_PAGE_LIMIT
    pages and the embedded layer may have a corrupt caption.

    Returns:
        (text, text_source, ClassificationResult, retried, document_ucns,
        document_refs)
        document_ucns is every distinct full UCN found, in order.
        document_refs is every Highlands or Hardee case found, in any form.

    Raises:
        DocumentProblem: If the first extraction cannot produce usable text.
        SystemProblem: If Tesseract is unavailable.
    """
    text, source = ocr.extract_text(pdf_bytes, label)
    result = classifier.classify(rules, text)
    document_ucns = ucn.find_all(text)
    document_refs = ucn.find_document_refs(text, document_ucns)

    if result.matched_phrase or source != TextSource.EMBEDDED:
        return text, source, result, False, document_ucns, document_refs

    try:
        text, source = ocr.extract_text(pdf_bytes, label, force_ocr=True)
    except DocumentProblem as error:
        logger.info("%s: OCR retry failed, keeping embedded result (%s)", label, error)
        return text, source, result, True, document_ucns, document_refs

    result = classifier.classify(rules, text)
    retry_ucns = ucn.find_all(text)
    document_ucns = list(dict.fromkeys(retry_ucns + document_ucns))
    document_refs = list(dict.fromkeys(ucn.find_document_refs(text, retry_ucns) + document_refs))
    return text, source, result, True, document_ucns, document_refs


def _finish(row: dict, outcome: str, reason: str = "") -> dict:
    row["outcome"] = outcome
    row["reason"] = reason
    return row


def _process_attachment(
    attachment: dict,
    rules: list,
    base_row: dict,
    subject_ucn: str | None,
    body_ucns: list[str],
    label: str,
) -> dict:
    """Build one CSV row for one attachment. DocumentProblems become rows.

    label is the attachment's position, used in place of its filename
    anywhere the attachment is logged.

    SystemProblem is not caught here. A missing Tesseract is not a fact about
    this attachment and must stop the run.
    """
    row = dict.fromkeys(CSV_COLUMNS, "")
    row.update(base_row)

    name = attachment.get("name") or "(unnamed)"
    size = attachment.get("size") or 0
    row["attachment_name"] = name
    row["size_bytes"] = size
    row["ucn_subject"] = subject_ucn or ""
    row["ucn_body"] = " ".join(body_ucns)

    # Filled now so early-exit rows (NON_PDF, TOO_LARGE, UNREADABLE) still
    # carry a UCN for the reviewer to join on, when the email names one case.
    email_choice, _ = ucn.choose_ucn(subject_ucn, body_ucns, [])
    if email_choice:
        row["ucn"], row["ucn_source"] = email_choice

    if size > MAX_PDF_BYTES:
        return _finish(row, Outcome.TOO_LARGE, f"Over {MAX_PDF_BYTES // 1024 // 1024} MB")

    encoded = attachment.get("contentBytes")
    if not encoded:
        return _finish(row, Outcome.UNREADABLE, "Graph returned no content for this attachment")

    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return _finish(row, Outcome.UNREADABLE, "Attachment content is not valid base64")

    if not _is_pdf(data):
        content_type = attachment.get("contentType") or "unknown"
        return _finish(row, Outcome.NON_PDF, f"No PDF header (Graph says {content_type})")

    try:
        text, source, result, retried, document_ucns, document_refs = _read_and_classify(
            data, label, rules
        )
    except DocumentProblem as error:
        return _finish(row, Outcome.UNREADABLE, f"Could not read the PDF: {error}")

    # Carried out of band so STAC can write the file to disk later. Stripped
    # before the CSV is written, since these are megabytes of PDF.
    row["_bytes"] = data
    row["_text"] = text

    row["text_source"] = source
    row["ocr_retry"] = "YES" if retried else ""
    row["char_count"] = len(text)
    row["matched_phrase"] = result.matched_phrase or ""
    row["rule_row"] = result.rule_row or ""
    if result.matched_phrase:
        row["match"] = "FUZZY %.0f%%" % (result.similarity * 100) if result.is_fuzzy else "EXACT"
    if result.is_classified:
        row["classified_type"] = result.document_type
        row["classified_subtype"] = result.document_subtype

    chosen, conflict = ucn.choose_ucn(subject_ucn, body_ucns, document_ucns, document_refs)
    row["ucn_document"] = " ".join(
        ucn.document_labels(document_ucns, document_refs, chosen[0] if chosen else None)
    )
    row["ucn_conflict"] = "YES" if conflict else ""
    if chosen:
        row["ucn"], row["ucn_source"] = chosen
    else:
        row["ucn"] = row["ucn_source"] = ""

    if conflict:
        return _finish(row, Outcome.UCN_CONFLICT, conflict)

    if not row["ucn"]:
        if document_refs:
            return _finish(
                row,
                Outcome.NO_UCN,
                "No UCN on the email, and the document names its case only in a "
                "short form with no county, so there is nothing to search by",
            )
        return _finish(row, Outcome.NO_UCN, "No UCN in subject, body or document")

    county = row["ucn"][:2]
    if county not in SUPPORTED_COUNTY_CODES:
        return _finish(
            row,
            Outcome.UCN_OTHER_COUNTY,
            f"Case number starts {county}, not Polk, Highlands or Hardee.",
        )

    if not result.is_classified:
        # It has a case number, so it can go on the right case. What it is
        # gets decided by a person inside STAC.
        if result.matched_phrase:
            reason = f"Only safety-net row {result.rule_row} matched, no Type or Subtype"
        else:
            reason = "No rule matched"
        row["classified_type"] = PLS_RVW_TYPE
        row["classified_subtype"] = PLS_RVW_SUBTYPE
        return _finish(
            row,
            Outcome.PLS_RVW,
            f"{reason}; entering under {PLS_RVW_TYPE}/{PLS_RVW_SUBTYPE} for review in STAC",
        )

    notes = []
    if result.is_fuzzy:
        notes.append("Fuzzy match, check by hand")
    if row["ucn_source"] == "document":
        notes.append("UCN from the document only")
    return _finish(row, Outcome.WOULD_ENTER, "; ".join(notes))


def _email_row(base_row: dict, subject_ucn: str | None, body_ucns: list[str]) -> dict:
    """One row standing for a whole email, for NO_FILES, GONE and INTERRUPTED."""
    row = dict.fromkeys(CSV_COLUMNS, "")
    row.update(base_row)
    row["ucn_subject"] = subject_ucn or ""
    row["ucn_body"] = " ".join(body_ucns)
    chosen, _ = ucn.choose_ucn(subject_ucn, body_ucns, [])
    if chosen:
        row["ucn"], row["ucn_source"] = chosen
    return row


def _interrupted_rows(mailbox: str, message: dict) -> list[dict]:
    """The single INTERRUPTED row for an email held without being read.

    The case number comes from the subject and body only, which are already
    in hand. It is what the person needs to look the case up in STAC, and
    reading the attachments would mean doing the very work being held back.
    """
    subject, body_text = _email_text(message)
    base_row = {
        "mailbox": mailbox,
        "message_id": message["id"],
        "received_utc": message.get("receivedDateTime", ""),
    }
    row = _email_row(base_row, ucn.find_ucn("", subject=subject), ucn.find_all(body_text))
    return [_finish(row, Outcome.INTERRUPTED, "Still tagged Saving from an earlier run")]


def _email_text(message: dict) -> tuple[str, str]:
    """Return (subject, body) of a message. Held in memory only, never logged.

    Full body as plain text (list_messages asks for it). bodyPreview, the
    first 255 characters, only as a fallback if the body did not come back.
    """
    subject = message.get("subject") or ""
    body = (message.get("body") or {}).get("content") or message.get("bodyPreview") or ""
    return subject, body


def _process_message(
    client: GraphClient, mailbox: str, message: dict, rules: list, source_folder_id: str
) -> list[dict]:
    """Return one CSV row per attachment, or a single NO_FILES or GONE row.

    Subject and body are read here only to pull UCNs out of them, and
    are then dropped. They never reach the log or the CSV. _enter_in_stac
    reads them again from the message for the name check.

    The message is checked to still be in the source folder before anything
    is read. Anyone with access to the mailbox can move or delete mail while
    a pass is running; such a message is GONE and skipped, never an error.
    Other Graph failures (SystemProblem) are not caught and stop the pass.
    """
    message_id = message["id"]
    received = message.get("receivedDateTime", "")

    subject, body_text = _email_text(message)
    subject_ucn = ucn.find_ucn("", subject=subject)
    body_ucns = ucn.find_all(body_text)

    base_row = {"mailbox": mailbox, "message_id": message_id, "received_utc": received}

    try:
        current_folder = client.get_parent_folder_id(mailbox, message_id)
        if current_folder != source_folder_id:
            raise MessageGone("moved to another folder")
        attachments = client.get_attachments(mailbox, message_id)
    except MessageGone as error:
        logger.info("%s: GONE, skipped (%s)", received, error)
        row = _email_row(base_row, subject_ucn, body_ucns)
        return [_finish(row, Outcome.GONE, f"Left the folder before DALYN read it: {error}")]

    if not attachments:
        # hasAttachments was true (list_messages filters on it) but nothing
        # usable came back. Usually an item attachment: a forwarded email
        # carrying the PDF, which get_attachments does not open yet.
        row = _email_row(base_row, subject_ucn, body_ucns)
        logger.info(
            "%s: no file attachments, likely a forwarded item | subject ucn %s | body ucn %s",
            received,
            subject_ucn or "-",
            " ".join(body_ucns) or "-",
        )
        return [_finish(row, Outcome.NO_FILES, "No file attachments; item attachments not read yet")]

    labels = [f"attachment {position} of {len(attachments)}" for position in range(1, len(attachments) + 1)]
    rows = [
        _process_attachment(attachment, rules, base_row, subject_ucn, body_ucns, label)
        for attachment, label in zip(attachments, labels)
    ]

    for row, label in zip(rows, labels):
        logger.info(
            "%s | %s | %s %s/%s | ucn %s (from %s) | subject %s | body %s | document %s",
            received,
            label,
            row["outcome"],
            row["classified_type"] or "-",
            row["classified_subtype"] or "-",
            row["ucn"] or "-",
            row["ucn_source"] or "none",
            row["ucn_subject"] or "-",
            row["ucn_body"] or "-",
            row["ucn_document"] or "-",
        )

    return rows


# Outcomes that would be entered into STAC.
ENTERABLE = frozenset({Outcome.WOULD_ENTER, Outcome.PLS_RVW})


def _decide_email(rows: list[dict], email_number: int, keep_decision: bool = False) -> str:
    """Stamp the email-level decision onto every row of one email.

    Returns the one-line summary that gets logged for the email.
    """
    if keep_decision:
        # STAC has already had its say and may have downgraded the email.
        # Re-deciding from the attachment outcomes would undo that.
        decision = rows[0]["email_decision"]
        reason = rows[0]["email_reason"]
        total = len(rows) if rows[0]["attachment"] else 0
        label = (
            f"{rows[0]['email_type']} ({total} attachment{'s' if total != 1 else ''})"
            if total
            else rows[0]["email_type"]
        )
        return f"Email {email_number}: {label} -> {decision}. {reason}"

    outcomes = [row["outcome"] for row in rows]

    if outcomes == [Outcome.GONE]:
        email_type, decision, reason = EmailType.NONE, EmailDecision.GONE, "Left the folder before it was read"
    elif outcomes == [Outcome.NO_FILES]:
        email_type, decision, reason = EmailType.NONE, EmailDecision.MANUAL_REVIEW, "No file attachments"
    elif outcomes == [Outcome.INTERRUPTED]:
        email_type, decision, reason = (
            EmailType.NONE,
            EmailDecision.MANUAL_REVIEW,
            "Interrupted around Save on an earlier run; check STAC, then clear the tag",
        )
    else:
        email_type = EmailType.SINGLE if len(rows) == 1 else EmailType.MULTIPLE
        blocking = [row for row in rows if row["outcome"] not in ENTERABLE]
        if not blocking:
            decision = EmailDecision.UPLOAD
            routed = sum(1 for row in rows if row["outcome"] == Outcome.PLS_RVW)
            if len(rows) == 1:
                reason = "Attachment would enter"
                if routed:
                    reason += f" under {PLS_RVW_TYPE}/{PLS_RVW_SUBTYPE}"
            else:
                reason = (
                    "Both attachments would enter" if len(rows) == 2
                    else f"All {len(rows)} attachments would enter"
                )
                if routed:
                    reason += f" ({routed} under {PLS_RVW_TYPE}/{PLS_RVW_SUBTYPE})"
        else:
            decision = EmailDecision.MANUAL_REVIEW
            counts = Counter(row["outcome"] for row in blocking)
            held = ", ".join(f"{count} {outcome}" for outcome, count in counts.most_common())
            if len(rows) == 1:
                reason = f"Attachment is {rows[0]['outcome']}"
            else:
                reason = f"{len(rows) - len(blocking)} of {len(rows)} would enter; held back by {held}"

    total = len(rows) if email_type != EmailType.NONE else 0
    for position, row in enumerate(rows, start=1):
        row["email_number"] = email_number
        row["email_type"] = email_type
        row["attachment"] = f"{position} of {total}" if total else ""
        row["email_decision"] = decision
        row["email_reason"] = reason

    label = f"{email_type} ({total} attachment{'s' if total != 1 else ''})" if total else email_type
    return f"Email {email_number}: {label} -> {decision}. {reason}"


# Windows caps a path at 260 characters, terminator included, unless long
# paths are switched on in the registry. Past that, opening the file fails
# with "No such file or directory". A clerk once put a whole ruling in an
# order's filename and the temp path reached 270, stopping the watch.
MAX_UPLOAD_PATH = 259
# Room left on top of the cap, so a slightly deeper install folder on another
# machine does not land right on the edge.
UPLOAD_PATH_MARGIN = 9
# Below this many characters of the original name, the cut name no longer
# says what the document is, so the folder is too deep to work from.
MIN_UPLOAD_STEM = 20
WINDOWS_BAD_CHARACTERS = frozenset('<>:"/\\|?*')


def _upload_name(name: str, prefix: str, work_dir: Path) -> str:
    """Make an attachment name safe to write under work_dir on Windows.

    Swaps characters Windows refuses in a filename for underscores, drops the
    trailing dots and spaces Windows silently strips, and cuts the part before
    the extension so the full path stays under the 260 character limit. The
    cut is sized from work_dir's real length, so a deeper install folder gets
    a shorter name instead of a crash.

    Args:
        name: the attachment's filename as the sender sent it.
        prefix: the email and position prefix, kept whole so names stay unique.
        work_dir: the folder the file will be written to.

    Returns:
        The filename to use, prefix included.

    Raises:
        SystemProblem: work_dir is so deep that not even a short name fits.
    """
    cleaned = "".join(
        "_" if character in WINDOWS_BAD_CHARACTERS or ord(character) < 32 else character
        for character in name.strip()
    )
    suffix = Path(cleaned).suffix
    # A long "suffix" is a dot inside the title, not an extension. Keep it in
    # the stem so it gets trimmed with the rest.
    if len(suffix) > 10:
        suffix = ""
    stem = cleaned[: len(cleaned) - len(suffix)] if suffix else cleaned

    # +1 for the separator between work_dir and the filename.
    budget = MAX_UPLOAD_PATH - UPLOAD_PATH_MARGIN - len(str(work_dir.resolve())) - 1
    room = budget - len(prefix) - len(suffix)
    if room < MIN_UPLOAD_STEM:
        raise SystemProblem(
            f"The temp folder path is {len(str(work_dir.resolve()))} characters, "
            "too deep to write attachments under Windows' path limit. "
            "Move the project to a shorter folder or enable long paths."
        )

    stem = stem[:room].rstrip(". ") or "attachment"
    return f"{prefix}{stem}{suffix}"


def _stac_documents(rows: list[dict], work_dir: Path, email_number: int) -> list:
    """Write this email's enterable attachments to disk for Selenium.

    Selenium uploads from a file path, so the bytes held in memory have to
    land somewhere first. Files are named with the email number so two
    attachments called Order.pdf on different emails cannot collide.

    Returns:
        (path, document_type, subtype) per attachment, in email order.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    documents = []

    for position, row in enumerate(rows, start=1):
        if row["outcome"] not in ENTERABLE:
            continue
        target = work_dir / _upload_name(
            row["attachment_name"], f"{email_number:04d}_{position}_", work_dir
        )
        target.write_bytes(row["_bytes"])
        documents.append((target, row["classified_type"], row["classified_subtype"]))

    return documents


def _enter_in_stac(
    runner,
    rows: list[dict],
    work_dir: Path,
    email_number: int,
    message: dict,
    max_business_days: int,
    before_save: Callable[[], bool] | None = None,
) -> bool:
    """Put one email's documents into STAC and record the result on each row.

    When STAC has no case with the number, the email is WAITING if the case
    may just not be built yet (recheck.should_wait), and FAILED if it has
    waited max_business_days or its year says the number is a typo.

    Only called for an email already decided UPLOAD, so every enterable
    attachment goes or none does.

    The message is passed for its subject and body, which the Highlands and
    Hardee name check searches for STAC's defendant.

    before_save is asked right before each Save click. When it says no, a
    person moved the email mid-way, and it is recorded GONE: it is theirs
    now, and nothing of it was saved. If part of it was already saved, STAC
    raises PartiallyEntered instead and the email goes to a person.

    A STAC failure is recorded against this email and the pass carries on.
    One email with a page that will not settle should not end a run, and
    stopping would leave the rest of the Inbox untouched with no record of
    why. The caller counts consecutive failures and stops when STAC is
    plainly down rather than merely awkward.

    Returns:
        True when the email got through, False when it did not.
    """
    documents = _stac_documents(rows, work_dir, email_number)
    if not documents:
        return True

    enterable = [row for row in rows if row["outcome"] in ENTERABLE]
    ucn_value = enterable[0]["ucn"]
    # Any one document's text will do for the defendant check; the longest is
    # the most likely to carry a readable caption.
    document_text = max((row.get("_text") or "" for row in enterable), key=len)
    subject, body = _email_text(message)

    try:
        runner.enter_email(ucn_value, documents, document_text, subject, body, before_save=before_save)
    except MessageGone as error:
        for row in rows:
            row["email_decision"] = EmailDecision.GONE
            row["email_reason"] = f"Moved by a person while DALYN worked on it, not saved: {error}"
        logger.warning("Email %s: %s. Not saved.", email_number, error)
        # Not STAC's failure, so it does not count towards giving up.
        return True
    except SaveMayHaveHappened as error:
        _mark_stac(enterable, StacResult.UNKNOWN, str(error))
        logger.error("Email %s: %s", email_number, error)
        return False
    except PartiallyEntered as error:
        # Some boxes are already saved. STAC_FAILED reads as "nothing filed,
        # clear the tag to retry", and a retry would file those boxes twice,
        # so this gets the tag that says look in STAC first. The reason names
        # what is already in.
        _mark_stac(enterable, StacResult.UNKNOWN, str(error))
        logger.error("Email %s: %s", email_number, error)
        return False
    except CaseNotFound as error:
        if should_wait(ucn_value, received_local(message), datetime.now(), max_business_days):
            _mark_stac(enterable, StacResult.WAITING, str(error))
            logger.info("Email %s: not filed yet, waiting for STAC to have the case. %s", email_number, error)
        else:
            _mark_stac(enterable, StacResult.FAILED, f"{error} Not waiting: too old, or the year is not a new case.")
            logger.info("Email %s: not filed, %s Not waiting any longer.", email_number, error)
        # Like any document problem, not STAC being down.
        return True
    except DocumentProblem as error:
        _mark_stac(enterable, StacResult.FAILED, str(error))
        logger.info("Email %s: not filed, %s", email_number, error)
        # The document's own problem, not STAC's. It does not count towards
        # giving up, because the next email may be perfectly fine.
        return True
    except SystemProblem as error:
        _mark_stac(enterable, StacResult.FAILED, f"STAC failed: {error}")
        logger.error("Email %s: STAC failed, moving on. %s", email_number, error)
        return False
    else:
        session = runner.session
        if session.save_enabled:
            done = StacResult.ENTERED
        elif session.upload_enabled:
            done = StacResult.REACHED_SAVE
        else:
            done = StacResult.REHEARSED
        _mark_stac(enterable, done, "")
        return True


def _mark_stac(rows: list[dict], result: str, reason: str) -> None:
    """Record the STAC outcome on every row, and downgrade the email if it failed."""
    for row in rows:
        row["stac_result"] = result
        row["stac_reason"] = reason

    # WAITING too: nothing was filed, so it must not count as an upload.
    if result in (StacResult.FAILED, StacResult.UNKNOWN, StacResult.WAITING):
        for row in rows:
            row["email_decision"] = EmailDecision.MANUAL_REVIEW
            row["email_reason"] = reason


def _write_csv(rows: list[dict], path: Path) -> None:
    # utf-8-sig so Excel opens it without mangling anything non-ASCII.
    # extrasaction drops the _bytes and _text keys, which are megabytes of
    # PDF and the document's full text, neither of which belongs in a CSV.
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _log_mailbox_table(
    mailboxes: list[str], emails: list[dict], listed: Counter, moved: Counter
) -> None:
    """Log one line per mailbox: listed, upload, review, moved, gone, waiting.

    Counts emails, not attachments. Upload means the email went (or, before
    Save is on, would go) into STAC whole; review means a person has it;
    waiting means STAC had no case yet and DALYN will search again, so it is
    not counted under review. A mailbox that listed nothing still gets its
    row of zeros, which is the point: an empty folder and a broken one look
    different here.

    Args:
        mailboxes: Enabled mailboxes, in config order.
        emails: The first row of each email, carrying the email decision.
        listed: Emails listed per mailbox this pass.
        moved: Emails moved to the done folder per mailbox this pass.
    """
    decisions = Counter((row["mailbox"], row["email_decision"]) for row in emails)
    waiting = Counter(row["mailbox"] for row in emails if row.get("stac_result") == StacResult.WAITING)
    logger.info("By mailbox (emails):             listed upload review  moved   gone waiting")
    for address in mailboxes:
        logger.info(
            "  %-30s %6s %6s %6s %6s %6s %7s",
            address,
            listed.get(address, 0),
            decisions.get((address, EmailDecision.UPLOAD), 0),
            decisions.get((address, EmailDecision.MANUAL_REVIEW), 0) - waiting.get(address, 0),
            moved.get(address, 0),
            decisions.get((address, EmailDecision.GONE), 0),
            waiting.get(address, 0),
        )


def run_pass(config: dict, limit: int | None = None, recheck: bool = False) -> int:
    """One pass over the source folder of every enabled mailbox, in file order.

    Mailboxes are read one at a time to completion, each up to its own batch
    size. The messages are not merged into one list: nothing is gained by
    interleaving them.

    Args:
        config: From load_config.
        limit: Tighten every mailbox's batch size for this pass, so --limit 1
            is one email from each enabled mailbox.
        recheck: Also take every email tagged Waiting for STAC, after the
            batch and outside it, and search STAC for its case again. Not
            capped: these are few, since each leaves after
            recheck.max_business_days, and a cap would leave some unsearched
            until the next recheck time.

    Raises:
        SystemProblem: Rules sheet, Graph or Tesseract failure, or five
            consecutive STAC failures. Whatever rows were built before the
            failure are still written to the CSV.
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = config["paths"]["logs"] / f"decisions_{stamp}.csv"

    rules_path = config["paths"]["excel"]
    rules = classifier.load_rules(rules_path)
    modified = datetime.fromtimestamp(rules_path.stat().st_mtime)
    logger.info(
        "Rules sheet %s: %s rules, last modified %s",
        rules_path,
        len(rules),
        f"{modified:%Y-%m-%d %H:%M}",
    )

    graph = config["graph"]
    client = GraphClient(
        tenant_id=graph["tenant_id"],
        client_id=graph["client_id"],
        client_secret=graph["client_secret"],
        allowed_mailboxes=config["enabled_mailboxes"],
    )

    # Per mailbox, not shared. A shared budget was worked in list order, so a
    # busy first mailbox used all of it and the others went unread for as
    # long as it stayed busy. Each mailbox has its own batch_size, or
    # max_messages_per_mailbox. --limit tightens every one of them rather than
    # introducing a second number.
    batch_sizes = {
        mailbox: size if limit is None else min(size, limit)
        for mailbox, size in config["batch_sizes"].items()
    }

    order = "newest first" if config["newest_first"] else "oldest first"
    logger.info(
        "Pass: from %s, %s, up to %s",
        config["source_folder"],
        order,
        ", ".join(f"{size} from {mailbox}" for mailbox, size in batch_sizes.items()),
    )

    work_dir = config["paths"]["temp"] / f"stac_{stamp}"

    actions = config["mailbox_actions"]
    tagged = 0
    moved = 0
    # Per mailbox, for the end-of-pass table. The rows cannot give these:
    # an empty folder leaves no rows, and moving is not recorded in them.
    listed_by_mailbox: Counter = Counter()
    moved_by_mailbox: Counter = Counter()
    # Emails that left the folder mid-run, by number. Listed at the end so a
    # person can check whoever took them filed them.
    gone: list[int] = []

    rows: list[dict] = []
    stac_failures = 0
    # Continuous across the whole pass, not reset per mailbox. Two emails both
    # numbered 1 would write colliding file names into work_dir, since the name
    # is built from the number, and would be ambiguous to talk about from the
    # CSV afterwards.
    email_number = 0

    try:
        # One browser for the whole pass, all mailboxes, opened by the first
        # mailbox that lists any mail. See runner.open() below.
        with StacRunner(config) as runner:
            for mailbox in config["enabled_mailboxes"]:
                messages = client.list_messages(
                    mailbox,
                    days_back=config["days_back"],
                    folder=config["source_folder"],
                    max_messages=batch_sizes[mailbox],
                    newest_first=config["newest_first"],
                    # Skipped in the listing rather than here, so handled
                    # mail does not use up the batch. needs_handling lets
                    # interrupted emails through for the check below.
                    keep=needs_handling if actions["skip_tagged"] else None,
                )
                if recheck:
                    # A second listing rather than widening keep, so the
                    # batch size still applies to new mail alone. With
                    # skip_tagged off the batch may already hold some.
                    listed_ids = {message["id"] for message in messages}
                    waiting = [
                        message
                        for message in client.list_messages(
                            mailbox,
                            days_back=config["days_back"],
                            folder=config["source_folder"],
                            newest_first=config["newest_first"],
                            keep=is_waiting,
                        )
                        if message["id"] not in listed_ids
                    ]
                    logger.info("%s: %s email(s) waiting for STAC, searching again", mailbox, len(waiting))
                    messages += waiting
                source_folder_id = client.get_folder_id(mailbox, config["source_folder"])
                logger.info("%s: %s message(s) with attachments", mailbox, len(messages))
                listed_by_mailbox[mailbox] = len(messages)

                # Signed in only once there is mail, so an empty pass never
                # touches STAC: on 16 Oct 2026 one hung at the sign-in page
                # with nothing to do. Still before any tag or download, so a
                # bad password or an unreachable STAC stops the pass before
                # any email is touched. Signs in once a pass, not per mailbox.
                if messages:
                    runner.open()

                # Looked up before the first email, so a missing done folder
                # stops the pass before any work is done.
                done_folder_id = (
                    client.get_move_target_id(mailbox, actions["done_folder"])
                    if actions["move_enabled"]
                    else None
                )

                if actions["tag_enabled"]:
                    # Before the first email, so a missing MailboxSettings
                    # permission stops the pass before any work is done.
                    client.ensure_categories(mailbox, ReviewTag.colors())
                    # The whole batch goes red Queued before DALYN starts on any
                    # of it, so staff sharing the folder know to leave it.
                    mark_queued(client, mailbox, messages)

                for position, message in enumerate(messages, start=1):
                    interrupted = actions["tag_enabled"] and was_interrupted(message)

                    email_number += 1
                    logger.info(
                        "%s message %s of %s (email %s), received %s",
                        mailbox,
                        position,
                        len(messages),
                        email_number,
                        message.get("receivedDateTime"),
                    )

                    if interrupted:
                        # The run that died was around the Save click and
                        # may have pressed it. Doing it again could file the
                        # document twice, so a person checks STAC first.
                        # Nothing is downloaded, and it stays where it is.
                        email_rows = _interrupted_rows(mailbox, message)
                        logger.warning(_decide_email(email_rows, email_number))
                        rows.extend(email_rows)
                        if tag_email(client, mailbox, message, email_rows):
                            tagged += 1
                        continue

                    before_save = None
                    if actions["tag_enabled"]:
                        mark_processing(client, mailbox, message, email_number)
                        # Bound now, called by STAC just before each Save.
                        # Checks a person has not taken the email, then
                        # marks it Saving.
                        before_save = lambda message=message, number=email_number: mark_saving(  # noqa: E731
                            client, mailbox, message, source_folder_id, number
                        )

                    email_rows = _process_message(
                        client, mailbox, message, rules, source_folder_id
                    )
                    summary = _decide_email(email_rows, email_number)

                    if email_rows[0]["email_decision"] == EmailDecision.UPLOAD:
                        if _enter_in_stac(
                            runner,
                            email_rows,
                            work_dir,
                            email_number,
                            message,
                            config["recheck"]["max_business_days"],
                            before_save,
                        ):
                            stac_failures = 0
                        else:
                            stac_failures += 1
                        # The STAC result can turn an UPLOAD into a Manual
                        # Review, so the summary is re-read afterwards rather
                        # than before.
                        summary = _decide_email(email_rows, email_number, keep_decision=True)

                    logger.info(summary)
                    rows.extend(email_rows)

                    if actions["tag_enabled"] and tag_email(client, mailbox, message, email_rows):
                        tagged += 1

                    if email_rows[0]["email_decision"] == EmailDecision.GONE:
                        gone.append(email_number)

                    # Whether or not tag_email changed anything: an email
                    # tagged on an earlier pass still needs moving.
                    if done_folder_id and move_email(
                        client, mailbox, message, email_rows, done_folder_id, source_folder_id
                    ):
                        moved += 1
                        moved_by_mailbox[mailbox] += 1

                    if stac_failures >= MAX_CONSECUTIVE_STAC_FAILURES:
                        raise SystemProblem(
                            f"{stac_failures} emails in a row failed inside STAC. "
                            "Stopping rather than working through the rest of the "
                            "mailboxes against something that is not answering."
                        )
    finally:
        # Real case documents. Gone whether the pass finished or crashed.
        shutil.rmtree(work_dir, ignore_errors=True)
        # Written even on a crash, so a failure at message 40 still leaves
        # 39 messages of results to look at. Not written when there is
        # nothing in it: live runs every 15 minutes, and most passes find no
        # new mail, so the folder would fill with header-only files.
        if rows:
            _write_csv(rows, csv_path)
            logger.info("Wrote %s row(s) to %s", len(rows), csv_path)
        else:
            logger.info("No emails this pass, so no CSV written")

    # One entry per email: its first row carries the email-level fields.
    emails = [row for row in rows if not row["attachment"] or row["attachment"].startswith("1 of ")]
    email_counts = Counter((row["email_type"], row["email_decision"]) for row in emails)
    logger.info("Emails: %s", len(emails))
    for email_type in (EmailType.SINGLE, EmailType.MULTIPLE, EmailType.NONE):
        for decision in (EmailDecision.UPLOAD, EmailDecision.MANUAL_REVIEW, EmailDecision.GONE):
            count = email_counts.get((email_type, decision))
            if count:
                logger.info("  %-8s %-13s %s", email_type, decision, count)

    # With one mailbox this repeats the totals above. With several it is the
    # only place an empty folder shows apart from one where everything failed.
    if len(config["enabled_mailboxes"]) > 1:
        _log_mailbox_table(config["enabled_mailboxes"], emails, listed_by_mailbox, moved_by_mailbox)

    if actions["tag_enabled"]:
        logger.info("Tagged: %s email(s)", tagged)
    if actions["move_enabled"]:
        logger.info("Moved: %s to the done folder", moved)

    if gone:
        # Numbers only, matching the CSV. Whoever took these has them now;
        # this is the prompt to check they were filed, not left.
        logger.warning(
            "%s email(s) left the folder mid-run: email %s. Check whoever took them filed them.",
            len(gone),
            ", ".join(str(number) for number in gone),
        )

    counts = Counter(row["outcome"] for row in rows)
    logger.info("Attachments: %s", len(rows))
    for outcome, count in counts.most_common():
        logger.info("  %-12s %s", outcome, count)

    stac_counts = Counter(row["stac_result"] for row in rows if row["stac_result"])
    if stac_counts:
        logger.info("STAC:")
        for result, count in stac_counts.most_common():
            logger.info("  %-12s %s", result, count)

    # The sheet only improves if someone looks at what fell through it.
    # Nothing flags these in production, so say it here.
    routed = counts.get(Outcome.PLS_RVW, 0)
    if routed:
        logger.info(
            "%s attachment(s) matched no rule and would go in under %s/%s. "
            "Check them in the CSV for titles worth a rule.",
            routed,
            PLS_RVW_TYPE,
            PLS_RVW_SUBTYPE,
        )

    return EXIT_OK


def _recheck_due(slot: datetime | None, last_recheck: datetime | None, rechecked: bool) -> bool:
    """True when this watch pass should also search STAC again for waiting emails.

    Args:
        slot: recheck.latest_slot for now.
        last_recheck: The slot the last successful recheck ran in.
        rechecked: Whether any recheck has succeeded since the watch started.
    """
    if not rechecked:
        return True
    # Before the first time of the day the slot is None, which must not
    # count as new, or every morning would recheck at its first pass.
    return slot is not None and slot != last_recheck


def _watch(config: dict, limit: int | None, interval: int, hours: WorkingHours | None = None) -> int:
    """Run a pass every `interval` seconds until Ctrl+C.

    With hours, a pass starts only inside them and the watch sleeps outside
    them. No pass means no alert email either, so nights and weekends are
    quiet.

    Unless mailbox_actions.skip_tagged is on, an email still in the source
    folder is read again every pass. With it on, an email DALYN has tagged is
    left alone. move_enabled takes filed mail out of the folder; mail for a
    person stays, tagged green. The rules
    sheet is reloaded each pass, so a sheet edit shows up on the next pass
    without restarting.

    A failed credential stops the watch at once. ServiceUnreachable, STAC
    or Microsoft not answering, is retried every pass for as long as it
    lasts and never counts toward the stop: waiting is the fix, and on 20
    Oct 2026 a network outage stopped the watch until it was restarted by
    hand the next morning.
    Any other SystemProblem is logged and retried next pass, up to
    MAX_CONSECUTIVE_FAILURES in a row. The alert email follows each pass the
    same way it follows a single run, so an outage sends one "stopped" and
    one "running again".

    Waiting for STAC emails are searched again on the first pass, since a
    restart may have missed a recheck time, and then on the first pass at
    or after each of recheck.times. A recheck pass that fails is tried
    again on the next pass rather than skipped to the next time.
    """
    failures = 0
    pass_number = 0
    times = config["recheck"]["times"]
    # The recheck time last done, with its date. None means none done yet.
    last_recheck: datetime | None = None
    rechecked = False
    logger.info("Watching: one pass every %s seconds. Ctrl+C to stop.", interval)
    if hours is not None:
        logger.info("Working hours: weekdays %s-%s", hours.start.strftime("%H:%M"), hours.end.strftime("%H:%M"))
    logger.info("Rechecking waiting emails at %s", ", ".join(slot.strftime("%H:%M") for slot in times))

    try:
        while True:
            _wait_for_working_hours(hours)
            pass_number += 1
            slot = latest_slot(datetime.now(), times)
            recheck = _recheck_due(slot, last_recheck, rechecked)
            logger.info("===== Pass %s%s =====", pass_number, " (recheck)" if recheck else "")
            try:
                run_pass(config, limit=limit, recheck=recheck)
                if recheck:
                    rechecked = True
                    last_recheck = slot
                failures = 0
                report_success(config)
            except GraphAuthError:
                raise
            except ServiceUnreachable as error:
                # Leaves the count where it was, neither adding nor clearing:
                # an outage between two real failures does not hide them.
                logger.error(
                    "Pass %s could not reach a service, trying again next pass (not counted toward the stop): %s",
                    pass_number, error,
                )
                report_failure(config, error)
            except SystemProblem as error:
                failures += 1
                logger.error("Pass %s failed (%s in a row): %s", pass_number, failures, error)
                report_failure(config, error)
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    logger.error("Stopping after %s failed passes in a row", failures)
                    return EXIT_SYSTEM_PROBLEM

            logger.info("Next pass in %s seconds", interval)
            time.sleep(interval)
    except KeyboardInterrupt:
        logger.info("Watch stopped by user after %s pass(es)", pass_number)
        return EXIT_OK


def _disable_quickedit() -> None:
    """Turn off QuickEdit in the console window DALYN is running in.

    With QuickEdit on, one click in the console starts a text selection, and
    Windows holds every write to the console until the selection ends. The
    logger writes to the console on nearly every step, so the whole run stops
    on that write. On 7 Dec 2026 the watch sat at the start of a pass from
    8:12 AM to 1:44 PM this way, with nothing in the log, until Ctrl+C ended
    the selection.

    Does nothing off Windows, or when there is no console (Task Scheduler with
    no window, or input redirected). A failure here is logged and ignored: a
    console that can freeze is no reason to refuse to run.
    """
    if sys.platform != "win32":
        return

    import ctypes
    from ctypes import wintypes

    std_input_handle = -10
    enable_quick_edit_mode = 0x0040
    # Windows ignores a change to the QuickEdit bit unless this flag is set too.
    enable_extended_flags = 0x0080

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetConsoleMode.restype = wintypes.BOOL
    kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.SetConsoleMode.restype = wintypes.BOOL

    handle = kernel32.GetStdHandle(wintypes.DWORD(std_input_handle & 0xFFFFFFFF))
    mode = wintypes.DWORD()
    if not handle or not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        # No console attached to input, so there is nothing to click.
        logger.debug("No console input, QuickEdit left alone")
        return

    if not mode.value & enable_quick_edit_mode:
        logger.debug("QuickEdit already off")
        return

    new_mode = (mode.value & ~enable_quick_edit_mode) | enable_extended_flags
    if kernel32.SetConsoleMode(handle, new_mode):
        logger.info("Turned off QuickEdit so a click in this window cannot pause DALYN")
    else:
        logger.warning(
            "Could not turn off QuickEdit (Windows error %s). A click in this window "
            "will pause DALYN until Esc or Enter is pressed.",
            ctypes.get_last_error(),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="One DALYN pass over config.source_folder of each enabled mailbox."
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Process at most N messages from each enabled mailbox.",
    )
    parser.add_argument(
        "--watch",
        nargs="?",
        const=120,
        type=int,
        metavar="SECONDS",
        help="Repeat a pass every SECONDS (default 120) until Ctrl+C.",
    )
    parser.add_argument(
        "--hours",
        type=_parse_hours,
        metavar="HH:MM-HH:MM",
        help="With --watch: start passes only on weekdays between these times, such as 07:00-17:00.",
    )
    parser.add_argument(
        "--recheck",
        action="store_true",
        help="One pass that also searches STAC again for every email tagged Waiting for STAC.",
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.watch is not None and args.watch < MIN_WATCH_SECONDS:
        parser.error(f"--watch must be at least {MIN_WATCH_SECONDS} seconds")
    if args.hours is not None and args.watch is None:
        parser.error("--hours needs --watch")
    if args.recheck and args.watch is not None:
        parser.error("--recheck is for one pass; --watch rechecks at recheck.times by itself")

    # Logging is not set up yet, because the log folder comes from config.
    try:
        config = load_config()
    except SystemProblem as error:
        print(f"Config problem: {error}", file=sys.stderr)
        return EXIT_CONFIG_PROBLEM

    setup_logging(config["paths"]["logs"])
    _disable_quickedit()
    _apply_review_pair(config)

    if (PLS_RVW_TYPE, PLS_RVW_SUBTYPE) != ("PLS RVW", "PLS RVW"):
        logger.warning(
            "Unclassified attachments will be filed under %s/%s, not "
            "'PLS RVW'/'PLS RVW'. This is a stand-in, set in config.",
            PLS_RVW_TYPE,
            PLS_RVW_SUBTYPE,
        )

    try:
        ocr.configure_tesseract(config["paths"].get("tesseract"))
        if args.watch is None:
            result = run_pass(config, limit=args.limit, recheck=args.recheck)
            report_success(config)
            return result
        return _watch(config, args.limit, args.watch, args.hours)
    except GraphAuthError as error:
        logger.error("Graph sign-in failed. Check the client secret has not expired. %s", error)
        # Tried anyway, though it goes through the same sign-in and will
        # likely fail too. It costs nothing and covers a one-off refusal.
        report_failure(config, error)
        return EXIT_SYSTEM_PROBLEM
    except SystemProblem as error:
        logger.error("Stopped: %s", error)
        report_failure(config, error)
        return EXIT_SYSTEM_PROBLEM
    except KeyboardInterrupt:
        # A person stopped it on purpose, so nobody needs telling.
        logger.warning("Interrupted by user")
        return EXIT_SYSTEM_PROBLEM
    except Exception as error:
        logger.exception("Unexpected error. This is a bug, not a document problem.")
        report_failure(config, error)
        return EXIT_SYSTEM_PROBLEM


if __name__ == "__main__":
    sys.exit(main())