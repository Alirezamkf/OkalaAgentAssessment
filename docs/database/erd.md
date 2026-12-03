# OkalaAgentAssessment Database ERD

This ERD is generated from the current SQLAlchemy ORM metadata and the current Alembic baseline migration. The live PostgreSQL schema was not verified reliably in this run, so this document must be treated as an ORM/migration representation rather than a confirmed live-schema dump.

## Mermaid Entity Relationship Diagram

```mermaid
erDiagram
    HR_USERS {
        BIGINT id PK "NOT NULL"
        VARCHAR100 username UK "NOT NULL"
        VARCHAR255 password_hash "NOT NULL"
        VARCHAR100 first_name "NOT NULL"
        VARCHAR100 last_name "NOT NULL"
        VARCHAR150 position "NOT NULL"
        VARCHAR500 profile_image_reference "NULL"
    }

    HR_USER_ROLES {
        BIGINT hr_user_id PK,FK "NOT NULL; ON DELETE CASCADE"
        VARCHAR20 role "NOT NULL; HR or HRAdmin or HRManagement"
    }

    EXAM_TEMPLATES {
        BIGINT id PK "NOT NULL"
        VARCHAR200 name "NOT NULL"
        TEXT description "NULL"
        BIGINT created_by_hr_user_id FK "NOT NULL"
        TIMESTAMPTZ created_at "NOT NULL; now()"
        TIMESTAMPTZ updated_at "NOT NULL; now()"
    }

    EXAM_TEMPLATE_QUESTIONS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_template_id FK "NOT NULL"
        TEXT question_text "NOT NULL"
        INTEGER position "NOT NULL"
        INTEGER score "NOT NULL"
        VARCHAR500 image_reference "NULL"
        TIMESTAMPTZ created_at "NOT NULL; now()"
        TIMESTAMPTZ updated_at "NOT NULL; now()"
    }

    EXAM_TEMPLATE_QUESTION_OPTIONS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_template_question_id FK "NOT NULL"
        TEXT option_text "NOT NULL"
        INTEGER position "NOT NULL"
        BOOLEAN is_correct "NOT NULL; false"
        TIMESTAMPTZ created_at "NOT NULL; now()"
        TIMESTAMPTZ updated_at "NOT NULL; now()"
    }

    EXAMS {
        BIGINT id PK "NOT NULL"
        VARCHAR200 name UK "NOT NULL"
        BIGINT exam_template_id FK "NULL"
        VARCHAR status "NOT NULL; Created"
        INTEGER duration_minutes "NOT NULL; 25"
        TIMESTAMPTZ available_from "NOT NULL"
        TIMESTAMPTZ available_until "NOT NULL"
        BIGINT created_by_hr_user_id FK "NOT NULL"
    }

    EXAM_QUESTIONS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_id FK "NOT NULL"
        TEXT text "NOT NULL"
        INTEGER score "NOT NULL"
        VARCHAR500 image_reference "NULL"
    }

    EXAM_QUESTION_OPTIONS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_question_id FK "NOT NULL"
        TEXT text "NOT NULL"
        BOOLEAN is_correct "NOT NULL; false"
        INTEGER position "NOT NULL"
    }

    CANDIDATES {
        BIGINT id PK "NOT NULL"
        VARCHAR100 first_name "NOT NULL"
        VARCHAR100 last_name "NOT NULL"
        VARCHAR320 email "NULL"
        VARCHAR50 phone "NULL"
    }

    EXAM_INVITATIONS {
        BIGINT id PK "NOT NULL"
        BIGINT candidate_id FK "NOT NULL"
        BIGINT exam_id FK "NOT NULL"
        VARCHAR64 token_hash UK "NOT NULL"
        VARCHAR status "NOT NULL; Pending"
        TIMESTAMPTZ created_at "NOT NULL"
        TIMESTAMPTZ expires_at "NOT NULL"
        INTEGER failed_identity_attempts "NOT NULL; 0"
        TIMESTAMPTZ identity_locked_until "NULL"
    }

    EXAM_INVITATION_QUESTIONS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_invitation_id FK "NOT NULL"
        BIGINT exam_question_id FK "NOT NULL"
        BIGINT exam_id FK "NOT NULL"
    }

    ASSESSMENT_ATTEMPTS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_id FK "NOT NULL"
        BIGINT candidate_id FK "NOT NULL"
        BIGINT exam_invitation_id FK "NOT NULL"
        VARCHAR status "NOT NULL; Not Started"
        TIMESTAMPTZ created_at "NOT NULL; now()"
        TIMESTAMPTZ started_at "NULL"
        TIMESTAMPTZ completed_at "NULL"
        TIMESTAMPTZ deadline_at "NULL until In Progress; then server deadline"
        INTEGER current_question_position "NULL"
        NUMERIC102 official_score "NULL"
        NUMERIC102 max_score "NULL"
        VARCHAR hr_decision "NOT NULL; Unset"
        BIGINT hr_decided_by_id FK "NULL"
        TIMESTAMPTZ hr_decision_updated_at "NULL"
    }

    ATTEMPT_QUESTION_ORDERS {
        BIGINT id PK "NOT NULL"
        BIGINT attempt_id FK "NOT NULL"
        BIGINT exam_invitation_id FK "NOT NULL"
        BIGINT exam_question_id FK "NOT NULL"
        INTEGER position "NOT NULL"
    }

    CANDIDATE_ANSWERS {
        BIGINT id PK "NOT NULL"
        BIGINT attempt_id FK "NOT NULL"
        BIGINT exam_question_id FK "NOT NULL"
        BIGINT selected_option_id FK "NULL"
        TIMESTAMPTZ submitted_at "NULL"
    }

    CANDIDATE_CONSENTS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_invitation_id FK_UK "NOT NULL"
        TIMESTAMPTZ accepted_at "NOT NULL; now()"
    }

    ATTEMPT_EVENTS {
        BIGINT id PK "NOT NULL"
        BIGINT attempt_id FK "NOT NULL"
        ATTEMPT_EVENT_TYPE event_type "NOT NULL"
        TIMESTAMPTZ occurred_at "NOT NULL; now()"
        INTEGER duration_seconds "NULL"
        JSONB event_metadata "NOT NULL; {}"
    }

    RECORDING_METADATA {
        BIGINT id PK "NOT NULL"
        BIGINT attempt_id FK "NOT NULL"
        VARCHAR50 source "NOT NULL"
        VARCHAR50 status "NOT NULL"
        TIMESTAMPTZ started_at "NULL"
        TIMESTAMPTZ ended_at "NULL"
        BIGINT file_size_bytes "NULL"
        VARCHAR100 media_type "NULL"
        VARCHAR1024 storage_reference "NULL"
    }

    ASSESSMENT_RETENTION_PROCESSING {
        BIGINT id PK "NOT NULL"
        BIGINT exam_id FK_UK "NOT NULL"
        VARCHAR status "NOT NULL; Pending"
        TIMESTAMPTZ processing_started_at "NULL"
        TIMESTAMPTZ processing_completed_at "NULL"
        INTEGER attempt_count "NOT NULL; 0"
        VARCHAR100 failure_category "NULL"
        JSONB failure_diagnostics "NULL"
        VARCHAR100 last_successful_stage "NULL"
        VARCHAR255 lease_owner "NULL"
        TIMESTAMPTZ lease_expires_at "NULL"
        TIMESTAMPTZ heartbeat_at "NULL"
    }

    ALEMBIC_VERSION {
        VARCHAR32 version_num PK "NOT NULL"
    }

    HR_USERS ||--o| HR_USER_ROLES : has_authoritative_role

    HR_USERS ||--o{ EXAM_TEMPLATES : creates
    HR_USERS ||--o{ EXAMS : creates
    HR_USERS o|--o{ ASSESSMENT_ATTEMPTS : decides

    EXAM_TEMPLATES ||--o{ EXAM_TEMPLATE_QUESTIONS : contains
    EXAM_TEMPLATE_QUESTIONS ||--o{ EXAM_TEMPLATE_QUESTION_OPTIONS : provides
    EXAM_TEMPLATES ||--o{ EXAMS : source_for

    EXAMS ||--o{ EXAM_QUESTIONS : owns_snapshot
    EXAM_QUESTIONS ||--o{ EXAM_QUESTION_OPTIONS : provides
    EXAMS ||--o{ EXAM_INVITATIONS : assigned_to
    EXAMS ||--o{ ASSESSMENT_ATTEMPTS : attempted
    EXAMS ||--o| ASSESSMENT_RETENTION_PROCESSING : has_processing_state

    CANDIDATES ||--o{ EXAM_INVITATIONS : receives
    CANDIDATES ||--o{ ASSESSMENT_ATTEMPTS : participates

    EXAM_INVITATIONS ||--o| CANDIDATE_CONSENTS : records
    EXAM_INVITATIONS ||--o| ASSESSMENT_ATTEMPTS : has_attempt
    EXAM_INVITATIONS ||--o{ EXAM_INVITATION_QUESTIONS : selects
    EXAM_INVITATION_QUESTIONS }o--|| EXAM_QUESTIONS : selects_snapshot

    ASSESSMENT_ATTEMPTS ||--o{ ATTEMPT_QUESTION_ORDERS : has_question_order
    ASSESSMENT_ATTEMPTS ||--o{ CANDIDATE_ANSWERS : contains
    ASSESSMENT_ATTEMPTS ||--o{ ATTEMPT_EVENTS : logs
    ASSESSMENT_ATTEMPTS ||--o{ RECORDING_METADATA : has_recordings

    ATTEMPT_QUESTION_ORDERS }o--|| EXAM_QUESTIONS : orders
    CANDIDATE_ANSWERS }o--|| EXAM_QUESTIONS : answers
    CANDIDATE_ANSWERS }o--|| ATTEMPT_QUESTION_ORDERS : uses_attempt_question
    CANDIDATE_ANSWERS }o--o| EXAM_QUESTION_OPTIONS : selects_option
```

