"""Build the public, disclosure-filtered dataset release from the census.

The paper reports only aggregates and anonymized case studies, so the released
dataset must not name the servers behind security-relevant findings, and must not
carry credential material that servers emitted at runtime. This script applies both
filters and writes a self-contained release directory.

Two filters are applied:

1. IDENTITY WITHHELD. A server with a security-relevant verdict (see
   make_disclosure.py) keeps every measurement but loses its name, package
   identifier and launch command, replaced by a stable pseudonym. Aggregates are
   unaffected; the per-server finding cannot be attributed until the disclosure
   window closes.

2. CREDENTIAL REDACTION. The census ran with the network available, and a small
   number of servers printed live credential material (session tokens, and in one
   case an API key auto-provisioned against a third-party service). Any such match
   in captured stderr/stdout/check detail is replaced with a redaction marker.

Every number in the paper is recomputable from the release: only identity strings
and free-text credential material are altered, never a verdict or a count.

Usage:
  python make_release.py [--out data/release]
"""

import argparse
import csv
import hashlib
import hmac
import json
import re
import secrets
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

# Pseudonyms are keyed with a secret that is never published. An unkeyed hash of the
# name is reversible: the release ships the registry frame, so anyone can hash every
# name in it and match the aliases. Keep this file: losing it changes every alias.
KEY_FILE = ROOT / "private" / "release_key"

# Servers whose maintainers asked to be left out of the release. They keep every
# measurement (so no count changes) but are pseudonymised everywhere, including the
# frame, regardless of verdict.
OPT_OUT = {
    "com.hauntapi/haunt": "maintainer request, issue #1: registry entry deleted, package sunset",
}

# Verdicts that make a server's identity sensitive until disclosure completes.
# Kept in sync with make_disclosure.py.
SECURITY_RELEVANT = {
    ("malformed-json", "fail"),
    ("stdout-purity", "fail"),
    ("tools-call-unknown", "fail"),
}


def silent_execution_servers() -> set:
    """Servers that ran a tool on an argument their own schema rejects.

    These are withheld for the same reason as the other security-relevant classes.
    The finding fails an explicit MUST, and naming a server next to a transcript
    showing it answer a poisoned call is a reputational claim about its author. The
    empirical standard for secondary data asks that privacy and reputation be
    respected in the reporting, and treating the most serious class as the only
    named one would invert the policy applied everywhere else.
    """
    path = DATA / "consequences.json"
    if not path.exists():
        return set()
    cons = json.loads(path.read_text(encoding="utf-8"))
    return {r["server"] for r in cons.get("silent-execution", [])
            if isinstance(r, dict) and r.get("server")}

# Credential material observed in runtime output. Redacted from the release.
CREDENTIAL_PATTERNS = [
    re.compile(r"(?i)((?:api[_-]?key|secret|auth token|password|token)[\"'\s:=]+)([A-Za-z0-9_\-]{24,})"),
    re.compile(r"(?i)(pvk_)([A-Za-z0-9]{16,})"),
    re.compile(r"(AKIA[0-9A-Z]{16})"),
    re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,})"),
    re.compile(r"(sk-(?:ant-)?[A-Za-z0-9_\-]{20,})"),
    re.compile(r"(xox[baprs]-[A-Za-z0-9-]{10,})"),
    re.compile(r"(eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*)"),
    re.compile(r"(-----BEGIN [A-Z ]*PRIVATE KEY-----)"),
]
REDACTION = "[REDACTED-CREDENTIAL]"


def redact(text: str) -> tuple[str, int]:
    """Strip credential material, keeping the surrounding label for context."""
    n = 0
    for pat in CREDENTIAL_PATTERNS:
        def sub(m):
            nonlocal n
            n += 1
            # Two-group patterns keep group 1 (the label) and redact the value.
            return (m.group(1) + REDACTION) if m.lastindex and m.lastindex >= 2 else REDACTION
        text = pat.sub(sub, text)
    return text, n


