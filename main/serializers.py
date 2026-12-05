from django.utils.html import strip_tags
from rest_framework import serializers

from main.models import TransportationSurvey, ElectricitySurvey, ReusableItemSurvey, FAQ, SavedLocation

import uuid
from io import BytesIO

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import ASCIIUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from django.db.models import Q
from PIL import Image, ImageOps

User = get_user_model()

NON_FIELD = "__all__"
LIVE_FIELDS = ("username", "email", "password")

USERNAME_MIN_LENGTH = 3            # registration
USERNAME_MIN, USERNAME_MAX = 3, 20  # profile update (max matches the model field)
MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MB
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
AVATAR_SIZE = 256


# ---------- shared field validation (same rules as the old auth views) ----------
def _field_errors(field_name, value):
    try:
        User._meta.get_field(field_name).run_validators(value)
    except DjangoValidationError as exc:
        return list(exc.messages)
    return []


def _username_errors(username):
    if not username:
        return ["Username dibutuhkan."]
    if "@" in username:
        return ["Username tidak boleh mengandung '@'."]
    if len(username) < USERNAME_MIN_LENGTH:
        return [f"Username minimal {USERNAME_MIN_LENGTH} karakter."]
    model_errors = _field_errors("username", username)
    if model_errors:
        return model_errors
    if User.objects.filter(username__iexact=username).exists():
        return ["Username sudah diambil."]
    return []


def _email_errors(email):
    if not email:
        return ["Email dibutuhkan."]
    model_errors = _field_errors("email", email)
    if model_errors:
        return model_errors
    if User.objects.filter(email__iexact=email).exists():
        return ["Email sudah terdaftar."]
    return []


def _password_errors(password, username="", email=""):
    if not password:
        return ["Password dibutuhkan."]
    try:
        validate_password(password, user=User(username=username, email=email))
    except DjangoValidationError as exc:
        return list(exc.messages)
    return []


def _text(**kwargs):
    # Optional, blank allowed, never auto-trimmed: our own messages and
    # strip() calls decide what is an error, exactly like the old views.
    return serializers.CharField(
        required=False, allow_blank=True, allow_null=True, trim_whitespace=False, **kwargs)


def _s(value):
    return (value or "").strip()


# ---------- output ----------
class UserSerializer(serializers.ModelSerializer):
    pfp = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ("id", "username", "email", "pfp", "is_staff", "is_superuser")

    def get_pfp(self, obj):
        return obj.pfp.url if getattr(obj, "pfp", None) else None


# ---------- login ----------
class LoginSerializer(serializers.Serializer):
    identifier = _text()
    password = _text()

    def validate(self, attrs):
        identifier = _s(attrs.get("identifier"))
        password = attrs.get("password") or ""

        errors = {}
        if not identifier:
            errors["identifier"] = ["Username atau email dibutuhkan."]
        if not password:
            errors["password"] = ["Password dibutuhkan."]
        if errors:
            raise serializers.ValidationError(errors)

        # identifier may be a username or an email
        match = User.objects.filter(
            Q(username__iexact=identifier) | Q(email__iexact=identifier)
        ).first()
        login_name = match.get_username() if match else ""

        request = self.context.get("request")
        request = getattr(request, "_request", request)  # authenticate() wants the Django request
        user = authenticate(request, username=login_name, password=password)
        if user is None:
            raise serializers.ValidationError(
                {NON_FIELD: ["Username/email atau password invalid."]})
        return {"user": user}


# ---------- register ----------
class RegisterSerializer(serializers.Serializer):
    username = _text()
    email = _text()
    password = _text()
    confirm_password = _text()

    def validate(self, attrs):
        username = _s(attrs.get("username"))
        email = _s(attrs.get("email")).lower()
        password = attrs.get("password") or ""
        confirm_password = attrs.get("confirm_password") or ""

        errors = {}
        for name, found in (
            ("username", _username_errors(username)),
            ("email", _email_errors(email)),
            ("password", _password_errors(password, username=username, email=email)),
        ):
            if found:
                errors[name] = found

        if password and password != confirm_password:
            errors["confirm_password"] = ["Password tidak sama."]

        if errors:
            raise serializers.ValidationError(errors)
        return {"username": username, "email": email, "password": password}

    def create(self, validated_data):
        return User.objects.create_user(**validated_data)


