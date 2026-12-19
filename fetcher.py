#!/usr/bin/env python3

import urllib.request
import urllib.parse
import urllib.error
import json
import time
import os
import re
import sys
import html
from datetime import datetime
from typing import Any, TypedDict

class MeetingBatch(TypedDict):
    meeting_name: str
    meeting_date: str
    papers: list[dict[str, Any]]

TRACKED_START_DATE = "2023-06-12" # First C++26 meeting (Varna 2023)

def github_get_json(url, github_token) -> Any:
    req = urllib.request.Request(url, headers={'User-Agent': 'Cpp-Tracker'})
    if github_token:
        req.add_header('Authorization', f'Bearer {github_token}')
    try:
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())
            resource = response.headers.get('X-RateLimit-Resource', '')
            remaining = response.headers.get('X-RateLimit-Remaining')
            remaining_int = int(remaining) if remaining and remaining.isdigit() else None
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print("Rate limit exceeded. Exiting to prevent baseline corruption.")
            sys.exit(1)
        raise

    if resource == 'search':
        # Search API limits: 30/min authenticated, 10/min unauthenticated
        time.sleep(2 if github_token else 6)
    elif github_token:
        time.sleep(0.5)
    elif remaining_int is not None and remaining_int > 5:
        time.sleep(1)
    else:
        time.sleep(60)

    return data

def get_label_added_date(issue_number, github_token) -> str | None:
    """Fetches the date the 'plenary-approved' label was added to the issue."""
    events_url = f"https://api.github.com/repos/cplusplus/papers/issues/{issue_number}/events?per_page=100"
    try:
        events = github_get_json(events_url, github_token)
        # Iterate in reverse to find the most recent addition of the label
        for event in reversed(events):
            if event.get('event') == 'labeled' and event.get('label', {}).get('name') == 'plenary-approved':
                return event.get('created_at')
    except urllib.error.HTTPError as e:
        print(f"    Warning: HTTP Error {e.code} fetching events for issue #{issue_number}")
        
    return None

def parse_issue(issue, default_target, cached_dates, github_token, fallback_date=None) -> tuple[dict[str, Any], str | None]:
    labels = [lbl['name'] for lbl in issue.get('labels', [])]
    paper_number = issue['title'].split()[0]

    # Strip the leading paper number and optional revision (e.g., "P1234 " or "P1234 R1 ")
    clean_title = re.sub(r"^\S+(?:\s+R\d+)?\s+", "", issue['title'])
    clean_title = html.unescape(clean_title)

    # Categorize based on WG tags. Note that defect reports can be
    # P-numbered papers (not just CWG/LWG issues); these carry the
    # GitHub "DR" label, e.g. P4101 is a Core DR against C++26.
    is_dr = "DR" in labels
    category = "Other / Uncategorized"
    if paper_number.startswith('CWG'):
        category = "Core Defect Report"
    elif paper_number.startswith('LWG'):
        category = "Library Defect Report"
    elif "EWG" in labels or "CWG" in labels:
        category = "Core Defect Report" if is_dr else "Core Language"
    elif "LEWG" in labels or "LWG" in labels:
        category = "Library Defect Report" if is_dr else "Standard Library"

    paper_link = f"https://wg21.link/{paper_number.lower()}"

    cpp_labels = [l for l in labels if l.startswith('C++')]
    lowest_cpp_label = min(cpp_labels) if cpp_labels else default_target

    # Preserve an explicit C++XX target on NB comment resolutions (e.g., C++26
    # DIS ballot fixes approved during a C++29 meeting like Búzios 2026) while
    # still letting meeting_target override stale multi-version labels.
    explicit_nb_target = cpp_labels[0] if ("nb-comment" in labels and len(cpp_labels) == 1) else None

    approval_date = None
    needs_event_fetch = False

    if paper_number in cached_dates:
        approval_date = cached_dates[paper_number]
        # If the cached date matches the generic close/update time, upgrade it if we have a token
        if github_token and approval_date in (issue.get('closed_at'), issue.get('updated_at')):
            needs_event_fetch = True
    elif fallback_date and "plenary-approved" not in labels:
        approval_date = fallback_date
    else:
        needs_event_fetch = True

    if needs_event_fetch:
        label_date = get_label_added_date(issue['number'], github_token)
        if label_date:
            approval_date = label_date
        else:
            approval_date = fallback_date or issue.get('closed_at') or issue.get('updated_at')

    return {
        "number": paper_number,
        "title": clean_title,
        "url": issue['html_url'],
        "paper_url": paper_link,
        "closed_at": approval_date,
        "category": category,
        "target": lowest_cpp_label,
        "state": issue.get('state', 'open'),
    }, explicit_nb_target