def redact_any(obj):
    """Recursively redact strings inside lists/dicts/scalars."""
    total = 0
    if isinstance(obj, str):
        out, n = redact(obj)
        return out, n
    if isinstance(obj, list):
        out = []
        for v in obj:
            r, n = redact_any(v)
            out.append(r)
            total += n
        return out, total
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            r, n = redact_any(v)
            out[k] = r
            total += n
        return out, total
    return obj, 0


_SILENT: set | None = None


def is_sensitive(row: dict) -> bool:
    global _SILENT
    if not row.get("handshake_ok"):
        return False
    if _SILENT is None:
        _SILENT = silent_execution_servers()
    if row.get("server_name") in _SILENT:
        return True
    return any((c.get("id"), c.get("verdict")) in SECURITY_RELEVANT
               for c in row.get("checks", []))


def release_key() -> bytes:
    if not KEY_FILE.exists():
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        KEY_FILE.write_text(secrets.token_hex(32), encoding="utf-8")
    return bytes.fromhex(KEY_FILE.read_text(encoding="utf-8").strip())


def keyed(text: str, key: bytes) -> str:
    return hmac.new(key, (text or "").encode(), hashlib.sha256).hexdigest()[:12]


def pseudonym(name: str, key: bytes) -> str:
    return "withheld-" + keyed(name, key)


# Check details the harness writes itself, which describe behaviour without naming
# anything. A withheld server keeps these; anything quoting the server is dropped.
HARNESS_DETAIL = re.compile(
    r"^(|None|survived|\{\}|\{(\"\w+\": (true|false)(, )?)+\}|\d+ tools"
    r"|\d+ non-JSON stdout lines|unresponsive after malformed input \(\w+\)"
    r"|process died on malformed input|no tool with a typed required property"
    r"|error code -?\d+|(rejected|accepted wrong-typed args) on <tool>)$")


def scrub_detail(detail) -> str:
    text = re.sub(r"\bon \S+$", "on <tool>", str(detail))
    return text if HARNESS_DETAIL.match(text) else "withheld"


FREE_TEXT = {"name", "description", "value", "default", "valueHint", "url",
             "registryBaseUrl", "placeholder"}


def _scrub_text(obj):
    """Blank free-text fields (env var names, descriptions, defaults) that can name
    the product, leaving flags and enums like isRequired, isSecret and type."""
    if isinstance(obj, list):
        for v in obj:
            _scrub_text(v)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in FREE_TEXT and isinstance(v, str):
                obj[k] = "withheld"
            else:
                _scrub_text(v)


# A failed outbound connection leaves a recognisable line in the server's output.
# A successful one leaves nothing, so a count built on these is a lower bound.
OUTBOUND_FAIL = re.compile(
    r"ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|ECONNRESET|getaddrinfo|"
    r"Connection refused|Name or service not known|Temporary failure in name "
    r"resolution|Failed to establish a new connection|NewConnectionError|"
    r"ConnectError|ConnectionError|fetch failed|socket hang up|"
    r"Could not resolve host|Network is unreachable", re.I)


def outbound_failure_logged(row: dict) -> bool:
    parts = list(row.get("stderr_tail") or []) + list(row.get("stdout_noise") or [])
    parts += [c.get("detail") or "" for c in row.get("checks") or []]
    return bool(OUTBOUND_FAIL.search("\n".join(map(str, parts))))


def identifying_tokens(real: str, entry: dict | None) -> set[str]:
    """Strings that would name a withheld server if they appeared in its output.

    A tool's own reply often names its product, its publisher or its repository:
    a regulatory tool reported which repository served its snapshot, a scoring
    tool printed its brand. Withholding the server's name while publishing that
    reply withholds nothing, so these are removed from the reply text too.
    """
    toks = {real, real.split("/")[-1]}
    ns = real.split("/")[0].split(".")[-1]
    toks.add(ns)
    srv = (entry or {}).get("server", {})
    for p in srv.get("packages") or []:
        ident = p.get("identifier") or ""
        toks |= {ident, ident.split("/")[-1], ident.lstrip("@").split("/")[0]}
    repo = (srv.get("repository") or {}).get("url") or ""
    if "github.com/" in repo:
        owner_repo = repo.split("github.com/")[1].strip("/")
        if owner_repo.endswith(".git"):
            owner_repo = owner_repo[:-4]
        toks |= {owner_repo, owner_repo.split("/")[0], owner_repo.split("/")[-1]}
    # Short tokens would erase ordinary words; four characters is the floor.
    return {t for t in toks if t and len(t) >= 4}


