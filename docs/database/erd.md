# OkalaAgentAssessment Database ERD

This ERD reflects the SQLAlchemy ORM metadata and Alembic schema after
`20261212_0000_per_invitation_candidate_snapshots`. Template questions are the
reusable source; snapshot questions and options are private to each invitation.

## Mermaid Entity Relationship Diagram

```mermaid
erDiagram
    USERS {
        BIGINT id PK "NOT NULL"
        VARCHAR100 username UK "NOT NULL"
        VARCHAR255 password_hash "NOT NULL"
        VARCHAR100 first_name "NOT NULL"
        VARCHAR100 last_name "NOT NULL"
        VARCHAR150 position "NOT NULL; job title"
        VARCHAR32 role "NULL; constrained system role, no default"
        VARCHAR500 profile_image_reference "NULL"
    }

    USER_SESSIONS {
        BIGINT id PK "NOT NULL"
        VARCHAR64 token_digest UK "NOT NULL; SHA-256 digest only"
        BIGINT user_id FK "NOT NULL; ON DELETE CASCADE"
        TIMESTAMPTZ issued_at "NOT NULL"
        TIMESTAMPTZ expires_at "NOT NULL"
        TIMESTAMPTZ revoked_at "NULL"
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
        BIGINT exam_invitation_id FK "NOT NULL"
        TEXT text "NOT NULL"
        INTEGER score "NOT NULL"
        VARCHAR500 image_reference "NULL"
    }

    EXAM_QUESTION_OPTIONS {
        BIGINT id PK "NOT NULL"
        BIGINT exam_question_id FK "NOT NULL"
        BIGINT exam_invitation_id FK "NOT NULL"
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

    USERS ||--o{ EXAM_TEMPLATES : creates
    USERS ||--o{ EXAMS : creates
    USERS o|--o{ ASSESSMENT_ATTEMPTS : decides
    USERS ||--o{ USER_SESSIONS : has_sessions

    EXAM_TEMPLATES ||--o{ EXAM_TEMPLATE_QUESTIONS : contains
    EXAM_TEMPLATE_QUESTIONS ||--o{ EXAM_TEMPLATE_QUESTION_OPTIONS : provides
    EXAM_TEMPLATES ||--o{ EXAMS : source_for

    EXAM_INVITATIONS ||--o{ EXAM_QUESTIONS : owns_private_snapshot
    EXAM_QUESTIONS ||--o{ EXAM_QUESTION_OPTIONS : provides
    EXAMS ||--o{ EXAM_INVITATIONS : assigned_to
    EXAMS ||--o{ ASSESSMENT_ATTEMPTS : attempted
    EXAMS ||--o| ASSESSMENT_RETENTION_PROCESSING : has_processing_state

    CANDIDATES ||--o{ EXAM_INVITATIONS : receives
    CANDIDATES ||--o{ ASSESSMENT_ATTEMPTS : participates

    EXAM_INVITATIONS ||--o| CANDIDATE_CONSENTS : records
    EXAM_INVITATIONS ||--o| ASSESSMENT_ATTEMPTS : has_attempt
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

The database is organized around reusable Exam Templates, invitation-owned Candidate Snapshot questions, Candidate identities, Exam Invitations, Assessment Attempts, candidate answers, recording data, events, and retention processing. `alembic_version` is migration metadata, not an application entity.

## B. Table Descriptions

### `users`
Stores staff accounts and the existing HR decision user relationship. The model exposes `id`, `username`, `password_hash`, `first_name`, `last_name`, `position` (the real job title), `role` (system access role), and `profile_image_reference`. `role` is nullable with no default so unassigned accounts fail closed; when present it is constrained to `HR`, `HRAdmin`, `HRManagement`, or `TechnicalSupport`. Candidate records and authentication remain separate. The approved relationship to Exam and ExamTemplate creators is one-way; this table does not expose reverse template/exam collections.

### `exam_templates`
Stores reusable Exam definitions. It belongs to one HR owner and contains ordered template questions. Questions and options remain the source content for future invitation snapshots.

### `exam_template_questions`
Stores ordered reusable questions inside a template. The unique `(exam_template_id, position)` prevents duplicate positions. Template questions are selected when an invitation is created.

### `exam_template_question_options`
Stores template question options with position and correctness. The partial unique index permits only one correct option; option count validation remains Backend responsibility.

### `exams`
Stores actual scheduled exams, independent of template records after creation. `exam_template_id` is nullable for migration compatibility. `name` is required, non-empty, and globally unique in the ORM/migration design. `duration_minutes` is constrained to 20–25.

### `exam_questions`
Stores the immutable, invitation-specific copy of selected question text, effective score, and image reference. Every row belongs to exactly one `exam_invitations` row through `exam_invitation_id`; the `(id, exam_invitation_id)` key supports same-invitation composite references. Two invitations selecting the same template question receive different snapshot rows.

### `exam_question_options`
Stores the immutable options copied with one invitation snapshot question. Its composite FK `(exam_question_id, exam_invitation_id)` ensures the option and question have the same owner.

### `candidates`
Stores a reusable global Candidate identity. Email and phone are nullable to support anonymization; historical Attempt rows retain the Candidate FK.

### `exam_invitations`
Links one Candidate to one Exam and stores secure token hash, invitation status, expiration, and identity lockout state. Multiple invitations may exist for the same Candidate and Exam.

### `assessment_attempts`
Stores one attempt for an invitation, its lifecycle, timing, current position, scores, and latest HR decision. `exam_invitation_id` is unique, so one invitation supports at most one Attempt.

### `attempt_question_orders`
Stores the persisted presentation order for snapshot questions assigned to an Attempt. Composite FKs ensure both the attempt and question belong to the same invitation.

### `candidate_answers`
Stores one answer per Attempt and snapshot question. It retains `attempt_id`; its composite references require the question to be in that attempt's order and the selected option to belong to that same question.

### `candidate_consents`
Stores only positive consent acceptance timestamp for an Invitation. Existence means consent was accepted. `exam_invitation_id` is unique.

### `attempt_events`
Stores server-timestamped Attempt activity. `duration_seconds` is nullable and non-negative if present. `event_metadata` is JSONB and defaults to `{}`. `event_type` is a strict native PostgreSQL enum with exactly 12 approved values: `TabHidden`, `CameraStopped`, `ScreenShareStopped`, `CopyAttempt`, `PasteAttempt`, `Reentered`, `ConcurrentSessionBlocked`, `Idle`, `NetworkDisconnected`, `NetworkRestored`, `RecordingGap`, and `TabVisible`. The approved PRD lists 11 event types; `TabVisible` (document becoming visible again) is an explicit product-owner refinement in Issue #18 and is distinct from both `TabHidden` and `Reentered`. Migration revision `20261201_0000` follows `20261129_0800` and adds the `TabVisible` value to the existing `attempt_event_type` enum with `ALTER TYPE ... ADD VALUE IF NOT EXISTS`; it is dialect-guarded so SQLite runs skip it. Downgrade is intentionally a no-op because PostgreSQL cannot safely remove a single enum value: the value remains, and re-upgrade is idempotent and succeeds. No table, type, or data is dropped.

### `recording_metadata`
Stores final provider-independent metadata for webcam and screen recordings. `(attempt_id, source)` is unique, with source constrained to `webcam` or `screen`.

### `assessment_retention_processing`
Stores persistent retention processing state and worker lease state for exactly one Exam. `attempt_count` is retention execution/retry count, not Candidate Attempt count.

### `alembic_version`
Migration metadata table maintained by Alembic. It is not an application entity.

## C. Relationship Details

- `users (1) ---- (N) exam_templates`
- `users (1) ---- (N) exams`
- `users (1) ---- (N) assessment_attempts` only for optional HR decisions
- `exam_templates (1) ---- (N) exam_template_questions`
- `exam_template_questions (1) ---- (N) exam_template_question_options`
- `exam_templates (1) ---- (N) exams`
- `exam_invitations (1) ---- (N) exam_questions`
- `exam_questions (1) ---- (N) exam_question_options`
- `exams (1) ---- (N) exam_invitations`
- `candidates (1) ---- (N) exam_invitations`
- `exam_invitations (1) ---- (1) candidate_consents`
- `exam_invitations (1) ---- (1) assessment_attempts`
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

- Every application table has a `BIGINT` primary key. Most use a column named `id`.
- `users.username` is unique and NOT NULL.
- `exams.name` is unique and NOT NULL.
- `exam_template_questions` has unique `(exam_template_id, position)`.
- `exam_template_question_options` has unique `(exam_template_question_id, position)`.
- `exam_questions` has unique `(exam_invitation_id, id)` for composite ownership references.
- `exam_question_options` has unique `(exam_question_id, position)` and `(id, exam_question_id)`.
- `exam_invitations.token_hash` is unique.
- `assessment_attempts.exam_invitation_id` is unique.
- `attempt_question_orders` has unique `(attempt_id, position)` and `(attempt_id, exam_question_id)`.
- `candidate_answers` has unique `(attempt_id, exam_question_id)`.
- `candidate_consents.exam_invitation_id` is unique.
- `recording_metadata` has unique `(attempt_id, source)`.
- `assessment_retention_processing.exam_id` is unique.

### Check constraints

- `users.role` is NULL or one of `HR`, `HRAdmin`, `HRManagement`, and `TechnicalSupport`.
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
- One correct invitation snapshot option per question.

### Ordinary indexes

- Foreign-key indexes are present for invitation, attempt, candidate, exam, question, answer, source and status lookup paths.
- AttemptEvent has attempt/timestamp and event-type indexes.
- Retention processing has a status index.

## E. HR Role Persistence

The system role is stored directly in `users.role`; `users.position` remains the job title. The role column accepts `HR`, `HRAdmin`, `HRManagement`, and `TechnicalSupport`, has no default, and permits NULL so an unassigned account can be rejected safely. Staff login rejects NULL and unsupported roles with the same generic authentication error. HR authorization resolves only the three HR roles; Technical Support does not gain HR permissions. Candidate records and authentication remain separate.

`app.services.hr_role_resolution.resolve_hr_role` reads `users.role` and fails closed for missing, blank, unsupported, or non-HR values. There is no implicit role fallback. `assign_hr_role` writes ordinary HR roles to the same column and refuses `HRManagement`; initial HRManagement provisioning remains an administrative operation. The existing permission matrix is unchanged: HR cannot manage HR accounts, HRAdmin and HRManagement can create ordinary HR accounts, and only HRManagement can grant or revoke HRAdmin.

The backend startup procedure reads `INITIAL_HR_MANAGEMENT_USERNAME` and `INITIAL_HR_MANAGEMENT_PASSWORD` from the environment, applies all Alembic migrations, and then creates the initial `HRManagement` row using `app.core.password.hash_password`. It never logs or persists the raw password. Bootstrap is idempotent and refuses to take over a username owned by a non-system account. `users.username` is globally unique across every role; account-creation services trim surrounding whitespace and the database compares the stored username exactly, including case.

The baseline migration `20261120_0710` creates `users.role`, optional `users.display_name`, the initial allowed-value check, and a unique constraint on `users.username`; there is no role default. Migration `20261207_0000` narrows the check to the four supported staff roles without rewriting user rows. If legacy rows still use `role='candidate'`, the migration fails until those rows are explicitly resolved; it never deletes or rewrites them. Migration `20261208_0000` adds `users.is_system_account`, ensures only one system account and that it has the `HRManagement` role, and installs database triggers preventing system-account deletion or role/demotion changes. The protected account can still update its password through the authenticated password-change endpoint. The former role-table, technical-account/session, and username-reservation revisions are absent.

Migration `20261212_0000` moves selected legacy ExamQuestion rows into invitation-owned snapshots and duplicates shared rows/options per invitation while preserving attempt order and answer references. Legacy exam-wide copies that were never selected for an invitation are discarded; reusable template questions remain the authoritative source for future invitations. The migration removes `exam_invitation_questions` and provides a reverse migration that reconstructs the previous join-table layout.

## E2. HR Login Sessions (Issue #82)

HR and Technical Support authentication issue opaque, cryptographically random bearer tokens through the same service. Only the SHA-256 digest is stored in `user_sessions.token_digest` (unique); the raw token is returned once in the #81 login response and is never persisted or logged. Each session references `users.id` through `user_id`, records timezone-aware `issued_at` and `expires_at`, and supports revocation through nullable `revoked_at`. Authorization validates `users.role` and fails closed for missing, malformed, unknown, expired, revoked, or unsupported-role sessions. Session lifetime retains `HR_SESSION_LIFETIME_SECONDS` (positive integer, default 900). Migration revision `20261129_0800` creates `user_sessions` with its unique digest constraint, user index, and cascading FK to `users.id`.

## E3. Technical Team Accounts and Sessions (Issue #250)

Technical Support accounts are stored in `users` with `role='TechnicalSupport'`. `username` remains globally unique, the password is stored only as an Argon2id hash, `display_name` preserves the old account label, and `profile_image_reference` remains available. Provisioning remains an internal operation (`app.services.technical_authentication.provision_technical_user`); there is no public registration endpoint. The unique constraint on `users.username` arbitrates duplicate and concurrent account creation. Login reads the account and role from `users`, returns the existing identity details plus the persisted user profile, and never accepts identity or role from the client.

The SQL below is illustrative parameterized SQL, not a script to paste directly into `psql`. Initial Technical Team accounts may be provisioned administratively with a direct database insert after migrations, using the same Argon2id encoded-hash format required for HR accounts. The `:username`, `:password_hash`, and `:display_name` placeholders must be bound by an approved database client or provisioning procedure; do not replace them with literal credentials, password hashes, or other secrets in source control, shell history, or logs. The hash must be generated outside this codebase by an approved secure procedure and supplied as a bound parameter.

```sql
BEGIN;
INSERT INTO users
    (username, password_hash, first_name, last_name, position, role,
     display_name, profile_image_reference)