## A. Database Overview

The database is organized around reusable Exam Templates, actual Exam snapshot questions, Candidate identities, Exam Invitations, Assessment Attempts, candidate answers, recording data, events, and retention processing. `alembic_version` is migration metadata, not an application entity.

## B. Table Descriptions

### `hr_users`
Stores HR accounts and the existing HR decision user relationship. The current model exposes `id`, `username`, `password_hash`, `first_name`, `last_name`, `position`, and `profile_image_reference`. The approved relationship to Exam and ExamTemplate creators is one-way; this table does not expose reverse template/exam collections.

### `hr_user_roles`
Stores the single authoritative HR application role for one HR account. `hr_user_id` is both the primary key and a foreign key to `hr_users.id` with `ON DELETE CASCADE`, so an account has at most one effective role and the assignment disappears with the account. The role column accepts exactly `HR`, `HRAdmin`, and `HRManagement`, enforced by a check constraint and a non-native SQLAlchemy enum. This table is separate because the approved `hr_users` table must retain exactly its seven columns. Technical Support identities are not stored here.

### `exam_templates`
Stores reusable Exam definitions. It belongs to one HR owner and contains ordered template questions.

### `exam_template_questions`
Stores ordered questions inside a template. The unique `(exam_template_id, position)` prevents duplicate positions. Questions are copied into actual Exam snapshots rather than shared directly.

