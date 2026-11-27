# SSS Student feature compatibility

## Change

PDF-only chapters can now supply their study-material PDFs to AI Study Content,
as quizzes and mock tests already do. The selected content must belong to the
student's class. Text-only chapters continue to work without S3 credentials.
S3 uses the SDK credential chain (including an EC2 role) when a static key pair
is absent. Existing explicit key pairs remain supported.

Assignment listing calculates percentages from optional grading fields instead
of requiring a `percentage` column. It supports the canonical schema both before
and after grading columns are added. Newest assignments appear first. Reading
and resubmitting recognise both `Active` and `ACTIVE` submission rows, preventing
a second row when a previously saved submission is edited. Quiz-result saves
also check that the chapter belongs to the student's class.

## Validation (28 November 2026)

- Local PostgreSQL integration tests cover PDF attachment upload and exact byte
  storage, repeat submission updating one row, assignment ordering/percentages,
  phone-only Student reads, quiz result save/history, assessment/progress reads,
  chapter learning-profile persistence and cross-school/class isolation.
- PDF-only quiz, mock-test and study-content tests use the real local database
  with controlled S3/PDF and model responses. These are not live AI quality tests.
- Live SSS checks before deployment: Student identity, class/subjects, chapter
  list, assignments, assessment analysis/progress, quiz history and performance
  summary returned 200 for the checked account. A 3-question PDF quiz and overall
  learning-path generation also returned 200 through the existing provider.
- The existing live PDF-only study-content request returned 404, reproducing the
  issue fixed here. Post-deployment verification of that request is still needed.

The checked 8th A account had no assignments or assessment results. Its empty
lists are not evidence that those features fail. No live submission records or
test marks were inserted to manufacture dashboard data. Timetable population,
school-specific report data, Faculty/Admin SSO and frontend dependency upgrades
are outside this change. Interactive browser verification is still required;
API tests and the production build do not establish complete UI acceptance.

## Deployment and verification

1. Review and merge the PR into `saas` before deployment.
2. Deploy the merged repository normally. Preserve the server's existing `.env`;
   its `AWS_REGION=ap-south-2` and EC2 role are already configured. No actual
   credentials, database migrations, or direct server patches are included.
3. Check both SSS and SGS Student health, then use an assigned Student account to
   select class/subject/chapter, view/download its PDF and generate Study Content.
4. Use an available class assignment to submit and resubmit a small PDF; check it
   remains one submission and retains its bytes. Generate/submit a quiz and check
   the history. Check assessment/progress data only for students with results.
5. Confirm empty states where no data exists and that another class is refused.

Local tests require the pinned tenant-kit package from `backend/requirements.txt`.
Set `SARASWATI_DATABASE_URL` to a non-bypass **local** app role and
`SAAS_TEST_ADMIN_URL` to a local admin on disposable `saraswati_sample`, then run
`python -m unittest discover -s backend/tests -v`. Never point these fixtures at
the shared SaaS database. Optional timetable integration tests require their own
disposable test database and are skipped otherwise.
