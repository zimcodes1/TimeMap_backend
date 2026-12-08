from datetime import date
import json
import os
import threading
import time
from typing import Any, Dict, Optional
from accounts.permissions import (
    IsAdminUserRole,
    IsNotExamOfficer,
    IsPasswordResetDone,
    get_user_scope_departments,
    get_user_scope_faculties,
    get_user_scope_schools,
)
from accounts.models import AdminOfficer
from django.db.models import Q
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from hierarchy.models import School
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

import datetime
from .models import (
    AcademicSession,
    ExamOptimizerRun,
    ExamScheduleOverride,
    ExamSitting,
    FacultyExamPeriod,
    GenerationScopePermission,
    LectureSession,
    Semester,
    TimetableEntry,
    TimetableGenerationRun,
)
from .optimizer.decomposed_generator import generate_school_timetable_decomposed
from .optimizer.generator import generate_timetable
from .optimizer.genetic.algorithm import OptimizerConfig
from .optimizer.preprocessing.export import (
    serialize_problem_to_csv,
    serialize_problem_to_dict,
)
from .optimizer.preprocessing.pipeline import build_scheduling_problem_from_db
from .optimizer.publisher import publish_generation_run
from .permissions import (
    CanGenerateTimetable,
    CanManageSessionAndSemester,
    check_scope_generation_permission,
)
from .serializers import (
    AcademicSessionSerializer,
    ExamSittingSerializer,
    FacultyExamPeriodSerializer,
    GenerateTimetableRequestSerializer,
    GenerationScopePermissionSerializer,
    LectureSessionSerializer,
    SemesterSerializer,
    TimetableEntrySerializer,
    TimetableGenerationRunDetailSerializer,
    TimetableGenerationRunSerializer,
)
from .services import (
    build_department_timetable_q,
    build_faculty_timetable_q,
    build_program_timetable_q,
    build_timetable_scope_q,
    get_effective_exam_period,
    materialize_timetable_entry,
    sync_school_semesters,
)