### `exam_template_question_options`
Stores template question options with position and correctness. The partial unique index permits only one correct option; option count validation remains Backend responsibility.

### `exams`
Stores actual scheduled exams, independent of template records after creation. `exam_template_id` is nullable for migration compatibility. `name` is required, non-empty, and globally unique in the ORM/migration design. `duration_minutes` is constrained to 20–25.

### `exam_questions`
Stores the independent Exam-specific snapshot copy of question text, score, and image reference. It has no FK to template questions.

### `exam_question_options`
Stores the independent snapshot options for an ExamQuestion. It has no FK to template options.

### `candidates`
Stores a reusable global Candidate identity. Email and phone are nullable to support anonymization; historical Attempt rows retain the Candidate FK.

### `exam_invitations`
Links one Candidate to one Exam and stores secure token hash, invitation status, expiration, and identity lockout state. Multiple invitations may exist for the same Candidate and Exam.

### `exam_invitation_questions`
Join table linking one invitation to selected Exam snapshot questions. The composite FK ensures the Invitation and ExamQuestion belong to the same Exam.

### `assessment_attempts`
Stores one attempt for an invitation, its lifecycle, timing, current position, scores, and latest HR decision. `exam_invitation_id` is unique, so one invitation supports at most one Attempt.

### `attempt_question_orders`
Stores the persisted presentation order for snapshot questions assigned to an Attempt. Composite FKs ensure the attempt and selected question belong to their invitation and Exam snapshot.

