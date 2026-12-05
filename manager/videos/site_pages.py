"""Ommaviy sahifalar: bosh sahifa, maxfiylik siyosati, foydalanish shartlari.

Google/Apple orqali kirish uchun OAuth sozlamalarida shu havolalar ko'rsatiladi.
"""
from django.conf import settings
from django.shortcuts import render

UPDATED = "5-dekabr, 2026"


def _ctx():
    return {"contact_email": settings.SUPPORT_EMAIL, "updated": UPDATED}


def home(request):
    return render(request, "site/home.html", _ctx())


def privacy(request):
    return render(request, "site/privacy.html", _ctx())


def terms(request):
    return render(request, "site/terms.html", _ctx())
