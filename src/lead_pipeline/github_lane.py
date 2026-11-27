"""Find organisations with own websites using only the official GitHub REST API."""

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

import lane_import
import places_source
from search_lane import Blocked, _request, live_transport, load_secret, own_website


def main(argv=None, *, transport=live_transport, env=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", action="append", required=True)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--max-orgs", type=int, default=30)
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return error.code
    if args.max_orgs < 1 or not all(location.strip() for location in args.location):
        print("GitHub: max-orgs must be positive and locations nonempty")
        return 2
    env = os.environ if env is None else env
    token = load_secret(env, "GITHUB_TOKEN", "leads/github-token", places_source.read_windows_credential)
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "local-leads-lane"}
    if token:
        headers["Authorization"] = "Bearer " + token
    rows, seen = [], set()
    successes = detail_attempts = detail_successes = 0
    code = 0
    last_search = None
    now = datetime.now(timezone.utc)
    try:
        for location in args.location:
            if len(seen) >= args.max_orgs:
                break
            if last_search is not None:
                # Unauthenticated search is limited to ten requests per minute.
                time.sleep(max(0, 6.1 - (time.monotonic() - last_search)))
            location = location.replace('"', "").strip()
            query = f'type:org location:"{location}"'
            url = "https://api.github.com/search/users?" + urlencode({"q": query, "per_page": min(100, args.max_orgs)})
            last_search = time.monotonic()
            try:
                body = _request(url, headers, transport)
                items = body.get("items")
                if not isinstance(items, list):
                    raise OSError("Invalid GitHub search response")
            except OSError:
                print("GitHub: search failed")
                continue
            successes += 1
            for item in items:
                if len(seen) >= args.max_orgs:
                    break
                if not isinstance(item, dict) or item.get("type") != "Organization":
                    continue
                login = item.get("login")
                if not isinstance(login, str) or not login or login.casefold() in seen:
                    continue
                seen.add(login.casefold())
                detail_attempts += 1
                try:
                    org = _request("https://api.github.com/users/" + quote(login, safe=""), headers, transport)
                    blog, name = org.get("blog"), org.get("name")
                    if ((blog is not None and not isinstance(blog, str))
                            or (name is not None and not isinstance(name, str))):
                        raise OSError("Invalid GitHub organisation response")
                    blog, name = (blog or "").strip(), name or login
                except OSError:
                    print("GitHub: organisation lookup failed")
                    continue
                detail_successes += 1
                website = own_website(blog if "://" in blog else "https://" + blog) if blog else None
                if website:
                    rows.append({"company": name, "website": website, "phone": "",
                                 "source": "github-api", "source_url": "https://github.com/" + quote(login, safe=""),
                                 "collected_at": now.isoformat(), "query": query})
    except Blocked:
        print("GitHub: rate limit or access check; stop for the day")
        code = 7
    try:
        lane_import.write_lane_csv(args.csv, rows)
    except OSError:
        print("GitHub: cannot write lane CSV")
        return code or 8
    print(f"GitHub: {len(rows)} businesses -> {args.csv}")
    failed = not successes or (detail_attempts and not detail_successes)
    return code or (8 if failed else 0)


if __name__ == "__main__":
    sys.exit(main())
