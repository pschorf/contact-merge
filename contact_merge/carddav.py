"""Minimal CardDAV client tailored to Nextcloud.

Nextcloud exposes CardDAV at:
    <base>/remote.php/dav/addressbooks/users/<user>/

Each addressbook is a child collection containing one .vcf resource per contact.
We use PROPFIND (Depth: 1) to list, GET to fetch, PUT to write, DELETE to remove.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urljoin, urlparse, unquote
from xml.etree import ElementTree as ET

import requests

NS = {"d": "DAV:", "cs": "http://calendarserver.org/ns/"}

PROPFIND_ADDRESSBOOKS = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:" xmlns:cs="http://calendarserver.org/ns/">
  <d:prop>
    <d:resourcetype/>
    <d:displayname/>
  </d:prop>
</d:propfind>
"""

PROPFIND_CONTACTS = """<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:getetag/>
    <d:getcontenttype/>
  </d:prop>
</d:propfind>
"""


@dataclass
class AddressBook:
    name: str        # display name, e.g. "Contacts"
    href: str        # absolute URL of the collection, with trailing slash


@dataclass
class ContactRef:
    href: str        # absolute URL of the .vcf resource
    etag: str | None
    raw: str         # vCard text (filled in by fetch_all)


class CardDAVClient:
    def __init__(self, base_url: str, username: str, password: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.auth = (username, password)
        self.session.headers["User-Agent"] = "contact-merge/0.1"
        self.timeout = timeout
        self.username = username

    def _abs(self, href: str) -> str:
        if href.startswith("http://") or href.startswith("https://"):
            return href
        parsed = urlparse(self.base_url)
        return f"{parsed.scheme}://{parsed.netloc}{href}"

    def addressbooks_root(self) -> str:
        return f"{self.base_url}/remote.php/dav/addressbooks/users/{self.username}/"

    def list_addressbooks(self) -> list[AddressBook]:
        url = self.addressbooks_root()
        r = self.session.request(
            "PROPFIND",
            url,
            data=PROPFIND_ADDRESSBOOKS,
            headers={"Depth": "1", "Content-Type": "application/xml"},
            timeout=self.timeout,
        )
        r.raise_for_status()
        root = ET.fromstring(r.content)
        books: list[AddressBook] = []
        for resp in root.findall("d:response", NS):
            href_el = resp.find("d:href", NS)
            if href_el is None or href_el.text is None:
                continue
            href = self._abs(unquote(href_el.text))
            if href.rstrip("/") == url.rstrip("/"):
                continue
            rt = resp.find(".//d:resourcetype", NS)
            if rt is None:
                continue
            # Filter to addressbook collections
            ab_tag = rt.find("{urn:ietf:params:xml:ns:carddav}addressbook")
            if ab_tag is None:
                continue
            name_el = resp.find(".//d:displayname", NS)
            name = (name_el.text or "").strip() if name_el is not None else ""
            books.append(AddressBook(name=name or href, href=href))
        return books

    def find_addressbook(self, display_name: str) -> AddressBook:
        books = self.list_addressbooks()
        for b in books:
            if b.name == display_name:
                return b
        names = ", ".join(b.name for b in books) or "(none)"
        raise ValueError(f"Addressbook {display_name!r} not found. Available: {names}")

    def list_contacts(self, book: AddressBook) -> list[ContactRef]:
        r = self.session.request(
            "PROPFIND",
            book.href,
            data=PROPFIND_CONTACTS,
            headers={"Depth": "1", "Content-Type": "application/xml"},
            timeout=self.timeout,
        )
        r.raise_for_status()
        root = ET.fromstring(r.content)
        refs: list[ContactRef] = []
        for resp in root.findall("d:response", NS):
            href_el = resp.find("d:href", NS)
            if href_el is None or href_el.text is None:
                continue
            href = self._abs(unquote(href_el.text))
            if not href.lower().endswith(".vcf"):
                continue
            etag_el = resp.find(".//d:getetag", NS)
            etag = etag_el.text.strip('"') if etag_el is not None and etag_el.text else None
            refs.append(ContactRef(href=href, etag=etag, raw=""))
        return refs

    def fetch(self, ref: ContactRef) -> ContactRef:
        r = self.session.get(ref.href, timeout=self.timeout)
        r.raise_for_status()
        ref.raw = r.text
        et = r.headers.get("ETag")
        if et:
            ref.etag = et.strip('"')
        return ref

    def fetch_all(self, book: AddressBook, progress=None) -> list[ContactRef]:
        refs = self.list_contacts(book)
        for i, ref in enumerate(refs):
            self.fetch(ref)
            if progress is not None:
                progress(i + 1, len(refs))
        return refs

    def put(self, href: str, vcard_text: str, if_match: str | None = None) -> str:
        headers = {"Content-Type": "text/vcard; charset=utf-8"}
        if if_match:
            headers["If-Match"] = f'"{if_match}"'
        r = self.session.put(href, data=vcard_text.encode("utf-8"), headers=headers, timeout=self.timeout)
        r.raise_for_status()
        return r.headers.get("ETag", "").strip('"')

    def delete(self, href: str, if_match: str | None = None) -> None:
        headers = {}
        if if_match:
            headers["If-Match"] = f'"{if_match}"'
        r = self.session.delete(href, headers=headers, timeout=self.timeout)
        r.raise_for_status()
