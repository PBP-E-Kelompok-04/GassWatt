from django.shortcuts import get_object_or_404
import math
from rest_framework import status
from rest_framework.decorators import (
    api_view, permission_classes,
)
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from django.contrib.auth import get_user_model
from django.db.models import Q, Sum, Max
from datetime import timedelta
from django.utils import timezone

from main.views.view_dashboard import (
    _sync_daily_emission_logs,
    get_dashboard_recommendations,
    get_emission_dashboard_data,
    get_weekly_target_summary,
    daily_energy_chart_api,
)

from main.models import (
    TransportationSurvey,
    ElectricitySurvey,
    ReusableItemSurvey,
    FAQ,
    SavedLocation
)
# from main.permissions import IsPortfolioOwnerOrReadOnly
from main.serializers import (
    TransportationSurveySerializer,
    ElectricitySurveySerializer,
    ReusableSurveySerializer,
    FAQSerializer,
    SavedLocationSerializer,
    AdminUserSerializer,
    AdminFAQSerializer,
)

from main.weather_logic import WeatherServiceError, search_locations, get_weather

import time

from django.contrib.auth import login, logout, update_session_auth_hash
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.views.decorators.cache import never_cache
from rest_framework.decorators import authentication_classes, parser_classes
from rest_framework.exceptions import NotAuthenticated, PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from main.serializers import (
    NON_FIELD, ChangePasswordSerializer, LoginSerializer, RegisterSerializer,
    UpdateAvatarSerializer, UpdateUsernameSerializer, UserSerializer,
    ValidateFieldSerializer,
)

from main.permissions import IsAdmin

from rest_framework.authtoken.models import Token

User = get_user_model()

USER_DASHBOARD_URL = "main:show_dashboard"
ADMIN_DASHBOARD_URL = "main:admin_dashboard"
LOGIN_URL = "main:show_login"
DEFAULT_PFP = "default.jpg"


# ---------- /api/sessions/  (login = create session, logout = delete session) ----------
@never_cache
@api_view(["POST", "DELETE"])
@permission_classes([AllowAny])
def session_api(request):
    if request.method == "POST":
        if request.user.is_authenticated:
            raise PermissionDenied()
        s = LoginSerializer(data=request.data, context={"request": request})
        if not s.is_valid():
            return Response(
                {"ok": False, "errors": s.errors},
                status=401 if NON_FIELD in s.errors else 400)
        user = s.validated_data["user"]
        login(request._request, user)  # kept: the web pages use the session cookie
        token, _ = Token.objects.get_or_create(user=user)
        target = ADMIN_DASHBOARD_URL if (user.is_staff or user.is_superuser) else USER_DASHBOARD_URL
        return Response(
            {
                "ok": True,
                "token": token.key,
                "redirect_url": reverse(target),
                "user": UserSerializer(user).data,
            },
            status=status.HTTP_201_CREATED)

    # DELETE (logout)
    if not request.user.is_authenticated:
        raise NotAuthenticated()
    Token.objects.filter(user=request.user).delete()  # revoke the app's token
    logout(request._request)
    return Response({"ok": True, "redirect_url": reverse(LOGIN_URL)})


# ---------- /api/users/  (create user = register) ----------
@never_cache
@api_view(["POST"])
@permission_classes([AllowAny])
def users_api(request):
    if request.user.is_authenticated:
        raise PermissionDenied()
    s = RegisterSerializer(data=request.data)
    if not s.is_valid():
        return Response({"ok": False, "errors": s.errors}, status=400)
    try:
        with transaction.atomic():
            s.save()
    except IntegrityError:
        return Response(
            {"ok": False, "errors": {NON_FIELD: ["Username atau email sudah terdaftar."]}},
            status=status.HTTP_409_CONFLICT)
    return Response(
        {"ok": True, "message": "Akun telah dibuat. Anda bisa login.", "redirect_url": reverse(LOGIN_URL)},
        status=status.HTTP_201_CREATED)


# ---------- /api/validate-field/ ----------
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
def validate_field_api(request):
    s = ValidateFieldSerializer(data=request.data)
    if not s.is_valid():
        return Response({"ok": False, "errors": s.errors}, status=400)
    found = s.validated_data["found"]
    field = s.validated_data["field"]
    return Response({"ok": not found, "errors": {field: found} if found else {}})


