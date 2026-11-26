from django.db import connection
from django.http import JsonResponse
from django.shortcuts import redirect, render


def home(request):
    """
    Page d'accueil - Redirige vers dashboard si authentifié
    """
    if request.user.is_authenticated:
        return redirect("dashboard:dashboard")

    return render(request, "core/landing.html")


def health_check(request):
    """Sonde de santé : ne révèle ni la configuration ni les erreurs internes."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return JsonResponse({"status": "healthy"})
    except Exception:
        return JsonResponse({"status": "unhealthy"}, status=503)