### `candidate_answers`
Stores one answer per Attempt and ExamQuestion. It links the selected option to the matching ExamQuestion snapshot and the AttemptQuestionOrder.

### `candidate_consents`
Stores only positive consent acceptance timestamp for an Invitation. Existence means consent was accepted. `exam_invitation_id` is unique.

### `attempt_events`
Stores server-timestamped Attempt activity. `duration_seconds` is nullable and non-negative if present. `event_metadata` is JSONB and defaults to `{}`. `event_type` is a strict native PostgreSQL enum with exactly 12 approved values: `TabHidden`, `CameraStopped`, `ScreenShareStopped`, `CopyAttempt`, `PasteAttempt`, `Reentered`, `ConcurrentSessionBlocked`, `Idle`, `NetworkDisconnected`, `NetworkRestored`, `RecordingGap`, and `TabVisible`. The approved PRD lists 11 event types; `TabVisible` (document becoming visible again) is an explicit product-owner refinement in Issue #18 and is distinct from both `TabHidden` and `Reentered`. Migration revision `20261201_0000` follows `20261130_1000` and adds the `TabVisible` value to the existing `attempt_event_type` enum with `ALTER TYPE ... ADD VALUE IF NOT EXISTS`; it is dialect-guarded so SQLite runs skip it. Downgrade is intentionally a no-op because PostgreSQL cannot safely remove a single enum value: the value remains, and re-upgrade is idempotent and succeeds. No table, type, or data is dropped.

### `recording_metadata`
Stores final provider-independent metadata for webcam and screen recordings. `(attempt_id, source)` is unique, with source constrained to `webcam` or `screen`.

### `assessment_retention_processing`
Stores persistent retention processing state and worker lease state for exactly one Exam. `attempt_count` is retention execution/retry count, not Candidate Attempt count.

### `alembic_version`
Migration metadata table maintained by Alembic. It is not an application entity.

## C. Relationship Details

- `hr_users (1) ---- (N) exam_templates`
- `hr_users (1) ---- (N) exams`
- `hr_users (1) ---- (N) assessment_attempts` only for optional HR decisions
- `exam_templates (1) ---- (N) exam_template_questions`
- `exam_template_questions (1) ---- (N) exam_template_question_options`
- `exam_templates (1) ---- (N) exams`
- `exams (1) ---- (N) exam_questions`
- `exam_questions (1) ---- (N) exam_question_options`
- `exams (1) ---- (N) exam_invitations`
- `candidates (1) ---- (N) exam_invitations`
- `exam_invitations (1) ---- (1) candidate_consents`
- `exam_invitations (1) ---- (1) assessment_attempts`
- `exam_invitations (1) ---- (N) exam_invitation_questions`
- `exam_invitation_questions (N) ---- (1) exam_questions`
- `exams (1) ---- (N) assessment_attempts`
- `candidates (1) ---- (N) assessment_attempts`
- `exams (1) ---- (1) assessment_retention_processing`
- `assessment_attempts (1) ---- (N) attempt_question_orders`
- `assessment_attempts (1) ---- (N) candidate_answers`
- `assessment_attempts (1) ---- (N) attempt_events`
- `assessment_attempts (1) ---- (N) recording_metadata`
- `attempt_question_orders (1) ---- (N) candidate_answers`
- `exam_questions (1) ---- (N) candidate_answers`
- `exam_question_options (1) ---- (N) candidate_answers`