# ---------- /api/users/me/  (read, update, delete own account) ----------
def _update_me(request):
    has_username = "username" in request.data
    has_pfp = "pfp" in request.data
    if not (has_username or has_pfp):
        return Response(
            {"ok": False, "errors": {NON_FIELD: ["Tidak ada data untuk diubah."]}}, status=400)

    ctx = {"request": request}
    errors = {}
    s_user = UpdateUsernameSerializer(data=request.data, context=ctx) if has_username else None
    s_pfp = UpdateAvatarSerializer(data=request.data, context=ctx) if has_pfp else None
    if s_user and not s_user.is_valid():
        errors.update(s_user.errors)
    if s_pfp and not s_pfp.is_valid():
        errors.update(s_pfp.errors)
    if errors:
        return Response({"ok": False, "errors": errors}, status=400)

    user = request.user
    out = {"ok": True}

    if s_user:
        user.username = s_user.validated_data["username"]
        try:
            with transaction.atomic():
                user.save(update_fields=["username"])
        except IntegrityError:
            return Response(
                {"ok": False, "errors": {"username": ["Username sudah diambil."]}}, status=400)
        out["username"] = user.username

    if s_pfp:
        old_name = user.pfp.name if user.pfp else None
        content = s_pfp.validated_data["pfp"]
        user.pfp.save(content.name, content, save=True)
        if old_name and old_name != DEFAULT_PFP:   # never delete the shared default
            user.pfp.storage.delete(old_name)
        out["url"] = f"{user.pfp.url}?v={int(time.time())}"

    out["message"] = (
        "Profil berhasil diubah." if (s_user and s_pfp)
        else "Username berhasil diubah." if s_user
        else "Foto profil berhasil diubah.")
    return Response(out)


def _delete_me(request):
    # Require the password so a hijacked session can't delete the account.
    if not request.user.check_password(request.data.get("password", "")):
        return Response(
            {"ok": False, "errors": {"password": ["Password salah."]}}, status=400)
    user = request.user
    old_name = user.pfp.name if getattr(user, "pfp", None) else None
    logout(request._request)
    user.delete()
    if old_name and old_name != DEFAULT_PFP:
        try:
            user.pfp.storage.delete(old_name)
        except Exception:
            pass
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser, JSONParser])
def me_api(request):
    if request.method == "GET":
        return Response({"ok": True, "user": UserSerializer(request.user).data})
    if request.method in ("PUT", "PATCH"):
        return _update_me(request)
    return _delete_me(request)


