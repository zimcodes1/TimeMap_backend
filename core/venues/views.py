from accounts.permissions import (
    IsAdminUserRole,
    IsNotExamOfficer,
    IsPasswordResetDone,
    get_user_scope_departments,
    get_user_scope_faculties,
    get_user_scope_schools,
    is_user_exam_officer,
)
from django.db.models import Q
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import Facility, Venue
from .serializers import FacilitySerializer, VenueSerializer


class FacilityViewSet(viewsets.ModelViewSet):
    queryset = Facility.objects.all()
    serializer_class = FacilitySerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    def get_permissions(self):
        if self.action in ["create", "destroy", "deactivate", "activate"]:
            return [IsAuthenticated(), IsPasswordResetDone(), IsAdminUserRole(), IsNotExamOfficer()]
        if self.action in ["update", "partial_update"]:
            return [IsAuthenticated(), IsPasswordResetDone(), IsAdminUserRole()]
        return super().get_permissions()

    def update(self, request, *args, **kwargs):
        if is_user_exam_officer(request.user):
            allowed_fields = {"exam_capacity"}
            disallowed = set(request.data.keys()) - allowed_fields
            if disallowed:
                return Response(
                    {"detail": "Exam Officers may only update a venue's exam capacity."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            kwargs["partial"] = True
        return super().update(request, *args, **kwargs)


class VenueViewSet(viewsets.ModelViewSet):
    serializer_class = VenueSerializer
    permission_classes = [IsAuthenticated, IsPasswordResetDone]

    def get_queryset(self):
        user = self.request.user
        params = getattr(self.request, "query_params", getattr(self.request, "GET", {}))
        course_param = params.get("course") or params.get("course_id")

        qs = None
        if course_param:
            from courses.models import Course, CourseAccessGrant
            from scheduling.optimizer.models.course import CourseData
            from scheduling.optimizer.models.venue import VenueData
            from scheduling.optimizer.preprocessing.venues import filter_allowed_venues

            try:
                course = (
                    Course.objects.select_related(
                        "owning_department__faculty__school",
                        "owning_faculty__school",
                        "owning_school",
                    )
                    .prefetch_related("access_grants")
                    .filter(Q(id=course_param) if str(course_param).isdigit() else Q(code__iexact=str(course_param)))
                    .first()
                )
                if course:
                    recv_dept_ids = tuple(
                        grant.granted_to_department_id
                        for grant in course.access_grants.filter(status=CourseAccessGrant.Status.APPROVED)
                        if grant.granted_to_department_id
                    )
                    dept_id = course.owning_department_id
                    fac_id = course.owning_faculty_id or (
                        course.owning_department.faculty_id if course.owning_department else None
                    )
                    sch_id = course.owning_school_id or (
                        course.owning_faculty.school_id
                        if course.owning_faculty
                        else (
                            course.owning_department.faculty.school_id
                            if course.owning_department and course.owning_department.faculty
                            else None
                        )
                    )

                    c_data = CourseData(
                        id=course.id,
                        code=course.code,
                        title=course.title,
                        level=course.level,
                        department_id=dept_id or 0,
                        department_name=course.owning_department.name if course.owning_department else "",
                        course_type=course.course_type,
                        owning_level=course.owning_level,
                        faculty_id=fac_id,
                        school_id=sch_id,
                        receiving_department_ids=recv_dept_ids,
                        is_general=(course.owning_level == Course.OwningLevel.GENERAL),
                    )

                    venues_qs = Venue.objects.filter(is_active=True).select_related(
                        "owning_department", "owning_faculty", "owning_school"
                    )
                    v_data = [
                        VenueData(
                            id=v.id,
                            name=v.name,
                            venue_type=v.venue_type,
                            capacity=v.capacity,
                            owning_level=v.owning_level,
                            owning_department_id=v.owning_department_id,
                            owning_faculty_id=v.owning_faculty_id,
                            owning_school_id=v.owning_school_id,
                        )
                        for v in venues_qs
                    ]

                    allowed_ids = filter_allowed_venues(c_data, v_data)
                    if allowed_ids:
                        qs = venues_qs.filter(id__in=allowed_ids)
                    else:
                        qs = Venue.objects.none()
            except Exception:
                pass

        if qs is None:
            if user.is_superuser or (user.is_staff and not hasattr(user, "admin_profile")):
                qs = Venue.objects.all()
            elif (user.role in ["admin", "system_admin"] or user.is_superuser) and hasattr(user, "admin_profile"):
                admin_prof = user.admin_profile
                level = admin_prof.level

                if level in ["system", "university"]:
                    qs = Venue.objects.all()
                elif level == "school":
                    if not admin_prof.scope_school:
                        qs = Venue.objects.none()
                    else:
                        qs = Venue.objects.filter(
                            Q(owning_level=Venue.OwningLevel.SCHOOL, owning_school=admin_prof.scope_school)
                            | Q(owning_level=Venue.OwningLevel.FACULTY, owning_faculty__school=admin_prof.scope_school)
                            | Q(owning_level=Venue.OwningLevel.DEPARTMENT, owning_department__faculty__school=admin_prof.scope_school)
                        ).distinct()
                elif level == "faculty":
                    if not admin_prof.scope_faculty:
                        qs = Venue.objects.none()
                    else:
                        qs = Venue.objects.filter(
                            Q(owning_level=Venue.OwningLevel.FACULTY, owning_faculty=admin_prof.scope_faculty)
                            | Q(owning_level=Venue.OwningLevel.DEPARTMENT, owning_department__faculty=admin_prof.scope_faculty)
                        ).distinct()
                elif level == "department":
                    if not admin_prof.scope_department:
                        qs = Venue.objects.none()
                    else:
                        qs = Venue.objects.filter(
                            Q(owning_level=Venue.OwningLevel.DEPARTMENT, owning_department=admin_prof.scope_department)
                            | Q(owning_level=Venue.OwningLevel.FACULTY, owning_faculty=admin_prof.scope_department.faculty)
                        ).distinct()
            elif user.role == "lecturer" and hasattr(user, "lecturer_profile"):
                lec_dept = user.lecturer_profile.department
                if lec_dept:
                    fac = lec_dept.faculty
                    sch = fac.school if fac else None
                    conds = Q(owning_department=lec_dept)
                    if fac:
                        conds |= Q(owning_faculty=fac)
                    if sch:
                        conds |= Q(owning_school=sch)
                    qs = Venue.objects.filter(conds, is_active=True).distinct()
                else:
                    qs = Venue.objects.none()
            elif user.role == "student" and hasattr(user, "student_profile"):
                stu_dept = user.student_profile.department
                if stu_dept:
                    fac = stu_dept.faculty
                    sch = fac.school if fac else None
                    conds = Q(owning_department=stu_dept)
                    if fac:
                        conds |= Q(owning_faculty=fac)
                    if sch:
                        conds |= Q(owning_school=sch)
                    qs = Venue.objects.filter(conds, is_active=True).distinct()
                else:
                    qs = Venue.objects.none()
            else:
                qs = Venue.objects.none()

        # Timeslot availability filtering
        start_time_param = params.get("start_time")
        end_time_param = params.get("end_time")
        available_only = params.get("available_only") in ["true", "True", "1", True] or (start_time_param and end_time_param)

        if available_only and start_time_param and end_time_param:
            try:
                import datetime
                from scheduling.models import LectureSession, TimetableEntry

                def _parse_time(t_str):
                    if isinstance(t_str, datetime.time):
                        return t_str
                    parts = str(t_str).strip().split(":")
                    return datetime.time(
                        int(parts[0]),
                        int(parts[1]),
                        int(parts[2]) if len(parts) > 2 else 0,
                    )

                req_start = _parse_time(start_time_param)
                req_end = _parse_time(end_time_param)

                weekday_param = params.get("weekday") or params.get("day_of_week") or params.get("day")
                date_param = params.get("date")
                semester_id = params.get("semester")
                exclude_entry_id = params.get("exclude_entry") or params.get("exclude_timetable_entry")
                exclude_session_id = params.get("exclude_session")

                WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
                DAY_CODES = ["MO", "TU", "WE", "TH", "FR"]

                target_day_idx = None
                if weekday_param:
                    weekday_clean = weekday_param.strip().capitalize()
                    for idx, name in enumerate(WEEKDAY_NAMES):
                        if name.lower().startswith(weekday_clean[:2].lower()):
                            target_day_idx = idx
                            break

                target_date = None
                if date_param:
                    try:
                        target_date = datetime.datetime.strptime(date_param.strip(), "%Y-%m-%d").date()
                        if target_day_idx is None:
                            target_day_idx = target_date.weekday()
                    except ValueError:
                        pass

                # Jummat Friday 12pm-2pm check: strictly prohibited across the university
                if target_day_idx == 4:
                    jummat_start = datetime.time(12, 0)
                    jummat_end = datetime.time(14, 0)
                    if req_start < jummat_end and req_end > jummat_start:
                        return Venue.objects.none()

                booked_venue_ids = set()

                # 1. Check against active LectureSession instances
                sess_qs = LectureSession.objects.filter(
                    session_start_time__lt=req_end,
                    session_end_time__gt=req_start,
                ).exclude(
                    status__in=[
                        LectureSession.Status.CANCELLED,
                        LectureSession.Status.POSTPONED,
                    ]
                )

                if exclude_session_id:
                    sess_qs = sess_qs.exclude(id=exclude_session_id)
                if exclude_entry_id:
                    sess_qs = sess_qs.exclude(timetable_entry_id=exclude_entry_id)

                if target_date:
                    sess_qs = sess_qs.filter(session_date=target_date)
                elif target_day_idx is not None:
                    # In Django ORM, session_date__week_day: 1=Sunday, 2=Monday, 3=Tuesday, 4=Wednesday, 5=Thursday, 6=Friday, 7=Saturday
                    sess_qs = sess_qs.filter(session_date__week_day=target_day_idx + 2)
                    if semester_id:
                        sess_qs = sess_qs.filter(timetable_entry__semester_id=semester_id)

                booked_venue_ids.update(sess_qs.values_list("venue_id", flat=True))

                # 2. Check against TimetableEntry patterns
                entry_qs = TimetableEntry.objects.filter(
                    start_time__lt=req_end,
                    end_time__gt=req_start,
                ).exclude(
                    status__in=[
                        TimetableEntry.Status.CANCELLED,
                        TimetableEntry.Status.POSTPONED,
                    ]
                )

                if exclude_entry_id:
                    entry_qs = entry_qs.exclude(id=exclude_entry_id)
                if semester_id:
                    entry_qs = entry_qs.filter(semester_id=semester_id)

                if target_day_idx is not None:
                    day_code = DAY_CODES[target_day_idx]
                    day_name = WEEKDAY_NAMES[target_day_idx]
                    day_q = Q(recurrence_rule__icontains=day_code) | Q(recurrence_rule__icontains=day_name)
                    if target_date:
                        day_q |= Q(recurrence_start_date=target_date, recurrence_rule__isnull=True)
                    else:
                        day_q |= Q(recurrence_start_date__week_day=target_day_idx + 2, recurrence_rule__isnull=True)
                    entry_qs = entry_qs.filter(day_q)

                booked_venue_ids.update(entry_qs.values_list("venue_id", flat=True))

                if booked_venue_ids:
                    qs = qs.exclude(id__in=booked_venue_ids)

            except Exception:
                pass

        return (
            qs.select_related("owning_department", "owning_faculty", "owning_school")
            .prefetch_related("facilities")
            .distinct()
            .order_by("name")
        )

    def get_permissions(self):
        if self.action in ["create", "destroy", "deactivate", "activate"]:
            return [IsAuthenticated(), IsPasswordResetDone(), IsAdminUserRole(), IsNotExamOfficer()]
        if self.action in ["update", "partial_update"]:
            return [IsAuthenticated(), IsPasswordResetDone(), IsAdminUserRole()]
        return super().get_permissions()

    def update(self, request, *args, **kwargs):
        if is_user_exam_officer(request.user):
            allowed_fields = {"exam_capacity"}
            disallowed = set(request.data.keys()) - allowed_fields
            if disallowed:
                return Response(
                    {"detail": "Exam Officers may only update a venue's exam capacity."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            kwargs["partial"] = True
        return super().update(request, *args, **kwargs)

    @extend_schema(summary="Deactivate a venue", responses={200: VenueSerializer})
    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        venue = self.get_object()
        venue.is_active = False
        venue.save(update_fields=["is_active"])
        return Response(VenueSerializer(venue).data, status=status.HTTP_200_OK)

    @extend_schema(summary="Activate a venue", responses={200: VenueSerializer})
    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        venue = self.get_object()
        venue.is_active = True
        venue.save(update_fields=["is_active"])
        return Response(VenueSerializer(venue).data, status=status.HTTP_200_OK)

    @extend_schema(summary="Get available standard time slots for a venue on a given date or weekday (excluding Friday 12pm-2pm Jummat)")
    @action(detail=True, methods=["get"])
    def availability(self, request, pk=None):
        import datetime
        from scheduling.models import LectureSession, TimetableEntry

        venue = self.get_object()
        date_str = request.query_params.get("date")
        weekday_param = request.query_params.get("weekday") or request.query_params.get("day")

        today = datetime.date.today()
        WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
        DAY_CODES = ["MO", "TU", "WE", "TH", "FR"]

        if weekday_param:
            weekday_clean = weekday_param.strip().capitalize()
            day_idx = None
            for idx, name in enumerate(WEEKDAY_NAMES):
                if name.lower().startswith(weekday_clean[:2].lower()):
                    day_idx = idx
                    break
            if day_idx is None:
                day_idx = 0

            # Resolve to date of the current active week
            monday_of_week = today - datetime.timedelta(days=today.weekday())
            date_val = monday_of_week + datetime.timedelta(days=day_idx)
            weekday_name = WEEKDAY_NAMES[day_idx]
        elif date_str:
            try:
                date_val = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                day_idx = date_val.weekday()
                weekday_name = WEEKDAY_NAMES[day_idx] if day_idx < 5 else date_val.strftime("%A")
            except ValueError:
                return Response({"detail": "Invalid date format, use YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)
        else:
            date_val = today
            day_idx = date_val.weekday()
            weekday_name = WEEKDAY_NAMES[day_idx] if day_idx < 5 else date_val.strftime("%A")

        # Weekend check: university lectures occur Monday through Friday only
        if day_idx >= 5:
            return Response({
                "venue_id": venue.id,
                "venue_name": venue.name,
                "date": str(date_val),
                "weekday": weekday_name,
                "operating_hours": "8:00 AM - 6:00 PM (Mon-Fri)",
                "available_time_ranges": "No lectures scheduled on weekends.",
                "slots": [],
                "booked_slots": [],
            }, status=status.HTTP_200_OK)

        is_friday = (day_idx == 4)

        # Standard 2-hour university lecture periods (5 standard periods per day):
        # Period 0: 08:00 - 10:00
        # Period 1: 10:00 - 12:00
        # Period 2: 12:00 - 14:00 (EXCLUDED on Friday for Jummat prayer)
        # Period 3: 14:00 - 16:00
        # Period 4: 16:00 - 18:00
        STANDARD_PERIODS = [
            (0, datetime.time(8, 0), datetime.time(10, 0), "8:00 AM - 10:00 AM"),
            (1, datetime.time(10, 0), datetime.time(12, 0), "10:00 AM - 12:00 PM"),
            (2, datetime.time(12, 0), datetime.time(14, 0), "12:00 PM - 2:00 PM"),
            (3, datetime.time(14, 0), datetime.time(16, 0), "2:00 PM - 4:00 PM"),
            (4, datetime.time(16, 0), datetime.time(18, 0), "4:00 PM - 6:00 PM"),
        ]

        # Find all active sessions on this venue for the given date
        sessions = LectureSession.objects.filter(
            venue=venue,
            session_date=date_val,
        ).exclude(status__in=[LectureSession.Status.CANCELLED, LectureSession.Status.POSTPONED]).order_by("session_start_time")

        exclude_timetable_entry_id = None
        exclude_session = request.query_params.get("exclude_session")
        if exclude_session:
            try:
                ex_sess = LectureSession.objects.filter(id=int(exclude_session)).first()
                if ex_sess:
                    sessions = sessions.exclude(id=ex_sess.id)
                    exclude_timetable_entry_id = ex_sess.timetable_entry_id
            except (ValueError, TypeError):
                pass

        if request.query_params.get("exclude_timetable_entry"):
            try:
                exclude_timetable_entry_id = int(request.query_params.get("exclude_timetable_entry"))
            except (ValueError, TypeError):
                pass

        booked_slots = []
        for s in sessions:
            booked_slots.append((s.session_start_time, s.session_end_time))

        # Check TimetableEntry patterns that hit this weekday
        day_code = DAY_CODES[day_idx]
        entries = TimetableEntry.objects.filter(
            venue=venue,
        ).exclude(status__in=[TimetableEntry.Status.CANCELLED, TimetableEntry.Status.POSTPONED])

        if exclude_timetable_entry_id:
            entries = entries.exclude(id=exclude_timetable_entry_id)

        for e in entries:
            matches_day = False
            if e.recurrence_rule:
                if day_code in e.recurrence_rule or weekday_name.lower() in e.recurrence_rule.lower():
                    matches_day = True
            elif e.recurrence_start_date and e.recurrence_start_date.weekday() == day_idx:
                matches_day = True
            if matches_day:
                if not any(b[0] == e.start_time and b[1] == e.end_time for b in booked_slots):
                    booked_slots.append((e.start_time, e.end_time))

        booked_slots.sort(key=lambda x: x[0])

        # Evaluate each standard period for availability
        available_slots = []
        for p_idx, p_start, p_end, p_label in STANDARD_PERIODS:
            # Jummat exclusion: Friday 12:00 - 14:00 (period 2) is strictly prohibited across the university
            if is_friday and p_idx == 2:
                continue

            # Check overlap: [p_start, p_end) overlaps with [b_start, b_end) if p_start < b_end and p_end > b_start
            has_clash = any(p_start < b_end and p_end > b_start for b_start, b_end in booked_slots)
            if not has_clash:
                available_slots.append({
                    "period_index": p_idx,
                    "start": p_start.strftime("%H:%M:%S"),
                    "end": p_end.strftime("%H:%M:%S"),
                    "label": p_label,
                })

        display_text = ", ".join(s["label"] for s in available_slots) if available_slots else "No available time slots (Fully booked)"

        return Response({
            "venue_id": venue.id,
            "venue_name": venue.name,
            "date": str(date_val),
            "weekday": weekday_name,
            "operating_hours": "8:00 AM - 6:00 PM (Friday 12-2 PM Jummat Break excluded)",
            "available_time_ranges": f"Available slots: {display_text}",
            "slots": available_slots,
            "booked_slots": [
                {"start": b[0].strftime("%H:%M:%S"), "end": b[1].strftime("%H:%M:%S")}
                for b in booked_slots
            ],
        }, status=status.HTTP_200_OK)
