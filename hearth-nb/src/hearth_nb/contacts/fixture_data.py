"""Hermetic Contacts fixture (~12 cards, two named Sam) for eval/tests."""

from __future__ import annotations

from hearth_nb.contacts.runtime import ContactCard

FIXTURE_CONTACTS: tuple[ContactCard, ...] = (
    ContactCard(
        "sam-miller",
        "Sam Miller",
        phones=("555-0101",),
        emails=("sam.miller@example.com",),
        birthday="03-14",
        addresses=("12 Oak St, Portland, OR 97201",),
    ),
    ContactCard(
        "sam-johnson",
        "Sam Johnson",
        company="Northwind Labs",
        phones=("555-0102",),
        emails=("sam.j@northwind.example",),
    ),
    ContactCard(
        "patricia-miller",
        "Patricia Miller",
        nickname="Mom",
        relations=(("Mother", "Patricia Miller"),),
        phones=("555-0200",),
        birthday="11-02",
    ),
    ContactCard(
        "alex-chen",
        "Alex Chen",
        emails=("alex.chen@example.com",),
        addresses=("88 Pine Ave, Seattle, WA 98101",),
    ),
    ContactCard(
        "jordan-lee",
        "Jordan Lee",
        company="Acme Design",
        phones=("555-0303",),
    ),
    ContactCard(
        "riley-wong",
        "Riley Wong",
        nickname="Rye",
        phones=("555-0404",),
        birthday="07-19",
    ),
    ContactCard(
        "taylor-brooks",
        "Taylor Brooks",
        relations=(("Spouse", "Taylor Brooks"),),
        emails=("taylor@example.com",),
    ),
    ContactCard(
        "casey-north",
        "Casey North",
        company="Harbor Co",
        addresses=("1 Harbor Way, Boston, MA 02108",),
    ),
    ContactCard(
        "morgan-frost",
        "Morgan Frost",
        phones=("555-0505",),
        emails=("morgan.frost@example.com",),
    ),
    ContactCard(
        "drew-patel",
        "Drew Patel",
        company="Patel Ventures",
        phones=("555-0606",),
        birthday="01-30",
    ),
    ContactCard(
        "avery-kim",
        "Avery Kim",
        nickname="Ave",
        emails=("avery.kim@example.com",),
    ),
    ContactCard(
        "blake-santos",
        "Blake Santos",
        relations=(("Brother", "Blake Santos"),),
        phones=("555-0707",),
        addresses=("404 Maple Rd, Austin, TX 78701",),
    ),
)