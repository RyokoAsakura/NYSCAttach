#!/usr/bin/env python3
"""
downloader_redirect_pdf_inpage.py

Same flow as your current script, but fixes Cloudflare 403 on iapps downloads by
fetching the iapps token URL INSIDE the real Chrome page (window.fetch),
instead of context.request.get().

Usage:
1) Start Chrome:
   google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/nycourts-profile
2) Log in manually and sit on Inbox.
3) Run:
   python3 downloader_redirect_pdf_inpage.py
"""

import base64
import html as htmllib
import json
import pathlib
import re
import sys
import time
from urllib.parse import parse_qsl, urljoin

from playwright.sync_api import sync_playwright

BASE = "https://enotify.nycourts.gov"
INBOX_URL = f"{BASE}/Inbox"
OUTDIR = "downloads"

ATTACH_HREF_RE = re.compile(
    r'href="(?P<href>/Inbox/[^"]+/Attachment/\d+)"[^>]*>(?P<text>.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
TAG_STRIP_RE = re.compile(r"<[^>]+>")

INBOX_FORM = (
    "draw=1&columns%5B0%5D%5Bdata%5D=from&columns%5B0%5D%5Bname%5D=&columns%5B0%5D%5Bsearchable%5D=true"
    "&columns%5B0%5D%5Borderable%5D=false&columns%5B0%5D%5Bsearch%5D%5Bvalue%5D=&columns%5B0%5D%5Bsearch%5D%5Bregex%5D=false"
    "&columns%5B1%5D%5Bdata%5D=subject&columns%5B1%5D%5Bname%5D=&columns%5B1%5D%5Bsearchable%5D=true"
    "&columns%5B1%5D%5Borderable%5D=false&columns%5B1%5D%5Bsearch%5D%5Bvalue%5D=&columns%5B1%5D%5Bsearch%5D%5Bregex%5D=false"
    "&columns%5B2%5D%5Bdata%5D=sentDate&columns%5B2%5D%5Bname%5D=&columns%5B2%5D%5Bsearchable%5D=true"
    "&columns%5B2%5D%5Borderable%5D=false&columns%5B2%5D%5Bsearch%5D%5Bvalue%5D=&columns%5B2%5D%5Bsearch%5D%5Bregex%5D=false"
    "&columns%5B3%5D%5Bdata%5D=attachmentCount&columns%5B3%5D%5Bname%5D=&columns%5B3%5D%5Bsearchable%5D=true"
    "&columns%5B3%5D%5Borderable%5D=false&columns%5B3%5D%5Bsearch%5D%5Bvalue%5D=&columns%5B3%5D%5Bsearch%5D%5Bregex%5D=false"
    "&start=0&length=10&search%5Bvalue%5D=&search%5Bregex%5D=false"
)

def die(msg: str, code: int = 2) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(code)

def sanitize_filename(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r"\s+", " ", name)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", name)
    return name[:180] if len(name) > 180 else name

def looks_like_cloudflare_html(text: str) -> bool:
    t = (text or "").lower()
    return ("just a moment" in t) or ("/cdn-cgi/" in t) or ("cloudflare" in t)

def form_dict_for_page(start: int, length: int) -> dict:
    d = dict(parse_qsl(INBOX_FORM, keep_blank_values=True))
    d["start"] = str(start)
    d["length"] = str(length)
    d["draw"] = str((start // max(length, 1)) + 1)
    return d

def extract_attachments(message_html: str):
    out = []
    for m in ATTACH_HREF_RE.finditer(message_html):
        href = m.group("href")
        text_html = m.group("text")
        text = TAG_STRIP_RE.sub("", text_html)
        text = htmllib.unescape(text)
        text = sanitize_filename(text) or "attachment"
        out.append((text, href))
    return out

def inbox_fetch_in_page(page, start: int, length: int) -> dict:
    form = form_dict_for_page(start, length)
    result = page.evaluate(
        """async (payload) => {
            const params = new URLSearchParams();
            for (const [k, v] of Object.entries(payload.form)) params.set(k, v);

            const r = await fetch('/api/inbox', {
              method: 'POST',
              headers: {
                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'X-Requested-With': 'XMLHttpRequest'
              },
              body: params.toString(),
              credentials: 'include'
            });

            const text = await r.text();
            return { status: r.status, text };
        }""",
        {"form": form},
    )

    status = result["status"]
    text = result["text"]

    if status >= 400:
        if looks_like_cloudflare_html(text):
            raise RuntimeError(f"Cloudflare challenge HTML returned (HTTP {status})")
        raise RuntimeError(f"/api/inbox returned HTTP {status}: {text[:500]}")

    if looks_like_cloudflare_html(text):
        raise RuntimeError("Cloudflare challenge HTML returned (HTTP 200)")

    return json.loads(text)

def resolve_attachment_to_iapps_url_in_page(page, rel_href: str, timeout_ms: int = 30000) -> str:
    """
    Navigate to the enotify Attachment URL *in this page* and capture the 302 Location header.
    """
    attach_url = urljoin(BASE, rel_href)

    def is_attachment_redirect(resp) -> bool:
        return ("/Attachment/" in resp.url) and (resp.status in (301, 302, 303, 307, 308))

    with page.expect_response(is_attachment_redirect, timeout=timeout_ms) as info:
        page.goto(attach_url, wait_until="domcontentloaded")

    r = info.value
    loc = r.headers.get("location") or r.headers.get("Location")
    if not loc:
        raise RuntimeError("Attachment redirect had no Location header")
    if "/vscms_public/viewer" not in loc:
        raise RuntimeError(f"Unexpected redirect Location (not iapps viewer): {loc}")
    return loc

def download_pdf_direct_inpage(page, pdf_url: str, timeout_ms: int = 90000) -> bytes:
    """
    Fetch the iapps token URL from inside the tab (window.fetch), so it uses the same
    browser fingerprint Cloudflare already allowed.

    Returns raw bytes, validates %PDF-.
    """
    res = page.evaluate(
        """async (payload) => {
            const controller = new AbortController();
            const t = setTimeout(() => controller.abort(), payload.timeout_ms);
            try {
              const r = await fetch(payload.url, {
                method: 'GET',
                credentials: 'include',
                headers: {
                  'Accept': 'application/pdf,application/octet-stream;q=0.9,*/*;q=0.8'
                },
                signal: controller.signal
              });

              const ct = r.headers.get('content-type') || '';
              const status = r.status;

              const ab = await r.arrayBuffer();
              const u8 = new Uint8Array(ab);

              let binary = '';
              const chunkSize = 0x8000;
              for (let i = 0; i < u8.length; i += chunkSize) {
                binary += String.fromCharCode(...u8.subarray(i, i + chunkSize));
              }
              const b64 = btoa(binary);

              return { status, ct, b64 };
            } finally {
              clearTimeout(t);
            }
        }""",
        {"url": pdf_url, "timeout_ms": timeout_ms},
    )

    data = base64.b64decode(res["b64"])
    if not data.startswith(b"%PDF-"):
        snippet = data[:200].decode("utf-8", errors="ignore")
        raise RuntimeError(
            f"In-page fetch did not return a PDF. HTTP {res['status']} content-type={res['ct']}\n"
            f"First 200 chars:\n{snippet}"
        )
    return data

def load_log(path: pathlib.Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}

def save_log(path: pathlib.Path, log: dict) -> None:
    path.write_text(json.dumps(log, indent=2), encoding="utf-8")

def main():
    outdir = pathlib.Path(OUTDIR)
    outdir.mkdir(parents=True, exist_ok=True)
    log_path = outdir / "_download_log.json"
    dl_log = load_log(log_path)

    page_size = 25
    max_pages = 200
    downloaded = skipped = failed = 0

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
        if not browser.contexts:
            die("No CDP contexts found. Start Chrome with --remote-debugging-port=9222.")
        context = browser.contexts[0]

        inbox_page = context.pages[0] if context.pages else context.new_page()
        inbox_page.goto(INBOX_URL, wait_until="networkidle")

        start = 0
        for page_idx in range(max_pages):
            inbox = inbox_fetch_in_page(inbox_page, start=start, length=page_size)
            rows = inbox.get("data", [])
            if not rows:
                break

            print(f"\nPage {page_idx+1} (start={start}) rows={len(rows)}")

            for row in rows:
                message_guid = row.get("messageId")
                if not message_guid:
                    continue

                subj = sanitize_filename(row.get("subject") or "message")
                sent = sanitize_filename(row.get("sentDate") or "")
                attach_count = int(row.get("attachmentCount") or 0)
                if attach_count <= 0:
                    continue

                dl_log.setdefault(message_guid, {})
                print(f"  Message {message_guid} | {sent} | {subj} | attachments={attach_count}")

                # Load message page and scrape attachment links
                msg_page = context.new_page()
                try:
                    msg_url = f"{BASE}/Inbox/{message_guid}"
                    resp = msg_page.goto(msg_url, wait_until="networkidle")
                    if resp is None or resp.status >= 400:
                        raise RuntimeError(f"Message page HTTP {resp.status if resp else 'None'}")
                    html = msg_page.content()
                    if looks_like_cloudflare_html(html):
                        raise RuntimeError("Cloudflare challenge HTML on message page")
                finally:
                    try:
                        msg_page.close()
                    except Exception:
                        pass

                atts = extract_attachments(html)
                msg_dir = outdir / message_guid
                msg_dir.mkdir(parents=True, exist_ok=True)

                for idx, (name, href) in enumerate(atts, start=1):
                    att_id = href.rsplit("/", 1)[-1]
                    if dl_log[message_guid].get(att_id):
                        skipped += 1
                        continue

                    base = sanitize_filename(f"{idx:03d}_{name}") or f"{idx:03d}_attachment"
                    final_path = msg_dir / (base + ".pdf")

                    # Download using an in-tab flow so Cloudflare sees a real browser
                    ptab = context.new_page()
                    try:
                        iapps_url = resolve_attachment_to_iapps_url_in_page(ptab, href)
                        pdf_bytes = download_pdf_direct_inpage(ptab, iapps_url, timeout_ms=90000)

                        final_path.write_bytes(pdf_bytes)
                        downloaded += 1

                        dl_log[message_guid][att_id] = {
                            "saved_as": str(final_path),
                            "iapps_url": iapps_url,
                            "ts": int(time.time()),
                            "size": len(pdf_bytes),
                        }
                        save_log(log_path, dl_log)

                        print(f"    saved: {final_path.name} size={len(pdf_bytes)}")

                        # small pause so 230 downloads doesn't look like a flood
                        time.sleep(0.25)

                    except Exception as e:
                        failed += 1
                        print(f"    FAILED {href}: {e}")
                    finally:
                        try:
                            ptab.close()
                        except Exception:
                            pass

            start += page_size

        try:
            browser.close()
        except Exception:
            pass

    print(f"\nDone.\n  downloaded={downloaded}\n  skipped={skipped}\n  failed={failed}\n  outdir=./{OUTDIR}/")

if __name__ == "__main__":
    main()