def scrub_tokens(obj, tokens):
    """Replace every identifying token in every string of a record, longest first."""
    if not tokens:
        return obj
    pat = re.compile("|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True)),
                     re.I)
    if isinstance(obj, str):
        return pat.sub("[withheld]", obj)
    if isinstance(obj, list):
        return [scrub_tokens(v, tokens) for v in obj]
    if isinstance(obj, dict):
        return {k: scrub_tokens(v, tokens) for k, v in obj.items()}
    return obj


def withhold_frame_entry(obj: dict, alias: str) -> dict:
    """Strip identifying strings from a registry entry, keeping the fields the
    eligibility funnel reads (package registry type, transport, remotes)."""
    s = obj.get("server", {})
    real = s.get("name") or ""
    tokens = identifying_tokens(real, obj) if real else set()
    s["name"] = alias
    s.pop("description", None)
    s.pop("repository", None)
    s.pop("websiteUrl", None)
    # A display title and icon URLs name the product and its repository.
    s.pop("title", None)
    s.pop("icons", None)
    for p in s.get("packages") or []:
        p["identifier"] = alias
        _scrub_text(p)
    for r in s.get("remotes") or []:
        r.pop("url", None)
        _scrub_text(r)
    # Anything left that still names the server (a _meta field, a URL in an
    # unexpected place) is scrubbed rather than trusted to the field list above.
    obj = scrub_tokens(obj, tokens - {alias})
    obj["server"]["name"] = alias
    obj["identity_withheld"] = True
    return obj


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", default=str(DATA / "probe_final.jsonl"))
    ap.add_argument("--out", default=str(DATA / "release"))
    args = ap.parse_args()

    out = Path(args.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    rows = [json.loads(l) for l in Path(args.inp).open(encoding="utf-8")]
    key = release_key()

    # A withheld server's transcript cannot ship: its initialize reply carries the
    # server's self-reported name and its tools/list carries product-specific tool
    # descriptions, either of which re-identifies it. Its consequences bucket is
    # attached to the census row instead, so the consequences counts still add up.
    consequence = {}
    src_cons = DATA / "consequences.json"
    if src_cons.exists():
        cons = json.loads(src_cons.read_text(encoding="utf-8"))
        for bucket, recs in cons.get("buckets", cons).items():
            if isinstance(recs, list):
                for rec in recs:
                    if isinstance(rec, dict) and rec.get("server"):
                        consequence[rec["server"]] = bucket

    # Captured before the loop pseudonymises anything, so the September comparison
    # can ask whether a server was probed at the same declared version in both runs.
    before_version = {r.get("server_name"): r.get("server_version") for r in rows}

    withheld, redactions, n_sensitive = {}, 0, 0
    released = []
    for r in rows:
        # Classified before redaction and withholding strip the text they read.
        r["outbound_error_logged"] = outbound_failure_logged(r)
        r, n = redact_any(r)
        redactions += n
        r["credential_redacted"] = n > 0
        # Stable, non-identifying publisher key, derived BEFORE pseudonymisation.
        # Without it the publisher-clustering robustness check cannot be reproduced
        # from the release: a pseudonym has no "namespace/" prefix, so each withheld
        # server would count as its own publisher. Keyed, or a one-server publisher
        # would re-identify its server.
        pub = (r.get("server_name") or "").split("/")[0]
        r["publisher_id"] = keyed(pub, key)
        sensitive = is_sensitive(r)
        n_sensitive += sensitive
        if sensitive or r.get("server_name") in OPT_OUT:
            real = r.get("server_name")
            alias = pseudonym(real, key)
            withheld[real] = alias
            r["server_name"] = alias
            r["identifier"] = alias
            r["identity_withheld"] = True
            if real in consequence:
                r["consequence"] = consequence[real]
            # Check details quote tool names and the server's own error text.
            for c in r.get("checks", []):
                if "detail" in c:
                    c["detail"] = scrub_detail(c["detail"])
            r.pop("cmd", None)
            r.pop("server_info", None)
            r.pop("server_version", None)  # matchable against the frame's versions
            r.pop("stderr_tail", None)
            r.pop("stdout_noise", None)
        released.append(r)

    with (out / "probe_census.jsonl").open("w", encoding="utf-8") as f:
        for r in released:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # SDK attribution, pseudonymized consistently with the probe file.
    src = DATA / "sdk_attribution.csv"
    if src.exists():
        with src.open(encoding="utf-8") as f, \
             (out / "sdk_attribution.csv").open("w", newline="", encoding="utf-8") as g:
            rd = csv.DictReader(f)
            w = csv.DictWriter(g, fieldnames=rd.fieldnames)
            w.writeheader()
            for row in rd:
                alias = withheld.get(row["server"])
                if alias:
                    row["server"] = alias
                    row["identifier"] = alias
                    # The exact package version is matchable against the frame,
                    # so it would undo the pseudonym. The SDK columns are not.
                    row["package_version"] = ""
                w.writerow(row)

    # Signatures the Python SDK 2.0 leaves in a server's own output: its
    # compatibility message, and the attribute that the same major version removed
    # from the low-level Server class. Matched here, before withholding strips the
    # stderr that carries them.
    _SDK2 = (re.compile(r"This is mcp 2\.x, where FastMCP was renamed to MCPServer"),
             re.compile(r"'(Low[Ll]evel)?Server' object has no attribute"))

    def rerun_cause(row):
        if row.get("handshake_ok"):
            return None
        blob = "\n".join(row.get("stderr_tail") or [])
        return "python-sdk-2" if any(p.search(blob) for p in _SDK2) else None

    # The September re-run of the same frame. Same servers, same withheld set, so
    # it takes the same pseudonyms and the same redaction. Shipping it raw would
    # undo the withholding for every server in it, since the two files join on the
    # server name.
    src_sept = DATA / "runs" / "sept" / "probe_census_sept.jsonl"
    if src_sept.exists():
        n_sept = 0
        with src_sept.open(encoding="utf-8") as f, \
             (out / "probe_census_sept.jsonl").open("w", encoding="utf-8") as g:
            for line in f:
                r = json.loads(line)
                r, _ = redact_any(r)
                real = r.get("server_name")
                r["publisher_id"] = keyed((real or "").split("/")[0], key)
                # Withholding strips the stderr and the version that the re-run
                # comparison classifies on, so the classification is attached to
                # the row first. Otherwise the comparison cannot be recomputed
                # from the release for exactly the servers it withholds.
                r["rerun_break_cause"] = rerun_cause(r)
                r["version_unchanged"] = (
                    before_version.get(real) == r.get("server_version"))
                alias = withheld.get(real)
                if alias:
                    r["server_name"] = alias
                    r["identifier"] = alias
                    r["identity_withheld"] = True
                    for c in r.get("checks", []):
                        if "detail" in c:
                            c["detail"] = scrub_detail(c["detail"])
                    r.pop("cmd", None)
                    r.pop("server_info", None)
                    r.pop("server_version", None)
                    r.pop("stderr_tail", None)
                    r.pop("stdout_noise", None)
                g.write(json.dumps(r, ensure_ascii=False) + "\n")
                n_sept += 1
        print(f"  september re-run    : {n_sept:,} rows")

    # The pinning experiment names only package identifiers that are already public
    # on PyPI and no server names, so it ships as written.
    src_pin = DATA / "pin_experiment.csv"
    if src_pin.exists():
        shutil.copy2(src_pin, out / "pin_experiment.csv")

    # Repository language tables. These name a server and link it to a repository
    # URL, so a withheld server has to be pseudonymised here exactly as everywhere
    # else. The repository URL re-identifies on its own, so it goes too. The
    # language is what the analysis needs and it is not identifying.
    for fn in ("repo_languages.csv", "residual_languages.csv"):
        src = DATA / fn
        if not src.exists():
            continue
        with src.open(encoding="utf-8") as f, \
             (out / fn).open("w", newline="", encoding="utf-8") as g:
            rd = csv.DictReader(f)
            w = csv.DictWriter(g, fieldnames=rd.fieldnames)
            w.writeheader()
            for row in rd:
                alias = withheld.get(row["server"])
                if alias:
                    row["server"] = alias
                    row["repository"] = ""
                w.writerow(row)

    # The registry snapshot is third-party data: publishers sometimes paste a live
    # token into a header "value" field instead of a placeholder. It is already
    # public via the registry, but re-publishing it here would amplify it, so the
    # same redactor runs over the frame. Header values are never used in any
    # analysis, so redaction cannot affect a reported number.
    frame_redactions = 0
    src_frame = DATA / "frame_latest.jsonl"
    if src_frame.exists():
        with src_frame.open(encoding="utf-8") as f, \
             (out / "frame_latest.jsonl").open("w", encoding="utf-8") as g:
            for line in f:
                obj, n = redact_any(json.loads(line))
                frame_redactions += n
                name = obj.get("server", {}).get("name")
                # Every withheld server, not only the opt-out. The census is complete,
                # so a frame that still named the withheld servers would give them
                # away by subtraction: eligible names in the frame, minus names in the
                # census, is exactly the list of servers with a security-relevant
                # finding. The same alias also keeps frame and census joinable, which
                # the launch-argument count needs.
                if name in withheld:
                    obj = withhold_frame_entry(obj, withheld[name])
                elif name in OPT_OUT:
                    obj = withhold_frame_entry(obj, pseudonym(name, key))
                g.write(json.dumps(obj, ensure_ascii=False) + "\n")

    if (DATA / "summary.json").exists():
        shutil.copy2(DATA / "summary.json", out / "summary.json")

    # The consequence classification behind the silent-execution figure, and the
    # human labels that validate it. Without these two the headline number cannot be
    # checked from the release alone. Server identities are replaced by the same
    # pseudonyms used elsewhere, and the rating key, which maps an item back to its
    # server, stays unreleased.
    frame_by_name = {}
    _fp = DATA / "frame_latest.jsonl"
    if _fp.exists():
        with _fp.open(encoding="utf-8") as _f:
            for _line in _f:
                _e = json.loads(_line)
                frame_by_name[_e["server"]["name"]] = _e
    src_cons = DATA / "consequences.json"
    if src_cons.exists():
        cons = json.loads(src_cons.read_text(encoding="utf-8"))
        for bucket, rows in cons.items():
            if not isinstance(rows, list):
                continue
            for i, r in enumerate(rows):
                # Some buckets list bare server names rather than records.
                if isinstance(r, str):
                    if r in withheld:
                        rows[i] = withheld[r]
                    continue
                if isinstance(r, dict) and r.get("server") in withheld:
                    real = r["server"]
                    toks = identifying_tokens(real, frame_by_name.get(real))
                    r = scrub_tokens(r, toks)
                    r["server"] = withheld[real]
                    r["identity_withheld"] = True
                    rows[i] = r
        cons, _ = redact_any(cons)
        (out / "consequences.json").write_text(
            json.dumps(cons, ensure_ascii=False, indent=1), encoding="utf-8")

    rating = ROOT / "private" / "rating"
    val_out = out / "validation"
    # The rated items quote server replies, which can name the server, its
    # publisher or its repository. The items are not keyed to servers in the
    # release, so every withheld server's identifying strings are scrubbed from
    # every item, and credential-shaped values are redacted as elsewhere.
    all_tokens = set()
    for real in withheld:
        all_tokens |= identifying_tokens(real, frame_by_name.get(real))
    for name in ("human.csv", "human_pass1_training.csv", "llm_labels.csv"):
        src = rating / name
        if src.exists():
            val_out.mkdir(exist_ok=True)
            with src.open(encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                fields = reader.fieldnames
                items = [scrub_tokens(redact_any(dict(r))[0], all_tokens) for r in reader]
            with (val_out / name).open("w", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields)
                w.writeheader()
                w.writerows(items)
    for doc in (ROOT / "validation" / "CODEBOOK.md",):
        if doc.exists():
            val_out.mkdir(exist_ok=True)
            shutil.copy2(doc, val_out / doc.name)

    # The entry-point re-probe corrects the runnability numbers, so the release must
    # carry it or those numbers cannot be reproduced. Same redaction pass.
    ep_released = ep_ok = 0
    src_ep = DATA / "entrypoint_reprobe.jsonl"
    if src_ep.exists():
        with src_ep.open(encoding="utf-8") as f, \
             (out / "entrypoint_reprobe.jsonl").open("w", encoding="utf-8") as g:
            for line in f:
                obj, _ = redact_any(json.loads(line))
                if obj.get("server_name") in withheld:
                    obj["server_name"] = withheld[obj["server_name"]]
                    obj["identifier"] = withheld.get(obj.get("identifier"), obj["identifier"])
                    obj["identity_withheld"] = True
                    obj.pop("cmd", None)
                    obj.pop("stderr_tail", None)
                ep_released += 1
                ep_ok += 1 if obj.get("handshake_ok") else 0
                g.write(json.dumps(obj, ensure_ascii=False) + "\n")

    # Re-probe of the servers the census launched without their registry-declared
    # arguments. It replaces the census outcome for those servers in the corrected
    # handshake figure, so it ships, under the same pseudonyms and redaction.
    args_released = args_ok = 0
    src_args = DATA / "args_reprobe.jsonl"
    if src_args.exists():
        with src_args.open(encoding="utf-8") as f, \
             (out / "args_reprobe.jsonl").open("w", encoding="utf-8") as g:
            for line in f:
                obj, _ = redact_any(json.loads(line))
                real = obj.get("server_name")
                # The re-probe ran in September, after the Python SDK's 2.0 release
                # and after some packages were withdrawn. A failure from either says
                # nothing about the server's launch arguments, so it is labelled here,
                # before withholding strips the output that shows it.
                _blob = "\n".join(obj.get("stderr_tail") or [])
                if obj.get("handshake_ok"):
                    obj["drift_cause"] = None
                elif (re.search(r"This is mcp 2\.x", _blob)
                      or re.search(r"'(Low[Ll]evel)?Server' object has no attribute", _blob)):
                    obj["drift_cause"] = "python-sdk-2"
                elif obj.get("failure_class") in ("install-not-found", "install-error"):
                    obj["drift_cause"] = "install"
                else:
                    obj["drift_cause"] = None
                if real in withheld:
                    obj["server_name"] = withheld[real]
                    obj["identifier"] = withheld[real]
                    obj["identity_withheld"] = True
                    for k in ("cmd", "stderr_tail", "stdout_noise", "server_info",
                              "server_version", "launch_args", "transcript"):
                        obj.pop(k, None)
                    for c in obj.get("checks", []):
                        if "detail" in c:
                            c["detail"] = scrub_detail(c["detail"])
                obj.pop("transcript", None)
                args_released += 1
                args_ok += 1 if obj.get("handshake_ok") else 0
                g.write(json.dumps(obj, ensure_ascii=False) + "\n")

    # Raw JSON-RPC transcripts. The paper claims every number is regenerable from
    # them, and the consequences analysis is computed from them, so they have to
    # ship. Emitted as one JSON object per line rather than 6,000 files, with the
    # same redaction and pseudonymisation applied.
    tr_n = 0
    src_tr = DATA / "data" / "transcripts"
    if not src_tr.exists():
        src_tr = DATA / "transcripts"
    if src_tr.exists():
        with (out / "transcripts.jsonl").open("w", encoding="utf-8") as g:
            for p in sorted(src_tr.glob("*.json")):
                try:
                    obj = json.loads(p.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001 - skip an unreadable capture
                    continue
                name = p.stem.replace("__", "/")
                obj["server_name"] = name
                obj, _ = redact_any(obj)
                if name in withheld:
                    obj = {"server_name": withheld[name],
                           "harness_commit": obj.get("harness_commit"),
                           "identity_withheld": True,
                           "transcript": None}
                g.write(json.dumps(obj, ensure_ascii=False) + "\n")
                tr_n += 1

    # DATASET.md and LICENSE.txt are GENERATED, not hand-maintained: this directory
    # is rebuilt from scratch on every run, so anything hand-placed here is lost.
    # Rates on the card use the paper's denominator: runs our own probe broke carry
    # no verdict about the server and are excluded, as they are from every rate in
    # the paper. Using all attempted rows printed 60.4 where the paper says 60.5.
    graded = [r for r in released
              if not (r.get("batch_error") or r.get("handshake_ok") is None)]
    hs = sum(1 for r in graded if r.get("handshake_ok"))
    n_opt_out = len(withheld) - n_sensitive
    # The corrected handshake count, by the same rule the paper uses: a server in the
    # launch-argument re-probe takes that outcome, and otherwise the census outcome
    # or an entry-point recovery.
    def _read(path):
        if not path.exists():
            return []
        with path.open(encoding="utf-8") as fh:
            return [json.loads(x) for x in fh]
    _ep_ok = {r.get("server_name") for r in _read(out / "entrypoint_reprobe.jsonl")
              if r.get("handshake_ok")}
    _args_rows = {r.get("server_name"): r for r in _read(out / "args_reprobe.jsonl")}

    def _corr_ok(r):
        a = _args_rows.get(r.get("server_name"))
        if a is not None:
            # A drift failure keeps the July outcome; see make_numbers.
            return bool(a.get("handshake_ok")) or (bool(r.get("handshake_ok"))
                                                   and bool(a.get("drift_cause")))
        return bool(r.get("handshake_ok")) or r.get("server_name") in _ep_ok

    corr = sum(1 for r in graded if _corr_ok(r))
    (out / "DATASET.md").write_text(_dataset_doc(
        len(released), hs, n_sensitive, redactions + frame_redactions,
        ep_released, ep_ok, tr_n, n_opt_out, args_released, args_ok, corr,
        len(graded)),
        encoding="utf-8")
    (out / "LICENSE.txt").write_text(_license_text(), encoding="utf-8")

    print(f"wrote {out}")
    print(f"  servers released      : {len(released)}")
    print(f"  identities withheld   : {n_sensitive} (disclosure) + {n_opt_out} (opt-out)")
    print(f"  credential redactions : {redactions} (probe) + {frame_redactions} (frame)")
    print(f"  entry-point re-probe  : {ep_released} rows ({ep_ok} recovered)")
    print(f"  transcripts           : {tr_n} rows")


def _dataset_doc(n, hs, withheld, redactions, ep_n, ep_ok, tr_n=0, opt_out=0,
                 args_released=0, args_ok=0, corr=None, n_graded=None):
    n_graded = n_graded or n
    if corr is None:
        corr = hs + ep_ok
    return f"""# Dataset: execution-based conformance census of the MCP server ecosystem

Companion artifact to *"Installed, Launched, Probed: An Execution-Based Conformance Census of the Model Context Protocol Registry"*
Generated by `driver/make_release.py`. Do not edit by hand; this directory is
rebuilt from scratch on each run.

## Files

| File | Rows | What it is |
|---|---|---|
| `probe_census.jsonl` | {n:,} | One record per eligible server: verdicts for all 8 conformance checks, negotiated protocol version, timing, failure classification. |
| `probe_census_sept.jsonl` | {n:,} | The same frame re-probed on 26 September 2026, with each lost server's break cause attached before withholding. |
| `entrypoint_reprobe.jsonl` | {ep_n:,} | Re-probe of PyPI servers the census never launched because `uvx <pkg>` requires the console script to match the package name. {ep_ok} recovered. |
| `args_reprobe.jsonl` | {args_released:,} | Re-probe of servers the census launched without the arguments their registry entry declares. {args_ok} complete a handshake. |
| `transcripts.jsonl` | {tr_n:,} | Raw JSON-RPC exchange for each probed server that is not withheld. |
| `consequences.json` | n/a | Classified replies to the invalid-argument check. Withheld servers appear under their pseudonyms with their own identifiers removed from the reply text. |
| `sdk_attribution.csv` | n/a | SDK family per responding server, from the resolved dependency graph. |
| `repo_languages.csv`, `residual_languages.csv` | n/a | Repository language for the malformed-frame failures and for the no-known-SDK residual. |
| `pin_experiment.csv` | n/a | Servers lost in September, re-launched with the Python SDK constrained below 2.0. |
| `validation/` | n/a | Blinded rating labels, the training pass kept separate, and the codebook. |
| `frame_latest.jsonl` | n/a | Registry snapshot defining the sampling frame, under the same pseudonyms as the census. |
| `summary.json` | n/a | Aggregate counts. |

## Headline numbers reproducible from these files

- Handshake yield, over the {n_graded:,} graded servers (runs our own probe broke are excluded): {hs:,} = {100*hs/n_graded:.1f}% raw; {corr:,} = {100*corr/n_graded:.1f}% after the entry-point and launch-argument corrections.
- error-as-result divergence and the per-SDK breakdown: `probe_census.jsonl` + `sdk_attribution.csv`.

## Two filters applied before release

1. **Identity withheld** ({withheld} servers). A server with a security-relevant
   verdict (crash/hang on a malformed frame, stdout-channel corruption, unsafe
   handling of an unknown tool) keeps every measurement but loses its name, package
   identifier, version and launch command, replaced by a stable `withheld-<hash>`
   pseudonym. The hash is keyed with a secret that is not published, so it cannot
   be reversed by hashing the names in the frame. Its raw transcript is withheld too
   (the server's self-reported name and tool descriptions would identify it); its
   consequences bucket is recorded on the census row as `consequence` instead. This
   is a responsible-disclosure hold, not a data gap: all aggregates are computed
   over the full set and are unaffected.
   A further {opt_out} server(s) are withheld the same way, including in the frame,
   at their maintainers' request.
2. **Credential redaction** ({redactions} values). The census ran with network
   access, and a small number of servers printed live credential material; the
   registry snapshot also contains tokens that publishers pasted into header fields
   instead of placeholders. Matches are replaced with `[REDACTED-CREDENTIAL]`.

Only identity strings and free-text credential material are altered. No verdict,
count, or timing value is changed.

## Verifying

From a fresh clone, with this directory in place:

```bash
python reproduce.py --verify   # regenerates the macros and diffs them, writing nothing
python reproduce.py            # regenerates numbers, tables and figures, then the PDF
```

`--verify` exits non-zero if the released data no longer produces the paper's
numbers. A GNU make equivalent is in the Makefile.

Every number in the paper except the rating-pass statistics regenerates from this
directory with the analysis code in the repository. Those statistics need the key that
links each rated item to its server, which stays private with the withheld identities.
The July census itself was produced by the harness at tag `census-v1`.

Known limitation of this release: the census logged each protocol frame up to
2,000 characters, so long `tools/list` replies are cut and cannot be parsed from
`transcripts.jsonl`. The cap is removed in the harness; a re-run replaces these
transcripts with complete ones.
"""


def _license_text():
    return """Creative Commons Attribution 4.0 International (CC BY 4.0)

You are free to share and adapt this dataset for any purpose, including
commercially, provided you give appropriate credit.

Cite as:
  A. Faraj. "Installed, Launched, Probed: An Execution-Based Conformance Census of
  the Model Context Protocol Registry." 2026.
  https://github.com/Ahmad-Faraj/mcp-conformance

Full text: https://creativecommons.org/licenses/by/4.0/legalcode

NOTE ON THIRD-PARTY CONTENT: this dataset records the observed runtime behaviour of
independently published software. Records are measurements, not claims about the
intent or quality of any author's work. Servers behind security-relevant findings are
pseudonymised pending maintainer disclosure and must not be de-anonymised.
"""


if __name__ == "__main__":
    main()