def fetch_approved_papers(cached_dates, manual_includes=None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    papers = {}
    explicit_nb_targets: dict[str, str] = {}
    github_token = os.environ.get('GITHUB_TOKEN')

    # Query C++26 and C++29 explicitly, plus a targeted query for recent
    # plenary-approved IS papers that are missing a C++XX version label
    # (excludes older standards, TS, and SD-9 to stay within a single page).
    queries = [
        ("C++26", "repo:cplusplus/papers label:C++26 label:plenary-approved", False),
        ("C++29", "repo:cplusplus/papers label:C++29 label:plenary-approved", False),
        (
            "unlabeled",
            f"repo:cplusplus/papers label:plenary-approved -label:C++26 -label:C++29 -label:C++23 -label:C++20 -label:C++17 -label:TS -label:SD-9 updated:>={TRACKED_START_DATE}",
            True,
        ),
    ]

    for label_desc, query, filter_start_date in queries:
        page = 1
        print(f"Fetching {label_desc} data from GitHub API...")
        while True:
            print(f'   Page {page}')
            url = f"https://api.github.com/search/issues?q={urllib.parse.quote(query)}&per_page=100&page={page}"
            data = github_get_json(url, github_token)
            items = data['items']
            for issue in items:
                print(f'      Issue {issue["number"]} {issue["title"]}')
                # For the unlabeled query, skip issues closed before TRACKED_START_DATE
                # (e.g. C++23 papers whose GitHub issue was later updated) before hitting the events API.
                if filter_start_date and issue.get('closed_at') and issue['closed_at'][:10] < TRACKED_START_DATE:
                    continue

                default_target = label_desc if label_desc.startswith("C++") else None
                paper, explicit_nb_target = parse_issue(issue, default_target, cached_dates, github_token)
                if filter_start_date and paper['closed_at'][:10] < TRACKED_START_DATE:
                    continue

                # Use paper_number as key to deduplicate if a paper matches multiple queries
                papers[paper['number']] = paper
                if explicit_nb_target:
                    explicit_nb_targets[paper['number']] = explicit_nb_target
                
            if len(items) < 100:
                break
                
            page += 1

    # Fetch curated manual_includes for papers missing the plenary-approved label on GitHub
    for paper_num, meta in (manual_includes or {}).items():
        if paper_num in papers:
            continue
        issue_number = meta.get('issue_number')
        if not issue_number:
            continue
        print(f"Fetching manually included paper {paper_num} (Issue #{issue_number})...")
        issue_url = f"https://api.github.com/repos/cplusplus/papers/issues/{issue_number}"
        issue = github_get_json(issue_url, github_token)
        paper, explicit_nb_target = parse_issue(
            issue,
            meta.get('target'),
            cached_dates,
            github_token,
            fallback_date=meta.get('approved_at'),
        )
        papers[paper['number']] = paper
        if explicit_nb_target:
            explicit_nb_targets[paper['number']] = explicit_nb_target

    return list(papers.values()), explicit_nb_targets

if __name__ == "__main__":
    # (Meeting Name, Start Date YYYY-MM-DD)
    # Papers are grouped by the most recent meeting they were closed on or after.
    # Sorted from oldest to newest. This list can be updated as new meetings conclude.
    MEETINGS = [
        ("2023-02-06", "Issaquah 2023", "C++23"),
        ("2023-06-12", "Varna 2023", "C++26"),
        ("2023-11-06", "Kona 2023", "C++26"),
        ("2024-03-18", "Tokyo 2024", "C++26"),
        ("2024-06-24", "St. Louis 2024", "C++26"),
        ("2024-11-18", "Wrocław 2024", "C++26"),
        ("2025-02-10", "Hagenberg 2025", "C++26"),
        ("2025-06-16", "Sofia 2025", "C++26"),
        ("2025-11-03", "Kona 2025", "C++26"),
        ("2026-03-23", "Croydon 2026", "C++26"),
        ("2026-06-08", "Brno 2026", "C++29"),
        ("2026-11-16", "Búzios 2026", "C++29"),
    ]

    cached_dates = {}
    with open('cpp_status_baseline.json', 'r') as f:
        old_data = json.load(f)
        for batch in old_data:
            for paper in batch.get('papers', []):
                cached_dates[paper['number']] = paper['closed_at']

    with open('curation.json', 'r') as f:
        curation_data = json.load(f)

    reverted_papers = curation_data.get('reverted', {})
    reversion_papers = curation_data.get('reversions', {})
    corrections = curation_data.get('corrections', {})
    defect_reports = curation_data.get('defect_reports', {})
    category_overrides = curation_data.get('category_overrides', {})
    notes = curation_data.get('notes', {})
    target_overrides = curation_data.get('target_overrides', {})
    manual_includes = curation_data.get('manual_includes', {})

    all_papers, explicit_nb_targets = fetch_approved_papers(cached_dates, manual_includes=manual_includes)

    # Build a reverse map for "corrected_by" notes
    corrected_by_map: dict[str, list[str]] = {}
    for correcting_paper, original_papers in corrections.items():
        originals = original_papers if isinstance(original_papers, list) else [original_papers]
        for original_paper in originals:
            corrected_by_map.setdefault(original_paper, []).append(correcting_paper)

    for paper in all_papers:
        paper_num = paper['number']
        if paper_num in category_overrides:
            paper['category'] = category_overrides[paper_num]

        if paper_num in reverted_papers:
            paper['status'] = 'reverted'
            paper['reverted_by'] = reverted_papers[paper_num].get('reverted_by', '')
            paper['note'] = reverted_papers[paper_num].get('note', '')
        elif paper_num in reversion_papers:
            paper['status'] = 'reversion'
            paper['note'] = reversion_papers[paper_num].get('note', '')
        elif paper_num in corrections:
            paper['status'] = 'correction'
            originals = corrections[paper_num]
            target_str = ", ".join(originals) if isinstance(originals, list) else originals
            paper['note'] = f"Corrects {target_str}"

        if paper_num in corrected_by_map:
            correctors = ", ".join(sorted(corrected_by_map[paper_num]))
            correction_note = f"Corrected by {correctors}"
            paper['note'] = f"{paper.get('note', '')}; {correction_note}".lstrip('; ')

        # Defect reports land in the current vehicle (e.g. C++29) but
        # apply retroactively to an already-finalized standard. The
        # GitHub labels can't express this, so it is curated by hand.
        if paper_num in defect_reports:
            applies_to = defect_reports[paper_num]
            paper['applies_to'] = applies_to
            dr_note = f"Defect Report against {applies_to}"
            paper['note'] = f"{paper.get('note', '')}; {dr_note}".lstrip('; ')

        if paper_num in notes:
            paper['note'] = f"{paper.get('note', '')}; {notes[paper_num]}".lstrip('; ')

    # Create a dictionary to hold the papers for each batch
    batches: dict[str, MeetingBatch] = {
        name: {
            "meeting_name": name,
            "meeting_date": datetime.strptime(date_str, "%Y-%m-%d").strftime("%Y-%m"),
            "papers": []
        } for date_str, name, _ in MEETINGS
    }
    unassigned_papers = []

    # Convert meeting start dates to datetime objects and sort from newest to oldest
    meeting_starts = [(name, datetime.strptime(date_str, "%Y-%m-%d"), target) for date_str, name, target in MEETINGS]
    meeting_starts.sort(key=lambda x: x[1], reverse=True)

    for paper in all_papers:
        explicit_nb_target = explicit_nb_targets.get(paper['number'])
        paper_date = datetime.strptime(paper['closed_at'], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=None)

        assigned = False
        for name, start_date, meeting_target in meeting_starts:
            # If paper was closed on or after the meeting start date, assign it to that meeting
            if paper_date >= start_date:
                # Default to the meeting's primary target, but preserve an explicit
                # earlier C++XX label on NB ballot resolutions (e.g. C++26 fixes at Búzios 2026).
                if explicit_nb_target and explicit_nb_target < meeting_target:
                    paper['target'] = explicit_nb_target
                else:
                    paper['target'] = meeting_target
                batches[name]['papers'].append(paper)
                assigned = True
                break

        # Curation target_overrides always take final precedence
        if paper['number'] in target_overrides:
            paper['target'] = target_overrides[paper['number']]
        
        if not assigned:
            # Paper is older than the oldest meeting in the list
            unassigned_papers.append(paper)

    # Assemble the final list for JSON output, in reverse chronological order
    final_data = []

    # Add the official meeting batches in reverse chronological order (based on original MEETINGS list order)
    for _, name, _ in reversed(MEETINGS):
        batch = batches[name]
        if batch["papers"]:
            # Sort papers within the batch by their closed_at date, then number, for consistent output
            batch["papers"].sort(key=lambda p: (p['closed_at'], p['number']))
            final_data.append(batch)

    # If any papers were too old to be assigned, add them to a separate group at the end
    if unassigned_papers:
        unassigned_papers.sort(key=lambda p: (p['closed_at'], p['number']))
        final_data.append({
            "meeting_name": "Older Papers",
            "meeting_date": "",
            "papers": unassigned_papers
        })

    data_differs = old_data and (old_data != final_data)

    if data_differs:
        timestamp = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
        backup_filename = f"cpp_status_baseline-{timestamp}.json"
        os.rename('cpp_status_baseline.json', backup_filename)
        print(f"Changes detected. Backed up previous baseline to {backup_filename}")

    with open('cpp_status_baseline.json', 'w') as f:
        json.dump(final_data, f, indent=2)
        
    print(f"Successfully saved {len(all_papers)} papers into {len(final_data)} batches to cpp_status_baseline.json")