CandidateConsent has no direct foreign key to AssessmentAttempt; it is reached through ExamInvitation, and each Invitation also has at most one Attempt.

## D. Constraints and Indexes

### Primary and unique constraints

- Every application table has a `BIGINT` primary key. Most use a column named `id`; `hr_user_roles` uses `hr_user_id`.
- `hr_users.username` is unique and NOT NULL.
- `hr_user_roles.hr_user_id` is the primary key and a foreign key to `hr_users.id`, allowing at most one effective role per HR account.
- `exams.name` is unique and NOT NULL.
- `exam_template_questions` has unique `(exam_template_id, position)`.
- `exam_template_question_options` has unique `(exam_template_question_id, position)`.
- `exam_question_options` has unique `(exam_question_id, position)` and `(id, exam_question_id)`.
- `exam_invitations.token_hash` is unique.
- `exam_invitation_questions` has unique `(exam_invitation_id, exam_question_id)`.
- `assessment_attempts.exam_invitation_id` is unique.
- `attempt_question_orders` has unique `(attempt_id, position)` and `(attempt_id, exam_question_id)`.
- `candidate_answers` has unique `(attempt_id, exam_question_id)`.
- `candidate_consents.exam_invitation_id` is unique.
- `recording_metadata` has unique `(attempt_id, source)`.
- `assessment_retention_processing.exam_id` is unique.

### Check constraints

- `hr_user_roles.role` is one of `HR`, `HRAdmin`, or `HRManagement`.
- Exam template name is non-empty.
- Template question position is positive and score is positive.
- Template and exam option positions are positive.
- Exam duration is 20–25 and availability end follows start.
- Exam name is non-empty.
- Candidate first and last names are non-empty.
- Invitation failed attempts are non-negative.
- Attempt current position is positive when present.
- HR decision fields are consistent with `Unset` and non-unset decisions.
- AttemptEvent duration is `NULL` or non-negative.
- Recording file size is non-negative.
- Recording end time is not before start time.
- Recording source is only `webcam` or `screen`.
- Retention attempts and timestamps/lease fields obey the status consistency constraints.

### Partial indexes

- One correct template option per template question.
- One correct exam snapshot option per ExamQuestion.

### Ordinary indexes

- Foreign-key indexes are present for invitation, attempt, candidate, exam, question, answer, source and status lookup paths.
- AttemptEvent has attempt/timestamp and event-type indexes.
- Retention processing has a status index.

## E. HR Role Persistence

HR roles are stored in `hr_user_roles`, not in `hr_users`, because the approved HRUser table has exactly seven columns and a role column is forbidden. The three approved values are `HR`, `HRAdmin`, and `HRManagement`. `hr_user_id` is both primary key and foreign key, so there is exactly one authoritative effective role per HR account and no competing role source.

The backend resolves a role through `app.services.hr_role_resolution.resolve_hr_role`, which reads the persisted assignment for the account. It never accepts a role from a request body, query parameter, header, or client state. A missing assignment raises `HRRoleNotAssignedError`, an unknown account raises `HRUserNotFoundError`, and an unsupported stored value raises `HRRoleInvalidError`. There is no default role and no implicit `HR` fallback: resolution fails closed. `assign_hr_role` is the backend-only write path for ordinary `HR` and `HRAdmin` roles; it rejects client-supplied strings and refuses `HRManagement` with `HRManagementAssignmentError`.

Initial `HRManagement` provisioning is a database/administrative operation, not an application workflow. There is no endpoint, service function, or script that creates or promotes an HRManagement account. An administrator with direct database access inserts the `hr_users` row, its matching `hr_user_roles` row, and its global username reservation in one transaction after applying migrations. The password hash must be generated outside this codebase by an approved, secure password-hashing procedure and supplied as a bound parameter; no password, hash, or secret is stored in source control or written to logs. Reference procedure (PostgreSQL, run as an administrator with the hash supplied by the operator, never hardcoded):

