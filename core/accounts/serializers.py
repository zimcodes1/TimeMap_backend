from django.contrib.auth import authenticate
from django.db import transaction
from hierarchy.models import Department, Faculty, Program, School
from rest_framework import serializers
from rest_framework_simplejwt.tokens import RefreshToken

from .models import AdminOfficer, LecturerStaff, Student, User

from .permissions import get_user_scope_departments

DEFAULT_NEW_USER_PASSWORD = "12345678"


def check_email_uniqueness(email, current_user_id=None):
    if not email:
        return
    email_clean = email.strip().lower()

    # Check Student
    qs_student = Student.objects.filter(email__iexact=email_clean)
    if current_user_id:
        qs_student = qs_student.exclude(user_id=current_user_id)
    if qs_student.exists():
        raise serializers.ValidationError({"email": f"A user with email '{email_clean}' already exists."})

    # Check LecturerStaff
    qs_lecturer = LecturerStaff.objects.filter(email__iexact=email_clean)
    if current_user_id:
        qs_lecturer = qs_lecturer.exclude(user_id=current_user_id)
    if qs_lecturer.exists():
        raise serializers.ValidationError({"email": f"A user with email '{email_clean}' already exists."})

    # Check AdminOfficer
    qs_admin = AdminOfficer.objects.filter(email__iexact=email_clean)
    if current_user_id:
        qs_admin = qs_admin.exclude(user_id=current_user_id)
    if qs_admin.exists():
        raise serializers.ValidationError({"email": f"A user with email '{email_clean}' already exists."})


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ("id", "identifier", "role", "is_superuser", "requires_password_reset", "is_active", "last_login_at", "created_at")
        read_only_fields = ("id", "is_superuser", "last_login_at", "created_at")


class StudentProfileSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    program_name = serializers.ReadOnlyField(source="program.name")
    program_code = serializers.ReadOnlyField(source="program.code")

    class Meta:
        model = Student
        fields = ("id", "user", "matric_number", "full_name", "department", "program", "program_name", "program_code", "level", "is_class_rep", "email")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.department:
            data["department_id"] = instance.department.id
            data["department"] = instance.department.name
            if instance.department.faculty:
                data["faculty_id"] = instance.department.faculty.id
                data["faculty_name"] = instance.department.faculty.name
                if instance.department.faculty.school:
                    data["school_id"] = instance.department.faculty.school.id
                    data["school_name"] = instance.department.faculty.school.name
        if instance.program:
            data["program_id"] = instance.program.id
            data["program"] = instance.program.name
            data["program_code"] = instance.program.code
        return data

    def validate(self, attrs):
        instance = self.instance
        current_user_id = instance.user_id if instance else None
        request = self.context.get("request")
        is_class_rep = attrs.get("is_class_rep") if "is_class_rep" in attrs else (instance.is_class_rep if instance else False)

        # 1. Email Uniqueness
        email = attrs.get("email") if "email" in attrs else (instance.email if instance else None)
        if email:
            check_email_uniqueness(email, current_user_id=current_user_id)

        # 2. Matric Number Uniqueness
        matric_number = attrs.get("matric_number") if "matric_number" in attrs else (instance.matric_number if instance else None)
        if matric_number:
            matric_clean = matric_number.strip().upper()
            qs_user = User.objects.filter(identifier=matric_clean)
            if current_user_id:
                qs_user = qs_user.exclude(id=current_user_id)
            if qs_user.exists():
                raise serializers.ValidationError({"matric_number": f"Matric number or identifier '{matric_clean}' is already registered."})

        # 3. Department Level & Scoped Permission Check
        department = attrs.get("department") if "department" in attrs else (instance.department if instance else None)
        program = attrs.get("program") if "program" in attrs else (instance.program if instance else None)
        level = attrs.get("level") if "level" in attrs else (instance.level if instance else None)

        if program and department and program.department_id != department.id:
            raise serializers.ValidationError({"program": "Selected program does not belong to the selected department."})

        # Auto assign default program if not specified
        if not program and department and not instance:
            from hierarchy.models import Program
            default_prog = Program.objects.filter(department=department, is_default=True).first()
            if default_prog:
                attrs["program"] = default_prog
                program = default_prog

        if request and request.user and request.user.is_authenticated:
            req_user = request.user
            if not (req_user.is_superuser or (req_user.is_staff and not hasattr(req_user, "admin_profile"))):
                if hasattr(req_user, "admin_profile") and req_user.admin_profile.level != "department":
                    raise serializers.ValidationError({"detail": "Only department level admins can create or manage student accounts."})
                if hasattr(req_user, "admin_profile") and not is_class_rep:
                    raise serializers.ValidationError({"is_class_rep": "Administrators may only create and manage class representative accounts. Department totals belong on the Students page."})

        if request and request.user and request.user.is_authenticated and department:
            allowed_depts = get_user_scope_departments(request.user)
            if not allowed_depts.filter(id=department.id).exists():
                raise serializers.ValidationError({"department": "You do not have permission to assign students to this department."})

        # Level validation
        if program and level is not None:
            max_lvl = program.max_level
            if level < 100 or level > max_lvl:
                raise serializers.ValidationError({
                    "level": f"Level {level}L is outside the allowed level range (100L - {max_lvl}L) for program {program.name}."
                })
        elif department and level is not None:
            max_lvl = getattr(department, "max_level", 400)
            if level < 100 or level > max_lvl:
                raise serializers.ValidationError({
                    "level": f"Level {level}L is outside the allowed level range (100L - {max_lvl}L) for {department.name}."
                })

        # 4. Class Rep Restriction (Max 2 per Program & Level)
        if is_class_rep and level is not None:
            if program:
                reps_qs = Student.objects.filter(program=program, level=level, is_class_rep=True)
                if instance:
                    reps_qs = reps_qs.exclude(id=instance.id)
                if reps_qs.count() >= 2:
                    raise serializers.ValidationError({
                        "is_class_rep": f"Program {program.code} already has the maximum limit of 2 class reps for level {level}L."
                    })
            elif department:
                reps_qs = Student.objects.filter(department=department, level=level, is_class_rep=True)
                if instance:
                    reps_qs = reps_qs.exclude(id=instance.id)
                if reps_qs.count() >= 2:
                    raise serializers.ValidationError({
                        "is_class_rep": f"Department {department.code} already has the maximum limit of 2 class reps for level {level}L."
                    })

        return attrs

    def create(self, validated_data):
        matric_number = validated_data.get("matric_number", "").strip().upper()
        user, created = User.objects.get_or_create(
            identifier=matric_number,
            defaults={
                "role": User.Role.STUDENT,
                "requires_password_reset": True,
                "is_active": True,
            },
        )
        if created:
            user.set_password(DEFAULT_NEW_USER_PASSWORD)
            user.save()

        student = Student.objects.create(user=user, **validated_data)
        return student

    def update(self, instance, validated_data):
        matric_number = validated_data.get("matric_number")
        if matric_number and instance.user.identifier != matric_number.strip().upper():
            instance.user.identifier = matric_number.strip().upper()
            instance.user.save()
        return super().update(instance, validated_data)


class LecturerProfileSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    is_exam_officer = serializers.BooleanField(required=False)

    class Meta:
        model = LecturerStaff
        fields = ("id", "user", "staff_id", "full_name", "department", "email", "is_exam_officer")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        admin_profile = getattr(instance.user, "admin_profile", None)
        is_dept_exam_officer = bool(
            admin_profile
            and admin_profile.is_exam_officer
            and admin_profile.level == "department"
            and admin_profile.scope_department_id == instance.department_id
        )
        is_faculty_exam_officer = bool(
            admin_profile
            and admin_profile.is_exam_officer
            and admin_profile.level == "faculty"
            and instance.department
            and admin_profile.scope_faculty_id == instance.department.faculty_id
        )
        data["is_exam_officer"] = is_dept_exam_officer or is_faculty_exam_officer
        data["is_department_exam_officer"] = is_dept_exam_officer
        data["is_faculty_exam_officer"] = is_faculty_exam_officer
        data["is_department_admin"] = bool(
            admin_profile
            and admin_profile.level == "department"
            and not admin_profile.is_exam_officer
        )
        if instance.department:
            data["department_id"] = instance.department.id
            data["department"] = instance.department.name
            if instance.department.faculty:
                data["faculty_id"] = instance.department.faculty.id
                data["faculty_name"] = instance.department.faculty.name
                if instance.department.faculty.school:
                    data["school_id"] = instance.department.faculty.school.id
                    data["school_name"] = instance.department.faculty.school.name
        return data

    def validate(self, attrs):
        instance = self.instance
        current_user_id = instance.user_id if instance else None
        request = self.context.get("request")

        email = attrs.get("email") if "email" in attrs else (instance.email if instance else None)
        if email:
            check_email_uniqueness(email, current_user_id=current_user_id)

        staff_id = attrs.get("staff_id") if "staff_id" in attrs else (instance.staff_id if instance else None)
        if staff_id:
            staff_clean = staff_id.strip().upper()
            qs_user = User.objects.filter(identifier=staff_clean)
            if current_user_id:
                qs_user = qs_user.exclude(id=current_user_id)
            if qs_user.exists():
                raise serializers.ValidationError({"staff_id": f"Staff ID or identifier '{staff_clean}' is already registered."})

        department = attrs.get("department") if "department" in attrs else (instance.department if instance else None)
        is_exam_officer = attrs.get("is_exam_officer", False)

        if is_exam_officer and not department:
            raise serializers.ValidationError({"department": "An exam officer must be assigned to a department."})

        req_user = request.user if (request and request.user and request.user.is_authenticated) else None
        is_root_admin = bool(
            req_user and (req_user.is_superuser or (req_user.is_staff and not hasattr(req_user, "admin_profile")))
        )
        req_admin_profile = getattr(req_user, "admin_profile", None) if req_user else None
        is_department_admin = bool(
            req_user
            and req_user.role == User.Role.ADMIN
            and req_admin_profile
            and req_admin_profile.level == AdminOfficer.Level.DEPARTMENT
        )
        is_faculty_admin = bool(
            req_user
            and req_user.role == User.Role.ADMIN
            and req_admin_profile
            and req_admin_profile.level == AdminOfficer.Level.FACULTY
        )

        if req_user and not is_root_admin:
            if is_faculty_admin:
                if not instance:
                    raise serializers.ValidationError({"detail": "Faculty administrators cannot create lecturer accounts."})
                disallowed_fields = set(attrs.keys()) - {"is_exam_officer"}
                if disallowed_fields:
                    raise serializers.ValidationError({
                        "detail": "Faculty administrators can only designate or remove a lecturer's faculty exam officer status."
                    })
            elif not is_department_admin:
                raise serializers.ValidationError({"detail": "Only department level admins can create or manage lecturer accounts."})

        if is_exam_officer and req_user and not (is_root_admin or is_department_admin or is_faculty_admin):
            raise serializers.ValidationError({
                "is_exam_officer": "Only a department or faculty administrator can designate an exam officer."
            })

        if req_user and department:
            allowed_depts = get_user_scope_departments(req_user)
            if not allowed_depts.filter(id=department.id).exists():
                raise serializers.ValidationError({"department": "You do not have permission to assign lecturers to this department."})

        if "is_exam_officer" in attrs and instance:
            existing_admin = getattr(instance.user, "admin_profile", None)
            if is_faculty_admin:
                if existing_admin and existing_admin.level == AdminOfficer.Level.DEPARTMENT:
                    if not existing_admin.is_exam_officer:
                        raise serializers.ValidationError({
                            "is_exam_officer": "This lecturer is already a Department Administrator and cannot be designated as Faculty Exam Officer."
                        })
                    raise serializers.ValidationError({
                        "is_exam_officer": "This lecturer is a Department Exam Officer and cannot be designated or modified by a faculty administrator."
                    })
                if existing_admin and existing_admin.level != AdminOfficer.Level.FACULTY:
                    raise serializers.ValidationError({
                        "is_exam_officer": "This account already holds another administrative role."
                    })
                if attrs.get("is_exam_officer") is False and not (
                    existing_admin
                    and existing_admin.level == AdminOfficer.Level.FACULTY
                    and existing_admin.is_exam_officer
                    and existing_admin.scope_faculty_id == req_admin_profile.scope_faculty_id
                ):
                    raise serializers.ValidationError({
                        "is_exam_officer": "This lecturer is not the Faculty Exam Officer for your faculty."
                    })
            elif is_exam_officer and existing_admin and (
                existing_admin.level != AdminOfficer.Level.DEPARTMENT
                or existing_admin.scope_department_id != department.id
            ):
                raise serializers.ValidationError({"is_exam_officer": "Only department staff can be designated as a department exam officer."})

        return attrs

    @staticmethod
    def _dissolve_department_exam_officer(admin_officer):
        """
        Dissolves a department exam officer's AdminOfficer profile back into
        a regular LecturerStaff account in their department.
        """
        prev_user = admin_officer.user
        dept = admin_officer.lecturer_department or admin_officer.scope_department
        if dept:
            LecturerStaff.objects.update_or_create(
                user=prev_user,
                defaults={
                    "staff_id": admin_officer.staff_id,
                    "full_name": admin_officer.full_name,
                    "department": dept,
                    "email": admin_officer.email,
                },
            )
        if prev_user.role != User.Role.LECTURER:
            prev_user.role = User.Role.LECTURER
            prev_user.save(update_fields=["role"])
        admin_officer.delete()

    @classmethod
    def _dissolve_other_department_exam_officers(cls, department, exclude_user=None):
        if not department:
            return
        qs = AdminOfficer.objects.filter(
            level=AdminOfficer.Level.DEPARTMENT,
            scope_department=department,
            is_exam_officer=True,
        ).select_related("user")
        if exclude_user is not None:
            qs = qs.exclude(user=exclude_user)
        for prev_admin in qs:
            cls._dissolve_department_exam_officer(prev_admin)

    @classmethod
    def _sync_exam_officer(cls, lecturer, is_exam_officer):
        user = lecturer.user
        admin_profile = getattr(user, "admin_profile", None)
        if is_exam_officer:
            cls._dissolve_other_department_exam_officers(
                lecturer.department, exclude_user=user
            )

            if admin_profile is None:
                admin_profile = AdminOfficer(user=user)
            admin_profile.staff_id = lecturer.staff_id
            admin_profile.full_name = lecturer.full_name
            admin_profile.email = lecturer.email
            admin_profile.level = AdminOfficer.Level.DEPARTMENT
            admin_profile.scope_department = lecturer.department
            admin_profile.scope_faculty = None
            admin_profile.scope_school = None
            admin_profile.is_lecturer = True
            admin_profile.lecturer_department = lecturer.department
            admin_profile.is_exam_officer = True
            admin_profile.save()
            if user.role != User.Role.ADMIN:
                user.role = User.Role.ADMIN
                user.save(update_fields=["role"])
        elif (
            admin_profile
            and admin_profile.level == AdminOfficer.Level.DEPARTMENT
            and admin_profile.is_exam_officer
        ):
            cls._dissolve_department_exam_officer(admin_profile)

    @transaction.atomic
    def create(self, validated_data):
        is_exam_officer = validated_data.pop("is_exam_officer", False)
        staff_id = validated_data.get("staff_id", "").strip().upper()
        user, created = User.objects.get_or_create(
            identifier=staff_id,
            defaults={
                "role": User.Role.LECTURER,
                "requires_password_reset": True,
                "is_active": True,
            },
        )
        if created:
            user.set_password(DEFAULT_NEW_USER_PASSWORD)
            user.save()

        lecturer = LecturerStaff.objects.create(user=user, **validated_data)
        if is_exam_officer:
            self._sync_exam_officer(lecturer, True)
        return lecturer

    @staticmethod
    def _dissolve_faculty_exam_officer(admin_officer):
        """
        Dissolves or un-designates a faculty exam officer.
        If dual-role lecturer, reverts them back to LecturerStaff.
        Otherwise removes their exam officer designation.
        """
        if admin_officer.is_lecturer:
            prev_user = admin_officer.user
            dept = admin_officer.lecturer_department
            if dept:
                LecturerStaff.objects.update_or_create(
                    user=prev_user,
                    defaults={
                        "staff_id": admin_officer.staff_id,
                        "full_name": admin_officer.full_name,
                        "department": dept,
                        "email": admin_officer.email,
                    },
                )
            if prev_user.role != User.Role.LECTURER:
                prev_user.role = User.Role.LECTURER
                prev_user.save(update_fields=["role"])
            admin_officer.delete()
        else:
            admin_officer.is_exam_officer = False
            admin_officer.save(update_fields=["is_exam_officer"])

    @classmethod
    def _dissolve_other_faculty_exam_officers(cls, faculty, exclude_user=None):
        if not faculty:
            return
        qs = AdminOfficer.objects.filter(
            level=AdminOfficer.Level.FACULTY,
            scope_faculty=faculty,
            is_exam_officer=True,
        ).select_related("user")
        if exclude_user is not None:
            qs = qs.exclude(user=exclude_user)
        for prev_admin in qs:
            cls._dissolve_faculty_exam_officer(prev_admin)

    @classmethod
    def _sync_faculty_exam_officer(cls, lecturer, is_exam_officer):
        user = lecturer.user
        faculty = lecturer.department.faculty if lecturer.department else None
        if not faculty:
            return
        admin_profile = getattr(user, "admin_profile", None)
        if is_exam_officer:
            cls._dissolve_other_faculty_exam_officers(faculty, exclude_user=user)

            if admin_profile is None:
                admin_profile = AdminOfficer(user=user)
            admin_profile.staff_id = lecturer.staff_id
            admin_profile.full_name = lecturer.full_name
            admin_profile.email = lecturer.email
            admin_profile.level = AdminOfficer.Level.FACULTY
            admin_profile.scope_faculty = faculty
            admin_profile.scope_department = None
            admin_profile.scope_school = None
            admin_profile.is_lecturer = True
            admin_profile.lecturer_department = lecturer.department
            admin_profile.is_exam_officer = True
            admin_profile.save()
            if user.role != User.Role.ADMIN:
                user.role = User.Role.ADMIN
                user.save(update_fields=["role"])
        elif (
            admin_profile
            and admin_profile.level == AdminOfficer.Level.FACULTY
            and admin_profile.is_exam_officer
        ):
            cls._dissolve_faculty_exam_officer(admin_profile)

    def update(self, instance, validated_data):
        is_exam_officer = validated_data.pop("is_exam_officer", None)
        request = self.context.get("request")
        req_user = request.user if request and request.user and request.user.is_authenticated else None
        is_faculty_admin = bool(
            req_user
            and req_user.role == User.Role.ADMIN
            and hasattr(req_user, "admin_profile")
            and req_user.admin_profile.level == AdminOfficer.Level.FACULTY
        )
        staff_id = validated_data.get("staff_id")
        if staff_id and instance.user.identifier != staff_id.strip().upper():
            instance.user.identifier = staff_id.strip().upper()
            instance.user.save()
        with transaction.atomic():
            lecturer = super().update(instance, validated_data)
            if is_exam_officer is not None:
                if is_faculty_admin:
                    self._sync_faculty_exam_officer(lecturer, is_exam_officer)
                else:
                    self._sync_exam_officer(lecturer, is_exam_officer)
        if hasattr(lecturer.user, "admin_profile"):
            admin_prof = lecturer.user.admin_profile
            admin_prof.full_name = lecturer.full_name
            admin_prof.staff_id = lecturer.staff_id
            admin_prof.email = lecturer.email
            admin_prof.save(update_fields=["full_name", "staff_id", "email"])
        return lecturer


class AdminProfileSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)

    class Meta:
        model = AdminOfficer
        fields = (
            "id",
            "user",
            "staff_id",
            "full_name",
            "level",
            "email",
            "scope_department",
            "scope_faculty",
            "scope_school",
            "is_lecturer",
            "lecturer_department",
            "is_exam_officer",
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        scope_id = None
        scope_name = None
        if instance.level == "department" and instance.scope_department:
            scope_id = instance.scope_department.id
            scope_name = instance.scope_department.name
            data["scope_department_id"] = instance.scope_department.id
            data["scope_department"] = instance.scope_department.name
            data["department_id"] = instance.scope_department.id
            data["department_name"] = instance.scope_department.name
            data["department"] = instance.scope_department.name
            if instance.scope_department.faculty:
                data["faculty_id"] = instance.scope_department.faculty.id
                data["faculty_name"] = instance.scope_department.faculty.name
                if instance.scope_department.faculty.school:
                    data["school_id"] = instance.scope_department.faculty.school.id
                    data["school_name"] = instance.scope_department.faculty.school.name
        elif instance.level == "faculty" and instance.scope_faculty:
            scope_id = instance.scope_faculty.id
            scope_name = instance.scope_faculty.name
            data["scope_faculty_id"] = instance.scope_faculty.id
            data["scope_faculty"] = instance.scope_faculty.name
            data["faculty_id"] = instance.scope_faculty.id
            data["faculty_name"] = instance.scope_faculty.name
            if instance.scope_faculty.school:
                data["school_id"] = instance.scope_faculty.school.id
                data["school_name"] = instance.scope_faculty.school.name
        elif instance.level == "school" and instance.scope_school:
            scope_id = instance.scope_school.id
            scope_name = instance.scope_school.name
            data["scope_school_id"] = instance.scope_school.id
            data["scope_school"] = instance.scope_school.name
            data["school_id"] = instance.scope_school.id
            data["school_name"] = instance.scope_school.name
        elif instance.level in ["system", "university"]:
            scope_id = None
            scope_name = "System Wide"
            data["scope_level"] = "system"
            data["scope_id"] = None
            data["scope_name"] = "System Administrator"

        data["scope_level"] = "system" if instance.level in ["system", "university"] else instance.level
        data["scope_id"] = scope_id
        data["scope_name"] = scope_name

        data["is_lecturer"] = instance.is_lecturer
        data["lecturer_department_id"] = instance.lecturer_department_id
        data["lecturer_department_name"] = instance.lecturer_department.name if instance.lecturer_department else None
        data["is_exam_officer"] = instance.is_exam_officer

        # Check whether an active exam officer exists for this scope
        has_scope_exam_officer = False
        if instance.is_exam_officer:
            has_scope_exam_officer = True
        elif instance.level == "department" and instance.scope_department_id:
            has_scope_exam_officer = AdminOfficer.objects.filter(
                is_exam_officer=True, user__is_active=True, scope_department_id=instance.scope_department_id
            ).exists()
        elif instance.level == "faculty" and instance.scope_faculty_id:
            has_scope_exam_officer = AdminOfficer.objects.filter(
                is_exam_officer=True, user__is_active=True, scope_faculty_id=instance.scope_faculty_id
            ).exists()
        elif instance.level == "school" and instance.scope_school_id:
            has_scope_exam_officer = AdminOfficer.objects.filter(
                is_exam_officer=True, user__is_active=True, scope_school_id=instance.scope_school_id
            ).exists()
        data["has_scope_exam_officer"] = has_scope_exam_officer
        return data

    def validate(self, attrs):
        instance = self.instance
        current_user_id = instance.user_id if instance else None
        request = self.context.get("request")

        email = attrs.get("email") if "email" in attrs else (instance.email if instance else None)
        if email:
            check_email_uniqueness(email, current_user_id=current_user_id)

        staff_id = attrs.get("staff_id") if "staff_id" in attrs else (instance.staff_id if instance else None)
        if staff_id:
            staff_clean = staff_id.strip().upper()
            qs_user = User.objects.filter(identifier=staff_clean)
            if current_user_id:
                qs_user = qs_user.exclude(id=current_user_id)
            if qs_user.exists():
                raise serializers.ValidationError({"staff_id": f"Staff ID or identifier '{staff_clean}' is already registered."})

        target_level = attrs.get("level") if "level" in attrs else (instance.level if instance else None)
        scope_dept = attrs.get("scope_department") if "scope_department" in attrs else (instance.scope_department if instance else None)
        scope_fac = attrs.get("scope_faculty") if "scope_faculty" in attrs else (instance.scope_faculty if instance else None)
        scope_sch = attrs.get("scope_school") if "scope_school" in attrs else (instance.scope_school if instance else None)

        # Enforce administrative level hierarchy & scope boundary rules
        if request and request.user and request.user.is_authenticated:
            req_user = request.user
            if not (req_user.is_superuser or (req_user.is_staff and not hasattr(req_user, "admin_profile"))):
                if hasattr(req_user, "admin_profile"):
                    admin_prof = req_user.admin_profile

                    if admin_prof.level == "department":
                        raise serializers.ValidationError({"detail": "Department level admins cannot create or modify admin officer accounts."})

                    elif admin_prof.level == "faculty":
                        is_eo_req = attrs.get("is_exam_officer") if "is_exam_officer" in attrs else (instance.is_exam_officer if instance else False)
                        if target_level == "faculty" and is_eo_req:
                            if not admin_prof.scope_faculty or (scope_fac and scope_fac.id != admin_prof.scope_faculty.id):
                                raise serializers.ValidationError({"scope_faculty": "Faculty exam officer must belong to your assigned faculty scope."})
                            if not scope_fac:
                                attrs["scope_faculty"] = admin_prof.scope_faculty
                                scope_fac = admin_prof.scope_faculty
                        elif target_level == "department":
                            if scope_dept:
                                if not admin_prof.scope_faculty or scope_dept.faculty_id != admin_prof.scope_faculty.id:
                                    raise serializers.ValidationError({"scope_department": "Selected department does not belong to your assigned faculty scope."})
                        else:
                            raise serializers.ValidationError({"level": "Faculty level admins can only create department admins or a faculty-level exam officer."})

                    elif admin_prof.level == "school":
                        if target_level != "faculty":
                            raise serializers.ValidationError({"level": "School level admins can only create or manage faculty level admin accounts."})
                        if scope_fac:
                            if not admin_prof.scope_school or scope_fac.school_id != admin_prof.scope_school.id:
                                raise serializers.ValidationError({"scope_faculty": "Selected faculty does not belong to your assigned school scope."})

                    elif admin_prof.level in ["system", "university"]:
                        if target_level != "school":
                            raise serializers.ValidationError({"level": "System level admins can only create or manage school level admin accounts."})

        # Dual Role: Lecturer Profile Validation
        is_lecturer = attrs.get("is_lecturer") if "is_lecturer" in attrs else (instance.is_lecturer if instance else False)
        lecturer_dept = attrs.get("lecturer_department") if "lecturer_department" in attrs else (instance.lecturer_department if instance else None)

        if is_lecturer:
            # If target level is department, auto-populate or enforce lecturer_department to scope_department
            if target_level == "department":
                if not lecturer_dept and scope_dept:
                    attrs["lecturer_department"] = scope_dept
                    lecturer_dept = scope_dept
                elif lecturer_dept and scope_dept and lecturer_dept.id != scope_dept.id:
                    raise serializers.ValidationError({
                        "lecturer_department": "For department-level admins, the lecturer department must match their scoped department."
                    })

            if not lecturer_dept:
                raise serializers.ValidationError({
                    "lecturer_department": "Please select a department for the lecturer profile."
                })

            # Check that lecturer_dept is within admin scope
            if target_level == "faculty" and scope_fac:
                if lecturer_dept.faculty_id != scope_fac.id:
                    raise serializers.ValidationError({
                        "lecturer_department": f"Selected lecturer department must belong to faculty '{scope_fac.name}'."
                    })
            elif target_level == "school" and scope_sch:
                if not lecturer_dept.faculty or lecturer_dept.faculty.school_id != scope_sch.id:
                    raise serializers.ValidationError({
                        "lecturer_department": f"Selected lecturer department must belong to school '{scope_sch.name}'."
                    })
        else:
            # If removing lecturer role, ensure no courses are currently assigned
            if instance and instance.is_lecturer and hasattr(instance.user, "lecturer_profile"):
                lec_profile = instance.user.lecturer_profile
                if lec_profile.assigned_courses.exists():
                    course_codes = list(lec_profile.assigned_courses.values_list("code", flat=True)[:5])
                    raise serializers.ValidationError({
                        "is_lecturer": f"Cannot remove lecturer role while this user is assigned to active courses: {', '.join(course_codes)}."
                    })

        # Exam Officer Validation
        is_exam_officer = attrs.get("is_exam_officer") if "is_exam_officer" in attrs else (instance.is_exam_officer if instance else False)
        if is_exam_officer and target_level not in ["department", "faculty"]:
            raise serializers.ValidationError({
                "is_exam_officer": "Exam officers can only be assigned to a department or faculty. School-level exam management remains with the school administrator."
            })

        if (
            is_exam_officer
            and request
            and request.user
            and request.user.is_authenticated
            and hasattr(request.user, "admin_profile")
        ):
            req_level = request.user.admin_profile.level
            if req_level == AdminOfficer.Level.FACULTY and target_level != AdminOfficer.Level.FACULTY:
                raise serializers.ValidationError({
                    "is_exam_officer": "Faculty administrators can only designate a faculty-level exam officer."
                })
            if req_level == AdminOfficer.Level.DEPARTMENT and target_level == AdminOfficer.Level.DEPARTMENT:
                attrs["is_lecturer"] = True
                if target_dept:
                    attrs["lecturer_department"] = target_dept

        return attrs

    @transaction.atomic
    def create(self, validated_data):
        staff_id = validated_data.get("staff_id", "").strip().upper()
        user, created = User.objects.get_or_create(
            identifier=staff_id,
            defaults={
                "role": User.Role.ADMIN,
                "requires_password_reset": True,
                "is_active": True,
            },
        )
        if created:
            user.set_password(DEFAULT_NEW_USER_PASSWORD)
            user.save()

        if validated_data.get("is_exam_officer") and validated_data.get("level") == AdminOfficer.Level.DEPARTMENT:
            LecturerProfileSerializer._dissolve_other_department_exam_officers(
                validated_data.get("scope_department"), exclude_user=user
            )
        elif validated_data.get("is_exam_officer") and validated_data.get("level") == AdminOfficer.Level.FACULTY:
            LecturerProfileSerializer._dissolve_other_faculty_exam_officers(
                validated_data.get("scope_faculty"), exclude_user=user
            )

        admin_officer = AdminOfficer.objects.create(user=user, **validated_data)

        # Synchronize LecturerStaff if is_lecturer is True
        if admin_officer.is_lecturer and admin_officer.lecturer_department:
            LecturerStaff.objects.update_or_create(
                user=user,
                defaults={
                    "staff_id": admin_officer.staff_id,
                    "full_name": admin_officer.full_name,
                    "department": admin_officer.lecturer_department,
                    "email": admin_officer.email,
                },
            )

        return admin_officer

    @transaction.atomic
    def update(self, instance, validated_data):
        staff_id = validated_data.get("staff_id")
        if staff_id and instance.user.identifier != staff_id.strip().upper():
            instance.user.identifier = staff_id.strip().upper()
            instance.user.save()

        was_exam_officer = instance.is_exam_officer
        is_exam_officer = validated_data.get("is_exam_officer", instance.is_exam_officer)
        target_level = validated_data.get("level", instance.level)
        target_department = validated_data.get("scope_department", instance.scope_department)
        target_faculty = validated_data.get("scope_faculty", instance.scope_faculty)
        if is_exam_officer and target_level == AdminOfficer.Level.DEPARTMENT and target_department:
            LecturerProfileSerializer._dissolve_other_department_exam_officers(
                target_department, exclude_user=instance.user
            )
        elif is_exam_officer and target_level == AdminOfficer.Level.FACULTY and target_faculty:
            LecturerProfileSerializer._dissolve_other_faculty_exam_officers(
                target_faculty, exclude_user=instance.user
            )

        admin_officer = super().update(instance, validated_data)

        if (
            was_exam_officer
            and not admin_officer.is_exam_officer
            and admin_officer.level == AdminOfficer.Level.DEPARTMENT
            and admin_officer.is_lecturer
        ):
            LecturerProfileSerializer._dissolve_department_exam_officer(admin_officer)
            return admin_officer
        if (
            was_exam_officer
            and not admin_officer.is_exam_officer
            and admin_officer.level == AdminOfficer.Level.FACULTY
            and admin_officer.is_lecturer
        ):
            LecturerProfileSerializer._dissolve_faculty_exam_officer(admin_officer)
            return admin_officer

        # Synchronize LecturerStaff
        if admin_officer.is_lecturer and admin_officer.lecturer_department:
            LecturerStaff.objects.update_or_create(
                user=admin_officer.user,
                defaults={
                    "staff_id": admin_officer.staff_id,
                    "full_name": admin_officer.full_name,
                    "department": admin_officer.lecturer_department,
                    "email": admin_officer.email,
                },
            )
        else:
            if hasattr(admin_officer.user, "lecturer_profile"):
                lec_profile = admin_officer.user.lecturer_profile
                if not lec_profile.assigned_courses.exists():
                    lec_profile.delete()

        return admin_officer


class LoginSerializer(serializers.Serializer):
    identifier = serializers.CharField(required=True)
    password = serializers.CharField(required=True, write_only=True)

    def validate(self, attrs):
        identifier = attrs.get("identifier", "").strip().upper()
        password = attrs.get("password", "")

        try:
            user = User.objects.get(identifier=identifier)
        except User.DoesNotExist:
            raise serializers.ValidationError({"detail": "Invalid identifier or password."})

        if not user.check_password(password):
            raise serializers.ValidationError({"detail": "Invalid identifier or password."})

        if not user.is_active:
            raise serializers.ValidationError({"detail": "User account is disabled."})

        refresh = RefreshToken.for_user(user)

        # Retrieve profile payload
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

        attrs["user"] = user
        attrs["tokens"] = {
            "refresh": str(refresh),
            "access": str(refresh.access_token),
        }
        attrs["requires_password_reset"] = user.requires_password_reset
        attrs["profile"] = profile_data
        return attrs


class PasswordResetSerializer(serializers.Serializer):
    new_password = serializers.CharField(required=True, min_length=6, write_only=True)

    def validate_new_password(self, value):
        if len(value) < 6:
            raise serializers.ValidationError("Password must be at least 6 characters long.")
        return value


class StudentRegistrationSerializer(serializers.Serializer):
    matric_number = serializers.CharField(max_length=50, required=True)
    full_name = serializers.CharField(max_length=255, required=True)
    email = serializers.EmailField(required=True)
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.all(), required=False, allow_null=True
    )
    faculty = serializers.PrimaryKeyRelatedField(
        queryset=Faculty.objects.all(), required=False, allow_null=True
    )
    department = serializers.PrimaryKeyRelatedField(
        queryset=Department.objects.all(), required=True
    )
    program = serializers.PrimaryKeyRelatedField(
        queryset=Program.objects.all(), required=True
    )
    level = serializers.IntegerField(required=True)
    password = serializers.CharField(min_length=6, write_only=True, required=True)

    def validate_matric_number(self, value):
        cleaned = value.strip().upper()
        if User.objects.filter(identifier=cleaned).exists() or Student.objects.filter(matric_number=cleaned).exists():
            raise serializers.ValidationError(f"Matric number or identifier '{cleaned}' is already registered.")
        return cleaned

    def validate_full_name(self, value):
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise serializers.ValidationError("Full name must be at least 2 characters long.")
        return cleaned

    def validate_email(self, value):
        check_email_uniqueness(value)
        return value.strip().lower()

    def validate(self, attrs):
        school = attrs.get("school")
        faculty = attrs.get("faculty")
        department = attrs.get("department")
        program = attrs.get("program")
        level = attrs.get("level")

        if school and faculty and faculty.school_id != school.id:
            raise serializers.ValidationError({"faculty": "The selected faculty does not belong to the selected school/institute."})

        if faculty and department.faculty_id != faculty.id:
            raise serializers.ValidationError({"department": "The selected department does not belong to the selected faculty."})

        if program.department_id != department.id:
            raise serializers.ValidationError({"program": "The selected program does not belong to the selected department."})

        max_lvl = program.max_level
        if level < 100 or level > max_lvl or level % 100 != 0:
            raise serializers.ValidationError({
                "level": f"Level must be a valid academic level (e.g. 100, 200, ...) up to {max_lvl}L for {program.name}."
            })

        return attrs

    def create(self, validated_data):
        from django.db import transaction

        validated_data.pop("school", None)
        validated_data.pop("faculty", None)
        password = validated_data.pop("password")
        matric_number = validated_data["matric_number"]

        with transaction.atomic():
            user = User.objects.create_user(
                identifier=matric_number,
                password=password,
                role=User.Role.STUDENT,
                requires_password_reset=False,
                is_active=True,
            )
            student = Student.objects.create(
                user=user,
                is_class_rep=False,
                **validated_data
            )
        return student
