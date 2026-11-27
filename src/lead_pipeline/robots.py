"""Cache robots.txt decisions and pace page requests per host."""

import re
import time
from urllib.parse import urlsplit, urlunsplit

USER_AGENT_TOKEN = "KedaiWebSiteCheck"


class RobotsBlocked(OSError):
    """The site's robots.txt policy could not permit this request."""


def _parse_rules(body, user_agent):
    groups = []
    agents, rules = [], []
    for line in body.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        name, separator, value = line.partition(":")
        if not separator:
            continue
        name, value = name.strip().lower(), value.strip()
        if name == "user-agent":
            if rules:
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.lower())
        elif name in ("allow", "disallow") and agents:
            # Empty disallow is a group rule, but does not restrict any path.
            rules.append((name == "allow", value))
    if agents:
        groups.append((agents, rules))
    token = user_agent.lower()
    matching = [rules for agents, rules in groups if token in agents]
    if not matching:
        matching = [rules for agents, rules in groups if "*" in agents]
    return [rule for group in matching for rule in group if rule[1]]


def _rules_allow(rules, target):
    matches = []
    for allow, pattern in rules:
        anchored = pattern.endswith("$")
        expression = re.escape(pattern[:-1] if anchored else pattern).replace(r"\*", ".*")
        if re.match(expression + ("$" if anchored else ""), target):
            matches.append((len(pattern), allow))
    return max(matches)[1] if matches else True


class RobotsGuard:
    def __init__(self, fetch_page, *, user_agent=USER_AGENT_TOKEN):
        self.fetch_page = fetch_page
        self.user_agent = user_agent
        self._cache = {}

    def allowed(self, url) -> bool:
        try:
            parts = urlsplit(url)
            host = parts.netloc.lower()
            if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
                return False
            key = (parts.scheme.lower(), host)
        except (ValueError, TypeError, AttributeError):
            return False
        if parts.path == "/robots.txt":
            return True
        if key not in self._cache:
            policy = False
            robots_url = urlunsplit((key[0], key[1], "/robots.txt", "", ""))
            try:
                response = self.fetch_page(robots_url)
                status = response.get("status")
                if isinstance(status, int) and 400 <= status < 500:
                    policy = True
                elif isinstance(status, int) and 200 <= status < 300 and isinstance(response.get("body"), str):
                    policy = _parse_rules(response["body"], self.user_agent)
            except Exception:
                policy = False
            self._cache[key] = policy
        policy = self._cache[key]
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        return _rules_allow(policy, target) if isinstance(policy, list) else policy


def guarded_fetch(fetch_page, guard, *, min_interval=1.0, clock=time.monotonic, sleep=time.sleep):
    last_fetch = {}

    def fetch(url):
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        if not guard.allowed(url):
            raise RobotsBlocked(f"{host}: blocked by robots.txt")
        now = clock()
        if host in last_fetch:
            remaining = min_interval - (now - last_fetch[host])
            if remaining > 0:
                sleep(remaining)
                now = clock()
        last_fetch[host] = now
        page = fetch_page(url)
        if isinstance(page, dict):
            final_url = page.get("final_url")
            if final_url and final_url != url:
                try:
                    final_host = (urlsplit(final_url).hostname or "").lower()
                except (ValueError, TypeError):
                    final_host = ""
                last_fetch[final_host] = clock()
                if not guard.allowed(final_url):
                    raise RobotsBlocked(f"{final_host}: blocked by robots.txt")
        return page

    return fetch