# ---------- live field validation ----------
class ValidateFieldSerializer(serializers.Serializer):
    field = _text()
    value = _text()
    username = _text()
    email = _text()

    def validate(self, attrs):
        field = attrs.get("field") or ""
        value = attrs.get("value") or ""

        if field == "username":
            found = _username_errors(value.strip())
        elif field == "email":
            found = _email_errors(value.strip().lower())
        elif field == "password":
            found = _password_errors(
                value,
                username=_s(attrs.get("username")),
                email=_s(attrs.get("email")).lower(),
            )
        else:
            raise serializers.ValidationError({NON_FIELD: ["Field tidak dikenal."]})

        return {"field": field, "found": found}


# ---------- profile: username ----------
class UpdateUsernameSerializer(serializers.Serializer):
    username = _text()

    def validate_username(self, value):
        username = _s(value)

        if not (USERNAME_MIN <= len(username) <= USERNAME_MAX):
            raise serializers.ValidationError(
                f"Username harus berjumlah {USERNAME_MIN}-{USERNAME_MAX} karakter.")
        try:
            ASCIIUsernameValidator()(username)
        except DjangoValidationError:
            raise serializers.ValidationError(
                "Hanya huruf, angka and @ . + - _ diperbolehkan.")

        user = self.context["request"].user
        if User.objects.filter(username__iexact=username).exclude(pk=user.pk).exists():
            raise serializers.ValidationError("Username sudah diambil.")
        return username


# ---------- profile: avatar ----------
def _flatten_to_rgb(img):
    """Convert to RGB, compositing transparency onto white (not black)."""
    has_alpha = img.mode in ("RGBA", "LA") or (
        img.mode == "P" and "transparency" in img.info
    )
    if has_alpha:
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.getchannel("A"))
        return background
    return img.convert("RGB")


class UpdateAvatarSerializer(serializers.Serializer):
    # Returns a processed 256x256 JPEG ContentFile, ready for user.pfp.save().
    pfp = serializers.FileField(
        error_messages={
            "required": "No file uploaded.",
            "empty": "No file uploaded.",
            "invalid": "No file uploaded.",
            "null": "No file uploaded.",
        },
    )

    def validate_pfp(self, file):
        if file.size > MAX_AVATAR_BYTES:
            raise serializers.ValidationError("Gambar maksimal 2 MB.")

        try:
            img = Image.open(file)
            img.verify()
            file.seek(0)
            img = Image.open(file)                      # must reopen after verify()
            if img.format not in ALLOWED_FORMATS:
                raise serializers.ValidationError(
                    "Hanya gambar JPEG, PNG atau WEBP diperbolehkan.")

            img = ImageOps.exif_transpose(img)          # fix phone rotation
            img = _flatten_to_rgb(img)
            img = ImageOps.fit(img, (AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS)  # center-crop square
        except serializers.ValidationError:
            raise
        except Exception:
            raise serializers.ValidationError("Gambar invalid atau rusak.")

        buffer = BytesIO()
        img.save(buffer, format="JPEG", quality=85, optimize=True)

        user = self.context["request"].user
        return ContentFile(
            buffer.getvalue(), name=f"user_{user.pk}_{uuid.uuid4().hex[:8]}.jpg")


# ---------- profile: password ----------
class ChangePasswordSerializer(serializers.Serializer):
    old_password = _text()
    new_password1 = _text()
    new_password2 = _text()

    def validate(self, attrs):
        user = self.context["request"].user
        old = attrs.get("old_password") or ""
        new1 = attrs.get("new_password1") or ""
        new2 = attrs.get("new_password2") or ""

        # Checked in order; the first failure is returned, like the old view.
        if not user.check_password(old):
            raise serializers.ValidationError(
                {"old_password": ["Current password is incorrect."]})
        if new1 != new2:
            raise serializers.ValidationError(
                {"new_password2": ["New passwords do not match."]})
        if new1 == old:
            raise serializers.ValidationError(
                {"new_password1": ["Password baru harus berbeda dengan password lama."]})
        try:
            validate_password(new1, user=user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"new_password1": list(exc.messages)})

        return {"new_password1": new1}