The SQL below is illustrative parameterized SQL, not a script to paste directly into `psql`. The `:username`, `:password_hash`, `:first_name`, `:last_name`, `:position`, and `:hr_user_id` placeholders must be bound by an approved database client or provisioning procedure; do not replace them with literal credentials, password hashes, or other secret values in source control, shell history, or logs. The `:password_hash` value must be an Argon2id encoded hash in the format produced by `argon2-cffi` (`$argon2id$v=19$m=...,t=...,p=...$<salt>$<digest>`), generated by the approved provisioning procedure with the same Argon2id parameters used by `app.core.password`; the backend verifier rejects any other format.

`:normalized_username` must be the **exact** result of the application normalization rule, `username.strip().casefold()`, computed by the approved provisioning procedure and supplied as a bound parameter. Do not use PostgreSQL `lower(trim(:username))` as a substitute: `casefold()` handles Unicode cases that `lower()` does not, and a different key would break the global uniqueness guarantee. The value must match the `:username` after stripping and casefolding.

```sql
BEGIN;
INSERT INTO hr_users
    (username, password_hash, first_name, last_name, position, profile_image_reference)
VALUES
    (:username, :password_hash, :first_name, :last_name, :position, NULL)
RETURNING id;

-- Use the returned id as :hr_user_id in the same transaction.
INSERT INTO hr_user_roles (hr_user_id, role)
VALUES (:hr_user_id, 'HRManagement');

INSERT INTO staff_username_reservations
    (username, normalized_username, owner, hr_user_id, technical_user_id)
VALUES
    (:username, :normalized_username, 'HR', :hr_user_id, NULL);

COMMIT;
```

The primary key on `hr_user_roles.hr_user_id` prevents conflicting assignments, the check constraint permits only the three approved roles, and the unique constraint on `staff_username_reservations.normalized_username` prevents any cross-store username collision. All three inserts share one transaction: if any step fails, roll back so no account is left without its authoritative role or without its username reservation. This path is outside the application and is the only supported way to create or change HRManagement. Application-level code cannot reach this role through `assign_hr_role`, and issues #82 and #245 must not add a workflow that does so.

Migration and rollback: revision `20261128_0700` follows `20261120_0710`. `upgrade()` creates only `hr_user_roles` with its primary key, foreign key, and check constraint. It does not alter `hr_users`, delete account data, or invent roles for existing accounts. `downgrade()` drops only `hr_user_roles`. Run migrations with `alembic upgrade head` and roll back one revision with `alembic downgrade 20261120_0710`. Focused tests verify upgrade and downgrade against an isolated SQLite database (passed). Alembic CLI upgrade, downgrade, and re-upgrade were also verified against a disposable PostgreSQL 18.7 container (no persistent volumes; storage on tmpfs), ending at revision `20261129_0800`; the resulting schema had the expected columns, constraints, indexes, and timezone-aware timestamps. No development or production database was accessed or modified.

## E2. HR Login Sessions (Issue #82)

HR authentication issues opaque, cryptographically random bearer tokens. Only the SHA-256 digest is stored in `hr_sessions.token_digest` (unique); the raw token is returned once in the #81 login response and is never persisted or logged. Each session references `hr_users.id`, records timezone-aware `issued_at` and `expires_at`, and supports revocation through nullable `revoked_at`. Validation resolves the authoritative role through the #249 resolver and fails closed for missing, malformed, unknown, expired, revoked, or role-less sessions. Session lifetime is configured by `HR_SESSION_LIFETIME_SECONDS` (positive integer, default 900). `hr_users` is unchanged. Migration revision `20261129_0800` follows `20261128_0700`, creates only `hr_sessions` with its unique digest constraint and user index, and downgrade drops only that table.

## E3. Technical Team Accounts and Sessions (Issue #250)