# ---------- /api/users/me/password/ ----------
@api_view(["PUT", "PATCH"])
@permission_classes([IsAuthenticated])
@parser_classes([JSONParser, FormParser, MultiPartParser])
def password_api(request):
    s = ChangePasswordSerializer(data=request.data, context={"request": request})
    if not s.is_valid():
        return Response({"ok": False, "errors": s.errors}, status=400)
    request.user.set_password(s.validated_data["new_password1"])
    request.user.save(update_fields=["password"])
    update_session_auth_hash(request._request, request.user)
    Token.objects.filter(user=request.user).delete()
    token = Token.objects.create(user=request.user)
    return Response({
        "ok": True,
        "message": "Password berhasil diubah.",
        "token": token.key,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def emission_chart(request):
    _sync_daily_emission_logs(request.user)
    emission_data = get_emission_dashboard_data(request.user)

    return Response({
        "status": "success",
        "labels": emission_data["chart_labels"],
        "datasets": [
            {
                "label": "Jejak Karbon (kg CO2e)",
                "data": emission_data["chart_values"],
            }
        ],
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def emission_dashboard_data(request):
    _sync_daily_emission_logs(request.user)
    emission_data = get_emission_dashboard_data(request.user)

    return Response({
        "status": "success",
        **emission_data["metrics"],
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def dashboard_recommendations(request):
    _sync_daily_emission_logs(request.user)
    target_weekly = get_weekly_target_summary(request.user)
    recommendations = get_dashboard_recommendations(
        request.user,
        target_weekly,
    )

    return Response({
        "status": "success",
        "data": recommendations,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def weekly_target(request):
    _sync_daily_emission_logs(request.user)
    target_data = get_weekly_target_summary(request.user)

    return Response({
        "status": "success",
        "data": target_data,
    })


@api_view(["GET", "HEAD", "POST"])
@permission_classes([IsAuthenticated])
def transportation_list(request):
    # Menggantikan survey_transport_list_json
    if request.method in ("GET", "HEAD"):
        surveys = TransportationSurvey.objects.filter(
            user=request.user
        ).order_by("-created_at")

        serializer = TransportationSurveySerializer(surveys, many=True)
        return Response({"status": "success", "data": serializer.data})

    # Menggantikan add_transport_survey
    serializer = TransportationSurveySerializer(data=request.data)
    if serializer.is_valid():
        serializer.save(user=request.user)
        _sync_daily_emission_logs(request.user)
        return Response(
            {
                "status": "success",
                "message": "Data berhasil ditambahkan.",
                "data": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

    return Response(
        {"status": "error", "errors": serializer.errors},
        status=status.HTTP_400_BAD_REQUEST,
    )


@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def transportation_detail(request, survey_id):
    survey = get_object_or_404(
        TransportationSurvey,
        id=survey_id,
        user=request.user,
    )

    # Opsional: Mengambil satu data spesifik
    if request.method == "GET":
        serializer = TransportationSurveySerializer(survey)
        return Response({"status": "success", "data": serializer.data})

    # Menggantikan edit_transport_survey
    if request.method in ("PUT", "PATCH"):
        # partial=True membuat PATCH bisa mengupdate sebagian field saja
        serializer = TransportationSurveySerializer(
            survey, data=request.data, partial=(request.method == "PATCH")
        )
        if serializer.is_valid():
            serializer.save()
            _sync_daily_emission_logs(request.user)
            return Response(
                {
                    "status": "success",
                    "message": "Data berhasil diperbarui.",
                    "data": serializer.data,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {"status": "error", "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Menggantikan delete_transport_survey
    if request.method == "DELETE":
        survey.delete()
        _sync_daily_emission_logs(request.user)
        return Response(
            {
                "status": "success",
                "message": "Data berhasil dihapus.",
            },
            status=status.HTTP_200_OK,
        )


@api_view(["GET", "HEAD", "POST"])
@permission_classes([IsAuthenticated])
def electricity_list(request):
    if request.method in ("GET", "HEAD"):
        surveys = ElectricitySurvey.objects.filter(
            user=request.user
        ).order_by("-created_at")

        serializer = ElectricitySurveySerializer(surveys, many=True)
        return Response({"status": "success", "data": serializer.data})

    # validate input flutter untuk add electricity emission
    serializer = ElectricitySurveySerializer(data=request.data)
    if serializer.is_valid():
        serializer.save(user=request.user)
        _sync_daily_emission_logs(request.user)
        return Response(
            {
                "status": "success",
                "message": "Data berhasil ditambahkan.",
                "data": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

    return Response(
        {
            "status": "error",
            "message": "Data gagal ditambahkan.",
            "errors": serializer.errors
        },
        status=status.HTTP_400_BAD_REQUEST,
    )

@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def electricity_detail(request, survey_id):
    survey = get_object_or_404(
        ElectricitySurvey,
        id=survey_id,
        user=request.user,
    )

    if request.method == "GET":
        serializer = ElectricitySurveySerializer(survey)
        return Response({"status": "success", "data": serializer.data})

    if request.method in ("PUT", "PATCH"):
        serializer = ElectricitySurveySerializer(
            survey, data=request.data, partial=(request.method == "PATCH")
        )
        if serializer.is_valid():
            serializer.save()
            _sync_daily_emission_logs(request.user)
            return Response(
                {
                    "status": "success",
                    "message": "Data berhasil diperbarui.",
                    "data": serializer.data,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "status": "error",
                "message": "Data gagal diperbarui.",
                "errors": serializer.errors
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "DELETE":
        survey.delete()
        _sync_daily_emission_logs(request.user)
        return Response(
            {
                "status": "success",
                "message": "Data berhasil dihapus.",
            },
            status=status.HTTP_200_OK,
        )

@api_view(["GET", "HEAD", "POST"])
@permission_classes([IsAuthenticated])
def reusable_list(request):
    if request.method in ("GET", "HEAD"):
        surveys = ReusableItemSurvey.objects.filter(
            user=request.user
        ).order_by("-created_at")

        serializer = ReusableSurveySerializer(surveys, many=True)
        return Response({"status": "success", "data": serializer.data})

    # validate input flutter untuk add reusable item
    serializer = ReusableSurveySerializer(data=request.data)
    if serializer.is_valid():
        serializer.save(user=request.user)
        _sync_daily_emission_logs(request.user)
        return Response(
            {
                "status": "success",
                "message": "Data berhasil ditambahkan.",
                "data": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

    return Response(
        {
            "status": "error",
            "message": "Data gagal ditambahkan.",
            "errors": serializer.errors
        },
        status=status.HTTP_400_BAD_REQUEST,
    )

@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def reusable_detail(request, survey_id):
    survey = get_object_or_404(
        ReusableItemSurvey,
        id=survey_id,
        user=request.user,
    )

    if request.method == "GET":
        serializer = ReusableSurveySerializer(survey)
        return Response({"status": "success", "data": serializer.data})

    if request.method in ("PUT", "PATCH"):
        serializer = ReusableSurveySerializer(
            survey, data=request.data, partial=(request.method == "PATCH")
        )
        if serializer.is_valid():
            serializer.save()
            _sync_daily_emission_logs(request.user)
            return Response(
                {
                    "status": "success",
                    "message": "Data berhasil diperbarui.",
                    "data": serializer.data,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "status": "error",
                "message": "Data gagal diperbarui.",
                "errors": serializer.errors
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "DELETE":
        survey.delete()
        _sync_daily_emission_logs(request.user)
        return Response(
            {
                "status": "success",
                "message": "Data berhasil dihapus.",
            },
            status=status.HTTP_200_OK,
        )

@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def faq_list(request):
    if request.method == "GET":
        faqs = FAQ.objects.filter(is_active=True).order_by("order")
        serializer = FAQSerializer(faqs, many=True)
        return Response({"status": "success", "data": serializer.data})

    if not IsAdmin().has_permission(request, None):
        return Response(
            {
                "status": "error",
                "message": "Hanya admin yang dapat menambahkan FAQ.",
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    serializer = FAQSerializer(data=request.data)
    if serializer.is_valid():
            serializer.save()
            return Response(
                {
                    "status": "success",
                    "message": "FAQ berhasil ditambahkan.",
                    "data": serializer.data,
                },
                status=status.HTTP_201_CREATED,
            )
    return Response(
        {
            "status": "error",
            "message": "FAQ gagal ditambahkan.",
            "errors": serializer.errors
        },
        status=status.HTTP_400_BAD_REQUEST,
    )

@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def faq_detail(request, faq_id):
    faq = get_object_or_404(FAQ, id=faq_id)

    if request.method == "GET":
        if not faq.is_active and not request.user.is_superuser:
            return Response(
                {"status": "error", "message": "FAQ tidak ditemukan."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response({"status": "success", "data": FAQSerializer(faq).data})

    if not request.user.is_superuser:
        return Response(
            {"status": "error", "message": "Hanya admin yang dapat mengelola FAQ."},
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method in ("PUT", "PATCH"):
        serializer = FAQSerializer(
            faq, data=request.data, partial=(request.method == "PATCH")
        )
        if serializer.is_valid():
            serializer.save()
            return Response(
                {
                    "status": "success",
                    "message": "FAQ berhasil diperbarui.",
                    "data": serializer.data,
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {
                "status": "error",
                "message": "FAQ gagal diperbarui.",
                "errors": serializer.errors
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "DELETE":
        faq.delete()
        return Response(
            {
                "status": "success",
                "message": "FAQ berhasil dihapus.",
            },
            status=status.HTTP_200_OK,
        )

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def weather_search(request):
    query = request.query_params.get("q", "").strip()
    if len(query) < 2:
        return Response({"results": []})
    if len(query) > 100:
        return Response({"error": "Pencarian maksimal 100 karakter."}, status=400)
    try:
        return Response({"results": search_locations(query)})
    except WeatherServiceError:
        return Response({"error": "Pencarian lokasi sementara gagal."}, status=502)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def weather_current(request):
    try:
        lat = float(request.query_params.get("lat", ""))
        lon = float(request.query_params.get("lon", ""))
    except (ValueError, TypeError):
        return Response({"error": "Koordinat tidak valid."}, status=400)

    if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return Response({"error": "Koordinat di luar rentang yang valid."}, status=400)

    try:
        return Response(get_weather(lat, lon))
    except WeatherServiceError:
        return Response({"error": "Gagal mengambil cuaca dari Open-Meteo. Coba lagi."}, status=502)


@api_view(["GET", "HEAD", "POST"])
@permission_classes([IsAuthenticated])
def weather_location_list(request):
    if request.method in ("GET", "HEAD"):
        locations = SavedLocation.objects.filter(user=request.user)
        return Response({"results": SavedLocationSerializer(locations, many=True).data})

    serializer = SavedLocationSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data
    location = SavedLocation.objects.filter(
        user=request.user,
        latitude=values["latitude"],
        longitude=values["longitude"],
    ).first()
    created = location is None

    SavedLocation.objects.filter(
        user=request.user, is_active=True
    ).update(is_active=False)

    if created:
        location = serializer.save(user=request.user, is_active=True)
    else:
        location.name = values["name"]
        location.is_active = True
        location.save(update_fields=["name", "is_active"])

    return Response({
        "status": "success", "created": created,
        "location": SavedLocationSerializer(location).data,
    }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@api_view(["GET", "HEAD", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def weather_location_detail(request, location_id):
    location = get_object_or_404(SavedLocation, pk=location_id, user=request.user)
    if request.method in ("GET", "HEAD"):
        return Response(SavedLocationSerializer(location).data)
    if request.method == "DELETE":
        location.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    if set(request.data.keys()) != {"name"}:
        return Response({"error": "Hanya nama lokasi yang boleh diubah."}, status=400)

    serializer = SavedLocationSerializer(
        location, data=request.data, partial=True
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response({"status": "success", "location": SavedLocationSerializer(location).data})


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def weather_location_activate(request, location_id):
    location = get_object_or_404(
        SavedLocation, pk=location_id, user=request.user
    )

    if request.method == "GET":
        return Response(SavedLocationSerializer(location).data)
    
    SavedLocation.objects.filter(
        user=request.user, is_active=True
    ).exclude(pk=location.pk).update(is_active=False)

    location.is_active = True
    location.save(update_fields=["is_active"])
    return Response({"status": "success", "location": SavedLocationSerializer(location).data})



@api_view(["GET"])
@permission_classes([IsAdmin])
def admin_dashboard_summary(request):
    total_users = User.objects.count()
    active_users = User.objects.filter(is_active=True).count()
    total_faqs = FAQ.objects.count()

    transport_co2 = float(
        TransportationSurvey.objects.aggregate(total=Sum("daily_emission_co2"))["total"] or 0.0
    )
    electricity_co2 = float(
        ElectricitySurvey.objects.aggregate(total=Sum("daily_emission_co2"))["total"] or 0.0
    )
    reusable_co2 = float(
        ReusableItemSurvey.objects.aggregate(total=Sum("daily_emission_co2"))["total"] or 0.0
    )
    total_emission = round(transport_co2 + electricity_co2 + reusable_co2, 2)

    today = timezone.localdate()

    today_activities = (
        TransportationSurvey.objects.filter(created_at__date=today).count()
        + ElectricitySurvey.objects.filter(created_at__date=today).count()
        + ReusableItemSurvey.objects.filter(created_at__date=today).count()
        + SavedLocation.objects.filter(created_at__date=today).count()
    )
    user_locations = SavedLocation.objects.count()

    trend = []
    for i in range(6, -1, -1):
        day = today - timedelta(days=i)
        day_trans = float(
            TransportationSurvey.objects.filter(created_at__date=day).aggregate(t=Sum("daily_emission_co2"))["t"] or 0.0
        )
        day_elec = float(
            ElectricitySurvey.objects.filter(created_at__date=day).aggregate(t=Sum("daily_emission_co2"))["t"] or 0.0
        )
        day_reuse = float(
            ReusableItemSurvey.objects.filter(created_at__date=day).aggregate(t=Sum("daily_emission_co2"))["t"] or 0.0
        )
        trend.append({
            "label": day.strftime("%d/%m"),
            "emission": round(day_trans + day_elec + day_reuse, 2),
        })

    # 1. Tren Aktivitas 7 Hari Terakhir (Daily)
    days_map = {0: "Sen", 1: "Sel", 2: "Rab", 3: "Kam", 4: "Jum", 5: "Sab", 6: "Min"}
    daily_trend = []
    for i in range(6, -1, -1):
        day = today - timedelta(days=i)
        act_count = (
            TransportationSurvey.objects.filter(created_at__date=day).count()
            + ElectricitySurvey.objects.filter(created_at__date=day).count()
            + ReusableItemSurvey.objects.filter(created_at__date=day).count()
            + SavedLocation.objects.filter(created_at__date=day).count()
        )
        daily_trend.append({
            "label": f"{days_map[day.weekday()]} ({day.day})",
            "value": act_count,
        })

    # 2. Tren Pertumbuhan Pengguna Tahun Ini (Monthly)
    months_labels = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]
    monthly_trend = []
    for month in range(1, 13):
        user_count = User.objects.filter(
            date_joined__year__lte=today.year,
            date_joined__month__lte=month,
        ).count()
        monthly_trend.append({
            "label": months_labels[month - 1],
            "value": user_count,
        })

    return Response({
        "status": "success",
        "metrics": {
            "total_users": total_users,
            "active_users": active_users,
            "total_faqs": total_faqs,
            "total_emission_co2": total_emission,
            "today_activities": today_activities,
            "user_locations": user_locations,
            "breakdown": {
                "transportation": round(transport_co2, 2),
                "electricity": round(electricity_co2, 2),
                "reusable": round(reusable_co2, 2),
            },
            "trend": trend,
            "daily_trend": daily_trend,
            "monthly_trend": monthly_trend,
        },
    })


@api_view(["GET"])
@permission_classes([IsAdmin])
def admin_user_list(request):
    query = request.query_params.get("q", "").strip()
    users = User.objects.all().order_by("-date_joined")
    if query:
        users = users.filter(username__icontains=query) | users.filter(email__icontains=query)

    user_list = []
    for u in users:
        e_electricity = (
            ElectricitySurvey.objects.filter(user=u).aggregate(s=Sum("daily_emission_co2"))["s"] or 0
        )
        e_transport = (
            TransportationSurvey.objects.filter(user=u).aggregate(s=Sum("daily_emission_co2"))["s"] or 0
        )
        e_reusable = (
            ReusableItemSurvey.objects.filter(user=u).aggregate(s=Sum("daily_emission_co2"))["s"] or 0
        )
        total_emission = round(float(e_electricity) + float(e_transport) + float(e_reusable), 1)

        user_list.append({
            "id": u.id,
            "username": u.username,
            "full_name": u.get_full_name() or u.username,
            "email": u.email or "-",
            "is_staff": u.is_staff,
            "is_superuser": u.is_superuser,
            "role": "Admin" if (u.is_staff or u.is_superuser) else "Pengguna",
            "total_emission": total_emission,
            "is_active": u.is_active,
            "is_self": u.id == request.user.id,
        })

    return Response({"status": "success", "data": user_list})


@api_view(["DELETE"])
@permission_classes([IsAdmin])
def admin_user_delete(request, user_id):
    if request.user.id == user_id:
        return Response(
            {"status": "error", "message": "Tidak dapat menghapus akun sendiri."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    target_user = get_object_or_404(User, id=user_id)
    target_user.delete()
    return Response(
        {"status": "success", "message": "Pengguna berhasil dihapus."},
        status=status.HTTP_200_OK,
    )


@api_view(["GET", "POST"])
@permission_classes([IsAdmin])
def admin_faq_list(request):
    if request.method == "GET":
        faqs = FAQ.objects.all().order_by("order")
        serializer = AdminFAQSerializer(faqs, many=True)
        return Response({"status": "success", "data": serializer.data})

    serializer = AdminFAQSerializer(data=request.data)
    if serializer.is_valid():
        max_order = FAQ.objects.aggregate(max_val=Max("order"))["max_val"] or 0
        serializer.save(order=max_order + 1, is_active=True)
        return Response(
            {
                "status": "success",
                "message": "FAQ berhasil ditambahkan.",
                "data": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

    return Response(
        {"status": "error", "errors": serializer.errors},
        status=status.HTTP_400_BAD_REQUEST,
    )


@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAdmin])
def admin_faq_detail(request, faq_id):
    faq = get_object_or_404(FAQ, id=faq_id)

    if request.method == "GET":
        serializer = AdminFAQSerializer(faq)
        return Response({"status": "success", "data": serializer.data})

    if request.method in ("PUT", "PATCH"):
        serializer = AdminFAQSerializer(
            faq, data=request.data, partial=(request.method == "PATCH")
        )
        if serializer.is_valid():
            serializer.save()
            return Response(
                {
                    "status": "success",
                    "message": "FAQ berhasil diperbarui.",
                    "data": serializer.data,
                },
                status=status.HTTP_200_OK,
            )
        return Response(
            {"status": "error", "errors": serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "DELETE":
        faq.delete()
        return Response(
            {"status": "success", "message": "FAQ berhasil dihapus."},
            status=status.HTTP_200_OK,
        )

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def electricity_chart(request):
    return daily_energy_chart_api(request)