class TransportationSurveySerializer(serializers.ModelSerializer):
    transport_mode_display = serializers.CharField(
        source="get_transport_mode_display",
        read_only=True,
    )

    class Meta:
        model = TransportationSurvey
        fields = [
            "id",
            "user",
            "transport_mode",
            "transport_mode_display",
            "daily_distance_km",
            "notes",
            "daily_emission_co2",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "daily_emission_co2",
            "created_at",
        ]

    def validate_notes(self, value):
        return strip_tags(value) if value else value

class ElectricitySurveySerializer(serializers.ModelSerializer):
    device_type_display = serializers.CharField(
        source="get_device_type_display",
        read_only=True,
    )

    class Meta:
        model = ElectricitySurvey
        fields = [
            "id",
            "user",
            "device_type",
            "device_type_display",
            "device_name",
            "quantity",
            "power_watts",
            "daily_usage_hours",
            "notes",
            "daily_emission_co2",
            "daily_consumption_kwh",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "daily_consumption_kwh",
            "daily_emission_co2",
            "created_at",
        ]
    
    def validate_notes(self, value):
        return strip_tags(value) if value else value

class ReusableSurveySerializer(serializers.ModelSerializer):
    item_type_display = serializers.CharField(
        source="get_item_type_display",
        read_only=True,
    )

    class Meta:
        model = ReusableItemSurvey
        fields = [
            "id",
            "user",
            "item_type",
            "item_type_display",
            "quantity",
            "uses_per_week",
            "notes",
            "daily_emission_co2",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "user",
            "daily_emission_co2",
            "created_at",
        ]
    
    def validate_notes(self, value):
        return strip_tags(value) if value else value

class FAQSerializer(serializers.ModelSerializer):
    class Meta:
        model = FAQ
        fields = [
            "id",
            "question",
            "answer",
            "order",
        ]
        read_only_fields = fields

class SavedLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = SavedLocation
        fields = [
            'id', 'name', 'latitude', 'longitude', 
            'is_active', 'created_at'
        ]
        read_only_fields = [
            'id', 'is_active', 'created_at'
        ]

    def validate_name(self, value):
        value = strip_tags(value).strip()
        if not value:
            raise serializers.ValidationError('Nama lokasi wajib diisi.')
        return value

    def validate_latitude(self, value):
        return round(value, 6)

    def validate_longitude(self, value):
        return round(value, 6)


class AdminUserSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "is_active",
            "is_superuser",
            "role",
            "date_joined",
        ]
        read_only_fields = fields

    def get_role(self, obj):
        return "Admin" if obj.is_superuser or obj.is_staff else "Pengguna"


class AdminFAQSerializer(serializers.ModelSerializer):
    class Meta:
        model = FAQ
        fields = [
            "id",
            "question",
            "answer",
            "order",
            "is_active",
        ]
        read_only_fields = ["id"]

    def validate_question(self, value):
        value = strip_tags(value).strip()
        if not value:
            raise serializers.ValidationError("Pertanyaan wajib diisi.")
        if len(value) > 250:
            raise serializers.ValidationError("Pertanyaan maksimal 250 karakter.")
        return value

    def validate_answer(self, value):
        value = strip_tags(value).strip()
        if not value:
            raise serializers.ValidationError("Jawaban wajib diisi.")
        return value