Technical Team accounts are stored in `technical_users`, a table entirely separate from `hr_users`. Technical Team is not an HR role: it is never written to `hr_user_roles`, and the three-column HR role set (`HR`, `HRAdmin`, `HRManagement`) is unchanged. Only an Argon2id password hash is stored; no plaintext password is persisted. `username` is unique and non-null. Accounts are created only by the internal administrative function `app.services.technical_authentication.provision_technical_user`, which is not exposed as an API route; there is no public registration endpoint. It reserves the username through the shared `staff_username_reservations` mechanism (E5) in the same transaction, raising `TechnicalUsernameConflictError` on any cross-store collision, so an identifier is never silently authenticated under the wrong identity. Login resolves the identity from this table only and returns the #81 `TechnicalSupportStaffIdentity`; it never accepts an identity or role from the client, and `login_context` is a routing hint only.

The SQL below is illustrative parameterized SQL, not a script to paste directly into `psql`. Initial Technical Team accounts may be provisioned administratively with a direct database insert after migrations, using the same Argon2id encoded-hash format required for HR accounts. The `:username`, `:password_hash`, `:display_name`, and `:normalized_username` placeholders must be bound by an approved database client or provisioning procedure; do not replace them with literal credentials, password hashes, or other secrets in source control, shell history, or logs. The hash must be generated outside this codebase by an approved secure procedure and supplied as a bound parameter. `:normalized_username` must be the exact result of `username.strip().casefold()`, not a SQL `lower(trim(...))` expression.

```sql
BEGIN;
INSERT INTO technical_users (username, password_hash, display_name, profile_image_reference)
VALUES (:username, :password_hash, :display_name, NULL)
RETURNING id;

-- Use the returned id as :technical_user_id in the same transaction.
INSERT INTO staff_username_reservations
    (username, normalized_username, owner, hr_user_id, technical_user_id)
VALUES
    (:username, :normalized_username, 'TECHNICAL_SUPPORT', NULL, :technical_user_id);

COMMIT;
```

Both inserts must share one transaction so a failed reservation never leaves an unreserved Technical account. The shared reservation registry is the cross-store authority; the provisioning service enforces the same rule through the shared mechanism (E5). Technical Team sessions use `technical_sessions`, which mirrors the Issue #82 mechanism: an opaque token is generated server-side, only its SHA-256 digest is stored (unique), and validation uses a constant-time comparison and fails closed for missing, malformed, unknown, expired, or revoked sessions. A token from `hr_sessions` cannot resolve to a Technical identity and a token from `technical_sessions` cannot resolve to an HR identity. Migration revision `20261129_0900` follows `20261129_0800`, creates only `technical_users` and `technical_sessions`, and does not alter `hr_users`, `hr_user_roles`, or `hr_sessions`; downgrade drops only those two tables.

## E4. Shared Staff Login Endpoint (Issue #83)

`POST /api/v1/auth/staff-login` is the single backend login endpoint for locally provisioned HR and Technical Support accounts. It accepts only the Issue #81 `StaffLoginRequest` (username, password, and login context); identity type and role are never client-supplied. The service resolves the username from trusted database state: if an HR account owns it, authentication delegates only to the Issue #82 HR service with no fallback to Technical Support; otherwise it delegates to the Issue #250 Technical Support service, which itself rejects cross-store collisions. Authentication failures and context rejections all return the same generic 401, and a rejected login never leaves a session behind.