class AcademicSessionViewSet(viewsets.ModelViewSet):
    serializer_class = AcademicSessionSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone, CanManageSessionAndSemester]

    def get_queryset(self):
        user = self.request.user
        school_id = self.request.query_params.get("school")
        # Keep semester and session lifecycles synchronized with current date
        sync_school_semesters(school=School.objects.filter(id=school_id).first() if school_id else None)

        qs = AcademicSession.objects.select_related("school").prefetch_related("semesters")
        if user.is_superuser or (user.is_staff and not hasattr(user, "admin_profile")):
            pass
        else:
            qs = qs.filter(school__in=get_user_scope_schools(user))

        if school_id:
            qs = qs.filter(school_id=school_id)
        is_current = self.request.query_params.get("is_current")
        if is_current is not None:
            qs = qs.filter(is_current=is_current.lower() in ["true", "1"])
        return qs.order_by("-start_date")

    def perform_create(self, serializer):
        is_current = serializer.validated_data.get("is_current", False)
        school = serializer.validated_data.get("school")
        if is_current and school:
            AcademicSession.objects.filter(school=school).update(is_current=False)
        serializer.save()

    def perform_update(self, serializer):
        is_current = serializer.validated_data.get("is_current", False)
        instance = serializer.instance
        school = serializer.validated_data.get("school", instance.school)
        if is_current and school:
            AcademicSession.objects.filter(school=school).exclude(id=instance.id).update(is_current=False)
        serializer.save()

    @extend_schema(summary="Set this session as current for the school", responses={200: AcademicSessionSerializer})
    @action(detail=True, methods=["post"], url_path="set-current")
    def set_current(self, request, pk=None):
        session = self.get_object()
        if session.is_past:
            return Response(
                {"error": "Cannot set a past academic session as current."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        AcademicSession.objects.filter(school=session.school).exclude(id=session.id).update(is_current=False)
        session.is_current = True
        session.save(update_fields=["is_current"])
        return Response(self.get_serializer(session).data, status=status.HTTP_200_OK)


class SemesterViewSet(viewsets.ModelViewSet):
    serializer_class = SemesterSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone, CanManageSessionAndSemester]

    def get_queryset(self):
        user = self.request.user
        school_id = self.request.query_params.get("school")
        # Keep semester and session lifecycles synchronized with current date
        sync_school_semesters(school=School.objects.filter(id=school_id).first() if school_id else None)

        qs = Semester.objects.select_related("session__school", "created_by")
        if user.is_superuser or (user.is_staff and not hasattr(user, "admin_profile")):
            pass
        else:
            qs = qs.filter(session__school__in=get_user_scope_schools(user))

        session_id = self.request.query_params.get("session")
        if session_id:
            qs = qs.filter(session_id=session_id)
        if school_id:
            qs = qs.filter(session__school_id=school_id)
        is_active = self.request.query_params.get("is_active")
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() in ["true", "1"])
        return qs.order_by("-start_date")

    def perform_create(self, serializer):
        admin_prof = getattr(self.request.user, "admin_profile", None)
        serializer.save(created_by=admin_prof)

    def get_permissions(self):
        if self.action in ["faculty_exam_periods", "effective_exam_period"]:
            return [IsAuthenticated(), IsPasswordResetDone()]
        return super().get_permissions()

    @extend_schema(summary="Activate this semester for the school", responses={200: SemesterSerializer})
    @action(detail=True, methods=["post"], url_path="activate")
    def activate(self, request, pk=None):
        semester = self.get_object()
        if semester.is_past or not semester.can_activate:
            return Response(
                {"error": "Cannot activate a semester whose session or end date has already passed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        school = semester.session.school
        # Deactivate any other semesters for this school
        Semester.objects.filter(session__school=school).exclude(id=semester.id).update(is_active=False)
        semester.is_active = True
        semester.save(update_fields=["is_active"])
        return Response(SemesterSerializer(semester).data, status=status.HTTP_200_OK)

    @extend_schema(summary="Set or update school-wide exam period for a semester", responses={200: SemesterSerializer})
    @action(detail=True, methods=["post"], url_path="set-exam-period")
    def set_exam_period(self, request, pk=None):
        semester = self.get_object()
        user = request.user
        admin_prof = getattr(user, "admin_profile", None)
        is_school_admin = user.role == "admin" and admin_prof and admin_prof.level == "school"
        is_system_admin = user.is_superuser or (admin_prof and admin_prof.level in ["system", "university"]) or (user.is_staff and not admin_prof)

        if not (is_school_admin or is_system_admin):
            return Response(
                {"error": "Only school administrators can define the school-wide examination period."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if is_school_admin and admin_prof.scope_school_id and semester.session.school_id != admin_prof.scope_school_id:
            return Response(
                {"error": "School administrators can only set examination periods for their assigned school."},
                status=status.HTTP_403_FORBIDDEN,
            )

        exam_start_date = request.data.get("exam_start_date")
        exam_end_date = request.data.get("exam_end_date")

        if not exam_start_date or not exam_end_date:
            return Response(
                {"error": "Both exam_start_date and exam_end_date are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if str(exam_start_date) >= str(exam_end_date):
            return Response(
                {"error": "Exam start date must be before end date."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if semester.start_date and str(exam_start_date) < str(semester.start_date):
            return Response(
                {"error": "Exam period cannot start before semester start date."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if semester.end_date and str(exam_end_date) > str(semester.end_date):
            return Response(
                {"error": "Exam period cannot end after semester end date."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        semester.exam_start_date = exam_start_date
        semester.exam_end_date = exam_end_date
        semester.save(update_fields=["exam_start_date", "exam_end_date"])
        return Response(SemesterSerializer(semester).data, status=status.HTTP_200_OK)

    @extend_schema(summary="Manage faculty-specific exam periods for a semester")
    @action(detail=True, methods=["get", "post", "delete"], url_path="faculty-exam-periods")
    def faculty_exam_periods(self, request, pk=None):
        semester = self.get_object()
        school = semester.session.school

        if request.method.lower() == "get":
            faculty_id = request.query_params.get("faculty")
            qs = FacultyExamPeriod.objects.filter(semester=semester)
            if faculty_id:
                qs = qs.filter(faculty_id=faculty_id)
            return Response(FacultyExamPeriodSerializer(qs, many=True).data)

        user = request.user
        admin_prof = getattr(user, "admin_profile", None)
        is_faculty_admin = user.role == "admin" and admin_prof and admin_prof.level == "faculty"
        is_school_admin = user.role == "admin" and admin_prof and admin_prof.level == "school"
        is_system_admin = user.is_superuser or (admin_prof and admin_prof.level in ["system", "university"]) or (user.is_staff and not admin_prof)

        perm = GenerationScopePermission.objects.filter(school=school).first()
        allow_faculty_exam = bool(perm and perm.allow_faculty_exam_period)

        if not (is_faculty_admin or is_school_admin or is_system_admin):
            return Response(
                {"error": "Only faculty or school administrators can manage faculty examination periods."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if is_faculty_admin and not allow_faculty_exam:
            return Response(
                {"error": "Faculty-specific examination periods are not permitted by the school administrator."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if request.method.lower() == "delete":
            faculty_id = request.data.get("faculty") or request.query_params.get("faculty")
            if is_faculty_admin and admin_prof.scope_faculty_id:
                faculty_id = admin_prof.scope_faculty_id
            if not faculty_id:
                return Response({"error": "Faculty ID required."}, status=status.HTTP_400_BAD_REQUEST)
            FacultyExamPeriod.objects.filter(semester=semester, faculty_id=faculty_id).delete()
            return Response({"status": "deleted"}, status=status.HTTP_200_OK)

        # POST: Create or Update
        faculty_id = request.data.get("faculty")
        if is_faculty_admin and admin_prof.scope_faculty_id:
            faculty_id = admin_prof.scope_faculty_id
        if not faculty_id:
            return Response({"error": "Faculty ID required."}, status=status.HTTP_400_BAD_REQUEST)

        start_date = request.data.get("start_date")
        end_date = request.data.get("end_date")

        fep, _ = FacultyExamPeriod.objects.get_or_create(
            semester=semester,
            faculty_id=faculty_id,
            defaults={"start_date": start_date, "end_date": end_date, "created_by": admin_prof},
        )
        serializer = FacultyExamPeriodSerializer(
            fep,
            data={"semester": semester.id, "faculty": faculty_id, "start_date": start_date, "end_date": end_date},
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save(created_by=admin_prof)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(summary="Get effective examination period for a given faculty or department")
    @action(detail=True, methods=["get"], url_path="effective-exam-period")
    def effective_exam_period(self, request, pk=None):
        semester = self.get_object()
        faculty_id = request.query_params.get("faculty")
        department_id = request.query_params.get("department")

        from hierarchy.models import Faculty, Department
        faculty = Faculty.objects.filter(id=faculty_id).first() if faculty_id else None
        department = Department.objects.filter(id=department_id).first() if department_id else None

        school = semester.session.school
        perm = GenerationScopePermission.objects.filter(school=school).first()
        allow_faculty_exam = bool(perm and perm.allow_faculty_exam_period)

        start_date, end_date, source, fep = get_effective_exam_period(
            semester, faculty=faculty, department=department
        )

        return Response({
            "semester_id": semester.id,
            "school_id": school.id,
            "school_exam_start_date": semester.exam_start_date,
            "school_exam_end_date": semester.exam_end_date,
            "allow_faculty_exam_period": allow_faculty_exam,
            "effective_start_date": start_date,
            "effective_end_date": end_date,
            "source": source,
            "is_set": bool(start_date and end_date),
            "faculty_id": faculty.id if faculty else None,
            "faculty_name": faculty.name if faculty else None,
        })



class TimetableEntryViewSet(viewsets.ModelViewSet):
    serializer_class = TimetableEntrySerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    def get_queryset(self):
        user = self.request.user
        semester_param = self.request.query_params.get("semester")

        mine = self.request.query_params.get("mine") in ("true", "1")
        if user.role == "student" and hasattr(user, "student_profile"):
            from courses.services import get_visible_courses_for_student
            visible_courses = get_visible_courses_for_student(user.student_profile, semester=semester_param)
            qs = TimetableEntry.objects.filter(
                Q(course__in=visible_courses) | Q(entry_type="event")
            ).distinct()
        elif (user.role == "lecturer" or mine) and hasattr(user, "lecturer_profile"):
            qs = TimetableEntry.objects.filter(
                Q(course__lecturers=user.lecturer_profile) | Q(entry_type="event")
            ).distinct()
        else:
            base_scope_q = build_timetable_scope_q(user, prefix="")
            qs = TimetableEntry.objects.filter(base_scope_q).distinct()

        if semester_param:
            qs = qs.filter(semester_id=semester_param)
        department_param = self.request.query_params.get("department")
        if department_param:
            qs = qs.filter(build_department_timetable_q(department_param, prefix=""))
        faculty_param = self.request.query_params.get("faculty")
        if faculty_param:
            qs = qs.filter(build_faculty_timetable_q(faculty_param, prefix=""))
        program_param = self.request.query_params.get("program")
        if program_param and str(program_param).upper() != "ALL":
            qs = qs.filter(build_program_timetable_q(program_param, prefix=""))
        level_param = self.request.query_params.get("level")
        if level_param:
            qs = qs.filter(Q(course__level=level_param) | Q(entry_type="event"))
        entry_type_param = self.request.query_params.get("entry_type")
        if entry_type_param:
            if "," in entry_type_param:
                qs = qs.filter(entry_type__in=[t.strip() for t in entry_type_param.split(",")])
            else:
                qs = qs.filter(entry_type=entry_type_param)
        if entry_type_param and "exam" in entry_type_param.split(","):
            profile = getattr(user, "admin_profile", None)
            if not profile or not profile.is_exam_officer:
                if profile and profile.level == "department" and profile.scope_department_id:
                    has_officer = AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_department_id=profile.scope_department_id).exists()
                    if has_officer: return qs.none()
                elif profile and profile.level == "faculty" and profile.scope_faculty_id:
                    has_officer = AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_faculty_id=profile.scope_faculty_id).exists()
                    if has_officer: return qs.none()
                else:
                    return qs.none()
        exclude_entry_type = self.request.query_params.get("exclude_entry_type")
        if exclude_entry_type:
            qs = qs.exclude(entry_type=exclude_entry_type)

        include_pending = self.request.query_params.get("include_pending") in ["true", "1", True]
        if not include_pending:
            qs = qs.exclude(status=TimetableEntry.Status.PENDING_APPROVAL)

        profile = getattr(user, "admin_profile", None)
        if not profile or not (profile.is_exam_officer and profile.level in ["department", "faculty"]):
            if profile and profile.level == "department" and profile.scope_department_id:
                if AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_department_id=profile.scope_department_id).exists():
                    qs = qs.exclude(entry_type=TimetableEntry.EntryType.EXAM)
            elif profile and profile.level == "faculty" and profile.scope_faculty_id:
                if AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_faculty_id=profile.scope_faculty_id).exists():
                    qs = qs.exclude(entry_type=TimetableEntry.EntryType.EXAM)
            else:
                qs = qs.exclude(entry_type=TimetableEntry.EntryType.EXAM)
        return (
            qs.select_related(
                "course__owning_department__faculty",
                "venue",
                "created_by",
                "semester__session",
                "target_program",
            )
            .prefetch_related("course__lecturers__user")
            .distinct()
        )

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy"]:
            return [IsAuthenticated(), IsPasswordResetDone(), IsAdminUserRole(), IsNotExamOfficer()]
        return super().get_permissions()

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        entries = list(queryset)

        # Precompute in-memory conflict map for lightning fast serialization without N+1 queries
        venue_map = {}
        lec_map = {}
        for e in entries:
            if e.venue_id and e.recurrence_rule:
                key = (e.semester_id, e.recurrence_rule, e.venue_id)
                venue_map.setdefault(key, []).append(e)
            if e.course_id and e.recurrence_rule and hasattr(e, "course") and e.course:
                for lec in getattr(e.course, "lecturers").all():
                    l_key = (e.semester_id, e.recurrence_rule, lec.id)
                    lec_map.setdefault(l_key, []).append(e)

        for e in entries:
            info = {"has_conflict": False, "reason": ""}
            # 1. Venue clash
            if e.venue_id and e.recurrence_rule:
                key = (e.semester_id, e.recurrence_rule, e.venue_id)
                for other in venue_map.get(key, []):
                    if other.id != e.id and e.start_time < other.end_time and e.end_time > other.start_time:
                        code = other.course.code if other.course else "Entry"
                        v_name = e.venue.name if e.venue else "Venue"
                        info = {"has_conflict": True, "reason": f"Venue collision with {code} at {v_name}"}
                        break

            # 2. Lecturer clash
            if not info["has_conflict"] and e.course_id and e.recurrence_rule and hasattr(e, "course") and e.course:
                for lec in getattr(e.course, "lecturers").all():
                    l_key = (e.semester_id, e.recurrence_rule, lec.id)
                    for other in lec_map.get(l_key, []):
                        if other.id != e.id and e.start_time < other.end_time and e.end_time > other.start_time:
                            code = other.course.code if other.course else "Entry"
                            info = {"has_conflict": True, "reason": f"Lecturer collision: {lec.full_name} is double-booked with {code}"}
                            break
                    if info["has_conflict"]:
                        break

            e._cached_conflict_info = info

        serializer = self.get_serializer(entries, many=True)
        return Response(serializer.data)

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user.admin_profile)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)

        pending_discrepancy = serializer.context.get("pending_discrepancy")
        if pending_discrepancy:
            return Response(
                {
                    "outcome": "ROUTE_APPROVAL",
                    "message": "Booking touches a venue outside your scope and has been routed for approval.",
                    "discrepancy_request_id": pending_discrepancy.id,
                    "routed_to_admin_id": pending_discrepancy.routed_to_id,
                },
                status=status.HTTP_202_ACCEPTED,
            )

        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    @extend_schema(summary="Trigger recurrence materialization into LectureSessions", responses={200: LectureSessionSerializer(many=True)})
    @action(detail=True, methods=["post"])
    def materialize(self, request, pk=None):
        entry = self.get_object()
        sessions = materialize_timetable_entry(entry)
        serializer = LectureSessionSerializer(sessions, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class LectureSessionViewSet(viewsets.ModelViewSet):
    serializer_class = LectureSessionSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    def get_queryset(self):
        user = self.request.user
        semester_param = self.request.query_params.get("semester")

        mine = self.request.query_params.get("mine") in ("true", "1")
        if user.role == "student" and hasattr(user, "student_profile"):
            student = user.student_profile
            from courses.services import get_visible_courses_for_student
            visible_courses = get_visible_courses_for_student(student, semester=semester_param)
            qs = LectureSession.objects.filter(
                Q(timetable_entry__course__in=visible_courses)
                | Q(timetable_entry__entry_type="event")
            ).distinct()

            # Non-class rep students cannot view previous past lectures
            if not student.is_class_rep:
                qs = qs.filter(session_date__gte=date.today())
        elif (user.role == "lecturer" or mine) and hasattr(user, "lecturer_profile"):
            qs = LectureSession.objects.filter(
                Q(timetable_entry__course__lecturers=user.lecturer_profile)
                | Q(timetable_entry__entry_type="event")
            ).distinct()
        else:
            base_scope_q = build_timetable_scope_q(user, prefix="timetable_entry__")
            qs = LectureSession.objects.filter(base_scope_q).distinct()

        # Query parameters filters
        session_date = self.request.query_params.get("session_date") or self.request.query_params.get("date")
        start_date = self.request.query_params.get("start_date")
        end_date = self.request.query_params.get("end_date")
        status_param = self.request.query_params.get("status")
        program_param = self.request.query_params.get("program")
        level_param = self.request.query_params.get("level")
        entry_type_param = self.request.query_params.get("entry_type")

        if session_date:
            qs = qs.filter(session_date=session_date)
        if start_date:
            qs = qs.filter(session_date__gte=start_date)
        if end_date:
            qs = qs.filter(session_date__lte=end_date)
        if status_param and status_param != "all":
            qs = qs.filter(status=status_param)
        if semester_param:
            qs = qs.filter(timetable_entry__semester_id=semester_param)
        department_param = self.request.query_params.get("department")
        if department_param:
            qs = qs.filter(build_department_timetable_q(department_param, prefix="timetable_entry__"))
        faculty_param = self.request.query_params.get("faculty")
        if faculty_param:
            qs = qs.filter(build_faculty_timetable_q(faculty_param, prefix="timetable_entry__"))
        if program_param and str(program_param).upper() != "ALL":
            qs = qs.filter(build_program_timetable_q(program_param, prefix="timetable_entry__"))
        if level_param:
            qs = qs.filter(Q(timetable_entry__course__level=level_param) | Q(timetable_entry__entry_type="event"))
        if entry_type_param:
            if "," in entry_type_param:
                qs = qs.filter(timetable_entry__entry_type__in=[t.strip() for t in entry_type_param.split(",")])
            else:
                qs = qs.filter(timetable_entry__entry_type=entry_type_param)
            if "exam" in [part.strip() for part in entry_type_param.split(",")]:
                profile = getattr(user, "admin_profile", None)
                if not profile or not profile.is_exam_officer:
                    if profile and profile.level == "department" and profile.scope_department_id:
                        if AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_department_id=profile.scope_department_id).exists(): return qs.none()
                    elif profile and profile.level == "faculty" and profile.scope_faculty_id:
                        if AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_faculty_id=profile.scope_faculty_id).exists(): return qs.none()
                    else: return qs.none()
        exclude_entry_type = self.request.query_params.get("exclude_entry_type")
        if exclude_entry_type:
            qs = qs.exclude(timetable_entry__entry_type=exclude_entry_type)

        profile = getattr(user, "admin_profile", None)
        if not profile or not (profile.is_exam_officer and profile.level in ["department", "faculty"]):
            if profile and profile.level == "department" and profile.scope_department_id:
                if AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_department_id=profile.scope_department_id).exists():
                    qs = qs.exclude(timetable_entry__entry_type=TimetableEntry.EntryType.EXAM)
            elif profile and profile.level == "faculty" and profile.scope_faculty_id:
                if AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_faculty_id=profile.scope_faculty_id).exists():
                    qs = qs.exclude(timetable_entry__entry_type=TimetableEntry.EntryType.EXAM)
            else:
                qs = qs.exclude(timetable_entry__entry_type=TimetableEntry.EntryType.EXAM)
        return (
            qs.select_related(
                "timetable_entry__course__owning_department__faculty",
                "timetable_entry__semester__session",
                "timetable_entry__venue",
                "venue",
            )
            .prefetch_related("timetable_entry__course__lecturers__user")
            .order_by("session_date", "session_start_time")
        )

    def get_permissions(self):
        if self.action in ["update", "partial_update", "destroy", "cancel"]:
            return [IsAuthenticated(), IsPasswordResetDone()]
        return super().get_permissions()

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        session = self.get_object()

        # 1. Past sessions can NEVER be shifted
        now = timezone.now()
        dt = datetime.datetime.combine(session.session_date, session.session_end_time)
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt)
        if dt <= now:
            return Response(
                {"detail": "Past lectures/events cannot be shifted or rescheduled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2. Check jurisdiction: scope-level admin, originating creator, superuser, OR assigned lecturer
        admin_profile = getattr(request.user, "admin_profile", None)
        lecturer_profile = getattr(request.user, "lecturer_profile", None)
        is_authorized = False
        if request.user.is_superuser:
            is_authorized = True
        elif lecturer_profile and (getattr(session.timetable_entry, "course", None) and session.timetable_entry.course.lecturers.filter(id=lecturer_profile.id).exists()):
            is_authorized = True
        elif admin_profile:
            from accounts.models import AdminOfficer
            if admin_profile.level == AdminOfficer.Level.SCHOOL:
                is_authorized = True
            elif session.timetable_entry.created_by_id in (admin_profile.id, getattr(admin_profile, "user_id", None)):
                is_authorized = True
            elif admin_profile.level == AdminOfficer.Level.FACULTY and admin_profile.scope_faculty_id:
                dept = getattr(session.timetable_entry.course, "owning_department", None)
                if dept and dept.faculty_id == admin_profile.scope_faculty_id:
                    is_authorized = True
                elif not session.timetable_entry.course:
                    if session.venue and getattr(session.venue, "owning_faculty_id", None) == admin_profile.scope_faculty_id:
                        is_authorized = True
                    elif session.timetable_entry.target_program and getattr(getattr(session.timetable_entry.target_program, "department", None), "faculty_id", None) == admin_profile.scope_faculty_id:
                        is_authorized = True
                    elif session.timetable_entry.entry_type == "event":
                        is_authorized = True
            elif admin_profile.level == AdminOfficer.Level.DEPARTMENT and admin_profile.scope_department_id:
                if getattr(session.timetable_entry.course, "owning_department_id", None) == admin_profile.scope_department_id:
                    is_authorized = True
                elif not session.timetable_entry.course:
                    if session.venue and getattr(session.venue, "owning_department_id", None) == admin_profile.scope_department_id:
                        is_authorized = True
                    elif session.timetable_entry.target_program and getattr(session.timetable_entry.target_program, "department_id", None) == admin_profile.scope_department_id:
                        is_authorized = True
                    elif session.timetable_entry.entry_type == "event":
                        is_authorized = True

        if not is_authorized:
            return Response(
                {
                    "detail": "You do not have administrative jurisdiction to shift this session instance."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = self.get_serializer(session, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)

        target_venue = serializer.validated_data.get("venue", session.venue)
        target_date = serializer.validated_data.get("session_date", session.session_date)
        target_start = serializer.validated_data.get("session_start_time", session.session_start_time)
        target_end = serializer.validated_data.get("session_end_time", session.session_end_time)

        # Disallow rescheduling / shifting to past
        dt_target = datetime.datetime.combine(target_date, target_end)
        if timezone.is_naive(dt_target):
            dt_target = timezone.make_aware(dt_target)
        if dt_target <= now:
            return Response(
                {"detail": "Cannot shift or reschedule a session to a past date or time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check clash if venue, date, or time is being modified
        if (
            target_venue != session.venue
            or target_date != session.session_date
            or target_start != session.session_start_time
            or target_end != session.session_end_time
        ):
            from .conflict_engine import check_venue_overlap

            conflicts = check_venue_overlap(
                venue=target_venue,
                date=target_date,
                start_time=target_start,
                end_time=target_end,
                exclude_session_id=session.id,
            )
            if conflicts:
                return Response(
                    {
                        "detail": "Proposed venue and time conflict with an existing booking.",
                        "conflicts": conflicts,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if "status" not in serializer.validated_data:
                serializer.validated_data["status"] = LectureSession.Status.SHIFTED

        updated_session = serializer.save()

        # Dispatch SESSION_SHIFTED notification to all course recipients (students, lecturers, reps)
        if updated_session.status == LectureSession.Status.SHIFTED:
            try:
                from notifications.models import Notification
                from notifications.services import resolve_course_recipients, dispatch_event_notifications_bulk

                course = updated_session.timetable_entry.course
                if course:
                    recipients = resolve_course_recipients(course)
                    if request.user.is_authenticated and request.user not in recipients:
                        recipients.append(request.user)

                    body_msg = (
                        f"Lecture for {course.code} on {updated_session.session_date} was shifted to "
                        f"{updated_session.venue.name} ({updated_session.session_start_time.strftime('%H:%M')} - "
                        f"{updated_session.session_end_time.strftime('%H:%M')})."
                    )
                    dispatch_event_notifications_bulk(
                        recipients=recipients,
                        notification_type=Notification.NotificationType.SESSION_SHIFTED,
                        title=f"Lecture Shifted: {course.code}",
                        body=body_msg,
                        related_model="LectureSession",
                        related_id=updated_session.id,
                    )
            except Exception as e:
                import logging
                logging.getLogger(__name__).error(f"Failed to dispatch session shift notification: {e}")

        return Response(serializer.data)

    @extend_schema(summary="Cancel a lecture session instance", responses={200: LectureSessionSerializer})
    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel(self, request, pk=None):
        session = self.get_object()

        admin_profile = getattr(request.user, "admin_profile", None)
        lecturer_profile = getattr(request.user, "lecturer_profile", None)
        is_authorized = False
        if request.user.is_superuser:
            is_authorized = True
        elif lecturer_profile and (getattr(session.timetable_entry, "course", None) and session.timetable_entry.course.lecturers.filter(id=lecturer_profile.id).exists()):
            is_authorized = True
        elif admin_profile:
            from accounts.models import AdminOfficer
            if admin_profile.level == AdminOfficer.Level.SCHOOL:
                is_authorized = True
            elif session.timetable_entry.created_by_id in (admin_profile.id, getattr(admin_profile, "user_id", None)):
                is_authorized = True
            elif admin_profile.level == AdminOfficer.Level.FACULTY and admin_profile.scope_faculty_id:
                dept = getattr(session.timetable_entry.course, "owning_department", None)
                if dept and dept.faculty_id == admin_profile.scope_faculty_id:
                    is_authorized = True
                elif not session.timetable_entry.course:
                    if session.venue and getattr(session.venue, "owning_faculty_id", None) == admin_profile.scope_faculty_id:
                        is_authorized = True
                    elif session.timetable_entry.target_program and getattr(getattr(session.timetable_entry.target_program, "department", None), "faculty_id", None) == admin_profile.scope_faculty_id:
                        is_authorized = True
                    elif session.timetable_entry.entry_type == "event":
                        is_authorized = True
            elif admin_profile.level == AdminOfficer.Level.DEPARTMENT and admin_profile.scope_department_id:
                if getattr(session.timetable_entry.course, "owning_department_id", None) == admin_profile.scope_department_id:
                    is_authorized = True
                elif not session.timetable_entry.course:
                    if session.venue and getattr(session.venue, "owning_department_id", None) == admin_profile.scope_department_id:
                        is_authorized = True
                    elif session.timetable_entry.target_program and getattr(session.timetable_entry.target_program, "department_id", None) == admin_profile.scope_department_id:
                        is_authorized = True
                    elif session.timetable_entry.entry_type == "event":
                        is_authorized = True

        if not is_authorized:
            return Response(
                {"detail": "You do not have jurisdiction to cancel this session instance."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if session.status == LectureSession.Status.CANCELLED:
            return Response({"detail": "Session is already cancelled."}, status=status.HTTP_400_BAD_REQUEST)

        reason = request.data.get("reason", "")
        session.status = LectureSession.Status.CANCELLED
        session.save(update_fields=["status"])

        try:
            from notifications.models import Notification
            from notifications.services import resolve_course_recipients, dispatch_event_notifications_bulk

            course = session.timetable_entry.course
            if course:
                body_msg = f"Lecture for {course.code} on {session.session_date} ({session.session_start_time.strftime('%H:%M')} - {session.session_end_time.strftime('%H:%M')}) has been CANCELLED."
                if reason:
                    body_msg += f" Reason: {reason}"

                recipients = resolve_course_recipients(course)
                dispatch_event_notifications_bulk(
                    recipients=recipients,
                    notification_type=Notification.NotificationType.SESSION_CANCELLED,
                    title=f"Lecture Cancelled: {course.code}",
                    body=body_msg,
                    related_model="LectureSession",
                    related_id=session.id,
                )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to dispatch session cancel notification: {e}")

        return Response(self.get_serializer(session).data, status=status.HTTP_200_OK)

    @extend_schema(summary="Postpone a lecture session instance", responses={200: LectureSessionSerializer})
    @action(detail=True, methods=["post"], url_path="postpone")
    def postpone(self, request, pk=None):
        session = self.get_object()

        admin_profile = getattr(request.user, "admin_profile", None)
        lecturer_profile = getattr(request.user, "lecturer_profile", None)
        is_authorized = False
        if request.user.is_superuser:
            is_authorized = True
        elif lecturer_profile and (getattr(session.timetable_entry, "course", None) and session.timetable_entry.course.lecturers.filter(id=lecturer_profile.id).exists()):
            is_authorized = True
        elif admin_profile:
            from accounts.models import AdminOfficer
            if admin_profile.level == AdminOfficer.Level.SCHOOL:
                is_authorized = True
            elif session.timetable_entry.created_by_id in (admin_profile.id, getattr(admin_profile, "user_id", None)):
                is_authorized = True
            elif admin_profile.level == AdminOfficer.Level.FACULTY and admin_profile.scope_faculty_id:
                dept = getattr(session.timetable_entry.course, "owning_department", None)
                if dept and dept.faculty_id == admin_profile.scope_faculty_id:
                    is_authorized = True
                elif not session.timetable_entry.course:
                    if session.venue and getattr(session.venue, "owning_faculty_id", None) == admin_profile.scope_faculty_id:
                        is_authorized = True
                    elif session.timetable_entry.target_program and getattr(getattr(session.timetable_entry.target_program, "department", None), "faculty_id", None) == admin_profile.scope_faculty_id:
                        is_authorized = True
                    elif session.timetable_entry.entry_type == "event":
                        is_authorized = True
            elif admin_profile.level == AdminOfficer.Level.DEPARTMENT and admin_profile.scope_department_id:
                if getattr(session.timetable_entry.course, "owning_department_id", None) == admin_profile.scope_department_id:
                    is_authorized = True
                elif not session.timetable_entry.course:
                    if session.venue and getattr(session.venue, "owning_department_id", None) == admin_profile.scope_department_id:
                        is_authorized = True
                    elif session.timetable_entry.target_program and getattr(session.timetable_entry.target_program, "department_id", None) == admin_profile.scope_department_id:
                        is_authorized = True
                    elif session.timetable_entry.entry_type == "event":
                        is_authorized = True

        if not is_authorized:
            return Response(
                {"detail": "You do not have jurisdiction to postpone this session instance."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if session.status == LectureSession.Status.POSTPONED:
            return Response({"detail": "Session is already postponed."}, status=status.HTTP_400_BAD_REQUEST)

        reason = request.data.get("reason", "")
        session.status = LectureSession.Status.POSTPONED
        session.save(update_fields=["status"])

        try:
            from notifications.models import Notification
            from notifications.services import resolve_course_recipients, dispatch_event_notifications_bulk

            course = session.timetable_entry.course
            if course:
                body_msg = f"Lecture for {course.code} on {session.session_date} ({session.session_start_time.strftime('%H:%M')} - {session.session_end_time.strftime('%H:%M')}) has been POSTPONED."
                if reason:
                    body_msg += f" Reason: {reason}"

                recipients = resolve_course_recipients(course)
                dispatch_event_notifications_bulk(
                    recipients=recipients,
                    notification_type=Notification.NotificationType.SESSION_POSTPONED,
                    title=f"Lecture Postponed: {course.code}",
                    body=body_msg,
                    related_model="LectureSession",
                    related_id=session.id,
                )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to dispatch session postpone notification: {e}")

        return Response(self.get_serializer(session).data, status=status.HTTP_200_OK)


class ExamSittingViewSet(viewsets.ModelViewSet):
    serializer_class = ExamSittingSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    def get_queryset(self):
        user = self.request.user
        base_scope_q = build_timetable_scope_q(user, prefix="timetable_entry__")
        return (
            ExamSitting.objects.filter(base_scope_q)
            .select_related("timetable_entry__course", "timetable_entry__venue")
            .prefetch_related("invigilators")
            .distinct()
        )

    def get_permissions(self):
        if self.action in ["create", "update", "partial_update", "destroy"]:
            return [IsAuthenticated(), IsPasswordResetDone(), IsAdminUserRole(), IsNotExamOfficer()]
        return super().get_permissions()

    def list(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.role in ["student", "class_rep"]:
            return self.my_exams(request)
        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=["get"], url_path="my-exams")
    def my_exams(self, request):
        """
        Student-facing read-only endpoint returning published examination sittings
        matching the student's enrolled / visible courses for the semester.
        """
        user = request.user
        if user.role not in ["student", "class_rep"] or not hasattr(user, "student_profile"):
            return Response([])

        student = user.student_profile
        semester_param = request.query_params.get("semester") or request.query_params.get("semester_id")
        from courses.services import get_visible_courses_for_student
        visible_courses = get_visible_courses_for_student(student, semester=semester_param)
        course_map = {c.id: c for c in visible_courses}
        course_ids = set(course_map.keys())

        if not course_ids:
            return Response([])

        start_date_param = request.query_params.get("start_date") or request.query_params.get("startDate")
        end_date_param = request.query_params.get("end_date") or request.query_params.get("endDate")
        date_param = request.query_params.get("date")

        # Resolve student hierarchy scopes
        school_id = getattr(getattr(student.department, "faculty", None), "school_id", None)
        faculty_id = getattr(student.department, "faculty_id", None)
        department_id = student.department_id

        run_qs = ExamOptimizerRun.objects.filter(status=ExamOptimizerRun.Status.PUBLISHED)
        if semester_param:
            run_qs = run_qs.filter(semester_id=semester_param)
        else:
            run_qs = run_qs.filter(semester__is_active=True)

        # Priority resolution for published exam runs: school -> faculty -> department
        candidate_runs = []
        if school_id:
            candidate_runs.extend(list(run_qs.filter(scope_type="school", scope_id=school_id)))
        if faculty_id:
            candidate_runs.extend(list(run_qs.filter(scope_type="faculty", scope_id=faculty_id)))
        if department_id:
            candidate_runs.extend(list(run_qs.filter(scope_type="department", scope_id=department_id)))

        if not candidate_runs and school_id:
            candidate_runs = list(run_qs.filter(
                Q(semester__session__school_id=school_id) | Q(semester__school_id=school_id)
            ))

        results = []
        seen_course_dates = set()

        # Build override map for all relevant published runs
        run_ids = [r.id for r in candidate_runs]
        override_map = {}
        if run_ids:
            for ov in ExamScheduleOverride.objects.filter(run_id__in=run_ids):
                override_map[(ov.run_id, ov.course_id, str(ov.original_date))] = ov

        for run in candidate_runs:
            events = run.events or []
            for ev in events:
                c_id = ev.get("course_id")
                if c_id not in course_ids:
                    continue

                ev_date = ev.get("date")
                if not ev_date:
                    continue

                # Apply override if present
                override = override_map.get((run.id, c_id, str(ev_date)))
                if override and override.action == ExamScheduleOverride.ActionType.CANCELLED:
                    continue  # Exam cancelled — skip entirely

                effective_date = ev_date
                effective_start = ev.get("start_time", "09:00:00")[:5]
                effective_end = ev.get("end_time", "12:00:00")[:5]
                effective_status = "scheduled"

                if override and override.action == ExamScheduleOverride.ActionType.SHIFTED:
                    effective_date = str(override.new_date)
                    effective_start = override.new_start_time.strftime("%H:%M")
                    effective_end = override.new_end_time.strftime("%H:%M")
                    effective_status = "shifted"

                if date_param and effective_date != date_param:
                    continue
                if start_date_param and effective_date < start_date_param:
                    continue
                if end_date_param and effective_date > end_date_param:
                    continue

                dedup_key = (c_id, effective_date, effective_start)
                if dedup_key in seen_course_dates:
                    continue
                seen_course_dates.add(dedup_key)

                course_obj = course_map.get(c_id)
                venues_list = ev.get("venues") or []
                primary_venue_name = "TBA"
                primary_venue_building = ""
                primary_venue_id = ""

                if venues_list:
                    v0 = venues_list[0]
                    primary_venue_id = str(v0.get("venue_id") or "")
                    primary_venue_name = v0.get("venue_name") or "TBA"
                    if len(venues_list) > 1:
                        hall_names = [v.get("venue_name") for v in venues_list if v.get("venue_name")]
                        if hall_names:
                            primary_venue_name = ", ".join(hall_names[:2])
                            if len(hall_names) > 2:
                                primary_venue_name += f" (+{len(hall_names) - 2} more)"

                results.append({
                    "id": f"exam_opt_{run.id}_{c_id}_{ev_date}",
                    "course": {
                        "id": str(c_id),
                        "code": ev.get("course_code") or (course_obj.code if course_obj else "EXAM"),
                        "title": ev.get("course_title") or (course_obj.title if course_obj else "Examination"),
                        "department": ev.get("department_name") or (course_obj.owning_department.name if course_obj and course_obj.owning_department else None),
                        "level": str(ev.get("course_level") or (course_obj.level if course_obj else student.level)),
                    },
                    "venue": {
                        "id": primary_venue_id or "v_exam",
                        "name": primary_venue_name,
                        "building": primary_venue_building,
                    },
                    "venues": venues_list,
                    "date": effective_date,
                    "start_time": effective_start,
                    "end_time": effective_end,
                    "duration_minutes": ev.get("duration_minutes") or 120,
                    "exam_type": ev.get("exam_type", "written"),
                    "session_type": "exam",
                    "student_count": ev.get("student_count", 0),
                    "status": effective_status,
                    "is_exam": True,
                })

        # Also incorporate manual published TimetableEntry instances of type EXAM
        manual_exam_entries = TimetableEntry.objects.filter(
            entry_type=TimetableEntry.EntryType.EXAM,
            course_id__in=course_ids,
            recurrence_start_date__isnull=False,
        ).select_related("course", "venue", "semester")

        if date_param:
            manual_exam_entries = manual_exam_entries.filter(recurrence_start_date=date_param)
        if start_date_param:
            manual_exam_entries = manual_exam_entries.filter(recurrence_start_date__gte=start_date_param)
        if end_date_param:
            manual_exam_entries = manual_exam_entries.filter(recurrence_start_date__lte=end_date_param)
        if semester_param:
            manual_exam_entries = manual_exam_entries.filter(semester_id=semester_param)

        for entry in manual_exam_entries:
            ev_date = entry.recurrence_start_date.isoformat()
            start_str = entry.start_time.strftime("%H:%M") if entry.start_time else "09:00"
            end_str = entry.end_time.strftime("%H:%M") if entry.end_time else "12:00"
            dedup_key = (entry.course_id, ev_date, start_str)
            if dedup_key in seen_course_dates:
                continue
            seen_course_dates.add(dedup_key)

            sitting = getattr(entry, "exam_sitting", None)
            candidates_count = sitting.registered_candidates_count if sitting else 0

            results.append({
                "id": f"exam_entry_{entry.id}_{ev_date}",
                "course": {
                    "id": str(entry.course_id),
                    "code": entry.course.code if entry.course else entry.title,
                    "title": entry.course.title if entry.course else entry.title,
                    "department": entry.course.owning_department.name if entry.course and entry.course.owning_department else None,
                    "level": str(entry.course.level if entry.course else student.level),
                },
                "venue": {
                    "id": str(entry.venue_id) if entry.venue_id else "v_exam",
                    "name": entry.venue.name if entry.venue else "TBA",
                    "building": entry.venue.building if entry.venue else "",
                },
                "venues": [{"venue_id": entry.venue_id, "venue_name": entry.venue.name if entry.venue else "TBA"}],
                "date": ev_date,
                "start_time": start_str,
                "end_time": end_str,
                "duration_minutes": 120,
                "exam_type": "written",
                "session_type": "exam",
                "student_count": candidates_count,
                "status": entry.status if entry.status != "pending_approval" else "scheduled",
                "is_exam": True,
            })

        results.sort(key=lambda x: (x["date"], x["start_time"]))
        return Response(results)


def infer_optimizer_config_for_scope(
    scope_type: str,
    total_occurrences: int,
    data: Optional[Dict[str, Any]] = None,
) -> OptimizerConfig:
    """
    Infers optimal Genetic Algorithm hyperparameters based on the target scope level
    and problem occurrence scale, allowing explicit user overrides if provided.
    """
    data = data or {}

    if scope_type == "department":
        base_pop = 60
        base_gens = 120
        base_patience = 30
        base_mut = 0.08
    elif scope_type == "faculty":
        base_pop = 120 if total_occurrences >= 150 else 80
        base_gens = 250
        base_patience = 45
        base_mut = 0.08
    else:  # "school"
        base_pop = 180 if total_occurrences >= 300 else 120
        base_gens = 350
        base_patience = 60
        base_mut = 0.07

    return OptimizerConfig(
        population_size=data.get("population_size") or base_pop,
        max_generations=data.get("max_generations") or base_gens,
        mutation_rate=data.get("mutation_rate") or base_mut,
        patience=data.get("stagnation_limit") or base_patience,
    )


class ExamOptimizerViewSet(viewsets.ViewSet):
    """Exam officer interface for running and reading the dedicated exam optimizer."""
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    def _can_access(self, user, semester, scope_type, scope_id, manage=False, role_only=False):
        from hierarchy.models import Department, Faculty, School
        from .models import GenerationScopePermission
        try: scope_id = int(scope_id)
        except (TypeError, ValueError): return False
        profile = getattr(user, "admin_profile", None)
        if user.is_superuser or (user.is_staff and not profile): return True
        if not profile or user.role != "admin": return False

        # School and system level administrators have full access to view and optimize across their school
        if profile.level in ("school", "system", "university"):
            if profile.scope_school_id and semester.session.school_id != profile.scope_school_id:
                return False
            if scope_type == "school":
                return profile.scope_school_id == scope_id if profile.scope_school_id else True
            if scope_type == "faculty":
                return Faculty.objects.filter(pk=scope_id, school=semester.session.school).exists()
            if scope_type == "department":
                return Department.objects.filter(pk=scope_id, faculty__school=semester.session.school).exists()
            return True

        if scope_type == "school":
            return False  # Faculty and department admins cannot access school-wide scope

        school = getattr(semester.session, "school", None)
        perm = GenerationScopePermission.objects.filter(school=school).first() if school else None

        if scope_type == "department":
            department = Department.objects.filter(pk=scope_id, faculty__school=semester.session.school).first()
            if not department: return False
            assigned_officer = AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_department=department).exists()
            in_scope = profile.level == "department" and profile.scope_department_id == department.id
            fallback = not assigned_officer and in_scope
            officer = bool(profile.is_exam_officer and profile.level == "department" and profile.scope_department_id == scope_id)
            if manage:
                if officer:
                    return True
                return bool(fallback and perm and perm.allow_department_exam_generation)
            if role_only:
                return officer or fallback
            return officer or in_scope
        elif scope_type == "faculty":
            faculty = Faculty.objects.filter(pk=scope_id, school=semester.session.school).first()
            if not faculty: return False
            assigned_officer = AdminOfficer.objects.filter(is_exam_officer=True, user__is_active=True, scope_faculty=faculty).exists()
            in_scope = profile.level == "faculty" and profile.scope_faculty_id == faculty.id
            fallback = not assigned_officer and in_scope
            officer = bool(profile.is_exam_officer and profile.level == "faculty" and profile.scope_faculty_id == scope_id)
            if manage:
                if officer:
                    return True
                return bool(fallback and perm and perm.allow_faculty_exam_generation)
            if role_only:
                return officer or fallback
            return officer or in_scope
        return False

    @action(detail=False, methods=["get"], url_path="access")
    def access(self, request):
        semester = Semester.objects.filter(pk=request.query_params.get("semester")).select_related("session__school").first()
        scope_type, scope_id = request.query_params.get("scope_type"), request.query_params.get("scope_id")
        if not semester or not scope_type or not scope_id:
            return Response({"detail": "semester, scope_type and scope_id are required."}, status=400)
        can_view = self._can_access(request.user, semester, scope_type, scope_id, manage=False)
        can_optimize = self._can_access(request.user, semester, scope_type, scope_id, manage=True)
        can_manage_events = self._can_access(request.user, semester, scope_type, scope_id, role_only=True)
        return Response({"can_view": can_view, "can_optimize": can_optimize, "can_manage_events": can_manage_events})

    def _can_manage_exam_event(self, user, run, course_id):
        """
        Allows shifting/cancelling an exam event if the user can manage the run's scope,
        OR if the user is an assigned exam officer (or fallback scope admin) for the
        department/faculty where the course originates.
        """
        if self._can_access(user, run.semester, run.scope_type, run.scope_id, manage=True):
            return True

        profile = getattr(user, "admin_profile", None)
        if not profile or user.role != "admin":
            return False

        from courses.models import Course
        course = Course.objects.select_related("owning_department__faculty").filter(pk=course_id).first()
        if not course or not course.owning_department:
            return False

        if profile.level == "department" and profile.scope_department_id == course.owning_department_id:
            return self._can_access(user, run.semester, "department", profile.scope_department_id, role_only=True)
        if profile.level == "faculty" and profile.scope_faculty_id == course.owning_department.faculty_id:
            return self._can_access(user, run.semester, "faculty", profile.scope_faculty_id, role_only=True)
        return False

    @action(detail=False, methods=["get"], url_path="timetable")
    def timetable(self, request):
        semester = Semester.objects.filter(pk=request.query_params.get("semester")).select_related("session__school").first()
        scope_type, scope_id = request.query_params.get("scope_type"), request.query_params.get("scope_id")
        if not semester or not scope_type or not scope_id: return Response({"detail": "semester, scope_type and scope_id are required."}, status=400)
        if not self._can_access(request.user, semester, scope_type, scope_id):
            return Response({"detail": "Only the assigned exam officer or authorized scope administrator can view the published timetable."}, status=403)
        from hierarchy.models import Department, Faculty
        scope_candidates = [(scope_type, int(scope_id))]
        if scope_type == "department":
            department = Department.objects.select_related("faculty").get(pk=scope_id)
            scope_candidates.extend([("faculty", department.faculty_id), ("school", semester.session.school_id)])
        elif scope_type == "faculty":
            scope_candidates.append(("school", semester.session.school_id))
        run = None
        for candidate_type, candidate_id in scope_candidates:
            run = ExamOptimizerRun.objects.filter(semester=semester, scope_type=candidate_type, scope_id=candidate_id, status=ExamOptimizerRun.Status.PUBLISHED).first()
            if run: break

        events = []
        diagnostics = {}
        if run:
            events = self._effective_events(run)
            diagnostics = run.diagnostics
        elif scope_type == "school":
            # If no school-wide run exists, aggregate published runs across faculties of this school
            faculty_runs = ExamOptimizerRun.objects.filter(
                semester=semester,
                scope_type="faculty",
                status=ExamOptimizerRun.Status.PUBLISHED,
                scope_id__in=Faculty.objects.filter(school=semester.session.school).values_list("id", flat=True)
            )
            for fr in faculty_runs:
                events.extend(self._effective_events(fr))
            if events:
                diagnostics = {"scheduled": len(events), "aggregated_faculties": faculty_runs.count()}

        if run and run.scope_type != scope_type:
            if scope_type == "department":
                department = Department.objects.get(pk=scope_id)
                events = [event for event in events if event.get("department_id") in (None, department.id) or event.get("program_id") and Department.objects.filter(pk=department.id, programs__id=event.get("program_id")).exists()]
            elif scope_type == "faculty":
                department_ids = set(Department.objects.filter(faculty_id=scope_id).values_list("id", flat=True))
                events = [event for event in events if event.get("department_id") is None or event.get("department_id") in department_ids]
        return Response({"run_id": run.id if run else None, "source_scope_type": run.scope_type if run else None, "source_scope_id": run.scope_id if run else None, "events": events, "diagnostics": diagnostics})

    @action(detail=False, methods=["post"], url_path="optimize")
    def optimize(self, request):
        semester = Semester.objects.filter(pk=request.data.get("semester_id")).select_related("session__school").first()
        scope_type, scope_id = request.data.get("scope_type"), request.data.get("scope_id")
        if not semester or not scope_type or not scope_id: return Response({"detail": "semester_id, scope_type and scope_id are required."}, status=400)
        if not self._can_access(request.user, semester, scope_type, scope_id, manage=True): return Response({"detail": "Only the assigned exam officer or authorized scope administrator can run the exam optimizer."}, status=403)
        from .exam_optimizer import generate_exam_timetable
        from hierarchy.models import Department, Faculty, School
        started_at = datetime.datetime.now(datetime.timezone.utc)
        try: events, diagnostics = generate_exam_timetable(semester, scope_type, int(scope_id))
        except (ValueError, Department.DoesNotExist, Faculty.DoesNotExist, School.DoesNotExist) as exc: return Response({"detail": str(exc)}, status=400)
        if not diagnostics.get("validation", {}).get("valid", False):
            return Response({"detail": "The optimizer output did not pass independent validation.", "diagnostics": diagnostics}, status=422)
        elapsed = (datetime.datetime.now(datetime.timezone.utc) - started_at).total_seconds()
        allocations = [allocation for event in events for allocation in event["venues"]]
        utilization = [allocation["students"] / (allocation["capacity"] * max(1, allocation["turns"])) for allocation in allocations if allocation.get("capacity")]
        errors = diagnostics.get("validation", {}).get("errors", [])
        metrics = {
            "courses_total": len(events) + len(diagnostics.get("unscheduled", [])),
            "courses_scheduled": len(events),
            "courses_unscheduled": len(diagnostics.get("unscheduled", [])),
            "hard_conflicts": len(errors),
            "student_conflicts": sum("Student conflict" in item.get("reason", "") for item in errors),
            "venue_conflicts": sum("Venue conflict" in item.get("reason", "") for item in errors),
            "venue_allocations": len(allocations),
            "venues_used": len({allocation["venue_id"] for allocation in allocations}),
            "average_venue_utilization": round(sum(utilization) / len(utilization), 4) if utilization else 0,
            "active_exam_days": len({event["date"] for event in events}),
            "joined_sessions": diagnostics.get("joined_sessions", 0),
            "cbt_turns": sum(allocation.get("turns", 0) for event in events if event.get("exam_type") == "cbt" for allocation in event["venues"]),
            "maximum_exams_per_student_per_week": diagnostics.get("student_workload", {}).get("maximum_exams_per_student_per_week", 0),
            "students_over_three_exams_per_week": diagnostics.get("student_workload", {}).get("students_over_three_exams_per_week", 0),
            "average_exams_per_student_week": diagnostics.get("student_workload", {}).get("average_exams_per_student_week", 0),
            "maximum_exams_per_student_per_day": diagnostics.get("student_workload", {}).get("maximum_exams_per_student_per_day", 0),
            "runtime_seconds": round(elapsed, 3),
            "result_status": "feasible" if not diagnostics.get("unscheduled") else "best_available",
        }
        run = ExamOptimizerRun.objects.create(semester=semester, scope_type=scope_type, scope_id=scope_id, events=events, diagnostics=diagnostics, metrics=metrics, created_by=request.user)
        return Response(self._serialize_run(run), status=201)

    @staticmethod
    def _effective_events(run):
        overrides = {
            (override.course_id, str(override.original_date)): override
            for override in ExamScheduleOverride.objects.filter(run=run)
        }
        events = []
        for event in run.events or []:
            effective_event = dict(event)
            effective_event["run_id"] = run.id
            original_date = str(event.get("date", ""))
            effective_event["original_date"] = original_date
            override = overrides.get((event.get("course_id"), original_date))
            if override is None:
                effective_event["status"] = "scheduled"
            elif override.action == ExamScheduleOverride.ActionType.CANCELLED:
                effective_event["status"] = "cancelled"
            else:
                effective_event.update(
                    date=str(override.new_date),
                    start_time=override.new_start_time.strftime("%H:%M:%S"),
                    end_time=override.new_end_time.strftime("%H:%M:%S"),
                    status="shifted",
                )
            events.append(effective_event)
        return events

    @staticmethod
    def _serialize_run(run):
        scope_name = ""
        from hierarchy.models import Department, Faculty, School
        if run.scope_type == "department":
            dept = Department.objects.filter(pk=run.scope_id).first()
            scope_name = dept.name if dept else f"Department #{run.scope_id}"
        elif run.scope_type == "faculty":
            fac = Faculty.objects.filter(pk=run.scope_id).first()
            scope_name = fac.name if fac else f"Faculty #{run.scope_id}"
        elif run.scope_type == "school":
            sch = School.objects.filter(pk=run.scope_id).first() or getattr(run.semester.session, "school", None)
            scope_name = sch.name if sch else f"School #{run.scope_id}"

        def _user_name(u):
            if not u: return None
            name = f"{getattr(u, 'first_name', '')} {getattr(u, 'last_name', '')}".strip()
            return name or getattr(u, "name", "") or getattr(u, "identifier", "")

        return {
            "run_id": str(run.id),
            "semester_id": run.semester_id,
            "scope_type": run.scope_type,
            "scope_id": run.scope_id,
            "scope_name": scope_name,
            "status": run.status,
            "events": ExamOptimizerViewSet._effective_events(run),
            "diagnostics": run.diagnostics,
            "metrics": run.metrics,
            "created_at": run.created_at,
            "created_by_id": run.created_by_id,
            "created_by_name": _user_name(run.created_by),
            "approved_at": run.approved_at,
            "approved_by": run.approved_by_id,
            "approved_by_name": _user_name(run.approved_by),
            "published_at": run.published_at,
            "published_by": run.published_by_id,
            "published_by_name": _user_name(run.published_by),
        }

    def _can_access_run(self, user, run):
        """
        Returns True if the user can access the run either directly (their scope
        matches the run scope) OR indirectly (they are an exam officer / in-scope
        admin for a department/faculty that is a child of the run's scope).
        This is needed because faculty/school-wide runs contain courses that
        department-level exam officers are responsible for.
        """
        if self._can_access(user, run.semester, run.scope_type, run.scope_id):
            return True

        profile = getattr(user, "admin_profile", None)
        if not profile or user.role != "admin":
            return False

        # Allow a department exam officer (or fallback dept admin) to access a
        # faculty- or school-scoped run that covers their department.
        if profile.level == "department" and profile.scope_department_id:
            if run.scope_type == "faculty":
                from hierarchy.models import Department
                dept = Department.objects.filter(
                    pk=profile.scope_department_id,
                    faculty_id=run.scope_id,
                ).first()
                if dept:
                    return self._can_access(
                        user, run.semester, "department", profile.scope_department_id, role_only=True
                    )
            elif run.scope_type == "school":
                from hierarchy.models import Department
                dept = Department.objects.filter(
                    pk=profile.scope_department_id,
                    faculty__school_id=run.scope_id,
                ).first()
                if dept:
                    return self._can_access(
                        user, run.semester, "department", profile.scope_department_id, role_only=True
                    )

        # Allow a faculty exam officer (or fallback faculty admin) to access a
        # school-scoped run that covers their faculty.
        if profile.level == "faculty" and profile.scope_faculty_id:
            if run.scope_type == "school":
                from hierarchy.models import Faculty
                fac = Faculty.objects.filter(
                    pk=profile.scope_faculty_id,
                    school_id=run.scope_id,
                ).first()
                if fac:
                    return self._can_access(
                        user, run.semester, "faculty", profile.scope_faculty_id, role_only=True
                    )

        return False

    def _get_run(self, request, run_id):
        run = ExamOptimizerRun.objects.select_related("semester__session__school", "created_by", "approved_by", "published_by").filter(pk=run_id).first()
        if not run: return None, Response({"detail": "Exam optimizer run not found."}, status=404)
        if not self._can_access_run(request.user, run):
            return None, Response({"detail": "You do not have access to this exam optimizer run."}, status=403)
        return run, None

    @action(detail=False, methods=["get"], url_path="runs")
    def runs(self, request):
        qs = ExamOptimizerRun.objects.select_related("semester__session__school", "created_by", "approved_by", "published_by")
        semester_id = request.query_params.get("semester")
        if semester_id: qs = qs.filter(semester_id=semester_id)
        profile = getattr(request.user, "admin_profile", None)
        if not (request.user.is_superuser or (request.user.is_staff and not profile)):
            if profile and profile.level == "school": qs = qs.filter(semester__session__school_id=profile.scope_school_id)
            elif profile and profile.level == "faculty":
                # Faculty exam officers see their faculty run AND any school-wide run for their school
                from hierarchy.models import Faculty
                fac = Faculty.objects.filter(pk=profile.scope_faculty_id).select_related("school").first()
                school_id = fac.school_id if fac else None
                q = Q(scope_type="faculty", scope_id=profile.scope_faculty_id)
                if school_id:
                    q |= Q(scope_type="school", scope_id=school_id)
                qs = qs.filter(q)
            elif profile and profile.level == "department":
                # Department exam officers see their dept run, their faculty run, and school-wide run
                from hierarchy.models import Department
                dept = Department.objects.filter(pk=profile.scope_department_id).select_related("faculty__school").first()
                faculty_id = dept.faculty_id if dept else None
                school_id = dept.faculty.school_id if dept and dept.faculty else None
                q = Q(scope_type="department", scope_id=profile.scope_department_id)
                if faculty_id:
                    q |= Q(scope_type="faculty", scope_id=faculty_id)
                if school_id:
                    q |= Q(scope_type="school", scope_id=school_id)
                qs = qs.filter(q)
            else: return Response({"detail": "Administrative exam access is required."}, status=403)
        return Response([self._serialize_run(run) for run in qs[:50]])

    @action(detail=False, methods=["get"], url_path=r"runs/(?P<run_id>[^/.]+)")
    def run_detail(self, request, run_id=None):
        run, error = self._get_run(request, run_id)
        return error or Response(self._serialize_run(run))

    @action(detail=False, methods=["post"], url_path=r"runs/(?P<run_id>[^/.]+)/approve")
    def approve_run(self, request, run_id=None):
        run, error = self._get_run(request, run_id)
        if error: return error
        if not self._can_access(request.user, run.semester, run.scope_type, run.scope_id, manage=True):
            return Response({"detail": "You do not have permission to approve exam timetables for this scope."}, status=403)
        if run.status == ExamOptimizerRun.Status.PUBLISHED: return Response({"detail": "Published runs cannot be re-approved."}, status=400)
        run.status = ExamOptimizerRun.Status.APPROVED
        run.approved_by = request.user
        run.approved_at = timezone.now()
        run.save(update_fields=["status", "approved_by", "approved_at"])
        return Response(self._serialize_run(run))

    @action(detail=False, methods=["post"], url_path=r"runs/(?P<run_id>[^/.]+)/publish")
    def publish_run(self, request, run_id=None):
        run, error = self._get_run(request, run_id)
        if error: return error
        if not self._can_access(request.user, run.semester, run.scope_type, run.scope_id, manage=True):
            return Response({"detail": "You do not have permission to publish exam timetables for this scope."}, status=403)
        if run.status != ExamOptimizerRun.Status.APPROVED: return Response({"detail": "Approve the inspected exam run before publishing."}, status=400)
        now = timezone.now()
        # Cascade unpublish:
        # School scope: unpublishes all other published exam runs for this semester
        # Faculty scope: unpublishes other faculty runs for this faculty AND child department runs under this faculty
        # Department scope: unpublishes other department runs for this department
        if run.scope_type == ExamOptimizerRun.ScopeType.SCHOOL:
            ExamOptimizerRun.objects.filter(
                semester=run.semester,
                status=ExamOptimizerRun.Status.PUBLISHED,
            ).exclude(pk=run.pk).update(status=ExamOptimizerRun.Status.APPROVED)
        elif run.scope_type == ExamOptimizerRun.ScopeType.FACULTY:
            from hierarchy.models import Department
            dept_ids = list(Department.objects.filter(faculty_id=run.scope_id).values_list("id", flat=True))
            ExamOptimizerRun.objects.filter(
                semester=run.semester,
                status=ExamOptimizerRun.Status.PUBLISHED,
            ).filter(
                Q(scope_type=ExamOptimizerRun.ScopeType.FACULTY, scope_id=run.scope_id)
                | Q(scope_type=ExamOptimizerRun.ScopeType.DEPARTMENT, scope_id__in=dept_ids)
            ).exclude(pk=run.pk).update(status=ExamOptimizerRun.Status.APPROVED)
        else:
            ExamOptimizerRun.objects.filter(
                semester=run.semester,
                scope_type=ExamOptimizerRun.ScopeType.DEPARTMENT,
                scope_id=run.scope_id,
                status=ExamOptimizerRun.Status.PUBLISHED,
            ).exclude(pk=run.pk).update(status=ExamOptimizerRun.Status.APPROVED)

        run.status = ExamOptimizerRun.Status.PUBLISHED
        run.published_by = request.user
        run.published_at = now
        run.save(update_fields=["status", "published_by", "published_at"])

        # Dispatch EXAM_PUBLISHED notification to students and lecturers
        try:
            from notifications.models import Notification
            from notifications.services import resolve_course_recipients, dispatch_event_notifications_bulk
            from courses.models import Course

            events = run.events or []
            course_ids = {ev.get("course_id") for ev in events if ev.get("course_id")}
            notified_users = set()
            for c_id in course_ids:
                course = Course.objects.filter(id=c_id).first()
                if course:
                    for u in resolve_course_recipients(course, semester=run.semester):
                        notified_users.add(u)

            if notified_users:
                sem_label = run.semester.get_name_display() if run.semester else "Semester"
                dispatch_event_notifications_bulk(
                    recipients=list(notified_users),
                    notification_type=Notification.NotificationType.EXAM_PUBLISHED,
                    title=f"Exam Timetable Published: {sem_label}",
                    body=f"The examination timetable for {sem_label} has been published. Please check your schedule on TimeMap.",
                    related_model="ExamOptimizerRun",
                    related_id=run.id,
                )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"Failed to dispatch exam publish notification: {e}")

        return Response(self._serialize_run(run))

    @action(detail=False, methods=["post"], url_path=r"runs/(?P<run_id>[^/.]+)/shift-exam")
    def shift_exam(self, request, run_id=None):
        """
        Shift a single exam event within a published run to a new date/time.
        Venue is NOT changeable — only date and time can be shifted.
        Requires: course_id, original_date, new_date, new_start_time, new_end_time.
        Optional: reason.
        """
        run, error = self._get_run(request, run_id)
        if error:
            return error
        if run.status != ExamOptimizerRun.Status.PUBLISHED:
            return Response({"detail": "Only published exam runs can have individual exams shifted."}, status=400)

        course_id = request.data.get("course_id")
        original_date = request.data.get("original_date")
        new_date = request.data.get("new_date")
        new_start_time = request.data.get("new_start_time")
        new_end_time = request.data.get("new_end_time")
        reason = request.data.get("reason", "")

        if not all([course_id, original_date, new_date, new_start_time, new_end_time]):
            return Response(
                {"detail": "course_id, original_date, new_date, new_start_time, and new_end_time are required."},
                status=400,
            )

        # Locate the event in the run
        try:
            course_id = int(course_id)
        except (TypeError, ValueError):
            return Response({"detail": "course_id must be an integer."}, status=400)

        if not self._can_manage_exam_event(request.user, run, course_id):
            return Response({"detail": "Only the assigned exam officer or originating admin can shift exam events."}, status=403)

        event = next(
            (ev for ev in (run.events or []) if ev.get("course_id") == course_id and ev.get("date") == str(original_date)),
            None,
        )
        if not event:
            return Response({"detail": "No matching exam event found in this run for the given course_id and original_date."}, status=404)

        # Parse new times
        try:
            import datetime as dt_mod
            new_date_parsed = dt_mod.date.fromisoformat(str(new_date))
            new_start_parsed = dt_mod.time.fromisoformat(str(new_start_time))
            new_end_parsed = dt_mod.time.fromisoformat(str(new_end_time))
            orig_date_parsed = dt_mod.date.fromisoformat(str(original_date))
            orig_start_parsed = dt_mod.time.fromisoformat(str(event.get("start_time", "09:00:00"))[:8])
            orig_end_parsed = dt_mod.time.fromisoformat(str(event.get("end_time", "12:00:00"))[:8])
        except ValueError as exc:
            return Response({"detail": f"Invalid date/time format: {exc}"}, status=400)

        if new_start_parsed >= new_end_parsed:
            return Response({"detail": "new_start_time must be before new_end_time."}, status=400)

        today = timezone.localdate()
        if new_date_parsed < today:
            return Response({"detail": "Cannot shift an exam to a past date."}, status=400)

        # Venue-time availability check across all venues used by this event
        from .conflict_engine import check_venue_overlap
        from venues.models import Venue

        venue_conflicts = []
        for venue_alloc in event.get("venues", []):
            venue_id = venue_alloc.get("venue_id")
            if not venue_id:
                continue
            venue_obj = Venue.objects.filter(pk=venue_id).first()
            if not venue_obj:
                continue
            conflicts = check_venue_overlap(
                venue=venue_obj,
                date=new_date_parsed,
                start_time=new_start_parsed,
                end_time=new_end_parsed,
            )
            # Also check other exam events in the same run on the new date/time
            for other_ev in self._effective_events(run):
                if other_ev.get("status") == "cancelled":
                    continue
                if (
                    other_ev.get("course_id") == course_id
                    and str(other_ev.get("original_date")) == str(original_date)
                ):
                    continue
                if other_ev.get("date") != str(new_date):
                    continue
                other_start = dt_mod.time.fromisoformat(str(other_ev.get("start_time", "09:00:00"))[:8])
                other_end = dt_mod.time.fromisoformat(str(other_ev.get("end_time", "12:00:00"))[:8])
                if new_start_parsed < other_end and new_end_parsed > other_start:
                    for ov in other_ev.get("venues", []):
                        if ov.get("venue_id") == venue_id:
                            conflicts.append({
                                "type": "venue_clash",
                                "venue_id": venue_id,
                                "venue_name": venue_alloc.get("venue_name", ""),
                                "date": str(new_date),
                                "conflicting_title": other_ev.get("course_code", f"Course {other_ev.get('course_id')}"),
                            })
            if conflicts:
                venue_conflicts.extend(conflicts)

        if venue_conflicts:
            return Response(
                {"detail": "Proposed date/time conflicts with an existing booking at one or more exam venues.", "conflicts": venue_conflicts},
                status=400,
            )

        # Persist the override (upsert — re-shifting replaces previous override)
        override, _ = ExamScheduleOverride.objects.update_or_create(
            run=run,
            course_id=course_id,
            original_date=orig_date_parsed,
            defaults={
                "original_start_time": orig_start_parsed,
                "original_end_time": orig_end_parsed,
                "action": ExamScheduleOverride.ActionType.SHIFTED,
                "new_date": new_date_parsed,
                "new_start_time": new_start_parsed,
                "new_end_time": new_end_parsed,
                "reason": reason,
                "actioned_by": request.user,
            },
        )

        # Notify students, lecturers, and the course's owning admin hierarchy
        try:
            from notifications.models import Notification
            from notifications.services import resolve_course_recipients, dispatch_event_notifications_bulk
            from courses.models import Course
            from accounts.models import AdminOfficer

            course = Course.objects.filter(pk=course_id).select_related(
                "owning_department__faculty__school"
            ).first()
            if course:
                recipients = resolve_course_recipients(course, semester=run.semester)
                course_code = event.get("course_code") or course.code
                body = (
                    f"Exam for {course_code} originally scheduled on {original_date} has been "
                    f"shifted to {new_date} ({new_start_time[:5]} – {new_end_time[:5]}). "
                    f"Venue remains unchanged."
                )
                if reason:
                    body += f" Reason: {reason}"
                dispatch_event_notifications_bulk(
                    recipients=recipients,
                    notification_type=Notification.NotificationType.EXAM_RESCHEDULED,
                    title=f"Exam Rescheduled: {course_code}",
                    body=body,
                    related_model="ExamScheduleOverride",
                    related_id=override.id,
                )

                # Notify admins in the course's owning hierarchy (dept -> faculty -> school)
                # NOT the run scope — courses are shared across scopes via access grants
                admin_notify_users = set()
                dept = course.owning_department
                faculty = dept.faculty if dept else getattr(course, "owning_faculty", None)
                school = (
                    faculty.school if faculty else getattr(course, "owning_school", None)
                )
                for level_name, filter_kwargs in [
                    ("department", {"scope_department": dept} if dept else None),
                    ("faculty", {"scope_faculty": faculty} if faculty else None),
                    ("school", {"scope_school": school} if school else None),
                ]:
                    if not filter_kwargs:
                        continue
                    for a in AdminOfficer.objects.filter(
                        level=level_name, user__is_active=True, **filter_kwargs
                    ).select_related("user"):
                        if a.user and a.user != request.user:
                            admin_notify_users.add(a.user)
                if admin_notify_users:
                    dispatch_event_notifications_bulk(
                        recipients=list(admin_notify_users),
                        notification_type=Notification.NotificationType.EXAM_RESCHEDULED,
                        title=f"Exam Shifted: {course_code}",
                        body=f"Exam for {course_code} was shifted from {original_date} to {new_date} by {getattr(request.user, 'identifier', 'an admin')}.",
                        related_model="ExamScheduleOverride",
                        related_id=override.id,
                    )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error(f"Failed to dispatch exam shift notification: {exc}")

        return Response({
            "detail": "Exam successfully shifted.",
            "override_id": override.id,
            "course_id": course_id,
            "original_date": str(orig_date_parsed),
            "new_date": str(new_date_parsed),
            "new_start_time": new_start_parsed.strftime("%H:%M"),
            "new_end_time": new_end_parsed.strftime("%H:%M"),
        }, status=200)

    @action(detail=False, methods=["post"], url_path=r"runs/(?P<run_id>[^/.]+)/cancel-exam")
    def cancel_exam(self, request, run_id=None):
        """
        Cancel a single exam event within a published run.
        Requires: course_id, original_date.
        Optional: reason.
        """
        run, error = self._get_run(request, run_id)
        if error:
            return error
        if run.status != ExamOptimizerRun.Status.PUBLISHED:
            return Response({"detail": "Only published exam runs can have individual exams cancelled."}, status=400)

        course_id = request.data.get("course_id")
        original_date = request.data.get("original_date")
        reason = request.data.get("reason", "")

        if not course_id or not original_date:
            return Response({"detail": "course_id and original_date are required."}, status=400)

        try:
            course_id = int(course_id)
        except (TypeError, ValueError):
            return Response({"detail": "course_id must be an integer."}, status=400)

        if not self._can_manage_exam_event(request.user, run, course_id):
            return Response({"detail": "Only the assigned exam officer or originating admin can cancel exam events."}, status=403)

        event = next(
            (ev for ev in (run.events or []) if ev.get("course_id") == course_id and ev.get("date") == str(original_date)),
            None,
        )
        if not event:
            return Response({"detail": "No matching exam event found in this run for the given course_id and original_date."}, status=404)

        # Check if already cancelled
        existing = ExamScheduleOverride.objects.filter(
            run=run, course_id=course_id, original_date=original_date,
            action=ExamScheduleOverride.ActionType.CANCELLED,
        ).first()
        if existing:
            return Response({"detail": "This exam event is already cancelled."}, status=400)

        try:
            import datetime as dt_mod
            orig_date_parsed = dt_mod.date.fromisoformat(str(original_date))
            orig_start_parsed = dt_mod.time.fromisoformat(str(event.get("start_time", "09:00:00"))[:8])
            orig_end_parsed = dt_mod.time.fromisoformat(str(event.get("end_time", "12:00:00"))[:8])
        except ValueError as exc:
            return Response({"detail": f"Invalid date format: {exc}"}, status=400)

        effective_event = next(
            (
                item for item in self._effective_events(run)
                if item.get("course_id") == course_id
                and str(item.get("original_date")) == str(original_date)
            ),
            event,
        )
        scheduled_date = effective_event.get("date", str(original_date))

        override, _ = ExamScheduleOverride.objects.update_or_create(
            run=run,
            course_id=course_id,
            original_date=orig_date_parsed,
            defaults={
                "original_start_time": orig_start_parsed,
                "original_end_time": orig_end_parsed,
                "action": ExamScheduleOverride.ActionType.CANCELLED,
                "new_date": None,
                "new_start_time": None,
                "new_end_time": None,
                "reason": reason,
                "actioned_by": request.user,
            },
        )

        # Notify students, lecturers, and the course's owning admin hierarchy
        try:
            from notifications.models import Notification
            from notifications.services import resolve_course_recipients, dispatch_event_notifications_bulk
            from courses.models import Course
            from accounts.models import AdminOfficer

            course = Course.objects.filter(pk=course_id).select_related(
                "owning_department__faculty__school"
            ).first()
            if course:
                recipients = resolve_course_recipients(course, semester=run.semester)
                course_code = event.get("course_code") or course.code
                body = f"Exam for {course_code} scheduled on {scheduled_date} has been CANCELLED."
                if reason:
                    body += f" Reason: {reason}"
                dispatch_event_notifications_bulk(
                    recipients=recipients,
                    notification_type=Notification.NotificationType.EXAM_CANCELLED,
                    title=f"Exam Cancelled: {course_code}",
                    body=body,
                    related_model="ExamScheduleOverride",
                    related_id=override.id,
                )

                # Notify admins in the course's owning hierarchy (dept -> faculty -> school)
                # NOT the run scope — courses are shared across scopes via access grants
                admin_notify_users = set()
                dept = course.owning_department
                faculty = dept.faculty if dept else getattr(course, "owning_faculty", None)
                school = (
                    faculty.school if faculty else getattr(course, "owning_school", None)
                )
                for level_name, filter_kwargs in [
                    ("department", {"scope_department": dept} if dept else None),
                    ("faculty", {"scope_faculty": faculty} if faculty else None),
                    ("school", {"scope_school": school} if school else None),
                ]:
                    if not filter_kwargs:
                        continue
                    for a in AdminOfficer.objects.filter(
                        level=level_name, user__is_active=True, **filter_kwargs
                    ).select_related("user"):
                        if a.user and a.user != request.user:
                            admin_notify_users.add(a.user)
                if admin_notify_users:
                    dispatch_event_notifications_bulk(
                        recipients=list(admin_notify_users),
                        notification_type=Notification.NotificationType.EXAM_CANCELLED,
                        title=f"Exam Cancelled: {course_code}",
                        body=f"Exam for {course_code} on {scheduled_date} was cancelled by {getattr(request.user, 'identifier', 'an admin')}.",
                        related_model="ExamScheduleOverride",
                        related_id=override.id,
                    )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error(f"Failed to dispatch exam cancel notification: {exc}")

        return Response({
            "detail": "Exam successfully cancelled.",
            "override_id": override.id,
            "course_id": course_id,
            "original_date": str(orig_date_parsed),
            "scheduled_date": scheduled_date,
        }, status=200)

    @action(detail=False, methods=["get", "post"], url_path="export-problem")
    def export_problem(self, request):
        if request.method.lower() == "post":
            semester_id = request.data.get("semester_id")
            scope_type = request.data.get("scope_type")
            scope_id = request.data.get("scope_id")
            export_format = request.data.get("format", "json").lower()
        else:
            semester_id = request.query_params.get("semester_id") or request.query_params.get("semester")
            scope_type = request.query_params.get("scope_type", "school")
            scope_id = request.query_params.get("scope_id")
            export_format = request.query_params.get("format", "json").lower()

        if not semester_id or not scope_type or not scope_id:
            return Response({"detail": "semester_id, scope_type and scope_id are required."}, status=400)

        semester = Semester.objects.filter(pk=semester_id).select_related("session__school").first()
        if not semester:
            return Response({"detail": "Semester not found."}, status=404)

        if not self._can_access(request.user, semester, scope_type, scope_id):
            return Response({"detail": "Only the assigned exam officer or authorized scope administrator can export the exam problem."}, status=403)

        from .exam_optimizer.preprocessing.pipeline import build_exam_problem_from_db
        from .exam_optimizer.export import serialize_exam_problem_to_dict, serialize_exam_problem_to_csv

        try:
            problem = build_exam_problem_from_db(semester, scope_type, int(scope_id))
        except Exception as exc:
            return Response({"detail": f"Failed to prepare exam scheduling data: {str(exc)}"}, status=400)

        if export_format == "csv":
            csv_content = serialize_exam_problem_to_csv(problem)
            filename = f"exam_scheduling_problem_{scope_type}_{scope_id}_semester_{semester_id}.csv"
            response = HttpResponse(csv_content, content_type="text/csv")
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            return response

        data = serialize_exam_problem_to_dict(problem)
        return Response(data, status=200)


class TimetableGenerationViewSet(viewsets.ViewSet):
    """
    Automated timetable generation and discrepancy preview engine using Genetic Algorithm.
    """

    permission_classes = [IsAuthenticated, IsPasswordResetDone, CanGenerateTimetable]

    @extend_schema(
        summary="Generate a weekly timetable using Genetic Algorithm",
        request=GenerateTimetableRequestSerializer,
        responses={200: TimetableGenerationRunDetailSerializer},
    )
    def create(self, request):
        serializer = GenerateTimetableRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        semester_id = data["semester_id"]
        scope_type = data["scope_type"]
        scope_id = data["scope_id"]

        semester = Semester.objects.filter(id=semester_id).select_related("session__school").first()
        if not semester:
            return Response({"error": "Semester not found."}, status=status.HTTP_404_NOT_FOUND)

        # Check generation permission
        is_allowed, reason = check_scope_generation_permission(request.user, semester, scope_type, scope_id)
        if not is_allowed:
            return Response({"error": reason}, status=status.HTTP_403_FORBIDDEN)

        # Execute optimization
        if scope_type == "school":
            cfg = infer_optimizer_config_for_scope(
                scope_type="school",
                total_occurrences=0,
                data=data,
            )
            run = generate_school_timetable_decomposed(
                semester=semester,
                school_id=scope_id,
                config=cfg,
                initiated_by=request.user,
                publish_immediately=data.get("publish_immediately", False),
            )
            return Response(
                TimetableGenerationRunDetailSerializer(run).data,
                status=status.HTTP_200_OK,
            )

        # Build problem for faculty / department scope
        try:
            problem = build_scheduling_problem_from_db(
                semester_id=semester_id,
                scope_type=scope_type,
                scope_id=scope_id,
            )
        except Exception as e:
            return Response(
                {"error": f"Failed to prepare scheduling data: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Configure optimizer - auto-inferred from scope level and occurrence scale
        config = infer_optimizer_config_for_scope(
            scope_type=scope_type,
            total_occurrences=len(problem.occurrences),
            data=data,
        )

        # Execute optimization
        result = generate_timetable(problem, config=config)

        # Save run record
        now = datetime.datetime.now(datetime.timezone.utc)
        run = TimetableGenerationRun.objects.create(
            semester=semester,
            scope_type=scope_type,
            scope_id=scope_id,
            scope_name=problem.scope_name,
            status=TimetableGenerationRun.Status.COMPLETED,
            result_status=result.status.lower(),
            hard_conflicts_count=result.hard_conflicts_count,
            student_conflicts_count=result.evaluation.student_conflicts,
            lecturer_conflicts_count=result.evaluation.lecturer_conflicts,
            venue_conflicts_count=result.evaluation.venue_conflicts,
            daily_limit_violations_count=result.evaluation.daily_limit_violations,
            occurrence_day_violations_count=result.evaluation.occurrence_day_violations,
            capacity_penalty=result.evaluation.capacity_penalty,
            fitness_score=result.fitness,
            conflict_report=result.conflict_report,
            generation_metrics={
                "generations_run": result.generation_count,
                "runtime_seconds": result.runtime_seconds,
                "elapsed_seconds": result.runtime_seconds,
                "occurrences_total": problem.total_occurrences,
            },
            assignments_payload=result.assignments_payload,
            initiated_by=request.user,
            completed_at=now,
        )

        # If publish_immediately was requested
        if data.get("publish_immediately", False):
            publish_generation_run(run, created_by_admin=request.user)

        return Response(
            TimetableGenerationRunDetailSerializer(run).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Generate a timetable with live Server-Sent Events (SSE) progress streaming",
        request=GenerateTimetableRequestSerializer,
    )
    @action(detail=False, methods=["post"], url_path="stream")
    def stream(self, request):
        serializer = GenerateTimetableRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        semester_id = data["semester_id"]
        scope_type = data["scope_type"]
        scope_id = data["scope_id"]

        semester = Semester.objects.filter(id=semester_id).select_related("session__school").first()
        if not semester:
            return Response({"error": "Semester not found."}, status=status.HTTP_404_NOT_FOUND)

        is_allowed, reason = check_scope_generation_permission(request.user, semester, scope_type, scope_id)
        if not is_allowed:
            return Response({"error": reason}, status=status.HTTP_403_FORBIDDEN)

        user = request.user
        publish_immediately = data.get("publish_immediately", False)

        def _touch_gunicorn_heartbeat():
            """
            On Linux, Gunicorn master monitors worker health by checking the mtime of the
            worker's temporary heartbeat file (prefix 'wgunicorn-').
            Touching open wgunicorn file descriptors prevents Gunicorn arbiter timeouts
            during long-running generator execution even on sync workers.
            """
            try:
                now = time.monotonic()
                fd_dir = "/proc/self/fd"
                if os.path.exists(fd_dir):
                    for entry in os.listdir(fd_dir):
                        try:
                            target = os.readlink(os.path.join(fd_dir, entry))
                            if "wgunicorn" in target:
                                os.utime(int(entry), (now, now))
                        except (OSError, ValueError):
                            pass
            except Exception:
                pass

        def event_stream():
            queue: list = []

            def progress_cb(evt: dict):
                queue.append(evt)

            if scope_type == "school":
                run_holder: dict = {}
                error_holder: dict = {}

                def target():
                    try:
                        cfg = infer_optimizer_config_for_scope(
                            scope_type="school",
                            total_occurrences=0,
                            data=data,
                        )
                        run = generate_school_timetable_decomposed(
                            semester=semester,
                            school_id=scope_id,
                            config=cfg,
                            progress_callback=progress_cb,
                            initiated_by=user,
                            publish_immediately=publish_immediately,
                        )
                        run_holder["run"] = run
                    except Exception as exc:
                        error_holder["error"] = str(exc)
                    finally:
                        from django.db import connection
                        connection.close()

                t = threading.Thread(target=target)
                t.start()

                last_keepalive = time.time()
                completed_emitted = False

                while t.is_alive() or queue:
                    if queue:
                        while queue:
                            evt = queue.pop(0)
                            if evt.get("stage") == "complete":
                                completed_emitted = True
                            yield f"data: {json.dumps(evt)}\n\n"
                        last_keepalive = time.time()
                        _touch_gunicorn_heartbeat()
                    else:
                        now_ts = time.time()
                        if now_ts - last_keepalive >= 2.0:
                            _touch_gunicorn_heartbeat()
                            yield ": ping\n\n"
                            last_keepalive = now_ts
                        time.sleep(0.08)

                t.join()
                if error_holder:
                    yield f"data: {json.dumps({'stage': 'error', 'message': error_holder['error']})}\n\n"
                elif not completed_emitted and "run" in run_holder:
                    r = run_holder["run"]
                    yield f"data: {json.dumps({'stage': 'complete', 'percent': 100, 'message': 'School-wide timetable generated successfully!', 'runId': str(r.id), 'run': TimetableGenerationRunDetailSerializer(r).data})}\n\n"
            else:
                try:
                    yield f"data: {json.dumps({'stage': 'init', 'percent': 5, 'message': f'Preparing {scope_type.capitalize()} schedule...'})}\n\n"

                    def ga_cb(gen, max_gen, best_eval):
                        pct = min(95, 10 + int((gen / max_gen) * 85))
                        yield_data = {
                            "stage": "faculty",
                            "percent": pct,
                            "step": gen,
                            "totalSteps": max_gen,
                            "message": f"Generation {gen}/{max_gen} — Hard conflicts: {best_eval.hard_conflicts}",
                        }
                        queue.append(yield_data)

                    run_holder = {}
                    error_holder = {}

                    def target_single():
                        try:
                            problem = build_scheduling_problem_from_db(
                                semester_id=semester_id,
                                scope_type=scope_type,
                                scope_id=scope_id,
                            )
                            total_occ = len(problem.occurrences)
                            queue.append({
                                "stage": "init",
                                "percent": 10,
                                "message": f"Loaded {scope_type.capitalize()} model ({total_occ} occurrences). Running optimizer...",
                            })
                            cfg = infer_optimizer_config_for_scope(
                                scope_type=scope_type,
                                total_occurrences=total_occ,
                                data=data,
                            )
                            result = generate_timetable(problem, config=cfg, progress_callback=ga_cb)
                            now = datetime.datetime.now(datetime.timezone.utc)
                            run = TimetableGenerationRun.objects.create(
                                semester=semester,
                                scope_type=scope_type,
                                scope_id=scope_id,
                                scope_name=problem.scope_name,
                                status=TimetableGenerationRun.Status.COMPLETED,
                                result_status=result.status.lower(),
                                hard_conflicts_count=result.hard_conflicts_count,
                                student_conflicts_count=result.evaluation.student_conflicts,
                                lecturer_conflicts_count=result.evaluation.lecturer_conflicts,
                                venue_conflicts_count=result.evaluation.venue_conflicts,
                                daily_limit_violations_count=result.evaluation.daily_limit_violations,
                                occurrence_day_violations_count=result.evaluation.occurrence_day_violations,
                                capacity_penalty=result.evaluation.capacity_penalty,
                                fitness_score=result.fitness,
                                conflict_report=result.conflict_report,
                                generation_metrics={
                                    "generations_run": result.generation_count,
                                    "runtime_seconds": result.runtime_seconds,
                                    "elapsed_seconds": result.runtime_seconds,
                                    "occurrences_total": problem.total_occurrences,
                                },
                                assignments_payload=result.assignments_payload,
                                initiated_by=user,
                                completed_at=now,
                            )
                            if publish_immediately:
                                publish_generation_run(run, created_by_admin=user)
                            run_holder["run"] = run
                        except Exception as e:
                            error_holder["error"] = str(e)
                        finally:
                            from django.db import connection
                            connection.close()

                    t2 = threading.Thread(target=target_single)
                    t2.start()

                    last_keepalive = time.time()
                    while t2.is_alive() or queue:
                        if queue:
                            while queue:
                                evt = queue.pop(0)
                                yield f"data: {json.dumps(evt)}\n\n"
                            last_keepalive = time.time()
                            _touch_gunicorn_heartbeat()
                        else:
                            now_ts = time.time()
                            if now_ts - last_keepalive >= 2.0:
                                _touch_gunicorn_heartbeat()
                                yield ": ping\n\n"
                                last_keepalive = now_ts
                            time.sleep(0.08)

                    t2.join()
                    if error_holder:
                        yield f"data: {json.dumps({'stage': 'error', 'message': error_holder['error']})}\n\n"
                    elif "run" in run_holder:
                        r = run_holder["run"]
                        yield f"data: {json.dumps({'stage': 'complete', 'percent': 100, 'message': 'Timetable generated successfully!', 'runId': str(r.id), 'run': TimetableGenerationRunDetailSerializer(r).data})}\n\n"
                except Exception as e:
                    yield f"data: {json.dumps({'stage': 'error', 'message': str(e)})}\n\n"

        response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
        response["Cache-Control"] = "no-cache, no-transform"
        response["X-Accel-Buffering"] = "no"
        response["Connection"] = "keep-alive"
        return response

    @extend_schema(summary="List past timetable generation runs", responses={200: TimetableGenerationRunSerializer(many=True)})
    @action(detail=False, methods=["get"], url_path="runs")
    def list_runs(self, request):
        qs = TimetableGenerationRun.objects.select_related("semester__session__school", "initiated_by")
        user = request.user
        if not (user.is_superuser or (user.is_staff and not hasattr(user, "admin_profile"))):
            if hasattr(user, "admin_profile") and user.admin_profile.level == "school":
                qs = qs.filter(semester__session__school=user.admin_profile.scope_school)

        semester_id = request.query_params.get("semester")
        if semester_id:
            qs = qs.filter(semester_id=semester_id)
        scope_type = request.query_params.get("scope_type")
        if scope_type:
            qs = qs.filter(scope_type=scope_type)
        scope_id = request.query_params.get("scope_id")
        if scope_id:
            qs = qs.filter(scope_id=scope_id)
        if user.id:
            qs = qs.filter(Q(initiated_by_id=user.id) | Q(is_published=True))

        return Response(TimetableGenerationRunSerializer(qs[:50], many=True).data)

    @extend_schema(summary="Get specific generation run detail and conflict diagnostics", responses={200: TimetableGenerationRunDetailSerializer})
    @action(detail=False, methods=["get"], url_path="runs/(?P<run_id>[^/.]+)")
    def get_run(self, request, run_id=None):
        run = TimetableGenerationRun.objects.filter(id=run_id).select_related("semester__session__school", "initiated_by").first()
        if not run:
            return Response({"error": "Generation run not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(TimetableGenerationRunDetailSerializer(run).data)

    @extend_schema(summary="Publish a generated timetable run into live timetable entries")
    @action(detail=False, methods=["post"], url_path="runs/(?P<run_id>[^/.]+)/publish")
    def publish_run(self, request, run_id=None):
        run = TimetableGenerationRun.objects.filter(id=run_id).select_related("semester__session__school").first()
        if not run:
            return Response({"error": "Generation run not found."}, status=status.HTTP_404_NOT_FOUND)

        is_allowed, reason = check_scope_generation_permission(request.user, run.semester, run.scope_type, run.scope_id)
        if not is_allowed:
            return Response({"error": reason}, status=status.HTTP_403_FORBIDDEN)

        try:
            pub_result = publish_generation_run(run, created_by_admin=request.user)
            return Response(pub_result, status=status.HTTP_200_OK)
        except Exception as e:
            return Response({"error": f"Publish failed: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

    @extend_schema(summary="Get or update generation permissions for a school", responses={200: GenerationScopePermissionSerializer})
    @action(detail=False, methods=["get", "patch"], url_path="permissions")
    def permissions_endpoint(self, request):
        if request.method.lower() == "patch":
            admin_prof = getattr(request.user, "admin_profile", None)
            is_school_admin = request.user.role == "admin" and admin_prof and admin_prof.level == "school"
            is_system_admin = (
                request.user.is_superuser
                or (admin_prof and admin_prof.level in ["system", "university"])
                or (request.user.is_staff and not admin_prof)
            )

            if not (is_school_admin or is_system_admin):
                return Response(
                    {"error": "Only school administrators can configure timetable generation permissions."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            school_id = request.data.get("school")
            if not school_id:
                if is_school_admin and admin_prof.scope_school_id:
                    school_id = admin_prof.scope_school_id
                else:
                    return Response({"error": "School ID required."}, status=status.HTTP_400_BAD_REQUEST)

            if is_school_admin and admin_prof.scope_school_id:
                if int(school_id) != admin_prof.scope_school_id:
                    return Response(
                        {"error": "School administrators can only configure timetable generation permissions for their assigned school."},
                        status=status.HTTP_403_FORBIDDEN,
                    )

            perm, _ = GenerationScopePermission.objects.get_or_create(school_id=school_id)
            serializer = GenerationScopePermissionSerializer(perm, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            # If allow_faculty_exam_period is revoked, clear custom faculty exam periods for this school
            if not perm.allow_faculty_exam_period:
                FacultyExamPeriod.objects.filter(faculty__school_id=school_id).delete()
            return Response(serializer.data)

        # GET
        user = request.user
        school_id = request.query_params.get("school")
        if not school_id:
            if hasattr(user, "admin_profile") and user.admin_profile.scope_school_id:
                school_id = user.admin_profile.scope_school_id
            elif hasattr(user, "admin_profile") and user.admin_profile.scope_faculty:
                school_id = user.admin_profile.scope_faculty.school_id
            elif hasattr(user, "admin_profile") and user.admin_profile.scope_department and user.admin_profile.scope_department.faculty:
                school_id = user.admin_profile.scope_department.faculty.school_id

        if not school_id:
            return Response({"error": "School ID required."}, status=status.HTTP_400_BAD_REQUEST)

        perm, _ = GenerationScopePermission.objects.get_or_create(school_id=school_id)
        return Response(GenerationScopePermissionSerializer(perm).data)

    @extend_schema(summary="Export scheduling problem dataset as hierarchical JSON or CSV", request=GenerateTimetableRequestSerializer)
    @action(detail=False, methods=["get", "post"], url_path="export-problem")
    def export_problem(self, request):
        if request.method.lower() == "post":
            serializer = GenerateTimetableRequestSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            semester_id = data["semester_id"]
            scope_type = data["scope_type"]
            scope_id = data["scope_id"]
            export_format = request.data.get("format", "json").lower()
        else:
            semester_id = request.query_params.get("semester_id") or request.query_params.get("semester")
            scope_type = request.query_params.get("scope_type", "school")
            scope_id = request.query_params.get("scope_id")
            export_format = request.query_params.get("format", "json").lower()
            if not semester_id or not scope_id:
                return Response(
                    {"error": "Both semester_id and scope_id are required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        semester = Semester.objects.filter(id=semester_id).select_related("session__school").first()
        if not semester:
            return Response({"error": "Semester not found."}, status=status.HTTP_404_NOT_FOUND)

        is_allowed, reason = check_scope_generation_permission(request.user, semester, scope_type, scope_id)
        if not is_allowed:
            return Response({"error": reason}, status=status.HTTP_403_FORBIDDEN)

        try:
            problem = build_scheduling_problem_from_db(
                semester_id=semester_id,
                scope_type=scope_type,
                scope_id=scope_id,
            )
        except Exception as e:
            return Response(
                {"error": f"Failed to prepare scheduling data: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if export_format == "csv":
            csv_content = serialize_problem_to_csv(problem)
            filename = f"scheduling_problem_{scope_type}_{scope_id}_semester_{semester_id}.csv"
            response = HttpResponse(csv_content, content_type="text/csv")
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            return response

        json_data = serialize_problem_to_dict(problem)
        return Response(json_data, status=status.HTTP_200_OK)
