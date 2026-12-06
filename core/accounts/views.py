from django.db import models
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from rest_framework_simplejwt.tokens import RefreshToken

from .models import AdminOfficer, LecturerStaff, Student, User
from .permissions import (
    IsAdminUserRole,
    IsNotExamOfficer,
    IsPasswordResetDone,
    get_user_scope_admin_officers,
    get_user_scope_students,
    get_user_scope_lecturers,
)
from .serializers import (
    DEFAULT_NEW_USER_PASSWORD,
    AdminProfileSerializer,
    LecturerProfileSerializer,
    LoginSerializer,
    PasswordResetSerializer,
    StudentProfileSerializer,
    StudentRegistrationSerializer,
    UserSerializer,
)


class LoginView(APIView):
    permission_classes = [AllowAny]
    serializer_class = LoginSerializer

    @extend_schema(
        request=LoginSerializer,
        summary="Authenticate User & Obtain Tokens",
        description="Authenticates a user via Matric Number or Staff ID and returns JWT tokens along with role and profile info.",
    )
    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.validated_data["user"]
            user.last_login_at = timezone.now()
            user.save(update_fields=["last_login_at"])

            return Response(
                {
                    "user": UserSerializer(user).data,
                    "tokens": serializer.validated_data["tokens"],
                    "requires_password_reset": serializer.validated_data["requires_password_reset"],
                    "profile": serializer.validated_data["profile"],
                },
                status=status.HTTP_200_OK,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class RegistrationOptionsView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(
        summary="Get Public Registration Hierarchy Options",
        description="Returns schools, faculties, departments, and programs for student registration.",
    )
    def get(self, request):
        from hierarchy.models import Department, Faculty, Program, School

        schools = School.objects.order_by("name").values("id", "name", "code")
        faculties = Faculty.objects.order_by("name").values("id", "name", "code", "school_id")
        departments = Department.objects.order_by("name").values("id", "name", "code", "faculty_id")
        programs = Program.objects.order_by("name").values(
            "id", "name", "code", "department_id", "max_level", "is_default"
        )

        return Response(
            {
                "schools": list(schools),
                "faculties": list(faculties),
                "departments": list(departments),
                "programs": list(programs),
            },
            status=status.HTTP_200_OK,
        )


class StudentSignupView(APIView):
    permission_classes = [AllowAny]
    serializer_class = StudentRegistrationSerializer

    @extend_schema(
        request=StudentRegistrationSerializer,
        summary="Student Self-Registration",
        description="Creates a new student account and returns JWT tokens, user, and profile.",
    )
    def post(self, request):
        serializer = StudentRegistrationSerializer(data=request.data)
        if serializer.is_valid():
            student = serializer.save()
            user = student.user
            user.last_login_at = timezone.now()
            user.save(update_fields=["last_login_at"])

            refresh = RefreshToken.for_user(user)

            return Response(
                {
                    "user": UserSerializer(user).data,
                    "tokens": {
                        "refresh": str(refresh),
                        "access": str(refresh.access_token),
                    },
                    "requires_password_reset": False,
                    "profile": StudentProfileSerializer(student).data,
                },
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class PasswordResetView(APIView):
    permission_classes = [IsAuthenticated]
    serializer_class = PasswordResetSerializer

    @extend_schema(
        request=PasswordResetSerializer,
        summary="Forced First-Login Password Reset",
        description="Resets the password for the logged-in user and clears the requires_password_reset flag.",
    )
    def post(self, request):
        serializer = PasswordResetSerializer(data=request.data)
        if serializer.is_valid():
            user = request.user
            user.set_password(serializer.validated_data["new_password"])
            user.requires_password_reset = False
            user.save(update_fields=["password", "requires_password_reset"])
            return Response(
                {"detail": "Password has been successfully updated. You may now access the application."},
                status=status.HTTP_200_OK,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UserProfileView(APIView):
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    @extend_schema(
        summary="Get Current User Profile",
        description="Retrieves identity and profile details for the currently authenticated user.",
    )
    def get(self, request):
        user = request.user
        profile_data = None
        if user.role == "student" and hasattr(user, "student_profile"):
            profile_data = StudentProfileSerializer(user.student_profile).data
        elif user.role == "lecturer" and hasattr(user, "lecturer_profile"):
            profile_data = LecturerProfileSerializer(user.lecturer_profile).data
        elif user.role in ["admin", "system_admin"] or user.is_superuser:
            if not hasattr(user, "admin_profile") and user.is_superuser:
                AdminOfficer.objects.get_or_create(
                    user=user,
                    defaults={
                        "staff_id": user.identifier,
                        "full_name": f"System Administrator ({user.identifier})",
                        "level": AdminOfficer.Level.SYSTEM,
                        "email": "",
                    },
                )
            if hasattr(user, "admin_profile"):
                profile_data = AdminProfileSerializer(user.admin_profile).data

        return Response(
            {
                "user": UserSerializer(user).data,
                "profile": profile_data,
            }
        )


class BaseUserViewSet(viewsets.ModelViewSet):
    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        instance = self.get_object()
        user = instance.user
        user.is_active = not user.is_active
        user.save(update_fields=["is_active"])
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @action(detail=True, methods=["post"], url_path="reset-password")
    def reset_password(self, request, pk=None):
        instance = self.get_object()
        user = instance.user
        user.set_password(DEFAULT_NEW_USER_PASSWORD)
        user.requires_password_reset = True
        user.save(update_fields=["password", "requires_password_reset"])
        return Response({"detail": f"Password reset to default '{DEFAULT_NEW_USER_PASSWORD}' for {user.identifier}."})


class StudentViewSet(BaseUserViewSet):
    serializer_class = StudentProfileSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone, IsAdminUserRole, IsNotExamOfficer]

    def get_queryset(self):
        return get_user_scope_students(self.request.user).exclude(user=self.request.user)


class LecturerViewSet(BaseUserViewSet):
    serializer_class = LecturerProfileSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy", "toggle_active", "reset_password"]:
            return [IsAuthenticated(), IsPasswordResetDone(), IsAdminUserRole(), IsNotExamOfficer()]
        return super().get_permissions()

    def _is_faculty_admin(self, user):
        return (
            user.role == "admin"
            and hasattr(user, "admin_profile")
            and user.admin_profile.level == "faculty"
        )

    def create(self, request, *args, **kwargs):
        if self._is_faculty_admin(request.user):
            return Response(
                {"detail": "Faculty administrators cannot create lecturer accounts."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().create(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        if self._is_faculty_admin(request.user):
            return Response(
                {"detail": "Faculty administrators cannot delete lecturer accounts."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        if self._is_faculty_admin(request.user):
            return Response(
                {"detail": "Faculty administrators cannot change lecturer account status."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().toggle_active(request, pk=pk)

    @action(detail=True, methods=["post"], url_path="reset-password")
    def reset_password(self, request, pk=None):
        if self._is_faculty_admin(request.user):
            return Response(
                {"detail": "Faculty administrators cannot reset lecturer passwords."},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().reset_password(request, pk=pk)

    def get_queryset(self):
        return get_user_scope_lecturers(self.request.user).exclude(user=self.request.user)


class AdminOfficerViewSet(BaseUserViewSet):
    serializer_class = AdminProfileSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone, IsAdminUserRole, IsNotExamOfficer]

    def get_queryset(self):
        return get_user_scope_admin_officers(self.request.user).exclude(user=self.request.user)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        updated = serializer.save()
        if updated.pk is None:
            return Response(
                {
                    "detail": "Exam officer dissolved back to lecturer.",
                    "dissolved_to_lecturer": True,
                },
                status=status.HTTP_200_OK,
            )
        return Response(self.get_serializer(updated).data)