`login_context` is a routing hint, not an authorization grant. `HR_PORTAL` admits both staff identity types. `HR_MANAGEMENT_PORTAL` admits only HR accounts whose authoritative persisted role is `HRAdmin` or `HRManagement` (the approved product-owner role matrix, Issue #245); ordinary HR and all Technical Support accounts are rejected. The endpoint does not implement HR management operations, account provisioning, Candidate authentication, or any frontend behavior. HR and Technical Support sessions remain in their separate tables and cannot authenticate as each other.

## E5. HR Role Authorization and Account Management (Issue #245)

All three approved HR roles (`HR`, `HRAdmin`, `HRManagement`) keep the same assessment-area permissions. HR management operations are a separate, server-side authorization layer: `HR` is refused; `HRAdmin` and `HRManagement` may create ordinary HR accounts; only `HRManagement` may grant or revoke `HRAdmin`. No application endpoint, service, or workflow can create, assign, or revoke `HRManagement`; the only supported path remains the direct database/administrative procedure in E1. Editing and deleting HR accounts is out of scope. Authorization is resolved from the authenticated #82 session and the authoritative `hr_user_roles` row; Technical Support sessions can never satisfy an HR dependency. `hr_users` remains exactly seven columns with no role column.

The HR management API surface is limited to `POST /api/v1/hr/accounts`, `POST /api/v1/hr/accounts/{target_hr_user_id}/grant-hr-admin`, and `POST /api/v1/hr/accounts/{target_hr_user_id}/revoke-hr-admin`. Requests carry only account fields or a target id; no client-supplied identity, account source, or arbitrary role is accepted. Passwords are hashed with the existing Argon2id implementation; plaintext passwords and hashes are never logged. Creation and role assignment commit in one transaction, and grant/revoke changes the single role row atomically. Failures return fixed 401/403/404/409/422 responses without database details, and repeated grants/revokes are safe.

`staff_username_reservations` enforces one global username namespace across HR and Technical Support. It stores `username`, `normalized_username` (unique), `owner` (`HR` or `TECHNICAL_SUPPORT`), and the owning account id; the database unique constraint on `normalized_username` closes the cross-store race that two application-level existence checks cannot. Both `create_hr_account` and `provision_technical_user` reserve the username and create the account in the same transaction, so a failed insert releases the reservation on rollback. Migration revision `20261130_1000` follows `20261129_0900`, backfills reservations from both account tables, and fails safely if the same normalized username already exists in both stores; it never picks an owner or deletes an account. Downgrade drops only the reservation table. `hr_users`, `hr_user_roles`, `hr_sessions`, `technical_users`, and `technical_sessions` are unchanged.

## F. Design Notes

- Template questions and options are copied into independent Exam snapshot tables.
- Invitation selections and Attempt presentation order are separate concepts.
- Candidate and HR identity rows are preserved for historical references.
- The Candidate contact CheckConstraint is omitted to allow anonymized Candidate rows.
- Network event types do not themselves create recording pause state.
- RecordingMetadata stores final recording metadata without temporary segments.
- `AttemptRecordingPause` is not currently registered in ORM metadata and is therefore excluded.
- `alembic_version` is migration metadata and is omitted from application relationships.


## G. Schema Verification

- PostgreSQL database name: `okala_assessment` as configured for Docker/local setup.
- Latest Alembic revision in this branch: `20261201_0000_add_tab_visible_event.py` (`20261201_0000`). The development database's applied revision is environment-dependent.
- Application tables: 19 (excluding `alembic_version`).
- PostgreSQL migration verification: Alembic upgrade to head, downgrade to `20261129_0900`, and re-upgrade to `20261130_1000` were verified against a disposable PostgreSQL 18.7 container with no persistent volumes (tmpfs storage). The final schema had the expected reservation columns, named unique constraint, and unchanged seven-column `hr_users`. SQLite migration upgrade/downgrade tests and real concurrent cross-role provisioning tests also passed. The configured development and production databases were not accessed or modified.
- Issue #18 PostgreSQL verification: against a separate disposable PostgreSQL 18.7 container (tmpfs, no persistent volumes), `alembic upgrade head` applied `20261201_0000` and the native `attempt_event_type` enum contained all 12 approved values including `TabVisible`; a `TabVisible` row was persisted and an arbitrary event string was rejected by the native type. Downgrade to `20261130_1000` left the enum value and existing row intact, and re-upgrade succeeded idempotently. No development or production database was accessed.
- `alembic_version` is a migration metadata table outside the application-table count.
- The ERD reflects the ORM metadata and migration structure represented in this branch.