VALUES
    (:username, :password_hash, :display_name, '', 'Technical Support',
     'TechnicalSupport', :display_name, NULL)
RETURNING id;

COMMIT;
```

The unique constraint on `users.username` prevents duplicate accounts across roles. Technical Support sessions use `user_sessions`, just like HR sessions; role validation distinguishes the two and rejects a Technical Support session at HR dependencies and vice versa. No separate Technical Support session table or API logout endpoint exists; revocation is provided by the shared session service.

## E4. Shared Staff Login Endpoint (Issue #83)

`POST /api/v1/auth/staff-login` remains the single backend login endpoint for HR and Technical Support accounts. It accepts only `username` and `password`; identity type and role are never client-supplied. The service resolves the account's role from `users.role`, admits only `HR`, `HRAdmin`, `HRManagement`, and `TechnicalSupport`, and dispatches to the existing password verifier. Authentication failures return the same generic 401, and a rejected login never leaves a session behind. A successful response retains the existing `session` and `identity` objects and includes a `user` profile with the exact persisted role; password and password hash are never returned.

The frontend posts credentials through its same-origin API proxy and routes by the returned `user.role`. The opaque token remains in frontend memory only and is sent as `Authorization: Bearer <session_token>` for protected API requests. A 401 clears the in-memory token and returns the user to login. Existing Technical Support operational routes remain under `/api/v1/technical` and require `users.role='TechnicalSupport'`. No account source or role is accepted from the client.

## E5. HR Role Authorization and Account Management (Issue #245)

All three approved HR roles (`HR`, `HRAdmin`, `HRManagement`) keep the same assessment-area permissions. HR management operations are a separate, server-side authorization layer: `HR` is refused; `HRAdmin` and `HRManagement` may create ordinary HR accounts; only `HRManagement` may grant or revoke `HRAdmin`. No application endpoint, service, or workflow can create, assign, or revoke `HRManagement`; the only supported path remains the direct database/administrative procedure in E1. Editing and deleting HR accounts is out of scope. Authorization is resolved from the authenticated #82 session and the authoritative `users.role` value; Technical Support sessions can never satisfy an HR dependency. `users.role` stores the authoritative HR role; `users.position` remains the job title.

The HR management API surface is limited to `POST /api/v1/hr/accounts`, `POST /api/v1/hr/accounts/{target_hr_user_id}/grant-hr-admin`, and `POST /api/v1/hr/accounts/{target_hr_user_id}/revoke-hr-admin`. Requests carry only account fields or a target id; no client-supplied identity, account source, or arbitrary role is accepted. Passwords are hashed with the existing Argon2id implementation; plaintext passwords and hashes are never logged. Account creation stores its role in `users.role` in the same transaction, and grant/revoke updates that column atomically. Failures return fixed 401/403/404/409/422 responses without database details, and repeated grants/revokes are safe.

Username uniqueness is enforced directly by the unique constraint on `users.username`, defined in the baseline migration `20261120_0710` and the ORM model. HR account creation and Technical Support provisioning trim surrounding whitespace, check for an existing exact username for a clear error, and rely on the database constraint as the final guard against concurrent duplicate inserts. Username comparisons are case-sensitive, matching the database's direct `username` constraint. No reservation table or normalized-username registry is used.

## F. Design Notes

- Selected template questions and options are copied into independent snapshot rows for each invitation.
- Invitation selections and Attempt presentation order are separate concepts.
- Services that currently read `exam_invitation_questions` or create Exam-owned questions must be migrated to the invitation-owned snapshot contract before deploying this schema change.
- Candidate and HR identity rows are preserved for historical references.
- The Candidate contact CheckConstraint is omitted to allow anonymized Candidate rows.
- Network event types do not themselves create recording pause state.
- RecordingMetadata stores final recording metadata without temporary segments.
- `AttemptRecordingPause` is not currently registered in ORM metadata and is therefore excluded.
- `alembic_version` is migration metadata and is omitted from application relationships.

## G. Schema Verification

- PostgreSQL database name: `okala_assessment` as configured for Docker/local setup.
- Latest Alembic revision in this branch: `20261212_0000`. The development database's applied revision is environment-dependent.
- Application tables: 17 (excluding `alembic_version`).
- PostgreSQL migration verification: Alembic upgrade to head from an empty database, downgrade to base, and re-upgrade to head were verified against a temporary PostgreSQL 17 cluster with no persistent volumes (tmpfs storage). The final schema has a unique constraint on `users.username` and no username-reservation table. SQLite migration upgrade/downgrade tests and real concurrent cross-role username-uniqueness tests also passed. The configured development and production databases were not accessed or modified.
- Candidate Snapshot migration validation for `20261212_0000`: SQLite upgrade and downgrade were exercised against a fixture with two invitations sharing one legacy ExamQuestion; question, option, attempt-order, and answer references were remapped independently. A PostgreSQL migration run for this revision has not yet been performed.
- Issue #18 PostgreSQL verification: against a separate temporary PostgreSQL 17 cluster (tmpfs, no persistent volumes), `alembic upgrade head` applied `20261201_0000` and the native `attempt_event_type` enum contained all 12 approved values including `TabVisible`; a `TabVisible` row was persisted and an arbitrary event string was rejected by the native type. Downgrade to `20261129_0800` left the enum value and existing row intact, and re-upgrade succeeded idempotently. No configured development or production database was accessed.
- `alembic_version` is a migration metadata table outside the application-table count.
- The ERD reflects the ORM metadata and migration structure represented in this branch.
